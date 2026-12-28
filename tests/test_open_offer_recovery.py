"""Offers that an earlier worker ended are taken up again one organisation at a time, and nobody's hold up another's.

On PostgreSQL the worker's own login reads and writes, as in an installation."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
import threading
import time

import pytest
from sqlalchemy import delete, event, func, select

from apps.api import models as m
from apps.api.db import bind_organisation, organisation_engine, transaction
from apps.api.services import swaps
from apps.worker import main as worker
from packages.domain.time import aware
from .background_readers import watched
from .clock_support import freeze_clock
from .governance_support import identity
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401
from .test_organisation_row_security import _rota
from .test_staff_swaps import fixed_clock  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

DEAD = 100


class Organisation:
    """One organisation with a published duty of its staff member, and the offers an earlier worker left behind."""

    def __init__(self, h, owner, prefix, organisation_id, department_id, people, place):
        self.harness = h
        self.owner, self.id, self.department_id, self.person = owner, organisation_id, department_id, people[0]
        self.publication = _rota(h, prefix, *place, people, f'{prefix}recovery')['publication']
        self.staff, self.gone = (h.seed['identities'][prefix + role] for role in ('staff', 'coordinator'))

    def offers(self, count, *, dead=False, expires=0):
        """Offers refused for the automation; `dead`: their owner's sign-in is no longer that person's. Returns the jobs."""
        with transaction(self.owner, write=True) as db:
            workspace = db.get(m.Publication, self.publication).workspace_id
            duty = db.scalar(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id).where(m.Shift.workspace_id == workspace))
            automation = swaps.system_actor(db, self.department_id).identity_id
            common = dict(department_id=self.department_id, publication_id=self.publication, open_offer=True, kind='give',
                          proposer_id=self.gone if dead else self.staff, proposer_person_id=self.person,
                          first_assignment_id=duty.id, expires_at=aware(m.now()) + timedelta(days=2, minutes=expires), reason='Synthetic offer')
            jobs = []
            for _ in range(count):
                before = m.SwapRequest(status='withdrawn', **common)
                db.add(before)
                db.flush()
                offer = m.SwapRequest(status='offered', reopened_from_id=before.id, **common)
                db.add(offer)
                db.flush()
                key = f'swap:{offer.id}:1:reopened'
                job = m.Job(department_id=self.department_id, workspace_id=workspace, requested_by=automation, kind='swap_audience',
                            status='failed', error_code='ACCESS_REVOKED', completed_at=m.now(), input_fingerprint='0' * 64,
                            input_snapshot={'swap_id': offer.id, 'event_key': key})
                db.add_all([job, m.Outbox(department_id=self.department_id, event_key=key, kind='swap', state='superseded', payload={
                    'swap_id': offer.id, 'person_ids': [], 'open_offer_step': 'offered', 'audience_pending': False,
                    'audience_failed': True, 'audience_count': 0})])
                db.flush()
                jobs.append(job.id)
            return jobs


@pytest.fixture
def two(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    rank = h.configure('categories', {'name': 'Second organisation staff', 'starts_on': '2020-01-01'}, role=OTHER + 'admin')['record']
    with transaction(owner, write=True) as db:  # its people may work there, as the seeded organisation's may
        for person in other['people']:
            common = dict(person_id=person, department_id=other['department_id'], starts_on=date(2020, 1, 1))
            db.add_all([m.Membership(category_id=rank['id'], **common), m.Eligibility(service_id=other['service'], **common)])
    first = Organisation(h, owner, '', h.seed['organisation_id'], h.seed['department_id'], h.seed['people'],
                         (h.seed['services'][0], h.seed['locations'][0], h.seed['type']))
    second = Organisation(h, owner, OTHER, other['organisation_id'], other['department_id'], other['people'],
                          (other['service'], other['location'], other['type']))
    return getattr(h, 'worker_engine', h.app.state.engine), first, second


@pytest.fixture(autouse=True)
def at_worker_start(monkeypatch):
    """Each test looks as a worker does when it starts, and is not cut short on a busy machine."""
    start()
    monkeypatch.setattr(worker, 'REFUSED_OFFER_PASS_SECONDS', 3600, raising=False)
    yield
    start()


def start():
    for memory in ('_refused_offers_resumed', '_refused_offers_waiting', '_REFUSED_OFFER_RETRIES'):
        getattr(worker, memory, {}).clear()


def count_statements(engine, statements):
    def seen(conn, cursor, statement, *rest):
        if not statement.startswith('BEGIN'):  # SQLite opens a transaction with a statement of its own
            statements.append(statement)
    event.listen(engine, 'before_cursor_execute', seen)


def statuses(owner, jobs):
    with transaction(owner) as db:
        return set(db.scalars(select(m.Job.status).where(m.Job.id.in_(jobs))))


def withdraw(owner, jobs):
    with transaction(owner, write=True) as db:
        for job_id in jobs:
            row = db.get(m.SwapRequest, db.get(m.Job, job_id).input_snapshot['swap_id'])
            row.status, row.revision = 'withdrawn', row.revision + 1


@pytest.fixture
def wait(monkeypatch):
    """Lets the worker's clock run ahead by so many seconds."""
    ahead, clock = [0], time.monotonic
    monkeypatch.setattr(worker.time, 'monotonic', lambda: clock() + ahead[0])

    def forward(seconds):
        ahead[0] += seconds
    return forward


@pytest.fixture
def raising(monkeypatch):
    """The jobs whose offer cannot be read, and every try at one of them."""
    jobs, tries, resume = set(), [], swaps.resume_audience

    def damaged(db, swap_id, job_id):
        if job_id in jobs:
            tries.append(job_id)
            raise RuntimeError('Synthetic damage in one offer')
        return resume(db, swap_id, job_id)
    monkeypatch.setattr(swaps, 'resume_audience', damaged)
    return jobs, tries


def offer_of(owner, job_id):
    with transaction(owner) as db:
        return db.get(m.Job, job_id).input_snapshot['swap_id']


def owners_told(owner):
    with transaction(owner) as db:
        return db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.event_key.like('swap:%:audience_failed')))


@pytest.mark.parametrize('reason', ['owner gone', 'cannot be read'])
@pytest.mark.parametrize('where', ['another organisation', 'the same organisation'])
def test_a_hundred_offers_that_cannot_go_on_do_not_hold_up_a_good_one(two, monkeypatch, where, reason):
    engine, first, second = two
    dead = first.offers(DEAD, dead=reason == 'owner gone')
    good = (second if where == 'another organisation' else first).offers(1, expires=60)
    if reason == 'cannot be read':
        resume = swaps.resume_audience

        def damaged(db, swap_id, job_id):
            if job_id in dead:
                raise RuntimeError('Synthetic damage in one offer')
            return resume(db, swap_id, job_id)
        monkeypatch.setattr(swaps, 'resume_audience', damaged)

    assert worker.resume_refused_offers(engine) == 1, 'in the same pass'
    assert statuses(first.owner, good) == {'queued'} and statuses(first.owner, dead) == {'failed'}
    told = DEAD if reason == 'owner gone' else 0
    assert owners_told(first.owner) == told

    # The next round has nothing left to ask about a dead offer, and nobody hears of it again.
    worker._refused_offers_resumed.clear()
    assert worker.resume_refused_offers(engine) == 0
    assert owners_told(first.owner) == told and statuses(first.owner, dead) == {'failed'}
    if reason == 'owner gone':
        with transaction(engine) as db:
            assert swaps.organisations_with_refused_automation(db) == []


def test_the_query_names_the_organisation_whatever_the_transaction_is_bound_to(two):
    engine, first, second = two
    jobs = {row.id: set(row.offers(2)) for row in two[1:]}
    with transaction(engine) as db:
        assert set(swaps.organisations_with_refused_automation(db)) == {first.id, second.id}
    for bound in (first, second):
        for asked in (first, second):
            with transaction(engine) as db:
                bind_organisation(db, bound.id)
                assert {job for _, job in swaps.refused_automation(db, asked.id, 25)} == jobs[asked.id]


def test_organisations_with_nothing_to_take_up_cost_no_statement(two, monkeypatch):
    engine, first, _ = two
    statements, asked = [], []
    count_statements(engine, statements)
    ask = swaps.refused_automation
    monkeypatch.setattr(swaps, 'refused_automation', lambda db, organisation_id, *a, **k: asked.append(organisation_id)
                        or ask(db, organisation_id, *a, **k))

    def round_of():
        start()
        statements.clear()
        asked.clear()
        return worker.resume_refused_offers(engine), len(statements), list(asked)

    nothing = round_of()
    first.offers(1)
    one = round_of()
    with transaction(first.owner, write=True) as db:
        rows = [m.Organisation(name=f'Synthetic organisation {n}', timezone='UTC') for n in range(198)]
        db.add_all(rows)
        db.flush()
        db.add_all(m.Department(organisation_id=row.id, name='Synthetic department') for row in rows)
    # With nothing to take up, or everything taken up, a round is the one read and nothing else.
    assert round_of() == nothing == (0, 1, [])
    first.offers(1)
    assert round_of() == one and one[0] == 1 and one[2] == [first.id]
    statements.clear()
    assert worker.resume_refused_offers(engine) == 0 and not statements, 'nothing at all before the next round'


def test_a_pass_stops_after_its_time_and_the_next_goes_on(two, monkeypatch):
    engine, first, second = two
    jobs = first.offers(1) + second.offers(1)
    monkeypatch.setattr(worker, 'REFUSED_OFFER_PASS_SECONDS', 0)
    assert [worker.resume_refused_offers(engine) for _ in range(3)] == [1, 1, 0]
    assert statuses(first.owner, jobs) == {'queued'}


def test_the_owner_hears_only_of_an_open_offer_for_a_duty_still_ahead_and_not_again(two, monkeypatch):
    engine, first, _ = two
    told, news = (first.offers(1, dead=True, expires=n) for n in (1, 2))
    first.offers(1, dead=True, expires=-2 * 24 * 60 - 1)  # expired a minute ago: no news of it
    with transaction(first.owner, write=True) as db:
        said = db.get(m.Job, told[0]).input_snapshot['swap_id']
        row = db.get(m.SwapRequest, said)
        db.add(m.Outbox(department_id=row.department_id, event_key=f'swap:{said}:{row.revision}:no_recipients', kind='swap', state='available_in_app',
                        payload={'swap_id': said, 'person_ids': [first.person], 'notice': 'no_recipients'}))
        heard = db.get(m.Job, news[0]).input_snapshot['swap_id']
    assert worker.resume_refused_offers(engine) == 0

    def owners_notices():
        with transaction(first.owner) as db:
            return [key.split(':')[1] for key in db.scalars(select(m.Outbox.event_key).where(m.Outbox.event_key.like('swap:%:audience_failed')))]
    assert owners_notices() == [heard]

    # The update comes after the duty: an offer that is open only by its date is settled in silence.
    later = aware('2026-10-05T09:00:00+00:00')
    freeze_clock(monkeypatch, later)
    over = first.offers(1, dead=True)
    start()
    assert worker.resume_refused_offers(engine) == 0
    assert owners_notices() == [heard]
    with transaction(engine) as db:
        assert swaps.organisations_with_refused_automation(db) == [], 'and settled'
    assert statuses(first.owner, over) == {'failed'}


def test_two_workers_at_once_take_each_offer_up_once(two, monkeypatch):
    engine, first, _ = two
    good, dead = first.offers(5), first.offers(5, dead=True, expires=1)
    ask, both_read = swaps.refused_automation, threading.Barrier(2, timeout=60)

    def together(*args, **kwargs):
        rows = ask(*args, **kwargs)
        both_read.wait()  # both hold the same list before either takes up its first offer
        return rows
    monkeypatch.setattr(swaps, 'refused_automation', together)
    # Two worker processes share no memory of a round: each engine has its own.
    engines = [engine.execution_options(worker=n) for n in (1, 2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        taken = [run.result(timeout=120) for run in [pool.submit(worker.resume_refused_offers, one) for one in engines]]
    assert sum(taken) == 5
    assert statuses(first.owner, good) == {'queued'} and statuses(first.owner, dead) == {'failed'}
    with transaction(first.owner) as db:  # one job and one notice of each offer, one word to each owner of a dead one
        for job_id in good + dead:
            offer = db.get(m.Job, job_id).input_snapshot['swap_id']
            assert list(db.scalars(select(m.Job.id).where(m.Job.input_snapshot['swap_id'].as_string() == offer))) == [job_id]
            states = dict(db.execute(select(m.Outbox.event_key, m.Outbox.state).where(m.Outbox.event_key.like(f'swap:{offer}:%'))).all())
            assert states == ({f'swap:{offer}:1:reopened': 'queued'} if job_id in good else
                              {f'swap:{offer}:1:reopened': 'superseded', f'swap:{offer}:1:audience_failed': 'queued'})


def test_an_old_worker_beside_the_new_one_costs_an_offer_only_time(two):
    """The old worker may claim the offer again first and end it once more. The next round takes it up, and it ends once."""
    engine, first, _ = two
    job_id, = first.offers(1)
    assert worker.resume_refused_offers(engine) == 1
    with transaction(first.owner, write=True) as db:  # what the earlier release writes on its claim
        job = db.get(m.Job, job_id)
        job.status, job.error_code, job.completed_at = 'failed', 'ACCESS_REVOKED', m.now()
        swaps_notice = db.scalar(select(m.Outbox).where(m.Outbox.event_key == job.input_snapshot['event_key']))
        swaps_notice.payload = {**swaps_notice.payload, 'audience_pending': False, 'audience_failed': True, 'audience_count': 0}
        swaps_notice.state = 'superseded'
    start()
    assert worker.resume_refused_offers(engine) == 1
    start()
    assert worker.resume_refused_offers(engine) == 0, 'queued once, not twice'
    for _ in range(30):
        if not worker.process_one(engine):
            break
    assert statuses(first.owner, [job_id]) == {'succeeded'}
    assert owners_told(first.owner) == 0
    start()
    assert worker.resume_refused_offers(engine) == 0


def test_an_offer_takes_up_only_its_own_job_in_its_own_organisation(two):
    engine, first, second = two
    a, b = ([(job, offer_of(first.owner, job)) for job in side.offers(2)] for side in (first, second))

    def resume(bound, offer, job):
        with transaction(engine, write=True) as db:
            if bound is not None:
                bind_organisation(db, bound.id)
            return swaps.resume_audience(db, offer, job)

    (job_a, offer_a), (job_a2, _) = a
    (job_b, offer_b), _ = b
    wrong = [(first, offer_a, job_b), (second, offer_a, job_b), (first, offer_b, job_a), (second, offer_b, job_a),
             (second, offer_a, job_a), (first, offer_b, job_b), (None, offer_a, job_a),  # the right pair, named wrongly or not at all
             (first, offer_a, job_a2)]  # another offer of the same department
    assert [resume(*case) for case in wrong] == [False] * len(wrong)
    assert statuses(first.owner, [job for job, _ in a + b]) == {'failed'} and owners_told(first.owner) == 0
    assert resume(first, offer_a, job_a) and resume(second, offer_b, job_b)


def test_a_missing_notice_holds_up_no_other_offer(two):
    engine, first, _ = two
    lost, *others = first.offers(3)
    with transaction(first.owner, write=True) as db:
        db.execute(delete(m.Outbox).where(m.Outbox.event_key == db.get(m.Job, lost).input_snapshot['event_key']))
    assert worker.resume_refused_offers(engine) == 2
    assert statuses(first.owner, others) == {'queued'} and statuses(first.owner, [lost]) == {'failed'}
    with transaction(engine, write=True) as db:
        bind_organisation(db, first.id)
        assert not swaps.resume_audience(db, db.get(m.Job, lost).input_snapshot['swap_id'], lost)


def test_a_small_organisation_is_served_before_a_large_one_is_through(two, monkeypatch):
    engine, first, second = two
    statements, order, resume = [], [], swaps.resume_audience
    count_statements(engine, statements)
    monkeypatch.setattr(swaps, 'resume_audience', lambda db, swap_id, job_id: order.append(job_id) or resume(db, swap_id, job_id))

    def round_with(large, small):
        jobs = first.offers(large), second.offers(small)
        start()
        statements.clear()
        order.clear()
        assert worker.resume_refused_offers(engine) == large + small and statuses(first.owner, sum(jobs, [])) == {'queued'}
        return len(statements), [order.index(job) for job in jobs[1]]

    (few, _), (many, places) = round_with(1, 1), round_with(100, 3)
    print(f'\nHUNDRED {engine.dialect.name}: statements={many} per_offer={(many - few) / 101:.1f} two_offers={few}')
    assert max(places) < 28, 'after 25 of the large one at the latest'
    assert (many - few) / 101 <= 25, 'each offer costs a fixed handful of statements'


def test_an_offer_that_raises_rests_for_ten_minutes_and_holds_up_no_other(two, raising, wait):
    engine, first, second = two
    jobs, tries = raising
    broken, *others = first.offers(3) + second.offers(1)
    jobs.add(broken)
    assert worker.resume_refused_offers(engine) == 3
    assert statuses(first.owner, others) == {'queued'} and tries == [broken]
    wait(300)
    worker._refused_offers_resumed.clear()  # a round that starts before its time is up does not ask about it
    assert worker.resume_refused_offers(engine) == 0 and tries == [broken]
    wait(601)
    assert worker.resume_refused_offers(engine) == 0 and tries == [broken] * 2
    jobs.clear()
    wait(601)
    assert worker.resume_refused_offers(engine) == 1 and statuses(first.owner, [broken]) == {'queued'}


def test_the_list_of_resting_offers_holds_only_those_of_the_last_round(two, raising, wait):
    engine, first, _ = two
    jobs, tries = raising
    for _ in range(3):
        jobs.update(first.offers(30))
        assert worker.resume_refused_offers(engine) == 0
        assert len(worker._REFUSED_OFFER_RETRIES) == len(jobs)
        withdraw(first.owner, jobs)
        jobs.clear()
        wait(601)
    assert worker.resume_refused_offers(engine) == 0
    assert worker._REFUSED_OFFER_RETRIES == {} and len(tries) == 90


def test_an_organisation_whose_offers_are_gone_before_its_turn_ends_the_round(two, monkeypatch):
    engine, first, second = two
    sides = [(side, side.offers(1)) for side in (first, second)]
    monkeypatch.setattr(worker, 'REFUSED_OFFER_PASS_SECONDS', 0)
    assert worker.resume_refused_offers(engine) == 1
    (_, left), = [(side, jobs) for side, jobs in sides if statuses(first.owner, jobs) == {'failed'}]
    withdraw(first.owner, left)
    assert worker.resume_refused_offers(engine) == 0
    assert engine not in worker._refused_offers_waiting and engine in worker._refused_offers_resumed
    assert statuses(first.owner, left) == {'failed'}


def test_a_paused_organisation_s_offers_wait_until_it_goes_on(two):
    engine, first, second = two
    waiting, other = first.offers(1), second.offers(1)

    def pause(at):
        with transaction(first.owner, write=True) as db:
            db.get(m.Organisation, first.id).paused_at = at
        start()
    pause(m.now())
    assert worker.resume_refused_offers(engine) == 1
    assert statuses(first.owner, waiting) == {'failed'} and statuses(first.owner, other) == {'queued'}
    pause(None)
    assert worker.resume_refused_offers(engine) == 1 and statuses(first.owner, waiting) == {'queued'}


def test_taking_up_offers_reads_guarded_rows_only_once_named(two):
    engine, first, second = two
    if engine.dialect.name != 'postgresql':
        return  # only its tables are guarded
    first.offers(1)
    second.offers(1, dead=True)
    with watched(engine) as seen:
        assert worker.resume_refused_offers(engine) == 1
    seen.check('refused offers')
    assert seen.organisations == {first.id, second.id} and owners_told(first.owner) == 1


def test_an_offer_without_its_department_is_left_alone(two, monkeypatch):
    """The keys of the database rule it out. The function that writes still answers instead of failing."""
    engine, first, _ = two
    job_id, = first.offers(1)
    offer = offer_of(first.owner, job_id)
    with transaction(engine, write=True) as db:
        bind_organisation(db, first.id)
        get = db.get
        monkeypatch.setattr(db, 'get', lambda model, key, **options: None if model is m.Department else get(model, key, **options))
        assert swaps.resume_audience(db, offer, job_id) is False
    assert statuses(first.owner, [job_id]) == {'failed'} and owners_told(first.owner) == 0


def test_the_search_for_colleagues_uses_the_rule_as_published_for_both_logins(two):
    """A rule edited after the draft was made and before it was published."""
    engine, *_ = two
    h = two[1].harness
    second, third = h.seed['people'][1:3]
    for role, person in (('staff_two', second), ('staff_three', third)):
        identity(h, role, ['staff'], person)
    rule = h.policy({'kind': 'restriction', 'weekdays': [0]}, {'person_id': third})
    rota = fast_shift(h, fast_workspace(h, name='Rota with an edited rule', start='2026-10-18', end='2026-10-25'),
                      '2026-10-18T08:00:00+02:00', '2026-10-18T12:00:00+02:00')['workspace']
    with transaction(two[1].owner, write=True) as db:
        row = db.get(m.Policy, rule['id'])
        row.definition = {**row.definition, 'rule': {**row.definition['rule'], 'weekdays': [6]}}  # the duty's own weekday
        row.revision += 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    publication = fast_publish(h, rota)['publication_id']
    duty = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts'][0]['participants'][0]['id']
    offer = h.command('staff', 'swap.offer', {'kind': 'give', 'publication_id': publication, 'assignment_id': duty,
        'expires_at': (m.now() + timedelta(days=1)).isoformat(), 'reason': 'Synthetic offer'})['swap']
    found = []
    for login in (h.app.state.engine, engine):
        with transaction(organisation_engine(login, h.seed['organisation_id'])) as db:
            found.append(swaps.compute_audience(db, {'swap_id': offer['id']})['person_ids'])
    assert found == [[second], [second]], 'the third colleague may not work that weekday since the edit'

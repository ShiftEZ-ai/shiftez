"""Offers that an earlier worker ended are taken up again one organisation at a time, and nobody's hold up another's.

On PostgreSQL the worker's own login reads and writes, as in an installation."""
from datetime import timedelta

import pytest
from sqlalchemy import event, func, select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import swaps
from apps.worker import main as worker
from packages.domain.time import aware
from .test_organisation_isolation import OTHER, runtime, tenants  # noqa: F401
from .test_organisation_row_security import _rota
from .test_staff_swaps import fixed_clock  # noqa: F401

DEAD = 100


class Organisation:
    """One organisation with a published duty of its staff member, and the offers an earlier worker left behind."""

    def __init__(self, h, owner, prefix, organisation_id, department_id, people, place):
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


def statuses(owner, jobs):
    with transaction(owner) as db:
        return set(db.scalars(select(m.Job.status).where(m.Job.id.in_(jobs))))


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
    event.listen(engine, 'before_cursor_execute', lambda conn, cursor, statement, *rest: statements.append(statement))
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
    assert round_of() == nothing and nothing[0] == 0 and nothing[1] <= 2 and nothing[2] == []
    first.offers(1)
    assert round_of() == one and one[0] == 1 and one[2] == [first.id]


def test_a_pass_stops_after_its_time_and_the_next_goes_on(two, monkeypatch):
    engine, first, second = two
    jobs = first.offers(1) + second.offers(1)
    monkeypatch.setattr(worker, 'REFUSED_OFFER_PASS_SECONDS', 0)
    assert [worker.resume_refused_offers(engine) for _ in range(3)] == [1, 1, 0]
    assert statuses(first.owner, jobs) == {'queued'}

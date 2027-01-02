"""One notice, once, for swaps that an earlier release ended without a word when another change was published."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_changes, swaps
from apps.worker import main as worker
from .clock_support import freeze_clock
from .test_agreed_swap_continuation import agree, begins, expiry, notices, sign_ins_stay, third_duty, unrelated_change  # noqa: F401
from .test_open_offer_continuation import change_published_by_a_person, give, published_shifts
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, payload,  # noqa: F401
                              pg)
from .test_staff_swaps import fixed_clock  # noqa: F401
from .governance_support import transition
from .unit_seed import fast_publish, fast_shift, fast_workspace

PEOPLE = ('staff', 'staff_two')


@pytest.fixture
def ended(monkeypatch):
    """Build a swap and publish something else as an earlier release did: the swap keeps its row and nobody hears of it."""
    def build(h, *, kind='exchange', publish=unrelated_change):  # noqa: F811
        publication, first, second, _ = _base_source_pair(h)
        row = agree(h, publication, first, second, kind)
        audience_ready(h)
        with monkeypatch.context() as earlier:
            earlier.setattr(published_changes, 'continue_swaps', lambda *_args: None)
            latest = publish(h, publication)
        audience_ready(h)
        return row, latest
    return build


def look(h):  # noqa: F811
    """A worker that started long enough ago."""
    worker._ended_earlier_due[h.app.state.engine] = 0
    told = worker.tell_swaps_ended_earlier(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
    return told


def told(h, role):  # noqa: F811
    return [item for item in notices(h, role) if 'ended when the rota changed' in item['title']]


def _copy_swap_for_department(db, source, department_id):
    return m.SwapRequest(
        department_id=department_id, kind=source.kind, open_offer=source.open_offer,
        publication_id=source.publication_id, proposer_id=source.proposer_id,
        proposer_person_id=source.proposer_person_id, recipient_person_id=source.recipient_person_id,
        recipient_id=source.recipient_id, first_assignment_id=source.first_assignment_id,
        second_assignment_id=source.second_assignment_id, expires_at=source.expires_at,
        status=source.status, reason=source.reason, counteroffered_at=source.counteroffered_at,
        confirmed_at=source.confirmed_at, expected_content_hash=source.expected_content_hash,
        created_at=source.created_at,
    )


def test_cross_department_swap_reference_does_not_change_batched_results(h, ended):  # noqa: F811
    row, _ = ended(h)
    with transaction(h.app.state.engine) as db:
        baseline = published_changes.ended_earlier(db, h.seed['organisation_id'])
        source = db.get(m.SwapRequest, row['id'])
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Synthetic ended-earlier department')
        db.add(other)
        db.flush()
        db.add_all(m.RoleBinding(identity_id=identity_id, department_id=other.id, role='staff', starts_on=date(2020, 1, 1))
                   for identity_id in (source.proposer_id, source.recipient_id))
        db.add(_copy_swap_for_department(db, source, other.id))
        db.flush()
        after = published_changes.ended_earlier(db, h.seed['organisation_id'])

    assert after == baseline
    assert all(department_id == h.seed['department_id'] for department_id, _ in after)


def test_equal_timestamp_duplicate_in_same_session_is_suppressed(h, ended):  # noqa: F811
    row, _ = ended(h)
    with transaction(h.app.state.engine, write=True) as db:
        source = db.get(m.SwapRequest, row['id'])
        for status in ('withdrawn', 'published'):
            duplicate = _copy_swap_for_department(db, source, source.department_id)
            duplicate.status = status
            db.add(duplicate)
        db.flush()
        assert published_changes.ended_earlier(db, h.seed['organisation_id']) == {}


def test_unrelated_person_start_pair_does_not_suppress_ended_earlier(h, ended):  # noqa: F811
    row, _ = ended(h)
    other_workspace = fast_workspace(h)
    other_workspace = fast_shift(
        h, other_workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
        people=[h.seed['people'][0]],
    )['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        source = db.get(m.SwapRequest, row['id'])
        source_publication = db.get(m.Publication, source.publication_id)
        department_id = source.department_id
        proposer_id = source.proposer_id
        proposer_person_id = source.proposer_person_id
        unrelated = db.scalar(select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == other_workspace['id']))
        other_publication = m.Publication(
            department_id=department_id,
            workspace_id=other_workspace['id'],
            sequence=999,
            starts_on=date(2026, 10, 4),
            ends_on=date(2026, 10, 11),
            current=False,
            published_by=source.proposer_id,
            snapshot=source_publication.snapshot,
            validation=source_publication.validation,
            fingerprint=source_publication.fingerprint,
        )
        db.add(other_publication)
        db.flush()
        db.add(m.SwapRequest(
            department_id=department_id,
            kind='give',
            open_offer=True,
            publication_id=other_publication.id,
            proposer_id=proposer_id,
            proposer_person_id=proposer_person_id,
            recipient_person_id=None,
            recipient_id=None,
            first_assignment_id=unrelated.id,
            second_assignment_id=None,
            expires_at=source.expires_at,
            status='withdrawn',
            reason='Unrelated withdrawn synthetic swap',
            created_at=source.created_at,
        ))
        db.flush()
        found = published_changes.ended_earlier(db, h.seed['organisation_id'])

    assert set(found) == {(department_id, h.seed['people'][0]),
                          (department_id, h.seed['people'][1])}


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_both_people_hear_it_once_and_nobody_else(both, ended, kind):  # noqa: F811
    h = both  # noqa: F811
    row, latest = ended(h, kind=kind)

    def stored():
        with transaction(h.app.state.engine) as db:
            swap = db.get(m.SwapRequest, row['id'])
            return swap.status, swap.revision, db.scalar(select(func.count()).select_from(m.SwapRequest)), db.scalar(
                select(func.count()).select_from(m.SwapEvent).where(m.SwapEvent.swap_id == row['id']))
    before = stored()
    assert look(h) == 2 and look(h) == 0  # the second look is a worker after a restart
    assert stored() == before
    for role in PEOPLE:
        notice, = told(h, role)
        assert notice['title'] == 'A swap ended when the rota changed'
        assert 'If you still want it, offer it again.' in notice['message']
        own = next(shift for shift in sorted(published_shifts(h, latest), key=lambda shift: shift['start'])
                   if shift['participants'][0]['person_id'] == h.seed['people'][0 if role == 'staff' or kind == 'give' else 1])
        assert notice['link']['shift_id'] == own['id'] and notice['link']['duty_date'] == own['start'][:10]
    assert [told(h, role) for role in ('approver', 'coordinator', 'staff_three')] == [[], [], []]


def test_the_notice_waits_until_no_earlier_release_can_run_beside_this_worker(h, ended, monkeypatch):  # noqa: F811
    ended(h)
    engine = h.app.state.engine
    worker._ended_earlier_due.pop(engine, None)
    assert worker.tell_swaps_ended_earlier(engine) == 0
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now + worker.ENDED_EARLIER_SECONDS + 1)
    assert worker.tell_swaps_ended_earlier(engine) == 2
    assert worker._ended_earlier_due[engine] is None


def test_an_organisation_or_person_that_fails_holds_up_nobody_and_is_looked_at_again(both, ended, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    ended(h)
    engine, own, other, failing = h.app.state.engine, h.seed['organisation_id'], m.uid(), [True]
    find, tell, tried = published_changes.ended_earlier, published_changes.tell_ended_earlier, []
    monkeypatch.setattr(published_changes, 'organisations_with_ended_earlier', lambda db: [other, own])

    def find_or_fail(db, organisation_id):
        if organisation_id == other and failing:
            raise RuntimeError('Synthetic fault of one organisation')
        return find(db, organisation_id)

    def tell_or_fail(db, department_id, person_id, entries):
        tried.append(person_id)
        if person_id == tried[0] and failing:
            raise RuntimeError('Synthetic fault of one person')
        return tell(db, department_id, person_id, entries)
    monkeypatch.setattr(published_changes, 'ended_earlier', find_or_fail)
    monkeypatch.setattr(published_changes, 'tell_ended_earlier', tell_or_fail)
    now = worker.time.monotonic()
    monkeypatch.setattr(worker.time, 'monotonic', lambda: now)

    assert look(h) == 1
    assert sorted(len(told(h, role)) for role in PEOPLE) == [0, 1]
    assert worker._ended_earlier_due[engine] == now + worker.ENDED_EARLIER_SECONDS
    failing.clear()
    now += worker.ENDED_EARLIER_SECONDS
    assert worker.tell_swaps_ended_earlier(engine) == 1
    with transaction(engine, write=True) as db:
        worker.dispatch_batch(db)
    assert [len(told(h, role)) for role in PEOPLE] == [1, 1]
    assert worker._ended_earlier_due[engine] is None


def test_an_organisation_whose_agreed_swaps_cannot_be_read_holds_up_no_other(both, monkeypatch):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    agree(h, publication, first, second, 'give')
    audience_ready(h)
    engine, other, read, asked = h.app.state.engine, m.uid(), swaps.agreed_to_watch, []
    monkeypatch.setattr(swaps, 'organisations_with_agreed', lambda db: [other, h.seed['organisation_id']])

    def read_or_fail(db, organisation_id):
        asked.append(organisation_id)
        if organisation_id == other:
            raise RuntimeError('Synthetic fault of one organisation')
        return read(db, organisation_id)
    monkeypatch.setattr(swaps, 'agreed_to_watch', read_or_fail)
    soon = begins(h, first) - timedelta(hours=1)
    freeze_clock(monkeypatch, lambda: soon)
    worker._agreed_swaps_watched.pop(engine, None)
    assert worker.watch_agreed_swaps(engine) == 1  # the reminder
    worker._agreed_swaps_watched[engine] -= worker.AGREED_SWAP_SECONDS
    assert worker.watch_agreed_swaps(engine) == 0
    assert asked == [other, h.seed['organisation_id']] * 2  # asked again in the next round


@pytest.mark.postgres
def test_two_workers_send_it_once(pg, ended):  # noqa: F811
    ended(pg)
    engine = pg.app.state.engine
    with transaction(engine) as db:
        found = published_changes.ended_earlier(db, pg.seed['organisation_id'])

    def tell(_):
        with transaction(engine, write=True) as db:
            return sum(published_changes.tell_ended_earlier(db, *key, entries) for key, entries in found.items())
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(tell, range(2))) == [0, 2]
    with transaction(engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Outbox).where(m.Outbox.event_key.like('swap-ended-earlier:%'))) == 2


def test_several_swaps_of_one_person_are_one_notice(h, ended):  # noqa: F811
    def publish(h, publication):  # noqa: F811
        # The third person gives their duty to the first one: a second swap under way, ended by the same publication.
        row = give(h, publication, third_duty(h, publication), 'staff_three', h.seed['people'][0])
        transition(h, transition(h, row, 'accept')['swap'], 'confirm', 'staff_three')
        second = sorted(published_shifts(h, publication), key=lambda shift: shift['start'])[1]
        staged = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': second['id'], 'person_id': h.seed['people'][2],
                                                                'reason': 'A second person helps'}, target=publication)
        sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review'}, target=publication,
                         revision=staged['workspace']['revision'])
        return h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')['publication_id']
    ended(h, publish=publish)
    assert look(h) == 3
    notice, = told(h, 'staff')
    assert notice['title'] == '2 swaps ended when the rota changed' and notice['message'].count('2026') == 2
    assert [len(told(h, role)) for role in ('staff_two', 'staff_three')] == [1, 1]


def _offered_since(h, monkeypatch, latest):  # noqa: F811
    duty = min(published_shifts(h, latest), key=lambda shift: shift['start'])['participants'][0]['id']
    transition(h, give(h, latest, duty, recipient=h.seed['people'][2]), 'withdraw')


def _held_by_somebody_else(h, monkeypatch, latest):  # noqa: F811
    duty = min(published_shifts(h, latest), key=lambda shift: shift['start'])['participants'][0]['id']
    change_published_by_a_person(h, latest, duty)


def _access_lost(h, monkeypatch, latest):  # noqa: F811
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True


def _duty_begun(h, monkeypatch, latest):  # noqa: F811
    duties = [shift['participants'][0]['id'] for shift in published_shifts(h, latest)]
    later = begins(h, *duties)
    freeze_clock(monkeypatch, lambda: later)


@pytest.mark.parametrize('since', [_offered_since, _held_by_somebody_else, _access_lost, _duty_begun],
                         ids=lambda f: f.__name__.strip('_'))
def test_no_notice_where_offering_it_again_makes_no_sense(h, ended, monkeypatch, since):  # noqa: F811
    _, latest = ended(h)
    since(h, monkeypatch, latest)
    assert look(h) == 0 and told(h, 'staff') == []


def test_no_notice_for_a_swap_whose_deadline_had_passed_before_the_change(h, ended, monkeypatch):  # noqa: F811
    def publish(h, publication):  # noqa: F811
        with transaction(h.app.state.engine) as db:
            swap_id = db.scalar(select(m.SwapRequest.id))
        later = expiry(h, swap_id) + timedelta(hours=1)
        freeze_clock(monkeypatch, lambda: later)
        return unrelated_change(h, publication)
    ended(h, publish=publish)
    assert look(h) == 0


def test_a_rota_in_the_place_of_an_archived_one_takes_over_no_swap_of_it(both, monkeypatch):  # noqa: F811
    """Such a rota names the archived one as its predecessor, as a change does, and can hold the very same duties (#5036)."""
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    audience_ready(h)
    with transaction(h.app.state.engine, write=True) as db:  # what publishing the new rota does to the archived one
        archived = db.get(m.Publication, publication)
        archived.current = False
        held = db.get(m.Workspace, archived.workspace_id)
        held.status, held.archived_at = 'superseded', m.now()
    people = h.seed['people']
    w = fast_workspace(h)
    for day, person in ((4, 0), (5, 1), (6, 2)):
        w = fast_shift(h, w, f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00', people=[people[person]])['workspace']
    with monkeypatch.context() as archive:
        archive.setattr(m.Publication, '__init__', lambda self, _init=m.Publication.__init__, **values: _init(
            self, **{**values, 'supersedes_id': publication}))
        latest = fast_publish(h, w)['publication_id']
    audience_ready(h)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Publication, latest).supersedes_id == publication
        assert db.scalar(select(m.SwapRequest.id).where(m.SwapRequest.reopened_from_id == row['id'])) is None
        assert published_changes._current_version(db, publication) is None
    assert look(h) == 0 and [told(h, role) for role in PEOPLE] == [[], []]

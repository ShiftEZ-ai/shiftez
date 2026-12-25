"""A swap two people agreed goes on when another change of the rota is published, or ends and says why, once."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import reviews, swaps
from apps.worker import main as worker
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import identity, swap_automation, transition
from .test_open_offer_continuation import change_published_by_a_person, continued, give, published_shifts, swap_published_automatically
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, payload,  # noqa: F401
                              pg)
from .test_staff_swaps import fixed_clock  # noqa: F401
from .unit_seed import fast_publish, fast_shift, fast_workspace

ENDED = {'give': 'give-away ended', 'exchange': 'swap ended'}
READERS = ('staff', 'staff_two', 'approver')


def agree(h, publication, first, second, kind='exchange'):
    """The first person's duty, for the second person's or given away: agreed by both."""
    row = h.command('staff', 'swap.offer', {**payload(publication, first, kind), 'recipient_person_id': h.seed['people'][1]})['swap']
    row = (transition(h, row, 'accept', 'staff_two') if kind == 'give' else
           transition(h, row, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'This duty in return'}))['swap']
    return transition(h, row, 'confirm')['swap']


def third_duty(h, publication):
    return max(published_shifts(h, publication), key=lambda shift: shift['start'])['participants'][0]['id']


def unrelated_change(h, publication):
    """The third person's own duty goes to the first one."""
    return change_published_by_a_person(h, publication, third_duty(h, publication), person_id=h.seed['people'][0])


def newest(h, swap_id):
    with transaction(h.app.state.engine) as db:
        while (later := continued(db, swap_id)) is not None:
            swap_id = later.id
    return h.get('coordinator', '/api/swaps/' + swap_id)['swap']


def notices(h, role):
    return h.get(role, '/api/notifications?kind=swap')['notifications']


def ended_notices(h, role):
    return [item for item in notices(h, role) if item['title'].endswith(' ended')]


def approve(h, swap, status=200):
    return h.lifecycle(h.detail(swap['workspace_id'])['workspace'], 'approve', 'approver', status=status)


@pytest.mark.parametrize('kind', ['exchange', 'give'])
def test_a_swap_in_review_stays_in_review_and_is_published_after_another_change(both, kind):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second, kind)
    assert row['status'] == 'reviewing'
    audience_ready(h)
    told = {role: len(notices(h, role)) for role in READERS}
    latest = unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['publication_id'] == latest
    assert swap['status'] == swap['effective_status'] == 'reviewing'
    old, new = h.detail(row['workspace_id'])['workspace'], h.detail(swap['workspace_id'])['workspace']
    assert old['archived_at'] and new['status'] == 'submitted' and new['archived_at'] is None
    # The change waits for the approver as before: nobody is asked or told again.
    assert {role: len(notices(h, role)) for role in READERS} == told
    approve(h, swap)
    done = h.get('staff', '/api/swaps/' + swap['id'])['swap']
    assert done['status'] == 'published'
    owners = {shift['start']: shift['participants'][0]['person_id'] for shift in published_shifts(h, done['result_publication_id'])}
    people = h.seed['people']
    assert [owners[key] for key in sorted(owners)] == [people[1], people[0] if kind == 'exchange' else people[1], people[0]]


def test_two_agreed_swaps_of_one_rota_are_both_published(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, None, 'give')
    swap_published_automatically(h, publication, second)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing'
    approve(h, swap)
    assert newest(h, swap['id'])['status'] == 'published'


def test_an_agreed_swap_that_a_coordinator_prepares_waits_for_them_as_before(both):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['id'] != row['id'] and swap['status'] == 'accepted' and swap['workspace_id'] is None
    assert transition(h, swap, 'prepare', 'coordinator')['swap']['status'] == 'reviewing'


def test_an_approval_never_moves_to_another_version_and_its_approver_hears_it(h):  # noqa: F811
    swap_automation(h, prepare=True, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    approve(h, row)
    audience_ready(h)
    before = len(notices(h, 'approver'))
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert h.detail(swap['workspace_id'])['workspace']['status'] == 'submitted'
    fresh = notices(h, 'approver')[:len(notices(h, 'approver')) - before]
    assert [item['title'] for item in fresh] == ['Swap needs approval again']
    assert 'another change was published meanwhile. The swap itself is the same.' in fresh[0]['message']


def test_whoever_prepared_the_change_before_still_cannot_approve_it(h):  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    identity(h, 'both_roles', ['coordinator', 'approver'])
    publication, first, second, _ = _base_source_pair(h)
    row = transition(h, agree(h, publication, first, second), 'prepare', 'both_roles')['swap']
    h.lifecycle(h.detail(row['workspace_id'])['workspace'], 'submit', 'coordinator')
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    workspace = h.detail(swap['workspace_id'])['workspace']
    assert workspace['status'] == 'submitted'
    with transaction(h.app.state.engine) as db:
        assert reviews.contributed(db, db.get(m.Workspace, workspace['id']), h.seed['identities']['both_roles'])
    assert h.lifecycle(workspace, 'approve', 'both_roles', status=403)['error']['code'] == 'SELF_APPROVAL'


def test_a_prepared_change_that_was_not_sent_is_not_sent_for_its_coordinator(h):  # noqa: F811
    swap_automation(h, prepare=False, publish=False)
    publication, first, second, _ = _base_source_pair(h)
    row = transition(h, agree(h, publication, first, second), 'prepare', 'coordinator')['swap']
    unrelated_change(h, publication)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing' and h.detail(swap['workspace_id'])['workspace']['status'] == 'draft'


def test_another_publication_before_the_change_is_prepared_again_keeps_its_step(h):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    latest = unrelated_change(h, publication)  # the worker has not looked at it yet
    change_published_by_a_person(h, latest, third_duty(h, latest), person_id=h.seed['people'][2])
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'reviewing' and h.detail(swap['workspace_id'])['workspace']['status'] == 'submitted'
    assert ended_notices(h, 'staff') == []


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
@pytest.mark.parametrize('duty', ['first', 'second'])
def test_a_changed_duty_ends_the_swap_and_each_of_the_three_hears_it_once(both, duty, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    change_published_by_a_person(h, publication, first if duty == 'first' else second)
    audience_ready(h)
    swap = h.get('staff', '/api/swaps/' + row['id'])
    assert swap['swap']['status'] == 'withdrawn' and newest(h, row['id'])['id'] == row['id']
    if prepare:
        assert h.detail(row['workspace_id'])['workspace']['archived_at']
    for role in READERS:
        notice, = ended_notices(h, role)
        assert notice['title'] == ('A ' if role == 'approver' else 'Your ') + ENDED['exchange']
        assert swaps.DUTY_REASSIGNED in notice['message'] and 'Sun 04 Oct 2026 08:00–12:00' in notice['message']
        assert 'can be offered again' in notice['message']
    assert ended_notices(h, 'staff_three') == []
    # The next version has nothing more to say about it.
    current = max(h.get('coordinator', '/api/publications')['publications'], key=lambda item: item['sequence'])['id']
    change_published_by_a_person(h, current, third_duty(h, current), person_id=h.seed['people'][1])
    audience_ready(h)
    assert [len(ended_notices(h, role)) for role in READERS] == [1, 1, 1]


def test_a_closed_duty_ends_the_swap(h):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    agree(h, publication, first, second)
    shift = next(shift for shift in published_shifts(h, publication) if shift['participants'][0]['id'] == second)
    staged = h.command('coordinator', 'publication.change', {'kind': 'cancel', 'shift_id': shift['id'], 'reason': 'Close this session'},
                       target=publication)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review the closure'}, target=publication,
                     revision=staged['workspace']['revision'])
    h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')
    audience_ready(h)
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.DUTY_CLOSED in notice['message']


def test_a_person_who_lost_access_ends_the_swap_and_the_other_one_hears_it_without_a_name(both):  # noqa: F811
    h = both  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['staff_two']).disabled = True
        name = db.get(m.Person, h.seed['people'][1]).display_name
    unrelated_change(h, publication)
    audience_ready(h)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'withdrawn'
    for role in ('staff', 'approver'):
        notice, = ended_notices(h, role)
        assert swaps.PERSON_UNAVAILABLE in notice['message'] and name not in notice['message']


@pytest.mark.parametrize('prepare', [False, True], ids=['agreed', 'in review'])
def test_leave_recorded_meanwhile_ends_the_swap_without_saying_so(both, prepare):  # noqa: F811
    h = both  # noqa: F811
    swap_automation(h, prepare=prepare, publish=True)
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][1], 'kind': 'recorded_leave',
        'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'private_reason': 'Synthetic private cause'})
    unrelated_change(h, publication)
    audience_ready(h)
    assert newest(h, row['id'])['status'] == 'withdrawn'
    for role in READERS:
        notice, = ended_notices(h, role)
        assert swaps.ONE_NOT_FREE in notice['message']
        assert not {'leave', 'private', 'unavailable', 'absence'} & set(notice['message'].lower().replace('.', ' ').split())
    history = str(h.get('staff', '/api/requests/all?id=' + row['id']))
    assert swaps.ONE_NOT_FREE in history and 'private cause' not in history


def test_no_notice_for_a_duty_that_has_begun(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    with transaction(h.app.state.engine) as db:
        start = aware(db.get(m.Assignment, first).start)
    change_published_by_a_person(h, publication, first)
    with transaction(h.app.state.engine) as db:
        notice = db.scalar(select(m.Outbox).where(m.Outbox.event_key.like(f"swap:{row['id']}:%:ended")))
        assert notice.state == 'queued'
    freeze_clock(monkeypatch, start + timedelta(minutes=1))  # a worker that comes back only now
    with transaction(h.app.state.engine, write=True) as db:
        worker.dispatch_batch(db)
        assert db.get(m.Outbox, notice.id).state == 'superseded'
        assert not db.scalar(select(m.Notification.id).where(m.Notification.outbox_id == notice.id))


def test_a_check_that_fails_leaves_the_agreement_with_the_coordinator(h, monkeypatch):  # noqa: F811
    publication, first, second, _ = _base_source_pair(h)
    row = agree(h, publication, first, second)
    unrelated_change(h, publication)

    def fail(*_args, **_kwargs):
        raise RuntimeError('Private computation details')
    monkeypatch.setattr(swaps, 'check_agreed', fail)
    audience_ready(h)
    swap = newest(h, row['id'])
    assert swap['status'] == 'accepted' and swap['prepare_refusal']['code'] == 'SWAP_NOT_CHECKED'
    assert notices(h, 'coordinator')[0]['title'] == 'Swap needs coordinator attention'
    assert transition(h, swap, 'prepare', 'coordinator')['swap']['status'] == 'reviewing'


def test_a_colleagues_change_in_the_same_session_leaves_the_duty_as_it_was(h):  # noqa: F811
    """A second person joins the first session: the first one's own part in it is what it was."""
    _base_source_pair(h)
    people = h.seed['people']
    w = fast_shift(h, fast_workspace(h, start='2026-11-01', end='2026-11-08'), '2026-11-02T08:00:00+01:00', '2026-11-02T12:00:00+01:00',
                   people=[people[0]])['workspace']
    w = fast_shift(h, w, '2026-11-03T08:00:00+01:00', '2026-11-03T12:00:00+01:00', people=[people[1]])['workspace']
    publication = fast_publish(h, w)['publication_id']
    shared, other = sorted(published_shifts(h, publication), key=lambda shift: shift['start'])
    duty = shared['participants'][0]['id']
    offer = give(h, publication, duty)
    named = agree(h, publication, duty, other['participants'][0]['id'])
    staged = h.command('coordinator', 'publication.change', {'kind': 'add', 'shift_id': shared['id'], 'person_id': people[2],
                                                            'reason': 'A second person helps'}, target=publication)
    sent = h.command('coordinator', 'publication.changes.submit', {'reason': 'Review'}, target=publication,
                     revision=staged['workspace']['revision'])
    h.lifecycle(h.lifecycle(sent['workspace'], 'approve', 'approver')['workspace'], 'publish')
    audience_ready(h)
    assert newest(h, named['id'])['status'] == 'reviewing'
    assert newest(h, offer['id'])['effective_status'] == 'offered' and newest(h, offer['id'])['id'] != offer['id']

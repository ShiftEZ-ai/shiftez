"""A swap under way when its published rota is archived (issues 4801 and 4840): one rule for an offer, an agreement and a
change in review. Undone before the archive is final, it goes on as if nothing had been. Afterwards it has ended, everybody
concerned heard that once, and neither a Restore nor a rota in the archived one's place brings it back. What became of the
duties is said by the rota's own message alone, so the two never say different things."""
from datetime import datetime, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import swaps
from packages.domain.time import aware
from .clock_support import freeze_clock
from .governance_support import swap_automation
from .test_agreed_swap_continuation import agree, notices, sign_ins_stay  # noqa: F401
from .test_archived_rota_withdrawn import deliver
from .test_open_offer_continuation import give
from .test_open_swaps import (_base_source_pair, _open_swaps_pg_pool, _open_swaps_sqlite_pool, audience_ready, both, h, pg)  # noqa: F401
from .test_staff_swaps import fixed_clock  # noqa: F401

BOTH, REASON = ('staff', 'staff_two'), 'The rota it was made for was archived. Nothing was swapped.'


def under_way(h, state):  # noqa: F811
    """(the rota, the swap, whose sign-ins hear of its end)."""
    publication, first, second, _ = _base_source_pair(h)
    if state == 'open offer':
        row, readers = give(h, publication, first), ('staff',)
    else:
        if state == 'agreed':
            swap_automation(h, False, False)
        row, readers = agree(h, publication, first, second), BOTH
    audience_ready(h)
    deliver(h)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Publication, publication).workspace_id
    row = h.get('staff', '/api/swaps/' + row['id'])['swap']
    assert row['effective_status'] == {'open offer': 'offered', 'agreed': 'accepted', 'in review': 'reviewing'}[state]
    return publication, workspace, row, readers


def turn(h, workspace, action):  # noqa: F811
    return h.lifecycle(h.detail(workspace)['workspace'], action)['workspace']


def ends(h, role):  # noqa: F811
    return [item['message'] for item in notices(h, role) if item['title'].endswith(' ended')]


def changes(h, role):  # noqa: F811
    return [item['message'] for item in h.get(role, '/api/notifications?kind=publication')['notifications'] if item['title'].endswith(' changed')]


def settled(h):  # noqa: F811
    for _ in range(3):
        deliver(h)


@pytest.mark.parametrize('state', ['open offer', 'agreed', 'in review'])
def test_a_swap_ends_once_with_its_archived_rota_and_no_restore_brings_it_back(both, state):  # noqa: F811
    h = both  # noqa: F811
    _, workspace, row, readers = under_way(h, state)
    known = {role: len(notices(h, role)) for role in (*BOTH, 'coordinator', 'approver')}

    def now():
        return h.get('staff', '/api/swaps/' + row['id'])['swap']
    # Undone at once: nothing happened, and nobody hears anything.
    turn(h, workspace, 'archive')
    assert now()['effective_status'] == 'stale'
    turn(h, workspace, 'restore')
    settled(h)
    assert now()['effective_status'] == row['effective_status']
    assert {role: len(notices(h, role)) for role in known} == known and [changes(h, role) for role in BOTH] == [[], []]
    turn(h, workspace, 'archive')
    settled(h)
    assert now()['status'] == 'withdrawn'
    if row['workspace_id']:
        assert h.detail(row['workspace_id'])['workspace']['archived_at']
    for role in BOTH:
        gone, = changes(h, role)
        assert 'Now: No duty' in gone
        assert len(ends(h, role)) == (role in readers)
        # The end of the swap says nothing about the duties: no word that the published rota still counts.
        assert all(REASON in message and 'counts' not in message and 'offered again' not in message for message in ends(h, role))
    # Whoever archived it and whoever approves read it once too, as at every end of a swap.
    assert [len(ends(h, role)) for role in ('coordinator', 'approver')] == [1, 1]
    archived = turn(h, workspace, 'restore')
    settled(h)
    assert now()['status'] == 'withdrawn'
    turn(h, archived, 'archive')  # and once more: the swap is no news any longer
    turn(h, archived, 'restore')
    turn(h, archived, 'archive')
    settled(h)
    assert {role: len(ends(h, role)) for role in ('coordinator', 'approver', *BOTH)} == {
        'coordinator': 1, 'approver': 1, **{role: int(role in readers) for role in BOTH}}
    turn(h, archived, 'restore')
    settled(h)
    for role in BOTH:
        assert len(ends(h, role)) == (role in readers) and changes(h, role)[0].startswith('Was: No duty') and len(changes(h, role)) == 4


def test_a_swap_whose_first_duty_had_begun_says_nothing_either_of_the_duty_that_is_withdrawn(both, monkeypatch):  # noqa: F811
    """It was over before the archive and ends for that reason. The second duty is still to come, and its person loses it."""
    h = both  # noqa: F811
    _, workspace, row, _ = under_way(h, 'in review')
    begun = aware(datetime.fromisoformat(row['offered_assignment']['start'])) + timedelta(minutes=30)
    freeze_clock(monkeypatch, lambda: begun)
    turn(h, workspace, 'archive')
    settled(h)
    assert [len(changes(h, role)) for role in BOTH] == [0, 1] and 'Now: No duty' in changes(h, 'staff_two')[0]
    turn(h, workspace, 'restore')
    turn(h, workspace, 'archive')
    settled(h)
    for role in (*BOTH, 'coordinator', 'approver'):
        end, = ends(h, role)
        assert swaps.NOT_DECIDED in end and 'Nothing was swapped. Open Schedule' in end and 'counted' not in end and 'counts' not in end


def test_a_swap_ends_when_a_rota_takes_the_archived_ones_place_and_whoever_keeps_a_duty_hears_only_that(both):  # noqa: F811
    h = both  # noqa: F811
    publication, workspace, row, _ = under_way(h, 'agreed')
    turn(h, workspace, 'archive')
    with transaction(h.app.state.engine) as db:
        days = db.get(m.Publication, publication)
        days = {'starts_on': days.starts_on.isoformat(), 'ends_on': days.ends_on.isoformat()}
    back = h.command('coordinator', 'workspace.create', {'name': 'As before', 'replaces_publication_id': publication, **days})['workspace']
    h.publish(h.detail(back)['workspace'])
    settled(h)
    assert h.get('staff', '/api/swaps/' + row['id'])['swap']['status'] == 'withdrawn'
    assert [len(ends(h, role)) for role in ('coordinator', 'approver')] == [1, 1]
    for role in BOTH:
        assert changes(h, role) == []
        end, = ends(h, role)
        assert REASON in end and end.endswith('The duty can be offered again.')

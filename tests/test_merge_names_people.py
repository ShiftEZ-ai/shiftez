"""Merging a private draft leaves nobody out unnamed (issue 4873): people on a session that the draft locked are merged,
people on a session it moved, closed, added or deleted are named with their day and the cause, and what the rota already
has is not counted as a change."""
from copy import deepcopy
from uuid import uuid4

import pytest

from packages.domain.workspace_merge import overlay, plan
from .test_planning_groups_drafts import REASON, integrated, edit
from .test_p2_groups import _p2_groups_pg_pool, _p2_groups_sqlite_pool, apply, fork, h, pg, preview  # noqa: F401

P1, P2 = str(uuid4()), str(uuid4())
AT = {'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}
LATER = {'start': '2026-10-04T13:00:00+02:00', 'end': '2026-10-04T17:00:00+02:00'}


def on(pid, **changes):
    return {'person_id': pid, **AT, **changes}


def content(*sessions):
    return {'workspace': {}, 'shifts': list(sessions)}


def session(sid='s', people=(), **changes):
    return {'id': sid, **AT, 'type_revision': 1, 'type_snapshot': {}, 'service_ids': [], 'participants': [on(p) if isinstance(p, str) else p for p in people], **changes}


def merged(copied, draft, rota=None, sessions=('s',)):
    """(bundles, what the rota already has) for a draft copied from `copied`, whose rota is `rota` now."""
    settled = []
    bundles = plan('draft', copied, copied, draft, rota or copied, {sid: sid for sid in sessions},
                   assignment_allowed=lambda *_: True, adjustment_allowed=lambda *_: True, settled=settled)
    return bundles, settled


def left_out(bundle):
    return bundle['kind'], bundle['facts']['causes'], bundle['facts']['people'], [s['draft_shift_id'] for s in bundle['facts']['sessions']]


@pytest.mark.parametrize('change, cause', [
    ({'locked': True}, 'locked'), ({'type_revision': 2, 'type_snapshot': {'name': 'newer'}, 'assignment_type_id': None}, 'type_version'),
    ({'attributes': {'note': 'x'}}, 'details')])
def test_people_are_merged_although_the_draft_changed_something_else_on_their_session(change, cause):
    copied = content(session())
    bundles, _ = merged(copied, content(session(people=[P1], **change)))
    person = next(b for b in bundles if b['kind'] == 'fits')
    assert person['person_id'] == P1 and person['facts']['people'] == [P1]
    [behind] = [b for b in bundles if b['kind'] != 'fits']
    assert left_out(behind) == ('out_of_scope', [cause], [], ['s'])
    result = overlay(copied, bundles, {person['id']: 'yours'})['shifts'][0]
    assert [p['person_id'] for p in result['participants']] == [P1] and not result.get('locked')


def test_many_locks_are_one_row():
    sessions = [f's{n}' for n in range(5)]
    copied = content(*(session(sid) for sid in sessions))
    [row], _ = merged(copied, content(*(session(sid, locked=True) for sid in sessions)), sessions=sessions)
    assert left_out(row) == ('out_of_scope', ['locked'], [], sessions)


@pytest.mark.parametrize('change, fields', [
    (LATER, ['times']), ({'location_id': 'elsewhere'}, ['place']), ({'assignment_type_id': 'other'}, ['duty type']),
    ({'service_ids': ['c']}, ['clinic']), ({'cancelled': True}, ['closed']), ({**LATER, 'cancelled': True}, ['times', 'closed'])])
def test_people_on_a_moved_or_closed_session_are_named_with_what_changed(change, fields):
    [row], _ = merged(content(session(people=[P1])), content(session(people=[P1, P2], **change)))
    assert left_out(row) == ('out_of_scope', ['moved'], sorted([P1, P2]), ['s'])
    assert row['facts']['fields'] == fields and row['changes'] == [] and row['allowed_choices'] == ['not_merged']


def test_added_deleted_and_vanished_sessions_are_named_with_their_people():
    copied = content(session('a', [P1]), session('gone'))
    draft = content(session('new', [P2]), session('gone', [P1]))
    bundles, _ = merged(copied, draft, content(session('a', [P1])), sessions=('a', 'gone'))
    assert {left_out(b)[3][0]: left_out(b)[1:3] for b in bundles} == {
        'new': (['added'], [P2]), 'a': (['deleted'], [P1]), 'gone': (['gone'], [P1])}
    assert {b['kind'] for b in bundles} == {'out_of_scope'}


def test_what_the_rota_already_has_is_no_change():
    both = content(session(people=[P1], locked=True))
    bundles, settled = merged(content(session()), both, deepcopy(both))
    assert bundles == [] and settled == [('s', P1)]
    # The same move made in both: the people on it are compared as usual.
    moved = content(session(people=[on(P1, **LATER)], **LATER))
    rota = content(session(**LATER))
    [row], _ = merged(content(session()), moved, rota)
    assert row['kind'] == 'input_changed' and row['person_id'] == P1
    # Deleted in both.
    assert merged(content(session()), content(), content()) == ([], [('s', None)])


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_person_on_a_session_locked_in_the_draft_reaches_the_rota(h):  # noqa: F811
    """The audit's case: assign, lock so that auto-schedule keeps it, merge. The day was empty in the rota afterwards."""
    person = h.seed['people'][0]
    workspace, shift, _ = integrated(h)
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    source = edit(h, source, local, [{'person_id': person, 'start': local['start'], 'end': local['end']}])['workspace']
    source = h.command('coordinator', 'shift.action', {'workspace_id': source['id'], 'shift_ids': [local['id']], 'action': 'lock',
                       'reason': REASON}, revision=source['revision'])['workspace']
    proposal = preview(h, source, workspace)['merge']
    fits, locks = sorted(proposal['bundles'], key=lambda b: b['kind'] != 'fits')
    assert fits['kind'] == 'fits' and fits['facts']['people'] == [person]
    assert locks['facts']['sentence'] == 'Locks' and locks['facts']['detail'] == 'Locked in your draft only. The people are merged, the lock is not.'
    assert proposal['can_apply'] and proposal['selected_bundle_ids'] == [fits['id']]
    result = apply(h, workspace, {'merge': proposal})['workspace']
    after = h.detail(result)['shifts'][0]
    assert [p['person_id'] for p in after['participants']] == [person] and not after['locked']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_person_on_a_session_moved_in_the_draft_is_named_before_the_press(h):  # noqa: F811
    person = h.seed['people'][0]
    workspace, shift, _ = integrated(h)
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    source = edit(h, source, local, [{'person_id': person, **LATER}], **LATER)['workspace']
    proposal = preview(h, source, workspace)['merge']
    [row] = proposal['bundles']
    assert row['facts']['people'] == [person] and row['facts']['fields'] == ['times']
    assert row['facts']['detail'] == 'You changed the times in your draft. The rota keeps its own; your people here are not merged.'
    assert proposal['selected_bundle_ids'] == [] and proposal['already_in_rota'] == 0
    assert apply(h, workspace, {'merge': proposal}, status=422)['error']['code'] == 'NO_MERGE_CHANGES'
    assert h.detail(workspace)['shifts'][0]['participants'] == []


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_change_the_rota_already_has_is_counted_apart(h):  # noqa: F811
    person = h.seed['people'][0]
    workspace, shift, _ = integrated(h)
    source = fork(h, workspace)
    local = h.detail(source)['shifts'][0]
    row = {'person_id': person, 'start': local['start'], 'end': local['end']}
    source = edit(h, source, local, [row])['workspace']
    workspace = edit(h, workspace, shift, [row], role='admin')['workspace']
    proposal = preview(h, source, workspace)['merge']
    assert proposal['bundles'] == [] and proposal['already_in_rota'] == 1

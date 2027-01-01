"""One reason on one saved booking, with no other edits to the session."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from tests.test_assignment_override_reason import REASON, absence, availability, changes, payload


def assigned(h):
    people = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=people)['workspace']
    shift = h.detail(w)['shifts'][0]
    return w, shift, payload(h, w, shift, people=people, override_reason=REASON)


def target(shift, pid):
    return next(p['id'] for p in shift['participants'] if p['person_id'] == pid)


def test_an_untargeted_reason_on_an_unchanged_session_is_never_lost(h):
    w, shift, value = assigned(h)
    for pid in h.seed['people'][:2]:
        availability(h, pid, 'approved_leave')
    before = changes(h, w)
    shifts = h.detail(w)['shifts']
    error = h.command('coordinator', 'shift.update', value, revision=w['revision'], status=422)['error']
    assert 'one person' in error['message']
    assert changes(h, w) == before and h.detail(w)['shifts'] == shifts


def test_edit_note_does_not_silently_excuse_anyone_or_hide_the_result(h):
    w, shift, value = assigned(h)
    value['participants'][0]['team_lead'] = True
    availability(h, h.seed['people'][0], 'approved_leave')
    saved = h.command('coordinator', 'shift.update', value, revision=w['revision'])
    assert saved['override_applied'] is False and 'No person' in saved['override_notice']
    assert changes(h, w)[-1][1] == REASON
    assert all(p['override_reason'] is None for p in h.detail(w)['shifts'][0]['participants'])


def test_reason_on_one_of_two_absent_people_is_stored_counted_audited_and_undoable(h):
    w, shift, value = assigned(h)
    other, pid = h.seed['people'][:2]
    availability(h, other, 'protected_time')
    availability(h, pid, 'approved_leave')
    w = h.lifecycle(w, 'validate')['workspace']
    path = f"/api/workspaces/{w['id']}/shifts/{shift['id']}"
    options = h.get('coordinator', path + '/rules')
    assert {p['person_id'] for p in options['people'] if p['override_allowed']} == {pid, other}
    before = changes(h, w)
    saved = h.command('coordinator', 'shift.update', dict(value, override_assignment_id=target(shift, pid)),
                      revision=w['revision'], expected_fingerprint=options['source_fingerprint'])
    assert len(changes(h, w)) == len(before) + 1
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.Assignment).where(m.Assignment.shift_id == shift['id'])))
        assert {p.person_id: p.override_reason for p in rows} == {other: None, pid: REASON}
        assert next(p.id for p in rows if p.person_id == other) == target(shift, other)
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update')).one()
        assert event.reason == REASON
        assert [(b['person_id'], b['code']) for b in event.detail['assignment_override_blockers']] == [(pid, 'UNAVAILABLE')]
    assert {f['person_id']: f['severity'] for f in saved['validation']['findings']
            if f['code'] == 'UNAVAILABLE'} == {pid: 'warning', other: 'error'}
    name = next(p['display_name'] for p in h.get('coordinator', '/api/catalogues')['people'] if p['id'] == pid)
    for url in (path + '/history', f"/api/workspaces/{w['id']}/days/2026-10-04/history"):
        entry = h.get('coordinator', url)['entries'][0]
        assert entry['reason'] == REASON
        assert entry['changes'] == [f'Reason for {name} · unavailable']
        assert 'Never disclose' not in json.dumps(entry)
        h.get('staff', url, status=403)
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Restore original booking'},
                       w['id'], saved['workspace']['revision'])['workspace']
    assert {p['person_id']: p['override_reason'] for p in h.detail(undone)['shifts'][0]['participants']} == {
        other: None, pid: None}
    assert h.get('coordinator', path + '/history')['entries'][1]['undone']


def test_a_stale_or_wrong_target_cannot_grant_an_exception_or_edit_the_session(h):
    w, shift, value = assigned(h)
    pid, other = h.seed['people'][:2]
    availability(h, pid, 'recorded_leave')
    w = h.lifecycle(w, 'validate')['workspace']
    options = h.get('coordinator', f"/api/workspaces/{w['id']}/shifts/{shift['id']}/rules")
    before = changes(h, w)
    chosen = dict(value, override_assignment_id=target(shift, pid))
    for proposed in (dict(value, override_assignment_id=m.uid()), dict(value, override_assignment_id=target(shift, other)),
                     dict(chosen, participants=value['participants'][:1]), dict(chosen, location_id=h.seed['locations'][1])):
        error = h.command('coordinator', 'shift.update', proposed, revision=w['revision'], status=422)['error']
        assert error['code'] == 'EDIT_INVALID' and error['message']
    h.command('coordinator', 'shift.update', dict(chosen, override_reason=None), revision=w['revision'], status=422)
    h.command('coordinator', 'shift.update', chosen, revision=w['revision'] - 1, status=409)
    h.command('staff', 'shift.update', chosen, revision=w['revision'], status=403)
    availability(h, pid, 'protected_time')
    stale = h.command('coordinator', 'shift.update', chosen, revision=w['revision'],
                      expected_fingerprint=options['source_fingerprint'], status=409)
    assert stale['error']['code'] == 'STALE_PREVIEW'
    assert changes(h, w) == before
    assert all(p['override_reason'] is None for p in h.detail(w)['shifts'][0]['participants'])


def test_group_editor_cannot_give_a_reason_for_a_person_from_another_group(h):
    from tests.test_planning_groups_drafts import integrated
    people = h.seed['people'][:2]
    w, shift, _ = integrated(h, people=people)
    for pid in people:
        availability(h, pid, 'approved_leave')
    w = h.lifecycle(w, 'validate', role='admin')['workspace']
    options = h.get('coordinator', f"/api/workspaces/{w['id']}/shifts/{shift['id']}/rules")
    assert {p['person_id'] for p in options['people'] if p['override_allowed']} == {people[0]}
    denied = h.command('coordinator', 'shift.update', payload(
        h, w, shift, people=people, override_reason=REASON, override_assignment_id=target(shift, people[1])),
        revision=w['revision'], status=403)
    assert denied['error']['code'] == 'GROUP_EDIT_AUTHORITY'


@pytest.mark.parametrize('kind', ['external_commitment', 'zero_limit', 'overlap', 'not_eligible', 'min_rest'])
def test_a_reason_cannot_resolve_leave_beside_a_forbidden_conflict(h, kind):
    from tests.test_assignment_override_reason import _never
    pid = h.seed['people'][0]
    w, shift, value = assigned(h)
    if kind in {'overlap', 'not_eligible', 'min_rest'}:
        w = _never(h, w, kind)
    else:
        absence(h, kind)
    availability(h, pid, 'approved_leave')
    w = h.lifecycle(w, 'validate')['workspace']
    options = h.get('coordinator', f"/api/workspaces/{w['id']}/shifts/{shift['id']}/rules")
    assert not next(p for p in options['people'] if p['person_id'] == pid)['override_allowed']
    before = changes(h, w)
    refused = h.command('coordinator', 'shift.update', dict(value, override_assignment_id=target(shift, pid)),
                        revision=w['revision'], status=422)
    assert refused['error']['code'] == 'EDIT_INVALID' and changes(h, w) == before


def test_an_exceptable_limit_can_be_resolved_on_the_saved_booking_with_a_worker(h):
    from tests.test_be18_command_latency import worker_up
    pid = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': pid}, exception=True)
    w = h.shift(h.workspace())['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    detail = h.detail(w)
    issue = next(f for f in detail['workspace']['validation']['findings'] if f['code'] == 'MAX_DUTIES')
    shift = next(row for row in detail['shifts'] if row['id'] == issue['shift_id'])
    path = f"/api/workspaces/{w['id']}/shifts/{shift['id']}"
    options = h.get('coordinator', path + '/rules')
    assert options['people'][0]['override_allowed']
    worker_up(h)
    saved = h.command('coordinator', 'shift.update', payload(
        h, w, shift, start=shift['start'], end=shift['end'], override_assignment_id=target(shift, pid),
        override_reason=REASON), revision=w['revision'], expected_fingerprint=options['source_fingerprint'])
    assert saved['validation']['scope'] == 'command_changes'
    # The partial reply holds the previous whole-rota check until the queued check replaces it.
    from apps.worker.main import process_one
    assert process_one(h.app.state.engine)
    settled = h.detail(w)['workspace']['validation']
    assert not settled.get('scope') and any(
        f['code'] == 'MAX_DUTIES' and f['severity'] == 'warning' and f['detail']['override_applied']
        for f in settled['findings'])
    assert 'duty limit' in h.get('coordinator', path + '/history')['entries'][0]['changes'][0]

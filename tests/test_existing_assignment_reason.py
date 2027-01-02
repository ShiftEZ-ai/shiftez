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


def reason_status(shift):
    return {p['person_id']: p['has_override_reason'] for p in shift['participants'] if 'has_override_reason' in p}


def test_an_untargeted_reason_on_an_unchanged_session_is_never_lost(h):
    w, shift, value = assigned(h)
    for pid in h.seed['people'][:2]:
        availability(h, pid, 'approved_leave')
    before = changes(h, w)
    shifts = h.detail(w)['shifts']
    error = h.command('coordinator', 'shift.update', value, revision=w['revision'], status=422)['error']
    assert 'one person' in error['message']
    assert changes(h, w) == before and h.detail(w)['shifts'] == shifts


def test_a_note_on_an_unchanged_session_without_a_conflict_says_that_nobody_got_an_exception(h):
    w, shift, value = assigned(h)
    command = {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': value}
    trial = h.client('coordinator').post('/api/planner/preview', json=command)
    assert trial.status_code == 200, trial.text
    saved = h.command('coordinator', 'shift.update', value, revision=w['revision'])
    for reply in (trial.json(), saved):
        assert reply['override_applied'] is False and 'No person' in reply['override_notice']
    assert trial.json()['impact']['changes'] == [] and REASON not in trial.text
    assert changes(h, w)[-1][1] == REASON
    assert all(p['override_reason'] is None for p in h.detail(w)['shifts'][0]['participants'])
    history = h.get('coordinator', f"/api/workspaces/{w['id']}/shifts/{shift['id']}/history")
    assert not any('Reason for' in text for entry in history['entries'] for text in entry['changes'])


@pytest.mark.parametrize('worker', [False, True])
def test_new_times_with_a_reason_nobody_needs_report_that_nobody_got_an_exception(h, worker):
    from tests.test_be18_command_latency import worker_up
    people = h.seed['people'][:2]
    w, shift, _ = assigned(h)
    if worker:
        worker_up(h)
    start, end = '2026-10-04T13:00:00+02:00', '2026-10-04T17:00:00+02:00'
    saved = h.command('coordinator', 'shift.update', payload(
        h, w, shift, start=start, end=end, people=people, override_reason=REASON), revision=w['revision'])
    assert saved['override_applied'] is False and 'No person' in saved['override_notice']
    [moved] = h.detail(w)['shifts']
    assert moved['start'] != shift['start'] and {p['override_reason'] for p in moved['participants']} == {None}


@pytest.mark.parametrize('worker', [False, True])
def test_a_preview_refuses_an_untargeted_reason_while_somebody_has_a_conflict(h, worker):
    from apps.worker.main import process_one
    from tests.test_planner_preview_async import enqueue
    w, _, value = assigned(h)
    availability(h, h.seed['people'][0], 'approved_leave')
    command = {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': value}
    if worker:
        queued, _ = enqueue(h, w, command=command)
        assert process_one(h.app.state.engine)
        job = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
        assert (job['status'], job['error_code']) == ('failed', 'EDIT_INVALID')
    else:
        refused = h.client('coordinator').post('/api/planner/preview', json=command)
        assert refused.status_code == 422 and 'one person' in refused.json()['error']['message']


def test_a_worker_preview_admits_the_reasoned_replacement_that_the_save_admits(h):
    """The old person was over the same limit: leaving the session gives them nothing that needs a reason."""
    from apps.worker.main import process_one
    from tests.test_planner_preview_async import enqueue
    from tests.test_replace_person_admission import (FRIDAY, MONDAY, THURSDAY, TUESDAY, WEDNESDAY, WEEKLY, replacing, rota,
                                                     save, session)
    old, new = h.seed['people'][:2]
    w, (first, *_) = rota(h, (MONDAY, [old]), (TUESDAY, [old]), (WEDNESDAY, [old]), (THURSDAY, [new]), (FRIDAY, [new]))
    h.policy(WEEKLY, exception=True)
    w = h.refresh_draft_baseline(w)
    command = replacing(w, session(h, w, first), old, new, REASON)
    queued, _ = enqueue(h, w, command=command)
    assert process_one(h.app.state.engine)
    job = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
    assert job['status'] == 'succeeded' and job['result']['override_applied'] is True
    assert REASON not in json.dumps(job['result'])
    saved = save(h, command)
    assert saved['override_applied'] is True and 'override_notice' not in saved


def test_a_reason_for_a_new_person_never_admits_a_new_conflict_of_a_colleague(h):
    from tests.test_replace_person_admission import MONDAY, TUESDAY, WEEKLY, rota, session
    new, colleague = h.seed['people'][:2]
    w, (target_id, _) = rota(h, (MONDAY, [colleague]), (TUESDAY, [colleague], 1))
    # Moving the Monday session to the second place gives the colleague a second duty there.
    h.policy(WEEKLY, {'person_id': colleague, 'location_id': h.seed['locations'][1]}, exception=True)
    availability(h, new, 'approved_leave', '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    shift = session(h, w, target_id)
    before = changes(h, w)
    value = payload(h, w, shift, start=shift['start'], end=shift['end'], people=[new, colleague], override_reason=REASON)
    refused = h.command('coordinator', 'shift.update', dict(value, location_id=h.seed['locations'][1]),
                        revision=w['revision'], status=422)['error']
    assert refused['code'] == 'PERSON_UNAVAILABLE'
    assert {(f['code'], f['person_id']) for f in refused['details']['findings']} == {('MAX_DUTIES', colleague)}
    assert changes(h, w) == before and session(h, w, target_id) == shift
    # The same reason admits the new person where the colleague gets no new conflict.
    h.command('coordinator', 'shift.update', value, revision=w['revision'])
    assert {p['person_id']: p['override_reason'] for p in session(h, w, target_id)['participants']} == {
        new: REASON, colleague: None}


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
    from apps.api.services.planner_tools import difference
    current = h.detail(w)['shifts']
    assert difference([shift], current)['changes'] == []  # General rota comparisons omit private decisions.
    preview = h.client('coordinator').post('/api/planner/preview', json={
        'kind': 'workspace.undo', 'target_id': w['id'], 'expected_revision': saved['workspace']['revision'],
        'payload': {'reason': 'Restore original booking'}})
    assert preview.status_code == 200, preview.text
    [undo] = preview.json()['impact']['changes']
    assert undo['before_id'] == shift['id'] and undo['fields'] == ['participants']
    assert reason_status(undo['before']) == {pid: True} and reason_status(undo['after']) == {pid: False}
    assert REASON not in preview.text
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


def test_group_editor_can_preview_undo_of_own_exception_on_a_mixed_session(h):
    from apps.worker.main import process_one
    from tests.test_planner_preview_async import enqueue
    from tests.test_planning_groups_drafts import integrated
    people = h.seed['people'][:2]
    w, shift, _ = integrated(h, people=people)
    availability(h, people[0], 'approved_leave')
    saved = h.command('coordinator', 'shift.update', payload(
        h, w, shift, people=people, override_reason=REASON, override_assignment_id=target(shift, people[0])),
        revision=w['revision'])['workspace']
    queued, _ = enqueue(h, saved, command={
        'kind': 'workspace.undo', 'target_id': saved['id'], 'expected_revision': saved['revision'],
        'payload': {'reason': 'Restore original booking'}})
    assert process_one(h.app.state.engine)
    job = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
    assert job['status'] == 'succeeded'
    [undo] = job['result']['impact']['changes']
    assert reason_status(undo['before']) == {people[0]: True} and reason_status(undo['after']) == {people[0]: False}
    assert REASON not in json.dumps(job['result'])
    actual = h.detail(saved)['shifts'][0]['participants']
    assert {p['person_id']: p['override_reason'] for p in actual} == {people[0]: REASON, people[1]: None}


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


def bulk_edit(w, value):
    return {'reason': 'Review the rota', 'items': [{'item_kind': 'shift.update', 'target_id': w['id'],
            'expected_revision': w['revision'], 'payload': value}]}


@pytest.mark.parametrize('targeted', [False, True])
def test_bulk_cannot_record_a_reason_only_edit_as_a_success(h, targeted):
    from tests.test_bulk import preview
    w, shift, value = assigned(h)
    pid = h.seed['people'][0]
    availability(h, pid, 'approved_leave')
    if targeted:
        value['override_assignment_id'] = target(shift, pid)
    body = bulk_edit(w, value)
    before, shifts = changes(h, w), h.detail(w)['shifts']
    trial = preview(h, 'coordinator', body)
    message = 'one session' if targeted else 'one person'
    assert trial['counts']['problem'] == 1 and trial['counts']['ready'] == 0
    issue = trial['items'][0]['issues'][0]
    assert issue['code'] == 'EDIT_INVALID' and message in issue['message']
    error = h.command('coordinator', 'bulk.apply', body, status=409)['error']
    assert error['code'] == issue['code'] and error['message'] == issue['message']
    assert changes(h, w) == before and h.detail(w)['shifts'] == shifts


def test_bulk_real_edit_keeps_audit_note_and_reports_no_exception(h):
    from tests.test_bulk import preview
    w, shift, value = assigned(h)
    availability(h, h.seed['people'][0], 'approved_leave')
    value['participants'][0]['team_lead'] = True
    body = bulk_edit(w, value)
    trial = preview(h, 'coordinator', body)
    saved = h.command('coordinator', 'bulk.apply', body, expected_fingerprint=trial['source_fingerprint'])
    for result, status in ((trial, 'ready'), (saved, 'changed')):
        assert result['counts'][status] == 1
        [edit] = result['items'][0]['results']
        assert edit['override_applied'] is False and 'No person' in edit['override_notice']
    assert changes(h, w)[-1][1] == REASON
    detail = h.detail(w)
    assert all(p['override_reason'] is None for p in detail['shifts'][0]['participants'])
    assert any(f['code'] == 'UNAVAILABLE' and f['severity'] == 'error'
               for f in detail['workspace']['validation']['findings'])


@pytest.mark.parametrize('worker', [False, True])
@pytest.mark.parametrize('targeted', [False, True])
def test_preview_distinguishes_a_session_note_from_one_assignment_exception(h, worker, targeted):
    from apps.worker.main import process_one
    from tests.test_planner_preview_async import enqueue
    w, shift, value = assigned(h)
    pid = h.seed['people'][0]
    availability(h, pid, 'approved_leave')
    if targeted:
        value['override_assignment_id'] = target(shift, pid)
    else:
        value['participants'][0]['team_lead'] = True
    command = {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': value}
    before, shifts = changes(h, w), h.detail(w)['shifts']
    if worker:
        queued, _ = enqueue(h, w, command=command)
        assert process_one(h.app.state.engine)
        job = h.get('coordinator', '/api/jobs/' + queued['job']['id'])['job']
        assert job['status'] == 'succeeded'
        result = job['result']
    else:
        response = h.client('coordinator').post('/api/planner/preview', json=command)
        assert response.status_code == 200, response.text
        result = response.json()
    impact = result['impact']
    assert impact['counts']['changed'] == 1 and impact['unchanged'] == 0
    [edit] = impact['changes']
    assert edit['before_id'] == edit['after_id'] == shift['id'] and edit['fields'] == ['participants']
    assert result['override_applied'] is targeted
    if targeted:
        assert 'override_notice' not in result
        assert reason_status(edit['before']) == {pid: False} and reason_status(edit['after']) == {pid: True}
    else:
        assert 'No person' in result['override_notice']
    assert [(f['person_id'], f['severity']) for f in result['validation']['findings']
            if f['code'] == 'UNAVAILABLE'] == [(pid, 'warning' if targeted else 'error')]
    assert REASON not in json.dumps(result) and 'Never disclose' not in json.dumps(result)
    assert changes(h, w) == before and h.detail(w)['shifts'] == shifts

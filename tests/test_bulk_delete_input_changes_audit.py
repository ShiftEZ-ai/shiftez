"""Regression tests proving Core SQL bulk removals record input_changes audit references (#4152)."""
import uuid

from sqlalchemy import select

from apps.api import input_changes, models as m
from apps.api.db import transaction
from tests.test_series_reconciliation import amend_template, edit as edit_shift, materialise, reconcile, template


def _latest_audit_changes(h, action, *, department_id=None):
    dept_id = department_id or h.seed['department_id']
    with transaction(h.app.state.engine) as db:
        event = db.scalar(
            select(m.AuditEvent)
            .where(m.AuditEvent.department_id == dept_id, m.AuditEvent.action == action)
            .order_by(m.AuditEvent.seq.desc())
            .limit(1)
        )
        assert event is not None, f'No audit event recorded for {action}'
        changes = event.detail.get('input_changes')
        assert isinstance(changes, list)
        return changes


def _assert_sanitized_unique(changes):
    seen = set()
    for ref in changes:
        assert set(ref.keys()) == {'kind', 'id', 'revision'}, f'Unexpected keys in input_changes ref: {ref}'
        assert isinstance(ref['kind'], str) and ref['kind']
        assert isinstance(ref['id'], str) and ref['id']
        assert ref['revision'] is None or isinstance(ref['revision'], int)
        key = (ref['kind'], ref['id'])
        assert key not in seen, f'Duplicate input_changes ref: {key}'
        seen.add(key)


def _ref_map(changes):
    _assert_sanitized_unique(changes)
    return {(ref['kind'], ref['id']): ref['revision'] for ref in changes}


def test_shift_action_unassign_records_deleted_assignment_refs(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, people=[p0, p1])['workspace']
    shift = h.detail(w)['shifts'][0]
    expected_assignments = {p['id']: p['revision'] for p in shift['participants']}
    assert len(expected_assignments) == 2

    h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [shift['id']],
        'action': 'unassign', 'reason': 'Clear all shift participants for audit test',
    }, revision=w['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'shift.action'))
    for aid, rev in expected_assignments.items():
        assert refs.get(('assignments', aid)) == rev


def test_shift_action_release_unavailable_records_only_removed_assignment_refs(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p0, p1])['workspace']
    shift = h.detail(w)['shifts'][0]
    by_person = {p['person_id']: p for p in shift['participants']}

    h.command('coordinator', 'availability.record', {
        'person_id': p0, 'kind': 'recorded_leave',
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-06T00:00:00+02:00',
        'private_reason': 'Synthetic leave for release_unavailable audit test',
    })

    h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [shift['id']],
        'action': 'release_unavailable', 'reason': 'Release absent participant for audit test',
    }, revision=w['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'shift.action'))
    assert refs.get(('assignments', by_person[p0]['id'])) == by_person[p0]['revision']
    assert ('assignments', by_person[p1]['id']) not in refs


def test_shift_action_remove_records_deleted_assignment_and_shift_refs(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, people=[p0, p1])['workspace']
    shift = h.detail(w)['shifts'][0]
    expected_assignments = {p['id']: p['revision'] for p in shift['participants']}

    h.command('coordinator', 'shift.action', {
        'workspace_id': w['id'], 'shift_ids': [shift['id']],
        'action': 'remove', 'reason': 'Remove shift for audit test',
    }, revision=w['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'shift.action'))
    assert refs.get(('shifts', shift['id'])) == shift['revision']
    for aid, rev in expected_assignments.items():
        assert refs.get(('assignments', aid)) == rev
    assert all(kind != 'shift_services' for kind, _ in refs)


def test_shift_update_replacement_records_replaced_assignment_refs(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, people=[p0])['workspace']
    shift = h.detail(w)['shifts'][0]
    old_assignment = shift['participants'][0]

    w = edit_shift(h, w, shift, participants=[{
        'person_id': p1, 'start': shift['start'], 'end': shift['end'],
        'participation': 'staff', 'overtime': False,
    }])
    updated_shift = h.detail(w)['shifts'][0]
    new_assignment = updated_shift['participants'][0]

    refs = _ref_map(_latest_audit_changes(h, 'shift.update'))
    assert refs.get(('assignments', old_assignment['id'])) == old_assignment['revision']
    assert ('assignments', new_assignment['id']) in refs
    assert ('shifts', shift['id']) in refs


def test_workspace_undo_and_redo_record_bulk_deleted_shift_and_assignment_refs(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, people=[p0])['workspace']
    added_shift = h.detail(w)['shifts'][0]
    added_assignment = added_shift['participants'][0]

    # Undo of shift.create bulk-deletes the added shift and its assignment.
    undone = h.command('coordinator', 'workspace.undo', {
        'reason': 'Undo added shift for audit test',
    }, target=w['id'], revision=w['revision'])['workspace']
    undo_refs = _ref_map(_latest_audit_changes(h, 'workspace.undo'))
    assert undo_refs.get(('shifts', added_shift['id'])) == added_shift['revision']
    assert undo_refs.get(('assignments', added_assignment['id'])) == added_assignment['revision']

    # Redo restores it; then edit participant and undo again so both bulk-delete and ORM re-add touch the same shift id.
    redone = h.command('coordinator', 'workspace.redo', {
        'reason': 'Redo added shift for audit test',
    }, target=undone['id'], revision=undone['revision'])['workspace']
    restored_shift = h.detail(redone)['shifts'][0]
    edited = edit_shift(h, redone, restored_shift, participants=[{
        'person_id': p1, 'start': restored_shift['start'], 'end': restored_shift['end'],
        'participation': 'staff', 'overtime': False,
    }])
    edited_shift = h.detail(edited)['shifts'][0]
    replaced_assignment = edited_shift['participants'][0]

    h.command('coordinator', 'workspace.undo', {
        'reason': 'Undo participant edit for audit test',
    }, target=edited['id'], revision=edited['revision'])
    second_undo_refs = _ref_map(_latest_audit_changes(h, 'workspace.undo'))
    assert second_undo_refs.get(('assignments', replaced_assignment['id'])) == replaced_assignment['revision']
    assert ('shifts', edited_shift['id']) in second_undo_refs


def test_series_reconcile_records_bulk_deleted_assignments_and_orm_deleted_shifts(h):
    series = template(h, days=(0, 2))
    w = materialise(h, series)
    shifts = h.detail(w)['shifts']
    # Assign a person to the Wednesday occurrence that will be dropped when template drops weekday 2.
    wednesday = next(sh for sh in shifts if sh['occurrence_on'] and sh['start'].startswith('2026-10-07'))
    p0 = h.seed['people'][0]
    w = edit_shift(h, w, wednesday, participants=[{
        'person_id': p0, 'start': wednesday['start'], 'end': wednesday['end'],
        'participation': 'staff', 'overtime': False,
    }])
    wednesday = next(sh for sh in h.detail(w)['shifts'] if sh['id'] == wednesday['id'])
    dropped_assignment = wednesday['participants'][0]

    series = amend_template(h, series, days=[{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}])
    reconcile(h, w, series, replace_modified=True)

    refs = _ref_map(_latest_audit_changes(h, 'series.reconcile'))
    assert refs.get(('assignments', dropped_assignment['id'])) == dropped_assignment['revision']
    assert refs.get(('shifts', wednesday['id'])) == wednesday['revision']


def test_workspace_delete_draft_records_deleted_shift_and_assignment_refs(h):
    # Create a legacy draft without a workspace baseline so workspace.delete_draft executes _delete_draft_data.
    p0 = h.seed['people'][0]
    with transaction(h.app.state.engine, write=True) as db:
        ws = m.Workspace(
            department_id=h.seed['department_id'],
            created_by=h.seed['identities']['coordinator'],
            last_edited_by=h.seed['identities']['coordinator'],
            name='Legacy draft for delete audit test',
            starts_on=m.date(2026, 10, 5),
            ends_on=m.date(2026, 10, 12),
        )
        db.add(ws)
        db.flush()
        shift = m.Shift(
            workspace_id=ws.id,
            assignment_type_id=h.seed['type'],
            type_revision=1,
            type_snapshot={},
            location_id=h.seed['locations'][0],
            start=m.now(),
            end=m.now(),
        )
        db.add(shift)
        db.flush()
        assignment = m.Assignment(
            shift_id=shift.id,
            person_id=p0,
            start=shift.start,
            end=shift.end,
        )
        db.add(assignment)
        db.flush()
        ws_id, ws_rev = ws.id, ws.revision
        shift_id, shift_rev = shift.id, shift.revision
        assignment_id, assignment_rev = assignment.id, assignment.revision

    result = h.command('coordinator', 'workspace.delete_draft', {
        'reason': 'Delete unused draft for audit test',
    }, target=ws_id, revision=ws_rev)
    assert result.get('deleted') is True

    refs = _ref_map(_latest_audit_changes(h, 'workspace.delete_draft'))
    assert refs.get(('shifts', shift_id)) == shift_rev
    assert refs.get(('assignments', assignment_id)) == assignment_rev


def test_published_change_removal_records_deleted_assignment_ref(h):
    w = h.workspace()
    p0 = h.seed['people'][0]
    w = h.shift(w, people=[p0])['workspace']
    pub = h.publish(w)['publication_id']
    issued_shift = h.get('coordinator', f'/api/publications/{pub}')['snapshot']['shifts'][0]

    # Prepare the change list workspace so we can inspect the exact draft Assignment row being removed.
    prepared = h.command('coordinator', 'publication.changes.prepare', {
        'reason': 'Prepare change list for audit test',
    }, target=pub)
    draft_shift = prepared['shifts'][0]
    draft_assignment = draft_shift['participants'][0]

    h.command('coordinator', 'publication.change', {
        'kind': 'absence',
        'shift_id': issued_shift['id'],
        'assignment_id': issued_shift['participants'][0]['id'],
        'absence_reason': 'sick',
        'reason': 'Record absence removing published assignment',
    }, target=pub, revision=prepared['workspace']['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'publication.change'))
    assert refs.get(('assignments', draft_assignment['id'])) == draft_assignment['revision']


def test_bulk_delete_matches_orm_delete_shape_deduplicates_and_skips_when_untracked(h):
    w = h.workspace()
    p0, p1 = h.seed['people'][:2]
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p0])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[p1])['workspace']
    s0, s1 = h.detail(w)['shifts']
    a0, a1 = s0['participants'][0], s1['participants'][0]

    # Untracked session must not populate _input_changes.
    with transaction(h.app.state.engine, write=True) as db:
        assert input_changes.bulk_delete(db, m.Assignment, m.Assignment.id == a0['id']) is None
        assert '_input_changes' not in db.info

    # Tracked session: ORM delete and bulk_delete produce identical ref shapes, with zero duplicates
    # even when the same row is touched by ORM and then bulk-deleted in the same transaction.
    with transaction(h.app.state.engine, write=True) as db:
        db.info['_track_input_changes'] = True
        row_a1 = db.get(m.Assignment, a1['id'])
        row_a1.fixed = not row_a1.fixed
        db.flush()  # ORM before_flush records ('assignments', a1['id'])
        assert input_changes.bulk_delete(db, m.Assignment, m.Assignment.id == a1['id']) is None
        orm_shift = db.get(m.Shift, s0['id'])
        db.delete(orm_shift)
        db.flush()
        refs = list(db.info['_input_changes'].values())
        _assert_sanitized_unique(refs)
        by_key = {(r['kind'], r['id']): r for r in refs}
        assert by_key['assignments', a1['id']] == {'kind': 'assignments', 'id': a1['id'], 'revision': a1['revision']}
        assert by_key['shifts', s0['id']] == {'kind': 'shifts', 'id': s0['id'], 'revision': s0['revision']}


def test_bulk_delete_audit_refs_preserve_organisation_isolation(h):
    w_a = h.workspace()
    w_a = h.shift(w_a, people=[h.seed['people'][0]])['workspace']
    shift_a = h.detail(w_a)['shifts'][0]
    assignment_a = shift_a['participants'][0]

    # Create a second organisation/department with its own shift and assignment.
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Other Org ' + uuid.uuid4().hex[:6], timezone='UTC', week_start=0)
        db.add(other_org)
        db.flush()
        other_dept = m.Department(organisation_id=other_org.id, name='Other Dept')
        db.add(other_dept)
        db.flush()
        other_person = m.Person(organisation_id=other_org.id, display_name='Other Person')
        other_loc_type = m.LocationType(department_id=other_dept.id, name='Other Room Type', starts_on=m.date(2026, 1, 1))
        other_type = m.AssignmentType(
            department_id=other_dept.id, name='Other Duty', definition={}, starts_on=m.date(2026, 1, 1),
        )
        db.add_all([other_person, other_loc_type, other_type])
        db.flush()
        other_loc = m.Location(
            department_id=other_dept.id, location_type_id=other_loc_type.id,
            name='Other Room', starts_on=m.date(2026, 1, 1),
        )
        db.add(other_loc)
        db.flush()
        other_ws = m.Workspace(
            department_id=other_dept.id, created_by=h.seed['identities']['coordinator'],
            last_edited_by=h.seed['identities']['coordinator'],
            name='Other Rota', starts_on=m.date(2026, 10, 5), ends_on=m.date(2026, 10, 12),
        )
        db.add(other_ws)
        db.flush()
        other_shift = m.Shift(
            workspace_id=other_ws.id, assignment_type_id=other_type.id, type_revision=1, type_snapshot={},
            location_id=other_loc.id, start=m.now(), end=m.now(),
        )
        db.add(other_shift)
        db.flush()
        other_assignment = m.Assignment(
            shift_id=other_shift.id, person_id=other_person.id,
            start=other_shift.start, end=other_shift.end,
        )
        db.add(other_assignment)
        db.flush()
        other_shift_id, other_assignment_id, other_dept_id = other_shift.id, other_assignment.id, other_dept.id

    h.command('coordinator', 'shift.action', {
        'workspace_id': w_a['id'], 'shift_ids': [shift_a['id']],
        'action': 'remove', 'reason': 'Tenant A remove shift audit test',
    }, revision=w_a['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'shift.action'))
    assert ('shifts', shift_a['id']) in refs
    assert ('assignments', assignment_a['id']) in refs
    assert ('shifts', other_shift_id) not in refs
    assert ('assignments', other_assignment_id) not in refs

    with transaction(h.app.state.engine) as db:
        other_events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.department_id == other_dept_id)).all()
        assert other_events == []

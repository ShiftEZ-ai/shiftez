"""The audit's input_changes names every changed scheduling input, on SQLite and PostgreSQL alike (#4152, #4434).

SQLite reads times back without a zone, so an unchanged time looks edited there and can hide a missing reference.
"""
import uuid

import pytest
from sqlalchemy import select

from apps.api import input_changes, models as m
from apps.api.db import transaction
from tests.test_generation_apply_scale import completed_proposal
from tests.test_series_reconciliation import amend_template, edit as edit_shift, materialise, reconcile, template

pytestmark = pytest.mark.parametrize(
    'h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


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


@pytest.mark.parametrize('walked', [(1, 2), (2, 1)], ids=['newest last', 'newest first'])
def test_two_history_rows_of_one_record_in_one_flush_name_its_newest_revision(h, monkeypatch, walked):
    """A batch that edits one person twice adds both revisions at once, and a set gives them back in any order."""
    ident = h.seed['people'][0]
    # A set of small whole numbers is walked in ascending order, so this fixes the order of the two rows.
    monkeypatch.setattr(m.DefinitionHistory, '__hash__', lambda row: walked.index(row.snapshot['step']))
    with transaction(h.app.state.engine, write=True) as db:
        db.info['_track_input_changes'] = True
        revision = db.get(m.Person, ident).revision
        rows = [m.DefinitionHistory(
            department_id=h.seed['department_id'], kind='people', object_id=ident, object_revision=revision + step,
            snapshot={'step': step}, actor_id=h.seed['identities']['coordinator'], reason='Synthetic batch') for step in walked]
        assert [row.snapshot['step'] for row in set(rows)] == list(walked)
        db.add_all(rows)
        db.flush()
        assert list(db.info['_input_changes'].values()) == [{'kind': 'people', 'id': ident, 'revision': revision + 2}]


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


def _expected(before, after):
    """The references of the sessions and seats that differ between two readings of the same draft."""
    refs = {}
    for old, new in zip(before, after, strict=True):
        assert old['id'] == new['id']
        if old != new:
            refs['shifts', new['id']] = new['revision']
    old_seats, new_seats = ({p['id']: (shift['id'], p) for shift in shifts for p in shift['participants']}
                            for shifts in (before, after))
    for ident in old_seats.keys() | new_seats.keys():
        if old_seats.get(ident) != new_seats.get(ident):
            # A new seat is recorded before the flush that gives it its first revision.
            refs['assignments', ident] = (new_seats.get(ident) or old_seats[ident])[1]['revision'] if ident in old_seats else None
    return refs


def _replace_person(h, w, first, second):
    edit_shift(h, w, first, participants=[{
        'person_id': h.seed['people'][2], 'start': first['start'], 'end': first['end']}])
    return 'shift.update', {first['id']}


def _change_services(h, w, first, second):
    edit_shift(h, w, first, service_ids=[h.seed['services'][1]])
    return 'shift.update', {first['id']}


def _shift_action(action):
    def run(h, w, first, second):
        h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [first['id']],
            'action': action, 'reason': 'Clear a session for the audit test'}, revision=w['revision'])
        return 'shift.action', {first['id']}
    return run


def _move(h, w, first, second):
    h.command('coordinator', 'draft.move', {'workspace_id': w['id'], 'assignment_id': first['participants'][0]['id'],
        'target_shift_id': second['id'], 'reason': 'Move between same-time sessions'}, revision=w['revision'])
    return 'draft.move', {first['id'], second['id']}


def _swap(h, w, first, second):
    h.command('coordinator', 'draft.swap', {'workspace_id': w['id'],
        'first_assignment_id': first['participants'][0]['id'], 'second_assignment_id': second['participants'][0]['id'],
        'reason': 'Exchange people for the audit test'}, revision=w['revision'])
    return 'draft.swap', {first['id'], second['id']}


@pytest.mark.parametrize('change', [
    pytest.param(_replace_person, id='replace_person'),
    pytest.param(_change_services, id='services_only'),
    pytest.param(_shift_action('unassign'), id='unassign'),
    pytest.param(_shift_action('release_unavailable'), id='release_unavailable'),
    pytest.param(_move, id='move'),
    pytest.param(_swap, id='swap'),
])
def test_session_edit_with_unchanged_times_records_and_attributes_every_changed_input(h, change, request):
    p0, p1 = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[p0])['workspace']
    w = h.shift(w, people=[] if change is _move else [p1], location=1)['workspace']
    if 'release_unavailable' in request.node.callspec.id:
        h.command('coordinator', 'availability.record', {
            'person_id': p0, 'kind': 'recorded_leave', 'start': '2026-10-04T00:00:00+02:00',
            'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Synthetic leave for audit test'})
    job = completed_proposal(h, w, [])
    before = h.detail(w)['shifts']
    first = next(sh for sh in before if [p['person_id'] for p in sh['participants']] == [p0])
    second = next(sh for sh in before if sh is not first)

    action, sessions = change(h, h.detail(w)['workspace'], first, second)

    after = h.detail(w)['shifts']
    expected = _expected(sorted(before, key=lambda sh: sh['id']), sorted(after, key=lambda sh: sh['id']))
    assert {ident for kind, ident in expected if kind == 'shifts'} == sessions
    assert _ref_map(_latest_audit_changes(h, action)) == expected
    # A services-only edit keeps its seat; every other edit here also changes one.
    assert any(kind == 'assignments' for kind, _ in expected) is (change is not _change_services)
    revisions = {sh['id']: sh['revision'] for sh in before}
    assert all(sh['revision'] == revisions[sh['id']] + (sh['id'] in sessions and change is not _swap) for sh in after)

    body = h.get('coordinator', f"/api/jobs/{job['id']}/input-changes")
    rows = [row for row in body['changes'] if row['kind'] == 'shifts']
    assert {row['id'] for row in rows} == sessions
    assert all(row['attribution_complete'] is True and row['actor']['id'] == h.seed['identities']['coordinator']
               for row in rows)


def test_generation_apply_records_a_plain_session(h):
    p0 = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[])['workspace']
    shift, = h.detail(w)['shifts']
    assert shift['series_id'] is None
    job = completed_proposal(h, w, [{'shift_id': shift['id'], 'participant': {
        'person_id': p0, 'start': shift['start'], 'end': shift['end']}}])

    h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'reason': 'Apply a proposal for the audit test'}, revision=h.detail(w)['workspace']['revision'])

    after, = h.detail(w)['shifts']
    assert [p['person_id'] for p in after['participants']] == [p0]
    refs = _ref_map(_latest_audit_changes(h, 'generation.apply'))
    assert refs['shifts', shift['id']] == after['revision'] == shift['revision'] + 1
    body = h.get('coordinator', f"/api/jobs/{job['id']}/input-changes")
    row, = [row for row in body['changes'] if row['kind'] == 'shifts']
    assert row['attribution_complete'] is True and row['actor']['id'] == h.seed['identities']['coordinator']


def test_leave_type_only_edit_records_and_attributes_the_availability(h):
    types = h.get('admin', '/api/catalogues')['leave_types']
    entry = h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave', 'leave_type_id': types[0]['id'],
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-06T00:00:00+02:00',
        'private_reason': 'Synthetic leave for audit test',
    })['record']
    other = next(t for t in types if t['id'] != entry['leave_type_id']
                 and t['counts_as_unavailable'] == entry['counts_as_unavailable'])
    w = h.shift(h.workspace(), people=[])['workspace']
    job = completed_proposal(h, w, [])

    h.command('coordinator', 'availability.update', {'leave_type_id': other['id'], 'reason': 'Correct the leave type'},
              target=entry['id'], revision=entry['revision'])

    refs = _ref_map(_latest_audit_changes(h, 'availability.update'))
    assert refs['availability', entry['id']] == entry['revision'] + 1
    body = h.get('coordinator', f"/api/jobs/{job['id']}/input-changes")
    row, = body['changes']
    assert (row['kind'], row['id']) == ('rotation_leave_availability', entry['id'])
    assert (row['before']['leave_type_id'], row['after']['leave_type_id']) == (entry['leave_type_id'], other['id'])
    assert row['actor']['id'] == h.seed['identities']['coordinator']
    assert row['attribution_complete'] is True and body['attribution_complete'] is True


@pytest.mark.parametrize('source,recorded', [
    ('rotation_leave_availability', 'availability'), ('types', 'assignment_types'),
    ('_duty_capabilities', 'capabilities'), ('_duty_categories', 'categories'), ('_duty_programmes', 'programmes')])
def test_sources_named_differently_by_the_audit_find_their_actor(h, source, recorded):
    ident, actor = uuid.uuid4().hex, h.seed['identities']['coordinator']

    def side(active):
        return {'input_manifest': {'sources': {f'{source}:{ident}': {
            'kind': source, 'id': ident, 'source_id': ident, 'hash': str(active),
            'facts': {'id': ident, 'active': active}}}}}

    with transaction(h.app.state.engine, write=True) as db:
        since = input_changes.watermark(db, h.seed['department_id'])
        frozen, current = side(True), side(False)
        before, = input_changes.changed_facts(db, frozen, current, h.seed['department_id'], since)
        assert before['actor'] is None and before['attribution_complete'] is False
        # Stored references keep the audit's own name, as written by earlier versions.
        db.add(m.AuditEvent(department_id=h.seed['department_id'], actor_id=actor, action='catalogue.update',
                            target_id=ident, reason='Synthetic edit', correlation_id=ident,
                            detail={'input_changes': [{'kind': recorded, 'id': ident, 'revision': 2}]}))
        db.flush()
        row, = input_changes.changed_facts(db, frozen, current, h.seed['department_id'], since)
        assert row['kind'] == source and row['actor']['id'] == actor and row['attribution_complete'] is True


def test_display_only_edits_record_no_scheduling_change(h):
    p0 = h.seed['people'][0]
    w = h.shift(h.workspace(), people=[p0])['workspace']
    shift, = h.detail(w)['shifts']
    absence = h.command('coordinator', 'availability.record', {
        'person_id': p0, 'kind': 'recorded_leave', 'start': '2026-10-08T00:00:00+02:00',
        'end': '2026-10-09T00:00:00+02:00', 'private_reason': 'Synthetic leave for audit test',
    })['record']
    with transaction(h.app.state.engine, write=True) as db:
        db.info['_track_input_changes'] = True
        db.get(m.Shift, shift['id']).cancellation_reason = 'Display note'
        db.get(m.Assignment, shift['participants'][0]['id']).override_reason = 'Display note'
        for model, ident, field in ((m.Availability, absence['id'], 'private_reason'), (m.Person, p0, 'display_name')):
            row = db.get(model, ident)
            setattr(row, field, 'Display note')
            row.revision += 1  # Only a session's revision is part of its scheduling input.
        db.flush()
        input_changes.record_bulk_changes(db, updated=[(db.get(m.Shift, shift['id']), ('cancellation_reason',), 9)])
        assert db.info['_input_changes'] == {}


def test_location_closure_mutations_record_and_attribute_input_changes(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    location_id = h.seed['locations'][0]
    base = {'location_id': location_id, 'start': '2026-10-05T08:00:00+02:00',
            'end': '2026-10-05T12:00:00+02:00', 'reason': 'Synthetic closure for audit test'}

    job_create = completed_proposal(h, w, [])
    created = h.command('coordinator', 'closure.create', base)['record']
    create_refs = _ref_map(_latest_audit_changes(h, 'closure.create'))
    assert ('closures', created['id']) in create_refs
    body = h.get('coordinator', f"/api/jobs/{job_create['id']}/input-changes")
    row, = [item for item in body['changes'] if item['kind'] == 'closures']
    assert (row['id'], row['change']) == (created['id'], 'added')
    assert row['actor']['id'] == h.seed['identities']['coordinator']
    assert row['attribution_complete'] is True and body['attribution_complete'] is True

    job_update = completed_proposal(h, w, [])
    updated = h.command('admin', 'closure.update', {**base, 'end': '2026-10-05T14:00:00+02:00'},
                        target=created['id'], revision=created['revision'])['record']
    update_refs = _ref_map(_latest_audit_changes(h, 'closure.update'))
    assert update_refs.get(('closures', created['id'])) == updated['revision']
    body = h.get('coordinator', f"/api/jobs/{job_update['id']}/input-changes")
    row, = [item for item in body['changes'] if item['kind'] == 'closures']
    assert (row['id'], row['change']) == (created['id'], 'changed')
    assert row['actor']['id'] == h.seed['identities']['admin']
    assert row['attribution_complete'] is True and body['attribution_complete'] is True

    job_remove = completed_proposal(h, w, [])
    h.command('coordinator', 'closure.remove', {'reason': 'Reopen room for audit test'},
              target=created['id'], revision=updated['revision'])
    remove_refs = _ref_map(_latest_audit_changes(h, 'closure.remove'))
    assert remove_refs.get(('closures', created['id'])) == updated['revision']
    body = h.get('coordinator', f"/api/jobs/{job_remove['id']}/input-changes")
    row, = [item for item in body['changes'] if item['kind'] == 'closures']
    assert (row['id'], row['change']) == (created['id'], 'removed')
    assert row['actor']['id'] == h.seed['identities']['coordinator']
    assert row['attribution_complete'] is True and body['attribution_complete'] is True


def test_tag_membership_edits_record_tag_id_and_attribute_input_changes(h):
    p0, p1 = h.seed['people'][:2]
    tag = h.command('admin', 'catalogue.create', {
        'catalogue': 'tags', 'value': {'name': 'Synthetic audit tag', 'labels': ['people', 'services']},
        'reason': 'Create synthetic tag for audit test',
    })['record']
    w = h.shift(h.workspace(), people=[])['workspace']
    person = next(row for row in h.get('admin', '/api/catalogues?include=people')['people'] if row['id'] == p0)

    # Person-side tag add (tags.sync_person -> add_member without modifying m.Tag).
    job_add = completed_proposal(h, w, [])
    person = h.command('admin', 'catalogue.update', {
        'catalogue': 'people',
        'value': {'display_name': person['display_name'], 'tags': [*(person.get('tags') or []), tag['name']]},
        'reason': 'Add person to tag for audit test',
    }, target=p0, revision=person['revision'])['record']
    add_refs = _ref_map(_latest_audit_changes(h, 'catalogue.update'))
    assert ('tags', tag['id']) in add_refs
    assert any(kind == 'tag_members' for kind, _ in add_refs)
    body = h.get('coordinator', f"/api/jobs/{job_add['id']}/input-changes")
    tag_row, = [item for item in body['changes'] if item['kind'] == 'tags' and item['id'] == tag['id']]
    assert tag_row['actor']['id'] == h.seed['identities']['admin']
    assert tag_row['attribution_complete'] is True and body['attribution_complete'] is True

    # Person-side tag remove (tags.sync_person -> remove_member without modifying m.Tag).
    job_remove = completed_proposal(h, w, [])
    person = h.command('admin', 'catalogue.update', {
        'catalogue': 'people',
        'value': {'display_name': person['display_name'],
                  'tags': [name for name in person.get('tags') or [] if name != tag['name']]},
        'reason': 'Remove person from tag for audit test',
    }, target=p0, revision=person['revision'])['record']
    remove_refs = _ref_map(_latest_audit_changes(h, 'catalogue.update'))
    assert ('tags', tag['id']) in remove_refs
    assert any(kind == 'tag_members' for kind, _ in remove_refs)
    body = h.get('coordinator', f"/api/jobs/{job_remove['id']}/input-changes")
    tag_row, = [item for item in body['changes'] if item['kind'] == 'tags' and item['id'] == tag['id']]
    assert tag_row['actor']['id'] == h.seed['identities']['admin']
    assert tag_row['attribution_complete'] is True and body['attribution_complete'] is True

    # Tag-side membership edit (tag.members) preserves the concrete tag revision alongside tag_members.
    job_member = completed_proposal(h, w, [])
    updated_tag = h.command('coordinator', 'tag.members', {
        'add': [{'kind': 'people', 'id': p1}], 'remove': [],
        'reason': 'Add person to tag for audit test',
    }, target=tag['id'], revision=tag['revision'])['record']
    member_refs = _ref_map(_latest_audit_changes(h, 'tag.members'))
    assert member_refs.get(('tags', tag['id'])) == updated_tag['revision']
    assert any(kind == 'tag_members' for kind, _ in member_refs)
    body = h.get('coordinator', f"/api/jobs/{job_member['id']}/input-changes")
    tag_row, = [item for item in body['changes'] if item['kind'] == 'tags' and item['id'] == tag['id']]
    assert tag_row['actor']['id'] == h.seed['identities']['coordinator']
    assert tag_row['attribution_complete'] is True and body['attribution_complete'] is True


def test_bulk_delete_and_record_bulk_changes_cover_closures_and_tag_members(h):
    tag = h.command('admin', 'catalogue.create', {
        'catalogue': 'tags', 'value': {'name': 'Synthetic bulk tag', 'labels': ['services']},
        'reason': 'Create synthetic tag for bulk audit test',
    })['record']
    h.command('coordinator', 'tag.members', {
        'add': [{'kind': 'services', 'id': h.seed['services'][0]}], 'remove': [],
        'reason': 'Add service for bulk audit test',
    }, target=tag['id'], revision=tag['revision'])
    closure = h.command('coordinator', 'closure.create', {
        'location_id': h.seed['locations'][0], 'start': '2026-10-05T08:00:00+02:00',
        'end': '2026-10-05T12:00:00+02:00', 'reason': 'Synthetic closure for bulk audit test',
    })['record']

    with transaction(h.app.state.engine, write=True) as db:
        member = db.scalar(select(m.TagMember).where(m.TagMember.tag_id == tag['id']))
        assert member is not None
        member_id, member_rev = member.id, member.revision
        db.info['_track_input_changes'] = True
        input_changes.bulk_delete(db, m.LocationClosure, m.LocationClosure.id == closure['id'])
        input_changes.bulk_delete(db, m.TagMember, m.TagMember.id == member_id)
        refs = _ref_map(list(db.info['_input_changes'].values()))
        assert refs.get(('closures', closure['id'])) == closure['revision']
        assert refs.get(('tag_members', member_id)) == member_rev
        assert ('tags', tag['id']) in refs

    with transaction(h.app.state.engine, write=True) as db:
        db.info['_track_input_changes'] = True
        db.info['_input_changes'] = {('tags', tag['id']): {'kind': 'tags', 'id': tag['id'], 'revision': 7}}
        synthetic_member = m.TagMember(id=uuid.uuid4().hex, revision=2, department_id=h.seed['department_id'],
                                       tag_id=tag['id'], kind='services', member_id=h.seed['services'][0])
        synthetic_closure = m.LocationClosure(id=uuid.uuid4().hex, revision=3, department_id=h.seed['department_id'],
                                              location_id=h.seed['locations'][0], start=m.now(), end=m.now(),
                                              reason='Synthetic')
        input_changes.record_bulk_changes(db, deleted=(synthetic_member, synthetic_closure))
        refs = _ref_map(list(db.info['_input_changes'].values()))
        assert refs.get(('closures', synthetic_closure.id)) == 3
        assert refs.get(('tag_members', synthetic_member.id)) == 2
        assert refs.get(('tags', tag['id'])) == 7

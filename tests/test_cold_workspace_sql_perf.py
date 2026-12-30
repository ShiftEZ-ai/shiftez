"""Cold workspace read SQL budgets and exact projection parity (Wave 2 / Lane 11)."""
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import workspace_detail
from tests.test_backend_scale import scale_department


def _count_selects(engine, fn):
    statements = []

    def before(_conn, _cursor, statement, _parameters, _context, _many):
        sql = ' '.join(statement.split())
        if sql.upper().startswith('SELECT'):
            statements.append(sql)

    event.listen(engine, 'before_cursor_execute', before)
    try:
        result = fn()
    finally:
        event.remove(engine, 'before_cursor_execute', before)
    return result, statements


@pytest.fixture(scope='module')
def cold_scale_workspace(scale_harness):
    h = scale_harness()
    w, _, _, _ = scale_department(h)
    h.client('coordinator')
    return h, w


def test_cold_workspace_read_sql_budgets_and_parity(cold_scale_workspace):
    """Cold workspace detail, compact, windowed parts, and inputs stay under tight SQL budgets with exact parity."""
    h, w = cold_scale_workspace
    wid = w['id']
    client = h.client('coordinator')
    engine = h.app.state.engine

    # 1. Cold full (stale/unchecked check, no read projections): canonical snapshot is built once and reused
    #    by project_series_shifts and project_draft_type_labels with zero duplicate catalogue/shift scans.
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))
    cold_resp, cold_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}', headers={'accept-encoding': 'identity'}))
    assert cold_resp.status_code == 200
    assert len(cold_sql) <= 36, f'Cold unchecked full SELECT count regressed: {len(cold_sql)}'
    assert not any('SELECT DISTINCT shifts.' in s for s in cold_sql), 'Redundant _draft_catalogue_refs scan'
    assert not any('SELECT DISTINCT shift_services.' in s for s in cold_sql), 'Redundant shift_services ref scan'
    assert not any(s.startswith('SELECT availability_patterns.') for s in cold_sql), 'Redundant overlap availability_patterns scan'
    assert not any(s.startswith('SELECT rotations.') for s in cold_sql), 'Redundant standalone rotations scan'
    assert not any('SELECT assignment_types.id, assignment_types.name' in s for s in cold_sql), 'Redundant live type label scan'

    # Warm-projection read uses full_shifts + overlap_projection_inputs and must match cold canonical byte-for-byte.
    warm_resp, warm_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}', headers={'accept-encoding': 'identity'}))
    assert warm_resp.status_code == 200
    assert cold_resp.json() == warm_resp.json()
    assert len(warm_sql) <= 31, f'Warm-projection full SELECT count regressed: {len(warm_sql)}'

    # 2. Cold compact (unchecked, no read projections)
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))
    compact_u, compact_u_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}?view=compact', headers={'accept-encoding': 'identity'}))
    assert compact_u.status_code == 200
    assert len(compact_u_sql) <= 28, f'Cold compact unchecked SELECT count regressed: {len(compact_u_sql)}'

    # 3. Cold windowed shifts part (7 days)
    part_resp, part_sql = _count_selects(
        engine,
        lambda: client.get(f'/api/workspaces/{wid}/parts?part=shifts&start=2026-10-05&end=2026-10-12',
                           headers={'accept-encoding': 'identity'}))
    assert part_resp.status_code == 200
    assert len(part_resp.json()['items']) > 0
    assert len(part_sql) <= 18, f'Cold part=shifts SELECT count regressed: {len(part_sql)}'

    # 4. Cold /inputs preview
    inputs_resp, inputs_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}/inputs', headers={'accept-encoding': 'identity'}))
    assert inputs_resp.status_code == 200
    assert len(inputs_sql) <= 13, f'Cold /inputs SELECT count regressed: {len(inputs_sql)}'

    # 5. Validate, then verify cold checked full & cold checked compact budgets
    rev = h.detail(wid)['workspace']['revision']
    h.command('coordinator', 'workspace.validate', {'reason': 'Synthetic cold-read validation'}, wid, rev)
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))
    checked_full, checked_full_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}', headers={'accept-encoding': 'identity'}))
    assert checked_full.status_code == 200
    assert len(checked_full_sql) <= 33, f'Cold checked full SELECT count regressed: {len(checked_full_sql)}'

    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))
    checked_compact, checked_compact_sql = _count_selects(
        engine, lambda: client.get(f'/api/workspaces/{wid}?view=compact', headers={'accept-encoding': 'identity'}))
    assert checked_compact.status_code == 200
    assert len(checked_compact_sql) <= 18, f'Cold checked compact SELECT count regressed: {len(checked_compact_sql)}'


def test_fast_shift_projection_preserves_datetime_json_and_private_visibility(h):
    """Text-cast SQLite shift/assignment reads match ORM record() exactly and enforce private visibility."""
    w = h.workspace('Synthetic shift parity', '2026-10-05', '2026-10-12')
    created = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:30:00+02:00')
    sid = created['shift_id']

    # Exercise microsecond=0, microsecond>0, non-UTC offset, Date formatting, and populated JSON.
    with transaction(h.app.state.engine, write=True) as db:
        shift = db.get(m.Shift, sid)
        shift.created_at = datetime(2026, 10, 4, 7, 15, 0, 123456, tzinfo=timezone.utc)
        shift.attributes = {'note': 'Synthetic café'}
        assignment = db.scalar(select(m.Assignment).where(m.Assignment.shift_id == sid))
        assignment.source_at = datetime(2026, 10, 4, 7, 0, 0, tzinfo=timezone.utc)
        assignment.segments = [{'start': '2026-10-05T06:00:00+00:00', 'end': '2026-10-05T10:30:00+00:00'}]

    with transaction(h.app.state.engine) as db:
        orm_rows = snapshots.shift_records(
            db, db.scalars(select(m.Shift).where(m.Shift.workspace_id == w['id']).order_by(m.Shift.start, m.Shift.id)))
        fast_full = snapshots.full_shifts(db, w['id'])
        fast_ws = snapshots.workspace_shifts(db, w['id'])
        assert fast_full == orm_rows
        assert fast_ws == orm_rows
        assert fast_full[0]['created_at'] == '2026-10-04T07:15:00.123456+00:00'
        assert fast_full[0]['attributes'] == {'note': 'Synthetic café'}
        assert fast_full[0]['participants'][0]['source_at'] == '2026-10-04T07:00:00+00:00'
        assert snapshots._iso_date('2026-10-05') == '2026-10-05'
        assert snapshots._iso_datetime('2026-10-05 06:00:00.000000') == '2026-10-05T06:00:00+00:00'
        assert snapshots._iso_datetime('2026-10-05 06:00:00.123456') == '2026-10-05T06:00:00.123456+00:00'
        assert snapshots._iso_datetime('2026-10-05T08:00:00+02:00') == '2026-10-05T06:00:00+00:00'
        assert snapshots._iso_datetime(datetime(2026, 10, 4, 9, 0, 0, tzinfo=timezone(timedelta(hours=2)))) == '2026-10-04T07:00:00+00:00'

    # Private draft visibility must still be enforced by filter_workspace_graph on Text-cast column selects.
    private = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic private draft', 'starts_on': '2026-10-05', 'ends_on': '2026-10-12',
        'visibility': 'private', 'purpose': 'sandbox',
    })['workspace']
    h.shift(private, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
    from apps.api.auth import Actor
    non_creator = Actor(
        identity_id=h.seed['identities']['approver'],
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        person_id=None,
        display_name='Synthetic approver',
        session_id='test-session',
        roles=frozenset({'approver'}),
    )
    with transaction(h.app.state.engine) as db:
        db.info['workspace_actor'] = non_creator
        assert snapshots.full_shifts(db, private['id']) == []
        assert snapshots.workspace_shifts(db, private['id']) == []


def test_snapshot_inputs_batches_rotations_with_attached_mentor_id(h):
    """_snapshot_inputs folds rotations + rotation_attachments into records_many and preserves mentor_id."""
    person_id, mentor_id = h.seed['people'][0], h.seed['people'][1]
    programme = h.configure('programmes', {'name': 'Synthetic residency', 'starts_on': '2020-01-01'})['record']
    cohort = h.configure('cohorts', {
        'name': 'Synthetic cohort', 'programme_id': programme['id'],
        'starts_on': '2026-01-01', 'ends_on': '2027-01-01',
    })['record']
    with transaction(h.app.state.engine, write=True) as db:
        mentorship = m.Mentorship(
            department_id=h.seed['department_id'], person_id=person_id, mentor_id=mentor_id,
            programme_id=programme['id'], starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1),
            strength='preferred',
        )
        rotation = m.Rotation(
            department_id=h.seed['department_id'], person_id=person_id, cohort_id=cohort['id'],
            service_id=h.seed['services'][0], department_available=True,
            starts_on=date(2026, 10, 1), ends_on=date(2026, 11, 1),
        )
        db.add_all([mentorship, rotation])
        db.flush()
        db.add(m.RotationAttachment(rotation_id=rotation.id, mentorship_id=mentorship.id, synced_revision=mentorship.revision))
        rot_id = rotation.id

    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed['organisation_id'])
        inputs, statements = _count_selects(h.app.state.engine, lambda: snapshots.snapshot_inputs(db, org))
        assert len(statements) == 3, statements
        assert not any(s.startswith('SELECT rotations.') for s in statements), statements
        matched = [row for row in inputs['rotations'] if row['id'] == rot_id]
        assert len(matched) == 1 and matched[0]['mentor_id'] == mentor_id


def test_compact_batches_fork_and_metadata_subqueries_with_exact_parity(h):
    """workspace_detail.compact batches publication/audit/swap/fork metadata into one SQL query with exact parity."""
    source = h.shift(
        h.workspace('Synthetic fork parent', '2026-10-05', '2026-10-12'),
        '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
    )['workspace']
    forked = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic fork child', 'starts_on': '2026-10-05', 'ends_on': '2026-10-12',
        'source_workspace_id': source['id'], 'source_revision': source['revision'],
        'copy_people': True, 'visibility': 'private', 'purpose': 'sandbox',
    })['workspace']
    # Advance parent revision so parent_changed_since > 0 is exercised.
    h.shift(source, '2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00')

    full = h.get('coordinator', f"/api/workspaces/{forked['id']}")
    compact = h.get('coordinator', f"/api/workspaces/{forked['id']}?view=compact")
    assert compact['workspace']['fork_base'] == full['workspace']['fork_base']
    assert compact['workspace']['fork_base']['parent_changed_since'] >= 1

    # Also verify direct compact() call with etag_meta=None batches metadata cleanly.
    from apps.api.auth import Actor
    actor = Actor(
        identity_id=h.seed['identities']['coordinator'],
        organisation_id=h.seed['organisation_id'],
        department_id=h.seed['department_id'],
        person_id=None,
        display_name='Synthetic coordinator',
        session_id='test-session',
        roles=frozenset({'coordinator'}),
    )
    with transaction(h.app.state.engine) as db:
        db.info['workspace_actor'] = actor
        ws = db.get(m.Workspace, forked['id'])
        result, statements = _count_selects(h.app.state.engine, lambda: workspace_detail.compact(db, actor, ws))
        assert result['workspace']['fork_base'] == full['workspace']['fork_base']
        # Publication, audit_events, swap_requests, and fork_base+parent should not fire 5 separate SELECTs.
        separate_meta = [s for s in statements if any(
            s.startswith(prefix) for prefix in (
                'SELECT publications.id', 'SELECT audit_events.id',
                'SELECT swap_requests.id', 'SELECT workspace_fork_bases.',
            ))]
        assert not separate_meta, separate_meta

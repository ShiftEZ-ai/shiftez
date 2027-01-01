"""Deterministic regression tests for revision-stamped preview snapshot reuse and writer-lock SQL trimming on shift.update.

Covers:
1. Cache hit on matching revisions (`fill-options` and `supervisor-options` -> `shift.update`), strictly bounded SQL
   counts, zero redundant pre-lock snapshot/content reads, and bit-for-bit parity vs uncached saves.
2. Fail-closed invalidation on ANY changed revision, input, out-of-band DB shift revision, or clock-driven recurring
   blocking event change — stale cached snapshot data is never served.
3. Strict multi-tenant organisation and department isolation, plus tenancy declaration verification.
4. Mandatory clinical safety rules (`ALWAYS_MANDATORY_KINDS`) enforced identically on cached-preview saves.
5. Immutability: cached preview base entries are never mutated by failed or successful saves.
"""
import copy
from datetime import date, datetime, timedelta, timezone

import pytest
from sqlalchemy import event, select, update

from apps.api import commands, models as m, snapshots
from apps.api.auth import PASSWORDS
from apps.api.change_snapshots import materialize_before_snapshot
from apps.api.db import transaction
from apps.api.services import planning
from packages.contracts import tenancy
from packages.domain.input_manifest import manifest, update_shift_manifest
from tests.clock_support import freeze_clock
from tests.conftest import TEST_PASSWORD
from tests.governance_support import identity, second_department
from tests.test_be18_command_latency import edit, optional_type, worker_up
from tests.test_events import event as create_event, event_type, repeat
from tests.test_organisation_isolation import second_organisation


def _booked(shift, person_id, **extra):
    return {'person_id': person_id, 'start': shift['start'], 'end': shift['end'], **extra}


def _fill_options(h, workspace, shift, role='coordinator'):
    resp = h.client(role).post('/api/planner/fill-options', json={
        'workspace_id': workspace['id'],
        'shift_id': shift['id'],
        'expected_revision': workspace['revision'],
    })
    assert resp.status_code == 200, (resp.status_code, resp.text)
    return resp.json()


def _shift_update_with_stamp(h, workspace, shift, participants, *, stamp=None, role='coordinator', status=200):
    payload = {
        'workspace_id': workspace['id'],
        'shift_id': shift['id'],
        'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'],
        'service_ids': shift['service_ids'],
        'start': shift['start'],
        'end': shift['end'],
        'attributes': shift['attributes'],
        'participants': participants,
    }
    body = {'kind': 'shift.update', 'payload': payload, 'expected_revision': workspace['revision']}
    if stamp is not None:
        body['expected_fingerprint'] = stamp
    resp = h.client(role).post('/api/commands', json=body, headers={'Idempotency-Key': m.uid()})
    assert resp.status_code == status, (resp.status_code, resp.text)
    return resp.json()


def _make_two_shift_draft(h, name='Preview Reuse Draft', *, ensure_worker=True):
    typ = optional_type(h)
    first, second, *_ = h.seed['people']
    w = h.shift(h.workspace(name), people=[first], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']
    if ensure_worker:
        worker_up(h)
    shift, peer = h.detail(w)['shifts']
    return w, shift, peer, first, second


def _track_prepared(monkeypatch):
    seen = []
    real = planning.prepare_assignment_edit

    def wrapped(*args, **kwargs):
        result = real(*args, **kwargs)
        seen.append(result)
        return result

    monkeypatch.setattr(planning, 'prepare_assignment_edit', wrapped)
    return seen


def _db_outcome(engine, workspace_id, shift_id):
    with transaction(engine) as db:
        ws = db.get(m.Workspace, workspace_id)
        sh = db.get(m.Shift, shift_id)
        participants = [
            (a.person_id, a.fixed, a.team_lead, a.overtime, a.participation, a.supervisor_person_id)
            for a in db.scalars(select(m.Assignment).where(m.Assignment.shift_id == shift_id)
                                .order_by(m.Assignment.person_id))
        ]
        change = db.scalars(
            select(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace_id)
            .order_by(m.ChangeSet.resulting_content_revision.desc())
        ).first()
        restored = materialize_before_snapshot(change.before_snapshot, snapshots.workspace_content(db, ws))
        restored_participants = [
            (s_row['id'], [(p['person_id'], p['fixed'], p['team_lead']) for p in s_row['participants']])
            for s_row in restored['shifts']
        ]
        pending_jobs = db.scalars(
            select(m.Job.kind, m.Job.status).where(m.Job.workspace_id == workspace_id, m.Job.kind == 'validation')
        ).all()
        audits = db.scalars(
            select(m.AuditEvent.action).where(m.AuditEvent.target_id == workspace_id)
            .order_by(m.AuditEvent.created_at, m.AuditEvent.action)
        ).all()
        return {
            'revision': ws.revision,
            'content_revision': ws.content_revision,
            'shift_revision': sh.revision,
            'participants': participants,
            'restored_participants': restored_participants,
            'pending_validation_jobs': len(pending_jobs),
            'audit_actions': list(audits),
        }


@pytest.mark.parametrize('mode', ['add', 'remove'])
def test_fill_options_preview_reuse_parity_and_sql_bounds(h, monkeypatch, mode):
    """Cached preview reuse hits on matching revisions, bounds SQL per phase, and matches uncached saves identically."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()

    # Build two identical drafts: one saved via cached fill-options preview, one saved cold without cache.
    w_cached, sh_cached, _, first, second = _make_two_shift_draft(h, 'Cached Draft', ensure_worker=True)
    w_cold, sh_cold, _, _, _ = _make_two_shift_draft(h, 'Cold Draft', ensure_worker=False)

    fo_cached = _fill_options(h, w_cached, sh_cached)
    stamp_cached = fo_cached['assignment_stamp']

    prepared_seen = _track_prepared(monkeypatch)
    phase = {'name': 'http'}
    sql_by_phase = {}
    prelock_calls = []

    def after_exec(conn, cursor, statement, parameters, context, executemany):
        sql_by_phase[phase['name']] = sql_by_phase.get(phase['name'], 0) + 1

    orig_prepare = planning.prepare_assignment_edit
    orig_retry = commands.retry_write
    orig_snap_inputs = snapshots._snapshot_inputs
    orig_ws_content = snapshots.workspace_content

    def spy_prepare(*args, **kwargs):
        prev = phase['name']
        phase['name'] = 'prelock'
        try:
            return orig_prepare(*args, **kwargs)
        finally:
            phase['name'] = prev

    def spy_retry(*args, **kwargs):
        prev = phase['name']
        phase['name'] = 'writer'
        try:
            return orig_retry(*args, **kwargs)
        finally:
            phase['name'] = prev

    def spy_snap_inputs(*args, **kwargs):
        if phase['name'] == 'prelock':
            prelock_calls.append('_snapshot_inputs')
        return orig_snap_inputs(*args, **kwargs)

    def spy_ws_content(*args, **kwargs):
        if phase['name'] == 'prelock':
            prelock_calls.append('workspace_content')
        return orig_ws_content(*args, **kwargs)

    monkeypatch.setattr(planning, 'prepare_assignment_edit', spy_prepare)
    monkeypatch.setattr(commands, 'retry_write', spy_retry)
    monkeypatch.setattr(snapshots, '_snapshot_inputs', spy_snap_inputs)
    monkeypatch.setattr(snapshots, 'workspace_content', spy_ws_content)

    wanted_cached = [_booked(sh_cached, first), _booked(sh_cached, second)] if mode == 'add' else []
    wanted_cold = [_booked(sh_cold, first), _booked(sh_cold, second)] if mode == 'add' else []

    event.listen(h.app.state.engine, 'after_cursor_execute', after_exec)
    try:
        res_cached = _shift_update_with_stamp(h, w_cached, sh_cached, wanted_cached, stamp=stamp_cached)
    finally:
        event.remove(h.app.state.engine, 'after_cursor_execute', after_exec)

    assert len(prepared_seen) == 1 and prepared_seen[0] is not None
    assert prepared_seen[0].from_preview_cache is True
    assert prelock_calls == []
    assert sql_by_phase.get('prelock', 0) <= 8
    assert sql_by_phase.get('writer', 0) <= 38
    assert sum(sql_by_phase.values()) <= 68

    # Now run the exact same edit cold with an empty preview cache and compare response + DB state.
    fo_cold = _fill_options(h, w_cold, sh_cold)
    snapshots.clear_preview_edit_base_cache()
    prepared_seen.clear()
    res_cold = _shift_update_with_stamp(h, w_cold, sh_cold, wanted_cold, stamp=fo_cold['assignment_stamp'])
    assert len(prepared_seen) == 1 and prepared_seen[0] is not None
    assert prepared_seen[0].from_preview_cache is False

    # Compare response semantics and persisted DB state.
    assert res_cached['workspace']['revision'] == res_cold['workspace']['revision']
    assert res_cached['workspace']['content_revision'] == res_cold['workspace']['content_revision']
    assert [(p['person_id'], p['fixed'], p['team_lead']) for p in res_cached['shifts'][0]['participants']] == [
        (p['person_id'], p['fixed'], p['team_lead']) for p in res_cold['shifts'][0]['participants']
    ]
    assert res_cached.get('validation_pending') == res_cold.get('validation_pending')
    assert set(res_cached['delta']) == set(res_cold['delta'])
    assert res_cached['delta'].get('scope') == res_cold['delta'].get('scope')
    assert sorted(f['code'] for f in (res_cached.get('validation') or {}).get('findings', [])) == sorted(
        f['code'] for f in (res_cold.get('validation') or {}).get('findings', [])
    )

    db_cached = _db_outcome(h.app.state.engine, w_cached['id'], sh_cached['id'])
    db_cold = _db_outcome(h.app.state.engine, w_cold['id'], sh_cold['id'])
    assert db_cached['revision'] == db_cold['revision']
    assert db_cached['content_revision'] == db_cold['content_revision']
    assert db_cached['shift_revision'] == db_cold['shift_revision']
    assert db_cached['participants'] == db_cold['participants']
    assert [p for _, p in db_cached['restored_participants']] == [p for _, p in db_cold['restored_participants']]
    assert db_cached['pending_validation_jobs'] == db_cold['pending_validation_jobs']
    assert db_cached['audit_actions'] == db_cold['audit_actions']


def test_prepared_edit_snapshot_from_base_exact_parity(h, monkeypatch):
    """prepared_edit_snapshot_from_base matches cold _gather_snapshot(..., **ADMISSION_SNAPSHOT) bit-for-bit."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    w, shift, _, first, second = _make_two_shift_draft(h, 'Exact Snapshot Parity')
    fo = _fill_options(h, w, shift)

    captured = []
    real_from_base = snapshots.prepared_edit_snapshot_from_base

    def check_from_base(workspace, entry, prior, edited, own_shifts, sources):
        prepared = real_from_base(workspace, entry, prior, edited, own_shifts, sources)
        assert prepared is not None
        with transaction(h.app.state.engine) as db:
            ws = db.get(m.Workspace, workspace.id)
            fresh = snapshots._gather_snapshot(
                db, ws, own_shifts=own_shifts, complete_own_shifts=True, **snapshots.ADMISSION_SNAPSHOT,
            )
        assert prepared.data == fresh
        assert list(prepared.data) == list(fresh)
        assert type(prepared.data) is type(fresh)
        assert prepared.data.read_quality == fresh.read_quality
        assert prepared.data['input_manifest'] == fresh['input_manifest']
        assert prepared.data['fingerprint'] == fresh['fingerprint']
        captured.append(prepared.data['fingerprint'])
        return prepared

    monkeypatch.setattr(snapshots, 'prepared_edit_snapshot_from_base', check_from_base)
    _shift_update_with_stamp(h, w, shift, [_booked(shift, first), _booked(shift, second)], stamp=fo['assignment_stamp'])
    assert len(captured) == 1


def test_update_shift_manifest_exact_parity_and_fail_closed(h, monkeypatch):
    """update_shift_manifest matches full manifest() bit-for-bit on unchanged population and fails closed otherwise."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    w, shift, _, first, second = _make_two_shift_draft(h, 'Manifest Parity')
    _fill_options(h, w, shift)

    with snapshots._PREVIEW_EDIT_BASE_LOCK:
        entry = next(iter(snapshots._PREVIEW_EDIT_BASE_CACHE.values()))
    assert entry['base_manifest'] is not None

    base = entry['base_snapshot']
    target = entry['projected_own_by_id'][shift['id']]
    # Same population: remove existing participant.
    edited_same_pop = {**target, 'participants': []}
    data_same = {**base, 'shifts': [edited_same_pop if r['id'] == target['id'] else r for r in base['shifts']]}
    inc = update_shift_manifest(
        entry['base_manifest'], entry['base_content_component'], data_same, edited_same_pop,
        base_selection_sig=entry['base_selection_sig'], include_sources=False,
    )
    full = manifest(data_same, include_sources=False, include_review=False)
    assert inc == full

    # Changed population: add an unknown synthetic person ID -> must fail closed (None).
    edited_new_pop = {
        **target,
        'participants': [{'id': m.uid(), 'person_id': 'synthetic-extra-person', 'start': target['start'],
                          'end': target['end'], 'fixed': False, 'team_lead': False, 'overtime': False,
                          'participation': 'staff', 'supervisor_person_id': None}],
    }
    data_new = {**base, 'shifts': [edited_new_pop if r['id'] == target['id'] else r for r in base['shifts']]}
    assert update_shift_manifest(
        entry['base_manifest'], entry['base_content_component'], data_new, edited_new_pop,
        base_selection_sig=entry['base_selection_sig'], include_sources=False,
    ) is None


def test_supervisor_options_preview_warms_shift_update_cache(h, monkeypatch):
    """POST /api/planner/supervisor-options also populates _PREVIEW_EDIT_BASE_CACHE for a following shift.update."""
    from tests.test_attachments import people, setup
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    trainee, lead, mentor, typ = setup(h, 'preferred')
    w = h.shift(h.workspace('Supervised Cache'), typ=typ, people=people(trainee, lead, mentor, paired=mentor))['workspace']
    worker_up(h)
    shift, = h.detail(w)['shifts']

    resp = h.client('coordinator').post('/api/planner/supervisor-options', json={
        'workspace_id': w['id'],
        'expected_revision': w['revision'],
        'shift_id': shift['id'],
        'trainee_person_id': trainee,
        'shift': {
            'assignment_type_id': shift['assignment_type_id'],
            'location_id': shift['location_id'],
            'service_ids': shift['service_ids'],
            'start': shift['start'],
            'end': shift['end'],
            'attributes': shift['attributes'],
            'participants': [
                {'person_id': p['person_id'], 'start': p['start'], 'end': p['end'],
                 'supervisor_person_id': p.get('supervisor_person_id')}
                for p in shift['participants']
            ],
        },
    })
    assert resp.status_code == 200, (resp.status_code, resp.text)

    prepared_seen = _track_prepared(monkeypatch)
    saved = edit(h, w, shift, people(trainee, lead, mentor, paired=lead))
    assert saved['workspace']['revision'] == w['revision'] + 1
    assert len(prepared_seen) == 1 and prepared_seen[0] is not None
    assert prepared_seen[0].from_preview_cache is True


@pytest.mark.parametrize('mutation, expected_status, expected_code', [
    ('other_shift_edited', 200, None),
    ('department_catalogue_changed', 200, None),
    ('leave_recorded', 422, 'PERSON_UNAVAILABLE'),
    ('policy_added', 422, 'EDIT_INVALID'),
    ('baseline_refreshed', 200, None),
    ('direct_sql_shift_revision', 200, None),
])
def test_preview_cache_fails_closed_on_any_input_change(h, monkeypatch, mutation, expected_status, expected_code):
    """Any revision, input, baseline, or direct-DB shift change invalidates cached preview reuse fail-closed."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    w, shift, peer, first, second = _make_two_shift_draft(h, f'Invalidate {mutation}')
    _fill_options(h, w, shift)

    if mutation == 'other_shift_edited':
        edit(h, w, peer, [_booked(peer, first)])
    elif mutation == 'department_catalogue_changed':
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Location, shift['location_id']).capacity = 99
            db.get(m.Department, h.seed['department_id']).revision += 1
    elif mutation == 'leave_recorded':
        h.command('coordinator', 'availability.record', {
            'person_id': second, 'kind': 'recorded_leave',
            'start': shift['start'], 'end': shift['end'], 'private_reason': 'Synthetic leave',
        })
    elif mutation == 'policy_added':
        h.policy({'kind': 'restriction'}, {'person_id': second})
    elif mutation == 'baseline_refreshed':
        h.refresh_draft_baseline(w)
    elif mutation == 'direct_sql_shift_revision':
        # Direct SQL bypasses ORM revision listeners: the 4-branch union_all guard MUST catch it.
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Shift).where(m.Shift.id == peer['id']).values(revision=peer['revision'] + 1))

    # Re-fetch current workspace revision (without re-running fill-options) and submit shift.update.
    current_ws = h.detail(w)['workspace']
    prepared_seen = _track_prepared(monkeypatch)
    reply = edit(h, current_ws, shift, [_booked(shift, first), _booked(shift, second)], status=expected_status)
    assert len(prepared_seen) == 1 and prepared_seen[0] is not None
    assert prepared_seen[0].from_preview_cache is False
    if expected_code is not None:
        assert reply['error']['code'] == expected_code


def test_preview_cache_fails_closed_when_clock_advances_past_recurring_event(h, monkeypatch):
    """When a recurring blocking event expires by wall clock alone (no DB revision bump), cached preview is rejected."""
    begins = datetime(2026, 10, 4, 6, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, begins - timedelta(days=30))
    snapshots.clear_preview_edit_base_cache()
    person = h.seed['people'][0]
    w = h.shift(h.workspace('Recurring Clock Draft'), people=[], typ=optional_type(h))['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).event_horizon_days = 7
    ev_type = event_type(h, blocks_duties=True, default_audience={'person_ids': [person]})
    create_event(h, ev_type, repeat=repeat())
    h.clients.clear()
    freeze_clock(monkeypatch, begins - timedelta(seconds=1))
    worker_up(h)
    shift, = h.detail(w)['shifts']

    # Warm preview cache while event is still active/blocking.
    fo = _fill_options(h, w, shift)
    prepared_seen = _track_prepared(monkeypatch)
    blocked = _shift_update_with_stamp(h, w, shift, [_booked(shift, person)], stamp=fo.get('assignment_stamp'), status=422)
    assert blocked['error']['code'] == 'EDIT_INVALID'
    assert prepared_seen[-1].from_preview_cache is True

    # Advance clock past the recurring event without changing any DB revisions or re-running fill-options.
    freeze_clock(monkeypatch, begins + timedelta(hours=2, seconds=1))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.WorkerHeartbeat, 'be18-test-worker').last_seen_at = m.now()

    saved = edit(h, w, shift, [_booked(shift, person)])
    assert saved['workspace']['revision'] == w['revision'] + 1
    assert prepared_seen[-1].from_preview_cache is False


def test_preview_cache_strict_organisation_and_department_isolation(h, monkeypatch):
    """Org A's cached preview snapshot/content can NEVER be read by Org B or another department in Org A."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()

    # 1. Verify tenancy declaration exists in canonical registry.
    assert 'api/snapshots:_PREVIEW_EDIT_BASE_CACHE' in tenancy.CACHES

    # 2. Org A Dept 1 warms the preview cache.
    w_a1, sh_a1, _, first_a, _ = _make_two_shift_draft(h, 'Org A Dept 1 Draft')
    _fill_options(h, w_a1, sh_a1)
    with snapshots._PREVIEW_EDIT_BASE_LOCK:
        keys = list(snapshots._PREVIEW_EDIT_BASE_CACHE.keys())
    assert len(keys) == 1
    assert keys[0][2:5] == (h.seed['organisation_id'], h.seed['department_id'], w_a1['id'])

    # 3. Create Department 2 inside Org A with its own coordinator, workspace, and shift.
    dept2_id = second_department(h)
    identity(h, 'separate-coordinator', ['coordinator'], department=dept2_id)
    with transaction(h.app.state.engine, write=True) as db:
        lt2 = m.LocationType(department_id=dept2_id, name='Dept2 Room Type', description='Synthetic', starts_on=date(2020, 1, 1))
        svc2 = m.Service(department_id=dept2_id, name='Dept2 Clinic', description='Synthetic', starts_on=date(2020, 1, 1))
        typ2 = m.AssignmentType(department_id=dept2_id, name='Dept2 Session', description='Synthetic',
                                definition={'maximum_duration_minutes': 960}, starts_on=date(2020, 1, 1))
        db.add_all([lt2, svc2, typ2])
        db.flush()
        loc2 = m.Location(department_id=dept2_id, name='Dept2 Room', location_type_id=lt2.id, capacity=2, starts_on=date(2020, 1, 1))
        db.add(loc2)
        db.flush()
        ws_a2 = m.Workspace(department_id=dept2_id, name='Org A Dept 2 Draft', starts_on=date(2026, 10, 5),
                            ends_on=date(2026, 10, 11), status='draft',
                            created_by=h.seed['identities']['separate-coordinator'],
                            last_edited_by=h.seed['identities']['separate-coordinator'])
        db.add(ws_a2)
        db.flush()
        ws_a2_id = ws_a2.id

    # 4. Create Org B with its own department, coordinator, rank/eligibility, and workspace.
    with transaction(h.app.state.engine, write=True) as db:
        org_b = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        cat_b = m.Category(department_id=org_b['department_id'], name='Org B Rank', starts_on=date(2020, 1, 1))
        db.add(cat_b)
        db.flush()
        db.add(m.Membership(department_id=org_b['department_id'], person_id=org_b['people'][0],
                            category_id=cat_b.id, starts_on=date(2020, 1, 1)))
        db.add(m.Eligibility(department_id=org_b['department_id'], person_id=org_b['people'][0],
                             service_id=org_b['service'], starts_on=date(2020, 1, 1)))
    ws_b_id = h.command('b_coordinator', 'workspace.create', {
        'name': 'Org B Draft', 'starts_on': '2026-10-05', 'ends_on': '2026-10-11',
    })['workspace']['id']

    # 5. Direct preview_edit_base lookups for Org A Dept 2 and Org B MUST return None.
    with transaction(h.app.state.engine) as db:
        for other_ws_id in (ws_a2_id, ws_b_id):
            ws_other = db.get(m.Workspace, other_ws_id)
            stamp_other = snapshots.preparation_stamp(db, ws_other)
            assert snapshots.preview_edit_base(db, ws_other, stamp_other) is None

    # 6. Full shift.update in Org B never hits Org A's cached preview base.
    sh_b_resp = h.command('b_coordinator', 'shift.create', {
        'workspace_id': ws_b_id,
        'assignment_type_id': org_b['type'],
        'location_id': org_b['location'],
        'service_ids': [org_b['service']],
        'start': '2026-10-05T08:00:00+00:00',
        'end': '2026-10-05T12:00:00+00:00',
        'participants': [],
    }, ws_b_id, 1)
    ws_b_cur = sh_b_resp['workspace']
    sh_b = sh_b_resp['shifts'][0]
    prepared_seen = _track_prepared(monkeypatch)
    res_b = _shift_update_with_stamp(
        h, ws_b_cur, sh_b, [_booked(sh_b, org_b['people'][0])], role='b_coordinator',
    )
    assert res_b['workspace']['revision'] == ws_b_cur['revision'] + 1
    assert len(prepared_seen) == 1 and prepared_seen[0] is not None
    assert prepared_seen[0].from_preview_cache is False


def test_mandatory_safety_rules_enforced_identically_on_cached_preview_save(h, monkeypatch):
    """Mandatory clinical safety rules (ALWAYS_MANDATORY_KINDS) are enforced identically on cached vs uncached saves."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    h.policy({'kind': 'min_rest', 'hours': 11})
    typ = optional_type(h)
    first, *_ = h.seed['people']
    w = h.shift(h.workspace('Safety Cached Draft'),
                '2026-10-05T14:00:00+02:00', '2026-10-05T23:00:00+02:00', people=[first], typ=typ)['workspace']
    # Only 9h rest between 23:00 and 08:00 next morning -> violates mandatory 11h min_rest.
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']
    worker_up(h)
    _, morning = h.detail(w)['shifts']

    fo = _fill_options(h, w, morning)
    prepared_seen = _track_prepared(monkeypatch)
    cached_err = _shift_update_with_stamp(
        h, w, morning, [_booked(morning, first)], stamp=fo['assignment_stamp'], status=422,
    )
    assert len(prepared_seen) == 1 and prepared_seen[0].from_preview_cache is True
    assert cached_err['error']['code'] == 'EDIT_INVALID'
    cached_codes = sorted(f['code'] for f in cached_err['error']['details']['findings'])
    assert 'MIN_REST' in cached_codes
    # Shift remains completely unmodified in DB.
    assert h.detail(w)['shifts'][1]['participants'] == []

    # Repeat the exact same edit with an empty cache and confirm identical refusal.
    snapshots.clear_preview_edit_base_cache()
    prepared_seen.clear()
    cold_err = _shift_update_with_stamp(
        h, w, morning, [_booked(morning, first)], stamp=fo['assignment_stamp'], status=422,
    )
    assert len(prepared_seen) == 1 and prepared_seen[0].from_preview_cache is False
    assert cold_err['error']['code'] == cached_err['error']['code']
    assert sorted(f['code'] for f in cold_err['error']['details']['findings']) == cached_codes


def test_preview_cache_entry_is_never_mutated_by_failed_or_successful_saves(h, monkeypatch):
    """Cached preview snapshot/content entry remains byte-for-byte unchanged across failed and successful saves."""
    freeze_clock(monkeypatch)
    snapshots.clear_preview_edit_base_cache()
    h.policy({'kind': 'min_rest', 'hours': 11})
    typ = optional_type(h)
    first, second, *_ = h.seed['people']
    w = h.shift(h.workspace('Immutability Draft'),
                '2026-10-05T14:00:00+02:00', '2026-10-05T23:00:00+02:00', people=[first], typ=typ)['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[], typ=typ)['workspace']
    worker_up(h)
    _, morning = h.detail(w)['shifts']

    fo = _fill_options(h, w, morning)
    with snapshots._PREVIEW_EDIT_BASE_LOCK:
        cache_key, entry = next(iter(snapshots._PREVIEW_EDIT_BASE_CACHE.items()))
        before_copy = copy.deepcopy(entry)

    prepared_seen = _track_prepared(monkeypatch)
    # 1. Failed save (422 mandatory min_rest violation) hitting cache.
    _shift_update_with_stamp(h, w, morning, [_booked(morning, first)], stamp=fo['assignment_stamp'], status=422)
    assert prepared_seen[-1].from_preview_cache is True
    with snapshots._PREVIEW_EDIT_BASE_LOCK:
        assert snapshots._PREVIEW_EDIT_BASE_CACHE[cache_key] == before_copy

    # 2. Successful save (200 assigning second colleague) hitting the exact same cached entry.
    saved = _shift_update_with_stamp(h, w, morning, [_booked(morning, second)], stamp=fo['assignment_stamp'], status=200)
    assert saved['workspace']['revision'] == w['revision'] + 1
    assert prepared_seen[-1].from_preview_cache is True
    with snapshots._PREVIEW_EDIT_BASE_LOCK:
        assert snapshots._PREVIEW_EDIT_BASE_CACHE[cache_key] == before_copy

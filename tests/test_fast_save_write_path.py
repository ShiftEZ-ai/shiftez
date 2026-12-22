"""Deterministic work-count, SQL-count and parity proofs for Lane W fast command write path."""
from collections import Counter, OrderedDict
from copy import deepcopy
from datetime import date
import gc
import weakref
from uuid import uuid4

from sqlalchemy import event, select

from apps.api import models as m, snapshots, workspace_baselines
from apps.api.auth import PASSWORDS
from apps.api.db import make_engine, transaction
from apps.api.services import planning, rule_masks
from packages.contracts import schemas as s
from packages.domain import rule_map as rule_map_module, validation_scope
from tests.clock_support import freeze_clock
from tests.conftest import TEST_PASSWORD
from tests.test_be18_command_latency import worker_up
from tests.test_generation_apply_scale import completed_proposal
from tests.test_organisation_isolation import create_sibling_department, second_organisation


def test_process_verified_baseline_cache_skips_rehash_and_toast_with_isolation(h, monkeypatch):
    workspace = h.shift(h.workspace('Fast baseline cache proof'))['workspace']
    engine = h.app.state.engine

    with transaction(engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        expected = snapshots.domain_snapshot(db, row)

    baseline_statements = []
    hash_calls = []
    real_hash = workspace_baselines.snapshot_hash

    def counted_hash(value):
        if isinstance(value, dict) and 'departments' in value and 'organisation' in value:
            hash_calls.append(True)
        return real_hash(value)

    def on_sql(_conn, _cur, stmt, *_):
        if 'from workspace_baselines' in stmt.lower():
            baseline_statements.append(stmt)

    monkeypatch.setattr(workspace_baselines, 'snapshot_hash', counted_hash)
    event.listen(engine, 'before_cursor_execute', on_sql)
    try:
        with transaction(engine) as db:
            row = db.get(m.Workspace, workspace['id'])
            actual = snapshots.domain_snapshot(db, row)
    finally:
        event.remove(engine, 'before_cursor_execute', on_sql)

    assert actual == expected
    assert hash_calls == [], 'Warm baseline read must skip re-hashing the verified payload'
    assert len(baseline_statements) == 1
    assert 'case' in baseline_statements[0].lower() and 'canonical_payload' in baseline_statements[0].lower()

    # Refreshing the baseline changes its id/hash; the single CASE query fetches and verifies the new payload.
    baseline_statements.clear()
    hash_calls.clear()
    refreshed = h.refresh_draft_baseline(workspace)
    event.listen(engine, 'before_cursor_execute', on_sql)
    try:
        with transaction(engine) as db:
            row = db.get(m.Workspace, refreshed['id'])
            after_refresh = snapshots.domain_snapshot(db, row)
    finally:
        event.remove(engine, 'before_cursor_execute', on_sql)
    assert len(baseline_statements) == 1
    assert after_refresh['baseline']['id'] != expected['baseline']['id']

    # Dead engines are reclaimed from the process cache so disposed engines never leak memory.
    temp_engine = make_engine('sqlite:///:memory:')
    fake_key = (workspace_baselines.ref(temp_engine), 'other-org', 'other-dept', 'other-ws', 'b1', 'h1', 1, 1, 'department', (), (), ())
    with workspace_baselines._VERIFIED_BASELINES_LOCK:
        workspace_baselines._VERIFIED_BASELINES[fake_key] = ({'synthetic': True}, 64)
    temp_engine.dispose()
    del temp_engine
    gc.collect()
    assert workspace_baselines._cached_baseline_entry(workspace_baselines.ref(engine), 'other-org', 'other-ws') == (None, None)
    with workspace_baselines._VERIFIED_BASELINES_LOCK:
        assert fake_key not in workspace_baselines._VERIFIED_BASELINES


def test_verified_baseline_cache_enforces_byte_budget_and_lru_eviction(h, monkeypatch):
    w1 = h.shift(h.workspace('Budget draft one'))['workspace']
    w2 = h.shift(h.workspace('Budget draft two'))['workspace']
    engine = h.app.state.engine
    org_id = h.seed['organisation_id']

    isolated = OrderedDict()
    monkeypatch.setattr(workspace_baselines, '_VERIFIED_BASELINES', isolated)
    monkeypatch.setattr(workspace_baselines, '_VERIFIED_BASELINES_LIMIT', 8)

    with transaction(engine) as db:
        b1 = workspace_baselines.latest_for_verified(db, w1['id'], org_id)
        p1 = workspace_baselines.verify_in_transaction(db, b1)
    size1 = workspace_baselines._estimated_bytes(p1)
    assert size1 > 0 and len(isolated) == 1

    # Cap total bytes below 2 entries: loading w2 must evict the older w1 entry.
    monkeypatch.setattr(workspace_baselines, '_VERIFIED_BASELINES_MAX_BYTES', int(size1 * 1.5))
    with transaction(engine) as db:
        b2 = workspace_baselines.latest_for_verified(db, w2['id'], org_id)
        p2 = workspace_baselines.verify_in_transaction(db, b2)
    assert p2 is not None
    assert len(isolated) == 1
    assert next(iter(isolated))[3] == w2['id']
    assert sum(workspace_baselines._entry_bytes(v) for v in isolated.values()) <= int(size1 * 1.5)

    # An entry larger than the entire budget is never pinned in process memory, yet still verifies cleanly.
    isolated.clear()
    monkeypatch.setattr(workspace_baselines, '_VERIFIED_BASELINES_MAX_BYTES', max(1, size1 // 4))
    with transaction(engine) as db:
        b1_again = workspace_baselines.latest_for_verified(db, w1['id'], org_id)
        p1_again = workspace_baselines.verify_in_transaction(db, b1_again)
    assert p1_again == p1
    assert len(isolated) == 0


def test_verified_baseline_and_rule_mask_caches_enforce_tenant_engine_access_and_input_isolation(h, monkeypatch):
    freeze_clock(monkeypatch)
    engine = h.app.state.engine
    w_a = h.shift(h.workspace('Tenant A warm draft'),
                  start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                  people=[h.seed['people'][0]])['workspace']
    w_a = h.lifecycle(w_a, 'validate')['workspace']
    worker_up(h)

    # Warm Org A baseline and rule-mask caches via a real shift.update.
    shift_a = h.detail(w_a)['shifts'][0]
    base_a = {key: shift_a[key] for key in s.ShiftInput.model_fields}
    base_a.update(workspace_id=w_a['id'], shift_id=shift_a['id'])
    removed = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update', 'payload': {**base_a, 'participants': []}, 'expected_revision': w_a['revision']})
    assert removed.status_code == 200, removed.text
    w_a = removed.json()['workspace']
    with rule_masks._LOCK:
        assert any(k[1] == h.seed['organisation_id'] and k[2] == w_a['id'] for k in rule_masks._MASKS)

    # 1. Multi-organisation isolation on the same engine.
    with transaction(engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    h.seed['identities'].update(other['identities'])
    b_client = h.client('b_coordinator')
    w_b_resp = b_client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'workspace.create', 'payload': {
            'name': 'Tenant B draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        }})
    assert w_b_resp.status_code == 200, w_b_resp.text
    w_b = w_b_resp.json()['workspace']
    with transaction(engine) as db:
        snapshots.domain_snapshot(db, db.get(m.Workspace, w_b['id']))
    with workspace_baselines._VERIFIED_BASELINES_LOCK:
        org_a_keys = [k for k in workspace_baselines._VERIFIED_BASELINES
                      if k[1] == h.seed['organisation_id'] and k[3] == w_a['id']]
        org_b_keys = [k for k in workspace_baselines._VERIFIED_BASELINES
                      if k[1] == other['organisation_id'] and k[3] == w_b['id']]
    assert len(org_a_keys) == 1 and len(org_b_keys) == 1
    assert org_a_keys[0][2] == h.seed['department_id'] and org_b_keys[0][2] == other['department_id']
    assert workspace_baselines._cached_baseline_entry(workspace_baselines.ref(engine), other['organisation_id'], w_a['id']) == (None, None)

    cross_read = b_client.get(f"/api/workspaces/{w_a['id']}")
    assert cross_read.status_code in (403, 404)
    assert 'Tenant A warm draft' not in cross_read.text
    cross_edit = b_client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update', 'payload': {**base_a, 'participants': []}, 'expected_revision': w_a['revision']})
    assert cross_edit.status_code in (403, 404)

    # 2. Sibling-department isolation inside the same organisation.
    sibling = create_sibling_department(h)
    assert sibling['id'] != h.seed['department_id']
    assert org_a_keys[0][2] != sibling['id']

    # 3. Multi-engine isolation: another engine never hits Org A's cached baseline.
    other_engine = make_engine('sqlite:///:memory:')
    try:
        assert workspace_baselines._cached_baseline_entry(
            workspace_baselines.ref(other_engine), h.seed['organisation_id'], w_a['id']) == (None, None)
    finally:
        other_engine.dispose()

    # 4. Loss-of-access isolation: a revoked coordinator is denied even with warm baseline & mask caches.
    with transaction(engine, write=True) as db:
        temp_id = m.Identity(issuer='local-development', subject='temp_coord_revoked',
                             display_name='Temp Coord', password_hash=PASSWORDS.hash(TEST_PASSWORD))
        db.add(temp_id)
        db.flush()
        binding = m.RoleBinding(identity_id=temp_id.id, department_id=h.seed['department_id'],
                                role='coordinator', starts_on=date(2020, 1, 1))
        db.add(binding)
        db.flush()
        binding_id = binding.id
    temp_client = h.client('temp_coord_revoked')
    assert temp_client.get(f"/api/workspaces/{w_a['id']}").status_code == 200
    with transaction(engine, write=True) as db:
        db.get(m.RoleBinding, binding_id).ends_on = date(2020, 1, 2)
    revoked_read = temp_client.get(f"/api/workspaces/{w_a['id']}")
    assert revoked_read.status_code in (401, 403)
    assert 'Tenant A warm draft' not in revoked_read.text
    revoked_edit = temp_client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update', 'payload': {**base_a, 'participants': []}, 'expected_revision': w_a['revision']})
    assert revoked_edit.status_code in (401, 403)

    # 5. Input-revision / leave invalidation: recording leave changes _rule_mask_token_basis and blocks assignment.
    with transaction(engine) as db:
        before_snap = snapshots.domain_snapshot(db, db.get(m.Workspace, w_a['id']))
        token_before = rule_map_module.mask_token(planning._with_mask_token_basis(before_snap))
    h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'recorded_leave',
        'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-06T00:00:00+02:00',
        'private_reason': 'Synthetic leave invalidation check',
    })
    with transaction(engine) as db:
        after_snap = snapshots.domain_snapshot(db, db.get(m.Workspace, w_a['id']))
        token_after = rule_map_module.mask_token(planning._with_mask_token_basis(after_snap))
    assert token_before is not None and token_after is not None and token_after != token_before
    refused = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update',
        'payload': {**base_a, 'participants': [{
            'person_id': h.seed['people'][0], 'start': shift_a['start'], 'end': shift_a['end'],
        }]},
        'expected_revision': w_a['revision'],
    })
    assert refused.status_code == 422, refused.text
    assert refused.json()['error']['code'] == 'PERSON_UNAVAILABLE'


def test_shift_update_worker_path_avoids_redundant_writes_reads_and_mask_serialisation(h, monkeypatch):
    freeze_clock(monkeypatch)
    typ = h.configure('assignment_types', {'name': 'Supervised save probe', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']
    w = h.workspace('Fast save proof')
    w = h.shift(w, typ=typ['id'], people=h.seed['people'][:2])['workspace']
    detail = h.detail(w)
    shift = detail['shifts'][0]
    w = h.lifecycle(w, 'validate')['workspace']
    worker_up(h)

    # First edit warms the process baseline and rule-mask caches.
    base_payload = {key: shift[key] for key in s.ShiftInput.model_fields}
    base_payload.update(workspace_id=w['id'], shift_id=shift['id'])
    remove_payload = {**base_payload, 'participants': [
        {key: p[key] for key in s.ParticipantInput.model_fields if key in p}
        for p in shift['participants'][:1]
    ]}
    add_payload = {**base_payload, 'participants': [
        {key: p[key] for key in s.ParticipantInput.model_fields if key in p}
        for p in shift['participants']
    ]}
    client = h.client('coordinator')
    first = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update', 'payload': remove_payload, 'expected_revision': w['revision']})
    assert first.status_code == 200, first.text
    w = first.json()['workspace']

    # Measure the warm add-back edit: verify SQL ceilings, zero redundant writes, off-writer snapshots, and exact parity.
    statements = []
    write_statements = []
    snapshot_calls = []
    mask_basis_seen = []
    real_snapshot = snapshots._domain_snapshot
    real_mask_token = rule_map_module.mask_token

    def counted_snapshot(db, *args, **kwargs):
        snapshot_calls.append((bool(db.connection().info.get('rota_write')),
                               kwargs.get('own_shifts'), kwargs.get('include_manifest', True)))
        return real_snapshot(db, *args, **kwargs)

    def checked_mask_token(data):
        basis = data.get('_mask_token_basis')
        mask_basis_seen.append(basis is not None)
        return real_mask_token(data)

    def on_sql(conn, _cur, stmt, *_):
        statements.append(stmt)
        if conn.info.get('rota_write'):
            write_statements.append(stmt)

    monkeypatch.setattr(snapshots, '_domain_snapshot', counted_snapshot)
    monkeypatch.setattr(rule_map_module, 'mask_token', checked_mask_token)
    event.listen(h.app.state.engine, 'before_cursor_execute', on_sql)
    try:
        resp = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
            'kind': 'shift.update', 'payload': add_payload, 'expected_revision': w['revision']})
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', on_sql)
    assert resp.status_code == 200, resp.text
    saved = resp.json()

    def count_verbs(stmts):
        verbs = Counter()
        for stmt in stmts:
            lower = stmt.lstrip().lower()
            if lower.startswith('select') and 'from workspace_baselines' in lower:
                verbs['select_baseline'] += 1
            elif lower.startswith('update workspaces'):
                verbs['update_workspace'] += 1
            elif lower.startswith('update shifts'):
                verbs['update_shift'] += 1
            elif lower.startswith('delete from shift_services'):
                verbs['delete_shift_services'] += 1
            elif lower.startswith('insert into shift_services'):
                verbs['insert_shift_services'] += 1
        return verbs

    sql_verbs = count_verbs(statements)
    write_sql_verbs = count_verbs(write_statements)

    # Preparation uses CASE-guarded cache-hit checks off-writer; write tx checks metadata once without reading payload and writes once.
    assert write_sql_verbs['select_baseline'] <= 1, write_sql_verbs
    assert not any('canonical_payload' in stmt.lower() for stmt in write_statements), write_statements
    assert not any('from workspace_baselines' in stmt.lower() and 'canonical_payload' in stmt.lower()
                   and 'case when' not in stmt.lower()
                   for stmt in statements), [stmt for stmt in statements if 'workspace_baselines' in stmt.lower()]
    assert write_sql_verbs['update_workspace'] == 1, write_sql_verbs
    assert write_sql_verbs['update_shift'] == 1, write_sql_verbs
    assert sql_verbs['delete_shift_services'] == 0, sql_verbs
    assert sql_verbs['insert_shift_services'] == 0, sql_verbs
    assert len(snapshot_calls) == 2 and not any(in_write for in_write, _, _ in snapshot_calls), snapshot_calls
    assert mask_basis_seen and all(mask_basis_seen)

    # Verify exact parity against fresh uncached snapshot, worker revalidation, and scope without _mask_token_basis.
    from apps.worker.main import process_one
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        fresh = snapshots.domain_snapshot(db, row)
        expected_validation = planning.revalidate(db, row, store=False, include_internal=True)
        assert row.validation == expected_validation
        target = next(sh for sh in fresh['shifts'] if sh['id'] == shift['id'])
        without_basis = validation_scope.bounded_assignment_scope(fresh, [target], [target])
        with_basis = validation_scope.bounded_assignment_scope(planning._with_mask_token_basis(fresh), [target], [target])
        assert with_basis == without_basis


def test_draft_move_and_swap_avoid_full_workspace_reread_after_write(h, monkeypatch):
    w = h.workspace('Fast move/swap proof')
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
                people=[h.seed['people'][0]])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                people=[h.seed['people'][1]])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                people=[])['workspace']
    shifts = h.detail(w)['shifts']
    s0, s1, s2 = shifts[0], shifts[1], shifts[2]

    content_calls, swap_passes, move_passes = [], [], []
    real_content, real_swap, real_move = planning.workspace_content, planning.swap, planning.move

    def counted_content(*args, **kwargs):
        content_calls.append(True)
        return real_content(*args, **kwargs)

    def counted_swap(*args, **kwargs):
        swap_passes.append(True)
        return real_swap(*args, **kwargs)

    def counted_move(*args, **kwargs):
        move_passes.append(True)
        return real_move(*args, **kwargs)

    monkeypatch.setattr(planning, 'workspace_content', counted_content)
    monkeypatch.setattr(planning, 'swap', counted_swap)
    monkeypatch.setattr(planning, 'move', counted_move)
    swapped = h.command('coordinator', 'draft.swap', {
        'workspace_id': w['id'],
        'first_assignment_id': s0['participants'][0]['id'],
        'second_assignment_id': s1['participants'][0]['id'],
        'reason': 'Swap two synthetic duties',
    }, revision=w['revision'])
    # Exactly one workspace_content call per pass (never a second full reread after writing).
    assert len(content_calls) == len(swap_passes)
    after_swap = h.detail(swapped['workspace'])['shifts']
    assert [p['person_id'] for p in after_swap[0]['participants']] == [h.seed['people'][1]]
    assert [p['person_id'] for p in after_swap[1]['participants']] == [h.seed['people'][0]]

    content_calls.clear()
    worker_up(h)
    snap_calls = []
    real_domain_snapshot = snapshots._domain_snapshot

    def counted_move_snapshot(*args, **kwargs):
        snap_calls.append(bool(kwargs.get('complete_own_shifts')))
        return real_domain_snapshot(*args, **kwargs)

    monkeypatch.setattr(snapshots, '_domain_snapshot', counted_move_snapshot)
    moved = h.command('coordinator', 'draft.move', {
        'workspace_id': w['id'],
        'assignment_id': after_swap[0]['participants'][0]['id'],
        'target_shift_id': s2['id'],
        'reason': 'Move to open synthetic duty',
    }, revision=swapped['workspace']['revision'])
    # Exactly one workspace_content call per pass (propose_move only; never a second full reread for pairing authority),
    # and complete_own_shifts=True hits planning_preparation's snapshot cache across rollback rounds.
    assert len(content_calls) == len(move_passes)
    assert snap_calls.count(True) <= 2, f'Expected complete_own_shifts snapshot reuse across rollback rounds, got {snap_calls}'
    after_move = h.detail(moved['workspace'])['shifts']
    assert after_move[0]['participants'] == []
    assert [p['person_id'] for p in after_move[2]['participants']] == [h.seed['people'][1]]


def test_apply_generation_uses_bulk_assignment_deletes_and_shift_updates(h):
    w = h.workspace('Bulk apply proof')
    for day in range(4, 9):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00',
                    people=[h.seed['people'][0]])['workspace']
    before_shifts = h.detail(w)['shifts']
    assert len(before_shifts) == 5
    removals = [{'shift_id': sh['id'], 'assignment_id': sh['participants'][0]['id'],
                 'person_id': sh['participants'][0]['person_id']} for sh in before_shifts]
    additions = [{'shift_id': sh['id'], 'participant': {
        'person_id': h.seed['people'][1], 'start': sh['start'], 'end': sh['end']}} for sh in before_shifts]
    job = completed_proposal(h, w, additions, removals=removals)

    deletes = []
    shift_updates = []

    def on_sql(_conn, _cur, stmt, *_):
        lower = stmt.lstrip().lower()
        if lower.startswith('delete from assignments'):
            deletes.append(stmt)
        elif lower.startswith('update shifts'):
            shift_updates.append(stmt)

    event.listen(h.app.state.engine, 'before_cursor_execute', on_sql)
    try:
        applied = h.command('coordinator', 'generation.apply', {
            'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply 5 synthetic replacements',
        }, revision=w['revision'])
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', on_sql)

    assert applied['reconciliation']['status'] == 'applied'
    assert len(deletes) == 1, f'Expected 1 bulk DELETE FROM assignments for 5 removals, got {len(deletes)}'
    assert len(shift_updates) == 1, f'Expected 1 bulk UPDATE shifts for 5 shifts, got {len(shift_updates)}'
    after_shifts = h.detail(applied['workspace'])['shifts']
    assert [[p['person_id'] for p in sh['participants']] for sh in after_shifts] == [[h.seed['people'][1]]] * 5
    assert [sh['revision'] for sh in after_shifts] == [sh['revision'] + 1 for sh in before_shifts]

    undone = h.lifecycle(applied['workspace'], 'undo')['workspace']
    assert h.detail(undone)['shifts'] == before_shifts

    with transaction(h.app.state.engine) as db:
        apply_event = db.scalar(
            select(m.AuditEvent)
            .where(m.AuditEvent.department_id == h.seed['department_id'],
                   m.AuditEvent.action == 'generation.apply')
            .order_by(m.AuditEvent.seq.desc())
            .limit(1)
        )
        assert apply_event is not None
        recorded = {(entry['kind'], entry['id']): entry['revision']
                    for entry in apply_event.detail.get('input_changes', [])}
    for sh in before_shifts:
        removed_p = sh['participants'][0]
        assert recorded.get(('assignments', removed_p['id'])) == removed_p['revision']


def test_apply_generation_on_recurring_sessions_keeps_input_attribution_complete(h):
    from tests.test_series_overlap_api import candidate, reviewed

    spec = candidate(h, 'Synthetic recurring apply attribution')
    spec['definition']['usual_assignees_fixed'] = False
    series = reviewed(h, spec)
    w = h.workspace('Recurring apply attribution', start='2026-10-01', end='2026-10-15')
    w = h.command('coordinator', 'series.expand', {'workspace_id': w['id'], 'series_id': series['id']},
                  revision=w['revision'])['workspace']
    before_shifts = h.detail(w)['shifts'][:2]
    assert len(before_shifts) == 2
    assert all(sh['series_id'] == series['id'] and not sh['series_modified'] for sh in before_shifts)
    assert all([p['person_id'] for p in sh['participants']] == [h.seed['people'][0]] for sh in before_shifts)

    removals = [{'shift_id': sh['id'], 'assignment_id': sh['participants'][0]['id'],
                 'person_id': sh['participants'][0]['person_id']} for sh in before_shifts]
    additions = [{'shift_id': sh['id'], 'participant': {
        'person_id': h.seed['people'][1], 'start': sh['start'], 'end': sh['end'],
    }} for sh in before_shifts]
    job = completed_proposal(h, w, additions, removals=removals)
    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Replace recurring placements',
    }, revision=w['revision'])
    assert applied['reconciliation']['status'] == 'applied'

    with transaction(h.app.state.engine) as db:
        apply_event = db.scalar(
            select(m.AuditEvent)
            .where(m.AuditEvent.department_id == h.seed['department_id'],
                   m.AuditEvent.action == 'generation.apply')
            .order_by(m.AuditEvent.seq.desc())
            .limit(1)
        )
        assert apply_event is not None
        recorded = {(entry['kind'], entry['id']): entry['revision']
                    for entry in apply_event.detail.get('input_changes', [])}
    for sh in before_shifts:
        removed_p = sh['participants'][0]
        assert recorded.get(('assignments', removed_p['id'])) == removed_p['revision']
        assert recorded.get(('shifts', sh['id'])) == sh['revision'] + 1

    comparison = h.get('coordinator', f"/api/jobs/{job['id']}/input-changes")
    shift_changes = [row for row in comparison['changes'] if row['kind'] == 'shifts']
    assert {row['id'] for row in shift_changes} == {sh['id'] for sh in before_shifts}
    assert all(row['attribution_complete'] is True
               and (row['actor'] or {}).get('id') == h.seed['identities']['coordinator']
               for row in shift_changes)


def test_supervised_shift_create_and_update_succeed_without_stored_baseline(h):
    trainee, supervisor = h.seed['people'][0], h.seed['people'][1]
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01',
    })
    h.configure('mentorships', {
        'person_id': trainee, 'mentor_id': supervisor,
        'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'strength': 'required',
    }, role='coordinator')
    typ = h.configure('assignment_types', {'name': 'Supervised no-baseline duty', 'starts_on': '2020-01-01',
        'definition': {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
            'capability_id': h.seed['supervisor_capability'], 'trainees_per_supervisor': 1,
            'require_pairing': True}}})['record']
    with transaction(h.app.state.engine, write=True) as db:
        actor = h.seed['identities']['coordinator']
        legacy = m.Workspace(
            id=m.uid(), created_at=m.now(), department_id=h.seed['department_id'], created_by=actor,
            last_edited_by=actor, name='Legacy draft without baseline', starts_on=date(2026, 10, 4),
            ends_on=date(2026, 10, 11), status='draft', revision=1, content_revision=1,
        )
        db.add(legacy)
        db.flush()
        workspace = {'id': legacy.id, 'revision': legacy.revision}

    with transaction(h.app.state.engine) as db:
        assert workspace_baselines.latest(db, workspace['id']) is None

    # Create a supervised session with an unpaired trainee + supervisor (no worker running, no baseline).
    unpaired = [
        {'person_id': trainee, 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'},
        {'person_id': supervisor, 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'},
    ]
    created = h.command('coordinator', 'shift.create', {
        'workspace_id': workspace['id'],
        'assignment_type_id': typ['id'],
        'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]],
        'start': '2026-10-05T08:00:00+02:00',
        'end': '2026-10-05T12:00:00+02:00',
        'participants': unpaired,
    }, revision=workspace['revision'])
    workspace = created['workspace']
    shift_id = created['shift_id']
    created_shift = next(sh for sh in h.detail(workspace)['shifts'] if sh['id'] == shift_id)
    trainee_seat = next(p for p in created_shift['participants'] if p['person_id'] == trainee)
    assert trainee_seat['supervisor_person_id'] == supervisor

    # Update the same supervised session on the no-baseline draft (clearing and re-pairing, still no worker running).
    updated = h.command('coordinator', 'shift.update', {
        'workspace_id': workspace['id'],
        'shift_id': shift_id,
        'assignment_type_id': typ['id'],
        'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]],
        'start': '2026-10-05T08:00:00+02:00',
        'end': '2026-10-05T12:00:00+02:00',
        'participants': unpaired,
    }, revision=workspace['revision'])
    assert updated['shift_id'] == shift_id
    with transaction(h.app.state.engine) as db:
        assert workspace_baselines.latest(db, workspace['id']) is None


def test_verified_baseline_cache_tracks_workspace_revision_undo_rename_and_two_processes(h):
    workspace = h.shift(h.workspace('Two-process cache audit'),
                        start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00',
                        people=[h.seed['people'][0]])['workspace']
    engine_a = h.app.state.engine
    org_id = h.seed['organisation_id']

    # Warm Process A cache and verify monotonic workspace_revision is part of the cache key.
    with transaction(engine_a) as db:
        snap_a1 = snapshots.domain_snapshot(db, db.get(m.Workspace, workspace['id']))
    cached_key_a, _ = workspace_baselines._cached_baseline_entry(workspace_baselines.ref(engine_a), org_id, workspace['id'])
    assert cached_key_a is not None
    with transaction(engine_a) as db:
        row_b1 = workspace_baselines.latest(db, workspace['id'], include_payload=False)
        assert cached_key_a[4] == row_b1.id
        assert cached_key_a[5] == row_b1.payload_hash
        assert cached_key_a[6] == row_b1.workspace_revision

    # Perform an edit + Undo (content_revision changes, workspace.revision advances monotonically).
    edited = h.shift(workspace, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00',
                     people=[h.seed['people'][1]])['workspace']
    undone = h.lifecycle(edited, 'undo')['workspace']
    assert undone['revision'] > edited['revision'] > workspace['revision']

    # Simulate Process B using a separate SQLAlchemy engine against the same database file:
    # rename the workspace and capture a refreshed baseline from Process B's DB view.
    engine_b = make_engine(str(engine_a.url))
    try:
        # Process B has an independent engine identity and never collides with Process A's cache entry.
        assert workspace_baselines._cached_baseline_entry(workspace_baselines.ref(engine_b), org_id, workspace['id']) == (None, None)
        with transaction(engine_b, write=True) as db_b:
            ws_b = db_b.get(m.Workspace, undone['id'])
            ws_b.name = 'Renamed in process B'
            ws_b.revision += 1
            workspace_baselines.capture_draft_baseline(db_b, ws_b, h.seed['identities']['coordinator'])
            refreshed_rev = ws_b.revision

        # Process A validates against DB on every read (id, payload_hash, workspace_revision) and sees both changes.
        with transaction(engine_a) as db_a:
            snap_a2 = snapshots.domain_snapshot(db_a, db_a.get(m.Workspace, undone['id']))
        assert snap_a2['workspace']['name'] == 'Renamed in process B'
        assert snap_a2['baseline']['id'] != snap_a1['baseline']['id']
        cached_key_a2, _ = workspace_baselines._cached_baseline_entry(workspace_baselines.ref(engine_a), org_id, workspace['id'])
        assert cached_key_a2 is not None and cached_key_a2[6] == refreshed_rev and cached_key_a2[6] > cached_key_a[6]
    finally:
        engine_b.dispose()


def test_verified_baseline_row_state_is_cleared_on_drop_eviction_reset_and_gc(h, monkeypatch):
    w1 = h.shift(h.workspace('State drop draft one'))['workspace']
    w2 = h.shift(h.workspace('State drop draft two'))['workspace']
    engine = h.app.state.engine
    org_id = h.seed['organisation_id']

    with transaction(engine) as db:
        # 1. Dropping workspace rows clears both `_baseline_rows` and `_verified_baseline_state[id(row)]`.
        r1 = workspace_baselines.latest_for_verified(db, w1['id'], org_id)
        workspace_baselines.baseline_rows(db)[(w1['id'], w1['revision'])] = r1
        assert id(r1) in db.info.get('_verified_baseline_state', {})
        workspace_baselines.clear_baseline_rows(db, w1['id'])
        assert (w1['id'], w1['revision']) not in db.info.get('_baseline_rows', {})
        assert id(r1) not in db.info.get('_verified_baseline_state', {})

        # 2. Evicting an entry from the transaction LRU clears any matching `id(row)` state too.
        r1 = workspace_baselines.latest_for_verified(db, w1['id'], org_id)
        workspace_baselines.verify_in_transaction(db, r1)
        assert id(r1) not in db.info.get('_verified_baseline_state', {})
        workspace_baselines._set_baseline_state(db, r1, w1['id'], ('org', org_id))
        assert id(r1) in db.info['_verified_baseline_state']
        small = type('S', (), {'verified_baseline_cache_entries': 1})()
        monkeypatch.setattr(engine, 'get_execution_options', lambda: {'rota_write_settings': small})
        r2 = workspace_baselines.latest_for_verified(db, w2['id'], org_id)
        workspace_baselines.verify_in_transaction(db, r2)
        assert id(r1) not in db.info['_verified_baseline_state']
        assert id(r2) not in db.info['_verified_baseline_state']

        # 3. A garbage-collected row's `id(row)` state is pruned automatically (never stale on id reuse).
        class FakeRow:
            id = 'fake-b'
            payload_hash = 'fake-h'
        temp = FakeRow()
        temp_id = id(temp)
        workspace_baselines._set_baseline_state(db, temp, w1['id'], ('org', org_id))
        assert temp_id in db.info['_verified_baseline_state']
        del temp
        gc.collect()
        workspace_baselines._prune_dead_baseline_state(db.info['_verified_baseline_state'])
        assert temp_id not in db.info['_verified_baseline_state']

        # 4. Full clear removes both row cache and state together.
        workspace_baselines._set_baseline_state(db, r2, w2['id'], ('org', org_id))
        workspace_baselines.clear_baseline_rows(db)
        assert '_baseline_rows' not in db.info
        assert '_verified_baseline_state' not in db.info


def test_verified_baseline_state_cannot_cross_rows_on_reused_address(h, monkeypatch):
    """A reused object address never makes row 1's payload available to row 2."""
    w1 = h.shift(h.workspace('Address reuse baseline one'))['workspace']
    w2 = h.shift(h.workspace('Address reuse baseline two'))['workspace']
    engine = h.app.state.engine
    org_id = h.seed['organisation_id']
    real_id = id
    known = []

    def reused_address(value):
        if not isinstance(value, m.WorkspaceBaseline):
            return real_id(value)
        for stored_ref, token in known:
            if stored_ref() is value:
                return token
        dead = next((item for item in known if item[0]() is None), None)
        if dead is not None:
            known.remove(dead)
        token = dead[1] if dead is not None else real_id(value)
        known.append((weakref.ref(value), token))
        return token

    monkeypatch.setattr(workspace_baselines, 'id', reused_address, raising=False)
    # Keep the stale entry in place so this reproduces the old unguarded
    # ``state.pop(id(row))`` path after row 1 has been collected.
    monkeypatch.setattr(workspace_baselines, '_prune_dead_baseline_state', lambda state: None)

    with transaction(engine) as db:
        row1 = workspace_baselines.latest_for_verified(db, w1['id'], org_id)
        payload1 = workspace_baselines.verify_in_transaction(db, row1)
        old_id = workspace_baselines.id(row1)
        workspace_baselines._set_baseline_state(db, row1, w1['id'], ('raw', org_id, payload1))
        db.expunge(row1)
        del row1
        gc.collect()

        row2 = workspace_baselines.latest(db, w2['id'])
        assert workspace_baselines.id(row2) == old_id, 'deterministic allocator must reuse row 1 address for row 2'
        row2_payload = deepcopy(row2.canonical_payload)
        row2_payload['address_reuse_marker'] = w2['id']
        workspace_baselines.set_committed_value(row2, 'canonical_payload', row2_payload)
        workspace_baselines.set_committed_value(row2, 'payload_hash', workspace_baselines.snapshot_hash(row2_payload))
        stale = db.info['_verified_baseline_state']
        legacy_entry = stale.pop(workspace_baselines.id(row2), None)
        assert legacy_entry is not None
        assert legacy_entry[4][2] == payload1
        stale[workspace_baselines.id(row2)] = legacy_entry

        payload2 = workspace_baselines.verify_in_transaction(db, row2)
        assert payload2 == workspace_baselines.verify(row2)
        assert payload2 != payload1
        assert payload2['address_reuse_marker'] == w2['id']

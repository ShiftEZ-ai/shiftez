"""A command reuses rows its own transaction already read; every check, stamp and reader projection still runs."""
from collections import Counter
from uuid import uuid4

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planning
from tests.test_generation_apply_scale import completed_proposal
from tests.test_overtime_offered_api import observed_offer as observed_offer
from tests.test_staff_wishes import wish

POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)
both = pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)


def proposal(h):
    """A one-session draft and a completed proposal that staffs it with a person holding a wish on that day."""
    w = h.shift(h.workspace(), people=[])['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    session, = h.detail(w)['shifts']
    job = completed_proposal(h, w, [{'shift_id': session['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': session['start'], 'end': session['end']}}])
    return w, session, job


def apply(h, w, job, key):
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json={
        'kind': 'generation.apply', 'expected_revision': w['revision'],
        'payload': {'workspace_id': w['id'], 'job_id': job['id'], 'reason': 'Apply the synthetic proposal'}})
    assert response.status_code == 200, response.text
    return response.json()


@both
def test_an_applied_proposal_answers_with_the_seats_a_reread_gives_and_replays_only_while_current(h):
    w, session, job = proposal(h)
    key = str(uuid4())
    saved = apply(h, w, job, key)
    assert saved['reconciliation']['status'] == 'applied' and saved['job']['status'] == 'applied'
    assert 'seat_currency' not in saved and 'workspace_reread_required' not in saved
    assert saved['workspace']['revision'] == w['revision'] + 1 and saved['workspace']['can_undo']
    reread = h.detail(w)
    row, = reread['shifts']
    seat, = row['participants']
    assert seat['person_id'] == h.seed['people'][0] and seat['rank'] and seat['wish_effects']
    for rows in (saved['shifts'], saved['delta']['shifts']):
        assert [patched['participants'] for patched in rows] == [row['participants']]
    assert reread['workspace']['revision'] == saved['workspace']['revision']
    # The stored stamp is the revision the save produced, never the one it started from.
    with transaction(h.app.state.engine) as db:
        receipt = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        assert receipt.result['seat_currency'] == {
            'revisions': {w['id']: db.get(m.Workspace, w['id']).revision},
            'input_revision': organisation.input_revision, 'availability_revision': organisation.availability_revision}
        assert not any(name in p for s in receipt.result['shifts'] for p in s['participants']
                       for name in ('rank', 'wish_effects'))
    assert apply(h, w, job, key)['shifts'] == saved['shifts']
    # Undo takes the proposal off again; the replay then names no one and asks for a reread.
    h.lifecycle(saved['workspace'], 'undo')
    assert not h.detail(w)['shifts'][0]['participants']
    stale = apply(h, w, job, key)
    assert stale['workspace_reread_required'] is True and stale['shifts'] == [] and stale['delta'] is None
    assert h.seed['people'][0] not in str({name: stale.get(name) for name in ('shifts', 'delta', 'issues', 'validation')})


@both
def test_a_reader_who_loses_access_while_applying_gets_only_the_acknowledgement(h, monkeypatch):
    """The reply is projected for the reader as they are after the save, by the one session and role check."""
    from apps.api import commands
    w, _, job = proposal(h)
    real = commands.execute

    def revoked_after_the_save(*args, **kwargs):
        result = real(*args, **kwargs)
        with transaction(h.app.state.engine, write=True) as db:
            for binding in db.scalars(select(m.RoleBinding).where(
                    m.RoleBinding.identity_id == h.seed['identities']['coordinator'])):
                binding.revoked = True
        return result
    monkeypatch.setattr('apps.api.main.execute', revoked_after_the_save)
    body = apply(h, w, job, str(uuid4()))
    assert set(body) <= {'workspace', 'workspace_reread_required', 'delta', 'shifts', 'removed_shift_ids'}
    assert body['workspace_reread_required'] is True and body['shifts'] == [] and body['delta'] is None


@both
def test_an_apply_saves_the_rota_row_once_with_its_check(h):
    w, _, job = proposal(h)
    writes = Counter()

    def counted(_connection, _cursor, statement, *_):
        words = statement.split()
        if words[0] in ('INSERT', 'UPDATE'):
            writes[words[2 if words[0] == 'INSERT' else 1]] += 1
    event.listen(h.app.state.engine, 'before_cursor_execute', counted)
    try:
        saved = apply(h, w, job, str(uuid4()))
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', counted)
    assert writes['workspaces'] == writes['workspace_read_projections'] == writes['change_sets'] == 1, writes
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        change = db.get(m.ChangeSet, saved['workspace']['undo_change_id'])
        assert (row.revision, row.content_revision) == (w['revision'] + 1, w['content_revision'] + 1)
        assert change.resulting_content_revision == row.content_revision and not change.undone
        assert row.validation['fingerprint'] == snapshots.domain_snapshot(db, row)['fingerprint']


@both
def test_full_fingerprint_addition_reads_catalogue_once_before_writing(h, monkeypatch, record_property):
    """Run the same authenticated preparation twice. Only the second plan reaches the writer."""
    from apps.api.services import planning_preparation
    from tests.clock_support import freeze_clock
    from tests.test_shift_update_currency import edit_payload

    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    wish(h, '2026-10-04')
    before = h.snapshot(w)
    shift, = before['shifts']
    person = h.seed['people'][0]
    payload = edit_payload(w, shift, participants=[{
        'person_id': person, 'start': shift['start'], 'end': shift['end']}])
    prepare = planning_preparation.prepare_then_replay
    snapshot = snapshots._domain_snapshot_cached
    engine = h.app.state.engine
    counts = {}

    def trial(mode, kind, attempt, options):
        reads = counts[mode] = Counter()
        completed = False

        def count(_connection, _cursor, statement, *_args):
            if completed:
                return
            sql = ' '.join(statement.lower().split())
            if sql.startswith('select distinct shifts.assignment_type_id, shifts.location_id'):
                reads['types_and_places'] += 1
            elif sql.startswith('select distinct shift_services.service_id'):
                reads['services'] += 1
            elif 'union all' in sql and 'from rule_source_bindings' in sql:
                reads['catalogue' if 'from assignment_types' in sql else 'lineage'] += 1

        def observe(db, row, *args, **kwargs):
            nonlocal completed
            if mode == 'fresh':
                kwargs.pop('_prewrite', None)
            data = snapshot(db, row, *args, **kwargs)
            if db.info['_planning_preparation']['next_snapshot'] == 2:
                completed = True
            return data

        with monkeypatch.context() as patch:
            patch.setattr(snapshots, '_domain_snapshot_cached', observe)
            event.listen(engine, 'before_cursor_execute', count)
            try:
                return prepare(kind, attempt, **options)
            finally:
                event.remove(engine, 'before_cursor_execute', count)

    def measured(kind, attempt, **options):
        assert kind == 'shift.update'
        fresh = trial('fresh', kind, attempt, options)
        reused = trial('reuse', kind, attempt, options)
        for index in (0, 1):
            assert fresh['prepared_snapshots'][index][0] == reused['prepared_snapshots'][index][0]
            assert fresh['restored_snapshots'][index] == reused['restored_snapshots'][index]
        assert reused['restored_snapshots'][0]['wishes'] == before['wishes'] != []
        assert reused['restored_snapshots'][1]['focus_ids'] == []
        return reused

    key = str(uuid4())
    with monkeypatch.context() as patch:
        patch.setattr(planning_preparation, 'prepare_then_replay', measured)
        saved = h.command('coordinator', 'shift.update', payload, revision=w['revision'], key=key,
                          expected_fingerprint=before['fingerprint'], hydrate_validation=False)['workspace']
    record_property('draft_prewrite_reads', str(counts))
    assert counts['fresh'] == Counter(types_and_places=2, services=2, lineage=2, catalogue=2)
    assert counts['reuse'] == Counter(lineage=1, catalogue=1)
    assert saved['revision'] == w['revision'] + 1
    assert [p['person_id'] for p in h.detail(w)['shifts'][0]['participants']] == [person]
    with transaction(engine) as db:
        row = db.get(m.Workspace, w['id'])
        assert row.validation['fingerprint'] == snapshots.domain_snapshot(db, row)['fingerprint']
        receipt = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        audit, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'shift.update'))
        assert audit.detail['receipt_id'] == receipt.id
    h.lifecycle(saved, 'undo')
    assert h.detail(w)['shifts'][0]['participants'] == []


@both
def test_held_sessions_and_sources_build_the_same_snapshot_as_fresh_reads(h):
    w = h.shift(h.workspace())['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        fresh = snapshots.domain_snapshot(db, row)
        assert fresh['wishes']
        held = snapshots.workspace_content(db, row)['shifts']
        assert snapshots.domain_snapshot(db, row, own_shifts=held, complete_own_shifts=True) == fresh
        sources = {}
        first = snapshots.domain_snapshot(db, row, edit_sources=sources)
        assert first['wishes'] == snapshots.domain_snapshot(db, row, edit_sources=sources)['wishes'] == fresh['wishes']
        assert first['fingerprint'] == fresh['fingerprint']
        # The verified baseline answers the hint exactly as its own read does.
        reused = snapshots._baseline_hint(db, row)
    with transaction(h.app.state.engine) as db:
        assert reused == snapshots._baseline_hint(db, db.get(m.Workspace, w['id']))


@both
def test_the_wishes_of_one_edit_are_read_again_for_other_dates_or_state(h):
    w = h.shift(h.workspace())['workspace']
    wish(h, '2026-10-04', kind='prefer_off')
    with transaction(h.app.state.engine) as db, db.no_autoflush:
        row, sources = db.get(m.Workspace, w['id']), {}
        assert snapshots.domain_snapshot(db, row, own_shifts=[], edit_sources=sources, include_manifest=False)['wishes']
        key = sources['wishes'][0]
        with db.no_autoflush:
            row.starts_on = row.starts_on.replace(day=5)
            moved = snapshots._domain_snapshot(db, row, own_shifts=[], _edit_sources=sources, include_manifest=False)
        assert sources['wishes'][0] != key and moved['wishes'] == []
        db.rollback()


def test_an_edit_nothing_observes_is_asked_about_once_and_only_when_the_query_sees_it(h):
    w = h.shift(h.workspace(), people=[])['workspace']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, w['id'])
        before = snapshots.workspace_content(db, row)
        assert planning.observation_neutral_edit(db, row, before) is True
        with db.no_autoflush:
            assert planning.observation_neutral_edit(db, row, before) is False


def test_applying_a_proposal_still_checks_overtime_observations(h, observed_offer, monkeypatch):
    """An offer makes the department observed: the full before-and-after comparison runs for Apply too."""
    w, _, job = proposal(h)
    calls, real = [], planning.observation_neutral_edit

    def checked(db, workspace, before):
        calls.append(real(db, workspace, before))
        return calls[-1]
    compared = []
    from apps.api.services import overtime_availability
    comparison = overtime_availability.draft_observations_unchanged

    def compare(*args):
        compared.append(comparison(*args))
        return compared[-1]
    monkeypatch.setattr(planning, 'observation_neutral_edit', checked)
    monkeypatch.setattr(overtime_availability, 'draft_observations_unchanged', compare)
    apply(h, w, job, str(uuid4()))
    assert calls == compared == [True]


@both
def test_copied_sessions_are_checked_without_a_read_and_match_a_fresh_check(h, monkeypatch):
    source = h.shift(h.workspace())['workspace']
    reads, real = Counter(), snapshots.shift_records

    def counted(db, rows, **options):
        found = real(db, rows, **options)
        reads.update({row['workspace_id'] for row in found})
        return found
    monkeypatch.setattr(snapshots, 'shift_records', counted)
    copied = h.command('coordinator', 'workspace.create', {'name': 'Synthetic copy', 'starts_on': '2026-10-11',
        'ends_on': '2026-10-18', 'source_workspace_id': source['id'], 'source_revision': source['revision'],
        'copy_people': True}, hydrate_validation=False)
    assert reads[copied['workspace']['id']] == 0, 'The copied sessions are known; nothing reads them back'
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, copied['workspace']['id'])
        fresh = snapshots.domain_snapshot(db, row)
        assert row.validation['fingerprint'] == fresh['fingerprint']
        assert [p['person_id'] for s in fresh['shifts'] if s['id'] in fresh['focus_ids']
                for p in s['participants']] == [h.seed['people'][0]]


@both
def test_the_session_limit_counts_the_sessions_an_expansion_adds(h, monkeypatch):
    from tests.test_series_reconciliation import template
    series = template(h)  # three days a week
    w = h.shift(h.workspace())['workspace']
    payload = {'workspace_id': w['id'], 'series_id': series['id']}
    monkeypatch.setattr(planning, 'MAX_SHIFTS', 3)
    refused = h.command('coordinator', 'series.expand', payload, revision=w['revision'], status=422)
    assert refused['error']['code'] == 'WORKSPACE_LIMIT' and len(h.detail(w)['shifts']) == 1
    monkeypatch.setattr(planning, 'MAX_SHIFTS', 4)
    h.command('coordinator', 'series.expand', payload, revision=w['revision'])
    assert len(h.detail(w)['shifts']) == 4


def test_workspace_copy_reuses_prepared_summary_source_content_and_baseline(h, monkeypatch):
    """Copying a rota computes fix_list, reads source sessions, and hashes baseline dependencies once across prepare+replay."""
    from apps.api import baseline_manifest, workspace_baselines
    from packages.domain import rota_summary as rs

    source = h.shift(h.workspace())['workspace']
    counts = Counter()

    real_remember = rs.remember_fix_list
    real_fix_list = rs.fix_list
    real_ws_content = planning.workspace_content
    real_shift_records = snapshots.shift_records
    real_snapshot_inputs = workspace_baselines.snapshot_inputs
    real_row_hash = baseline_manifest.row_hash

    def counted_remember(*args, **kwargs):
        counts['remember_fix_list'] += 1
        return real_remember(*args, **kwargs)

    def counted_fix_list(*args, **kwargs):
        counts['fix_list'] += 1
        return real_fix_list(*args, **kwargs)

    def counted_ws_content(db, workspace, *args, **kwargs):
        if workspace.id == source['id']:
            counts['source_workspace_content'] += 1
        return real_ws_content(db, workspace, *args, **kwargs)

    def counted_shift_records(db, rows, **kwargs):
        found = real_shift_records(db, rows, **kwargs)
        if any(row['workspace_id'] == source['id'] for row in found):
            counts['source_shift_records'] += 1
        return found

    def counted_snapshot_inputs(*args, **kwargs):
        counts['baseline_snapshot_inputs'] += 1
        return real_snapshot_inputs(*args, **kwargs)

    def counted_row_hash(*args, **kwargs):
        counts['manifest_row_hash'] += 1
        return real_row_hash(*args, **kwargs)

    monkeypatch.setattr(rs, 'remember_fix_list', counted_remember)
    monkeypatch.setattr(rs, 'fix_list', counted_fix_list)
    monkeypatch.setattr(planning, 'workspace_content', counted_ws_content)
    monkeypatch.setattr(snapshots, 'shift_records', counted_shift_records)
    monkeypatch.setattr(workspace_baselines, 'snapshot_inputs', counted_snapshot_inputs)
    monkeypatch.setattr(baseline_manifest, 'row_hash', counted_row_hash)

    copied = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic reused copy',
        'starts_on': '2026-10-11',
        'ends_on': '2026-10-18',
        'source_workspace_id': source['id'],
        'source_revision': source['revision'],
        'copy_people': True,
    }, hydrate_validation=False)

    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, copied['workspace']['id'])
        baseline = workspace_baselines.latest(db, row.id)
        assert baseline is not None
        verified = workspace_baselines.verify_in_transaction(db, baseline)
        assert verified['organisation']['id'] == h.seed['organisation_id']
        manifest, evidence = baseline_manifest.require_intact_manifest(db, baseline.id)
        assert manifest is not None and len(evidence) == manifest.dependency_count

    assert counts['remember_fix_list'] == 1, counts
    assert counts['fix_list'] == 1, counts
    assert counts['source_workspace_content'] == 1, counts
    assert counts['source_shift_records'] == 1, counts
    assert counts['baseline_snapshot_inputs'] == 1, counts
    assert counts['manifest_row_hash'] == manifest.dependency_count, counts

    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, copied['workspace']['id'])
        # Exact parity of stored fix_list_state and fix_list_delta against a fresh remember_fix_list pass.
        fresh_check = {k: v for k, v in row.validation.items() if k not in ('fix_list_state', 'fix_list_delta')}
        real_remember(None, fresh_check)
        assert row.validation['fix_list_state'] == fresh_check['fix_list_state']
        assert row.validation['fix_list_delta'] == fresh_check['fix_list_delta']

    # Exact field-by-field/type parity of the persisted WorkspaceBaseline & manifest against a fresh capture.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, copied['workspace']['id'])
        baseline = workspace_baselines.latest(db, row.id)
        assert baseline is not None
        assert isinstance(baseline.dependency_closure, dict)
        fresh = workspace_baselines.capture(
            db, row, h.seed['identities']['coordinator'],
            workspace_revision=row.revision + 1,
            reason='Captured draft baseline on creation',
        )
        for column in (
            'department_id', 'workspace_id', 'schema_version', 'scope_mode',
            'requested_sources', 'included_sources', 'omitted_sources',
            'dependency_closure', 'source_revisions', 'followed',
            'safety_receipts', 'canonical_payload', 'payload_hash', 'actor_id',
        ):
            saved_val = getattr(baseline, column)
            fresh_val = getattr(fresh, column)
            assert type(saved_val) is type(fresh_val), (column, type(saved_val), type(fresh_val))
            assert saved_val == fresh_val, column
        assert type(baseline.provenance) is type(fresh.provenance) is dict
        assert {k: v for k, v in baseline.provenance.items() if k != 'captured_at'} == {
            k: v for k, v in fresh.provenance.items() if k != 'captured_at'
        }
        saved_manifest, saved_evidence = baseline_manifest.require_intact_manifest(db, baseline.id)
        fresh_manifest, fresh_evidence = baseline_manifest.require_intact_manifest(db, fresh.id)
        for column in ('department_id', 'workspace_id', 'schema_version', 'dependency_count',
                       'source_counts', 'manifest_hash', 'completeness'):
            saved_val = getattr(saved_manifest, column)
            fresh_val = getattr(fresh_manifest, column)
            assert type(saved_val) is type(fresh_val), (column, type(saved_val), type(fresh_val))
            assert saved_val == fresh_val, column
        assert saved_evidence == fresh_evidence
        db.rollback()

    preview = h.client('coordinator').get(f"/api/workspaces/{copied['workspace']['id']}/baseline/refresh-preview")
    assert preview.status_code == 200, preview.text
    assert isinstance(preview.json()['baseline']['dependency_closure'], dict)


def test_workspace_copy_replay_fails_closed_when_baseline_inputs_change_between_prepare_and_replay(h, monkeypatch):
    """If a department input changes between prepare and replay, replay recomputes the baseline fresh and never commits stale inputs."""
    from apps.api import workspace_baselines
    from apps.api.services import planning_preparation

    source = h.shift(h.workspace())['workspace']
    mutated = {'done': False}
    snapshot_input_calls = 0
    real_snapshot_inputs = workspace_baselines.snapshot_inputs
    real_restore = planning_preparation.restore_replay

    def counted_snapshot_inputs(*args, **kwargs):
        nonlocal snapshot_input_calls
        snapshot_input_calls += 1
        return real_snapshot_inputs(*args, **kwargs)

    # Inject a concurrent department input change after prepare+compute, before replay acquires the writer lock.
    def mutate_between_prepare_and_replay(plan, *args, **kwargs):
        if plan.get('kind') == 'workspace.create' and not mutated['done']:
            mutated['done'] = True
            with transaction(h.app.state.engine, write=True) as other:
                svc = other.get(m.Service, h.seed['services'][0])
                svc.name = 'Concurrent Updated Service'
        return real_restore(plan, *args, **kwargs)

    monkeypatch.setattr(workspace_baselines, 'snapshot_inputs', counted_snapshot_inputs)
    monkeypatch.setattr(planning_preparation, 'restore_replay', mutate_between_prepare_and_replay)

    copied = h.command('coordinator', 'workspace.create', {
        'name': 'Copy with concurrent input change',
        'starts_on': '2026-10-11',
        'ends_on': '2026-10-18',
        'source_workspace_id': source['id'],
        'source_revision': source['revision'],
        'copy_people': True,
    }, hydrate_validation=False)
    assert mutated['done'] is True
    assert snapshot_input_calls == 2, 'Replay must fall back to a fresh baseline capture when inputs changed'
    with transaction(h.app.state.engine) as db:
        baseline = workspace_baselines.latest(db, copied['workspace']['id'])
        verified = workspace_baselines.verify_in_transaction(db, baseline)
        assert verified['services'][h.seed['services'][0]]['name'] == 'Concurrent Updated Service'


def test_workspace_copy_replay_fails_closed_when_source_workspace_changes_between_prepare_and_replay(h, monkeypatch):
    """If the source rota content changes between prepare and replay, replay re-reads it fresh instead of reusing cached content."""
    from apps.api.services import planning_preparation

    source = h.shift(h.workspace())['workspace']
    mutated = {'done': False}
    source_reads = 0
    real_ws_content = planning.workspace_content
    real_restore = planning_preparation.restore_replay

    def counted_ws_content(db, workspace, *args, **kwargs):
        nonlocal source_reads
        if workspace.id == source['id']:
            source_reads += 1
        return real_ws_content(db, workspace, *args, **kwargs)

    def mutate_source_between_prepare_and_replay(plan, *args, **kwargs):
        if plan.get('kind') == 'workspace.create' and not mutated['done']:
            mutated['done'] = True
            with transaction(h.app.state.engine, write=True) as other:
                ws = other.get(m.Workspace, source['id'])
                ws.content_revision += 1
        return real_restore(plan, *args, **kwargs)

    monkeypatch.setattr(planning, 'workspace_content', counted_ws_content)
    monkeypatch.setattr(planning_preparation, 'restore_replay', mutate_source_between_prepare_and_replay)

    h.command('coordinator', 'workspace.create', {
        'name': 'Copy with concurrent source change',
        'starts_on': '2026-10-11',
        'ends_on': '2026-10-18',
        'source_workspace_id': source['id'],
        'source_revision': source['revision'],
        'copy_people': True,
    }, hydrate_validation=False)
    assert mutated['done'] is True
    assert source_reads == 2, 'Replay must re-read fork_source fresh when source content_revision changed'

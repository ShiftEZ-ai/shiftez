"""Custom Auto-schedule search budget and stopping settings survive worker recovery (issue #4638)."""
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from ortools.sat.python import cp_model

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.main import create_app
from apps.api.services import generation_sequence
from apps.worker import main as worker
from packages.domain import cp_sat, solver_control
from packages.domain.solver_control import SolverControl, StopGraceExpired
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from tests.clock_support import freeze_clock
from tests.test_staff_wishes import department_settings
from tests.unit_seed import SqliteScenarioPool, _apply_cookies, _snapshot_cookies
from fastapi.testclient import TestClient


def _base_setup(h):
    for role in ('coordinator', 'admin', 'approver'):
        h.client(role)


@pytest.fixture(scope='module')
def _recovery_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('worker-recovery-search-settings'), template_path, seed,
                              base_setup=_base_setup)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(_recovery_pool):
    harness = _recovery_pool.prepare_test()
    if harness.settings.generation_engine != 'cp_sat':
        saved = {role: _snapshot_cookies(client) for role, client in harness.clients.items()}
        for client in list(harness.clients.values()):
            client.close()
        harness.clients.clear()
        harness.app.state.engine.dispose()
        harness.settings = replace(harness.settings, generation_engine='cp_sat')
        harness.app = create_app(harness.settings)
        for role, cookies in saved.items():
            client = TestClient(harness.app, base_url=harness.settings.public_origin)
            client.headers['origin'] = harness.settings.public_origin
            _apply_cookies(client, cookies)
            harness.clients[role] = client
    return harness


def _set_department_defaults(h, overrides):
    me = h.get('admin', '/api/me')
    current = dict(me['department'].get('generation_defaults') or {})
    return h.command('admin', 'department.settings', {
        **department_settings(h),
        'generation_defaults': {**current, **overrides},
    }, h.seed['department_id'], me['organisation']['revision'])


def _expire_lease(db, job_id):
    job = db.get(m.Job, job_id)
    expired = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 5)
    job.started_at = job.heartbeat_at = expired


def _create_draft_with_shift(h, *, start='2026-10-05T08:00:00+00:00', end='2026-10-05T12:00:00+00:00'):
    workspace = h.workspace()
    return h.shift(workspace, start=start, end=end, people=[])['workspace']


def _create_custom_generation_job(h, workspace, options):
    return h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'],
        'kind': 'generation',
        'generation_options': options,
    }, revision=workspace['revision'])['job']


def test_worker_recovery_preserves_extended_budget_on_pre_search_exit(h, monkeypatch):
    """Add time accepted before recovery must remain the run's time_limit_seconds even if recovery stops before _search."""
    _set_department_defaults(h, {
        'search_minutes': 5, 'max_search_minutes': 60,
        'stop_without_improvement_seconds': 10, 'fairness_plateau_seconds': 15,
    })
    workspace = _create_draft_with_shift(h)
    job = _create_custom_generation_job(h, workspace, {
        'search_minutes': 2, 'stop_without_improvement_seconds': 0, 'fairness_plateau_seconds': 0,
    })
    job_id, engine = job['id'], h.app.state.engine

    # Attempt 1 claims and prepares, then operator adds 4 minutes (total 6 min = 360 s) before worker loss.
    claim = retry_write(engine, worker.claim_job)
    assert claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    extended = h.command('coordinator', 'job.add_time', {'minutes': 4, 'reason': 'Allow more search'}, job_id)['job']
    assert extended['search_control']['minutes'] == 6
    retry_write(engine, lambda db: _expire_lease(db, job_id))

    # Attempt 2 is stopped during preparation (before _search installs control.search_budget).
    def stop_during_prepare(*args, **kwargs):
        raise StopGraceExpired()

    monkeypatch.setattr(cp_sat, '_prepare', stop_during_prepare)
    assert worker.process_one(engine, settings=h.settings, solver_workers=1)

    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.search_control['minutes'] == 6
        assert row.result['time_limit_seconds'] == 360
        assert row.input_snapshot['generation_options']['stop_without_improvement_seconds'] == 0
    detail = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert detail['effective_options']['stop_without_improvement_seconds'] == 0
    assert detail['search_control']['minutes'] == 6


def test_worker_recovery_passes_extended_budget_to_repair_minima(h, monkeypatch):
    """Minimum repair after a recovered extended search must use the accepted extended budget, not initial search_minutes."""
    _set_department_defaults(h, {'search_minutes': 5, 'max_search_minutes': 60})
    workspace = _create_draft_with_shift(h)
    job = _create_custom_generation_job(h, workspace, {
        'search_minutes': 1, 'stop_without_improvement_seconds': 0,
    })
    job_id, engine = job['id'], h.app.state.engine

    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    h.command('coordinator', 'job.add_time', {'minutes': 5, 'reason': 'Extend before recovery'}, job_id)
    retry_write(engine, lambda db: _expire_lease(db, job_id))

    seen_repair_budgets = []

    def fake_generate_inner(snapshot, time_budget_seconds, workers, control, options, *args, **kwargs):
        control.search_budget = time_budget_seconds
        control.poll()
        control.mark_stop('time_limit')
        return ({
            'algorithm_version': snapshot['compiler_version'],
            'solver_version': cp_sat.solver_version,
            'input_fingerprint': snapshot['fingerprint'],
            'status': 'candidate_with_gaps',
            'additions': [],
            'removals': [],
            'optimality_proven': False,
            'weighted_status': 'FEASIBLE',
            'validation': {'valid': False, 'findings': [], 'coverage': []},
        }, None)

    def capture_repair(snapshot, result, budget, **kwargs):
        seen_repair_budgets.append(budget)
        return result

    monkeypatch.setattr(cp_sat, '_generate', fake_generate_inner)
    monkeypatch.setattr(cp_sat, 'repair_minima', capture_repair)
    assert worker.process_one(engine, settings=h.settings, solver_workers=1)
    assert seen_repair_budgets == [360]


def test_worker_recovery_preserves_stop_by_deadline_across_midnight(h, monkeypatch):
    """A run accepted before midnight with stop_by must still honour that day's cutoff after recovering past midnight."""
    org_tz = ZoneInfo(h.get('admin', '/api/me')['organisation']['timezone'])
    before_midnight = datetime(2026, 11, 7, 23, 50, tzinfo=org_tz).astimezone(UTC)
    after_midnight = datetime(2026, 11, 8, 0, 1, tzinfo=org_tz).astimezone(UTC)
    current_time = [before_midnight]

    freeze_clock(monkeypatch, lambda: current_time[0])
    monkeypatch.setattr(solver_control, 'utc_now', lambda: current_time[0])

    workspace = _create_draft_with_shift(h)
    job = _create_custom_generation_job(h, workspace, {
        'search_minutes': 12,
        'stop_without_improvement_seconds': 0,
        'stop_by': '23:55',
    })
    job_id, engine = job['id'], h.app.state.engine

    # Attempt 1 claims and prepares before midnight, then loses its lease across midnight.
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    current_time[0] = after_midnight

    # Recover and run Attempt 2 after midnight: stop_by='23:55' from 2026-11-07 is already past!
    native_solve_calls = []
    real_native = cp_model.CpSolver.solve

    def spy_native(solver, model, callback):
        native_solve_calls.append(True)
        return real_native(solver, model, callback)

    monkeypatch.setattr(cp_model.CpSolver, 'solve', spy_native)
    assert worker.process_one(engine, settings=h.settings, solver_workers=1)

    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.result['status'] == 'needs_more_time'
        assert row.result['stop_reason'] == 'stop_by'
        assert row.result['search_stop']['reason'] == 'clock'
        assert row.result['effective_options']['stop_by'] == '23:55'
        assert row.result['effective_options']['stop_without_improvement_seconds'] == 0
    assert native_solve_calls == []


def test_generation_sequence_preserves_explicit_disabled_stopping_overrides(h):
    """Linked scheduling steps must keep explicit None/0 stopping overrides instead of reverting to department defaults."""
    _set_department_defaults(h, {
        'search_minutes': 5,
        'max_search_minutes': 60,
        'stop_without_improvement_seconds': 10,
        'fairness_plateau_seconds': 15,
        'target_gap_percent': 5.0,
        'target_score': 90.0,
    })
    first = h.command('coordinator', 'workspace.create', {
        'name': 'Seq 1', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
    })['workspace']
    first = h.shift(first, start='2026-10-04T08:00:00+03:00', end='2026-10-04T12:00:00+03:00', people=[])['workspace']
    later = h.command('coordinator', 'workspace.create', {
        'name': 'Seq 2', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18', 'context_draft_id': first['id'],
    })['workspace']
    later = h.shift(later, start='2026-10-11T08:00:00+03:00', end='2026-10-11T12:00:00+03:00', people=[])['workspace']

    custom = {
        'search_minutes': 12,
        'stop_without_improvement_seconds': 0,
        'fairness_plateau_seconds': 0,
        'target_gap_percent': None,
        'target_score': None,
    }
    seq_id = h.command('coordinator', 'generation.sequence.start', {
        'steps': [
            {'workspace_id': first['id'], 'expected_revision': first['revision'], 'generation_options': custom},
            {'workspace_id': later['id'], 'expected_revision': later['revision'], 'generation_options': custom},
        ],
        'reason': 'Preserve explicit disabled stop conditions in sequence',
    })['sequence_id']
    assert seq_id

    with transaction(h.app.state.engine) as db:
        seq = db.get(m.Job, seq_id)
        step_job = db.get(m.Job, seq.result['step_job_id'])
        opts = step_job.input_snapshot['generation_options']
        assert opts['search_minutes'] == 12
        assert opts['stop_without_improvement_seconds'] == 0
        assert opts['fairness_plateau_seconds'] == 0
        assert opts['target_gap_percent'] is None
        assert opts['target_score'] is None
        assert step_job.search_control['minutes'] == 12


@pytest.mark.parametrize('recovery', ['lease_expired', 'worker_restart', 'hand_over'])
@pytest.mark.parametrize('stage', ['before_prepare', 'after_checkpoint'])
def test_worker_recovery_preserves_custom_search_budget_and_disabled_plateau_stopping(
        h, monkeypatch, recovery, stage):
    """End-to-end recovery preserves custom search budget, Add time, and disabled no-improvement stopping."""
    _set_department_defaults(h, {
        'search_minutes': 2,
        'max_search_minutes': 30,
        'stop_without_improvement_seconds': 10,
        'fairness_plateau_seconds': 15,
        'target_gap_percent': 5.0,
        'target_score': 90.0,
        'generation_stop_grace_seconds': 10,
    })
    # Add a mandatory rest rule to confirm mandatory clinical safety constraints remain enforced on recovery.
    h.policy({'kind': 'min_rest', 'hours': 12})
    workspace = _create_draft_with_shift(h, start='2026-10-05T08:00:00+00:00', end='2026-10-05T12:00:00+00:00')
    workspace = h.shift(workspace, start='2026-10-05T16:00:00+00:00', end='2026-10-05T20:00:00+00:00', people=[])['workspace']

    custom = {
        'search_minutes': 12,
        'stop_without_improvement_seconds': 0,
        'fairness_plateau_seconds': 0,
        'target_gap_percent': None,
        'target_score': None,
        'generation_stop_grace_seconds': 15,
    }
    job = _create_custom_generation_job(h, workspace, custom)
    job_id, engine = job['id'], h.app.state.engine

    # Change department defaults AFTER queueing to prove recovery never reads current department defaults.
    _set_department_defaults(h, {
        'search_minutes': 1,
        'max_search_minutes': 20,
        'stop_without_improvement_seconds': 3,
        'fairness_plateau_seconds': 4,
        'target_gap_percent': 1.0,
        'target_score': 70.0,
        'generation_stop_grace_seconds': 6,
    })

    # Attempt 1 claims the job.
    expected_minutes = 12
    expected_spent = 0

    if stage == 'after_checkpoint':
        # Run Attempt 1 through real preparation and checkpoint persistence, then simulate worker crash.
        def crash_at_search(snapshot, *args, **kwargs):
            raise SystemExit('Simulated worker death after real preparation checkpoint')

        with monkeypatch.context() as patch:
            patch.setattr(cp_sat, '_search', crash_at_search)
            with pytest.raises(SystemExit, match='Simulated worker death'):
                worker.process_one(engine, settings=h.settings, solver_workers=1)

        # Spend 320s (> department default 120s AND > schema default 300s) and add 3 min -> 15 min total.
        h.command('coordinator', 'job.add_time', {'minutes': 3, 'reason': 'Extend custom budget'}, job_id)
        expected_minutes = 15
        expected_spent = 320
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.search_control = {**row.search_control, 'spent_seconds': expected_spent}
            claim = {'id': row.id, 'attempt': row.attempts, 'organisation_id': h.seed['organisation_id']}
    else:
        claim = retry_write(engine, worker.claim_job)
        assert claim['id'] == job_id and claim['attempt'] == 1

    if recovery == 'lease_expired':
        retry_write(engine, lambda db: _expire_lease(db, job_id))
    elif recovery == 'hand_over':
        worker.hand_over_job(engine, job_id, claim['attempt'], organisation_id=claim['organisation_id'],
                             deadline=worker.time.monotonic() + 5)

    observed = []
    real_solve = SolverControl.solve

    def spy_solve(control, solver, model, tier):
        if isinstance(tier, int):
            observed.append({
                'tier': tier,
                'name': control.context['objective_names'][tier],
                'search_budget': control.search_budget,
                'search_spent': control.search_spent,
                'stall_seconds': control.stall_seconds,
                'fairness_stall_seconds': control.fairness_stall_seconds,
                'target_gap_percent': control.target_gap_percent,
                'target_score': control.target_score,
                'stop_grace_seconds': control.stop_grace_seconds,
                'latest_end_seconds': control.latest_end_seconds,
            })
        return real_solve(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', spy_solve)
    assert worker.process_one(engine, settings=h.settings, solver_workers=1,
                              recover_owned=(recovery == 'worker_restart'))

    assert observed, 'Recovered attempt must invoke the CP-SAT solver'
    weighted = [row for row in observed if row['name'] != 'coverage']
    assert weighted, f'Expected non-coverage optimization tier, saw {observed}'
    for row in observed:
        assert row['search_budget'] == expected_minutes * 60
        assert row['stall_seconds'] is None
        assert row['fairness_stall_seconds'] == 0
        assert row['target_gap_percent'] is None
        assert row['target_score'] is None
        assert row['stop_grace_seconds'] == 15
        assert row['latest_end_seconds'] == 30 * 60
    assert observed[0]['search_spent'] >= expected_spent

    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.search_control['minutes'] == expected_minutes
        assert row.result['time_limit_seconds'] == expected_minutes * 60
        assert row.result['status'] == 'candidate_feasible'
        assert row.result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
        assert row.result['validation']['valid'] is True
        # Mandatory 12h rest rule prevented assigning the same person to both 08:00-12:00 and 16:00-20:00.
        assigned_people = [a['participant']['person_id'] for a in row.result['additions']]
        assert len(assigned_people) == 2 and len(set(assigned_people)) == 2

    detail = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    eff = detail['effective_options']
    assert eff['search_minutes'] == 12
    assert eff['stop_without_improvement_seconds'] == 0
    assert eff['fairness_plateau_seconds'] == 0
    assert eff['target_gap_percent'] is None
    assert eff['target_score'] is None
    assert eff['generation_stop_grace_seconds'] == 15
    assert detail['search_control']['minutes'] == expected_minutes


def test_continue_generation_preserves_custom_budget_and_disabled_stopping_through_recovery(h, monkeypatch):
    """Continue preserves custom budget and disabled stopping, and a recovered attempt of the continuation keeps them too."""
    _set_department_defaults(h, {
        'search_minutes': 3,
        'max_search_minutes': 45,
        'stop_without_improvement_seconds': 10,
        'fairness_plateau_seconds': 15,
        'target_gap_percent': 5.0,
        'target_score': 90.0,
        'generation_stop_grace_seconds': 10,
    })
    workspace = _create_draft_with_shift(h)
    custom = {
        'search_minutes': 12,
        'stop_without_improvement_seconds': 0,
        'fairness_plateau_seconds': 0,
        'target_gap_percent': None,
        'target_score': None,
        'generation_stop_grace_seconds': 14,
    }
    first = _create_custom_generation_job(h, workspace, custom)
    engine = h.app.state.engine

    # First run finishes as needs_more_time (UNKNOWN) with a real saved preparation checkpoint.
    real_solve = SolverControl.solve

    def timeout_first(control, solver, model, tier):
        if isinstance(tier, int):
            control.search_spent = control.search_budget
            control.mark_stop('time_limit')
            return cp_model.UNKNOWN
        return real_solve(control, solver, model, tier)

    with monkeypatch.context() as patch:
        patch.setattr(SolverControl, 'solve', timeout_first)
        assert worker.process_one(engine, settings=h.settings, solver_workers=1)

    with transaction(engine) as db:
        finished = db.get(m.Job, first['id'])
        assert finished.status == 'succeeded' and finished.result['status'] == 'needs_more_time'
        assert finished.result['solver_status'] == 'UNKNOWN'
        assert finished.resume_state is not None and finished.resume_checkpoint is not None

    # Continue without overriding minutes -> must keep custom 12 min and all disabled stopping controls.
    continued = h.command('coordinator', 'job.continue', {'reason': 'Continue custom run'}, first['id'])['job']
    assert continued['search_control']['minutes'] == 12
    assert continued['effective_options']['search_minutes'] == 12
    assert continued['effective_options']['stop_without_improvement_seconds'] == 0
    assert continued['effective_options']['fairness_plateau_seconds'] == 0
    assert continued['effective_options']['target_gap_percent'] is None
    assert continued['effective_options']['target_score'] is None
    assert continued['effective_options']['generation_stop_grace_seconds'] == 14

    # Simulate lease loss on Attempt 1 of the continued job, then recover on Attempt 2.
    cont_claim = retry_write(engine, worker.claim_job)
    assert cont_claim['id'] == continued['id']
    retry_write(engine, lambda db: _expire_lease(db, continued['id']))

    observed = []

    def spy_solve(control, solver, model, tier):
        if isinstance(tier, int):
            observed.append((
                control.search_budget,
                control.stall_seconds,
                control.fairness_stall_seconds,
                control.target_gap_percent,
                control.target_score,
                control.stop_grace_seconds,
            ))
        return real_solve(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', spy_solve)
    assert worker.process_one(engine, settings=h.settings, solver_workers=1)
    assert observed
    assert all(row == (12 * 60, None, 0, None, None, 14) for row in observed)

    with transaction(engine) as db:
        row = db.get(m.Job, continued['id'])
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.result['status'] == 'candidate_feasible'
        assert row.result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
        assert row.result['time_limit_seconds'] == 12 * 60

"""Saved preparation and incumbent hints belong to the durable job, not a worker process."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from dataclasses import replace
from copy import deepcopy
import threading
import time
import gc
import re
from types import SimpleNamespace
from weakref import ref

import pytest
from ortools.sat.python import cp_model
from sqlalchemy import event, select
from sqlalchemy.exc import DataError, OperationalError

from apps.api import db as database, models as m
from apps.api.db import (DatabaseCommitUnconfirmed, DatabaseReplyLost, DatabaseWriteTimeout, make_engine, retry_write,
                         transaction)
from apps.api.main import create_app
from apps.worker import main as worker
from packages.domain import cp_sat, solver_control
from packages.domain.input_manifest import digest
from packages.domain.solver_control import SolverControl
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from packages.domain.solver_resume import compress_state, decompress_state
from tests.test_autoschedule_budget_api import start
from tests.test_generation_stop_grace import stop_clock  # noqa: F401
from tests.test_worker_heartbeat import check_renewal_sql
from tests.unit_seed import (
    PgTemplatePool,
    PooledSqliteHarness,
    SqliteScenarioPool,
    fast_shift,
    fast_workspace,
    restore_scenario,
)
from . import once_a_minute


def _preauth_roles(harness):
    for role in ('admin', 'approver', 'coordinator'):
        harness.client(role)


def _ensure_cp_sat(harness):
    if harness.settings.generation_engine != 'cp_sat':
        from fastapi.testclient import TestClient

        saved = {
            role: [(c.name, c.value, c.domain, c.path) for c in client.cookies.jar]
            for role, client in harness.clients.items()
        }
        for client in list(harness.clients.values()):
            client.close()
        harness.clients.clear()
        harness.app.state.engine.dispose()
        harness.settings = replace(harness.settings, generation_engine='cp_sat')
        harness.app = create_app(harness.settings)
        for role, cookies in saved.items():
            client = TestClient(harness.app, base_url=harness.settings.public_origin)
            client.headers['origin'] = harness.settings.public_origin
            csrf = None
            for name, value, domain, path in cookies:
                client.cookies.set(name, value, domain=domain, path=path)
                if name == 'rota_csrf':
                    csrf = value
            if csrf is not None:
                client.headers['x-csrf-token'] = csrf
            harness.clients[role] = client
    return harness


@pytest.fixture(scope='module')
def _worker_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp('autoschedule-budget-worker'),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope='module')
def _worker_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preauth_roles)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope='module')
def _budget_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp('autoschedule-budget-worker-cp-sat'),
        template_path,
        seed,
        base_setup=_preauth_roles,
    )
    pool.harness._app.state.engine.dispose()
    pool.harness._settings = replace(pool.harness._settings, generation_engine='cp_sat')
    pool.harness._app = create_app(pool.harness._settings)
    try:
        yield pool
    finally:
        pool.close()


def _reset_housekeeping_throttles(engine):
    for cache in (worker._pruned, worker._feedback_pruned, worker._bulk_staged_pruned, worker._generation_pruned):
        cache.pop(engine, None)


@pytest.fixture
def h(request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        yield request.getfixturevalue('pg')
        return
    harness = request.getfixturevalue('_worker_sqlite_pool').prepare_test()
    _reset_housekeeping_throttles(harness._app.state.engine)
    yield harness


@pytest.fixture
def pg(_worker_pg_pool):
    with _worker_pg_pool.test_harness() as harness:
        yield harness


@pytest.fixture
def budget_h(h, request):
    original_settings = h.settings if isinstance(h, PooledSqliteHarness) else None
    harness = _ensure_cp_sat(h)
    if original_settings is not None:
        _reset_housekeeping_throttles(harness._app.state.engine)
        # Keep the shared pool's next test on its original engine after this temporary override.
        request.addfinalizer(lambda: setattr(harness, '_settings', original_settings))
    return harness


def _build_generation_job(h):
    workspace = fast_workspace(h)
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'], hydrate_validation=False)['job']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        # Recovery compares the launch receipt with the frozen engine, so change both together.
        launch = row.input_snapshot['generation_manifest']
        row.input_snapshot = {**row.input_snapshot, 'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION,
            'generation_manifest': {**launch, 'generation': {
                **launch['generation'], 'engine': 'cp_sat', 'compiler': COMPILER_VERSION}}}
        row.search_control = {'minutes': 5, 'stop': False}
    return job['id']


def generation_job(h):
    return restore_scenario(h, 'generation_job', _build_generation_job)


def _build_unscoped_generation_job(h):
    job_id = _build_generation_job(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.input_snapshot = {key: value for key, value in row.input_snapshot.items()
                              if key not in {'generation_scope', 'generation_scope_source'}}
    return job_id


def unscoped_generation_job(h):
    return restore_scenario(h, 'unscoped_generation_job', _build_unscoped_generation_job)


def _build_budget_unassigned_job(h):
    _ensure_cp_sat(h)
    workspace = fast_shift(h, fast_workspace(h), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'], hydrate_validation=False)['job']['id']
    return workspace, job_id


def _budget_unassigned_job(h):
    return restore_scenario(h, 'budget_unassigned_job', _build_budget_unassigned_job)


def _build_finish_translation_setup(h, booked):
    _ensure_cp_sat(h)
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    people = [h.seed['people'][0]] if booked else []
    workspace = fast_shift(h, fast_workspace(h), typ=duty_type, people=people)['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'], hydrate_validation=False)['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert claim and claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    state = native_checkpoint(claim['input'])
    return job_id, claim, state


def _build_terminal_checkpoint_setup(h):
    _ensure_cp_sat(h)
    _, created = start(h)
    job_id = created['id']
    claim = retry_write(h.app.state.engine, worker.claim_job)
    assert claim['id'] == job_id
    state = native_checkpoint(claim['input'])
    return job_id, claim, state


def _build_native_completion_setup(h, booked):
    from tests.test_generation_population import create

    _ensure_cp_sat(h)
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = fast_shift(h, fast_workspace(h), typ=duty_type, people=h.seed['people'][:1] if booked else [])['workspace']
    job = create(h, workspace, generation_options={'mode': 'rebalance', 'shortlist_width': 0})
    return workspace, job


def _build_finish_confirmed_timeout_setup(h):
    _ensure_cp_sat(h)
    duty_type = h.configure('assignment_types', {'name': 'Checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = fast_shift(h, fast_workspace(h), typ=duty_type, people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation', 'generation_options': {'shortlist_width': 0},
    }, revision=workspace['revision'], hydrate_validation=False)['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    state = native_checkpoint(claim['input'])
    return job_id, claim, state


def _build_diagnostic_shortfall_setup(h):
    from tests.test_solver_diagnostic_continuation import shortfall

    _ensure_cp_sat(h)
    data = shortfall(h, quota=True)
    workspace = h.detail(data['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {
        'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'on_conflict': 'continue_flagged'},
    }, revision=workspace['revision'], hydrate_validation=False)['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    return job_id, claim


def expire(db, job_id, *, exhausted=False):
    row = db.get(m.Job, job_id)
    row.heartbeat_at = m.now() - timedelta(seconds=JOB_LEASE_SECONDS + 1)
    if exhausted:
        row.attempts = 3


def saved_state(row):
    state = decompress_state(row.resume_state)
    return {**state, **(row.resume_checkpoint or {})} if state is not None else None


@pytest.mark.parametrize('solver_workers,expected', [(8, 2), (1, 1)])
def test_native_generation_caps_cp_sat_workers(budget_h, monkeypatch, solver_workers, expected):
    h = budget_h
    _, job_id = _budget_unassigned_job(h)
    settings = replace(h.settings, worker_interactive_slots=2, worker_long_solve_slots=2, worker_cpu_cap=7)
    engine = h.app.state.engine.execution_options(rota_write_settings=settings)
    solve = cp_model.CpSolver.solve
    worker_counts = []

    def observe(solver, model, *args, **kwargs):
        worker_counts.append(solver.parameters.num_workers)
        return solve(solver, model, *args, **kwargs)

    monkeypatch.setattr(cp_model.CpSolver, 'solve', observe)
    assert worker.process_one(engine, solver_workers=solver_workers)
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'
    assert worker_counts and max(worker_counts) == expected


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_late_worker_checkpoint_preserves_cancelled_run_for_continue(budget_h, monkeypatch):
    h = budget_h
    _, job_id = _budget_unassigned_job(h)
    engine = h.app.state.engine
    state = {'key': 'saved-checkpoint', 'model': 'synthetic model', 'hint': [1]}
    stopped = []

    def solving(snapshot, *, checkpoint, cancelled, **kwargs):
        checkpoint(state)
        # The API commits the cancellation in its own session before the worker opens its next write.
        job = h.command('coordinator', 'job.cancel', {'reason': 'Cancel this attempt'}, job_id)['job']
        assert job['status'] == 'cancelled'
        with transaction(engine) as db:
            assert saved_state(db.get(m.Job, job_id)) == state
        checkpoint({**state, 'hint': [0]})
        stopped.append(cancelled())
        return {'status': 'cancelled', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert h.process_jobs()
    assert stopped == [True]

    continued = h.command('coordinator', 'job.continue', {'reason': 'Continue the saved checkpoint'}, job_id)['job']
    assert continued['status'] == 'queued'
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, continued['id'])) == state


@pytest.mark.parametrize('recovery', ['expired', 'owned'])
def test_checkpoint_survives_worker_restart_and_is_passed_to_the_recovered_attempt(h, monkeypatch, recovery):
    job_id = generation_job(h)
    engine = h.app.state.engine
    state = {'key': 'synthetic-input', 'model': 'synthetic-model', 'prepared': {'data': []}, 'hint': [0, 1]}

    def interrupted(snapshot, *, checkpoint, resume_state, **kwargs):
        assert resume_state is None
        checkpoint(state)
        with transaction(engine) as db:
            assert saved_state(db.get(m.Job, job_id)) == state
        raise SystemExit('Simulated worker death after durable checkpoint')

    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    with pytest.raises(SystemExit, match='Simulated worker death'):
        worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    if recovery == 'expired':
        retry_write(engine, lambda db: expire(db, job_id))
    restarted = make_engine(h.settings.database_url)

    def resumed(snapshot, *, resume_state, checkpoint, search_control, **kwargs):
        assert resume_state['encoding'] == 'gzip' and 'model' not in resume_state
        assert decompress_state(resume_state) == {**state, 'provisional': True}
        assert search_control() == {'minutes': 5, 'stop': False}
        checkpoint({'key': state['key'], 'hint': state['hint']})
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', resumed)
    try:
        assert worker.process_one(restarted, recover_owned=recovery == 'owned')
        with transaction(restarted) as db:
            row = db.get(m.Job, job_id)
            assert row.status == 'succeeded' and row.attempts == 2
            assert row.result['status'] == 'needs_more_time'
            assert saved_state(row) == state
    finally:
        restarted.dispose()


def test_running_search_observes_added_time_and_stop_from_heartbeat(h, monkeypatch):
    job_id = generation_job(h)
    engine = h.app.state.engine
    renewed = threading.Condition()
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    def heartbeat(*args, **kwargs):
        with renewed:
            renewed.notify_all()
    monkeypatch.setattr(worker, 'heartbeat', heartbeat)

    def solving(snapshot, *, search_control, cancelled, **kwargs):
        assert search_control() == {'minutes': 5, 'stop': False}
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).search_control = {'minutes': 10, 'stop': False}
        with renewed:
            assert renewed.wait_for(lambda: search_control() == {'minutes': 10, 'stop': False}, 5), 'Worker did not poll the updated search deadline'
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).search_control = {'minutes': 10, 'stop': True}
        with renewed:
            assert renewed.wait_for(lambda: search_control() == {'minutes': 10, 'stop': True}, 5), 'Worker did not poll Stop and keep best'
        assert not cancelled(), 'Keep-best is a solver stop, not job cancellation'
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    with check_renewal_sql(engine, job_id, generation=True):
        assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).result['status'] == 'candidate_feasible'


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('extension_first', [True, False])
def test_add_time_and_exhaustion_share_the_job_lock(budget_h, monkeypatch, extension_first):
    assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, 'first_candidate')


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('extension_first', [True, False])
@pytest.mark.parametrize('exit_path', ['feasible', 'unknown', 'short_slice'])
def test_add_time_and_incumbent_exhaustion_share_the_job_lock(budget_h, monkeypatch, extension_first, exit_path):
    assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, exit_path)


def assert_add_time_exhaustion_order(budget_h, monkeypatch, extension_first, exit_path):
    h = budget_h
    duty = h.configure('assignment_types', {'name': 'Required cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty, people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'search_minutes': 1, 'shortlist_width': 0, 'on_conflict': 'report'}},
        revision=workspace['revision'])['job']
    job_id, engine = job['id'], h.app.state.engine
    assert engine.dialect.name == 'postgresql'
    exhaustion, heartbeat_read, heartbeat_held = threading.Event(), threading.Event(), threading.Event()
    release_search, release_heartbeat, closed = threading.Event(), threading.Event(), threading.Event()
    extended_search, time_stopped = threading.Event(), threading.Event()
    heartbeat_job, close_generation_search = worker.heartbeat_job, worker.close_generation_search
    native = cp_model.CpSolver.solve
    stage, stop_search = solver_control.SolverControl.stage, cp_model.CpSolver.stop_search
    with_incumbent = exit_path != 'first_candidate'
    target_stage = 'improving' if with_incumbent else 'finding'
    time_limited_solver = None
    elapsed, calls = [0.0], []
    clock = SimpleNamespace(monotonic=lambda: elapsed[0], thread_time=solver_control.time.thread_time)

    def record_heartbeat(db, claim, progress):
        alive = heartbeat_job(db, claim, progress)
        if alive and progress.get('stage') == target_stage and exhaustion.is_set() and not heartbeat_read.is_set():
            control = db.get(m.Job, claim['id']).search_control
            assert control['minutes'] == 1
            heartbeat_read.set()
        return alive

    def hold_heartbeat(*args, **kwargs):
        if heartbeat_read.is_set():
            heartbeat_held.set()
            release_heartbeat.wait()

    def record_close(db, claim, progress, extension_after):
        controls = close_generation_search(db, claim, progress, extension_after)
        if not extension_first and controls is not None:
            event.listen(db, 'after_commit', lambda _: closed.set(), once=True)
        return controls

    def hold_search():
        exhaustion.set()
        assert release_search.wait(15), 'The command and exhausted search were not ordered'

    def report_stage(control, name, **details):
        stage(control, name, **details)
        if exit_path == 'short_slice' and name == 'improving' and not exhaustion.is_set():
            hold_search()

    def interrupt(solver):
        if solver is time_limited_solver:
            time_stopped.set()
        stop_search(solver)

    def solve(solver, model, callback):
        nonlocal time_limited_solver
        if with_incumbent:
            if solver.parameters.max_time_in_seconds != float('inf'):
                return native(solver, model, callback)  # Score completion has its own finite budget.
            calls.append(('core' in solver.parameters.subsolvers, solver.parameters.cp_model_presolve))
            call = len(calls)
            if call == 1:
                native(solver, cp_model.CpModel(), None)
                elapsed[0] += 30
                return cp_model.UNKNOWN
            if call == 2:
                elapsed[0] += 29 if exit_path == 'short_slice' else 5
                return native(solver, model, callback)
            if call == 3 and exit_path != 'short_slice':
                native(solver, model if exit_path == 'feasible' else cp_model.CpModel(),
                       callback if exit_path == 'feasible' else None)
                time_limited_solver = solver
                hold_search()
                elapsed[0] += 25
                assert time_stopped.wait(5), 'The watcher did not stop at the cached budget'
                return cp_model.FEASIBLE if exit_path == 'feasible' else cp_model.UNKNOWN
            assert extension_first
            assert model.proto.solution_hint.vars, 'The extended improvement lost its incumbent'
            status = native(solver, model, callback)
            elapsed[0] += 35
            extended_search.set()
            return status

        if len(calls) >= 4:
            return native(solver, model, callback)
        core, presolve = 'core' in solver.parameters.subsolvers, solver.parameters.cp_model_presolve
        calls.append((core, presolve))
        call = len(calls)
        if call <= 3:
            native(solver, cp_model.CpModel(), None)
            if call == 3:
                hold_search()
            elapsed[0] += (30, 5, 25)[call - 1]
            return cp_model.INFEASIBLE if call == 2 else cp_model.UNKNOWN
        assert extension_first
        status = native(solver, model, callback)
        elapsed[0] += 35
        extended_search.set()
        return status

    monkeypatch.setattr(cp_sat, 'time', clock)
    monkeypatch.setattr(solver_control, 'time', clock)
    monkeypatch.setattr(solver_control.SolverControl, 'stage', report_stage)
    monkeypatch.setattr(cp_model.CpSolver, 'solve', solve)
    monkeypatch.setattr(cp_model.CpSolver, 'stop_search', interrupt)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', hold_heartbeat)
    monkeypatch.setattr(worker, 'heartbeat_job', record_heartbeat)
    monkeypatch.setattr(worker, 'close_generation_search', record_close)

    with ThreadPoolExecutor(max_workers=1) as pool:
        ran = pool.submit(h.process_jobs)
        try:
            assert heartbeat_held.wait(15), 'The next heartbeat did not wait after reading the old allowance'
            if not extension_first:
                release_search.set()
                assert closed.wait(15), 'Exhaustion did not close search under the job lock'
            reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'},
                              job_id, status=200 if extension_first else 409)
            if extension_first:
                assert reply['job']['search_control']['minutes'] == 2
                release_search.set()
                assert extended_search.wait(15), 'The accepted minute was not used with heartbeat delivery held'
            else:
                assert reply['error']['code'] == 'JOB_STATE'
                with transaction(engine) as db:
                    row = db.get(m.Job, job_id)
                    assert row.status == 'running' and row.search_control['minutes'] == 1
        finally:
            release_search.set()
            release_heartbeat.set()
        assert ran.result(timeout=15)

    initial_calls = [(True, True), (False, True)]
    if exit_path != 'short_slice':
        initial_calls.append((False, False))
    assert calls == ([*initial_calls, (False, not with_incumbent)] if extension_first else initial_calls)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1
        result = row.result
        charged = [attempt['seconds'] for attempt in result['phase_timings']['strict_probe_attempts']]
        if with_incumbent:
            assert charged == [30, 29 if exit_path == 'short_slice' else 5]
        else:
            assert charged == ([30, 30, 35] if extension_first else [30, 30])
        spent = (59 if exit_path == 'short_slice' else 60) + (35 if extension_first else 0)
        assert row.search_control['spent_seconds'] == result['search_elapsed_seconds'] == spent
        assert result['time_limit_seconds'] == (120 if extension_first else 60)
        assert 'conflict' not in result
        if extension_first or with_incumbent:
            assert result['status'] == 'candidate_feasible' and result['validation']['valid']
            assert len(result['additions']) == 1
            if not extension_first:
                weighted = next(row for row in result['objectives'] if row['name'] == 'weighted')
                expected = {'feasible': 'FEASIBLE', 'unknown': 'UNKNOWN', 'short_slice': 'NOT_RUN'}
                assert weighted['search_status'] == expected[exit_path]
        else:
            assert result['status'] == 'needs_more_time' and result['solver_status'] == 'UNKNOWN'
            assert result['additions'] == result['removals'] == []
        assert len(list(db.scalars(select(m.AuditEvent.id).where(
            m.AuditEvent.action == 'job.add_time', m.AuditEvent.target_id == job_id)))) == int(extension_first)


def test_search_close_write_timeout_keeps_the_job_result(h, monkeypatch, caplog):
    _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, extend=False)


def test_search_close_write_timeout_keeps_the_job_result_after_extension(h, monkeypatch, caplog):
    _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, extend=True)


def _assert_search_close_write_timeout_keeps_job_result(h, monkeypatch, caplog, *, extend):
    job_id = unscoped_generation_job(h)
    write = worker.retry_write
    close = worker.close_generation_search
    write_options = threading.local()
    serialized_close = []

    def record_write(engine, operation, *args, **kwargs):
        write_options.serialize = kwargs.get('serialize', True)
        try:
            return write(engine, operation, *args, **kwargs)
        except DatabaseWriteTimeout:
            if extend and serialized_close == [False]:
                reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'}, job_id)
                assert reply['job']['search_control']['minutes'] == 6
            raise

    def time_out(db, claim, progress, extension_after):
        serialized_close.append(write_options.serialize)
        if len(serialized_close) == 1:
            raise DatabaseWriteTimeout()
        return close(db, claim, progress, extension_after)

    def solve(snapshot, *, close_search, search_control, **kwargs):
        close_search(300, 300)
        assert search_control()['minutes'] == (6 if extend else 5)
        if extend:
            close_search(360, 360)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'retry_write', record_write)
    monkeypatch.setattr(worker, 'close_generation_search', time_out)
    monkeypatch.setattr(cp_sat, 'generate', solve)
    engine = h.app.state.engine
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    assert serialized_close == [False] * (3 if extend else 2)
    assert 'job_search_close_deferred' in caplog.text
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result['status'] == 'needs_more_time'
        assert row.search_control['spent_seconds'] == (360 if extend else 300)


def test_search_close_with_expired_lease_leaves_added_time_for_recovery(h, monkeypatch):
    job_id = unscoped_generation_job(h)
    engine = h.app.state.engine
    settings = replace(h.settings, generation_engine='cp_sat')
    write, close = worker.retry_write, worker.close_generation_search
    time = worker.time
    offset, returned, timed_out = [0], [], []

    def record_write(engine, operation, *args, **kwargs):
        try:
            return write(engine, operation, *args, **kwargs)
        except DatabaseWriteTimeout:
            reply = h.command('coordinator', 'job.add_time', {'minutes': 1, 'reason': 'Allow more search'}, job_id)
            assert reply['job']['search_control']['minutes'] == 6
            offset[0] += JOB_LEASE_SECONDS
            raise

    def time_out(db, claim, progress, extension_after):
        timed_out.append(True)
        raise DatabaseWriteTimeout()

    def interrupted(snapshot, *, progress, close_search, **kwargs):
        progress({'stage': 'finding', 'search_elapsed_seconds': 300})
        close_search(300, 300)
        returned.append(True)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    def resume(snapshot, *, close_search, search_control, **kwargs):
        assert search_control()['minutes'] == 6
        close_search(360, 360)
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0]))
    monkeypatch.setattr(worker, 'retry_write', record_write)
    monkeypatch.setattr(worker, 'close_generation_search', time_out)
    monkeypatch.setattr(cp_sat, 'generate', interrupted)
    assert worker.process_one(engine, settings=settings)
    assert timed_out == [True] and returned == []
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result is None and row.search_control['minutes'] == 6

    monkeypatch.setattr(worker, 'time', time)
    monkeypatch.setattr(worker, 'retry_write', write)
    monkeypatch.setattr(worker, 'close_generation_search', close)
    monkeypatch.setattr(cp_sat, 'generate', resume)
    assert worker.process_one(engine, settings=settings, recover_owned=True)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 2
        assert row.search_control['minutes'] == 6 and row.search_control['spent_seconds'] == 360


@pytest.mark.parametrize('phase', ['checkpoint', 'search_close'])
def test_an_unconfirmed_checkpoint_or_search_close_is_never_written_again(h, monkeypatch, phase):
    job_id = unscoped_generation_job(h)
    engine = h.app.state.engine
    name = {'checkpoint': 'checkpoint_job', 'search_close': 'close_generation_search'}[phase]
    write, do_commit = getattr(worker, name), engine.dialect.do_commit
    writes, finishes, seen, armed = [], [], [], threading.local()
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)

    def lose_first_reply(db, *args, **kwargs):
        writes.append(True)
        armed.lost = len(writes) == 1  # this write's COMMIT is the one whose reply is lost
        return write(db, *args, **kwargs)

    def commit_then_lose_the_reply(dbapi_connection):
        do_commit(dbapi_connection)  # the database applied the write
        if getattr(armed, 'lost', False):
            armed.lost = False
            raise DatabaseReplyLost()

    def solve(snapshot, *, checkpoint, close_search, cancelled, **kwargs):
        state = {'key': 'lost-reply', 'hint': [1], 'has_solution': True, 'search_elapsed_seconds': 1}
        if phase == 'checkpoint':
            checkpoint(state)
        else:
            try:
                close_search(300, 300)
            except DatabaseCommitUnconfirmed:
                seen.append('unconfirmed')
        seen.append(cancelled())
        checkpoint({**state, 'search_elapsed_seconds': 2})  # a later write of this attempt never runs either
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, name, lose_first_reply)
    monkeypatch.setattr(worker, 'finish_job', lambda *args, **kwargs: finishes.append(True))
    monkeypatch.setattr(engine.dialect, 'do_commit', commit_then_lose_the_reply)
    monkeypatch.setattr(cp_sat, 'generate', solve)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    # The attempt stops: no checkpoint, heartbeat, search close, staged result or finish replays the unknown one.
    assert seen == (['unconfirmed', True] if phase == 'search_close' else [True])
    assert writes == [True] and finishes == []
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result is None and row.error_code is None


@pytest.mark.postgres
def test_heartbeat_commits_a_pending_checkpoint(pg, monkeypatch):
    job_id = unscoped_generation_job(pg)
    engine = pg.app.state.engine
    persisted = threading.Event()
    main_thread = threading.get_ident()
    checkpoint_job = worker.checkpoint_job
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', lambda *args, **kwargs: None)

    def tracked_checkpoint(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and threading.get_ident() != main_thread and state.get('key') == 'heartbeat-checkpoint':
            event.listen(db, 'after_commit', lambda _: persisted.set(), once=True)
        return alive

    monkeypatch.setattr(worker, 'checkpoint_job', tracked_checkpoint)

    def solving(snapshot, *, checkpoint, **kwargs):
        state = {'key': 'heartbeat-checkpoint', 'hint': [1], 'has_solution': True,
                 'search_elapsed_seconds': 1,
                 'result': {'status': 'candidate_feasible', 'input_fingerprint': snapshot['fingerprint'],
                            'additions': [], 'removals': []}}
        checkpoint(state)
        assert persisted.wait(5), 'Heartbeat did not persist the pending checkpoint'
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.resume_checkpoint['key'] == state['key']
            assert row.resume_checkpoint['hint'] == state['hint']
        return state['result']

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(pg.settings, generation_engine='cp_sat'))


@pytest.mark.postgres
def test_checkpoint_and_heartbeat_do_not_invert_postgres_writer_locks(pg, monkeypatch, request):
    job_id = unscoped_generation_job(pg)
    engine = pg.app.state.engine.execution_options(
        rota_write_settings=replace(pg.settings, command_lock_timeout_ms=100, command_write_budget_ms=1_000))
    assert engine.dialect.name == 'postgresql'
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    heartbeat_at_writer = threading.Event()
    checkpoint_waiting = threading.Event()
    checkpoint_returned = threading.Event()
    solver_thread = threading.current_thread()
    committed = []
    errors = []
    retry_write = worker.retry_write

    def require_progress(condition, message):
        if not condition:
            # The worker handles exceptions from the monitor and solver itself.
            errors.append(message)
            raise AssertionError(message)

    class ObservedLock:
        def __init__(self):
            self.lock = threading.Lock()

        def acquire(self, blocking=True, timeout=-1):
            if not blocking or timeout != -1:  # like the real lock: False when it is not free, or not in time
                return self.lock.acquire(blocking, timeout)
            self.__enter__()
            return True

        def release(self):
            self.lock.release()

        def __enter__(self):
            if self.lock.acquire(blocking=False):
                return
            if threading.current_thread() is solver_thread and heartbeat_at_writer.is_set():
                checkpoint_waiting.set()
            require_progress(self.lock.acquire(timeout=5), 'Checkpoint and heartbeat deadlocked on a worker lock')

        def __exit__(self, *exc):
            self.lock.release()

    def tracked_retry_write(*args, context=None, **kwargs):
        phase = (context or {}).get('job_phase')
        first_heartbeat = phase == 'heartbeat' and not heartbeat_at_writer.is_set()
        if first_heartbeat:
            # The worker holds its checkpoint mutex here. Wait for actual contention
            # before starting the PostgreSQL transaction and its write budget.
            heartbeat_at_writer.set()
            require_progress(checkpoint_waiting.wait(5), 'Checkpoint did not wait on the heartbeat mutex')
        if phase == 'checkpoint':
            require_progress('heartbeat' in committed, 'Checkpoint entered the writer before the heartbeat committed')
        try:
            result = retry_write(*args, context=context, **kwargs)
        except DatabaseWriteTimeout:
            errors.append(f'PostgreSQL write timed out in {phase or "an unlabelled write"}')
            raise
        if first_heartbeat or phase == 'checkpoint':
            committed.append(phase)
        return result

    def hold_followup_heartbeat(*args, **kwargs):
        if threading.current_thread() is not solver_thread and heartbeat_at_writer.is_set():
            # A later heartbeat can coalesce the pending checkpoint. Let the
            # solver's own writer exercise the lock order first.
            require_progress(checkpoint_returned.wait(5), 'Solver did not return from the checkpoint callback')

    state = {'key': 'lock-order', 'hint': [1]}

    def solving(snapshot, *, checkpoint, **kwargs):
        try:
            require_progress(heartbeat_at_writer.wait(5), 'Heartbeat did not reach the writer')
            checkpoint(state)
        finally:
            checkpoint_returned.set()
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(
        Lock=ObservedLock, Event=threading.Event, Thread=threading.Thread))
    monkeypatch.setattr(worker, 'heartbeat', hold_followup_heartbeat)
    monkeypatch.setattr(worker, 'retry_write', tracked_retry_write)
    monkeypatch.setattr(cp_sat, 'generate', solving)
    # Late in a test process a full collection stops every thread for about as long as a write may take here.
    request.addfinalizer(gc.enable)
    gc.disable()
    assert worker.process_one(engine, settings=replace(pg.settings, generation_engine='cp_sat'))
    assert not errors
    assert committed == ['heartbeat', 'checkpoint']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded', row.error_code
        assert saved_state(row) == state


@pytest.mark.parametrize('lost_ownership', ['new_attempt', 'cancelled', 'access_revoked'])
def test_checkpoint_rejects_a_worker_that_no_longer_owns_an_authorised_attempt(h, lost_ownership):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'prepared': 'kept', 'hint': [1]}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        if lost_ownership == 'new_attempt':
            row.attempts += 1
        elif lost_ownership == 'cancelled':
            row.status = 'cancelled'
        else:
            db.get(m.Identity, row.requested_by).disabled = True
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {'hint': [0]}))
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, job_id)) == (None if lost_ownership == 'access_revoked' else state)


@pytest.mark.parametrize('has_checkpoint', [True, False])
def test_exhausted_worker_recovery_keeps_saved_work_as_a_resumable_result(h, has_checkpoint):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'prepared': 'kept', 'hint': [1]} if has_checkpoint else None
    if has_checkpoint:
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    retry_write(engine, lambda db: expire(db, job_id, exhausted=True))
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.error_code == 'WORKER_ATTEMPTS_USED'
        assert row.result is None and row.completed_at is not None
        # The saved work stays resumable through Continue.
        assert saved_state(row) == state
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {'hint': [0]}))


def test_injected_scheduler_keeps_its_existing_signature(h):
    generation_job(h)

    def scheduler(snapshot, *, progress, cancelled):
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    assert worker.process_one(h.app.state.engine, scheduler=scheduler)


@pytest.mark.parametrize('exhausted', [False, True])
def test_recovery_returns_the_already_validated_proposal_without_another_search_attempt(h, exhausted):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'algorithm_version': COMPILER_VERSION, 'additions': [{'shift_id': 'synthetic'}],
                'removals': [], 'phase_timings': {'preparation_seconds': 12, 'search_seconds': 5}}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'prepared': 'kept', 'hint': [1], 'result': proposal}))
    retry_write(engine, lambda db: expire(db, job_id, exhausted=exhausted))
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == proposal and row.status == 'succeeded'
        assert row.attempts == (3 if exhausted else 1)
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_delayed_raw_heartbeat_cannot_downgrade_validated_lease_recovery(budget_h, monkeypatch, stop_clock):
    h = budget_h
    _, job_id = _budget_unassigned_job(h)
    engine = h.app.state.engine
    owner = threading.get_ident()
    raw_pending, raw_ready, captured, canonical_written, heartbeat_done, reclaimed = (threading.Event() for _ in range(6))
    raw_writes, canonical = [], []
    generate = cp_sat.generate
    checkpoint_job = worker.checkpoint_job
    persist, review = worker.persist_generation_candidate, worker.review_allocation_quality

    def background_heartbeat(*args, **kwargs):
        if threading.get_ident() != owner:
            assert raw_ready.wait(30)
            if captured.is_set():
                assert reclaimed.wait(30)

    def delayed_write(engine, operation, *args, **kwargs):
        if (threading.get_ident() != owner and engine.get_execution_options().get('rota_defer_busy_writer')
                and not captured.is_set()):
            # The heartbeat has taken its snapshot but has not acquired the database writer lock.
            captured.set()
            assert canonical_written.wait(30)
            result = retry_write(engine, operation, *args, **kwargs)
            heartbeat_done.set()
            return result
        return retry_write(engine, operation, *args, **kwargs)

    def observe_write(db, claim, state, **kwargs):
        saved = state.get('result') or {}
        if saved.get('checkpointed'):
            if threading.get_ident() == owner:
                raise DatabaseWriteTimeout()  # a busy row: the places stay pending for the heartbeat
            raw_writes.append(saved)
        return checkpoint_job(db, claim, state, **kwargs)

    def run(snapshot, *, checkpoint, **kwargs):
        def publish(state):
            checkpoint(state)
            if (state.get('result') or {}).get('checkpointed'):
                raw_pending.set()

        return generate(snapshot, 3, deterministic=True, checkpoint=publish, **kwargs)

    def solver_returned(*args, **kwargs):
        # The memory release waits for a renewal, so this one begins after the last release and before the save.
        if not raw_ready.is_set():
            assert raw_pending.is_set()
            raw_ready.set()
            assert captured.wait(30)
        return review(*args, **kwargs)

    def persist_and_reclaim(engine, claim, result, **kwargs):
        assert result['solver_status'] in {'FEASIBLE', 'OPTIMAL'} and result['additions']
        assert result['validation']['valid'] and result['score'] is not None
        assert persist(engine, claim, result, **kwargs)
        canonical.append({key: result[key] for key in (
            'solver_status', 'score', 'validation', 'additions', 'removals', 'search_elapsed_seconds')})
        canonical_written.set()
        try:
            assert heartbeat_done.wait(30)
            retry_write(engine, lambda db: expire(db, job_id))
            assert worker.claim_pending(engine) is None
        finally:
            reclaimed.set()

    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'heartbeat', background_heartbeat)
    monkeypatch.setattr(worker, 'retry_write', delayed_write)
    monkeypatch.setattr(worker, 'checkpoint_job', observe_write)
    monkeypatch.setattr(worker, 'review_allocation_quality', solver_returned)
    monkeypatch.setattr(worker, 'persist_generation_candidate', persist_and_reclaim)
    monkeypatch.setattr(cp_sat, 'generate', run)
    assert worker.process_one(engine)
    assert len(raw_writes) == len(canonical) == 1 and 'validation' not in raw_writes[0]
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1 and row.error_code is None
        assert not row.result.get('checkpointed') and row.resume_state is None and row.resume_checkpoint is None
        assert {key: row.result[key] for key in canonical[0]} == canonical[0]
    public = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert public['outcome'] == 'complete' and public['solver_status'] == canonical[0]['solver_status']


def _finishing_run(h, monkeypatch):
    """One small run whose solver has just returned and given its memory back: both threads may write its job row now."""
    _, job_id = _budget_unassigned_job(h)
    solved, results, generate, review = threading.Event(), [], cp_sat.generate, worker.review_allocation_quality

    def run(snapshot, **kwargs):
        results.append(generate(snapshot, 3, deterministic=True, **kwargs))
        return results[0]

    def returned(*args, **kwargs):
        solved.set()
        return review(*args, **kwargs)

    monkeypatch.setattr(worker, 'review_allocation_quality', returned)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(cp_sat, 'generate', run)
    return job_id, solved, results


def test_no_collection_stops_a_write_that_keeps_every_save_waiting(budget_h, monkeypatch):
    """A garbage collection stops all threads, so one under a renewal or the finish would hold the shared lock for it (#4257)."""
    h, owner = budget_h, threading.get_ident()
    job_id, _, _ = _finishing_run(h, monkeypatch)
    renew, finish, release = worker.heartbeat_job, worker.finish_job, worker.release_memory
    wanted, renewing, waiting = threading.Event(), threading.Event(), threading.Event()
    collectable, released = [], []

    class Lock:
        """Only the memory release gives its wait a limit: the first one meets a renewal in the middle of its write.

        That one takes as long as a renewal may, so a shorter wait has run out before it ends."""
        def __init__(self):
            self.lock = threading.Lock()
            self.release = self.lock.release

        def acquire(self, blocking=True, timeout=-1):
            if timeout == -1:
                return self.lock.acquire(blocking)
            if not wanted.is_set():
                wanted.set()
                assert renewing.wait(30)
                if timeout < h.settings.command_write_budget_ms / 1000:
                    return False
                waiting.set()
            return self.lock.acquire(timeout=30)

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()

    def renewal(*args, **kwargs):
        collectable.append(gc.isenabled())
        if threading.get_ident() == owner or not wanted.is_set():
            return renew(*args, **kwargs)
        renewing.set()
        assert waiting.wait(30)
        try:
            return renew(*args, **kwargs)
        finally:
            renewing.clear()

    def finished(*args, **kwargs):
        collectable.append(gc.isenabled())
        return finish(*args, **kwargs)

    def collection():
        released.append((waiting.is_set(), renewing.is_set()))
        waiting.set()
        release()

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Lock=Lock, Event=threading.Event, Thread=threading.Thread))
    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    monkeypatch.setattr(worker, 'finish_job', finished)
    monkeypatch.setattr(worker, 'release_memory', collection)
    assert gc.isenabled() and worker.process_one(h.app.state.engine) and gc.isenabled()
    assert len(collectable) >= 2 and not any(collectable)
    # Before the final check and after the solver; after the job no renewal runs any more.
    assert len(released) >= 2 and set(released) == {(True, False)}
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1  # the lease was kept


def test_a_renewal_that_never_returns_holds_a_finished_run_no_longer_than_its_lease(budget_h, monkeypatch):
    """The wait for it ends with the lease; the attempt then ends like any that lost its lease, for the next one to take up."""
    h, owner, engine = budget_h, threading.get_ident(), budget_h.app.state.engine
    job_id, _, _ = _finishing_run(h, monkeypatch)
    renew, release = worker.heartbeat_job, worker.release_memory
    wanted, stuck, over = threading.Event(), threading.Event(), threading.Event()
    waited, released, offset = [], [], [0]

    class Clock:
        """The usual clock, moved on by the time a wait would have taken."""
        sleep = staticmethod(time.sleep)

        @staticmethod
        def monotonic():
            return time.monotonic() + offset[0]

    class Lock:
        def __init__(self):
            self.lock = threading.Lock()
            self.release = self.lock.release

        def acquire(self, blocking=True, timeout=-1):
            if timeout == -1:
                return self.lock.acquire(blocking)
            wanted.set()
            assert stuck.wait(30)
            waited.append(timeout)
            offset[0] += timeout + 60  # also past what a renewal that has just ended added to the lease
            return False

        def __enter__(self):
            self.lock.acquire()

        def __exit__(self, *_):
            self.lock.release()

    class Thread(threading.Thread):
        def join(self, timeout=None):
            over.set()  # the run has come to its end without this renewal
            return super().join(timeout)

    def renewal(*args, **kwargs):
        if threading.get_ident() != owner and wanted.is_set():
            stuck.set()
            assert over.wait(60)
            raise DatabaseWriteTimeout()
        return renew(*args, **kwargs)

    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Lock=Lock, Event=threading.Event, Thread=Thread))
    monkeypatch.setattr(worker, 'time', Clock)
    monkeypatch.setattr(database, 'time', Clock)
    monkeypatch.setattr(worker, 'heartbeat_job', renewal)
    monkeypatch.setattr(worker, 'release_memory', lambda: (released.append(over.is_set()), release()))
    assert worker.process_one(engine)
    assert 0 < waited[0] <= JOB_LEASE_SECONDS and not any(waited[1:])  # the lease is over by then
    assert all(released)  # only after the job
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.error_code is None and row.completed_at is None and not row.result
    monkeypatch.undo()
    retry_write(engine, lambda db: expire(db, job_id))
    claim = worker.claim_pending(engine)
    assert claim['id'] == job_id and claim['attempt'] == 2


def test_a_run_whose_memory_cannot_be_given_back_is_finished_all_the_same(budget_h, monkeypatch, caplog):
    h, owner = budget_h, threading.get_ident()
    job_id, _, results = _finishing_run(h, monkeypatch)
    release, failures = worker.release_memory, []

    def fails():
        if len(failures) == 2:  # the one after the job
            return release()
        failures.append((threading.get_ident() == owner, bool(results)))
        raise MemoryError()

    monkeypatch.setattr(worker, 'release_memory', fails)
    assert worker.process_one(h.app.state.engine)
    assert failures == [(True, False), (True, True)]  # before the final check, and after the solver
    assert [(record.job_id, record.error_code) for record in caplog.records
            if record.getMessage() == 'memory_release_failed'] == [(job_id, 'MemoryError')] * 2
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 1
        assert row.result['additions'] == results[0]['additions'] and row.result['score'] == results[0]['score'] is not None


@pytest.mark.parametrize('h', [pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('second', ['run', 'heartbeat'])
def test_two_saves_of_one_finished_run_that_meet_never_fail_it(budget_h, monkeypatch, second):
    """One thread keeps the job row until the other has hit the lock limit (#4265)."""
    h, owner = budget_h, threading.get_ident()
    job_id, solved, results = _finishing_run(h, monkeypatch)
    held, gave_up, limits = threading.Event(), threading.Event(), []
    heartbeat, persist, current = worker.heartbeat_job, worker.persist_generation_candidate, worker.generation_candidate_current

    def hold():
        held.set()
        assert gave_up.wait(30)

    def give_up(write, *args, **kwargs):
        try:
            return write(*args, **kwargs)
        except (OperationalError, DatabaseWriteTimeout) as error:
            limits.append(getattr(getattr(error, 'orig', None), 'sqlstate', type(error).__name__))
            gave_up.set()
            raise

    def beat(*args, **kwargs):
        if threading.get_ident() == owner or not solved.is_set() or gave_up.is_set():
            return heartbeat(*args, **kwargs)
        if second == 'heartbeat':
            assert held.wait(30)
            return give_up(heartbeat, *args, **kwargs)
        alive = heartbeat(*args, **kwargs)  # holds the row until this transaction ends
        hold()
        return alive

    def store(*args, **kwargs):
        if second == 'heartbeat' or gave_up.is_set():
            return persist(*args, **kwargs)
        assert held.wait(30)
        return give_up(persist, *args, **kwargs)

    def in_the_write(*args, **kwargs):
        if second == 'heartbeat' and threading.get_ident() == owner and solved.is_set() and not held.is_set():
            hold()
        return current(*args, **kwargs)

    monkeypatch.setattr(worker, 'heartbeat_job', beat)
    monkeypatch.setattr(worker, 'persist_generation_candidate', store)
    monkeypatch.setattr(worker, 'generation_candidate_current', in_the_write)
    assert worker.process_one(h.app.state.engine)
    assert limits == [{'run': 'DatabaseWriteTimeout', 'heartbeat': '55P03'}[second]]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 1
        assert row.result['additions'] == results[0]['additions'] and row.result['score'] == results[0]['score'] is not None


def test_a_finished_run_that_cannot_be_saved_within_its_lease_is_taken_up_again(budget_h, monkeypatch):
    h, owner = budget_h, threading.get_ident()
    engine = h.app.state.engine
    job_id, solved, _ = _finishing_run(h, monkeypatch)
    heartbeat, refused, tries, offset = worker.heartbeat_job, threading.Event(), [], [0]
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0], sleep=time.sleep)

    def beat(*args, **kwargs):
        if solved.is_set() and threading.get_ident() != owner:
            refused.set()
            raise DatabaseWriteTimeout()
        return heartbeat(*args, **kwargs)

    def busy(*args, **kwargs):
        tries.append(kwargs['deadline'])
        if len(tries) == 3:  # the lease ends here, after any renewal that was under way when the solver returned
            assert refused.wait(30)
            offset[0] = worker.JOB_LEASE_SECONDS
        raise DatabaseWriteTimeout()

    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    monkeypatch.setattr(worker, 'heartbeat_job', beat)
    monkeypatch.setattr(worker, 'persist_generation_candidate', busy)
    assert worker.process_one(engine)
    assert len(tries) == 3
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.error_code is None and row.completed_at is None
    retry_write(engine, lambda db: expire(db, job_id))
    monkeypatch.undo()
    claim = worker.claim_pending(engine)
    assert claim['id'] == job_id and claim['attempt'] == 2


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('lost', ['no free connection', 'connection reset'])
def test_a_finished_schedule_outlives_a_database_that_is_away_for_a_moment(budget_h, monkeypatch, lost):
    """Once at the early save and once at the finish (issue 4750). Each time the run failed and its schedule went with it."""
    from sqlalchemy.exc import OperationalError, TimeoutError as PoolTimeout
    h, engine = budget_h, budget_h.app.state.engine
    job_id, _, results = _finishing_run(h, monkeypatch)
    away = []

    def once(name):
        original = getattr(worker, name)

        def call(*args, **kwargs):
            if name not in away:
                away.append(name)
                raise (PoolTimeout('Synthetic') if lost == 'no free connection'
                       else OperationalError('SELECT 1', None, Exception('connection reset')))
            return original(*args, **kwargs)
        monkeypatch.setattr(worker, name, call)

    once('persist_generation_candidate')
    once('prepare_generation_finish')
    assert worker.process_one(engine)
    assert away == ['persist_generation_candidate', 'prepare_generation_finish'] and len(results) == 1
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 1
        assert row.result['additions'] == results[0]['additions'] and row.result['validation']['valid']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_schedule_whose_early_save_always_loses_the_connection_ends_its_run(budget_h, monkeypatch):
    """The database answers everybody else: three tries, not the whole lease (issue 4750)."""
    from sqlalchemy.exc import OperationalError
    h, engine = budget_h, budget_h.app.state.engine
    job_id, _, _ = _finishing_run(h, monkeypatch)
    tries = []

    def loses(*args, **kwargs):
        tries.append(True)
        raise OperationalError('UPDATE', None, Exception('connection reset'))

    monkeypatch.setattr(worker, 'persist_generation_candidate', loses)
    assert worker.process_one(engine)
    assert len(tries) == worker.OWN_LOSSES
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.status, row.error_code, row.attempts) == ('failed', 'DATABASE_UNAVAILABLE', 1)
    assert worker.claim_pending(engine) is None


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_finished_run_whose_early_save_never_got_through_is_stored_by_the_finish(budget_h, monkeypatch):
    """The early save stops with the lease it began under; the heartbeat has renewed that lease, so the finish has time."""
    h, engine, owner = budget_h, budget_h.app.state.engine, threading.get_ident()
    job_id, _, results = _finishing_run(h, monkeypatch)
    heartbeat, renewed, offset, half = worker.heartbeat_job, threading.Event(), [0], worker.JOB_LEASE_SECONDS / 2
    tries, stored, renewals = [], [], []
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + offset[0], sleep=time.sleep)

    def beat(*args, **kwargs):
        if threading.get_ident() != owner and offset[0] == half:
            renewals.append(1)
            if len(renewals) == 2:  # the one before it has prolonged the lease
                renewed.set()
        return heartbeat(*args, **kwargs)

    def written(_connection, _cursor, statement, *_):
        if statement.startswith('UPDATE jobs SET') and re.search(r'[ ,]result=', statement):
            stored.append(statement)

    def busy(*args, **kwargs):
        tries.append(kwargs['deadline'])
        if len(tries) == 1:
            offset[0] = half
        elif len(tries) == 3:  # the lease this save began under is over, the renewed one is not
            assert renewed.wait(30)
            offset[0] = 2 * half
        raise DatabaseWriteTimeout()

    monkeypatch.setattr(worker, 'time', clock)
    monkeypatch.setattr(database, 'time', clock)
    monkeypatch.setattr(worker, 'heartbeat_job', beat)
    monkeypatch.setattr(worker, 'persist_generation_candidate', busy)
    once_a_minute.listen(engine, written)
    try:
        assert worker.process_one(engine)
    finally:
        once_a_minute.remove(engine, written)
    assert len(tries) == 3 and len(set(tries)) == 1  # renewals never prolong the tries
    assert len(stored) == 1
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 1
        assert row.result['additions'] == results[0]['additions'] and row.result['validation']['valid']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('killed_in, first_handover', [
    pytest.param('review_allocation_quality', 'stored', id='review'),
    pytest.param('persist_generation_candidate', 'stored', id='save'),
    pytest.param('persist_generation_candidate', 'busy', id='save-after-a-busy-row')])
def test_a_worker_killed_before_its_finished_run_is_saved_loses_none_of_its_places(budget_h, monkeypatch, killed_in,
                                                                                  first_handover):
    """The save is where the whole result is encoded, so where a small container is most likely stopped."""
    h, engine = budget_h, budget_h.app.state.engine
    job_id, _, results = _finishing_run(h, monkeypatch)
    # No checkpoint is due in time by itself, and no heartbeat gets to store one.
    monkeypatch.setattr(cp_sat, 'CHECKPOINT_INTERVAL_SECONDS', 1000)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 1000)

    def killed(*args, **kwargs):
        raise SystemExit('The worker was killed')

    def places(rows):
        return sorted((row['shift_id'], row['participant']['person_id'], row['participant'].get('supervisor_person_id'))
                      for row in rows)

    generate, write, handovers = cp_sat.generate, worker.retry_write, []

    def finishing(snapshot, *, checkpoint, **kwargs):
        def handed_over(state):
            if (state.get('result') or {}).get('validation') is not None:
                handovers.append(first_handover)
            checkpoint(state)

        return generate(snapshot, checkpoint=handed_over, **kwargs)

    def busy_once(*args, context=None, **kwargs):
        if context and context['job_phase'] == 'checkpoint' and handovers == ['busy']:
            handovers.append('tried')
            raise DatabaseWriteTimeout()
        return write(*args, context=context, **kwargs)

    monkeypatch.setattr(worker, 'JOB_LEASE_SECONDS', 3000)
    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'generate', finishing)
        patch.setattr(worker, 'retry_write', busy_once)
        patch.setattr(worker, killed_in, killed)
        with pytest.raises(SystemExit):
            worker.process_one(engine)
    finished, = results
    assert handovers == (['stored'] if first_handover == 'stored' else ['busy', 'tried'])
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result is None
        stored = row.resume_checkpoint['result']
        assert places(stored['additions']) == places(finished['additions']) != []
        assert 'candidate_evidence' not in stored and 'validation' not in stored
        row.heartbeat_at = m.now() - timedelta(seconds=3001)
    assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 2
        assert row.result['validation']['valid'] and row.result['score'] >= finished['score']


def test_an_error_between_the_solver_and_the_save_ends_the_run_as_failed(budget_h, monkeypatch):
    h, engine = budget_h, budget_h.app.state.engine
    job_id, solved, _ = _finishing_run(h, monkeypatch)
    heartbeat, beaten, beats = worker.heartbeat_job, threading.Event(), []

    def beat(*args, **kwargs):
        alive = heartbeat(*args, **kwargs)
        if solved.is_set():
            beats.append(1)
            if len(beats) > 2:
                beaten.set()
        return alive

    def broken(*args, **kwargs):
        solved.set()
        assert beaten.wait(30)  # whatever a heartbeat would store is stored
        raise RuntimeError('synthetic')

    monkeypatch.setattr(worker, 'heartbeat_job', beat)
    monkeypatch.setattr(worker, 'review_allocation_quality', broken)
    assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.error_code == 'RuntimeError'
        workspace_id = row.workspace_id
    monkeypatch.undo()
    workspace = h.detail(workspace_id)['workspace']
    refused = h.command('coordinator', 'generation.apply', {
        'workspace_id': workspace_id, 'job_id': job_id, 'reason': 'Synthetic apply'}, revision=workspace['revision'], status=409)
    assert refused['error']['code'] == 'JOB_STATE'


@pytest.mark.parametrize('error', [DatabaseWriteTimeout, DataError('synthetic', {}, Exception('string or blob too big'))],
                         ids=['busy', 'refused'])
def test_places_that_cannot_be_stored_never_fail_a_finished_run(budget_h, monkeypatch, error):
    h, engine, owner = budget_h, budget_h.app.state.engine, threading.get_ident()
    job_id, _, results = _finishing_run(h, monkeypatch)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', 1000)
    monkeypatch.setattr(worker, 'JOB_LEASE_SECONDS', 3000)
    store, refused = worker.checkpoint_job, []

    def refuse(db, claim, state, **kwargs):
        if (state.get('result') or {}).get('checkpointed') and db.get(m.Job, job_id).result is None:
            refused.append(threading.get_ident())
            raise error
        return store(db, claim, state, **kwargs)

    monkeypatch.setattr(worker, 'checkpoint_job', refuse)
    assert worker.process_one(engine)
    assert refused == [owner, owner]
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None and row.attempts == 1
        assert row.result['additions'] == results[0]['additions']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_the_heartbeat_never_encodes_the_finished_result_a_second_time(budget_h, monkeypatch):
    h, encoded = budget_h, []
    job_id, solved, results = _finishing_run(h, monkeypatch)
    prepare, review, beats, heartbeat = worker.prepare_candidate_write, worker.review_allocation_quality, [], worker.heartbeat_job
    beaten = threading.Event()

    def beat(*args, **kwargs):
        alive = heartbeat(*args, **kwargs)
        if solved.is_set():
            beats.append(1)
            if len(beats) > 1:
                beaten.set()
        return alive

    def after_two_heartbeats(*args, **kwargs):
        solved.set()
        assert beaten.wait(30)
        return review(*args, **kwargs)

    def count(dialect, result, **kwargs):
        if result.get('score_completed'):
            encoded.append(threading.get_ident())
        return prepare(dialect, result, **kwargs)

    monkeypatch.setattr(worker, 'heartbeat_job', beat)
    monkeypatch.setattr(worker, 'review_allocation_quality', after_two_heartbeats)
    monkeypatch.setattr(worker, 'prepare_candidate_write', count)
    assert worker.process_one(h.app.state.engine)
    assert encoded == [threading.get_ident()]
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result['additions'] == results[0]['additions']


@pytest.mark.parametrize('invalid', ['fingerprint', 'permission'])
def test_first_recovery_does_not_return_an_unmatched_or_unauthorised_saved_proposal(h, invalid):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': (
        'another-input' if invalid == 'fingerprint' else claim['input']['fingerprint'])}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'prepared': 'kept', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        expire(db, job_id)
        if invalid == 'permission':
            db.get(m.Identity, claim['requested_by']).disabled = True
    next_attempt = worker.claim_pending(engine)
    assert bool(next_attempt) == (invalid == 'fingerprint')
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result is None
        assert row.status == ('running' if invalid == 'fingerprint' else 'failed')
        if invalid == 'permission':
            assert row.error_code == 'ACCESS_REVOKED'


@pytest.mark.parametrize('recovery', ['heartbeat', 'finish'])
def test_temporary_checkpoint_contention_keeps_solving_and_persists_pending_best(h, monkeypatch, recovery):
    job_id = generation_job(h)
    engine = h.app.state.engine
    persisted = threading.Event()
    checkpoint_job = worker.checkpoint_job
    writes = []
    state = {'key': 'synthetic-key', 'model': 'data', 'prepared': 'kept', 'hint': [1]}

    def busy_once(db, claim, saved, **kwargs):
        assert 'model' not in saved and 'prepared' not in saved
        writes.append(saved)
        if len(writes) == 1:
            raise DatabaseWriteTimeout()
        alive = checkpoint_job(db, claim, saved, **kwargs)
        if alive:
            event.listen(db, 'after_commit', lambda _: persisted.set(), once=True)
        return alive

    monkeypatch.setattr(worker, 'checkpoint_job', busy_once)
    if recovery == 'heartbeat':
        monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)

    def solving(snapshot, *, checkpoint, cancelled, **kwargs):
        checkpoint(state)
        assert not cancelled(), 'Temporary checkpoint contention cancelled a useful search'
        if recovery == 'heartbeat':
            assert persisted.wait(5), 'Heartbeat did not retry the pending best solution'
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.error_code is None
        assert saved_state(row) == state
    assert len(writes) == 2 and all(saved == {'key': state['key'], 'hint': state['hint']} for saved in writes)


def test_incumbent_checkpoint_does_not_read_or_rewrite_immutable_preparation(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'synthetic-key', 'model': 'large immutable model', 'prepared': {'data': [1, 2]},
             'hint': [0], 'has_solution': True}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    statements = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    once_a_minute.listen(engine, capture)
    improved = {**state, 'hint': [1]}
    try:
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, improved))
    finally:
        once_a_minute.remove(engine, capture)
    updates = [statement for statement in statements if statement.startswith('update jobs')]
    assert updates and all('resume_checkpoint' in statement and 'resume_state' not in statement for statement in updates)
    assert not any('resume_state' in statement or 'input_snapshot' in statement for statement in statements)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.resume_state['encoding'] == 'gzip'
        assert decompress_state(row.resume_state) == {key: state[key] for key in ('key', 'model', 'prepared')}
        assert saved_state(row) == improved


def test_changed_preparation_key_replaces_model_and_checkpoint_together(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    first = {'key': 'old-key', 'model': 'old-model', 'prepared': {}, 'hint': [0]}
    replacement = {'key': 'new-key', 'model': 'new-model', 'prepared': {'data': 1}, 'hint': [1]}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, first))
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, replacement))
    with transaction(engine) as db:
        assert saved_state(db.get(m.Job, job_id)) == replacement


def test_native_worker_compresses_preparation_once_outside_write_transactions(h, monkeypatch):
    from packages.domain import solver_resume
    job_id = generation_job(h)
    engine = h.app.state.engine
    local = threading.local()
    writes = worker.retry_write
    compress = solver_resume.compress_state
    checkpoint_job = worker.checkpoint_job
    calls = []

    def tracked_write(engine, operation, *args, **kwargs):
        local.writing = True
        try:
            return writes(engine, operation, *args, **kwargs)
        finally:
            local.writing = False

    def compressed(state):
        assert not getattr(local, 'writing', False)
        calls.append(state['key'])
        return compress(state)

    def checked_checkpoint(db, claim, state, **kwargs):
        assert 'model' not in state and 'prepared' not in state
        return checkpoint_job(db, claim, state, **kwargs)

    def solving(snapshot, *, checkpoint, **kwargs):
        state = {'key': 'compressed-once', 'model': 'x' * 200_000, 'prepared': {'data': [1, 2]}, 'hint': []}
        checkpoint(state)
        checkpoint({'key': state['key'], 'hint': [1], 'search_elapsed_seconds': 2})
        return {'status': 'needs_more_time', 'additions': [], 'removals': []}

    monkeypatch.setattr(worker, 'retry_write', tracked_write)
    monkeypatch.setattr(worker, 'checkpoint_job', checked_checkpoint)
    monkeypatch.setattr(solver_resume, 'compress_state', compressed)
    monkeypatch.setattr(cp_sat, 'generate', solving)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    assert calls == ['compressed-once']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert len(row.resume_state['data']) < 5000
        assert saved_state(row)['hint'] == [1]
        assert saved_state(row)['model'] == 'x' * 200_000


def test_completed_proposal_clears_private_resume_state_atomically(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    state = {'key': 'prepared', 'model': 'data', 'prepared': {}, 'hint': [1], 'result': proposal}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == proposal and row.resume_state is not None
        assert 'result' not in row.resume_checkpoint
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        assert row.resume_state is None and row.resume_checkpoint is None


def test_finish_keeps_new_result_when_prior_result_is_not_checkpointed(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    prior = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
             'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Job, job_id).result = prior
    new = {'status': 'requirements_conflict'}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, new, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == new


def native_checkpoint(snapshot):
    states = []

    def capture(state):
        if 'model' in state or (state.get('result') or {}).get('checkpointed'):
            states.append(deepcopy(state))

    assert cp_sat.generate(snapshot, 3, deterministic=True, checkpoint=capture)['validation']['valid']
    return {**states[0], **states[-1]}


@pytest.mark.parametrize('checkpoint,solver_status,condition', [
    pytest.param('empty', 'FEASIBLE', 'current', id='empty'),
    pytest.param('invalid', 'FEASIBLE', 'current', id='invalid'),
    pytest.param('missing-removal', 'FEASIBLE', 'current', id='missing-removal'),
    pytest.param('missing-shift', 'FEASIBLE', 'current', id='missing-shift'),
    pytest.param('unchanged', 'FEASIBLE', 'current', id='unchanged'),
    pytest.param('valid', 'FEASIBLE', 'current', id='valid'),
    pytest.param('valid', 'OPTIMAL', 'current', id='valid-terminal-optimal'),
    pytest.param('valid', 'INFEASIBLE', 'current', id='valid-terminal-infeasible'),
    pytest.param('valid', None, 'current', id='valid-no-terminal-status'),
    pytest.param('none', 'FEASIBLE', 'expired', id='expired-no-checkpoint'),
    pytest.param('empty', 'FEASIBLE', 'expired', id='expired-empty'),
    pytest.param('invalid', 'FEASIBLE', 'expired', id='expired-invalid'),
    pytest.param('valid', 'FEASIBLE', 'expired', id='expired-valid'),
    pytest.param('valid', 'FEASIBLE', 'submitted', id='submitted'),
    pytest.param('valid', 'FEASIBLE', 'superseded', id='superseded'),
])
def test_finish_preserves_translation_error_without_a_populated_valid_checkpoint(
        budget_h, checkpoint, solver_status, condition):
    h = budget_h
    person = h.seed['people'][0]
    booked = [person] if checkpoint in {'empty', 'missing-removal', 'missing-shift', 'unchanged'} else []
    job_id, claim, state = restore_scenario(
        h,
        ('finish_translation_setup', bool(booked)),
        lambda target: _build_finish_translation_setup(target, bool(booked)),
    )
    engine = h.app.state.engine
    [duty] = claim['input']['shifts']
    if checkpoint != 'none':
        saved = {**state['result']}
        additions = saved['additions']
        removals = saved['removals']
        assert bool(additions) == (not booked) and not removals
        if checkpoint == 'invalid':
            [addition] = additions
            saved['additions'] = [{**addition, 'participant': {**addition['participant'],
                'end': (datetime.fromisoformat(duty['start']) + timedelta(hours=1)).isoformat()}}]
        elif checkpoint == 'missing-removal':
            saved['removals'] = [{'shift_id': duty['id'], 'assignment_id': 'absent', 'person_id': person}]
        elif checkpoint == 'missing-shift':
            saved['additions'] = [{'shift_id': 'absent', 'participant': duty['participants'][0]}]
        elif checkpoint == 'unchanged':
            original = duty['participants'][0]
            saved['additions'] = [{'shift_id': duty['id'], 'participant': original}]
            saved['removals'] = [{'shift_id': duty['id'], 'assignment_id': original['id'], 'person_id': person}]
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {**state, 'result': saved}))
    stale = condition in {'submitted', 'superseded'}
    if condition != 'current':
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            if condition == 'expired':
                row.created_at -= timedelta(days=h.settings.generation_resume_days + 1)
            elif condition == 'submitted':
                db.get(m.Workspace, row.workspace_id).status = 'submitted'
            else:
                db.add(m.Job(kind='generation', department_id=row.department_id, workspace_id=row.workspace_id,
                    requested_by=row.requested_by, input_fingerprint=row.input_fingerprint,
                    status='succeeded', input_snapshot=row.input_snapshot,
                    created_at=row.created_at + timedelta(microseconds=1)))
    error = {'status': 'translation_error', 'optimality_proven': False, 'additions': [], 'removals': []}
    if solver_status is not None:
        error['solver_status'] = solver_status
    with transaction(engine) as db:
        spent = (db.get(m.Job, job_id).search_control or {}).get('spent_seconds', 0)
    expected_error = {**error, 'search_elapsed_seconds': spent} if spent else error
    prepared = worker.prepare_generation_finish(engine, claim, error, None, progress=None, error_detail=None)
    assert retry_write(engine, lambda db: worker.finish_job(db, {**claim, '_generation_finish': prepared}, error, None))
    recovered = checkpoint == 'valid' and not stale
    resumable = recovered and condition == 'current'
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        result = row.result
        if recovered:
            assert '_checkpoint_recovery' not in result
            assert result['status'] == 'candidate_feasible' and result['validation']['valid']
            assert result['additions'] == additions
            assert result['checkpointed'] and not result['optimality_proven']
            assert bool(result.get('resume_available')) is resumable
            if resumable:
                assert row.resume_state and row.resume_checkpoint
                assert row.resume_checkpoint['result'] == saved
        else:
            assert result == (None if stale else expected_error)
        if not resumable:
            assert row.resume_state is None and row.resume_checkpoint is None

    path = f'/api/jobs/{job_id}'
    detail = h.get('coordinator', path)['job']
    status = h.get('coordinator', path + '/status')['job']
    for view in (detail, status):
        if stale:
            assert view['status'] == 'failed' and view['outcome'] == 'failed'
            assert view['error_code'] == 'STALE_INPUTS' and view['result'] is None
            assert 'solver_status' not in view
            continue
        assert view['status'] == 'succeeded'
        assert view.get('solver_status') == view['result'].get('solver_status') == solver_status
        if solver_status is None:
            assert 'solver_status' not in view and 'solver_status' not in view['result']
        if recovered:
            assert view['outcome'] == 'partial'
            assert view['result']['generation_outcome'] == {
                'status': 'UNKNOWN', 'candidate': 'with_gaps', 'strict_status': None, 'optimality_proven': False,
            }
        else:
            assert view['outcome'] == 'failed' and view['result']['status'] == 'translation_error'
    if recovered:
        assert detail['result']['checkpointed'] and detail['result']['optimality_proven'] is False
    assert bool((detail['result'] or {}).get('resume_available')) is resumable


@pytest.mark.parametrize('solver_status', ['OPTIMAL', 'FEASIBLE', 'INFEASIBLE', 'UNKNOWN', 'MODEL_INVALID'])
@pytest.mark.parametrize('failure_stage', ['stage', 'finish'])
def test_failed_terminal_write_preserves_the_returned_solver_status(budget_h, monkeypatch, solver_status, failure_stage):
    h = budget_h
    _, job_id = _budget_unassigned_job(h)
    if failure_stage == 'finish' and solver_status in {'OPTIMAL', 'FEASIBLE'}:
        result_status = 'candidate_feasible'
    else:
        result_status = 'model_invalid' if solver_status == 'MODEL_INVALID' else 'translation_error'
    solver_result = {'status': result_status, 'solver_status': solver_status, 'weighted_status': 'UNKNOWN',
                     'additions': [], 'removals': [], 'score_completed': False}
    monkeypatch.setattr(cp_sat, 'generate', lambda snapshot, **kwargs: {
        **solver_result, 'input_fingerprint': snapshot['fingerprint']})

    def fail_commit(_):
        raise RuntimeError('Interrupted before the terminal commit')

    if failure_stage == 'stage':
        store = worker.store_generation_candidate

        def fail_stage(job, *args, **kwargs):
            from sqlalchemy.orm import object_session

            store(job, *args, **kwargs)
            event.listen(object_session(job), 'before_commit', fail_commit, once=True)

        monkeypatch.setattr(worker, 'store_generation_candidate', fail_stage)
    else:
        finish = worker.finish_job

        def fail_finish(db, claim, result, error, **kwargs):
            stored = finish(db, claim, result, error, **kwargs)
            if error is None:
                event.listen(db, 'before_commit', fail_commit, once=True)
            return stored

        # Exercise a failure before either writer commits the solver receipt.
        monkeypatch.setattr(worker, 'persist_generation_terminal', lambda *args, **kwargs: None)
        monkeypatch.setattr(worker, 'finish_job', fail_finish)

    assert h.process_jobs(solver_workers=1)
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        row = h.get('coordinator', path + suffix)['job']
        assert row['status'] == 'failed' and row['error_code'] == 'RuntimeError'
        assert row['solver_status'] == row['result']['solver_status'] == solver_status
        if suffix != '/status':
            assert row['result']['weighted_status'] == 'UNKNOWN'
        assert row['result']['status'] == ('failed' if result_status == 'candidate_feasible' else result_status)


def test_failed_terminal_write_keeps_status_from_a_private_checkpoint(budget_h, monkeypatch):
    h = budget_h
    _, created = start(h)
    terminal = {'status': 'translation_error', 'checkpointed': True, 'solver_status': 'UNKNOWN',
                'weighted_status': 'FEASIBLE', 'checkpoint_assignments': [{'person_id': h.seed['people'][0]}],
                'additions': [{'person_id': h.seed['people'][0]}], 'removals': []}
    monkeypatch.setattr(cp_sat, 'generate', lambda *args, **kwargs: terminal)

    def fail_stage(*args, **kwargs):
        raise RuntimeError('Interrupted before staging the terminal receipt')

    monkeypatch.setattr(worker, 'persist_generation_terminal', fail_stage)
    assert h.process_jobs(solver_workers=1)
    with transaction(h.app.state.engine) as db:
        job = db.get(m.Job, created['id'])
        assert job.status == 'failed' and job.error_code == 'RuntimeError'
        assert job.result == {'status': 'failed', 'score_completed': False,
                              'solver_status': 'UNKNOWN', 'weighted_status': 'FEASIBLE'}


@pytest.mark.parametrize('change', ['none', 'checkpoint', 'model', 'lease', 'cancel'])
def test_terminal_checkpoint_is_restored_outside_the_write_and_fenced(budget_h, monkeypatch, change):
    from packages.domain import solver_resume

    h = budget_h
    engine = h.app.state.engine
    job_id, claim, state = restore_scenario(h, 'terminal_checkpoint_setup', _build_terminal_checkpoint_setup)
    assert state['result']['additions']
    original = deepcopy(state)
    restore = solver_resume.restore
    restored = []
    active_writers = set()

    def begin_write(connection, cursor, sql, parameters, context, executemany):
        if sql == 'BEGIN IMMEDIATE' or 'FOR UPDATE' in sql:
            active_writers.add(connection)

    def end_write(connection):
        active_writers.discard(connection)

    def restore_unlocked(*args, **kwargs):
        assert not active_writers, 'The solver model was restored while a writer held the job row'
        restored.append(True)
        if len(restored) == 1 and change in {'checkpoint', 'model', 'lease'}:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id, with_for_update=True)
                if change == 'checkpoint':
                    job.resume_checkpoint = {**job.resume_checkpoint, 'has_solution': False, 'confirmed': None}
                elif change == 'model':
                    job.resume_state = {**job.resume_state, 'data': 'changed under the same key'}
                else:
                    job.attempts += 1
        return restore(*args, **kwargs)

    terminal = {'status': 'translation_error', 'solver_status': 'INFEASIBLE', 'score_completed': False,
                'additions': [], 'removals': []}
    event.listen(engine, 'before_cursor_execute', begin_write)
    event.listen(engine, 'commit', end_write)
    event.listen(engine, 'rollback', end_write)
    monkeypatch.setattr(solver_resume, 'restore', restore_unlocked)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    worker.persist_generation_terminal(engine, claim, terminal, deadline=claim['lease_started'] + JOB_LEASE_SECONDS)
    assert restored and state == original
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        if change == 'lease':
            assert job.result is None and job.attempts == claim['attempt'] + 1
        elif change in {'checkpoint', 'model'}:
            assert job.result['status'] == 'translation_error'
        else:
            assert job.result['status'] == 'candidate_feasible' and job.result['_checkpoint_recovery'] == 'translation_error'
    if change == 'cancel':
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel the running attempt'}, job_id)
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'cancelled' and '_checkpoint_recovery' not in job.result


def test_translation_fallback_tries_populated_provisional_after_empty_confirmed(budget_h):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain.solver_control import SolverControl
    from packages.domain.solver_resume import prepared_state

    h = budget_h
    person = h.seed['people'][0]
    duty_type = h.configure('assignment_types', {'name': 'Optional checkpoint duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'maximum': 1}]}})['record']['id']
    workspace = h.shift(h.workspace(), typ=duty_type, people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    snapshot = claim['input']
    options = GenerationOptions.model_validate(snapshot['generation_options'])
    prepared = cp_sat._prepare(snapshot, 3, 1, SolverControl(), options, False, False)
    state = prepared_state(worker.generation_preparation_key(snapshot), prepared)
    [duty] = snapshot['shifts']

    def witness(attends, *, provisional):
        model = prepared['model'].clone()
        model.add(prepared['choices'][duty['id'], person] == attends)
        solver = cp_sat.cp_model.CpSolver()
        solver.parameters.num_workers = 1
        assert solver.solve(model) in (cp_sat.cp_model.OPTIMAL, cp_sat.cp_model.FEASIBLE)
        hint = list(solver.response_proto.solution)[:prepared['score_variable_start']]
        assignments = cp_sat.checkpoint_assignments(prepared, hint)
        return {'has_solution': True, 'hint': hint, 'provisional': provisional,
                'checkpoint_assignments': assignments,
                'result': cp_sat.checkpoint_candidate(snapshot, prepared, hint, assignments)}

    empty, populated = witness(0, provisional=False), witness(1, provisional=True)
    assert not empty['result']['additions'] and populated['result']['additions']
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {**state, **populated, 'confirmed': empty}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        stopped = worker.recover_saved_checkpoint(row, {'status': 'needs_more_time', 'stop_reason': 'operator_stop'})
        assert stopped['validation']['valid'] and not stopped['additions']
        recovered = worker.recover_saved_checkpoint(row, {'status': 'translation_error', 'solver_status': 'INFEASIBLE'})
        assert recovered['additions'] == populated['result']['additions']
        assert recovered['validation']['valid'] and recovered['solver_status'] == 'INFEASIBLE'


@pytest.mark.parametrize('ending,raw,native_error', [
    ('finish', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('lease', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('exception', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('finish', 'valid', cp_sat.cp_model.MODEL_INVALID),
    ('lease', 'valid', cp_sat.cp_model.MODEL_INVALID),
    ('before_receipt', 'empty', cp_sat.cp_model.INFEASIBLE),
    ('before_receipt', 'invalid', cp_sat.cp_model.INFEASIBLE),
    ('before_receipt', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('timeout', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('stop_retry', 'valid', cp_sat.cp_model.INFEASIBLE),
    ('exhausted', 'valid', cp_sat.cp_model.INFEASIBLE),
])
def test_native_completion_error_survives_heartbeat_and_lease_loss(budget_h, monkeypatch, ending, raw, native_error, stop_clock):
    from packages.domain.solver_control import SolverControl
    from tests.test_generation_population import apply
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    engine = h.app.state.engine
    booked = raw == 'empty'
    workspace, job = restore_scenario(
        h,
        ('native_completion_setup', booked),
        lambda target: _build_native_completion_setup(target, booked),
    )
    job_id = job['id']
    heartbeat_saved = threading.Event()
    checkpoint_job, generate, solve = worker.checkpoint_job, cp_sat.generate, SolverControl.solve
    recover_saved = worker.recover_saved_checkpoint
    checkpoints, terminal = [], []

    def recover_before_write(db_job, terminal_result, **kwargs):
        from sqlalchemy.orm import object_session

        assert 'rota_write' not in object_session(db_job).connection().info
        return recover_saved(db_job, terminal_result, **kwargs)

    def capture_write(db, claim, state, **kwargs):
        alive = checkpoint_job(db, claim, state, **kwargs)
        if alive and state.get('provisional') is True and state.get('result'):
            # Completion reads through a separate transaction.
            event.listen(db, 'after_commit', lambda _: heartbeat_saved.set(), once=True)
        return alive

    def generate_error(snapshot, *, checkpoint, **kwargs):
        def capture_solution(state):
            candidate = state.get('result')
            if state.get('provisional') is not True or not candidate:
                checkpoint(state)
                return
            if raw == 'empty':
                candidate = {**candidate, 'additions': [], 'removals': []}
            elif raw == 'invalid':
                [addition] = candidate['additions']
                participant = addition['participant']
                candidate = {**candidate, 'additions': [{**addition, 'participant': {**participant,
                    'end': (datetime.fromisoformat(participant['start']) + timedelta(minutes=1)).isoformat()}}]}
            state = {**state, 'result': candidate}
            checkpoints.append(state)
            heartbeat_saved.clear()
            checkpoint(state)
            assert heartbeat_saved.wait(5), 'Heartbeat did not commit the provisional checkpoint'

        result = generate(snapshot, 3, deterministic=True, checkpoint=capture_solution, **kwargs)
        terminal.append(result)
        if ending in {'before_receipt', 'stop_retry'} and len(terminal) == 1:
            raise SystemExit('Interrupted before receipt')
        return result

    def fail_completion(control, solver, model, tier):
        if tier is None:
            with transaction(engine) as db:
                row = db.get(m.Job, job_id)
                assert row.resume_checkpoint['provisional'] is True and row.result is None
                assert row.resume_checkpoint['result']['checkpointed']
            if ending == 'stop_retry' and terminal:
                assert control.stopped
                return cp_sat.cp_model.UNKNOWN
            control.stopped = True
            control.stop_deadline = stop_clock[0] + control.stop_grace_seconds
            native_solve = solver.solve
            presolve = []
            if native_error == cp_sat.cp_model.INFEASIBLE:
                model.add_bool_or([])
            else:
                model.proto.variables[0].domain.clear()

            def at_cutoff(model, callback):
                presolve.append(solver.parameters.cp_model_presolve)
                status = native_solve(model, callback)
                assert status == native_error
                # Infeasibility is definitive only after the confirmation.
                if status == cp_sat.cp_model.MODEL_INVALID or not presolve[-1]:
                    stop_clock[0] = control.stop_deadline
                return status

            monkeypatch.setattr(solver, 'solve', at_cutoff)
            status = solve(control, solver, model, tier)
            assert presolve == ([True, False] if native_error == cp_sat.cp_model.INFEASIBLE else [True])
            assert status == native_error
            return status
        return solve(control, solver, model, tier)

    def interrupt_finish(db, claim, result, error, **kwargs):
        # A delayed raw replay must leave the independently committed disposition alone.
        assert checkpoint_job(db, claim, checkpoints[0])
        assert db.get(m.Job, job_id).result['status'] == expected
        raise SystemExit('Interrupted before finish')

    recovered = raw == 'valid' and native_error == cp_sat.cp_model.INFEASIBLE
    error_status = 'translation_error' if native_error == cp_sat.cp_model.INFEASIBLE else 'model_invalid'
    expected = 'candidate_feasible' if recovered else error_status
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'checkpoint_job', capture_write)
    monkeypatch.setattr(worker, 'recover_saved_checkpoint', recover_before_write)
    monkeypatch.setattr(cp_sat, 'generate', generate_error)
    monkeypatch.setattr(SolverControl, 'solve', fail_completion)
    if ending == 'lease':
        monkeypatch.setattr(worker, 'finish_job', interrupt_finish)
    if ending == 'exception':
        terminal_write = worker.persist_generation_terminal

        def committed_then_failed(*args, **kwargs):
            terminal_write(*args, **kwargs)
            with transaction(engine) as db:
                assert db.get(m.Job, job_id).result['status'] == expected
            raise RuntimeError('Interrupted after the terminal receipt committed')

        monkeypatch.setattr(worker, 'persist_generation_terminal', committed_then_failed)
    if ending not in {'finish', 'exception'}:
        with monkeypatch.context() as lost:
            if ending in {'timeout', 'exhausted'}:
                def writer_blocked(*args, **kwargs):
                    raise DatabaseWriteTimeout()

                def finish_lost(*args, **kwargs):
                    raise SystemExit('Interrupted before finish')

                lost.setattr(worker, 'persist_generation_terminal', writer_blocked)
                lost.setattr(worker, 'finish_job', finish_lost)
            with pytest.raises(SystemExit, match='Interrupted before'):
                h.process_jobs(solver_workers=1)
        if ending == 'stop_retry':
            h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep only a confirmed schedule'}, job_id)
        retry_write(engine, lambda db: expire(db, job_id, exhausted=ending == 'exhausted'))
        if ending == 'lease':
            assert worker.claim_pending(engine, kinds=('generation',)) is None
        elif ending == 'exhausted':
            assert worker.claim_pending(engine, kinds=('generation',)) is None
            for view in generation_views(h, workspace['id'], job_id):
                assert view['status'] == 'failed' and view['error_code'] == 'WORKER_ATTEMPTS_USED'
                assert view['result'] is None or view['result'].get('status') is None
            with transaction(engine) as db:
                row = db.get(m.Job, job_id)
                manifest = row.input_snapshot['generation_manifest']
                assert manifest['job']['status'] == 'failed'
                assert manifest['job']['completed_at'] == aware(row.completed_at).isoformat()
                assert manifest['result']['hash'] is None
            return
        else:
            assert h.process_jobs(solver_workers=1)
            with transaction(engine) as db:
                assert db.get(m.Job, job_id).attempts == 2
            if ending == 'stop_retry':
                assert terminal[1]['status'] == 'needs_more_time'
                for view in generation_views(h, workspace['id'], job_id):
                    result = view['result']
                    assert view['outcome'] == 'needs_more_time' and result['solver_status'] == 'UNKNOWN'
                    assert result['score_completed'] is False and result.get('change_count', 0) == 0
                assert h.command('coordinator', 'job.continue', {'reason': 'Resume the saved search'}, job_id)['job'][
                    'status'] == 'queued'
                return
            assert terminal[1]['status'] == terminal[0]['status']
    else:
        assert h.process_jobs(solver_workers=1)
    assert checkpoints and terminal[0]['status'] == error_status
    failed = ending == 'exception'
    receipt = terminal[-1]
    expected_solver_status = (
        'MODEL_INVALID' if native_error == cp_sat.cp_model.MODEL_INVALID else 'UNKNOWN'
    )
    views = generation_views(h, workspace['id'], job_id)
    for view in views:
        assert view['status'] == ('failed' if failed else 'succeeded')
        assert view['outcome'] == ('partial' if recovered and not failed else 'failed')
        if failed:
            assert view['error_code'] == 'RuntimeError'
        assert (
            view['solver_status']
            == view['result']['solver_status']
            == terminal[0]['solver_status']
            == expected_solver_status
        )
        assert view['result']['status'] == expected and 'checkpoint_assignments' not in view['result']
        assert view['result']['search_stop']['reason'] == 'failed'
        assert view['result']['search_stop']['detail'] == receipt['search_stop']['detail']
    if recovered:
        detail, full, _, _ = views
        for view in (detail, full):
            assert receipt['message'] in view['result']['warnings']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert '_checkpoint_recovery' not in row.result
        assert row.result['optimality_proven'] is False and row.result['score_completed'] is False
        manifest = row.input_snapshot['generation_manifest']
        assert manifest['result']['status'] == expected and manifest['result']['hash']
        assert manifest['job']['id'] == manifest['job']['run_id'] == job_id
        assert manifest['job']['status'] == row.status
        assert manifest['job']['completed_at'] == aware(row.completed_at).isoformat()
        assert manifest['input_fingerprint'] == row.input_fingerprint
        assert bool(row.resume_checkpoint) is (recovered and not failed)
        if recovered:
            assert row.result['validation']['valid'] and row.result['additions'] == checkpoints[0]['result']['additions']
            assert row.result['warnings'] == [receipt['message']]
        else:
            assert row.result['additions'] == row.result['removals'] == []
    if failed:
        assert apply(h, workspace, job, status=409)['error']['code'] == 'JOB_STATE'
    elif recovered:
        assert apply(h, workspace, job)['workspace']['validation']['valid']
    else:
        assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
        assert h.command('coordinator', 'job.continue', {'reason': 'Continue after completion'}, job_id,
                         status=409)['error']['code'] == 'JOB_STATE'


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_legacy_unvalidated_checkpoint_is_private_on_all_reads_and_apply(budget_h):
    from sqlalchemy import update
    from apps.api.auth import authenticate
    from apps.api.errors import Problem
    from apps.api.serialization import JOB_RESULT_VISIBILITY, job_read_metadata, job_result_projection
    from apps.api.services import generation_reconciliation, job_reads, jobs
    from packages.contracts import schemas
    from tests.test_autoschedule_budget_api import start
    from tests.test_generation_population import apply
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    workspace, job = start(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = cp_sat.generate(claim['input'], 3, deterministic=True)
    assert proposal['additions'] and proposal['validation']['valid']
    raw = {key: value for key, value in proposal.items() if key not in {'validation', 'search_stop', 'stop_reason'}}
    raw.update(checkpointed=True)
    # Simulate both old materialized projections, which can survive a worker upgrade.
    metadata = job_read_metadata(claim['input'], proposal)
    metadata.pop(JOB_RESULT_VISIBILITY)
    summary = job_result_projection('generation', proposal)
    state = {'key': worker.generation_preparation_key(claim['input']), 'model': 'synthetic preparation',
             'has_solution': True, 'hint': [1], 'provisional': True, 'result': raw}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    def legacy(db, status):
        db.execute(update(m.Job).where(m.Job.id == job['id']).values(
            result=raw, read_metadata=metadata, result_summary=summary, status=status, revision=m.Job.revision + 1))

    def reads():
        for view in generation_views(h, workspace['id'], job['id']):
            result = view['result'] or {}
            assert result.get('status') is None and 'change_count' not in result
            assert 'additions' not in result and 'removals' not in result
            assert 'generation_outcome' not in result

    retry_write(engine, lambda db: legacy(db, 'running'))
    reads()
    evidence = h.get('coordinator', f"/api/jobs/{job['id']}/evidence")
    assert evidence['total'] == 0 and not evidence['candidates']
    cancelled = h.command('coordinator', 'job.cancel', {'reason': 'Cancel the unfinished run'}, job['id'])['job']
    assert cancelled['status'] == 'cancelled' and cancelled['result'] is None
    reads()
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result is None and row.resume_checkpoint['result'] == raw

    retry_write(engine, lambda db: legacy(db, 'succeeded'))
    reads()
    assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
    client = h.client('coordinator')
    command = schemas.Command(kind='generation.apply', expected_revision=workspace['revision'],
        payload={'workspace_id': workspace['id'], 'job_id': job['id'], 'reason': 'Apply the verified proposal'})

    def actor(db):
        return authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=True)

    with transaction(engine) as db:
        assert not job_reads.proposals(db, actor(db), [db.get(m.Workspace, workspace['id'])])
    with transaction(engine, write=True) as db:
        db.get(m.Job, job['id']).result = proposal
    with transaction(engine) as db:
        plan = generation_reconciliation.prepare(db, actor(db), command)
        assert plan is not None
    retry_write(engine, lambda db: legacy(db, 'succeeded'))
    with transaction(engine, write=True) as db:
        db.info['_generation_plan'] = plan
        with pytest.raises(Problem) as denied:
            jobs.apply_generation(db, actor(db), command)
        assert denied.value.code == 'NO_CANDIDATE'


def test_lost_model_invalid_receipt_replays_search_after_a_confirmed_checkpoint(budget_h, monkeypatch):
    from packages.domain.solver_control import SolverControl
    from tests.test_generation_population import create
    from tests.test_solver_diagnostic_continuation import generation_views

    h = budget_h
    h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'day'}, severity='advisory')
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = create(h, workspace, generation_options={'shortlist_width': 0})
    engine = h.app.state.engine
    generate, solve = cp_sat.generate, SolverControl.solve
    confirmed, errors = [], []
    durable = threading.Event()
    original = worker.checkpoint_job

    def committed(db, claim, state, **kwargs):
        alive = original(db, claim, state, **kwargs)
        if alive and state.get('provisional') is False and (state.get('result') or {}).get('checkpointed'):
            event.listen(db, 'after_commit', lambda _: durable.set(), once=True)
        return alive

    def run(snapshot, *, checkpoint, **kwargs):
        def save(state):
            if state.get('provisional') is not False or not (state.get('result') or {}).get('checkpointed'):
                checkpoint(state)
                return
            durable.clear()
            checkpoint(state)
            assert durable.wait(5), 'Heartbeat did not commit the confirmed checkpoint'
            confirmed.append(state['hint'])

        result = generate(snapshot, 3, deterministic=True, checkpoint=save, **kwargs)
        assert result['status'] == 'model_invalid'
        errors.append(result)
        if len(errors) == 1:
            raise SystemExit('Interrupted before model error committed')
        return result

    def invalidate_later_model(control, solver, model, tier):
        if confirmed and tier is not None:
            damaged = model.clone()
            damaged.proto.variables[0].domain.clear()
            return solve(control, solver, damaged, tier)
        return solve(control, solver, model, tier)

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(SolverControl, 'solve', invalidate_later_model)
    monkeypatch.setattr(worker, 'checkpoint_job', committed)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    with pytest.raises(SystemExit, match='before model error committed'):
        h.process_jobs(solver_workers=1)
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result is None and row.resume_checkpoint['provisional'] is False
    retry_write(engine, lambda db: expire(db, job['id']))
    assert h.process_jobs(solver_workers=1)
    assert len(errors) == 2
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.attempts == 2 and row.resume_checkpoint is None
    for view in generation_views(h, workspace['id'], job['id']):
        assert view['outcome'] == 'failed' and view['result']['status'] == 'model_invalid'


def test_generation_result_metadata_retains_immutable_manifest(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = worker.claim_pending(engine)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        manifest = row.read_metadata['result']['generation_manifest']
        assert manifest['job']['id'] == job_id
        assert manifest['baseline']['hash'] == row.input_snapshot['baseline']['hash']
        assert manifest['result']['status'] == proposal['status']


@pytest.mark.parametrize('invalidate', ['new_run', 'inputs', 'ttl'])
def test_late_checkpoint_cannot_resurrect_invalidated_preparation(h, invalidate):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    state = {'key': 'kept', 'model': 'prepared', 'hint': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    workspace = h.detail(claim['input']['workspace']['id'])['workspace']
    if invalidate == 'new_run':
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
        newest = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                           revision=workspace['revision'])['job']
        with transaction(engine) as db:
            assert db.get(m.Job, newest['id']).created_at > db.get(m.Job, job_id).created_at
        new_claim = retry_write(engine, worker.claim_job)
        assert new_claim['id'] == newest['id']
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, new_claim, {'key': 'newest', 'model': 'data', 'hint': []}))
    elif invalidate == 'inputs':
        h.shift(workspace, people=[])
    else:
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at = m.now() - timedelta(days=8)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state)) == (invalidate != 'new_run')
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if invalidate != 'new_run':
            assert row.resume_state is not None and row.resume_checkpoint is not None
        else:
            assert row.resume_state is None and row.resume_checkpoint is None
        if invalidate == 'new_run':
            assert list(db.scalars(select(m.Job.id).where(m.Job.workspace_id == row.workspace_id,
                m.Job.resume_state.is_not(None)))) == [newest['id']]
    if invalidate == 'ttl':
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.status == 'succeeded' and row.result['status'] == 'needs_more_time'
            assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('cache_name,sweep_name', [
    ('_pruned', 'prune_security_state'),
    ('_feedback_pruned', 'prune_feedback_screenshots'),
    ('_bulk_staged_pruned', 'prune_bulk_staged'),
    ('_generation_pruned', 'prune_generation_state'),
])
def test_housekeeping_throttle_follows_live_engines_not_recycled_ids(h, monkeypatch, cache_name, sweep_name):
    first, second = h.app.state.engine, make_engine(h.settings.database_url)
    elapsed, statements = [1000.0], []
    monkeypatch.setattr(worker, cache_name, type(getattr(worker, cache_name))())
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: elapsed[0]))
    # Reproduce a recycled engine-ID slot without depending on allocator or collection order.
    monkeypatch.setattr(worker, 'id', lambda engine: 1, raising=False)
    sweep = getattr(worker, sweep_name)
    kwargs = {'settings': h.settings} if cache_name in {'_pruned', '_generation_pruned'} else {}

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    once_a_minute.listen(first, capture)
    once_a_minute.listen(second, capture)
    try:
        sweep(first, **kwargs)
        assert statements
        statements.clear()
        assert sweep(first, **kwargs) == 0
        assert not statements
        sweep(second, **kwargs)
        assert statements, 'A different engine must run its own first sweep'
        statements.clear()
        elapsed[0] += 600
        sweep(first, **kwargs)
        assert statements, 'The same engine must resume sweeping after ten minutes'
    finally:
        once_a_minute.remove(first, capture)
        once_a_minute.remove(second, capture)
        second.dispose()
    released = ref(second)
    del second
    gc.collect()
    assert released() is None, 'Throttle state must not retain a discarded engine'


@pytest.mark.parametrize('instant', [
    '2026-10-03T21:59:59.999999+00:00', '2026-10-03T22:00:00+00:00',
    '2026-10-03T23:59:59.999999+00:00', '2026-10-04T00:00:00+00:00',
])
def test_resume_sweep_uses_configured_ttl_without_deleting_results(h, monkeypatch, instant):
    monkeypatch.setattr(m, 'clock_now', lambda: datetime.fromisoformat(instant))
    for client in list(h.clients.values()):
        client.close()
    h.clients.clear()
    job_id = _build_generation_job(h)
    engine = h.app.state.engine
    claim = worker.claim_pending(engine)
    state = {'key': 'kept', 'model': 'prepared', 'hint': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, {'status': 'needs_more_time'}, None))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.created_at = row.completed_at = m.now() - timedelta(days=2)
    assert worker.prune_generation_state(engine, settings=replace(h.settings, generation_resume_days=1)) == 1
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == {'status': 'needs_more_time'}
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize('checkpoint_kind', ['confirmed', 'provisional', 'unexpired'])
def test_finish_recovers_only_confirmed_timeout_checkpoint_when_resume_expires(budget_h, checkpoint_kind):
    h = budget_h
    job_id, claim, state = restore_scenario(h, 'finish_confirmed_timeout_setup', _build_finish_confirmed_timeout_setup)
    engine = h.app.state.engine
    # A full solve writes a confirmed witness. Simulate a later attempt to finish
    # search that runs out of time before it can return a validated candidate.
    assert state['provisional'] is False and state['result']['additions']
    if checkpoint_kind == 'provisional':
        state = {**state, 'provisional': True}
        state.pop('confirmed', None)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    expired = checkpoint_kind != 'unexpired'
    if expired:
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).created_at -= timedelta(days=h.settings.generation_resume_days + 1)
    assert worker.prune_generation_state(engine, settings=h.settings) == 0

    terminal = {'status': 'needs_more_time', 'stop_reason': 'time_limit', 'solver_status': 'UNKNOWN',
                'additions': [], 'removals': []}
    claim['_generation_finish'] = worker.prepare_generation_finish(engine, claim, terminal, None,
                                                                    progress=None, error_detail=None)
    assert claim['_generation_finish'] is not None
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, terminal, None))

    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result['solver_status'] == terminal['solver_status']
        if checkpoint_kind == 'confirmed':
            assert row.result['status'] == 'candidate_feasible'
            assert row.result['validation']['valid'] and row.result['additions'] == state['result']['additions']
            assert not row.result['optimality_proven'] and row.result['score_completed'] is False
        else:
            assert row.result['status'] == 'needs_more_time' and row.result['additions'] == []
        assert bool(row.resume_state) is bool(row.resume_checkpoint) is (not expired)
        assert bool(row.result.get('resume_available')) is (not expired)


def test_crash_after_final_checkpoint_preserves_proposal_across_ttl_and_input_invalidation(h):
    from apps.api.services.generation_resume import clear_generation_resume
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.created_at = m.now() - timedelta(days=8)
        db.get(m.Workspace, row.workspace_id).content_revision += 1
        clear_generation_resume(db, job_id=job_id)
        expire(db, job_id)
    worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal
        assert row.resume_state is None and row.resume_checkpoint is None


def test_lease_recovery_of_final_checkpoint_attaches_allocation_quality(budget_h, monkeypatch):
    from packages.domain.quotas import allocation_quality_limits, allocation_quality_receipt
    from packages.domain.validation import evaluate
    from tests.clock_support import freeze_clock
    from tests.test_allocation_quality import target
    from tests.test_rule_catalogue_api import approve

    h = budget_h
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    policy = approve(h, target(h, 0))
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'])['job']['id']
    engine = h.app.state.engine
    claim = worker.claim_pending(engine)
    assert claim and claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    validation = evaluate(claim['input'])
    expected = allocation_quality_receipt(allocation_quality_limits(claim['input']), validation['quota_report'])
    assert expected and expected[0]['policy_id'] == policy['id']
    proposal = {'status': 'candidate_feasible', 'algorithm_version': COMPILER_VERSION,
                'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': [],
                'validation': validation}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine, write=True) as db:
        expire(db, job_id)
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded'
        assert row.result['allocation_quality'] == expected
    shown = h.get('coordinator', f'/api/jobs/{job_id}')['job']
    assert shown['status'] == 'succeeded' and shown['result']['allocation_quality'] == expected


@pytest.mark.parametrize('restored', [False, True], ids=['rebuild', 'restore-replacement'])
@pytest.mark.parametrize('infeasible', [False, True], ids=['unknown', 'infeasible-fixed-pairs'])
def test_expired_lease_discards_old_result_when_native_completion_is_interrupted(
        budget_h, monkeypatch, restored, infeasible):
    from ortools.sat.python import cp_model

    h = budget_h
    engine = h.app.state.engine
    if infeasible:
        duty_type = h.configure('assignment_types', {'name': 'Two-seat duty', 'starts_on': '2020-01-01',
            'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}})['record']['id']
        workspace = h.shift(h.workspace(), typ=duty_type, people=[])['workspace']
        job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                        revision=workspace['revision'])['job']
    else:
        _, job = start(h)
    job_id = job['id']
    claim = retry_write(engine, worker.claim_job)
    if infeasible:
        worker.prepare_deferred_generation(engine, claim, h.settings)
    snapshot = claim['input']
    if infeasible:
        unrestricted = cp_sat.generate(snapshot, 5, deterministic=True, feasibility_only=True)
        assert unrestricted['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, unrestricted
    pairs = [[snapshot['focus_ids'][0], h.seed['people'][0]]]
    old = {'key': 'old-cover-preparation', 'hint': [1], 'has_solution': True, 'checkpoint_assignments': pairs}
    stale_result = {'status': 'candidate_feasible', 'algorithm_version': COMPILER_VERSION,
                    'input_fingerprint': claim['input_fingerprint'], 'additions': [], 'removals': [],
                    'solver_status': 'OPTIMAL', 'optimality_proven': True, 'score': 100,
                    'validation': {'valid': True, 'findings': [{'code': 'OLD_COVER_FINDING'}]}}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, old))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.result = stale_result
        if restored:
            row.read_metadata = {**row.read_metadata, '_candidate_preparation_key': old['key']}

    if restored:
        def save_replacement(state):
            assert not state['has_solution'] and state['hint'] == []
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
            raise SystemExit('Interrupted after rebuilding')

        with pytest.raises(SystemExit, match='after rebuilding'):
            cp_sat.generate(snapshot, 5, deterministic=True, resume_state=old, checkpoint=save_replacement)

    attempted = []
    native_solve = SolverControl.solve

    def interrupted(control, solver, model, tier):
        assert tier is None
        status = native_solve(control, solver, model, tier) if infeasible else cp_model.UNKNOWN
        attempted.append(status)
        control.search_control = lambda: {'stop': True}
        control.poll()
        return status

    monkeypatch.setattr(SolverControl, 'solve', interrupted)
    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.process_one(engine, settings=h.settings)
    assert attempted == [cp_model.INFEASIBLE if infeasible else cp_model.UNKNOWN]
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.attempts == 2
        assert row.resume_checkpoint['checkpoint_assignments'] == pairs
        assert row.resume_checkpoint['has_solution'] is False and row.resume_checkpoint['hint'] == []
        assert row.result['preparation_reused'] is restored
        assert row.result['additions'] == row.result['removals'] == []
        assert 'validation' not in row.result and not row.result.get('optimality_proven')
        assert 'conflict' not in row.result and 'strict_conflict' not in row.resume_checkpoint
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', path + suffix)['job']
        assert view['status'] == 'succeeded' and view['outcome'] == 'needs_more_time'
        assert view['solver_status'] == view['result']['solver_status'] == 'UNKNOWN'
        assert view.get('score') is None and view['result']['generation_outcome']['candidate'] == 'none'
        assert view['result']['generation_outcome']['optimality_proven'] is False
        assert view['result']['generation_outcome']['strict_status'] is None
        assert view['search_stop']['reason'] == 'operator_stop'


@pytest.mark.parametrize('spent_seconds', [0.003368696000052296, 0.006870719000005465])
def test_generation_search_receipt_preserves_exact_continuation_time(spent_seconds):
    from math import nextafter

    from apps.api.services.generation_resume import generation_search_receipt

    snapshot = {'continuation': {'from_job_id': 'previous-run', 'previous_search_seconds': 12}}
    # The adjacent value rounds up when added to the same previous time.
    for seconds in (spent_seconds, nextafter(spent_seconds, 0)):
        current, receipt = generation_search_receipt(snapshot, None, seconds)
        assert current == receipt['search_seconds'] == seconds
        assert receipt['total_search_seconds'] == 12 + seconds
        assert generation_search_receipt(snapshot, {'continuation': receipt}, 0) == (current, receipt)


@pytest.mark.parametrize('saved_time', [{}, {'search_seconds': 2}], ids=['total-only', 'larger-total'])
def test_generation_search_receipt_recovers_larger_legacy_total(saved_time):
    from apps.api.services.generation_resume import generation_search_receipt

    snapshot = {'continuation': {'from_job_id': 'previous-run', 'previous_search_seconds': 12}}
    saved = {'from_job_id': 'previous-run', 'total_search_seconds': 15, **saved_time}
    assert generation_search_receipt(snapshot, {'continuation': saved}, 0) == (
        3, {'from_job_id': 'previous-run', 'previous_search_seconds': 12,
            'search_seconds': 3, 'total_search_seconds': 15})


@pytest.mark.parametrize('legacy', [False, True], ids=['retained', 'legacy'])
def test_generation_status_preserves_exact_search_time(h, legacy):
    from apps.api.serialization import JOB_RESULT_VISIBILITY

    job_id = generation_job(h)
    spent_seconds = 0.003368696000052296
    continuation = {'from_job_id': 'previous-run', 'previous_search_seconds': 12,
                    'search_seconds': spent_seconds, 'total_search_seconds': 12 + spent_seconds}
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.input_snapshot = {**row.input_snapshot, 'continuation': {
            'from_job_id': continuation['from_job_id'], 'previous_search_seconds': 12}}
        row.result = {'status': 'needs_more_time', 'search_elapsed_seconds': spent_seconds,
                      'continuation': continuation}
        row.status = 'succeeded'
        if legacy:
            row.result = {'status': 'candidate_with_gaps', 'checkpointed': True,
                          'search_stop': {'reason': 'operator_stop', 'search_seconds': spent_seconds}}
            db.flush()
            row.read_metadata = {key: value for key, value in row.read_metadata.items() if key != JOB_RESULT_VISIBILITY}

    view = h.get('coordinator', f'/api/jobs/{job_id}/status')['job']
    assert view['continuation'] == continuation
    assert view['result']['search_elapsed_seconds'] == spent_seconds


@pytest.fixture
def recovered_continuation(budget_h, monkeypatch, diagnostic):
    from tests.test_autoschedule_budget_api import exhausted

    h = budget_h
    _, previous = start(h)
    exhausted(h, previous)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, previous['id'])
        row.search_control = {**row.search_control, 'spent_seconds': 12}
    job = h.command('coordinator', 'job.continue', {
        'reason': 'Continue the previous search', 'minutes': 10,
    }, previous['id'])['job']
    job_id = job['id']
    if diagnostic:
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.input_snapshot = {**row.input_snapshot, 'diagnostic_proposal': True}

    recorded = []
    persist = worker.persist_generation_candidate

    def interrupted(engine, claim, result, **kwargs):
        assert persist(engine, claim, result, **kwargs)
        recorded.append(result)
        raise SystemExit('Interrupted before terminal save')

    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(worker, 'persist_generation_candidate', interrupted)
    with pytest.raises(SystemExit, match='before terminal save'):
        worker.process_one(engine, settings=h.settings)
    [final] = recorded
    current_seconds = final['search_elapsed_seconds']
    continuation = {'from_job_id': previous['id'], 'previous_search_seconds': 12,
                    'search_seconds': current_seconds, 'total_search_seconds': 12 + current_seconds}
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == {**final, 'continuation': continuation}
        assert row.read_metadata['_candidate_preparation_key'] == worker.generation_preparation_key(row.input_snapshot)
    assert final['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    assert final['score_completed'] and final['validation']['valid']
    assert final['generation_outcome']['candidate'] == ('with_gaps' if diagnostic else 'valid')

    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.claim_pending(engine) is None
    return previous['id'], job_id, final


@pytest.mark.parametrize('diagnostic', [False, True], ids=['complete', 'partial'])
def test_worker_recovers_finalized_continuation_receipt_after_checkpoint_commit(
        budget_h, diagnostic, recovered_continuation):
    from apps.api.snapshots import snapshot_hash

    h = budget_h
    engine = h.app.state.engine
    previous_id, job_id, final = recovered_continuation
    continuation = {'from_job_id': previous_id, 'previous_search_seconds': 12,
                    'search_seconds': final['search_elapsed_seconds'],
                    'total_search_seconds': 12 + final['search_elapsed_seconds']}
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.attempts == 1
        # Completed evidence moves out of the receipt into its own rows.
        from apps.api.serialization import CANDIDATE_EVIDENCE_REF
        stored = {**final, 'continuation': continuation}
        if 'candidate_evidence' in stored:
            assert row.result[CANDIDATE_EVIDENCE_REF]['count'] == len(stored.pop('candidate_evidence'))
            stored[CANDIDATE_EVIDENCE_REF] = row.result[CANDIDATE_EVIDENCE_REF]
        assert row.result == stored
        manifest = row.input_snapshot['generation_manifest']
        assert manifest == row.read_metadata['result']['generation_manifest']
        assert manifest['job']['status'] == 'succeeded' and manifest['job']['id'] == job_id
        assert manifest['job']['completed_at'] and manifest['result']['status'] == stored['status']
        assert manifest['result']['hash'] == snapshot_hash(stored)
    path = f'/api/jobs/{job_id}'
    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', path + suffix)['job']
        assert view['outcome'] == ('partial' if diagnostic else 'complete')
        assert view['solver_status'] == final['solver_status']
        assert view.get('score') == final['score']
        assert view['search_stop'] == final['search_stop']
        assert view['continuation'] == continuation
        assert view['result']['generation_outcome'] == final['generation_outcome']
        if suffix != '/status':
            assert view['result']['validation']['findings'] == final['validation']['findings']
            assert view['result']['optimality_proven'] == final['optimality_proven']


@pytest.mark.wall_benchmark
@pytest.mark.parametrize('diagnostic', [False, True], ids=['complete', 'partial'])
def test_finalized_continuation_checkpoint_records_search_time(recovered_continuation):
    _, _, final = recovered_continuation
    assert final['search_elapsed_seconds'] > 0


@pytest.mark.parametrize('mismatch', [None, 'proof', 'assignments', 'model', 'expired'])
def test_worker_recovers_automatic_diagnostic_incumbent_with_its_strict_proof(budget_h, monkeypatch, mismatch):
    h = budget_h
    job_id, claim = restore_scenario(h, 'diagnostic_shortfall_setup', _build_diagnostic_shortfall_setup)
    engine = h.app.state.engine
    monkeypatch.setattr(cp_sat, 'CHECKPOINT_INTERVAL_SECONDS', 0)

    def save(state):
        result = state.get('result') or {}
        if (state.get('diagnostic_proposal') and state.get('provisional') is False
                and result.get('checkpointed') and result['additions']):
            assert state['strict_conflict']['strict_status'] == 'INFEASIBLE'
            assert 'validation' not in result
            assert result['checkpoint_assignments'] == state['checkpoint_assignments']
            if mismatch == 'proof':
                state = {**state, 'strict_conflict': {**state['strict_conflict'], 'input_fingerprint': 'different-input'}}
            assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
            raise SystemExit('Interrupted after the first diagnostic incumbent')
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    with pytest.raises(SystemExit, match='first diagnostic incumbent'):
        cp_sat.generate(claim['input'], 5, deterministic=True, checkpoint=save)
    reject_candidate = mismatch in {'assignments', 'model', 'expired'}
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        if mismatch == 'assignments':
            row.resume_checkpoint = {**row.resume_checkpoint, 'checkpoint_assignments': []}
        if mismatch == 'model':
            row.resume_state = compress_state({**decompress_state(row.resume_state), 'key': 'different-model'})
        if mismatch == 'expired':
            row.created_at -= timedelta(days=h.settings.generation_resume_days + 1)
        expire(db, job_id)

    def stop_retried_search(snapshot, **kwargs):
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.attempts == 2 and row.result is None
        assert kwargs['search_control']()['stop'] is True
        return {'status': 'needs_more_time', 'stop_reason': 'operator_stop', 'solver_status': 'UNKNOWN',
                'algorithm_version': snapshot['compiler_version'], 'input_fingerprint': snapshot['fingerprint'],
                'additions': [], 'removals': []}

    h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep only the confirmed schedule'}, job_id)
    monkeypatch.setattr(cp_sat, 'generate', stop_retried_search)
    assert h.process_jobs(solver_workers=1)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if reject_candidate:
            assert row.result['status'] == 'needs_more_time'
            assert not row.result['additions']
        else:
            assert row.result['status'] == 'candidate_with_gaps'
            assert row.result['additions'] and not row.result['validation']['valid']
            assert row.result.get('conflict') == (row.resume_checkpoint['strict_conflict'] if not mismatch else None)

    for suffix in ('', '?full=true', '/status'):
        view = h.get('coordinator', f'/api/jobs/{job_id}{suffix}')['job']
        assert view['status'] == 'succeeded'
        assert view['outcome'] == ('needs_more_time' if reject_candidate else 'partial')
        outcome = view['result']['generation_outcome']
        if not reject_candidate:
            assert outcome['strict_status'] == ('INFEASIBLE' if not mismatch else None)
        assert outcome['candidate'] == ('none' if reject_candidate else 'with_gaps')
        assert not outcome['optimality_proven']
        assert 'candidate_digest' not in view['result'] and 'checkpoint_assignments' not in view['result']


@pytest.mark.parametrize('has_solution', [False, True])
def test_worker_restart_preserves_spent_search_budget_and_validates_saved_hint(h, monkeypatch, has_solution):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'improving', 'search_elapsed_seconds': 290}))
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, {
        'key': 'prepared', 'model': 'data', 'hint': [1] if has_solution else [], 'has_solution': has_solution,
        'search_elapsed_seconds': 300}))
    assert retry_write(engine, lambda db: worker.heartbeat_job(db, claim, {'stage': 'improving', 'search_elapsed_seconds': 295}))
    retry_write(engine, lambda db: expire(db, job_id))
    called = []

    def resumed(snapshot, *, resume_state, search_control, **kwargs):
        called.append(True)
        assert has_solution and decompress_state(resume_state)['hint'] == [1]
        assert search_control()['spent_seconds'] == 300
        return {'status': 'candidate_feasible', 'input_fingerprint': snapshot['fingerprint'], 'additions': [], 'removals': []}

    monkeypatch.setattr(cp_sat, 'generate', resumed)
    worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.search_control['spent_seconds'] == 300
        if has_solution:
            assert row.result['status'] == 'candidate_feasible'
        else:
            assert row.status == 'failed' and row.error_code == 'WORKER_LEASE_EXPIRED' and row.result is None
        assert row.attempts == (2 if has_solution else 1)
    assert bool(called) == has_solution


@pytest.mark.parametrize('failure', ['permission', 'exception'])
def test_finish_failure_preserves_already_validated_proposal_evidence(h, failure):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    if failure == 'permission':
        with transaction(engine, write=True) as db:
            db.get(m.Identity, claim['requested_by']).disabled = True
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, None, 'RuntimeError' if failure == 'exception' else None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.result == (None if failure == 'permission' else proposal)
        assert row.error_code == ('ACCESS_REVOKED' if failure == 'permission' else 'RuntimeError')
        assert row.resume_state is None and row.resume_checkpoint is None


@pytest.mark.parametrize(('error', 'stop_reason', 'kept'), [
    ('RuntimeError', None, False),
    (None, 'operator_stop', True),
])
def test_checkpointed_finish_retains_only_non_error_stops(budget_h, error, stop_reason, kept):
    h = budget_h
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    worker.prepare_deferred_generation(engine, claim, h.settings)
    proposal = {'status': 'candidate_feasible', 'checkpointed': True,
                'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': [],
                **({'stop_reason': stop_reason} if stop_reason else {})}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1],
         'has_solution': True, 'checkpoint_assignments': [], 'result': proposal}))
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, error))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert (row.resume_state is not None and row.resume_checkpoint is not None) is kept
        assert ('resume_available' in (row.result or {})) is kept
        if kept:
            retained = {key: value for key, value in row.result.items() if key != 'resume_available'}
            assert row.input_snapshot['generation_manifest']['result']['hash'] == digest(retained)


@pytest.mark.parametrize('invalidate', ['inputs', 'permission'])
def test_finish_keeps_incoming_validated_proposal_without_a_prior_final_checkpoint(h, invalidate):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        if invalidate == 'inputs':
            db.get(m.Workspace, claim['input']['workspace']['id']).content_revision += 1
        else:
            db.get(m.Identity, claim['requested_by']).disabled = True
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result == (proposal if invalidate == 'inputs' else None)
        assert row.status == ('succeeded' if invalidate == 'inputs' else 'failed')
        assert row.error_code == (None if invalidate == 'inputs' else 'ACCESS_REVOKED')
        assert row.resume_state is None and row.resume_checkpoint is None


def test_final_checkpoint_keeps_validated_proposal_after_input_invalidation(h):
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Workspace, claim['input']['workspace']['id']).content_revision += 1
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.result == proposal
        assert row.resume_state is not None and row.resume_checkpoint is not None
    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'succeeded' and row.result == proposal


def test_revoked_final_checkpoint_preserves_proposal_if_worker_dies_before_finishing(h):
    # Keep the historical node name for the revoked-access case, which now drops the proposal.
    job_id = generation_job(h)
    engine = h.app.state.engine
    claim = worker.claim_pending(engine)
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    with transaction(engine, write=True) as db:
        db.get(m.Identity, claim['requested_by']).disabled = True
    assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim,
        {'key': worker.generation_preparation_key(claim['input']), 'model': 'data', 'hint': [1], 'result': proposal}))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result is None and row.status == 'running'
        assert row.resume_state is None and row.resume_checkpoint is None
    retry_write(engine, lambda db: expire(db, job_id))
    assert worker.claim_pending(engine) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'failed' and row.error_code == 'ACCESS_REVOKED'
        assert row.result is None

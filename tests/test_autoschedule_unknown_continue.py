"""SR-25: a timed-out attempt can keep its private model and continue with more time."""
import json
import time
from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import func, inspect, select, update

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.api.services.generation_resume import prune_generation_resume
from apps.worker import main as worker
from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.solver_resume import prepared_state, resume_key
from packages.domain.time import aware
from tests.test_autoschedule_budget_api import budget_h, exhausted, start
from tests.test_autoschedule_budget_worker import (_budget_sqlite_pool, _ensure_cp_sat, _reset_housekeeping_throttles,
                                                   _worker_pg_pool, native_checkpoint)
from tests.unit_seed import restore_scenario
from tests.test_generation_stop_grace import stop_clock  # noqa: F401


@pytest.fixture
def h(_budget_sqlite_pool, request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        yield request.getfixturevalue('pg')
        return
    harness = _budget_sqlite_pool.prepare_test()
    _reset_housekeeping_throttles(harness._app.state.engine)
    yield harness


@pytest.fixture
def pg(_worker_pg_pool):
    with _worker_pg_pool.test_harness() as harness:
        yield _ensure_cp_sat(harness)


@pytest.fixture
def budget_h(h):
    return h


def test_unknown_time_limit_keeps_preparation_through_finish_prune_continue_and_worker(budget_h, monkeypatch):
    h = budget_h
    _, job = start(h, {'search_minutes': 5})
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    options = GenerationOptions.model_validate(claim['input']['generation_options'])
    prepared = cp_sat._prepare(claim['input'], 3, 1, SolverControl(), options, False, False)
    assert 'model' in prepared, prepared
    state = prepared_state(resume_key(claim['input'], options, False, False), prepared)
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    result = {'status': 'unknown_time_limit', 'algorithm_version': claim['input']['compiler_version'],
              'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
    assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
    detail = h.get('coordinator', '/api/jobs/' + job['id'])['job']
    history = h.get('coordinator', '/api/jobs?workspace_id=' + claim['input']['workspace']['id'])['jobs']
    assert detail['status'] == 'succeeded' and detail['outcome'] == 'needs_more_time'
    assert next(row for row in history if row['id'] == job['id'])['outcome'] == 'needs_more_time'
    retry_write(engine, lambda db: prune_generation_resume(db, days=h.settings.generation_resume_days))
    with transaction(engine) as db:
        previous = db.get(m.Job, job['id'])
        snapshot, saved = deepcopy(previous.input_snapshot), deepcopy(previous.resume_state)
        checkpoint = deepcopy(previous.resume_checkpoint)
        assert saved is not None and checkpoint is not None
    # The same preparation belongs to a different model under the previous compiler.
    from packages.domain import solver_resume
    from tests.test_staffing_limit_currency import PRE_STAFFING_LIMIT
    for previous_version in ('cp-sat-60', 'cp-sat-61', *PRE_STAFFING_LIMIT, 'cp-sat-64', 'cp-sat-65', 'cp-sat-69', 'cp-sat-73', 'cp-sat-74'):
        old_snapshot = {**snapshot, 'compiler_version': previous_version}
        with monkeypatch.context() as old:
            old.setattr(solver_resume, 'COMPILER_VERSION', previous_version)
            old_key = worker.generation_preparation_key(old_snapshot)
        assert old_key != worker.generation_preparation_key(old_snapshot)
        assert saved['key'] == checkpoint['key'] == worker.generation_preparation_key(snapshot)
        with transaction(engine, write=True) as db:
            previous = db.get(m.Job, job['id'])
            previous.input_snapshot = old_snapshot
            previous.result = {**result, 'algorithm_version': previous_version}
            previous.resume_state = {**saved, 'key': old_key}
            previous.resume_checkpoint = {**checkpoint, 'key': old_key}
        refused = h.command('coordinator', 'job.continue', {'reason': 'Review pre-handover checkpoint'},
                            job['id'], status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        with transaction(engine, write=True) as db:
            previous = db.get(m.Job, job['id'])
            previous.input_snapshot, previous.result = snapshot, result
            previous.resume_state, previous.resume_checkpoint = saved, checkpoint
    continued = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Double the limit after an inconclusive run'}, job['id'])['job']
    assert continued['id'] != job['id'] and continued['status'] == 'queued'
    assert continued['effective_options']['search_minutes'] == 10
    assert continued['search_control'] == {'minutes': 10, 'stop': False}
    assert not {'resume_state', 'resume_checkpoint'}.intersection(continued)
    with transaction(engine) as db:
        previous, current = db.get(m.Job, job['id']), db.get(m.Job, continued['id'])
        assert previous.input_snapshot == snapshot and previous.result == result
        assert previous.resume_state is None and previous.resume_checkpoint is None
        assert current.resume_state == saved and current.resume_checkpoint == checkpoint
        assert current.input_fingerprint == previous.input_fingerprint
        assert current.search_control['spent_seconds'] == 0
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'job.continue',
            m.AuditEvent.target_id == job['id'], m.AuditEvent.reason == 'Double the limit after an inconclusive run'))
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt its saved model'))
    assert worker.process_one(engine)
    with transaction(engine) as db:
        current = db.get(m.Job, continued['id'])
        assert current.status == 'succeeded' and current.result['status'] == 'candidate_feasible'
        assert current.result['preparation_reused'] and current.result['validation']['valid']



EARLIER_ENGINES = [('score', 'score-v13'), ('score', 'score-v14'), ('fairness', 'fairness-v12'),
                   ('fairness', 'fairness-v13'), ('fairness', 'fairness-v14'), ('validator', 'manual-core-72'),
                   ('validator', 'manual-core-73'), ('validator', 'manual-core-74')]


def engine_identity(patch, component, version):
    """Run this build under another score, fairness or validator identity, or under another compiler."""
    from apps.api import snapshots
    from apps.api.services import rota_summary
    from packages.domain import fairness, score, solver_resume, solver_rules, validation
    for module, name in {'score': [(score, 'VERSION'), (rota_summary, 'SCORE_VERSION')],
                         'fairness': [(fairness, 'VERSION')],
                         'validator': [(validation, 'ENGINE_VERSION'), (snapshots, 'ENGINE_VERSION')],
                         'compiler': [(module, 'COMPILER_VERSION') for module in (solver_rules, solver_resume, cp_sat)],
                         }[component]:
        patch.setattr(module, name, version)


def frozen_checkpoint(h, component=None, version=None, workspace=None):
    """A real unknown_time_limit checkpoint produced end to end under the named engine identity."""
    from packages.domain.input_manifest import digest, toolchain
    from packages.domain.solver_rules import COMPILER_VERSION
    engine = h.app.state.engine
    with pytest.MonkeyPatch.context() as history:
        if component:
            engine_identity(history, component, version)
        workspace, job = start(h, {'search_minutes': 5}, workspace)
        claim = retry_write(engine, worker.claim_job)
        options = GenerationOptions.model_validate(claim['input']['generation_options'])
        prepared = cp_sat._prepare(claim['input'], 3, 1, SolverControl(), options, False, False)
        state = prepared_state(resume_key(claim['input'], options, False, False), prepared)
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
        result = {'status': 'unknown_time_limit', 'algorithm_version': claim['input']['compiler_version'],
                  'input_fingerprint': claim['input']['fingerprint'], 'additions': [], 'removals': []}
        assert retry_write(engine, lambda db: worker.finish_job(db, claim, result, None))
        with transaction(engine) as db:
            row = db.get(m.Job, job['id'])
            frozen = row_state(row)
            snapshot = frozen['input_snapshot']
            tools = toolchain(snapshot.get('quota_policy_limit'))
            # One consistent historical input: manifest, token, fingerprint, launch manifest and checkpoint key.
            manifest = snapshot['input_manifest']
            assert manifest['components']['toolchain'] == digest(tools)
            assert manifest['token'] == digest({'format': manifest['format'], **manifest['components']})
            assert snapshot['generation_manifest']['generation']['build_digest'] == manifest['token']
            assert snapshot['generation_manifest']['generation']['toolchain'] == manifest['components']['toolchain']
            assert snapshot['fingerprint'] == row.input_fingerprint == claim['input']['fingerprint']
            assert frozen['resume_state']['key'] == frozen['resume_checkpoint']['key'] \
                == worker.generation_preparation_key(snapshot)
            assert not worker.stale_generation_compiler(snapshot)
    compiler = version if component == 'compiler' else COMPILER_VERSION
    assert tools['compiler'] == compiler and snapshot['compiler_version'] == compiler
    assert component is None or tools[component] == version
    return workspace, job, frozen


def row_state(row):
    return deepcopy({key: getattr(row, key) for key in ('status', 'revision', 'input_snapshot', 'input_fingerprint',
                     'result', 'resume_state', 'resume_checkpoint', 'read_metadata', 'error_code')})


def rota_state(engine, workspace_id):
    """Persistent rota content: comparable under any engine identity, unlike a detail read's live fingerprint."""
    with transaction(engine) as db:
        workspace = db.get(m.Workspace, workspace_id)
        shifts = sorted((row.id, row.revision) for row in db.scalars(
            select(m.Shift).where(m.Shift.workspace_id == workspace_id)))
        assignments = sorted((row.shift_id, row.person_id, aware(row.start).isoformat(), aware(row.end).isoformat())
            for row in db.scalars(select(m.Assignment).join(m.Shift, m.Shift.id == m.Assignment.shift_id)
                                  .where(m.Shift.workspace_id == workspace_id)))
        audits = db.scalar(select(func.count()).select_from(m.AuditEvent).where(
            m.AuditEvent.department_id == workspace.department_id))
        return workspace.revision, workspace.content_revision, shifts, assignments, audits


def counts(db):
    return (db.scalar(select(func.count()).select_from(m.Job)),
            db.scalar(select(func.count()).select_from(m.AuditEvent).where(m.AuditEvent.action == 'job.continue')),
            db.scalar(select(func.count()).select_from(m.AuditEvent)))


def apply(h, workspace, job, status=200):
    with transaction(h.app.state.engine) as db:
        revision = db.get(m.Workspace, workspace['id']).revision
    return h.command('coordinator', 'generation.apply', {'workspace_id': workspace['id'], 'job_id': job['id'],
                     'reason': 'Apply the reviewed proposal'}, revision=revision, status=status)


def pooled_start(h, options=None):
    """Restore a prepared generation request from the module pool for each parametrized case."""
    key = ('generation-start', json.dumps(options or {}, sort_keys=True))
    return restore_scenario(h, key, lambda target: start(_ensure_cp_sat(target), options))


@pytest.mark.parametrize('component,version', [*EARLIER_ENGINES, (None, None)])
def test_continue_refuses_a_checkpoint_built_by_an_earlier_engine_before_queueing(budget_h, monkeypatch,
                                                                                    component, version):
    """Red first: an earlier score, fairness or validator engine with the current compiler cannot be continued.

    The (None, None) row is the current positive control: it continues, reuses its model and applies."""
    h = budget_h
    engine = h.app.state.engine
    workspace, job, frozen = frozen_checkpoint(h, component, version)
    detail = h.detail(workspace)
    with transaction(engine) as db:
        before = counts(db)
    request = {'minutes': 10, 'reason': 'Continue a checkpoint frozen by its own engine'}
    if component:
        refused = h.command('coordinator', 'job.continue', request, job['id'], status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        with transaction(engine) as db:
            assert row_state(db.get(m.Job, job['id'])) == frozen  # Nothing re-stamped, released or pruned.
            assert counts(db) == before
        assert h.detail(workspace) == detail
        return
    continued = h.command('coordinator', 'job.continue', request, job['id'])['job']
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('Continuation rebuilt its saved model'))
    assert worker.process_one(engine)
    with transaction(engine) as db:
        current = db.get(m.Job, continued['id'])
        assert current.status == 'succeeded' and current.result['preparation_reused']
        assert current.input_snapshot['input_manifest'] == frozen['input_snapshot']['input_manifest']
    applied = apply(h, workspace, continued)
    assert applied['job']['status'] == 'applied'


@pytest.mark.parametrize('component', ['score', 'fairness', 'validator'])
def test_engine_change_after_continue_is_queued_ends_the_run_without_search(checkpoint_case, monkeypatch, component):
    h, workspace, job, frozen = checkpoint_case
    engine = h.app.state.engine
    continued = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Continue before the release'}, job['id'])['job']
    rota, fingerprint = rota_state(engine, workspace['id']), h.detail(workspace)['current_fingerprint']
    change_engine(monkeypatch, component)
    monkeypatch.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('A stale continuation prepared a model'))
    assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, continued['id'])
        assert (row.status, row.error_code) == ('failed', 'STALE_SCHEDULER')
        assert not (row.result or {}).get('additions')
        assert row.input_snapshot['input_manifest'] == frozen['input_snapshot']['input_manifest']
    assert rota_state(engine, workspace['id']) == rota  # No draft content, revision or audit change.
    # The live fingerprint binds the engine, so it moves by design even though no draft row changed.
    assert h.detail(workspace)['current_fingerprint'] != fingerprint


@pytest.mark.parametrize('component,version', [*EARLIER_ENGINES, (None, None)])
def test_apply_refuses_a_proposal_built_by_an_earlier_engine(budget_h, component, version):
    """The full generation.apply command on a real proposal; (None, None) is the current control."""
    h = budget_h
    engine = h.app.state.engine
    with pytest.MonkeyPatch.context() as history:
        if component:
            engine_identity(history, component, version)
        workspace, job = start(h)
        assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result['status'] == 'candidate_feasible'
        frozen = row_state(row)
    detail = h.detail(workspace)
    if component is None:
        assert apply(h, workspace, job)['job']['status'] == 'applied'
        return
    assert apply(h, workspace, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
    assert h.detail(workspace) == detail
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == frozen


@pytest.mark.parametrize('component,version', EARLIER_ENGINES)
def test_continue_refuses_an_inconsistent_toolchain_digest(checkpoint_case, component, version):
    """A current run whose manifest toolchain alone was rewritten is inconsistent input: refused, unchanged."""
    from packages.domain.input_manifest import digest, toolchain
    h, workspace, job, _ = checkpoint_case
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        snapshot = deepcopy(row.input_snapshot)
        tools = toolchain(snapshot.get('quota_policy_limit'))
        snapshot['input_manifest']['components']['toolchain'] = digest({**tools, component: version})
        row.input_snapshot = snapshot
    with transaction(engine) as db:
        frozen, before = row_state(db.get(m.Job, job['id'])), counts(db)
    refused = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Continue an inconsistent checkpoint'}, job['id'], status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == frozen and counts(db) == before


MALFORMED_TOOLCHAINS = {
    'snapshot_list': ['input_manifest'],
    'manifest_string': {'input_manifest': 'not a manifest'},
    'manifest_list': {'input_manifest': ['components']},
    'components_list': {'input_manifest': {'components': ['toolchain']}},
    'components_string': {'input_manifest': {'components': 'toolchain'}},
    'digest_number': {'input_manifest': {'components': {'toolchain': 5}}},
    'digest_list': {'input_manifest': {'components': {'toolchain': ['digest']}}},
    'digest_empty': {'input_manifest': {'components': {'toolchain': ''}}},
}
# Present but null or partial: every manifest writer records components.toolchain, so none of these is legacy.
INCOMPLETE_TOOLCHAINS = {
    'manifest_null': {'input_manifest': None},
    'manifest_empty': {'input_manifest': {}},
    'components_null': {'input_manifest': {'components': None}},
    'components_empty': {'input_manifest': {'components': {}}},
    'digest_null': {'input_manifest': {'components': {'toolchain': None}}},
}
REMOVED = 'manifest_removed'  # The whole manifest gone from a prepared run whose launch provenance recorded one.


def damage(snapshot, shape):
    """Apply one named damage to a real prepared snapshot, touching only the frozen manifest."""
    if shape in ('launch_toolchain', 'launch_build_digest'):
        changed = deepcopy(snapshot)
        changed['generation_manifest']['generation'][shape.removeprefix('launch_')] = '0' * 64
        return changed
    if shape == REMOVED:
        assert snapshot['generation_manifest']['generation']['toolchain']
        return {key: value for key, value in snapshot.items() if key != 'input_manifest'}
    value = {**MALFORMED_TOOLCHAINS, **INCOMPLETE_TOOLCHAINS}[shape]
    if shape.startswith(('components', 'digest')):
        # Keep the real manifest's format, token and other components; only the damaged level changes.
        manifest = deepcopy(snapshot['input_manifest'])
        inner = value['input_manifest']['components']
        if isinstance(inner, dict):
            manifest['components'] = {**manifest['components'], **inner} if inner else {}
        else:
            manifest['components'] = inner
        return {**snapshot, 'input_manifest': manifest}
    return {**snapshot, **deepcopy(value)}


PERSISTED_DAMAGE = [*(name for name in MALFORMED_TOOLCHAINS if name != 'snapshot_list'), *INCOMPLETE_TOOLCHAINS, REMOVED]


def test_frozen_toolchain_reader_fails_closed_only_on_present_malformed_shapes(monkeypatch):
    """Only real absence stays legacy; a present null, partial or other shape is stale, never an error."""
    from apps.api.serialization import job_read_metadata
    from apps.api.services.jobs import application_recheckable, frozen_toolchain_stale
    from packages.domain.input_manifest import digest, toolchain
    from packages.domain.quotas import MAX_POLICIES
    from packages.domain.solver_rules import COMPILER_VERSION
    monkeypatch.delenv('ROTA_MAX_QUOTA_POLICIES', raising=False)
    current, captured = digest(toolchain(MAX_POLICIES)), MAX_POLICIES - 1
    frozen = lambda value, **extra: {'input_manifest': {'components': {'toolchain': value}}, **extra}
    queued = {'generation': {'toolchain': None, 'build_digest': None}}  # A deferred request's queue-time provenance.
    prepared = {'generation': {'toolchain': current, 'build_digest': 'synthetic-build'}}
    for absent in ({}, {'_deferred_generation': True}, {'_deferred_generation': True, 'generation_manifest': queued},
                   {'generation_manifest': queued}):
        assert frozen_toolchain_stale(absent) is False, absent
    for name, malformed in {**MALFORMED_TOOLCHAINS, **INCOMPLETE_TOOLCHAINS}.items():
        assert frozen_toolchain_stale(malformed) is True, name
    # A missing manifest is legacy only when nothing retained proves the run was prepared with one.
    for provenance in (prepared, {'generation': {'toolchain': None, 'build_digest': 'synthetic-build'}},
                       {'generation': None}, {'generation': ['toolchain']}, ['generation'], 'not provenance'):
        assert frozen_toolchain_stale({'generation_manifest': provenance}) is True, provenance
    from packages.domain.input_manifest import bind_generation_admission
    manifest = {'format': 1, 'components': {'toolchain': current}, 'token': 'a' * 64}
    group = {'input_manifest': manifest, 'planning_population': {'duty': ['person']}}
    bound = bind_generation_admission(manifest, group)['token']
    launch = {'generation': {'toolchain': current, 'build_digest': bound}}
    assert bound != manifest['token'] and not frozen_toolchain_stale({**group, 'generation_manifest': launch})
    assert frozen_toolchain_stale({**group, 'planning_population': {}, 'generation_manifest': launch})
    assert frozen_toolchain_stale(frozen(current)) is False  # Legacy run: no captured limit, current limit.
    assert frozen_toolchain_stale(frozen(digest(toolchain(captured)), quota_policy_limit=captured)) is False
    assert frozen_toolchain_stale(frozen(digest(toolchain(captured)))) is True
    assert frozen_toolchain_stale(frozen(current, quota_policy_limit=captured)) is True
    # History's bounded projection proves currency only from a captured limit, as before.
    assert frozen_toolchain_stale(frozen(current), captured_limit_only=True) is True
    run = {'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
    assert application_recheckable({**run, **frozen(current, quota_policy_limit=MAX_POLICIES)}, {}) is True
    assert application_recheckable(run, {}) is True
    for name, malformed in {**MALFORMED_TOOLCHAINS, **INCOMPLETE_TOOLCHAINS}.items():
        snapshot = {**run, **malformed} if isinstance(malformed, dict) else malformed
        if isinstance(malformed, dict):
            assert application_recheckable(snapshot, {}) is False, name
        # History reads the stored projection: damage there keeps an invalid marker, never a legacy absence.
        projection = job_read_metadata(snapshot, None)['input_snapshot']
        assert 'input_manifest' in projection and application_recheckable(projection, {}) is False, name
    removed = job_read_metadata({**run, 'quota_policy_limit': MAX_POLICIES, 'generation_manifest': prepared},
                                None)['input_snapshot']
    assert 'input_manifest' not in removed and application_recheckable(removed, {}) is False


@pytest.fixture
def continuation_h(_budget_sqlite_pool):
    # Each case restores a private copy of the real model, jobs and authenticated sessions.
    h = _budget_sqlite_pool.prepare_test()
    _reset_housekeeping_throttles(h._app.state.engine)
    return h


@pytest.fixture
def checkpoint_case(continuation_h):
    setup = restore_scenario(continuation_h, 'frozen', lambda h: frozen_checkpoint(_ensure_cp_sat(h)))
    return continuation_h, *setup


@pytest.mark.parametrize('damage', ['focus_ids', 'generation_session_ids', 'request_sessions',
                                    'sibling_focus', 'sibling_sessions', 'sibling_population', 'superseded'])
def test_continue_checks_control_before_damaged_or_superseding_selections(checkpoint_case, damage):
    from tests.governance_support import identity
    from tests.test_planning_groups_drafts import group, settings

    h, workspace, job, frozen = checkpoint_case
    engine = h.app.state.engine
    identity(h, 'other-coordinator', ['coordinator'])
    settings(h)
    group(h, owner='other-coordinator')
    h.client('other-coordinator')
    h.command('admin', 'workspace.designate', {'reason': 'Share the integrated draft'},
              workspace['id'], h.detail(workspace)['workspace']['revision'])
    with transaction(engine, write=True) as db:
        previous = db.get(m.Job, job['id'])
        assert previous.status == 'succeeded' and previous.resume_state and previous.resume_checkpoint
        if damage in ('focus_ids', 'generation_session_ids', 'request_sessions'):
            snapshot = frozen['input_snapshot']
            change = ({'_generation_request': {**snapshot['_generation_request'], 'session_ids': [{}]}}
                      if damage == 'request_sessions' else {damage: [{}]})
            db.execute(update(m.Job.__table__).where(m.Job.id == previous.id).values(input_snapshot={**snapshot, **change}))
            expected = 'STALE_SCHEDULER'
        else:
            selection = {'focus_ids': previous.input_snapshot['focus_ids']}
            if damage != 'superseded':
                key = {'sibling_focus': 'focus_ids', 'sibling_sessions': 'generation_session_ids',
                       'sibling_population': 'generation_scope'}[damage]
                selection[key] = [{}]
            db.add(m.Job(department_id=previous.department_id, workspace_id=previous.workspace_id,
                         requested_by=previous.requested_by, kind='generation', status='succeeded',
                         input_fingerprint='later', input_snapshot=selection, supersedes=[],
                         created_at=previous.created_at + timedelta(seconds=1)))
            expected = 'RUN_SUPERSEDED'

    def stored():
        with transaction(engine) as db:
            return counts(db), {row.id: (row_state(row), row.search_control, row.attempts, row.supersedes)
                                for row in db.scalars(select(m.Job).where(m.Job.workspace_id == workspace['id']))}

    before = stored()
    for role, status, code in [('other-coordinator', 403, 'GROUP_JOB_AUTHORITY'), ('coordinator', 409, expected)]:
        reply = h.command(role, 'job.continue', {'reason': 'Continue the saved search'}, job['id'], status=status)
        assert reply['error']['code'] == code and 'job' not in reply
        if status == 403:
            # Forbidden commands record one command.refused audit event without altering jobs or job.continue audits.
            before = ((before[0][0], before[0][1], before[0][2] + 1), before[1])
        assert stored() == before


def running_continuation(h):
    """A current checkpoint continued and claimed, so its worker holds a live lease on the frozen manifest."""
    engine = _ensure_cp_sat(h).app.state.engine
    workspace, job, frozen = frozen_checkpoint(h)
    continued = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Continue before the release'}, job['id'])['job']
    claim = worker.claim_pending(engine)
    assert claim['id'] == continued['id']
    return workspace, continued, claim, frozen


def queued_request(h, role='coordinator'):
    """Another rota's request, queued only: the continuation holds the one long-solve slot, so nothing claims it yet."""
    workspace = h.shift(h.workspace('Independent second rota', start='2026-11-01', end='2026-11-08'),
                        start='2026-11-02T08:00:00+02:00', end='2026-11-02T12:00:00+02:00', people=[])['workspace']
    return h.command(role, 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                     revision=workspace['revision'])['job']


def continuation_pair(h, *, running):
    if running:
        workspace, continued, _, _ = running_continuation(h)
    else:
        workspace, job, _ = frozen_checkpoint(_ensure_cp_sat(h))
        continued = h.command('coordinator', 'job.continue',
            {'minutes': 10, 'reason': 'Continue before the damage'}, job['id'])['job']
    other = queued_request(h)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, continued['id'])
        row.read_metadata = {**row.read_metadata, 'attempt_history': [{'attempt': 0, 'status': 'queued'}],
                             'retained_note': 'unchanged'}
    return workspace, continued, other


@pytest.fixture
def expiry_pair(continuation_h):
    pair = restore_scenario(continuation_h, 'running_pair', lambda h: continuation_pair(h, running=True))
    return continuation_h.app.state.engine, *pair


def expire_lease(engine, job_id):
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running'
        row.started_at = row.heartbeat_at = m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS + 1)


UNCHANGED = object()


def store(engine, job_id, storage, snapshot, result=UNCHANGED):
    """Write damaged input as a normal ORM update, or as damage already in storage (no projection refresh).

    result, when given, is written in the same statement: a terminal receipt the live attempt had already staged."""
    staged = {} if result is UNCHANGED else {'result': result}
    with transaction(engine, write=True) as db:
        if storage == 'orm':
            row = db.get(m.Job, job_id)
            row.input_snapshot = snapshot
            for key, value in staged.items():
                setattr(row, key, value)
            return
        values = {'input_snapshot': snapshot, **staged,
                  **({'read_metadata': None} if storage == 'persisted_no_metadata' else {})}
        db.execute(update(m.Job.__table__).where(m.Job.__table__.c.id == job_id).values(**values))


def stored(engine, job_id):
    """The raw stored row, read without the ORM so no projection listener can refresh it first."""
    table = m.Job.__table__
    with transaction(engine) as db:
        return dict(db.execute(select(table.c.status, table.c.started_at, table.c.heartbeat_at, table.c.input_snapshot,
                                      table.c.read_metadata, table.c.result, table.c.resume_state.is_not(None).label('state'),
                                      table.c.resume_checkpoint.is_not(None).label('checkpoint'))
                               .where(table.c.id == job_id)).one()._mapping)


def staged_terminal(snapshot):
    """A terminal receipt as the worker stages it on its live attempt before the writer pass (an operator stop)."""
    return {'status': 'unknown_time_limit', 'stop_reason': 'operator_stop', 'algorithm_version': snapshot['compiler_version'],
            'input_fingerprint': snapshot['fingerprint'], 'additions': [], 'removals': []}


def expire_then_damage(engine, job_id, storage, snapshot, *, staged):
    """Expire the lease first, then write the damage, so an ORM projection refresh cannot restore the metadata;
    the stored preconditions are read back before any claim."""
    with transaction(engine) as db:
        original = deepcopy(db.get(m.Job, job_id).input_snapshot)
    expire_lease(engine, job_id)
    result = staged_terminal(original) if staged else UNCHANGED
    store(engine, job_id, storage, snapshot, result)
    row = stored(engine, job_id)
    threshold = m.now() - timedelta(seconds=worker.JOB_LEASE_SECONDS)
    assert row['status'] == 'running' and aware(row['started_at']) < threshold and aware(row['heartbeat_at']) < threshold
    assert row['input_snapshot'] == snapshot and row['state'] and row['checkpoint']
    assert (row['read_metadata'] is None) is (storage == 'persisted_no_metadata')
    if staged:
        assert row['result'] == result and worker.staged_generation_result(row['result'])
    return row


def assert_failed_alone(engine, damaged_id, other_id, claimed, damaged):
    """The damaged run settled as a failed attempt without its checkpoint; the same claim leased the other run."""
    with transaction(engine) as db:
        row = db.get(m.Job, damaged_id)
        assert (row.status, row.error_code) == ('failed', 'STALE_SCHEDULER') and row.result is None
        assert row.resume_state is None and row.resume_checkpoint is None
        assert row.attempts == 1 and row.read_metadata['attempt_history'][-1]['error_code'] == 'STALE_SCHEDULER'
        assert claimed is not None and claimed['id'] == other_id and db.get(m.Job, other_id).status == 'running'
        return row


def change_engine(patch, component):
    from packages.domain import fairness, score, validation
    current = {'score': score.VERSION, 'fairness': fairness.VERSION, 'validator': validation.ENGINE_VERSION}
    engine_identity(patch, component, current[component] + '-next')


def stop_request(h, claim):
    h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep the best schedule'}, claim['id'])
    with transaction(h.app.state.engine) as db:
        control = db.get(m.Job, claim['id']).search_control
        assert control['stop'] and control['stop_requested_at']


def stage_stop(engine, claim):
    worker.persist_generation_terminal(engine, claim, staged_terminal(claim['input']), deadline=time.monotonic() + 30)


def assert_refusal(row, snapshot, code='STALE_SCHEDULER'):
    assert (row.status, row.error_code) == ('failed', code)
    assert row.result is None and row.result_summary is None
    assert row.resume_state is None and row.resume_checkpoint is None
    assert '_candidate_preparation_key' not in row.read_metadata
    attempt = row.read_metadata['attempt_history'][-1]
    assert (attempt['attempt'], attempt['status'], attempt['error_code']) == (row.attempts, 'failed', code)
    assert aware(attempt['completed_at']) == aware(row.completed_at)
    if not isinstance(snapshot, dict):
        assert row.input_snapshot == snapshot and row.read_metadata['input_snapshot']['input_manifest'] == {}
        return
    assert row.input_snapshot['input_manifest'] == snapshot['input_manifest']
    manifest = row.input_snapshot['generation_manifest']
    assert manifest['generation'] == snapshot['generation_manifest']['generation']
    assert manifest['job']['status'] == 'failed' and manifest['job']['completed_at']
    assert manifest['result']['candidate_hash'] is None
    assert row.read_metadata['result']['generation_manifest'] == manifest
    assert row.read_metadata['input_snapshot']['generation_manifest'] == manifest
    assert aware(manifest['job']['completed_at']) == aware(row.completed_at)


@pytest.mark.parametrize('component', ['score', 'fairness', 'validator', None])
@pytest.mark.parametrize('path', ['terminal', 'staged', 'recovery', 'lease_expiry', 'direct', 'prepared'])
def test_engine_change_alone_stops_terminal_recovery_and_lease_expiry(continuation_h, monkeypatch, path, component):
    """Change one engine before staging, after staging, at restore, at expiry, or before either completion."""
    from packages.domain import solver_resume
    h = continuation_h
    workspace, continued, claim, _ = restore_scenario(h, 'running', running_continuation)
    engine, job_id = h.app.state.engine, continued['id']
    if path in {'terminal', 'staged', 'direct', 'prepared'}:
        stop_request(h, claim)
    rota, fingerprint = rota_state(engine, workspace['id']), h.detail(workspace)['current_fingerprint']
    with transaction(engine) as db:
        running = row_state(db.get(m.Job, job_id))
    if path == 'lease_expiry':
        expire_lease(engine, job_id)
    if component and path != 'staged':
        change_engine(monkeypatch, component)

    if path in {'terminal', 'staged'}:
        contexts = []
        original = worker.generation_finish_context

        def context(db, job, claim, **kwargs):
            deferred = {'input_snapshot', 'result', 'resume_state', 'resume_checkpoint'} if kwargs else set()
            assert deferred <= inspect(job).unloaded
            contexts.append(original(db, job, claim, **kwargs))
            assert deferred <= inspect(job).unloaded
            return contexts[-1]

        monkeypatch.setattr(worker, 'generation_finish_context', context)
        stage_stop(engine, claim)
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            if component and path == 'terminal':
                assert len(contexts) == 1 and contexts[0][0] == 'STALE_SCHEDULER'
                assert row_state(row) == running
            else:
                assert len(contexts) == 2 and row.revision > running['revision']
                assert row.status == 'running' and worker.staged_generation_result(row.result)
                assert row.result == worker.with_generation_continuation(claim['input'], staged_terminal(claim['input']))
        if path == 'staged' and component:
            change_engine(monkeypatch, component)
        expire_lease(engine, job_id)
    if path == 'recovery':
        restored = []
        original_restore = solver_resume.restore

        def restore(*args, **kwargs):
            restored.append(original_restore(*args, **kwargs))
            return restored[-1]

        monkeypatch.setattr(solver_resume, 'restore', restore)
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.resume_state is not None and row.resume_checkpoint is not None
            worker.recover_saved_checkpoint(row, {'status': 'translation_error'})
            if component is None:
                assert restored[0]['model'] is not None
            else:
                assert restored == []
            assert row_state(row) == running
    else:
        if path in {'direct', 'prepared'}:
            finish_attempt(engine, claim, path)
        else:
            worker.claim_pending(engine, kinds={'generation'})
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            if component:
                assert_refusal(row, claim['input'])
            elif path == 'lease_expiry':
                assert row.error_code != 'STALE_SCHEDULER' and row.status in {'queued', 'running'}
            else:
                assert row.status == 'succeeded' and row.error_code is None and row.attempts == claim['attempt']
                assert row.result['status'] == 'unknown_time_limit' and row.result['stop_reason'] == 'operator_stop'
                assert row.result['continuation']['from_job_id'] == claim['input']['continuation']['from_job_id']
                assert row.resume_state and row.resume_checkpoint
    assert rota_state(engine, workspace['id']) == rota
    assert (h.detail(workspace)['current_fingerprint'] != fingerprint) is bool(component)


def finish_attempt(engine, claim, path, error=None):
    terminal = staged_terminal(claim['input'])
    if path == 'prepared':
        claim['_generation_finish'] = worker.prepare_generation_finish(
            engine, claim, terminal, error, progress=None, error_detail=None)
        assert claim['_generation_finish'] is not None
    with transaction(engine, write=True) as db:
        assert worker.finish_job(db, claim, terminal, error)


@pytest.mark.parametrize('path', ['direct', 'prepared', 'staged_recovery', 'refused_retry'])
def test_console_attributes_only_the_release_that_finished_its_own_claim(continuation_h, monkeypatch, path):
    h = continuation_h
    _, _, claim, _ = restore_scenario(h, 'running', running_continuation)
    engine, job_id = h.app.state.engine, claim['id']
    monkeypatch.setenv('ROTA_BUILD_COMMIT', 'abcdef0')
    release = worker.build()['release']
    if path != 'refused_retry':
        stop_request(h, claim)
    if path in {'direct', 'prepared'}:
        finish_attempt(engine, claim, path)
    else:
        if path == 'staged_recovery':
            stage_stop(engine, claim)
        expire_lease(engine, job_id)
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            # A replacement process has already reused the original worker ID.
            db.merge(m.WorkerHeartbeat(worker_id=row.worker_id, release=release,
                                       started_at=m.now(), last_seen_at=m.now()))
            db.flush()
            worker.recover_job(db, row)
            if path == 'refused_retry':
                assert row.status == 'queued'
                db.get(m.Identity, row.requested_by).disabled = True
        if path == 'refused_retry':
            monkeypatch.setenv('ROTA_BUILD_COMMIT', 'fedcba9')
            release = worker.build()['release']
            assert retry_write(engine, lambda db: worker.claim_job(db, kinds={'generation'})) is None
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        expected = ('failed', 'ACCESS_REVOKED') if path == 'refused_retry' else ('succeeded', None)
        assert (row.status, row.error_code) == expected
        entry = row.read_metadata['attempt_history'][-1]
        assert entry['release'] == release and entry['attempt'] == row.attempts == claim['attempt']
        assert aware(entry['started_at']) == aware(row.started_at)
    trace = h.get('operator', f"/api/console/organisations/{h.seed['organisation_id']}/jobs/{job_id}")
    assert trace['worker_release'] == (release if path in {'direct', 'prepared'} else None)


def stopped_candidate(h):
    _, _, claim, _ = running_continuation(h)
    engine = h.app.state.engine
    state = native_checkpoint(claim['input'])
    state.update(state.pop('confirmed', None) or {})
    assert state['provisional'] is False and state['result']['additions']
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    stop_request(h, claim)
    stage_stop(engine, claim)
    with transaction(engine) as db:
        row = db.get(m.Job, claim['id'])
        assert row.status == 'running' and worker.validated_saved_proposal(row)
        assert row.result['stop_reason'] == 'operator_stop' and row.result['validation']['valid']
        assert row.result['additions'] == state['result']['additions']
        assert row.result[worker.GENERATION_RECOVERY_MARKER] == 'unknown_time_limit'
        return claim, row.result['additions']


@pytest.mark.parametrize('path', ['direct', 'prepared', 'expiry'])
@pytest.mark.parametrize('change', [None, 'fairness', 'manifest_null', 'manifest_list', 'manifest_string',
                                    'empty_input', 'damaged_candidate', 'revoked'])
def test_saved_stop_candidate_requires_matching_engine(continuation_h, monkeypatch, path, change):
    claim, additions = restore_scenario(continuation_h, 'stopped_candidate', stopped_candidate)
    engine, job_id = continuation_h.app.state.engine, claim['id']
    snapshot = claim['input']
    if path == 'expiry':
        expire_lease(engine, job_id)
    if change in ('fairness', 'revoked'):
        change_engine(monkeypatch, 'fairness')
        if change == 'revoked':
            with transaction(engine, write=True) as db:
                db.get(m.Identity, claim['requested_by']).disabled = True
    elif change == 'damaged_candidate':
        snapshot = damage(snapshot, 'manifest_null')
        store(engine, job_id, 'persisted_no_metadata', snapshot, ['damaged'])
    elif change:
        snapshot = [] if change == 'empty_input' else damage(snapshot, change)
        store(engine, job_id, 'persisted', snapshot)
    if change:
        def forbidden(*args, **kwargs):
            pytest.fail('A refused attempt reached proposal validation or recovery')
        monkeypatch.setattr(worker, 'validated_saved_proposal', forbidden)
        monkeypatch.setattr(worker, 'recover_saved_checkpoint', forbidden)
    if path == 'expiry':
        assert worker.claim_pending(engine) is None
    else:
        finish_attempt(engine, claim, path, 'STALE_SCHEDULER' if change == 'manifest_null' else None)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if change:
            assert_refusal(row, snapshot, 'ACCESS_REVOKED' if change == 'revoked' else 'STALE_SCHEDULER')
        else:
            assert row.status == 'succeeded' and row.attempts == claim['attempt']
            assert row.result['status'] == 'candidate_feasible' and row.result['validation']['valid']
            assert row.result['additions'] == additions and row.result['stop_reason'] == 'operator_stop'
            assert worker.GENERATION_RECOVERY_MARKER not in row.result


def stopped_pair(h):
    from tests.governance_support import identity

    claim, additions = stopped_candidate(h)
    identity(h, 'other-coordinator', ['coordinator'])
    other = queued_request(h, 'other-coordinator')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, claim['id'])
        assert worker.validated_saved_proposal(row)
        row.read_metadata = {**row.read_metadata, 'attempt_history': [{'attempt': 0, 'status': 'queued'}]}
    return claim, additions, other


PREPARATION_DAMAGE = [('organisation', []), ('department', []), ('departments', {'other': None}),
                      ('departments', []), ('fingerprint', None)]


@pytest.mark.parametrize('field,invalid', PREPARATION_DAMAGE)
def test_continue_checks_preparation_inputs_before_reuse(checkpoint_case, field, invalid):
    h, _, job, frozen = checkpoint_case
    engine = h.app.state.engine
    snapshot = {**frozen['input_snapshot'], field: invalid}
    if field == 'fingerprint':
        del snapshot[field]
    store(engine, job['id'], 'persisted', snapshot)
    with transaction(engine) as db:
        before = counts(db), row_state(db.get(m.Job, job['id']))
    refused = h.command('coordinator', 'job.continue', {'reason': 'Continue the saved run'}, job['id'], status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert (counts(db), row_state(db.get(m.Job, job['id']))) == before


@pytest.mark.parametrize('backend', ['continuation_h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('path,damage', [('expiry', 'policy'), ('direct', 'line'), ('prepared', 'rule'),
                                         ('expiry', 'workspace'), ('expiry', 'revoked'), ('expiry', 'prior')])
def test_terminal_recovery_isolates_current_build_damage(request, backend, path, damage):
    h = request.getfixturevalue(backend)
    workspace, job, claim, other = restore_scenario(h, 'independent_pair', independent_pair)
    engine, ident = h.app.state.engine, job['id']
    snapshot = deepcopy(claim['input'])
    result = staged_terminal(snapshot)
    if damage in ('workspace', 'prior'):
        launch = result['generation_manifest'] = deepcopy(snapshot['generation_manifest'])
        if damage == 'workspace':
            launch['workspace']['id'] = other['workspace_id']
        else:
            launch['job']['started_at'] = (m.now() - timedelta(days=1)).isoformat()
    else:
        rule = None if damage == 'rule' else {'lines': [None]}
        snapshot['policies'] = [None if damage in ('policy', 'revoked') else
                                {'status': 'active', 'definition': {'rule': rule}}]
    if path == 'expiry':
        expire_lease(engine, ident)
    store(engine, ident, 'persisted', snapshot, result)
    if damage == 'revoked':
        with transaction(engine, write=True) as db:
            db.get(m.Identity, claim['requested_by']).disabled = True
    before = rota_state(engine, workspace['id'])
    if path != 'expiry':
        finish_attempt(engine, claim, path)
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        assert_refusal(db.get(m.Job, ident), snapshot, 'ACCESS_REVOKED' if damage == 'revoked' else 'STALE_SCHEDULER')
        assert db.get(m.Job, other['id']).status == 'running'
    assert rota_state(engine, workspace['id']) == before


@pytest.mark.parametrize('field', ['input_fingerprint', 'algorithm_version', 'generation_manifest', 'run_id', 'compiler'])
def test_expiry_requires_the_staged_attempt_identity(expiry_pair, field):
    engine, _, continued, other = expiry_pair
    ident = continued['id']
    snapshot = stored(engine, ident)['input_snapshot']
    expire_lease(engine, ident)
    result = staged_terminal(snapshot)
    if field in ('generation_manifest', 'run_id', 'compiler'):
        launch = deepcopy(snapshot['generation_manifest'])
        if field == 'run_id':
            launch['job']['run_id'] = other['id']
        elif field == 'compiler':
            launch['generation']['compiler'] = 'earlier'
        else:
            launch['generation']['toolchain'] = '0' * 64
        result['generation_manifest'] = launch
    else:
        result[field] = 'earlier'
    store(engine, ident, 'persisted', snapshot, result)
    assert stored(engine, ident)['result'] == result
    claimed = worker.claim_pending(engine, kinds={'generation'})
    assert_failed_alone(engine, ident, other['id'], claimed, snapshot)


@pytest.mark.parametrize('path', ['expiry', 'direct', 'prepared'])
@pytest.mark.parametrize('field,invalid', [*PREPARATION_DAMAGE, ('generation_options', {'search_minutes': -1}),
    ('generation_defaults', {'max_search_minutes': 0}), ('generation_options', {'on_conflict': []}),
    ('generation_defaults', {'scoring': {'weights': []}}),
    ('search_control', {'attempts_before_requeue': '0'}), ('search_control', {'attempts_before_requeue': -1}),
    ('search_control', {'requeued_at': 'not a timestamp'}), ('search_control', ['bad']),
    ('search_control', {'minutes': '10'}), ('search_control', {'spent_seconds': -1}),
    ('search_control', {'stop_requested_at': ['bad']}), ('search_control', {'stop': 'false'}),
    ('continuation', ['bad']), ('baseline', ['bad'])])
@pytest.mark.parametrize('revoked', [False, True])
def test_invalid_search_settings_refuse_only_the_damaged_candidate(continuation_h, monkeypatch, path, field, invalid, revoked):
    h = continuation_h
    claim, _, other = restore_scenario(h, 'stopped_pair', stopped_pair)
    engine, job_id = h.app.state.engine, claim['id']
    if path == 'expiry':
        expire_lease(engine, job_id)
    original = stored(engine, job_id)
    snapshot = deepcopy(original['input_snapshot'])
    assert not worker.stale_generation_compiler(snapshot)
    if field == 'search_control':
        with transaction(engine, write=True) as db:
            control = db.get(m.Job, job_id).search_control
            damaged = {**control, **invalid} if isinstance(invalid, dict) else invalid
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(search_control=damaged))
    else:
        if field == 'fingerprint':
            del snapshot[field]
        elif isinstance(invalid, dict) and field != 'departments':
            snapshot[field].update(invalid)
        else:
            snapshot[field] = invalid
        store(engine, job_id, 'persisted', snapshot)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        assert worker.validated_proposal(row.result, row.input_fingerprint)
        assert row.read_metadata['_candidate_preparation_key'] and row.resume_state and row.resume_checkpoint
        if revoked:
            db.get(m.Identity, claim['requested_by']).disabled = True

    def forbidden(*args, **kwargs):
        pytest.fail('Damaged search inputs reached candidate recovery')

    monkeypatch.setattr(worker, 'validated_saved_proposal', forbidden)
    monkeypatch.setattr(worker, 'recover_saved_checkpoint', forbidden)
    if path != 'expiry':
        finish_attempt(engine, claim, path)
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert_refusal(row, snapshot, 'ACCESS_REVOKED' if revoked else 'STALE_SCHEDULER')
        assert row.read_metadata['attempt_history'][:-1] == original['read_metadata']['attempt_history']
        assert row.attempts == claim['attempt']
        if field == 'search_control':
            assert row.search_control == damaged
        elif field == 'fingerprint':
            assert field not in row.input_snapshot
        else:
            assert row.input_snapshot[field] == snapshot[field]
        assert db.get(m.Job, other['id']).status == 'running'
    if not revoked:
        view = h.get('coordinator', '/api/jobs/' + job_id)['job']
        assert view['status'] == 'failed' and view['error_code'] == 'STALE_SCHEDULER'


@pytest.mark.parametrize('damage', [None, 'candidate', 'terminal'])
def test_current_expiry_isolated_from_non_mapping_metadata(continuation_h, damage):
    h = continuation_h
    claim, additions, other = restore_scenario(h, 'stopped_pair', stopped_pair)
    engine, job_id = h.app.state.engine, claim['id']
    expire_lease(engine, job_id)
    if damage:
        values = {'read_metadata': ['bad']}
        if damage == 'terminal':
            values['result'] = staged_terminal(claim['input'])
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(**values))
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if damage == 'candidate':
            assert_refusal(row, claim['input'])
        else:
            assert row.status == 'succeeded' and row.error_code is None
            assert row.read_metadata['attempt_history'][-1]['status'] == 'succeeded'
            if damage:
                assert row.result['status'] == 'unknown_time_limit'
            else:
                assert row.result['additions'] == additions and row.result['validation']['valid']


@pytest.mark.parametrize('field', ['generation_options', 'generation_defaults', 'minutes', 'non_mapping',
                                   'attempts_before_requeue', 'requeued_at'])
def test_search_controls_refuse_invalid_stored_values_without_writing(continuation_h, field):
    h = continuation_h
    _, _, claim, _ = restore_scenario(h, 'running', running_continuation)
    engine, job_id = h.app.state.engine, claim['id']
    snapshot = deepcopy(claim['input'])
    if field in ('generation_options', 'generation_defaults'):
        snapshot[field]['search_minutes'] = -1
        store(engine, job_id, 'persisted', snapshot)
    else:
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, job_id)
            row.search_control = ['minutes'] if field == 'non_mapping' else {**row.search_control, field: 'bad'}
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        before, control = row_state(row), row.search_control
    for command, extra in [('job.stop_keep_best', {}), ('job.add_time', {'minutes': 1})]:
        refused = h.command('coordinator', command, {'reason': 'Control this search', **extra}, job_id, status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row_state(row) == before and row.search_control == control


@pytest.mark.parametrize('changed', [False, True])
def test_terminal_writer_rechecks_engine_without_reloading_missing_projections(continuation_h, monkeypatch, changed):
    from tests.test_writer_preparation import job_columns_read

    _, _, claim, _ = restore_scenario(continuation_h, 'running', running_continuation)
    engine, job_id = continuation_h.app.state.engine, claim['id']
    stop_request(continuation_h, claim)
    store(engine, job_id, 'persisted_no_metadata', claim['input'])
    original, loads, metadata, observers = worker.prepare_candidate_write, [], [], []

    def prepare(*args, **kwargs):
        encoded = original(*args, **kwargs)
        if changed:
            change_engine(monkeypatch, 'fairness')
        observers.append(job_columns_read(engine, loads, metadata_reads=metadata))
        return encoded

    monkeypatch.setattr(worker, 'prepare_candidate_write', prepare)
    try:
        stage_stop(engine, claim)
    finally:
        for stop in observers:
            stop()
    assert observers and not loads and not metadata
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        if changed:
            assert row.result is None and row.read_metadata is None
        else:
            assert worker.staged_generation_result(row.result)
            assert row.read_metadata['input_snapshot']['input_manifest']['components']['toolchain']


@pytest.mark.parametrize('change', ['engine', 'stored_input', 'stored_metadata', 'stored_control', 'stored_result',
                                    'nested_result', 'access'])
def test_prepared_finish_rechecks_identity_under_the_writer(continuation_h, monkeypatch, change):
    _, _, claim, _ = restore_scenario(continuation_h, 'running', running_continuation)
    engine, terminal = continuation_h.app.state.engine, staged_terminal(claim['input'])
    claim['_generation_finish'] = worker.prepare_generation_finish(
        engine, claim, terminal, None, progress=None, error_detail=None)
    assert claim['_generation_finish'] is not None
    snapshot = claim['input']
    if change == 'stored_metadata':
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, claim['id'])
            job.read_metadata = {**job.read_metadata, 'retained_note': 'concurrent change'}
    elif change == 'stored_control':
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == claim['id']).values(search_control=['bad']))
    elif change in ('stored_result', 'nested_result'):
        damaged = {'status': []} if change == 'stored_result' else {**terminal, 'candidate_evidence': [None]}
        with transaction(engine, write=True) as db:
            db.execute(update(m.Job.__table__).where(m.Job.id == claim['id']).values(result=damaged))
    elif change == 'stored_input':
        snapshot = damage(snapshot, 'manifest_null')
        store(engine, claim['id'], 'persisted', snapshot)
    else:
        change_engine(monkeypatch, 'fairness')
        if change == 'access':
            with transaction(engine, write=True) as db:
                db.get(m.Identity, claim['requested_by']).disabled = True
    with pytest.raises(worker.GenerationFinishChanged), transaction(engine, write=True) as db:
        worker.finish_job(db, claim, terminal, None)
    assert stored(engine, claim['id'])['status'] == 'running'
    if change == 'stored_metadata':
        change_engine(monkeypatch, 'fairness')
    finish_attempt(engine, claim, 'prepared')
    with transaction(engine) as db:
        row = db.get(m.Job, claim['id'])
        assert_refusal(row, snapshot, 'ACCESS_REVOKED' if change == 'access' else 'STALE_SCHEDULER')
        if change == 'stored_metadata':
            assert row.read_metadata['retained_note'] == 'concurrent change'


@pytest.mark.parametrize('control', ['job.stop_keep_best', 'job.add_time', 'job.cancel'])
@pytest.mark.parametrize('before_damage', [False, True])
@pytest.mark.parametrize('nested', [False, True])
def test_checkpoint_controls_and_storage_damage_in_either_order(continuation_h, control, before_damage, nested):
    h = continuation_h
    workspace, continued, claim, _ = restore_scenario(h, 'running', running_continuation)
    engine, job_id = h.app.state.engine, continued['id']
    payload = {'reason': 'Control this live attempt'}
    if control == 'job.add_time':
        payload['minutes'] = 1
    if before_damage:
        reply = h.command('coordinator', control, payload, job_id)['job']
        if control == 'job.cancel':
            assert reply['status'] == 'cancelled'
        elif control == 'job.stop_keep_best':
            assert reply['search_control']['stop']
        else:
            assert reply['search_control']['minutes'] == 11
    original = stored(engine, job_id)
    assert original['state'] and original['checkpoint']
    damaged = {**original['input_snapshot'], 'workspace': ['bad']} if nested else ['bad']
    store(engine, job_id, 'persisted', damaged)
    rota = rota_state(engine, workspace['id'])
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        before, prior = row_state(row), row.search_control
    if not before_damage:
        refused = h.command('coordinator', control, payload, job_id, status=409)
        assert refused['error']['code'] == 'STALE_SCHEDULER'
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row_state(row) == before and row.search_control == prior
    if before_damage and control == 'job.cancel':
        with transaction(engine, write=True) as db:
            assert not worker.finish_job(db, claim, staged_terminal(claim['input']), None)
        with transaction(engine) as db:
            assert row_state(db.get(m.Job, job_id)) == before
    else:
        finish_attempt(engine, claim, 'direct')
        with transaction(engine) as db:
            assert_refusal(db.get(m.Job, job_id), damaged)
    assert rota_state(engine, workspace['id']) == rota


def independent_pair(h):
    from tests.governance_support import identity
    workspace, continued, claim, _ = running_continuation(h)
    identity(h, 'other-coordinator', ['coordinator'])
    other = queued_request(h, 'other-coordinator')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, continued['id'])
        row.read_metadata = {**row.read_metadata, 'attempt_history': [{'attempt': 0, 'status': 'queued'}],
                             'retained_note': 'unchanged', '_candidate_preparation_key': 'discard'}
    return workspace, continued, claim, other


@pytest.mark.parametrize('path,staged', [('expiry', False), ('expiry', True), ('direct', True), ('prepared', True)])
@pytest.mark.parametrize('storage', ['persisted', 'persisted_no_metadata'])
@pytest.mark.parametrize('damage_fields', [{'workspace': ['bad']}, {'focus_ids': None, 'shifts': None}])
@pytest.mark.parametrize('revoked', [False, True])
def test_nested_damage_cannot_interrupt_refusal_or_the_next_claim(
        continuation_h, monkeypatch, path, staged, storage, damage_fields, revoked):
    h = continuation_h
    workspace, continued, claim, other = restore_scenario(h, 'independent_pair', independent_pair)
    engine, job_id = h.app.state.engine, continued['id']
    snapshot = {**claim['input'], **damage_fields}
    if path == 'expiry':
        before = expire_then_damage(engine, job_id, storage, snapshot, staged=staged)
    else:
        store(engine, job_id, storage, snapshot, staged_terminal(claim['input']))
        before = stored(engine, job_id)
        assert worker.staged_generation_result(before['result'])
    if revoked:
        with transaction(engine, write=True) as db:
            db.get(m.Identity, claim['requested_by']).disabled = True
    rota = rota_state(engine, workspace['id'])
    with monkeypatch.context() as changed:
        change_engine(changed, 'fairness')
        if path != 'expiry':
            finish_attempt(engine, claim, path)
        healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert_refusal(row, snapshot, 'ACCESS_REVOKED' if revoked else 'STALE_SCHEDULER')
        assert row.attempts == claim['attempt'] == 1
        assert row.read_metadata['input_snapshot']['run_context'] is None
        assert {k: v for k, v in row.input_snapshot.items() if k != 'generation_manifest'} == {
            k: v for k, v in snapshot.items() if k != 'generation_manifest'}
        prior = before['read_metadata'] or {}
        assert row.read_metadata['attempt_history'][:-1] == prior.get('attempt_history', [])
        assert row.read_metadata.get('retained_note') == prior.get('retained_note')
        assert db.get(m.Job, other['id']).status == 'running'
    assert rota_state(engine, workspace['id']) == rota


@pytest.mark.parametrize('field,invalid', [('continuation', ['bad']), ('continuation', {'from_job_id': ['bad']}),
    ('continuation', {'from_job_id': 'prior', 'previous_search_seconds': 'bad'}),
    ('baseline', ['bad']), ('baseline', {'id': ['bad']}), ('baseline', {'id': ''})])
def test_expiry_never_recovers_a_staged_result_with_damaged_provenance(expiry_pair, field, invalid):
    engine, _, continued, other = expiry_pair
    job_id = continued['id']
    snapshot = {**stored(engine, job_id)['input_snapshot'], field: invalid}
    before = expire_then_damage(engine, job_id, 'persisted', snapshot, staged=True)
    claimed = worker.claim_pending(engine, kinds={'generation'})
    assert claimed['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert_refusal(row, snapshot)
        assert row.read_metadata['attempt_history'][:-1] == before['read_metadata']['attempt_history']
        assert row.input_snapshot[field] == invalid
    assert_failed_alone(engine, job_id, other['id'], claimed, snapshot)


def running_clash_pair(h):
    from tests.governance_support import identity
    from tests.test_solver_diagnostic_continuation import shortfall

    engine = _ensure_cp_sat(h).app.state.engine
    identity(h, 'other-coordinator', ['coordinator'])
    workspace = h.detail(shortfall(h, quota=True)['workspace']['id'])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
        'generation_options': {'on_conflict': 'report'}}, revision=workspace['revision'])['job']['id']
    assert worker.process_one(engine, settings=h.settings)
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.result['status'] == 'requirements_conflict'
        history = row.read_metadata['attempt_history']
        assert history[-1]['status'] == 'succeeded'
    continued = h.command('coordinator', 'job.continue', {'reason': 'Flag each break'}, job_id)['job']
    assert continued['id'] == job_id and continued['diagnostic_proposal']
    claim = retry_write(engine, worker.claim_job)
    assert claim['id'] == job_id and claim['attempt'] == history[-1]['attempt'] + 1
    return claim, queued_request(h, 'other-coordinator'), history


@pytest.mark.parametrize('path', ['expiry', 'direct', 'prepared'])
@pytest.mark.parametrize('missing', [(), ('attempts_before_requeue',), ('requeued_at',),
                                     ('attempts_before_requeue', 'requeued_at')])
@pytest.mark.parametrize('revoked', [False, True])
def test_clash_phase_survives_or_refuses_without_reusing_the_first_outcome(continuation_h, path, missing, revoked):
    h = continuation_h
    claim, other, history = restore_scenario(h, 'running_clash_pair', running_clash_pair)
    engine, job_id = h.app.state.engine, claim['id']
    if path == 'expiry':
        expire_lease(engine, job_id)
    evidence = select(m.JobCandidateEvidence.payload).where(m.JobCandidateEvidence.job_id == job_id)
    events = select(m.Outbox.event_key).where(m.Outbox.kind == 'generation_finished',
                                               m.Outbox.payload['job_id'].as_string() == job_id)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        assert row.read_metadata['attempt_history'] == history and db.scalars(evidence).all()
        [first] = db.scalars(events).all()
        assert row.search_control['attempts_before_requeue'] == history[-1]['attempt'] and row.search_control['requeued_at']
        control = {k: v for k, v in row.search_control.items() if k not in missing}
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(
            search_control=control, result=staged_terminal(claim['input'])))
        if revoked:
            db.get(m.Identity, claim['requested_by']).disabled = True
    if path != 'expiry':
        finish_attempt(engine, claim, path)
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine, write=True) as db:
        assert not worker.finish_job(db, claim, staged_terminal(claim['input']), None)
    with transaction(engine) as db:
        assert db.get(m.Job, other['id']).status == 'running'
        row = db.get(m.Job, job_id)
        assert row.attempts == claim['attempt'] and row.read_metadata['attempt_history'][:-1] == history
        if revoked or missing:
            assert_refusal(row, claim['input'], 'ACCESS_REVOKED' if revoked else 'STALE_SCHEDULER')
        else:
            assert row.status == 'succeeded' and row.result['status'] == 'unknown_time_limit'
            assert row.read_metadata['attempt_history'][-1]['status'] == 'succeeded'
        keys = set(db.scalars(events))
        assert first in keys and len(keys) == (1 if revoked else 2)
        assert not db.scalars(evidence).all()
    if not revoked:
        page = h.get('coordinator', '/api/jobs/' + job_id + '/evidence')
        assert page['total'] == 0 and page['candidates'] == []


DAMAGED_RESUME = [
    {'resume_checkpoint': ['broken']},
    {'resume_state': ['broken'], 'resume_checkpoint': {'strict_conflict': {'strict_status': 'INFEASIBLE'}}},
    {'resume_checkpoint': {'confirmed': {'result': ['broken']}}},
    {'resume_checkpoint': {'confirmed': {'result': {'status': 'candidate_with_gaps', 'candidate_evidence': [None]}}}},
    {'resume_checkpoint': {'strict_conflict': {'strict_status': 'INFEASIBLE', 'candidates': [None]}}},
    'legacy_overlay',
]
DAMAGED_RESULTS = [{'result': ['damaged']}, {'result': {'status': []}}, 'bad_evidence', 'bad_additions']


def damaged_columns(row, damage):
    if damage in ('bad_evidence', 'bad_additions'):
        field = {'candidate_evidence': [None]} if damage == 'bad_evidence' else {'additions': 1}
        return {'result': {**staged_terminal(row.input_snapshot), **field}}
    if damage != 'legacy_overlay':
        return damage
    assert row.resume_state['key'] == row.resume_checkpoint['key'] == worker.generation_preparation_key(row.input_snapshot)
    return {'resume_state': {**row.resume_state, 'checkpoint': ['damaged']}}


@pytest.mark.parametrize('damage', DAMAGED_RESULTS)
def test_search_controls_refuse_damaged_results_before_any_edit(continuation_h, damage):
    h = continuation_h
    _, _, claim, _ = restore_scenario(h, 'running', running_continuation)
    engine, job_id = h.app.state.engine, claim['id']
    with transaction(engine, write=True) as db:
        values = damaged_columns(db.get(m.Job, job_id), damage)
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(**values))
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        before, control, audits = row_state(row), row.search_control, counts(db)
        assert before['result'] == values['result']
    assert h.get('coordinator', f'/api/jobs/{job_id}?full=true')['job']['result'] is None
    for command, extra in [('job.stop_keep_best', {}), ('job.add_time', {'minutes': 1}), ('job.cancel', {})]:
        reply = h.command('coordinator', command, {'reason': 'Control this search', **extra}, job_id, status=409)
        assert reply['error']['code'] == 'STALE_SCHEDULER' and 'job' not in reply
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row_state(row) == before and row.search_control == control and counts(db) == audits


@pytest.mark.parametrize('path', ['expiry', 'direct', 'prepared'])
@pytest.mark.parametrize('source', ['candidate', 'terminal'])
@pytest.mark.parametrize('case', ['valid', 'damaged', 'revoked', 'progress', 'revoked-progress'])
@pytest.mark.parametrize('backend', ['continuation_h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_nested_evidence_bound_to_the_saved_attempt(request, backend, path, source, case):
    from tests.test_solver_diagnostic_continuation import generation_views

    h = request.getfixturevalue(backend)
    damaged_progress = case in {'progress', 'revoked-progress'}
    valid = case in {'valid', 'progress'}
    revoked = case in {'revoked', 'revoked-progress'}
    if source == 'candidate':
        claim, additions, other = restore_scenario(h, 'stopped_pair', stopped_pair)
    else:
        _, _, claim, other = restore_scenario(h, 'independent_pair', independent_pair)
        additions = []
    engine, job_id = h.app.state.engine, claim['id']
    if path == 'expiry':
        expire_lease(engine, job_id)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        before, summary, control = row_state(row), row.result_summary, row.search_control
        workspace_id = row.workspace_id
        if source == 'candidate':
            assert worker.validated_saved_proposal(row) and row.result['validation']['valid']
            assert row.result[worker.GENERATION_RECOVERY_MARKER] == 'unknown_time_limit'
            base = row.result
        else:
            base = staged_terminal(row.input_snapshot)
        evidence = [{'shift_id': 'duty', 'person_id': 'available', 'exclusions': []}] if valid or damaged_progress else [None]
        saved = {**base, 'candidate_evidence': evidence}
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(
            result=saved, **({'progress': ['unchecked']} if damaged_progress else {})))
        if revoked:
            db.get(m.Identity, claim['requested_by']).disabled = True
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row_state(row) == {**before, 'result': saved} and row.result_summary == summary
        if damaged_progress:
            assert row.progress == ['unchecked']
        assert row.search_control == control and row.resume_state and row.resume_checkpoint
        assert not worker.stale_generation_compiler(row.input_snapshot)
        assert db.get(m.Job, other['id']).status == 'queued'
    if path != 'expiry':
        finish_attempt(engine, claim, path)
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.attempts == claim['attempt'] and db.get(m.Job, other['id']).status == 'running'
        assert row.read_metadata['attempt_history'][:-1] == before['read_metadata']['attempt_history']
        payloads = db.scalars(select(m.JobCandidateEvidence.payload).where(m.JobCandidateEvidence.job_id == job_id)).all()
        events = db.scalars(select(m.Outbox.payload).where(m.Outbox.kind == 'generation_finished',
                            m.Outbox.payload['job_id'].as_string() == job_id)).all()
        if damaged_progress:
            assert row.progress is None
        if valid:
            assert row.status == 'succeeded' and row.result['additions'] == additions
            assert row.result['status'] == base['status'] and row.result['stop_reason'] == 'operator_stop'
            assert payloads == evidence and row.result_summary['evidence']['candidate_evidence']['all']['total'] == 1
            outcome = 'partial' if source == 'candidate' else 'needs_more_time'
        else:
            assert_refusal(row, claim['input'], 'ACCESS_REVOKED' if revoked else 'STALE_SCHEDULER')
            assert payloads == []
            outcome = 'failed'
        assert events == ([] if revoked else [
            {'job_id': job_id, 'workspace_id': workspace_id, 'outcome': outcome, **({} if valid else {'stop_code': 'STALE_SCHEDULER'}),
             'delivery_at_enqueue': {'smtp': False, 'microsoft': False, 'push': False}}])
    if not revoked:
        for view in generation_views(h, workspace_id, job_id):
            assert view['outcome'] == outcome
            if case == 'damaged':
                assert not {'additions', 'candidate_evidence_count', 'resume_available'} & (view['result'] or {}).keys()
        page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
        assert page['candidates'] == (evidence if valid else [])


@pytest.mark.parametrize('damage,path', [
    *((damage, path) for damage in DAMAGED_RESUME + DAMAGED_RESULTS for path in ('expiry', 'direct', 'prepared')),
    *((damage, 'staged_expiry') for damage in DAMAGED_RESUME),
])
@pytest.mark.parametrize('revoked', [False, True])
def test_malformed_private_checkpoint_refuses_only_its_attempt(continuation_h, damage, path, revoked):
    h = continuation_h
    workspace, _, claim, other = restore_scenario(h, 'independent_pair', independent_pair)
    engine, job_id = h.app.state.engine, claim['id']
    if path.endswith('expiry'):
        expire_lease(engine, job_id)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        history = row.read_metadata['attempt_history']
        assert row.resume_state and row.resume_checkpoint
        assert not worker.stale_generation_compiler(row.input_snapshot) and not worker.damaged_search_control(row)
        damage = damaged_columns(row, damage)
        staged = {'result': staged_terminal(claim['input'])} if path == 'staged_expiry' else {}
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(**damage, **staged))
        if revoked:
            db.get(m.Identity, claim['requested_by']).disabled = True
    rota = rota_state(engine, workspace['id'])
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert all(getattr(row, key) == value for key, value in damage.items())
        if 'result' in damage:
            assert row.resume_state == claim['resume_state'] and row.resume_checkpoint == claim['resume_checkpoint']
            assert row.input_snapshot == claim['input'] and row.search_control == claim['search_control']
        assert worker.recover_saved_checkpoint(row, staged_terminal(claim['input'])) is None
    if not path.endswith('expiry'):
        if 'result' in damage and not revoked:
            proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input_fingerprint'],
                        'additions': [], 'removals': []}
            assert not worker.persist_generation_candidate(engine, claim, proposal)
            assert not retry_write(engine, lambda db: worker.checkpoint_job(db, claim, claim['resume_checkpoint']))
        stage_stop(engine, claim)
        if 'result' in damage:
            assert stored(engine, job_id)['result'] == damage['result']
        else:
            assert stored(engine, job_id)['result'] is None
        finish_attempt(engine, claim, path)
    healthy = worker.claim_pending(engine, kinds={'generation'})
    assert healthy and healthy['id'] == other['id']
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert_refusal(row, claim['input'], 'ACCESS_REVOKED' if revoked else 'STALE_SCHEDULER')
        assert row.attempts == claim['attempt'] and row.read_metadata['attempt_history'][:-1] == history
        assert row.read_metadata['retained_note'] == 'unchanged'
        events = db.scalars(select(m.Outbox.payload).where(m.Outbox.kind == 'generation_finished',
                            m.Outbox.payload['job_id'].as_string() == job_id)).all()
        assert events == ([] if revoked else [
            {'job_id': job_id, 'workspace_id': workspace['id'], 'outcome': 'failed', 'stop_code': 'STALE_SCHEDULER',
             'delivery_at_enqueue': {'smtp': False, 'microsoft': False, 'push': False}}])
        assert db.get(m.Job, other['id']).status == 'running'
    if not revoked:
        jobs = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
        view = next(item for item in jobs if item['id'] == job_id)
        assert (view['status'], view['error_code'], view['outcome']) == ('failed', 'STALE_SCHEDULER', 'failed')
    assert rota_state(engine, workspace['id']) == rota


@pytest.mark.parametrize('damage', DAMAGED_RESUME + DAMAGED_RESULTS)
def test_continue_refuses_malformed_private_checkpoint_without_writing(checkpoint_case, damage):
    h, _, job, _ = checkpoint_case
    engine, job_id = h.app.state.engine, job['id']
    with transaction(engine, write=True) as db:
        damage = damaged_columns(db.get(m.Job, job_id), damage)
        db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(**damage))
    with transaction(engine) as db:
        before, saved = counts(db), row_state(db.get(m.Job, job_id))
    refused = h.command('coordinator', 'job.continue', {'reason': 'Continue the saved run'}, job_id, status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert counts(db) == before and row_state(db.get(m.Job, job_id)) == saved


def test_expiry_counts_only_attempts_since_a_valid_requeue(expiry_pair):
    engine, _, continued, other = expiry_pair
    job_id = continued['id']
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        row.attempts = 4
        row.search_control = {**row.search_control, 'attempts_before_requeue': 3, 'requeued_at': m.now().isoformat()}
    expire_lease(engine, job_id)
    claimed = worker.claim_pending(engine, kinds={'generation'})
    assert claimed['id'] == job_id and claimed['attempt'] == 5
    assert claimed['resume_state'] and claimed['resume_checkpoint']
    with transaction(engine) as db:
        assert db.get(m.Job, other['id']).status == 'queued'
        attempt = db.get(m.Job, job_id).read_metadata['attempt_history'][-1]
        assert attempt['attempt'] == 4 and attempt['status'] == 'lease_expired'


PROVENANCE_DAMAGE = ['job_missing', 'job_null', 'owner_list', 'fingerprint_missing']
EXPIRY_CASES = [
    pytest.param(None, 'orm', None, False, id='control'),
    *(pytest.param(shape, storage, provenance, False, id=f'{shape}-{storage}-{provenance}')
      for shape in PERSISTED_DAMAGE for storage in ('orm', 'persisted', 'persisted_no_metadata')
      for provenance in (None, *PROVENANCE_DAMAGE)),
    # A terminal receipt already staged on the live attempt, with no stored projection to reuse.
    *(pytest.param(shape, 'persisted_no_metadata', None, True, id=f'{shape}-staged') for shape in PERSISTED_DAMAGE),
]


@pytest.mark.parametrize('shape,storage,provenance,staged', EXPIRY_CASES)
def test_a_malformed_expired_run_fails_alone_and_the_claim_serves_other_jobs(expiry_pair, shape, storage, provenance,
                                                                             staged):
    """One corrupt frozen manifest at lease expiry fails that run closed; the same claim still leases other work.

    The control is an undamaged expired run, requeued and leased again with its checkpoint intact.
    provenance also damages the retained launch manifest, which is left as stored while the attempt still settles."""
    engine, _, continued, other = expiry_pair
    if shape is None:
        expire_lease(engine, continued['id'])
        claimed = worker.claim_pending(engine, kinds={'generation'})
        with transaction(engine) as db:
            row = db.get(m.Job, continued['id'])
            assert claimed['id'] == continued['id'] and row.status == 'running' and row.error_code != 'STALE_SCHEDULER'
            assert row.resume_state is not None and row.resume_checkpoint is not None
            assert db.get(m.Job, other['id']).status == 'queued'
        return
    with transaction(engine) as db:
        original = deepcopy(db.get(m.Job, continued['id']).input_snapshot)
    damaged = damage(original, shape)
    if provenance:
        retained = deepcopy(damaged['generation_manifest'])
        if provenance == 'job_missing':
            retained.pop('job')
        elif provenance == 'job_null':
            retained['job'] = None
        elif provenance == 'owner_list':
            retained['job'] = ['id']
        else:
            retained.pop('input_fingerprint')
        damaged = {**damaged, 'generation_manifest': retained}
    expire_then_damage(engine, continued['id'], storage, damaged, staged=staged)
    claimed = worker.claim_pending(engine, kinds={'generation'})
    row = assert_failed_alone(engine, continued['id'], other['id'], claimed, damaged)
    if provenance:
        assert row.input_snapshot == damaged  # Unusable provenance is read, never repaired or replaced.
    else:
        assert {k: v for k, v in row.input_snapshot.items() if k != 'generation_manifest'} == \
            {k: v for k, v in damaged.items() if k != 'generation_manifest'}


def assert_damaged_projection(before, after, storage):
    if storage == 'persisted_no_metadata':
        assert before is None
    else:
        manifest = before['input_snapshot']['input_manifest']
        if storage == 'persisted':
            assert manifest['components']['toolchain']
        else:
            assert manifest == {}
        assert after['attempt_history'][:-1] == before['attempt_history']
        assert after['retained_note'] == before['retained_note'] == 'unchanged'
    assert after['input_snapshot']['input_manifest'] == {}
    assert worker.JOB_GENERATION_CURRENCY not in after and not after['result']
    assert after['attempt_history'][-1]['error_code'] == 'STALE_SCHEDULER'


@pytest.mark.parametrize('damaged', [[], MALFORMED_TOOLCHAINS['snapshot_list']])
@pytest.mark.parametrize('staged', [False, True])
@pytest.mark.parametrize('storage', ['orm', 'persisted', 'persisted_no_metadata'])
def test_a_non_mapping_expired_input_fails_alone_and_the_claim_serves_other_jobs(expiry_pair, storage, staged, damaged):
    """Clearing staged evidence must also invalidate an unchanged but obsolete input projection."""
    engine, _, continued, other = expiry_pair
    before = expire_then_damage(engine, continued['id'], storage, damaged, staged=staged)
    claimed = worker.claim_pending(engine, kinds={'generation'})
    row = assert_failed_alone(engine, continued['id'], other['id'], claimed, damaged)
    assert row.input_snapshot == damaged
    assert_damaged_projection(before['read_metadata'], row.read_metadata, storage)


@pytest.mark.parametrize('damaged', [[], MALFORMED_TOOLCHAINS['snapshot_list']])
@pytest.mark.parametrize('staged', [False, True])
@pytest.mark.parametrize('storage', ['orm', 'persisted', 'persisted_no_metadata'])
def test_a_queued_non_mapping_input_fails_alone_before_any_field_is_read(continuation_h, storage, staged, damaged):
    """The first claim refuses the damaged job and the next leases the waiting healthy request."""
    h = continuation_h
    workspace, continued, other = restore_scenario(h, 'queued_pair', lambda target: continuation_pair(target, running=False))
    engine = h.app.state.engine
    snapshot = stored(engine, continued['id'])['input_snapshot']
    result = staged_terminal(snapshot) if staged else None
    store(engine, continued['id'], storage, damaged, result)
    before = stored(engine, continued['id'])
    assert before['status'] == 'queued' and before['input_snapshot'] == damaged and before['state'] and before['checkpoint']
    assert before['result'] == result
    rota = rota_state(engine, workspace['id'])
    assert worker.claim_pending(engine, kinds={'generation'}) is None
    with transaction(engine) as db:
        row = db.get(m.Job, continued['id'])
        assert (row.status, row.error_code) == ('failed', 'STALE_SCHEDULER') and row.result is None
        assert row.resume_state is None and row.resume_checkpoint is None and row.input_snapshot == damaged
        assert_damaged_projection(before['read_metadata'], row.read_metadata, storage)
        assert db.get(m.Job, other['id']).status == 'queued'
    assert rota_state(engine, workspace['id']) == rota
    claimed = worker.claim_pending(engine, kinds={'generation'})
    assert claimed is not None and claimed['id'] == other['id']
    # Continue on the failed latest run is a controlled refusal before any field of its input is read.
    with transaction(engine) as db:
        before, total = row_state(db.get(m.Job, continued['id'])), counts(db)
    refused = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Continue a damaged run'},
                        continued['id'], status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, continued['id'])) == before and counts(db) == total
    assert rota_state(engine, workspace['id']) == rota


@pytest.mark.parametrize('storage', ['orm', 'persisted'])
@pytest.mark.parametrize('shape', [*PERSISTED_DAMAGE, 'launch_toolchain', 'launch_build_digest'])
def test_continue_and_worker_refuse_a_damaged_real_checkpoint_before_any_change(checkpoint_case, monkeypatch, shape, storage):
    """A real frozen checkpoint with only its manifest damaged: Continue refuses before any write; a continuation
    damaged after queueing never prepares, recovers or restores, and fails alone."""
    from packages.domain import solver_resume
    h, workspace, job, frozen = checkpoint_case
    engine = h.app.state.engine
    store(engine, job['id'], storage, damage(frozen['input_snapshot'], shape))
    with transaction(engine) as db:
        before, total = row_state(db.get(m.Job, job['id'])), counts(db)
    rota = rota_state(engine, workspace['id'])
    refused = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Continue a damaged checkpoint'},
                        job['id'], status=409)
    assert refused['error']['code'] == 'STALE_SCHEDULER'
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == before and counts(db) == total
    assert rota_state(engine, workspace['id']) == rota
    # The same damage after Continue queued the run: the worker refuses it without any search or restore.
    store(engine, job['id'], 'orm', frozen['input_snapshot'])
    continued = h.command('coordinator', 'job.continue',
        {'minutes': 10, 'reason': 'Continue before the damage'}, job['id'])['job']
    with transaction(engine) as db:
        queued = deepcopy(db.get(m.Job, continued['id']).input_snapshot)
    store(engine, continued['id'], storage, damage(queued, shape))
    # The failure hooks cover only the damaged run's process; the healthy request below runs the real solver.
    with monkeypatch.context() as damaged_only:
        damaged_only.setattr(cp_sat, '_prepare', lambda *args: pytest.fail('A damaged continuation prepared a model'))
        damaged_only.setattr(solver_resume, 'restore',
                             lambda *args, **kwargs: pytest.fail('A damaged run was restored'))
        assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Job, continued['id'])
        assert (row.status, row.error_code) == ('failed', 'STALE_SCHEDULER')
        assert not (row.result or {}).get('additions')
    assert cp_sat._prepare.__module__ == cp_sat.__name__ and solver_resume.restore.__module__ == solver_resume.__name__
    other = queued_request(h)
    assert worker.process_one(engine)  # The next claim is unaffected and completes with the real solver.
    with transaction(engine) as db:
        assert (db.get(m.Job, other['id']).status, db.get(m.Job, other['id']).error_code) == ('succeeded', None)


def completed_proposal(h):
    workspace, job = start(_ensure_cp_sat(h))
    assert worker.process_one(h.app.state.engine)
    return workspace, job


def test_apply_refuses_nested_damage_before_reconciliation(continuation_h):
    h = continuation_h
    workspace, job = restore_scenario(h, 'proposal', completed_proposal)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        result = db.get(m.Job, job['id']).result
        assert result['status'] == 'candidate_feasible'
        db.execute(update(m.Job.__table__).where(m.Job.id == job['id']).values(result={**result, 'additions': [None]}))
    with transaction(engine) as db:
        frozen = row_state(db.get(m.Job, job['id']))
    rota = rota_state(engine, workspace['id'])
    assert apply(h, workspace, job, status=422)['error']['code'] == 'NO_CANDIDATE'
    assert rota_state(engine, workspace['id']) == rota
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == frozen


@pytest.mark.parametrize('shape', [*PERSISTED_DAMAGE, 'snapshot_list', 'launch_toolchain', 'launch_build_digest'])
def test_apply_refuses_a_proposal_whose_manifest_is_damaged(continuation_h, shape):
    """The full generation.apply command on a real proposal with only its frozen manifest damaged."""
    h = continuation_h
    workspace, job = restore_scenario(h, 'proposal', completed_proposal)
    engine = h.app.state.engine
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        assert row.result['status'] == 'candidate_feasible'
        snapshot = deepcopy(row.input_snapshot)
    # snapshot_list replaces the whole frozen input; Apply refuses it before reading any field.
    store(engine, job['id'], 'persisted', MALFORMED_TOOLCHAINS[shape] if shape == 'snapshot_list' else damage(snapshot, shape))
    with transaction(engine) as db:
        frozen = row_state(db.get(m.Job, job['id']))
    rota = rota_state(engine, workspace['id'])
    assert apply(h, workspace, job, status=409)['error']['code'] == 'STALE_SCHEDULER'
    assert rota_state(engine, workspace['id']) == rota
    with transaction(engine) as db:
        assert row_state(db.get(m.Job, job['id'])) == frozen


@pytest.mark.parametrize('last_run', ['stop_during_restore', 'cancel', 'incompatible'])
def test_three_generation_runs_bind_their_own_manifest_and_cumulative_time(budget_h, monkeypatch, last_run, stop_clock):
    from packages.domain import solver_resume
    from packages.domain.solver_control import StopGraceExpired
    from .test_solver_diagnostic_continuation import generation_views

    h = budget_h
    workspace, first = pooled_start(h, {'search_minutes': 5})
    engine = h.app.state.engine
    generate, stage, decompress = cp_sat.generate, SolverControl.stage, solver_resume.decompress_state
    restored = []
    controls = []

    def expire(control):
        control.stopped = True
        control.mark_stop('operator_stop')
        raise StopGraceExpired()

    def validating(control, name, **kwargs):
        if name == 'validating' and control.full_model_witness:
            expire(control)
        return stage(control, name, **kwargs)

    def run(snapshot, *, resume_state, progress, cancelled, search_control, **kwargs):
        continuation = snapshot.get('continuation') or {}
        current = 0 if continuation.get('previous_search_seconds') == 5 else 3 if continuation else 2
        control = SolverControl(progress, cancelled, search_control=lambda: {
            **search_control(), 'spent_seconds': current})
        controls.append(control)
        return generate(snapshot, 3, deterministic=True, resume_state=resume_state, _control=control, **kwargs)

    def restore(state, *, check=None):
        decoded = decompress(state, check=check)
        if state and check is not None:
            assert state['encoding'] == 'gzip' and decoded['model'] and decoded['prepared']
            restored.append(state['key'])
            if len(restored) == 2:
                expire(controls[-1])
        return decoded

    def stored(shown):
        """The receipt behind a shown one: only whether the baseline's rows are intact is worked out on reading."""
        assert shown['baseline']['manifest_state'] == 'intact'
        return {**shown, 'baseline': {key: value for key, value in shown['baseline'].items() if key != 'manifest_state'}}

    def manifest(job, predecessor, state):
        view = generation_views(h, workspace['id'], job['id'])[-1]
        receipt = view['result']['generation_manifest']
        assert receipt['job']['id'] == receipt['job']['run_id'] == job['id']
        assert receipt['job'].get('from_job_id') == predecessor
        assert receipt['job']['status'] == state
        if state == 'cancelled':
            with transaction(engine) as db:
                row = db.get(m.Job, job['id'])
                assert row.input_snapshot['generation_manifest'] == stored(receipt)
                assert receipt['job']['completed_at'] == aware(row.completed_at).isoformat()
                assert receipt['input_fingerprint'] == row.input_fingerprint
        evidence = h.get('coordinator', f"/api/jobs/{job['id']}/evidence")
        assert evidence['job_id'] == job['id'] and evidence['total'] == 0 and not evidence['candidates']
        if state != 'succeeded':
            assert receipt['result']['status'] is None and receipt['result']['hash'] is None
            assert 'candidate_evidence_ref' not in receipt['result']
        return receipt

    def continue_job(source):
        return h.command('coordinator', 'job.continue', {'reason': 'Continue the confirmed schedule'}, source['id'])['job']

    def check_time(job, source, earlier, current):
        for view in generation_views(h, workspace['id'], job['id']):
            assert view['continuation'] == {'from_job_id': source['id'], 'previous_search_seconds': earlier,
                'search_seconds': current, 'total_search_seconds': earlier + current}

    monkeypatch.setattr(cp_sat, 'generate', run)
    monkeypatch.setattr(SolverControl, 'stage', validating)
    monkeypatch.setattr(solver_resume, 'decompress_state', restore)
    assert worker.process_one(engine)
    first_manifest = manifest(first, None, 'succeeded')
    for view in generation_views(h, workspace['id'], first['id']):
        assert view['result']['score_completed'] is False and view['result']['search_elapsed_seconds'] == 2
    second = continue_job(first)
    manifest(second, first['id'], 'queued')
    assert worker.process_one(engine)
    assert len(restored) == 1
    check_time(second, first, 2, 3)
    second_manifest = manifest(second, first['id'], 'succeeded')
    if last_run == 'incompatible':
        with transaction(engine, write=True) as db:
            row = db.get(m.Job, second['id'])
            row.resume_checkpoint = {**row.resume_checkpoint, 'key': 'other-preparation'}
    third = continue_job(second)
    manifest(third, second['id'], 'queued')
    check_time(third, second, 5, 0)
    if last_run == 'cancel':
        h.command('coordinator', 'job.cancel', {'reason': 'Cancel before the next search'}, third['id'])
        manifest(third, second['id'], 'cancelled')
        check_time(third, second, 5, 0)
        fourth = continue_job(third)
        check_time(fourth, third, 5, 0)
        with transaction(engine) as db:
            retained = db.get(m.Job, third['id']).read_metadata
        launch = retained['result']['generation_manifest']
        stale = {'hash': 'stale', 'candidate_hash': 'stale', 'rollback': {'id': 'stale'},
                 'candidate_evidence_ref': {'count': 3}}
        for change in ({'result': stale}, {'job': {**launch['job'], 'requester': 'other'}},
                       {'workspace': {'id': 'other'}}, {'input_fingerprint': 'other'},
                       {'job': {**launch['job'], 'run_id': second['id']}}):
            indexed = {**retained, 'result': {'generation_manifest': {**launch, **change}}}
            with transaction(engine, write=True) as db:
                db.execute(update(m.Job.__table__).where(m.Job.id == third['id']).values(read_metadata=indexed))
            history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
            settled = next(row for row in history if row['id'] == third['id'])
            assert settled['status'] == 'cancelled'
            if 'result' in change:
                assert stored(settled['result']['generation_manifest']) == launch
            else:
                assert settled['result'] is None
    else:
        assert worker.process_one(engine)
        assert len(restored) == 2
        manifest(third, second['id'], 'succeeded')
        check_time(third, second, 5, 0)
        detail = generation_views(h, workspace['id'], third['id'])[0]['result']
        assert detail['solver_status'] == 'UNKNOWN' and detail['score_completed'] is False
        if last_run == 'incompatible':
            assert detail['status'] == 'needs_more_time' and not detail['additions']
        else:
            assert detail['checkpointed'] and detail['validation']['valid'] and detail['additions']
    assert manifest(first, None, 'succeeded') == first_manifest
    assert manifest(second, first['id'], 'succeeded') == second_manifest


def test_worker_lease_recovery_promotes_checkpoint_candidate_for_review_and_resume(budget_h, monkeypatch):
    from tests.test_autoschedule_budget_worker import expire, native_checkpoint
    from tests.test_cp_sat_generation import stop_before_completion_callback

    h = budget_h
    engine = h.app.state.engine
    for native in (False, True):
        _, job = start(h, {'search_minutes': 5})
        job_id = job['id']
        claim = worker.claim_pending(engine)
        assert claim['id'] == job_id
        state = native_checkpoint(claim['input'])
        state.update(state.pop('confirmed', None) or {})
        assert state['provisional'] is False and state['result']['additions']
        if not native:
            # Keep the native model and decision vector but substitute an unbound result envelope.
            assignments = [['checkpoint-session', 'checkpoint-person']]
            state.update(checkpoint_assignments=assignments, result={
                **state['result'], 'checkpoint_assignments': assignments, 'additions': [], 'removals': [],
            })
        assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
        h.command('coordinator', 'job.stop_keep_best', {'reason': 'Keep the confirmed schedule'}, job_id)
        retry_write(engine, lambda db: expire(db, job_id))
        with monkeypatch.context() as stopped:
            stopped.setattr(SolverControl, 'solve', stop_before_completion_callback)
            assert h.process_jobs(solver_workers=1)
        detail = h.get('coordinator', f'/api/jobs/{job_id}?full=true')['job']
        assert detail['status'] == 'succeeded' and detail['solver_status'] == 'UNKNOWN'
        result = detail['result']
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert row.attempts == 2
            assert row.resume_checkpoint['checkpoint_assignments'] == state['checkpoint_assignments']
            if native:
                assert row.result['additions'] == state['result']['additions']
        if native:
            assert detail['outcome'] == 'partial' and result['status'] == 'candidate_feasible'
            assert result['checkpointed'] and result['validation']['valid'] and result['validation']['fingerprint']
            assert result['resume_available'] and not result['optimality_proven']
            assert 'checkpoint_assignments' not in result
            # Older workers could duplicate resume-only pairs in both public result sources.
            legacy_pairs = [['checkpoint-session', 'checkpoint-person']]
            with transaction(engine, write=True) as db:
                row = db.get(m.Job, job_id)
                row.result = {**row.result, 'checkpoint_assignments': legacy_pairs}
                db.flush()
                row.result_summary = {**row.result_summary, 'result': {
                    **row.result_summary['result'], 'checkpoint_assignments': legacy_pairs}}
            for suffix in ('', '?full=true', '/status'):
                view = h.get('coordinator', f'/api/jobs/{job_id}{suffix}')['job']
                assert view['outcome'] == 'partial'
                public = json.dumps(view)
                assert all(value not in public for value in (
                    'checkpoint_assignments', 'checkpoint-person', 'checkpoint-session',
                    '_checkpoint_recovery', '_scoped_cover_key', '_scoped_cover_policy',
                    '_advisory_catalogue_slot', '_candidate_preparation_key', 'candidate_digest'))
            continued = h.command('coordinator', 'job.continue',
                {'minutes': 10, 'reason': 'Continue the confirmed schedule'}, job_id)['job']
            assert continued['status'] == 'queued'
            with transaction(engine) as db:
                row = db.get(m.Job, continued['id'])
                assert row.resume_state and row.resume_checkpoint['checkpoint_assignments'] == state['checkpoint_assignments']
                assert row.input_snapshot['continuation']['from_job_id'] == job_id
        else:
            assert detail['outcome'] == result['status'] == 'needs_more_time'
            assert not result.get('checkpointed') and not result.get('validation')
            assert not result.get('additions') and not result.get('removals')


@pytest.mark.parametrize('status', ['failed', 'cancelled'])
def test_checkpointed_failed_or_cancelled_run_can_continue_without_changing_options(budget_h, status):
    h = budget_h
    _, job = pooled_start(h, {'search_minutes': 5, 'target_score': 90})
    engine = h.app.state.engine
    claim = retry_write(engine, worker.claim_job)
    candidate = {'status': 'candidate_with_gaps', 'checkpointed': True,
                 'algorithm_version': claim['input']['compiler_version'],
                 'input_fingerprint': claim['input_fingerprint'], 'additions': [], 'removals': [],
                 'checkpoint_assignments': []}
    state = {'key': worker.generation_preparation_key(claim['input']), 'hint': [], 'has_solution': True,
             'checkpoint_assignments': [], 'result': candidate}
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.status, row.completed_at = status, m.now()
        row.result = candidate
    continued = h.command('coordinator', 'job.continue',
                          {'reason': 'Continue the saved checkpoint'}, job['id'])
    assert continued['job']['status'] == 'queued'
    assert continued['job']['effective_options']['target_score'] == 90
    with transaction(engine) as db:
        current = db.get(m.Job, continued['job']['id'])
        assert current.resume_checkpoint is not None
        assert current.input_snapshot['continuation']['from_job_id'] == job['id']


@pytest.mark.parametrize('status', ['candidate_feasible', 'candidate_with_gaps', 'requirements_conflict',
    'invalid_inputs', 'unsupported_rules', 'unsupported_size', 'model_invalid', 'translation_error', 'cancelled', None])
def test_continue_still_refuses_other_result_statuses(budget_h, status):
    h = budget_h
    _, job = pooled_start(h)
    exhausted(h, job)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.result = {'status': status}
    reply = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Refuse a non-continuable outcome'},
                      job['id'], status=409)
    assert reply['error']['code'] == 'JOB_STATE'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Job, job['id']).result == {'status': status}
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'job.continue'))


@pytest.mark.parametrize('change,code', [('stale', None), ('limit', 'SEARCH_MINUTES_LIMIT'),
                                      ('compiler', 'STALE_SCHEDULER'), ('role', 'FORBIDDEN')])
def test_unknown_time_limit_preserves_continuation_safety_gates(budget_h, change, code):
    h = budget_h
    workspace, job = pooled_start(h)
    exhausted(h, job)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.result = {'status': 'unknown_time_limit', 'algorithm_version': row.input_snapshot['compiler_version']}
        if change == 'stale':
            db.get(m.Workspace, workspace['id']).content_revision += 1
        elif change == 'compiler':
            row.input_snapshot = {**row.input_snapshot, 'compiler_version': 'stale-compiler'}
    reply = h.command('staff' if change == 'role' else 'coordinator', 'job.continue',
        {'minutes': 61 if change == 'limit' else 10, 'reason': 'Retain the existing safety checks'},
        job['id'], status=422 if change == 'limit' else 403 if change == 'role' else 409 if code else 200)
    if code:
        assert reply['error']['code'] == code
    else:
        assert reply['job']['input_fingerprint'] == job['input_fingerprint']

"""Job history keeps metadata reads independent of the stored scheduling input size."""
import gc
import re
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import event, insert, select

from apps.api import models as m
from tests.test_approval_completeness import JOB_BLOB_LOAD, assert_projection_cost
from apps.api.db import transaction
from apps.api.serialization import job_record
from packages.domain.solver_rules import COMPILER_VERSION
from tests.scheduler_departments import department
from tests.test_autoschedule_budget_api import budget_h  # noqa: F401
from tests.test_performance_budget import python_budget


def test_result_stale_classifies_obsolete_version_without_current_fingerprint():
    from apps.api.services.job_reads import result_stale

    job = SimpleNamespace(input_fingerprint='frozen')
    current = {'input_snapshot': {'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION},
               'result': {'algorithm_version': COMPILER_VERSION}}
    obsolete = {'input_snapshot': {'generation_engine': 'cp_sat', 'compiler_version': 'obsolete'},
                'result': {'algorithm_version': COMPILER_VERSION}}
    deferred = {'input_snapshot': {'generation_engine': 'cp_sat', 'compiler_version': 'obsolete',
                                   '_deferred_generation': True},
                'result': {'algorithm_version': COMPILER_VERSION}}

    assert result_stale(job, obsolete, None, None, input_fingerprint='frozen') is True
    assert result_stale(job, current, None, None, input_fingerprint='frozen') is None
    assert result_stale(job, deferred, None, None, input_fingerprint='frozen') is None
    assert result_stale(job, current, 'changed', None, input_fingerprint='frozen') is True


@pytest.mark.parametrize('snapshot,result,recheckable', [
    ({'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION},
     {'algorithm_version': COMPILER_VERSION}, True),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'obsolete'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION},
     {'algorithm_version': 'obsolete'}, False),
    ({'planning_group_id': 'group-without-retained-population'}, {}, False),
    ({'generation_scope': 'selected', 'generation_scope_source': 'current'},
     {'generation_scope': 'selected', 'generation_scope_source': 'current'}, True),
    ({'generation_scope': 'selected', 'generation_scope_source': 'obsolete'},
     {'generation_scope': 'selected', 'generation_scope_source': 'obsolete'}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-56'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-57'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-58'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-59'}, {}, False),
    ({}, {'algorithm_version': 'bounded-greedy-46'}, False),
    ({}, {'algorithm_version': 'bounded-greedy-47'}, False),
    ({}, {'algorithm_version': 'bounded-greedy-48'}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-60'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-61'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-62'}, {}, False),
    ({}, {'algorithm_version': 'bounded-greedy-49'}, False),
    ({}, {'algorithm_version': 'bounded-greedy-50'}, False),
    ({}, {'algorithm_version': 'bounded-greedy-51'}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-63'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-64'}, {}, False),
    ({}, {'algorithm_version': 'bounded-greedy-52'}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-69'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-74'}, {}, False),
    ({'generation_engine': 'cp_sat', 'compiler_version': 'cp-sat-75'}, {}, False),
    ({}, {'algorithm_version': 'bounded-greedy-53'}, False),
])
def test_history_recheckability_uses_retained_scheduler_evidence(snapshot, result, recheckable):
    from apps.api.services.jobs import application_recheckable
    assert application_recheckable(snapshot, result, 'current') is recheckable


def job_history(h, jobs=12):
    data, _ = department(h, 29, people=163, days=28, rules='none', leave_rate=0, clinics=14)
    data['shifts'] = data['shifts'][:768]
    people = list(data['people'])
    additions = []
    for index, shift in enumerate(data['shifts']):
        shift['participants'] = [{
            'id': f'proposal-{index}-{slot}', 'person_id': people[(index * 3 + slot) % len(people)],
            'start': shift['start'], 'end': shift['end'], 'participation': 'full',
            'overtime': False, 'team_lead': slot == 0,
        } for slot in range(3)]
        additions.extend({'shift_id': shift['id'], 'participant': person} for person in shift['participants'])
    data.update(generation_engine='cp_sat', generation_options={'mode': 'fill_gaps'}, compiler_version='scale-test',
                diagnostic_proposal=False)
    rows = []
    for index in range(jobs):
        kind, snapshot = 'generation', data
        if index < 3:
            snapshot = {key: value for key, value in data.items() if key not in (
                'generation_engine', 'generation_options', 'compiler_version', 'diagnostic_proposal')}
            kind = ('generation', 'validation', 'feasibility')[index]
            if kind == 'feasibility':
                snapshot = {**snapshot, 'bindings': [{'policy_id': 'synthetic-policy', 'temporary_change': {'maximum': 5}}]}
        elif index == 3:
            snapshot = {**data, 'generation_engine': None, 'generation_options': None, 'compiler_version': None,
                        'diagnostic_proposal': None}
        rows.append({
            'id': f'scale-history-{index:02}', 'department_id': h.seed['department_id'],
            'workspace_id': data['workspace']['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': kind, 'status': 'succeeded', 'input_fingerprint': data['fingerprint'],
            'input_snapshot': snapshot, 'result': {'status': 'candidate_feasible', 'additions': additions, 'removals': []},
        })
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), rows)
    assert len(data['people']) == 163 and len(data['shifts']) == 768 and len(additions) == 2304
    return data


def job_history_measurement(h):
    data = job_history(h)
    h.client('coordinator')
    gc.collect()
    reference_started, reference_cpu = time.perf_counter(), time.process_time()
    with transaction(h.app.state.engine) as db:
        expected = []
        seen = set()
        for row in db.scalars(select(m.Job).where(m.Job.department_id == h.seed['department_id'])
                              .order_by(m.Job.created_at.desc(), m.Job.seq.desc()).limit(100)):
            value = job_record(row, include_result=False)
            if row.kind == 'generation':
                # The synthetic compiler is obsolete and cannot be reconciled by Apply;
                # historical fixtures without retained metadata remain unknown.
                stale = True if row.input_snapshot.get('generation_engine') == 'cp_sat' else None
                if stale:
                    assert row.input_snapshot['compiler_version'] != COMPILER_VERSION
                # The newest generation is unknown; older same-workspace runs are fail-closed superseded.
                value.update(result_stale=stale,
                             currency='superseded' if row.workspace_id in seen else 'unknown')
                seen.add(row.workspace_id)
            expected.append(value)
    print(f'Job history full-input reference: {time.perf_counter() - reference_started:.3f}s wall / '
          f'{time.process_time() - reference_cpu:.3f}s CPU')
    statements = []

    def sql(_connection, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    # Keep collection of previous fixtures/full-snapshot reference reads outside this request's timing.
    gc.collect()
    event.listen(h.app.state.engine, 'before_cursor_execute', sql)
    began, cpu = time.perf_counter(), time.process_time()
    try:
        response = h.get('coordinator', '/api/jobs?workspace_id=' + data['workspace']['id'])
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', sql)
    elapsed, cpu_elapsed = time.perf_counter() - began, time.process_time() - cpu
    print(f'Job history: {elapsed:.3f}s wall / {cpu_elapsed:.3f}s CPU / {len(statements)} SQL statements '
          '/ 12 runs at 163 people, 768 sessions, 2304 assignments')
    return response, expected, statements, elapsed, cpu_elapsed


@pytest.fixture(scope='module')
def job_history_scale(scale_harness):
    return job_history_measurement(scale_harness('h'))


@pytest.fixture(scope='module')
def job_history_postgres_scale(scale_harness):
    return job_history_measurement(scale_harness('pg'))


def assert_job_history(result):
    response, expected, statements, _, _ = result
    assert response['jobs'] == expected
    job_reads = [sql for sql in statements if 'FROM jobs' in sql]
    assert len(job_reads) <= 2  # measured 2 on the 200 path: one stamp and one page statement
    assert_projection_cost(job_reads)
    # Only the page can inspect source visibility. No raw payload crosses the boundary.
    assert sum(bool(re.search(r'jobs\.result\b', sql)) for sql in job_reads) == 1
    assert not any((JOB_BLOB_LOAD.search(sql) or re.search(r'jobs\.input_snapshot\b', sql)) for sql in job_reads)


def test_job_history_does_not_read_full_scheduling_inputs(job_history_scale):
    assert_job_history(job_history_scale)


@pytest.mark.cpu_budget
def test_job_history_does_not_read_full_scheduling_inputs_cpu_budget(job_history_scale):
    _, expected, _, _, cpu_elapsed = job_history_scale
    # Bound client decoding separately from shared database/scheduling delays.
    budget = python_budget(len(expected) / 12)
    assert cpu_elapsed < budget


@pytest.mark.wall_benchmark
def test_job_history_does_not_read_full_scheduling_inputs_wall_benchmark(job_history_scale):
    _, expected, _, elapsed, _ = job_history_scale
    budget = python_budget(len(expected) / 12)
    assert elapsed < budget * 4


@pytest.mark.postgres
def test_job_history_postgres(job_history_postgres_scale):
    assert_job_history(job_history_postgres_scale)


@pytest.mark.postgres
@pytest.mark.cpu_budget
def test_job_history_postgres_cpu_budget(job_history_postgres_scale):
    _, expected, _, _, cpu_elapsed = job_history_postgres_scale
    budget = python_budget(len(expected) / 12)
    assert cpu_elapsed < budget


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_job_history_postgres_wall_benchmark(job_history_postgres_scale):
    _, expected, _, elapsed, _ = job_history_postgres_scale
    budget = python_budget(len(expected) / 12)
    assert elapsed < budget * 4


@pytest.mark.parametrize("component,version", [
    ("validator", "manual-core-65"), ("validator", "manual-core-66"),
    ("validator", "manual-core-67"), ("validator", "manual-core-68"),
    ("validator", "manual-core-69"), ("validator", "manual-core-70"), ("validator", "manual-core-71"),
    ("fairness", "fairness-v12"), ("fairness", "fairness-v13"), ("score", "score-v13"),
    ("validator", "manual-core-72"), ("fairness", "fairness-v14"), ("score", "score-v14"),
    ("validator", "manual-core-73"), ("validator", "manual-core-74"),
])
def test_old_overtime_toolchain_invalidates_retained_job(component, version):
    from apps.api.services.jobs import application_recheckable
    from packages.domain.input_manifest import digest, toolchain

    previous = {**toolchain(None), component: version}
    snapshot = {"input_manifest": {"components": {"toolchain": digest(previous)}}}
    assert not application_recheckable(snapshot, {})


def _frozen_toolchain(component=None, version=None):
    from apps.api.settings import quota_policy_limit
    from packages.domain.input_manifest import digest, toolchain
    tools = toolchain(quota_policy_limit())
    if component:
        tools = {**tools, component: version}
    return {"input_manifest": {"components": {"toolchain": digest(tools)}}, "quota_policy_limit": quota_policy_limit()}


def test_current_toolchain_keeps_retained_job_recheckable():
    # Positive control for test_old_overtime_toolchain_invalidates_retained_job.
    from apps.api.services.jobs import application_recheckable
    assert application_recheckable(_frozen_toolchain(), {})


@pytest.mark.parametrize("component,version", [
    ("score", "score-v13"), ("score", "score-v14"), ("fairness", "fairness-v12"), ("fairness", "fairness-v13"),
    ("fairness", "fairness-v14"), ("validator", "manual-core-72"), ("validator", "manual-core-73"), (None, None),
])
def test_apply_refuses_a_proposal_frozen_by_an_earlier_engine_with_the_current_compiler(component, version):
    from apps.api.services.jobs import application_toolchain_current, application_toolchain_error
    snapshot = _frozen_toolchain(component, version)
    job = SimpleNamespace(input_snapshot=snapshot, result={})
    if component is None:
        assert application_toolchain_error(job) is None
        assert application_toolchain_current(job, snapshot=snapshot, result={})
    else:
        assert application_toolchain_error(job) == "The scheduler changed; generate a fresh proposal before applying"
        assert not application_toolchain_current(job, snapshot=snapshot, result={})


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_history_status_and_detail_use_the_same_attempt_and_engine_evidence(budget_h, monkeypatch):
    from apps.api.serialization import JOB_RESULT_VISIBILITY
    from apps.api.services.job_reads import job_event_focus, legacy_generation_results, status_metadata
    from apps.worker.main import process_one
    from packages.domain import fairness
    from tests.test_writer_preparation import job_columns_read

    h = budget_h
    engine = h.app.state.engine
    workspace = h.shift(h.workspace(), people=[])['workspace']

    def queue():
        return h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                         revision=workspace['revision'])['job']['id']

    def reads(job_id, currency, stale, fingerprint):
        loads, metadata = [], []
        stop = job_columns_read(engine, loads, metadata_reads=metadata)
        try:
            history = h.get('coordinator', '/api/jobs?workspace_id=' + workspace['id'])['jobs']
            listed = next(row for row in history if row['id'] == job_id)
            assert metadata
            metadata.clear()
            status = h.get('coordinator', '/api/jobs/' + job_id + '/status')['job']
            assert not metadata
            detail = h.get('coordinator', '/api/jobs/' + job_id)['job']
            assert metadata
        finally:
            stop()
        assert not loads
        assert {(row['currency'], row['result_stale'], row['input_fingerprint']) for row in (listed, status, detail)} == {
            (currency, stale, fingerprint)}

    job_id = queue()
    reads(job_id, 'preparing', None, None)
    assert process_one(engine, settings=h.settings)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'candidate_feasible'
        retained = job.read_metadata
        frozen = retained['input_snapshot']
        assert not frozen.get('generation_scope') and frozen['compiler_version'] == COMPILER_VERSION
        assert status_metadata(db, job_id, version=(job.revision, job.attempts + 1))['input_fingerprint'] is None
        assert status_metadata(db, job_id, version=(job.revision + 1, job.attempts))['result'] is None
        assert job_event_focus(db, job) == job.input_snapshot['focus_ids'] != []
        for revision, attempts in ((job.revision, job.attempts + 1), (job.revision + 1, job.attempts)):
            assert job_event_focus(db, SimpleNamespace(id=job.id, revision=revision, attempts=attempts)) == []
    fingerprint = job.input_snapshot['fingerprint']
    assert fingerprint and fingerprint == job.input_fingerprint
    reads(job_id, 'current', False, fingerprint)
    for malformed in ([], ['bad input'], None):
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).read_metadata = {**retained, 'input_snapshot': malformed}
        reads(job_id, 'unknown', None, None)
    with transaction(engine, write=True) as db:
        db.get(m.Job, job_id).read_metadata = {**retained, 'input_fingerprint': None}
    reads(job_id, 'unknown', None, None)
    with transaction(engine, write=True) as db:
        db.get(m.Job, job_id).read_metadata = retained
    with monkeypatch.context() as changed:
        changed.setattr(fairness, 'VERSION', fairness.VERSION + '-next')
        assert h.detail(workspace)['current_fingerprint'] != job.input_fingerprint
        reads(job_id, 'unknown', True, fingerprint)
    assert h.detail(workspace)['current_fingerprint'] == job.input_fingerprint

    # Damage just the retained evidence, leaving the authoritative fingerprint unchanged.
    bare = {k: v for k, v in frozen.items() if k not in ('input_manifest', 'generation_manifest')}
    saved = frozen['input_manifest']['components']['toolchain']
    # A frozen legacy row has no proof on either side and no projected fingerprint key.
    legacy_result = {k: v for k, v in retained['result'].items() if k != 'generation_manifest'}
    legacy = {k: v for k, v in retained.items() if k not in ('input_fingerprint', JOB_RESULT_VISIBILITY)}
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        original = row.input_snapshot
        legacy_input = {k: v for k, v in original.items() if k not in ('input_manifest', 'generation_manifest')}
        assert legacy_input['fingerprint'] == fingerprint and not legacy_input.get('_deferred_generation')
        db.execute(m.Job.__table__.update().where(m.Job.id == job_id).values(
            input_snapshot=legacy_input, read_metadata={**legacy, 'input_snapshot': bare, 'result': legacy_result}))
    reads(job_id, 'current', False, fingerprint)
    with transaction(engine, write=True) as db:
        row = db.get(m.Job, job_id)
        # Only the matching legacy attempt permits the original public result through.
        assert legacy_generation_results(db, [(job_id, row.revision, row.attempts)]) == {}
        for revision, attempts in ((row.revision, row.attempts + 1), (row.revision + 1, row.attempts)):
            assert legacy_generation_results(db, [(job_id, revision, attempts)]) == {job_id: None}
        db.execute(m.Job.__table__.update().where(m.Job.id == job_id).values(
            input_snapshot=original, read_metadata=retained))

    # The current digest cannot override a different launch, including the result-side copy alone.
    for key in ('input_snapshot', 'result'):
        part = retained[key]
        launch = part['generation_manifest']
        for field in ('toolchain', 'build_digest'):
            conflict = {**launch, 'generation': {**launch['generation'], field: '0' * 64}}
            with transaction(engine, write=True) as db:
                db.get(m.Job, job_id).read_metadata = {**retained, key: {**part, 'generation_manifest': conflict}}
            reads(job_id, 'unknown', True, fingerprint)
    for fields in ({}, {'input_manifest': None}, {'input_manifest': {'components': ['toolchain']}},
                   {'input_manifest': {'components': {'toolchain': saved + 'x' * 10000}}},
                   {'generation_manifest': {'generation': None}},
                   {'generation_manifest': {'generation': {'build_digest': 'retained'}}},
                   {'generation_manifest': frozen['generation_manifest']}):
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).read_metadata = {**retained, 'input_snapshot': {**bare, **fields}}
        reads(job_id, 'unknown', True, fingerprint)
    newer = queue()
    reads(newer, 'preparing', None, None)
    reads(job_id, 'superseded', True, fingerprint)

"""Retained generation evidence reads across both storage formats."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
import re
from threading import Event, Lock, local
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from sqlalchemy import event, func, insert, inspect, null, select, update
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from apps.api import db as database, models as m
from apps.api.db import make_engine, retry_write, transaction
from apps.api.serialization import (CANDIDATE_EVIDENCE_REF, CANDIDATE_EVIDENCE_VERSION, JOB_GENERATION_CURRENCY,
                                   job_result_projection)
from apps.api.services.generation_resume import checkpoint_belongs, proposal_digest, requeue_conflicted_generation
from apps.worker import main as worker
from apps.worker.generation_preparation import candidate_evidence_for_followup
from apps.worker.main import claim_job, claim_pending, finish_job
from migrations import safety
from packages.contracts.schemas import GENERATION_SEARCH_FINISHED_STAGES
from packages.domain.input_manifest import digest
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from scripts import manage
from . import once_a_minute
from .clock_support import freeze_clock
from .conftest import postgres_database
from .test_autosched_reuse_p0 import followup
from .test_autoschedule_budget_worker import expire, generation_job, native_checkpoint
from fastapi.testclient import TestClient
from .test_solver_diagnostic_continuation import shortfall
from .test_template_scheduler_audit import use_cp_sat
from .unit_seed import (
    PgTemplatePool,
    SqliteScenarioPool,
    _apply_cookies,
    _snapshot_cookies,
    fast_shift,
    fast_workspace,
    restore_scenario,
)


def _base_setup(h):
    for role in ('coordinator', 'admin', 'approver', 'staff'):
        h.client(role)


@pytest.fixture(scope='module')
def _evidence_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('job-candidate-evidence'), template_path, seed,
                              base_setup=_base_setup)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope='module')
def _evidence_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_base_setup)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def pg(_evidence_pg_pool):
    with _evidence_pg_pool.test_harness() as harness:
        yield harness


@pytest.fixture
def h(_evidence_sqlite_pool):
    harness = _evidence_sqlite_pool.prepare_test()
    orig_app, orig_settings = harness._app, harness._settings
    try:
        yield harness
    finally:
        if harness._app is not orig_app or harness._settings is not orig_settings:
            for client in list(harness._clients.values()):
                client.close()
            harness._clients.clear()
            harness._app = orig_app
            harness._settings = orig_settings


def _rebind_clients(h):
    saved = {role: _snapshot_cookies(client) for role, client in h.clients.items()}
    for client in list(h.clients.values()):
        client.close()
    h.clients.clear()
    for role, saved_cookies in saved.items():
        client = TestClient(h.app, base_url=h.settings.public_origin)
        client.headers['origin'] = h.settings.public_origin
        _apply_cookies(client, saved_cookies)
        h.clients[role] = client


def _use_cp_sat(h):
    use_cp_sat(h)
    _rebind_clients(h)


@pytest.fixture
def cp_sat_engine(request):
    from apps.api.main import create_app
    callspec = getattr(request.node, 'callspec', None)
    harness_name = getattr(callspec, 'params', {}).get('backend', 'h')
    if harness_name not in {'h', 'pg'}:
        harness_name = 'h'
    harness = request.getfixturevalue(harness_name)
    harness.settings = replace(harness.settings, generation_engine='cp_sat')
    harness.app = create_app(harness.settings, engine=harness.app.state.engine)
    _rebind_clients(harness)
    return harness


def _build_generation_job(h):
    from packages.domain.solver_rules import COMPILER_VERSION
    workspace = fast_workspace(h)
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'], hydrate_validation=False)['job']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, job['id'])
        row.input_snapshot = {**row.input_snapshot, 'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION}
        row.search_control = {'minutes': 5, 'stop': False}
    return job['id']


def _cached_generation_job(h):
    return restore_scenario(h, 'generation_job', _build_generation_job)


@pytest.fixture(params=['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)])
def migration_url(request, tmp_path):
    if request.param == 'sqlite':
        yield 'sqlite:///' + str(tmp_path / 'evidence.db')
    else:
        with postgres_database(request.getfixturevalue('postgres_worker_url'), 'rota_test_' + uuid4().hex) as url:
            yield url


def test_candidate_evidence_migration_is_additive(migration_url):
    evidence_migration = safety.VERSIONS / '0151_job_candidate_evidence.py'
    feasibility_migration = safety.VERSIONS / '0152_feasibility_results.py'
    assert safety.classification(evidence_migration) == 'additive'
    assert safety.classification(feasibility_migration) == 'additive'
    evidence, feasibility = safety.revision(evidence_migration), safety.revision(feasibility_migration)

    def pending_through_feasibility():
        pending = manage.check_migrations(migration_url)
        return pending[:pending.index(feasibility) + 1]

    assert pending_through_feasibility()[-2:] == [evidence, feasibility]
    config = manage.alembic_config(migration_url)
    command.upgrade(config, '0148_bulk_analyze')
    assert pending_through_feasibility() == ['0150_person_inactive_from', evidence, feasibility]
    command.upgrade(config, '0150_person_inactive_from')
    engine = make_engine(migration_url)
    try:
        before = set(inspect(engine).get_table_names())
        command.upgrade(config, evidence)
        schema = inspect(engine)
        assert set(schema.get_table_names()) - before == {'job_candidate_evidence'}
        assert before <= set(schema.get_table_names())
        assert schema.get_pk_constraint('job_candidate_evidence')['constrained_columns'] == ['job_id', 'ordinal']
        [index] = schema.get_indexes('job_candidate_evidence')
        assert index['column_names'] == ['job_id', 'shift_id', 'ordinal']
        [owner] = schema.get_foreign_keys('job_candidate_evidence')
        assert owner['constrained_columns'] == ['job_id'] and owner['referred_table'] == 'jobs'
        with engine.connect() as connection:
            assert not connection.execute(select(m.JobCandidateEvidence)).first()
        before = set(schema.get_table_names())
        command.upgrade(config, feasibility)
        schema = inspect(engine)
        assert set(schema.get_table_names()) == before | {'job_feasibility_results'}
        assert schema.get_pk_constraint('job_feasibility_results')['constrained_columns'] == ['job_id', 'attempt']
        [owner] = schema.get_foreign_keys('job_feasibility_results')
        assert owner['constrained_columns'] == ['job_id'] and owner['referred_table'] == 'jobs'
        with engine.connect() as connection:
            assert not connection.execute(select(m.JobFeasibilityResult)).first()
    finally:
        engine.dispose()


def attach_evidence(db, job, rows, *, stored=True):
    reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(rows), 'digest': digest(rows)}
    job.result = {key: value for key, value in job.result.items() if key != 'candidate_evidence'}
    job.result = {**job.result, CANDIDATE_EVIDENCE_REF: reference}
    job.result_summary = job_result_projection(job.kind, {**job.result, 'candidate_evidence': rows})
    if stored:
        db.add_all(m.JobCandidateEvidence(job_id=job.id, ordinal=index,
            shift_id=row.get('shift_id'), payload=row) for index, row in enumerate(rows))


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_evidence_formats_return_the_same_pages_and_permissions(request, backend):
    h = request.getfixturevalue(backend)
    workspace = fast_workspace(h)
    rows = [{'person_id': str(index), 'shift_id': 'clinic' if index % 2 else 'other',
             'exclusions': [{'code': 'RESTRICTION'}, {'code': 'RESTRICTION'}] if index % 3 else []}
            for index in range(11)]
    with transaction(h.app.state.engine, write=True) as db:
        for identifier in ('inline-evidence', 'external-evidence', 'missing-evidence'):
            job = m.Job(id=identifier, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                input_fingerprint='frozen', input_snapshot={}, result={'status': 'requirements_conflict',
                                                                       'candidate_evidence': rows})
            db.add(job)
            db.flush()
            if identifier != 'inline-evidence':
                attach_evidence(db, job, rows, stored=identifier == 'external-evidence')
    inline, external = ('/api/jobs/' + name for name in ('inline-evidence', 'external-evidence'))
    with transaction(h.app.state.engine, write=True) as db:
        # A later result update must preserve the retained evidence projection.
        job = db.get(m.Job, 'external-evidence')
        job.result = {**job.result, 'score': None}
    for suffix in ('', '?full=true'):
        for url in (inline, external):
            result = h.get('coordinator', url + suffix)['job']['result']
            assert result['candidate_evidence_count'] == len(rows)
            assert 'candidate_evidence' not in result and CANDIDATE_EVIDENCE_REF not in result
    for query, matching in (('offset=2&limit=3', rows), ('shift_id=clinic&offset=2&limit=3', rows[1::2]),
                            ('shift_id=absent&offset=2&limit=3', [])):
        old, new = (h.get('coordinator', path + '/evidence?' + query) for path in (inline, external))
        # The same pages in both formats; each run keeps its own identity (issue 3851 binds pages to their result).
        run_keys = {'job_id', 'identity', 'proposal_identity'}
        assert {key: value for key, value in old.items() if key not in run_keys} == {
            key: value for key, value in new.items() if key not in run_keys}
        assert new['candidates'] == matching[2:5] and new['total'] == len(matching)
    for role in ('staff', 'approver'):
        h.get(role, external + '/evidence', status=403)
    problem = h.get('coordinator', '/api/jobs/missing-evidence/evidence', status=404)
    assert problem['error']['code'] == 'EVIDENCE_NOT_FOUND'


@pytest.mark.postgres
@pytest.mark.parametrize('storage', ['inline', 'external', 'legacy'])
@pytest.mark.parametrize('changed', ['attempts', 'revision'])
def test_page_refuses_a_new_attempt_between_scope_and_evidence_reads(pg, monkeypatch, storage, changed):
    from apps.api.services import job_reads

    h = pg
    engine = h.app.state.engine
    workspace = fast_workspace(h)
    old, new = ([{'person_id': prefix + str(i), 'shift_id': shift, 'exclusions': []}
                 for i, shift in enumerate(('clinic', 'other', 'clinic'))] for prefix in ('old', 'new'))
    with transaction(engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='first', input_snapshot={'fingerprint': 'first', 'generation_engine': 'legacy'},
                    result={'status': 'candidate_feasible', 'candidate_evidence': old})
        db.add(job)
        db.flush()
        job_id = job.id
        if storage == 'external':
            attach_evidence(db, job, old)
        elif storage == 'legacy':
            db.execute(update(m.Job.__table__).where(m.Job.id == job_id).values(read_metadata=null()))
    path = f'/api/jobs/{job_id}/evidence?shift_id=clinic&offset=1&limit=1'
    first = h.get('coordinator', path)
    assert first['candidates'] == old[2:] and first['total'] == 2
    assert first['input_fingerprint'] == (None if storage == 'legacy' else 'first')
    page = job_reads.evidence_page

    def replace_between_reads(reader, scoped_job, **kwargs):
        assert scoped_job.input_fingerprint == 'first' and 'result' in inspect(scoped_job).unloaded
        with transaction(engine, write=True) as writer:
            current = writer.get(m.Job, job_id)
            setattr(current, changed, getattr(current, changed) + 1)
            current.input_snapshot = {**current.input_snapshot, 'fingerprint': 'second'}
            current.input_fingerprint = 'second'
            current.result = {'status': 'candidate_feasible', 'candidate_evidence': new}
            if storage == 'external':
                writer.execute(m.JobCandidateEvidence.__table__.delete().where(m.JobCandidateEvidence.job_id == job_id))
                attach_evidence(writer, current, new)
        return page(reader, scoped_job, **kwargs)

    with monkeypatch.context() as transition:
        transition.setattr(job_reads, 'evidence_page', replace_between_reads)
        refused = h.get('coordinator', path, status=409)
        assert refused['error']['code'] == 'EVIDENCE_CHANGED' and 'candidates' not in refused
    latest = h.get('coordinator', path)
    assert latest['input_fingerprint'] == 'second'
    assert latest['candidates'] == new[2:] and latest['total'] == 2 and not latest['has_more']


@pytest.mark.parametrize('external', [False, True])
def test_followup_refuses_malformed_exclusions_even_with_a_matching_digest(followup, external):
    engine, claim, rows = followup
    damaged = [{**rows[0], 'exclusions': [None]}]
    m.JobCandidateEvidence.__table__.create(engine)
    with Session(engine) as db, db.begin():
        job = db.get(m.Job, 'strict')
        if external:
            attach_evidence(db, job, damaged)
            assert job.result[CANDIDATE_EVIDENCE_REF]['digest'] == digest(damaged)
        else:
            job.result = {**job.result, 'candidate_evidence': damaged}
    assert candidate_evidence_for_followup(engine, claim) is None


def test_followup_reuses_exact_evidence_in_both_formats(followup):
    engine, claim, rows = followup
    assert candidate_evidence_for_followup(engine, claim) == rows
    m.JobCandidateEvidence.__table__.create(engine)
    with Session(engine) as db, db.begin():
        attach_evidence(db, db.get(m.Job, 'strict'), rows)
    assert candidate_evidence_for_followup(engine, claim) == rows
    with Session(engine) as db, db.begin():
        row = db.get(m.JobCandidateEvidence, ('strict', 0))
        row.payload = {**row.payload, 'exclusions': []}
    assert candidate_evidence_for_followup(engine, claim) is None


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_completion_binds_evidence_under_its_lease(request, backend):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    claim = claim_pending(engine)
    rows = [{'shift_id': 'clinic', 'person_id': 'selected', 'exclusions': []},
            {'shift_id': 'clinic', 'person_id': 'unavailable', 'exclusions': [{'code': 'UNAVAILABLE'}]}]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    stored = select(m.JobCandidateEvidence.payload).where(m.JobCandidateEvidence.job_id == job_id).order_by(
        m.JobCandidateEvidence.ordinal)
    assert not retry_write(engine, lambda db: finish_job(db, {**claim, 'attempt': claim['attempt'] + 1}, proposal, None))
    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'running'
        assert not db.scalars(stored).all()
    assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
    assert not retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and 'candidate_evidence' not in job.result
        reference = {'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(rows), 'digest': digest(rows)}
        assert job.result[CANDIDATE_EVIDENCE_REF] == reference
        manifest = job.input_snapshot['generation_manifest']['result']
        assert manifest[CANDIDATE_EVIDENCE_REF] == reference and manifest['hash'] == digest(job.result)
        assert list(db.scalars(stored)) == rows
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence?shift_id=clinic')
    assert page['candidates'] == rows and page['total'] == 2 and page['eligible'] == 1


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_replaces_clash_evidence_on_second_finish(request, backend):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    first_claim = retry_write(engine, claim_job)
    first_rows = [{'shift_id': 'clinic', 'person_id': person, 'exclusions': []}
                  for person in ('first', 'second')]
    clash = {'status': 'requirements_conflict', 'input_fingerprint': first_claim['input_fingerprint'],
             'candidate_evidence': first_rows}
    assert retry_write(engine, lambda db: finish_job(db, first_claim, clash, None))

    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'requirements_conflict'
        snapshot = {**job.input_snapshot, 'diagnostic_proposal': True}
        snapshot.pop('generation_manifest')
        requeue_conflicted_generation(job, snapshot, job.search_control, prepared=None, checkpoint=None)
    second_claim = retry_write(engine, claim_job)
    assert second_claim['id'] == first_claim['id'] and second_claim['attempt'] > first_claim['attempt']
    evidence = m.JobCandidateEvidence
    stored = select(evidence.payload).where(evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine) as db:
        assert db.scalars(stored).all() == first_rows

    second_rows = [{'shift_id': 'clinic', 'person_id': 'replacement', 'exclusions': []}]
    result = {'status': 'candidate_with_gaps', 'input_fingerprint': second_claim['input_fingerprint'],
              'diagnostic_proposal': True, 'additions': [], 'removals': [], 'candidate_evidence': second_rows}
    assert retry_write(engine, lambda db: finish_job(db, second_claim, result, None))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.error_code is None
        assert db.scalars(stored).all() == second_rows
        assert job.result[CANDIDATE_EVIDENCE_REF] == {
            'version': CANDIDATE_EVIDENCE_VERSION, 'count': len(second_rows), 'digest': digest(second_rows)}
    page = h.get('coordinator', f'/api/jobs/{job_id}/evidence')
    assert page['total'] == len(second_rows) and page['candidates'] == second_rows


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_replacing_clash_evidence_preserves_other_runs(request, backend):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    first_claim = retry_write(engine, claim_job)
    clash_rows = [{'shift_id': 'clinic', 'person_id': 'clash-candidate', 'exclusions': []}]
    clash = {'status': 'requirements_conflict', 'input_fingerprint': first_claim['input_fingerprint'],
             'candidate_evidence': clash_rows}
    assert retry_write(engine, lambda db: finish_job(db, first_claim, clash, None))

    other_rows = [{'shift_id': 'clinic', 'person_id': 'other-candidate', 'exclusions': []}]
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'requirements_conflict'
        other = m.Job(department_id=job.department_id, workspace_id=job.workspace_id,
                      requested_by=job.requested_by, kind='generation', status='succeeded',
                      created_at=job.created_at - timedelta(microseconds=1), supersedes=[],
                      input_fingerprint=job.input_fingerprint, input_snapshot={},
                      result={'status': 'requirements_conflict'})
        db.add(other)
        db.flush()
        attach_evidence(db, other, other_rows)
        other_id = other.id
        other_reference = other.result[CANDIDATE_EVIDENCE_REF]
        snapshot = {**job.input_snapshot, 'diagnostic_proposal': True}
        snapshot.pop('generation_manifest')
        requeue_conflicted_generation(job, snapshot, job.search_control, prepared=None, checkpoint=None)

    claim = retry_write(engine, claim_job)
    assert claim['id'] == job_id
    replacement = [{'shift_id': 'clinic', 'person_id': 'replacement', 'exclusions': []}]
    result = {'status': 'candidate_with_gaps', 'input_fingerprint': claim['input_fingerprint'],
              'diagnostic_proposal': True, 'additions': [], 'removals': [], 'candidate_evidence': replacement}
    prepared = worker.prepare_generation_finish(engine, claim, result, None, progress=None, error_detail=None)
    assert prepared is not None
    evidence = m.JobCandidateEvidence
    stored = select(evidence.ordinal, evidence.shift_id, evidence.payload)
    with transaction(engine) as db:
        assert db.execute(stored.where(evidence.job_id == job_id)).all() == [(0, 'clinic', clash_rows[0])]
    assert retry_write(engine, lambda db: finish_job(db, {**claim, '_generation_finish': prepared}, result, None))

    with transaction(engine) as db:
        assert db.get(m.Job, job_id).status == 'succeeded'
        assert db.get(m.Job, other_id).result[CANDIDATE_EVIDENCE_REF] == other_reference
        assert db.execute(stored.where(evidence.job_id == other_id)).all() == [(0, 'clinic', other_rows[0])]
        assert db.execute(stored.where(evidence.job_id == job_id)).all() == [(0, 'clinic', replacement[0])]


def _build_abnormal_clash_continuation(h):
    _use_cp_sat(h)
    engine = h.app.state.engine
    workspace_id = shortfall(h, quota=True)['workspace']['id']
    workspace = h.detail(workspace_id)['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace_id, 'kind': 'generation'},
                       revision=workspace['revision'], hydrate_validation=False)['job']['id']
    assert worker.process_one(engine, settings=h.settings)
    evidence = m.JobCandidateEvidence
    stored = select(evidence.payload).where(evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        assert job.result['status'] == 'requirements_conflict'
        clash_result = job.result
        clash_rows = db.scalars(stored).all()
        assert len(clash_rows) == clash_result[CANDIDATE_EVIDENCE_REF]['count'] > 0
        other = m.Job(department_id=job.department_id, workspace_id=workspace_id, requested_by=job.requested_by,
                      kind='generation', status='succeeded', created_at=job.created_at - timedelta(microseconds=1),
                      input_fingerprint=job.input_fingerprint, input_snapshot={}, result={'status': 'requirements_conflict'})
        db.add(other)
        db.flush()
        attach_evidence(db, other, clash_rows)
        other_id = other.id
        foreign_org = m.Organisation(name='Second synthetic organisation')
        db.add(foreign_org)
        db.flush()
        foreign_department = m.Department(organisation_id=foreign_org.id, name='Second synthetic department')
        db.add(foreign_department)
        db.flush()
        foreign_workspace = m.Workspace(
            department_id=foreign_department.id, name='Second synthetic rota', created_by=job.requested_by,
            last_edited_by=job.requested_by, starts_on=m.now().date(), ends_on=m.now().date() + timedelta(days=1))
        db.add(foreign_workspace)
        db.flush()
        foreign_job = m.Job(department_id=foreign_department.id, workspace_id=foreign_workspace.id,
                            requested_by=job.requested_by, kind='generation', status='failed',
                            input_fingerprint='frozen', input_snapshot={}, search_control={'attempts_before_requeue': 1})
        db.add(foreign_job)
        db.flush()
        foreign_id = foreign_job.id
        foreign_row = {'shift_id': 'other-duty', 'person_id': 'other-candidate', 'exclusions': []}
        db.add(evidence(job_id=foreign_id, ordinal=0, shift_id='other-duty', payload=foreign_row))
    return job_id, clash_result, clash_rows, other_id, foreign_id, foreign_row


@pytest.mark.parametrize('exit_path, status, error', [
    ('error', 'failed', 'RuntimeError'),
    ('cancel_queued', 'cancelled', None),
    ('cancel_running', 'cancelled', None),
    ('cancel_referenced', 'cancelled', None),
    ('revoke_queued', 'failed', 'ACCESS_REVOKED'),
    ('revoke_running', 'failed', 'ACCESS_REVOKED'),
    ('lease_exhausted', 'failed', 'WORKER_ATTEMPTS_USED'),
])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_abnormal_clash_continuation_preserves_only_referenced_evidence(request, backend, exit_path, status, error):
    h = request.getfixturevalue(backend)
    job_id, clash_result, clash_rows, other_id, foreign_id, foreign_row = restore_scenario(
        h, 'abnormal_clash_continuation', _build_abnormal_clash_continuation)
    _use_cp_sat(h)
    engine = h.app.state.engine
    evidence = m.JobCandidateEvidence
    stored = select(evidence.payload).where(evidence.job_id == job_id).order_by(evidence.ordinal)

    continued = h.command('coordinator', 'job.continue', {'reason': 'Continue with flagged requirements'}, job_id)['job']
    assert continued['id'] == job_id and continued['result'] is None
    with transaction(engine) as db:
        assert db.scalars(stored).all() == clash_rows

    if exit_path in {'cancel_running', 'cancel_referenced', 'revoke_running', 'lease_exhausted'}:
        claim = claim_pending(engine)
        assert claim['id'] == job_id
    if exit_path.startswith('cancel'):
        if exit_path == 'cancel_referenced':
            with transaction(engine, write=True) as db:
                db.get(m.Job, job_id).result = clash_result
        cancelled = h.command('coordinator', 'job.cancel', {
            'reason': 'Cancel the continued run', 'only_if_queued': exit_path == 'cancel_queued',
        }, job_id)['job']
        assert cancelled['status'] == 'cancelled'
    elif exit_path.startswith('revoke'):
        with transaction(engine, write=True) as db:
            db.get(m.Identity, continued['requested_by']).disabled = True
        if exit_path == 'revoke_running':
            prepared = worker.prepare_generation_finish(engine, claim, None, None, progress=None, error_detail=None)
            assert retry_write(engine, lambda db: finish_job(db, {**claim, '_generation_finish': prepared}, None, None))
        else:
            assert retry_write(engine, claim_job) is None
    elif exit_path == 'lease_exhausted':
        for _ in range(2):
            retry_write(engine, lambda db: expire(db, job_id))
            claim = claim_pending(engine)
            assert claim['id'] == job_id
            with transaction(engine) as db:
                assert db.scalars(stored).all() == clash_rows
        retry_write(engine, lambda db: expire(db, job_id))
        assert claim_pending(engine) is None
    else:
        def fail(*args, **kwargs):
            raise RuntimeError('Synthetic solver failure')

        assert worker.process_one(engine, scheduler=fail, settings=h.settings)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code) == (status, error)
        assert db.get(m.Job, other_id).result[CANDIDATE_EVIDENCE_REF] == clash_result[CANDIDATE_EVIDENCE_REF]
        other_evidence = select(evidence.payload).where(evidence.job_id == other_id).order_by(evidence.ordinal)
        assert db.scalars(other_evidence).all() == clash_rows
        assert db.get(evidence, (foreign_id, 0)).payload == foreign_row
        if exit_path == 'cancel_referenced':
            assert job.result[CANDIDATE_EVIDENCE_REF] == clash_result[CANDIDATE_EVIDENCE_REF]
            assert db.scalars(stored).all() == clash_rows
        else:
            assert CANDIDATE_EVIDENCE_REF not in (job.result or {})
            assert not db.scalars(stored).all()


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_worker_evidence_matches_insert_and_rolls_back(request, backend):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    rows = [
        {'shift_id': 'clinic', 'person_id': 'first', 'exclusions': []},
        {'shift_id': None, 'person_id': 'second', 'exclusions': [{'code': 'UNAVAILABLE',
                                                               'detail': 'line\n\t\\ "\u2603"'}]},
        {'person_id': 'third', 'exclusions': [], 'eligible': False},
        {'shift_id': '', 'person_id': 'fourth', 'exclusions': []},
        {'shift_id': 'line\rbreak', 'person_id': 'fifth', 'exclusions': []},
    ]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    evidence = m.JobCandidateEvidence
    stored = select(evidence.ordinal, evidence.shift_id, evidence.payload).where(
        evidence.job_id == job_id).order_by(evidence.ordinal)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        before = job.result, job.input_snapshot
        with db.begin_nested() as reference_write:
            db.connection().execute(insert(evidence.__table__), [
                {'job_id': job_id, 'ordinal': index, 'shift_id': row.get('shift_id'), 'payload': row}
                for index, row in enumerate(rows)])
            reference = db.execute(stored).all()
            reference_write.rollback()

    evidence_inserts = []

    def observe_insert(_connection, _cursor, statement, _parameters, _context, _executemany):
        if statement.startswith('INSERT INTO job_candidate_evidence '):
            evidence_inserts.append(statement)

    def fail_after_finish(db):
        assert finish_job(db, claim, proposal, None)
        db.flush()
        assert db.get(m.Job, job_id).status == 'succeeded'
        assert db.execute(stored).all() == reference
        raise RuntimeError('forced completion failure')

    once_a_minute.listen(engine, observe_insert)
    try:
        with pytest.raises(RuntimeError, match='forced completion failure'):
            retry_write(engine, fail_after_finish)
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'running' and job.completed_at is None
            assert (job.result, job.input_snapshot) == before
            assert db.execute(stored).all() == []

        assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            actual = db.execute(stored).all()
            assert actual == reference
            assert actual == [(index, row.get('shift_id'), row) for index, row in enumerate(rows)]
            expected_digest = digest([row.payload for row in reference])
            assert job.result[CANDIDATE_EVIDENCE_REF]['digest'] == expected_digest
            assert job.input_snapshot['generation_manifest']['result'][CANDIDATE_EVIDENCE_REF]['digest'] == expected_digest
    finally:
        once_a_minute.remove(engine, observe_insert)
    assert len(evidence_inserts) == (2 if backend == 'h' else 0)


def test_job_list_reports_stored_candidate_evidence_count(h):
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    rows = [{'shift_id': 'clinic', 'person_id': str(index), 'exclusions': []} for index in range(2)]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}
    assert retry_write(engine, lambda db: finish_job(db, claim, proposal, None))

    evidence = m.JobCandidateEvidence
    with transaction(engine) as db:
        stored_count = db.scalar(select(func.count()).select_from(evidence).where(evidence.job_id == job_id))
    listed = next(job for job in h.get('coordinator', '/api/jobs')['jobs'] if job['id'] == job_id)
    assert listed['result']['candidate_evidence_count'] == stored_count == len(rows)


@pytest.mark.parametrize('recover_checkpoint', [True, False], ids=['prepared', 'direct'])
def test_generation_finish_checks_saved_binding_only_for_recovery(monkeypatch, recover_checkpoint):
    from apps.api import workspace_baselines
    from apps.worker import generation_evidence
    from packages.domain.solver_rules import COMPILER_VERSION

    snapshot = {'generation_engine': 'cp_sat', 'compiler_version': COMPILER_VERSION,
                'fingerprint': 'frozen', 'generation_session_ids': ['one']}
    preparation_key = worker.generation_preparation_key
    key = preparation_key(snapshot)
    assert key is not None
    claim = {'input_fingerprint': 'frozen', 'generation_preparation_key': key, 'resume_days': 1}
    saved = {'status': 'candidate_feasible', 'input_fingerprint': 'frozen', 'score_completed': False}
    checked = []

    def counted(inputs):
        checked.append(inputs)
        return preparation_key(inputs)

    monkeypatch.setattr(worker, 'generation_preparation_key', counted)
    monkeypatch.setattr(workspace_baselines, 'verify_generation_snapshot', lambda *_: object())
    monkeypatch.setattr(generation_evidence, 'generation_manifest', lambda *args, **kwargs: {})
    db = SimpleNamespace(get=lambda *_: None)

    def finish(incoming, *, inputs=snapshot, prior=saved):
        job = m.Job(kind='generation', input_fingerprint='frozen', input_snapshot=inputs,
                    result=prior, read_metadata={'_candidate_preparation_key': key})
        values, _, _, _ = worker.prepare_generation_result(
            db, job, claim, incoming, None, (None, True, False), progress=None,
            error_detail=None, recover_checkpoint=recover_checkpoint)
        assert values['status'] == 'succeeded'
        return values['result']

    incoming = {**saved, 'score_completed': True}
    assert finish(incoming) == incoming
    assert checked == []
    assert finish({'status': 'cancelled'}) == {'status': 'cancelled'}
    assert checked == []

    # A translation failure can use the staged recovery only through its matching marker.
    failure = {'status': 'translation_error'}
    assert finish(failure, prior={**saved, worker.GENERATION_RECOVERY_MARKER: failure['status']}) == saved
    assert checked == [snapshot]
    terminal = {'status': 'unknown_time_limit'}
    assert finish(terminal) == saved
    assert checked == [snapshot, snapshot]

    # A changed selection must fail both marker and timeout recovery with a single fresh check.
    marked = {**saved, worker.GENERATION_RECOVERY_MARKER: terminal['status']}
    changed = {**snapshot, 'generation_session_ids': ['two']}
    assert finish(terminal, prior=marked, inputs=changed) == terminal
    assert checked == [snapshot, snapshot, changed]


@pytest.fixture
def department_generation_finish(scale_harness, monkeypatch):
    from apps.api import serialization
    from apps.worker import generation_evidence
    from packages.domain import cp_sat
    from tests.test_backend_scale import scale_department

    pg = scale_harness('pg')
    workspace, data, _, _ = scale_department(pg, assigned=False)
    other = pg.workspace('Independent draft', start='2026-12-06', end='2026-12-13')
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        for job in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            job.status = 'cancelled'
    selected = min(data['focus_ids'])
    job_id = pg.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                        'session_ids': [selected]},
                        revision=workspace['revision'])['job']['id']
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.input_snapshot = {**job.input_snapshot, 'generation_engine': 'cp_sat'}
    rows = [{'shift_id': sid, 'person_id': pid, 'exclusions': [{'code': 'UNAVAILABLE'}]}
            for sid in sorted(data['focus_ids'])[:512] for pid in sorted(data['people'])[:150]]
    assert len(rows) == 512 * 150

    storing_evidence, resume_evidence, storing_candidate, saved_meanwhile = Event(), Event(), Event(), Event()
    preparing_finish, resume_finish, held = Event(), Event(), local()
    writer_work, prepared_work, finish_prepared_work = [], {}, {}
    finish_reads, timings, saves, evidence_phases = [], [], [], []

    @contextmanager
    def tracked(engine, write=False, **options):
        previous = getattr(held, 'phase', None)
        context = options.get('context', {}) if write else {}
        phase = context.get('job_phase')
        timed = phase or ('shift.create' if context.get('command_kind') == 'shift.create' else None)
        try:
            with transaction(engine, write, **options) as db:
                started = perf_counter()
                if timed:
                    @event.listens_for(db, 'after_commit')
                    def committed(session):
                        if not session.in_nested_transaction():
                            timings.append((timed, options.get('serialize', True), perf_counter() - started))
                held.phase = phase
                yield db
        finally:
            held.phase = previous

    def count_work(target, name):
        original = getattr(target, name)
        prepared_work[name] = 0
        finish_prepared_work[name] = 0

        def counted(*args, **kwargs):
            if getattr(held, 'phase', None):
                writer_work.append((held.phase, name))
            else:
                prepared_work[name] += 1
                if getattr(held, 'preparing_finish', False):
                    finish_prepared_work[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, counted)

    prepare_finish = worker.prepare_generation_finish

    def tracked_prepare_finish(*args, **kwargs):
        previous = getattr(held, 'preparing_finish', False)
        held.preparing_finish = True
        try:
            return prepare_finish(*args, **kwargs)
        finally:
            held.preparing_finish = previous

    manifest = generation_evidence.generation_manifest

    def pause_manifest(*args, **kwargs):
        preparing_finish.set()
        assert resume_finish.wait(30)
        return manifest(*args, **kwargs)

    def reads(connection, _cursor, statement, _parameters, _context, _many):
        if getattr(held, 'phase', None) == 'finish' and statement.lstrip().startswith('SELECT'):
            finish_reads.append(statement)

    store_portion, persist_candidate = generation_evidence.store_evidence_portion, worker.persist_generation_candidate
    store_candidate, insert_evidence = worker.store_generation_candidate, generation_evidence._insert_evidence
    search, generate, dumps = cp_sat._search, cp_sat.generate, worker.json.dumps

    def pause_evidence(*args, start, **kwargs):
        written = store_portion(*args, start=start, **kwargs)
        if not start:  # its rows are written; its transaction stays open for a save, which must not need to wait for its end
            storing_evidence.set()
            resume_evidence.wait(60)
        return written

    def written_evidence(*args):
        evidence_phases.append(getattr(held, 'phase', None))
        return insert_evidence(*args)

    def candidate_write(*args, **kwargs):
        if getattr(held, 'phase', None) == 'stage_candidate':
            storing_candidate.set()
        return store_candidate(*args, **kwargs)

    def persisted_candidate(engine, claim, result, **kwargs):
        assert persist_candidate(engine, claim, result, **kwargs)
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            assert job.status == 'running' and 'candidate_evidence' not in job.result
            assert job.result[CANDIDATE_EVIDENCE_REF]['count'] == len(rows)
            assert job.result_summary['evidence']['candidate_evidence']['all']['total'] == len(rows)
        # The worker is another process than the API: here its computing would take the interpreter from the save.
        assert saved_meanwhile.wait(60)
        return True

    def search_with_evidence(*args, **kwargs):
        result = search(*args, **kwargs)
        result['candidate_evidence'] = rows
        return result

    def native(snapshot, *args, checkpoint=None, **kwargs):
        if checkpoint is None:
            return generate(snapshot, *args, **kwargs)
        return generate(snapshot, *args, deterministic=True, checkpoint=checkpoint, **kwargs)

    def inspect_json(value, *args, **kwargs):
        if getattr(held, 'phase', None) and isinstance(value, dict) and (
                {'additions', 'validation'} <= value.keys() or 'candidate_evidence' in value
                or 'hint' in value or 'shifts' in value or value.get('encoding') == 'gzip'):
            writer_work.append((held.phase, 'json.dumps'))
        return dumps(value, *args, **kwargs)

    def save(start, end):
        nonlocal other
        payload = {'workspace_id': other['id'], 'assignment_type_id': pg.seed['type'],
                   'location_id': pg.seed['locations'][0], 'service_ids': [pg.seed['services'][0]],
                   'start': start, 'end': end, 'participants': [], 'attributes': {},
                   'override_reason': 'Synthetic assignment for independent validation'}
        started = perf_counter()
        saved = pg.command('coordinator', 'shift.create', payload, revision=other['revision'],
                           hydrate_validation=False)['workspace']
        committed = perf_counter()
        other = pg.detail(saved['id'])['workspace']
        hydrated = perf_counter()
        assert other['id'] == saved['id'] and other['revision'] == saved['revision']
        saves.append({'command': committed - started, 'followup_read': hydrated - committed, 'total': hydrated - started})

    monkeypatch.setattr(database, 'transaction', tracked)
    monkeypatch.setattr(worker, 'GENERATION_HEARTBEAT_SECONDS', .05)
    for limit in ('EVIDENCE_PORTION_SECONDS', 'EVIDENCE_SECONDS'):
        monkeypatch.setattr(worker, limit, 600)  # the first portion waits for a whole save
    monkeypatch.setattr(generation_evidence, 'store_evidence_portion', pause_evidence)
    monkeypatch.setattr(generation_evidence, '_insert_evidence', written_evidence)
    monkeypatch.setattr(worker, 'store_generation_candidate', candidate_write)
    monkeypatch.setattr(worker, 'persist_generation_candidate', persisted_candidate)
    monkeypatch.setattr(worker.json, 'dumps', inspect_json)
    monkeypatch.setattr(cp_sat, '_search', search_with_evidence)
    monkeypatch.setattr(cp_sat, 'generate', native)
    monkeypatch.setattr(worker, 'prepare_generation_finish', tracked_prepare_finish)
    monkeypatch.setattr(generation_evidence, 'generation_manifest', pause_manifest)
    count_work(worker, 'prepare_candidate_write')
    count_work(worker, 'encoded_job_json')
    count_work(worker, 'generation_preparation_key')
    count_work(generation_evidence, 'generation_manifest')
    count_work(generation_evidence, 'prepare_evidence_rows')
    count_work(worker, 'review_allocation_quality')
    count_work(generation_evidence, 'job_result_projection')
    count_work(serialization, 'refresh_job_result_projection')
    once_a_minute.listen(engine, reads)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            run = pool.submit(worker.process_one, engine, settings=replace(pg.settings, generation_engine='cp_sat'))
            try:
                # The lease is renewed all the time, so each save meets the locks in their real order.
                assert storing_evidence.wait(30)
                save('2026-12-06T08:00:00+03:00', '2026-12-06T12:00:00+03:00')
                resume_evidence.set()
                assert storing_candidate.wait(60)
                save('2026-12-06T14:00:00+03:00', '2026-12-06T18:00:00+03:00')
                saved_meanwhile.set()
                assert preparing_finish.wait(30)
                save('2026-12-07T08:00:00+03:00', '2026-12-07T12:00:00+03:00')
            finally:
                resume_evidence.set()
                saved_meanwhile.set()
                resume_finish.set()
            assert run.result(timeout=60)
    finally:
        once_a_minute.remove(engine, reads)

    print('Shared writer hold seconds by phase:', {phase: max(seconds for name, shared, seconds in timings
          if name == phase and shared) for phase, shared, _ in timings if shared},
          'candidate row write seconds:', [seconds for _, shared, seconds in timings if not shared],
          'save journey seconds:', saves)
    # Most of the result's size is written before the finish, which holds the writer every save needs.
    assert evidence_phases == ['stage_evidence'] * -(-len(rows) // generation_evidence.PORTION)
    return (engine, job_id, len(rows), writer_work, prepared_work, finish_prepared_work,
            finish_reads, timings, saves)


@pytest.mark.postgres
def test_department_generation_finish_prepares_before_the_writer(department_generation_finish):
    (engine, job_id, evidence_count, writer_work, prepared_work, finish_prepared_work,
     finish_reads, timings, saves) = department_generation_finish
    assert writer_work == []
    assert all(count > 0 for count in prepared_work.values()), prepared_work
    for name in ('prepare_evidence_rows', 'review_allocation_quality', 'generation_manifest',
                 'refresh_job_result_projection', 'encoded_job_json'):
        assert finish_prepared_work[name] > 0, (name, finish_prepared_work)
    assert finish_prepared_work['generation_preparation_key'] == 0
    assert len(saves) == 3
    # The lease heartbeat commits independently of the explicit flush.
    assert {(phase, shared) for phase, shared, _ in timings} - {('checkpoint', True)} == {
        ('heartbeat', False), ('stage_evidence', False), ('stage_candidate', False), ('finish', True), ('shift.create', True)}
    # Count writer phases only; durations stay in the wall benchmark below.
    phases = [phase for phase, _, _ in timings]
    assert phases.count('shift.create') >= len(saves)
    assert phases.index('shift.create') < phases.index('stage_evidence')  # saved while a portion was being written
    assert 0 < len(finish_reads) <= 12
    assert not any(re.search(r'jobs\.(?:input_snapshot|result)\b|FROM workspace_baselines', sql)
                                    for sql in finish_reads)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
        assert job.result[CANDIDATE_EVIDENCE_REF]['count'] == evidence_count
        assert db.scalar(select(func.count()).select_from(m.JobCandidateEvidence).where(
            m.JobCandidateEvidence.job_id == job_id)) == evidence_count


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_department_generation_writer_and_concurrent_save_budgets(department_generation_finish):
    *_, timings, saves = department_generation_finish
    assert max(save['command'] for save in saves) < 5
    assert max(seconds for _, shared, seconds in timings if shared) < 5


def _build_role_scoped_generation(h):
    from .test_generation_population import create, scope

    workspace = fast_shift(h, fast_workspace(h), people=[])['workspace']
    return create(h, workspace, scope('roles', 'staff'))['id']


def role_scoped_generation(h):
    return restore_scenario(h, 'role_scoped_generation', _build_role_scoped_generation)


def scoped_proposal(snapshot):
    assert snapshot['generation_scope'] and snapshot['generation_role_bindings']
    return {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
            'additions': [], 'removals': [], 'validation': worker.evaluate(snapshot)}


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_scoped_candidate_writers_do_not_read_frozen_input(cp_sat_engine, backend, monkeypatch):
    from packages.domain import cp_sat

    h = cp_sat_engine
    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    reads = {'stage_candidate': [], 'checkpoint': []}

    def observe(connection, _cursor, statement, *_args):
        phase = connection.info.get('rota_write', {}).get('context', {}).get('job_phase')
        if phase in reads and statement.lstrip().startswith('SELECT'):
            reads[phase].append(statement)

    def solve(snapshot, *, checkpoint, **_kwargs):
        proposal = scoped_proposal(snapshot)
        checkpoint({'key': 'candidate', 'result': proposal, 'has_solution': True})
        return proposal

    # Drain the pending incumbent through the explicit checkpoint writer after candidate staging.
    inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
    monkeypatch.setattr(cp_sat, 'generate', solve)
    once_a_minute.listen(engine, observe)
    try:
        assert worker.process_one(engine, settings=h.settings)
    finally:
        once_a_minute.remove(engine, observe)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
    for statements in reads.values():
        assert any('SELECT identities.person_id, role_bindings.role' in sql for sql in statements)
    assert {phase: [sql for sql in statements if re.search(r'jobs\.input_snapshot\b', sql)]
            for phase, statements in reads.items()} == {'stage_candidate': [], 'checkpoint': []}
    assert JOB_GENERATION_CURRENCY not in worker.json.dumps(h.get('coordinator', f'/api/jobs/{job_id}?full=true'))


@pytest.mark.parametrize('engine_name', ['legacy', 'cp_sat'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_unscoped_candidate_writers_are_stamped_and_do_not_read_frozen_input(request, backend, engine_name,
                                                                            monkeypatch):
    from packages.domain import cp_sat

    # Every real request freezes an engine, so an unscoped job is stamped without scope or role bindings.
    h = request.getfixturevalue('cp_sat_engine' if engine_name == 'cp_sat' else backend)
    workspace = fast_shift(h, fast_workspace(h), people=[])['workspace']
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                       revision=workspace['revision'], hydrate_validation=False)['job']['id']
    engine = h.app.state.engine
    native = engine_name == 'cp_sat'
    reads = {'stage_candidate': [], **({'checkpoint': []} if native else {})}

    def observe(connection, _cursor, statement, *_args):
        phase = connection.info.get('rota_write', {}).get('context', {}).get('job_phase')
        if phase in reads and statement.lstrip().startswith('SELECT'):
            reads[phase].append(statement)

    def proposal(snapshot):
        assert snapshot['generation_engine'] == engine_name
        assert 'generation_scope' not in snapshot and 'generation_role_bindings' not in snapshot
        return {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                'additions': [], 'removals': [], 'validation': worker.evaluate(snapshot)}

    def solve(snapshot, *, checkpoint, **_kwargs):
        result = proposal(snapshot)
        checkpoint({'key': 'candidate', 'result': result, 'has_solution': True})
        return result

    if native:
        # Drain the pending incumbent through the explicit checkpoint writer after candidate staging.
        inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
        monkeypatch.setattr(worker, 'threading',
                            SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
        monkeypatch.setattr(cp_sat, 'generate', solve)
    once_a_minute.listen(engine, observe)
    try:
        assert worker.process_one(engine, settings=h.settings,
                                  scheduler=None if native else lambda snapshot, **_: proposal(snapshot))
    finally:
        once_a_minute.remove(engine, observe)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and worker.validated_proposal(job.result, job.input_fingerprint)
        assert job.read_metadata[JOB_GENERATION_CURRENCY] == digest({})
    assert all(reads.values())
    assert {phase: [sql for sql in statements if re.search(r'jobs\.input_snapshot\b', sql)]
            for phase, statements in reads.items()} == {phase: [] for phase in reads}
    assert JOB_GENERATION_CURRENCY not in worker.json.dumps(h.get('coordinator', f'/api/jobs/{job_id}?full=true'))


@pytest.mark.parametrize('change', ['requester', 'role_binding', 'rebound', 'build', 'attempt', 'fingerprint'])
def test_scoped_candidate_writers_refuse_changed_authority_or_lease(h, monkeypatch, change):
    from apps.api.snapshots import generation_role_bindings

    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    persist = worker.persist_generation_candidate
    writes = []

    def change_then_write(engine, claim, proposal, **kwargs):
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            if change == 'requester':
                db.get(m.Identity, job.requested_by).disabled = True
            elif change in {'role_binding', 'rebound'}:
                binding = db.scalar(select(m.RoleBinding).where(
                    m.RoleBinding.department_id == job.department_id, m.RoleBinding.role == 'staff',
                    m.RoleBinding.identity_id == h.seed['identities']['staff']))
                binding.revoked = True
                if change == 'rebound':
                    # A replacement can share the base fingerprint while binding a different set of roles.
                    bindings = generation_role_bindings(db, db.get(m.Workspace, job.workspace_id))
                    assert bindings != claim['input']['generation_role_bindings']
                    job.input_snapshot = {**job.input_snapshot, 'generation_role_bindings': bindings}
            elif change == 'build':
                monkeypatch.setattr(worker.proof_identity, 'identity', lambda: {'source_digest': 'different-build'})
            elif change == 'attempt':
                job.attempts += 1
            else:
                job.input_fingerprint = 'different-input'
        staged = persist(engine, claim, proposal, **kwargs)
        checkpointed = retry_write(engine, lambda db: worker.checkpoint_job(
            db, claim, {'key': 'candidate', 'has_solution': True, 'result': proposal}))
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            writes.append((staged, checkpointed, job.result, job.resume_state, job.resume_checkpoint))
        return staged

    monkeypatch.setattr(worker, 'persist_generation_candidate', change_then_write)
    assert worker.process_one(engine, settings=h.settings, scheduler=lambda snapshot, **_: scoped_proposal(snapshot))
    assert writes == [(False, False, None, None, None)]


def test_an_unconfirmed_staged_candidate_is_never_reported_failed_or_written_again(h, monkeypatch, caplog):
    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    store, do_commit = worker.store_generation_candidate, engine.dialect.do_commit
    staged, finishes, armed = [], [], local()

    def stage(job, *args, **kwargs):
        staged.append(True)
        armed.lost = True  # this staging's COMMIT is the one whose reply is lost
        return store(job, *args, **kwargs)

    def commit_then_lose_the_reply(dbapi_connection):
        do_commit(dbapi_connection)  # the database applied the staged candidate
        if getattr(armed, 'lost', False):
            armed.lost = False
            raise database.DatabaseReplyLost()

    monkeypatch.setattr(worker, 'store_generation_candidate', stage)
    monkeypatch.setattr(worker, 'finish_job', lambda *args, **kwargs: finishes.append(True))
    monkeypatch.setattr(engine.dialect, 'do_commit', commit_then_lose_the_reply)
    with caplog.at_level('INFO'):
        assert worker.process_one(engine, settings=h.settings,
                                  scheduler=lambda snapshot, **_: scoped_proposal(snapshot))
    messages = [record.getMessage() for record in caplog.records]
    # The saved candidate is neither replaced by a failure receipt nor staged again; lease recovery reads it.
    assert staged == [True] and finishes == []
    assert 'job_failed' not in messages and 'job_finished' not in messages, messages
    with transaction(engine) as db:
        row = db.get(m.Job, job_id)
        assert row.status == 'running' and row.error_code is None
        assert row.result['status'] == 'candidate_with_gaps'


def test_scoped_candidate_writers_support_legacy_metadata_without_preparation(h):
    job_id = role_scoped_generation(h)
    engine = h.app.state.engine
    claim = claim_pending(engine)
    assert claim['id'] == job_id and worker.prepare_deferred_generation(engine, claim, h.settings)
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.read_metadata = {key: value for key, value in job.read_metadata.items() if key != JOB_GENERATION_CURRENCY}
    proposal = scoped_proposal(claim['input'])
    assert retry_write(engine, lambda db: worker.checkpoint_job(
        db, claim, {'key': 'candidate', 'has_solution': True, 'result': proposal}))
    assert worker.persist_generation_candidate(engine, claim, proposal)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'running' and job.result == proposal
        assert job.resume_state and job.resume_checkpoint['key'] == 'candidate'
        assert 'result' not in job.resume_checkpoint


def _repaired_generation(h, monkeypatch, *, scored, spoil=lambda state: state):
    """A run whose repaired proposal meets a pending checkpoint that still carries the solver's older schedule."""
    from packages.domain import cp_sat, generation
    from .test_greedy_required_cover import minimum_repair_world

    data, short, _, _ = minimum_repair_world(h)
    workspace = h.detail(data['workspace']['id'])['workspace']
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        for queued in db.scalars(select(m.Job).where(m.Job.status == 'queued')):
            queued.status = 'cancelled'
    job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation',
                       'generation_options': {'diagnostic_seconds': 5}}, revision=workspace['revision'])['job']['id']
    previous = {'from_job_id': 'previous-run', 'previous_search_seconds': 12}
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.input_snapshot = {**job.input_snapshot, 'generation_engine': 'cp_sat', 'continuation': previous}

    original_generate, original_search = cp_sat.generate, cp_sat._search
    callbacks = []
    before_repair = None

    def interrupted_search(snapshot, budget, workers, control, *args, **kwargs):
        nonlocal before_repair
        if '_minimum_repair_people' in snapshot:
            return original_search(snapshot, budget, workers, control, *args, **kwargs)
        control.search_spent = 2
        control.mark_stop('time_limit')
        checked = worker.evaluate(snapshot)
        before_repair = {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                         'validation': checked, 'additions': [], 'removals': [],
                         'unmet_requirements': generation.unmet_requirements(checked), 'score_completed': scored}
        return dict(before_repair)

    def native(snapshot, *args, checkpoint=None, **kwargs):
        if checkpoint is None:
            return original_generate(snapshot, *args, **kwargs)

        def receive(state):
            if state.get('result'):
                # The solver now emits the repaired result. Replay the older, validated candidate instead.
                candidate = {key: value for key, value in state['result'].items() if key != 'minimum_repair'}
                candidate.update(before_repair)
                state = spoil({**state, 'result': candidate})
                callbacks.append(candidate)
            checkpoint(state)

        return original_generate(snapshot, *args, deterministic=True, checkpoint=receive, **kwargs)

    def stored():
        with transaction(engine) as db:
            job = db.get(m.Job, job_id)
            return SimpleNamespace(status=job.status, attempts=job.attempts, result=job.result, checkpoint=job.resume_checkpoint,
                                   state=job.resume_state)

    def repaired(result):
        return (result['minimum_repair']['added'] == 1 and result['validation'] != callbacks[0]['validation']
                and {value['participant']['person_id'] for value in result['additions']} == {short})

    # Keep the callback pending until the completion path drains it. The PostgreSQL scale
    # test separately exercises a live monitor consuming the full callback.
    inactive_monitor = SimpleNamespace(start=lambda: None, join=lambda: None)
    monkeypatch.setattr(worker, 'threading', SimpleNamespace(Event=Event, Lock=Lock, Thread=lambda **_: inactive_monitor))
    monkeypatch.setattr(cp_sat, '_search', interrupted_search)
    monkeypatch.setattr(cp_sat, 'generate', native)
    settings = replace(h.settings, generation_engine='cp_sat')
    return SimpleNamespace(engine=engine, job_id=job_id, previous=previous, callbacks=callbacks, stored=stored,
                           repaired=repaired, run=lambda: worker.process_one(engine, settings=settings))


class Killed(BaseException):
    """The worker's process ends here; no handler runs."""


# A scored proposal is stored in one write, so nothing comes 'after' a second one.
@pytest.mark.parametrize('point, scored', [pytest.param(point, scored, id=f"{point}-{'scored' if scored else 'unscored'}")
                                           for point in ('before', 'between', 'after', 'lease_lost')
                                           for scored in (True, False) if (point, scored) != ('after', True)])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_native_checkpoint_cannot_replace_repaired_candidate_before_lease_recovery(request, backend, monkeypatch, point, scored):
    """A worker stores a proposal and its solver checkpoint. Wherever it is interrupted, another worker delivers the
    repaired and checked schedule: never the solver's older one, never a mixture of the two."""
    case = _repaired_generation(request.getfixturevalue(backend), monkeypatch, scored=scored)
    write, writes, recovering = worker.retry_write, [], []

    def interrupt(engine, operation, **kwargs):
        watched = (kwargs.get('context', {}).get('job_phase') in {'checkpoint', 'stage_candidate'}
                   and case.callbacks and not recovering)
        if watched and point == 'before':
            raise Killed()
        stored = write(engine, operation, **kwargs)
        if watched:
            writes.append(kwargs['context']['job_phase'])
            if len(writes) == {'between': 1, 'after': 2}.get(point):
                raise Killed()
            if point == 'lease_lost' and len(writes) == 1:
                recovering.append(True)
                write(engine, lambda db: expire(db, case.job_id))
                monkeypatch.setattr(worker, 'WORKER_ID', 'synthetic-other-worker')
                assert worker.claim_pending(engine) is None
        return stored

    monkeypatch.setattr(worker, 'retry_write', interrupt)
    if point == 'lease_lost':
        case.run()
    else:
        with pytest.raises(Killed):
            case.run()
        left = case.stored()
        assert left.status == 'running' and case.callbacks[0]['additions'] == [] and 'continuation' not in case.callbacks[0]
        # A checkpoint of this search is never stored without the repaired proposal it belongs to.
        assert (point == 'before') == (left.result is None)
        if point != 'before':
            assert case.repaired(left.result)
            assert left.result['continuation'] == {**case.previous, 'search_seconds': 2, 'total_search_seconds': 14}
        # A stored proposal accepts no later checkpoint; without a score both arrive in one write.
        assert left.checkpoint['search_elapsed_seconds'] == (0 if scored or point == 'before' else 2)
        recovering.append(True)
        monkeypatch.setattr(worker, 'WORKER_ID', 'synthetic-other-worker')
        retry_write(case.engine, lambda db: expire(db, case.job_id))
        if point == 'before':
            assert case.run()  # nothing was stored, so the other worker starts again
        else:
            assert worker.claim_pending(case.engine) is None
            assert {**case.stored().result, 'resume_available': None} == {**left.result, 'resume_available': None}

    if scored and point in {'between', 'lease_lost'}:
        assert writes == ['stage_candidate']
    done = case.stored()
    assert done.status == 'succeeded' and case.repaired(done.result)
    assert done.attempts == (2 if point == 'before' else 1)
    # Only a schedule without a finished score keeps its checkpoint, for Continue.
    assert (done.checkpoint is None) == (done.state is None) == scored
    assert scored or checkpoint_belongs(done.checkpoint, done.result)


@pytest.mark.parametrize('older', [True, False], ids=['older_checkpoint', 'no_checkpoint'])
@pytest.mark.parametrize('failure', ['timeout', 'too_large', 'not_packable', 'damaged'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_an_unscored_schedule_never_stands_beside_the_checkpoint_of_another(request, backend, monkeypatch, failure, older):
    """When the joint write fails, the schedule still arrives, the older checkpoint goes and Continue is not offered."""
    spoil = {'not_packable': lambda state: {**state, 'hint': [object()]},
             'damaged': lambda state: {**state, 'strict_conflict': ['synthetic']}}.get(failure, lambda state: state)
    case = _repaired_generation(request.getfixturevalue(backend), monkeypatch, scored=False, spoil=spoil)
    write, review, alone, tried, prepared = worker.retry_write, worker.review_allocation_quality, [], [], []

    def reviewed(snapshot, result):
        """Runs after the search and before the joint write; the finish reviews once more."""
        if prepared:
            return review(snapshot, result)
        prepared.append(True)
        with transaction(case.engine, write=True) as db:
            job = db.get(m.Job, case.job_id)
            if older:
                assert job.resume_state
                job.resume_checkpoint = {**job.resume_checkpoint, 'hint': [1], 'has_solution': True,
                                         'proposal': proposal_digest(case.callbacks[0])}
            else:
                job.resume_state = job.resume_checkpoint = None
        return review(snapshot, result)

    def fail(engine, operation, **kwargs):
        phase = kwargs.get('context', {}).get('job_phase') if case.callbacks else None
        if phase == 'checkpoint':
            tried.append(phase)
            if failure == 'timeout':
                raise database.DatabaseWriteTimeout()
            if failure == 'too_large':
                raise DataError('synthetic', {}, Exception('string or blob too big'))
        stored = write(engine, operation, **kwargs)
        if phase == 'stage_candidate':
            alone.append(case.stored())
        return stored

    monkeypatch.setattr(worker, 'review_allocation_quality', reviewed)
    monkeypatch.setattr(worker, 'retry_write', fail)
    case.run()

    assert prepared and bool(tried) == (failure in {'timeout', 'too_large'})
    now, = alone
    done = case.stored()
    for row in (now, done):
        assert case.repaired(row.result) and row.result['score_completed'] is False
        assert row.checkpoint is None and row.state is None
        assert not row.result.get('resume_available')
    assert (now.status, done.status) == ('running', 'succeeded')


@pytest.mark.parametrize('change', ['cancel', 'revoke', 'archive', 'input', 'role_binding'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_generation_finish_rechecks_lease_and_authority(request, monkeypatch, change, backend):
    from apps.api.snapshots import generation_role_bindings

    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    prepare = worker.prepare_generation_finish
    preparations = []
    def change_after_prepare(*args, **kwargs):
        if change == 'role_binding' and not preparations:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id)
                bindings = generation_role_bindings(db, db.get(m.Workspace, job.workspace_id))
                assert bindings
                job.input_snapshot = {**job.input_snapshot, 'generation_role_bindings': bindings}
        plan = prepare(*args, **kwargs)
        preparations.append(plan[2][0]['error_code'])
        if len(preparations) == 1:
            with transaction(engine, write=True) as db:
                job = db.get(m.Job, job_id)
                if change == 'cancel':
                    job.status = 'cancelled'
                elif change == 'revoke':
                    db.get(m.Identity, job.requested_by).disabled = True
                elif change == 'archive':
                    db.get(m.Workspace, job.workspace_id).archived_at = m.now()
                elif change == 'role_binding':
                    binding = db.scalar(select(m.RoleBinding).where(
                        m.RoleBinding.department_id == job.department_id, m.RoleBinding.role == 'staff',
                        m.RoleBinding.identity_id == h.seed['identities']['staff']))
                    binding.revoked = True
                else:
                    job.input_fingerprint = 'different'
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', change_after_prepare)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda *_a, **_kw: {'status': 'requirements_conflict',
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    expected = {'cancel': None, 'revoke': 'ACCESS_REVOKED'}.get(change, 'STALE_INPUTS')
    assert preparations == ([None] if change == 'cancel' else [None, expected])
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == ('cancelled' if change == 'cancel' else 'failed')
        assert job.error_code == expected
        assert job.result is None
        assert not db.scalars(select(m.JobCandidateEvidence).where(m.JobCandidateEvidence.job_id == job_id)).all()


def test_generation_finish_does_not_promote_a_bare_checkpoint(h, monkeypatch):
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    evaluated = []
    original_evaluate = worker.evaluate

    def evaluate(data):
        evaluated.append(data)
        return original_evaluate(data)

    def solve(snapshot, **_):
        # A legacy incumbent lacks both validation and a binding to a saved model.
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            job.result = {'status': 'candidate_with_gaps', 'input_fingerprint': snapshot['fingerprint'],
                          'checkpointed': True, 'additions': [], 'removals': []}
        return {'status': 'unknown_time_limit'}

    monkeypatch.setattr(worker, 'evaluate', evaluate)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), scheduler=solve)
    assert evaluated == []
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.result['status'] == 'unknown_time_limit'
        assert not {'validation', 'additions', 'removals', 'checkpointed'} & job.result.keys()


def test_prepared_generation_finish_logs_a_baseline_refusal(h, monkeypatch, caplog):
    from apps.api import workspace_baselines
    from apps.api.errors import Problem

    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    private_detail = 'synthetic detail excluded from worker logs'

    def solve(*_args, **_kwargs):
        def reject_baseline(*_args):
            raise Problem(409, 'BASELINE_INVALID', private_detail)

        monkeypatch.setattr(workspace_baselines, 'verify_generation_snapshot', reject_baseline)
        return {'status': 'requirements_conflict'}

    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=solve)
    receipt, = [row for row in caplog.records if row.message == 'job_finished' and row.job_id == job_id]
    assert (receipt.status, receipt.error_code, receipt.exception_type) == ('failed', 'BASELINE_INVALID', 'Problem')
    assert any(frame['function'] == 'prepare_generation_result' for frame in receipt.error_frames)
    assert private_detail not in str(receipt.__dict__)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert (job.status, job.error_code, job.result) == ('failed', 'BASELINE_INVALID', None)


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_generation_finish_prepares_evidence_and_quality_outside_writer(request, backend, monkeypatch):
    from apps.api import serialization
    from apps.worker import generation_evidence

    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine

    held = local()
    writer_work, prepared_work = [], {}

    @contextmanager
    def tracked(db_engine, write=False, **options):
        previous = getattr(held, 'phase', None)
        phase = options.get('context', {}).get('job_phase') if write else None
        try:
            with transaction(db_engine, write, **options) as db:
                held.phase = phase
                yield db
        finally:
            held.phase = previous

    def count_work(target, name):
        original = getattr(target, name)
        prepared_work[name] = 0

        def counted(*args, **kwargs):
            if getattr(held, 'phase', None):
                writer_work.append((held.phase, name))
            else:
                prepared_work[name] += 1
            return original(*args, **kwargs)

        monkeypatch.setattr(target, name, counted)

    monkeypatch.setattr(database, 'transaction', tracked)
    count_work(generation_evidence, 'prepare_evidence_rows')
    count_work(worker, 'review_allocation_quality')
    count_work(generation_evidence, 'generation_manifest')
    count_work(generation_evidence, 'job_result_projection')
    count_work(serialization, 'refresh_job_result_projection')
    count_work(worker, 'encoded_job_json')

    rows = [{'shift_id': 'clinic', 'person_id': 'candidate', 'exclusions': []}]
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda snapshot, **_: {
                                  'status': 'candidate_feasible', 'input_fingerprint': snapshot['fingerprint'],
                                  'additions': [], 'removals': [], 'candidate_evidence': rows})
    assert writer_work == []
    assert all(count > 0 for count in prepared_work.values()), prepared_work


@pytest.mark.parametrize('pre_stopped', [False, True])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_repeated_stop_during_generation_finish_is_idempotent(request, backend, monkeypatch, pre_stopped):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    if pre_stopped:
        stopped = h.command('coordinator', 'job.stop_keep_best', {'reason': 'Initial stop before finish'}, job_id)['job']
        assert stopped['search_control']['stop'] is True

    prepare = worker.prepare_generation_finish
    preparations = 0
    revisions = []

    def stop_during_prepare(*args, **kwargs):
        nonlocal preparations
        plan = prepare(*args, **kwargs)
        preparations += 1
        if pre_stopped and preparations == 1:
            with transaction(engine) as db:
                before = db.get(m.Job, job_id).revision
            for attempt in range(2):
                reply = h.command('coordinator', 'job.stop_keep_best',
                                  {'reason': f'Repeated stop {attempt}'}, job_id)['job']
                assert reply['search_control']['stop'] is True
                revisions.append((before, reply['revision']))
        elif not pre_stopped and preparations == 1:
            first = h.command('coordinator', 'job.stop_keep_best', {'reason': 'First stop during finish'}, job_id)['job']
            assert first['search_control']['stop'] is True
            revisions.append(('first', first['revision']))
        elif not pre_stopped and preparations == 2:
            with transaction(engine) as db:
                before = db.get(m.Job, job_id).revision
            for attempt in range(2):
                reply = h.command('coordinator', 'job.stop_keep_best',
                                  {'reason': f'Repeated stop {attempt}'}, job_id)['job']
                assert reply['search_control']['stop'] is True
                revisions.append((before, reply['revision']))
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', stop_during_prepare)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda snapshot, **_: {
                                  'status': 'requirements_conflict', 'input_fingerprint': snapshot['fingerprint'],
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    assert preparations == (1 if pre_stopped else 2)
    repeated = [pair for pair in revisions if pair[0] != 'first']
    assert len(repeated) == 2 and all(before == after for before, after in repeated)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.search_control['stop'] is True
        assert job.search_control.get('stop_requested_at')


@pytest.mark.parametrize('stage', GENERATION_SEARCH_FINISHED_STAGES)
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('display', [{}, {'events': [None]}])
def test_stop_after_search_finished_does_not_reprepare_generation_finish(request, backend, monkeypatch, stage, display):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine

    prepare = worker.prepare_generation_finish
    preparations = 0

    def stop_after_search(*args, **kwargs):
        nonlocal preparations
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            job.progress = {**(job.progress or {}), 'stage': stage, **display}
        plan = prepare(*args, **kwargs)
        preparations += 1
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            before, controls, progress = row.revision, row.search_control, row.progress
            assert progress['stage'] == stage
            if display:
                assert progress['events'] == [None]
        for attempt in range(2):
            reply = h.command('coordinator', 'job.stop_keep_best',
                              {'reason': f'Late stop during {stage} ({attempt})'}, job_id)['job']
            assert reply['revision'] == before
            assert reply['search_control']['stop'] is False
        with transaction(engine) as db:
            row = db.get(m.Job, job_id)
            assert (row.revision, row.search_control, row.progress) == (before, controls, progress)
            # Both successful no-op commands remain audited without changing the lease.
            reasons = db.scalars(select(m.AuditEvent.reason).where(
                m.AuditEvent.target_id == job_id, m.AuditEvent.action == 'job.stop_keep_best')).all()
            assert sorted(reasons) == [f'Late stop during {stage} ({attempt})' for attempt in range(2)]
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', stop_after_search)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda snapshot, **_: {
                                  'status': 'requirements_conflict', 'input_fingerprint': snapshot['fingerprint'],
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    assert preparations == 1
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.search_control['stop'] is False


@pytest.mark.parametrize('change', ['add_time', 'lease_attempt'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_genuine_control_or_lease_change_during_generation_finish_still_rechecks(request, backend, monkeypatch, change):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    with transaction(engine) as db:
        before_minutes = db.get(m.Job, job_id).search_control['minutes']

    prepare = worker.prepare_generation_finish
    preparations = 0

    def mutate_during_prepare(*args, **kwargs):
        nonlocal preparations
        plan = prepare(*args, **kwargs)
        preparations += 1
        if preparations == 1:
            if change == 'add_time':
                reply = h.command('coordinator', 'job.add_time',
                                  {'minutes': 5, 'reason': 'Genuine budget extension'}, job_id)['job']
                assert reply['search_control']['minutes'] == before_minutes + 5
            else:
                with transaction(engine, write=True) as db:
                    db.get(m.Job, job_id).attempts += 1
        return plan

    monkeypatch.setattr(worker, 'prepare_generation_finish', mutate_during_prepare)
    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'),
                              scheduler=lambda snapshot, **_: {
                                  'status': 'requirements_conflict', 'input_fingerprint': snapshot['fingerprint'],
                                  'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]})
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        if change == 'add_time':
            assert preparations == 2
            assert job.status == 'succeeded' and job.search_control['minutes'] == before_minutes + 5
        else:
            assert preparations == 1
            assert job.status == 'running' and job.result is None and job.completed_at is None


@pytest.mark.parametrize('path', ['prepared', 'direct'])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_generation_finish_stamps_completed_at_at_commit_time(request, backend, monkeypatch, path):
    from apps.worker import generation_evidence

    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    claim = retry_write(engine, claim_job)
    rows = [{'shift_id': 'clinic', 'person_id': 'first', 'exclusions': []}]
    proposal = {'status': 'candidate_feasible', 'input_fingerprint': claim['input']['fingerprint'],
                'additions': [], 'removals': [], 'candidate_evidence': rows}

    base_time = aware(m.now())
    prep_time = base_time + timedelta(minutes=5)
    rollback_time = base_time + timedelta(minutes=10)
    commit_time = base_time + timedelta(minutes=15)
    clock = [prep_time]
    next_writer_time = [rollback_time]
    freeze_clock(monkeypatch, lambda: clock[0])

    observed = []
    persist_evidence = generation_evidence.persist_completed_candidate_evidence
    queue_outcome = worker.queue_generation_outcome

    def spy_persist(db, job, batches):
        observed.append(('before_persist', job.completed_at))
        result = persist_evidence(db, job, batches)
        # Advance clock after persistence so commit stamping proves post-persistence timing.
        clock[0] = next_writer_time[0]
        return result

    def spy_outcome(db, job):
        observed.append(('before_outcome', job.completed_at))
        return queue_outcome(db, job)

    monkeypatch.setattr(generation_evidence, 'persist_completed_candidate_evidence', spy_persist)
    monkeypatch.setattr(worker, 'queue_generation_outcome', spy_outcome)

    if path == 'prepared':
        prepared = worker.prepare_generation_finish(engine, claim, proposal, None, progress=None, error_detail=None)
        assert prepared is not None and 'completed_at' not in prepared[2][0]
        finish_claim = {**claim, '_generation_finish': prepared}
    else:
        finish_claim = claim

    def fail_after_finish(db):
        clock[0] = prep_time
        assert finish_job(db, finish_claim, proposal, None)
        db.flush()
        assert aware(db.get(m.Job, job_id).completed_at) == rollback_time
        raise RuntimeError('forced completion rollback')

    with pytest.raises(RuntimeError, match='forced completion rollback'):
        retry_write(engine, fail_after_finish)

    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'running' and job.completed_at is None
        assert not db.scalars(select(m.JobCandidateEvidence).where(m.JobCandidateEvidence.job_id == job_id)).all()

    observed.clear()
    clock[0] = prep_time
    next_writer_time[0] = commit_time
    assert retry_write(engine, lambda db: finish_job(db, finish_claim, proposal, None))
    assert observed == [('before_persist', None), ('before_outcome', commit_time)]
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded'
        assert aware(job.completed_at) == commit_time
        attempt, = job.read_metadata['attempt_history']
        assert (attempt['attempt'], attempt['status'], attempt['completed_at']) == (
            claim['attempt'], 'succeeded', commit_time.isoformat())
        assert job.input_snapshot['generation_manifest']['job']['completed_at'] == commit_time.isoformat()
        assert job.read_metadata['result']['generation_manifest']['job']['completed_at'] == commit_time.isoformat()
        assert db.scalar(select(func.count()).select_from(m.JobCandidateEvidence).where(
            m.JobCandidateEvidence.job_id == job_id)) == len(rows)


@pytest.mark.parametrize('path', ['prepared', 'direct'])
def test_failed_generation_attempt_keeps_previous_finish_and_stamps_current_once(h, monkeypatch, path):
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    previous = {'attempt': 1, 'status': 'failed', 'completed_at': aware(m.now()).isoformat()}
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.attempts = 1
        job.read_metadata = {**job.read_metadata, 'attempt_history': [previous]}
    claim = retry_write(engine, claim_job)
    assert claim['attempt'] == 2
    if path == 'prepared':
        prepared = worker.prepare_generation_finish(engine, claim, None, 'STALE_INPUTS', progress=None, error_detail=None)
        assert prepared is not None
        claim = {**claim, '_generation_finish': prepared}
    commit_time = aware(m.now()) + timedelta(minutes=1)
    freeze_clock(monkeypatch, commit_time)
    assert retry_write(engine, lambda db: finish_job(db, claim, None, 'STALE_INPUTS'))
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'failed' and aware(job.completed_at) == commit_time
        first, last = job.read_metadata['attempt_history']
        assert first == previous
        assert (last['attempt'], last['status'], last['error_code'], last['completed_at']) == (
            2, 'failed', 'STALE_INPUTS', commit_time.isoformat())


@pytest.mark.parametrize('case,path', [
    *((case, 'prepared') for case in ('valid', 'stale_fingerprint', 'stale_role_binding', 'stale_archived',
                                      'revoked_role', 'stale_refusal_detail')),
    *((case, path) for case in ('revoked_disabled', 'revoked_refusal_detail', 'revoked_superseded_detail')
      for path in ('direct', 'prepared')),
])
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_recovered_checkpoint_cleared_on_stale_input_and_revoked_access(request, backend, case, path):
    h = request.getfixturevalue(backend)
    _use_cp_sat(h)
    engine = h.app.state.engine
    workspace = fast_shift(h, fast_workspace(h), people=[])['workspace']
    if case == 'stale_role_binding':
        from .test_generation_population import create, scope
        job_id = create(h, workspace, scope('roles', 'staff'))['id']
    else:
        job_id = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                           revision=workspace['revision'], hydrate_validation=False)['job']['id']

    claim = retry_write(engine, claim_job)
    assert claim['id'] == job_id
    worker.prepare_deferred_generation(engine, claim, h.settings)
    state = native_checkpoint(claim['input'])
    state.update(state.pop('confirmed', None) or {})
    assert state['provisional'] is False and state['result']['additions']
    assert retry_write(engine, lambda db: worker.checkpoint_job(db, claim, state))

    # Simulate a requeued clash continuation carrying prior candidate evidence rows.
    prior_evidence = [{'shift_id': claim['input']['shifts'][0]['id'], 'person_id': 'prior', 'exclusions': []}]
    with transaction(engine, write=True) as db:
        job = db.get(m.Job, job_id)
        job.attempts += 1
        claim['attempt'] = job.attempts
        job.search_control = {**(job.search_control or {}), 'attempts_before_requeue': job.attempts - 1,
                              'requeued_at': m.now().isoformat()}
        db.add(m.JobCandidateEvidence(job_id=job_id, ordinal=0, shift_id=prior_evidence[0]['shift_id'],
                                      payload=prior_evidence[0]))

    terminal = {'status': 'translation_error', 'solver_status': 'INFEASIBLE', 'score_completed': False,
                'additions': [], 'removals': []}
    if case != 'stale_archived':
        worker.persist_generation_terminal(engine, claim, terminal,
                                           deadline=claim['lease_started'] + JOB_LEASE_SECONDS)
        with transaction(engine) as db:
            staged = db.get(m.Job, job_id)
            assert staged.result['status'] == 'candidate_feasible' and staged.result['additions']
            assert staged.result['_checkpoint_recovery'] == 'translation_error'
            assert staged.result_summary is not None

    error_arg = None
    error_detail = None
    if case == 'stale_fingerprint':
        with transaction(engine, write=True) as db:
            db.get(m.Job, job_id).input_fingerprint = 'different-fingerprint'
    elif case == 'stale_role_binding':
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            binding = db.scalar(select(m.RoleBinding).where(
                m.RoleBinding.department_id == job.department_id, m.RoleBinding.role == 'staff',
                m.RoleBinding.identity_id == h.seed['identities']['staff']))
            binding.revoked = True
    elif case == 'stale_archived':
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            db.get(m.Workspace, job.workspace_id).archived_at = m.now()
    elif case in {'revoked_disabled', 'revoked_refusal_detail', 'revoked_superseded_detail'}:
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            db.get(m.Identity, job.requested_by).disabled = True
        if case == 'revoked_refusal_detail':
            error_detail = {'code': 'ACCESS_REVOKED', 'message': 'Requester access revoked',
                            'details': [{'field': 'requested_by'}]}
    elif case == 'revoked_role':
        with transaction(engine, write=True) as db:
            job = db.get(m.Job, job_id)
            for binding in db.scalars(select(m.RoleBinding).where(
                    m.RoleBinding.department_id == job.department_id,
                    m.RoleBinding.identity_id == job.requested_by,
                    m.RoleBinding.role == 'coordinator')):
                binding.revoked = True
    elif case == 'stale_refusal_detail':
        error_arg = 'STALE_INPUTS'
        error_detail = {'code': 'STALE_INPUTS', 'message': 'Frozen inputs are stale',
                        'details': [{'field': 'input_fingerprint'}]}

    supplied_detail = error_detail
    if case == 'revoked_superseded_detail':
        error_arg = 'STALE_INPUTS'
        supplied_detail = {'code': error_arg, 'message': 'Earlier refusal', 'details': [{'field': 'input_fingerprint'}]}
    if path == 'prepared':
        prepared = worker.prepare_generation_finish(engine, claim, terminal, error_arg,
                                                    progress=None, error_detail=supplied_detail)
        assert prepared is not None
        claim = {**claim, '_generation_finish': prepared}
    assert retry_write(engine, lambda db: finish_job(db, claim, terminal, error_arg, error_detail=supplied_detail))

    evidence_rows = select(m.JobCandidateEvidence).where(m.JobCandidateEvidence.job_id == job_id)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        stored_evidence = db.scalars(evidence_rows).all()
        if case == 'valid':
            assert job.status == 'succeeded' and job.error_code is None
            assert job.result['status'] == 'candidate_feasible'
            assert job.result['additions'] == state['result']['additions']
            assert job.result['validation']['valid'] is True
            assert '_checkpoint_recovery' not in job.result
            assert job.result_summary is not None
            return
        expected_error = 'ACCESS_REVOKED' if case.startswith('revoked') else 'STALE_INPUTS'
        assert job.status == 'failed' and job.error_code == expected_error
        assert stored_evidence == []
        meta_result = (job.read_metadata or {}).get('result') or {}
        assert 'validation' not in meta_result and 'summary' not in meta_result
        assert 'candidate_evidence_count' not in meta_result
        if error_detail is not None:
            assert job.result['status'] == 'refused'
            assert job.result['error'] == error_detail
            assert not {'additions', 'removals', 'validation', 'checkpointed'} & job.result.keys()
            assert meta_result.get('status') == 'refused'
            assert meta_result.get('error_detail') == error_detail
            summary = job.result_summary or {}
            assert summary.get('result', {}).get('status') == 'refused'
            assert summary.get('result', {}).get('error_detail') == error_detail
            assert 'validation' not in (summary.get('result') or {})
            assert summary.get('evidence', {}).get('candidate_evidence', {}).get('all', {}).get('total', 0) == 0
            assert summary.get('evidence', {}).get('candidate_evidence', {}).get('shifts', {}) == {}
        else:
            assert job.result is None
            assert job.result_summary is None
            assert meta_result.get('status') is None
            assert 'error_detail' not in meta_result
        if case.startswith('revoked'):
            assert '_candidate_preparation_key' not in job.read_metadata
            assert job.resume_state is None and job.resume_checkpoint is None


@pytest.mark.parametrize('backend,stored', [('h', True), ('h', False), pytest.param('pg', True, marks=pytest.mark.postgres)])
def test_evidence_pages_stay_bound_to_the_result_they_started_from(request, backend, stored):
    """Issue 3851: a result replaced under the same run and inputs cannot supply a later page.

    Stored rows, and (Design's synthetic baseline) rows inside a result replaced in place with a
    new run revision: only the named supervisor on row 51 differs.
    """
    from apps.api.serialization import job_read_metadata
    from apps.api.services.job_reads import require_reviewed, row_proposal_identity
    from apps.api.errors import Problem
    h = request.getfixturevalue(backend)
    run = str(uuid4())
    workspace = fast_workspace(h)
    rows = [{'person_id': str(index), 'shift_id': 'clinic', 'supervisor_person_id': 'first', 'exclusions': []}
            for index in range(60)]

    def replace_with(db, job, rows):
        if stored:
            db.execute(m.JobCandidateEvidence.__table__.delete().where(m.JobCandidateEvidence.job_id == job.id))
            attach_evidence(db, job, rows)
        else:
            job.result = {'status': 'candidate_with_gaps', 'candidate_evidence': rows}
            job.read_metadata = job_read_metadata(job.input_snapshot, job.result)
            job.revision += 1
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(id=run, department_id=h.seed['department_id'], workspace_id=workspace['id'],
                    requested_by=h.seed['identities']['coordinator'], kind='generation', status='succeeded',
                    input_fingerprint='frozen', input_snapshot={'fingerprint': 'frozen'},
                    result={'status': 'candidate_feasible'})
        db.add(job)
        db.flush()
        if stored:
            attach_evidence(db, job, rows)
        else:
            job.result = {'status': 'candidate_with_gaps', 'candidate_evidence': rows}
            job.read_metadata = job_read_metadata(job.input_snapshot, job.result)
    path = f'/api/jobs/{run}/evidence?limit=50&offset='
    first = h.get('coordinator', path + '0')
    assert first['total'] == 60 and first['has_more'] and first['identity'] and first['proposal_identity']
    with transaction(h.app.state.engine) as db:
        reviewed = row_proposal_identity(db.get(m.Job, run))
    assert reviewed == first['proposal_identity']
    # Positive control: the unchanged second page, retried, keeps its identity.
    for _ in range(2):
        second = h.get('coordinator', path + '50&identity=' + first['identity'])
        assert second['identity'] == first['identity'] and second['candidates'] == rows[50:]
    # Only row 51's named supervisor changes: same run, inputs, total and order.
    changed = [*rows[:50], {**rows[50], 'supervisor_person_id': 'second'}, *rows[51:]]
    with transaction(h.app.state.engine, write=True) as db:
        replace_with(db, db.get(m.Job, run), changed)
    stale = h.get('coordinator', path + '50&identity=' + first['identity'], status=409)
    assert stale['error']['code'] == 'EVIDENCE_STALE'
    fresh = h.get('coordinator', path + '50')
    assert fresh['identity'] != first['identity'] and fresh['total'] == 60
    assert fresh['candidates'][0]['supervisor_person_id'] == 'second'
    with transaction(h.app.state.engine, write=True) as db:
        job = db.get(m.Job, run)
        with pytest.raises(Problem) as refused:
            require_reviewed(db, job, first['proposal_identity'])
        assert refused.value.code == 'PROPOSAL_CHANGED'
        require_reviewed(db, job, fresh['proposal_identity'])
        require_reviewed(db, job, None)  # a result without a strict order keeps older clients working
        # A ranked turn order is strict: a missing reviewed identity never skips the check.
        job.result = {**job.result, 'validation': {'ranked_turns': {'decision': 'proven'}}}
        db.flush()
        with pytest.raises(Problem) as refused:
            require_reviewed(db, job, None)
        assert refused.value.code == 'PROPOSAL_REVIEW_REQUIRED'
        reviewed = row_proposal_identity(job)
        require_reviewed(db, job, reviewed)
    # Full Apply, partial Apply and the selection preview all refuse it before any reconciliation.
    revision = h.get('coordinator', '/api/workspaces/' + workspace['id'])['workspace']['revision']
    for selection in ({}, {'addition_indexes': [0], 'removal_indexes': []}):
        payload = {'workspace_id': workspace['id'], 'job_id': run, 'reason': 'Synthetic', **selection}
        refused = h.command('coordinator', 'generation.apply', payload, revision=revision, status=409)
        assert refused['error']['code'] == 'PROPOSAL_REVIEW_REQUIRED'
        preview = h.client('coordinator').post(f'/api/planner/selection-preview?revision={revision}', json=payload)
        assert preview.status_code == 409 and preview.json()['error']['code'] == 'PROPOSAL_REVIEW_REQUIRED'
        stale = h.command('coordinator', 'generation.apply', {**payload, 'reviewed_identity': first['proposal_identity']},
                          revision=revision, status=409)
        assert stale['error']['code'] == 'PROPOSAL_CHANGED'
    assert h.get('coordinator', '/api/workspaces/' + workspace['id'])['workspace']['revision'] == revision
@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('bad', [
    {'events': [{'adds': [], 'removes': []}]},
    {'events': [{'seq': [], 'adds': [], 'removes': []}]},
    {'solution': {'pairs': []}},
    {'solution': {'seq': True, 'pairs': []}},
    {'precheck_issues': [{'code': [], 'samples': []}]},
])
def test_display_damage_in_live_callback_cannot_abort_finish(request, backend, bad):
    h = request.getfixturevalue(backend)
    job_id = _cached_generation_job(h)
    engine = h.app.state.engine
    calls = []

    def schedule(snapshot, *, progress, **kwargs):
        calls.append(snapshot['fingerprint'])
        progress({'stage': 'checking', **bad})
        progress({'stage': 'validating', 'events': [{'seq': 1, 'adds': [], 'removes': []}],
                  'solution': {'seq': 1, 'pairs': []}})
        return {'status': 'requirements_conflict', 'input_fingerprint': snapshot['fingerprint'],
                'candidate_evidence': [{'shift_id': 'duty', 'exclusions': []}]}

    assert worker.process_one(engine, settings=replace(h.settings, generation_engine='cp_sat'), scheduler=schedule)
    with transaction(engine) as db:
        job = db.get(m.Job, job_id)
        assert job.status == 'succeeded' and job.error_code is None and job.attempts == 1
        assert calls == [job.input_fingerprint]
        assert job.result['status'] == 'requirements_conflict'

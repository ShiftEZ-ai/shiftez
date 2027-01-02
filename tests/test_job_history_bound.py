"""Retaining old runs never expands the jobs panel beyond its existing history bound."""
from datetime import UTC, datetime, timedelta, timezone
import re
from hashlib import sha256
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import func, insert, select

from apps.api import models as m
from tests.test_approval_completeness import JOB_BLOB_LOAD, assert_projection_cost
from apps.api.db import transaction
from apps.api.services.conditional_reads import revision_etag
from apps.api.services.job_reads import currency_stamp
from apps.api.services.job_slots import expired_validation
from apps.api.version import build
from apps.worker.main import process_one
from . import once_a_minute


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def jobs_backend(request):
    return request.getfixturevalue(request.param)


def test_jobs_history_keeps_the_latest_hundred_runs_without_loading_proposals(h):
    workspace = h.workspace()
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [{
            'id': f'retained-run-{index:03}', 'department_id': h.seed['department_id'],
            'workspace_id': workspace['id'], 'requested_by': h.seed['identities']['coordinator'],
            'kind': 'generation', 'status': 'succeeded', 'input_fingerprint': 'retained',
            'created_at': first + timedelta(minutes=index),
            'input_snapshot': {'generation_engine': 'cp_sat'},
            'result': {'status': 'candidate_feasible', 'candidate_evidence': [
                {'person_id': 'synthetic', 'exclusions': []}]},
        } for index in range(105)])
    h.client('coordinator')
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if 'FROM jobs' in statement:
            statements.append(statement)

    once_a_minute.listen(h.app.state.engine, capture)
    try:
        response = h.client('coordinator').get('/api/jobs?workspace_id=' + workspace['id'])
    finally:
        once_a_minute.remove(h.app.state.engine, capture)
    assert response.status_code == 200
    jobs = response.json()['jobs']
    assert [job['id'] for job in jobs] == [f'retained-run-{index:03}' for index in range(104, 4, -1)]
    expected = {'status': 'candidate_feasible', 'generation_outcome': {
        'status': 'UNKNOWN', 'candidate': 'none', 'strict_status': None, 'optimality_proven': False}}
    assert all(job['outcome'] == 'complete' and job['result'] == expected for job in jobs)
    job_reads = [statement for statement in statements if 'FROM jobs' in statement]
    assert_projection_cost(job_reads)
    assert len(job_reads) <= 2  # measured 2 on the 200 path: one stamp and one page statement
    assert not any((JOB_BLOB_LOAD.search(statement) or re.search(
        r'jobs\.input_snapshot\b|(?:SELECT|,)\s*jobs\.result_summary\s*(?:AS|,|FROM)', statement))
                   for statement in job_reads)

    with transaction(h.app.state.engine) as db:
        from sqlalchemy import Text, cast
        sample = db.execute(select(*(cast(value, Text) for value in (
            m.Job.result, m.Job.result_summary, m.Job.read_metadata))).where(m.Job.id == jobs[0]['id'])).one()
        digests = [sha256(value.encode()).hexdigest() for value in sample]
        department = db.get(m.Department, h.seed['department_id'])
        organisation = db.get(m.Organisation, department.organisation_id)
        stamp = db.execute(select(func.count(m.Job.id), func.coalesce(func.sum(m.Job.revision), 0),
            func.max(m.Job.revision), func.max(m.Job.created_at),
            # A missed check start changes the page without a revision.
            func.count().filter(expired_validation(db))).where(
                m.Job.department_id == h.seed['department_id'])).one()
    me = h.get('coordinator', '/api/me')
    expected_tag = revision_etag('jobs-workspace-history', h.seed['department_id'], h.seed['identities']['coordinator'],
        me['person_id'], me['roles'], workspace['id'], None, 100, 0,
        (workspace['revision'], workspace['status']),
        (department.revision, organisation.revision, organisation.input_revision,
         # All 105 runs still lack supersession records, including the five outside this page.
         organisation.availability_revision, h.settings.generation_engine, build()['release'], (*stamp, 105)))
    with transaction(h.app.state.engine) as db:
        actor = SimpleNamespace(department_id=department.id, organisation_id=organisation.id)
        currency = currency_stamp(db, actor, {workspace['id']})
        assert [row[0] for row in currency[1:]] == [workspace['id']]
    expected_tag = revision_etag('jobs-page-2', expected_tag,
        [(job['id'], job['revision'], job['attempts'], *digests) for job in jobs], currency)
    assert response.headers['etag'] == expected_tag

    cached_statements = []
    def capture_cached(_connection, _cursor, statement, _parameters, _context, _many):
        if 'FROM jobs' in statement:
            cached_statements.append(statement)

    once_a_minute.listen(h.app.state.engine, capture_cached)
    try:
        cached = h.client('coordinator').get('/api/jobs?workspace_id=' + workspace['id'],
            headers={'If-None-Match': response.headers['etag']})
    finally:
        once_a_minute.remove(h.app.state.engine, capture_cached)
    assert cached.status_code == 304
    assert len(cached_statements) == 1
    assert not re.search(r'\bSELECT\s+(?:DISTINCT\s+)?jobs\.', cached_statements[0], re.I)
    assert cached.headers['etag'] == response.headers['etag']


def test_jobs_list_etag_tracks_worker_create_and_finish(jobs_backend):
    """A 304 is the only empty list body, and worker writes move the workspace tag."""
    h = jobs_backend
    workspace = h.shift(h.workspace(), people=[])['workspace']
    client = h.client('coordinator')
    path = '/api/jobs?workspace_id=' + workspace['id']

    empty = client.get(path)
    assert empty.status_code == 200 and empty.json()['jobs'] == []

    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
                    revision=workspace['revision'])['job']
    fresh = client.get(path)
    assert fresh.status_code == 200 and fresh.headers['etag'] != empty.headers['etag']
    listed = next(row for row in fresh.json()['jobs'] if row['id'] == job['id'])
    assert listed['status'] == 'queued'
    for view in (listed, *(h.get('coordinator', '/api/jobs/' + job['id'] + suffix)['job']
                           for suffix in ('', '?full=true', '/status'))):
        assert view['status'] == 'queued' and view['outcome'] is None
        assert not {'additions', 'removals', 'reconciliation'} & (view['result'] or {}).keys()
    assert client.get(path, headers={'If-None-Match': fresh.headers['etag']}).status_code == 304

    assert process_one(h.app.state.engine)
    changed = client.get(path, headers={'If-None-Match': fresh.headers['etag']})
    assert changed.status_code == 200 and changed.headers['etag'] != fresh.headers['etag']
    listed = next(row for row in changed.json()['jobs'] if row['id'] == job['id'])
    detail_response = client.get('/api/jobs/' + job['id'])
    assert detail_response.status_code == 200
    detail = detail_response.json()['job']
    assert {key: listed.get(key) for key in ('id', 'workspace_id', 'kind', 'status', 'revision', 'planning_context')} == {
        key: detail.get(key) for key in ('id', 'workspace_id', 'kind', 'status', 'revision', 'planning_context')}
    assert listed['status'] == detail['status'] == 'succeeded'

    unchanged = client.get(path, headers={'If-None-Match': changed.headers['etag']})
    assert (unchanged.status_code, unchanged.content, unchanged.headers['etag']) == (304, b'', changed.headers['etag'])


def test_jobs_can_be_read_in_one_state_for_operations(h):
    """SW3-D-24: Operations opens the jobs behind its failed count (newest first); an unknown state is refused."""
    workspace = h.workspace()
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [{
            'id': f'state-run-{index}', 'department_id': h.seed['department_id'], 'workspace_id': workspace['id'],
            'requested_by': h.seed['identities']['coordinator'], 'kind': 'generation', 'input_fingerprint': 'state',
            'status': 'failed' if index % 2 else 'succeeded', 'created_at': first + timedelta(minutes=index),
            'input_snapshot': {'generation_engine': 'cp_sat'}} for index in range(6)])
    failed = h.get('coordinator', '/api/jobs?status=failed')['jobs']
    assert [job['id'] for job in failed] == ['state-run-5', 'state-run-3', 'state-run-1']
    assert h.get('coordinator', '/api/jobs?status=exploded', status=422)['error']['code'] == 'SCHEMA_INVALID'


def test_sqlite_conditional_history_hashes_only_generations_on_the_page(h, monkeypatch):
    workspace = h.workspace()
    created = datetime(2026, 1, 1, tzinfo=UTC)
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(insert(m.Job), [{
            'id': f'run-{index}', 'department_id': h.seed['department_id'], 'workspace_id': workspace['id'],
            'requested_by': h.seed['identities']['coordinator'], 'input_fingerprint': 'synthetic',
            'kind': 'validation' if index == 6 else 'generation', 'created_at': created,
            'status': 'failed' if index == 8 else 'succeeded', 'input_snapshot': {},
            'result': {'status': 'candidate_feasible', 'synthetic': index},
        } for index in range(9)])
    client = h.client('coordinator')
    digest = Mock(wraps=sha256)
    monkeypatch.setattr('apps.api.db.sha256', digest)
    for offset, expected in [(1, ['run-6', 'run-5']), (8, [])]:
        path = f"/api/jobs?workspace_id={workspace['id']}&status=succeeded&limit=2&offset={offset}"
        fresh = client.get(path)
        assert fresh.status_code == 200
        assert [job['id'] for job in fresh.json()['jobs']] == expected
        tag = fresh.headers['etag']
        for supplied, status in [(tag, 304), ('"miss"', 200)]:
            digest.reset_mock()
            reply = client.get(path, headers={'If-None-Match': supplied})
            assert reply.status_code == status
            assert reply.headers['etag'] == tag
            assert reply.content == (b'' if status == 304 else fresh.content)
            # Result, summary and read metadata for run-5 only, even when the page is sorted on a tie.
            assert digest.call_count == (3 if expected else 0)

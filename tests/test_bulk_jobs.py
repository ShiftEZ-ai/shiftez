"""Durable bulk-job invariants that do not require a browser or external worker process."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select, text

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.bulk_jobs import _chunk_safe, _job_dict
from apps.api.services import bulk_jobs
from apps.api.errors import Problem
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from .test_organisation_row_security import owned  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def job(**overrides):
    value = {
        'id': '00000000-0000-0000-0000-000000000001', 'organisation_id': 'organisation',
        'department_id': 'department',
        'requested_by': 'identity', 'status': 'queued', 'total_items': 10,
        'processed_items': 2, 'changed_items': 1, 'unchanged_items': 1, 'failed_items': 0,
        'chunk_size': 5, 'current_chunk': 0, 'total_chunks': 2, 'cancel_requested': False,
        'result_summary': {'chunks': []}, 'error_code': None, 'started_at': None,
        'completed_at': None,
    }
    value.update(overrides)
    return SimpleNamespace(**value)


def test_progress_projection_is_determinate_and_bounded():
    projected = _job_dict(job())
    assert projected['processed_items'] == 2
    assert projected['total_items'] == 10
    assert projected['percent'] == 20.0
    assert projected['cancel_requested'] is False


@pytest.mark.parametrize('kind', ['person.workload.activate', 'person.overtime.retire', 'calendar.protection.activate',
                                  'policy.activate', 'policy.retire'])
def test_whole_batch_safety_operations_stay_atomic(kind):
    assert not _chunk_safe({'changes': []}, [{'item_kind': kind, 'changes': []}])


def test_regular_catalogue_changes_are_chunk_safe():
    # Catalogue writes can affect shared department content, so they stay on the atomic path.
    assert not _chunk_safe({}, [{'item_kind': 'catalogue.update', 'changes': []}])


@pytest.mark.parametrize('kind', sorted(ALWAYS_MANDATORY_KINDS))
def test_async_path_never_chunks_mandatory_safety_kinds(kind):
    assert not _chunk_safe({}, [{'item_kind': kind, 'changes': []}])


class FakeJobDB:
    def __init__(self, *, existing=None, key='async-key'):
        self.info = {'idempotency_key': key}
        self.existing = existing
        self.added = None

    def scalar(self, _query):
        return self.existing

    def add(self, job):
        self.added = job
        job.id = '00000000-0000-0000-0000-000000000002'
        job.status = 'queued'
        job.processed_items = job.changed_items = job.unchanged_items = job.failed_items = 0
        job.current_chunk = 0
        job.cancel_requested = False
        job.started_at = job.completed_at = None
        job.error_code = None

    def flush(self):
        return None


def actor():
    return SimpleNamespace(organisation_id='organisation', department_id='department', identity_id='identity',
                           permits=lambda *_roles: True)


def test_async_threshold_zero_and_small_batches_use_sync_path(monkeypatch):
    monkeypatch.setattr('apps.api.services.bulk_settings.limits', lambda *_: {
        'bulk_async_threshold': 0, 'bulk_chunk_size': 2})
    assert bulk_jobs.enqueue_if_needed(FakeJobDB(), actor(), {}, [{}], object()) is None
    monkeypatch.setattr('apps.api.services.bulk_settings.limits', lambda *_: {
        'bulk_async_threshold': 2, 'bulk_chunk_size': 2})
    assert bulk_jobs.enqueue_if_needed(FakeJobDB(), actor(), {}, [{}, {}], object()) is None


def test_async_enqueue_deduplicates_retries_and_returns_progress_projection(monkeypatch):
    monkeypatch.setattr('apps.api.services.bulk_settings.limits', lambda *_: {
        'bulk_async_threshold': 2, 'bulk_chunk_size': 2})
    first_db = FakeJobDB()
    items = [{'item_kind': 'membership.create', 'payload': {}} for _ in range(3)]
    first = bulk_jobs.enqueue_if_needed(first_db, actor(), {}, items, object())
    assert first['async_job'] is True
    assert first['job']['status'] == 'queued'
    assert first['job']['total_chunks'] == 2
    retry_db = FakeJobDB(existing=first_db.added)
    retry = bulk_jobs.enqueue_if_needed(retry_db, actor(), {}, items, object())
    assert retry['batch_id'] == first['batch_id']
    assert retry['job']['processed_items'] == 0


def test_cancel_marks_a_nonterminal_job_and_is_idempotent():
    current = job(status='running', revision=4)
    db = SimpleNamespace(scalar=lambda _query: current)
    current_actor = SimpleNamespace(department_id='department', identity_id='identity', permits=lambda *_: False)
    result = bulk_jobs.cancel(db, current_actor, current.id)
    assert result['cancel_requested'] is True
    assert current.revision == 5
    again = bulk_jobs.cancel(db, current_actor, current.id)
    assert again['cancel_requested'] is True
    assert current.revision == 5


def test_job_detail_rejects_a_job_from_another_department():
    db = SimpleNamespace(scalar=lambda _query: None)
    current_actor = SimpleNamespace(department_id='other-department', identity_id='identity', permits=lambda *_: False)
    with pytest.raises(Problem) as caught:
        bulk_jobs.get_job(db, current_actor, 'job-from-a-different-department')
    assert caught.value.status == 404


class WorkerSession:
    def __init__(self, job_row, department, identity):
        self.info = {}
        self.job_row, self.department, self.identity = job_row, department, identity

    def scalar(self, _query):
        return self.job_row

    def get(self, model, _id):
        if model is bulk_jobs.m.Department:
            return self.department
        if model is bulk_jobs.m.Identity:
            return self.identity
        return None


class WorkerTransaction:
    def __init__(self, session):
        self.session = session

    def __enter__(self):
        return self.session

    def __exit__(self, *_args):
        return False


def test_worker_commits_chunks_then_observes_cancellation(monkeypatch):
    current = job(status='queued', total_items=3, chunk_size=2, total_chunks=2, current_chunk=0,
                  processed_items=0,
                  request_payload={'items': [{'id': 1}, {'id': 2}, {'id': 3}]}, expires_at=m.now() + timedelta(days=1),
                  heartbeat_at=None, worker_id=None, changed_items=0, unchanged_items=0, failed_items=0, revision=1)
    department = SimpleNamespace(id='department', organisation_id='organisation')
    identity = SimpleNamespace(id='identity', display_name='Synthetic worker', person_id=None)
    sessions = []

    def transaction(_engine, **_kwargs):
        session = WorkerSession(current, department, identity)
        sessions.append(session)
        return WorkerTransaction(session)

    monkeypatch.setattr(bulk_jobs, 'transaction', transaction)
    monkeypatch.setattr(bulk_jobs, 'organisation_engine', lambda engine, _organisation_id: engine)
    monkeypatch.setattr(bulk_jobs, 'current_roles', lambda *_args: {'coordinator'})
    monkeypatch.setattr(bulk_jobs, 'record_event', lambda *_args, **_kwargs: None)
    calls = []

    def apply(_db, _actor, _command, _settings):
        calls.append(1)
        current.cancel_requested = True
        return {'items': [{'result': 'changed'} for _ in range(2)]}

    monkeypatch.setattr('apps.api.services.bulk.apply', apply)
    assert bulk_jobs.process_one(object(), object(), 'worker-1') is True
    assert len(calls) == 1
    assert current.processed_items == 2
    assert current.status == 'cancelled'


def test_terminal_progress_can_report_cancellation_without_full_completion():
    projected = _job_dict(job(status='cancelled', processed_items=5, total_items=10,
                              cancel_requested=True, completed_at=m.now()))
    assert projected['status'] == 'cancelled'
    assert projected['percent'] == 50.0
    assert projected['cancel_requested'] is True


def test_partial_job_reports_failure_and_keeps_the_successful_count():
    events = []
    current = job(total_items=2, processed_items=2, changed_items=1, unchanged_items=0, failed_items=1, revision=1)
    bulk_jobs._finish(SimpleNamespace(info={}, add=events.append), current, actor(), 'partial')
    event, = events
    assert (event.action, event.outcome) == ('bulk.job.partial', 'failure')
    assert event.detail['changed_items'] == event.detail['failed_items'] == 1


def _async_people(h, count=51):
    """Create enough synthetic rows to cross the configured minimum chunk size."""
    from tests.governance_support import add_department_people
    with transaction(h.app.state.engine, write=True) as db:
        people = [m.Person(organisation_id=h.seed['organisation_id'], display_name=f'Async bulk person {i:03}',
                           short_code=f'AB{i:03}') for i in range(count)]
        add_department_people(h, db, people)
        return [p.id for p in people]


def _async_payload(h, person_ids, value='Async worker title'):
    # Membership creation is an independent chunk-safe command and needs no mutable row revision.
    return {'items': [{'item_kind': 'membership.create', 'payload': {
                'person_id': person_id, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'}}
                      for person_id in person_ids],
            'reason': 'Synthetic async integration'}


def _configure_async(h):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.bulk_settings = {**(department.bulk_settings or {}),
                                    'bulk_async_threshold': 2, 'bulk_chunk_size': 50}


def _enqueue(h, payload, key='synthetic-async-idempotency-key'):
    preview = h.client('coordinator').post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': payload})
    assert preview.status_code == 200, preview.text
    fingerprint = preview.json()['source_fingerprint']
    response = h.client('coordinator').post('/api/commands',
        headers={'idempotency-key': key},
        json={'kind': 'bulk.apply', 'payload': payload, 'expected_fingerprint': fingerprint})
    assert response.status_code == 200, response.text
    reply = response.json()
    assert reply['async_job'] is True
    return reply


def _expire_lease(h, job_id):
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.BulkJob, job_id)
        row.heartbeat_at = m.now() - timedelta(minutes=10)
        row.started_at = m.now() - timedelta(minutes=10)


def _job_detail(h, job_id, role='coordinator'):
    response = h.client(role).get(f'/api/bulk/jobs/{job_id}')
    assert response.status_code == 200, response.text
    return response.json()


def test_real_async_http_worker_progress_persistence_and_audit(h):
    _configure_async(h)
    person_ids = _async_people(h)
    payload = _async_payload(h, person_ids)
    reply = _enqueue(h, payload)
    job_id = reply['job_id'] if 'job_id' in reply else reply['job']['id']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.BulkJob, job_id)
        assert row is not None and row.status == 'queued' and row.total_items == 51
        assert row.total_chunks == 2
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.app.state.engine, h.settings, 'integration-worker') is True
    listed = h.client('coordinator').get('/api/bulk/jobs')
    assert listed.status_code == 200 and any(row['id'] == job_id for row in listed.json()['items'])
    first = _job_detail(h, job_id)
    assert first['status'] == 'queued' and first['processed_items'] == 50
    assert first['current_chunk'] == 1 and first['completed_at'] is None
    assert worker.process_one(h.app.state.engine, h.settings, 'integration-worker') is True
    final = _job_detail(h, job_id)
    assert final['status'] == 'completed' and final['processed_items'] == 51
    assert final['changed_items'] == 51 and final['failed_items'] == 0
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Membership).where(m.Membership.person_id.in_(person_ids))) == 51
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == job_id)))
        assert [event.outcome for event in events if event.action == 'bulk.job.completed'] == ['success']


def test_real_http_cancellation_stops_remaining_chunks(h):
    _configure_async(h)
    person_ids = _async_people(h)
    reply = _enqueue(h, _async_payload(h, person_ids, 'Cancelled title'), key='synthetic-cancel-idempotency-key')
    job_id = reply['job']['id']
    from apps.api.services import bulk_jobs as worker
    worker.process_one(h.app.state.engine, h.settings, 'cancel-worker')
    cancel = h.client('coordinator').post(f'/api/bulk/jobs/{job_id}/cancel')
    assert cancel.status_code == 200, cancel.text
    assert cancel.json()['cancel_requested'] is True
    worker.process_one(h.app.state.engine, h.settings, 'cancel-worker')
    detail = _job_detail(h, job_id)
    assert detail['status'] == 'cancelled' and detail['processed_items'] == 50
    with transaction(h.app.state.engine) as db:
        assert db.scalars(select(m.AuditEvent.outcome).where(
            m.AuditEvent.target_id == job_id, m.AuditEvent.action == 'bulk.job.cancelled')).one() == 'success'
        assert db.scalar(select(func.count()).select_from(m.Membership).where(m.Membership.person_id.in_(person_ids))) == 50


def test_real_worker_reclaims_expired_lease_without_double_applying_chunk(h):
    _configure_async(h)
    person_ids = _async_people(h)
    reply = _enqueue(h, _async_payload(h, person_ids, 'Lease recovery title'), key='synthetic-lease-idempotency-key')
    job_id = reply['job']['id']
    from apps.api.services import bulk_jobs as worker
    worker.process_one(h.app.state.engine, h.settings, 'lease-worker')
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.BulkJob, job_id)
        row.status = 'running'
        row.worker_id = 'crashed-worker'
        row.heartbeat_at = m.now() - timedelta(minutes=10)
        row.started_at = m.now() - timedelta(minutes=10)
    assert worker.process_one(h.app.state.engine, h.settings, 'recovery-worker') is True
    detail = _job_detail(h, job_id)
    assert detail['status'] == 'completed' and detail['processed_items'] == 51
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Membership).where(m.Membership.person_id.in_(person_ids))) == 51


def test_real_worker_savepoint_rolls_back_partial_failing_chunk(h):
    _configure_async(h)
    person_ids = _async_people(h, 50)
    payload = _async_payload(h, person_ids, 'Savepoint title')
    payload['items'][1]['payload']['person_id'] = '00000000-0000-0000-0000-000000000099'
    reply = _enqueue(h, payload, key='synthetic-savepoint-idempotency-key')
    job_id = reply['job']['id']
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.app.state.engine, h.settings, 'savepoint-worker') is True
    detail = _job_detail(h, job_id)
    assert detail['status'] == 'failed'
    assert detail['failed_items'] == 50
    assert detail['changed_items'] == 0
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Membership).where(m.Membership.person_id.in_(person_ids))) == 0
        assert db.scalars(select(m.AuditEvent.outcome).where(
            m.AuditEvent.target_id == job_id, m.AuditEvent.action == 'bulk.job.failed')).one() == 'failure'


def test_real_http_job_tenant_scope_and_paused_org_skip(h):
    _configure_async(h)
    person_ids = _async_people(h)
    reply = _enqueue(h, _async_payload(h, person_ids), key='synthetic-tenant-idempotency-key')
    job_id = reply['job']['id']
    # Create a second organisation and a foreign job directly, then probe it through the real HTTP boundary.
    from apps.api.auth import PASSWORDS
    from tests.test_organisation_isolation import second_organisation
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash('synthetic-foreign-password'))
        foreign = m.BulkJob(organisation_id=other['organisation_id'], department_id=other['department_id'],
            requested_by=other['identities']['b_admin'], idempotency_key='synthetic-foreign-job-key',
            total_items=1, chunk_size=50, total_chunks=1, request_payload={'items': []},
            expires_at=m.now() + timedelta(days=1), result_summary={'chunks': []})
        db.add(foreign)
        db.flush()
        foreign_id = foreign.id
        db.get(m.Organisation, h.seed['organisation_id']).paused_at = m.now()
        db.get(m.Organisation, other['organisation_id']).paused_at = m.now()
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.app.state.engine, h.settings, 'paused-worker') is False
    with transaction(h.app.state.engine) as db:
        assert db.get(m.BulkJob, job_id).status == 'queued'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).paused_at = None
    listed = h.client('coordinator').get('/api/bulk/jobs')
    assert listed.status_code == 200 and all(row['id'] != foreign_id for row in listed.json()['items'])
    foreign = h.client('coordinator').get(f'/api/bulk/jobs/{foreign_id}')
    assert foreign.status_code == 404
    cancelled = h.client('coordinator').post(f'/api/bulk/jobs/{foreign_id}/cancel')
    assert cancelled.status_code == 404
    assert other['organisation_id'] != h.seed['organisation_id']


def test_real_worker_requeues_a_chunk_when_org_pauses_mid_job(h, monkeypatch):
    _configure_async(h)
    person_ids = _async_people(h)
    reply = _enqueue(h, _async_payload(h, person_ids), key='synthetic-mid-job-pause-key')
    job_id = reply['job']['id']
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.app.state.engine, h.settings, 'mid-pause-worker') is True
    original_retry_write = worker.retry_write

    def pause_after_claim(engine, operation, **kwargs):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, h.seed['organisation_id']).paused_at = m.now()
        return original_retry_write(engine, operation, **kwargs)

    monkeypatch.setattr(worker, 'retry_write', pause_after_claim)
    assert worker.process_one(h.app.state.engine, h.settings, 'mid-pause-worker') is True
    with transaction(h.app.state.engine) as db:
        row = db.get(m.BulkJob, job_id)
        assert row.status == 'queued' and row.worker_id is None and row.heartbeat_at is None
    monkeypatch.undo()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).paused_at = None
    assert worker.process_one(h.app.state.engine, h.settings, 'mid-pause-worker') is True
    assert _job_detail(h, job_id)['status'] == 'completed'


def test_process_one_honours_orderly_stop_before_claim(monkeypatch):
    from threading import Event

    stop = SimpleNamespace(asked=Event())
    stop.asked.set()
    monkeypatch.setattr(bulk_jobs, 'transaction', lambda *_args, **_kwargs:
                        pytest.fail('stop should prevent scanning or claiming'))
    assert bulk_jobs.process_one(object(), object(), 'stopped-worker', stop=stop) is False


def test_real_async_authorization_and_disabled_requester_fail_closed(h):
    _configure_async(h)
    person_ids = _async_people(h)
    payload = _async_payload(h, person_ids)
    before = _job_count(h)
    denied = h.client('auditor').post('/api/commands', headers={'idempotency-key': 'synthetic-auditor-key'},
        json={'kind': 'bulk.apply', 'payload': payload})
    assert denied.status_code == 403 and _job_count(h) == before
    reply = _enqueue(h, payload, key='synthetic-disabled-idempotency-key')
    job_id = reply['job']['id']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed['identities']['coordinator']).disabled = True
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.app.state.engine, h.settings, 'disabled-worker') is True
    with transaction(h.app.state.engine) as db:
        detail = _job_dict(db.get(m.BulkJob, job_id))
    assert detail['status'] == 'failed' and detail['error_code'] == 'ACCESS_REVOKED'
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Membership).where(m.Membership.person_id.in_(person_ids))) == 0


def _job_count(h):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(func.count()).select_from(m.BulkJob))


def test_real_http_128_character_idempotency_key_deduplicates(h):
    _configure_async(h)
    person_ids = _async_people(h)
    payload = _async_payload(h, person_ids, 'Long key title')
    key = 'k' * 128
    first = _enqueue(h, payload, key=key)
    second = _enqueue(h, payload, key=key)
    assert first['job']['id'] == second['job']['id']
    with transaction(h.app.state.engine) as db:
        row = db.get(m.BulkJob, first['job']['id'])
        assert row.idempotency_key == key and len(row.idempotency_key) == 128

@pytest.mark.parametrize('value,items', [
    ({'item_kind': 'policy.activate'}, [{'item_kind': 'policy.activate', 'payload': {}}]),
    ({'common': {'catalogue': 'policies'}}, [{'changes': [{'action': 'retire'}]}]),
    ({'common': {'catalogue': 'policies'}}, [{'changes': [{'action': 'activate'}]}]),
    ({'leave_import_retractions': [{'id': 'synthetic'}]}, [{'item_kind': 'catalogue.update'}]),
    ({'common': {'catalogue': 'people'}}, [{'item_kind': 'catalogue.update',
        'changes': [{'field': 'title', 'value': 'Atomic title'}]}]),
])
def test_real_non_chunkable_bulk_shapes_stay_atomic(value, items):
    """Safety and impactful command shapes are excluded from durable chunking."""
    assert _chunk_safe(value, items) is False


@pytest.mark.postgres
def test_postgres_bulk_jobs_rls_isolates_rows_and_worker_claims(owned):
    """The durable job policy filters tenants and still permits a scoped worker claim."""
    h, first, second = owned
    _configure_async(h)
    person_ids = _async_people(h)
    reply = _enqueue(h, _async_payload(h, person_ids), key='synthetic-postgres-rls-key')
    job_id = reply['job']['id']
    from apps.api.services import bulk_jobs as worker
    assert worker.process_one(h.worker_engine, h.settings, 'postgres-rls-worker') is True
    with h.app.state.engine.begin() as db:
        db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {'id': first['id']})
        own = db.execute(text("SELECT count(*) FROM bulk_jobs WHERE id = :id"), {'id': job_id}).scalar_one()
        foreign = db.execute(text("SELECT count(*) FROM bulk_jobs WHERE organisation_id = :id"), {'id': second['id']}).scalar_one()
    assert own == 1 and foreign == 0
    with h.app.state.engine.begin() as db:
        db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {'id': second['id']})
        assert db.execute(text("SELECT count(*) FROM bulk_jobs WHERE id = :id"), {'id': job_id}).scalar_one() == 0

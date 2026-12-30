"""Durable bulk-job invariants that do not require a browser or external worker process."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from apps.api.services.bulk_jobs import _chunk_safe, _job_dict
from apps.api.services import bulk_jobs
from apps.api.errors import Problem
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS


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
                           permits=lambda *_roles: False)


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
                  request_payload={'items': [{'id': 1}, {'id': 2}, {'id': 3}]}, expires_at=datetime.now(timezone.utc) + timedelta(days=1),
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
    monkeypatch.setattr(bulk_jobs, 'bind_organisation', lambda *_args: None)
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
                              cancel_requested=True, completed_at=datetime.now(timezone.utc)))
    assert projected['status'] == 'cancelled'
    assert projected['percent'] == 50.0
    assert projected['cancel_requested'] is True

"""Job lease renewals and external app heartbeats after successful database/worker passes."""
import logging
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.operations import worker_state
from apps.worker import main as worker
from . import once_a_minute


@contextmanager
def check_renewal_sql(engine, job_id, *, generation=False):
    """Count the separate control read, excluding the row locked to verify each lease."""
    statements = []
    written = threading.Event()

    def observe(connection, _cursor, statement, *_args):
        write = connection.info.get('rota_write', {})
        context = write.get('context', {})
        if context.get('job_phase') != 'heartbeat' or context.get('job_id') != job_id:
            return
        sql = ' '.join(statement.split())
        if sql.startswith('UPDATE jobs SET ') and 'progress=' in sql:
            statements.append(('progress', write['phase']))
            written.set()
        elif sql.startswith('SELECT jobs.search_control FROM jobs '):
            statements.append(('controls', write['phase']))

    event.listen(engine, 'after_cursor_execute', observe)
    try:
        yield written
    finally:
        event.remove(engine, 'after_cursor_execute', observe)
    # Progress must reach the database inside renew(), before the transaction's final flush.
    expected = [('progress', 'operation')]
    if generation:
        expected.append(('controls', 'operation'))
    assert statements and statements == expected * statements.count(expected[0])


def test_validation_renews_without_reading_search_controls(h, monkeypatch):
    engine = h.app.state.engine
    workspace = h.workspace()
    job = h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'validation'},
                    revision=workspace['revision'])['job']
    revalidate = planning.revalidate

    def wait_for_progress(*args, **kwargs):
        assert written.wait(10)
        return revalidate(*args, **kwargs)

    monkeypatch.setattr(worker, 'JOB_HEARTBEAT_SECONDS', .01)
    monkeypatch.setattr(planning, 'revalidate', wait_for_progress)
    with check_renewal_sql(engine, job['id']) as written:
        assert worker.process_one(engine, kinds=worker.CHECK_KINDS)
    with transaction(engine) as db:
        row = db.get(m.Job, job['id'])
        draft = db.get(m.Workspace, workspace['id'])
        assert row.status == 'succeeded' and row.attempts == 1
        assert row.result == {**draft.validation, 'checked_revision': draft.revision}


@pytest.fixture
def monitor(monkeypatch):
    requests, options = [], []
    client = httpx.Client

    def receive(request):
        requests.append(request)
        return httpx.Response(200)

    def connect(**kwargs):
        options.append(kwargs)
        return client(**kwargs, transport=httpx.MockTransport(receive))

    monkeypatch.setenv('FMUC_HEARTBEAT_APP_URL', 'https://heartbeat.example.test/secret-check-id')
    monkeypatch.setattr(worker.httpx, 'Client', connect)
    monkeypatch.setattr(worker, '_beat', {})
    monkeypatch.setattr(worker, '_app_beat', {})
    monkeypatch.setattr(worker, 'ALIVE_FILE', '')
    return requests, options


def test_successful_pass_pings_once_a_minute_after_database_heartbeat(h, monkeypatch, monitor):
    requests, options = monitor
    engine = h.app.state.engine
    moment = [0.0]
    monkeypatch.setattr(worker.time, 'monotonic', lambda: moment[0])
    assert not worker.process_one(engine)
    with transaction(engine) as db:
        assert db.get(m.WorkerHeartbeat, worker.WORKER_ID).last_seen_at
    assert len(requests) == 1
    moment[0] = 50.0
    assert not worker.process_one(engine)
    assert len(requests) == 1
    moment[0] = 60.0
    assert not worker.process_one(engine)
    assert len(requests) == 2
    assert all(request.method == 'GET' for request in requests)
    assert all(option == {'timeout': 3, 'follow_redirects': False, 'trust_env': False} for option in options)


def test_each_engine_reports_for_itself_when_an_address_comes_back(monkeypatch, monitor):
    monkeypatch.setattr(worker, 'id', lambda value: 1, raising=False)
    first, second = type('Engine', (), {})(), type('Engine', (), {})()
    for engine in (first, second, first):
        worker.ping_app_heartbeat(engine)
    assert len(monitor[0]) == 2


def test_a_lasting_database_fault_shows_the_worker_as_not_responding(h, monkeypatch, monitor):
    engine, now = h.app.state.engine, m.now()

    def liveness():
        with transaction(engine) as db:
            return worker_state(db, now)['worker_liveness']

    monkeypatch.setattr(worker.organisation_faults, 'lasting', lambda: True)
    worker.heartbeat(engine)
    assert liveness() == 'never_seen' and not monitor[0]
    monkeypatch.setattr(worker.organisation_faults, 'lasting', lambda: False)
    worker.heartbeat(engine)  # at once when the database serves it again
    assert liveness() == 'running' and len(monitor[0]) == 1


def test_unset_monitor_does_not_ping(h, monkeypatch, monitor):
    monkeypatch.delenv('FMUC_HEARTBEAT_APP_URL')
    assert not worker.process_one(h.app.state.engine)
    assert monitor == ([], [])


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
def test_heartbeat_upserts_at_the_same_cadence_without_a_global_lock_event(h, monkeypatch, monitor, caplog):
    engine = h.app.state.engine
    moment = [0.0]
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: moment[0]))
    statements = []

    def observe(conn, cursor, statement, parameters, context, many):
        if 'worker_heartbeats' in statement:
            statements.append(statement.split()[0])

    once_a_minute.listen(engine, observe)
    try:
        with caplog.at_level(logging.INFO, logger='rota.db'):
            for seconds in (0.0, 9.0, 10.0):
                moment[0] = seconds
                worker.heartbeat(engine)
    finally:
        once_a_minute.remove(engine, observe)

    assert statements == ['INSERT', 'INSERT']
    assert not any(record.message == 'write_lock_acquired' for record in caplog.records)
    with transaction(engine) as db:
        row = db.get(m.WorkerHeartbeat, worker.WORKER_ID)
        assert row.passes == 2 and row.started_at <= row.last_seen_at
        assert row.release == worker.build()['release']


@pytest.mark.parametrize('stage', ['dispatch_pending', 'claim_pending'])
def test_failed_loop_does_not_record_a_healthy_heartbeat(h, monkeypatch, monitor, stage):
    def fail(*args, **kwargs):
        raise RuntimeError('Database unavailable')

    monkeypatch.setattr(worker, stage, fail)
    with pytest.raises(RuntimeError, match='Database unavailable'):
        worker.process_one(h.app.state.engine)
    assert monitor == ([], [])
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.WorkerHeartbeat.worker_id)) is None


def test_failed_database_heartbeat_never_pings(h, monkeypatch, monitor):
    def fail(*args, **kwargs):
        raise RuntimeError('Database unavailable')

    monkeypatch.setattr(worker, 'retry_write', fail)
    worker.heartbeat(h.app.state.engine)
    assert monitor == ([], [])
    assert worker._beat == {}


def test_notification_dispatch_does_not_record_worker_liveness(h, monkeypatch):
    stopped = threading.Event()
    observed = []

    def dispatch(engine, settings, *, record_worker_heartbeat=True):
        observed.append(record_worker_heartbeat)
        stopped.set()
        return False

    monkeypatch.setattr(worker, 'process_push_one', dispatch)
    worker.notification_loop(h.app.state.engine, h.settings, stopped)
    assert observed == [False]
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.WorkerHeartbeat.worker_id)) is None


def test_monitor_failure_is_bounded_and_logs_no_url(h, monkeypatch, monitor, caplog):
    def fail(request):
        raise httpx.ConnectTimeout(str(request.url))

    transport = httpx.MockTransport(fail)
    monkeypatch.setattr(worker.httpx, 'MockTransport', lambda receive: transport)
    with caplog.at_level(logging.WARNING):
        assert not worker.process_one(h.app.state.engine)
    assert any(record.message == 'app_heartbeat_failed' and record.error_code == 'ConnectTimeout'
               for record in caplog.records)
    assert 'secret-check-id' not in caplog.text and 'heartbeat.example.test' not in caplog.text


def test_monitor_does_not_follow_redirects(h, monkeypatch, monitor):
    requests = []

    def redirect(request):
        requests.append(request)
        return httpx.Response(302, headers={'location': 'https://other.example.test/secret-check-id'})

    transport = httpx.MockTransport(redirect)
    monkeypatch.setattr(worker.httpx, 'MockTransport', lambda receive: transport)
    assert not worker.process_one(h.app.state.engine)
    assert len(requests) == 1 and requests[0].url.host == 'heartbeat.example.test'


def test_long_running_job_pings_from_its_valid_database_lease(h, monkeypatch, monitor):
    workspace = h.workspace()
    h.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
              revision=workspace['revision'])
    pinged = threading.Event()
    heartbeat = worker.ping_app_heartbeat

    def observed(engine):
        heartbeat(engine)
        pinged.set()

    monkeypatch.setattr(worker, 'ping_app_heartbeat', observed)

    def scheduler(snapshot, *, progress, cancelled):
        assert pinged.wait(8), 'Active job did not report a healthy database lease'
        assert not cancelled()
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    assert worker.process_one(h.app.state.engine, scheduler=scheduler)
    assert len(monitor[0]) == 1


def test_alive_file_failure_does_not_stop_work_or_disclose_path_and_recovers(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(worker, '_alive_file_retry_at', None, raising=False)
    alive = tmp_path / 'private-mount' / 'worker-alive'
    monkeypatch.setattr(worker, 'ALIVE_FILE', str(alive))
    moment = [0]
    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: moment[0]))
    for _ in range(2):
        worker.heartbeat(None, record_worker=False)
    assert [(r.message, r.error_code) for r in caplog.records] == [('worker_alive_file_failed', 'FileNotFoundError')]
    assert 'private-mount' not in repr([r.__dict__ for r in caplog.records])
    alive.parent.mkdir()
    moment[0] += 60
    monkeypatch.setattr(worker.organisation_faults, 'lasting', lambda: True)
    worker.heartbeat(None, record_worker=False)
    assert not alive.exists()
    monkeypatch.setattr(worker.organisation_faults, 'lasting', lambda: False)
    worker.heartbeat(None, record_worker=False)
    assert alive.read_text()

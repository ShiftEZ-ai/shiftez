import asyncio
from concurrent.futures import ThreadPoolExecutor
import io
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import event, text

from apps.api import db
from apps.api.logging_setup import CallbackSecretsFilter, JsonFormatter, configure_logging
from apps.api.services.planning_preparation import RollbackPreparation
from packages.web_assets import bundle_directory


def capture():
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter())
    logger = logging.getLogger("rota.api")
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    return stream, lambda: logger.removeHandler(handler)


def test_request_entry_and_response_with_correlation_and_no_secrets(h):
    client = h.client("coordinator")
    stream, stop = capture()
    try:
        # A current bundle names itself; one without the header adds a legacy_web_client line (test_legacy_web_client.py).
        response = client.get("/api/me", headers={"authorization": "Bearer hunter2-token", "X-Rota-Client": bundle_directory().name})
    finally:
        stop()
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    assert [line["message"] for line in lines] == ["http_request_started", "http_request"]
    assert lines[0]["path"] == "/api/me" and lines[0]["method"] == "GET"
    assert lines[0]["correlation_id"] == response.headers["x-correlation-id"]
    line = lines[1]
    assert line["message"] == "http_request" and line["status"] == 200 and line["route"] == "/api/me"
    assert line["correlation_id"] == response.headers["x-correlation-id"]
    assert line["identity_id"] == h.seed["identities"]["coordinator"] and {"ts", "level", "logger", "duration_ms", "response_bytes", "db_time_ms"} <= line.keys()
    text = stream.getvalue()
    for secret in [*client.cookies.values(), client.headers["x-csrf-token"], "hunter2-token"]:
        assert secret not in text


def test_request_log_carries_refresh_correlation_without_body_or_cookie(h):
    stream, stop = capture()
    try:
        response = h.client("coordinator").get('/api/me', headers={'X-Refresh-Correlation-ID': 'refresh-42'})
    finally:
        stop()
    line = next(line for line in map(json.loads, stream.getvalue().splitlines()) if line.get('route') == '/api/me')
    assert response.status_code == 200 and line['refresh_correlation_id'] == 'refresh-42'
    assert line['response_bytes'] > 0 and line['db_time_ms'] >= 0
    assert line['write_lock_wait_ms'] == 0


def test_logged_write_lock_wait_overlaps_database_time_and_keeps_correlation(h, monkeypatch):
    client = h.client("coordinator")
    engine = h.app.state.engine
    now = 1.0
    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: now))

    def advance(connection, cursor, statement, *_args):
        nonlocal now
        if statement == "BEGIN IMMEDIATE":
            now += 0.125
        elif statement == "SELECT 1":
            now += 0.25

    @h.app.get("/api/write-timing")
    def write_timing():
        with db.transaction(engine, write=True) as session:
            return session.scalar(text("SELECT 1"))

    stream, stop = capture()
    event.listen(engine, "before_cursor_execute", advance)
    try:
        response = client.get("/api/write-timing")
    finally:
        event.remove(engine, "before_cursor_execute", advance)
        stop()
    assert response.status_code == 200
    line, = (row for row in map(json.loads, stream.getvalue().splitlines()) if row["message"] == "http_request")
    assert line["correlation_id"] == response.headers["x-correlation-id"]
    assert (line["write_lock_wait_ms"], line["db_time_ms"]) == (125, 375)


@pytest.mark.parametrize("timeout", [False, True], ids=["acquired", "timed-out"])
def test_request_writer_wait_includes_sqlite_preparation(monkeypatch, timeout):
    now = 1.0
    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: now))
    engine = Mock(_proxied=None)
    engine.dialect.name = "sqlite"
    engine.get_execution_options.return_value = {"rota_write_settings": db.Settings(environment="test")}
    connection = engine.connect.return_value
    connection.info = {}
    session = Mock(info={})
    session.connection.return_value = connection
    monkeypatch.setattr(db, "Session", lambda *args, **kwargs: session)

    def execute(statement):
        nonlocal now
        assert str(statement) == "BEGIN IMMEDIATE"
        if "rota_write" in connection.info:
            now += 0.25
            return
        assert connection.info["rota_read_deadline"]["serializing"] is True
        now += 0.125
        if timeout:
            raise db.DatabaseWriteTimeout()

    session.execute.side_effect = execute
    work = db.RequestDatabase(lambda: None, ms=375)
    token = db.request_database.set(work)
    try:
        with pytest.raises(db.DatabaseWriteTimeout if timeout else RollbackPreparation):
            with db.transaction(engine, deadline=10) as reader:
                state = connection.info["rota_read_deadline"]
                with db.waiting_for_writer(reader):
                    reader.execute(text("BEGIN IMMEDIATE"))
                now += 1  # Preparation work after acquisition is outside the wait.
                raise RollbackPreparation()
        assert state["serializing"] is False
        assert (work.write_lock_wait_ms, work.ms) == (125, 375)
        if not timeout:
            with pytest.raises(RollbackPreparation):
                with db.transaction(engine, write=True, deadline=10):
                    raise RollbackPreparation()
            assert (work.write_lock_wait_ms, work.ms) == (375, 375)
    finally:
        db.request_database.reset(token)


def test_request_writer_wait_counts_contended_attempts_once(monkeypatch):
    """Advance only the database clock, without a live server or real waits."""
    now = 1.0
    monkeypatch.setattr(db, "time", SimpleNamespace(monotonic=lambda: now))
    engine = Mock(_proxied=None)
    engine.dialect.name = "postgresql"
    engine.get_execution_options.return_value = {"rota_write_settings": db.Settings(environment="test")}
    engine.connect.return_value.info = {}
    session = Mock(info={})
    monkeypatch.setattr(db, "Session", lambda *args, **kwargs: session)
    monkeypatch.setattr(db, "_advisory_blockers", lambda *args: [])

    def execute(statement, params):
        nonlocal now
        if "pg_try_advisory" in str(statement):
            return SimpleNamespace(one=lambda: (False, 42))
        now += 0.125
        if timeout:
            raise db.DatabaseWriteTimeout()

    session.execute.side_effect = execute
    work = db.RequestDatabase(lambda: None)
    token = db.request_database.set(work)
    try:
        timeout = True
        with pytest.raises(db.DatabaseWriteTimeout):
            with db.transaction(engine, write=True):
                pytest.fail("operation ran without the lock")
        assert work.write_lock_wait_ms == 125
        timeout = False
        with pytest.raises(ValueError, match="after acquisition"):
            with db.transaction(engine, write=True):
                now += 1
                raise ValueError("after acquisition")
        assert work.write_lock_wait_ms == 250
        assert work.ms == 0
    finally:
        db.request_database.reset(token)


@pytest.mark.parametrize("message", ["kaboom", "No response returned."])
def test_unhandled_error_logs_the_reference_the_user_sees_with_a_stack(h, message):
    @h.app.get("/api/boom")
    def boom():
        raise RuntimeError(message)
    client = h.client("coordinator")
    stream, stop = capture()
    try:
        response = client.get("/api/boom")
    finally:
        stop()
    assert response.status_code == 500
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    reference = response.json()["correlation_id"]
    assert [x["message"] for x in lines] == ["http_request_started", "unhandled_error", "http_request"]
    assert all(x["correlation_id"] == reference for x in lines)
    assert "RuntimeError" in lines[1]["stack"] and all(x["level"] == "ERROR" for x in lines[1:])


def test_client_disconnect_while_receiving_body_is_info_not_server_error(h):
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.4"}, "http_version": "1.1",
             "method": "POST", "scheme": "http", "path": "/api/commands", "raw_path": b"/api/commands",
             "query_string": b"", "root_path": "", "client": ("127.0.0.1", 1234), "server": ("localhost", 80),
             "headers": [(b"host", b"localhost"), (b"origin", h.settings.public_origin.encode()),
                         (b"content-type", b"application/json")]}
    incoming = iter([{"type": "http.request", "body": b'{"kind":"workspace.check"', "more_body": True},
                     {"type": "http.disconnect"}])
    sent = []

    async def receive():
        return next(incoming)

    async def send(message):
        sent.append(message)

    stream, stop = capture()
    try:
        # A synchronous browser fixture may already own this worker thread's event loop.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(asyncio.run, h.app(scope, receive, send)).result()
    finally:
        stop()
    lines = [json.loads(x) for x in stream.getvalue().splitlines()]
    assert [line["message"] for line in lines] == ["http_request_started", "client_aborted"]
    line = lines[1]
    assert line["message"] == "client_aborted" and line["level"] == "INFO" and line["status"] == 499
    assert line["method"] == "POST" and line["error_code"] == "CLIENT_ABORTED" and "stack" not in line
    assert sent[0]["status"] == 499
    assert dict(sent[0]["headers"])[b"x-correlation-id"].decode() == line["correlation_id"]


def test_configure_logging_keeps_httpx_clients_at_warning_with_callback_redaction():
    configure_logging()
    for name in ("httpx", "httpx2"):
        logger = logging.getLogger(name)
        assert logger.level == logging.WARNING
        assert any(isinstance(item, CallbackSecretsFilter) for item in logger.filters)


def test_exception_stack_keeps_type_and_frames_but_drops_exception_text():
    stream, stop = capture()
    try:
        try:
            private_input = "SYNTHETIC-PRIVATE-INPUT"
            raise ValueError(private_input)
        except ValueError:
            logging.getLogger("rota.api").exception("operation_failed", extra={"error_code": "ValueError"})
    finally:
        stop()
    line = json.loads(stream.getvalue())
    assert "ValueError" in line["stack"]
    assert "test_exception_stack_keeps_type_and_frames" in line["stack"]
    assert "SYNTHETIC-PRIVATE-INPUT" not in stream.getvalue()

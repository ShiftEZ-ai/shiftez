"""Synthetic request completions only. No HTTP server, database or external collector."""

import asyncio
from contextlib import closing
from datetime import UTC, datetime
import json
import logging
from pathlib import Path
import socket
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import Request, Response
from starlette.requests import ClientDisconnect

from apps.api import request_timing
from apps.api.request_timing import RequestTimings
from apps.api.settings import Settings


TEMPLATE = "/reset/{token}"
EVENT = dict(message="http_request", method="GET", route=TEMPLATE, status=200,
             duration_ms=1.0, db_time_ms=0.25, write_lock_wait_ms=0.0)
PACKET = (
    b'{"logger":"rota.api","message":"http_request","ts":"2026-10-03T07:00:00.123+00:00",'
    b'"method":"GET","route":"/reset/{token}","status":200,'
    b'"duration_ms":1,"db_time_ms":0.25,"write_lock_wait_ms":0}'
)


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    def now(zone):
        assert zone is UTC
        return datetime(2026, 10, 3, 7, 0, 0, 123456, tzinfo=UTC)

    monkeypatch.setattr(request_timing, "datetime", SimpleNamespace(now=now))
    monkeypatch.setattr(request_timing, "time", SimpleNamespace(monotonic=lambda: 0))


@pytest.fixture
def collector():
    # pytest's generated per-test directory can exceed sockaddr_un.sun_path.
    with TemporaryDirectory(dir="/tmp") as directory:
        path = str(Path(directory) / "collector.sock")
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as receiver:
            receiver.bind(path)
            receiver.setblocking(False)
            yield path, receiver


@pytest.fixture
def stream(collector):
    with closing(RequestTimings(collector[0], [SimpleNamespace(path=TEMPLATE)])) as timings:
        yield timings


def assert_empty(receiver):
    with pytest.raises(BlockingIOError):
        receiver.recv(4096)


def test_exact_datagram_ignores_mixed_logs_and_output(collector, stream, capsys):
    _, receiver = collector
    logging.getLogger("rota.api").warning("http_request", extra={"route": "/private", "status": 200})
    logging.getLogger("rota.worker").warning("client_aborted")
    print("unrelated stdout")
    print("unrelated stderr", file=sys.stderr)
    assert_empty(receiver)
    capsys.readouterr()
    stream.emit(**EVENT)
    assert receiver.recv(4096) == PACKET
    assert_empty(receiver)
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"])
def test_approved_methods_and_status_boundaries(stream, collector, method):
    _, receiver = collector
    for status in (100, 599):
        stream.emit(**{**EVENT, "method": method, "status": status})
        assert json.loads(receiver.recv(4096)) == {**json.loads(PACKET), "method": method, "status": status}
    assert_empty(receiver)


@pytest.mark.parametrize(("field", "bad"), [
    ("method", "get"), ("method", "CONNECT"), ("method", "TRACE"), ("method", "GET\n"),
    ("method", ["POST"]), ("message", "http_request_started"), ("message", "client_aborted"),
    ("route", "/reset/synthetic"), ("route", "/unregistered/{token}"), ("route", TEMPLATE + "?q=x"),
    ("route", None), ("route", {"path": TEMPLATE}), ("status", 99), ("status", 600),
    ("status", True), ("status", 200.0), ("status", "200"),
])
def test_reject_unapproved_inputs_before_send(stream, collector, field, bad):
    stream.emit(**{**EVENT, field: bad})
    assert stream.dropped == 1
    assert_empty(collector[1])


@pytest.mark.parametrize("field", ["duration_ms", "db_time_ms", "write_lock_wait_ms"])
@pytest.mark.parametrize("bad", [None, True, "0", -0.001, float("inf"), float("-inf"), float("nan"), 2**53])
def test_reject_bad_timings_before_rounding(stream, collector, field, bad):
    stream.emit(**{**EVENT, field: bad})
    assert stream.dropped == 1
    assert_empty(collector[1])


def test_utf8_template_rounding_and_negative_zero(collector):
    template = "/résumé/{item}"
    with closing(RequestTimings(collector[0], [SimpleNamespace(path=template)])) as timings:
        timings.emit(**{**EVENT, "route": template, "duration_ms": 1.999, "db_time_ms": 0.254,
                        "write_lock_wait_ms": -0.0})
    assert collector[1].recv(4096) == PACKET.replace(TEMPLATE.encode(), template.encode()).replace(
        b'"duration_ms":1', b'"duration_ms":2')


@pytest.mark.parametrize("template", [
    "/route?token=private", "/route#private", "//private.test/path", "https://private.test", "/a\nb",
    "/" + "é" * 128,
])
def test_reject_even_registered_unsafe_or_oversized_templates(collector, template):
    with closing(RequestTimings(collector[0], [SimpleNamespace(path=template)])) as timings:
        timings.emit(**{**EVENT, "route": template})
        assert timings.dropped == 1
    assert_empty(collector[1])


@pytest.mark.parametrize("path", [
    "relative.sock", "@abstract", "\x00abstract", "/dev/log", "/run/systemd/journal/socket",
    "/run/systemd/journal/test.sock", "/proc/self/fd/1.sock", "/run/../test.sock",
    "/run//test.sock", "/run/test.sock\x00", "/run/test.sock\n", "udp://example.invalid",
    "/" + "a" * 98 + ".sock",
])
def test_settings_refuse_invalid_destination_without_echo(monkeypatch, path):
    if "\x00" in path:
        settings = Settings(environment="test", request_timing_socket=path)
    else:
        monkeypatch.setenv("ROTA_REQUEST_TIMING_SOCKET", path)
        settings = Settings.from_env()
    with pytest.raises(RuntimeError, match="ROTA_REQUEST_TIMING_SOCKET") as error:
        settings.check()
    assert path not in str(error.value)


def test_only_a_dedicated_socket_is_accepted(collector):
    path, receiver = collector
    alias = Path(path).with_name("alias.sock")
    alias.symlink_to(path)
    loop = Path(path).with_name("loop.sock")
    loop.symlink_to(loop)
    file = Path(path).with_name("file.sock")
    file.write_bytes(b"untouched")
    for target in (alias, loop, file):
        with closing(RequestTimings(str(target), [SimpleNamespace(path=TEMPLATE)])) as timings:
            timings.emit(**EVENT)
            assert timings.dropped == 1
    assert file.read_bytes() == b"untouched"
    assert_empty(receiver)


def test_unavailable_collector_reconnects_without_replay(collector, stream, monkeypatch, caplog):
    path, receiver = collector
    Path(path).unlink()
    stream.emit(**EVENT)
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as replacement:
        replacement.bind(path)
        replacement.setblocking(False)
        stream.emit(**EVENT)
        assert_empty(replacement)
        monkeypatch.setattr(request_timing.time, "monotonic", lambda: 1)
        stream.emit(**EVENT)
        assert replacement.recv(4096) == PACKET
        assert_empty(replacement)
    assert_empty(receiver)
    assert stream.dropped == 2
    assert [(r.msg, r.dropped) for r in caplog.records] == [
        ("request_timing_dropped", 1), ("request_timing_dropped", 2)]
    assert path not in caplog.text


def test_restart_after_successful_send_discards_failed_event(collector, stream, monkeypatch):
    path, receiver = collector
    stream.emit(**EVENT)
    assert receiver.recv(4096) == PACKET
    receiver.close()
    Path(path).unlink()
    stream.emit(**{**EVENT, "status": 503})
    assert stream.dropped == 1
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as replacement:
        replacement.bind(path)
        replacement.setblocking(False)
        monkeypatch.setattr(request_timing.time, "monotonic", lambda: 1)
        stream.emit(**EVENT)
        assert replacement.recv(4096) == PACKET
        assert_empty(replacement)


def test_backpressure_drops_without_retry_or_payload_fallback(collector, stream, monkeypatch, caplog):
    sender = Mock()
    sender.send.side_effect = [BlockingIOError("private")] * 5 + [len(PACKET)]
    factory = Mock(return_value=sender)
    monkeypatch.setattr(request_timing, "socket", SimpleNamespace(
        socket=factory, AF_UNIX=socket.AF_UNIX, SOCK_DGRAM=socket.SOCK_DGRAM))
    for _ in range(6):
        stream.emit(**EVENT)
    stream.close()
    factory.assert_called_once_with(socket.AF_UNIX, socket.SOCK_DGRAM)
    sender.setblocking.assert_called_once_with(False)
    sender.connect.assert_called_once_with(collector[0])
    sender.close.assert_called_once_with()
    assert sender.send.call_count == 6
    assert stream.dropped == 5
    assert [(r.msg, r.dropped, r.exc_info) for r in caplog.records] == [
        ("request_timing_dropped", n, None) for n in (1, 2, 4)]
    assert all(value not in caplog.text for value in ("private", TEMPLATE, collector[0], "http_request"))


def test_short_send_is_loss_and_closes_sender(stream, monkeypatch):
    sender = Mock()
    sender.send.return_value = 1
    monkeypatch.setattr(request_timing, "socket", SimpleNamespace(
        socket=lambda *_: sender, AF_UNIX=socket.AF_UNIX, SOCK_DGRAM=socket.SOCK_DGRAM))
    stream.emit(**EVENT)
    sender.send.assert_called_once_with(PACKET)
    sender.close.assert_called_once_with()
    assert stream.dropped == 1


@pytest.mark.parametrize("stage", ["socket", "connect"])
def test_open_failure_is_counted_without_exposing_destination(stream, collector, monkeypatch, caplog, stage):
    sender = Mock()
    factory = Mock(return_value=sender)
    if stage == "socket":
        factory.side_effect = OSError("private-failure")
    else:
        sender.connect.side_effect = BlockingIOError("private-failure")
    monkeypatch.setattr(request_timing, "socket", SimpleNamespace(
        socket=factory, AF_UNIX=socket.AF_UNIX, SOCK_DGRAM=socket.SOCK_DGRAM))
    stream.emit(**EVENT)
    stream.emit(**EVENT)
    assert stream.dropped == 2
    assert factory.call_count == 1
    assert sender.close.call_count == int(stage == "connect")
    sender.send.assert_not_called()
    assert caplog.messages == ["request_timing_dropped"] * 2
    assert "private-failure" not in caplog.text and collector[0] not in caplog.text
    assert_empty(collector[1])


@pytest.fixture
def timing_app(monkeypatch, collector):
    from apps.api import live, main

    for name in ("configure", "attach", "listen", "detach"):
        monkeypatch.setattr(live, name, Mock())
    monkeypatch.setattr(main, "background_io", AsyncMock(return_value="done"))
    monkeypatch.setattr(main, "signal", Mock(SIGTERM=15, SIGINT=2))

    senders = []

    def capture_sender(path, routes):
        sender = RequestTimings(path, routes)
        senders.append(sender)
        return sender

    monkeypatch.setattr(main, "RequestTimings", capture_sender)
    monkeypatch.setenv("ROTA_REQUEST_TIMING_SOCKET", collector[0])

    def create():
        app = main.create_app(Settings.from_env(), engine=Mock())
        return app, senders[-1]

    yield create
    for sender in senders:
        sender.close()


@pytest.fixture
def guard(monkeypatch, timing_app):
    """Exercise the real middleware and registered routes with an in-memory downstream reply."""
    from apps.api import main

    app, _ = timing_app()
    settings = app.state.settings
    dispatch, = (item.kwargs["dispatch"] for item in app.user_middleware
                 if "dispatch" in item.kwargs and item.kwargs["dispatch"].__name__ == "guard")

    def request(path, *, method="GET", failure=None):
        scope = {
            "type": "http", "method": method, "path": path, "scheme": "http",
            "query_string": b"code=private-query", "server": ("localhost", 80),
            "headers": [
                (b"host", b"localhost"), (b"origin", settings.public_origin.encode()),
                (b"x-refresh-correlation-id", b"private-refresh"), (b"x-trace-id", b"private-trace"),
                (b"authorization", b"Bearer private-token"), (b"cookie", b"private-cookie=secret"),
            ],
        }
        now = 1.0
        monkeypatch.setattr(main, "time", SimpleNamespace(monotonic=lambda: now))

        async def downstream(request):
            nonlocal now
            now += 0.125
            request.state.database.ms = 37.5
            request.state.database.write_lock_wait_ms = 12.5
            request.state.identity_id = "private-identity"
            request.state.department_id = "private-department"
            request.state.organisation_id = "private-organisation"
            request.state.error_code = "private-code"
            # Neither the raw URL nor a downstream scope mutation is a trusted template.
            request.scope["route"] = SimpleNamespace(path="/private-scope")
            if failure is not None:
                raise failure
            return Response("private-body", status_code=404 if path == "/unknown-private" else 200)

        return asyncio.run(dispatch(Request(scope), downstream))

    return request


@pytest.mark.parametrize(("path", "method", "failure", "message", "status", "route"), [
    ("/reset/synthetic-id", "GET", None, "http_request", 200, TEMPLATE),
    ("/metrics", "GET", None, "http_request", 200, "/metrics"),
    ("/unknown-private", "GET", None, "http_request", 404, "unmatched"),
    ("/api/me", "GET", RuntimeError("private-error"), "http_request", 500, "/api/me"),
    ("/api/commands", "POST", ClientDisconnect(), "client_aborted", 499, "/api/commands"),
])
def test_completion_is_fresh_projection(guard, collector, caplog, path, method, failure, message, status, route):
    with caplog.at_level(logging.INFO, logger="rota.api"):
        response = guard(path, method=method, failure=failure)
    assert response.status_code == status
    ordinary, = (r for r in caplog.records if r.msg == message)
    assert ordinary.correlation_id == response.headers["x-correlation-id"]
    assert ordinary.identity_id == "private-identity"
    assert ordinary.department_id == "private-department"
    assert ordinary.refresh_correlation_id == "private-refresh"
    assert ordinary.route == "/private-scope"
    assert (ordinary.duration_ms, ordinary.db_time_ms, ordinary.write_lock_wait_ms) == (125, 37.5, 12.5)
    expected = {
        "logger": "rota.api", "message": message, "ts": "2026-10-03T07:00:00.123+00:00",
        "method": method, "route": route, "status": status,
        "duration_ms": 125, "db_time_ms": 37.5, "write_lock_wait_ms": 12.5,
    }
    assert collector[1].recv(4096) == json.dumps(expected, separators=(",", ":")).encode()
    assert_empty(collector[1])


def test_unknown_method_does_not_reach_collector(guard, collector, caplog):
    response = guard("/api/me", method="PRIVATE")
    assert response.status_code == 200
    assert "request_timing_dropped" in caplog.messages
    assert_empty(collector[1])


def test_unavailable_socket_does_not_change_response_or_log_event_contents(guard, collector, caplog):
    Path(collector[0]).unlink()
    response = guard("/reset/synthetic-id")
    assert response.status_code == 200
    assert response.body == b"private-body"
    assert "x-correlation-id" in response.headers
    assert caplog.messages.count("request_timing_dropped") == 1
    assert collector[0] not in caplog.text
    assert_empty(collector[1])


def test_disabled_by_default_does_not_create_sender(monkeypatch):
    from apps.api import main

    factory = Mock(side_effect=AssertionError("unexpected sender"))
    monkeypatch.setattr(main, "RequestTimings", factory)
    monkeypatch.delenv("ROTA_REQUEST_TIMING_SOCKET", raising=False)
    settings = Settings.from_env()
    assert settings.request_timing_socket == ""
    app = main.create_app(settings, engine=Mock())
    assert app.state.request_timing_receipt() is None
    factory.assert_not_called()


async def run_lifespan(app, work=None, *, fail_ack=False):
    async def receive():
        if not sent:
            return {"type": "lifespan.startup"}
        if work:
            await work()
        return {"type": "lifespan.shutdown"}

    async def send(message):
        assert app.state.request_timing_receipt() is None
        sent.append(message["type"])
        if fail_ack and message["type"] == "lifespan.shutdown.complete":
            raise RuntimeError("shutdown acknowledgement failed")

    sent = []
    await app({"type": "lifespan"}, receive, send)
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]


def test_clean_receipt_is_one_shot_and_per_sender(timing_app, collector):
    app, stream = timing_app()
    idle, _ = timing_app()
    receipt = app.state.request_timing_receipt
    assert receipt() is None

    async def work():
        stream.emit(**EVENT)
        assert collector[1].recv(4096) == PACKET
        assert receipt() is None

    asyncio.run(run_lifespan(app, work))
    asyncio.run(run_lifespan(idle))
    assert idle.state.request_timing_receipt() == {"attempted": 0, "dropped": 0}
    assert receipt() == {"attempted": 1, "dropped": 0}
    assert receipt() is None
    assert_empty(collector[1])


def test_receipt_counts_invalid_failed_backoff_and_reconnected_sends(timing_app, monkeypatch, collector):
    app, stream = timing_app()
    sender = Mock()
    sender.send.side_effect = [BlockingIOError(), 1, OSError()]

    async def work():
        stream.emit(**{**EVENT, "status": True})
        stream.emit(**{**EVENT, "db_time_ms": -1})
        with monkeypatch.context() as patch:
            patch.setattr(request_timing, "socket", SimpleNamespace(
                socket=lambda *_: sender, AF_UNIX=socket.AF_UNIX, SOCK_DGRAM=socket.SOCK_DGRAM))
            stream.emit(**EVENT)  # backpressure
            stream.emit(**EVENT)  # short send closes the socket
            sender.close.assert_called_once_with()
            assert app.state.request_timing_receipt() is None
            stream.emit(**EVENT)  # backoff
            patch.setattr(request_timing.time, "monotonic", lambda: 1)
            stream.emit(**EVENT)  # failed send
            assert sender.send.call_count == 3
        monkeypatch.setattr(request_timing.time, "monotonic", lambda: 2)
        stream.emit(**EVENT)  # reconnect
        assert collector[1].recv(4096) == PACKET
        assert_empty(collector[1])

    asyncio.run(run_lifespan(app, work))
    assert app.state.request_timing_receipt() == {"attempted": 7, "dropped": 6}


def test_interrupted_or_failed_shutdown_never_certifies_counts(timing_app):
    async def interrupt():
        raise asyncio.CancelledError

    app, _ = timing_app()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_lifespan(app, interrupt))
    assert app.state.request_timing_receipt() is None
    asyncio.run(run_lifespan(app))
    assert app.state.request_timing_receipt() is None

    app, _ = timing_app()
    with pytest.raises(RuntimeError, match="acknowledgement failed"):
        asyncio.run(run_lifespan(app, fail_ack=True))
    assert app.state.request_timing_receipt() is None


@pytest.mark.parametrize("in_flight", [False, True])
def test_receipt_requires_request_drain_before_shutdown(timing_app, in_flight):
    app, _ = timing_app()

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def send(message):
            if message["type"] == "http.response.start" and in_flight:
                started.set()
                await release.wait()

        async def launch():
            scope = {"type": "http", "method": "GET", "path": "/health/live",
                     "headers": [(b"host", b"localhost")], "query_string": b""}
            task = group.create_task(app(scope, AsyncMock(return_value={"type": "http.request"}), send))
            if in_flight:
                await started.wait()
            else:
                await task

        async with asyncio.TaskGroup() as group:
            await run_lifespan(app, launch)
            if in_flight:
                assert app.state.request_timing_receipt() is None
                release.set()

    asyncio.run(scenario())
    expected = None if in_flight else {"attempted": 1, "dropped": 0}
    assert app.state.request_timing_receipt() == expected

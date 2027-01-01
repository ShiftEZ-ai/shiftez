"""Offline checks for the GitHub repository GET and its single request budget."""
import asyncio
from datetime import UTC, datetime
import json
import logging
import ssl
from unittest.mock import Mock

import httpcore
import httpx
import pytest

from apps.api.logging_setup import JsonFormatter
from apps.api.services import github_integrations as github
from .test_github_integrations import REPO, TOKEN, mock_repository_get


EXPIRY = datetime(2030, 1, 1, 9, 30, tzinfo=UTC)
HEADERS = {"github-authentication-token-expiration": EXPIRY.isoformat()}


@pytest.fixture
def remote(monkeypatch, caplog):
    clock = Mock(return_value=100.0)
    pauses = []

    def advance(seconds):
        pauses.append(seconds)
        clock.return_value += seconds

    get = Mock()
    monkeypatch.setattr(github, "monotonic", clock)
    monkeypatch.setattr(github, "sleep", advance)
    mock_repository_get(monkeypatch, get)
    caplog.set_level(logging.INFO, logger=github.__name__)
    return clock, pauses, get


def measurement(caplog):
    record, = [r for r in caplog.records if r.name == github.__name__]
    event = json.loads(JsonFormatter().format(record))
    for field in ("ts", "level", "logger"):
        del event[field]
    return event


def test_transient_get_recovers_with_one_budget_and_one_public_safe_measurement(remote, caplog):
    clock, pauses, get = remote

    def request(url, **kwargs):
        clock.return_value += 0.25
        if get.call_count == 1:
            raise httpx.ReadTimeout(f"{url} {TOKEN}")
        if get.call_count == 2:
            return httpx.Response(503, text=TOKEN)
        return httpx.Response(200, json={"has_issues": True, "message": TOKEN}, headers=HEADERS)

    get.side_effect = request
    assert github.check_repository(REPO, TOKEN, deadline=102) == (True, EXPIRY)
    assert pauses == [0.1, 0.2]
    assert [call.kwargs["timeout"] for call in get.call_args_list] == pytest.approx([2, 1.65, 1.2])
    assert measurement(caplog) == {"message": "github_repository_check", "outcome": "ok",
                                   "attempts": 3, "duration_ms": 1050}


@pytest.mark.parametrize("failure, outcome", [
    (httpx.ConnectError(TOKEN), "network"), (httpx.ReadTimeout(TOKEN), "timeout"),
    (httpx.Response(502, text=TOKEN), "transient"),
])
def test_retries_stop_after_three_attempts_and_share_the_original_limit(remote, caplog, failure, outcome):
    _, pauses, get = remote
    get.side_effect = [failure] * 3
    assert github.check_repository(REPO, TOKEN, deadline=300) == (False, None)
    assert pauses == [0.1, 0.2]
    assert [call.kwargs["timeout"] for call in get.call_args_list] == pytest.approx([15, 14.9, 14.7])
    assert measurement(caplog) == {"message": "github_repository_check", "outcome": outcome,
                                   "attempts": 3, "duration_ms": 300}


@pytest.mark.parametrize("status, outcome", [
    (301, "rejected"), (400, "rejected"), (401, "access_denied"), (403, "access_denied"),
    (404, "rejected"), (422, "rejected"), (429, "rate_limited"), (501, "rejected"),
])
def test_rejections_return_expiry_without_retry(remote, caplog, status, outcome):
    _, pauses, get = remote
    get.return_value = httpx.Response(status, headers=HEADERS, text=TOKEN)
    assert github.check_repository(REPO, TOKEN, deadline=101) == (False, EXPIRY)
    assert get.call_count == 1 and not pauses
    assert measurement(caplog)["outcome"] == outcome


@pytest.mark.parametrize("response, outcome", [
    (httpx.Response(200, json={"has_issues": True, "permissions": {"push": False}}), "ok"),
    (httpx.Response(200, json={"has_issues": True}, headers={"x-ratelimit-remaining": "0"}), "ok"),
    (httpx.Response(302, headers={"location": "https://example.invalid/other"}), "rejected"),
    (httpx.Response(200, json={"has_issues": False}), "disabled"),
    (httpx.Response(200, json={"has_issues": 1}), "invalid"),
    (httpx.Response(200, content=TOKEN.encode()), "invalid"),
    (httpx.Response(503, headers={"retry-after": "45"}), "rejected"),
    (httpx.Response(503, headers={"x-ratelimit-remaining": "0"}), "rate_limited"),
    (httpx.RemoteProtocolError(TOKEN), "invalid"),
])
def test_healthy_or_terminal_reply_is_final(remote, caplog, response, outcome):
    _, pauses, get = remote
    get.side_effect = [response]
    assert github.check_repository(REPO, TOKEN, deadline=102) == (outcome == "ok", None)
    assert get.call_count == 1 and not pauses
    assert measurement(caplog) == {"message": "github_repository_check", "outcome": outcome,
                                   "attempts": 1, "duration_ms": 0}


def test_certificate_failures_are_permanent(remote):
    _, pauses, get = remote
    failure = httpx.ConnectError(TOKEN)
    failure.__cause__ = ssl.SSLCertVerificationError(TOKEN)
    get.side_effect = failure
    assert github.check_repository(REPO, TOKEN, deadline=102) == (False, None)
    assert get.call_count == 1 and not pauses


def test_no_get_after_deadline_and_no_backoff_if_it_cannot_fit(remote):
    _, pauses, get = remote
    get.return_value = httpx.Response(503, headers=HEADERS)
    assert github.check_repository(REPO, TOKEN, deadline=100) == (False, None)
    get.assert_not_called()
    assert github.check_repository(REPO, TOKEN, deadline=100.05) == (False, EXPIRY)
    assert get.call_count == 1 and not pauses


def test_deadline_expiring_during_backoff_prevents_the_next_get(remote, monkeypatch):
    clock, _, get = remote
    get.return_value = httpx.Response(504)

    def oversleep(delay):
        clock.return_value = 103

    monkeypatch.setattr(github, "sleep", oversleep)
    assert github.check_repository(REPO, TOKEN, deadline=102) == (False, None)
    assert get.call_count == 1


def test_slot_wait_is_bounded_by_remaining_time(remote, monkeypatch, caplog):
    _, pauses, get = remote
    slots = Mock()
    slots.acquire.return_value = False
    monkeypatch.setattr(github, "_SLOTS", slots)
    assert github.check_repository(REPO, TOKEN, deadline=101) == (False, None)
    slots.acquire.assert_called_once_with(timeout=1)
    slots.release.assert_not_called()
    assert not pauses and not get.called
    assert measurement(caplog)["outcome"] == "deadline"


def test_late_success_is_discarded(remote, caplog):
    clock, pauses, get = remote

    def late(*args, **kwargs):
        clock.return_value += 2
        return httpx.Response(200, json={"has_issues": True}, headers=HEADERS)

    get.side_effect = late
    assert github.check_repository(REPO, TOKEN, deadline=101) == (False, None)
    assert get.call_count == 1 and not pauses
    assert measurement(caplog)["outcome"] == "deadline"


def test_atomic_maintenance_never_retries(remote):
    _, pauses, get = remote
    get.return_value = httpx.Response(503, headers=HEADERS)
    assert github.check_repository(REPO, TOKEN) == (False, EXPIRY)
    assert get.call_count == 1 and not pauses


@pytest.mark.parametrize("status, extra", [
    (200, ""), (401, ""), (403, ""), (429, ""), (503, "Retry-After: 45\r\n"),
])
def test_status_and_expiry_survive_a_reset_error_body(monkeypatch, status, extra):
    healthy = b'HTTP/1.1 200 OK\r\nContent-Length: 19\r\n\r\n{"has_issues":true}'
    error = (f"HTTP/1.1 {status} Error\r\n{extra}github-authentication-token-expiration: {EXPIRY.isoformat()}\r\n"
             "Content-Length: 12\r\n\r\nno").encode()
    calls = []

    class Stream(httpcore.AsyncMockStream):
        async def read(self, *args, **kwargs):
            chunk = await super().read(*args, **kwargs)
            if not chunk:
                raise httpcore.ReadError("connection reset")
            return chunk

        async def write(self, buffer, timeout=None):
            if buffer.startswith(b"GET "):
                calls.append(buffer.startswith(b"GET /repos/") and b"Authorization: Bearer " in buffer)

    async def connect(*args, **kwargs):
        return Stream([healthy if calls or status == 200 else error])

    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    monkeypatch.setattr(github, "sleep", lambda _: None)
    monkeypatch.setattr(github, "monotonic", lambda: 100)
    result = github.check_repository(REPO, TOKEN, deadline=115)
    assert (calls, result) == ([True], (True, None) if status == 200 else (False, EXPIRY))


@pytest.mark.parametrize("pending", [True, False])
def test_deadline_during_connect_prevents_late_authenticated_get(monkeypatch, pending, caplog):
    clock = Mock(return_value=100.0)
    events = []

    class Stream(httpcore.AsyncMockStream):
        async def write(self, buffer, timeout=None):
            if buffer:
                events.append("write")

    async def connect(*args, **kwargs):
        events.append("connect")
        clock.return_value += 2
        if pending:
            # Expire the loop timer while connection establishment is still suspended.
            connected = loop.create_future()
            loop.call_soon(loop.call_soon, connected.set_result, None)
            try:
                await asyncio.shield(connected)
            except asyncio.CancelledError:
                events.append("cancelled")
                raise
        return Stream([])

    loop = asyncio.new_event_loop()
    monkeypatch.setattr(loop, "time", clock)
    monkeypatch.setattr(asyncio, "new_event_loop", lambda: loop)
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setattr(github, "monotonic", clock)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", connect)
    caplog.set_level(logging.INFO, logger=github.__name__)
    assert github.check_repository(REPO, TOKEN, deadline=101) == (False, None)
    assert events == (["connect", "cancelled"] if pending else ["connect"])
    assert loop.is_closed()
    assert measurement(caplog)["outcome"] == "deadline"

@pytest.mark.parametrize("status, headers, outcome", [
    (401, {}, "access_denied"), (200, {"x-ratelimit-remaining": "0"}, "rate_limited"),
    (200, {"retry-after": "45"}, "rejected"), (200, {}, "ok"),
])
def test_transport_failure_retries_only_when_headers_allow_it(remote, caplog, status, headers, outcome):
    _, pauses, get = remote

    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"{"
            raise httpx.ReadError("reset")

        async def aclose(self):
            raise httpx.ReadError("reset during cleanup")

    get.side_effect = [httpx.Response(status, headers={**HEADERS, **headers}, stream=BrokenStream()),
                       httpx.Response(200, json={"has_issues": True})]
    assert github.check_repository(REPO, TOKEN, deadline=101) == (outcome == "ok", EXPIRY)
    assert (get.call_count, pauses) == ((2, [0.1]) if outcome == "ok" else (1, []))
    assert measurement(caplog)["outcome"] == outcome

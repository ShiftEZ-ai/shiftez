"""Unit tests for scripts/ci_http_retry.py with injected wait callbacks (zero real waits)."""

from __future__ import annotations

from email.message import Message
import http.client
import io
import ssl
import urllib.error

import pytest

from scripts import ci_http_retry


def _http_error(code: int, *, retry_after: str | None = None) -> urllib.error.HTTPError:
    headers = Message()
    if retry_after is not None:
        headers["Retry-After"] = retry_after
    return urllib.error.HTTPError("https://api.example.invalid/x", code, f"HTTP {code}", headers, io.BytesIO(b""))


@pytest.mark.parametrize(
    "make_error",
    [
        lambda: _http_error(429),
        lambda: _http_error(500),
        lambda: _http_error(502),
        lambda: _http_error(503),
        lambda: _http_error(504),
        lambda: urllib.error.URLError("temporary dns error"),
        lambda: TimeoutError("timed out"),
        lambda: ConnectionResetError("connection reset by peer"),
        lambda: http.client.RemoteDisconnected("remote end closed connection"),
        lambda: http.client.IncompleteRead(b"partial"),
    ],
)
def test_transient_failures_recover_with_bounded_exponential_backoff(make_error):
    delays: list[float] = []
    outcomes: list[object] = [make_error(), make_error(), "ok"]
    calls = 0

    def operation() -> str:
        nonlocal calls
        calls += 1
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)

    result = ci_http_retry.run_with_retry(operation, max_attempts=3, base_delay=1.0, max_delay=5.0, sleep=delays.append)

    assert result == "ok"
    assert calls == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize(
    "error",
    [
        _http_error(400),
        _http_error(401),
        _http_error(403),
        _http_error(404),
        _http_error(422),
        _http_error(302),
        ValueError("malformed json"),
        ssl.SSLCertVerificationError("certificate verify failed"),
        urllib.error.URLError(ssl.SSLCertVerificationError("certificate verify failed")),
    ],
)
def test_non_transient_failures_fail_immediately_without_retry(error):
    delays: list[float] = []
    calls = 0

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise error

    with pytest.raises(type(error)):
        ci_http_retry.run_with_retry(operation, max_attempts=3, base_delay=1.0, max_delay=5.0, sleep=delays.append)

    assert calls == 1
    assert delays == []


def test_exhausted_retries_raise_last_transient_error():
    delays: list[float] = []
    calls = 0

    def operation() -> str:
        nonlocal calls
        calls += 1
        raise _http_error(503)

    with pytest.raises(urllib.error.HTTPError) as caught:
        ci_http_retry.run_with_retry(operation, max_attempts=3, base_delay=1.0, max_delay=5.0, sleep=delays.append)

    assert caught.value.code == 503
    assert calls == 3
    assert delays == [1.0, 2.0]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("0", 0.0),
        ("2.5", 2.5),
        ("120", 5.0),
        ("-5", 1.0),
        ("not-a-number", 1.0),
    ],
)
def test_retry_after_header_is_honored_and_clamped(header, expected):
    delays: list[float] = []
    outcomes: list[object] = [_http_error(429, retry_after=header), "ok"]

    def operation() -> str:
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return str(outcome)

    assert ci_http_retry.run_with_retry(operation, max_attempts=3, base_delay=1.0, max_delay=5.0, sleep=delays.append) == "ok"
    assert delays == [expected]


def test_invalid_max_attempts_rejected():
    with pytest.raises(ValueError, match="max_attempts"):
        ci_http_retry.run_with_retry(lambda: "ok", max_attempts=0, sleep=lambda _: None)

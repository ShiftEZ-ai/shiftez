"""Bounded retries for transient HTTP and transport failures in CI/CD scripts.

Standard library only. Retries only transient transport errors (URLError, OSError/TimeoutError,
http.client.HTTPException) and transient HTTP statuses (429 and 5xx). Fails fast on all other
4xx client/auth/validation/policy errors, TLS certificate verification failures, and non-transport
exceptions.
"""

from __future__ import annotations

from collections.abc import Callable
import http.client
import math
import ssl
import time
import urllib.error

DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BASE_DELAY_SECONDS = 1.0
DEFAULT_MAX_DELAY_SECONDS = 5.0

SLEEP: Callable[[float], None] = time.sleep


def is_transient_http_status(status: int) -> bool:
    """Return True only for rate-limit (429) and server (5xx) statuses."""
    return status == 429 or 500 <= status < 600


def is_transient_error(error: BaseException) -> bool:
    """Return True only for transient HTTP (429/5xx) or network/transport errors."""
    if isinstance(error, urllib.error.HTTPError):
        return is_transient_http_status(error.code)
    if isinstance(error, ssl.SSLCertVerificationError):
        return False
    if isinstance(error, urllib.error.URLError):
        return not isinstance(error.reason, ssl.SSLCertVerificationError)
    return isinstance(error, (OSError, http.client.HTTPException))


def retry_delay(
    attempt: int,
    error: BaseException,
    *,
    base_delay: float = DEFAULT_BASE_DELAY_SECONDS,
    max_delay: float = DEFAULT_MAX_DELAY_SECONDS,
) -> float:
    """Compute bounded exponential backoff for a 1-based failed attempt, honoring numeric Retry-After."""
    backoff = min(base_delay * (2 ** (attempt - 1)), max_delay)
    if isinstance(error, urllib.error.HTTPError) and error.code in (429, 503) and error.headers:
        raw = error.headers.get("Retry-After") or error.headers.get("retry-after")
        if isinstance(raw, str):
            try:
                parsed = float(raw.strip())
            except ValueError:
                parsed = math.nan
            if math.isfinite(parsed) and parsed >= 0:
                return min(parsed, max_delay)
    return max(0.0, backoff)


def run_with_retry[T](
    operation: Callable[[], T],
    *,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    base_delay: float = DEFAULT_BASE_DELAY_SECONDS,
    max_delay: float = DEFAULT_MAX_DELAY_SECONDS,
    sleep: Callable[[float], None] | None = None,
) -> T:
    """Run ``operation`` with bounded retries on transient HTTP/transport errors."""
    if max_attempts < 1:
        raise ValueError("max_attempts must be >= 1")
    wait = SLEEP if sleep is None else sleep
    for attempt in range(1, max_attempts + 1):
        try:
            return operation()
        except Exception as error:
            if not is_transient_error(error) or attempt >= max_attempts:
                raise
            if isinstance(error, urllib.error.HTTPError):
                error.close()
            wait(retry_delay(attempt, error, base_delay=base_delay, max_delay=max_delay))
    raise AssertionError("unreachable")  # pragma: no cover

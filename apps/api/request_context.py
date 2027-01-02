"""Request metadata shared by audit recording and structured request logging.

The context is transport metadata only. It never carries request bodies, query strings, or
untrusted labels into durable audit evidence.
"""
from contextvars import ContextVar
from dataclasses import dataclass
import re
import secrets
from typing import Any


_TRACEPARENT = re.compile(r"^[\da-f]{2}-([\da-f]{32})-([\da-f]{16})-[\da-f]{2}$")
_TOKEN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@dataclass(frozen=True)
class RequestContext:
    request_id: str
    trace_id: str
    ip_address: str | None = None
    user_agent: str | None = None


_current: ContextVar[RequestContext | None] = ContextVar("rota_request_context", default=None)
AGENT_GRANT_CONTEXT = "rota.agent_read"
# The kinds the calling tab can project safely, from NOTICE_KINDS_HEADER (set per request by the API middleware).
# Outside a request (the worker) it is empty: the predecessor view.
NOTICE_KINDS: ContextVar[frozenset] = ContextVar("notice_kinds", default=frozenset())


def notice_kinds(header: str | None) -> frozenset[str]:
    return frozenset(part.strip() for part in (header or "").split(",") if part.strip())


def get_request_context() -> RequestContext | None:
    return _current.get()


def set_request_context(context: RequestContext):
    return _current.set(context)


def reset_request_context(token) -> None:
    _current.reset(token)


def _header_token(value: Any, *, limit: int = 64) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()[:limit]
    return value if _TOKEN.fullmatch(value) else None


def trace_id_from_headers(headers) -> str:
    traceparent = headers.get("traceparent", "")
    match = _TRACEPARENT.fullmatch(traceparent.strip())
    if match:
        return match.group(1)
    return _header_token(headers.get("x-trace-id"), limit=64) or secrets.token_hex(16)


def request_context_from_request(request, request_id: str) -> RequestContext:
    """Capture only bounded, non-body request metadata at the HTTP boundary."""
    peer = request.client.host if request.client is not None else None
    user_agent = request.headers.get("user-agent")
    return RequestContext(
        request_id=_header_token(request_id, limit=64) or secrets.token_hex(12),
        trace_id=trace_id_from_headers(request.headers),
        ip_address=peer[:45] if isinstance(peer, str) else None,
        user_agent=user_agent[:300] if isinstance(user_agent, str) else None,
    )

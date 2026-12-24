"""Small W3C Trace Context implementation with request/job context propagation."""
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar
import re
import secrets

_TRACEPARENT = re.compile(r"^00-([0-9a-fA-F]{32})-([0-9a-fA-F]{16})-([0-9a-fA-F]{2})$")
_context: ContextVar[dict] = ContextVar("shiftez_trace_context", default={})


def parse_traceparent(value: str | None) -> dict | None:
    if not isinstance(value, str):
        return None
    match = _TRACEPARENT.fullmatch(value.strip())
    if not match:
        return None
    trace_id, span_id, flags = (part.lower() for part in match.groups())
    if trace_id == "0" * 32 or span_id == "0" * 16:
        return None
    return {"trace_id": trace_id, "span_id": span_id, "trace_flags": flags, "traceparent": f"00-{trace_id}-{span_id}-{flags}"}


def new_trace_context(parent: str | None = None, *, correlation_id: str | None = None) -> dict:
    return start_span(parent, correlation_id=correlation_id)


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{32}", trace_id) or trace_id == "0" * 32:
        raise ValueError("trace_id must be 32 non-zero hexadecimal characters")
    if not re.fullmatch(r"[0-9a-fA-F]{16}", span_id) or span_id == "0" * 16:
        raise ValueError("span_id must be 16 non-zero hexadecimal characters")
    if not re.fullmatch(r"[0-9a-fA-F]{2}", flags):
        raise ValueError("trace flags must be two hexadecimal characters")
    return f"00-{trace_id.lower()}-{span_id.lower()}-{flags.lower()}"


def start_span(parent: str | None = None, *, correlation_id: str | None = None) -> dict:
    parsed = parse_traceparent(parent)
    trace_id = parsed["trace_id"] if parsed else secrets.token_hex(16)
    span_id = secrets.token_hex(8)
    flags = parsed["trace_flags"] if parsed else "01"
    return {"trace_id": trace_id, "span_id": span_id, "trace_flags": flags,
            "traceparent": format_traceparent(trace_id, span_id, flags),
            **({"correlation_id": correlation_id} if correlation_id else {})}


def current_trace() -> dict:
    return dict(_context.get() or {})


def bind_trace(context: dict | None = None, *, traceparent: str | None = None, correlation_id: str | None = None):
    value = dict(context) if context is not None else start_span(traceparent, correlation_id=correlation_id)
    if correlation_id:
        value["correlation_id"] = correlation_id
    return _context.set(value)


def reset_trace(token) -> None:
    _context.reset(token)


@contextmanager
def trace_context(context: dict | None = None, *, traceparent: str | None = None, correlation_id: str | None = None):
    token = bind_trace(context, traceparent=traceparent, correlation_id=correlation_id)
    try:
        yield current_trace()
    finally:
        reset_trace(token)


def trace_metadata() -> dict:
    current = current_trace()
    return {key: current[key] for key in ("traceparent", "correlation_id") if current.get(key)}


def extract_trace_refs(primary, legacy_container=None) -> dict:
    """Read traceparent/correlation_id from dedicated trace_metadata, falling back safely to legacy `_trace`."""
    if isinstance(primary, Mapping):
        direct = {key: primary[key] for key in ("traceparent", "correlation_id") if isinstance(primary.get(key), str) and primary.get(key)}
        if direct:
            return direct
    if isinstance(legacy_container, Mapping):
        legacy = legacy_container.get("_trace")
        if isinstance(legacy, Mapping):
            return {key: legacy[key] for key in ("traceparent", "correlation_id") if isinstance(legacy.get(key), str) and legacy.get(key)}
    return {}

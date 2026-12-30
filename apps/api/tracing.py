"""Privacy-safe W3C Trace Context propagation for API and worker boundaries."""
import re
import secrets
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar

_TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$")
_TRACESTATE_KEY = re.compile(
    r"^[a-z][a-z0-9_*\-/]{0,255}(?:@[a-z][a-z0-9_*\-/]{0,255})?$"
)
_TRACESTATE_VALUE = re.compile(r"^[\x21-\x2b\x2d-\x3c\x3e-\x7e]{0,256}$")
_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_context: ContextVar[dict | None] = ContextVar("shiftez_trace_context", default=None)


def parse_traceparent(value: str | None) -> dict | None:
    """Validate the version 00 W3C traceparent and return only safe identifiers."""
    if not isinstance(value, str) or len(value) != 55:
        return None
    match = _TRACEPARENT.fullmatch(value)
    if not match:
        return None
    trace_id, parent_id, flags = match.groups()
    if trace_id == "0" * 32 or parent_id == "0" * 16:
        return None
    return {"trace_id": trace_id, "parent_span_id": parent_id, "trace_flags": flags,
            "traceparent": f"00-{trace_id}-{parent_id}-{flags}"}


def parse_tracestate(value: str | None) -> str | None:
    """Validate tracestate syntax and size without interpreting vendor data."""
    if not isinstance(value, str) or not value or len(value) > 512:
        return None
    members, seen = [], set()
    members_input = value.split(",")
    if len(members_input) > 32:
        return None
    for member in members_input:
        key, separator, item = member.strip().partition("=")
        if (not separator or len(key) > 256 or key in seen
                or not _TRACESTATE_KEY.fullmatch(key)
                or not _TRACESTATE_VALUE.fullmatch(item)):
            return None
        seen.add(key)
        members.append(f"{key}={item}")
    return ",".join(members)


def format_traceparent(trace_id: str, span_id: str, flags: str = "01") -> str:
    if not re.fullmatch(r"[0-9a-f]{32}", trace_id) or trace_id == "0" * 32:
        raise ValueError("invalid trace id")
    if not re.fullmatch(r"[0-9a-f]{16}", span_id) or span_id == "0" * 16:
        raise ValueError("invalid span id")
    if not re.fullmatch(r"[0-9a-f]{2}", flags):
        raise ValueError("invalid trace flags")
    return f"00-{trace_id}-{span_id}-{flags}"


def start_span(parent: str | None = None, tracestate: str | None = None, *,
               request_id: str | None = None) -> dict:
    parsed = parse_traceparent(parent)
    trace_id = parsed["trace_id"] if parsed else secrets.token_hex(16)
    flags = parsed["trace_flags"] if parsed else "01"
    span_id = secrets.token_hex(8)
    result = {"trace_id": trace_id, "span_id": span_id, "trace_flags": flags,
              "traceparent": format_traceparent(trace_id, span_id, flags)}
    if request_id:
        result["request_id"] = result["correlation_id"] = request_id
    if parsed and (state := parse_tracestate(tracestate)):
        result["tracestate"] = state
    return result


def current_trace() -> dict:
    return dict(_context.get() or {})


def bind_trace(context: Mapping | None = None, *, traceparent: str | None = None,
               tracestate: str | None = None, request_id: str | None = None):
    value = (dict(context) if context is not None
             else start_span(traceparent, tracestate, request_id=request_id))
    return _context.set(value)


def update_trace(**fields) -> None:
    value = current_trace()
    value.update({key: str(item) for key, item in fields.items()
                  if item is not None and str(item)})
    _context.set(value)


def reset_trace(token) -> None:
    _context.reset(token)


def clear_trace() -> None:
    """Drop the current trace at a worker boundary with no parent to restore."""
    _context.set(None)


@contextmanager
def trace_context(metadata: Mapping | None = None):
    token = bind_trace(metadata)
    try:
        yield current_trace()
    finally:
        reset_trace(token)


def trace_metadata() -> dict:
    current = current_trace()
    return {key: current[key] for key in (
        "request_id", "correlation_id", "trace_id", "span_id", "traceparent",
        "tracestate",
        "organisation_id", "actor_id"
    ) if current.get(key)}


def trace_headers() -> dict[str, str]:
    current = current_trace()
    return {key: current[key] for key in ("traceparent", "tracestate")
            if current.get(key)}


def extract_trace_refs(value: Mapping | None) -> dict:
    if not isinstance(value, Mapping):
        return {}
    candidate = value.get("_trace", value)
    if not isinstance(candidate, Mapping):
        return {}
    refs = {key: candidate[key] for key in (
        "request_id", "correlation_id", "trace_id", "span_id", "traceparent",
        "tracestate",
        "organisation_id", "actor_id"
    ) if isinstance(candidate.get(key), str) and candidate[key]}
    if any(key in refs and not _SAFE_ID.fullmatch(refs[key])
           for key in ("request_id", "correlation_id", "organisation_id", "actor_id")):
        return {}
    if "traceparent" in refs:
        parsed = parse_traceparent(refs["traceparent"])
        if parsed is None or (
                "trace_id" in refs and refs["trace_id"] != parsed["trace_id"]):
            return {}
        if "span_id" in refs and refs["span_id"] != parsed["parent_span_id"]:
            return {}
        if "tracestate" in refs and parse_tracestate(refs["tracestate"]) is None:
            return {}
    elif any(key in refs for key in ("trace_id", "span_id", "tracestate")):
        return {}
    return refs

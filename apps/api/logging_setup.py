"""JSON-lines logging to stdout for the API and worker.

Callers pass ids and codes through ``extra``; never secrets, cookies, tokens,
request bodies, names or private reasons.
"""
from collections.abc import Mapping
from datetime import UTC, datetime
import json
import logging
import os
import re
import sys
from traceback import walk_tb
from .tracing import current_trace

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}
_CALLBACK_QUERY = re.compile(r'(/(?:auth|api/email/microsoft)/callback)\?[^\s"\']*')
_CONTEXT_KEYS = ("request_id", "trace_id", "span_id", "organisation_id", "actor_id")
_EVENT = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,127}")
# Only structured identifier/code fields can carry text. Never stringify opaque
# values, log arbitrary formatted messages, or include vendor tracestate.
_CODE_KEY = re.compile(
    r"(?:[a-z_]+_)?(?:id|code|kind|state|status|type|phase|stage|mode|reason|method|"
    r"route|path|function|module|file|scope|operation|outcome|lane|action|source|backend|version|release)"
)
_CODE = re.compile(r"[A-Za-z0-9_./:{}+-]{1,256}")
_SENSITIVE_KEY = re.compile(
    r"authorization|cookie|password|secret|token|credential|body|query|email|phone|name|tracestate",
    re.IGNORECASE,
)


def _redact_callback(value):
    return (
        _CALLBACK_QUERY.sub(r'\1?[redacted]', value)
        if isinstance(value, str) else value
    )


def _safe_log_value(key, value):
    if _SENSITIVE_KEY.search(key):
        return "[redacted]"
    if isinstance(value, Mapping):
        return {k: _safe_log_value(k, v) for k, v in value.items()
                if isinstance(k, str) and _EVENT.fullmatch(k)}
    if isinstance(value, (list, tuple)):
        return [_safe_log_value(key, item) for item in value]
    if value is None or isinstance(value, (int, float, bool)):
        return value
    if isinstance(value, str) and _CODE_KEY.fullmatch(key) and _CODE.fullmatch(value):
        return value
    return "[redacted]"


class CallbackSecretsFilter(logging.Filter):
    def filter(self, record):
        # Keep uvicorn's five access-log arguments intact for its own formatter.
        record.msg = _redact_callback(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_callback(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_callback(value) for key, value in record.args.items()}
        return True


def exception_stack(error, seen=None):
    """Class names and frames of an exception, its causes first, and of a group's members. A stack holds no message
    text; a code worth logging goes in ``extra``."""
    parts, seen = [], set() if seen is None else seen
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        kind = type(error)
        name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
        # `seen` is shared: a member raised again on its own can name its group as its context.
        members = [exception_stack(member, seen) for member in error.exceptions] if isinstance(error, BaseExceptionGroup) else []
        frames = [f"{frame.f_code.co_filename}:{line} in {frame.f_code.co_name}"
                  for frame, line in walk_tb(error.__traceback__)]
        parts.append("\n".join([*frames, name, *members]))
        error = error.__cause__ if error.__cause__ is not None or error.__suppress_context__ else error.__context__
    return "\n\n".join(reversed(parts))


class JsonFormatter(logging.Formatter):
    def formatException(self, exc_info):
        return exception_stack(exc_info[1])

    def format(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(
                timespec="milliseconds",
            ),
            "level": record.levelname, "logger": record.name,
            "message": (record.msg if isinstance(record.msg, str) and _EVENT.fullmatch(record.msg)
                        and not record.args else "[redacted]"),
        }
        suppressed = getattr(record, "_suppress_trace", False)
        context = {} if suppressed else current_trace()
        entry.update({key: context.get(key) for key in _CONTEXT_KEYS})
        if "command_kind" in context:
            entry["command_kind"] = context["command_kind"]
        entry.update({k: _safe_log_value(k, v) for k, v in vars(record).items()
                      if isinstance(k, str) and k not in _RESERVED and _EVENT.fullmatch(k)
                      and not (suppressed and (k in _CONTEXT_KEYS or k == "correlation_id"))})
        if record.exc_info:
            entry["stack"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging():
    """Idempotent: one stdout JSON handler on the root logger, level from ROTA_LOG_LEVEL (default INFO)."""
    root = logging.getLogger()
    root.setLevel(os.getenv("ROTA_LOG_LEVEL", "INFO").upper())
    if not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
    # Uvicorn reports what fails after a response has started; its lines keep their stream and get the same format.
    for handler in logging.getLogger("uvicorn").handlers:
        handler.setFormatter(JsonFormatter())
    # httpx and httpx2 log full URLs at INFO (OIDC and client calls); keep only their warnings.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in ("uvicorn.access", "httpx", "httpx2"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, CallbackSecretsFilter) for item in logger.filters):
            logger.addFilter(CallbackSecretsFilter())

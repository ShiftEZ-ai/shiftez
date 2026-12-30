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
from traceback import format_tb
from .tracing import current_trace

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName", "color_message"}
_CALLBACK_QUERY = re.compile(r'(/(?:auth|api/email/microsoft)/callback)\?[^\s"\']*')
_SENSITIVE_KEY = re.compile(
    r"(?:authorization|cookie|password|secret|token|credential|body|query|email|phone|name)",
    re.IGNORECASE,
)
_CONTEXT_KEYS = (
    "request_id", "trace_id", "span_id", "organisation_id", "actor_id",
    "correlation_id", "command_kind",
)


def _redact_callback(value):
    return (
        _CALLBACK_QUERY.sub(r'\1?[redacted]', value)
        if isinstance(value, str) else value
    )


def _safe_log_value(key, value):
    if _SENSITIVE_KEY.search(str(key)):
        return "[redacted]"
    if isinstance(value, Mapping):
        return {str(k): _safe_log_value(k, v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_safe_log_value(key, item) for item in value]
    if isinstance(value, str):
        return _redact_callback(value)[:1000]
    return value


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
        parts.append("\n".join(["".join(format_tb(error.__traceback__)) + name, *members]))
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
            "message": _redact_callback(record.getMessage()),
        }
        context = current_trace()
        if not getattr(record, "_suppress_trace", False):
            # correlation_id is supplied explicitly by request/database logging. Avoid
            # synthesising it for unrelated records in the same request, where it can
            # make event grouping ambiguous. request_id carries the same trace anchor.
            entry.update({key: context[key] for key in _CONTEXT_KEYS
                          if key != "correlation_id" and context.get(key)})
        entry.update({k: _safe_log_value(k, v) for k, v in vars(record).items()
                      if k not in _RESERVED and not k.startswith("_")})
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

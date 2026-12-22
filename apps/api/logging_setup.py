"""JSON-lines logging to stdout for the API and worker, with safe trace enrichment and optional OTLP export.

Callers pass ids and codes through ``extra``; never secrets, cookies, tokens,
request bodies, names or private reasons.
"""
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import queue
import re
import socket
import sys
import threading
import time
from urllib.parse import urlparse, urlunparse
import urllib.request
from .version import build
from .tracing import current_trace

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}
_CALLBACK_QUERY = re.compile(r'(/(?:auth|api/email/microsoft)/callback)\?[^\s"\']*')
_METADATA_HOSTS = frozenset({"metadata.google.internal", "metadata", "169.254.169.254"})
_otlp_queue = None
_otlp_started = False
_service = "api"


def set_service(service: str) -> None:
    global _service
    _service = service


def _redact_callback(value):
    return _CALLBACK_QUERY.sub(r'\1?[redacted]', value) if isinstance(value, str) else value


class CallbackSecretsFilter(logging.Filter):
    def filter(self, record):
        # Keep uvicorn's five access-log arguments intact for its own formatter.
        record.msg = _redact_callback(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(_redact_callback(value) for value in record.args)
        elif isinstance(record.args, dict):
            record.args = {key: _redact_callback(value) for key, value in record.args.items()}
        return True


def _validate_otlp_address(address, *, allow_private: bool):
    if address.is_link_local or address.is_unspecified or address.is_multicast:
        raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT cannot target link-local, unspecified or multicast addresses")
    if address.is_loopback or address.is_global:
        return
    if allow_private and address.is_private:
        return
    raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT cannot target non-global addresses unless OTEL_EXPORTER_OTLP_ALLOW_PRIVATE=true")


def validate_otlp_endpoint(endpoint: str, *, allow_private: bool = False) -> str:
    parsed = urlparse(endpoint.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT must be an http(s) URL without credentials or query")
    host = (parsed.hostname or "").strip().lower()
    if not host or host in _METADATA_HOSTS:
        raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT cannot target metadata services")
    try:
        _validate_otlp_address(ipaddress.ip_address(host), allow_private=allow_private)
    except ValueError:
        try:
            resolved = {
                item[4][0]
                for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
            }
        except OSError as exc:
            raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT host could not be resolved") from exc
        if not resolved:
            raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT host resolved to no addresses")
        for value in resolved:
            _validate_otlp_address(ipaddress.ip_address(value), allow_private=allow_private)
    path = parsed.path or ""
    if path in {"", "/"}:
        path = "/v1/logs"
    return urlunparse((parsed.scheme, parsed.netloc, path, "", "", ""))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())


def _sanitize_for_otlp(raw_json: str) -> dict:
    try:
        data = json.loads(raw_json)
    except ValueError:
        return {"message": _redact_callback(raw_json)[:500]}
    # Never ship unredacted exception stack traces off-host; keep structured fields only.
    data.pop("stack", None)
    return data


def _otlp_envelope(entry: dict) -> bytes:
    now_ns = str(int(time.time() * 1_000_000_000))
    return json.dumps({
        "resourceLogs": [{
            "resource": {
                "attributes": [
                    {"key": "service.name", "value": {"stringValue": str(entry.get("service", _service))}},
                    {"key": "service.version", "value": {"stringValue": str(entry.get("release", ""))}},
                    {"key": "deployment.environment", "value": {"stringValue": str(entry.get("env", ""))}},
                ],
            },
            "scopeLogs": [{
                "logRecords": [{
                    "timeUnixNano": now_ns,
                    "severityText": str(entry.get("level", "INFO")),
                    "body": {"stringValue": json.dumps(entry, default=str)},
                }],
            }],
        }],
    }).encode("utf-8")


class _OTLPHandler(logging.Handler):
    def emit(self, record):
        try:
            _otlp_queue.put_nowait(self.format(record))
        except (queue.Full, AttributeError):
            pass


def _otlp_worker(endpoint: str, allow_private: bool):
    while True:
        item = _otlp_queue.get()
        if item is None:
            return
        try:
            target = validate_otlp_endpoint(endpoint, allow_private=allow_private)
            payload = _otlp_envelope(_sanitize_for_otlp(item))
            request = urllib.request.Request(target, data=payload, headers={"content-type": "application/json"}, method="POST")
            with _NO_REDIRECT_OPENER.open(request, timeout=2) as resp:
                resp.read(1)
        except Exception:
            pass


class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "message": _redact_callback(record.getMessage()),
            "service": _service,
            "release": build()["release"],
            "env": os.getenv("ROTA_ENV", "development"),
        }
        context = current_trace()
        for key in ("trace_id", "span_id", "correlation_id"):
            if context.get(key):
                entry[key] = context[key]
        entry.update({k: v for k, v in vars(record).items() if k not in _RESERVED and not k.startswith("_")})
        if record.exc_info:
            entry["stack"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


def configure_logging(service: str | None = None):
    """Idempotent: one stdout JSON handler on the root logger, level from ROTA_LOG_LEVEL (default INFO)."""
    global _service, _otlp_queue, _otlp_started
    if service is not None:
        _service = service
    root = logging.getLogger()
    root.setLevel(os.getenv("ROTA_LOG_LEVEL", "INFO").upper())
    if not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if endpoint and not _otlp_started:
        allow_private = os.getenv("OTEL_EXPORTER_OTLP_ALLOW_PRIVATE", "").strip().lower() == "true"
        normalized = validate_otlp_endpoint(endpoint, allow_private=allow_private)
        _otlp_queue = queue.Queue(maxsize=256)
        otlp = _OTLPHandler()
        otlp.setFormatter(JsonFormatter())
        root.addHandler(otlp)
        threading.Thread(target=_otlp_worker, args=(normalized, allow_private), daemon=True, name="shiftez-otlp").start()
        _otlp_started = True
    # httpx and httpx2 log full URLs at INFO (OIDC and client calls); keep only their warnings.
    for name in ("httpx", "httpx2"):
        logging.getLogger(name).setLevel(logging.WARNING)
    for name in ("uvicorn.access", "httpx", "httpx2"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, CallbackSecretsFilter) for item in logger.filters):
            logger.addFilter(CallbackSecretsFilter())


def forward_span(name: str, *, trace_id: str | None = None, span_id: str | None = None,
                 attributes: dict | None = None, duration_ms: float | None = None):
    """Best-effort bounded OTLP span log transport. Disabled when no endpoint is configured."""
    if _otlp_queue is None:
        return False
    payload = {"name": str(name)[:120], "trace_id": trace_id, "span_id": span_id, "attributes": attributes or {}}
    if duration_ms is not None:
        payload["duration_ms"] = float(duration_ms)
    try:
        _otlp_queue.put_nowait(json.dumps({"level": "INFO", "service": _service, "release": build()["release"],
                                          "env": os.getenv("ROTA_ENV", "development"), "trace": payload}))
        return True
    except queue.Full:
        return False

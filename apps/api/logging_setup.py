"""JSON-lines logging with safe request/job trace enrichment and optional OTLP forwarding."""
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
import urllib.request
from .version import build
from .tracing import current_trace

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}
_CALLBACK_QUERY = re.compile(r'(/(?:auth|api/email/microsoft)/callback)\?[^\s"\']*')
_otlp_queue = None
_otlp_started = False
_service = "api"

def _redact_callback(value):
    return _CALLBACK_QUERY.sub(r'\1?[redacted]', value) if isinstance(value, str) else value

class CallbackSecretsFilter(logging.Filter):
    def filter(self, record):
        record.msg = _redact_callback(record.msg)
        if isinstance(record.args, tuple): record.args = tuple(_redact_callback(value) for value in record.args)
        elif isinstance(record.args, dict): record.args = {key: _redact_callback(value) for key, value in record.args.items()}
        return True

class _OTLPHandler(logging.Handler):
    def emit(self, record):
        try: _otlp_queue.put_nowait(self.format(record))
        except (queue.Full, AttributeError): pass

def _otlp_worker(endpoint):
    while True:
        item = _otlp_queue.get()
        if item is None: return
        try:
            request = urllib.request.Request(endpoint, data=json.dumps({"resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": {"stringValue": item}}]}]}]}).encode(), headers={"content-type": "application/json"}, method="POST")
            urllib.request.urlopen(request, timeout=2).read(1)
        except Exception: pass

class JsonFormatter(logging.Formatter):
    def format(self, record):
        entry = {"ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds"), "level": record.levelname, "logger": record.name, "message": _redact_callback(record.getMessage()), "service": _service, "release": build()["release"], "env": os.getenv("ROTA_ENV", "development")}
        context = current_trace()
        for key in ("trace_id", "span_id", "correlation_id"):
            if context.get(key): entry[key] = context[key]
        entry.update({k: v for k, v in vars(record).items() if k not in _RESERVED and not k.startswith("_")})
        if record.exc_info: entry["stack"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)

def configure_logging(service="api"):
    global _service, _otlp_queue, _otlp_started
    _service = service
    root = logging.getLogger(); root.setLevel(os.getenv("ROTA_LOG_LEVEL", "INFO").upper())
    formatter = next((h.formatter for h in root.handlers if isinstance(h.formatter, JsonFormatter)), None)
    if formatter is None:
        handler = logging.StreamHandler(sys.stdout); handler.setFormatter(JsonFormatter()); root.addHandler(handler)
    endpoint = os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "").strip()
    if endpoint and not _otlp_started:
        from urllib.parse import urlparse
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT must be an http(s) URL without credentials or query")
        host = parsed.hostname or ""
        # Permit loopback for a local collector, while rejecting cloud metadata and private/link-local targets.
        try:
            address = ipaddress.ip_address(host)
            if address.is_link_local or address.is_unspecified or (address.is_private and not address.is_loopback):
                raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT cannot target private or link-local addresses")
        except ValueError:
            if host.lower() in {"metadata.google.internal", "metadata", "169.254.169.254"}:
                raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT cannot target metadata services")
            try:
                resolved = {item[4][0] for item in socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)}
            except OSError:
                resolved = set()
            for value in resolved:
                address = ipaddress.ip_address(value)
                if address.is_link_local or address.is_unspecified or (address.is_private and not address.is_loopback):
                    raise RuntimeError("OTEL_EXPORTER_OTLP_ENDPOINT resolves to a private or link-local address")
        _otlp_queue = queue.Queue(maxsize=256)
        otlp = _OTLPHandler(); otlp.setFormatter(JsonFormatter()); root.addHandler(otlp)
        threading.Thread(target=_otlp_worker, args=(endpoint,), daemon=True, name="shiftez-otlp").start(); _otlp_started = True
    for name in ("httpx", "httpx2"): logging.getLogger(name).setLevel(logging.WARNING)
    for name in ("uvicorn.access", "httpx", "httpx2"):
        logger = logging.getLogger(name)
        if not any(isinstance(item, CallbackSecretsFilter) for item in logger.filters): logger.addFilter(CallbackSecretsFilter())

def forward_span(name: str, *, trace_id: str | None = None, span_id: str | None = None, attributes: dict | None = None, duration_ms: float | None = None):
    """Best-effort bounded OTLP log/span transport. Disabled when no endpoint is configured."""
    if _otlp_queue is None:
        return False
    payload = {"name": str(name)[:120], "trace_id": trace_id, "span_id": span_id, "attributes": attributes or {}}
    if duration_ms is not None:
        payload["duration_ms"] = float(duration_ms)
    try:
        _otlp_queue.put_nowait(json.dumps({"trace": payload}))
        return True
    except queue.Full:
        return False

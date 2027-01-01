"""Bounded, privacy-safe OpenMetrics primitives shared by API and worker processes."""
from __future__ import annotations

import re
import secrets
from collections.abc import Iterable
from threading import Lock

_DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
_MAX_SERIES = 2048
_HTTP_LABELS = ("method", "route", "status_class")
_HTTP_CLASSES = {"1xx", "2xx", "3xx", "4xx", "5xx", "other"}
_HTTP_RESERVED = 2 * len(_HTTP_CLASSES)  # API and non-API totals for each status class.
_HTTP_METHOD_LABELS = frozenset({
    "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS",
})
_SAFE_LABEL = re.compile(r"^[A-Za-z0-9_.:/{}-]{1,96}$")
_SAFE_ORGANISATION_ID = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[1-8][0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")


class MetricsRegistry:
    """Small in-process registry with explicit metric definitions and series limits."""

    def __init__(self, *, max_series: int = _MAX_SERIES):
        if max_series < 1:
            raise ValueError("max_series must be positive")
        self._definitions: dict[str, tuple[str, tuple[str, ...], tuple[float, ...]]] = {}
        self._values: dict[str, dict[tuple[tuple[str, str], ...], float | list[float]]] = {}
        self._lock = Lock()
        self._max_series = max_series

    def register(self, name: str, kind: str, labels: Iterable[str] = (), *, buckets=_DEFAULT_BUCKETS):
        if not name.replace("_", "").isalnum() or kind not in {"counter", "gauge", "histogram"}:
            raise ValueError("invalid metric definition")
        label_names = tuple(labels)
        if label_names == _HTTP_LABELS and self._max_series < _HTTP_RESERVED:
            raise ValueError("HTTP metrics need room for each scope and status class")
        if any(not label.replace("_", "").isalnum() for label in label_names):
            raise ValueError("invalid metric label")
        if name in self._definitions and self._definitions[name][:2] != (kind, label_names):
            raise ValueError(f"metric already registered with another shape: {name}")
        self._definitions.setdefault(name, (kind, label_names, tuple(sorted({float(v) for v in buckets}))))
        self._values.setdefault(name, {})
        return name

    def _labels(self, name: str, labels: dict[str, object] | None, kind: str):
        definition = self._definitions.get(name)
        if definition is None:
            raise KeyError(name)
        if definition[0] != kind:
            raise TypeError(f"{name} is not a {kind}")
        _, names, _ = definition
        supplied = labels or {}
        if set(supplied) - set(names):
            raise ValueError(f"unknown labels for {name}")
        values = []
        for label in names:
            value = str(supplied.get(label, "unknown"))
            if label == "organisation_id":
                safe = value in {"none", "unknown", "other"} or bool(_SAFE_ORGANISATION_ID.fullmatch(value))
            else:
                safe = bool(_SAFE_LABEL.fullmatch(value))
            if not safe:
                value = "other"
            values.append((label, value))
        key = tuple(values)
        rows = self._values[name]
        if names == _HTTP_LABELS and key not in rows:
            _, (_, route), (_, status) = key
            if len(rows) >= self._max_series - _HTTP_RESERVED or route == "other":
                # Preserve scope even for templates too long for the route label.
                api = str(supplied.get("route")).startswith("/api/")
                key = (("method", "OTHER"), ("route", "/api/__overflow__" if api else "/__overflow__"),
                       ("status_class", status if status in _HTTP_CLASSES else "other"))
        if key not in rows and len(rows) >= self._max_series:
            values = [(label, "other" if label == "organisation_id" else value)
                      for label, value in values]
            key = tuple(values)
            if key not in self._values[name]:
                # The cap is strict. If no bounded overflow series already exists,
                # dropping the sample is safer than attributing it to another UUID.
                return definition, None
        return definition, key

    def inc(self, name: str, value: float = 1, labels: dict[str, object] | None = None):
        if value < 0:
            raise ValueError("counter values cannot be negative")
        with self._lock:
            _, key = self._labels(name, labels, "counter")
            if key is None:
                return
            self._values[name][key] = float(self._values[name].get(key, 0)) + value

    def set(self, name: str, value: float, labels: dict[str, object] | None = None):
        with self._lock:
            _, key = self._labels(name, labels, "gauge")
            if key is None:
                return
            self._values[name][key] = float(value)

    def observe(self, name: str, value: float, labels: dict[str, object] | None = None):
        if value < 0:
            raise ValueError("histogram values cannot be negative")
        with self._lock:
            definition, key = self._labels(name, labels, "histogram")
            if key is None:
                return
            state = self._values[name].setdefault(key, [0.0] * (len(definition[2]) + 2))
            for index, bucket in enumerate(definition[2]):
                if value <= bucket:
                    state[index] += 1
            state[-2] += float(value)
            state[-1] += 1

    def render(self, *, openmetrics=False) -> str:
        with self._lock:
            definitions = list(self._definitions.items())
            # Copy buckets under the lock so a concurrent observation cannot split count and +Inf.
            values = {name: [(labels, value.copy() if isinstance(value, list) else value)
                             for labels, value in rows.items()] for name, rows in self._values.items()}
        lines: list[str] = []
        for name, (kind, _labels, buckets) in definitions:
            exposed = name + "_total" if kind == "counter" else name
            lines.append(f"# TYPE {name if openmetrics else exposed} {kind}")
            for row_labels, value in values[name]:
                base = _format_labels(row_labels)
                if kind == "histogram":
                    state = value
                    for index, bucket in enumerate(buckets):
                        lines.append(f'{name}_bucket{_format_labels((*row_labels, ("le", _number(bucket))))} {int(state[index])}')
                    lines.append(f'{name}_bucket{_format_labels((*row_labels, ("le", "+Inf")))} {int(state[-1])}')
                    lines.append(f"{name}_sum{base} {_number(state[-2])}")
                    lines.append(f"{name}_count{base} {int(state[-1])}")
                else:
                    lines.append(f"{exposed}{base} {_number(float(value))}")
        if openmetrics:
            lines.append("# EOF")
        return "\n".join(lines) + "\n"


def _number(value: float) -> str:
    if value == float("inf"):
        return "+Inf"
    return str(int(value)) if value.is_integer() else str(value)


def _format_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    return "{" + ",".join(f'{name}="{value.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
                           for name, value in labels) + "}"


def normalize_http_method(method: str) -> str:
    """Map request methods to the finite set exposed by HTTP metrics."""
    return method if method in _HTTP_METHOD_LABELS else "OTHER"


def metrics_token_matches(authorization: str, configured_token: str) -> bool:
    """Compare bearer credentials as UTF-8 bytes and fail closed on malformed text."""
    if not configured_token or not authorization.startswith("Bearer "):
        return False
    try:
        presented = authorization[7:].encode("utf-8")
        expected = configured_token.encode("utf-8")
    except UnicodeError:
        return False
    return secrets.compare_digest(presented, expected)


_JOB_LABELS = ("kind", "outcome")
REGISTRY = MetricsRegistry()
for _name, _kind, _labels in (
    ("http_requests", "counter", _HTTP_LABELS),
    ("http_request_duration_seconds", "histogram", _HTTP_LABELS),
    ("auth_attempts", "counter", ("outcome",)),
    ("rate_limit_events", "counter", ("route", "outcome")),
    ("webhook_events", "counter", ("route", "outcome")),
    ("organisation_resource_requests", "counter", ("organisation_id", "route")),
    ("db_pool_checked_out", "gauge", ("pool",)),
    ("db_pool_size", "gauge", ("pool",)),
    ("db_pool_utilization", "gauge", ("pool",)),
    ("db_pool_overflow", "gauge", ("pool",)),
    ("db_pool_checkout_wait_seconds", "histogram", ("pool",)),
    ("worker_heartbeat_age_seconds", "gauge", ()),
    ("worker_queue_depth", "gauge", ("queue",)),
    ("worker_queue_age_seconds", "gauge", ("queue",)),
    ("worker_delivery_backlog", "gauge", ("channel", "state")),
    ("worker_provider_failures", "counter", ("provider",)),
    ("worker_job_duration_seconds", "histogram", ("kind",)),
    ("worker_job_attempts", "counter", (*_JOB_LABELS, "organisation_id")),
    ("worker_retry_events", "counter", _JOB_LABELS),
):
    REGISTRY.register(_name, _kind, _labels)


def observe_request(*, method: str, route: str, status: int, duration: float, organisation_id=None):
    labels = {
        "method": normalize_http_method(method),
        "route": route,
        "status_class": f"{status // 100}xx",
    }
    REGISTRY.inc("http_requests", labels=labels)
    REGISTRY.observe("http_request_duration_seconds", duration, labels=labels)
    if organisation_id and route.startswith("/api/"):
        REGISTRY.inc("organisation_resource_requests", labels={"organisation_id": organisation_id, "route": route})


def scrape(request, token, engine, *, refresh=None):
    from starlette.responses import Response

    if not token:
        return Response(status_code=404)
    headers = request.headers.getlist("authorization")
    if len(headers) != 1 or not metrics_token_matches(headers[0], token):
        return Response(status_code=401, headers={"WWW-Authenticate": "Bearer"})
    if refresh:
        refresh(engine)
    observe_pool(engine)
    openmetrics = any(part.split(";", 1)[0].strip() == "application/openmetrics-text"
                      for part in request.headers.get("accept", "").lower().split(","))
    media_type = "application/openmetrics-text; version=1.0.0" if openmetrics else "text/plain; version=0.0.4"
    return Response(REGISTRY.render(openmetrics=openmetrics), media_type=media_type + "; charset=utf-8",
                    headers={"Cache-Control": "no-store", "Vary": "Accept"})


def observe_pool(engine):
    pool = getattr(engine, "pool", None)
    if pool is None or not all(hasattr(pool, attr) for attr in ("checkedout", "size", "overflow")):
        return
    REGISTRY.set("db_pool_checked_out", pool.checkedout(), {"pool": "default"})
    REGISTRY.set("db_pool_size", pool.size(), {"pool": "default"})
    size = pool.size()
    REGISTRY.set("db_pool_utilization", pool.checkedout() / size if size else 0, {"pool": "default"})
    REGISTRY.set("db_pool_overflow", max(0, pool.overflow()), {"pool": "default"})


def record_worker_queue(depth: int, age_seconds: float | None, *, queue="jobs"):
    REGISTRY.set("worker_queue_depth", max(0, depth), {"queue": queue})
    REGISTRY.set("worker_queue_age_seconds", max(0, age_seconds or 0) if depth > 0 else 0, {"queue": queue})


def record_worker_job(kind: str, duration: float, outcome: str, organisation_id=None, *, retry=False):
    labels = {"kind": kind, "outcome": outcome}
    REGISTRY.observe("worker_job_duration_seconds", max(0, duration), {"kind": kind})
    REGISTRY.inc("worker_job_attempts", labels={**labels, "organisation_id": organisation_id or "none"})
    if retry:
        REGISTRY.inc("worker_retry_events", labels=labels)

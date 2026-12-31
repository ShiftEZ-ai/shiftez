"""Bounded, privacy-safe OpenMetrics primitives shared by API and worker processes."""
from __future__ import annotations

import re
import secrets
from collections import OrderedDict
from collections.abc import Iterable
from threading import Lock

_DEFAULT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10)
_MAX_SERIES = 2048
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
        self._definitions: OrderedDict[str, tuple[str, tuple[str, ...], tuple[float, ...]]] = OrderedDict()
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float | list[float]] = {}
        self._lock = Lock()
        self._max_series = max_series

    def register(self, name: str, kind: str, labels: Iterable[str] = (), *, buckets=_DEFAULT_BUCKETS):
        if not name.replace("_", "").isalnum() or kind not in {"counter", "gauge", "histogram"}:
            raise ValueError("invalid metric definition")
        label_names = tuple(labels)
        if any(not label.replace("_", "").isalnum() for label in label_names):
            raise ValueError("invalid metric label")
        if name in self._definitions and self._definitions[name][:2] != (kind, label_names):
            raise ValueError(f"metric already registered with another shape: {name}")
        self._definitions.setdefault(name, (kind, label_names, tuple(sorted({float(v) for v in buckets}))))
        return name

    def _labels(self, name: str, labels: dict[str, object] | None):
        definition = self._definitions.get(name)
        if definition is None:
            raise KeyError(name)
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
        key = (name, tuple(values))
        metric_series = sum(1 for metric, _ in self._values if metric == name)
        if key not in self._values and metric_series >= self._max_series:
            values = [(label, "other" if label == "organisation_id" else value)
                      for label, value in values]
            key = (name, tuple(values))
            if key not in self._values:
                # The cap is strict. If no bounded overflow series already exists,
                # dropping the sample is safer than attributing it to another UUID.
                return definition, None
        return definition, key

    def inc(self, name: str, value: float = 1, labels: dict[str, object] | None = None):
        if value < 0:
            raise ValueError("counter values cannot be negative")
        with self._lock:
            definition, key = self._labels(name, labels)
            if definition[0] != "counter":
                raise TypeError(f"{name} is not a counter")
            if key is None:
                return
            self._values[key] = float(self._values.get(key, 0)) + value

    def set(self, name: str, value: float, labels: dict[str, object] | None = None):
        with self._lock:
            definition, key = self._labels(name, labels)
            if definition[0] != "gauge":
                raise TypeError(f"{name} is not a gauge")
            if key is None:
                return
            self._values[key] = float(value)

    def observe(self, name: str, value: float, labels: dict[str, object] | None = None):
        if value < 0:
            raise ValueError("histogram values cannot be negative")
        with self._lock:
            definition, key = self._labels(name, labels)
            if definition[0] != "histogram":
                raise TypeError(f"{name} is not a histogram")
            if key is None:
                return
            state = self._values.setdefault(key, [0.0] * (len(definition[2]) + 2))
            for index, bucket in enumerate(definition[2]):
                if value <= bucket:
                    state[index] += 1
            state[-2] += float(value)
            state[-1] += 1

    def render(self) -> str:
        with self._lock:
            definitions = list(self._definitions.items())
            values = dict(self._values)
        lines: list[str] = []
        for name, (kind, _labels, buckets) in definitions:
            exposed = name if kind == "gauge" else name + "_total" if kind == "counter" else name
            lines.append(f"# TYPE {exposed} {kind}")
            rows = [(key[1], value) for key, value in values.items() if key[0] == name]
            for row_labels, value in rows:
                base = _format_labels(row_labels)
                if kind == "histogram":
                    state = value
                    for index, bucket in enumerate(buckets):
                        lines.append(f'{name}_bucket{_format_labels((*row_labels, ("le", _number(bucket))))} {state[index]:g}')
                    lines.append(f'{name}_bucket{_format_labels((*row_labels, ("le", "+Inf")))} {state[-1]:g}')
                    lines.append(f"{name}_sum{base} {state[-2]:g}")
                    lines.append(f"{name}_count{base} {state[-1]:g}")
                else:
                    lines.append(f"{exposed}{base} {float(value):g}")
        return "\n".join(lines) + "\n"


def _number(value: float) -> str:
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


REGISTRY = MetricsRegistry()
for _name, _kind, _labels in (
    ("http_requests", "counter", ("method", "route", "status_class", "organisation_id")),
    ("http_request_duration_seconds", "histogram", ("method", "route", "status_class")),
    ("auth_attempts", "counter", ("outcome",)),
    ("rate_limit_events", "counter", ("route", "outcome")),
    ("webhook_events", "counter", ("route", "outcome")),
    ("organisation_resource_requests", "counter", ("organisation_id", "route")),
    ("db_pool_checked_out", "gauge", ("pool",)),
    ("db_pool_size", "gauge", ("pool",)),
    ("db_pool_utilization", "gauge", ("pool",)),
    ("db_pool_overflow", "gauge", ("pool",)),
    ("db_pool_checkout_wait_seconds", "histogram", ("pool",)),
    ("worker_queue_depth", "gauge", ("queue",)),
    ("worker_queue_age_seconds", "gauge", ("queue",)),
    ("worker_job_duration_seconds", "histogram", ("kind",)),
    ("worker_job_attempts", "counter", ("kind", "outcome", "organisation_id")),
    ("worker_retry_events", "counter", ("kind", "outcome", "organisation_id")),
):
    REGISTRY.register(_name, _kind, _labels)


def observe_request(*, method: str, route: str, status: int, duration: float, organisation_id=None):
    labels = {
        "method": normalize_http_method(method),
        "route": route,
        "status_class": f"{status // 100}xx",
    }
    REGISTRY.inc("http_requests", labels={**labels, "organisation_id": organisation_id or "none"})
    REGISTRY.observe("http_request_duration_seconds", duration, labels=labels)


def observe_pool(engine):
    pool = getattr(engine, "pool", None)
    if pool is None or not all(hasattr(pool, attr) for attr in ("checkedout", "size", "overflow")):
        return
    REGISTRY.set("db_pool_checked_out", pool.checkedout(), {"pool": "default"})
    REGISTRY.set("db_pool_size", pool.size(), {"pool": "default"})
    size = pool.size()
    REGISTRY.set("db_pool_utilization", pool.checkedout() / size if size else 0, {"pool": "default"})
    REGISTRY.set("db_pool_overflow", pool.overflow(), {"pool": "default"})


def record_worker_queue(depth: int, age_seconds: float | None, *, queue="jobs"):
    REGISTRY.set("worker_queue_depth", max(0, depth), {"queue": queue})
    if age_seconds is not None:
        REGISTRY.set("worker_queue_age_seconds", max(0, age_seconds), {"queue": queue})


def record_worker_job(kind: str, duration: float, outcome: str, organisation_id=None, *, attempts=1):
    labels = {"kind": kind, "outcome": outcome, "organisation_id": organisation_id or "none"}
    REGISTRY.observe("worker_job_duration_seconds", max(0, duration), {"kind": kind})
    REGISTRY.inc("worker_job_attempts", attempts, labels)
    if attempts > 1:
        REGISTRY.inc("worker_retry_events", attempts - 1, labels)

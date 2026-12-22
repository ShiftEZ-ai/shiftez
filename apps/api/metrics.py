"""Thread-safe in-process RED, worker and solver metrics."""
from collections import defaultdict
from threading import Lock


def _format_labels(labels):
    if not labels:
        return ""
    parts = []
    for k, v in labels:
        escaped = str(v).replace("\\", "\\\\").replace('"', '\\"')
        parts.append(f'{k}="{escaped}"')
    return "{" + ",".join(parts) + "}"


class MetricsRegistry:
    def __init__(self):
        self._lock = Lock()
        self.counters = defaultdict(float)
        self.gauges = {}
        self.histograms = defaultdict(lambda: {"count": 0, "sum": 0.0, "buckets": defaultdict(int)})
        self.bucket_bounds = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30)

    @staticmethod
    def _labels(labels):
        return tuple(sorted((str(k), str(v)) for k, v in labels.items()))

    def counter(self, name, labels=None, value=1):
        self.inc(name, value, **(labels or {}))

    def gauge(self, name, labels=None, value=0):
        self.set_gauge(name, value, **(labels or {}))

    def histogram(self, name, value, labels=None):
        self.observe(name, value, **(labels or {}))

    def reset(self):
        with self._lock:
            self.counters.clear()
            self.gauges.clear()
            self.histograms.clear()

    def inc(self, name, value=1, **labels):
        with self._lock:
            self.counters[(name, self._labels(labels))] += value

    def set_gauge(self, name, value, **labels):
        with self._lock:
            self.gauges[(name, self._labels(labels))] = value

    def observe(self, name, value, **labels):
        key = (name, self._labels(labels))
        with self._lock:
            h = self.histograms[key]
            h["count"] += 1
            h["sum"] += float(value)
            for bound in self.bucket_bounds:
                if value <= bound:
                    h["buckets"][bound] += 1

    def snapshot(self, *, extra_gauges=None):
        with self._lock:
            gauges = [{"name": n, "labels": dict(l), "value": v} for (n, l), v in self.gauges.items()]
            for item in extra_gauges or ():
                gauges.append({"name": item["name"], "labels": dict(item.get("labels") or {}), "value": item["value"]})
            return {
                "counters": [{"name": n, "labels": dict(l), "value": v} for (n, l), v in self.counters.items()],
                "gauges": gauges,
                "histograms": [
                    {"name": n, "labels": dict(l), "count": h["count"], "sum": h["sum"], "buckets": dict(h["buckets"])}
                    for (n, l), h in self.histograms.items()
                ],
            }

    def prometheus(self, *, extra_gauges=None):
        lines = []
        with self._lock:
            for (name, labels), value in self.counters.items():
                lines.append(f"{name}{_format_labels(labels)} {value}")
            for (name, labels), value in self.gauges.items():
                lines.append(f"{name}{_format_labels(labels)} {value}")
            for item in extra_gauges or ():
                labels = self._labels(item.get("labels") or {})
                lines.append(f"{item['name']}{_format_labels(labels)} {item['value']}")
            for (name, labels), h in self.histograms.items():
                for bound in self.bucket_bounds:
                    lines.append(f"{name}_bucket{_format_labels((*labels, ('le', bound)))} {h['buckets'].get(bound, 0)}")
                lines.append(f"{name}_bucket{_format_labels((*labels, ('le', '+Inf')))} {h['count']}")
                lines.append(f"{name}_count{_format_labels(labels)} {h['count']}")
                lines.append(f"{name}_sum{_format_labels(labels)} {h['sum']}")
        return "\n".join(lines) + "\n"


REGISTRY = MetricsRegistry()


def record_http(method, route, status, duration, db_duration=0):
    route = route if route and route.startswith("/") else "unmatched"
    REGISTRY.inc("shiftez_http_requests_total", method=method, route=route, status_class=f"{status // 100}xx")
    REGISTRY.observe("shiftez_http_request_duration_seconds", duration, method=method, route=route)
    REGISTRY.observe("shiftez_http_db_duration_seconds", db_duration, route=route)


def record_command(kind, outcome):
    REGISTRY.inc("shiftez_commands_total", command_kind=kind, outcome=outcome)


def record_job(kind, status):
    REGISTRY.inc("shiftez_worker_jobs_total", kind=kind, status=status)


def record_solver(status, duration=None):
    status = status if status in {"OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNKNOWN"} else "UNKNOWN"
    REGISTRY.inc("shiftez_solver_runs_total", status=status)
    if duration is not None:
        REGISTRY.observe("shiftez_solver_duration_seconds", duration, status=status)


def operational_fault_metrics(faults):
    for code, value in (faults or {}).items():
        REGISTRY.set_gauge("shiftez_operational_faults_total", value, code=code)


def snapshot_json(*, extra_gauges=None):
    return REGISTRY.snapshot(extra_gauges=extra_gauges)


def prometheus(*, extra_gauges=None):
    return REGISTRY.prometheus(extra_gauges=extra_gauges)

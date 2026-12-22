"""Thread-safe in-process RED, worker and solver metrics."""
from collections import defaultdict
from threading import Lock
import json, time

class MetricsRegistry:
    def __init__(self):
        self._lock = Lock(); self.counters = defaultdict(float); self.gauges = {}; self.histograms = defaultdict(lambda: {"count": 0, "sum": 0.0, "buckets": defaultdict(int)})
        self.bucket_bounds = (0.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30)
    @staticmethod
    def _labels(labels): return tuple(sorted((str(k), str(v)) for k, v in labels.items()))
    def counter(self, name, labels=None, value=1):
        self.inc(name, value, **(labels or {}))
    def gauge(self, name, labels=None, value=0):
        self.set_gauge(name, value, **(labels or {}))
    def histogram(self, name, value, labels=None):
        self.observe(name, value, **(labels or {}))
    def reset(self):
        with self._lock:
            self.counters.clear(); self.gauges.clear(); self.histograms.clear()
    def inc(self, name, value=1, **labels):
        with self._lock: self.counters[(name, self._labels(labels))] += value
    def set_gauge(self, name, value, **labels):
        with self._lock: self.gauges[(name, self._labels(labels))] = value
    def observe(self, name, value, **labels):
        key = (name, self._labels(labels))
        with self._lock:
            h = self.histograms[key]; h["count"] += 1; h["sum"] += float(value)
            for bound in self.bucket_bounds:
                if value <= bound: h["buckets"][bound] += 1
    def snapshot(self):
        with self._lock:
            return {"counters": [{"name": n, "labels": dict(l), "value": v} for (n,l),v in self.counters.items()], "gauges": [{"name": n, "labels": dict(l), "value": v} for (n,l),v in self.gauges.items()], "histograms": [{"name": n, "labels": dict(l), "count": h["count"], "sum": h["sum"], "buckets": dict(h["buckets"])} for (n,l),h in self.histograms.items()]}
    def prometheus(self):
        lines = []
        def fmt(labels): return "{" + ",".join(f'{k}="{str(v).replace(chr(92), chr(92)*2).replace(chr(34), chr(92)+chr(34))}"' for k,v in labels) + "}" if labels else ""
        with self._lock:
            for (name, labels), value in self.counters.items(): lines.append(f"{name}{fmt(labels)} {value}")
            for (name, labels), value in self.gauges.items(): lines.append(f"{name}{fmt(labels)} {value}")
            for (name, labels), h in self.histograms.items():
                for bound in self.bucket_bounds: lines.append(f"{name}_bucket{fmt((*labels, ('le', bound)))} {h['buckets'].get(bound, 0)}")
                lines.append(f"{name}_bucket{fmt((*labels, ('le', '+Inf')))} {h['count']}"); lines.append(f"{name}_count{fmt(labels)} {h['count']}"); lines.append(f"{name}_sum{fmt(labels)} {h['sum']}")
        return "\n".join(lines) + "\n"

REGISTRY = MetricsRegistry()

def record_http(method, route, status, duration, db_duration=0):
    route = route if route and route.startswith("/") else "unmatched"
    REGISTRY.inc("shiftez_http_requests_total", method=method, route=route, status_class=f"{status // 100}xx")
    REGISTRY.observe("shiftez_http_request_duration_seconds", duration, method=method, route=route)
    REGISTRY.observe("shiftez_http_db_duration_seconds", db_duration, route=route)

def record_command(kind, outcome): REGISTRY.inc("shiftez_commands_total", command_kind=kind, outcome=outcome)
def record_job(kind, status): REGISTRY.inc("shiftez_worker_jobs_total", kind=kind, status=status)
def record_solver(status, duration=None):
    status = status if status in {"OPTIMAL", "FEASIBLE", "INFEASIBLE", "UNKNOWN"} else "UNKNOWN"
    REGISTRY.inc("shiftez_solver_runs_total", status=status)
    if duration is not None: REGISTRY.observe("shiftez_solver_duration_seconds", duration, status=status)

def operational_fault_metrics(faults):
    for code, value in (faults or {}).items(): REGISTRY.set_gauge("shiftez_operational_faults_total", value, code=code)

def snapshot_json(): return REGISTRY.snapshot()
def prometheus(): return REGISTRY.prometheus()

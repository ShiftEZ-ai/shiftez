"""Tenant-safe operational usage aggregation from durable job receipts."""
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
import math


@dataclass(frozen=True)
class JobUsage:
    job_id: str
    kind: str
    status: str
    attempts: int = 0
    queue_seconds: float | None = None
    preparation_seconds: float | None = None
    search_seconds: float | None = None
    estimated_seconds: float | None = None
    receipt_id: str | None = None
    recorded_at: datetime | None = None
    ai_call_reservations: int = 0


DURATIONS = ("queue_seconds", "preparation_seconds", "search_seconds")
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def measured_seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


@dataclass
class _Seconds:
    count: int = 0
    total: float = 0.0
    correction: float = 0.0

    def add(self, value: float) -> None:
        # Compensated summation keeps short measurements alongside large ones
        # without retaining a list of every sample for math.fsum.
        combined = self.total + value
        self.correction += math.fsum((self.total, value, -combined))
        self.total = combined
        self.count += 1

    def value(self) -> float | None:
        return self.total + self.correction if self.count else None


class UsageTotals:
    """Accumulate one canonical receipt per job, keeping only aggregate state."""

    def __init__(self):
        self.jobs = self.retries = self.ai_call_reservations = 0
        self.by_kind_status: dict[str, dict[str, int]] = {}
        self.measured = {name: _Seconds() for name in DURATIONS}
        self.estimated = {name: _Seconds() for name in DURATIONS}

    def add(self, job: JobUsage) -> None:
        self.jobs += 1
        self.retries += max(0, job.attempts - 1)
        self.ai_call_reservations += job.ai_call_reservations
        by_status = self.by_kind_status.setdefault(job.kind, {})
        by_status[job.status] = by_status.get(job.status, 0) + 1
        estimate = measured_seconds(job.estimated_seconds)
        for name in DURATIONS:
            value = measured_seconds(getattr(job, name))
            if value is not None:
                self.measured[name].add(value)
            elif estimate is not None:
                self.estimated[name].add(estimate)

    def summary(self) -> dict:
        durations = {}
        for name in DURATIONS:
            measured, estimated = self.measured[name], self.estimated[name]
            durations[name] = {
                "measured": measured.count, "estimated": estimated.count,
                "missing": self.jobs - measured.count - estimated.count,
                "total": measured.value(), "estimated_total": estimated.value(),
            }
        # Neither measured durations nor call reservations establish a verified resource rate.
        return {"jobs": self.jobs, "by_kind_status": self.by_kind_status, "retries": self.retries,
                "ai_call_reservations": self.ai_call_reservations,
                "rate_status": "unavailable", "estimated_cost": None, **durations}


def _prefer(candidate: JobUsage, current: JobUsage) -> bool:
    candidate_key = (candidate.attempts, candidate.status in TERMINAL,
                     candidate.recorded_at or datetime.min, candidate.receipt_id or "")
    current_key = (current.attempts, current.status in TERMINAL,
                   current.recorded_at or datetime.min, current.receipt_id or "")
    return candidate_key >= current_key


def summarise_usage(jobs: Iterable[JobUsage]) -> dict:
    """Summarise each job once, retaining explicit missing and estimated counts."""
    latest: dict[str, JobUsage] = {}
    receipts: set[tuple[str, str]] = set()
    for job in jobs:
        if not isinstance(job, JobUsage):
            continue
        if job.receipt_id:
            key = (job.job_id, job.receipt_id)
            if key in receipts:
                continue
            receipts.add(key)
        previous = latest.get(job.job_id)
        if previous is None or _prefer(job, previous):
            latest[job.job_id] = job

    totals = UsageTotals()
    for job in latest.values():
        totals.add(job)
    return totals.summary()

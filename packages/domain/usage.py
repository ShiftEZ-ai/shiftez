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
    retries: int | None = None

    @property
    def retry_count(self) -> int:
        return max(0, self.attempts - 1) if self.retries is None else self.retries


DURATIONS = ("queue_seconds", "preparation_seconds", "search_seconds")
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def measured_seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return float(value) if math.isfinite(value) and value >= 0 else None
    except OverflowError:
        return None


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

    counts: dict[str, dict[str, int]] = {}
    for job in latest.values():
        by_status = counts.setdefault(job.kind, {})
        by_status[job.status] = by_status.get(job.status, 0) + 1
    durations = {}
    for name in DURATIONS:
        measured, estimated = [], []
        for job in latest.values():
            value = measured_seconds(getattr(job, name))
            estimate = measured_seconds(job.estimated_seconds) if value is None else None
            if value is not None:
                measured.append(value)
            elif estimate is not None:
                estimated.append(estimate)
        missing = len(latest) - len(measured) - len(estimated)
        durations[name] = {
            "measured": len(measured), "estimated": len(estimated), "missing": missing,
            "total": math.fsum(measured) if measured else None,
            "estimated_total": math.fsum(estimated) if estimated else None,
        }
    return {"jobs": len(latest), "by_kind_status": counts,
            "retries": sum(job.retry_count for job in latest.values()), **durations}

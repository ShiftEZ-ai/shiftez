"""Operational usage totals from job measurements. Counts and durations only: no payloads, names or prices."""
from collections.abc import Iterable
from dataclasses import dataclass
import math


@dataclass(frozen=True)
class JobUsage:
    """One job's measurements. None means not measured, which is never read as zero."""
    job_id: str
    kind: str
    status: str
    attempts: int
    queue_seconds: float | None = None
    preparation_seconds: float | None = None
    search_seconds: float | None = None


DURATIONS = ("queue_seconds", "preparation_seconds", "search_seconds")


def measured_seconds(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) and value >= 0 else None


def summarise_usage(jobs: Iterable[JobUsage]) -> dict:
    """Total the jobs, counting each job id once.

    A repeated event or receipt for a job replaces the earlier one unless it reports fewer attempts.
    Retries are the attempts after a job's first. A duration's total is None when no job measured it.
    """
    latest: dict[str, JobUsage] = {}
    for job in jobs:
        seen = latest.get(job.job_id)
        if seen is None or job.attempts >= seen.attempts:
            latest[job.job_id] = job
    counts: dict[str, dict[str, int]] = {}
    for job in latest.values():
        by_status = counts.setdefault(job.kind, {})
        by_status[job.status] = by_status.get(job.status, 0) + 1
    durations = {}
    for name in DURATIONS:
        values = [value for job in latest.values() if (value := measured_seconds(getattr(job, name))) is not None]
        durations[name] = {"measured": len(values), "missing": len(latest) - len(values),
                           "total": math.fsum(values) if values else None}
    return {"jobs": len(latest), "by_kind_status": counts,
            "retries": sum(max(0, job.attempts - 1) for job in latest.values()), **durations}

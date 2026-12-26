"""One organisation's job usage, read from stored jobs (packages/domain/usage.py totals them)."""
from collections.abc import Mapping

from sqlalchemy import select

from packages.domain.time import aware
from packages.domain.usage import JobUsage, summarise_usage

from .. import models as m
from ..db import bind_organisation


def organisation_usage(db, organisation_id: str) -> dict:
    """Usage of every job in the organisation's departments. Binds the unit of work to that organisation.

    Only measurement columns and JSON keys are selected, never a job's input, result body or requester.
    """
    bind_organisation(db, organisation_id)
    rows = db.execute(select(
        m.Job.id, m.Job.kind, m.Job.status, m.Job.attempts, m.Job.created_at, m.Job.started_at,
        m.Job.read_metadata["attempt_history"].label("history"),
        m.Job.result[("phase_timings", "request_preparation_seconds")].label("preparation"),
        m.Job.result["search_elapsed_seconds"].label("search"),
    ).join(m.Department, m.Department.id == m.Job.department_id)
     .where(m.Department.organisation_id == organisation_id))
    return summarise_usage(JobUsage(
        job_id=row.id, kind=row.kind, status=row.status, attempts=row.attempts,
        queue_seconds=_queue_seconds(row), preparation_seconds=row.preparation, search_seconds=row.search,
    ) for row in rows)


def _queue_seconds(row) -> float | None:
    """Creation to the first claim. A retry overwrites started_at, so then only the attempt history can tell."""
    started = row.started_at if row.attempts == 1 else None
    if isinstance(row.history, list):
        for entry in row.history:
            if isinstance(entry, Mapping) and entry.get("attempt") == 1 and entry.get("started_at"):
                started = entry["started_at"]
                break
    if started is None:
        return None
    try:
        return (aware(started) - aware(row.created_at)).total_seconds()
    except (TypeError, ValueError):
        return None

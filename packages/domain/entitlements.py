"""Pure, row-driven entitlement and quota decisions shared by API and workers."""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date

from packages.contracts.schemas import PlanLimitValues


RESOURCE_KEYS = frozenset(PlanLimitValues.model_fields)
JOB_RESOURCES = {
    # Solver and AI jobs have separate plan terms. The remaining durable jobs
    # use the generic API-job term so every known writer is accounted for.
    "generation": "solver_jobs", "score_check": "ai_jobs", "score_check_extraction": "ai_jobs",
    "catalogue_proof": "api_jobs", "validation": "api_jobs", "feasibility": "api_jobs",
    "planner_preview": "api_jobs", "fill_options": "api_jobs", "generation_sequence": "api_jobs",
    "merge_preview": "api_jobs", "merge_apply": "api_jobs", "swap_audience": "api_jobs",
}


@dataclass(frozen=True)
class Admission:
    resource: str | None
    used: int
    requested: int
    limit: int | None
    allowed: bool
    code: str
    period_start: date | None = None
    period_end: date | None = None


def resource_for_job(kind: str) -> str | None:
    """Return the resource for a durable job kind, refusing unknown kinds."""
    return JOB_RESOURCES.get(kind)


def quota_value(limits: Mapping | None, resource: str | None) -> int | None:
    if resource not in RESOURCE_KEYS:
        raise ValueError('Unknown quota resource')
    return getattr(PlanLimitValues.model_validate(limits), resource)


def evaluate_admission(resource: str | None, used: int, limit: int | None, requested: int = 1,
                       *, period_start=None, period_end=None) -> Admission:
    if resource not in RESOURCE_KEYS or used < 0 or requested < 1:
        return Admission(resource, used, requested, limit, False, "ENTITLEMENT_INVALID", period_start, period_end)
    allowed = limit is None or used + requested <= limit
    return Admission(resource, used, requested, limit, allowed,
                     "OK" if allowed else "ENTITLEMENT_QUOTA_EXCEEDED", period_start, period_end)

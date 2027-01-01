"""Pure, row-driven entitlement and quota decisions shared by API and workers."""
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date
from typing import Literal, Self

from pydantic import BaseModel, Field, TypeAdapter, model_validator

from packages.contracts.schemas import ID, MAX_DB_INT, PlanCount, PlanLimitValues


RESOURCE_KEYS = frozenset(PlanLimitValues.model_fields)
_ORGANISATION_ID = TypeAdapter(ID)
JOB_RESOURCES = {
    # Solver and AI jobs have separate plan terms. The remaining durable jobs
    # use the generic API-job term so every known writer is accounted for.
    "generation": "solver_jobs", "score_check": "ai_jobs", "score_check_extraction": "ai_jobs",
    "catalogue_proof": "api_jobs", "validation": "api_jobs", "feasibility": "api_jobs",
    "planner_preview": "api_jobs", "fill_options": "api_jobs", "generation_sequence": "api_jobs",
    "merge_preview": "api_jobs", "merge_apply": "api_jobs", "swap_audience": "api_jobs",
}


_Phase = Literal["trial", "paid"]


class _Binding(BaseModel, extra="forbid", strict=True, frozen=True):
    organisation_id: ID
    subscription_id: ID
    agreement: int = Field(ge=0, le=MAX_DB_INT)


class _Subscription(_Binding):
    activated_on: date | None
    revision: PlanCount
    limits: dict[str, object]

    @property
    def phase(self) -> _Phase:
        # Paid subscriptions predating the agreement counter also have agreement zero.
        return "trial" if self.activated_on is None else "paid"


class _SnapshotLimits(PlanLimitValues, frozen=True):
    @model_validator(mode="after")
    def complete(self) -> Self:
        # Missing fields default to unlimited for legacy agreements, never for a replacement plan.
        if self.model_fields_set != RESOURCE_KEYS:
            raise ValueError("Entitlement plan must specify every limit")
        return self


class _PlanSnapshot(BaseModel, extra="forbid", strict=True, frozen=True):
    plan_id: ID
    revision: PlanCount
    limits: _SnapshotLimits


class _Override(_Binding):
    phase: _Phase
    trial_revision: PlanCount | None = None
    plan: _PlanSnapshot | None = None
    # Keep omissions sparse even on a round trip. A defaulted null would grant unlimited use.
    choices: dict[str, PlanCount | None] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_override(self) -> Self:
        if (self.phase == "trial") != (self.trial_revision is not None):
            raise ValueError("Only trial overrides require a trial revision")
        if not self.choices.keys() <= RESOURCE_KEYS:
            raise ValueError("Unknown quota resource")
        if self.plan is None and not self.choices:
            raise ValueError("Expected an entitlement plan or resource choices")
        return self


@dataclass(frozen=True)
class EffectiveEntitlements:
    limits: PlanLimitValues | None  # No subscription is distinct from an unlimited subscription.
    override_status: Literal["none", "applied", "stale"]


def _effective_limits(limits: Mapping | None, override: _Override | None = None) -> PlanLimitValues:
    # Validate the saved agreement even when a replacement would mask its errors.
    agreed = PlanLimitValues.model_validate(limits)
    if override is None:
        return agreed
    base = override.plan.limits if override.plan else agreed
    return PlanLimitValues.model_validate(base.model_dump() | override.choices)


def resolve_entitlements(organisation_id: str, subscription: Mapping | None,
                         override: Mapping | None = None) -> EffectiveEntitlements:
    """Resolve saved limits only. Malformed or foreign records raise ValueError, never fall back.

    A well-formed override for a previous subscription, phase or agreement is stale.
    Trial plan changes keep the agreement, so any trial revision change also expires it.
    Subscription status and permission checks remain the caller's responsibility.
    """
    _ORGANISATION_ID.validate_python(organisation_id, strict=True)
    current = _Subscription.model_validate(subscription) if subscription is not None else None
    record = _Override.model_validate(override) if override is not None else None
    if any(row.organisation_id != organisation_id for row in (current, record) if row is not None):
        raise ValueError("Entitlement organisation mismatch")
    if current is None:
        return EffectiveEntitlements(None, "stale" if record else "none")
    if record is None:
        return EffectiveEntitlements(_effective_limits(current.limits), "none")
    if (record.subscription_id != current.subscription_id or record.agreement != current.agreement
            or record.phase != current.phase
            or (record.phase == "trial" and record.trial_revision != current.revision)):
        return EffectiveEntitlements(_effective_limits(current.limits), "stale")
    return EffectiveEntitlements(_effective_limits(current.limits, record), "applied")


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
    return getattr(_effective_limits(limits), resource)


def evaluate_admission(resource: str | None, used: int, limit: int | None, requested: int = 1,
                       *, period_start=None, period_end=None) -> Admission:
    if resource not in RESOURCE_KEYS or used < 0 or requested < 1:
        return Admission(resource, used, requested, limit, False, "ENTITLEMENT_INVALID", period_start, period_end)
    allowed = limit is None or used + requested <= limit
    return Admission(resource, used, requested, limit, allowed,
                     "OK" if allowed else "ENTITLEMENT_QUOTA_EXCEEDED", period_start, period_end)

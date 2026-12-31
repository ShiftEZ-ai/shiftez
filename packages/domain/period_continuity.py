"""Pure, immutable period lanes and bounded continuity for schedule validation.

The module deliberately has no persistence or application imports.  Dates are treated as
half-open intervals, and all returned plans and reports are immutable snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
import hashlib
import json
from typing import Any
from collections.abc import Iterable, Mapping, Sequence


LANES = frozenset(("primary", "what_if"))
STATUSES = frozenset(("draft", "published", "archived"))
PUBLISH_ORDER_POLICIES = frozenset(("strict_chronological", "allow_with_warning"))
INCOMPLETE_CONTEXT_POLICIES = frozenset(("block", "warn"))


@dataclass(frozen=True, slots=True)
class SchedulePeriodRef:
    period_id: str
    organisation_id: str
    department_id: str
    starts_on: date | datetime
    ends_on: date | datetime
    lane: str
    status: str
    revision: int
    content_fingerprint: str

    def __post_init__(self) -> None:
        if not self.period_id or not self.organisation_id or not self.department_id:
            raise ValueError("period and tenant identifiers are required")
        if self.starts_on >= self.ends_on:
            raise ValueError("period ends_on must follow starts_on")
        if self.lane not in LANES:
            raise ValueError(f"invalid period lane: {self.lane}")
        if self.status not in STATUSES:
            raise ValueError(f"invalid period status: {self.status}")
        if not isinstance(self.revision, int) or self.revision < 0:
            raise ValueError("revision must be a non-negative integer")
        if not self.content_fingerprint:
            raise ValueError("content_fingerprint is required")


@dataclass(frozen=True, slots=True)
class ContextDependency:
    period_id: str
    revision: int
    content_fingerprint: str


@dataclass(frozen=True, slots=True)
class ValidationDependencyStamp:
    period_revision: int
    baseline_fingerprint: str
    solver_contract_version: str
    context_deps: tuple[ContextDependency, ...]
    rule_bundle_revision: int
    calendar_revision: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "context_deps", tuple(self.context_deps))


@dataclass(frozen=True, slots=True)
class UnplannedGap:
    starts_on: date | datetime
    ends_on: date | datetime
    side: str

    def __post_init__(self) -> None:
        if self.starts_on >= self.ends_on:
            raise ValueError("an unplanned gap must be non-empty")
        if self.side not in {"lookback", "lookahead"}:
            raise ValueError("gap side must be lookback or lookahead")


@dataclass(frozen=True, slots=True)
class ContinuityWindow:
    lookback: tuple[date | datetime, date | datetime]
    lookahead: tuple[date | datetime, date | datetime]
    covering_periods: tuple[SchedulePeriodRef, ...]
    unplanned_gaps: tuple[UnplannedGap, ...]
    incomplete_context: bool


@dataclass(frozen=True, slots=True)
class StalenessReport:
    context_stale: bool
    reasons: tuple[Mapping[str, Any], ...]


@dataclass(frozen=True, slots=True)
class AtomicPromotionPlan:
    promoted_period: SchedulePeriodRef
    demoted_periods: tuple[SchedulePeriodRef, ...]
    impacted_downstream_periods: tuple[SchedulePeriodRef, ...]


@dataclass(frozen=True, slots=True)
class PublishOrderGateResult:
    allowed: bool
    errors: tuple[Mapping[str, Any], ...] = ()
    warnings: tuple[Mapping[str, Any], ...] = ()

    @property
    def blocked(self) -> bool:
        return not self.allowed

    @property
    def reason_codes(self) -> tuple[str, ...]:
        return tuple(item["code"] for item in self.errors)


class PeriodConflictError(ValueError):
    """Structured fail-closed validation failure."""

    def __init__(self, code: str, *, details: Mapping[str, Any] | None = None,
                 allowed_resolutions: Sequence[str] = ()) -> None:
        self.code = code
        self.details = dict(details or {})
        self.allowed_resolutions = tuple(allowed_resolutions)
        super().__init__(code)

    def as_dict(self) -> dict[str, Any]:
        return {"code": self.code, "details": self.details,
                "allowed_resolutions": list(self.allowed_resolutions)}


def _overlaps(a_start: Any, a_end: Any, b_start: Any, b_end: Any) -> bool:
    return a_start < b_end and b_start < a_end


def _same_scope(a: SchedulePeriodRef, b: SchedulePeriodRef) -> bool:
    return a.organisation_id == b.organisation_id and a.department_id == b.department_id


def validate_primary_non_overlap(candidate: SchedulePeriodRef,
                                 existing_periods: Iterable[SchedulePeriodRef]) -> None:
    """Reject an active primary that overlaps another active primary in its department.

    Half-open adjacency is valid.  Published periods are immutable and are never offered
    as a demotion resolution.
    """
    if candidate.lane == "what_if":
        return
    if candidate.lane != "primary":
        raise ValueError("candidate must use the primary lane")
    conflicts = tuple(p for p in existing_periods
                      if p.period_id != candidate.period_id and _same_scope(candidate, p)
                      and p.lane == "primary" and p.status in {"draft", "published"}
                      and _overlaps(candidate.starts_on, candidate.ends_on, p.starts_on, p.ends_on))
    if conflicts:
        resolutions = ["create_what_if", "trim_to_gap"]
        if any(p.status != "published" for p in conflicts):
            resolutions.append("demote_overlapping_primary")
        raise PeriodConflictError(
            "OVERLAPPING_PRIMARY_PERIOD",
            details={"candidate_period_id": candidate.period_id,
                     "conflicts": tuple({"period_id": p.period_id, "status": p.status,
                                          "starts_on": p.starts_on, "ends_on": p.ends_on}
                                         for p in conflicts)},
            allowed_resolutions=resolutions,
        )


def plan_clone_period(source: SchedulePeriodRef) -> SchedulePeriodRef:
    """Create a deterministic draft sandbox clone that can never occupy primary."""
    return replace(source, period_id=f"{source.period_id}:what_if", lane="what_if", status="draft")


def plan_promote_to_primary(what_if_period: SchedulePeriodRef,
                            existing_periods: Iterable[SchedulePeriodRef]) -> AtomicPromotionPlan:
    """Plan an atomic what-if promotion and demotion of overlapping unpublished primaries."""
    if what_if_period.lane != "what_if":
        raise ValueError("promotion source must use the what_if lane")
    periods = tuple(existing_periods)
    published = tuple(p for p in periods if _same_scope(what_if_period, p)
                      and p.status == "published" and p.lane == "primary"
                      and _overlaps(what_if_period.starts_on, what_if_period.ends_on,
                                    p.starts_on, p.ends_on))
    candidate = what_if_period
    if published:
        # A what-if may shadow an unchanged published prefix, but only its unpublished tail
        # can become primary.  Any changed or wholly-covered published interval is unsafe.
        prefix = [p for p in published if _overlaps(candidate.starts_on, candidate.ends_on, p.starts_on, p.ends_on)]
        if any(candidate.content_fingerprint != p.content_fingerprint for p in prefix):
            raise PeriodConflictError("OVERLAPPING_PUBLISHED_PERIOD",
                                      details={"conflicts": tuple(p.period_id for p in published)})
        tail_end = candidate.ends_on
        tail_candidates = [p.ends_on for p in prefix if p.ends_on <= tail_end]
        if not tail_candidates:
            raise PeriodConflictError("OVERLAPPING_PUBLISHED_PERIOD",
                                      details={"conflicts": tuple(p.period_id for p in published)})
        tail_start = max(tail_candidates)
        if tail_start >= tail_end:
            raise PeriodConflictError("OVERLAPPING_PUBLISHED_PERIOD",
                                      details={"conflicts": tuple(p.period_id for p in published)})
        candidate = replace(candidate, starts_on=tail_start)
    unpublished = tuple(p for p in periods if _same_scope(candidate, p)
                        and p.period_id != candidate.period_id and p.lane == "primary"
                        and p.status == "draft"
                        and _overlaps(candidate.starts_on, candidate.ends_on, p.starts_on, p.ends_on))
    promoted = replace(candidate, lane="primary", status="draft", revision=candidate.revision + 1)
    downstream = tuple(sorted((p for p in periods if _same_scope(candidate, p)
                               and p.period_id != candidate.period_id and p.starts_on >= promoted.ends_on
                               and p.status in {"draft", "published"}),
                              key=lambda p: (p.starts_on, p.period_id)))
    demoted = tuple(replace(p, lane="what_if", status="draft", revision=p.revision + 1)
                    for p in unpublished)
    return AtomicPromotionPlan(promoted, demoted, downstream)


def _field(value: Any, key: str, default: Any = None) -> Any:
    return value.get(key, default) if isinstance(value, Mapping) else getattr(value, key, default)


def validate_cross_department_published_overlap(candidate_assignments: Iterable[Any],
                                                 existing_published_assignments: Iterable[Any]) -> None:
    """Reject tenant-wide shared-person overlaps across published assignments."""
    incoming = tuple(candidate_assignments)
    existing = tuple(existing_published_assignments)
    for left in incoming:
        if _field(left, "status") != "published" or not _field(left, "blocks_person_time", False):
            continue
        for right in existing:
            if _field(right, "status") != "published" or not _field(right, "blocks_person_time", False):
                continue
            if (_field(left, "organisation_id") != _field(right, "organisation_id") or
                    _field(left, "person_id") != _field(right, "person_id")):
                continue
            if _overlaps(_field(left, "starts_on"), _field(left, "ends_on"),
                         _field(right, "starts_on"), _field(right, "ends_on")):
                raise PeriodConflictError(
                    "OVERLAPPING_PUBLISHED_PERSON_TIME",
                    details={"person_id": _field(left, "person_id"),
                             "candidate_assignment_id": _field(left, "assignment_id", _field(left, "id")),
                             "existing_assignment_id": _field(right, "assignment_id", _field(right, "id"))},
                )


def _horizons(value: Any) -> tuple[int, int]:
    if isinstance(value, Mapping):
        return int(value.get("lookback_days", 0)), int(value.get("lookahead_days", 0))
    if hasattr(value, "lookback_days"):
        return int(value.lookback_days), int(value.lookahead_days)
    lookback, lookahead = value
    return int(lookback), int(lookahead)


def _periods_for_boundary(start: Any, end: Any, target: SchedulePeriodRef,
                          periods: Sequence[SchedulePeriodRef]) -> tuple[SchedulePeriodRef, ...]:
    candidates = [p for p in periods if _same_scope(target, p) and p.period_id != target.period_id
                  and p.status in {"published", "draft"} and p.lane == "primary"
                  and _overlaps(start, end, p.starts_on, p.ends_on)]
    boundaries = {start, end}
    for period in candidates:
        if start < period.starts_on < end:
            boundaries.add(period.starts_on)
        if start < period.ends_on < end:
            boundaries.add(period.ends_on)
    ordered = sorted(boundaries)
    selected: list[SchedulePeriodRef] = []
    for left, right in zip(ordered, ordered[1:], strict=False):
        covering = [p for p in candidates if p.starts_on <= left and right <= p.ends_on]
        if not covering:
            continue
        published = [p for p in covering if p.status == "published"]
        chosen = min(published or covering, key=lambda p: (p.ends_on, p.period_id))
        if chosen not in selected:
            selected.append(chosen)
    return tuple(selected)


def _gaps(start: Any, end: Any, side: str, selected: Sequence[SchedulePeriodRef]) -> tuple[UnplannedGap, ...]:
    relevant = sorted((p for p in selected if _overlaps(start, end, p.starts_on, p.ends_on)),
                      key=lambda p: (p.starts_on, p.ends_on, p.period_id))
    gaps: list[UnplannedGap] = []
    cursor = start
    for period in relevant:
        if period.starts_on > cursor:
            gaps.append(UnplannedGap(cursor, min(period.starts_on, end), side))
        if period.ends_on > cursor:
            cursor = min(period.ends_on, end)
        if cursor >= end:
            break
    if cursor < end:
        gaps.append(UnplannedGap(cursor, end, side))
    return tuple(gaps)


def resolve_continuity_window(target: SchedulePeriodRef, active_rule_horizons: Any,
                              department_periods: Iterable[SchedulePeriodRef]) -> ContinuityWindow:
    if target.lane != "primary":
        raise ValueError("continuity target must use the primary lane")
    lookback_days, lookahead_days = _horizons(active_rule_horizons)
    if lookback_days < 0 or lookahead_days < 0:
        raise ValueError("continuity horizons must be non-negative")
    lookback = (target.starts_on - timedelta(days=lookback_days), target.starts_on)
    lookahead = (target.ends_on, target.ends_on + timedelta(days=lookahead_days))
    periods = tuple(department_periods)
    selected = _periods_for_boundary(*lookback, target, periods) + tuple(
        p for p in _periods_for_boundary(*lookahead, target, periods)
        if p not in _periods_for_boundary(*lookback, target, periods))
    gaps = _gaps(*lookback, "lookback", selected) + _gaps(*lookahead, "lookahead", selected)
    return ContinuityWindow(lookback, lookahead, selected, gaps, bool(gaps))


def evaluate_context_staleness(stamp: ValidationDependencyStamp,
                               current_periods: Iterable[SchedulePeriodRef],
                               current_rule_bundle_revision: int,
                               current_calendar_revision: int) -> StalenessReport:
    current = {p.period_id: p for p in current_periods}
    reasons: list[Mapping[str, Any]] = []
    for dep in stamp.context_deps:
        period = current.get(dep.period_id)
        if period is None:
            reasons.append({"code": "UPSTREAM_PERIOD_MISSING", "period_id": dep.period_id})
            continue
        if period.revision != dep.revision or period.content_fingerprint != dep.content_fingerprint:
            reasons.append({"code": "UPSTREAM_PERIOD_CHANGED", "period_id": dep.period_id,
                            "expected_revision": dep.revision, "current_revision": period.revision,
                            "expected_fingerprint": dep.content_fingerprint,
                            "current_fingerprint": period.content_fingerprint})
        if period.lane != "primary" or period.status != "published":
            reasons.append({"code": "UPSTREAM_PERIOD_NO_LONGER_PUBLISHED_PRIMARY",
                            "period_id": dep.period_id, "lane": period.lane, "status": period.status})
    if stamp.rule_bundle_revision != current_rule_bundle_revision:
        reasons.append({"code": "RULE_BUNDLE_REVISION_DRIFT", "expected": stamp.rule_bundle_revision,
                        "current": current_rule_bundle_revision})
    if stamp.calendar_revision != current_calendar_revision:
        reasons.append({"code": "CALENDAR_REVISION_DRIFT", "expected": stamp.calendar_revision,
                        "current": current_calendar_revision})
    return StalenessReport(bool(reasons), tuple(reasons))


def compute_solver_binding_key(baseline_fingerprint: str,
                               context_deps: Iterable[ContextDependency],
                               solver_contract_version: str) -> str:
    payload = {"baseline_fingerprint": baseline_fingerprint,
               "context_deps": [{"period_id": d.period_id, "revision": d.revision,
                                 "content_fingerprint": d.content_fingerprint}
                                for d in sorted(context_deps, key=lambda d: (d.period_id, d.revision,
                                                                               d.content_fingerprint))],
               "solver_contract_version": solver_contract_version}
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()


def evaluate_publish_order_gate(period: SchedulePeriodRef, existing_periods: Iterable[SchedulePeriodRef], *,
                                context_stale: bool = False, incomplete_context: bool = False,
                                publish_order_policy: str = "strict_chronological",
                                incomplete_context_policy: str = "block") -> PublishOrderGateResult:
    if publish_order_policy not in PUBLISH_ORDER_POLICIES:
        raise ValueError("invalid publish_order_policy")
    if incomplete_context_policy not in INCOMPLETE_CONTEXT_POLICIES:
        raise ValueError("invalid incomplete_context_policy")
    errors: list[Mapping[str, Any]] = []
    warnings: list[Mapping[str, Any]] = []
    if context_stale:
        errors.append({"code": "STALE_CONTEXT"})
    if incomplete_context:
        item = {"code": "INCOMPLETE_CONTEXT"}
        (errors if incomplete_context_policy == "block" else warnings).append(item)
    earlier_drafts = sorted(
        (p for p in existing_periods if _same_scope(period, p) and p.lane == "primary"
         and p.status == "draft" and p.period_id != period.period_id and p.ends_on <= period.starts_on),
        key=lambda p: (p.ends_on, p.period_id), reverse=True)
    if earlier_drafts:
        item = {"code": "EARLIER_PERIOD_UNPUBLISHED",
                "period_ids": tuple(p.period_id for p in earlier_drafts)}
        (errors if publish_order_policy == "strict_chronological" else warnings).append(item)
    return PublishOrderGateResult(not errors, tuple(errors), tuple(warnings))

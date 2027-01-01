"""Pure, immutable period lanes and bounded continuity for schedule validation.

The module deliberately has no persistence or application imports.  Dates are treated as
half-open intervals, and all returned plans and reports are immutable snapshots.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
import hashlib
import json
from typing import Any
from collections.abc import Iterable, Mapping, Sequence


LANES = frozenset(("primary", "what_if"))
STATUSES = frozenset(("draft", "published", "archived"))
PUBLISH_ORDER_POLICIES = frozenset(("strict_chronological", "allow_with_warning"))
INCOMPLETE_CONTEXT_POLICIES = frozenset(("block", "warn"))
PUBLISHED_PERSON_CONFLICT = "OVERLAPPING_PUBLISHED_PERSON_TIME"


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


_MISSING = object()


@dataclass(frozen=True, slots=True)
class _AssignmentInterval:
    organisation_id: Any
    person_id: Any
    starts_at: datetime
    ends_at: datetime
    assignment_id: Any
    is_candidate: bool


def _assignment_field(value: Any, key: str) -> Any:
    return value.get(key, _MISSING) if isinstance(value, Mapping) else getattr(value, key, _MISSING)


def _parse_assignment_instant(value: Any, *, assignment_id: Any, field_name: str) -> tuple[datetime, bool]:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, date):
        parsed = datetime.combine(value, time.min)
    elif isinstance(value, str):
        text = value.strip()
        if text.endswith(("Z", "z")):
            text = f"{text[:-1]}+00:00"
        try:
            parsed_value = datetime.fromisoformat(text)
        except ValueError as exc:
            try:
                parsed_date = date.fromisoformat(text)
            except ValueError:
                raise ValueError(
                    f"assignment {assignment_id!r} has an invalid {field_name} instant"
                ) from exc
            parsed = datetime.combine(parsed_date, time.min)
        else:
            parsed = parsed_value
    else:
        raise ValueError(f"assignment {assignment_id!r} has an invalid {field_name} instant")

    is_aware = parsed.tzinfo is not None and parsed.utcoffset() is not None
    return parsed.astimezone(UTC) if is_aware else parsed, is_aware


def _normalise_assignment_interval(value: Any, *, is_candidate: bool) -> tuple[_AssignmentInterval, bool]:
    assignment_id = _field(value, "assignment_id", _field(value, "id"))
    pairs = (("starts_at", "ends_at"), ("start", "end"), ("starts_on", "ends_on"))
    selected: tuple[Any, Any, str, str] | None = None
    for start_key, end_key in pairs:
        start_value = _assignment_field(value, start_key)
        end_value = _assignment_field(value, end_key)
        if start_value is not _MISSING or end_value is not _MISSING:
            if start_value is _MISSING or end_value is _MISSING:
                raise ValueError(
                    f"assignment {assignment_id!r} must provide both {start_key} and {end_key}"
                )
            selected = (start_value, end_value, start_key, end_key)
            break
    if selected is None:
        raise ValueError(f"assignment {assignment_id!r} is missing assignment instants")

    start_value, end_value, start_key, end_key = selected
    starts_at, starts_aware = _parse_assignment_instant(
        start_value, assignment_id=assignment_id, field_name=start_key
    )
    ends_at, ends_aware = _parse_assignment_instant(
        end_value, assignment_id=assignment_id, field_name=end_key
    )
    if starts_aware != ends_aware:
        raise ValueError(f"assignment {assignment_id!r} mixes naive and timezone-aware instants")
    if starts_at >= ends_at:
        raise ValueError(f"assignment {assignment_id!r} ends_at must follow starts_at")
    return _AssignmentInterval(
        organisation_id=_field(value, "organisation_id"),
        person_id=_field(value, "person_id"),
        starts_at=starts_at,
        ends_at=ends_at,
        assignment_id=assignment_id,
        is_candidate=is_candidate,
    ), starts_aware


def validate_cross_department_published_overlap(candidate_assignments: Iterable[Any],
                                                 existing_published_assignments: Iterable[Any]) -> None:
    """Reject tenant-wide shared-person overlaps across published assignments."""
    incoming = tuple(candidate_assignments)
    existing = tuple(existing_published_assignments)
    intervals_by_scope: dict[tuple[Any, Any], list[_AssignmentInterval]] = {}
    awareness: bool | None = None
    for assignments, is_candidate in ((incoming, True), (existing, False)):
        for assignment in assignments:
            interval, is_aware = _normalise_assignment_interval(assignment, is_candidate=is_candidate)
            if awareness is None:
                awareness = is_aware
            elif awareness != is_aware:
                raise ValueError("assignment instants mix naive and timezone-aware values")
            if (_field(assignment, "status") == "published" and
                    _field(assignment, "blocks_person_time", False)):
                scope = (interval.organisation_id, interval.person_id)
                if None in scope:
                    raise ValueError("published blocking assignments require organisation_id and person_id")
                intervals_by_scope.setdefault(scope, []).append(interval)

    for intervals in intervals_by_scope.values():
        ordered = sorted(intervals, key=lambda item: (item.starts_at, item.ends_at, str(item.assignment_id)))
        active_candidate: _AssignmentInterval | None = None
        active_existing: _AssignmentInterval | None = None
        for current in ordered:
            conflict: _AssignmentInterval | None = None
            if current.is_candidate:
                if active_candidate is not None and active_candidate.ends_at > current.starts_at:
                    conflict = active_candidate
                elif active_existing is not None and active_existing.ends_at > current.starts_at:
                    conflict = active_existing
            elif active_candidate is not None and active_candidate.ends_at > current.starts_at:
                conflict = active_candidate
            if conflict is not None:
                candidate, existing_assignment = (
                    (current, conflict) if current.is_candidate else (conflict, current)
                )
                raise PeriodConflictError(
                    PUBLISHED_PERSON_CONFLICT,
                    details={"person_id": current.person_id,
                             "candidate_assignment_id": candidate.assignment_id,
                             "existing_assignment_id": existing_assignment.assignment_id},
                )
            if current.is_candidate:
                if active_candidate is None or current.ends_at > active_candidate.ends_at:
                    active_candidate = current
            elif active_existing is None or current.ends_at > active_existing.ends_at:
                active_existing = current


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

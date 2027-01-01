"""Pure accounting-window quota proration and open-window policy evaluation.

This module deliberately has no persistence or planning-draft dependencies.  A
draft is only used by :func:`evaluate_open_window_quota` to identify an open
tail.  Human availability events are the only input that can change a quota's
proration factor.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from functools import reduce
from math import gcd, lcm
from collections.abc import Sequence
from typing import Literal, get_args

from packages.contracts.schemas import DEFAULT_OPEN_WINDOW_MIN_MODE, OpenWindowMinMode


_EVENT_KINDS = {"approved_leave", "rotation_bounds", "employment_bounds", "fte_change"}


def resolve_open_window_min_mode(organisation, department, rule):
    """Validate every supplied level, including values shadowed by a narrower setting."""
    mode, source = DEFAULT_OPEN_WINDOW_MIN_MODE, 'system'
    for level, settings in (('organisation', organisation), ('department', department), ('rule', rule)):
        value = settings.get('open_window_min_mode')
        if value is not None:
            if value not in get_args(OpenWindowMinMode):
                raise ValueError(f"Invalid {level} open_window_min_mode: {value!r}")
            mode, source = value, level
    return mode, source


def _as_decimal(value: Decimal | int | float | Fraction) -> Decimal:
    if isinstance(value, Decimal):
        return value
    if isinstance(value, Fraction):
        return Decimal(value.numerator) / Decimal(value.denominator)
    return Decimal(str(value))


def _as_fraction(value: Decimal | int | float | Fraction) -> Fraction:
    if isinstance(value, Fraction):
        return value
    return Fraction(str(value))


def _day(value: date | datetime) -> date:
    return value.date() if isinstance(value, datetime) else value


@dataclass(frozen=True, slots=True)
class WindowRange:
    """A half-open calendar range, ``[starts_on, ends_on)``."""

    starts_on: date
    ends_on: date

    def __post_init__(self) -> None:
        if not isinstance(self.starts_on, date) or not isinstance(self.ends_on, date):
            raise TypeError("window boundaries must be dates")
        if self.starts_on >= self.ends_on:
            raise ValueError("window starts_on must be before ends_on")

    @property
    def days(self) -> tuple[date, ...]:
        return tuple(self.starts_on + timedelta(days=offset) for offset in range((self.ends_on - self.starts_on).days))


@dataclass(frozen=True, slots=True)
class HumanAvailabilityEvent:
    """A real human availability segment affecting an accounting window."""

    kind: Literal["approved_leave", "rotation_bounds", "employment_bounds", "fte_change"]
    starts_on: date
    ends_on: date
    fte_ratio: Decimal = Decimal("1")
    source_id: str | None = None

    def __post_init__(self) -> None:
        if self.kind not in _EVENT_KINDS:
            raise ValueError(f"unsupported human availability event kind: {self.kind!r}")
        if not isinstance(self.starts_on, date) or not isinstance(self.ends_on, date):
            raise TypeError("event boundaries must be dates")
        if self.starts_on >= self.ends_on:
            raise ValueError("event starts_on must be before ends_on")
        ratio = _as_decimal(self.fte_ratio)
        if ratio < 0 or ratio > 1:
            raise ValueError("fte_ratio must be between 0 and 1")
        object.__setattr__(self, "fte_ratio", ratio)


@dataclass(frozen=True, slots=True)
class ProrationSource:
    """A stable, synthetic description of an event that changed the factor."""

    kind: str
    source_id: str | None
    starts_on: date
    ends_on: date

    def __getitem__(self, key: str):
        return getattr(self, key)


@dataclass(frozen=True, slots=True)
class ProratedQuotaBounds:
    prorated_min: Decimal | None
    prorated_max: Decimal | None
    effective_ratio: Decimal
    quantum: Fraction
    proration_applied: bool
    proration_sources: tuple[ProrationSource, ...] = ()
    exact_ratio: Fraction = Fraction(1)


@dataclass(frozen=True, slots=True)
class QuotaDiagnostic:
    code: str
    blocking: bool
    message: str
    shortfall: Decimal | None = None
    remaining_tail_capacity: Decimal | None = None

    def __getitem__(self, key: str):
        return getattr(self, key)


@dataclass(frozen=True, slots=True)
class OpenWindowQuotaEvaluation:
    status: str
    has_unplanned_tail: bool
    carryover_remaining: Decimal
    diagnostics: tuple[QuotaDiagnostic, ...] = ()
    pacing_min: Decimal | None = None
    required_now: Decimal = Decimal(0)

    @property
    def violations(self) -> tuple[QuotaDiagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.blocking)

    @property
    def violation_codes(self) -> tuple[str, ...]:
        return tuple(item.code for item in self.violations)


def compute_duty_unit_gcd(unit_increments: Sequence[Decimal | int | Fraction]) -> Fraction:
    """Return the exact positive GCD of configured duty session increments."""
    if not unit_increments:
        raise ValueError("at least one duty-unit increment is required")
    values = [_as_fraction(value) for value in unit_increments]
    if any(value <= 0 for value in values):
        raise ValueError("duty-unit increments must be positive")
    denominator = lcm(*(value.denominator for value in values))
    numerators = [value.numerator * (denominator // value.denominator) for value in values]
    return Fraction(reduce(gcd, numerators), denominator)


def quantize_to_gcd(
    value: Decimal | int | Fraction,
    quantum: Decimal | int | Fraction,
    rounding: Literal["down", "up", "nearest", "half_up"] = "nearest",
    *,
    ceiling: Decimal | int | Fraction | None = None,
) -> Decimal:
    """Round a bound to an exactly realizable multiple of ``quantum``."""
    step = _as_fraction(quantum)
    if step <= 0:
        raise ValueError("quantum must be positive")
    raw = _as_fraction(value)
    if raw < 0:
        raise ValueError("value cannot be negative")
    if rounding not in {"down", "up", "nearest", "half_up"}:
        raise ValueError(f"unsupported quantization rounding: {rounding!r}")
    units = raw / step
    if rounding == "down":
        index = units.numerator // units.denominator
    elif rounding == "up":
        index = -((-units.numerator) // units.denominator)
    else:
        index = (units.numerator * 2 + units.denominator) // (2 * units.denominator)
    if ceiling is not None:
        if ceiling < 0:
            raise ValueError("ceiling cannot be negative")
        index = min(index, _as_fraction(ceiling) // step)
    return _as_decimal(step * index)


def _working_day_dates(accounting_window: WindowRange, working_days: int | Sequence[date | datetime]) -> tuple[date, ...]:
    if isinstance(working_days, bool):
        raise TypeError("working_days must be a count or sequence of dates")
    if isinstance(working_days, int):
        if working_days < 0:
            raise ValueError("working_days cannot be negative")
        days = tuple(day for day in accounting_window.days if day.weekday() < 5)
        if working_days > len(days):
            raise ValueError("working_days exceeds weekdays in accounting_window")
        return days[:working_days]
    days = tuple(_day(day) for day in working_days)
    if any(day < accounting_window.starts_on or day >= accounting_window.ends_on for day in days):
        raise ValueError("working day lies outside accounting_window")
    if len(set(days)) != len(days):
        raise ValueError("working_days contains duplicates")
    return tuple(sorted(days))


def _event_overlaps(event: HumanAvailabilityEvent, days: set[date]) -> bool:
    return any(event.starts_on <= day < event.ends_on for day in days)


def prorate_accounting_window(
    accounting_window: WindowRange,
    working_days: int | Sequence[date | datetime],
    human_events: Sequence[HumanAvailabilityEvent],
    base_min: Decimal | int | Fraction | None,
    base_max: Decimal | int | Fraction | None,
    duty_unit_increments: Sequence[Decimal | int | Fraction],
    *,
    eligible_days: set[date] | None = None,
    retained_share: Fraction = Fraction(1),
    rounding: Literal["down", "up", "nearest"] = "down",
) -> ProratedQuotaBounds:
    """Apply only real human availability events across the full accounting window."""
    if not 0 <= retained_share <= 1:
        raise ValueError('retained_share must be between 0 and 1')
    days = _working_day_dates(accounting_window, working_days)
    if not days:
        raise ValueError("accounting_window must contain at least one working day")
    full_days = len(days)
    if eligible_days is not None and (extra := eligible_days.difference(days)):
        # Rotation calendars can exchange a department weekday for a different working date.
        days += _working_day_dates(accounting_window, tuple(extra))
    events = tuple(human_events)
    if any(not isinstance(event, HumanAvailabilityEvent) for event in events):
        raise TypeError("human_events must contain HumanAvailabilityEvent values")
    if base_min is not None and _as_decimal(base_min) < 0:
        raise ValueError("base_min cannot be negative")
    if base_max is not None and _as_decimal(base_max) < 0:
        raise ValueError("base_max cannot be negative")
    if base_min is not None and base_max is not None and _as_decimal(base_min) > _as_decimal(base_max):
        raise ValueError("base_min cannot exceed base_max")
    quantum = compute_duty_unit_gcd(duty_unit_increments)
    day_set = set(days)
    bounds_by_kind = {
        kind: tuple(
            event
            for event in events
            if event.kind == kind and _event_overlaps(event, day_set)
        )
        for kind in ("rotation_bounds", "employment_bounds")
    }
    factors: list[Decimal] = []
    for current in days:
        fte_ratios = {
            event.fte_ratio
            for event in events
            if event.kind == "fte_change" and event.starts_on <= current < event.ends_on
        }
        if len(fte_ratios) > 1:
            raise ValueError(f"conflicting fte_change ratios overlap on {current.isoformat()}")
        if (eligible_days is not None and current not in eligible_days) or any(
            kind_events
            and not any(event.starts_on <= current < event.ends_on for event in kind_events)
            for kind_events in bounds_by_kind.values()
        ):
            factors.append(Decimal(0))
            continue
        if any(event.kind == "approved_leave" and event.starts_on <= current < event.ends_on for event in events):
            factors.append(Decimal(0))
            continue
        factor = Decimal(1)
        if fte_ratios:
            factor *= next(iter(fte_ratios))
        factors.append(factor)
    # Keep the fraction exact until quantization (3 * (1 / 3) must still be one).
    ratio = min(Fraction(sum(factors, Decimal(0))) / full_days, Fraction(1)) * retained_share
    effective_ratio = _as_decimal(ratio)
    changed_events = tuple(
        ProrationSource(event.kind, event.source_id, event.starts_on, event.ends_on)
        for event in events
        if _event_overlaps(event, day_set)
        and any(
            (event.kind in {"approved_leave", "rotation_bounds", "employment_bounds"} and event.starts_on <= day < event.ends_on)
            or (event.kind == "fte_change" and event.starts_on <= day < event.ends_on and event.fte_ratio != 1)
            for day in days
        )
    )
    applied = ratio != 1
    if not applied:
        changed_events = ()

    def scaled(value):
        if value is None:
            return None
        if not applied:
            return _as_decimal(value)
        return quantize_to_gcd(_as_fraction(value) * ratio, quantum, rounding, ceiling=value)

    prorated_min, prorated_max = scaled(base_min), scaled(base_max)
    if prorated_min is not None and prorated_max is not None and prorated_min > prorated_max:
        raise ValueError("prorated quota minimum cannot exceed maximum")
    return ProratedQuotaBounds(
        prorated_min,
        prorated_max,
        effective_ratio,
        quantum,
        applied,
        changed_events,
        ratio,
    )


def evaluate_open_window_quota(
    accounting_window: WindowRange,
    planning_window: WindowRange,
    prorated_bounds: ProratedQuotaBounds,
    earned_so_far: Decimal | int | Fraction,
    max_achievable_in_unplanned_tail: Decimal | int | Fraction | None,
    planned_working_days: int,
    full_window_working_days: int,
    open_window_min_mode: OpenWindowMinMode = DEFAULT_OPEN_WINDOW_MIN_MODE,
) -> OpenWindowQuotaEvaluation:
    """Evaluate a quota prefix and any unplanned tail without draft proration."""
    if open_window_min_mode not in get_args(OpenWindowMinMode):
        raise ValueError(f"unsupported open_window_min_mode: {open_window_min_mode!r}")
    if planned_working_days < 0 or full_window_working_days <= 0 or planned_working_days > full_window_working_days:
        raise ValueError("working-day counts must satisfy 0 <= planned <= full")
    earned = _as_decimal(earned_so_far)
    capacity = None if max_achievable_in_unplanned_tail is None else _as_decimal(max_achievable_in_unplanned_tail)
    if earned < 0 or (capacity is not None and capacity < 0):
        raise ValueError("earned and tail capacity cannot be negative")
    has_tail = planning_window.ends_on < accounting_window.ends_on
    minimum = prorated_bounds.prorated_min
    maximum = prorated_bounds.prorated_max
    if maximum is not None and earned > maximum:
        diagnostic = QuotaDiagnostic("MAX_EXCEEDED", True, "earned quota exceeds the hard maximum", earned - maximum, capacity)
        return OpenWindowQuotaEvaluation("max_exceeded", has_tail, Decimal(0), (diagnostic,))
    if minimum is None:
        return OpenWindowQuotaEvaluation("ok", has_tail, Decimal(0))
    if has_tail:
        pacing_min = None
        if open_window_min_mode == "eager_proportional_pacing":
            share = Fraction(planned_working_days, full_window_working_days)
            pacing_min = quantize_to_gcd(Fraction(minimum) * share, prorated_bounds.quantum, "up", ceiling=minimum)
        # An unknown ceiling cannot prove a shortfall. Pacing and hard maxima still bind.
        required = pacing_min or Decimal(0)
        if capacity is not None:
            required = max(minimum - capacity, required)
        if capacity is not None and earned + capacity < minimum:
            shortfall = minimum - earned - capacity
            diagnostic = QuotaDiagnostic("UNREACHABLE_MIN_HEADROOM", True, "remaining tail capacity cannot reach the minimum", shortfall, capacity)
            return OpenWindowQuotaEvaluation("unreachable_min_headroom", True, max(Decimal(0), minimum - earned),
                                             (diagnostic,), pacing_min, required)
        if pacing_min is None:
            return OpenWindowQuotaEvaluation("ok_carryover", True, max(Decimal(0), minimum - earned),
                                             required_now=required)
        if maximum is not None and pacing_min > maximum:
            raise ValueError("eager pacing minimum cannot exceed prorated maximum")
        if earned < pacing_min:
            diagnostic = QuotaDiagnostic("PREFIX_PACING_NOT_MET", True, "earned quota is below the proportional prefix target", pacing_min - earned, capacity)
            return OpenWindowQuotaEvaluation("pacing_not_met", True, max(Decimal(0), minimum - earned), (diagnostic,), pacing_min, required)
        return OpenWindowQuotaEvaluation("ok_pacing", True, max(Decimal(0), minimum - earned), (), pacing_min, required)
    if earned < minimum:
        diagnostic = QuotaDiagnostic("MIN_NOT_MET", True, "earned quota is below the closed-window minimum", minimum - earned, Decimal(0))
        return OpenWindowQuotaEvaluation("min_not_met", False, minimum - earned, (diagnostic,), required_now=minimum)
    return OpenWindowQuotaEvaluation("ok", False, Decimal(0), required_now=minimum)

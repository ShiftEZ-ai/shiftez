from datetime import date
from decimal import Decimal
from fractions import Fraction
from dataclasses import FrozenInstanceError

import pytest

from packages.domain.window_proration import (
    HumanAvailabilityEvent,
    WindowRange,
    compute_duty_unit_gcd,
    evaluate_open_window_quota,
    prorate_accounting_window,
    quantize_to_gcd,
)


def days(start, count):
    return tuple(date.fromordinal(start.toordinal() + offset) for offset in range(count))


def bounds(events=(), *, base_min=10, base_max=20, increments=(1, 2)):
    window = WindowRange(date(2027, 1, 18), date(2027, 2, 15))
    return prorate_accounting_window(window, days(date(2027, 1, 18), 28), events, base_min, base_max, increments)


def test_draft_boundaries_never_prorate_a_full_accounting_block():
    account = WindowRange(date(2027, 1, 18), date(2027, 2, 15))
    result = prorate_accounting_window(
        account,
        tuple(day for day in account.days if day.weekday() < 5),
        (),
        10,
        20,
        (1, 2),
    )
    assert result.proration_applied is False
    assert result.effective_ratio == Decimal("1")
    assert result.proration_sources == ()

    evaluation = evaluate_open_window_quota(
        account,
        WindowRange(date(2027, 1, 1), date(2027, 2, 1)),
        result,
        5,
        5,
        10,
        20,
    )
    assert evaluation.has_unplanned_tail is True
    assert evaluation.status == "ok_carryover"
    assert evaluation.carryover_remaining == Decimal("5")


@pytest.mark.parametrize(
    ("increments", "expected"),
    [((1, 2), Fraction(1)), ((Decimal("0.5"), Decimal("1.0")), Fraction(1, 2)), ((Decimal("1.5"), Decimal("2.0")), Fraction(1, 2))],
)
def test_duty_gcd_and_quantization_are_exact(increments, expected):
    assert compute_duty_unit_gcd(increments) == expected
    assert quantize_to_gcd(Decimal("1.75"), expected, "down") == Decimal("1.5" if expected == Fraction(1, 2) else "1")
    assert quantize_to_gcd(Decimal("1.25"), expected, "up") == Decimal("1.5" if expected == Fraction(1, 2) else "2")


def test_real_events_scale_and_report_leave_rotation_and_fte_sources():
    window = WindowRange(date(2027, 1, 4), date(2027, 1, 11))
    work = tuple(window.days)
    result = prorate_accounting_window(
        window,
        work,
        (
            HumanAvailabilityEvent("approved_leave", date(2027, 1, 5), date(2027, 1, 6), source_id="leave"),
            HumanAvailabilityEvent("rotation_bounds", date(2027, 1, 6), date(2027, 1, 11), source_id="rotation"),
            HumanAvailabilityEvent("fte_change", date(2027, 1, 8), date(2027, 1, 10), Decimal("0.5"), "fte"),
        ),
        7,
        14,
        (1.5, 2),
    )
    assert result.quantum == Fraction(1, 2)
    assert result.effective_ratio == Decimal(4) / Decimal(7)
    assert result.proration_applied is True
    assert [source.source_id for source in result.proration_sources] == ["leave", "rotation", "fte"]
    assert result.prorated_min == Decimal("4")
    assert result.prorated_max == Decimal("8")


@pytest.mark.parametrize("kind", ["rotation_bounds", "employment_bounds"])
def test_sequential_availability_segments_union_within_event_kind(kind):
    window = WindowRange(date(2027, 1, 1), date(2027, 1, 5))
    result = prorate_accounting_window(
        window,
        window.days,
        (
            HumanAvailabilityEvent(kind, date(2027, 1, 1), date(2027, 1, 3)),
            HumanAvailabilityEvent(kind, date(2027, 1, 3), date(2027, 1, 5)),
        ),
        1,
        1,
        (1,),
    )
    assert result.effective_ratio == Decimal("1")


def test_rotation_segment_gap_reduces_effective_ratio():
    window = WindowRange(date(2027, 1, 1), date(2027, 1, 5))
    result = prorate_accounting_window(
        window,
        window.days,
        (
            HumanAvailabilityEvent("rotation_bounds", date(2027, 1, 1), date(2027, 1, 2)),
            HumanAvailabilityEvent("rotation_bounds", date(2027, 1, 3), date(2027, 1, 5)),
        ),
        1,
        1,
        (1,),
    )
    assert result.effective_ratio == Decimal("0.75")


def test_overlapping_conflicting_fte_changes_fail_closed():
    window = WindowRange(date(2027, 1, 1), date(2027, 1, 3))
    with pytest.raises(ValueError, match="conflicting fte_change ratios"):
        prorate_accounting_window(
            window,
            window.days,
            (
                HumanAvailabilityEvent("fte_change", date(2027, 1, 1), date(2027, 1, 3), Decimal("0.5")),
                HumanAvailabilityEvent("fte_change", date(2027, 1, 2), date(2027, 1, 3), Decimal("0.75")),
            ),
            1,
            1,
            (1,),
        )


def test_quantized_prorated_bounds_never_invert():
    window = WindowRange(date(2027, 1, 1), date(2027, 1, 3))
    result = prorate_accounting_window(
        window,
        window.days,
        (HumanAvailabilityEvent("fte_change", date(2027, 1, 2), date(2027, 1, 3), Decimal("0.5")),),
        1,
        1,
        (1,),
    )
    assert result.effective_ratio == Decimal("0.75")
    assert result.prorated_min <= result.prorated_max


def test_eager_pacing_minimum_never_exceeds_prorated_maximum():
    account = WindowRange(date(2027, 1, 1), date(2027, 1, 3))
    result = prorate_accounting_window(
        account,
        account.days,
        (HumanAvailabilityEvent("fte_change", date(2027, 1, 2), date(2027, 1, 3), Decimal("0.5")),),
        4,
        4,
        (1,),
    )
    evaluation = evaluate_open_window_quota(
        account,
        WindowRange(date(2027, 1, 1), date(2027, 1, 2)),
        result,
        0,
        4,
        1,
        2,
        "eager_proportional_pacing",
    )
    assert evaluation.pacing_min <= result.prorated_max


def test_carryover_checks_tail_headroom_and_hard_maximum_first():
    account = WindowRange(date(2027, 1, 1), date(2027, 1, 29))
    planning = WindowRange(date(2027, 1, 1), date(2027, 1, 22))
    result = bounds()
    reachable = evaluate_open_window_quota(account, planning, result, 6, 5, 10, 20)
    assert reachable.status == "ok_carryover"
    assert reachable.carryover_remaining == Decimal("4")

    unreachable = evaluate_open_window_quota(account, planning, result, 6, 3, 10, 20)
    assert unreachable.violation_codes == ("UNREACHABLE_MIN_HEADROOM",)
    assert unreachable.diagnostics[0].shortfall == Decimal("1")

    exceeded = evaluate_open_window_quota(account, planning, result, 21, 0, 10, 20)
    assert exceeded.violation_codes == ("MAX_EXCEEDED",)


def test_eligible_dates_and_retained_share_round_only_after_exact_scaling():
    window = WindowRange(date(2027, 1, 4), date(2027, 1, 7))
    result = prorate_accounting_window(
        window, window.days, (), 3, 6, (1,), eligible_days=set(window.days[:2]), retained_share=Fraction(1, 2))
    assert result.exact_ratio == Fraction(1, 3)
    assert (result.prorated_min, result.prorated_max) == (1, 2)
    unchanged = prorate_accounting_window(window, window.days, (), 1.25, 1.25, (1,))
    assert unchanged.prorated_min == unchanged.prorated_max == Decimal('1.25')
    with pytest.raises(ValueError, match='retained_share'):
        prorate_accounting_window(window, window.days, (), 3, 6, (1,), retained_share=Fraction(4, 3))


def test_unknown_capacity_is_neither_a_proven_shortfall_nor_a_numeric_ceiling():
    account = WindowRange(date(2027, 1, 1), date(2027, 1, 29))
    prefix = WindowRange(account.starts_on, date(2027, 1, 15))
    result = bounds()
    carry = evaluate_open_window_quota(account, prefix, result, 2, None, 10, 20)
    assert (carry.status, carry.required_now, carry.carryover_remaining) == ("ok_carryover", 0, 8)
    paced = evaluate_open_window_quota(account, prefix, result, 2, None, 10, 20, "eager_proportional_pacing")
    assert (paced.violation_codes, paced.required_now) == (("PREFIX_PACING_NOT_MET",), 5)
    assert paced.diagnostics[0].remaining_tail_capacity is None
    exceeded = evaluate_open_window_quota(account, prefix, result, 21, None, 10, 20)
    assert exceeded.violation_codes == ("MAX_EXCEEDED",)
    assert exceeded.diagnostics[0].remaining_tail_capacity is None
    closed = evaluate_open_window_quota(account, account, result, 2, None, 20, 20)
    assert (closed.violation_codes, closed.required_now) == (("MIN_NOT_MET",), 10)


def test_eager_pacing_is_quantized_and_closed_windows_reconcile():
    account = WindowRange(date(2027, 1, 1), date(2027, 1, 29))
    planning = WindowRange(date(2027, 1, 1), date(2027, 1, 15))
    result = prorate_accounting_window(account, 20, (), 9, 20, (1.5, 2))
    pacing = evaluate_open_window_quota(account, planning, result, 2, 10, 10, 20, "eager_proportional_pacing")
    assert pacing.status == "pacing_not_met"
    assert pacing.pacing_min == Decimal("4.5")

    closed = evaluate_open_window_quota(account, account, result, 8, 0, 20, 20)
    assert closed.violation_codes == ("MIN_NOT_MET",)
    assert evaluate_open_window_quota(account, account, result, 9, 0, 20, 20).status == "ok"


def test_models_are_immutable_and_invalid_inputs_fail_closed():
    with pytest.raises(ValueError):
        WindowRange(date(2027, 1, 2), date(2027, 1, 1))
    with pytest.raises(ValueError):
        HumanAvailabilityEvent("fte_change", date(2027, 1, 1), date(2027, 1, 2), Decimal("-0.1"))
    with pytest.raises(ValueError):
        compute_duty_unit_gcd([])
    with pytest.raises(ValueError):
        compute_duty_unit_gcd([0, 1])
    with pytest.raises(FrozenInstanceError):
        WindowRange(date(2027, 1, 1), date(2027, 1, 2)).starts_on = date(2027, 1, 3)

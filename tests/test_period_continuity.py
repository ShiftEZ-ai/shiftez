from datetime import date, datetime

import pytest

from packages.domain.period_continuity import (
    ContextDependency,
    SchedulePeriodRef,
    ValidationDependencyStamp,
    compute_solver_binding_key,
    evaluate_context_staleness,
    evaluate_publish_order_gate,
    plan_clone_period,
    plan_promote_to_primary,
    resolve_continuity_window,
    validate_cross_department_published_overlap,
    validate_primary_non_overlap,
    PeriodConflictError,
)

D = date

def period(pid, start, end, *, lane="primary", status="draft", rev=1, fp=None, dept="d1"):
    return SchedulePeriodRef(pid, "org", dept, D.fromisoformat(start), D.fromisoformat(end), lane, status, rev, fp or pid + "-fp")


def test_primary_overlap_conflict_and_what_if_freedom():
    a = period("a", "2026-01-01", "2026-02-01")
    b = period("b", "2026-01-15", "2026-02-15")
    with pytest.raises(PeriodConflictError) as caught:
        validate_primary_non_overlap(b, [a])
    assert caught.value.code == "OVERLAPPING_PRIMARY_PERIOD"
    assert "create_what_if" in caught.value.allowed_resolutions
    assert "demote_overlapping_primary" in caught.value.allowed_resolutions
    clone = plan_clone_period(b)
    assert clone.lane == "what_if"
    validate_primary_non_overlap(clone, [a])


def test_adjacent_half_open_periods_are_valid():
    first = period("jan", "2026-01-01", "2026-01-15")
    second = period("feb", "2026-01-15", "2026-02-01")
    validate_primary_non_overlap(second, [first])


def test_published_overlap_is_immutable_and_promotion_demotes_only_drafts():
    published = period("published", "2026-01-01", "2026-01-15", status="published", fp="same")
    draft = period("draft", "2026-01-15", "2026-02-01")
    candidate = period("sandbox", "2026-01-10", "2026-02-01", lane="what_if", fp="changed")
    with pytest.raises(PeriodConflictError) as caught:
        plan_promote_to_primary(candidate, [published, draft])
    assert caught.value.code == "OVERLAPPING_PUBLISHED_PERIOD"
    tail = period("sandbox", "2026-01-01", "2026-02-01", lane="what_if", fp="same")
    plan = plan_promote_to_primary(tail, [published, draft])
    assert plan.promoted_period.starts_on == D(2026, 1, 15)
    assert plan.demoted_periods[0].period_id == "draft"
    assert plan.demoted_periods[0].lane == "what_if"


def test_continuity_emits_missing_middle_gap_and_excludes_what_if():
    target = period("mar", "2026-03-01", "2026-04-01")
    jan = period("jan", "2026-01-01", "2026-02-01", status="published")
    sandbox = period("sandbox", "2026-02-01", "2026-03-01", lane="what_if")
    window = resolve_continuity_window(target, (59, 0), [target, jan, sandbox])
    assert window.incomplete_context
    assert [(g.starts_on, g.ends_on, g.side) for g in window.unplanned_gaps] == [(D(2026, 2, 1), D(2026, 3, 1), "lookback")]


def test_continuity_prefers_published_over_primary_draft():
    target = period("target", "2026-03-01", "2026-04-01")
    draft = period("draft", "2026-02-01", "2026-03-01")
    published = period("published", "2026-02-15", "2026-03-01", status="published")
    window = resolve_continuity_window(target, (28, 0), [target, draft, published])
    assert window.covering_periods[-1].period_id == "published"


def test_context_stale_on_edit_amendment_delete_and_revision_drift():
    upstream = period("upstream", "2026-01-01", "2026-02-01", status="published", rev=2, fp="v2")
    stamp = ValidationDependencyStamp(1, "base", "solver-v1", (ContextDependency("upstream", 1, "v1"),), 4, 7)
    report = evaluate_context_staleness(stamp, [upstream], 5, 7)
    assert report.context_stale
    assert {r["code"] for r in report.reasons} == {"UPSTREAM_PERIOD_CHANGED", "RULE_BUNDLE_REVISION_DRIFT"}
    demoted = period("upstream", "2026-01-01", "2026-02-01", lane="what_if", rev=1, fp="v1")
    assert evaluate_context_staleness(stamp, [demoted], 4, 7).context_stale
    assert evaluate_context_staleness(stamp, [], 4, 7).reasons[0]["code"] == "UPSTREAM_PERIOD_MISSING"


def test_publish_gate_is_unidirectional_and_supports_both_policies():
    earlier = period("p1", "2026-01-01", "2026-02-01")
    later = period("p2", "2026-02-01", "2026-03-01")
    strict = evaluate_publish_order_gate(later, [earlier], publish_order_policy="strict_chronological")
    warning = evaluate_publish_order_gate(later, [earlier], publish_order_policy="allow_with_warning")
    assert not strict.allowed and strict.reason_codes == ("EARLIER_PERIOD_UNPUBLISHED",)
    assert warning.allowed and warning.warnings[0]["code"] == "EARLIER_PERIOD_UNPUBLISHED"
    assert evaluate_publish_order_gate(earlier, [later]).allowed
    assert not evaluate_publish_order_gate(later, [], context_stale=True).allowed
    assert evaluate_publish_order_gate(later, [], incomplete_context=True, incomplete_context_policy="warn").allowed


def test_cross_department_shared_staff_published_overlap_is_blocked():
    left = {"id": "a", "organisation_id": "org", "department_id": "d1", "person_id": "person",
            "starts_on": D(2026, 1, 10), "ends_on": D(2026, 1, 12), "status": "published", "blocks_person_time": True}
    right = {"id": "b", "organisation_id": "org", "department_id": "d2", "person_id": "person",
             "starts_on": D(2026, 1, 11), "ends_on": D(2026, 1, 13), "status": "published", "blocks_person_time": True}
    with pytest.raises(PeriodConflictError, match="OVERLAPPING_PUBLISHED_PERSON_TIME"):
        validate_cross_department_published_overlap([left], [right])


def test_cross_department_overlap_normalizes_assignment_instants_and_scopes_tenants():
    candidate = {
        "id": "candidate",
        "organisation_id": "org",
        "department_id": "d1",
        "person_id": "person",
        "starts_at": "2026-01-10T08:00:00",
        "ends_at": "2026-01-10T16:00:00",
        "status": "published",
        "blocks_person_time": True,
    }
    adjacent = {
        "id": "adjacent",
        "organisation_id": "org",
        "department_id": "d2",
        "person_id": "person",
        "start": datetime(2026, 1, 10, 16),
        "end": datetime(2026, 1, 11),
        "status": "published",
        "blocks_person_time": True,
    }
    validate_cross_department_published_overlap([candidate], [adjacent])

    overlapping = {**adjacent, "id": "overlapping", "start": "2026-01-10T15:00:00", "end": "2026-01-10T23:00:00"}
    with pytest.raises(PeriodConflictError, match="OVERLAPPING_PUBLISHED_PERSON_TIME"):
        validate_cross_department_published_overlap([candidate], [overlapping])

    validate_cross_department_published_overlap(
        [candidate],
        [{**overlapping, "blocks_person_time": False}, {**overlapping, "organisation_id": "other"}],
    )


def test_cross_department_overlap_checks_newly_published_assignments_against_each_other():
    first = {
        "id": "first",
        "organisation_id": "org",
        "department_id": "d1",
        "person_id": "person",
        "starts_at": "2026-01-10T08:00:00",
        "ends_at": "2026-01-10T16:00:00",
        "status": "published",
        "blocks_person_time": True,
    }
    second = {**first, "id": "second", "department_id": "d2", "starts_at": "2026-01-10T15:00:00",
              "ends_at": "2026-01-10T23:00:00"}
    with pytest.raises(PeriodConflictError, match="OVERLAPPING_PUBLISHED_PERSON_TIME"):
        validate_cross_department_published_overlap([first, second], [])


def test_solver_binding_is_stable_and_sensitive_to_each_contract_input():
    dep = (ContextDependency("p", 1, "fp"),)
    key = compute_solver_binding_key("base", dep, "v1")
    assert key == compute_solver_binding_key("base", tuple(reversed(dep)), "v1")
    assert key != compute_solver_binding_key("other", dep, "v1")
    assert key != compute_solver_binding_key("base", (ContextDependency("p", 2, "fp"),), "v1")
    assert key != compute_solver_binding_key("base", dep, "v2")


def test_clone_always_uses_what_if_even_from_published_source():
    clone = plan_clone_period(period("published", "2026-01-01", "2026-02-01", status="published"))
    assert clone.lane == "what_if" and clone.status == "draft"

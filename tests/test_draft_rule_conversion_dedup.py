"""After a rule conversion, an open draft checks each rule once and refreshes cleanly (#1107)."""
import copy
import uuid

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.score import schedule_score


def _create_policy(
    h,
    rule,
    *,
    scope=None,
    severity="mandatory",
    strength="medium",
    starts_on="2020-01-01",
    ends_on=None,
):
    definition = {
        "rule": rule,
        "scope": scope or {},
        "severity": severity,
        "exception_allowed": False,
    }
    if severity == "advisory":
        definition["strength"] = strength
    payload = {
        "name": f"Synthetic rule {str(uuid.uuid4())[:8]}",
        "owner": "Synthetic owner",
        "source": "Synthetic conversion test fixture",
        "starts_on": starts_on,
        "definition": definition,
    }
    if ends_on is not None:
        payload["ends_on"] = ends_on
    proposal = h.command("coordinator", "policy.create", payload)["record"]
    return h.command(
        "approver",
        "policy.activate",
        {"reason": "Independent synthetic review"},
        proposal["id"],
        proposal["revision"],
    )["record"]


def _convert_v2(h):
    plan = h.get("coordinator", "/api/rules/catalogue/migration?version=2&proof=true")
    assert not plan["blocked"], plan["blocked"]
    assert plan["proof"] and plan["proof"]["identical"], plan["proof"]
    proposal = h.command(
        "coordinator",
        "rule.migrate_to_catalogue",
        {
            "version": 2,
            "plan_hash": plan["plan_hash"],
            "reason": "Independent v2 conversion review",
        },
    )["record"]
    active = h.command(
        "approver",
        "rule.catalogue.activate",
        {"reason": "Independent v2 conversion approval"},
        proposal["id"],
        proposal["revision"],
    )["record"]
    return plan, active


def _refresh_rules(h, draft, *, status=200):
    preview = h.command(
        "coordinator",
        "workspace.baseline.refresh.preview",
        {},
        draft["id"],
        draft["revision"],
    )
    return h.command(
        "coordinator",
        "workspace.baseline.refresh.apply",
        {
            "expected_comparison_hash": preview["comparison_hash"],
            "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
            "decisions": {"rules": "use_department"},
            "reason": "Adopt department rule conversion",
        },
        draft["id"],
        draft["revision"],
        status=status,
    )


def _set_safety_use_default(h, setting):
    from .test_draft_config_items import needs_approval

    needs_approval(h, setting)


def _error_codes(validation):
    return sorted(f["code"] for f in validation["findings"] if f["severity"] == "error")


@pytest.mark.parametrize(
    "h",
    ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)],
    indirect=True,
)
def test_draft_checks_zero_limit_and_hours_goal_once_after_conversion(h):
    """Advisory hours goal + zero weekly maximum: one report, finding, contribution, unchanged score & fingerprint."""
    _create_policy(
        h,
        {"kind": "balance_goal", "metric": "hours", "period": "rota"},
        severity="advisory",
        strength="medium",
    )
    _create_policy(
        h,
        {"kind": "max_duties", "maximum": 0, "window": "week"},
        severity="mandatory",
    )
    draft = h.shift(h.workspace("Draft zero limit and hours goal"))["workspace"]
    draft = h.refresh_draft_baseline(draft)

    before_val = h.lifecycle(draft, "validate")["workspace"]["validation"]
    before_snap = h.snapshot(draft)
    before_score = schedule_score(
        copy.deepcopy(before_snap),
        copy.deepcopy(before_val),
        before_snap.get("generation_options"),
    )
    assert _error_codes(before_val) == ["MAX_DUTIES"]
    before_hours_goals = [g for g in before_val.get("goals", []) if g.get("metric") == "hours"]
    assert len(before_hours_goals) == 1

    _convert_v2(h)

    after_val = h.lifecycle(draft, "validate")["workspace"]["validation"]
    after_snap = h.snapshot(draft)
    after_score = schedule_score(
        copy.deepcopy(after_snap),
        copy.deepcopy(after_val),
        after_snap.get("generation_options"),
    )

    assert _error_codes(after_val) == ["MAX_DUTIES"]
    after_hours_goals = [g for g in after_val.get("goals", []) if g.get("metric") == "hours"]
    assert len(after_hours_goals) == 1
    assert after_hours_goals == before_hours_goals
    assert len(after_val["findings"]) == len(before_val["findings"])
    assert len(after_score["contributions"]) == len(before_score["contributions"])
    assert after_score == before_score
    assert after_snap["fingerprint"] == before_snap["fingerprint"]
    assert after_snap["input_manifest"]["token"] == before_snap["input_manifest"]["token"]


@pytest.mark.parametrize(
    "h",
    ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)],
    indirect=True,
)
def test_draft_with_safety_rules_and_scheduling_facts_deduplicates_and_refreshes(h):
    """v2 conversion with safety rules and scheduling facts keeps 1 entry per rule and refreshes without 409."""
    person = h.seed["people"][0]
    _create_policy(h, {"kind": "min_rest", "hours": 16}, severity="mandatory")
    _create_policy(h, {"kind": "minimum_cover", "minimum": 2}, severity="mandatory")
    _create_policy(
        h,
        {"kind": "max_duties", "maximum": 0, "window": "week"},
        scope={"person_id": person},
        severity="mandatory",
        starts_on="2026-10-01",
        ends_on="2026-10-31",
    )
    _create_policy(
        h,
        {"kind": "balance_goal", "metric": "hours", "period": "rota"},
        severity="advisory",
        strength="medium",
    )
    draft = h.shift(
        h.workspace("Draft safety and facts conversion"),
        start="2026-10-05T08:00:00+02:00",
        end="2026-10-05T12:00:00+02:00",
        people=[person],
    )["workspace"]
    draft = h.shift(
        draft,
        start="2026-10-05T20:00:00+02:00",
        end="2026-10-06T00:00:00+02:00",
        people=[person],
    )["workspace"]
    draft = h.refresh_draft_baseline(draft)

    before_val = h.lifecycle(draft, "validate")["workspace"]["validation"]
    before_snap = h.snapshot(draft)
    before_score = schedule_score(
        copy.deepcopy(before_snap),
        copy.deepcopy(before_val),
        before_snap.get("generation_options"),
    )
    assert _error_codes(before_val) == [
        "MAX_DUTIES",
        "MIN_REST",
        "SCOPED_COVERAGE_GAP",
        "SCOPED_COVERAGE_GAP",
    ]

    plan, _ = _convert_v2(h)
    assert len(plan["scheduling_facts"]) >= 1

    after_val = h.lifecycle(draft, "validate")["workspace"]["validation"]
    after_snap = h.snapshot(draft)
    after_score = schedule_score(
        copy.deepcopy(after_snap),
        copy.deepcopy(after_val),
        after_snap.get("generation_options"),
    )
    assert _error_codes(after_val) == _error_codes(before_val)
    assert len(after_val["findings"]) == len(before_val["findings"])
    assert after_score == before_score
    assert after_snap["fingerprint"] == before_snap["fingerprint"]

    refreshed = _refresh_rules(h, draft)
    assert refreshed["applied"] is True
    refreshed_val = h.lifecycle(refreshed["workspace"], "validate")["workspace"]["validation"]
    assert _error_codes(refreshed_val) == _error_codes(before_val)


def test_edited_converted_safety_rule_is_no_longer_treated_as_unchanged(h):
    """Editing a converted rule afterwards restores strictest-of-both checks and needs_approval refuses loosening."""
    person = h.seed["people"][0]
    _create_policy(h, {"kind": "min_rest", "hours": 16}, severity="mandatory")
    draft = h.shift(
        h.workspace("Draft edited converted safety rule"),
        start="2026-10-05T08:00:00+02:00",
        end="2026-10-05T12:00:00+02:00",
        people=[person],
    )["workspace"]
    draft = h.shift(
        draft,
        start="2026-10-05T20:00:00+02:00",
        end="2026-10-06T00:00:00+02:00",
        people=[person],
    )["workspace"]
    draft = h.refresh_draft_baseline(draft)
    before_fp = h.snapshot(draft)["fingerprint"]

    _convert_v2(h)
    assert h.snapshot(draft)["fingerprint"] == before_fp

    with transaction(h.app.state.engine) as db:
        rest_v2 = next(
            row
            for row in db.scalars(select(m.Policy))
            if row.status == "active"
            and row.kind == "catalogue"
            and row.definition["rule"].get("id") == "duty_spacing"
        )
        rest_id, rest_rev = rest_v2.id, rest_v2.revision
        lines = copy.deepcopy(rest_v2.definition["rule"]["lines"])
    lines[0]["numbers"]["min"]["value"] = 6
    edit_proposal = h.command(
        "coordinator",
        "rule.propose",
        {
            "catalogue_id": "duty_spacing",
            "catalogue_version": 2,
            "lines": lines,
            "expected_policy_id": rest_id,
            "expected_revision": rest_rev,
            "reason": "Loosen converted rest limit from 16h to 6h",
        },
    )["record"]
    h.command(
        "approver",
        "policy.activate",
        {"reason": "Approve loosened rest limit"},
        edit_proposal["id"],
        edit_proposal["revision"],
    )

    after_snap = h.snapshot(draft)
    assert after_snap["fingerprint"] != before_fp
    after_val = h.lifecycle(draft, "validate")["workspace"]["validation"]
    # Captured 16h rest limit still binds (8h gap < 16h) even though the live converted rule was loosened to 6h.
    assert _error_codes(after_val) == ["MIN_REST"]

    _set_safety_use_default(h, "needs_approval")
    refused = _refresh_rules(h, draft, status=409)
    assert refused["error"]["code"] == "SAFETY_RULE"


def test_removed_converted_safety_rule_still_refused_and_undo_refreshes(h):
    """Retiring a converted safety rule without replacement is still refused; undoing conversion refreshes cleanly."""
    _create_policy(h, {"kind": "min_rest", "hours": 16}, severity="mandatory")
    draft_before = h.workspace("Draft before conversion")

    _, conversion = _convert_v2(h)
    draft_after = h.workspace("Draft after conversion")

    # Undoing the conversion restores the legacy safety rule -> draft_after can refresh cleanly.
    h.command(
        "approver",
        "rule.catalogue.undo",
        {"reason": "Undo conversion"},
        conversion["id"],
        conversion["revision"],
    )
    undone_refresh = _refresh_rules(h, draft_after)
    assert undone_refresh["applied"] is True

    # Re-convert, then retire the converted safety rule without replacement -> draft_before refresh is refused.
    from .governance_support import retire_rule

    _convert_v2(h)
    with transaction(h.app.state.engine) as db:
        rest_v2 = next(
            row
            for row in db.scalars(select(m.Policy))
            if row.status == "active"
            and row.kind == "catalogue"
            and row.definition["rule"].get("id") == "duty_spacing"
        )
        rest_row = {"id": rest_v2.id, "revision": rest_v2.revision}
    retire_rule(h, rest_row, "Retire converted rest rule without replacement")
    refused = _refresh_rules(h, draft_before, status=409)
    assert refused["error"]["code"] == "SAFETY_RULE"

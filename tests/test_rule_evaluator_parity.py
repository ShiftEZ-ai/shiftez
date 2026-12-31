"""Pure contract parity tests for Wave C1-A's shared evaluator boundary."""
from copy import deepcopy
from datetime import date

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain.rule_evaluator import (
    RuleEvaluationSnapshot,
    effective_day_for_ui,
    evaluate_proposal_impact,
    evaluate_rule_reach,
    evaluate_schedule_rules,
    evaluate_staffing_pool,
)


def _snapshot():
    people_period = {
        "organisation": {"timezone": "UTC"},
        "people": {
            "p1": {"id": "p1", "active": True, "tags": ["Lead Primary"]},
            "p2": {"id": "p2", "active": True, "tags": [{"id": "tag-backup"}]},
            "p3": {"id": "p3", "active": True, "tags": []},
        },
        "tags": {
            "tag-primary": {"id": "tag-primary", "name": "Lead Primary", "members": {"people": ["p1"]}},
            "tag-backup": {"id": "tag-backup", "name": "Lead Backup", "members": {"people": ["p2"]}},
        },
        "memberships": [
            {"person_id": "p1", "category_id": "senior", "starts_on": "2020-01-01"},
            {"person_id": "p2", "category_id": "senior", "starts_on": "2020-01-01"},
            {"person_id": "p3", "category_id": "junior", "starts_on": "2020-01-01"},
        ],
        "eligibilities": [{"person_id": "p1", "service_id": "clinic", "starts_on": "2020-01-01"}],
        "availability": [],
        "services": {"clinic": {"id": "clinic"}},
    }
    return RuleEvaluationSnapshot.from_inputs(
        people_period, {}, {"kind": "team_leads"}, (date(2027, 1, 1), date(2027, 1, 2))
    )


def _lead_rule(minimum=2):
    return {
        "kind": "team_leads",
        "minimum": minimum,
        "scope": {"category_id": "senior", "service_id": "clinic"},
        "selection_order": [
            {"conditions": [{"field": "tags", "values": ["tag-primary"]}]},
            {"conditions": [{"field": "tags", "values": ["tag-backup"]}]},
        ],
    }


def test_snapshot_is_immutable_and_fingerprint_is_stable_and_sensitive():
    snapshot = _snapshot()
    before = deepcopy(snapshot.domain_data())
    same = RuleEvaluationSnapshot.from_inputs(before, {}, {"kind": "team_leads"}, (date(2027, 1, 1), date(2027, 1, 2)))
    changed = RuleEvaluationSnapshot.from_inputs({**before, "people": {**before["people"], "p3": {"id": "p3", "active": False}}}, {}, {"kind": "team_leads"}, (date(2027, 1, 1), date(2027, 1, 2)))
    evaluate_rule_reach(snapshot, _lead_rule(), query_day=date(2027, 1, 1))
    evaluate_staffing_pool(snapshot, _lead_rule())
    assert snapshot.domain_data() == before
    assert snapshot.input_fingerprint == same.input_fingerprint
    assert snapshot.input_fingerprint != changed.input_fingerprint


def test_priority_tiers_are_disjoint_and_all_consumers_share_reach():
    snapshot = _snapshot()
    rule = _lead_rule()
    reach = evaluate_rule_reach(snapshot, rule, query_day=date(2027, 1, 1))
    pool = evaluate_staffing_pool(snapshot, rule)
    assert reach.entry_reach == reach.check_reach == len(reach.matched_person_ids)
    assert pool.matched_person_ids == reach.matched_person_ids == frozenset({"p1", "p2"})
    assert pool.priority_tiers == (frozenset({"p1"}), frozenset({"p2"}))
    assert not (pool.priority_tiers[0] & pool.priority_tiers[1])
    assert pool.eligible_person_ids == frozenset({"p1"})
    assert pool.shortfall == 1
    assert pool.dropoff_counts == {
        "matched_reach": 0, "after_category": 0, "after_tag_tiers": 0,
        "after_service_eligibility": 1, "after_duty_type": 0, "after_availability": 0,
    }
    impact = evaluate_proposal_impact(snapshot, _lead_rule(1), baseline_rule=rule, query_day=date(2027, 1, 1))
    assert impact.added_person_ids == frozenset()
    assert impact.removed_person_ids == frozenset()
    assert evaluate_schedule_rules(snapshot).input_fingerprint == snapshot.input_fingerprint


def test_future_line_uses_later_query_date_for_entry_and_check_reach():
    snapshot = _snapshot()
    reach = evaluate_rule_reach(snapshot, {**_lead_rule(), "starts_on": "2027-01-10"}, query_day=date(2027, 1, 1))
    assert reach.effective_day == date(2027, 1, 10)
    assert reach.entry_reach == reach.check_reach
    assert effective_day_for_ui(date(2027, 1, 1), date(2027, 1, 10)) == date(2027, 1, 10)


def test_mandatory_safety_kind_cannot_be_downgraded():
    kind = next(iter(ALWAYS_MANDATORY_KINDS))
    snapshot = _snapshot()
    rule = {"kind": kind, "severity": "advisory"}
    assert evaluate_rule_reach(snapshot, rule, query_day=date(2027, 1, 1)).mandatory_severity == "mandatory"
    assert kind in evaluate_schedule_rules(
        RuleEvaluationSnapshot.from_inputs(snapshot.people_period, snapshot.calendar_snapshot, [rule], snapshot.target_window)
    ).mandatory_kinds

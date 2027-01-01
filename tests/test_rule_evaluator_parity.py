"""Pure contract parity tests for Wave C1-A's shared evaluator boundary."""
from copy import deepcopy
from datetime import date
import pytest
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS
from packages.domain.rule_evaluator import (
    RuleEvaluationSnapshot,
    effective_day_for_ui,
    evaluate_proposal_impact,
    evaluate_rule_reach,
    evaluate_schedule_rules,
    evaluate_staffing_pool,
)
from packages.domain.rule_evaluator.resolver import _PERSON_FIELDS, _condition_match, _person_values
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


def test_capability_scope_is_dated_and_unknown_fields_fail_closed():
    people = _snapshot().domain_data()
    people["grants"] = [{"person_id": "p1", "capability_id": "skill-a", "starts_on": "2020-01-01"}]
    people["capabilities"] = {"skill-a": {"id": "skill-a", "active": True}}
    snapshot = RuleEvaluationSnapshot.from_inputs(people, {}, {"kind": "team_leads"}, (date(2027, 1, 1), date(2027, 1, 2)))
    rule = {"kind": "team_leads", "scope": {"conditions": {
        "conditions": [{"field": "capability_ids", "values": ["skill-a"]}],
    }}}
    assert evaluate_rule_reach(snapshot, rule).matched_person_ids == frozenset({"p1"})
    with pytest.raises(ValueError, match="Unsupported person condition field"):
        evaluate_rule_reach(snapshot, {"kind": "team_leads", "scope": {"conditions": {
            "conditions": [{"field": "future_person_dimension", "values": ["anything"]}],
        }}})


def test_tag_scope_names_and_canonical_ids_have_identical_reach_and_pool():
    snapshot = _snapshot()
    by_name = {**_lead_rule(), "scope": {"tags": ["Lead Primary"], "service_id": "clinic"}}
    by_id = {**_lead_rule(), "scope": {"tags": ["tag-primary"], "service_id": "clinic"}}
    name_reach = evaluate_rule_reach(snapshot, by_name, query_day=date(2027, 1, 1))
    id_reach = evaluate_rule_reach(snapshot, by_id, query_day=date(2027, 1, 1))
    assert name_reach.matched_person_ids == id_reach.matched_person_ids == frozenset({"p1"})
    assert evaluate_staffing_pool(snapshot, by_name).matched_person_ids == frozenset({"p1"})
    assert evaluate_staffing_pool(snapshot, by_name).eligible_person_ids == frozenset({"p1"})


def test_composite_service_eligibility_matches_each_scoped_service_only_on_active_dates():
    people = _snapshot().domain_data()
    people["eligibilities"] = [{
        "person_id": "p1", "service_id": "a", "scope_service_ids": ["a", "b"],
        "starts_on": "2027-01-01", "ends_on": "2027-01-03",
    }]
    people["services"] = {"a": {"id": "a"}, "b": {"id": "b"}}
    rule = {"kind": "team_leads", "minimum": 1, "scope": {"service_id": "b"}}
    active = RuleEvaluationSnapshot.from_inputs(people, {}, rule, (date(2027, 1, 2), date(2027, 1, 3)))
    outside = RuleEvaluationSnapshot.from_inputs(people, {}, rule, (date(2027, 1, 3), date(2027, 1, 4)))
    assert evaluate_staffing_pool(active, rule).eligible_person_ids == frozenset({"p1"})
    assert evaluate_staffing_pool(outside, rule).eligible_person_ids == frozenset()


def test_active_and_is_active_conditions_match_boolean_person_state():
    data = _snapshot().domain_data()
    data["people"]["p2"]["active"] = False
    day = date(2027, 1, 1)

    assert _condition_match(data, "p1", {"field": "active", "value": True}, day)
    assert not _condition_match(data, "p2", {"field": "active", "value": True}, day)
    assert _condition_match(data, "p2", {"field": "is_active", "value": False}, day)
    assert not _condition_match(data, "p1", {"field": "is_active", "value": False}, day)


def test_every_person_condition_field_is_supported_and_unknown_fields_fail_closed():
    data = _snapshot().domain_data()

    for field in _PERSON_FIELDS:
        assert _person_values(data, "p1", field, date(2027, 1, 1)) is not None, field

    with pytest.raises(ValueError, match="Unsupported person condition field"):
        _person_values(data, "p1", "future_person_dimension", date(2027, 1, 1))

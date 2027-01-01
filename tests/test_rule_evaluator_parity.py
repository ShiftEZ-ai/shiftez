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


def test_every_stored_safety_kind_stays_mandatory():
    snapshot = _snapshot()
    rules = [{'kind': kind, 'severity': 'advisory'} for kind in ALWAYS_MANDATORY_KINDS]
    inputs = RuleEvaluationSnapshot.from_inputs(snapshot.people_period, {}, rules, snapshot.target_window)
    assert evaluate_schedule_rules(inputs).mandatory_kinds == ALWAYS_MANDATORY_KINDS


def test_solver_and_validator_use_the_same_order_and_preserve_hard_lead_minimum():
    from packages.domain.cp_sat import generate
    from packages.domain.solver_summary import summarise
    from packages.domain.validation import evaluate
    from packages.domain.validation_scope import assignment_scope
    from .test_hotfix_placement_seniority import _base_snapshot, _catalogue_policy, _id

    senior, backup = _id('senior'), _id('backup')
    duty, clinic, room, sid = map(_id, ('duty', 'clinic', 'room', 'session'))
    tags = {_id(name): {'name': name, 'members': {'people': [pid]}}
            for name, pid in [('Primary', senior), ('Reserve', backup)]}
    order = [{'conditions': [{'field': 'tags', 'values': [key]}]} for key in tags]
    line = {'id': _id('lead-line'), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
            'settings': {'team_lead_requirement': {'selection_order': order}}}
    data = _base_snapshot(
        people_specs=[{'id': senior, 'name': 'One', 'tags': ['Primary']},
                      {'id': backup, 'name': 'Two', 'tags': ['Reserve']}],
        locations=[{'id': room, 'name': 'Room'}], services=[{'id': clinic, 'name': 'Service'}],
        types=[{'id': duty, 'name': 'Duty', 'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}}],
        shifts=[{'id': sid, 'assignment_type_id': duty, 'location_id': room, 'service_ids': [clinic],
                 'start': '2027-01-04T08:00:00+00:00', 'end': '2027-01-04T12:00:00+00:00'}],
        policies=[_catalogue_policy(_id('leaders'), 'Lead', 'team_leads', [line])], tags=tags)
    before = deepcopy(data)
    checked = evaluate(data)
    [gap] = [row for row in checked['findings'] if row['code'] == 'LEAD_GAP']
    assert gap['severity'] == 'error'
    assert set(gap['cause']['stage_counts'].values()) == {2}
    assert set(gap['cause']['dropoff_counts'].values()) == {0}
    summary = summarise(data, checked, [], {sid})
    [evidence] = summary['staffing_shortfalls']
    assert evidence['stage_counts'] == gap['cause']['stage_counts']
    assert evidence['dropoff_counts'] == gap['cause']['dropoff_counts']
    inputs = RuleEvaluationSnapshot.from_inputs(data, {}, data['policies'], (date(2027, 1, 4), date(2027, 1, 5)))
    scoped = evaluate_schedule_rules(inputs, scope=assignment_scope(data, [], data['shifts']))
    assert scoped.explanation_evidence == (evidence,)
    assert scoped.input_fingerprint == inputs.input_fingerprint
    solved = generate(data, 5, workers=1, deterministic=True)
    assert solved['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, solved
    assert solved['validation']['valid']
    [decision] = solved['summary']['lead_decisions']
    assert [(p['person_id'], p['matched_tier']) for p in decision['selected']] == [(senior, 1)]
    assert [(p['person_id'], p['matched_tier']) for p in decision['skipped']] == [(backup, 2)]
    assert data == before

    # Neither a second tier nor a fallback proposal can weaken a hard count.
    line['numbers']['min']['value'] = 2
    strict = generate(data, 5, workers=1, deterministic=True, feasibility_only=True)
    assert strict['solver_status'] == 'INFEASIBLE', strict
    proposal = generate(data, 5, workers=1, deterministic=True, diagnostic_proposal=True)
    assert proposal['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, proposal
    assert not proposal['validation']['valid']
    [short] = proposal['summary']['staffing_shortfalls']
    assert short == evidence


def _overnight_lead_snapshot(*, extra_cover=False):
    from .test_hotfix_placement_seniority import _base_snapshot, _catalogue_policy, _id

    duty, clinic, room, skill = map(_id, ('night', 'clinic', 'room', 'skill'))
    effective = '2027-01-05'
    order = [{'conditions': [{'field': 'capability_ids', 'values': [skill]}]}]
    line = {'id': _id('night-line'), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
            'settings': {'team_lead_requirement': {'selection_order': order}}}
    policy = _catalogue_policy(_id('leaders'), 'Lead', 'team_leads', [line], starts_on=effective)
    data = _base_snapshot(
        people_specs=[{'id': _id(name), 'name': name} for name in ('One', 'Two')],
        locations=[{'id': room, 'name': 'Room'}], services=[{'id': clinic, 'name': 'Service'}],
        types=[{'id': duty, 'name': 'Night', 'definition': {
            'extra_cover': extra_cover, 'requirements': [{'minimum': 1, 'maximum': 1}]}}],
        shifts=[{'id': _id('session'), 'assignment_type_id': duty, 'location_id': room,
                 'service_ids': [clinic], 'start': '2027-01-04T20:00:00+00:00', 'end': '2027-01-05T08:00:00+00:00'}],
        policies=[policy])
    data['capabilities'][skill] = {'id': skill, 'name': 'Night lead', 'starts_on': '2020-01-01', 'ends_on': None}
    data['grants'] = [{'person_id': pid, 'capability_id': skill, 'department_id': policy['department_id'],
                       'service_id': None, 'starts_on': effective, 'ends_on': None} for pid in data['people']]
    return data


def test_skipped_lead_uses_only_the_required_part_of_an_overnight_duty():
    from packages.domain.cp_sat import generate
    from packages.domain.validation import evaluate

    data = _overnight_lead_snapshot()
    [gap] = [row for row in evaluate(data)['findings'] if row['code'] == 'LEAD_GAP']
    assert gap['start'] == '2027-01-05T00:00:00+00:00'
    assert gap['cause']['stage_counts']['after_tag_tiers'] == 2
    solved = generate(data, 5, workers=1, deterministic=True)
    assert solved['solver_status'] in {'FEASIBLE', 'OPTIMAL'}, solved
    assert solved['validation']['valid']
    [decision] = solved['summary']['lead_decisions']
    [selected], [skipped] = decision['selected'], decision['skipped']
    assert {selected['person_id'], skipped['person_id']} == set(data['people'])
    assert selected['matched_tier'] == skipped['matched_tier'] == 1
    assert selected['matched_tier_label'] == skipped['matched_tier_label'] == 'Night lead'


def test_open_extra_cover_keeps_the_grouped_lead_rule_in_shortfall_evidence():
    from packages.domain.solver_summary import summarise
    from packages.domain.validation import evaluate

    data = _overnight_lead_snapshot(extra_cover=True)
    checked = evaluate(data)
    assert checked['valid']
    assert all(row['code'] != 'LEAD_GAP' for row in checked['findings'])
    summary = summarise(data, checked, [], set(data['focus_ids']))
    [lead] = [row for row in summary['staffing_shortfalls'] if row['code'] == 'LEAD_GAP']
    assert lead['rule_id'] == data['policies'][0]['id']
    assert lead['start'] == '2027-01-05T00:00:00+00:00'


def test_raw_cover_credit_and_scoped_gap_share_tag_ids_and_display_names():
    from packages.domain.finding_causes import FindingCauses
    from packages.domain.validation import staffing_credit
    from .test_hf01_team_lead_pool import A, B, _lead_shift, _typed_data

    data = _typed_data()
    data['tags'] = {'primary': {'name': 'First', 'members': {'people': ['p1']}}}
    data['people']['p1']['tags'] = ['First']
    order = [{'conditions': [{'field': 'tags', 'values': ['primary']}]}]
    policy = {'id': 'cover', 'name': 'Cover', 'department_id': 'dept-1',
              'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {
                  'kind': 'minimum_cover', 'minimum': 2, 'selection_order': order}}}
    shift = _lead_shift('joint', ['clinic_a'])
    data['shifts'] = [shift]
    before = deepcopy(data)
    assert staffing_credit(data, policy, shift, A, B, {'p1': 1, 'p2': 1, 'p3': 1}) == {'p1': 1}
    cause = FindingCauses(data).coverage('SCOPED_COVERAGE_GAP', shift['id'], A, B,
                                         {'available': 0, 'required': 2}, policy)['cause']
    assert cause['eligible_people'] == 1
    assert cause['stage_counts'] == {
        'matched_reach': 3, 'after_category': 3, 'after_tag_tiers': 1,
        'after_service_eligibility': 1, 'after_duty_type': 1, 'after_availability': 1}
    assert cause['dropoff_counts']['after_tag_tiers'] == 2
    assert data == before


def test_grouped_intervals_keep_their_own_evidence_without_mutating_findings():
    from packages.domain.rule_evaluator import validation_staffing_diagnostics

    pool = evaluate_staffing_pool(_snapshot(), _lead_rule())
    cause = {'stage_counts': pool.stage_counts, 'dropoff_counts': pool.dropoff_counts}
    first = {'code': 'LEAD_GAP', 'shift_id': 'joint', 'rule_id': 'lead', 'person_id': None,
             'start': '2027-01-01T08:00:00Z', 'end': '2027-01-01T09:00:00Z', 'cause': cause}
    second = {'code': 'SCOPED_COVERAGE_GAP', 'rule_id': 'cover', 'cause': cause,
              'start': first['end'], 'end': '2027-01-01T12:00:00Z'}
    check = {'findings': [{**first, 'detail': {'derived_findings': [second]}}]}
    before = deepcopy(check)
    primary, derived = validation_staffing_diagnostics(check)
    assert primary['rule_id'] == 'lead' and primary['end'] == derived['start']
    assert (derived['shift_id'], derived['rule_id'], derived['end']) == ('joint', 'cover', second['end'])
    derived['stage_counts']['after_category'] = 0
    assert check == before

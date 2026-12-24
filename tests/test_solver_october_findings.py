"""Synthetic October shortfalls retain canonical detail and honest search status."""
import copy

import pytest

from packages.domain.solver_diagnostics import explain_unmet_requirements
from packages.domain.validation import evaluate, finding_observations
from packages.domain.cp_sat import generate


@pytest.fixture
def october_shortfalls(h):
    intern, *fellows = h.seed["people"][:3]
    optional = h.configure("assignment_types", {
        "name": "Synthetic clinical session", "starts_on": "2020-01-01",
        "definition": {"requirements": [], "session_units": 1}})["record"]["id"]
    quota = h.policy({"kind": "block_quota", "starts_on": "2026-10-04", "ends_on": None,
                      "repeat": True, "window_alignment": "fixed", "window_days": 7,
                      "metric": "session_units", "comparison": "minimum", "amount": 6},
                     {"person_id": intern})
    sport = h.cover_target(2, {"person_ids": fellows, "service_id": h.seed["services"][1]})
    workspace = h.workspace(start="2026-10-04", end="2026-10-18")
    for day in ("2026-10-04", "2026-10-05", "2026-10-11", "2026-10-12"):
        workspace = h.shift(workspace, start=day + "T08:00:00+02:00", end=day + "T12:00:00+02:00",
                            typ=optional, people=[intern])["workspace"]
    for day in ("2026-10-05", "2026-10-06", "2026-10-07", "2026-10-08",
                "2026-10-12", "2026-10-13", "2026-10-14"):
        workspace = h.shift(workspace, start=day + "T13:00:00+02:00", end=day + "T16:00:00+02:00",
                            typ=optional, service=1, people=[])["workspace"]
    data = h.snapshot(workspace)
    return data, evaluate(data), quota["id"], sport["id"], intern


def objectives(*, coverage=True, minima=True, weighted=True, stalled=()):
    return [{"name": name, "proven_optimal": proven, "stopped_without_improvement": name in stalled}
            for name, proven in (("coverage", coverage), ("diagnostic_minima", minima), ("weighted", weighted))]


def test_october_diagnostics_keep_both_weekly_minima_and_every_scoped_target(october_shortfalls):
    data, validation, quota, sport, intern = october_shortfalls
    canonical = [f for f in finding_observations(validation)
                 if f["code"] in {"QUOTA_BELOW_MINIMUM", "SCOPED_COVERAGE_GAP"}]
    assert len(canonical) == 9
    rows = explain_unmet_requirements(data, validation, objectives(
        minima=False, weighted=False, stalled={"diagnostic_minima", "weighted"}))
    weekly = [row for row in rows if row["rule_id"] == quota]
    targets = [row for row in rows if row["rule_id"] == sport]
    assert len(weekly) == 2 and len(targets) == 7
    assert {row["person_id"] for row in weekly} == {intern}
    assert len({(row["start"], row["end"]) for row in weekly}) == 2
    assert {(row["actual"], row["required"], row["tier"], row["severity"]) for row in weekly} == {
        (2, 6, "diagnostic_minima", "error")}
    assert len({row["shift_id"] for row in targets}) == 7
    assert {(row["actual"], row["required"], row["tier"], row["severity"]) for row in targets} == {
        (0, 2, "weighted", "warning")}
    assert all(row["code"] == "SEARCH_STOPPED_WITHOUT_IMPROVEMENT" and row["proven"] is False for row in rows)
    assert all(str(row["actual"]) in row["message"] and str(row["required"]) in row["message"] for row in rows)
    assert {(row["finding_code"], row["rule_id"], row["shift_id"], row["person_id"], row["start"], row["end"])
            for row in rows} == {
        (f["code"], f["rule_id"], f["shift_id"], f["person_id"], f["start"], f["end"]) for f in canonical}


def test_october_diagnostics_use_the_relevant_and_earlier_objective_receipts(october_shortfalls):
    data, validation, quota, sport, _ = october_shortfalls
    cases = [
        (objectives(minima=False), "SEARCH_INCOMPLETE", "SEARCH_INCOMPLETE"),
        (objectives(coverage=False), "SEARCH_INCOMPLETE", "SEARCH_INCOMPLETE"),
        (objectives(weighted=False, stalled={"weighted"}), "OBJECTIVE_TRADEOFF", "SEARCH_STOPPED_WITHOUT_IMPROVEMENT"),
        (objectives(), "OBJECTIVE_TRADEOFF", "OBJECTIVE_TRADEOFF"),
        (objectives()[:2], "OBJECTIVE_TRADEOFF", "SEARCH_INCOMPLETE"),
        ([], "SEARCH_INCOMPLETE", "SEARCH_INCOMPLETE"),
    ]
    for receipts, quota_code, sport_code in cases:
        rows = explain_unmet_requirements(data, validation, receipts)
        assert {row["code"] for row in rows if row["rule_id"] == quota} == {quota_code}, receipts
        assert {row["code"] for row in rows if row["rule_id"] == sport} == {sport_code}, receipts
        assert all(row["proven"] is False for row in rows)
        for row in rows:
            if row["code"] == "OBJECTIVE_TRADEOFF":
                assert "does not prove the individual requirement impossible" in row["message"]


def test_mandatory_scoped_cover_uses_coverage_priority(october_shortfalls):
    data, _, _, sport, _ = october_shortfalls
    data = copy.deepcopy(data)
    [line] = next(p for p in data["policies"] if p["id"] == sport)["definition"]["rule"]["lines"]
    line["numbers"] = {"min": {"value": line["numbers"]["target"]["value"], "level": "mandatory"}}
    rows = explain_unmet_requirements(data, evaluate(data), objectives(
        coverage=False, stalled={"coverage"}))
    targets = [row for row in rows if row["rule_id"] == sport]
    assert len(targets) == 7
    assert {(row["tier"], row["severity"], row["code"]) for row in targets} == {
        ("coverage", "error", "SEARCH_STOPPED_WITHOUT_IMPROVEMENT")}


def test_generated_diagnostic_includes_canonical_shortfall_and_visible_warning(h):
    person = h.seed["people"][0]
    typ = h.configure("assignment_types", {
        "name": "Synthetic single quota opportunity", "starts_on": "2020-01-01",
        "definition": {"requirements": [{"minimum": 1, "maximum": 1}]}})["record"]["id"]
    policy = h.policy({"kind": "block_quota", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
                       "metric": "duties", "comparison": "minimum", "amount": 2}, {"person_id": person})
    data = h.snapshot(h.shift(h.workspace(), typ=typ, people=[])["workspace"])
    data["people"] = {person: data["people"][person]}
    result = generate(data, 10, workers=1, deterministic=True, diagnostic_proposal=True)
    assert result["status"] == "candidate_with_gaps", result
    finding, = [f for f in finding_observations(result["validation"])
                if f["code"] == "QUOTA_BELOW_MINIMUM" and f["rule_id"] == policy["id"]]
    diagnostic, = [row for row in result["allocation_diagnostics"] if row["rule_id"] == policy["id"]]
    assert diagnostic["finding_code"] == finding["code"]
    assert (diagnostic["actual"], diagnostic["required"]) == (
        finding["detail"]["actual"], finding["detail"]["amount"]) == (1, 2)
    assert diagnostic["message"] in result["warnings"]
    assert diagnostic["proven"] is False


@pytest.mark.parametrize(('proven', 'status_text'), [(True, 'unavailable'), (False, 'search_ended_early')])
def test_uneven_supervision_diagnostic_is_honest_about_optimality(proven, status_text):
    from packages.contracts.schemas import SupervisionSpreadExplanation

    data = {'policies': []}
    validation = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'rule_id': '00000000-0000-0000-0000-000000000001',
        'shift_id': '00000000-0000-0000-0000-000000000002', 'severity': 'warning',
        'detail': {'actual': {
            '00000000-0000-0000-0000-000000000003': 2,
            '00000000-0000-0000-0000-000000000004': 0,
        }, 'reason': 'imbalance'},
    }]}
    [row] = explain_unmet_requirements(data, validation, [
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': proven},
    ])
    assert row['status'] == status_text and row['proven'] is proven
    assert ('unavailable' in row['message']) is proven
    assert 'proven optimal' not in row['message'].lower()
    assert row['blockers'] == []
    assert SupervisionSpreadExplanation.model_validate(row).proven is proven


@pytest.mark.parametrize(('objective_row', 'expected_reason', 'expected_phrase'), [
    ({'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
      'stopped_without_improvement': True, 'search_status': 'FEASIBLE'},
     'search_plateau', 'plateau'),
    ({'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
      'search_status': 'FEASIBLE', 'search': {'stop_reason': 'time_limit'}},
     'search_time_limit', 'time limit'),
    ({'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
      'search_status': 'FEASIBLE', 'search': {'stop_reason': 'operator_stop'}},
     'search_operator_stop', 'stopped'),
    ({'name': 'supervision_spread_tiebreak', 'proven_optimal': False},
     'search_ended_early', 'ended early'),
])
def test_uneven_supervision_diagnostic_distinguishes_early_stop_reasons(objective_row, expected_reason, expected_phrase):
    validation = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': '00000000-0000-0000-0000-000000000002', 'severity': 'warning',
        'detail': {'actual': {
            '00000000-0000-0000-0000-000000000003': 2,
            '00000000-0000-0000-0000-000000000004': 0,
        }},
    }]}
    [row] = explain_unmet_requirements({'policies': []}, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        objective_row,
    ])
    assert row['status'] == 'search_ended_early'
    assert row['proven'] is False
    assert row['reason_code'] == expected_reason
    assert expected_phrase in row['message'].lower()
    assert 'unavailable' not in row['message'].lower()
    assert 'proven optimal' not in row['message'].lower()


def test_uneven_supervision_diagnostic_marks_tiebreak_not_configured():
    validation = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': '00000000-0000-0000-0000-000000000002', 'severity': 'warning',
        'detail': {'actual': {
            '00000000-0000-0000-0000-000000000003': 2,
            '00000000-0000-0000-0000-000000000004': 0,
        }},
    }]}
    [row] = explain_unmet_requirements({'policies': []}, validation, [])
    assert row['status'] == 'not_configured'
    assert row['reason_code'] == 'tiebreak_not_configured'
    assert row['proven'] is False
    assert row['blockers'] == []


def test_uneven_supervision_diagnostic_keeps_only_pairing_blockers():
    shift = '00000000-0000-0000-0000-000000000010'
    sup_a = '00000000-0000-0000-0000-000000000011'
    sup_b = '00000000-0000-0000-0000-000000000012'
    validation = {'findings': [
        {'code': 'SUPERVISION_LEVEL', 'shift_id': shift, 'severity': 'warning',
         'detail': {'actual': {sup_a: 2, sup_b: 0}}},
        {'code': 'SUPERVISOR_CAPACITY', 'shift_id': shift, 'person_id': sup_a,
         'message': 'Supervisor capacity is full', 'detail': {}},
        {'code': 'SUPERVISOR_CAPACITY', 'shift_id': '00000000-0000-0000-0000-000000000099', 'person_id': sup_a,
         'message': 'Unrelated capacity finding', 'detail': {}},
    ]}
    [proven_row] = explain_unmet_requirements({'policies': []}, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ])
    assert proven_row['reason_code'] == 'capacity_limit'
    assert [blocker['message'] for blocker in proven_row['blockers']] == ['Supervisor capacity is full']

    # Unproven search must not blame transient validation findings as proven blockers.
    [unproven_row] = explain_unmet_requirements({'policies': []}, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': False, 'search_status': 'FEASIBLE'},
    ])
    assert unproven_row['status'] == 'search_ended_early'
    assert unproven_row['proven'] is False
    assert unproven_row['blockers'] == []


def test_uneven_supervision_diagnostic_distinguishes_structural_blockers_and_preserves_privacy():
    shift_id = '00000000-0000-0000-0000-000000000020'
    other_shift_id = '00000000-0000-0000-0000-000000000021'
    sup_a = '00000000-0000-0000-0000-000000000022'
    sup_b = '00000000-0000-0000-0000-000000000023'
    trn_1 = '00000000-0000-0000-0000-000000000024'
    trn_2 = '00000000-0000-0000-0000-000000000025'
    proven_tiers = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]

    # 1. Single-supervisor session
    [single] = explain_unmet_requirements({'policies': []}, {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
        'detail': {'actual': {sup_a: 2}, 'supervisors': 1, 'reason': 'unavoidable_gap'},
    }]}, proven_tiers)
    assert single['session_mode'] == 'single_supervisor'
    assert single['reason_code'] == 'single_supervisor_session'
    assert 'only one supervisor' in single['message'].lower()

    # 2. Multi-supervisor session with partial overlap + approved leave (private reason must never leak)
    data = {
        'policies': [],
        'shifts': [{
            'id': shift_id,
            'start': '2026-10-04T08:00:00+02:00',
            'end': '2026-10-04T12:00:00+02:00',
            'type_snapshot': {'name': 'Synthetic Morning Clinic', 'definition': {'supervision': {'require_pairing': True}}},
            'participants': [
                {'person_id': sup_a, 'participation': 'supervisor',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
                {'person_id': sup_b, 'participation': 'supervisor',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T10:00:00+02:00'},
                {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a,
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
                {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a,
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
            ],
        }],
        'availability': [{
            'person_id': sup_b, 'kind': 'unavailable', 'status': 'approved',
            'start': '2026-10-04T10:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
            'reason': 'PRIVATE MEDICAL DETAIL', 'note': 'PRIVATE NOTE',
        }],
    }
    before = copy.deepcopy(data)
    [unavail] = explain_unmet_requirements(data, {'findings': []}, proven_tiers)
    assert data == before  # Diagnostics never mutate caller snapshots.
    assert unavail['finding_code'] == 'UNEVEN_SUPERVISION_PAIRING'
    assert unavail['session_mode'] == 'multi_supervisor'
    assert unavail['reason_code'] == 'unavailability'
    assert unavail['assignment_type_name'] == 'Synthetic Morning Clinic'
    assert {'PARTIAL_SUPERVISOR_OVERLAP', 'UNAVAILABLE'} <= {b['code'] for b in unavail['blockers']}
    assert 'PRIVATE MEDICAL DETAIL' not in str(unavail) and 'PRIVATE NOTE' not in str(unavail)

    # 3. Calendar-week finding spanning one single-supervisor and one multi-supervisor session
    weekly_data = {
        'policies': [],
        'shifts': [
            {'id': shift_id, 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
             'participants': [
                 {'person_id': sup_a, 'participation': 'supervisor'},
                 {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a},
             ]},
            {'id': other_shift_id, 'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
             'participants': [
                 {'person_id': sup_a, 'participation': 'supervisor'},
                 {'person_id': sup_b, 'participation': 'supervisor'},
                 {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a},
             ]},
        ],
    }
    [weekly] = explain_unmet_requirements(weekly_data, {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00',
        'detail': {'within': 'calendar_week', 'actual': {sup_a: 2, sup_b: 0},
                   'affected_shift_ids': [shift_id, other_shift_id]},
    }]}, proven_tiers)
    assert weekly['scope'] == 'calendar_week'
    assert weekly['session_mode'] == 'mixed'
    assert weekly['reason_code'] == 'single_supervisor_session'
    assert any(b['code'] == 'SINGLE_SUPERVISOR_SESSION' for b in weekly['blockers'])

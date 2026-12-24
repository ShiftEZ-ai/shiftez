"""Synthetic October shortfalls retain canonical detail and honest search status."""
import copy

import pytest

from packages.domain.solver_diagnostics import explain_supervision_spread, explain_unmet_requirements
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
    objectives = [{'name': 'supervision_spread_tiebreak', 'proven_optimal': proven}]
    # explain_unmet_requirements stays 100% unchanged and never mixes supervision-spread rows.
    assert explain_unmet_requirements(data, validation, objectives) == []
    [row], omitted = explain_supervision_spread(data, validation, objectives)
    assert omitted == 0
    assert row['status'] == status_text and row['proven'] is proven
    assert ('unavailable' in row['message']) is proven
    assert 'proven optimal' not in row['message'].lower()
    assert row['blockers'] == []
    assert SupervisionSpreadExplanation.model_validate(row).proven is proven


@pytest.mark.parametrize('objective_row', [
    {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
     'stopped_without_improvement': True, 'search_status': 'FEASIBLE'},
    {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
     'search_status': 'FEASIBLE', 'search': {'stop_reason': 'time_limit'}},
    {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
     'search_status': 'FEASIBLE', 'search': {'stop_reason': 'operator_stop'}},
    {'name': 'supervision_spread_tiebreak', 'proven_optimal': False},
])
def test_uneven_supervision_diagnostic_reports_search_ended_early_for_any_incomplete_stop(objective_row):
    validation = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': '00000000-0000-0000-0000-000000000002', 'severity': 'warning',
        'detail': {'actual': {
            '00000000-0000-0000-0000-000000000003': 2,
            '00000000-0000-0000-0000-000000000004': 0,
        }},
    }]}
    [row], omitted = explain_supervision_spread({'policies': []}, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        objective_row,
    ])
    assert omitted == 0
    assert row['status'] == 'search_ended_early'
    assert row['proven'] is False
    assert row['reason_code'] == 'search_ended_early'
    assert 'ended early' in row['message'].lower()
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
    [row], omitted = explain_supervision_spread({'policies': []}, validation, [])
    assert omitted == 0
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
    [proven_row], _ = explain_supervision_spread({'policies': []}, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ])
    assert proven_row['reason_code'] == 'capacity_limit'
    assert [blocker['message'] for blocker in proven_row['blockers']] == ['Supervisor capacity is full']

    # Unproven search must not blame transient validation findings as proven blockers.
    [unproven_row], _ = explain_supervision_spread({'policies': []}, validation, [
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
    [single], _ = explain_supervision_spread({'policies': []}, {'findings': [{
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
    [unavail], _ = explain_supervision_spread(data, {'findings': []}, proven_tiers)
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
    [weekly], _ = explain_supervision_spread(weekly_data, {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-11T00:00:00+02:00',
        'detail': {'within': 'calendar_week', 'actual': {sup_a: 2, sup_b: 0},
                   'affected_shift_ids': [shift_id, other_shift_id]},
    }]}, proven_tiers)
    assert weekly['scope'] == 'calendar_week'
    assert weekly['session_mode'] == 'mixed'
    assert weekly['reason_code'] == 'single_supervisor_session'
    assert any(b['code'] == 'SINGLE_SUPERVISOR_SESSION' for b in weekly['blockers'])


def test_uneven_supervision_diagnostic_never_leaks_private_notes_from_leave_or_finding_detail(h):
    import json
    from packages.contracts.schemas import SupervisionSpreadExplanation

    shift_id = '00000000-0000-0000-0000-000000000030'
    sup_a = '00000000-0000-0000-0000-000000000031'
    sup_b = '00000000-0000-0000-0000-000000000032'
    sup_c = '00000000-0000-0000-0000-000000000035'
    trn_1 = '00000000-0000-0000-0000-000000000033'
    trn_2 = '00000000-0000-0000-0000-000000000034'
    secret_leave = 'CONFIDENTIAL_ONCOLOGY_APPOINTMENT_42'
    secret_detail = 'CONFIDENTIAL_DETAIL_NOTE_99'
    secret_msg = 'CONFIDENTIAL_FINDING_MESSAGE_77'

    # Distinct leave & rotation dates (2026-10-01..2026-10-09 and 2026-10-02..2026-10-08) must NEVER appear.
    data = {
        'organisation': {'timezone': 'UTC'},
        'policies': [],
        'shifts': [{
            'id': shift_id,
            'start': '2026-10-04T08:00:00+02:00',
            'end': '2026-10-04T12:00:00+02:00',
            'participants': [
                {'person_id': sup_a, 'participation': 'supervisor',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
                {'person_id': sup_b, 'participation': 'supervisor',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T10:00:00+02:00'},
                {'person_id': sup_c, 'participation': 'supervisor',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
                {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a,
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
                {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a,
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'},
            ],
        }],
        'availability': [{
            'person_id': sup_b, 'kind': 'unavailable', 'status': 'approved',
            'start': '2026-10-01T00:00:00+02:00', 'end': '2026-10-09T23:59:00+02:00',
            'reason': secret_leave, 'note': secret_leave, 'notes': secret_leave,
            'comment': secret_leave, 'description': secret_leave,
        }],
        'rotations': [{
            'person_id': sup_c, 'kind': 'external_rotation', 'blocks_duties': True,
            'starts_on': '2026-10-02', 'ends_on': '2026-10-08',
            'note': secret_leave,
        }],
    }
    validation = {'findings': [
        {
            'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
            'detail': {
                'actual': {sup_a: 2, sup_b: 0, sup_c: 0},
                'note': secret_detail, 'notes': secret_detail,
                'leave': {'note': secret_detail, 'reason': secret_detail},
                'reason': secret_detail,  # non-allowlisted free-text reason must be dropped
                'comment': secret_detail, 'description': secret_detail,
            },
        },
        {
            'code': 'UNAVAILABLE', 'shift_id': shift_id, 'person_id': sup_b,
            'message': secret_msg, 'detail': {'note': secret_detail},
        },
        {
            'code': 'EXTERNAL_ROTATION', 'shift_id': shift_id, 'person_id': sup_c,
            'message': 'Away on external rotation 2026-10-02 to 2026-10-08',
        },
    ]}
    [row], _ = explain_supervision_spread(data, validation, [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ])
    validated = SupervisionSpreadExplanation.model_validate(row)
    dumped = validated.model_dump(mode='json')
    serialized = json.dumps(dumped)
    for forbidden in (
        secret_leave, secret_detail, secret_msg,
        '"leave"', 'approved', 'external_rotation', 'EXTERNAL_ROTATION',
        '2026-10-01', '2026-10-09', '2026-10-02', '2026-10-08',
        'starts_on', 'ends_on', 'starts_at', 'ends_at', 'partial',
    ):
        assert forbidden not in serialized, f'unexpected {forbidden!r} in {serialized}'
        assert forbidden not in json.dumps(row), f'unexpected {forbidden!r} in raw row'
    unavail_blockers = [b for b in validated.blockers if b.code == 'UNAVAILABLE']
    assert {b.person_id for b in unavail_blockers} == {sup_b, sup_c}
    for b in unavail_blockers:
        assert b.category == 'unavailable'
        assert b.message == 'Unavailable during this session'
        assert not hasattr(b, 'leave')


def test_uneven_supervision_diagnostic_never_mutates_caller_snapshot_or_nested_caches(h):
    from packages.contracts.schemas import PolicyDefinition

    trainee, sup_a, sup_b = h.seed['people']
    trn_cat = h.seed['trainee_category']
    other_cat = '00000000-0000-0000-0000-000000000041'
    typ = h.configure('assignment_types', {
        'name': 'Synthetic immutability clinic', 'starts_on': '2020-01-01',
        'definition': {
            'supervision': {
                'trainee_category_ids': [trn_cat],
                'capability_id': h.seed['supervisor_capability'],
                'trainees_per_supervisor': 4,
                'require_pairing': True,
            },
        },
    })['record']
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': trn_cat, 'starts_on': '2020-01-01',
    })
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    w = h.shift(h.workspace(), typ=typ['id'], start=start, end=end, people=[
        {'person_id': sup_a, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': sup_b, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': sup_a},
    ])['workspace']
    data = h.snapshot(w)
    shift = data['shifts'][0]
    # Add a second synthetic trainee paired to sup_a so the session is uneven (2 vs 0),
    # plus BOTH allowed_ranks and capacity supervision_limit policies to exercise all cache paths.
    trn_2 = '00000000-0000-0000-0000-000000000042'
    data['people'][trn_2] = {**data['people'][trainee], 'id': trn_2, 'display_name': 'Trainee Two'}
    for idx, row in enumerate(r for r in list(data['memberships']) if r['person_id'] == trainee):
        data['memberships'].append({**row, 'id': f'00000000-0000-0000-0000-00000000043{idx}', 'person_id': trn_2})
    for idx, row in enumerate(r for r in list(data['eligibilities']) if r['person_id'] == trainee):
        data['eligibilities'].append({**row, 'id': f'00000000-0000-0000-0000-00000000045{idx}', 'person_id': trn_2})
    shift['participants'].append({
        'id': '00000000-0000-0000-0000-000000000044', 'person_id': trn_2,
        'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': sup_a,
    })
    data['categories'][other_cat] = {**data['categories'][trn_cat], 'id': other_cat, 'name': 'Other rank'}
    for idx, rule in enumerate((
        {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_cat]},
        {'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [trn_cat], 'maximum': 0},
    )):
        defn = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {'person_id': sup_b}, 'rule': rule})
        data['policies'].append({
            'id': f'00000000-0000-0000-0000-00000000005{idx}', 'name': f'Sup limit {idx}', 'revision': 1,
            'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': defn.model_dump(mode='json'),
        })
    # Pre-populate caller-owned nested cache dicts just like cp_sat/evaluate snapshots carry.
    for cache_key in ('_categories_cache', '_policy_applies_cache', '_scope_interval_cache',
                      '_scope_matches_cache', '_person_dates_cache', '_line_index_cache'):
        data[cache_key] = {}

    validation = evaluate(data)
    objectives_in = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]
    before_data = copy.deepcopy(data)
    before_validation = copy.deepcopy(validation)
    before_objectives = copy.deepcopy(objectives_in)

    spread, omitted = explain_supervision_spread(data, validation, objectives_in)
    assert omitted == 0
    assert len(spread) == 1
    codes = {b['code'] for b in spread[0]['blockers']}
    assert {'SUPERVISION_RANK_LIMIT', 'SUPERVISOR_SCOPED_CAPACITY_LIMIT'} <= codes
    # Strict deep immutability: neither data, nor any caller-owned nested cache dict, nor validation/objectives changed.
    assert data == before_data
    assert validation == before_validation
    assert objectives_in == before_objectives


def test_explain_supervision_spread_handles_nameless_policy_without_keyerror():
    shift_id = '00000000-0000-0000-0000-000000000060'
    sup_a = '00000000-0000-0000-0000-000000000061'
    sup_b = '00000000-0000-0000-0000-000000000062'
    rule_id = '00000000-0000-0000-0000-000000000063'
    data = {'policies': [{'id': rule_id, 'definition': {'rule': {'kind': 'spread_evenly'}}}]}
    validation = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'rule_id': rule_id, 'shift_id': shift_id, 'severity': 'warning',
        'detail': {'actual': {sup_a: 3, sup_b: 0}},
    }]}
    [row], omitted = explain_supervision_spread(data, validation, [
        {'name': 'weighted', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ])
    assert omitted == 0
    assert row['status'] == 'unavailable' and row['proven'] is True


def test_explain_supervision_spread_caps_800_sessions_and_over_100_blockers():
    import json
    from packages.contracts.schemas import (
        JobResult, MAX_SUPERVISION_SPREAD_BLOCKERS, MAX_SUPERVISION_SPREAD_EXPLANATIONS,
    )

    sup_a = '00000000-0000-0000-0000-000000000071'
    sup_b = '00000000-0000-0000-0000-000000000072'
    proven_tiers = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]

    # 1. 800 uneven sessions -> sorted most-uneven-first, truncated to MAX_SUPERVISION_SPREAD_EXPLANATIONS,
    #    omitted == 750, validates cleanly against JobResult, bounded JSON payload.
    findings = []
    for i in range(800):
        sid = f'00000000-0000-0000-0001-{i:012d}'
        gap_load = 2 + (i % 9)  # spreads from 2 up to 10
        findings.append({
            'code': 'SUPERVISION_LEVEL', 'shift_id': sid, 'severity': 'warning',
            'start': f'2026-10-04T08:{i % 60:02d}:00+02:00',
            'detail': {'actual': {sup_a: gap_load, sup_b: 0}},
        })
    rows, omitted = explain_supervision_spread({'policies': []}, {'findings': findings}, proven_tiers)
    assert len(rows) == MAX_SUPERVISION_SPREAD_EXPLANATIONS
    assert omitted == 800 - MAX_SUPERVISION_SPREAD_EXPLANATIONS
    gaps = [max(r['actual'].values()) - min(r['actual'].values()) for r in rows]
    assert gaps == sorted(gaps, reverse=True)
    assert gaps[0] == 10
    job_result = JobResult.model_validate({
        'status': 'candidate_feasible',
        'supervision_spread_explanations': rows,
        'supervision_spread_explanations_omitted': omitted,
        'supervision_spread_explanations_unavailable': False,
    })
    assert len(job_result.supervision_spread_explanations) == MAX_SUPERVISION_SPREAD_EXPLANATIONS
    assert job_result.supervision_spread_explanations_omitted == 800 - MAX_SUPERVISION_SPREAD_EXPLANATIONS
    assert len(json.dumps(job_result.model_dump(mode='json'))) < 100_000

    # 2. >100 blockers (150 distinct fixed trainees) -> truncated to MAX_SUPERVISION_SPREAD_BLOCKERS (100)
    #    and validates cleanly against JobResult.
    big_shift_id = '00000000-0000-0000-0002-000000000001'
    participants = [
        {'person_id': sup_a, 'participation': 'supervisor'},
        {'person_id': sup_b, 'participation': 'supervisor'},
        *[
            {'person_id': f'00000000-0000-0000-0003-{i:012d}', 'participation': 'trainee',
             'supervisor_person_id': sup_a, 'fixed': True}
            for i in range(150)
        ],
    ]
    data_150 = {
        'policies': [],
        'shifts': [{
            'id': big_shift_id,
            'start': '2026-10-04T08:00:00+02:00',
            'end': '2026-10-04T12:00:00+02:00',
            'participants': participants,
        }],
    }
    [row_150], omitted_150 = explain_supervision_spread(data_150, {'findings': []}, proven_tiers)
    assert omitted_150 == 0
    assert len(row_150['blockers']) == MAX_SUPERVISION_SPREAD_BLOCKERS
    assert row_150['reason_code'] == 'fixed_or_locked'
    validated_150 = JobResult.model_validate({
        'status': 'candidate_feasible',
        'supervision_spread_explanations': [row_150],
    })
    assert len(validated_150.supervision_spread_explanations[0].blockers) == MAX_SUPERVISION_SPREAD_BLOCKERS


def test_every_supervision_spread_reason_code_true_and_nearly_true_contrast(h):
    """Sharp positive + nearly-true contrast tests for EVERY SupervisionSpreadExplanation.reason_code."""
    from packages.contracts.schemas import PolicyDefinition

    shift_id = '00000000-0000-0000-0010-000000000001'
    sup_a = '00000000-0000-0000-0010-000000000002'
    sup_b = '00000000-0000-0000-0010-000000000003'
    trn_1 = '00000000-0000-0000-0010-000000000004'
    trn_2 = '00000000-0000-0000-0010-000000000005'
    start, end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    proven = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]
    uneven_finding = {
        'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
        'detail': {'actual': {sup_a: 2, sup_b: 0}},
    }

    # 1. single_supervisor_session: TRUE (1 on duty) vs NEARLY TRUE (2 on duty, only 1 eligible -> eligibility_mismatch)
    one_on_duty_data = {
        'policies': [],
        'shifts': [{'id': shift_id, 'start': start, 'end': end, 'participants': [
            {'person_id': sup_a, 'participation': 'supervisor'},
            {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a},
            {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a},
        ]}],
    }
    one_eligible_val = {'findings': [{
        'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': 'warning',
        'detail': {'actual': {sup_a: 2}, 'supervisors': 1, 'reason': 'unavoidable_gap'},
    }]}
    [r_single], _ = explain_supervision_spread(one_on_duty_data, one_eligible_val, proven)
    assert r_single['reason_code'] == 'single_supervisor_session'
    assert r_single['session_mode'] == 'single_supervisor'
    assert 'only one supervisor' in r_single['message'].lower()

    two_on_duty_one_eligible_data = {
        'policies': [],
        'shifts': [{'id': shift_id, 'start': start, 'end': end, 'participants': [
            {'person_id': sup_a, 'participation': 'supervisor'},
            {'person_id': sup_b, 'participation': 'supervisor'},
            {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a},
            {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a},
        ]}],
    }
    [r_two_on_duty], _ = explain_supervision_spread(two_on_duty_one_eligible_data, one_eligible_val, proven)
    assert r_two_on_duty['reason_code'] == 'eligibility_mismatch'
    assert r_two_on_duty['reason_code'] != 'single_supervisor_session'
    assert r_two_on_duty['session_mode'] == 'multi_supervisor'
    assert '2 supervisors are on duty' in r_two_on_duty['message'].lower()
    assert 'only 1 is eligible' in r_two_on_duty['message'].lower()
    assert 'only one supervisor is on duty' not in r_two_on_duty['message'].lower()
    assert not any(b['code'] == 'SINGLE_SUPERVISOR_SESSION' for b in r_two_on_duty['blockers'])

    # 2 & 3. eligibility_mismatch vs capacity_limit (positive + nearly-true contrasts using full policy context)
    trainee, s_a, s_b = h.seed['people']
    trn_cat = h.seed['trainee_category']
    other_cat = '00000000-0000-0000-0010-000000000099'
    typ = h.configure('assignment_types', {
        'name': 'Synthetic contrast clinic', 'starts_on': '2020-01-01',
        'definition': {'supervision': {
            'trainee_category_ids': [trn_cat],
            'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 4, 'require_pairing': True,
        }},
    })['record']
    h.command('coordinator', 'membership.create', {
        'person_id': trainee, 'category_id': trn_cat, 'starts_on': '2020-01-01',
    })
    w = h.shift(h.workspace(), typ=typ['id'], start=start, end=end, people=[
        {'person_id': s_a, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': s_b, 'start': start, 'end': end, 'participation': 'supervisor'},
        {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': s_a},
    ])['workspace']
    base_ctx = h.snapshot(w)
    t2 = '00000000-0000-0000-0010-000000000088'
    base_ctx['people'][t2] = {**base_ctx['people'][trainee], 'id': t2, 'display_name': 'Contrast Trainee 2'}
    for idx, row in enumerate(r for r in list(base_ctx['memberships']) if r['person_id'] == trainee):
        base_ctx['memberships'].append({**row, 'id': f'00000000-0000-0000-0011-{idx:012d}', 'person_id': t2})
    base_ctx['shifts'][0]['participants'].append({
        'id': '00000000-0000-0000-0012-000000000001', 'person_id': t2,
        'start': start, 'end': end, 'participation': 'trainee', 'supervisor_person_id': s_a,
    })
    base_ctx['categories'][other_cat] = {**base_ctx['categories'][trn_cat], 'id': other_cat, 'name': 'Other Rank'}

    # eligibility_mismatch TRUE (ineligible with spare capacity):
    elig_data = copy.deepcopy(base_ctx)
    elig_defn = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'person_id': s_b},
        'rule': {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [other_cat]},
    })
    elig_data['policies'].append({
        'id': '00000000-0000-0000-0013-000000000001', 'name': 'Ineligible rank', 'revision': 1,
        'department_id': elig_data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': elig_defn.model_dump(mode='json'),
    })
    [r_elig], _ = explain_supervision_spread(elig_data, {'findings': []}, proven)
    assert r_elig['reason_code'] == 'eligibility_mismatch'
    assert r_elig['reason_code'] != 'capacity_limit'

    # capacity_limit TRUE (eligible rank, at capacity cap 0) vs eligibility_mismatch FALSE:
    cap_data = copy.deepcopy(base_ctx)
    cap_defn = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'person_id': s_b},
        'rule': {'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [trn_cat], 'maximum': 0},
    })
    cap_data['policies'].append({
        'id': '00000000-0000-0000-0013-000000000002', 'name': 'Cap zero', 'revision': 1,
        'department_id': cap_data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': cap_defn.model_dump(mode='json'),
    })
    [r_cap], _ = explain_supervision_spread(cap_data, {'findings': []}, proven)
    assert r_cap['reason_code'] == 'capacity_limit'
    assert r_cap['reason_code'] != 'eligibility_mismatch'

    # capacity_limit NEARLY TRUE (under capacity cap 2 -> NOT capacity_limit):
    under_cap_data = copy.deepcopy(base_ctx)
    under_cap_defn = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'person_id': s_b},
        'rule': {'kind': 'supervision_limit', 'mode': 'capacity', 'trainee_category_ids': [trn_cat], 'maximum': 2},
    })
    under_cap_data['policies'].append({
        'id': '00000000-0000-0000-0013-000000000003', 'name': 'Cap two', 'revision': 1,
        'department_id': under_cap_data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None, 'definition': under_cap_defn.model_dump(mode='json'),
    })
    [r_under_cap], _ = explain_supervision_spread(under_cap_data, {'findings': []}, proven)
    assert r_under_cap['reason_code'] != 'capacity_limit'
    assert r_under_cap['reason_code'] == 'higher_priority_constraints'

    # 4. fixed_or_locked: TRUE (locked session / fixed trainee) vs NEARLY TRUE (unlocked, non-fixed)
    locked_data = {
        'policies': [],
        'shifts': [{'id': shift_id, 'start': start, 'end': end, 'locked': True, 'participants': [
            {'person_id': sup_a, 'participation': 'supervisor'},
            {'person_id': sup_b, 'participation': 'supervisor'},
            {'person_id': trn_1, 'participation': 'trainee', 'supervisor_person_id': sup_a},
            {'person_id': trn_2, 'participation': 'trainee', 'supervisor_person_id': sup_a},
        ]}],
    }
    [r_locked], _ = explain_supervision_spread(locked_data, {'findings': []}, proven)
    assert r_locked['reason_code'] == 'fixed_or_locked'

    unlocked_data = copy.deepcopy(locked_data)
    unlocked_data['shifts'][0]['locked'] = False
    [r_unlocked], _ = explain_supervision_spread(unlocked_data, {'findings': []}, proven)
    assert r_unlocked['reason_code'] != 'fixed_or_locked'
    assert r_unlocked['reason_code'] == 'higher_priority_constraints'

    # 5. unavailability: TRUE (approved overlapping leave) vs NEARLY TRUE (pending/non-overlapping -> NOT unavailability)
    unavail_data = {
        **copy.deepcopy(unlocked_data),
        'availability': [{
            'person_id': sup_b, 'kind': 'unavailable', 'status': 'approved',
            'start': start, 'end': end,
        }],
    }
    [r_unavail], _ = explain_supervision_spread(unavail_data, {'findings': []}, proven)
    assert r_unavail['reason_code'] == 'unavailability'

    pending_avail_data = {
        **copy.deepcopy(unlocked_data),
        'availability': [{
            'person_id': sup_b, 'kind': 'unavailable', 'status': 'pending',
            'start': start, 'end': end,
        }],
    }
    [r_avail], _ = explain_supervision_spread(pending_avail_data, {'findings': []}, proven)
    assert r_avail['reason_code'] != 'unavailability'
    assert r_avail['reason_code'] == 'higher_priority_constraints'

    # 6. higher_priority_constraints: TRUE (proven, no structural blocker) vs NEARLY TRUE (tiebreak disabled -> tiebreak_not_configured)
    [r_higher], _ = explain_supervision_spread({'policies': []}, {'findings': [uneven_finding]}, proven)
    assert r_higher['reason_code'] == 'higher_priority_constraints'
    [r_not_higher], _ = explain_supervision_spread(
        {'policies': [], 'generation_options': {'supervision_spread_tiebreak': False}},
        {'findings': [uneven_finding]},
        [{'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'}],
    )
    assert r_not_higher['reason_code'] != 'higher_priority_constraints'
    assert r_not_higher['reason_code'] == 'tiebreak_not_configured'

    # 7. search_ended_early: TRUE (any incomplete tier) vs NEARLY TRUE (proven optimal -> higher_priority_constraints)
    for incomplete_tier in (
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
         'stopped_without_improvement': True, 'search_status': 'FEASIBLE',
         'search': {'stop_reason': 'operator_stop'}},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
         'stopped_without_improvement': True, 'search_status': 'FEASIBLE',
         'search': {'stop_reason': 'plateau'}},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': False,
         'search_status': 'FEASIBLE', 'search': {'stop_reason': 'time_limit'}},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': False},
    ):
        [r_early], _ = explain_supervision_spread({'policies': []}, {'findings': [uneven_finding]}, [
            {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
            incomplete_tier,
        ])
        assert r_early['reason_code'] == 'search_ended_early'
    assert r_higher['reason_code'] != 'search_ended_early'

    # 8. tiebreak_not_configured: TRUE (supervision_spread_tiebreak=False) vs NEARLY TRUE (supervision_spread_tiebreak=True)
    [r_tb_off], _ = explain_supervision_spread(
        {'policies': [], 'generation_options': {'supervision_spread_tiebreak': False}},
        {'findings': [uneven_finding]},
        [{'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'}],
    )
    assert r_tb_off['reason_code'] == 'tiebreak_not_configured'
    [r_tb_on], _ = explain_supervision_spread(
        {'policies': [], 'generation_options': {'supervision_spread_tiebreak': True}},
        {'findings': [uneven_finding]},
        proven,
    )
    assert r_tb_on['reason_code'] != 'tiebreak_not_configured'

    # Verify the contrast suite covered EVERY reason_code in the canonical schema Literal.
    from typing import get_args
    from packages.contracts.schemas import SupervisionSpreadExplanation
    schema_codes = set(get_args(SupervisionSpreadExplanation.model_fields['reason_code'].annotation))
    tested_codes = {
        r_single['reason_code'], r_elig['reason_code'], r_cap['reason_code'],
        r_locked['reason_code'], r_unavail['reason_code'], r_higher['reason_code'],
        r_early['reason_code'], r_tb_off['reason_code'],
    }
    assert tested_codes == schema_codes


def test_explain_supervision_spread_respects_local_deadline_and_counts_omitted(monkeypatch):
    import packages.domain.solver_diagnostics as solver_diagnostics

    sup_a = '00000000-0000-0000-0020-000000000001'
    sup_b = '00000000-0000-0000-0020-000000000002'
    proven = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]
    findings = [
        {
            'code': 'SUPERVISION_LEVEL',
            'shift_id': f'00000000-0000-0000-0021-{i:012d}',
            'severity': 'warning',
            'detail': {'actual': {sup_a: 2 + i, sup_b: 0}},
        }
        for i in range(10)
    ]
    # Monotonic clock: 100.0 at start (deadline=101.5), then 100.2, 100.7, 101.2 (3 sessions processed),
    # then 101.6 (expired before 4th session -> stop gracefully, omit remaining 7).
    ticks = iter([100.0, 100.2, 100.7, 101.2, 101.6, 102.0])
    monkeypatch.setattr(solver_diagnostics.time, 'monotonic', lambda: next(ticks))

    rows, omitted = explain_supervision_spread({'policies': []}, {'findings': findings}, proven, deadline_seconds=1.5)
    assert len(rows) == 3
    assert omitted == 7
    # Kept the 3 most-uneven sessions (gaps 11, 10, 9).
    assert [max(r['actual'].values()) - min(r['actual'].values()) for r in rows] == [11, 10, 9]


def test_explain_supervision_spread_enforces_every_schema_bound_and_job_result_resilient_read():
    from packages.contracts.schemas import (
        JobResult,
        MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS,
        MAX_SUPERVISION_SPREAD_BLOCKERS,
        MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH,
        MAX_SUPERVISION_SPREAD_NAME_LENGTH,
        MAX_SUPERVISION_SPREAD_PEOPLE,
    )

    shift_id = '00000000-0000-0000-0030-000000000001'
    proven = [
        {'name': 'coverage', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
        {'name': 'supervision_spread_tiebreak', 'proven_optimal': True, 'search_status': 'OPTIMAL'},
    ]
    actual_150 = {f'00000000-0000-0000-0031-{i:012d}': (150 - i) for i in range(150)}
    expected_150 = {f'00000000-0000-0000-0032-{i:012d}': (i % 5) for i in range(150)}
    affected_250 = [f'00000000-0000-0000-0033-{i:012d}' for i in range(250)]
    top_sup = '00000000-0000-0000-0031-000000000000'
    long_name = 'Clinic ' + ('X' * 350)
    long_severity = 'warning-' + ('Y' * 300)
    long_msg = 'Capacity full: ' + ('Z' * 900)

    data = {
        'policies': [],
        'shifts': [{
            'id': shift_id,
            'start': '2026-10-04T08:00:00+02:00',
            'end': '2026-10-04T12:00:00+02:00',
            'type_snapshot': {'name': long_name, 'definition': {}},
            'participants': [
                {'person_id': top_sup, 'participation': 'supervisor'},
                *[
                    {'person_id': f'00000000-0000-0000-0034-{i:012d}', 'participation': 'trainee',
                     'supervisor_person_id': top_sup, 'fixed': True}
                    for i in range(120)
                ],
            ],
        }],
    }
    validation = {'findings': [
        {
            'code': 'SUPERVISION_LEVEL', 'shift_id': shift_id, 'severity': long_severity,
            'detail': {
                'within': 'session',
                'actual': actual_150,
                'expected': expected_150,
                'affected_shift_ids': affected_250,
            },
        },
        {
            'code': 'SUPERVISOR_CAPACITY', 'shift_id': shift_id, 'person_id': top_sup,
            'message': long_msg,
        },
    ]}
    [row], omitted = explain_supervision_spread(data, validation, proven)
    assert omitted == 0
    assert len(row['assignment_type_name']) <= MAX_SUPERVISION_SPREAD_NAME_LENGTH
    assert len(row['severity']) <= MAX_SUPERVISION_SPREAD_NAME_LENGTH
    assert len(row['message']) <= MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH
    assert len(row['actual']) == MAX_SUPERVISION_SPREAD_PEOPLE
    assert len(row['detail']['actual']) == MAX_SUPERVISION_SPREAD_PEOPLE
    assert len(row['detail']['expected']) == MAX_SUPERVISION_SPREAD_PEOPLE
    assert len(row['detail']['affected_shift_ids']) == MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS
    assert len(row['blockers']) == MAX_SUPERVISION_SPREAD_BLOCKERS
    assert all(len(b['code']) <= MAX_SUPERVISION_SPREAD_NAME_LENGTH for b in row['blockers'])
    assert all(len(b['message']) <= MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH for b in row['blockers'])
    # Deterministic highest-load truncation preserved the top 100 supervisors (loads 150 down to 51)
    # while maximum/minimum reflect the true full distribution (150 and 1).
    assert row['actual'][top_sup] == 150
    assert min(row['actual'].values()) == 51
    assert row['maximum'] == 150 and row['minimum'] == 1

    # Validates cleanly against JobResult.
    valid_res = JobResult.model_validate({
        'status': 'candidate_feasible',
        'supervision_spread_explanations': [row],
    })
    assert len(valid_res.supervision_spread_explanations) == 1


def test_job_result_summary_allowlists_supervision_spread_explanations_and_drops_malformed():
    """apps/api/serialization.py is the single API boundary for stored job results:
    unknown extra fields must be stripped and malformed stored items dropped into omitted."""
    import json
    from apps.api.serialization import job_result_summary
    from packages.contracts.schemas import MAX_SUPERVISION_SPREAD_EXPLANATIONS

    sup_a = '00000000-0000-0000-0040-000000000001'
    sup_b = '00000000-0000-0000-0040-000000000002'
    shift_id = '00000000-0000-0000-0040-000000000003'
    valid_with_extras = {
        'shift_id': shift_id,
        'status': 'unavailable',
        'reason_code': 'unavailability',
        'proven': True,
        'actual': {sup_a: 2, sup_b: 0},
        'message': 'A more even supervision pairing was unavailable.',
        'unknown_top_level': 'SECRET_TOP_LEAK',
        'detail': {
            'within': 'session',
            'actual': {sup_a: 2, sup_b: 0},
            'note': 'SECRET_DETAIL_NOTE',
            'private_reason': 'SECRET_DETAIL_REASON',
        },
        'blockers': [{
            'code': 'UNAVAILABLE',
            'category': 'unavailable',
            'message': 'Unavailable during this session',
            'person_id': sup_b,
            'leave': {'kind': 'approved', 'note': 'SECRET_LEAVE_LEAK'},
            'extra_blocker_field': 'SECRET_BLOCKER_LEAK',
        }],
    }
    malformed_items = [
        'not-a-dict',
        42,
        None,
        {'status': 'unavailable'},  # missing required proven/actual/message
        {**valid_with_extras, 'reason_code': 'removed_legacy_code'},
        {**valid_with_extras, 'blockers': ['not-a-blocker-dict']},
    ]
    stored = {
        'status': 'candidate_feasible',
        'supervision_spread_explanations': [valid_with_extras, *malformed_items],
        'supervision_spread_explanations_omitted': 3,
        'supervision_spread_explanations_unavailable': False,
    }
    projected = job_result_summary(stored)
    assert projected is not None
    assert len(projected['supervision_spread_explanations']) == 1
    assert projected['supervision_spread_explanations_omitted'] == 3 + len(malformed_items)
    assert projected['supervision_spread_explanations_unavailable'] is False

    # Zero unknown/extra fields leaked at top-level, detail, or blocker level.
    dumped = json.dumps(projected)
    for forbidden in (
        'unknown_top_level', 'SECRET_TOP_LEAK',
        'SECRET_DETAIL_NOTE', 'private_reason', 'SECRET_DETAIL_REASON',
        '"leave"', 'SECRET_LEAVE_LEAK', 'extra_blocker_field', 'SECRET_BLOCKER_LEAK',
    ):
        assert forbidden not in dumped
    [kept] = projected['supervision_spread_explanations']
    assert kept['shift_id'] == shift_id
    assert kept['blockers'][0]['code'] == 'UNAVAILABLE'
    assert 'leave' not in kept['blockers'][0]
    assert 'note' not in kept['detail']

    # Idempotent across repeated serialization passes (job_detail_result -> job_record).
    assert job_result_summary(projected) == projected

    # Non-list stored field resets to [] and marks unavailable=True without raising.
    for bad_payload in ('corrupt', {'not': 'a-list'}, 42, None):
        recovered = job_result_summary({
            'status': 'candidate_feasible',
            'supervision_spread_explanations': bad_payload,
            'supervision_spread_explanations_omitted': 2,
        })
        assert recovered['supervision_spread_explanations'] == []
        assert recovered['supervision_spread_explanations_omitted'] == 2
        assert recovered['supervision_spread_explanations_unavailable'] is True

    # Over-cap valid list truncates to MAX_SUPERVISION_SPREAD_EXPLANATIONS and counts overflow in omitted.
    over_cap = job_result_summary({
        'status': 'candidate_feasible',
        'supervision_spread_explanations': [valid_with_extras] * (MAX_SUPERVISION_SPREAD_EXPLANATIONS + 7),
        'supervision_spread_explanations_omitted': 1,
    })
    assert len(over_cap['supervision_spread_explanations']) == MAX_SUPERVISION_SPREAD_EXPLANATIONS
    assert over_cap['supervision_spread_explanations_omitted'] == 8

    # Legacy stored result without supervision_spread_* keys stays untouched.
    legacy = job_result_summary({'status': 'candidate_feasible'})
    assert 'supervision_spread_explanations' not in legacy
    assert 'supervision_spread_explanations_omitted' not in legacy
    assert 'supervision_spread_explanations_unavailable' not in legacy

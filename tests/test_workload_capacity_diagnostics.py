"""Regression checks for workload-capacity diagnostics across all four outcome classes:
(a) proven shortfall, (b) unused potential, (c) conflicting fixed work, and (d) timeout.

Synthetic data only; caller snapshots remain immutable.
"""
import copy

from ortools.sat.python import cp_model
import pytest

from packages.domain.cp_sat import generate
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.solver_control import SolverControl
from packages.domain.solver_diagnostics import explain_unmet_requirements
from packages.domain.validation import evaluate, finding_observations
from .test_exact_workload_proration import duty, exact, quota
from .test_finding_causes import cause_data, cause_snapshot, policy, type_definition  # noqa: F401
from .test_mandatory_quota_capacity import opportunities, solve, structural
from .test_quota_working_day_proration import working_data


DAY_1 = '2026-09-29'
DAY_2 = '2026-09-30'


def test_proven_shortfall_reports_structural_proof_without_fixed_conflict_evidence(working_data):
    data, pid = working_data
    opportunities(data, (DAY_1, '08:00'))
    rule = quota(data, pid, **exact(2))

    frozen = copy.deepcopy(data)
    checked = evaluate(data)
    readiness = quota_shortfalls(data)
    result = solve(data)
    assert data == frozen

    [finding] = [f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert finding['cause']['code'] == 'capacity_short'
    assert (finding['cause']['sessions_found'], finding['cause']['required'], finding['cause']['possible']) == (1, 2, 1)

    [short] = readiness
    assert (short['code'], short['person_ids'], short['required'], short['possible']) == (
        'PERSON_MINIMUM_SHORTFALL', [pid], 2, 1,
    )

    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    [proof] = structural(result)
    assert (proof['rule_id'], proof['person_id'], proof['proven'], proof['proof_kind']) == (
        rule['id'], pid, True, 'necessary_condition',
    )
    assert (proof['required'], proof['available_upper_bound']) == (2, 1)
    assert not proof.get('blocked_dates')


def test_unused_potential_reports_unfilled_and_never_emits_structural_shortfall(working_data):
    data, pid = working_data
    opportunities(data, (DAY_1, '08:00'), (DAY_2, '08:00'))
    quota(data, pid, **exact(2))

    frozen = copy.deepcopy(data)
    checked = evaluate(data)
    readiness = quota_shortfalls(data)
    result = solve(data)
    assert data == frozen

    [finding] = [f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert finding['cause']['code'] == 'unfilled'
    assert (finding['cause']['sessions_found'], finding['cause']['required'], finding['cause']['possible']) == (2, 2, 2)
    assert [hint['action'] for hint in finding['fix_hints']] == ['run_auto_schedule']

    assert readiness == []
    assert not structural(result)
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert result['validation']['valid']


def test_unused_individual_potential_with_joint_contention_never_blames_personal_capacity(working_data):
    data, _ = working_data
    sessions = opportunities(data, (DAY_1, '08:00'), (DAY_2, '08:00'))
    for session in sessions:
        type_definition({**data, 'shifts': [session]}, requirements=[{'minimum': 0, 'maximum': 1}])
    for index, pid in enumerate(list(data['people'])[:3]):
        quota(data, pid, name=f'joint-contention-{index}', amount=1)

    frozen = copy.deepcopy(data)
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert data == frozen
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    assert not structural(result)


@pytest.mark.parametrize('conflict_kind,fixed_start,fixed_end,limit_rule', [
    pytest.param('TIME_OVERLAP', '09:00', '13:00', None, id='time-overlap'),
    pytest.param('MAX_HOURS', '13:00', '17:00', {'kind': 'max_hours', 'window': 'day', 'hours': 4}, id='max-hours'),
    pytest.param('MIN_REST', '13:00', '17:00', {'kind': 'min_rest', 'hours': 2}, id='min-rest'),
])
def test_conflicting_fixed_work_surfaces_blocked_dates_and_rule_evidence(
    working_data, conflict_kind, fixed_start, fixed_end, limit_rule,
):
    data, pid = working_data
    sessions = opportunities(data, (DAY_1, '08:00'), (DAY_2, '08:00'))
    regular = sessions[0]['assignment_type_id']
    other_type = {**copy.deepcopy(data['types'][regular]), 'id': '00000000-0000-4000-8000-000000009901',
                  'name': 'Fixed other clinic'}
    data['types'][other_type['id']] = other_type
    fixed = duty(data, pid, DAY_1, start=fixed_start, end=fixed_end, overtime=True)
    fixed.update(assignment_type_id=other_type['id'], type_snapshot=copy.deepcopy(other_type), locked=True)
    limit_policy = policy(data, limit_rule, {'person_id': pid}, name=f'limit-{conflict_kind}') if limit_rule else None
    rule = quota(data, pid, assignment_type_ids=[regular], **exact(2))

    frozen = copy.deepcopy(data)
    checked = evaluate(data)
    readiness = quota_shortfalls(data)
    result = solve(data)
    assert data == frozen

    [finding] = [f for f in finding_observations(checked) if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert finding['cause']['code'] == 'capacity_short'
    assert (finding['cause']['sessions_found'], finding['cause']['required'], finding['cause']['possible']) == (2, 2, 1)

    [short] = readiness
    assert (short['code'], short['person_ids'], short['required'], short['possible']) == (
        'PERSON_MINIMUM_SHORTFALL', [pid], 2, 1,
    )

    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    [proof] = structural(result)
    assert (proof['rule_id'], proof['person_id'], proof['proven'], proof['required'], proof['available_upper_bound']) == (
        rule['id'], pid, True, 2, 1,
    )
    expected_block = {'date': DAY_1, 'code': conflict_kind}
    if limit_policy is not None:
        expected_block['rule_id'] = limit_policy['id']
    assert proof['blocked_dates'] == [expected_block]


@pytest.mark.parametrize('feasibility_only,expected_status', [
    (True, 'unknown_time_limit'),
    (False, 'needs_more_time'),
])
def test_timeout_reports_unknown_and_never_conflates_with_proven_shortfall(
    working_data, monkeypatch, feasibility_only, expected_status,
):
    data, pid = working_data
    opportunities(data, (DAY_1, '08:00'), (DAY_2, '08:00'))
    rule = quota(data, pid, **exact(2))

    def _timeout(control, _solver, _model, _tier=None):
        control.last_solve_deterministic_time = 0.0
        control.mark_stop('time_limit')
        return cp_model.UNKNOWN

    monkeypatch.setattr(SolverControl, 'solve', _timeout)
    frozen = copy.deepcopy(data)
    result = generate(data, time_budget_seconds=5, workers=1, feasibility_only=feasibility_only, deterministic=True)
    assert data == frozen
    assert result['status'] == expected_status
    assert result['solver_status'] == 'UNKNOWN'
    assert not structural(result)

    # Incomplete search over an unmet workload minimum reports SEARCH_INCOMPLETE (proven=False), never proven shortfall.
    unmet = explain_unmet_requirements(
        data,
        {
            'findings': [{
                'code': 'QUOTA_BELOW_MINIMUM',
                'rule_id': rule['id'],
                'person_id': pid,
                'severity': 'error',
                'message': 'Below minimum',
                'detail': {'actual': 1, 'amount': 2},
            }],
        },
        [{'name': 'diagnostic_minima', 'proven_optimal': False, 'stopped_without_improvement': False}],
    )
    assert len(unmet) == 1
    assert unmet[0]['code'] == 'SEARCH_INCOMPLETE'
    assert unmet[0]['proven'] is False
    assert 'before proving this shortfall unavoidable' in unmet[0]['message']

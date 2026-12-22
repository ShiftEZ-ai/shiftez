"""A feasibility check calls a breach fixed only when it was there before and no permitted change can remove it."""
import copy

import pytest
from ortools.sat.python import cp_model

from apps.api.services.generation_reconciliation import solve_continuation
from packages.domain import cp_sat, feasibility
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate, finding_observations
from .test_approval_completeness import use_checked_activation
from apps.worker.main import process_one

pytestmark = pytest.mark.invariant(guards=(
    'tests/conftest.py', 'requirements/', 'pyproject.toml', 'packages/domain/', 'packages/contracts/',
    'apps/api/services/policies.py', 'apps/api/services/rule_effects.py', 'apps/api/services/generation_reconciliation.py'))

DAY = ('2026-10-04T08:00:00+02:00', '2026-10-04T16:00:00+02:00')
LATE = ('2026-10-04T14:00:00+02:00', '2026-10-04T22:00:00+02:00')


def rota(h, duties, *, people, leave=()):
    """`duties`: (times, minimum, maximum, placed person numbers, pinned person numbers); `leave`: (person number, start, end)."""
    members = h.seed['people'][:people]
    w = h.workspace()
    for number, ((start, end), minimum, maximum, placed, pinned) in enumerate(duties):
        typ = h.configure('assignment_types', {'name': f'Synthetic cover {number}', 'starts_on': '2020-01-01', 'definition': {
            'maximum_duration_minutes': 960, 'requirements': [{'minimum': minimum, 'maximum': maximum}]}})['record']['id']
        w = h.shift(w, typ=typ, start=start, end=end, people=[
            {'person_id': members[n], 'start': start, 'end': end, 'fixed': n in pinned} for n in placed])['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in members}
    data['shifts'].sort(key=lambda s: s['start'])
    data['availability'] = [{'id': f'synthetic-leave-{n}', 'person_id': members[person], 'kind': 'approved_leave',
                             'start': start, 'end': end} for n, (person, start, end) in enumerate(leave)]
    return data


def day_off(person, day=4, days=1):
    return person, f'2026-10-{day:02}T00:00:00+02:00', f'2026-10-{day + days:02}T00:00:00+02:00'


def case_a(h, placed):
    return rota(h, [(DAY, 1, 1, [0] if placed else [], [])], people=1, leave=[day_off(0)])


def case_b(h, placed):
    nights = [(f'2026-10-{day:02}T20:00:00+02:00', f'2026-10-{day + 1:02}T08:00:00+02:00') for day in (4, 6)]
    return rota(h, [(times, 1, 2, [0] if placed else [], []) for times in nights], people=2,
                leave=[day_off(0, 7), day_off(1, 6)])


def errors(validation):
    return [f for f in finding_observations(validation) if f['severity'] == 'error']


def codes(rows):
    return sorted(f['code'] for f in rows)


@pytest.mark.parametrize('case', [case_a, case_b])
@pytest.mark.parametrize('placed', [True, False])
def test_removing_a_blocked_person_does_not_make_the_open_place_fixed(h, case, placed):
    data = case(h, placed)
    original = copy.deepcopy(data)
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), result
    assert not result.get('fixed_breaches') and not result['additions'] and not result['removals']
    assert data == original


@pytest.mark.parametrize('case', [case_a, case_b])
def test_continuation_reports_the_conflict_whether_or_not_a_blocked_person_is_placed(h, case):
    data = case(h, True)
    original = copy.deepcopy(data)
    assert solve_continuation(data) == ('requirements_conflict', 'INFEASIBLE')
    assert data == original


def rule_check(data, policies):
    proposed = {**copy.deepcopy(data), 'policies': policies}
    return feasibility.check({'baseline': data, 'proposed': proposed, 'fingerprint': 'synthetic', 'check_seconds': 5,
                              'bindings': [{'policy_id': p['id']} for p in policies]})


def test_rule_check_does_not_certify_a_rota_nobody_can_staff(h):
    result = rule_check(case_a(h, True), [])
    assert result['status'] == 'requirements_conflict' and result['full_feasibility_established'] is False
    assert result['pre_existing_conflict'] and not result['newly_introduced_contradiction']


def test_a_rule_that_makes_a_staffed_rota_impossible_cannot_be_activated(h):
    """The person already placed is the only cover, and the rule stops everyone working that day."""
    h.get('approver', '/api/rules/catalogue')
    use_checked_activation(h)
    w = h.shift(h.workspace())['workspace']
    rule = h.command('coordinator', 'policy.create', {'name': 'Synthetic closed day', 'owner': 'Synthetic owner',
        'source': 'Constructed fixture', 'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'restriction', 'weekdays': [6]}, 'scope': {}}})['record']
    job = h.command('approver', 'job.create', {'workspace_id': w['id'], 'kind': 'feasibility',
        'rule_changes': [{'policy_id': rule['id'], 'expected_revision': rule['revision']}]}, revision=w['revision'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('approver', '/api/jobs/' + job['id'])['job']['result']
    assert (result['checks']['baseline']['status'], result['checks']['proposed']['status']) == (
        'candidate_feasible', 'requirements_conflict')
    assert result['newly_introduced_contradiction'] and not result['full_feasibility_established']
    refused = h.command('approver', 'policy.activate', {'reason': 'Synthetic review', 'check_job_ids': [job['id']],
        'acknowledge_unresolved': True}, rule['id'], rule['revision'], status=409)
    assert refused['error']['code'] == 'RULE_INTRODUCES_CONFLICT'


def test_pinned_absence_and_its_unfillable_place_stay_fixed_breaches(h):
    data = rota(h, [(DAY, 1, 1, [0], [0])], people=1, leave=[day_off(0)])
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert codes(result['fixed_breaches']) == codes(errors(evaluate(data))) == ['COVERAGE_GAP', 'UNAVAILABLE']
    assert not result['additions'] and not result['removals'] and not result['validation']['valid']


@pytest.mark.parametrize('protection', ['locked', 'published'])
def test_breach_in_protected_duties_stays_fixed(h, protection):
    data = rota(h, [(DAY, 1, 2, [0, 1], []), (LATE, 1, 1, [2], [])], people=3, leave=[day_off(0)])
    if protection == 'locked':
        data['shifts'][0]['locked'] = True
    else:
        data['workspace']['base_publication_id'] = 'synthetic-publication'
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert codes(result['fixed_breaches']) == ['UNAVAILABLE']
    assert not result['removals']


def test_a_place_beside_pinned_absence_that_someone_can_fill_is_filled(h):
    """The pinned person holds one of two places while away; one free person can take the other, so only one stays open."""
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    data = rota(h, [(DAY, 2, 2, [0], [0])], people=3, leave=[day_off(0)])
    result = generate(data, 5, feasibility_only=True)
    assert len(result['additions']) == 1, result
    assert [f['detail']['available'] for f in errors(result['validation']) if f['code'] == 'COVERAGE_GAP'] == [1]


@pytest.fixture
def unproven_search(monkeypatch):
    """Every search stops with a rota but before its proof."""
    solve = cp_model.CpSolver.solve

    def stopped(self, *args, **kwargs):
        found = solve(self, *args, **kwargs)
        return cp_model.FEASIBLE if found == cp_model.OPTIMAL else found

    monkeypatch.setattr(cp_sat.cp_model.CpSolver, 'solve', stopped)
    monkeypatch.setattr(cp_sat.cp_model.CpSolver, 'best_objective_bound', property(lambda self: 0.0))


def test_a_fillable_place_is_not_fixed_until_the_search_proves_it(h, unproven_search):
    """A search stopped before its proof may hold a rota with a place still open: a gap, not a fixed breach."""
    data = rota(h, [(DAY, 1, 1, [0], [0])], people=1, leave=[day_off(0)])
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_with_gaps', 'FEASIBLE'), result
    assert codes(result['fixed_breaches']) == ['UNAVAILABLE']


def test_removing_a_blocked_person_beside_pinned_absence_does_not_widen_the_gap(h):
    """The second person covers the first hours, then goes on leave: they must be removed, and nobody replaces them."""
    night = ('2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00')
    data = rota(h, [(night, 2, 2, [0, 1], [0])], people=2, leave=[day_off(0, 5, 2), day_off(1, 6)])
    assert {f['detail']['available'] for f in errors(evaluate(data)) if f['code'] == 'COVERAGE_GAP'} == {0, 1}
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), result


def test_a_pinned_person_away_for_part_of_a_duty_is_not_a_new_gap(h):
    night = ('2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00')
    data = rota(h, [(night, 1, 1, [0], [0])], people=1, leave=[day_off(0, 5)])
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert codes(result['fixed_breaches']) == ['COVERAGE_GAP', 'UNAVAILABLE']


def share_cap_rota(h, duties, *, people=2, leave=()):
    """`duties`: (day, capped type?, placed person numbers, pinned person numbers). Person 0 may do at most half their duties in the capped type."""
    capped, other = (h.configure('assignment_types', {'name': f'Synthetic {name} type', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id'] for name in ('capped', 'other'))
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share', 'share_bound': 'maximum', 'target_share': 0.5,
              'period': 'rota', 'aim': 'equal_share', 'within': {'match': 'all', 'conditions': [
                  {'field': 'assignment_type_ids', 'op': 'any', 'values': [capped]}]}},
             {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]}})
    members, w = h.seed['people'][:people], h.workspace()
    for day, is_capped, placed, pinned in duties:
        start, end = f'2026-10-{day:02}T08:00:00+02:00', f'2026-10-{day:02}T12:00:00+02:00'
        w = h.shift(w, typ=capped if is_capped else other, start=start, end=end, people=[
            {'person_id': members[n], 'start': start, 'end': end, 'fixed': n in pinned} for n in placed])['workspace']
    data = h.snapshot(w)
    data['people'] = {pid: data['people'][pid] for pid in members}
    data['availability'] = [{'id': f'synthetic-leave-{n}', 'person_id': members[person], 'kind': 'approved_leave',
                             'start': start, 'end': end} for n, (person, start, end) in enumerate(leave)]
    return data


def test_check_does_not_push_a_pinned_person_over_a_share_cap(h):
    """One pinned capped duty and one movable other duty meet the cap; taking the other duty away would break it."""
    data = share_cap_rota(h, [(5, True, [0], [0]), (6, False, [0], [])])
    assert not errors(evaluate(data))
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert not result.get('fixed_breaches') and result['validation']['valid'], result.get('fixed_breaches')


def test_a_share_cap_breach_the_check_can_remove_is_not_fixed(h):
    data = share_cap_rota(h, [(5, True, [0], [0]), (6, False, [1], [])])
    assert codes(errors(evaluate(data))) == ['BALANCE_GOAL']
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert not result.get('fixed_breaches') and result['validation']['valid'], result.get('fixed_breaches')


def test_losing_the_duty_that_kept_a_pinned_person_within_a_share_cap_is_a_conflict(h):
    data = share_cap_rota(h, [(5, True, [0], [0]), (6, False, [0], [])], leave=[day_off(0, 6)])
    assert codes(errors(evaluate(data))) == ['COVERAGE_GAP', 'UNAVAILABLE']
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), result


def test_a_share_cap_breach_nobody_can_remove_stays_fixed(h):
    """The open duty is of the capped type, so nothing the check may change lowers the pinned person's share."""
    data = share_cap_rota(h, [(5, True, [0], [0]), (6, True, [], [])])
    result = generate(data, 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_feasible', 'FEASIBLE'), result
    assert codes(result['fixed_breaches']) == ['BALANCE_GOAL']
    assert [a['participant']['person_id'] for a in result['additions']] == [h.seed['people'][1]]


def test_a_share_cap_breach_is_not_fixed_until_the_search_proves_it(h, unproven_search):
    result = generate(share_cap_rota(h, [(5, True, [0], [0]), (6, True, [], [])]), 5, feasibility_only=True)
    assert (result['status'], result['solver_status']) == ('candidate_with_gaps', 'FEASIBLE'), result
    assert not result.get('fixed_breaches')

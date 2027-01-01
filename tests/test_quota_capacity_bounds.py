"""Counterexamples for an overly strict duty bound and controls on the evidence it exposes."""
import json

import pytest

from packages.domain.cp_sat import generate
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.quota_capacity import DutyCapacity
from packages.domain.quotas import period_bounds
from .test_exact_workload_proration import by_comparison, duty, exact, quota, report
from .test_finding_causes import cause_data, cause_snapshot, policy, uid
from .test_mandatory_quota_capacity import assert_shortage, opportunities, solve, structural
from .test_quota_working_day_proration import working_data


DAY = '2026-09-29'


@pytest.mark.parametrize('mode', ['rebalance', 'fill_gaps'])
def test_booked_lead_without_a_configured_role_remains_creditable(working_data, mode):
    data, pid = working_data
    data['generation_options'] = {'mode': mode}
    [session] = opportunities(data, (DAY, '08:00'))
    session['participants'] = [{'id': uid('existing-lead'), 'shift_id': session['id'], 'person_id': pid,
                                'start': session['start'], 'end': session['end'], 'participation': 'staff',
                                'overtime': False, 'fixed': False, 'team_lead': True, 'revision': 1}]
    rule = quota(data, pid, metric='lead_turns', **exact(1))
    checked, rows = report(data)
    assert by_comparison(rows, rule)['minimum']['actual'] == 1
    assert any(f['code'] == 'LEAD_NOT_QUALIFIED' and f['severity'] == 'warning' for f in checked['findings'])
    assert not quota_shortfalls(data)
    progress = []
    result = generate(data, 10, deterministic=True, progress=progress.append)
    assert progress and not any(issue['code'] in {'PERSON_MINIMUM_SHORTFALL', 'QUOTA_STRUCTURAL_SHORTFALL'}
                                for update in [*progress, result] for issue in update.get('precheck_issues', []))
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert not structural(result) and result['validation']['valid']
    assert by_comparison(result['validation']['quota_report']['rows'], rule)['minimum']['actual'] == 1


@pytest.mark.parametrize('reason', ['approved_leave', 'protected_time'])
def test_excluded_date_is_generic_even_if_the_record_has_private_details(working_data, reason):
    data, pid = working_data
    opportunities(data, (DAY, '08:00'), (DAY, '13:00'))
    data['availability'] = [{'id': uid(reason), 'person_id': pid, 'kind': reason, 'private_reason': 'private note',
                             'start': DAY + 'T09:00:00+02:00', 'end': DAY + 'T10:00:00+02:00'}]
    rule = quota(data, pid, **exact(2))
    proof = assert_shortage(data, pid, rule, 2, 1)
    assert proof['blocked_dates'] == [{'date': DAY, 'code': 'UNAVAILABLE'}]
    assert all(value not in str(proof) for value in (reason, uid(reason), 'private note', '09:00'))
    assert 'blocked_dates' not in quota_shortfalls(data)[0]


@pytest.mark.parametrize('start,end,code', [
    ('04:00', '07:00', 'MIN_REST'), ('13:00', '17:00', 'MIN_REST'), ('11:00', '15:00', 'TIME_OVERLAP'),
])
def test_only_immutable_neighbours_remove_an_opportunity(working_data, start, end, code):
    data, pid = working_data
    data['generation_options'] = {'mode': 'rebalance'}
    [session] = opportunities(data, (DAY, '08:00'))
    neighbour = duty(data, pid, DAY, start=start, end=end, overtime=True)
    rest = policy(data, {'kind': 'min_rest', 'hours': 2}, {'person_id': pid})
    rule = quota(data, pid, **exact(1))['definition']['rule']
    assert DutyCapacity(data).bound(pid, rule, {session['id']}) == (1, set())
    neighbour['participants'][0]['fixed'] = True
    ref = rest['id'] if code == 'MIN_REST' else ''
    assert DutyCapacity(data).bound(pid, rule, {session['id']}) == (0, {(DAY, code, ref)})


@pytest.mark.parametrize('variant', ['other_person', 'advisory', 'exception'])
def test_nonbinding_limits_do_not_remove_a_feasible_pair(working_data, variant):
    data, pid = working_data
    opportunities(data, (DAY, '08:00'), (DAY, '13:00'))
    subject = next(p for p in data['people'] if p != pid) if variant == 'other_person' else pid
    cap = policy(data, {'kind': 'max_duties', 'window': 'day', 'maximum': 1}, {'person_id': subject})
    if variant == 'advisory':
        cap['definition']['severity'] = 'advisory'
    if variant == 'exception':
        cap['definition']['exception_allowed'] = True
        data['exceptions'] = [{'id': uid('approved-day'), 'person_id': pid, 'policy_id': cap['id'],
            'policy_revision': cap['revision'], 'status': 'approved', 'starts_on': DAY, 'ends_on': '2026-09-30',
            'reason': 'Synthetic exception'}]
    quota(data, pid, **exact(2))
    assert quota_shortfalls(data) == []
    result = solve(data)
    assert not structural(result)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert len([a for a in result['additions'] if a['participant']['person_id'] == pid]) == 2


def test_two_simultaneous_proofs_do_not_subtract_the_same_opportunity_twice(working_data):
    data, pid = working_data
    sessions = opportunities(data, (DAY, '08:00'), (DAY, '09:00'), (DAY, '13:00'))
    policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 8}, {'person_id': pid}, name='hours')
    policy(data, {'kind': 'max_duties', 'window': 'day', 'maximum': 2}, {'person_id': pid}, name='count')
    rule = quota(data, pid, **exact(3))
    assert len(sessions) == 3
    assert_shortage(data, pid, rule, 3, 2)


def test_personal_hours_limit_hides_its_reference_and_respects_overtime_scope(working_data):
    data, pid = working_data
    [session] = opportunities(data, (DAY, '13:00'))
    duty(data, pid, DAY, overtime=True)['locked'] = True
    cap = policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 4}, {'person_id': pid})
    cap['_fact_source'] = True
    rule = quota(data, pid, **exact(1))
    capacity = DutyCapacity(data)
    choices = {session['id']}
    possible, blocked = capacity.bound(pid, rule['definition']['rule'], choices)
    assert possible == 0
    a, b = period_bounds(rule, data['organisation']['timezone'])
    assert capacity.evidence(rule, pid, a, b, choices, blocked) == [{'date': DAY, 'code': 'MAX_HOURS'}]
    cap['definition']['rule']['include_overtime'] = False
    assert DutyCapacity(data).bound(pid, rule['definition']['rule'], choices) == (1, set())


@pytest.mark.parametrize('before,after,change', [(0, 1, None), (1, 1, None), (1, 0, 'worse')])
def test_changed_blocked_dates_do_not_replace_the_quota_obligation(working_data, before, after, change):
    from packages.domain.feasibility import compare_findings

    data, pid = working_data
    days = (DAY, '2026-09-30')
    opportunities(data, *((day, '13:00') for day in days))
    for day in days:
        duty(data, pid, day, overtime=True)['locked'] = True
    quota(data, pid, **exact(2))
    cap = policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 4}, {'person_id': pid})

    def receipt(available, weekday):
        cap['definition']['scope']['weekdays'] = [weekday] if available else [1, 2]
        [proof] = structural(solve(data))
        assert (proof['required'], proof['available_upper_bound']) == (2, available)
        assert len(proof['blocked_dates']) == 2 - available
        return {'status': 'requirements_conflict', 'diagnostics': [proof], 'findings': [], 'candidate_evidence': []}

    old, new = receipt(before, 1), receipt(after, 2)
    assert old['diagnostics'][0]['blocked_dates'] != new['diagnostics'][0]['blocked_dates']
    result = compare_findings(old, new)
    assert result['comparison_complete'] and result['no_new_problems'] is (change is None)
    assert result['new_or_worse_findings'] == ([{**new['diagnostics'][0], 'change': change}] if change else [])
    new['diagnostics'][0]['starts_on'] = DAY
    assert compare_findings(old, new)['new_or_worse_findings'][0]['change'] == 'new'


def test_moving_a_quota_line_preserves_the_obligation_and_reports_its_current_position(working_data):
    from packages.domain.feasibility import compare_findings
    from .test_exact_workload_proration import WEEK
    from .test_rule_lines import line, person, rule

    data, pid = working_data
    opportunities(data, (DAY, '08:00'))
    other = next(p for p in data['people'] if p != pid)
    short = line(who=person(pid), numbers={'min': {'value': 2}})
    separate = line(who=person(other), numbers={'max': {'value': 3}})
    policy = rule('duties_per_period', short, settings={'block_quota': WEEK},
                  department_id=data['workspace']['department_id'])
    data['policies'] = [policy]

    def receipt(*lines):
        policy['definition']['rule']['lines'] = list(lines)
        result = solve(data)
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(result)
        assert (proof['line_id'], proof['line'], proof['slot']) == (short['id'], lines.index(short), 'min')
        assert (proof['required'], proof['available_upper_bound']) == (2, 1)
        return {'status': result['status'], 'diagnostics': [proof], 'findings': [], 'candidate_evidence': []}

    single, original, moved = receipt(short), receipt(short, separate), receipt(separate, short)
    [current] = moved['diagnostics']
    for prior in (single, original):
        compared = compare_findings(prior, moved)
        assert compared['comparison_complete'] and compared['no_new_problems']
        assert compared['unchanged_existing_count'] == 1
        [previous] = prior['diagnostics']
        worse = {**prior, 'diagnostics': [{**previous, 'available_upper_bound': 0}]}
        assert compare_findings(worse, moved)['no_new_problems']
        assert compare_findings(moved, worse)['new_or_worse_findings'] == [
            {**worse['diagnostics'][0], 'change': 'worse'}]
    assert current['line'] == 1
    for change in ({'line_id': separate['id']}, {'slot': 'max'}):
        changed = {**moved, 'diagnostics': [{**current, **change}]}
        assert compare_findings(original, changed)['new_or_worse_findings'][0]['change'] == 'new'
    # A legacy receipt without a stable ID still needs its positional distinction.
    unnamed = [{**moved, 'diagnostics': [{**current, 'line_id': None, 'line': i}]} for i in (0, 1)]
    assert compare_findings(*unnamed)['new_or_worse_findings'][0]['change'] == 'new'


@pytest.mark.parametrize('minimum,change', [(1, 'new'), (2, 'worse')])
def test_count_each_clinic_cannot_use_another_clinics_shortfall(working_data, minimum, change):
    from apps.api.serialization import job_result_summary
    from packages.domain.conditions import bucket_atoms
    from packages.domain.feasibility import compare_findings
    from .test_count_each_consumers import _count_scope

    data, pid = working_data
    days = (DAY, '2026-09-30')
    first, second = opportunities(data, *((day, '13:00') for day in days))
    a, b = first['service_ids'][0], uid('second-clinic')
    data['services'][b] = {**data['services'][a], 'id': b}
    eligible = next(e for e in data['eligibilities'] if e['person_id'] == pid and e['service_id'] == a)
    data['eligibilities'].append({**eligible, 'id': uid('second-eligibility'), 'service_id': b})
    second['service_ids'] = [b]
    for day in days:
        duty(data, pid, day, overtime=True)['locked'] = True
    quota(data, pid, scope=_count_scope([a, b], 'each'), overtime='exclude', amount=minimum)
    cap = policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 4}, {'person_id': pid})

    def receipt(weekday, blocked, free):
        cap['definition']['scope']['weekdays'] = [weekday]
        result = solve(data)
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        proofs = json.loads(json.dumps(structural(result)))
        expected = {blocked: 0, **({free: 1} if minimum == 2 else {})}
        assert {bucket_atoms(p['count_bucket'], 'service_ids')[0]: p['available_upper_bound']
                for p in proofs} == expected
        assert len(proofs) == len(expected) and all(p['required'] == minimum for p in proofs)
        return {'status': result['status'], 'diagnostics': proofs, 'findings': [], 'candidate_evidence': []}

    old, new = receipt(1, a, b), receipt(2, b, a)
    compared = compare_findings(old, new, protect_intervals=False)
    assert compared['comparison_complete'] and not compared['no_new_problems']
    assert compared['unchanged_existing_count'] == minimum - 1
    [problem] = compared['new_or_worse_findings']
    assert problem['change'] == change and bucket_atoms(problem['count_bucket'], 'service_ids') == (b,)
    assert problem['blocked_dates'] == [{'date': days[1], 'code': 'MAX_HOURS', 'rule_id': cap['id']}]
    public = job_result_summary({**compared, 'checks': {'baseline': old, 'proposed': new}})
    assert all(value not in json.dumps(public) for value in (a, b, problem['quota_bound'], 'count_bucket'))
    assert public['new_or_worse_findings'][0]['blocked_dates'] == problem['blocked_dates']
    # A different counting obligation still cannot spend the same bucket's old deficit.
    other = {**problem, 'quota_bound': 'different'}
    del other['change']
    assert compare_findings(new, {**new, 'diagnostics': [other]})['new_or_worse_findings'][0]['change'] == 'new'


def test_capacity_indexes_only_relevant_bookings_and_excluded_candidates(working_data, monkeypatch):
    from packages.domain import quotas

    data, pid = working_data
    early, late = opportunities(data, (DAY, '08:00'), ('2026-10-08', '08:00'))
    booked = duty(data, pid, DAY, start='13:00', end='17:00')
    duty(data, pid, '2026-10-08', start='13:00', end='17:00')
    rule = quota(data, pid, **exact(3))
    a, b = period_bounds(rule, data['organisation']['timezone'])
    capacity = DutyCapacity(data, candidates=[
        {'person_id': pid, 'shift_id': s['id'], 'exclusions': [{'code': 'UNAVAILABLE'}]} for s in (early, late)])
    seen = []
    counted_window = quotas._counted_window

    def record(data, policy, shift, *args, **kwargs):
        seen.append(shift['id'])
        return counted_window(data, policy, shift, *args, **kwargs)

    monkeypatch.setattr(quotas, '_counted_window', record)
    assert list(capacity.recorded(rule, pid, a, b)) == [booked['id']]
    assert capacity.evidence(rule, pid, a, b, {}, set()) == [{'date': DAY, 'code': 'UNAVAILABLE'}]
    assert seen == [booked['id'], early['id']]


def test_cancellation_reaches_the_inner_limit_scan(working_data, monkeypatch):
    from packages.domain import validation
    from packages.domain.solver_control import Cancelled

    data, pid = working_data
    [session] = opportunities(data, (DAY, '08:00'))
    for index in range(3):
        policy(data, {'kind': 'max_hours', 'window': 'day', 'hours': 8}, {'person_id': pid}, name=str(index))
    rule = quota(data, pid, **exact(1))
    visited = []

    def cancel():
        if visited:
            raise Cancelled()

    def outside(*args):
        visited.append(True)
        return False

    capacity = DutyCapacity({**data, '_check_budget': cancel})
    monkeypatch.setattr(validation, 'policy_applies', outside)
    with pytest.raises(Cancelled):
        capacity.bound(pid, rule['definition']['rule'], {session['id']})
    assert len(visited) == 1

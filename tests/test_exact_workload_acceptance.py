"""The same explicit workload must survive review, solving, validation and report projection."""
import copy

import pytest

from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.feasibility import check
from packages.domain.finding_causes import quota_shortfalls
from packages.domain.quotas import project_report
from packages.domain.time import aware
from packages.domain.validation import capabilities_for, categories_for, department_memberships, evaluate, finding_observations
from .test_exact_workload_proration import csv_records, duty, exact, proposed_applied_reloaded, quota
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_mandatory_quota_capacity import CLINICS, FREE, clinic_block, opportunities, structural
from .test_quota_working_day_proration import working_data


def reviewed(data, policy):
    baseline = {**data, 'policies': [p for p in data['policies'] if p['id'] != policy['id']]}
    receipt = check({'baseline': baseline, 'proposed': data, 'bindings': [], 'check_seconds': 10,
                     'fingerprint': data['fingerprint']})
    assert receipt['saved_assignments_compared']
    return receipt['checks']['proposed']


def ledger(checked, policy, pid):
    report = checked['quota_report']
    assert report['complete']
    personal = project_report(report, pid)
    assert 'source_publications' not in personal
    rows = [r for r in personal['rows'] if r['policy_id'] == policy['id']]
    records = [r for r in csv_records({'quota_report': personal}) if r['policy_id'] == policy['id']]
    assert len(rows) == len(records) > 0
    for row, record in zip(rows, records, strict=True):
        p = row['proration']
        assert row['person_id'] == record['person_id'] == pid
        for key in ('starts_on', 'ends_on', 'comparison', 'status'):
            assert record[key] == row[key]
        for key in ('amount', 'actual'):
            assert float(record[key]) == row[key]
        for key in ('starts_on', 'ends_on', 'rounding', 'bounds', 'calendar_id', 'status'):
            assert record['proration_' + key] == p[key]
        assert record['proration_basis'] == p.get('basis', 'department_days')
        assert record['proration_eligible_dates'].split() == p['eligible_dates']
        assert record['proration_excluded_dates'].split() == [
            f"{e['date']}:{e['reason']}" for e in p['excluded_dates']]
        for key in ('working_days', 'full_working_days', 'numerator', 'denominator', 'unrounded_amount',
                    'amount', 'commitments', 'remaining'):
            assert float(record['proration_' + key]) == p[key]
    return rows


@pytest.mark.parametrize('case,days,full,raw,amount', [
    ('partial_week', 1, 4, 1.75, 2), ('leave', 12, 16, 12, 12), ('fixed_work', 17, 20, 15.3, 16)])
def test_exact_demand_is_independent_of_available_capacity(working_data, case, days, full, raw, amount):
    data, pid = working_data
    if case == 'partial_week':
        data['workspace']['starts_on'] = '2026-09-30'
        opportunities(data, ('2026-09-30', '08:00'), ('2026-09-30', '13:00'), ('2026-10-01', '08:00'))
        policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    elif case == 'leave':
        data['workspace']['ends_on'] = '2026-10-19'
        data['availability'] = [{'id': uid('four-days'), 'person_id': pid, 'kind': 'approved_leave',
                                 'start': '2026-10-11T00:00:00+02:00', 'end': '2026-10-15T00:00:00+02:00'}]
        opportunities(data, *((day, '08:00') for day in CLINICS[:10] + FREE[:2]))
        policy = quota(data, pid, ends_on='2026-10-19', window_alignment='rolling', rounding='up', **exact(16))
    else:
        data, pid, _, policy, cap = clinic_block(working_data, exact(18))

    before = copy.deepcopy(data)
    rows = ledger(evaluate(data), policy, pid)
    assert ledger(evaluate(data, quota_only=True), policy, pid) == rows
    assert sorted((r['comparison'], r['actual'], r['amount']) for r in rows) == [
        ('maximum', 0, amount), ('minimum', 0, amount)]
    p = rows[0]['proration']
    assert rows[1]['proration'] == p
    assert (p['working_days'], p['full_working_days'], p['unrounded_amount'], p['rounding']) == (days, full, raw, 'up')
    assert (p['effective_minimum'], p['effective_maximum']) == (amount, amount)
    review = reviewed(data, policy)
    [saved] = [f for f in finding_observations(review) if f['code'] == 'QUOTA_BELOW_MINIMUM'
               and f['rule_id'] == policy['id'] and f['person_id'] == pid]
    assert saved['detail']['proration'] == p and saved['cause']['required'] == amount
    if case == 'fixed_work':
        [short] = quota_shortfalls(data)
        assert (short['required'], short['possible'], short['person_ids']) == (16, 3, [pid])
        assert (review['status'], review['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        [proof] = structural(review)
        assert (proof['required'], proof['available_upper_bound']) == (16, 3)
        assert proof['blocked_dates'] == [{'date': day, 'code': 'MAX_HOURS', 'rule_id': cap['id']} for day in CLINICS]
    else:
        assert not quota_shortfalls(data)
        result, mine, _ = proposed_applied_reloaded(data, policy)
        assert len(mine) == amount
        for solved in (review, result):
            assert solved['status'] == 'candidate_feasible' and solved['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
            for row in ledger(solved['validation'], policy, pid):
                assert (row['actual'], row['amount'], row['status']) == (amount, amount, 'met')
                assert row['proration'] == {**p, 'remaining': 0}
    assert data == before and getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)


@pytest.mark.parametrize('repeat', [False, True])
def test_clipped_28_day_window_preserves_anchor_and_counts_one_publication_once(working_data, repeat):
    data, pid = working_data
    published = uid('one-issued-predecessor')
    data['workspace'].update(starts_on='2026-10-25', ends_on='2026-11-23')
    data['quota_context'].update(end='2026-11-23T00:00:00+02:00',
        publications=[{'publication_id': uid('issued'), 'sequence': 1, 'workspace_id': published}],
        planned_publication_intervals=[('2026-10-01', '2026-10-25')])
    slots = ('2026-10-25', '2026-10-27', '2026-10-28', '2026-10-29')
    opened = opportunities(data, *((day, '08:00') for day in slots))
    for day in ('2026-10-19', '2026-10-20', '2026-10-21'):
        duty(data, pid, day, workspace_id=published)['locked'] = True
    duty(data, pid, '2026-10-26')['locked'] = True
    policy = quota(data, pid, starts_on='2026-10-01', ends_on=None if repeat else '2026-11-23', repeat=repeat,
                   window_alignment='fixed', window_days=28, window_anchor_on='2026-09-28', rounding='up', **exact(4))
    before = copy.deepcopy(data)
    result, mine, _ = proposed_applied_reloaded(data, policy)
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert not result['removals'] and sorted(a['shift_id'] for a in mine) == sorted(s['id'] for s in opened)
    for checked, proposed in ((evaluate(data), False), (evaluate(data, quota_only=True), False),
                              (result['validation'], True)):
        rows = ledger(checked, policy, pid)
        assert len(rows) == 4
        for side in ('minimum', 'maximum'):
            pair = sorted((r for r in rows if r['comparison'] == side), key=lambda r: r['starts_on'])
            assert [(r['starts_on'], r['ends_on'], r['actual'], r['amount']) for r in pair] == [
                ('2026-10-01', '2026-10-26', 4 if proposed else 3, 4),
                ('2026-10-26', '2026-11-23', 4 if proposed else 1, 4)]
            first, second = [r['proration'] for r in pair]
            assert [(p['starts_on'], p['ends_on'], p['working_days'], p['full_working_days'],
                     p['commitments'], p['remaining']) for p in (first, second)] == [
                ('2026-09-28', '2026-10-26', 17, 20, 3, 0 if proposed else 1),
                ('2026-10-26', '2026-11-23', 20, 20, 0, 0 if proposed else 3)]
    assert data == before and getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)


@pytest.mark.parametrize('rounding,expected', [('nearest', 0), ('down', 0), ('up', 1)])
@pytest.mark.parametrize('bounds', ['minimum', 'maximum', 'both', 'none'])
def test_quarter_unit_rounds_only_selected_bounds(working_data, rounding, expected, bounds):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-09-30'
    policy = quota(data, pid, comparison='range', amount=1, maximum_amount=1, overtime='exclude',
                   proration_weekdays=[6, 0, 1, 2], proration_bounds=bounds, rounding=rounding)
    rows = ledger(evaluate(data), policy, pid)
    assert sorted(r['comparison'] for r in rows) == ['maximum', 'minimum']
    for row in rows:
        side = row['comparison']
        scaled = bounds in (side, 'both')
        p = row['proration']
        assert 'workload_mode' not in p
        assert (p['numerator'], p['denominator'], p['rounding']) == (1, 4 if scaled else 1, rounding)
        assert row['amount'] == p['effective_' + side] == (expected if scaled else 1)
        assert p['eligible_dates'] == ['2026-09-30']


@pytest.mark.parametrize('boundary', ['rank', 'grant', 'service', 'programme'])
def test_midnight_change_cannot_give_a_whole_duty_of_credit(working_data, boundary):
    data, pid = working_data
    earlier, overnight = opportunities(data, ('2026-09-28', '08:00'), ('2026-09-29', '18:00'))
    overnight.update(start='2026-09-29T22:00:00+02:00', end='2026-09-30T02:00:00+02:00')
    service = overnight['service_ids'][0]
    dept = data['workspace']['department_id']
    span = {'person_id': pid, 'starts_on': '2026-09-27', 'ends_on': '2026-09-30'}
    scope = {'service_id': service}
    if boundary == 'rank':
        old = next(m for m in data['memberships'] if m['person_id'] == pid and m['department_id'] == dept)
        new = uid('new-rank')
        data['categories'][new] = {**data['categories'][old['category_id']], 'id': new}
        data.setdefault('_duty_categories', copy.deepcopy(data['categories']))[new] = copy.deepcopy(data['categories'][new])
        data['memberships'] = [m for m in data['memberships'] if m['person_id'] != pid] + [
            {**old, **span}, {**old, 'id': uid('new-membership'), 'starts_on': '2026-09-30', 'category_id': new}]
        scope['category_id'] = old['category_id']
    elif boundary == 'service':
        data['eligibilities'] = [e for e in data['eligibilities'] if e['person_id'] != pid] + [
            {**span, 'id': uid('clinic-end-' + s), 'department_id': dept, 'service_id': s}
            for s in overnight['service_ids']]
    elif boundary == 'grant':
        capability = uid('dated-grant-type')
        data['capabilities'][capability] = {'id': capability, 'name': 'Dated grant', 'department_id': dept, 'active': True}
        duty_skills = data.setdefault('_duty_capabilities', copy.deepcopy(data['capabilities']))
        duty_skills[capability] = copy.deepcopy(data['capabilities'][capability])
        data['grants'].append({**span, 'id': uid('dated-grant'), 'department_id': dept,
                               'capability_id': capability, 'service_id': None, 'revoked': False})
        scope['capability_ids'] = [capability]
    else:
        programme = uid('dated-programme')
        data['programmes'][programme] = {'id': programme, 'name': 'Dated programme', 'active': True, 'starts_on': '2026-09-27'}
        data['programme_memberships'].append({**span, 'id': uid('membership-end'), 'programme_id': programme})
        scope['programme_id'] = programme
    data.pop('_person_rows', None)
    policy = quota(data, pid, scope=scope, **exact(1, proration_bounds='none'))
    before = copy.deepcopy(data)
    start, end = aware(overnight['start']), aware(overnight['end'])
    midnight = aware('2026-09-30T00:00:00+02:00')
    if boundary == 'rank':
        assert old['category_id'] in categories_for(data, pid, start, midnight, for_duty=True)
        assert new in categories_for(data, pid, midnight, end, for_duty=True)
        assert [m['category_id'] for m in department_memberships(data, pid, dept, midnight, end)] == [new]
        assert not department_memberships(data, pid, dept, start, end)
    if boundary == 'grant':
        for for_scope in (False, True):
            assert capability in capabilities_for(data, pid, overnight, start, midnight, for_scope=for_scope)
            assert capability not in capabilities_for(data, pid, overnight, midnight, end, for_scope=for_scope)
            assert capability not in capabilities_for(data, pid, overnight, start, end, for_scope=for_scope)
    if boundary == 'service':
        assert candidate_evidence(data, pid, earlier)['eligible_and_available']
        assert 'ELIGIBILITY_MISSING' in {r['code'] for r in candidate_evidence(data, pid, overnight)['exclusions']}
    result, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert [a['shift_id'] for a in mine] == [earlier['id']]
    assert complete and not codes and [r[1:5] for r in rows] == [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')]
    only_overnight = {**data, 'shifts': [overnight], 'focus_ids': [overnight['id']]}
    [short] = quota_shortfalls(only_overnight)
    assert (short['required'], short['possible'], short['series_ids']) == (1, 0, [])
    assert data == before and getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)


def test_appointment_does_not_restart_october_block_or_duplicate_predecessor(working_data):
    data, pid = working_data
    issued = uid('october-predecessor')
    data['workspace'].update(starts_on='2026-10-25', ends_on='2026-11-26')
    for m in data['memberships']:
        if m['person_id'] == pid and m['department_id'] == data['workspace']['department_id']:
            m['starts_on'] = '2026-10-04'
    data.pop('_person_rows', None)
    # Two overlapping coverage intervals describe one historical assignment.
    data['quota_context'].update(end='2026-11-26T00:00:00+02:00',
        publications=[{'publication_id': uid('october-issue'), 'sequence': 1, 'workspace_id': issued}],
        planned_publication_intervals=[('2026-10-01', '2026-10-25'), ('2026-10-18', '2026-10-25')])
    slots = ('2026-10-25', '2026-10-26', '2026-10-27', '2026-10-29', '2026-11-01', '2026-11-02', '2026-11-03')
    opened = opportunities(data, *((day, '08:00') for day in slots), ('2026-10-28', '08:00'))
    closed = opened.pop()
    closed['closed'] = True
    predecessor = duty(data, pid, '2026-10-19', workspace_id=issued)
    predecessor['locked'] = True
    policy = quota(data, pid, starts_on='2026-10-01', ends_on='2026-11-26', window_alignment='fixed',
                   window_days=28, window_anchor_on='2026-10-01', rounding='up', **exact(4))
    before = copy.deepcopy(data)
    result, mine, _ = proposed_applied_reloaded(data, policy)
    assert result['status'] == 'candidate_feasible' and result['solver_status'] in {'FEASIBLE', 'OPTIMAL'}
    assert not result['removals'] and sorted(a['shift_id'] for a in mine) == sorted(s['id'] for s in opened)
    assert all(a['shift_id'] not in {closed['id'], predecessor['id']} for a in result['additions'])
    for checked, proposed in ((evaluate(data), False), (result['validation'], True)):
        rows = ledger(checked, policy, pid)
        assert len(rows) == 4
        for side in ('minimum', 'maximum'):
            pair = sorted((r for r in rows if r['comparison'] == side), key=lambda r: r['starts_on'])
            assert [(r['starts_on'], r['ends_on'], r['proration']['working_days'], r['proration']['commitments'],
                     r['actual'], r['amount']) for r in pair] == [
                ('2026-10-01', '2026-10-29', 19, 1, 4 if proposed else 1, 4),
                ('2026-10-29', '2026-11-26', 20, 0, 4 if proposed else 0, 4)]
    assert data == before and getattr(data, 'read_quality', None) == getattr(before, 'read_quality', None)

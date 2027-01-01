"""Partial lower bounds use configured working days, preserving nominal counting windows."""
import copy
import json

import pytest

from packages.contracts.schemas import DateSetInput, OperatingCalendarInput, PolicyDefinition
from packages.domain.serialization import json_default
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, type_definition, uid


@pytest.fixture
def working_data(cause_data):
    data, pid = cause_data
    data['organisation']['week_start'] = 6
    data['workspace'].update(starts_on='2026-09-27', ends_on='2026-10-04')
    data['shifts'][0].update(start='2026-10-01T08:00:00+02:00', end='2026-10-01T12:00:00+02:00')
    data['quota_context'].update(start='2026-09-01T00:00:00+02:00', end='2026-11-01T00:00:00+02:00')
    calendar_id = uid('department-working-calendar')
    calendar = OperatingCalendarInput.model_validate({'name': 'Configured department working days',
        'starts_on': '2020-01-01', 'definition': {'timezone': 'Etc/GMT-2', 'week': [
            {'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]}
            for day in (6, 0, 1, 2, 3)]}}).model_dump(mode='json')
    data['operating_calendars'][calendar_id] = {'id': calendar_id,
        'department_id': data['workspace']['department_id'], 'revision': 1, **calendar}
    data['department'] = {'id': data['workspace']['department_id'], 'operating_calendar_id': calendar_id,
                          'weekend_days': [4, 5]}
    return data, pid


@pytest.fixture(params=['outside_planned_period', 'leave'])
def partial_start(request):
    def apply(data, pid, last):
        if request.param == 'outside_planned_period':
            data['workspace']['starts_on'] = last
        else:
            data['availability'].append({'id': uid('opening-leave'), 'person_id': pid, 'kind': 'approved_leave',
                'start': data['workspace']['starts_on'] + 'T00:00:00+02:00', 'end': last + 'T00:00:00+02:00'})
        return request.param
    return apply


def add_quota(data, pid, *, scope=None, **changes):
    body = {'kind': 'block_quota', 'starts_on': '2026-09-27', 'ends_on': '2026-10-04',
            'window_alignment': 'calendar_week', 'metric': 'duties', 'comparison': 'minimum', 'amount': 6, **changes}
    definition = PolicyDefinition.model_validate({'rule': body, 'scope': {'person_id': pid, **(scope or {})},
        'severity': 'advisory' if body['comparison'] == 'target' else 'mandatory'}).model_dump(mode='json')
    row = {'id': uid('working-day-quota'), 'name': 'Constructed working-day quota',
        'department_id': data['workspace']['department_id'], 'revision': 1,
        'status': 'active', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
        'kind': 'block_quota', 'definition': definition}
    data['policies'] = [row]
    return row


def checked_row(data):
    checked = evaluate(data)
    assert checked['quota_report']['complete'], checked
    [row] = checked['quota_report']['rows']
    return checked, row


def assert_proration(data, row, *, days, full=5, amount=2, configured=6,
                     first='2026-09-27', last='2026-10-04', rounding='up', **extra):
    if data['workspace']['starts_on'] > row['starts_on'] and not data['availability']:
        if row['comparison'] == 'target':
            assert row['amount'] == configured and not row.get('proration')
            return
        assert row['amount'] == row['proration']['window']['required_now'] == configured
        assert row['proration']['working_days'] == row['proration']['full_working_days'] == full
        return
    assert row['amount'] == amount
    assert row['proration'] == {'configured_amount': configured, 'amount': amount,
        'working_days': days, 'full_working_days': full, 'starts_on': first, 'ends_on': last,
        'calendar_id': data['department']['operating_calendar_id'], 'rounding': rounding, **extra}


def test_session_basis_rejects_an_incomplete_nominal_window(working_data):
    data, pid = working_data
    add_quota(data, pid, starts_on='2026-10-01', proration_basis='countable_session_days')
    data['quota_context']['start'] = '2026-10-01T00:00:00+02:00'
    checked = evaluate(data)
    assert checked['quota_report']['complete'] is False
    assert 'QUOTA_CONTEXT_MISSING' in {finding['code'] for finding in checked['findings']}


def test_absent_line_proration_settings_keep_the_legacy_report(working_data):
    data, pid = working_data
    policy = add_quota(data, pid, starts_on='2026-10-01')
    rule = policy['definition']['rule']
    assert {'proration_weekdays', 'proration_basis'}.isdisjoint(rule)
    checked, row = checked_row(data)
    assert_proration(data, row, days=1)
    assert row['display'] == '0 of 2 (prorated: 1 of 5 days)'
    rule.update(proration_weekdays=None, proration_basis='department_days')
    explicit, _ = checked_row(data)
    assert explicit['quota_report'] == checked['quota_report']
    assert explicit['findings'] == checked['findings']


@pytest.mark.parametrize('comparison,amount', [('minimum', 3), ('target', 3), ('maximum', 6)])
def test_line_weekdays_intersect_the_calendar_and_only_prorate_lower_bounds(working_data, comparison, amount):
    data, pid = working_data
    data['availability'] = [{'id': uid('leave-on-selected-day'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    add_quota(data, pid, comparison=comparison, proration_weekdays=[0, 3, 5])
    _, row = checked_row(data)
    assert row['amount'] == amount
    if comparison == 'maximum':
        assert 'proration' not in row
    else:
        assert (row['proration']['working_days'], row['proration']['full_working_days']) == (1, 2)


def test_eligible_days_use_line_filters_and_count_each_date_once(working_data):
    data, pid = working_data
    first = data['shifts'][0]
    other_type = uid('other-eligible-type')
    data['types'][other_type] = {**data['types'][first['assignment_type_id']], 'id': other_type}
    data['shifts'] += [
        {**first, 'id': uid('same-eligible-day')},
        {**first, 'id': uid('excluded-eligible-type'), 'assignment_type_id': other_type,
         'start': '2026-09-29T08:00:00+02:00', 'end': '2026-09-29T12:00:00+02:00'},
        {**first, 'id': uid('leave-eligible-duty'),
         'start': '2026-09-30T08:00:00+02:00', 'end': '2026-09-30T12:00:00+02:00'},
    ]
    data['availability'] = [{'id': uid('away-for-eligible-duty'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-30T00:00:00+02:00', 'end': '2026-10-01T00:00:00+02:00'}]
    add_quota(data, pid, amount=5, proration_basis='eligible_duty_days',
              assignment_type_ids=[first['assignment_type_id']])
    _, row = checked_row(data)
    assert (row['proration']['working_days'], row['proration']['full_working_days'], row['amount']) == (1, 2, 3)
    assert row['display'] == '0 of 3 (prorated: 1 of 2 eligible duty days)'


def test_session_horizon_uses_the_selected_proration_weekdays(working_data):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-10-01'
    add_quota(data, pid, proration_basis='countable_session_days', proration_weekdays=[3])
    _, row = checked_row(data)
    assert row['amount'] == 6
    assert 'planned_days' not in row['proration']
    assert row['proration']['working_days'] == row['proration']['full_working_days'] == 1


@pytest.mark.parametrize('basis', ['eligible_duty_days', 'countable_session_days'])
@pytest.mark.parametrize('comparison', ['minimum', 'target', 'maximum'])
@pytest.mark.parametrize('case', ['present', 'closed', 'leave', 'partial-absent', 'partial-missing'])
def test_selected_day_without_matching_sessions(working_data, basis, comparison, case):
    from packages.domain.cp_sat import generate

    data, pid = working_data
    # The only duty is Thursday. Monday is open, Friday is closed.
    weekdays = [4] if case == 'closed' else [0]
    if case == 'leave':
        data['availability'] = [{'id': uid('selected-monday-leave'), 'person_id': pid, 'kind': 'approved_leave',
            'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    if case == 'partial-absent':
        data['workspace']['starts_on'] = '2026-10-01'
    window = {'window_alignment': 'rolling', 'ends_on': '2026-10-18'} if case == 'partial-missing' else {}
    quota = add_quota(data, pid, comparison=comparison, proration_basis=basis, proration_weekdays=weekdays,
                      scope={'weekdays': weekdays}, **window)
    checked = evaluate(data)
    result = generate(data, 5, feasibility_only=True)
    if case == 'partial-missing' and comparison != 'maximum':
        assert not checked['quota_report']['complete'] and not checked['quota_report']['rows']
        [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED']
        assert result['status'] == 'invalid_inputs'
        [issue] = [i for i in result['issues'] if i['code'] == finding['code']]
        assert issue['rule_id'] == finding['rule_id'] == quota['id']
        assert issue['detail']['reason'] == finding['detail']['reason'] == 'unprojected_duty_type'
        return

    assert checked['quota_report']['complete']
    [row] = checked['quota_report']['rows']
    expected = 6 if comparison == 'maximum' or case in ('present', 'partial-absent') else 0
    assert row['amount'] == expected
    if comparison == 'maximum':
        assert 'proration' not in row
    else:
        assert row['proration']['full_working_days'] == 0
        assert ('configured amount retained' in row['display']) == (expected == 6)
    if case in ('present', 'partial-absent') and comparison == 'minimum':
        assert row['status'] == 'below_minimum'
        assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in checked['findings'])
        assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
        return
    assert result['status'] == 'candidate_feasible', result
    [generated] = result['validation']['quota_report']['rows']
    assert generated['amount'] == expected and generated.get('proration') == row.get('proration')
    assert generated['status'] == row['status'] == ('below_target' if case in ('present', 'partial-absent') and comparison == 'target' else 'met')


@pytest.mark.parametrize('basis', ['eligible_duty_days', 'countable_session_days'])
@pytest.mark.parametrize('comparison', ['minimum', 'target'])
@pytest.mark.parametrize('partial', [False, True])
@pytest.mark.parametrize('context', ['missing', 'incomplete'])
def test_incomplete_session_context_cannot_confirm_zero(working_data, basis, comparison, partial, context):
    from packages.domain.cp_sat import generate
    from packages.domain.quotas import ProrationUnresolvedError, window_proration

    data, pid = working_data
    if partial:
        data['workspace']['starts_on'] = '2026-10-01'
    quota = add_quota(data, pid, comparison=comparison, proration_basis=basis, proration_weekdays=[0])
    if context == 'missing':
        del data['quota_context']
    else:
        data['quota_context']['complete'] = False
    with pytest.raises(ProrationUnresolvedError) as error:
        window_proration(data, quota, pid, 6, {}, [100])
    assert error.value.reason == 'incomplete_quota_context'

    # Whole-report validation rejects the source before individual rows are calculated.
    checked = evaluate(data)
    assert not checked['quota_report']['complete'] and not checked['quota_report']['rows']
    assert any(f['code'] == 'QUOTA_CONTEXT_MISSING' for f in checked['findings'])
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'invalid_inputs'
    assert any(i['code'] == 'QUOTA_CONTEXT_MISSING' for i in result['issues'])


def test_session_basis_counts_distinct_matching_days_and_the_effective_overlap(working_data):
    data, pid = working_data
    current = data['shifts'][0]
    earlier = {**current, 'id': uid('earlier-counted-duty'), 'start': '2026-09-27T08:00:00+02:00',
               'end': '2026-09-27T12:00:00+02:00'}
    repeated = {**earlier, 'id': uid('same-counted-day')}
    other_type = uid('excluded-duty-type')
    data['types'][other_type] = {**data['types'][current['assignment_type_id']], 'id': other_type}
    excluded = {**earlier, 'id': uid('excluded-duty'), 'start': '2026-09-28T08:00:00+02:00',
                'end': '2026-09-28T12:00:00+02:00', 'assignment_type_id': other_type,
                'type_snapshot': data['types'][other_type]}
    data['shifts'] += [earlier, repeated, excluded]
    add_quota(data, pid, starts_on='2026-10-01', proration_basis='countable_session_days', comparison='target',
              assignment_type_ids=[current['assignment_type_id']])
    _, row = checked_row(data)
    assert (row['amount'], row['proration']['basis'], row['proration']['working_days'],
            row['proration']['full_working_days']) == (3, 'countable_session_days', 1, 2)


def test_session_day_cache_separates_live_zero_effective_dates(working_data):
    from datetime import date
    from packages.domain.quotas import countable_session_days

    data, pid = working_data
    policy = add_quota(data, pid, proration_basis='countable_session_days')
    policy['starts_on'] = '2026-10-02'
    present = (date(2026, 10, 1),)
    first, last = date(2026, 9, 27), date(2026, 10, 4)
    cache, budget = {}, [10]
    assert countable_session_days(data, policy, pid, present, first, last, cache, budget) == (1, 1)
    assert countable_session_days(data, {**policy, '_live_zero': True}, pid, present, first, last, cache, budget) == (0, 0)


def test_session_day_person_cache_keeps_a_dated_participation_change(working_data):
    from datetime import date
    from packages.domain.quotas import countable_session_days
    from packages.domain.validation import index_person_rows

    data, pid = working_data
    [membership] = [row for row in data['memberships'] if row['person_id'] == pid]
    trainee_rank = next(rank for rank in data['categories'] if rank != membership['category_id'])
    membership['ends_on'] = '2026-10-02'
    data['memberships'].append({**membership, 'id': uid('later-proration-rank'), 'starts_on': '2026-10-02',
                                'ends_on': None, 'category_id': trainee_rank})
    type_definition(data, supervision={'capability_id': next(iter(data['capabilities'])),
                                       'trainee_category_ids': [trainee_rank], 'trainees_per_supervisor': 2})
    first_duty = data['shifts'][0]
    data['shifts'].append({**first_duty, 'id': uid('later-proration-session'),
                           'start': '2026-10-02T08:00:00+02:00', 'end': '2026-10-02T12:00:00+02:00'})
    data['_person_rows'] = index_person_rows(data)
    policy = add_quota(data, pid, proration_basis='countable_session_days', participation=['trainee'])
    present = (date(2026, 10, 1), date(2026, 10, 2))
    first, last = date(2026, 9, 27), date(2026, 10, 4)
    assert countable_session_days(data, policy, pid, present, first, last, {}, [10]) == (1, 2)


def test_session_day_matching_reuses_clinic_skill_checks_across_a_150_person_month(h):
    from collections import Counter
    from datetime import timedelta
    from packages.domain.quotas import countable_session_days
    from tests.scheduler_departments import START, clinic_skill_session_quota_department

    data, policy_id, holders, away = clinic_skill_session_quota_department(h)
    assert len(data['people']) == 150 and len(holders) == 9 and len(set(holders.values())) == 9
    report = evaluate(data, quota_only=True, explain_findings=False)['quota_report']
    assert report['complete'], report
    amounts = {row['person_id']: row['amount'] for row in report['rows'] if row['policy_id'] == policy_id}
    # Only skill holders have a coherent possible duty, so only they are quota subjects.
    assert amounts == dict.fromkeys(holders, 1)

    # Session-day reach still lets everyone through (a skill could be held at some clinic), so each person reaches the
    # duty predicate. Its answer is reused across 28 days: one check per clinic, duty type and place, not per duty.
    [policy] = [row for row in data['policies'] if row['id'] == policy_id]
    contexts = {(duty['assignment_type_id'], tuple(duty['service_ids']), duty.get('location_id'))
                for duty in data['shifts']}
    present = tuple(START + timedelta(days=n) for n in range(28))
    last, cache, budget = START + timedelta(days=28), {}, [10 ** 6]
    countable_session_days(data, policy, next(iter(holders)), present, START, last, cache, budget)
    checks, counts = Counter(), {}
    for pid in sorted(set(data['people']) - {away}):
        before = budget[0]
        counts[pid] = countable_session_days(data, policy, pid, present, START, last, cache, budget)
        checks[pid] = before - budget[0]
    others = set(checks) - set(holders)
    assert len(contexts) == 19 and len(data['shifts']) == 28 * 19
    assert {checks[pid] for pid in others} == {len(contexts)}
    assert {counts[pid] for pid in others} == {(0, 28)}
    assert {counts[pid] for pid in holders} == {(28, 28)}
    assert all(checks[pid] <= len(contexts) for pid in holders)


def session_days(data, policy, pid, duties):
    """Count session days for constructed duties and the checks spent: one per duty, then one per person match."""
    from datetime import date
    from packages.domain.quotas import countable_session_days
    from packages.domain.validation import index_person_rows

    template = data['shifts'][0]
    data['shifts'] = [{**copy.deepcopy(template), 'id': uid(f'constructed-session-{start}'), 'start': start, 'end': end,
                       **({'series_snapshot': {'definition': {'default_person_ids': usual}}} if usual else {})}
                      for start, end, usual in duties]
    data['_person_rows'] = index_person_rows(data)
    present = tuple(date(2026, 9, 27 + n) if n < 4 else date(2026, 10, n - 3) for n in range(7))
    budget = [100]
    counted = countable_session_days(data, policy, pid, present, date(2026, 9, 27), date(2026, 10, 4), {}, budget)
    return counted, 100 - budget[0]


def local_offset(data):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    offset = datetime(2026, 10, 2, tzinfo=ZoneInfo(data['organisation']['timezone'])).strftime('%z')
    return f'{offset[:3]}:{offset[3:]}'


def rank_ends_on_october_second(data, pid):
    """The person holds their first rank until local midnight starting 2 October, then a different one."""
    [membership] = [row for row in data['memberships'] if row['person_id'] == pid]
    later = next(rank for rank in data['categories'] if rank != membership['category_id'])
    membership['ends_on'] = '2026-10-02'
    data['memberships'].append({**membership, 'id': uid('rank-after-change-point'), 'starts_on': '2026-10-02',
                                'ends_on': None, 'category_id': later})
    return membership['category_id']


@pytest.mark.parametrize('second_end,expected,checks', [
    # Ends exactly at the change point: the first segment owns it, so the earlier day's answer is reused.
    ('2026-10-02T00:00:00{zone}', (2, 2), 2 + 1),
    # Spans the change point: the rank must hold throughout, so it is checked on its own and fails.
    ('2026-10-02T06:00:00{zone}', (1, 2), 2 + 2),
])
def test_session_day_duty_at_a_person_change_point(working_data, second_end, expected, checks):
    data, pid = working_data
    rank = rank_ends_on_october_second(data, pid)
    policy = add_quota(data, pid, scope={'category_ids': [rank]}, proration_basis='countable_session_days')
    zone = local_offset(data)
    duties = [('2026-09-30T08:00:00' + zone, '2026-09-30T12:00:00' + zone, None),
              ('2026-10-01T20:00:00' + zone, second_end.format(zone=zone), None)]
    assert session_days(data, policy, pid, duties) == (expected, checks)


@pytest.mark.parametrize('reads_usual,checks', [
    # No line reads usual assignees: two days that differ only in them share one person check.
    (False, 2 + 1),
    # A usual-assignee line keeps them apart, so each day gets its own person check.
    (True, 2 + 2),
])
def test_session_day_matching_keys_usual_assignees_only_when_read(working_data, reads_usual, checks):
    data, pid = working_data
    other = next(person for person in data['people'] if person != pid)
    scope = {'conditions': {'match': 'all', 'conditions': [
        {'field': 'usual_assignee_ids', 'op': 'any', 'values': [pid, other]}]}} if reads_usual else None
    policy = add_quota(data, pid, scope=scope, proration_basis='countable_session_days')
    zone = local_offset(data)
    duties = [('2026-09-30T08:00:00' + zone, '2026-09-30T12:00:00' + zone, [pid]),
              ('2026-10-01T08:00:00' + zone, '2026-10-01T12:00:00' + zone, [other])]
    assert session_days(data, policy, pid, duties) == ((2, 2), checks)


@pytest.mark.parametrize('stored', [False, True])
def test_session_basis_includes_empty_planned_publications(working_data, stored):
    data, pid = working_data
    add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling',
              proration_basis='countable_session_days')
    # The published ranges overlap each other and the draft, and can contain zero matching sessions.
    data['quota_context']['planned_publication_intervals'] = [('2026-09-30', '2026-10-07'), ('2026-10-05', '2026-10-11')]
    if stored:
        data = json.loads(json.dumps(data, default=json_default))
    _, row = checked_row(data)
    assert row['amount'] == 6 and row['proration']['window']['carryover_remaining'] == 6, row
    assert (row['proration']['planned_days'], row['proration']['window_days']) == (14, 21), row


def test_session_basis_counts_earlier_sessions_when_draft_start_overlaps_publication(working_data):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-10-01'
    current = data['shifts'][0]
    earlier_workspace = uid('overlapping-publication-workspace')
    overnight = {**current, 'id': uid('earlier-overnight-duty'), 'workspace_id': earlier_workspace,
                 'start': '2026-09-30T22:00:00+02:00', 'end': '2026-10-01T02:00:00+02:00'}
    same_day = {**overnight, 'id': uid('earlier-duty-on-draft-start'),
                'start': '2026-10-01T04:00:00+02:00', 'end': '2026-10-01T07:00:00+02:00'}
    data['shifts'] += [overnight, same_day]
    data['quota_context']['publications'] = [{'publication_id': uid('overlapping-publication'),
                                             'sequence': 1, 'workspace_id': earlier_workspace}]
    data['quota_context']['planned_publication_intervals'] = [('2026-09-27', '2026-10-02')]
    add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling', amount=18,
              proration_basis='countable_session_days')

    _, row = checked_row(data)
    proration = row['proration']
    assert (proration['planned_days'], proration['window_days']) == (7, 21)
    assert (proration['working_days'], proration['full_working_days']) == (2, 2)
    assert row['amount'] == 18


@pytest.mark.parametrize('weekdays,planned,window', [(None, 3, 21), ([0, 3], 1, 6), ([3], 1, 3)])
def test_eligible_basis_reports_planned_share_without_scaling_the_obligation(working_data, weekdays, planned, window):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-10-01'
    add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling',
              proration_basis='eligible_duty_days', proration_weekdays=weekdays)
    _, row = checked_row(data)
    assert row['amount'] == 6 and row['proration']['window']['required_now'] == 0, row
    assert (row['proration']['planned_days'], row['proration']['window_days']) == (planned, window), row


def assert_unresolved_eligible_proration(data, quota, pid):
    from packages.domain.cp_sat import generate

    checked = evaluate(data)
    assert checked['valid'] is False and checked['quota_report']['complete'] is False
    assert checked['quota_report']['rows'] == []
    [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED']
    assert (finding['rule_id'], finding['person_id']) == (quota['id'], pid)
    assert finding['message'].startswith('No eligible duty days are loaded in the planned part of this workload window')
    assert finding['start'] and finding['end']
    assert finding['detail']['reason'] in {'missing_schedule_data', 'unprojected_duty_type', 'no_eligible_days_in_slice'}
    result = generate(data, 5, feasibility_only=True)
    assert result['status'] == 'invalid_inputs', result
    [issue] = [item for item in result['issues'] if item['code'] == finding['code']]
    assert (issue['message'], issue['rule_id'], issue['person_id']) == (finding['message'], quota['id'], pid)
    assert (issue['rule'], issue['person']) == (quota['id'], pid)
    assert issue['start'] == finding['start'] and issue['end'] == finding['end']
    assert issue['detail']['reason'] == finding['detail']['reason']


def test_eligible_basis_is_unresolved_without_eligible_days_in_a_partly_planned_window(working_data):
    data, pid = working_data
    quota = add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling',
                     proration_basis='eligible_duty_days', proration_weekdays=[0])
    assert_unresolved_eligible_proration(data, quota, pid)


def test_eligible_day_zero_requires_the_complete_mixed_scope(working_data):
    data, pid = working_data
    other_person = next(person for person in data['people'] if person != pid)
    other_type = uid('other-mixed-scope-duty-type')
    data['types'][other_type] = {**data['types'][data['shifts'][0]['assignment_type_id']], 'id': other_type}
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] != pid]
    scope = {'conditions': {'match': 'any', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': [other_person]},
        {'field': 'assignment_type_ids', 'op': 'any', 'values': [other_type]},
    ]}}
    quota = add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling',
                      proration_basis='eligible_duty_days', scope=scope)
    assert_unresolved_eligible_proration(data, quota, pid)


def test_eligible_day_zero_requires_the_rank_at_duty_time(working_data):
    data, pid = working_data
    [membership] = [row for row in data['memberships'] if row['person_id'] == pid]
    next_rank = next(rank for rank in data['categories'] if rank != membership['category_id'])
    membership['ends_on'] = '2026-10-02'
    data['memberships'].append({**membership, 'id': uid('later-quota-rank'), 'category_id': next_rank,
                                'starts_on': '2026-10-02', 'ends_on': None})
    quota = add_quota(data, pid, ends_on='2026-10-18', window_alignment='rolling',
                      proration_basis='eligible_duty_days', scope={'category_id': next_rank})
    assert_unresolved_eligible_proration(data, quota, pid)


def test_eligible_day_zero_requires_overnight_credit_inside_the_effective_window(working_data):
    data, pid = working_data
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] != pid]
    data['workspace']['ends_on'] = '2026-10-03'
    data['shifts'][0].update(start='2026-10-01T22:00:00+02:00', end='2026-10-02T02:00:00+02:00')
    quota = add_quota(data, pid, ends_on='2026-10-02', proration_basis='eligible_duty_days',
                      metric='weekends', weekend_start=4, weekend_days=2)
    assert_unresolved_eligible_proration(data, quota, pid)


@pytest.mark.parametrize('boundary', ['workspace', 'rule', 'policy'])
@pytest.mark.parametrize('edge', ['start', 'end'])
@pytest.mark.parametrize('matching_duty', [False, True], ids=['no-match', 'ineligible-match'])
def test_nominal_eligible_day_cannot_establish_an_effective_zero(working_data, boundary, edge, matching_duty):
    from packages.domain.cp_sat import generate

    data, pid = working_data
    [inside] = data['shifts']
    type_id = inside['assignment_type_id']
    outside_day, cutoff = ('2026-09-28', '2026-10-01') if edge == 'start' else ('2026-10-02', '2026-10-02')
    outside = {**inside, 'id': uid('nominal-eligible-duty'),
               'start': f'{outside_day}T08:00:00+02:00', 'end': f'{outside_day}T12:00:00+02:00'}
    data['shifts'].append(outside)
    data['workspace']['ends_on'] = '2026-10-03'
    if boundary == 'workspace':
        outside['workspace_id'] = uid('nominal-publication-workspace')
        data['quota_context']['publications'] = [{'publication_id': uid('nominal-publication'), 'sequence': 1,
                                                'workspace_id': outside['workspace_id']}]
        publication = ('2026-09-27', cutoff) if edge == 'start' else (cutoff, '2026-10-04')
        data['quota_context']['planned_publication_intervals'] = [publication]
    else:
        data['focus_ids'].append(outside['id'])
    alignment, end = ('rolling', '2026-10-18') if boundary == 'workspace' else ('calendar_week', '2026-10-04')
    quota = add_quota(data, pid, ends_on=end, window_alignment=alignment, proration_basis='eligible_duty_days',
                      assignment_type_ids=[type_id])
    bound = {'workspace': data['workspace'], 'rule': quota['definition']['rule'], 'policy': quota}[boundary]
    date_field = 'starts_on' if edge == 'start' else 'ends_on'
    bound[date_field] = cutoff
    if matching_duty:
        eligibility_field = 'ends_on' if edge == 'start' else 'starts_on'
        for item in data['eligibilities']:
            if item['person_id'] == pid:
                item[eligibility_field] = cutoff
    else:
        other_type = {**data['types'][type_id], 'id': uid('unrelated-in-slice-duty-type')}
        data['types'][other_type['id']] = other_type
        inside.update(assignment_type_id=other_type['id'], type_snapshot=other_type)

    before = copy.deepcopy(data)
    published = boundary == 'workspace'
    if published or matching_duty:
        checked, row = checked_row(data)
        amount = (3 if matching_duty else 6) if published else 0
        assert (row['amount'], row['status'], row['severity']) == (amount, 'met', 'mandatory')
        detail = row['proration']
        assert (detail['working_days'], detail['full_working_days']) == (int(published), 2 if published and matching_duty else 1)
        if published:
            assert detail['window']['remaining_tail_capacity'] is None and detail['window']['required_now'] == 0
        assert not any(f['rule_id'] == quota['id'] for f in checked['findings'])
        result = generate(data, 5, feasibility_only=True)
        assert result['status'] == 'candidate_feasible', result
        [generated] = result['validation']['quota_report']['rows']
        assert generated['amount'] == amount and generated['proration'] == row['proration']
    else:
        assert_unresolved_eligible_proration(data, quota, pid)
    assert data == before


@pytest.mark.parametrize('excluded_by', ['empty', 'assignment_type', 'workspace', 'rule', 'policy'])
def test_eligible_day_zero_requires_a_matching_duty_in_the_effective_window(working_data, excluded_by):
    from packages.domain.quotas import window_proration

    data, pid = working_data
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] != pid]
    first, last = '2026-09-27', '2026-10-18'
    day_after_duty = '2026-10-02'
    quota = add_quota(data, pid, starts_on=day_after_duty if excluded_by == 'rule' else first,
                      ends_on=last, window_alignment='rolling', proration_basis='eligible_duty_days')
    quota['_quota_full_window'] = first, last
    if excluded_by == 'empty':
        data['shifts'] = []
    elif excluded_by == 'assignment_type':
        quota['definition']['rule']['assignment_type_ids'] = [uid('different-duty-type')]
    elif excluded_by == 'workspace':
        data['workspace']['starts_on'] = day_after_duty
    elif excluded_by == 'policy':
        quota['starts_on'] = day_after_duty
    with pytest.raises(ValueError, match='No eligible duty days are loaded in the planned part'):
        window_proration(data, quota, pid, 6, {}, [100])


@pytest.mark.parametrize('first,last,days,amount', [
    ('2026-10-01', '2026-10-04', 1, 2), ('2026-09-27', '2026-10-01', 4, 5)])
def test_partial_rule_week_uses_full_department_week_and_rounds_up(working_data, first, last, days, amount):
    data, pid = working_data
    add_quota(data, pid, starts_on=first, ends_on=last)
    _, row = checked_row(data)
    assert (row['starts_on'], row['ends_on']) == (first, last)
    assert_proration(data, row, days=days, amount=amount)


def test_rota_boundary_preserves_the_complete_week(working_data):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-10-01'
    add_quota(data, pid)
    before = copy.deepcopy(data)
    _, row = checked_row(data)
    assert data == before
    assert_proration(data, row, days=5, amount=6)
    assert row['status'] == 'below_minimum'


@pytest.mark.parametrize('dimension', ['membership', 'programme', 'rotation', 'external_rotation'])
def test_person_scope_dates_select_applicable_working_days(working_data, dimension):
    data, pid = working_data
    scope = {}
    if dimension == 'membership':
        for membership in data['memberships']:
            if membership['person_id'] == pid:
                membership['starts_on'] = '2026-10-01'
    elif dimension == 'programme':
        programme_id = uid('working-programme')
        data['programmes'][programme_id] = {'id': programme_id, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['programme_memberships'] = [{'id': uid('working-programme-membership'), 'person_id': pid,
            'programme_id': programme_id, 'starts_on': '2026-10-01', 'ends_on': '2026-10-04'}]
        scope['programme_id'] = programme_id
    else:
        rotation_type, cohort_id = uid('working-rotation-type'), uid('working-cohort')
        data['rotation_types'][rotation_type] = {'id': rotation_type, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['cohorts'][cohort_id] = {'id': cohort_id, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['rotations'] = [{'id': uid('working-rotation'), 'person_id': pid, 'cohort_id': cohort_id,
            'rotation_type_id': rotation_type, 'department_id': data['workspace']['department_id'],
            'service_id': data['shifts'][0]['service_ids'][0],
            'starts_on': '2026-09-27' if dimension == 'external_rotation' else '2026-10-01',
            'ends_on': '2026-10-01' if dimension == 'external_rotation' else '2026-10-04',
            'department_available': dimension != 'external_rotation'}]
        if dimension == 'rotation':
            scope['rotation_type_id'] = rotation_type
    add_quota(data, pid, scope=scope)
    _, row = checked_row(data)
    assert_proration(data, row, days=1)


@pytest.mark.parametrize('metric,comparison,amount', [('duties', 'minimum', 6),
    ('duties', 'target', 2.5), ('session_units', 'target', 1.25), ('scheduled_hours', 'minimum', 1.25)])
@pytest.mark.parametrize('selected_calendar', [True, False])
def test_full_windows_preserve_exact_configured_amount_without_requiring_calendar(working_data, metric, comparison, amount, selected_calendar):
    data, pid = working_data
    if not selected_calendar:
        data['department']['operating_calendar_id'] = None
    add_quota(data, pid, metric=metric, comparison=comparison, amount=amount)
    _, row = checked_row(data)
    assert row['amount'] == amount and not row.get('proration')


@pytest.mark.parametrize('comparison,metric,amount,expected', [('minimum', 'duties', 6, 2),
    ('target', 'duties', 6, 2), ('target', 'session_units', 1.25, 0.25), ('minimum', 'scheduled_hours', 1.25, 0.25)])
@pytest.mark.parametrize('selected_calendar', [True, False])
def test_partial_validity_rounds_in_the_metric_unit(working_data, comparison, metric, amount, expected, selected_calendar):
    data, pid = working_data
    if not selected_calendar:
        data['department']['operating_calendar_id'] = None
    if metric == 'session_units':
        type_definition(data, session_units=0.25)
    add_quota(data, pid, starts_on='2026-10-01', comparison=comparison, metric=metric, amount=amount)
    _, row = checked_row(data)
    assert_proration(data, row, days=1, configured=amount, amount=expected,
                     rounding={'duties': 'up', 'session_units': 'down', 'scheduled_hours': 'nearest'}[metric],
                     **({'session_unit_quantum': 0.25} if metric == 'session_units' else {}))


@pytest.mark.parametrize('weekend,days,full,amount', [([4, 5], 1, 5, 2), ([5, 6], 2, 5, 3),
    ([], 3, 7, 3), ([0, 1, 2, 3, 4, 5], 0, 1, 0)])
def test_unselected_calendar_uses_department_weekends_without_inference(working_data, weekend, days, full, amount, partial_start):
    data, pid = working_data
    data['department'].update(operating_calendar_id=None, weekend_days=weekend)
    # Other calendars and generic date sets are not department holiday selections.
    data['date_sets'][uid('unselected-holidays')] = {'id': uid('unselected-holidays'), 'name': 'Public holidays',
        'active': True, 'entries': [{'id': uid('unselected-holiday'), 'name': 'Synthetic unselected holiday', 'first_day': '2026-10-01',
                                    'last_day': '2026-10-03', 'repeat': 'none'}]}
    partial_start(data, pid, '2026-10-01')
    add_quota(data, pid)
    _, row = checked_row(data)
    assert_proration(data, row, days=days, full=full, amount=amount)


def test_selected_calendar_overrides_different_department_weekends(working_data, partial_start):
    data, pid = working_data
    data['department']['weekend_days'] = [5, 6]
    partial_start(data, pid, '2026-10-01')
    add_quota(data, pid)
    _, row = checked_row(data)
    assert_proration(data, row, days=1)


@pytest.mark.parametrize('legacy_partial_flag', [False, True])
def test_maximum_is_never_scaled_for_partial_windows(working_data, legacy_partial_flag):
    data, pid = working_data
    data['department']['operating_calendar_id'] = None
    data['availability'] = [{'id': uid('maximum-leave'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-27T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    add_quota(data, pid, starts_on='2026-10-01', comparison='maximum', window_alignment='fixed',
              window_days=7, window_anchor_on='2026-09-27', prorate_partial_windows=legacy_partial_flag)
    _, row = checked_row(data)
    assert row['amount'] == 6 and not row.get('proration')


@pytest.mark.parametrize('source,full,amount', [('override', 4, 3), ('date_set', 4, 3), ('reopened', 5, 2), ('unreferenced', 5, 2)])
def test_only_configured_holiday_closures_change_working_days(working_data, source, full, amount):
    data, pid = working_data
    calendar = data['operating_calendars'][data['department']['operating_calendar_id']]['definition']
    holiday_id = uid('working-holiday')
    holiday = DateSetInput(name='Public holidays', entries=[{'id': uid('holiday-entry'),
        'name': 'Synthetic holiday', 'first_day': '2026-09-28', 'last_day': '2026-09-28'}]).model_dump(mode='json')
    data['date_sets'][holiday_id] = {'id': holiday_id, **holiday}
    if source == 'override':
        calendar['overrides'] = [{'on': '2026-09-28', 'windows': []}]
    elif source != 'unreferenced':
        calendar['date_set_rules'] = [{'date_set_id': holiday_id, 'windows': []}]
    if source == 'reopened':
        calendar['overrides'] = [{'on': '2026-09-28', 'windows': [{'start_time': '10:00', 'end_time': '11:00'}]}]
    add_quota(data, pid, starts_on='2026-09-30', amount=5)
    _, row = checked_row(data)
    assert_proration(data, row, days=2, full=full, configured=5, amount=amount)


@pytest.mark.parametrize('kind', ['approved_leave', 'recorded_leave', 'actual_absence'])
def test_validator_away_kinds_prorate_partial_window_minimum_and_finding(working_data, kind):
    data, pid = working_data
    data['availability'] = [{'id': uid('working-' + kind), 'person_id': pid, 'kind': kind,
        'start': '2026-09-27T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    add_quota(data, pid, starts_on='2026-09-27')
    checked, row = checked_row(data)
    assert_proration(data, row, days=3, amount=4)
    assert row['display'] == '0 of 4 (prorated: 3 of 5 days)'
    finding = next(f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM')
    assert finding['detail']['display'] == row['display']


def test_full_window_off_duty_prorates_mandatory_minimum_to_zero_for_schedulers(working_data):
    from packages.domain import cp_sat

    data, pid = working_data
    data['availability'] = [{'id': uid('working-off-duty'), 'person_id': pid, 'kind': 'off_duty',
        'counts_as_unavailable': True, 'start': '2026-09-27T00:00:00+02:00', 'end': '2026-10-04T00:00:00+02:00'}]
    type_definition(data, requirements=[])
    add_quota(data, pid)
    checked, row = checked_row(data)
    assert row['amount'] == 0 and row['status'] == 'met'
    assert (row['proration']['working_days'], row['proration']['full_working_days']) == (0, 5)
    assert not any(f['code'] == 'QUOTA_BELOW_MINIMUM' for f in checked['findings'])
    result = cp_sat.generate(data, time_budget_seconds=10)
    assert result['status'] == 'candidate_feasible', result
    [solver_row] = result['validation']['quota_report']['rows']
    assert solver_row['amount'] == 0 and solver_row['status'] == 'met'


@pytest.mark.parametrize('partial', [False, True])
def test_duty_weekdays_and_clocks_do_not_reduce_person_time_in_scope(working_data, partial):
    data, pid = working_data
    if partial:
        data['workspace']['starts_on'] = '2026-10-01'
    add_quota(data, pid, scope={'weekdays': [3], 'start_time': '08:00', 'end_time': '12:00'})
    _, row = checked_row(data)
    # The part holds the week's only Thursday, so it owes all of the week's Thursday duties.
    assert row['amount'] == 6
    assert row['proration']['window']['required_now'] == 6 if partial else not row.get('proration')


def test_policy_validity_shortens_scope_without_restarting_the_week(working_data):
    data, pid = working_data
    policy = add_quota(data, pid)
    policy['starts_on'] = '2026-10-01'
    _, row = checked_row(data)
    assert_proration(data, row, days=1)


def test_opportunity_cache_keeps_separate_policy_validity_and_prefills(working_data):
    data, pid = working_data
    data['shifts'][0].update(start='2026-09-27T08:00:00+02:00', end='2026-09-27T12:00:00+02:00')
    first = add_quota(data, pid, amount=1)
    second = copy.deepcopy(first)
    second.update(id=uid('later-validity-quota'), starts_on='2026-10-01')
    data['policies'] = [first, second]
    checked = evaluate(data)
    findings = {row['rule_id']: row for row in checked['findings'] if row['code'] == 'QUOTA_BELOW_MINIMUM'}
    assert findings[first['id']]['cause']['sessions_found'] == 1
    # The only candidate duty is before this rule becomes effective.
    assert findings[second['id']]['cause']['sessions_found'] == 0
    hint = findings[second['id']]['fix_hints'][0]
    assert hint['prefill']['starts_on'] == '2026-10-01' and hint['prefill']['shift_ids'] == []


def test_closing_weekend_does_not_erase_the_weekly_minimum(working_data):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-10-02', ends_on='2026-10-04')
    data['shifts'], data['focus_ids'] = [], []
    add_quota(data, pid)
    checked, row = checked_row(data)
    assert (row['amount'], row['status']) == (6, 'below_minimum')
    assert row['proration']['window']['shortfall'] == 6
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' and f['severity'] == 'error' for f in checked['findings'])


def test_no_sessions_cause_retains_partial_window_proration(working_data, partial_start):
    data, pid = working_data
    partial_start(data, pid, '2026-10-01')
    data['shifts'], data['focus_ids'] = [], []
    add_quota(data, pid)
    checked, row = checked_row(data)
    assert_proration(data, row, days=1)
    finding = next(f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM')
    assert finding['cause']['code'] == ('partial_window' if data['availability'] else 'no_candidate_sessions')
    assert finding['cause']['required'] == row['amount'] and finding['cause']['sessions_found'] == 0
    assert finding['cause']['proration'] == row['proration']
    assert [hint['action'] for hint in finding['fix_hints']] == ['add_sessions']
    prefill = finding['fix_hints'][0]['prefill']
    assert prefill['starts_on'] == data['workspace']['starts_on']
    assert prefill['ends_on'] == data['workspace']['ends_on']


@pytest.mark.parametrize('missing', ['department', 'weekend_days'])
def test_historical_snapshot_without_weekends_uses_default_working_days(working_data, missing):
    data, pid = working_data
    data['department']['operating_calendar_id'] = None
    add_quota(data, pid, starts_on='2026-10-01')
    if missing == 'department':
        data.pop('department')
    else:
        data['department'].pop('weekend_days')
    _, row = checked_row(data)
    # Older snapshots lack the new selection fields and retain the department's default Friday/Saturday weekend.
    assert row['amount'] == 2 and row['proration']['working_days'] == 1
    assert row['proration']['full_working_days'] == 5 and row['proration']['calendar_id'] is None


@pytest.mark.parametrize('problem', ['invalid_weekends', 'missing_calendar',
                                     'inactive_calendar', 'foreign_calendar', 'zero_days', 'calendar_error'])
def test_partial_proration_fails_closed_when_working_days_cannot_be_resolved(working_data, problem):
    data, pid = working_data
    add_quota(data, pid, starts_on='2026-10-01')
    if problem == 'invalid_weekends':
        data['department'].update(operating_calendar_id=None, weekend_days=[7])
    elif problem == 'missing_calendar':
        data['department']['operating_calendar_id'] = uid('missing-calendar')
    elif problem == 'zero_days':
        data['operating_calendars'][data['department']['operating_calendar_id']]['definition']['week'] = []
    elif problem in {'inactive_calendar', 'foreign_calendar'}:
        calendar = data['operating_calendars'][data['department']['operating_calendar_id']]
        calendar.update({'active': False} if problem == 'inactive_calendar' else {'department_id': uid('foreign')})
    else:
        data['workspace'].update(starts_on='2080-10-01', ends_on='2080-10-04')
        data['quota_context'].update(start='2080-09-01T00:00:00+02:00', end='2080-11-01T00:00:00+02:00')
        add_quota(data, pid, starts_on='2080-10-01', ends_on='2080-10-04')
        holiday_id = uid('unresolved-hijri-holiday')
        data['date_sets'][holiday_id] = {'id': holiday_id, 'name': 'Configured Hijri holidays', 'active': True,
            'entries': [{'id': uid('hijri-entry'), 'name': 'Holiday', 'repeat': 'yearly_hijri',
                         'first_day': '1447-10-01', 'last_day': '1447-10-04'}]}
        data['operating_calendars'][data['department']['operating_calendar_id']]['definition']['date_set_rules'] = [
            {'date_set_id': holiday_id, 'windows': []}]
        data['shifts'], data['focus_ids'] = [], []
    checked = evaluate(data)
    assert not checked['quota_report']['complete']
    assert not checked['valid']
    assert any(f['code'] == 'QUOTA_PRORATION_UNRESOLVED' for f in checked['findings'])


@pytest.mark.parametrize('alignment', ['calendar_week', 'fixed'])
def test_repeating_windows_keep_phase_and_never_scale_twice(working_data, alignment):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-10-01', ends_on='2026-10-11')
    options = {'window_days': 7, 'window_anchor_on': '2026-09-27', 'prorate_partial_windows': True} if alignment == 'fixed' else {}
    add_quota(data, pid, starts_on='2026-10-01', ends_on='2026-10-18', repeat=True,
              window_alignment=alignment, **options)
    checked = evaluate(data)
    assert checked['quota_report']['complete']
    rows = checked['quota_report']['rows']
    assert len(rows) == 2
    partial = next(row for row in rows if row['starts_on'] == '2026-10-01')
    full = next(row for row in rows if row['starts_on'] == '2026-10-04')
    assert_proration(data, partial, days=1)
    assert full['amount'] == 6 and not full.get('proration')


def test_calendar_month_proration_retains_the_complete_month(working_data):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-10-01', ends_on='2026-11-01')
    add_quota(data, pid, starts_on='2026-10-29', ends_on='2026-11-01', window_alignment='calendar_month')
    _, row = checked_row(data)
    assert_proration(data, row, days=1, full=21, amount=1, first='2026-10-01', last='2026-11-01')


def test_catalogue_validity_clipping_keeps_original_counting_window(working_data):
    from .test_rule_lines import line, person, rule

    data, pid = working_data
    data['policies'] = [rule('duties_per_week', line(who=person(pid), starts_on='2026-10-01',
        ends_on='2026-10-04', numbers={'min': {'value': 6, 'level': 'mandatory'}}),
        settings={'block_quota': {'starts_on': '2026-09-27', 'ends_on': '2026-10-04',
                                  'window_alignment': 'calendar_week'}},
        department_id=data['workspace']['department_id'])]
    _, row = checked_row(data)
    assert (row['starts_on'], row['ends_on']) == ('2026-10-01', '2026-10-04')
    assert_proration(data, row, days=1)


def test_partial_block_cannot_be_grouped_with_a_week_having_a_different_denominator(working_data):
    from packages.domain.rule_groups import plan

    data, pid = working_data
    weekly = add_quota(data, pid, starts_on='2026-10-01')
    weekly.update(owner='Synthetic owner', source='Constructed grouping regression')
    block = copy.deepcopy(weekly)
    block.update(id=uid('explicit-partial-block'))
    block['definition']['rule']['window_alignment'] = 'rolling'
    data['policies'] = [weekly, block]
    checked = evaluate(data)
    assert checked['quota_report']['complete']
    assert {row['policy_id']: row['amount'] for row in checked['quota_report']['rows']} == {
        weekly['id']: 2, block['id']: 6}
    groups = plan(data['policies'], week_start=6)
    assert not any(set(group['rule_ids']) == {weekly['id'], block['id']} for group in groups)


def test_full_explicit_rate_target_keeps_existing_calendar_day_calculation(working_data):
    data, pid = working_data
    add_quota(data, pid, comparison='target', window_alignment='rolling',
              prorate_department_days=True, reference_days=28, rounding='nearest')
    _, row = checked_row(data)
    assert row['amount'] == 2 and not row.get('proration')
    assert row['target_calculation']['department_days'] == 7
    assert row['target_calculation']['unrounded_amount'] == 1.5
    assert row['target_calculation']['calculated_amount'] == 2


@pytest.mark.parametrize('selected_calendar', [True, False])
def test_round_down_rate_target_still_rounds_its_partial_working_day_share_up(working_data, selected_calendar, partial_start):
    data, pid = working_data
    if not selected_calendar:
        data['department']['operating_calendar_id'] = None
    add_quota(data, pid, comparison='target', window_alignment='rolling',
              prorate_department_days=True, reference_days=28, rounding='down')
    _, full = checked_row(data)
    assert full['amount'] == 1 and not full.get('proration')  # floor(6 * 7/28)
    partial_start(data, pid, '2026-10-01')
    _, partial = checked_row(data)
    assert_proration(data, partial, days=1, configured=1, amount=1)  # ceil(1 * 1/5)
    assert partial['target_calculation'] == full['target_calculation']
    assert partial['target_calculation']['rounding'] == 'down'


@pytest.mark.parametrize('override,expected', [(None, 2), (4, 4)])
def test_explicit_rate_target_scales_full_window_once_and_preserves_override(working_data, override, expected):
    data, pid = working_data
    for membership in data['memberships']:
        if membership['person_id'] == pid:
            membership['starts_on'] = '2026-10-01'
    row = add_quota(data, pid, comparison='target', window_alignment='rolling',
                    prorate_department_days=True, reference_days=7, rounding='nearest')
    if override is not None:
        _, target = checked_row(data)
        data['workspace']['target_overrides'] = [{'policy_id': row['id'], 'policy_revision': row['revision'],
            'person_id': pid, 'amount': override, 'reason': 'Existing approved target adjustment',
            'rule_fingerprints': [target['target_calculation']['rule_fingerprint']]}]
    _, report_row = checked_row(data)
    assert report_row['amount'] == expected
    assert report_row['target_calculation']['department_days'] == 7
    assert report_row['target_calculation']['calculated_amount'] == 6
    if override is None:
        assert_proration(data, report_row, days=1)
    else:
        assert report_row['target_calculation']['override_amount'] == override


@pytest.mark.parametrize('selected_calendar', [True, False])
def test_rule_preview_and_report_display_use_the_same_proration(working_data, selected_calendar, partial_start):
    from packages.domain.quotas import project_report
    from packages.domain.rule_map import reach
    from packages.domain.time import aware

    data, pid = working_data
    if not selected_calendar:
        data['department']['operating_calendar_id'] = None
    partial_start(data, pid, '2026-10-01')
    policy = add_quota(data, pid)
    checked, report_row = checked_row(data)
    expected = '0 of 2 (prorated: 1 of 5 days)' if data['availability'] else '0 of 6 (6 required now)'
    assert report_row['display'] == expected
    [displayed] = project_report(checked['quota_report'], pid)['rows']
    assert displayed['display'] == expected and displayed['proration'] == report_row['proration']
    details = reach(data, data['policies'], aware('2026-10-01T00:00:00+02:00'),
                    aware('2026-10-04T00:00:00+02:00'), details=True)['details'][policy['id']]
    [line] = details['lines']
    [person] = line['people']
    [count] = person['counts']
    assert person['person_id'] == pid
    assert (count['amount'], count['actual'], count['display']) == (2 if data['availability'] else 6, 0, expected)
    assert count['proration'] == report_row['proration']


@pytest.mark.parametrize('engine', ['greedy', 'cp_sat'])
@pytest.mark.parametrize('selected_calendar', [True, False])
def test_both_schedulers_use_the_shared_prorated_row_amount(working_data, engine, selected_calendar):
    from packages.domain import cp_sat, generation

    data, pid = working_data
    if not selected_calendar:
        data['department']['operating_calendar_id'] = None
    data['availability'] = [{'id': uid('scheduler-leave'), 'person_id': pid, 'kind': 'approved_leave',
        'start': '2026-09-27T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    type_definition(data, requirements=[])
    first = data['shifts'][0]
    second = copy.deepcopy(first)
    second.update(id=uid('afternoon-proration-duty'), start='2026-10-01T13:00:00+02:00', end='2026-10-01T17:00:00+02:00')
    data['shifts'].append(second)
    data['focus_ids'].append(second['id'])
    for index, (start, end) in enumerate((('17:00', '19:00'), ('19:00', '21:00'))):
        extra = copy.deepcopy(first)
        extra.update(id=uid(f'extra-proration-duty-{index}'), start=f'2026-10-01T{start}:00+02:00',
                     end=f'2026-10-01T{end}:00+02:00')
        data['shifts'].append(extra)
        data['focus_ids'].append(extra['id'])
    add_quota(data, pid)
    result = (generation if engine == 'greedy' else cp_sat).generate(data, time_budget_seconds=10)
    assert result['status'] == 'candidate_feasible', result
    [row] = result['validation']['quota_report']['rows']
    assert row['amount'] == 4 and row['actual'] == 4 and row['status'] == 'met'
    assert len(result['additions']) == 4


def cairo_april(data, pid, start_time, partial_start):
    """Half of April 2027 in a department open every day. Cairo's clocks skip 00:00 to 01:00 on 30 April."""
    data['organisation']['timezone'] = 'Africa/Cairo'
    data['workspace'].update(starts_on='2027-04-01', ends_on='2027-05-01')
    partial_start(data, pid, '2027-04-16')
    data['shifts'][0].update(start='2027-04-20T08:00:00+02:00', end='2027-04-20T12:00:00+02:00')
    data['quota_context'].update(start='2027-03-01T00:00:00Z', end='2027-06-01T00:00:00Z')
    calendar = data['operating_calendars'][data['department']['operating_calendar_id']]
    calendar['definition'].update(timezone='Africa/Cairo', week=[
        {'weekday': day, 'windows': [{'start_time': start_time, 'end_time': '24:00'}]} for day in range(7)])
    return add_quota(data, pid, starts_on='2027-04-01', ends_on='2027-05-01', window_alignment='calendar_month', amount=10)


def test_opening_all_day_prorates_the_month_whose_clocks_skip_midnight(working_data, partial_start):
    data, pid = working_data
    cairo_april(data, pid, '00:00', partial_start)
    _, row = checked_row(data)
    assert_proration(data, row, days=15, full=30, amount=5, configured=10, first='2027-04-01', last='2027-05-01')


def test_opening_at_a_skipped_time_keeps_the_month_unresolved(working_data, partial_start):
    data, pid = working_data
    quota = cairo_april(data, pid, '00:30', partial_start)
    checked = evaluate(data)
    assert checked['valid'] is False and checked['quota_report']['complete'] is False
    [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED']
    assert (finding['rule_id'], finding['person_id']) == (quota['id'], pid)


def test_nominal_staff_quota_selector_is_not_poisoned_by_a_trainee_subject(working_data):
    from packages.domain.quotas import period_bounds, quota_opportunity

    data, _ = working_data
    dept = data['workspace']['department_id']
    members = sorted({m['person_id'] for m in data['memberships'] if m['department_id'] == dept})
    # Put the trainee first in sorted order so they populate the shared countable_session_days cache first.
    trainee, staff = members[0], members[1]
    rank = uid('nominal-trainee-rank')
    skill = uid('nominal-supervisor-skill')
    data['categories'][rank] = {'id': rank, 'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01', 'ends_on': None}
    data['capabilities'][skill] = {'id': skill, 'name': 'Synthetic supervisor skill', 'starts_on': '2020-01-01', 'ends_on': None}
    data['memberships'].append({
        'id': uid('nominal-trainee-membership'), 'person_id': trainee, 'department_id': dept,
        'category_id': rank, 'starts_on': '2020-01-01', 'ends_on': None})
    type_definition(data, supervision={'trainee_category_ids': [rank], 'capability_id': skill, 'trainees_per_supervisor': None})
    policy = add_quota(data, None, scope={}, ends_on='2026-10-18', window_alignment='rolling',
                       participation=['staff'], proration_basis='countable_session_days')
    a, b = period_bounds(policy, data['organisation']['timezone'])
    shift = data['shifts'][0]
    # Nominal session selection (pid=None) must not read the first subject's trainee rank.
    assert quota_opportunity(data, policy, None, shift, a, b, subject=trainee, nominal=True) is not None
    rows = {row['person_id']: row for row in evaluate(data)['quota_report']['rows']}
    assert rows[staff]['proration']['working_days'] == 1 and rows[staff]['proration']['full_working_days'] == 1


def test_shared_offers_cache_reads_todays_role_on_duty_without_cross_person_poisoning(working_data):
    from packages.domain.quotas import period_bounds, quota_opportunity

    data, bob = working_data
    alice = next(person for person in data['people'] if person != bob)
    rank = uid('today-trainee-rank')
    skill = uid('today-supervisor-skill')
    data['categories'][rank] = {'id': rank, 'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01', 'ends_on': None}
    data['capabilities'][skill] = {'id': skill, 'name': 'Synthetic supervisor skill', 'starts_on': '2020-01-01', 'ends_on': None}
    type_definition(data, supervision={'trainee_category_ids': [rank], 'capability_id': skill, 'trainees_per_supervisor': None})
    # In frozen draft lists Alice is staff (no trainee rank); in today's safety lists Alice is a trainee and Bob is staff.
    today_memberships = [*data['memberships'], {
        'id': uid('today-alice-trainee'), 'person_id': alice, 'department_id': data['workspace']['department_id'],
        'category_id': rank, 'starts_on': '2020-01-01', 'ends_on': None}]
    data['_current_safety_scope_inputs'] = {'memberships': today_memberships}
    policy = add_quota(data, None, scope={}, participation=['staff'])
    policy['definition']['scope']['_current_safety_scope'] = True
    a, b = period_bounds(policy, data['organisation']['timezone'])
    shift = data['shifts'][0]
    offers = {}
    assert quota_opportunity(data, policy, alice, shift, a, b, subject=alice, offers=offers) is None
    assert quota_opportunity(data, policy, bob, shift, a, b, subject=bob, offers=offers) is not None
    # Reverse: Alice was trainee in frozen lists, became staff in today's lists — must earn staff credit under offers and direct path.
    data2 = copy.deepcopy(data)
    data2['memberships'] = today_memberships
    data2['_current_safety_scope_inputs'] = {'memberships': data['memberships']}
    policy2 = data2['policies'][-1]
    assert quota_opportunity(data2, policy2, alice, data2['shifts'][0], a, b, subject=alice, offers={}) is not None
    assert quota_opportunity(data2, policy2, alice, data2['shifts'][0], a, b, subject=alice) is not None

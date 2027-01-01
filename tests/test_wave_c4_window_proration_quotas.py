"""Accounting periods survive planning boundaries. All records are in-memory and synthetic."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, OperatingCalendarInput, QuotaProration
from packages.domain.quotas import (
    MAX_SUBJECT_CONTEXTS, METRIC_VERSION, accounting_window_proration, applicable_policies,
    required_quota_amount, window_proration,
)
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import policy, snapshot, uid

FIRST = date(2027, 1, 31)  # Sunday
EAGER = 'eager_proportional_pacing'
CARRY = 'open_window_carryover'


def on(offset):
    return str(FIRST + timedelta(days=offset))


def rota(*, days=7, planned=3, duties=(), placed=(), leave=(), **settings):
    data = snapshot({'first': on(0), 'zone': 'Etc/UTC', 'people': 1, 'rules': [], 'leave': leave,
                     'cover': {'day': [0, 1], 'late': [0, 1]}, 'duties': [(d, 'day') for d in duties],
                     'placed': [(n, 0) for n in placed]})
    data['department']['weekend_days'] = [4, 5]
    data['organisation']['week_start'] = 6
    data['workspace']['ends_on'] = on(planned)
    data['quota_context'] = {'start': on(-31) + 'T00:00:00Z', 'end': on(60) + 'T00:00:00Z',
                             'complete': True, 'publications': []}
    data['policies'] = [policy('quota', {
        'kind': 'block_quota', 'starts_on': on(0), 'ends_on': on(days),
        'window_alignment': 'calendar_week', 'comparison': 'minimum', 'amount': 4, 'metric': 'duties',
        **settings}, severity='advisory' if settings.get('comparison') == 'target' else 'mandatory')]
    return data


def report(data):
    before = deepcopy(data)
    [item] = applicable_policies(data)
    rule = item['definition']['rule']
    earned = sum(len(duty['participants']) for duty in data['shifts'])
    amount, detail = accounting_window_proration(data, item, uid('p0'), rule['amount'], {}, [MAX_SUBJECT_CONTEXTS], earned=earned)
    assert data == before
    if detail is not None:
        QuotaProration.model_validate(detail)
    return {'starts_on': rule['starts_on'], 'ends_on': rule['ends_on'], 'amount': amount, 'proration': detail}


@pytest.mark.parametrize('alignment,days', [('fixed', 28), ('calendar_week', 7)])
@pytest.mark.parametrize('side', ['minimum', 'maximum', 'target'])
def test_calendar_month_does_not_cut_the_last_accounting_window(alignment, days, side):
    data = rota(days=days, planned=1, window_alignment=alignment, comparison=side,
                window_days=days if alignment == 'fixed' else None)
    data['workspace']['starts_on'] = '2027-01-01'
    row = report(data)
    assert row['amount'] == 4
    if side == 'minimum':
        assert (row['proration']['starts_on'], row['proration']['ends_on']) == (on(0), on(days))
        assert 'code' not in row['proration']['window']
        assert row['proration']['window']['carryover_remaining'] == 4


def test_headroom_uses_hard_daily_limit_and_does_not_invent_one_duty_per_day():
    data = rota(planned=5, amount=3, duties=[0], placed=[0])
    unknown = report(data)['proration']['window']
    assert unknown['remaining_tail_capacity'] is None
    assert (unknown['required_now'], unknown['carryover_remaining']) == (0, 2)
    data['policies'].append(policy('daily', {'kind': 'max_duties', 'window': 'day', 'maximum': 1}))
    row = report(data)
    assert required_quota_amount(row) == 1
    assert row['proration']['window']['remaining_tail_capacity'] == 2
    data['policies'][0]['definition']['rule']['amount'] = 4
    row = report(data)
    assert row['proration']['window']['code'] == 'UNREACHABLE_MIN_HEADROOM'
    assert row['proration']['window']['shortfall'] == 1
    data['policies'][1]['definition']['rule']['maximum'] = 2
    assert 'code' not in report(data)['proration']['window']


@pytest.mark.parametrize('event', ['leave', 'rotation', 'join', 'exit', 'inactive', 'fte'])
def test_only_dated_availability_changes_prorate_by_the_configured_gcd(event):
    data = rota(metric='session_units', amount=7, planned=7, leave=[(0, 0)] if event == 'leave' else [])
    if event == 'fte':
        data['policies'][0]['definition']['rule']['fte_periods'] = [
            {'starts_on': on(0), 'ends_on': on(2), 'fte_ratio': .5}]
    data['types'][uid('day')]['definition']['session_units'] = 1.5
    data['types'][uid('late')]['definition']['session_units'] = 2
    if event == 'join':
        data['memberships'][0]['starts_on'] = on(1)
    if event == 'exit':
        data['memberships'][0]['ends_on'] = on(4)
    if event == 'inactive':
        data['people'][uid('p0')]['inactive_from'] = on(4)
    if event == 'rotation':
        data['rotations'] = [{'person_id': uid('p0'), 'id': uid('away'), 'department_available': False,
                              'department_id': uid('department'), 'rotation_type_id': uid('away-type'),
                              'starts_on': on(0), 'ends_on': on(1), 'service_id': None, 'cohort_id': None}]
    row = report(data)
    assert row['amount'] == 5.5  # 7 × 4/5, down to a half unit
    assert row['proration']['session_unit_quantum'] == .5


def test_hierarchy_pacing_and_reconciliation_across_publications():
    data = rota(duties=[0, 1], placed=[0, 1], amount=4)
    row = report(data)
    assert row['proration']['window']['source'] == 'system'
    for level, mode in [('organisation', EAGER), ('department', CARRY), ('rule', EAGER)]:
        source = data[level] if level != 'rule' else data['policies'][0]['definition']['rule']
        source['open_window_min_mode'] = mode
        row = report(data)
        decision = row['proration']['window']
        assert (decision['source'], decision['mode']) == (level, mode)
        assert decision['carryover_remaining'] == 2
    assert (decision['pacing_min'], decision['code']) == (3, 'PREFIX_PACING_NOT_MET')
    data['workspace'].update(starts_on=on(3), ends_on=on(7), id=uid('second'))
    data['focus_ids'] = []
    data['quota_context'].update(planned_publication_intervals=[(on(0), on(3))],
                                 publications=[{'workspace_id': uid('rota'), 'publication_id': uid('pub'),
                                                'sequence': 1}])
    row = report(data)
    assert (row['amount'], row['proration']['window']['shortfall']) == (4, 2)
    assert row['proration']['window']['code'] == 'MIN_NOT_MET'
    data['policies'][0]['definition']['rule']['amount'] = 2
    assert 'code' not in report(data)['proration']['window']


def test_open_window_does_not_relax_a_maximum_or_mandatory_rest():
    data = rota(duties=[0, 1], placed=[0, 1], comparison='maximum', amount=1)
    data['policies'].append(policy('rest', {'kind': 'min_rest', 'hours': 20}))
    assert 'min_rest' in ALWAYS_MANDATORY_KINDS
    checked = evaluate(data)
    errors = {item['code'] for item in checked['findings'] if item['severity'] == 'error'}
    assert {'QUOTA_ABOVE_MAXIMUM', 'MIN_REST'} <= errors


def test_fractional_pacing_and_csv_keep_the_full_obligation():
    from tests.test_exact_workload_proration import csv_records

    data = rota(metric='session_units', amount=4.5)
    data['department']['open_window_min_mode'] = EAGER
    data['types'][uid('day')]['definition']['session_units'] = 1.5
    data['types'][uid('late')]['definition']['session_units'] = 2
    row = report(data)
    assert row['amount'] == 4.5
    assert required_quota_amount(row) == 3  # 4.5 × 3/5, rounded up to the next half
    [record] = csv_records({'quota_report': {'metric_version': METRIC_VERSION, 'timezone': 'Etc/UTC',
                                            'basis': '', 'complete': True, 'rows': [row]}})
    assert float(record['amount']) == 4.5
    assert float(record['window_required_now']) == 3
    assert record['window_code'] == 'PREFIX_PACING_NOT_MET'
    data['policies'][0]['definition']['rule']['amount'] = 1.4
    data['workspace']['ends_on'] = on(4)
    assert report(data)['proration']['window']['pacing_min'] == 1


def test_no_tail_eligibility_requires_the_balance_immediately():
    data = rota(planned=2, amount=3, proration_bounds='none')
    data['memberships'][0]['ends_on'] = on(2)
    row = report(data)
    assert (row['amount'], required_quota_amount(row)) == (3, 3)
    assert row['proration']['window']['code'] == 'UNREACHABLE_MIN_HEADROOM'


def incremental_window(data, **work):
    [item] = applicable_policies(data)
    amount = item['definition']['rule']['amount']
    _, detail = accounting_window_proration(data, item, uid('p0'), amount, {}, [MAX_SUBJECT_CONTEXTS], **work)
    QuotaProration.model_validate(detail)
    return detail['window']


@pytest.mark.parametrize('friday,remaining', [(12, 0), (5, 1)])
def test_saturday_can_only_add_a_distinct_weekend(friday, remaining):
    data = rota(days=14, planned=13, window_alignment='fixed', window_days=14, metric='weekends',
                weekend_start=4, weekend_days=2, amount=2, proration_bounds='none')
    tail = {}
    decision = incremental_window(data, earned=1, weekends={FIRST + timedelta(days=friday)}, tail_out=tail)
    assert tail == {'weekends': {FIRST + timedelta(days=12)}}
    assert decision['remaining_tail_capacity'] == remaining
    assert decision['required_now'] == 2 - remaining
    assert decision.get('code') == (None if remaining else 'UNREACHABLE_MIN_HEADROOM')
    assert decision.get('shortfall', 0) == 1 - remaining


@pytest.mark.parametrize('metric', ['scheduled_hours', 'reserved_hours'])
@pytest.mark.parametrize('start,remaining', [(22, 18), (16, 24)])
def test_overnight_work_cannot_be_earned_twice(metric, start, remaining):
    data = rota(planned=6, metric=metric, amount=30, proration_bounds='none')
    lo = aware(on(5) + f'T{start}:00:00Z')
    decision = incremental_window(data, earned=8, intervals=[(lo, lo + timedelta(hours=8))])
    assert decision['remaining_tail_capacity'] == remaining
    assert decision['required_now'] == 30 - remaining
    assert decision.get('code') == ('UNREACHABLE_MIN_HEADROOM' if start == 22 else None)
    assert decision.get('shortfall', 0) == (4 if start == 22 else 0)


@pytest.mark.parametrize('day,midnight,hours', [(42, '05', 23), (280, '04', 25)])
def test_clock_change_counts_overlapping_work_once_and_excludes_planned_days(day, midnight, hours):
    # Only the Sunday when New York changes clocks remains unplanned.
    data = rota(days=day + 7, planned=day, window_alignment='fixed', window_days=day + 7,
                metric='scheduled_hours', amount=hours + 2, proration_bounds='none')
    data['organisation']['timezone'] = 'America/New_York'
    data['quota_context']['planned_publication_intervals'] = [(on(day + 1), on(day + 7))]
    start = aware(on(day) + f'T{midnight}:00:00Z')
    end = start + timedelta(hours=hours)
    occupied = [(start - timedelta(hours=2), start + timedelta(hours=3)),
                (start + timedelta(hours=1), start + timedelta(hours=4, minutes=10))]
    tail = {}
    decision = incremental_window(data, earned=6 + 1 / 6, intervals=occupied, tail_out=tail)
    assert tail == {'intervals': [(start, end)]}
    assert decision['remaining_tail_capacity'] == pytest.approx(hours - 4 - 1 / 6)
    assert decision['required_now'] == pytest.approx(6 + 1 / 6)
    assert 'code' not in decision


def test_eligible_session_denominator_includes_an_issued_day_beyond_the_draft():
    data = rota(planned=1, duties=[0, 4], proration_basis='eligible_duty_days', proration_bounds='minimum')
    issued = uid('issued')
    data['shifts'][1]['workspace_id'] = issued
    data['focus_ids'] = [data['shifts'][0]['id']]
    data['quota_context'].update(planned_publication_intervals=[(on(4), on(5))],
                                 publications=[{'workspace_id': issued, 'publication_id': uid('pub'), 'sequence': 1}])
    detail = report(data)['proration']
    assert (detail['working_days'], detail['full_working_days']) == (2, 2)
    assert detail['eligible_dates'] == [on(0), on(4)]
    assert detail['amount'] == 4


@pytest.mark.parametrize('minimum,shortfall', [(2.1, 0), (2.2, .1)])
def test_fractional_session_capacity_meets_the_exact_threshold(minimum, shortfall):
    data = rota(planned=4, metric='session_units', amount=minimum, proration_bounds='none')
    for kind in data['types'].values():
        kind['definition']['session_units'] = .7
    data['policies'].append(policy('daily', {'kind': 'max_duties', 'window': 'day', 'maximum': 1}))
    decision = report(data)['proration']['window']
    assert decision['remaining_tail_capacity'] == 2.1
    assert decision['required_now'] == shortfall
    assert decision.get('code') == ('UNREACHABLE_MIN_HEADROOM' if shortfall else None)
    assert decision.get('shortfall', 0) == shortfall


@pytest.mark.parametrize('kind', ['approved_leave', 'off_duty'])
def test_partial_absence_leaves_room_for_a_valid_later_duty(kind):
    data = rota(planned=6, amount=1, proration_bounds='none', leave=[(0, 6)])
    absence = data['availability'][0]
    absence.update(kind=kind)
    assert report(data)['proration']['window']['code'] == 'UNREACHABLE_MIN_HEADROOM'
    absence.update(start=on(6) + 'T11:30:00Z', end=on(6) + 'T12:30:00Z')
    decision = report(data)['proration']['window']
    assert decision['remaining_tail_capacity'] is None and 'code' not in decision
    data['workspace']['ends_on'] = on(7)
    filled = rota(planned=7, duties=[6], placed=[0])
    data['shifts'], data['focus_ids'] = filled['shifts'], filled['focus_ids']
    [shift] = data['shifts']
    for item in (shift, shift['participants'][0]):
        item.update(start=on(6) + 'T14:00:00Z', end=on(6) + 'T22:00:00Z')
    checked = evaluate(data)
    assert not checked['findings']
    [row] = checked['quota_report']['rows']
    assert row['actual'] == row['amount'] == 1


@pytest.mark.parametrize('planned,legacy', [(1, 1), (7, 5)])
def test_expanded_rate_target_uses_all_seven_days(planned, legacy):
    data = rota(planned=planned, comparison='target', amount=5, prorate_department_days=True, reference_days=7)
    [item] = applicable_policies(data)
    assert window_proration(data, item, uid('p0'), 5, {}, [MAX_SUBJECT_CONTEXTS])[0] == legacy
    assert report(data)['amount'] == 5
    data['memberships'][0]['starts_on'] = on(1)
    assert report(data)['amount'] == 4


@pytest.mark.parametrize('leave,days', [([], 5), ([(0, 1)], 4)])
def test_rotation_counts_friday_against_a_sunday_to_thursday_department(leave, days):
    data = rota(planned=7, amount=5, proration_basis='rotation_weekdays', proration_bounds='minimum', leave=leave)
    dept = data['workspace']['department_id']
    calendar = OperatingCalendarInput.model_validate({
        'name': 'Weekday clinic', 'starts_on': '2020-01-01', 'definition': {'timezone': 'Etc/UTC', 'week': [
            {'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '24:00'}]} for day in range(5)]}})
    data['operating_calendars'][uid('cal')] = {**calendar.model_dump(mode='json'), 'id': uid('cal'), 'department_id': dept}
    data['services'][uid('clinic')] = {'department_id': dept, 'calendar_id': uid('cal'), 'id': uid('clinic')}
    data['rotations'] = [{'person_id': uid('p0'), 'id': uid('rot'), 'department_id': dept,
                          'rotation_type_id': uid('rotation'), 'service_id': uid('clinic'),
                          'starts_on': on(0), 'ends_on': on(7)}]
    detail = report(data)['proration']
    assert (detail['working_days'], detail['full_working_days']) == (days, 5)
    assert detail['eligible_dates'] == [on(d) for d in range(6 - days, 6)]
    assert (detail['amount'], detail['numerator'], detail['denominator']) == (days, days, 1)


@pytest.mark.parametrize('side', ['minimum', 'maximum'])
def test_upward_rounding_caps_on_the_session_grid(side):
    data = rota(planned=7, metric='session_units', amount=1.4, comparison=side,
                proration_bounds='both', rounding='up', leave=[(0, 0)])
    data['types'][uid('day')]['definition']['session_units'] = 1.5
    data['types'][uid('late')]['definition']['session_units'] = 2
    detail = report(data)['proration']
    assert (detail['unrounded_amount'], detail['session_unit_quantum']) == (1.12, .5)
    assert detail['amount'] == detail['effective_' + side] == 1

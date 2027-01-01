"""Accounting periods survive planning boundaries. All records are in-memory and synthetic."""
from copy import deepcopy
from datetime import date, timedelta

import pytest

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, QuotaProration
from packages.domain.quotas import MAX_SUBJECT_CONTEXTS, METRIC_VERSION, accounting_window_proration, required_quota_amount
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
    item = data['policies'][0]
    rule = item['definition']['rule']
    earned = sum(len(duty['participants']) for duty in data['shifts'])
    amount, detail = accounting_window_proration(data, item, uid('p0'), rule['amount'], {}, [MAX_SUBJECT_CONTEXTS], earned=earned)
    row = {'starts_on': rule['starts_on'], 'ends_on': rule['ends_on'], 'amount': amount}
    if detail:
        row['proration'] = detail
    assert data == before
    if 'proration' in row:
        QuotaProration.model_validate(row['proration'])
    return row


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


def test_no_tail_eligibility_requires_the_balance_immediately():
    data = rota(planned=2, amount=3, proration_bounds='none')
    data['memberships'][0]['ends_on'] = on(2)
    row = report(data)
    assert (row['amount'], required_quota_amount(row)) == (3, 3)
    assert row['proration']['window']['code'] == 'UNREACHABLE_MIN_HEADROOM'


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

"""Opt-in exact regular workload and per-bound proration: one effective amount, one rounding, published work once."""
import copy
import csv
import io
import json

import pytest
from pydantic import ValidationError

from packages.contracts import schemas
from packages.contracts.schemas import BlockQuota, CatalogueRule, PolicyDefinition, QuotaProration
from packages.domain.quotas import quota_csv, rounded_quota_amount
from packages.domain.validation import evaluate
from .test_finding_causes import cause_data, cause_snapshot, uid
from .test_quota_working_day_proration import partial_start, working_data

# The fixture calendar works Sunday to Thursday; 2026-09-27 is a Sunday.
WEEK = {'starts_on': '2026-09-27', 'ends_on': '2026-10-04', 'window_alignment': 'calendar_week'}


def written(value, **kwargs):
    """Admit a definition through PolicyDefinition validation (writer activation is on by default)."""
    return PolicyDefinition.model_validate(value, **kwargs)


def exact(amount, **changes):
    return {'comparison': 'range', 'amount': amount, 'maximum_amount': amount, 'workload_mode': 'exact',
            'overtime': 'exclude', 'proration_bounds': 'both', **changes}


def quota(data, pid, *, scope=None, name='exact', **changes):
    body = {'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'minimum', 'amount': 1, **changes}
    definition = written({'rule': body, 'scope': {'person_id': pid, **(scope or {})},
                          'severity': 'mandatory'}).model_dump(mode='json')
    row = {'id': uid('exact-workload-' + name), 'name': 'Constructed ' + name, 'revision': 1,
           'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
           'starts_on': '2020-01-01', 'ends_on': None, 'kind': 'block_quota', 'definition': definition}
    data['policies'].append(row)
    return row


def duty(data, pid, day, *, start='08:00', end='12:00', overtime=False, workspace_id=None):
    shift = copy.deepcopy(data['shifts'][0])
    shift.update(id=uid(f'duty-{day}-{start}-{overtime}-{workspace_id}'), start=f'{day}T{start}:00+02:00',
                 end=f'{day}T{end}:00+02:00')
    if workspace_id:
        shift['workspace_id'] = workspace_id
    else:
        data['focus_ids'].append(shift['id'])
    shift['participants'] = [{'id': uid(shift['id'] + '-assignment'), 'person_id': pid, 'shift_id': shift['id'],
        'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'overtime': overtime,
        'team_lead': False, 'revision': 1}]
    data['shifts'].append(shift)
    return shift


def report(data):
    checked = evaluate(data)
    assert checked['quota_report']['complete'], [f['code'] for f in checked['findings']]
    return checked, checked['quota_report']['rows']


def by_comparison(rows, policy):
    return {row['comparison']: row for row in rows if row['policy_id'] == policy['id']}


def csv_records(checked):
    text = quota_csv(checked['quota_report'], 'synthetic-publication', 1).lstrip('\ufeff')
    return list(csv.DictReader(io.StringIO(text)))


def excluded(proration):
    return {item['date']: item['reason'] for item in proration['excluded_dates']}


@pytest.mark.parametrize('worked,states', [(1, ('below_minimum', 'met')), (2, ('met', 'met')), (3, ('met', 'above_maximum'))])
def test_seven_units_over_four_qualifying_days_round_up_to_one_exact_amount(working_data, worked, states, partial_start):
    data, pid = working_data
    reason = partial_start(data, pid, '2026-09-30')
    policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    for day, start, end in [('2026-09-30', '08:00', '12:00'), ('2026-09-30', '13:00', '17:00'),
                            ('2026-10-01', '13:00', '17:00')][:worked]:
        duty(data, pid, day, start=start, end=end)
    frozen = copy.deepcopy(data)
    checked, rows = report(data)
    assert data == frozen
    rows = by_comparison(rows, policy)
    if reason == 'outside_planned_period':
        assert [(r['actual'], r['amount'], r['status']) for r in (rows['minimum'], rows['maximum'])] == [
            (worked, 7, 'below_minimum'), (worked, 7, 'met')]
        assert rows['minimum']['proration']['window']['shortfall'] == 7 - worked
        return
    assert [(rows[side]['actual'], rows[side]['amount'], rows[side]['status']) for side in ('minimum', 'maximum')] == [
        (worked, 2, states[0]), (worked, 2, states[1])]
    proration = rows['minimum']['proration']
    assert proration == rows['maximum']['proration']
    assert QuotaProration.model_validate(proration).model_dump(mode='json') == proration
    assert proration == {
        'configured_amount': 7, 'amount': 2, 'working_days': 1, 'full_working_days': 4,
        'starts_on': '2026-09-27', 'ends_on': '2026-10-04',
        'calendar_id': data['department']['operating_calendar_id'], 'rounding': 'up', 'weekdays': [0, 1, 2, 6],
        'status': 'prorated', 'bounds': 'both', 'workload_mode': 'exact', 'numerator': 7, 'denominator': 4,
        'unrounded_amount': 1.75, 'eligible_dates': ['2026-09-30'],
        'excluded_dates': [{'date': day, 'reason': reason}
                           for day in ('2026-09-27', '2026-09-28', '2026-09-29')],
        'effective_minimum': 2, 'effective_maximum': 2, 'commitments': 0, 'remaining': max(0, 2 - worked)}
    assert rows['minimum']['display'] == f'{worked} of exactly 2 (prorated: 1 of 4 days, 7 × 1 / 4 = 1.75, rounded up to 2)'
    codes = {f['code'] for f in checked['findings'] if f.get('rule_id') == policy['id']}
    assert codes == {'QUOTA_BELOW_MINIMUM', 'QUOTA_ABOVE_MAXIMUM'} - {
        1: {'QUOTA_ABOVE_MAXIMUM'}, 2: {'QUOTA_BELOW_MINIMUM', 'QUOTA_ABOVE_MAXIMUM'}, 3: {'QUOTA_BELOW_MINIMUM'}}[worked]


@pytest.mark.parametrize('rounding,amount', [('nearest', 0), ('up', 1), ('down', 0)])
def test_a_fraction_below_half_follows_the_rule_rounding_in_report_finding_and_export(working_data, rounding, amount, partial_start):
    data, pid = working_data
    reason = partial_start(data, pid, '2026-09-30')
    policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding=rounding, proration_bounds='minimum')
    checked, rows = report(data)
    row = by_comparison(rows, policy)['minimum']
    proration = row['proration']
    if reason == 'outside_planned_period':
        [record] = csv_records(checked)
        assert row['amount'] == proration['unrounded_amount'] == float(record['amount']) == 1
        assert not excluded(proration) and row['status'] == 'below_minimum'
        return
    assert (row['amount'], proration['amount'], proration['unrounded_amount']) == (amount, amount, 0.25)
    assert (proration['numerator'], proration['denominator'], proration['rounding']) == (1, 4, rounding)
    assert rounded_quota_amount(proration['numerator'] / proration['denominator'], rounding, 'duties') == amount
    assert proration['effective_minimum'] == amount and 'effective_maximum' not in proration
    [record] = csv_records(checked)
    assert (record['amount'], record['proration_amount'], record['proration_unrounded_amount']) == (
        str(amount), str(amount), '0.25')
    assert (record['proration_numerator'], record['proration_denominator'], record['proration_rounding']) == ('1', '4', rounding)
    assert record['proration_eligible_dates'] == '2026-09-30'
    assert record['proration_excluded_dates'].split() == [
        f'{day}:{reason}' for day in ('2026-09-27', '2026-09-28', '2026-09-29')]
    findings = [f for f in checked['findings'] if f.get('rule_id') == policy['id']]
    if amount:
        [finding] = findings
        assert finding['detail']['proration'] == proration and finding['detail']['amount'] == amount
    else:
        assert not findings


@pytest.mark.parametrize('regular,state', [(11, ('below_minimum', 'met')), (12, ('met', 'met')), (13, ('met', 'above_maximum'))])
def test_exact_sixteen_over_twelve_of_sixteen_days_is_twelve_and_overtime_never_counts(working_data, regular, state):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-09-27', ends_on='2026-10-19')
    data['availability'] = [{'id': uid('exact-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-11T00:00:00+02:00', 'end': '2026-10-15T00:00:00+02:00'}]
    policy = quota(data, pid, starts_on='2026-09-27', ends_on='2026-10-19', window_alignment='rolling', **exact(16))
    days = ['2026-09-27', '2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01', '2026-10-04', '2026-10-05',
            '2026-10-06', '2026-10-07', '2026-10-08', '2026-10-15', '2026-10-18', '2026-10-03']
    for day in days[:regular]:
        duty(data, pid, day)
    for day in days[:3]:
        duty(data, pid, day, start='13:00', end='17:00', overtime=True)  # Separately permitted overtime.
    checked, rows = report(data)
    rows = by_comparison(rows, policy)
    assert [(rows[side]['actual'], rows[side]['amount'], rows[side]['status']) for side in ('minimum', 'maximum')] == [
        (regular, 12, state[0]), (regular, 12, state[1])]
    proration = rows['minimum']['proration']
    assert (proration['working_days'], proration['full_working_days'], proration['numerator'], proration['denominator']) == (12, 16, 12, 1)
    assert excluded(proration) == {day: 'leave' for day in ('2026-10-11', '2026-10-12', '2026-10-13', '2026-10-14')}
    assert (proration['effective_minimum'], proration['effective_maximum']) == (12, 12)


@pytest.mark.parametrize('engine', ['cp_sat', 'greedy'])
def test_exact_amount_constrains_cp_sat_and_greedy_to_the_effective_amount(working_data, engine, partial_start):
    from packages.domain import cp_sat, generation
    from .test_finding_causes import type_definition

    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    type_definition(data, requirements=[])
    data['shifts'] = data['shifts'][:1]
    base = data['shifts'][0]
    for day, start in [('2026-09-30', '08:00'), ('2026-09-30', '13:00'), ('2026-10-01', '13:00')]:
        extra = copy.deepcopy(base)
        extra.update(id=uid(f'open-{day}-{start}'), start=f'{day}T{start}:00+02:00', end=f'{day}T{int(start[:2]) + 4:02d}:00+02:00')
        data['shifts'].append(extra)
        data['focus_ids'].append(extra['id'])
    quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    generate = cp_sat.generate if engine == 'cp_sat' else generation.generate
    result = generate(data, time_budget_seconds=10, deterministic=True)
    if not data['availability']:
        assert result['status'] == ('requirements_conflict' if engine == 'cp_sat' else 'candidate_with_gaps')
        return
    assert result['status'] == 'candidate_feasible', result['status']
    assignments = [a for a in result['additions'] if a['participant']['person_id'] == pid]
    assert len(assignments) == 2
    rows = result['validation']['quota_report']['rows']
    assert {(row['comparison'], row['actual'], row['amount'], row['status']) for row in rows} == {
        ('minimum', 2, 2, 'met'), ('maximum', 2, 2, 'met')}


def test_narrower_weekday_obligation_coexists_with_a_weekly_aggregate_cap(working_data):
    data, pid = working_data
    wednesday = quota(data, pid, name='wednesday', scope={'weekdays': [2]}, proration_bounds='minimum', rounding='up')
    cap = quota(data, pid, name='weekly-cap', comparison='maximum', amount=3)
    for day in ('2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01'):
        duty(data, pid, day)
    checked, rows = report(data)
    assert (by_comparison(rows, wednesday)['minimum']['actual'], by_comparison(rows, wednesday)['minimum']['status']) == (1, 'met')
    assert (by_comparison(rows, cap)['maximum']['actual'], by_comparison(rows, cap)['maximum']['status']) == (4, 'above_maximum')
    assert 'proration' not in by_comparison(rows, cap)['maximum']  # A legacy maximum stays whole.
    removed = {s['id'] for s in data['shifts'] if s['start'].startswith('2026-09-30')}
    data['shifts'] = [s for s in data['shifts'] if s['id'] not in removed]
    data['focus_ids'] = [sid for sid in data['focus_ids'] if sid not in removed]
    checked, rows = report(data)
    assert by_comparison(rows, wednesday)['minimum']['status'] == 'below_minimum'
    assert by_comparison(rows, cap)['maximum']['status'] == 'met'


def test_zero_regular_maximum_and_voluntary_overtime_survive_a_mid_period_role_change(working_data):
    data, pid = working_data
    membership = next(m for m in data['memberships'] if m['person_id'] == pid
                      and m['department_id'] == data['workspace']['department_id'])
    other = uid('changed-rank')
    data['categories'][other] = {**data['categories'][membership['category_id']], 'id': other}
    changed = {**membership, 'id': uid('changed-role'), 'category_id': other, 'starts_on': '2026-09-30'}
    data['memberships'] = [*(m for m in data['memberships'] if m is not membership),
                           {**membership, 'ends_on': '2026-09-30'}, changed]
    data.pop('_person_rows', None)
    regular = quota(data, pid, name='zero-regular', comparison='maximum', amount=0, overtime='exclude',
                    proration_bounds='maximum')
    offers = quota(data, pid, name='overtime-offers', comparison='maximum', amount=2, overtime='only')
    for day in ('2026-09-28', '2026-10-01'):
        duty(data, pid, day, overtime=True)
    checked, rows = report(data)
    zero = by_comparison(rows, regular)['maximum']
    assert (zero['actual'], zero['amount'], zero['status']) == (0, 0, 'met')
    assert zero['proration']['status'] == 'full' and zero['proration']['effective_maximum'] == 0
    assert (by_comparison(rows, offers)['maximum']['actual'], by_comparison(rows, offers)['maximum']['status']) == (2, 'met')
    duty(data, pid, '2026-09-29')
    checked, rows = report(data)
    assert by_comparison(rows, regular)['maximum']['status'] == 'above_maximum'


@pytest.fixture
def split_block(working_data):
    """One week split into an issued first draft (Sunday-Monday) and the current draft (Tuesday onward)."""
    data, pid = working_data
    first = uid('first-fragment-draft')
    data['workspace'].update(starts_on='2026-09-29', ends_on='2026-10-04')
    data['quota_context'].update(publications=[{'publication_id': uid('first-fragment'), 'sequence': 1, 'workspace_id': first}],
                                 planned_publication_intervals=[('2026-09-27', '2026-09-29')])
    return data, pid, first


def test_first_fragment_paces_only_the_minimum_and_preserves_the_cap(working_data):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-09-27', ends_on='2026-09-29')
    data['shifts'], data['focus_ids'] = [], []
    policy = quota(data, pid, rounding='up', open_window_min_mode='eager_proportional_pacing', **exact(7))
    _, rows = report(data)
    bounds = by_comparison(rows, policy)
    assert bounds['minimum']['amount'] == bounds['maximum']['amount'] == 7
    window = bounds['minimum']['proration']['window']
    assert (window['planned_working_days'], window['full_window_working_days'], window['required_now']) == (2, 5, 3)


@pytest.mark.parametrize('later,state', [(3, ('below_minimum', 'met')), (4, ('met', 'met')), (5, ('met', 'above_maximum'))])
def test_split_block_counts_published_work_once_without_double_rounding(split_block, later, state):
    data, pid, first = split_block
    policy = quota(data, pid, rounding='up', **exact(7))
    for start in ('08:00', '13:00', '18:00'):
        duty(data, pid, '2026-09-27', start=start, end=f'{int(start[:2]) + 4:02d}:00', workspace_id=first)
    for day, start in [('2026-09-29', '08:00'), ('2026-09-30', '08:00'), ('2026-10-01', '13:00'),
                       ('2026-09-29', '13:00'), ('2026-09-30', '13:00')][:later]:
        duty(data, pid, day, start=start, end=f'{int(start[:2]) + 4:02d}:00')
    _, rows = report(data)
    rows = by_comparison(rows, policy)
    # Separately rounded fragments would demand 3 + ceil(4.2) = 8; the planned block is prorated once to 7.
    assert [(rows[side]['actual'], rows[side]['amount'], rows[side]['status']) for side in ('minimum', 'maximum')] == [
        (3 + later, 7, state[0]), (3 + later, 7, state[1])]
    proration = rows['maximum']['proration']
    assert (proration['status'], proration['working_days'], proration['full_working_days']) == ('full', 5, 5)
    assert (proration['commitments'], proration['amount'] - proration['commitments']) == (3, 4)
    assert proration['remaining'] == max(0, 4 - later)
    assert proration['eligible_dates'] == ['2026-09-27', '2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01']


def test_unpublished_first_fragment_is_neither_counted_nor_planned(split_block):
    data, pid, first = split_block
    data['quota_context'].update(publications=[], planned_publication_intervals=[])
    policy = quota(data, pid, rounding='up', **exact(7))
    duty(data, pid, '2026-09-27', workspace_id=first)
    _, rows = report(data)
    proration = by_comparison(rows, policy)['minimum']['proration']
    assert (by_comparison(rows, policy)['minimum']['actual'], proration['amount'], proration['commitments']) == (0, 7, 0)
    assert excluded(proration) == {}
    assert (proration['window']['code'], proration['remaining']) == ('MIN_NOT_MET', 7)


def test_fixed_one_day_weekly_requirement_across_holiday_leave_rotation_and_trailing_week(working_data):
    from .test_finding_causes import away

    data, pid = working_data
    data['workspace'].update(starts_on='2026-09-27', ends_on='2026-10-27')
    calendar = data['operating_calendars'][data['department']['operating_calendar_id']]['definition']
    calendar['overrides'] = [{'on': '2026-10-07', 'windows': []}]
    data['availability'] = [{'id': uid('wednesday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-14T00:00:00+02:00', 'end': '2026-10-15T00:00:00+02:00'}]
    away(data, pid, '2026-10-19', '2026-10-24')
    policy = quota(data, pid, starts_on='2026-09-27', ends_on='2026-11-01', repeat=False, rounding='up',
                   proration_weekdays=[2], proration_bounds='minimum', overtime='exclude')
    duty(data, pid, '2026-09-30', overtime=True)  # Overtime never satisfies the regular minimum.
    duty(data, pid, '2026-10-07')
    _, rows = report(data)
    weeks = {row['starts_on']: row for row in rows if row['policy_id'] == policy['id']}
    assert sorted(weeks) == ['2026-09-27', '2026-10-04', '2026-10-11', '2026-10-18', '2026-10-25']
    observed = {start: (row['actual'], row['amount'], row['status'], row['proration']['status'], excluded(row['proration']))
                for start, row in weeks.items()}
    assert observed == {
        '2026-09-27': (0, 1, 'below_minimum', 'full', {}),
        '2026-10-04': (1, 0, 'met', 'zero', {'2026-10-07': 'calendar_closed'}),
        '2026-10-11': (0, 0, 'met', 'zero', {'2026-10-14': 'leave'}),
        '2026-10-18': (0, 0, 'met', 'zero', {'2026-10-21': 'rotation_away'}),
        '2026-10-25': (0, 1, 'met', 'full', {}),
    }


@pytest.mark.parametrize('case', ['full', 'partial_appointment', 'leave_on_non_working_day', 'verified_zero', 'missing_calendar'])
def test_zero_and_unknown_remain_distinct_and_visible(working_data, case):
    data, pid = working_data
    calendar_id = data['department']['operating_calendar_id']
    if case == 'partial_appointment':
        for membership in data['memberships']:
            if membership['person_id'] == pid:
                membership['starts_on'] = '2026-09-29'
        data.pop('_person_rows', None)
    elif case == 'leave_on_non_working_day':
        data['availability'] = [{'id': uid('saturday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                                 'start': '2026-10-03T00:00:00+02:00', 'end': '2026-10-04T00:00:00+02:00'}]
    elif case == 'verified_zero':
        calendar = data['operating_calendars'][calendar_id]['definition']
        calendar['overrides'] = [{'on': f'2026-{day}', 'windows': []}
                                 for day in ('09-27', '09-28', '09-29', '09-30', '10-01')]
    elif case == 'missing_calendar':
        data['department']['operating_calendar_id'] = uid('missing-calendar')
    policy = quota(data, pid, amount=5, proration_bounds='minimum', rounding='nearest')
    checked = evaluate(data)
    rows = [row for row in checked['quota_report']['rows'] if row['policy_id'] == policy['id']]
    if case == 'missing_calendar':
        assert checked['quota_report']['complete'] is False and not rows
        assert 'QUOTA_PRORATION_UNRESOLVED' in {f['code'] for f in checked['findings']}
        return
    [row] = rows
    proration = row['proration']
    assert (row['amount'], proration['status'], proration['working_days'], proration['full_working_days'], excluded(proration)) == {
        'full': (5, 'full', 5, 5, {}),
        'partial_appointment': (3, 'prorated', 3, 5, {'2026-09-27': 'not_a_member', '2026-09-28': 'not_a_member'}),
        'leave_on_non_working_day': (5, 'full', 5, 5, {}),
        'verified_zero': (0, 'zero', 0, 0, {}),
    }[case]


def test_legacy_rules_keep_their_report_until_a_version_opts_in(working_data, partial_start):
    data, pid = working_data
    partial_start(data, pid, '2026-10-01')
    legacy = quota(data, pid, comparison='range', amount=6, maximum_amount=6)
    _, rows = report(data)
    rows = by_comparison(rows, legacy)
    if not data['availability']:
        assert rows['minimum']['proration']['window']['required_now'] == rows['maximum']['amount'] == 6
        return
    assert rows['minimum']['proration'] == {
        'configured_amount': 6, 'amount': 2, 'working_days': 1, 'full_working_days': 5, 'starts_on': '2026-09-27',
        'ends_on': '2026-10-04', 'calendar_id': data['department']['operating_calendar_id'], 'rounding': 'up'}
    assert rows['maximum']['amount'] == 6 and 'proration' not in rows['maximum']
    assert 'workload_mode' not in legacy['definition']['rule'] and 'proration_bounds' not in legacy['definition']['rule']
    data['policies'] = []
    opted = quota(data, pid, name='opted', **exact(6, rounding='nearest'))
    _, rows = report(data)
    rows = by_comparison(rows, opted)
    assert rows['minimum']['amount'] == rows['maximum']['amount'] == 1  # 6 × 1 / 5 = 1.2, nearest.


BASE = {'kind': 'block_quota', **WEEK, 'metric': 'duties', 'comparison': 'range', 'amount': 4, 'maximum_amount': 4}


@pytest.mark.parametrize('changes,message', [
    ({'workload_mode': 'exact', 'maximum_amount': 5, 'overtime': 'exclude', 'proration_bounds': 'both'}, 'one amount'),
    ({'workload_mode': 'exact', 'proration_bounds': 'both'}, 'regular work only'),
    ({'workload_mode': 'exact', 'overtime': 'exclude'}, 'both bounds'),
    ({'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'minimum'}, 'split it'),
    ({'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'both', 'target_amount': 4}, 'no separate target'),
    ({'workload_mode': 'exact', 'comparison': 'target', 'maximum_amount': None}, 'not a target'),
    ({'proration_bounds': 'both', 'comparison': 'target', 'maximum_amount': None, 'prorate_department_days': True,
      'window_alignment': 'rolling'}, 'own calculation'),
])
def test_ambiguous_combinations_are_refused_with_an_actionable_message(changes, message):
    with pytest.raises(ValidationError, match=message):
        BlockQuota.model_validate({**BASE, **changes})


def test_exact_mode_needs_a_mandatory_direct_range():
    rule = {**BASE, 'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'none'}
    assert written({'rule': rule}).rule.workload_mode == 'exact'
    with pytest.raises(ValidationError, match='make it mandatory'):
        written({'rule': rule, 'severity': 'advisory'})
    single = {**rule, 'comparison': 'maximum', 'maximum_amount': None}
    with pytest.raises(ValidationError, match='use a range'):
        written({'rule': single})
    with pytest.raises(ValidationError, match='use a range'):
        PolicyDefinition.model_validate({'rule': single}, context={'historical': True})
    # A catalogue line's maximum copy carries one side of its exact line.
    assert PolicyDefinition.model_validate({'rule': single}, context={'resolved_catalogue_line': True}).rule.comparison == 'maximum'


def test_admission_activates_opt_in_quota_fields_and_preserves_rollback_guard(monkeypatch):
    """Writer activation admits exact workloads and per-bound proration policies and exposes them in the catalogue;
    disabling QUOTA_PRORATION_WRITES still blocks new writes while keeping historical definitions readable."""
    assert schemas.QUOTA_PRORATION_WRITES is True
    direct = {'rule': {**BASE, 'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'both'}}
    lined = {'rule': catalogue({'min': {'value': 4}, 'max': {'value': 4}})}
    policy = {'rule': {**BASE, 'comparison': 'minimum', 'maximum_amount': None, 'proration_bounds': 'minimum'}}
    for definition in (direct, lined, policy):
        assert PolicyDefinition.model_validate(definition)
    legacy = PolicyDefinition.model_validate({'rule': BASE}).model_dump(mode='json')['rule']
    assert not set(schemas.QUOTA_PRORATION_FIELDS) & set(legacy)
    from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2
    offered = {field for entry in (*RULE_CATALOGUE, *RULE_CATALOGUE_V2)
               for fields in entry['line_settings'].values() for field in fields}
    assert set(schemas.QUOTA_PRORATION_FIELDS) <= offered and 'rounding' in offered
    # Rollback guard: when QUOTA_PRORATION_WRITES is turned off, new writes are refused while historical reads survive.
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)
    for definition in (direct, lined, policy):
        with pytest.raises(ValidationError, match='read-only in this version'):
            PolicyDefinition.model_validate(definition)
        assert PolicyDefinition.model_validate(definition, context={'historical': True})


def catalogue(numbers, **settings):
    block = {**WEEK, 'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'both', **settings}
    return {'kind': 'catalogue', 'id': 'duties_per_period', 'settings': {'block_quota': block},
            'lines': [{'id': uid('exact-line-' + json.dumps(numbers, sort_keys=True)), 'numbers': numbers}]}


@pytest.mark.parametrize('numbers,message', [
    ({'max': {'value': 4}}, 'never an obligation'),
    ({'min': {'value': 4}, 'max': {'value': 5}}, 'same mandatory number'),
    ({'min': {'value': 4}, 'max': {'value': 4, 'level': 'high'}}, 'same mandatory number'),
    ({'min': {'value': 4}, 'max': {'value': 4}, 'target': {'value': 4, 'level': 'medium'}}, 'no separate target'),
])
def test_catalogue_exact_lines_never_infer_an_obligation(numbers, message):
    with pytest.raises(ValidationError, match=message):
        CatalogueRule.model_validate(catalogue(numbers))
    with pytest.raises(ValidationError, match=message):
        CatalogueRule.model_validate(catalogue(numbers), context={'historical': True})


def test_catalogue_exact_line_expands_to_two_bounds_with_one_amount(working_data, partial_start):
    from .test_rule_lines import line, person, rule as catalogue_rule

    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    rule = catalogue(None, proration_weekdays=[6, 0, 1, 2], rounding='up')
    validated = CatalogueRule.model_validate({**rule, 'lines': [line(who=person(pid), numbers={
        'min': {'value': 7}, 'max': {'value': 7}})]}).model_dump(mode='json')
    data['policies'] = [catalogue_rule('duties_per_period', *validated['lines'], settings=validated['settings'],
                                       department_id=data['workspace']['department_id'])]
    duty(data, pid, '2026-09-30')
    _, rows = report(data)
    amount = 2 if data['availability'] else 7
    assert {(row['comparison'], row['amount'], row['status']) for row in rows} == {
        ('minimum', amount, 'below_minimum'), ('maximum', amount, 'met')}
    assert all(row['proration']['workload_mode'] == 'exact' for row in rows)


def open_sessions(data, *slots):
    """Open, requirement-free sessions in this draft: only a quota obligation gives the solver a reason to staff them."""
    from .test_finding_causes import type_definition

    type_definition(data, requirements=[])
    base = data['shifts'][0]
    for day, start in slots:
        extra = copy.deepcopy(base)
        extra.update(id=uid(f'open-{day}-{start}'), start=f'{day}T{start}:00+02:00',
                     end=f'{day}T{int(start[:2]) + 4:02d}:00+02:00', participants=[])
        data['shifts'].append(extra)
        data['focus_ids'].append(extra['id'])


def quota_view(checked, policy):
    rows = sorted((row['starts_on'], row['comparison'], row['actual'], row['amount'], row['status'],
                   json.dumps(row.get('proration'), sort_keys=True))
                  for row in checked['quota_report']['rows'] if row['policy_id'] == policy['id'])
    codes = sorted(f['code'] for f in checked['findings'] if f.get('rule_id') == policy['id'])
    return checked['quota_report']['complete'], rows, codes


def proposed_applied_reloaded(data, policy):
    """Domain-only simulation. The API regression separately exercises persistence and Apply."""
    from packages.domain import cp_sat

    frozen = copy.deepcopy(data)
    result = cp_sat.generate(copy.deepcopy(data), time_budget_seconds=10, deterministic=True)
    assert 'validation' in result, (result['status'], [d.get('code') for d in result.get('diagnostics', [])])
    applied = copy.deepcopy(data)
    removed = {item['assignment_id'] for item in result['removals']}
    by_id = {shift['id']: shift for shift in applied['shifts']}
    for shift in applied['shifts']:
        shift['participants'] = [p for p in shift['participants'] if p['id'] not in removed]
    for n, item in enumerate(result['additions']):
        by_id[item['shift_id']]['participants'].append({
            'id': uid(f"applied-{n}-{item['shift_id']}"), 'shift_id': item['shift_id'], 'participation': 'staff',
            'overtime': False, 'team_lead': False, 'revision': 1, **item['participant']})
    reloaded = json.loads(json.dumps(applied))
    views = [quota_view(result['validation'], policy), quota_view(evaluate(applied), policy),
             quota_view(evaluate(reloaded), policy)]
    assert data == frozen
    assert views[0] == views[1] == views[2], views
    mine = [item for item in result['additions'] if item['participant']['person_id'] == policy['definition']['scope']['person_id']]
    return result, mine, views[0]


def test_proposed_applied_and_reloaded_checks_agree_beside_valid_overtime(working_data):
    data, pid = working_data
    policy = quota(data, pid, **exact(1, proration_bounds='none'))
    duty(data, pid, '2026-09-28', overtime=True)  # Offered overtime never counts as regular work.
    open_sessions(data, ('2026-09-29', '08:00'), ('2026-09-30', '08:00'))
    result, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    assert result['status'] == 'candidate_feasible', result['status']
    assert len(mine) == 1 and not mine[0]['participant'].get('overtime')
    assert complete and [row[1:5] for row in rows] == [('maximum', 1, 1, 'met'), ('minimum', 1, 1, 'met')] and codes == []


def test_a_second_saved_regular_duty_stays_above_the_exact_maximum_through_apply_and_reload(working_data):
    data, pid = working_data
    policy = quota(data, pid, **exact(1, proration_bounds='none'))
    duty(data, pid, '2026-09-28')
    duty(data, pid, '2026-09-29')
    open_sessions(data, ('2026-09-30', '08:00'))
    result, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    # The solver never adds to an exceeded mandatory maximum, and never weakens it to call the draft compliant.
    assert mine == [] and result['status'] != 'candidate_feasible', (result['status'], result['removals'])
    assert complete and [row[1:5] for row in rows] == [('maximum', 2, 1, 'above_maximum'), ('minimum', 2, 1, 'met')]
    assert codes == ['QUOTA_ABOVE_MAXIMUM']


def test_zero_regular_maximum_adds_no_regular_work_through_apply_and_reload(working_data):
    data, pid = working_data
    policy = quota(data, pid, name='zero-regular', comparison='maximum', amount=0, overtime='exclude',
                   proration_bounds='maximum')
    duty(data, pid, '2026-09-28', overtime=True)
    open_sessions(data, ('2026-09-29', '08:00'))
    _, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    assert mine == []
    assert complete and [row[1:5] for row in rows] == [('maximum', 0, 0, 'met')] and codes == []


def test_a_mid_period_role_change_keeps_one_exact_amount_through_apply_and_reload(working_data):
    data, pid = working_data
    membership = next(m for m in data['memberships'] if m['person_id'] == pid
                      and m['department_id'] == data['workspace']['department_id'])
    other = uid('changed-rank-apply')
    data['categories'][other] = {**data['categories'][membership['category_id']], 'id': other}
    data['memberships'] = [*(m for m in data['memberships'] if m is not membership),
                           {**membership, 'ends_on': '2026-09-30'},
                           {**membership, 'id': uid('changed-role-apply'), 'category_id': other, 'starts_on': '2026-09-30'}]
    data.pop('_person_rows', None)
    policy = quota(data, pid, **exact(2))
    # The synthetic new rank has no duty eligibility, so only the two earlier days can carry the obligation.
    open_sessions(data, ('2026-09-28', '08:00'), ('2026-09-29', '08:00'), ('2026-10-01', '13:00'))
    result, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    assert result['status'] == 'candidate_feasible', result['status']
    assert sorted(item['participant']['start'][:10] for item in mine) == ['2026-09-28', '2026-09-29']
    assert complete and [row[1:5] for row in rows] == [('maximum', 2, 2, 'met'), ('minimum', 2, 2, 'met')]
    assert all(json.loads(row[5])['status'] == 'full' for row in rows) and codes == []


@pytest.mark.parametrize('context', ['unpublished_fragment', 'incomplete'])
def test_unpublished_work_never_satisfies_the_minimum_and_incomplete_context_blocks_apply(split_block, context):
    data, pid, first = split_block
    data['quota_context'].update(publications=[], planned_publication_intervals=[])
    policy = quota(data, pid, rounding='up', **exact(5))
    duty(data, pid, '2026-09-27', workspace_id=first)
    if context == 'incomplete':
        data['quota_context']['complete'] = False
        checked = evaluate(data)
        assert quota_view(checked, policy) == quota_view(evaluate(json.loads(json.dumps(data))), policy)
        assert checked['quota_report']['complete'] is False and quota_view(checked, policy)[1] == []
        assert 'QUOTA_CONTEXT_MISSING' in {f['code'] for f in checked['findings']}
        return
    open_sessions(data, ('2026-09-29', '08:00'), ('2026-09-30', '08:00'), ('2026-10-01', '13:00'), ('2026-10-01', '17:00'))
    result, mine, (complete, rows, codes) = proposed_applied_reloaded(data, policy)
    # All five local duties are needed. The unpublished duty earns no credit.
    assert result['status'] == 'candidate_feasible' and complete and not codes
    assert len(mine) == 5 and [row[1:5] for row in rows] == [('maximum', 5, 5, 'met'), ('minimum', 5, 5, 'met')]


@pytest.mark.parametrize('alignment', ['calendar_week', 'rolling'])
def test_fixed_weeks_reset_at_the_week_start_and_rolling_windows_never_reset(working_data, alignment):
    data, pid = working_data
    data['workspace']['ends_on'] = '2026-10-11'
    data['focus_ids'] = []
    window = {'window_alignment': 'calendar_week'} if alignment == 'calendar_week' else {
        'window_alignment': 'rolling', 'window_days': 7}
    policy = quota(data, pid, ends_on='2026-10-11', **window, **exact(1, proration_bounds='none'))
    duty(data, pid, '2026-10-01')  # Thursday
    duty(data, pid, '2026-10-04')  # The next Sunday, the first day of a new calendar week
    checked = evaluate(data)
    assert quota_view(checked, policy) == quota_view(evaluate(json.loads(json.dumps(data))), policy)
    complete, rows, codes = quota_view(checked, policy)
    above = sorted(row[0] for row in rows if row[4] == 'above_maximum')
    assert complete and not any(row[4] == 'below_minimum' for row in rows)
    assert above == ([] if alignment == 'calendar_week' else ['2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01'])


@pytest.mark.parametrize('rounding,prorated', [('down', 2), ('nearest', 3), ('up', 3)])
@pytest.mark.parametrize('dates', ['bounded', 'open'])
def test_exact_equal_bounds_against_minimum_only_and_legacy_readings(working_data, rounding, prorated, dates, partial_start):
    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    data['shifts'], data['focus_ids'] = [], []
    period = {} if dates == 'bounded' else {'ends_on': None, 'repeat': True}
    readings = {
        'exact': quota(data, pid, name='exact', **period, **exact(7, rounding=rounding)),
        'minimum_only': quota(data, pid, name='minimum-only', **period, comparison='range', amount=7, maximum_amount=7,
                              proration_bounds='minimum', rounding=rounding),
        'legacy': quota(data, pid, name='legacy', **period, comparison='range', amount=7, maximum_amount=7, rounding=rounding),
    }
    _, rows = report(data)
    observed = {}
    for name, policy in readings.items():
        for side, row in by_comparison(rows, policy).items():
            proration = row.get('proration') or {}
            observed[name, side] = (row['amount'], proration.get('status'), proration.get('numerator'),
                                    proration.get('denominator'), proration.get('unrounded_amount'))
    if not data['availability']:
        assert len(observed) == 6 and {item[0] for item in observed.values()} == {7}
        assert observed['exact', 'minimum'] == observed['exact', 'maximum'] == (7, 'full', 7, 1, 7)
        return
    # Raw proration 7 × 2 / 5 = 14/5 = 2.8, rounded once by the rule; the legacy reading keeps rounding minimums up.
    assert observed == {
        ('exact', 'minimum'): (prorated, 'prorated', 14, 5, 2.8), ('exact', 'maximum'): (prorated, 'prorated', 14, 5, 2.8),
        ('minimum_only', 'minimum'): (prorated, 'prorated', 14, 5, 2.8), ('minimum_only', 'maximum'): (7, 'fixed', 7, 1, 7),
        ('legacy', 'minimum'): (3, None, None, None, None), ('legacy', 'maximum'): (7, None, None, None, None)}


def test_sixteen_required_with_at_most_three_feasible_stays_mandatory_and_reports_the_shortfall(working_data):
    from packages.domain import cp_sat

    data, pid = working_data
    # Both bounds stay fixed at sixteen even though only three sessions are editable.
    policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2, 3], **exact(16, proration_bounds='none'))
    data['focus_ids'] = []  # Only the three open sessions below are editable.
    open_sessions(data, ('2026-09-28', '08:00'), ('2026-09-29', '08:00'), ('2026-09-30', '08:00'))
    result = cp_sat.generate(copy.deepcopy(data), time_budget_seconds=10, deterministic=True)
    assert result['status'] != 'candidate_feasible', result['status']
    shortfalls = [(d['required'], d['available_upper_bound']) for d in result.get('diagnostics', [])
                  if d['code'] == 'QUOTA_STRUCTURAL_SHORTFALL' and d['person_id'] == pid]
    assert shortfalls == [(16, 3)], result.get('diagnostics')
    rows = by_comparison(evaluate(data)['quota_report']['rows'], policy)
    assert [(rows[side]['amount'], rows[side]['status']) for side in ('minimum', 'maximum')] == [
        (16, 'below_minimum'), (16, 'met')]


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('change', [{'proration_basis': 'rotation_weekdays'}, {'proration_weekdays': [2, 3]}])
def test_distinct_exact_calendars_keep_both_pairs_in_either_order(working_data, reverse, change, partial_start):
    from .test_rule_lines import line, person, rule

    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    broad = line(numbers={'min': {'value': 5}, 'max': {'value': 5}})
    named = line(who=person(pid), numbers={'min': {'value': 10}, 'max': {'value': 10}},
                 settings={'block_quota': change})
    lines = [named, broad] if reverse else [broad, named]
    settings = catalogue(None)['settings']
    data['policies'] = [rule('duties_per_period', *lines, settings=settings,
                             department_id=data['workspace']['department_id'])]
    for start in ('08:00', '13:00', '18:00'):
        duty(data, pid, '2026-09-30', start=start, end=f'{int(start[:2]) + 4:02d}:00')
    _, rows = report(data)
    if not data['availability']:
        assert sorted((r['comparison'], r['amount']) for r in rows if r['person_id'] == pid) == [
            (side, amount) for side in ('maximum', 'minimum') for amount in (5, 10)]
        return
    higher = 10 if 'proration_weekdays' in change else 4
    assert sorted((r['comparison'], r['amount'], r['status']) for r in rows if r['person_id'] == pid) == [
        ('maximum', 2, 'above_maximum'), ('maximum', higher, 'met'),
        ('minimum', 2, 'met'), ('minimum', higher, 'below_minimum')]


def test_explicit_maxima_have_distinct_finding_identities_and_fixed_minimum_can_conflict(working_data, partial_start):
    from packages.domain.validation import finding_observations

    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    for index, days in enumerate(([6, 0, 2], [6, 1, 2])):
        quota(data, pid, name=str(index), comparison='range', amount=7, maximum_amount=9,
              proration_bounds='maximum', proration_weekdays=days)
    for day in ('2026-09-30', '2026-10-01'):
        for start in ('08:00', '13:00'):
            duty(data, pid, day, start=start, end=f'{int(start[:2]) + 4:02d}:00')
    checked, rows = report(data)
    if not data['availability']:
        assert sorted((r['amount'], r['status']) for r in rows) == [(7, 'below_minimum')] * 2 + [(9, 'met')] * 2
        return
    assert sorted((r['amount'], r['status'], r['proration']['status']) for r in rows) == [
        (3, 'above_maximum', 'prorated')] * 2 + [(7, 'below_minimum', 'fixed')] * 2
    assert len({f['detail']['quota_bound'] for f in finding_observations(checked)
                if f['code'] == 'QUOTA_ABOVE_MAXIMUM'}) == 2
    for record in csv_records(checked):
        assert 'maxima are unchanged' not in record['basis']
        assert float(record['proration_remaining']) == (3 if record['comparison'] == 'minimum' else 0)


def test_outside_population_retains_only_a_maximum_and_no_exact_demand(working_data):
    data, pid = working_data
    data['applied_planning_population'] = []
    quota(data, pid, **exact(2))
    _, [row] = report(data)
    assert row['comparison'] == 'maximum' and row['amount'] == 2
    assert 'effective_minimum' not in row['proration'] and 'exactly' not in row['display']


@pytest.mark.parametrize('field', schemas.QUOTA_PRORATION_FIELDS)
def test_null_direct_keys_and_inherited_settings_cannot_escape_admission(monkeypatch, field):
    monkeypatch.setattr(schemas, 'QUOTA_PRORATION_WRITES', False)
    with pytest.raises(ValidationError, match='read-only'):
        PolicyDefinition.model_validate({'rule': {**BASE, field: None}})
    assert schemas.has_quota_policy({'lines': [{'source_default': {'settings': {'block_quota': {field: None}}}}]})


def test_positive_maximum_only_scales_without_creating_demand(working_data, partial_start):
    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    quota(data, pid, comparison='maximum', amount=7, proration_bounds='maximum', rounding='down')
    checked, [row] = report(data)
    amount = 2 if data['availability'] else 7
    assert (row['comparison'], row['amount'], row['actual'], row['status']) == ('maximum', amount, 0, 'met')
    assert 'effective_minimum' not in row['proration']
    [record] = csv_records(checked)
    assert record['proration_effective_maximum'] == str(amount) and not record['proration_effective_minimum']


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('amounts', [(5, 2), (2, 5)])
@pytest.mark.parametrize('calendar', [{}, {'proration_basis': 'rotation_weekdays'}, {'proration_weekdays': [2, 3]}])
def test_fixed_exact_specificity_replaces_both_bounds_only_for_the_same_calendar(working_data, reverse, amounts, calendar):
    from .test_rule_lines import line, person, rule

    data, pid = working_data
    broad, named = amounts
    lines = [line(numbers={'min': {'value': broad}, 'max': {'value': broad}}),
             line(who=person(pid), numbers={'min': {'value': named}, 'max': {'value': named}},
                  settings={'block_quota': calendar})]
    if reverse:
        lines.reverse()
    data['policies'] = [rule('duties_per_period', *lines, settings=catalogue(None, proration_bounds='none')['settings'],
                             department_id=data['workspace']['department_id'])]
    _, rows = report(data)
    assert sorted((r['comparison'], r['amount']) for r in rows if r['person_id'] == pid) == sorted(
        (side, amount) for side in ('minimum', 'maximum') for amount in (amounts if calendar else [named]))


def test_fractional_hours_and_calendar_provenance_reach_fix_list_and_export(working_data, partial_start):
    from packages.domain.rota_summary import fix_list, fix_list_context

    data, pid = working_data
    partial_start(data, pid, '2026-09-30')
    for basis in ('department_days', 'rotation_weekdays'):
        quota(data, pid, name=basis, metric='scheduled_hours', rounding='up', proration_bounds='minimum',
              proration_basis=basis, proration_weekdays=[6, 0, 2])
    checked, rows = report(data)
    if not data['availability']:
        assert [r['amount'] for r in rows] == [1, 1]
        assert [r['window_required_now'] for r in csv_records(checked)] == ['1.0', '1.0']
        return
    assert len(rows) == 2 and all(r['amount'] == 0.3333 and 'four decimal places' in r['display'] for r in rows)
    causes = fix_list(checked, {'places_filled': 0, 'places_needed': 1, 'places_open': 1},
                      context=fix_list_context(data))['causes']
    explanations = [e['explanation'] for c in causes for e in c['evidence'] if e.get('explanation')]
    assert explanations and all('four decimal places 0.3333' in text and 'rounded up' not in text for text in explanations)
    assert {(r['proration_basis'], r['proration_weekdays'], r['proration_calendar_id'], r['proration_eligible_dates'])
            for r in csv_records(checked)} == {
                (basis, '0 2 6', data['department']['operating_calendar_id'], '2026-09-30')
                for basis in ('department_days', 'rotation_weekdays')}
    data['policies'] = []
    quota(data, pid, metric='scheduled_hours', amount=5, proration_weekdays=[6, 0, 2])
    checked, [row] = report(data)
    assert row['amount'] == 1.6667
    causes = fix_list(checked, {'places_filled': 0, 'places_needed': 1, 'places_open': 1},
                      context=fix_list_context(data))['causes']
    assert any('four decimal places 1.6667' in (e.get('explanation') or '') for c in causes for e in c['evidence'])
    [legacy] = csv_records(checked)
    assert not any(column.startswith('proration_') for column in legacy)


@pytest.mark.parametrize('level', ['mandatory', 'medium'])
def test_explicit_live_zero_uses_the_donor_level_without_emitting_its_amount(working_data, level):
    from apps.api.workspace_baselines import _overlay_zero_limits
    from packages.domain.conditions import active_rules
    from packages.domain.solver_rules import compatibility_issues
    from .test_rule_lines import line, person, rule

    data, pid = working_data
    donor = line(numbers={'max': {'value': 4, 'level': level}})
    zero = line(who=person(pid), numbers={'max': {'value': 0, 'level': None}})
    source = rule('duties_per_period', donor, zero, department_id=data['workspace']['department_id'],
                  settings={'block_quota': {**WEEK, 'proration_bounds': 'maximum'}})
    original = copy.deepcopy(source)
    for captured in ([], [source]):
        projected = _overlay_zero_limits(captured, [source])
        assert not compatibility_issues({**data, 'policies': projected})
        live = [p['definition'] for p in active_rules(projected) if p.get('_live_zero')]
        assert [(d['rule']['amount'], d['severity']) for d in live] == (
            [(0, 'mandatory')] if level == 'mandatory' else [])
        if captured:
            assert [(p['definition']['rule']['amount'], p['definition']['severity']) for p in active_rules(projected)
                    if p['template_line']['id'] == donor['id']] == [(4, 'mandatory' if level == 'mandatory' else 'advisory')]
    assert source == original


def assert_inconsistent_pair(data):
    before = copy.deepcopy(data)
    result = evaluate(data, quota_only=True)
    assert data == before
    assert not result['quota_report']['complete']
    assert not result['quota_report']['rows']
    assert 'QUOTA_PRORATION_UNRESOLVED' in {f['code'] for f in result['findings']}


@pytest.mark.parametrize('change', [{'maximum_amount': 9}, {'maximum_amount': None}, {'target_amount': 7},
                                    {'target_strength': 'medium'}, {'comparison': 'minimum'}])
def test_exact_requires_one_amount_before_splitting(working_data, change):
    data, pid = working_data
    data['workspace']['starts_on'] = '2026-09-28'
    policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    policy['definition']['rule'].update(change)
    assert_inconsistent_pair(data)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('fault', ['minimum', 'maximum', 'scope', 'window', 'severity', 'target',
                                   'amount', 'rounding', 'proration_bounds', 'metric', 'starts_on',
                                   'overtime', 'workload_mode', 'proration_weekdays'])
def test_expanded_exact_pair_is_indivisible(working_data, reverse, fault):
    from packages.domain.quotas import applicable_policies

    data, pid = working_data
    data['workspace']['starts_on'] = '2026-09-28'
    quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    pair = [copy.deepcopy(p) for p in applicable_policies(data)]
    assert [p['definition']['rule']['comparison'] for p in pair] == ['minimum', 'maximum']
    second = pair[1]['definition']
    if fault in ('minimum', 'maximum'):
        pair.pop(int(fault == 'maximum'))
    elif fault == 'scope':
        second['scope']['weekdays'] = [0]
    elif fault == 'window':
        pair[1]['_quota_full_window'] = ('2026-09-28', '2026-10-04')
    elif fault == 'severity':
        second['severity'] = 'advisory'
    elif fault == 'target':
        target = copy.deepcopy(pair[0])
        target['definition']['rule'].update(comparison='target', workload_mode=None)
        pair.append(target)
    else:
        second['rule'][fault] = {'amount': 9, 'rounding': 'down', 'proration_bounds': 'none',
            'metric': 'hours', 'starts_on': '2026-09-28', 'overtime': 'include',
            'workload_mode': None, 'proration_weekdays': [0, 1]}[fault]
    data['_quota_policies'] = pair[::-1] if reverse else pair
    assert_inconsistent_pair(data)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('missing', [None, 'default', 0, 1])
def test_exact_pairs_cannot_borrow_a_bound_from_another_line(working_data, reverse, missing):
    from packages.domain.quotas import applicable_policies

    data, pid = working_data
    quota(data, pid, **exact(7))
    policies = applicable_policies(data)
    copies = []
    expected = {}
    for index, amount in [('default', 7), (0, 5), (1, 3)]:
        for source in policies:
            row = copy.deepcopy(source)
            rule = row['definition']['rule']
            if index == missing and rule['comparison'] == 'maximum':
                continue
            if index != 'default':
                row['template_line'] = {'line': index}
            rule['amount'] = amount
            copies.append(row)
        if index != missing:
            expected[None if index == 'default' else index] = amount
    data['_quota_policies'] = copies[::-1] if reverse else copies
    before = copy.deepcopy(data)
    result = evaluate(data, quota_only=True)
    report = result['quota_report']
    assert report['complete'] == (missing is None)
    assert len(report['rows']) == 2 * len(expected)
    assert {(r['line'], r['comparison'], r['amount']) for r in report['rows']} == {
        (line, side, amount) for line, amount in expected.items() for side in ('minimum', 'maximum')}
    assert data == before


@pytest.mark.parametrize('fault', ['target_calculation', 'prorate_department_days'])
@pytest.mark.parametrize('mode', ['exact', 'independent'])
def test_explicit_proration_cannot_compete_with_target_arithmetic(working_data, fault, mode):
    data, pid = working_data
    policy = quota(data, pid, **(exact(7) if mode == 'exact' else {'amount': 7, 'proration_bounds': 'minimum'}))
    policy['definition']['rule'][fault] = {} if fault == 'target_calculation' else True
    assert_inconsistent_pair(data)


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('source', ['conflict', 'kind', 'shared', 'implicit'])
def test_exact_pair_binds_one_reported_source_before_calculation(working_data, monkeypatch, reverse, source):
    from packages.domain import quotas

    data, pid = working_data
    policy = quota(data, pid, proration_weekdays=[6, 0, 1, 2], rounding='up', **exact(7))
    lower, upper = quotas.applicable_policies(data)
    reported = policy['id'] if source == 'implicit' else uid('source-x')
    lower = {**lower, '_source_policy_id': reported}
    upper = {**upper, 'count_bucket': []}
    if source != 'implicit':
        upper['_source_policy_id'] = uid('source-y') if source == 'conflict' else reported
    if source == 'kind':
        upper['_fact_source'] = True
    data['_quota_policies'] = [upper, lower] if reverse else [lower, upper]
    if source in ('conflict', 'kind'):
        def no_calculation(*args, **kwargs):
            pytest.fail('Inconsistent sources reached quota calculation')
        monkeypatch.setattr(quotas, 'window_proration', no_calculation)
        assert_inconsistent_pair(data)
    else:
        result = evaluate(data, quota_only=True)['quota_report']
        assert result['complete']
        assert sorted((r['policy_id'], r['comparison'], r['amount']) for r in result['rows']) == [
            (reported, 'maximum', 7), (reported, 'minimum', 7)]

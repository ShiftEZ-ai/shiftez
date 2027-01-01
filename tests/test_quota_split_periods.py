"""A split accounting period keeps one obligation and counts each issued duty once."""
import copy
from datetime import date, timedelta
from fractions import Fraction
import math
import sys
import time

import pytest

from packages.contracts.schemas import DateSetInput, QuotaProration
from packages.domain import quotas
from packages.domain.conditions import scope_matches_throughout
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as basic_generate
from packages.domain.quotas import planned_amount, window_proration
from packages.domain.time import aware
from packages.domain.validation import evaluate, index_person_rows
from .test_exact_workload_proration import csv_records, duty, exact
from .test_finding_causes import cause_data, cause_snapshot, type_definition, uid
from .test_quota_working_day_proration import add_quota, checked_row, working_data

# The fixture calendar works Sunday to Thursday; 2026-09-27 is a Sunday.
WEEK = ('2026-09-27', '2026-10-04')
FOUR_DAYS = [6, 0, 1, 2]


def period(data, first, last):
    """Plan only [first, last), keeping the fixture's duty when it lies inside."""
    data['workspace'].update(starts_on=first, ends_on=last)
    data['shifts'] = [row for row in data['shifts'] if first <= row['start'][:10] < last]
    data['focus_ids'] = [row['id'] for row in data['shifts']]


def open_shift(data, day, *, start='08:00', end='12:00', end_day=None, workspace_id=None, tag='open'):
    """Add an unassigned shift with an open staff requirement so schedulers want to fill it."""
    template = copy.deepcopy(data['shifts'][0])
    stop_day = end_day or day
    row = {**template, 'id': uid(f'{tag}-{day}-{start}'),
           'start': f'{day}T{start}:00+02:00', 'end': f'{stop_day}T{end}:00+02:00',
           'participants': []}
    if workspace_id is not None:
        row['workspace_id'] = workspace_id
    else:
        data['focus_ids'].append(row['id'])
    data['shifts'].append(row)
    return row


def date_scope(data, kind, day):
    """A rule for one date, named directly or through a date set."""
    if kind == 'date':
        line = {'field': 'date', 'op': 'is', 'value': day}
    else:
        ident = uid('counted-dates')
        data['date_sets'][ident] = {'id': ident, **DateSetInput(name='Synthetic counted dates', entries=[
            {'id': uid('counted-date'), 'name': 'Synthetic date', 'first_day': day, 'last_day': day}]).model_dump(mode='json')}
        line = {'field': 'date_set_ids', 'op': 'any', 'values': [ident]}
    return {'conditions': {'match': 'all', 'conditions': [line]}}


@pytest.mark.parametrize('basis', ['department_days', 'rotation_weekdays'])
@pytest.mark.parametrize('policy', [{'comparison': 'minimum'}, {'comparison': 'target'},
                                    {'comparison': 'minimum', 'proration_bounds': 'minimum', 'rounding': 'up'},
                                    {'comparison': 'minimum', 'proration_bounds': 'both', 'rounding': 'up'}],
                         ids=['minimum', 'target', 'explicit-min', 'explicit-both'])
@pytest.mark.parametrize('first,last,code', [('2026-09-29', '2026-10-04', 'MIN_NOT_MET'),
                                             ('2026-09-28', '2026-10-04', 'MIN_NOT_MET'),
                                             ('2026-09-27', '2026-09-28', None),
                                             ('2026-09-27', '2026-09-29', 'UNREACHABLE_MIN_HEADROOM')],
                         ids=['from-tuesday', 'from-monday', 'sunday-only', 'through-monday'])
def test_a_monday_minimum_can_only_carry_until_monday_passes(working_data, basis, policy, first, last, code):
    data, pid = working_data
    period(data, first, last)
    add_quota(data, pid, amount=2, scope={'weekdays': [0]}, proration_basis=basis, **policy)
    frozen = copy.deepcopy(data)
    checked, row = checked_row(data)
    assert data == frozen
    assert (row['amount'], row['actual']) == (2, 0)
    if policy['comparison'] == 'target':
        assert row['status'] == 'below_target' and not row.get('proration')
        return
    proration = row['proration']
    assert (proration['working_days'], proration['full_working_days'], proration['weekdays']) == (1, 1, [0])
    assert 'unmatched_days' not in proration
    QuotaProration.model_validate(proration)
    decision = proration['window']
    assert decision.get('code') == code
    assert (decision['remaining_tail_capacity'], decision['required_now']) == ((0, 2) if code else (None, 0))
    assert row['status'] == ('below_minimum' if code else 'met')
    assert [f['severity'] for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM'] == (['error'] if code else [])


@pytest.mark.parametrize('settings', [
    {'comparison': 'maximum', 'amount': 2},
    {'comparison': 'maximum', 'amount': 2, 'proration_bounds': 'maximum', 'rounding': 'up'},
    {'comparison': 'maximum', 'amount': 2, 'proration_bounds': 'both', 'rounding': 'up'},
    exact(2, rounding='up'),
    {'comparison': 'range', 'amount': 1, 'maximum_amount': 2, 'proration_bounds': 'both', 'rounding': 'up'},
    {'comparison': 'range', 'amount': 1, 'maximum_amount': 2},
], ids=['legacy-max', 'explicit-max', 'explicit-both-max', 'explicit-exact', 'explicit-range', 'legacy-range'])
@pytest.mark.parametrize('filter_kind', ['weekday', 'date', 'date_set'])
def test_published_monday_fills_the_cap_without_forbidding_unrelated_duties_across_engines(working_data, settings, filter_kind):
    """Two published Monday duties fill the cap. The open Tuesday and Thursday duties still need cover."""
    data, pid = working_data
    # Only one person eligible so both schedulers must assign pid to fill the Thursday duty.
    data['people'] = {pid: data['people'][pid]}
    data['memberships'] = [m for m in data['memberships'] if m['person_id'] == pid]
    data['eligibilities'] = [e for e in data['eligibilities'] if e['person_id'] == pid]
    period(data, '2026-09-29', WEEK[1])
    tuesday = open_shift(data, '2026-09-29', start='08:00', end='12:00', tag='tue')
    scope = {'weekdays': [0]} if filter_kind == 'weekday' else date_scope(data, filter_kind, '2026-09-28')
    earlier = uid('published-monday')
    data['quota_context'].update(planned_publication_intervals=[(WEEK[0], '2026-09-29')],
        publications=[{'publication_id': uid('pub-monday'), 'sequence': 1, 'workspace_id': earlier}])
    duty(data, pid, '2026-09-28', workspace_id=earlier)
    duty(data, pid, '2026-09-28', start='13:00', end='17:00', workspace_id=earlier)
    add_quota(data, pid, scope=scope, **settings)

    # 1. Real evaluate() with duties already placed on Tuesday and Thursday: no shortfall and no cap breach.
    placed = copy.deepcopy(data)
    for shift in placed['shifts']:
        if shift['participants']:
            continue
        shift['participants'] = [{'id': uid('p-' + shift['id']), 'person_id': pid,
                                  'start': shift['start'], 'end': shift['end'], 'participation': 'staff'}]
    checked = evaluate(placed)
    assert checked['quota_report']['complete'], checked['findings']
    assert not any(f['code'].startswith('QUOTA_') for f in checked['findings']), checked['findings']
    assert len(checked['quota_report']['rows']) == (2 if settings['comparison'] == 'range' else 1)
    for row in checked['quota_report']['rows']:
        assert row['status'] == 'met' and row['actual'] == 2, row
        assert row['amount'] == (settings['amount'] if row['comparison'] == 'minimum' else 2)

    # 2. Real CP-SAT and bounded-greedy generation: both assign the open Tuesday and Thursday duties freely.
    expected_ids = {tuesday['id'], data['shifts'][0]['id']}
    for engine in (cp_sat_generate, basic_generate):
        result = engine(copy.deepcopy(data), 5, deterministic=True)
        assert result['status'] == 'candidate_feasible', (engine.__module__, result)
        assigned = {a['shift_id'] for a in result.get('additions') or () if a['participant']['person_id'] == pid}
        assert assigned == expected_ids, (engine.__module__, assigned, expected_ids)
        assert not any(f['code'].startswith('QUOTA_') for f in result['validation']['findings'])


def test_leave_on_another_weekday_keeps_the_whole_monday_amount(working_data):
    data, pid = working_data
    data['availability'] = [{'id': uid('tuesday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-09-29T00:00:00+02:00', 'end': '2026-09-30T00:00:00+02:00'}]
    add_quota(data, pid, amount=6, scope={'weekdays': [0]})
    _, row = checked_row(data)
    assert row['amount'] == 6 and not row.get('proration')


def test_a_full_week_away_on_the_only_monday_asks_for_nothing(working_data):
    data, pid = working_data
    data['availability'] = [{'id': uid('monday-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-09-28T00:00:00+02:00', 'end': '2026-09-29T00:00:00+02:00'}]
    add_quota(data, pid, amount=6, scope={'weekdays': [0]})
    _, row = checked_row(data)
    assert (row['amount'], row['status'], row['proration']['working_days']) == (0, 'met', 0)


@pytest.mark.parametrize('first,last,amount', [('2026-09-27', '2026-10-02', 0), ('2026-10-02', '2026-10-04', 3),
                                               ('2026-10-03', '2026-10-04', 3)])
def test_weekend_rule_carries_until_the_named_closed_days(working_data, first, last, amount):
    data, pid = working_data
    period(data, first, last)
    add_quota(data, pid, amount=3, scope={'weekdays': [4, 5]})
    _, row = checked_row(data)
    assert (row['amount'], row['proration']['window']['required_now']) == (3, amount)


@pytest.mark.parametrize('first', ['2026-09-28', '2026-09-29'])
def test_a_dated_condition_limits_the_days_like_a_weekday(working_data, first):
    data, pid = working_data
    period(data, first, WEEK[1])
    add_quota(data, pid, amount=1, scope={'conditions': {'match': 'all', 'conditions': [
        {'field': 'date', 'op': 'is', 'value': '2026-09-28'}]}})
    _, row = checked_row(data)
    assert (row['amount'], row['status']) == (1, 'below_minimum')


# ---- Invariant (b): unreachable WHOLE period keeps its mandatory finding (legacy & explicit) ----

@pytest.mark.parametrize('settings', [
    {},
    {'proration_basis': 'rotation_weekdays'},
    {'proration_bounds': 'minimum', 'rounding': 'up'},
    {'proration_bounds': 'both', 'rounding': 'up'},
    {'proration_bounds': 'minimum', 'proration_basis': 'rotation_weekdays', 'rounding': 'up'},
], ids=['legacy', 'legacy-rotation', 'explicit-min', 'explicit-both', 'explicit-rotation'])
def test_unreachable_whole_period_keeps_mandatory_shortfall_end_to_end(working_data, settings):
    """Invariant (b): a whole period whose scope intersects a weekday with a mismatched date set keeps its shortfall."""
    data, pid = working_data
    # Full week [2026-09-27, 2026-10-04); scope requires Monday (weekday 0) AND Wednesday's date set (2026-09-30):
    # zero dates in the entire week can satisfy both, yet the mandatory minimum stays an error in legacy & explicit.
    scope = {**date_scope(data, 'date_set', '2026-09-30'), 'weekdays': [0]}
    add_quota(data, pid, amount=2, scope=scope, **settings)
    checked, row = checked_row(data)
    assert (row['amount'], row['status']) == (2, 'below_minimum'), row
    short = [f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert len(short) == 1 and short[0]['severity'] == 'error' and short[0]['detail']['amount'] == 2
    if 'proration_bounds' in settings:
        assert row['proration']['status'] == 'full' and row['proration']['effective_minimum'] == 2
        QuotaProration.model_validate(row['proration'])
    cp_result = cp_sat_generate(copy.deepcopy(data), 5, deterministic=True)
    assert (cp_result['status'], cp_result['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), cp_result
    basic_result = basic_generate(copy.deepcopy(data), 5, deterministic=True)
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' and f['severity'] == 'error'
               for f in basic_result['validation']['findings'])


@pytest.mark.parametrize('settings', [
    {},
    {'proration_basis': 'rotation_weekdays'},
    {'proration_bounds': 'minimum', 'rounding': 'up'},
    {'proration_bounds': 'both', 'rounding': 'up'},
], ids=['legacy', 'legacy-rotation', 'explicit-min', 'explicit-both'])
@pytest.mark.parametrize('kind', ['date', 'date_set', 'weekday'])
def test_unreachable_whole_period_window_proration_never_silences_mandatory_minimum(working_data, settings, kind):
    """Unlike f36774918, a whole period with zero matching dates/weekdays retains the mandatory minimum."""
    data, pid = working_data
    if kind == 'weekday':
        period(data, '2026-09-27', '2026-09-30')
        quota = add_quota(data, pid, amount=6, starts_on='2026-09-27', ends_on='2026-09-30',
                          window_alignment='rolling', scope={'weekdays': [3]}, **settings)
        quota['_quota_full_window'] = ('2026-09-27', '2026-09-30')
    else:
        quota = add_quota(data, pid, amount=6, scope=date_scope(data, kind, '2026-10-20'), **settings)
        quota['_quota_full_window'] = WEEK
    effective, proration = window_proration(data, quota, pid, 6, {}, [10_000])
    assert effective == 6, (effective, proration)
    if 'proration_bounds' in settings:
        assert proration['status'] == 'full' and proration['effective_minimum'] == 6
        QuotaProration.model_validate(proration)


@pytest.mark.parametrize('settings', [
    {},
    {'proration_bounds': 'minimum', 'rounding': 'up'},
], ids=['legacy', 'explicit'])
def test_whole_week_closed_weekday_mandatory_minimum_keeps_shortfall(working_data, settings):
    """A full week with a mandatory Friday minimum (closed on Sun–Thu calendar) still reports its shortfall."""
    data, pid = working_data
    add_quota(data, pid, amount=3, scope={'weekdays': [4]}, **settings)
    checked, row = checked_row(data)
    assert (row['amount'], row['status']) == (3, 'below_minimum')
    assert any(f['code'] == 'QUOTA_BELOW_MINIMUM' and f['severity'] == 'error' for f in checked['findings'])


# ---- Chosen proration weekdays divergence warning ----

@pytest.mark.parametrize('settings', [{}, {'proration_bounds': 'minimum', 'rounding': 'up'}], ids=['legacy', 'explicit'])
def test_chosen_proration_weekdays_are_kept_and_their_divergence_is_shown(working_data, settings):
    data, pid = working_data
    period(data, '2026-09-29', WEEK[1])
    add_quota(data, pid, amount=1, scope={'weekdays': [0]}, proration_weekdays=[6, 0, 1, 2, 3], **settings)
    checked, row = checked_row(data)
    # The department's alternative basis decides the amount. Four of its five days hold no Monday duty.
    assert (row['amount'], row['proration']['working_days'], row['proration']['full_working_days']) == (1, 5, 5)
    assert row['proration']['unmatched_days'] == 4
    assert '4 without a duty this rule counts' in row['display']
    [record] = csv_records(checked)
    assert record['proration_unmatched_days'] == '4'
    QuotaProration.model_validate(row['proration'])
    add_quota(data, pid, amount=1, scope={'weekdays': [0]}, proration_weekdays=[0], **settings)
    _, row = checked_row(data)
    assert row['amount'] == 1 and 'unmatched_days' not in row['proration']


# ---- Invariant (c): split-draft parity & night-shift spillover consistency ----

def target_parts(data, pid, amount, cuts, **settings):
    """Each part's amount when every earlier part is already planned, as adjacent rotas are."""
    quota = add_quota(data, pid, amount=amount, comparison='target', **settings)
    quota['_quota_full_window'] = WEEK
    edges, parts = [WEEK[0], *cuts, WEEK[1]], []
    for first, last in zip(edges, edges[1:]):
        period(data, first, last)
        data['quota_context']['planned_publication_intervals'] = [
            span for span in zip(edges, edges[1:]) if span[1] <= first]
        parts.append(window_proration(data, quota, pid, amount, {}, [10_000]))
    return parts


def test_five_over_four_days_is_not_rounded_per_draft(working_data):
    data, pid = working_data
    (first, original), (second, proration) = target_parts(data, pid, 5, ['2026-09-28'], proration_weekdays=FOUR_DAYS)
    assert (first, second) == (5, 5) and original == proration
    assert (proration['working_days'], proration['full_working_days']) == (4, 4)
    assert 'earlier_days' not in proration and 'earlier_amount' not in proration
    QuotaProration.model_validate(proration)


@pytest.mark.parametrize('settings', [{}, {'proration_weekdays': FOUR_DAYS}, {'proration_basis': 'rotation_weekdays'},
                                      {'metric': 'scheduled_hours'}], ids=['days', 'chosen', 'rotation', 'hours'])
def test_every_split_preserves_the_same_target(working_data, settings):
    data, pid = working_data
    days = [(date(2026, 9, 27) + timedelta(days=n)).isoformat() for n in range(1, 7)]
    for amount in (1, 2, 5, 7):
        for cuts in ([day] for day in days):
            assert [part for part, _ in target_parts(data, pid, amount, cuts, **settings)] == [amount] * 2, cuts
        assert [part for part, _ in target_parts(data, pid, amount, days, **settings)] == [amount] * 7


def test_empty_neighbour_cannot_earn_an_automatic_share(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    add_quota(data, pid, amount=5, comparison='target', proration_weekdays=FOUR_DAYS)
    _, row = checked_row(data)
    before = row
    data['quota_context']['planned_publication_intervals'] = [('2026-09-27', '2026-09-28')]
    checked, row = checked_row(data)
    assert row == before and (row['amount'], row['actual']) == (5, 0)
    [record] = csv_records(checked)
    assert float(record['amount']) == 5
    assert 'proration_earlier_days' not in record and 'proration_earlier_amount' not in record
    assert row['display'] == '0 of 5 (4 of 4 days on selected weekdays)'


def test_split_draft_parity_across_evaluate_cp_sat_generation_and_csv(working_data):
    """The second draft owes five less the actual work published in the first."""
    base, pid = working_data
    type_definition(base, requirements=[])  # Duties are driven strictly by the quota, not session cover.
    base['people'] = {pid: base['people'][pid]}
    base['memberships'] = [m for m in base['memberships'] if m['person_id'] == pid]
    base['eligibilities'] = [e for e in base['eligibilities'] if e['person_id'] == pid]

    # An advisory target can use all three Sunday sessions before the draft ends.
    d1 = copy.deepcopy(base)
    period(d1, '2026-09-27', '2026-09-28')
    d1['shifts'], d1['focus_ids'] = [], []
    template = copy.deepcopy(base['shifts'][0])
    for start, end in (('08:00', '10:00'), ('11:00', '13:00'), ('14:00', '16:00')):
        s = {**copy.deepcopy(template), 'id': uid('d1-' + start), 'participants': [],
             'start': f'2026-09-27T{start}:00+02:00', 'end': f'2026-09-27T{end}:00+02:00'}
        d1['shifts'].append(s)
        d1['focus_ids'].append(s['id'])
    add_quota(d1, pid, amount=5, comparison='target', proration_weekdays=FOUR_DAYS)
    _, row1 = checked_row(d1)
    assert (row1['actual'], row1['amount']) == (0, 5)

    d2 = copy.deepcopy(base)
    period(d2, '2026-09-28', WEEK[1])
    d2['shifts'], d2['focus_ids'] = [], []
    for day in ('2026-09-28', '2026-09-29', '2026-09-30', '2026-10-01'):
        s = {**copy.deepcopy(template), 'id': uid('d2-' + day), 'participants': [],
             'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00'}
        d2['shifts'].append(s)
        d2['focus_ids'].append(s['id'])
    d2['quota_context']['planned_publication_intervals'] = [('2026-09-27', '2026-09-28')]
    earlier_ws = uid('issued-part-1')
    d2['quota_context']['publications'] = [{'publication_id': uid('pub-1'), 'sequence': 1, 'workspace_id': earlier_ws}]
    for start, end in (('08:00', '10:00'), ('11:00', '13:00')):
        duty(d2, pid, '2026-09-27', start=start, end=end, workspace_id=earlier_ws)
    e2 = copy.deepcopy(d2)
    duty(d2, pid, '2026-09-27', start='14:00', end='16:00', workspace_id=earlier_ws)
    add_quota(d2, pid, amount=5, comparison='target', proration_weekdays=FOUR_DAYS)
    checked2, row2 = checked_row(d2)
    assert (row2['actual'], row2['amount'], row2['difference']) == (3, 5, -2)
    [rec2] = csv_records(checked2)
    assert tuple(float(rec2[key]) for key in ('actual', 'amount', 'difference')) == (3, 5, -2)

    for engine in (cp_sat_generate, basic_generate):
        r1 = engine(copy.deepcopy(d1), 5, deterministic=True)
        r2 = engine(copy.deepcopy(d2), 5, deterministic=True)
        assert r1['status'] == 'candidate_feasible' and r2['status'] == 'candidate_feasible'
        c1 = sum(1 for a in r1.get('additions') or () if a['participant']['person_id'] == pid)
        c2 = sum(1 for a in r2.get('additions') or () if a['participant']['person_id'] == pid)
        assert (c1, c2, c1 + c2) == (3, 2, 5), (engine.__module__, c1, c2)

    # Explicit exact workload split: Draft 1 -> 2; Draft 2 with Draft 1's 2 issued duties -> total 5, remaining 3.
    e1 = copy.deepcopy(d1)
    e1['department']['open_window_min_mode'] = 'eager_proportional_pacing'
    add_quota(e1, pid, proration_weekdays=FOUR_DAYS, **exact(5, rounding='up'))
    bounds = {r['comparison']: r for r in evaluate(e1)['quota_report']['rows']}
    assert bounds['minimum']['amount'] == bounds['maximum']['amount'] == 5
    assert bounds['minimum']['proration']['window']['required_now'] == 2
    for engine in (cp_sat_generate, basic_generate):
        r1 = engine(copy.deepcopy(e1), 5, deterministic=True)
        assert r1['status'] == 'candidate_feasible'
        assert sum(1 for a in r1.get('additions') or () if a['participant']['person_id'] == pid) == 2

    add_quota(e2, pid, proration_weekdays=FOUR_DAYS, **exact(5, rounding='up'))
    checked_e2 = evaluate(e2)
    rows_e2 = {r['comparison']: r for r in checked_e2['quota_report']['rows']}
    assert (rows_e2['minimum']['amount'], rows_e2['minimum']['proration']['commitments'],
            rows_e2['minimum']['proration']['remaining']) == (5, 2, 3)
    assert (rows_e2['maximum']['amount'], rows_e2['maximum']['proration']['commitments'],
            rows_e2['maximum']['proration']['remaining']) == (5, 2, 3)
    for engine in (cp_sat_generate, basic_generate):
        r2 = engine(copy.deepcopy(e2), 5, deterministic=True)
        assert r2['status'] == 'candidate_feasible', (engine.__module__, r2)
        assert sum(1 for a in r2.get('additions') or () if a['participant']['person_id'] == pid) == 3, engine.__module__


def test_a_minimum_counts_its_neighbours_work_instead_of_giving_days_away(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    earlier = uid('issued-first-part')
    data['quota_context'].update(planned_publication_intervals=[('2026-09-27', '2026-09-28')],
        publications=[{'publication_id': uid('issued-part'), 'sequence': 1, 'workspace_id': earlier}])
    for start in ('08:00', '13:00'):
        duty(data, pid, '2026-09-27', start=start, end=f'{int(start[:2]) + 4}:00', workspace_id=earlier)
    add_quota(data, pid, amount=5, proration_weekdays=FOUR_DAYS)
    _, row = checked_row(data)
    assert (row['actual'], row['amount'], row['status']) == (2, 5, 'below_minimum')
    assert row['proration']['window']['carryover_remaining'] == 3


def test_session_days_share_a_target_like_working_days(working_data):
    data, pid = working_data
    period(data, '2026-09-28', WEEK[1])
    [template] = data['shifts']
    for day in ('2026-09-27', '2026-09-28', '2026-09-29'):  # With Thursday's duty: four matching days.
        extra = {**copy.deepcopy(template), 'id': uid('matching-' + day), 'start': f'{day}T08:00:00+02:00',
                 'end': f'{day}T12:00:00+02:00'}
        if day == '2026-09-27':
            extra['workspace_id'] = uid('issued-first-part')
        else:
            data['focus_ids'].append(extra['id'])
        data['shifts'].append(extra)
    data['quota_context'].update(planned_publication_intervals=[('2026-09-27', '2026-09-28')],
        publications=[{'publication_id': uid('issued-part'), 'sequence': 1, 'workspace_id': uid('issued-first-part')}])
    add_quota(data, pid, amount=5, comparison='target', proration_basis='countable_session_days')
    _, row = checked_row(data)
    assert (row['amount'], row['actual'], row['status']) == (5, 0, 'below_target')
    assert not row.get('proration')


def test_night_shift_spillover_matches_conditions_across_weekday_and_draft_boundaries(working_data):
    """Invariant (c): overnight duties crossing midnight stay consistent with conditions.py on weekday and split-draft edges."""
    base, pid = working_data
    base['people'] = {pid: base['people'][pid]}
    base['memberships'] = [m for m in base['memberships'] if m['person_id'] == pid]
    base['eligibilities'] = [e for e in base['eligibilities'] if e['person_id'] == pid]
    template = copy.deepcopy(base['shifts'][0])

    # 1. Sunday night (Sun 22:00 -> Mon 06:00) on a FULL week: matches conditions.py for weekdays=[0] vs date conditions.
    sun_night = {**copy.deepcopy(template), 'id': uid('sun-night'),
                 'start': '2026-09-27T22:00:00+02:00', 'end': '2026-09-28T06:00:00+02:00',
                 'participants': [{'id': uid('p-sun-night'), 'person_id': pid,
                                   'start': '2026-09-27T22:00:00+02:00', 'end': '2026-09-28T06:00:00+02:00',
                                   'participation': 'staff'}]}
    a, b = aware(sun_night['start']), aware(sun_night['end'])
    for scope, expected_actual in (
        ({'weekdays': [0]}, 1),
        (date_scope(base, 'date', '2026-09-28'), 0),
        (date_scope(base, 'date', '2026-09-27'), 1),
    ):
        d = copy.deepcopy(base)
        d['shifts'], d['focus_ids'] = [copy.deepcopy(sun_night)], [sun_night['id']]
        assert scope_matches_throughout(d, scope, pid, sun_night, a, b, rotation_at=a) == bool(expected_actual)
        add_quota(d, pid, amount=1, comparison='minimum', scope=scope)
        _, row = checked_row(d)
        assert row['actual'] == expected_actual, (scope, row)

    # 2. Sunday-only partial slice [Sun, Mon) with explicit Monday maximum (amount=2): Sunday night is NOT falsely banned.
    sun_slice = copy.deepcopy(base)
    period(sun_slice, '2026-09-27', '2026-09-28')
    sun_open = {**copy.deepcopy(sun_night), 'participants': []}
    sun_slice['shifts'], sun_slice['focus_ids'] = [sun_open], [sun_open['id']]
    add_quota(sun_slice, pid, amount=2, comparison='maximum', proration_bounds='maximum',
              rounding='up', scope={'weekdays': [0]})
    sun_placed = copy.deepcopy(sun_slice)
    sun_placed['shifts'][0]['participants'] = copy.deepcopy(sun_night['participants'])
    checked = evaluate(sun_placed)
    [row] = checked['quota_report']['rows']
    assert (row['amount'], row['actual'], row['status'], row['proration']['status']) == (2, 1, 'met', 'full')
    assert not any(f['code'].startswith('QUOTA_') for f in checked['findings'])
    for engine in (cp_sat_generate, basic_generate):
        res = engine(copy.deepcopy(sun_slice), 5, deterministic=True)
        assert res['status'] == 'candidate_feasible', (engine.__module__, res)
        assert [row['shift_id'] for row in res.get('additions') or ()] == [sun_open['id']], engine.__module__

    # 3. Adjacent-draft boundary: Monday night (Mon 22:00 -> Tue 06:00) in published Draft 1 [Sun, Tue),
    #    followed by Draft 2 [Tue, Sun). It counts once against either the exact bound or the target.
    earlier_ws = uid('issued-sun-mon')
    mon_night = {**copy.deepcopy(template), 'id': uid('mon-night'), 'workspace_id': earlier_ws,
                 'start': '2026-09-28T22:00:00+02:00', 'end': '2026-09-29T06:00:00+02:00',
                 'participants': [{'id': uid('p-mon-night'), 'person_id': pid,
                                   'start': '2026-09-28T22:00:00+02:00', 'end': '2026-09-29T06:00:00+02:00',
                                   'participation': 'staff'}]}
    d2_explicit = copy.deepcopy(base)
    period(d2_explicit, '2026-09-29', WEEK[1])
    d2_explicit['shifts'].append(copy.deepcopy(mon_night))
    d2_explicit['quota_context'].update(
        planned_publication_intervals=[('2026-09-27', '2026-09-29')],
        publications=[{'publication_id': uid('pub-sun-mon'), 'sequence': 1, 'workspace_id': earlier_ws}])
    add_quota(d2_explicit, pid, amount=1, comparison='minimum', proration_bounds='minimum',
              rounding='up', scope={'weekdays': [0]})
    _, row_exp = checked_row(d2_explicit)
    assert (row_exp['amount'], row_exp['actual'], row_exp['status'],
            row_exp['proration']['commitments'], row_exp['proration']['remaining']) == (1, 1, 'met', 1, 0)

    d2_target = copy.deepcopy(d2_explicit)
    add_quota(d2_target, pid, amount=5, comparison='target', proration_weekdays=FOUR_DAYS)
    _, row_tgt = checked_row(d2_target)
    assert (row_tgt['actual'], row_tgt['amount'], row_tgt['difference']) == (1, 5, -4)
    assert 'earlier_days' not in row_tgt['proration']


def test_planned_amount_rounds_the_running_total():
    assert planned_amount(5, 1, 4, math.ceil) == (Fraction(5, 4), 2, 0)
    assert planned_amount(5, 3, 4, math.ceil, earlier=1) == (Fraction(15, 4), 3, 2)
    assert planned_amount(2.5, 3, 4, math.ceil, earlier=1)[1:] == (1.5, 1)


@pytest.mark.parametrize('arguments,parts', [
    ((5, 3, 0), {'expected': (0, 0, 0)}),
    ((5, 3, -2), {'expected': (0, 0, 0)}),
    ((5, 3, 4), {'horizon': (2, 0), 'expected': (0, 0, 0)}),
    ((5, -3, 4), {'expected': (0, 0, 0)}),
    ((-5, 3, 4), {'expected': (0, 0, 0)}),
    ((5, 3, 4), {'earlier': -1, 'expected': (Fraction(15, 4), 4, 0)}),
    ((5, 9, 4), {'expected': (5, 5, 0)}),
    ((5, 3, 4), {'earlier': 3, 'expected': (Fraction(5, 4), 1, 4)}),
    ((5, 3, 4), {'earlier': 9, 'expected': (0, 0, 5)}),
    ((5, 4, 4), {'horizon': (9, 7), 'expected': (5, 5, 0)}),
    ((5, 4, 4), {'horizon': (-1, 7), 'expected': (0, 0, 0)}),
])
def test_planned_amount_stays_between_nothing_and_the_configured_amount(arguments, parts):
    expected = parts['expected']
    result = planned_amount(*arguments, math.ceil, **{k: v for k, v in parts.items() if k != 'expected'})
    assert result == expected
    assert result[1] + result[2] <= max(arguments[0], 0)


SIZES = (100, 200, 400)


def split_department(data, pid, basis, *, people, clinics):
    """Many people under one split target that names four weekdays, a skill and every clinic; one duty per clinic.
    Each person can work at one clinic and holds the skill only there, so every one of them needs a clinic search."""
    period(data, '2026-09-28', WEEK[1])
    department = data['workspace']['department_id']
    member = next(row for row in data['memberships'] if row['person_id'] == pid and row['department_id'] == department)
    person, template = data['people'][pid], copy.deepcopy(data['shifts'][0])
    service = data['services'][template['service_ids'][0]]
    audience = [uid(f'scale-person-{n}') for n in range(people)]
    services, skill = [uid(f'scale-clinic-{n}') for n in range(clinics)], uid('scale-skill')
    data['people'].update({ident: {**person, 'id': ident} for ident in audience})
    data['services'].update({ident: {**service, 'id': ident} for ident in services})
    data['capabilities'][skill] = {'id': skill, 'department_id': department, 'active': True, 'starts_on': '2020-01-01'}
    for n, ident in enumerate(audience):
        held = {'person_id': ident, 'department_id': department, 'service_id': services[n % clinics],
                'starts_on': '2020-01-01', 'ends_on': None}
        data['memberships'].append({**member, 'id': uid('scale-member-' + ident), 'person_id': ident})
        data['eligibilities'].append({**held, 'id': uid('scale-eligible-' + ident)})
        data['grants'].append({**held, 'id': uid('scale-grant-' + ident), 'capability_id': skill, 'revoked': False})
    earlier, data['shifts'], data['focus_ids'] = uid('scale-earlier-rota'), [], []
    for n, ident in enumerate(services):
        day = f'2026-09-{27 + n % 4}'  # Sunday lies in the earlier rota.
        row = {**copy.deepcopy(template), 'id': uid('scale-duty-' + ident), 'service_ids': [ident],
               'start': f'{day}T08:00:00+02:00', 'end': f'{day}T12:00:00+02:00'}
        if n % 4:
            data['focus_ids'].append(row['id'])
        else:
            row['workspace_id'] = earlier
        data['shifts'].append(row)
    data['quota_context'].update(planned_publication_intervals=[(WEEK[0], '2026-09-28')],
        publications=[{'publication_id': uid('scale-publication'), 'sequence': 1, 'workspace_id': earlier}])
    quota = add_quota(data, pid, amount=5, comparison='target', proration_basis=basis, scope={
        'weekdays': FOUR_DAYS, 'conditions': {'match': 'all', 'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': services},
            {'field': 'capability_ids', 'op': 'any', 'values': [skill]}]}})
    del quota['definition']['scope']['person_id']
    data['_person_rows'] = index_person_rows(data)
    if basis == 'department_days':
        return quota, audience, [5] * people
    # Only the duty at the person's own clinic matches: 5 / 4 rounds up, including Sunday in the earlier rota.
    return quota, audience, [2] * people


def prorate_everyone(data, quota, audience):
    cache, budget = {}, [10 ** 7]
    data, quota = {**data, '_quota_witness_cache': {}}, {**quota, '_quota_full_window': WEEK}
    amounts = [window_proration(data, quota, ident, 5, cache, budget)[0] for ident in audience]
    return amounts, cache


def operations(work):
    """Python and C calls made by `work`: the same on every host, unlike its time."""
    count, previous = 0, sys.getprofile()

    def profile(_frame, event, _arg):
        nonlocal count
        count += event in ('call', 'c_call')

    sys.setprofile(profile)
    try:
        result = work()
    finally:
        sys.setprofile(previous)
    return count, result


@pytest.mark.parametrize('basis,growing', [
    ('department_days', ('people',)), ('department_days', ('clinics',)), ('department_days', ('people', 'clinics')),
    ('countable_session_days', ('people',)), ('countable_session_days', ('clinics',))],
    ids=['days-people', 'days-clinics', 'days-both', 'sessions-people', 'sessions-clinics'])
def test_split_weekday_proration_grows_at_most_linearly(working_data, record_property, basis, growing):
    source, pid = working_data
    counts = []
    for size in (SIZES[0], *SIZES):  # The first run only fills process-wide caches.
        data = copy.deepcopy(source)
        quota, audience, expected = split_department(
            data, pid, basis, **{'people': 8, 'clinics': 8, **dict.fromkeys(growing, size)})
        started = time.process_time()
        prorate_everyone(data, quota, audience)
        seconds = time.process_time() - started
        count, (amounts, cache) = operations(lambda: prorate_everyone(data, quota, audience))
        assert amounts == expected
        # The dates of the rule, or the sessions of its clinics, are worked out once for everyone.
        shared = 'quota_duty_dates' if basis == 'department_days' else 'proration_sessions'
        assert sum(key[0] == shared for key in cache) == 1
        counts.append(count)
        label = '+'.join(growing)
        record_property(f'{label}_{size}', f'{count} calls, {seconds:.3f} CPU s')
        print(f'{basis} {label}={size}: {count} calls, {seconds:.3f} CPU s')
    small, middle, large = counts[1:]
    # Twice the added people or clinics may add twice the calls. Work for every person at every clinic would add four
    # times as many when both grow.
    assert large - middle <= 2.5 * max(middle - small, 0) + 1000, counts


@pytest.mark.parametrize('people,clinics', [(400, 100), (100, 400), (400, 400)])
@pytest.mark.parametrize('shared', [False, True], ids=['one-clinic-duties', 'shared-duties'])
def test_a_large_clinic_skill_rule_stays_far_inside_the_context_budget(working_data, monkeypatch, people, clinics, shared):
    data, pid = working_data
    _, audience, expected = split_department(data, pid, 'department_days', people=people, clinics=clinics)
    for typ in data['types'].values():
        typ['definition']['allow_shared_services'] = shared
    # The whole report may use 65,536 contexts. One search per person, or per clinic, would already pass this ceiling.
    monkeypatch.setattr(quotas, 'MAX_SUBJECT_CONTEXTS', 64)
    checked = evaluate(data, quota_only=True, explain_findings=False)
    assert 'QUOTA_SCOPE_LIMIT' not in {f['code'] for f in checked['findings']}
    assert checked['quota_report']['complete'], checked['findings']
    amounts = {row['person_id']: row['amount'] for row in checked['quota_report']['rows']}
    assert amounts == dict(zip(audience, expected, strict=True))

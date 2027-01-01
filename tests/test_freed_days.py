"""A minimum for some weekdays or dates, part of which another line takes over ("No minimum").

It shrinks by the share of the days its own lines count, never by a day they do not count (#4754). Leave stays measured
by the department's working days, here Sunday to Thursday, and a day that is both away and freed is taken off once."""
import copy
import csv
import io
import json
import math
import random
from datetime import date
from fractions import Fraction

import pytest

from packages.contracts.schemas import PolicyDefinition, QuotaProration
from packages.domain import quotas
from packages.domain.conditions import COUNT_BUCKET, OUTRANKED, active_rules, counting_views, without_replacements
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.quotas import quota_csv
from packages.domain.rota_summary import fix_list_context, rota_summary
from packages.domain.validation import evaluate
from tests.rota_strategies import CLINIC, policy as stored, uid
from tests.test_blank_dated import ADVICE, BLANK, KINDS, MUST, WEEKEND, on, on_dates, rule, world

pytestmark = pytest.mark.unit

EVERY = range(7)
WEEK = 'a quota each calendar week'
WORKING = {6, 0, 1, 2, 3}  # Sunday to Thursday
FRIDAY, SATURDAY, SUNDAY = 11, 12, 13  # of the second week


def minimum(value, advice, weekdays=WEEKEND, kind=WEEK, only=None, **settings):
    """Everyone at least `value`, a must; their rank at least 1, an advice on the days `advice`; one person "No minimum"
    without a strength. It stands under the must on every other day, and frees those. `only`: the days of the quota."""
    policy = rule(kind, [(1, value, MUST, None, None), (2, 1, ADVICE, *advice), (3, None, BLANK, None, None)], weekdays=weekdays)
    return as_minimum(policy, only, **settings)


def as_minimum(policy, only=None, **settings):
    for line in policy['definition']['rule']['lines']:
        line['numbers'] = {'min': line['numbers']['max']}
        line['settings']['block_quota'].update(settings, **({'starts_on': on(only[0]), 'ends_on': on(only[1])} if only else {}))
    return policy


def clinics(*ids, **count):
    return {'field': 'service_ids', 'op': 'any', 'values': list(ids), **count}


SECOND = uid('second-clinic')
BOTH = [CLINIC, SECOND]
# "Count: Each" packs all conditions of a line into one, wherever it stands: the ways to write it.
EACH = {
    'a condition': [clinics(*BOTH, count='each')],
    'a group': [{'match': 'any', 'count': 'each', 'conditions': [clinics(CLINIC), clinics(SECOND)]}],
    'inside a group': [{'match': 'any', 'conditions': [clinics(CLINIC, count='each'), clinics(SECOND, count='each')]}],
}


def where(policy, conditions, lines=(0, 1, 2)):
    for n in lines:
        policy['definition']['rule']['lines'][n]['where'] = {'match': 'all', 'conditions': copy.deepcopy(conditions)}
    return policy


def two_clinics(days, placed=True):
    """Duties are at the first clinic; the person may work at both."""
    data = world(days, placed=placed)
    data['services'][SECOND] = {**data['services'][CLINIC], 'id': SECOND, 'name': 'Second synthetic clinic'}
    data['eligibilities'].append({**data['eligibilities'][0], 'id': uid('eligible-second'), 'service_id': SECOND})
    return data


def choices(data, policy, first=7):
    """What everyone's line asks for in one window, for each choice it counts apart."""
    report = evaluate({**copy.deepcopy(data), 'policies': [policy]})['quota_report']
    return {row['count_bucket'][-1][1]: row['amount'] for row in report['rows'] if row['line'] == 0 and row['starts_on'] == on(first)}


def away(data, days):
    [person] = data['people']
    data['availability'] = [{'id': uid(f'away-{day}'), 'person_id': person, 'kind': 'approved_leave', 'start': f'{on(day)}T00:00:00+00:00',
                             'end': f'{on(day + 1)}T00:00:00+00:00', 'all_day': True} for day in days]
    return data


def rows(data, policy):
    """The line for everyone, by the first day of its window."""
    report = evaluate({**copy.deepcopy(data), 'policies': [policy]})['quota_report']
    return {row['starts_on']: row for row in report['rows'] if row['line'] == 0}


def amount(data, policy, first=7):
    row = rows(data, policy).get(on(first))
    return row and row['amount']


@pytest.mark.parametrize(('advice', 'expected', 'left'), [
    ((FRIDAY, None), 3, None),        # the issue: Monday to Thursday are freed, and count nothing
    ((SATURDAY, None), 2, (2, 3)),    # Friday is freed
    ((SUNDAY, None), 1, (1, 3)),      # Friday and Saturday are freed
    ((None, SUNDAY), 2, (2, 3)),      # Sunday is freed, the only one of the three that is a working day
    ((None, FRIDAY), 0, (0, 3)),      # all three are freed
])
@pytest.mark.parametrize('kind', [WEEK, 'a quota each seven days', 'a quota repeated each week'])
def test_only_days_the_line_counts_are_taken_from_a_minimum(kind, advice, expected, left):
    policy = minimum(3, advice, kind=kind)
    placed = [FRIDAY, SATURDAY, SUNDAY]
    for enough in (True, False):
        # Duties on freed days do not count towards it.
        counted = [d for d in placed if (advice[0] or 0) <= d < (advice[1] or 28)][:None if enough else -1]
        row = rows(world(counted), policy)[on(7)]
        assert (row['amount'], row['actual']) == (expected, len(counted))
        assert row['status'] == ('met' if len(counted) >= expected else 'below_minimum')
        proration = row.get('proration') or {}
        assert (proration.get('kept_days'), proration.get('counted_days')) == (left or (None, None))
        if proration:
            assert QuotaProration.model_validate(proration).model_dump(mode='json')['amount'] == expected


@pytest.mark.parametrize('each', [False, True])
@pytest.mark.parametrize(('kind', 'period'), [(WEEK, (7, 14)), ('a quota each seven days', (4, 18)), ('a quota each seven days', (11, 25))])
def test_a_midnight_that_the_clocks_skip_is_a_day_like_any_other(monkeypatch, kind, period, each):
    """In Cairo, Friday 30 April 2027 begins at 01:00: inside a week, and as the last and the first day of a period."""
    monkeypatch.setattr('tests.test_blank_dated.FIRST', date(2027, 4, 19))
    assert on(FRIDAY) == '2027-04-30'
    data = world([])
    data['organisation']['timezone'] = 'Africa/Cairo'
    data['quota_context'].update(start='2027-04-01T00:00:00+00:00', end='2027-07-01T00:00:00+00:00')
    first = 7 if kind == WEEK else FRIDAY
    for advice, expected in (((FRIDAY, None), 3), ((SATURDAY, None), 2), ((SUNDAY, None), 1), ((None, SUNDAY), 2), ((None, SATURDAY), 1)):
        policy = minimum(3, advice, kind=kind, only=period)
        if each:
            where(policy, [clinics(CLINIC, count='each')])
        assert amount(data, policy, first) == expected, advice


def test_a_longer_window_counts_the_days_of_both_weeks():
    kind = 'a quota each fourteen days'
    assert amount(world([]), minimum(6, (FRIDAY, None), kind=kind), 0) == 3   # the first of two weekends is freed
    assert amount(world([]), minimum(6, (SUNDAY, None), kind=kind), 0) == 1   # one of six days is left
    assert amount(world([]), minimum(6, (4, None), kind=kind), 0) == 6        # only days before the first Friday


@pytest.mark.parametrize('form', EACH)
def test_count_each_loses_the_same_days(form):
    first, second = ('0', '1') if form == 'a group' else BOTH
    for advice, expected in (((FRIDAY, None), 3), ((SATURDAY, None), 2), ((SUNDAY, None), 1), ((None, SUNDAY), 2)):
        policy = where(minimum(3, advice), EACH[form])
        assert choices(two_clinics([]), policy) == {first: expected, second: expected}, advice


def test_a_line_for_one_clinic_takes_no_day_from_each_of_two():
    policy = where(where(minimum(3, (SATURDAY, None)), EACH['a condition']), [clinics(CLINIC)], lines=[2])
    assert choices(two_clinics([]), policy) == {CLINIC: 3, SECOND: 3}


@pytest.mark.parametrize('each', [False, True])
def test_a_rule_that_another_rule_replaces_for_some_dates_loses_the_same_days(each):
    def asks(name, value, replaces=(), starts_on=None, ends_on=None):
        base = minimum(value, (None, None))['definition']['rule']['lines'][0]['settings']['block_quota']
        scope = {'weekdays': WEEKEND, **({'conditions': {'match': 'all', 'conditions': EACH['a condition']}} if each else {})}
        definition = PolicyDefinition.model_validate({'scope': scope, 'overrides': list(replaces), 'rule': {
            'kind': 'block_quota', 'comparison': 'minimum', 'amount': value, 'starts_on': base['starts_on'], 'ends_on': base['ends_on'],
            'metric': 'duties', 'window_alignment': 'calendar_week'}}).model_dump(mode='json')
        return {**stored(name, {'kind': 'max_duties', 'maximum': 1}), 'kind': 'block_quota', 'definition': definition,
                'starts_on': starts_on or '2020-01-01', 'ends_on': ends_on}
    first = asks('first', 3)
    for since, until, expected in ((None, FRIDAY, 3), (None, SATURDAY, 2), (SUNDAY, None, 2)):
        second = asks('second', 1, [first['id']], on(since), on(until))
        report = evaluate({**two_clinics([]), 'policies': [copy.deepcopy(first), second]})['quota_report']
        assert [row['amount'] for row in report['rows'] if row['policy_id'] == first['id'] and row['starts_on'] == on(7)] == [expected] * (1 + each)


def test_each_day_set_loses_only_its_own_days():
    early, late = uid('early'), uid('late')
    data = world([])
    data['date_sets'] = {key: {'id': key, 'name': name, 'department_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
                               'entries': [{'id': uid(f'{name}-{d}'), 'name': f'{name} {d}', 'first_day': on(d), 'last_day': on(d)} for d in days]}
                         for key, name, days in ((early, 'Early', [8, 9, 10]), (late, 'Late', [11, 12, 13]))}
    each = [{'field': 'date_set_ids', 'op': 'any', 'values': [early, late], 'count': 'each'}]
    for advice, expected in (((9, None), {early: 4, late: 6}), ((10, None), {early: 2, late: 6}), ((SATURDAY, None), {late: 4}),
                             ((None, SUNDAY), {early: 6, late: 4})):
        assert choices(data, where(minimum(6, advice, weekdays=EVERY), each)) == expected, advice


def freed(value, first, last, weekdays=EVERY, **how):
    """Everyone at least `value`, a must; "No minimum" for their rank, a must as well, on the days from `first` up to `last`."""
    return as_minimum(rule(WEEK, [(1, value, MUST, None, None), (2, None, MUST, first, last)], weekdays=weekdays, **how))


def with_dates(data, **listed):
    data['date_sets'] = {uid(name): {'id': uid(name), 'name': name, 'department_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
                                     'entries': [{'id': uid(f'{name}-{d}'), 'name': f'{name} {d}', 'first_day': on(d), 'last_day': on(d)} for d in days]}
                         for name, days in listed.items()}
    return data


def in_set(name):
    return {'field': 'date_set_ids', 'op': 'any', 'values': [uid(name)]}


@pytest.mark.parametrize(('days', 'clinic', 'listed'), [
    ((FRIDAY, SUNDAY), 7, 7),  # no working day of the clinic's choice is freed, and no listed day
    ((9, 10), 6, 5),           # Wednesday: four of five working days are left, and two of three listed days
])
def test_a_day_set_in_one_choice_says_nothing_about_the_other_choices(days, clinic, listed):
    each = [{'match': 'any', 'count': 'each', 'conditions': [clinics(CLINIC), in_set('early')]}]
    data = with_dates(two_clinics([]), early=[7, 8, 9])
    assert choices(data, where(freed(7, *days), each, lines=(0, 1))) == {'0': clinic, '1': listed}


def test_only_the_choice_with_dates_is_asked_day_by_day(monkeypatch):
    """The day set of the second choice costs the clinic's choice no question."""
    each = [{'match': 'any', 'count': 'each', 'conditions': [clinics(CLINIC), in_set('early')]}]
    asked, kept_days = [], quotas._kept_days
    monkeypatch.setattr(quotas, '_kept_days', lambda data, scope, pid, days, cache: asked.append(days) or kept_days(data, scope, pid, days, cache))
    choices(with_dates(two_clinics([]), early=[7, 8, 9]), where(freed(7, 9, 10), each, lines=(0, 1)))
    assert [day.isoformat() for days in asked for day in days] == [on(7), on(8), on(9)]


@pytest.mark.parametrize('dates', [{'field': 'date', 'op': 'on_or_after', 'value': on(1)}, in_set('all'), in_set('week')],
                         ids=['from a day before it', 'a set of all days', 'a set of the days of this week'])
@pytest.mark.parametrize('settings', [{}, {'proration_bounds': 'minimum', 'rounding': 'up'}], ids=['', 'explicit'])
def test_dates_that_hold_every_day_of_the_period_change_nothing(dates, settings):
    data = with_dates(world([]), all=range(28), week=range(7, 14))
    for days in ((FRIDAY, SUNDAY), (7, 10), (SUNDAY, 14)):
        policy = freed(7, *days)
        for line in policy['definition']['rule']['lines']:
            line['settings']['block_quota'].update(settings)
        plain, dated = (rows(data, one)[on(7)] for one in (policy, where(copy.deepcopy(policy), [dates], lines=(0, 1))))
        assert (dated['amount'], dated['display']) == (plain['amount'], plain['display']), days
        assert dated['amount'] == (7 if days == (FRIDAY, SUNDAY) else 3 if days == (7, 10) else 6)


def test_a_night_belongs_to_the_day_it_starts_on():
    """22:00 to 06:00 from Friday to Sunday: three nights, and Monday morning is none of its own."""
    for days, expected in (((7, 8), 10), ((8, 9), 10), ((FRIDAY, SATURDAY), 7), ((FRIDAY, 14), 0)):
        assert (amount(world([]), freed(10, *days, weekdays=WEEKEND, clock=('22:00', '06:00'))) or 0) == expected, days


def whole_rule(name, value, weekdays, replaces=(), starts_on=None, ends_on=None, conditions=None, **settings):
    base = minimum(value, (None, None))['definition']['rule']['lines'][0]['settings']['block_quota']
    definition = PolicyDefinition.model_validate({
        'scope': {'weekdays': list(weekdays), **({'conditions': {'match': 'all', 'conditions': conditions}} if conditions else {})}, 'overrides': list(replaces),
        'rule': {'kind': 'block_quota', 'comparison': 'minimum', 'amount': value, 'starts_on': base['starts_on'], 'ends_on': base['ends_on'],
                 'metric': 'duties', 'window_alignment': 'calendar_week', **settings}}).model_dump(mode='json')
    return {**stored(name, {'kind': 'max_duties', 'maximum': 1}), 'kind': 'block_quota', 'definition': definition,
            'starts_on': on(starts_on) or '2020-01-01', 'ends_on': on(ends_on)}


@pytest.mark.parametrize('settings', [{}, {'proration_bounds': 'minimum', 'rounding': 'up'}], ids=['', 'explicit'])
def test_two_rules_replaced_on_the_same_day_keep_their_own_days(settings):
    """Both give way on Friday only. One counts Fridays, the other does not: neither takes the other's answer."""
    weekend, early = whole_rule('weekend', 6, WEEKEND, **settings), whole_rule('early', 5, (0, 1, 2), **settings)
    friday = whole_rule('friday', 1, EVERY, [weekend['id'], early['id']], FRIDAY, SATURDAY)
    for order in ((weekend, early, friday), (early, weekend, friday)):
        report = evaluate({**world([]), 'policies': copy.deepcopy(list(order))})['quota_report']
        assert {row['policy_id']: row['amount'] for row in report['rows'] if row['starts_on'] == on(7) and row['policy_id'] != friday['id']} == {
            weekend['id']: 4, early['id']: 5}


def test_a_rule_replaced_on_listed_dates_loses_those_days_only():
    """The dates stand in the other rule: Friday and Saturday lie between the same dates of all records and differ all the same."""
    data = with_dates(world([]), friday=[FRIDAY])
    first = whole_rule('first', 3, WEEKEND, conditions=[{'field': 'date', 'op': 'on_or_after', 'value': on(1)}])
    second = whole_rule('second', 1, EVERY, [first['id']], conditions=[in_set('friday')])
    report = evaluate({**data, 'policies': [first, second]})['quota_report']
    assert [row['amount'] for row in report['rows'] if row['policy_id'] == first['id']] == [3, 2, 3, 3]


def test_asking_by_date_uses_nothing_of_the_shared_limit(monkeypatch):
    """A skill held at one clinic makes each question look at possible duties, which one limit counts for the whole report."""
    data, skill = with_dates(two_clinics([]), listed=range(28)), uid('skill')
    data['capabilities'][skill] = {'id': skill, 'name': 'Synthetic skill', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    data['grants'] = [{'id': uid('grant'), 'person_id': uid('p0'), 'capability_id': skill, 'service_id': CLINIC, 'department_id': data['department']['id'],
                       'starts_on': '2020-01-01', 'ends_on': None, 'active': True, 'revoked': False}]
    for part in ('services', 'locations'):
        for row in data[part].values():
            row['department_id'] = data['department']['id']
    asked, budgets, witness, share = [], [], quotas.duty_witness, quotas.window_proration
    monkeypatch.setattr(quotas, 'duty_witness', lambda *a, **k: asked.append(a[3]) or witness(*a, **k))
    monkeypatch.setattr(quotas, 'window_proration', lambda *a: budgets.append(a[-1]) or share(*a))
    policy = where(freed(7, SATURDAY, None), [in_set('listed')], lines=(0, 1))
    policy['definition']['rule']['lines'][1]['who'] = {'conditions': [{'field': 'capability_ids', 'op': 'any', 'values': [skill]}]}

    def left():
        asked.clear(), budgets.clear()
        report = evaluate({**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)]})['quota_report']
        assert report['complete']
        return budgets[0][0], len(asked)
    unlimited, more = left()
    monkeypatch.setattr(quotas, 'freed_days', lambda *a: None)
    without, few = left()
    assert unlimited == without < quotas.MAX_SUBJECT_CONTEXTS
    assert 0 < more - few <= 12  # four weeks: the line alone, and its days before and from Saturday; not 28 days


@pytest.mark.parametrize('schedule', [cp_sat, greedy])
def test_both_schedulers_use_the_number_of_the_check_for_each_clinic(schedule):
    for advice, places, feasible in (((FRIDAY, None), [FRIDAY, SATURDAY, SUNDAY], True), ((FRIDAY, None), [FRIDAY, SUNDAY], False),
                                     ((None, SUNDAY), [FRIDAY, SATURDAY], True), ((None, SUNDAY), [SATURDAY, SUNDAY], False)):
        policy = where(minimum(3, advice, only=(7, 14)), [clinics(CLINIC, count='each')])
        result = schedule({**world(places, placed=False), 'policies': [policy]}, 5, deterministic=True)
        assert (result['status'] == 'candidate_feasible') is feasible, (advice, places, result['status'])


@pytest.mark.parametrize('schedule', [cp_sat, greedy])
def test_both_schedulers_use_the_number_of_the_check(schedule):
    days = [FRIDAY, SATURDAY, SUNDAY]
    for advice, places, feasible in (((FRIDAY, None), days, True), ((FRIDAY, None), days[:2], False),
                                     ((None, SUNDAY), days[:2], True), ((None, SUNDAY), days[1:2], False)):
        policy = minimum(3, advice, only=(7, 14))
        result = schedule({**world(places, placed=False), 'policies': [policy]}, 5, deterministic=True)
        assert (result['status'] == 'candidate_feasible') is feasible, (advice, places, result['status'])


def test_a_day_away_and_freed_is_taken_off_once():
    policy = minimum(10, (SATURDAY, None))  # Friday is freed: two of three are left
    assert amount(world([]), policy) == math.ceil(10 * Fraction(2, 3))
    # Away on Friday (also freed): taken off once, leaving Saturday and Sunday (2 of 3).
    assert amount(away(world([]), [FRIDAY]), policy) == math.ceil(10 * Fraction(2, 3))
    # Away on Sunday (Friday freed): two of three weekday days, then one of the two days left (1 of 3).
    assert amount(away(world([]), [SUNDAY]), policy) == math.ceil(10 * Fraction(2, 3) * Fraction(1, 2))
    sunday = minimum(10, (None, SUNDAY))
    assert amount(away(world([]), [SUNDAY]), sunday) == math.ceil(10 * Fraction(2, 3))  # freed as well: taken off once
    assert amount(away(world([]), [FRIDAY, SATURDAY, SUNDAY]), policy) == 0  # away on all three days this rule counts


def test_leave_alone_keeps_its_measure():
    policy = minimum(10, (FRIDAY, None))
    # Weekday-filtered proration (#4635): leave on days outside Fri–Sun keeps the full amount; leave on Fri–Sun prorates over those 3 days.
    for days, expected in (([7], 10), ([FRIDAY], 7), ([SUNDAY], 7), ([7, 8, SATURDAY], 7), ([FRIDAY, SATURDAY, SUNDAY], 0)):
        assert amount(away(world([]), days), policy) == expected


def test_lines_for_every_day_keep_the_working_days():
    """Monday to Wednesday are freed: Thursday and Sunday are two of five working days, not four of seven days."""
    row = rows(world([]), minimum(10, (10, None), weekdays=EVERY))[on(7)]
    assert (row['amount'], row['proration']['working_days'], row['proration']['full_working_days']) == (4, 2, 5)
    assert 'counted_days' not in row['proration']


@pytest.mark.parametrize(('settings', 'expected'), [
    ({'proration_bounds': 'minimum', 'rounding': 'nearest'}, 7),   # 6.67
    ({'proration_bounds': 'minimum', 'rounding': 'down'}, 6),
    ({'proration_basis': 'rotation_weekdays'}, 7),
    ({'proration_weekdays': [6, 0]}, 7),
])
def test_the_other_ways_to_lower_an_amount_follow_the_same_days(settings, expected):
    policy = minimum(10, (SATURDAY, None), **settings)
    row = rows(world([]), policy)[on(7)]
    assert (row['amount'], row['proration']['kept_days'], row['proration']['counted_days']) == (expected, 2, 3)
    if row['proration'].get('status'):
        assert Fraction(row['proration']['numerator'], row['proration']['denominator']) == Fraction(20, 3)
    policy = minimum(10, (FRIDAY, None), **settings)
    assert amount(world([]), policy) == 10


def test_lines_tied_to_a_day_set_lose_only_its_days():
    lines = [(1, 3, MUST, None, None), (2, 1, ADVICE, 9, None), (3, None, BLANK, None, None)]
    for listed, expected in (([9, 10], 3), ([8, 9, 10], 2), ([7, 8, 9], 1)):
        data, policy = on_dates(WEEK, lines, [], listed, side='min', weekdays=EVERY)
        assert amount(data, policy) == expected, listed


@pytest.mark.parametrize(('advice', 'days_away', 'words'), [
    ((SATURDAY, None), [], '10 × 2 / 3 days this rule counts, rounded up to 7.'),
    ((SATURDAY, None), [SUNDAY], '10 × 2 / 3 working days on selected weekdays × 1 / 2 days this rule counts, rounded up to 4.'),
])
def test_the_finding_tells_the_number_it_was_judged_by(advice, days_away, words):
    data, policy = away(world([SATURDAY]), days_away), minimum(10, advice, only=(7, 14))
    checked = evaluate({**copy.deepcopy(data), 'policies': [policy]})
    [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert finding['detail']['amount'] == amount(data, policy)
    checked['fix_list_context'] = fix_list_context({**data, 'policies': [policy]})
    causes = rota_summary(checked, data['shifts'])['fix_list']['causes']
    explanations = [e.get('explanation') or '' for c in causes for e in c['evidence']]
    assert any(words in e for e in explanations), explanations


@pytest.mark.parametrize(('settings', 'words'), [
    ({}, '1 of 7 (prorated: 3 of 3 days on selected weekdays, 2 of 3 days this rule counts)'),
    ({'proration_bounds': 'minimum', 'rounding': 'nearest'},
     '1 of 7 (prorated: 3 of 3 days, 2 of 3 days this rule counts, 10 × 3 / 3 × 2 / 3 = 20/3, rounded to 7)'),
])
def test_the_text_and_the_table_of_a_row_hold_the_same_days(settings, words):
    checked = evaluate({**world([SATURDAY]), 'policies': [minimum(10, (SATURDAY, None), only=(7, 14), **settings)]})
    [row] = [row for row in checked['quota_report']['rows'] if row['line'] == 0]
    [finding] = [f for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM']
    assert row['display'] == finding['detail']['display'] == words
    if settings:
        table = csv.DictReader(io.StringIO(quota_csv(checked['quota_report'], 'synthetic', 1)))
        [line] = [line for line in table if line['starts_on'] == on(7) and line['proration_status'] == 'prorated']
        assert (line['proration_kept_days'], line['proration_counted_days'], line['amount']) == ('2', '3', '7')


def test_a_stored_row_without_the_two_counts_is_read_and_kept_as_it_is():
    stored = {'configured_amount': 3.0, 'amount': 1.0, 'working_days': 1, 'full_working_days': 5, 'starts_on': on(7), 'ends_on': on(14),
              'calendar_id': None, 'rounding': 'up'}
    assert QuotaProration.model_validate(stored).model_dump(mode='json') == stored


def test_an_upper_limit_moves_only_where_it_is_prorated():
    def limit(advice, **settings):
        policy = rule(WEEK, [(1, 6, MUST, None, None), (2, 9, ADVICE, *advice), (3, None, BLANK, None, None)], weekdays=WEEKEND)
        for line in policy['definition']['rule']['lines']:
            line['settings']['block_quota'].update(settings)
        together = amount(world([]), policy)
        assert choices(world([]), where(policy, [clinics(CLINIC, count='each')])) == {CLINIC: together}
        return together
    both = {'proration_bounds': 'both', 'rounding': 'nearest'}
    for advice, expected in (((FRIDAY, None), 6), ((SATURDAY, None), 4), ((SUNDAY, None), 2), ((None, SUNDAY), 4)):
        assert (limit(advice), limit(advice, **both)) == (6, expected), advice


def test_drawn_minimums_agree_with_the_meaning():
    """The judge is written from the meaning, over weekdays, dates of the advice, days away and both window lengths."""
    draw = random.Random(4754)
    lowered = 0
    for n in range(250):
        weekdays = sorted(draw.sample(range(7), draw.choice([1, 2, 3, 5, 7])))
        kind = draw.choice([WEEK, 'a quota each fourteen days'])
        first, last = draw.choice([None, *range(1, 26)]), draw.choice([None, *range(3, 28)])
        if first is not None and last is not None and first >= last:
            first = None
        value, absent = draw.randint(1, 9), set(draw.sample(range(28), draw.choice([0, 0, 1, 3, 8])))
        policy = minimum(value, (first, last), weekdays=weekdays, kind=kind)
        if n % 2:
            where(policy, [clinics(CLINIC, count='each')])
        found = rows(away(world([]), absent), policy)
        for a, b in KINDS[kind][2]:
            working = [d for d in range(a, b) if d % 7 in WORKING]
            there = [d for d in range(a, b) if d not in absent]
            own = [d for d in there if d % 7 in weekdays]
            kept = {d for d in there if (first or 0) <= d < (28 if last is None else last)}
            if len(weekdays) == 7:
                share = Fraction(len(kept.intersection(working)), len(working))
            else:
                # Weekday-filtered proration (#4635): both leave and freed days divide by the rule's own weekdays,
                # and a day that is both away and freed is taken off once.
                rule_days = [d for d in range(a, b) if d % 7 in weekdays]
                share = Fraction(len(set(there).intersection(rule_days)), len(rule_days)) * (Fraction(len(kept.intersection(own)), len(own)) if own else 1)
                lowered += 0 < share < 1
            row = found.get(on(a))
            assert row is None and not kept.intersection(own) or row is not None and row['amount'] == math.ceil(value * share), (
                n, weekdays, kind, first, last, value, sorted(absent), a, row)
    assert lowered > 100


def test_a_scope_without_another_line_is_left_alone():
    replaced = {'field': OUTRANKED, 'op': 'none', 'values': ['x']}
    person = {'field': 'person_ids', 'op': 'none', 'values': ['y']}
    scope = {'weekdays': [4], 'conditions': {'match': 'all', 'conditions': [person]}}
    assert without_replacements(scope) is scope
    both = {**scope, 'conditions': {'match': 'all', 'conditions': [person, {'match': 'all', 'conditions': [replaced]}]}}
    before = copy.deepcopy(both)
    assert without_replacements(both) == scope and both == before
    asked = {**scope, 'conditions': {'match': 'all', 'conditions': [{**replaced, 'op': 'any'}]}}
    assert without_replacements(asked) is asked


def test_count_each_is_opened_and_keeps_its_choices():
    policy = where(minimum(3, (SATURDAY, None)), EACH['inside a group'])
    data = two_clinics([])
    views = [v for v in counting_views(data, active_rules([policy], context=data)) if v['template_line']['line'] == 0]
    assert len(views) == 2 and all(OUTRANKED in str(v['definition']['scope']) for v in views)
    for view in views:
        scope = view['definition']['scope']
        before, own = copy.deepcopy(scope), without_replacements(scope)
        (_, choice), (tree, kept) = (json.loads(s['conditions']['conditions'][0]['values'][0]) for s in (scope, own))
        assert kept == choice and OUTRANKED not in str(tree) and scope == before
        assert own['conditions']['conditions'][0]['field'] == COUNT_BUCKET and without_replacements(own) is own

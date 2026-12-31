"""Two numbers of one person in one week, month or block: which one counts what (#4930, #5044).

A quota: on each day one number holds, the most specific one. A duty belongs to the day it starts, hours to the day on which they are
worked. The number of the last work in a period counts all work there, one before it the work done while it held. Hours and duties a week are limits for safety: there each number with dates counts as it
always did, and only a number that ends or begins with a rank, a skill or a programme is read like that of a quota."""
import copy
import random
from collections import Counter
from datetime import UTC, datetime

import pytest
from ortools.sat.python import cp_model

from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.generation import generate as basic
from packages.domain.input_manifest import manifest
from packages.domain.rota_summary import fix_list_context
from packages.domain.rule_explainer import explain_rules
from packages.domain.rule_map import reach
from packages.domain.rule_migration_proof import _retained_rules, strict_expanded
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations

from .rota_strategies import CLINIC, DEPARTMENT, policy, snapshot, uid
from .test_blank_dated import ADVICE, DAYS, MUST, RANK, rule, world
from .test_lines_inside_a_week import catalogue
from .test_numbers_by_day import HOW, KINDS, TIMES, WEEKS_AS_QUOTA, named, written
from .test_numbers_by_day import world as shared
from .test_replaced_limits import all_of, one_of

pytestmark = pytest.mark.unit

MON, TUE, WED, THU, FRI, SAT, SUN = range(14, 21)  # Thursday is the first of July
WEEK, MONTH, SEVEN, BLOCK, LIMIT = ('a quota each calendar week', 'a quota each calendar month', 'a quota of any seven days', 'a quota of the whole block',
                                    'a limit a week')
OK = ''


def everyone(number):
    return 1, number, MUST, None, None


def rank(number, first=None, end=None):
    return 2, number, MUST, first, end


def own(number, first=None, end=None):
    return 3, number, MUST, first, end


def told(kind, lines, days, hours=False, bounds=None, **how):
    """Every broken number as "7 of 2", each once."""
    policy = rule(kind, lines, hours)
    if bounds:
        for line in policy['definition']['rule']['lines']:
            line['settings']['block_quota'].update(proration_bounds=bounds, proration_basis='department_days', rounding='nearest')
    rows = finding_observations(evaluate({**world(list(days), **how), 'policies': [policy]}))
    return ', '.join(sorted({f'{row["detail"]["actual"]:g} of {next(row["detail"][key] for key in ("amount", "maximum") if key in row["detail"]):g}'
                             for row in rows if row['rule_id'] == policy['id'] and row['severity'] == 'error'}))


@pytest.mark.parametrize('lines,days,how,quota,limit', [
    ([everyone(2), own(4, None, THU)], range(MON, SUN + 1), {}, '7 of 2', '4 of 2, 7 of 4'),
    ([everyone(2), own(1, None, THU)], [WED, THU], {}, OK, '2 of 1'),
    ([everyone(2), own(1, None, THU)], [WED, THU, FRI], {}, '3 of 2', '3 of 1'),
    ([everyone(9), rank(1, None, THU), own(1, THU)], [MON, THU, FRI], {}, '3 of 1', '3 of 1'),
    ([everyone(2), own(4, None, SAT)], [MON, TUE, WED], {}, OK, OK),
    ([everyone(4), own(1, FRI)], [MON, TUE, WED], {}, OK, OK),
    ([everyone(4), own(1, THU)], [MON, TUE, THU], {}, '3 of 1', '3 of 1'),
    ([everyone(2), own(4, THU)], [MON, TUE, THU, FRI], {}, OK, OK),
    ([everyone(2), own(4, THU)], [MON, TUE, WED, THU], {}, '3 of 2', '3 of 2'),
    ([everyone(2), own(4, None, THU)], [MON, TUE, WED, THU], {}, '4 of 2', OK),
    ([everyone(2), own(4, WED, FRI)], range(MON, FRI + 1), {}, '5 of 2', '3 of 2, 5 of 4'),
    ([everyone(3), own(1, WED, FRI)], [MON, WED, THU, FRI], {}, '2 of 1, 4 of 3', '4 of 1'),
    ([everyone(2), own(None, None, THU)], range(MON, FRI + 1), {}, OK, OK),
    ([everyone(2), own(None, None, THU)], range(MON, SAT + 1), {}, '3 of 2', '3 of 2'),
    ([everyone(2), own(None, THU)], range(MON, SUN + 1), {}, '3 of 2', '3 of 2'),
    ([own(2, None, THU)], range(MON, FRI + 1), {}, '3 of 2', '5 of 2'),
    ([own(2, None, THU)], [TUE, WED, THU], {}, OK, '3 of 2'),
    ([everyone(2), own(1, None, THU)], [WED, THU], {'duty': 'night'}, OK, '2 of 1'),
    ([everyone(0), own(1, None, THU)], [WED], {'duty': 'night'}, OK, '1 of 0'),
    ([everyone(3), own(1, THU)], [TUE, WED], {'duty': 'night'}, OK, '2 of 1'),
    ([everyone(4), rank(1)], [MON, TUE, THU], {'rank_from': THU}, '3 of 1', '3 of 1'),
    ([everyone(2), rank(4)], [MON, TUE, THU, FRI], {'rank_from': THU}, OK, OK),
], ids=['4 until Wednesday, seven duties', '1 until Wednesday, a duty after', '1 until Wednesday, two duties after', 'a rank until Wednesday, 1 from Thursday',
        '4 until Friday, all before', '1 from Friday, all before', '1 from Thursday, two duties before', '4 from Thursday, four duties',
        '4 from Thursday, three before', '4 until Wednesday, one duty after', '4 on two days', '1 on two days', 'no limit until Wednesday, five duties',
        'no limit until Wednesday, six duties', 'no limit from Thursday', 'no number after Wednesday, five duties', 'no number after Wednesday, three duties',
        '1 until Wednesday, two nights', 'the night of the last day', 'the night before the first day', 'a rank with 1 from Thursday', 'a rank with 4 from Thursday'])
def test_two_numbers_in_one_week(lines, days, how, quota, limit):
    """One person, musts, a week from Monday to Sunday: as a quota of duties, and as duties a week."""
    assert (told(WEEK, lines, days, **how), told(LIMIT, lines, days, **how)) == (quota, limit)


@pytest.mark.parametrize('bounds,lower,higher,later', [
    ('none', '3 of 2', '5 of 2', '3 of 1'), ('minimum', '3 of 2', '5 of 2', '3 of 1'), ('both', '2 of 1', '3 of 1', '1 of 0'), ('maximum', '2 of 1', '3 of 1', '1 of 0')])
def test_a_limit_kept_whole_counts_like_any_other_and_a_share_its_own_days(bounds, lower, higher, later):
    """What is chosen for part periods: a maximum that stays whole is a number of the whole period, a share one of its own days."""
    assert [told(WEEK, lines, days, bounds=bounds) for lines, days in (
        ([everyone(2), own(1, None, THU)], [WED, THU, FRI]), ([everyone(2), own(4, WED, FRI)], [MON, TUE, WED, THU, FRI]),
        ([everyone(4), own(1, THU)], [MON, TUE, THU]))] == [lower, higher, later]


@pytest.mark.parametrize('kind,lines,days,found', [
    (MONTH, [everyone(5), own(2, 21)], [17, 18, 22], '3 of 2'),
    (MONTH, [everyone(3), own(2, None, 21)], [17, 18, 22, 23], '4 of 3'),
    (SEVEN, [everyone(2), own(1, None, THU)], [WED, THU], OK),
    (SEVEN, [everyone(2), own(4, None, THU)], [MON, TUE, WED, THU], '3 of 2, 4 of 2'),
    (SEVEN, [everyone(4), own(1, THU)], [FRI - 7, MON, THU], '2 of 1, 3 of 1'),
    (BLOCK, [everyone(5), own(3, 14)], [2, 9, 15, 20], '4 of 3'),
    (BLOCK, [everyone(5), own(3, None, 14)], [2, 9, 15, 20], OK),
], ids=['a month, 2 from the fifth', 'a month, 2 until the fourth', 'seven days, 1 until Wednesday', 'seven days, 4 until Wednesday', 'seven days, 1 from Thursday',
        'four weeks, 3 from the third', 'four weeks, 3 for two of them'])
def test_two_numbers_in_a_longer_period(kind, lines, days, found):
    assert max(days) < DAYS and told(kind, lines, days) == found


NIGHT = 'night'  # 20:00 to 08:00; `rule` takes a number of hours as so many duties of eight


@pytest.mark.parametrize('lines,days,found', [
    ([everyone(5), own(.75, THU)], [WED], '12 of 6'),
    ([everyone(5), own(1.5, THU)], [WED], OK),
    ([everyone(5), own(.75, THU)], [MON, WED], '24 of 6'),
    ([everyone(5), own(0, THU)], [TUE], OK),
    ([everyone(1), own(None, THU)], [WED], OK),
    ([everyone(1), own(5, THU)], [WED], OK),
    ([everyone(5), own(1, None, THU)], [WED], OK),
    ([everyone(1), own(None, THU)], [TUE, WED], '16 of 8'),
    ([everyone(.75), own(None, None, THU)], [WED], '8 of 6'),
    ([everyone(1), own(None, None, THU)], [WED], OK),
    ([everyone(.75), own(5, None, THU)], [WED], '12 of 6'),
    ([own(.75, None, THU)], [WED], OK),
    ([own(.75, THU)], [WED], '8 of 6'),
], ids=['6 from Thursday', '12 from Thursday', '6 from Thursday, two nights', 'none from Thursday, a night before',
        '8 until no limit from Thursday', '8 until 40 from Thursday', '8 until Thursday, everyone 40',
        '8 until no limit from Thursday, two nights', '6 after no limit until Thursday', '8 after no limit until Thursday',
        'everyone 6 again from Thursday', 'no number after Wednesday', 'no number before Thursday'])
def test_the_hours_of_a_night_belong_to_the_days_on_which_they_are_worked(lines, days, found):
    """A quota of hours a week. The night of Wednesday has four hours there and eight on Thursday, the last day of work."""
    assert told(WEEK, lines, days, hours=True, duty=NIGHT) == found


def test_a_rule_from_a_day_says_nothing_of_a_duty_that_began_before_it():
    """Everyone two duties a week, a rule of their own for none from Thursday: with one duty on Monday nothing is broken. Before, the
    rule counted all of the week also where it held on no day of work, and named that Monday."""
    limits, changes = written('two rules', *FORMS['a quota of duties'], 2, 0, 3)
    assert named(shared([(0, 'day', 'elsewhere', ('p0',))], limits, changes)) == set()
    assert named(shared([(day, 'day', 'elsewhere', ('p0',)) for day in (0, 3)], limits, changes)) == {(6, 0)}


def as_before(kind, work, number, own_number, rules=False, dates=(-99, 99)):
    """{(last day of the week, number broken)} without this change, each number by itself: a quota of duties counts what starts on
    its days, a quota of hours counts the hours worked on each day (#5573); hours and duties a week count each duty that touches
    one of its days, or, for a person's own number, then all of that week. So does a quota whose own number is a rule beside the
    first one (`rules`), while hours after midnight stay with the day on which they are worked."""
    duties, broken = [(day * 24 + TIMES[time][0], day * 24 + TIMES[time][1]) for day, time, *_ in work], set()
    for monday in range(-7, 14 if 'quota' in kind else 28, 7):  # a quota is read for the periods of the rota
        days = range(monday, monday + 7)
        amount = {(a, b): max(0, min(b, (monday + 7) * 24) - max(a, monday * 24)) if 'hours' in kind else int(monday <= a // 24 < monday + 7)
                  for a, b in duties}
        here = [duty for duty in duties if amount[duty]]
        near = [(a, b) for a, b in duties if a < (monday + 7) * 24 and monday * 24 < b]  # also a night from the week before
        for n in {number(day) for day in range(-7, 28)} - {None}:
            if kind == 'a quota of hours':
                own_hours = sum(max(0, min(b, (d + 1) * 24) - max(a, d * 24))
                                for a, b in duties for d in days if number(d) == n)
                if own_hours > n:
                    broken.add((monday + 6, n))
                continue
            its_own = [(a, b) for a, b in near if n in ({number(a // 24)} if 'quota' in kind else {number(day) for day in range(a // 24, (b - 1) // 24 + 1)})]
            if sum(amount[duty] for duty in (here if its_own and n == own_number and ('quota' not in kind or rules) else its_own)) > n:
                broken.add((monday + 6, n))
        first, end = (24 * day for day in dates)
        if kind == 'a quota of hours' and not rules and own_number is not None and sum(
                max(0, min(b, end, (monday + 7) * 24) - max(a, first, monday * 24)) for a, b in duties) > own_number:
            broken.add((monday + 6, own_number))
    return broken


FORMS = {'hours a week': KINDS['hours a week'][:2], 'duties a week': KINDS['duties a week'][:2], 'a quota of hours': WEEKS_AS_QUOTA[:2],
         'a quota of duties': ({**WEEKS_AS_QUOTA[0], 'metric': 'duties'}, 'amount')}


@pytest.mark.parametrize('lines,days', [([everyone(2), own(4, None, THU)], [TUE, WED, THU]), ([everyone(4), own(1, THU)], [TUE, THU])])  # Monday is free, and under the other number
def test_an_explanation_counts_the_duties_that_the_number_counts(lines, days):
    """What a duty earns is shared between people for a limit with one number (#5558). Of numbers one after the other it depends on
    whose number it is: the last one counts the duties of the days before it too, and its explanation says how many there are."""
    policy, data = rule(WEEK, lines), world(list(range(MON, SUN + 1)))
    for shift, day in zip(data['shifts'], range(MON, SUN + 1), strict=True):
        shift['locked'] = False
        if day not in days:
            shift['participants'] = []
    [finding] = [row for row in evaluate({**data, 'policies': [policy]})['findings'] if row['rule_id'] == policy['id']]
    assert finding['detail']['actual'] == len(days)
    assert finding['cause']['possible'] == finding['cause']['places_available'] == 7


@pytest.mark.parametrize('form', ['a line', 'an older rule'])
def test_who_changes_rank_is_no_condition_of_the_rule(form):
    """The people whose rank changes are read apart, but only to count: a rule is told in the same words, once, as when nobody's changes."""
    def told(day):
        limit = rule(WEEK, [everyone(5), rank(2)]) if form == 'a line' else policy('older', {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, all_of(one_of('category_ids', RANK)))
        data = {**world([MON, THU, FRI], rank_from=day), 'policies': [limit]}
        assert any('_by_rank' in copy for copy in active_rules(data['policies'], context=data)) is (day is not None)
        rows = [(row['rule_id'], [line['text'] for line in row['sentences']]) for row in explain_rules(data)['rules']]
        return fix_list_context(data)['sources'], rows
    assert told(THU) == told(None)


def drawn(rng, kind):
    """(how it is written, the first number, the second one, its first day, the work)"""
    first, second = rng.sample([0, 4, 6, 8, 12, 24, 32, 40] if 'hours' in kind else [0, 1, 2, 3, 4, 5], 2)
    share = rng.choice([.2, .6])
    work = [(day, rng.choice(['day', 'evening', 'night', 'night']), 'elsewhere', ('p0',)) for day in range(14) if rng.random() < share]
    return rng.choice(HOW), first, second, rng.choice([6, 7, 8, *range(1, 14)]), work


@pytest.mark.parametrize('kind', FORMS)
def test_nothing_that_was_broken_before_goes_unsaid(kind):
    """Hours and duties a week: every broken number is still named, and where only dates change no other one. A quota: a week that
    broke a number of its own days still has a finding, though the number can be the one that counts all of it."""
    rng, seen = random.Random(f'before {kind}'), Counter()
    for _ in range(150):
        how, first, second, day, work = drawn(rng, kind)
        limits, changes = written(how, *FORMS[kind], first, second, day)
        dated = None if how == 'a rank' else first if how == 'lines with an end' else second
        before = as_before(kind, work, lambda d, first=first, second=second, day=day: first if d < day else second, dated, how == 'two rules',
                           (-99, day) if how == 'lines with an end' else (day, 99))
        found = named(shared(work, limits, changes))
        if 'quota' in kind:
            assert {last for last, _ in before} <= {last for last, _ in found}, (how, first, second, day, work)
        elif how == 'a rank':
            assert before <= found, (how, first, second, day, work)
        else:
            assert before == found, (how, first, second, day, work)
        seen[how == 'a rank', bool(before)] += 1
    assert seen[False, True] > 40 and seen[True, True] > 8


@pytest.mark.parametrize('lines,expected_rows', [
    ([everyone(1), own(None, THU)], [(8.0, 4.0, 'met')]),
    ([everyone(1), own(5, THU)], [(8.0, 4.0, 'met'), (40.0, 12.0, 'met')]),
    ([everyone(5), own(1, None, THU)], [(40.0, 12.0, 'met'), (8.0, 4.0, 'met')]),
], ids=['everyone 8 then no limit', 'everyone 8 then 40', '8 until Thursday then everyone 40'])
def test_overnight_quota_hours_three_way_parity(lines, expected_rows):
    """Issue #5573 table: all three rows pass in validation, CP-SAT and basic scheduler without mutating the snapshot."""
    quota = rule(WEEK, lines, hours=True)
    data = {**world([WED], duty=NIGHT), 'policies': [quota]}
    snapshot_before = copy.deepcopy(data)
    result = evaluate(data)
    assert data == snapshot_before
    week_rows = [(r['amount'], r['actual'], r['status'])
                 for r in result['quota_report']['rows']
                 if r['starts_on'] <= '2027-07-01' < r['ends_on']]
    assert sorted(week_rows) == sorted(expected_rows)
    assert not [f for f in finding_observations(result) if f['rule_id'] == quota['id'] and f['severity'] == 'error']

    empty = {**world([WED], duty=NIGHT, placed=False), 'policies': [copy.deepcopy(quota)]}
    for engine in (cp_sat, basic):
        before_engine = copy.deepcopy(empty)
        planned = engine(empty, 5, deterministic=True)
        assert empty == before_engine
        assert len(planned.get('additions') or ()) == 1, engine.__module__


@pytest.mark.parametrize('how', HOW)
def test_overnight_quota_hours_all_rule_forms_credit_pre_midnight_only(how):
    """8 until Thursday, 40 from Thursday: Wed 20:00-Thu 08:00 counts 4h of 8 and 12h of 40 across all five rule forms."""
    limits, changes = written(how, *WEEKS_AS_QUOTA[:2], 8, 40, 3)
    data = shared([(2, 'night', 'elsewhere', ('p0',))], limits, changes)
    result = evaluate(data)
    assert named(data) == set()
    week_rows = sorted((float(r['amount']), r['actual'], r['status'])
                       for r in result['quota_report']['rows']
                       if r['actual'] > 0 or r['status'] != 'met')
    assert week_rows == [(8.0, 4.0, 'met'), (40.0, 12.0, 'met')]


@pytest.mark.parametrize('second_value', [None, 5], ids=['advisory no limit', 'advisory 40'])
def test_advisory_line_from_midnight_never_relaxes_mandatory_overnight_quota(second_value):
    """Mandatory 8 for everyone stays 12 of 8 when the Thursday line is advisory."""
    quota = rule(WEEK, [everyone(1), (3, second_value, ADVICE, THU, None)], hours=True)
    assert told(WEEK, [everyone(1), (3, second_value, ADVICE, THU, None)], [WED], hours=True, duty=NIGHT) == '12 of 8'
    empty = {**world([WED], duty=NIGHT, placed=False), 'policies': [quota]}
    for engine in (cp_sat, basic):
        assert len(engine(copy.deepcopy(empty), 5, deterministic=True).get('additions') or ()) == 0, engine.__module__


@pytest.mark.parametrize('zone,first_day,end_day,start_iso,end_iso,change_day,expected_total', [
    ('Europe/London', '2027-03-22', '2027-04-05', '2027-03-27T20:00:00+00:00', '2027-03-28T08:00:00+01:00', '2027-03-28', 11.0),
    ('Europe/London', '2027-10-25', '2027-11-08', '2027-10-30T20:00:00+01:00', '2027-10-31T08:00:00+00:00', '2027-10-31', 13.0),
    ('America/Santiago', '2027-08-30', '2027-09-13', '2027-09-04T20:00:00-04:00', '2027-09-05T08:00:00-03:00', '2027-09-05', 11.0),
], ids=['spring forward', 'fall back', 'skipped midnight'])
@pytest.mark.parametrize('second_value', [None, 5], ids=['no limit', '40 from next day'])
def test_overnight_quota_hours_across_dst_transitions(zone, first_day, end_day, start_iso, end_iso, change_day, expected_total, second_value):
    """Overnight shifts across spring-forward, fall-back and skipped-midnight DST boundaries count 4h pre-midnight."""
    quota = rule(WEEK, [everyone(1), (3, second_value, MUST, None, None)], hours=True)
    for line in quota['definition']['rule']['lines']:
        line['settings']['block_quota'].update(starts_on=first_day, ends_on=end_day)
    quota['definition']['rule']['lines'][1]['starts_on'] = change_day
    data = world([WED], duty=NIGHT)
    data['organisation']['timezone'] = zone
    data['workspace'].update(starts_on=first_day, ends_on=end_day)
    data['quota_context'].update(start='2027-01-01T00:00:00+00:00', end='2027-12-31T23:59:59+00:00')
    shift = data['shifts'][0]
    shift.update(start=start_iso, end=end_iso)
    shift['participants'][0].update(start=start_iso, end=end_iso)
    data['policies'] = [quota]
    result = evaluate(data)
    assert not [f for f in finding_observations(result) if f['rule_id'] == quota['id'] and f['severity'] == 'error']
    week_rows = sorted((r['amount'], r['actual'], r['status'])
                       for r in result['quota_report']['rows']
                       if r['starts_on'] <= change_day < r['ends_on'])
    expected = [(8.0, 4.0, 'met')] if second_value is None else [(8.0, 4.0, 'met'), (40.0, expected_total, 'met')]
    assert week_rows == expected


def test_multiday_duty_excludes_middle_no_limit_day_hours():
    """A 36h shift Wed 20:00-Fri 08:00 with "No limit" on Thursday only counts 4h Wed + 8h Fri = 12h (not 36h)."""
    quota = rule(WEEK, [everyone(2), own(None, THU, FRI)], hours=True)
    data = {**world([WED], duty=NIGHT), 'policies': [quota]}
    shift = data['shifts'][0]
    shift.update(start='2027-06-30T20:00:00+00:00', end='2027-07-02T08:00:00+00:00')
    shift['participants'][0].update(start='2027-06-30T20:00:00+00:00', end='2027-07-02T08:00:00+00:00')
    result = evaluate(data)
    week_rows = [(r['amount'], r['actual'], r['status'])
                 for r in result['quota_report']['rows']
                 if r['starts_on'] <= '2027-07-01' < r['ends_on']]
    assert week_rows == [(16.0, 12.0, 'met')]


def test_manifest_keeps_both_by_rank_readings_under_distinct_keys():
    """Small point 1 (#5573): the two _by_rank readings of a rule do not overwrite each other in input_manifest."""
    limit = rule(WEEK, [everyone(5), rank(2)])
    data = {**world([MON, THU, FRI], rank_from=THU), 'policies': [limit]}
    built = manifest(data)
    policy_keys = sorted(key for key in built['sources'] if key.startswith(f'policies:{limit["id"]}:'))
    assert len(policy_keys) == 4
    assert sum(key.endswith(':none') for key in policy_keys) == 2
    assert sum(key.endswith(':any') for key in policy_keys) == 2


def test_reach_details_count_cache_keys_include_rule_and_numbers_beside_it():
    """Small point 2 (#5573): two workload rules with identical scope but different numbers beside them keep separate counts."""
    rule_with_beside = rule(LIMIT, [everyone(5), rank(2)])
    rule_with_beside['id'] = uid('rule-with-beside')
    rule_alone = rule(LIMIT, [everyone(5)])
    rule_alone['id'] = uid('rule-alone')
    data = {**world([MON, TUE, THU, FRI], rank_from=THU), 'policies': [rule_with_beside, rule_alone]}
    a, b = datetime(2027, 6, 14, tzinfo=UTC), datetime(2027, 7, 12, tzinfo=UTC)
    found = reach(data, [rule_with_beside, rule_alone], a, b, details=True)['details']
    # With rank changing on Thursday, rule_with_beside line 0 counts only Mon-Tue (2) while rule_alone counts all 4.
    beside_actuals = {c['actual'] for row in found[rule_with_beside['id']]['lines'] if row['line'] == 0
                      for p in row['people'] for c in p['counts'] if c['starts_on'].startswith('2027-06-28')}
    alone_actuals = {c['actual'] for row in found[rule_alone['id']]['lines'] if row['line'] == 0
                     for p in row['people'] for c in p['counts'] if c['starts_on'].startswith('2027-06-28')}
    assert beside_actuals == {2} and alone_actuals == {4}


@pytest.mark.parametrize('days', [[THU, FRI], [MON, TUE, THU, FRI]], ids=['without own work', 'with own work'])
def test_cp_sat_advisory_quota_with_others_adds_one_score_term_per_row(days):
    """Small point 3 (#5573): an advisory quota with _others adds one score term per report row, never two."""
    quota = rule(WEEK, [(1, 1, ADVICE, None, None), (3, 5, ADVICE, THU, None)])
    data = {**world(days, placed=False), 'policies': [quota]}
    model = cp_model.CpModel()
    pid = data['memberships'][0]['person_id']
    by_person = {pid: [(s, {'id': f'p-{n}', 'person_id': pid, 'start': s['start'], 'end': s['end'],
                            'participation': 'staff', 'overtime': False},
                        aware(s['start']), aware(s['end']), model.new_bool_var(f'x_{n}'))
                       for n, s in enumerate(data['shifts'])]}
    items, strengths = [], []
    add_quotas(model, data, by_person, lambda *a, **k: None, score_items=items, score_strengths=strengths)
    # 5 quota report rows across the 4-week block -> exactly 5 score items and 5 strengths.
    assert len(items) == len(strengths) == 5


def test_rule_migration_proof_retains_numbers_beside_by_rank_copies_after_cutoff():
    """Small point 4 (#5573): _retained_rules keeps _others on _by_rank copies when ended lines are omitted."""
    with_ended = rule(WEEK, [everyone(5), rank(2), own(1, None, 0)])
    without_ended = rule(WEEK, [everyone(5), rank(2)])
    without_ended['id'] = with_ended['id']
    without_ended['definition']['rule']['lines'][0]['id'] = with_ended['definition']['rule']['lines'][0]['id']
    without_ended['definition']['rule']['lines'][1]['id'] = with_ended['definition']['rule']['lines'][1]['id']
    base = world([MON, THU, FRI], rank_from=THU)
    before = {**copy.deepcopy(base), 'policies': [with_ended]}
    after = {**copy.deepcopy(base), 'policies': [without_ended]}
    retained = _retained_rules(before, '2027-06-14')
    any_copies = [c for c in retained if c.get('_by_rank') == 'any']
    assert len(any_copies) == 2 and all('_others' in c and len(c['_others']) == 1 for c in any_copies)
    assert strict_expanded(before, after, retirement_cutoff='2027-06-14')['equal']


def test_older_each_rule_with_changing_rank_keeps_authored_reach_path_depth():
    """Small point 5 (#5573): an older rule with count='each' and a rank change shows matched_paths at the authored depth."""
    older_each = policy('older-each', {'kind': 'max_duties', 'maximum': 2, 'window': 'week'},
                        all_of(one_of('category_ids', RANK),
                               {'field': 'service_ids', 'op': 'any', 'values': [CLINIC], 'count': 'each'}))
    a, b = datetime(2027, 6, 14, tzinfo=UTC), datetime(2027, 7, 12, tzinfo=UTC)
    no_change = reach({**world([MON, THU, FRI], rank_from=None), 'policies': [older_each]},
                      [older_each], a, b, details=True)['details'][older_each['id']]['lines']
    with_change = reach({**world([MON, THU, FRI], rank_from=THU), 'policies': [older_each]},
                        [older_each], a, b, details=True)['details'][older_each['id']]['lines']
    assert [(r['bucket'], r['people'][0]['matched_paths'], r['clinics'][0]['matched_paths']) for r in with_change] == [
        (r['bucket'], r['people'][0]['matched_paths'], r['clinics'][0]['matched_paths']) for r in no_change
    ] == [([['0.1:service_ids', CLINIC]], ['0.0', '0.1'], ['0.1'])]


GROUP_A, GROUP_B = uid('group-a'), uid('group-b')


def _group_overnight_world(first_day, end_day, shift_day_offset, group_start, group_end, *, placed=True):
    """Two people (`p0`, `p1`) and one 12h overnight shift; only `p0` is eligible so schedulers test `p0`."""
    data = snapshot({
        'zone': 'Etc/UTC', 'first': first_day, 'people': 2,
        'duties': [[shift_day_offset, NIGHT]], 'rules': [], 'leave': [],
        'cover': {NIGHT: [0, None]}, 'placed': [[0, 0]] if placed else [],
    })
    data['workspace']['ends_on'] = end_day
    data['quota_context'] = {'start': '2026-01-01T00:00:00+00:00', 'end': '2028-01-01T00:00:00+00:00', 'complete': True}
    for definition in (
        *(row['definition'] for row in data['types'].values()),
        *(shift['type_snapshot']['definition'] for shift in data['shifts']),
    ):
        definition['requirements'][0]['target'] = 1
    p0, p1 = uid('p0'), uid('p1')
    data['eligibilities'] = [e for e in data['eligibilities'] if e['person_id'] == p0]
    always = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['programmes'] = {
        GROUP_A: {'id': GROUP_A, 'name': 'Synthetic group A', **always},
        GROUP_B: {'id': GROUP_B, 'name': 'Synthetic group B', **always},
    }
    data['programme_memberships'] = [
        {'id': uid('p0-ga'), 'person_id': p0, 'programme_id': GROUP_A, 'department_id': DEPARTMENT,
         'active': True, 'starts_on': group_start, 'ends_on': group_end or '2029-01-01'},
        {'id': uid('p1-gb'), 'person_id': p1, 'programme_id': GROUP_B, 'department_id': DEPARTMENT,
         'active': True, 'starts_on': '2020-01-01', 'ends_on': '2029-01-01'},
    ]
    return data


def _group_quota_policy(path, first_day, end_day, unrelated_start, unrelated_end):
    """Mandatory Group A max 6h weekly quota paired with an unrelated dated line across all 3 split paths."""
    base_rule = {
        'kind': 'block_quota', 'starts_on': first_day, 'ends_on': end_day,
        'comparison': 'maximum', 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week',
    }
    p1 = uid('p1')
    ga_scope = all_of(one_of('programme_ids', GROUP_A))
    if path == 'baseline':
        return catalogue(base_rule, 'amount', ('ga', 6, ga_scope, {}))[0]
    if path == 'outranked_no_limit':
        return catalogue(
            base_rule, 'amount',
            ('ga', 6, ga_scope, {}),
            ('p1-nl', None, all_of(one_of('person_ids', p1)),
             {'starts_on': unrelated_start, 'ends_on': unrelated_end}),
        )[0]
    if path == 'others_group_b':
        return catalogue(
            base_rule, 'amount',
            ('ga', 6, ga_scope, {}),
            ('gb', 40, all_of(one_of('programme_ids', GROUP_B)),
             {'starts_on': unrelated_start, 'ends_on': unrelated_end}),
        )[0]
    assert path == 'older_per_person'
    older_rule = policy('older-ga', {**base_rule, 'amount': 6}, ga_scope)
    older_rule['definition']['per_person'] = [
        {'person_id': p1, 'amount': 40, 'starts_on': unrelated_start, 'ends_on': unrelated_end},
    ]
    return older_rule


@pytest.mark.parametrize('path', ['baseline', 'outranked_no_limit', 'others_group_b', 'older_per_person'])
def test_unrelated_dated_line_never_drops_group_end_at_midnight_overnight_hours(path):
    """P0 holds Group A 2026-10-05..2026-10-10 on Fri 20:00-Sat 08:00 (12h) under mandatory Group A max 6h.

    Adding an unrelated dated line (`OUTRANKED` No limit, `_others` Group B 40h, or older `OWN_LINE` per_person 40h)
    must keep P0 at 12.0 / 6.0 (`above_maximum`) in validation and keep both CP-SAT and basic from scheduling it.
    """
    p0 = uid('p0')
    quota = _group_quota_policy(path, '2026-10-05', '2026-10-19', '2026-10-05', '2026-10-06')
    data = {**_group_overnight_world('2026-10-05', '2026-10-19', 4, '2026-10-05', '2026-10-10'),
            'policies': [quota]}
    before = copy.deepcopy(data)
    result = evaluate(data)
    assert data == before
    p0_rows = [
        (r['amount'], r['actual'], r['status'])
        for r in result['quota_report']['rows']
        if r['person_id'] == p0 and r['starts_on'] <= '2026-10-09' < r['ends_on']
    ]
    assert p0_rows == [(6.0, 12.0, 'above_maximum')]
    errors = [
        f for f in finding_observations(result)
        if f['person_id'] == p0 and f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['severity'] == 'error'
    ]
    assert len(errors) == 1 and errors[0]['detail']['actual'] == 12.0 and errors[0]['detail']['amount'] == 6.0

    empty = {
        **_group_overnight_world('2026-10-05', '2026-10-19', 4, '2026-10-05', '2026-10-10', placed=False),
        'policies': [copy.deepcopy(quota)],
    }
    for engine in (cp_sat, basic):
        planned = engine(copy.deepcopy(empty), 5, deterministic=True)
        p0_added = [a for a in (planned.get('additions') or ()) if a['participant']['person_id'] == p0]
        assert p0_added == [], (path, engine.__module__, p0_added)


@pytest.mark.parametrize('path', ['baseline', 'outranked_no_limit', 'others_group_b', 'older_per_person'])
def test_unrelated_dated_line_never_adds_group_gain_at_midnight_overnight_hours(path):
    """Symmetric: P0 gains Group A at 2027-07-01 midnight during Wed 20:00-Thu 08:00 (12h) under Group A max 6h.

    Adding an unrelated dated line must keep P0 at 0.0 / 6.0 (`met`) in validation and allow both schedulers to place
    P0 on the shift, matching the baseline without the unrelated line.
    """
    p0 = uid('p0')
    quota = _group_quota_policy(path, '2027-06-14', '2027-07-12', '2027-06-28', '2027-06-29')
    data = {**_group_overnight_world('2027-06-14', '2027-07-12', WED, '2027-07-01', None),
            'policies': [quota]}
    result = evaluate(data)
    p0_rows = [
        (r['amount'], r['actual'], r['status'])
        for r in result['quota_report']['rows']
        if r['person_id'] == p0 and r['starts_on'] <= '2027-07-01' < r['ends_on']
    ]
    assert p0_rows == [(6.0, 0.0, 'met')]
    assert not [
        f for f in finding_observations(result)
        if f['person_id'] == p0 and f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['severity'] == 'error'
    ]

    empty = {
        **_group_overnight_world('2027-06-14', '2027-07-12', WED, '2027-07-01', None, placed=False),
        'policies': [copy.deepcopy(quota)],
    }
    for engine in (cp_sat, basic):
        planned = engine(copy.deepcopy(empty), 5, deterministic=True)
        p0_added = [a for a in (planned.get('additions') or ()) if a['participant']['person_id'] == p0]
        assert len(p0_added) == 1, (path, engine.__module__, p0_added)


@pytest.mark.parametrize(
    'group_start,group_end,expected_rows,can_place',
    [
        ('2026-10-05', '2026-10-10', [(8.0, 4.0, 'met'), (40.0, 12.0, 'met')], True),
        ('2026-10-10', None, [(8.0, 12.0, 'above_maximum'), (40.0, 4.0, 'met')], False),
    ],
    ids=['leaves group into everyone at midnight', 'enters group from everyone at midnight'],
)
def test_everyone_plus_group_handoff_at_midnight_still_splits_overnight_hours(
    group_start, group_end, expected_rows, can_place,
):
    """When Everyone 40h actually takes over from (or hands off to) Group A 8h at midnight, hours split at midnight."""
    p0 = uid('p0')
    base_rule = {
        'kind': 'block_quota', 'starts_on': '2026-10-05', 'ends_on': '2026-10-19',
        'comparison': 'maximum', 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week',
    }
    quota = catalogue(
        base_rule, 'amount',
        ('everyone', 40, None, {}),
        ('ga', 8, all_of(one_of('programme_ids', GROUP_A)), {}),
    )[0]
    data = {**_group_overnight_world('2026-10-05', '2026-10-19', 4, group_start, group_end),
            'policies': [quota]}
    result = evaluate(data)
    p0_rows = sorted(
        (r['amount'], r['actual'], r['status'])
        for r in result['quota_report']['rows']
        if r['person_id'] == p0 and r['starts_on'] <= '2026-10-09' < r['ends_on']
    )
    assert p0_rows == expected_rows
    empty = {
        **_group_overnight_world('2026-10-05', '2026-10-19', 4, group_start, group_end, placed=False),
        'policies': [copy.deepcopy(quota)],
    }
    for engine in (cp_sat, basic):
        planned = engine(copy.deepcopy(empty), 5, deterministic=True)
        p0_added = [a for a in (planned.get('additions') or ()) if a['participant']['person_id'] == p0]
        assert len(p0_added) == int(can_place), (engine.__module__, p0_added)

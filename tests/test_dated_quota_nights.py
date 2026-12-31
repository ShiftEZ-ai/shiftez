"""A night belongs to the day on which it starts, also where one line of a quota follows another at that midnight (#4887).

The judge counts by hand: a narrower line has the nights that start on its days, everyone's line all the others. In a period the line
of the last night counts all of them (last_number.py, #5044)."""
import copy
import random
from collections import Counter

import pytest

from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.validation import evaluate, finding_observations

from .last_number import counted
from .rota_strategies import DEPARTMENT, RANK, uid
from .test_blank_dated import ADVICE, BLANK, DAYS, KINDS, MUST, OTHER, OTHER_KINDS, WHO, on, rule, world
from .test_dated_older_quota import judged as judged_older
from .test_dated_older_quota import older, periods, planned, told

ENGINES = [cp_sat, basic]
ANY_SEVEN = 'a quota of any seven days'
QUOTAS = [kind for kind in (*KINDS, *OTHER_KINDS) if kind.startswith('a quota')]


def windows(kind):
    return [(a, a + 7) for a in range(DAYS - 6)] if kind == ANY_SEVEN else periods(kind, 0, DAYS)


def broken(kind, everyone, own, a, b, nights):
    """The numbers these nights break."""
    a, b = 0 if a is None else a, DAYS if b is None else b
    return {number for number, count in counted(windows(kind), nights, lambda day: [own if a <= day < b else everyone]) if count > number}


@pytest.mark.parametrize('tier', [3, 2], ids=['person', 'rank'])
@pytest.mark.parametrize('kind', QUOTAS)
def test_drawn_nights_count_under_the_line_of_the_day_they_start(kind, tier):
    rng, edge = random.Random(f'nights {kind} {tier}'), 0
    for n in range(30):
        everyone, own = rng.sample(range(4), 2)
        a, b = rng.choice([(None, 10), (10, None), (14, None), (None, 14), (17, None), (None, 17), (7, 14), (10, 17), (3, 24), *([] if kind == ANY_SEVEN else [(9, 10)])])
        nights = sorted({*rng.sample(range(DAYS), rng.randint(0, 6)), *(d - back for d in (a, b) if d for back in (1, 1, 2, 3) if rng.random() < .6)})
        if n % 2:  # everyone's number is one less than the nights of their fullest period
            free = [d for d in nights if not (a or 0) <= d < (b or DAYS)]
            everyone = max(0, max(sum(first <= d < end for d in free) for first, end in windows(kind)) - 1)
        policy = rule(kind, [(1, everyone, MUST, None, None), (tier, own, MUST, a, b)])
        expected = broken(kind, everyone, own, a, b, nights)
        assert {number for number, _ in told(world(nights, duty='night'), policy)} == expected, (everyone, own, a, b, nights)
        edge += expected != broken(kind, everyone, own, a, b, [d for d in nights if d + 1 not in (a, b)])
        if n < 3:
            for engine in ENGINES:
                placed = planned(engine, nights, policy, duty='night')
                assert not broken(kind, everyone, own, a, b, placed), (engine.__module__, everyone, own, a, b, nights, placed)
    assert edge >= 3  # the night over a border decides


@pytest.mark.parametrize('kind', [kind for kind in QUOTAS if kind in KINDS])
def test_drawn_nights_count_under_the_row_of_the_day_they_start(kind):
    """The older format: a row is a block of its own."""
    rng = random.Random(f'older nights {kind}')
    for n in range(30):
        everyone, cuts = rng.randint(0, 3), sorted(rng.sample((0, 3, 7, 10, 14, 17, 21, 24, DAYS), rng.randint(2, 4)))
        rows = [(rng.randint(0, 4), a, b) for a, b in zip(cuts, cuts[1:]) if rng.random() < .7] or [(2, *cuts[:2])]
        nights = sorted({*rng.sample(range(DAYS), rng.randint(3, 10)), *(d - 1 for d in cuts if d and rng.random() < .8)})
        assert told(world(nights, duty='night'), older(everyone, rows, kind)) == judged_older(kind, everyone, rows, nights), (everyone, rows, nights)
        if n < 3:
            for engine in ENGINES:
                placed = planned(engine, nights, older(everyone, rows, kind), duty='night')
                assert not judged_older(kind, everyone, rows, placed), (engine.__module__, everyone, rows, nights, placed)


BEGINS = {'on a Thursday': 10, 'on a Monday': 14}


@pytest.mark.parametrize('begins', BEGINS.values(), ids=BEGINS)
@pytest.mark.parametrize('form', ['person', 'rank', 'older format'])
@pytest.mark.parametrize('everyone', [0, 2])
def test_the_evening_before_an_own_line_begins_counts_for_everyone(everyone, form, begins):
    policy = older(everyone, [(9, begins, None)]) if form == 'older format' else rule(
        'a quota each calendar week', [(1, everyone, MUST, None, None), (3 if form == 'person' else 2, 9, MUST, begins, None)])
    nights = list(range(begins - everyone - 1, begins))
    assert told(world(nights, duty='night'), policy) == {(everyone, everyone + 1): 1}
    for engine in ENGINES:
        assert len(planned(engine, nights, policy, duty='night')) == everyone, engine.__module__


@pytest.mark.parametrize('gains,lines', [
    (True, [(None, 10)]), (True, [(None, None)]), (True, [(10, None)]), (False, [(None, 10)]), (False, [(None, None)]), (False, [(None, 9), (10, None)]),
], ids=['a rank from the day its line ends', 'a rank from that day', 'a rank and its line from that day', 'a rank and its line until that day',
        'a rank until that day', 'a rank until that day, its line with a gap'])
def test_no_night_is_left_out_where_a_rank_changes_at_midnight(gains, lines):
    """Nobody may work a night. The rank changes on day 10: the line of the last night counts all, the one before it its own nights."""
    policy = rule('a quota of the whole block', [(1, 0, MUST, None, None), *((2, 0, MUST, a, b) for a, b in lines)])
    if not gains:
        for row in policy['definition']['rule']['lines'][1:]:
            row['who'] = {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [OTHER]}]}

    def whose(day):
        return ['rank' if (day >= 10) == gains and any((a or 0) <= day < (b or DAYS) for a, b in lines) else 'everyone']
    for nights in ([9], [8, 9, 10], [10]):
        data = world(nights, duty='night', rank_from=10)
        found = told(data, policy)
        expected = Counter()
        for (_, count), times in counted([(0, DAYS)], nights, whose).items():
            expected[0, count] += times
        assert found == expected, (nights, found)
        for engine in ENGINES:
            empty = {**world(nights, duty='night', rank_from=10, placed=False), 'policies': [copy.deepcopy(policy)]}
            assert not engine(empty, 5, deterministic=True).get('additions'), engine.__module__


def test_a_person_line_and_a_rank_that_begin_together_leave_the_night_before_to_everyone():
    lines = [(1, 0, MUST, None, None), (2, 9, MUST, 10, None), (3, 9, MUST, 10, None)]
    assert WHO[3]['conditions'][0]['values'] == [uid('p0')]
    for nights, found in (([9], {(0, 1): 1}), ([10], {}), ([9, 10], {(0, 1): 1})):
        assert told(world(nights, duty='night'), rule('a quota each calendar week', lines)) == Counter(found)


GROUP, SKILL, P = uid('group'), uid('skill'), uid('p0')
HELD = {'a group': ('programme_ids', GROUP), 'a skill': ('capability_ids', SKILL), 'a second rank': ('category_ids', OTHER)}


def holding(what, a, b, nights, placed=True):
    """One person who has the group, the skill or the second rank from day a until day b."""
    data = world(nights, duty='night', placed=placed)
    dates = {'starts_on': on(a) or '2020-01-01', 'ends_on': on(b) or '2029-01-01'}
    always = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    if what == 'a group':
        data['programmes'] = {GROUP: {'id': GROUP, 'name': 'Synthetic group', **always}}
        data['programme_memberships'] = [{'id': uid('in-group'), 'person_id': P, 'programme_id': GROUP, 'department_id': DEPARTMENT, 'active': True, **dates}]
    elif what == 'a skill':
        data['capabilities'] = {SKILL: {'id': SKILL, 'name': 'Synthetic skill', 'service_ids': [], 'expiry_required': False, **always}}
        data['grants'] = [{'id': uid('grant'), 'person_id': P, 'capability_id': SKILL, 'department_id': DEPARTMENT, 'service_id': None, 'revoked': False, **dates}]
    else:
        [member] = data['memberships']
        data['categories'][OTHER] = {**data['categories'][RANK], 'id': OTHER, 'name': 'Second synthetic rank'}
        data['memberships'] = [member, {**member, 'id': uid('second'), 'category_id': OTHER, **dates}]
    return data


def held_rule(what, everyone, theirs, kind='a quota each calendar week'):
    policy = rule(kind, [(1, everyone, MUST, None, None), (2, theirs, MUST, None, None)])
    field, value = HELD[what]
    policy['definition']['rule']['lines'][1]['who'] = {'conditions': [{'field': field, 'op': 'any', 'values': [value]}]}
    return policy


@pytest.mark.parametrize('dates,theirs', [((None, 9), True), ((9, None), False), ((None, None), True)], ids=['ends', 'begins', 'holds'])
@pytest.mark.parametrize('what', HELD)
def test_a_night_counts_under_what_the_person_holds_when_it_begins(what, dates, theirs):
    """The night of day 8 runs into day 9, on which the group, the skill or the second rank ends or begins."""
    for everyone, own in ((0, 5), (5, 0)):
        policy, forbidden = held_rule(what, everyone, own), own == 0 if theirs else everyone == 0
        assert told(holding(what, *dates, [8]), policy) == ({(0, 1): 1} if forbidden else {}), (everyone, own)
        for engine in ENGINES:
            empty = {**holding(what, *dates, [8], placed=False), 'policies': [copy.deepcopy(policy)]}
            assert len(engine(empty, 5, deterministic=True).get('additions') or ()) == (not forbidden), (engine.__module__, everyone, own)


@pytest.mark.parametrize('kind', QUOTAS)
@pytest.mark.parametrize('what', HELD)
def test_drawn_nights_count_under_what_the_person_holds_when_they_begin(what, kind):
    rng, hit = random.Random(f'held {what} {kind}'), 0
    for _ in range(12):
        everyone, own = rng.sample(range(4), 2)
        a, b = rng.choice([(None, 10), (10, None), (14, None), (None, 14), (17, None), (None, 17), (7, 14), (9, 10)])
        nights = sorted({*rng.sample(range(DAYS), rng.randint(1, 7)), *(d - back for d in (a, b) if d for back in (1, 2) if rng.random() < .8)})
        expected = broken(kind, everyone, own, a, b, nights)
        assert {number for number, _ in told(holding(what, a, b, nights), held_rule(what, everyone, own, kind))} == expected, (everyone, own, a, b, nights)
        hit += bool(expected)
    assert hit > 3


@pytest.mark.parametrize('dates,credited', [((None, 9), False), ((9, None), False), ((None, None), True)], ids=['ends', 'begins', 'holds'])
@pytest.mark.parametrize('what', HELD)
def test_a_minimum_gives_credit_only_for_what_holds_through_the_night(what, dates, credited):
    """A limit counts the night of day 8 by its beginning; a minimum of the group is not met by a night that runs past it."""
    policy = held_rule(what, 0, 1, 'a quota of the whole block')
    for row in policy['definition']['rule']['lines']:
        row['numbers'] = {'min': row['numbers']['max']}
    found = finding_observations(evaluate({**holding(what, *dates, [8]), 'policies': [policy]}))
    assert [f['detail']['line'] for f in found if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['severity'] == 'error'] == ([] if credited else [1])


@pytest.mark.parametrize('dates,free', [((None, 9), False), ((9, None), True)], ids=['the advice ends', 'the advice begins'])
@pytest.mark.parametrize('kind', QUOTAS)
def test_no_limit_takes_the_strength_that_holds_when_the_night_begins(kind, dates, free):
    """Nobody may work a night, and one person has "No limit" with a blank strength. It takes the rank's advice, which frees no
    one from a must; without the rank's line it is a must itself. The rank's line changes at the midnight inside the night."""
    policy = rule(kind, [(1, 0, MUST, None, None), (2, 5, ADVICE, *dates), (3, None, BLANK, None, None)])
    assert told(world([8], duty='night'), policy) == ({} if free else {(0, 1): 7 if kind == 'a quota of any seven days' else 1})
    for engine in ENGINES:
        empty = {**world([8], duty='night', placed=False), 'policies': [copy.deepcopy(policy)]}
        assert len(engine(empty, 5, deterministic=True).get('additions') or ()) == free, engine.__module__


@pytest.mark.parametrize('what', HELD)
def test_a_night_over_a_change_never_raises_the_share_of_a_maximum(what):
    """The group may do at most 5 duties for eight session days, in proportion to the days the person is in it. They leave on
    day 10. The night of day 9 is no day of their share (2 of 8, so at most 1), yet it counts as a duty when they work it."""
    days = [2, 5, 9, 12, 14, 16, 20, 22]

    def rota(worked, placed=True):
        data = holding(what, None, 10, days, placed=placed)
        for day, shift in zip(days, data['shifts']):
            if day != 9:  # only one session runs over a midnight
                shift['start'], shift['end'] = f'{on(day)}T08:00:00+00:00', f'{on(day)}T16:00:00+00:00'
            shift['participants'] = [{**place, 'start': shift['start'], 'end': shift['end']} for place in shift['participants'] if day in worked]
        return data

    policy = held_rule(what, 9, 5, 'a quota of the whole block')
    policy['definition']['rule']['lines'][1]['settings']['block_quota'].update(
        proration_bounds='maximum', rounding='nearest', proration_basis='countable_session_days')
    for worked, found in (([2, 5], {(1, 2): 1}), ([2, 9], {(1, 2): 1}), ([2], {}), ([9], {})):
        assert told(rota(worked), policy) == found, worked
    for engine in ENGINES:
        empty = {**rota([], placed=False), 'policies': [copy.deepcopy(policy)]}
        chosen = {row['shift_id'] for row in engine(empty, 5, deterministic=True).get('additions') or ()}
        assert sum(shift['id'] in chosen for shift in empty['shifts'][:3]) == 1, engine.__module__


@pytest.mark.parametrize('what', ['own line', *HELD])
def test_the_night_before_a_line_begins_never_raises_the_share_of_everyone(what):
    """Everyone may do at most 5 duties in seven session days, in proportion to the days that are theirs. A narrower line
    begins on day 10, so two days are everyone's: 5 x 2/7 is at most 1. The night of day 9 is no third day (at most 2)."""
    days = list(range(7, 14))

    def rota(worked, placed=True):
        data = world(days, duty='night', placed=placed) if what == 'own line' else holding(what, None, None, days, placed=placed)
        for day, shift in zip(days, data['shifts']):
            if day != 9:  # only one session runs over a midnight
                shift['start'], shift['end'] = f'{on(day)}T08:00:00+00:00', f'{on(day)}T16:00:00+00:00'
            shift['participants'] = [{**place, 'start': shift['start'], 'end': shift['end']} for place in shift['participants'] if day in worked]
        return data

    kind = 'a quota each calendar week'
    policy = rule(kind, [(1, 5, MUST, None, None), (3, 9, MUST, 10, None)]) if what == 'own line' else held_rule(what, 5, 9, kind)
    lines = policy['definition']['rule']['lines']
    lines[1]['starts_on'] = on(10)
    for line in lines:
        line['settings']['block_quota'].update(proration_bounds='maximum', rounding='nearest', proration_basis='countable_session_days')
    for worked, found in (([7, 8], {(1, 2): 1}), ([7, 9], {(1, 2): 1}), ([7], {}), ([7, 10, 11, 12, 13], {})):
        assert told(rota(worked), policy) == found, worked
    for engine in ENGINES:
        empty = {**rota([], placed=False), 'policies': [copy.deepcopy(policy)]}
        chosen = {row['shift_id'] for row in engine(empty, 5, deterministic=True).get('additions') or ()}
        assert sum(shift['id'] in chosen for shift in empty['shifts'][:3]) == 1, engine.__module__


@pytest.mark.parametrize('hours', ['every line', 'the narrower line'])
@pytest.mark.parametrize('what', ['own line', *HELD])
def test_a_line_for_some_hours_never_takes_a_night_from_everyone(what, hours):
    """Everyone may do no duty; a narrower line for the hours until noon allows 5 and ends on day 9. The night of day 8 is
    in its hours only after midnight, when it is over: it stays everyone's."""
    kind = 'a quota of the whole block'
    data = lambda placed=True: world([8], duty='night', placed=placed) if what == 'own line' else holding(what, None, 9, [8], placed=placed)
    policy = rule(kind, [(1, 0, MUST, None, None), (3, 5, MUST, None, 9)]) if what == 'own line' else held_rule(what, 0, 5, kind)
    for line in policy['definition']['rule']['lines'][hours == 'the narrower line':]:
        line.update(start_time='00:00', end_time='12:00')
    assert told(data(), policy) == {(0, 1): 1}
    for engine in ENGINES:
        assert not engine({**data(placed=False), 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True).get('additions'), engine.__module__


def shared(everyone, *narrower, basis='countable_session_days'):
    policy = rule('a quota each calendar week', [(1, everyone, MUST, None, None), *((3, 9, MUST, a, b) for a, b in narrower)])
    for line in policy['definition']['rule']['lines']:
        line['settings']['block_quota'].update(proration_bounds='maximum', rounding='nearest', proration_basis=basis)
    return policy


def test_the_night_before_a_line_begins_is_not_held_against_a_share_of_no_days():
    """The first session is the night before the person's own line begins, so no day of the week is everyone's: their share
    has no part of it, and one night cannot be too many. With one day of their own the share is there again."""
    days = [9, 10, 11, 12, 13]

    def rota(worked, days=days, placed=True):
        data = world(days, duty='night', placed=placed)
        for day, shift in zip(days, data['shifts']):
            shift['participants'] = [place for place in shift['participants'] if day in worked]
            if day != 9:
                shift['start'], shift['end'] = f'{on(day)}T08:00:00+00:00', f'{on(day)}T16:00:00+00:00'
                shift['participants'] = [{**place, 'start': shift['start'], 'end': shift['end']} for place in shift['participants']]
        return data

    assert told(rota([9]), shared(5, (10, None))) == {}
    assert told(rota([7, 9], [7, *days]), shared(5, (10, None))) == {(1, 2): 1}
    for engine in ENGINES:
        assert len(engine({**rota([], placed=False), 'policies': [shared(5, (10, None))]}, 5, deterministic=True).get('additions') or ()) == 5, engine.__module__


def test_a_duty_on_a_day_without_a_share_still_counts():
    """Everyone's only days are a Friday and a Saturday, on which the department is closed: 0 of 5 working days. A duty by
    day on the Friday is one too many."""
    policy = shared(5, (None, 11), (13, None), basis='department_days')
    assert told(world([11]), policy) == {(0, 1): 1}
    assert told(world([10]), policy) == {}


@pytest.mark.parametrize('what', HELD)
def test_a_night_over_a_change_does_not_prove_a_share_of_no_days(what):
    """A block of six weeks of which four are planned. The person leaves the group at the midnight inside the only night, so
    no planned day shows the group's share. That stays open, and the message says who, which limit and what helps."""
    policy = held_rule(what, 5, 5, 'a quota of the whole block')
    for line in policy['definition']['rule']['lines']:
        line['settings']['block_quota'].update(ends_on=on(DAYS + 14), proration_bounds='maximum', rounding='nearest', proration_basis='countable_session_days')
    result = evaluate({**holding(what, None, 9, [8]), 'policies': [policy]})
    [finding] = [f for f in result['findings'] if f['code'] == 'QUOTA_PRORATION_UNRESOLVED' and f['detail']['line'] == 1]
    assert finding['severity'] == 'error' and not result['quota_report']['complete']
    name = holding(what, None, 9, [8])['people'][P]['display_name']
    assert f'the share of “dated” for {name} cannot be worked out. Plan the missing duties' in finding['message']

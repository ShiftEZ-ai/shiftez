"""Lines with dates and limits counted over a period: what a line takes from the line above can change inside it.

The judge below is written from the meaning alone. It uses no function of rule_lines or conditions:
in one counting window a blank strength is one strength, the strongest it takes on any day of the window on which it applies.
A line for some weekdays applies on those days only: what holds above it on the others says nothing of its strength.
"No limit" is no number to keep: it frees only the days on which it is a must itself."""
import copy
import random
from datetime import date, datetime, timedelta, timezone

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_map import reach
from packages.domain.validation import evaluate, finding_observations
from tests.last_number import counted
from tests.rota_strategies import CLINIC, DEPARTMENT, RANK, policy as synthetic_policy, snapshot, uid

pytestmark = pytest.mark.unit

MUST, ADVICE, BLANK = 'mandatory', 'medium', None
FIRST, DAYS = date(2027, 6, 14), 28  # a Monday; four weeks, with the first of July on day 17
OTHER = uid('other-rank')
WHO = {1: None, 2: {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, 3: {'conditions': [{'field': 'person_ids', 'values': [uid('p0')]}]}}


def on(day):
    return None if day is None else str(FIRST + timedelta(days=day))


BLOCK = {'starts_on': on(0), 'ends_on': on(DAYS), 'metric': 'duties'}
# How a limit counts: its settings, and its windows as first and last-but-one day, by hand.
WEEKS = [(0, 7), (7, 14), (14, 21), (21, 28)]
KINDS = {
    'a quota each calendar week': ('block_quota', {**BLOCK, 'window_alignment': 'calendar_week'}, WEEKS),
    'a quota each seven days': ('block_quota', {**BLOCK, 'window_alignment': 'fixed', 'window_days': 7}, WEEKS),
    'a quota each fourteen days': ('block_quota', {**BLOCK, 'window_alignment': 'fixed', 'window_days': 14}, [(0, 14), (14, 28)]),
    'a quota repeated each week': ('block_quota', {**BLOCK, 'ends_on': None, 'repeat': True, 'window_alignment': 'calendar_week'}, WEEKS),
    'a quota each calendar month': ('block_quota', {**BLOCK, 'window_alignment': 'calendar_month'}, [(0, 17), (17, 28)]),
    'a quota of the whole block': ('block_quota', BLOCK, [(0, 28)]),
    'a limit a week': ('max_duties', {'window': 'week'}, WEEKS),
}
# Ways to count without fixed windows, for the test that needs none.
OTHER_KINDS = {
    'a quota of any seven days': ('block_quota', {**BLOCK, 'window_alignment': 'rolling', 'window_days': 7}, None),
    'days in a row': ('max_consecutive_days', {}, None),
}
LONG = {kind for kind, (_, _, windows) in KINDS.items() if windows != WEEKS}


def rule(kind, lines, hours=False, weekdays=range(7), clock=('00:00', '24:00')):
    """`lines`: (tier, value, strength, first day, end day). No value is "No limit". Weekdays and hours are those of every line."""
    name, settings, _ = {**KINDS, **OTHER_KINDS}[kind]
    settings = {**copy.deepcopy(settings), **({'metric': 'scheduled_hours'} if hours and name == 'block_quota' else {})}
    name = 'max_hours' if hours and name == 'max_duties' else name
    rows = [{'id': uid(f'dated-{n}'), 'who': WHO[tier], 'settings': {name: settings}, 'starts_on': on(a), 'ends_on': on(b),
             'weekdays': list(weekdays), 'start_time': clock[0], 'end_time': clock[1], 'numbers': {'max': {'value': value if value is None else value * (8 if hours else 1), 'level': strength}}} for n, (tier, value, strength, a, b) in enumerate(lines)]
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'days_in_a_row' if name == 'max_consecutive_days' else 'workload_limit', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': rows}},
                                                 context={'historical': True}).model_dump(mode='json')
    return {'id': uid('dated-rule'), 'name': 'dated', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def world(days, placed=True, rank_from=None, duty='day'):
    """One person, one duty on each of these days (`duty`: eight hours by day or twelve by night). `rank_from`: the day they get the rank (none: they have it)."""
    data = snapshot({'zone': 'Etc/UTC', 'first': str(FIRST), 'people': 1, 'duties': [[d, duty] for d in days], 'rules': [], 'leave': [],
                     'cover': {duty: [0, None]}, 'placed': [[n, 0] for n in range(len(days))] if placed else []})
    data['workspace']['ends_on'] = on(DAYS)
    data['quota_context'] = {'start': '2027-05-01T00:00:00+00:00', 'end': '2027-09-01T00:00:00+00:00', 'complete': True}
    for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
        definition['requirements'][0]['target'] = 1
    if rank_from is not None:
        [member] = data['memberships']
        data['categories'][OTHER] = {**data['categories'][RANK], 'id': OTHER, 'name': 'Another synthetic rank'}
        data['memberships'] = [{**member, 'category_id': OTHER, 'ends_on': on(rank_from)}, {**member, 'id': uid('promoted'), 'starts_on': on(rank_from)}]
    return data


@pytest.mark.parametrize('hours', [True, False], ids=['hours', 'duties'])
@pytest.mark.parametrize('with_unrelated_rest', [False, True], ids=['two copies', 'three copies with unrelated rest'])
def test_mandatory_and_advisory_workload_lines_never_share_counting_family(hours, with_unrelated_rest):
    """An advisory line on Monday to Wednesday cannot add work to the mandatory Thursday to Sunday line."""
    policy = rule('a limit a week', [(1, 5, ADVICE, None, None), (1, 1, MUST, None, None)], hours=hours)
    policy['definition']['rule']['lines'][0]['weekdays'] = [0, 1, 2]
    policy['definition']['rule']['lines'][1]['weekdays'] = [3, 4, 5, 6]
    data = {**world((0, 3)), 'policies': [policy]}
    if with_unrelated_rest:
        data['policies'].append(synthetic_policy('unrelated rest', {'kind': 'min_rest', 'hours': 1}))
    copies = active_rules(data['policies'], context=data)
    assert len(copies) == (3 if with_unrelated_rest else 2)
    assert [finding for finding in evaluate(data)['findings'] if finding['rule_id'] == policy['id']] == []


def test_dated_weekly_quota_keeps_linking_alongside_unrelated_count_each_rule():
    """An unrelated `count='each'` max_duties rule must not prevent mandatory dated weekly block_quota lines from linking."""
    quota = rule('a quota each calendar week', [(1, 3, MUST, None, 3), (1, 5, MUST, 3, None)], hours=True)
    each_limit = synthetic_policy('each clinic duties', {'kind': 'max_duties', 'maximum': 10, 'window': 'week'},
                                  {'conditions': {'match': 'all', 'conditions': [
                                      {'field': 'service_ids', 'op': 'any', 'values': [CLINIC], 'count': 'each'},
                                  ]}})
    data = {**world(range(6)), 'policies': [quota, each_limit]}
    found = [(f['code'], f['severity'], f['detail']['amount'], f['detail']['actual'])
             for f in finding_observations(evaluate(data)) if f['rule_id'] == quota['id']]
    assert found == [('QUOTA_ABOVE_MAXIMUM', 'error', 40.0, 48.0)]


def errors(data, policy):
    return {f['detail']['line'] for f in evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings'] if f['rule_id'] == policy['id'] and f['severity'] == 'error'}


def every_error(data, policy):
    """As `errors`, with the lines kept inside the one visible issue of a person and period."""
    return {f['detail']['line'] for f in finding_observations(evaluate({**copy.deepcopy(data), 'policies': [policy]})) if f['rule_id'] == policy['id'] and f['severity'] == 'error'}


def judged(kind, lines, days, rank_from=None, weekdays=range(7), listed=range(DAYS)):
    """The lines whose must these days break. `listed`: the days of a day set to which all lines are tied. In each period the number
    of the last work counts all of it and one before it its own (last_number.py). Hours and duties a week are limits for safety:
    whatever their lines count alone still stands, and where only dates change that is all."""
    name, _, windows = KINDS[kind]

    def counts(d):
        return d % 7 in weekdays and d in listed

    def names(n, d):
        return lines[n][0] != 2 or rank_from is None or d >= rank_from

    def applies(n, d):
        return counts(d) and (lines[n][3] or 0) <= d < (DAYS if lines[n][4] is None else lines[n][4]) and names(n, d)

    def strength(n, d):
        tier, _, own, _, _ = lines[n]
        if own is not None:
            return own
        above = [k for k in range(len(lines)) if lines[k][0] < tier and lines[k][2] is not None and lines[k][1] is not None and applies(k, d)]
        nearest = max((lines[k][0] for k in above), default=None)
        return MUST if nearest is None or any(lines[k][2] == MUST for k in above if lines[k][0] == nearest) else ADVICE
    broken = set()
    for first, end in windows:
        must = {n for n in range(len(lines)) if any(applies(n, d) and strength(n, d) == MUST for d in range(first, end))}

        def taken(n, d, *, must=must):  # by a narrower must that applies that day; an advice gives way to any narrower line
            return any(applies(w, d) and lines[w][0] > lines[n][0] and (w in must and (lines[w][1] is not None or strength(w, d) == MUST) or n not in must)
                       for w in range(len(lines)))

        def holds(d, *, must=must, taken=taken):  # the musts alone: an advice beside them neither has the last work nor adds any
            return [n for n in must if applies(n, d) and lines[n][1] is not None and not taken(n, d)]
        if name == 'block_quota' or rank_from is not None and any(line[0] == 2 for line in lines):
            broken |= {n for n, count in counted([(first, end)], days, holds) if count > lines[n][1]}
        for n in must if name == 'max_duties' else ():  # alone: its people's work of the whole week in which it applies to some
            mine = [d for d in days if first <= d < end and counts(d) and not taken(n, d)]
            if lines[n][1] is not None and any(applies(n, d) for d in mine) and sum(names(n, d) for d in mine) > lines[n][1]:
                broken.add(n)
    return broken


def drawn(rng, kind):
    dates = (None, 3, 7, 10, 14, 17, 18)
    if rng.random() < .5:  # a must for everyone, a rank that changes on a date, and a blank for the person or beside it
        change = rng.choice(dates[1:])
        lines = [(1, rng.randint(0, 3), MUST, None, None), (2, rng.randint(1, 4), rng.choice((ADVICE, MUST)), change, None),
                 (3, rng.choice((None, 2, 3, 4, 5)), BLANK, None, None)]
        days = sorted(rng.sample(range(max(0, change - 5), min(DAYS, change + 9)), rng.randint(4, 9)))
        return lines, days, None
    lines = []
    for tier in sorted(rng.choice([1, 1, 2, 2, 3]) for _ in range(rng.randint(2, 4))):
        a, b = rng.choice(dates), rng.choice((None, None, 10, 14, 17, 21, 24))
        if a is not None and b is not None and a >= b:
            b = None
        lines.append((tier, rng.choice((None, 0, 1, 2, 3, 4, 5)), rng.choice((MUST, BLANK, ADVICE)), a, b))
    return lines, sorted(rng.sample(range(DAYS), rng.randint(2, 9))), rng.choice((None, None, None, 3, 9, 16))


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('seed', range(6))
def test_the_check_breaks_exactly_the_musts_the_meaning_breaks(kind, seed):
    rng, hit = random.Random(f'{kind}{seed}'), 0
    for _ in range(40):
        lines, days, rank_from = drawn(rng, kind)
        expected = judged(kind, lines, days, rank_from)
        found = every_error(world(days, rank_from=rank_from), rule(kind, lines))
        assert found == expected, (lines, days, rank_from, found, expected)
        hit += bool(expected)
    assert hit > 5


@pytest.mark.parametrize('kind', KINDS)
def test_neither_scheduler_places_what_the_meaning_forbids(kind):
    rng = random.Random(kind)
    for _ in range(12):
        lines, days, rank_from = drawn(rng, kind)
        empty = world(days, placed=False, rank_from=rank_from)
        for engine in (cp_sat, greedy):
            result = engine({**copy.deepcopy(empty), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
            chosen = {row['shift_id'] for row in result.get('additions', ())}
            placed = [d for d, shift in zip(days, empty['shifts']) if shift['id'] in chosen]
            assert not judged(kind, lines, placed, rank_from), (engine.__module__, result['status'], lines, days, placed)


@pytest.mark.parametrize('kind', [*KINDS, 'a quota of any seven days'])
def test_an_advice_changes_no_mandatory_error(kind):
    """An advice never replaces a must (owner's decision): the errors, with their periods and counts, are those without the advice."""
    def told(lines, days, rank_from):
        policy = rule(kind, lines)
        return sorted((f['start'], f['end'], f['detail'].get('amount', f['detail'].get('maximum')), f['detail'].get('actual', f['detail'].get('days')))
                      for f in finding_observations(evaluate({**world(days, rank_from=rank_from), 'policies': [policy]}))
                      if f['rule_id'] == policy['id'] and f['severity'] == 'error')
    rng, hit = random.Random(f'advice {kind}'), 0
    for _ in range(40):
        lines = [(1, rng.randint(1, 4), MUST, None, None)] + [
            (rng.choice([2, 3]), rng.choice([None, 0, 1, 2, 3]), strength, *rng.choice([(None, None), (day, None), (None, day), (day, day + 7)]))
            for strength in (MUST, ADVICE, ADVICE) for day in [rng.randint(7, 18)]]
        days, rank_from = sorted(rng.sample(range(DAYS), rng.randint(4, 9))), rng.choice([None, None, 4, 11])
        musts = told([line for line in lines if line[2] == MUST], days, rank_from)
        assert told(lines, days, rank_from) == musts, (lines, days, rank_from)
        hit += bool(musts)
    assert hit > 5


DATED = [(1, 2, MUST, None, None), (2, 3, ADVICE, 7, None), (3, 4, BLANK, None, None)]


@pytest.mark.parametrize('hours', [False, True], ids=['duties', 'hours'])
@pytest.mark.parametrize('kind', KINDS)
def test_advice_from_a_date_on_never_takes_the_must_away(kind, hours):
    """Everyone 2 (must), the rank 3 (advice) from the second Monday, one person 4 (blank): five duties in the week before, and after."""
    for days, holds in ((range(0, 5), 4), (range(7, 12), 4 if kind in LONG else 2)):
        policy, empty = rule(kind, DATED, hours), world(list(days), placed=False)
        assert errors(world(list(days)), policy), days
        for engine in (cp_sat, greedy):
            result = engine({**copy.deepcopy(empty), 'policies': [policy]}, 5, deterministic=True)
            assert len(result['additions']) == holds, (engine.__module__, days, result['status'], len(result['additions']))


@pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
@pytest.mark.parametrize('kind', KINDS)
def test_a_week_in_which_the_strength_changes_has_one_strength(kind, engine):
    """The rank's advice begins on a Thursday: three duties before and two after. The person's 4 is a must for all of that window."""
    lines, days = [(1, 2, MUST, None, None), (2, 3, ADVICE, 10, None), (3, 4, BLANK, None, None)], [7, 8, 9, 10, 11]
    assert errors(world(days), rule(kind, lines)) == {2}
    assert not errors(world(days[1:]), rule(kind, lines))
    result = engine({**world(days, placed=False), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
    assert len(result['additions']) == 4


@pytest.mark.parametrize('kind', KINDS)
def test_no_duties_as_a_must_holds_beside_advice_from_a_date_on(kind):
    if kind in LONG:
        return  # one window holds both sides of the date: the person's own number is the must
    lines = [(1, 0, MUST, None, None), (2, 3, ADVICE, 7, None), (3, 4, BLANK, None, None)]
    assert errors(world([8]), rule(kind, lines)) == {0}


@pytest.mark.parametrize('kind', KINDS)
def test_no_limit_for_one_person_clears_the_must_only_as_a_must(kind):
    """"No limit" takes the strength of the line above it like any number. Under the must alone it is the ordinary personal
    exception and clears it. Under advice it is advice, and takes nothing away, with dates or without."""
    everyone, person = (1, 2, MUST, None, None), (3, None, BLANK, None, None)
    clears = [[everyone, person], [everyone, (2, 3, ADVICE, None, None), (3, None, MUST, None, None)]]
    later = [everyone, (2, 3, ADVICE, 7, None), person]  # the advice begins on the second Monday
    for lines in (*clears, [everyone, (2, 3, ADVICE, None, None), person], later):
        free, days = lines in clears, [7, 8, 9, 10, 11]
        assert errors(world(days), rule(kind, lines)) == (set() if free else {0}), lines
        for engine in (cp_sat, greedy):
            result = engine({**world(days, placed=False), 'policies': [rule(kind, lines)]}, 5, deterministic=True)
            assert len(result['additions']) == (5 if free else 2), (engine.__module__, lines, len(result['additions']))
    # Before the date the exception stands under the must and frees those days, and only those, also within one window.
    assert errors(world([0, 1, 2, 3, 4]), rule(kind, later)) == set()
    assert errors(world([4, 5, 6, 7, 8]), rule(kind, later)) == set()


@pytest.mark.parametrize('days,holds', [((7, 8, 9, 10, 11), 4), ((7, 10, 11, 12), 3), ((10, 11, 12), 2)])
def test_a_rolling_limit_has_no_fixed_week_and_takes_the_stricter_answer(days, holds):
    """The rank's advice begins on a Thursday (day 10). A rolling limit reads the strength on the day of each duty: everyone's must
    holds for the duties after it, the person's number for those before. The check and both schedulers say the same."""
    policy = rule('a limit a week', [(1, 2, MUST, None, None), (2, 3, ADVICE, 10, None), (3, 4, BLANK, None, None)])
    for line in policy['definition']['rule']['lines']:
        line['settings']['max_duties'] = {'window': 'rolling', 'window_days': 7}
    assert errors(world(list(days)), policy)
    for engine in (cp_sat, greedy):
        result = engine({**world(list(days), placed=False), 'policies': [policy]}, 5, deterministic=True)
        assert len(result['additions']) == holds, (engine.__module__, len(result['additions']))
        chosen = {row['shift_id'] for row in result['additions']}
        placed = [d for d, shift in zip(days, world(list(days))['shifts']) if shift['id'] in chosen]
        assert not errors(world(placed), policy)


@pytest.mark.parametrize('hours', [False, True], ids=['max_duties', 'max_hours'])
def test_a_rolling_limit_is_never_looser_than_a_calendar_week(hours):
    """Whatever the hand-made judge forbids in some calendar week, the same limit over rolling seven days forbids too."""
    rng, forbidden = random.Random(f'rolling{hours}'), 0
    for _ in range(150):
        lines, days, rank_from = drawn(rng, 'a limit a week')
        if not judged('a limit a week', lines, days, rank_from):
            continue
        forbidden += 1
        policy = rule('a limit a week', lines, hours)
        for line in policy['definition']['rule']['lines']:
            line['settings'] = {name: {**setting, 'window': 'rolling', 'window_days': 7} for name, setting in line['settings'].items() if setting}
        assert errors(world(days, rank_from=rank_from), policy), (lines, days, rank_from)
    assert forbidden > 40


@pytest.mark.parametrize('kind', ['a quota each calendar week', 'a quota each seven days', 'a limit a week'])
def test_a_must_of_one_week_counts_no_work_of_another(kind):
    """The person's 3 is a must in the first week and advice from the second on, where everyone's 5 holds: three duties, then four."""
    lines, days = [(1, 5, MUST, None, None), (2, 9, ADVICE, 7, None), (3, 3, BLANK, None, None)], [0, 1, 2, 7, 8, 9, 10]
    policy = rule(kind, lines)
    assert errors(world(days), policy) == set()
    assert errors(world([0, 1, 2, 3]), policy) == {2} and errors(world([7, 8, 9, 10, 11, 12]), policy) == {0}
    for engine in (cp_sat, greedy):
        assert len(engine({**world(days, placed=False), 'policies': [policy]}, 5, deterministic=True)['additions']) == len(days)


WEEKEND = (4, 5, 6)  # Friday to Sunday
FROM_WEDNESDAY = [(1, 2, MUST, None, None), (2, 3, ADVICE, 9, None), (3, 4, BLANK, None, None)]  # the second week's Wednesday


@pytest.mark.parametrize('kind', KINDS)
@pytest.mark.parametrize('seed', range(3))
def test_lines_for_some_weekdays_break_exactly_what_the_meaning_breaks(kind, seed):
    """A rule whose lines count on some weekdays only, drawn as above, by the check and both schedulers."""
    rng, hit = random.Random(f'weekdays{kind}{seed}'), 0
    for n in range(40):
        weekdays = rng.choice((WEEKEND, (5, 6), (0, 1, 2, 3, 4), (2,), (0, 6)))
        lines, _, rank_from = drawn(rng, kind)
        days = sorted({d for d in range(DAYS) if rng.random() < (.8 if d % 7 in weekdays else .2)})
        expected = judged(kind, lines, days, rank_from, weekdays)
        policy = rule(kind, lines, weekdays=weekdays)
        assert every_error(world(days, rank_from=rank_from), policy) == expected, (lines, weekdays, days, rank_from, expected)
        hit += bool(expected)
        if n < 4:
            empty = world(days, placed=False, rank_from=rank_from)
            for engine in (cp_sat, greedy):
                result = engine({**copy.deepcopy(empty), 'policies': [policy]}, 5, deterministic=True)
                chosen = {row['shift_id'] for row in result.get('additions', ())}
                placed = [d for d, shift in zip(days, empty['shifts']) if shift['id'] in chosen]
                assert not judged(kind, lines, placed, rank_from, weekdays), (engine.__module__, lines, weekdays, days, placed)
    assert hit > 5


@pytest.mark.parametrize('where', [None, 'each clinic'])
@pytest.mark.parametrize('duty,clock', [('day', ('00:00', '24:00')), ('night', ('20:00', '24:00'))], ids=['day', 'evening'])
@pytest.mark.parametrize('kind', KINDS)
def test_the_days_a_line_does_not_count_say_nothing_of_its_strength(kind, duty, clock, where):
    """All lines count Friday to Sunday. The rank's advice begins on the Wednesday before, so that weekend the person's 4 is advice and
    everyone's 2 holds. Monday and Tuesday, which the line does not count, stand under the must and change nothing."""
    policy = rule(kind, FROM_WEDNESDAY, weekdays=WEEKEND, clock=clock)
    if where:
        for line in policy['definition']['rule']['lines']:
            line['where'] = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [CLINIC], 'count': 'each'}]}
    # A longer window also holds the first weekend, before the date: there the person's 4 is the must of the whole window.
    for days, found, holds in (((11, 12, 13), set(), 3), ((4, 5, 6, 11, 12, 13), {2}, 4)) if kind in LONG else (((11, 12, 13), {0}, 2), ((4, 5, 6, 11, 12, 13), {0}, 5)):
        assert errors(world(days, duty=duty), policy) == found, days
        for engine in (cp_sat, greedy):
            result = engine({**world(days, placed=False, duty=duty), 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)
            assert len(result['additions']) == holds, (engine.__module__, days, result['status'], len(result['additions']))


@pytest.mark.parametrize('kind', sorted(set(KINDS) - LONG))
def test_hours_past_midnight_reach_into_the_next_day(kind):
    """From 22:00 to 06:00. Friday to Sunday, the early Monday still counts to the Sunday before: that day stands under the must, so
    the person's 4 is the must of the week. Thursday to Saturday no counted hour lies before the Wednesday: everyone's 2 holds."""
    policy = rule(kind, FROM_WEDNESDAY, weekdays=WEEKEND, clock=('22:00', '06:00'))
    assert errors(world([11, 12, 13], duty='night'), policy) == set()
    policy = rule(kind, FROM_WEDNESDAY, weekdays=(3, 4, 5), clock=('22:00', '06:00'))
    assert errors(world([10, 11, 12], duty='night'), policy) == {0}


@pytest.mark.parametrize('kind', KINDS)
def test_advice_of_no_duties_does_not_become_a_must_through_days_it_does_not_count(kind):
    """The mirror: the person's 0 is advice that weekend. Two duties break nothing, a third breaks everyone's 2."""
    lines = [*FROM_WEDNESDAY[:2], (3, 0, BLANK, None, None)]
    policy = rule(kind, lines, weekdays=WEEKEND)
    assert errors(world([11, 12]), policy) == ({2} if kind in LONG else set())
    assert errors(world([11, 12, 13]), policy) == ({2} if kind in LONG else {0})


@pytest.mark.parametrize('kind', KINDS)
def test_a_strength_that_changes_within_the_weekdays_is_one_must(kind):
    """The rank's advice begins on the Saturday: the Friday before it is a day of the line and makes the person's 4 the must."""
    lines = [FROM_WEDNESDAY[0], (2, 3, ADVICE, 12, None), FROM_WEDNESDAY[2]]
    assert errors(world([11, 12, 13]), rule(kind, lines, weekdays=WEEKEND)) == set()
    assert errors(world([11, 12, 13]), rule(kind, [*lines[:2], (3, 2, BLANK, None, None)], weekdays=WEEKEND)) == {2}


@pytest.mark.parametrize('kind', KINDS)
def test_a_night_that_only_ends_on_a_day_of_the_line_is_counted_under_the_same_strength(kind):
    """The Thursday night reaches into Friday and counts. It is held by the strength of the weekend, not by one of its own."""
    policy = rule(kind, FROM_WEDNESDAY, weekdays=WEEKEND)
    assert errors(world([10, 11, 12], duty='night'), policy) == (set() if kind in LONG else {0})
    assert errors(world([10, 11], duty='night'), policy) == set()


def on_dates(kind, lines, days, listed, side='max', weekdays=WEEKEND, hours=False, **how):
    """The rule and the rota when all lines also count only on the dates of one date set."""
    dates, data, policy = uid('dates'), world(days, **how), rule(kind, lines, hours, weekdays=weekdays)
    data['date_sets'] = {dates: {'id': dates, 'name': 'Synthetic dates', 'department_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
                                 'entries': [{'id': uid(f'entry-{d}'), 'name': f'Synthetic {d}', 'first_day': on(d), 'last_day': on(d)} for d in listed]}}
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [dates]}]}
        line['numbers'] = {side: line['numbers']['max']}
    return data, policy


@pytest.mark.parametrize('kind', KINDS)
def test_a_listed_date_on_a_weekday_the_line_does_not_count_says_nothing(kind):
    """The dates are the Monday and Tuesday before the rank's advice begins, and the weekend after: only the weekend is counted."""
    data, policy = on_dates(kind, FROM_WEDNESDAY, [11, 12, 13], [7, 8, 11, 12, 13])
    assert errors(data, policy) == {0}
    for engine in (cp_sat, greedy):
        empty = {**world([11, 12, 13], placed=False), 'date_sets': data['date_sets']}
        assert len(engine({**empty, 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)['additions']) == 2


@pytest.mark.parametrize('kind', [kind for kind in KINDS if kind != 'a limit a week'])
def test_a_must_minimum_does_not_vanish_where_no_day_is_counted(kind):
    """The dates are Mondays, the line counts Friday to Sunday: nobody can reach the minimum, and the check still says so."""
    for strength in (MUST, BLANK):
        assert errors(*on_dates(kind, [(1, 1, strength, None, None)], [20], [7, 14], side='min')) == {0}


@pytest.mark.parametrize('above', [ADVICE, MUST])
@pytest.mark.parametrize('kind', [kind for kind in KINDS if kind != 'a limit a week'])
def test_a_blank_minimum_keeps_the_strength_above_it_where_no_day_is_counted(kind, above):
    """The only date is a Wednesday, the lines count Mondays: the person's blank strength is still the one above it on every day."""
    data, policy = on_dates(kind, [(1, 1, above, None, 200), (3, 1, BLANK, None, None)], [2], [2], side='min', weekdays=[0])
    assert {f['severity'] for f in findings(data, policy) if (f.get('detail') or {}).get('line') == 1} == {'error' if above == MUST else 'warning'}
    for engine in (cp_sat, greedy):
        empty = {**world([2], placed=False), 'date_sets': data['date_sets'], 'policies': [copy.deepcopy(policy)]}
        assert (engine(empty, 5, deterministic=True)['status'] == 'candidate_feasible') is (above == ADVICE), engine.__module__


@pytest.mark.parametrize('hours', [False, True], ids=['duties', 'hours'])
@pytest.mark.parametrize('kind', KINDS)
def test_lines_tied_to_a_day_set_take_their_strength_from_its_days(kind, hours):
    """The set holds Friday to Sunday, after the rank's advice begins: everyone's 2 holds, and a person's own 0 is advice. With the
    Monday before in the set, that day makes the person's number the must of the window."""
    for person, listed, days, found, holds in ((4, [11, 12, 13], [11, 12, 13], {0}, 2), (0, [11, 12, 13], [11, 12], set(), None),
                                               (4, [7, 11, 12, 13], [11, 12, 13], set(), 3), (0, [7, 11, 12, 13], [11, 12], {2}, 0)):
        lines = [*FROM_WEDNESDAY[:2], (3, person, BLANK, None, None)]
        data, policy = on_dates(kind, lines, days, listed, weekdays=range(7), hours=hours)
        assert errors(data, policy) == found, (person, listed)
        for engine in (cp_sat, greedy) if holds is not None else ():
            empty = on_dates(kind, lines, days, listed, weekdays=range(7), hours=hours, placed=False)[0]
            assert len(engine({**empty, 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)['additions']) == holds, (engine.__module__, person, listed)


@pytest.mark.parametrize('kind', KINDS)
def test_drawn_day_sets_break_exactly_what_the_meaning_breaks(kind):
    """Of the limits a week, left out are the few sets in which the same lines, all written as musts, already differ: two dated
    musts beside each other are not a question of a strength that is taken. For a quota no set is left out (#4887)."""
    rng, hit, told = random.Random(f'day set {kind}'), 0, 0
    for _ in range(50):
        lines, _, rank_from = drawn(rng, kind)
        listed = sorted(rng.sample(range(DAYS), rng.randint(4, 14)))
        days = sorted({d for d in range(DAYS) if rng.random() < (.9 if d in listed else .2)})
        musts = [(tier, value, strength or MUST, a, b) for tier, value, strength, a, b in lines]
        if every_error(*on_dates(kind, musts, days, listed, weekdays=range(7), rank_from=rank_from)) != judged(kind, musts, days, rank_from, listed=listed):
            assert kind == 'a limit a week', (lines, listed, days, rank_from)
            continue
        expected = judged(kind, lines, days, rank_from, listed=listed)
        data, policy = on_dates(kind, lines, days, listed, weekdays=range(7), rank_from=rank_from)
        assert every_error(data, policy) == expected, (lines, listed, days, rank_from, expected)
        hit, told = hit + bool(expected), told + 1
    assert hit > 5 and told > 40


def test_a_night_into_the_next_week_brings_its_hours_under_that_weeks_must():
    """Hours a week: everyone 40 (must), the rank 48 (advice) from the second Monday, one person 56 (blank). A night of twelve hours
    from Sunday has eight in the second week, where the person's number is advice: with three more nights that week holds 44."""
    policy = rule('a limit a week', [(1, 5, MUST, None, None), (2, 6, ADVICE, 7, None), (3, 7, BLANK, None, None)], hours=True)
    for days, found, holds in (([6, 7, 8, 9], {0}, 3), ([7, 8, 9], set(), 3), ([2, 3, 4, 5, 6], set(), 5), ([1, 2, 3, 4, 5], {2}, 4)):
        assert errors(world(days, duty='night'), policy) == found, days
        for engine in (cp_sat, greedy):
            result = engine({**world(days, placed=False, duty='night'), 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)
            assert len(result['additions']) == holds, (engine.__module__, days, len(result['additions']))


@pytest.mark.parametrize('kind', sorted(set(KINDS) - LONG))
def test_a_night_is_one_duty_of_the_week_in_which_it_starts(kind):
    """Counted as duties, the Sunday night is one of the first week's three and none of the second's two."""
    policy = rule(kind, DATED)
    assert errors(world([4, 5, 6], duty='night'), policy) == set()
    assert errors(world([6, 7, 8], duty='night'), policy) == set()
    assert errors(world([6, 7, 8, 9], duty='night'), policy) == {0}


def test_a_night_over_the_change_counts_for_both_sides_of_a_rolling_limit():
    """Rolling seven days have no week to belong to: the night that runs into the days of advice stays in everyone's limit."""
    policy = rule('a limit a week', DATED)
    for line in policy['definition']['rule']['lines']:
        line['settings']['max_duties'] = {'window': 'rolling', 'window_days': 7}
    assert errors(world([6, 7, 8], duty='night'), policy) == {0}
    assert errors(world([6, 7], duty='night'), policy) == set()


UNWINDOWED = {
    'rolling duties': ('workload_limit', {'max_duties': {'window': 'rolling', 'window_days': 7}}, 1),
    'rolling hours': ('workload_limit', {'max_hours': {'window': 'rolling', 'window_days': 14}}, 8),
    'duties a day': ('workload_limit', {'max_duties': {'window': 'day'}}, 1),
    'days in a row': ('days_in_a_row', {'max_consecutive_days': {}}, 1),
    'weekends in a row': ('weekends_in_a_row', {'max_consecutive_weekends': {}}, 1),
}


@pytest.mark.parametrize('name', UNWINDOWED)
def test_without_a_fixed_window_a_blank_reads_like_the_same_line_written_out(name):
    """The person's blank line beside advice that begins on a day is the same rule as two written lines: a must until that day and
    advice from it. So counting all work of a must neither loses an error nor invents one."""
    entry, settings, unit = UNWINDOWED[name]
    rng, broken = random.Random(name), 0

    def policy(lines):
        rows = rule('a limit a week', lines)
        rows['definition']['rule'].update(id=entry)
        for line in rows['definition']['rule']['lines']:
            line['settings'] = copy.deepcopy(settings)
            line['numbers']['max']['value'] = min(4 if entry == 'weekends_in_a_row' else 999, line['numbers']['max']['value'] * unit)
        return rows
    for _ in range(60):
        change, one, two, three = rng.randint(3, 24), rng.randint(1, 3), rng.randint(1, 4), rng.randint(1, 5)
        days = sorted(rng.sample(range(DAYS), rng.randint(6, 20)))
        everyone, rank = (1, one, MUST, None, None), (2, two, ADVICE, change, None)
        blank = errors(world(days), policy([everyone, rank, (3, three, BLANK, None, None)]))
        written = errors(world(days), policy([everyone, rank, (3, three, MUST, None, change), (3, three, ADVICE, change, None)]))
        assert blank == written, (days, change, one, two, three)
        broken += bool(written)
    assert broken > 10 or name == 'duties a day'


@pytest.mark.parametrize('kind', ['a quota each calendar week', 'a limit a week'])
@pytest.mark.parametrize('missing', ['nothing', 'numbers', 'the number', 'the number of the line above'])
def test_an_incomplete_descriptor_stops_nothing_and_is_never_read_as_no_limit(kind, missing):
    """The check reads a line's strength from a descriptor of it. One that names no number keeps the line an
    ordinary number, never "No limit", and a line above without its number counts as a must."""
    data = world([7, 8, 9, 10, 11])
    data['policies'] = [rule(kind, DATED)]
    copies = active_rules(data['policies'], context=data)
    sources = copy.deepcopy(copies[0]['_catalogue_sources'])
    rank, person = (next(source for source in sources.values() if source['line'] == n) for n in (1, 2))
    if missing == 'numbers':
        del person['numbers']
    elif missing == 'the number':
        person['numbers'] = {}
    elif missing == 'the number of the line above':
        del rank['numbers']
    policies = [{**row, '_catalogue_sources': sources} for row in copies]  # the schedulers take none: they describe the stored rule themselves
    found = {f['detail']['line'] for f in evaluate({**copy.deepcopy(data), 'policies': policies})['findings'] if f['severity'] == 'error'}
    above = missing == 'the number of the line above'  # then the person's 4 is a must and replaces everyone's 2
    assert found == ({2} if above else {0})


# A blank strength ("Same as the broader line") and that strength written out are one rule. The readers before #4577 answered each of
# these sets differently: the lines, the days with a duty, and how the rule counts.
MORNING = ('06:00', '12:00')
SETS = {
    'a quota each calendar week': [
        ([(1, 1, MUST, 10, None), (2, 3, 'high', None, None), (3, 2, BLANK, None, None)], (22, 25), {}),
        ([(1, 1, BLANK, None, None), (3, 2, 'high', None, None)], (14, 17),
         {'hours': True, 'clock': MORNING}),
        ([(2, 2, BLANK, 3, None), (3, 2, 'high', None, None)], (9, 10, 11),
         {'hours': True, 'weekdays': (0, 1, 2, 3, 4)}),
        ([(1, 1, MUST, None, None), (2, 3, 'high', None, None), (3, 5, BLANK, 14, None)], (8, 9),
         {'hours': True}),
    ],
    'a quota each seven days': [
        ([(1, 1, BLANK, None, 18), (2, 3, ADVICE, None, None)], (5, 6), {}),
        ([(1, 1, MUST, None, None), (2, 3, 'low', None, None), (3, 5, BLANK, None, None)], (25, 26),
         {'hours': True}),
        ([(2, 1, BLANK, None, None), (3, 1, 'low', None, None)], (7, 9),
         {'weekdays': (0, 2, 4)}),
        ([(1, 3, BLANK, None, None), (2, 4, 'low', None, 7)], (0, 3, 4, 6),
         {'hours': True, 'clock': MORNING}),
    ],
    'a quota each calendar month': [
        ([(1, 1, BLANK, None, 10), (2, None, 'high', None, None)], (2, 3), {}),
        ([(1, 1, MUST, None, None), (2, 2, 'high', None, None), (3, 1, BLANK, None, 10)], (21, 25),
         {'hours': True, 'weekdays': (0, 2, 4)}),
        ([(2, 1, BLANK, 18, None), (3, 5, ADVICE, 3, None)], (25, 27),
         {'hours': True, 'clock': MORNING}),
        ([(2, 1, BLANK, None, None), (3, 5, 'high', None, None)], (19, 25),
         {'hours': True}),
    ],
    'a quota of the whole block': [
        ([(1, 1, BLANK, None, None), (3, 1, ADVICE, None, None)], (7, 13),
         {'hours': True}),
        ([(1, 2, MUST, 18, None), (2, 5, 'low', None, None), (3, 5, BLANK, None, None)], (20, 23, 25),
         {'clock': MORNING}),
        ([(1, 5, BLANK, None, None), (3, None, 'low', None, None)], (8, 9, 11, 15, 18, 21),
         {'hours': True, 'weekdays': (0, 1, 2, 3, 4)}),
        ([(2, 2, BLANK, None, 14), (3, 2, ADVICE, None, None)], (3, 4, 5), {}),
    ],
    'a limit a week': [
        ([(2, 1, BLANK, None, None), (3, 3, ADVICE, None, None)], (16, 18),
         {'weekdays': (0, 1, 2, 3, 4)}),
        ([(1, 3, MUST, None, 7), (2, 5, ADVICE, None, None), (3, 5, BLANK, None, None)], (0, 2, 3, 5), {}),
        ([(2, 1, BLANK, 18, None), (3, None, 'high', None, None)], (24, 25), {}),
        ([(2, 2, BLANK, None, 3), (3, 5, 'low', None, None)], (1, 5, 6), {}),
        ([(1, 1, MUST, 3, None), (2, 1, 'high', None, None), (3, 5, BLANK, None, 18)], (17, 18),
         {'hours': True}),
        ([(1, 2, BLANK, None, 10), (2, 2, ADVICE, None, None)], (7, 9, 12),
         {'hours': True, 'clock': MORNING}),
        ([(2, 3, BLANK, None, None), (3, 1, ADVICE, None, None)], (8, 9, 11, 12),
         {'hours': True}),
        ([(2, 1, BLANK, None, None), (3, 1, 'high', None, 18)], (15, 17),
         {'hours': True}),
    ],
    'a quota each fourteen days': [
        ([(2, 1, BLANK, 7, None), (3, 3, ADVICE, 3, None)], (24, 26),
         {'hours': True, 'clock': MORNING}),
        ([(1, 1, MUST, None, None), (2, 5, 'high', None, None), (3, 3, BLANK, 7, None)], (25, 26), {}),
        ([(1, 1, BLANK, None, 10), (2, 2, ADVICE, 7, None)], (7, 9),
         {'weekdays': (0, 2, 4)}),
        ([(2, 2, BLANK, None, None), (3, 1, 'high', None, None)], (22, 25, 27),
         {'hours': True}),
    ],
    'a quota repeated each week': [
        ([(2, 1, BLANK, 14, None), (3, 3, ADVICE, 14, None)], (23, 25),
         {'hours': True}),
        ([(1, 3, MUST, None, None), (2, 4, 'high', None, None), (3, 1, BLANK, None, None)], (21, 22, 23, 26), {}),
        ([(1, 1, BLANK, None, None), (3, 1, 'low', None, None)], (23, 27), {}),
        ([(2, 1, BLANK, None, None), (3, 3, ADVICE, None, None)], (24, 25),
         {'weekdays': (0, 1, 2, 3, 4)}),
    ],
    'a quota of any seven days': [
        ([(2, 1, BLANK, None, None), (3, 2, 'low', None, None)], (13, 18),
         {'weekdays': (4, 5, 6)}),
        ([(1, 2, MUST, 10, None), (2, 4, 'high', 7, None), (3, 3, BLANK, 10, None)], (22, 25, 26),
         {'hours': True}),
        ([(1, 2, BLANK, None, 10), (2, None, 'high', None, 10)], (2, 3, 4),
         {'hours': True}),
        ([(1, 1, MUST, None, None), (2, 3, 'high', None, None), (3, 4, BLANK, None, None)], (13, 19),
         {'weekdays': (4, 5, 6)}),
    ],
    'days in a row': [
        ([(2, 1, BLANK, None, None), (3, 4, 'low', None, None)], (16, 17),
         {'clock': MORNING}),
        ([(1, 1, MUST, None, 3), (2, 4, 'high', None, None), (3, 4, BLANK, None, None)], (2, 3), {}),
        ([(1, 2, BLANK, 7, None), (3, 2, 'high', 14, None)], (25, 26, 27),
         {'weekdays': (4, 5, 6)}),
        ([(1, 1, BLANK, 7, None), (3, 3, 'high', None, None)], (8, 9), {}),
    ],
}


def written_out(lines):
    """The lines with every blank strength in words: on each day of the line, the strongest strength of the nearest broader tier that
    has a number and a strength that day; with none, a must. The sets are those in which that is the same on all days of the line."""
    order = ('low', 'medium', 'high', 'critical', MUST)

    def days(line):
        return set(range(line[3] or 0, DAYS if line[4] is None else line[4]))
    out = []
    for line in lines:
        strength = line[2]
        if strength is None:
            taken = set()
            for day in days(line):
                above = [other for other in lines if other[0] < line[0] and None not in other[1:3] and day in days(other)]
                nearest = max((other[0] for other in above), default=None)
                taken.add(max((other[2] for other in above if other[0] == nearest), key=order.index, default=MUST))
            [strength] = taken
        out.append((*line[:2], strength, *line[3:]))
    return out


def findings(data, policy, warnings=True):
    """Everything the check says, sorted. Left out are two keys made from the rule's own text, which has the strength in
    words or not, and an empty scope of a hint, which is there as nothing or not at all."""
    def plain(said):
        if isinstance(said, dict):
            return {key: plain(value) for key, value in said.items() if key not in ('finding_key', 'quota_bound') and not (key == 'conditions' and not value)}
        return [plain(one) for one in said if warnings or not (isinstance(one, dict) and one.get('severity') == 'warning')] if isinstance(said, list) else said
    return sorted(plain(evaluate({**copy.deepcopy(data), 'policies': [policy]})['findings']), key=str)


def hides_a_warning(lines):
    """#4732: a must replaces the advice of a broader line as soon as one of the two strengths is blank. Written out, both
    apply, and the advice still warns."""
    written = written_out(lines)
    return any(broad[0] < narrow[0] and broad[2] != MUST and narrow[2] == MUST and None in (lines[n][2], lines[w][2])
               for n, broad in enumerate(written) for w, narrow in enumerate(written))


@pytest.mark.parametrize('kind,lines,days,how', [(kind, *one) for kind, some in SETS.items() for one in some])
def test_a_blank_strength_says_exactly_what_the_same_strength_written_out_says(kind, lines, days, how):
    data, written = world(days), rule(kind, written_out(lines), **how)
    # Delete this check with #4732: from then on the warnings of these sets are compared as well.
    warnings = not hides_a_warning(lines)
    said = findings(data, written, warnings)
    assert any(finding['severity'] == 'error' for finding in said)
    assert findings(data, rule(kind, lines, **how), warnings) == said


@pytest.mark.parametrize('kind', ['a limit a week', 'a quota each calendar week'])
def test_a_blank_strength_of_a_line_for_each_of_25_clinics(kind):
    """The check, and whom each clinic's line reaches."""
    data, ids = world((0, 1)), [CLINIC, *(uid(f'clinic {n}') for n in range(1, 25))]
    data['services'] = {ident: {**data['services'][CLINIC], 'id': ident} for ident in ids}
    lines = [(1, 1, MUST, None, None), (2, 2, ADVICE, None, None), (3, 3, BLANK, None, None)]

    def said(lines):
        policy = rule(kind, lines)
        for line in policy['definition']['rule']['lines']:
            line['where'] = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ids, 'count': 'each'}]}
        reached = reach({**copy.deepcopy(data), 'policies': [policy]}, [policy], datetime(2027, 6, 14, tzinfo=timezone.utc),
                        datetime(2027, 7, 12, tzinfo=timezone.utc), details=True)['details'][policy['id']]['lines']
        people = {(row['line'], clinic, person['person_id']) for row in reached for _, clinic in row['bucket'] for person in row['people']}
        return [(f['severity'], f['detail']['line'], f['detail']['actual']) for f in findings(data, policy)], people
    found, people = said(written_out(lines))
    assert found == [('error', 0, 2)]
    assert people == {(line, clinic, uid('p0')) for line in (0, 2) for clinic in ids}
    assert said(lines) == (found, people)

"""Lines for some hours: a strength taken from above for one duty is never the answer for another duty of that day (#4802).

A blank takes its strength from lines with the same weekdays and hours only. A duty outside those hours asks too, as a
rule's conditions are read before its clock. No line above speaks at that hour, so it gets the rule's own strength, a must.
Kept for a duty inside the hours, where the line above is advice, that answer let one person's number replace everyone's must."""
import copy
import random
from datetime import datetime, timedelta, timezone
from itertools import permutations

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import conditions
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import LEVELS, source_key
from packages.domain.time import aware
from packages.domain.validation import evaluate, policy_applies
from tests.rota_strategies import DEPARTMENT, RANK, snapshot, uid, with_places

pytestmark = pytest.mark.unit

MUST, ADVICE, BLANK = 'mandatory', 'medium', None
P0, MONDAY = uid('p0'), '2027-06-14'
EVERYONE, OF_RANK, ONE = None, {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, {'conditions': [{'field': 'person_ids', 'values': [P0]}]}
EVENING, ALL_DAY = ('17:00', '24:00'), ('00:00', '24:00')
# Everyone at most one duty a day (a must), the rank two (advice), one person two (blank): the person's line takes advice.
LINES = ((EVERYONE, 1, MUST), (OF_RANK, 2, ADVICE), (ONE, 2, BLANK))


def rule(clocks=(EVENING,) * 3, lines=LINES, weekdays=range(7), where=None):
    """A limit of duties a day, one line for each of `lines` with the hours beside it."""
    rows = [{'id': uid(f'hours-{n}'), 'who': who, 'where': where, 'settings': {'max_duties': {'window': 'day'}}, 'weekdays': list(weekdays),
             'start_time': start, 'end_time': end, 'numbers': {'max': {'value': value, 'level': level}}}
            for n, ((who, value, level), (start, end)) in enumerate(zip(lines, clocks))]
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': rows}},
                                                 context={'historical': True}).model_dump(mode='json')
    return {'id': uid('hours-rule'), 'name': 'hours', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def at(day, start, end):
    """A duty's times from hours counted from a day's midnight in UTC: 22 to 30 is a night."""
    midnight = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    return midnight + timedelta(hours=start), midnight + timedelta(hours=end)


MORNING, LATER, LAST = at(MONDAY, 8, 12), at(MONDAY, 18, 20), at(MONDAY, 20.5, 22.5)


def rota(times, zone='Etc/UTC', placed=True):
    """One person and duties of one type, at one clinic and place, at these times."""
    data = snapshot({'zone': zone, 'first': MONDAY, 'people': 1, 'duties': [[0, 'day']] * len(times), 'rules': [], 'leave': [],
                     'cover': {'day': [0, None]}, 'placed': []})
    for shift, (start, end) in zip(data['shifts'], times):
        shift['start'], shift['end'] = start.isoformat(), end.isoformat()
    if not placed:  # every duty wants the person, so that only the rule keeps a scheduler from filling it
        for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
            definition['requirements'][0]['target'] = 1
        return data
    return with_places(data, {(shift['id'], P0) for shift in data['shifts']})


def shared(data, policy):
    """The input of one check: the rule's copies, and one cache for every question about them."""
    data = {**data, 'policies': [policy]}
    return {**data, 'policies': active_rules(data['policies'], context=data), '_line_index_cache': {}}


def taken(data, policy, shift, line=2):
    """The one strength that a line without its own takes for this duty."""
    key = source_key(policy, policy['definition']['rule']['lines'][line])
    a, b = aware(shift['start']), aware(shift['end'])
    [level] = [level for level in LEVELS if conditions._inherited_level(data, f'{key}#max#{level}', P0, a, b, shift=shift)]
    return level


def in_every_order(data, policy, expected):
    for order in permutations(range(len(expected))):
        one_check = shared(data, policy)
        got = {n: taken(one_check, policy, data['shifts'][n]) for n in order}
        assert got == dict(enumerate(expected)), order


def in_force(data, shift):
    """The lines, and whether each is a must, that this duty has as the check and the schedulers read them."""
    a, b = aware(shift['start']), aware(shift['end'])
    return {(row['template_line']['line'], row['definition']['severity'] == 'mandatory') for row in data['policies']
            if policy_applies(data, row, P0, shift, a, b)}


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['morning then evening', 'evening then morning'])
def test_each_duty_of_a_day_has_its_own_strength(order):
    data = shared(rota([MORNING, LATER]), rule())
    got = {n: in_force(data, data['shifts'][n]) for n in order}
    # In the evening the person's advice replaces the rank's, and never everyone's must. In the morning no line speaks.
    assert got == {0: set(), 1: {(0, True), (2, False)}}


@pytest.mark.parametrize('order', [(0, 1), (1, 0)], ids=['morning then evening', 'evening then morning'])
def test_a_blank_for_all_hours_takes_nothing_from_lines_for_the_evening(order):
    """Lines with other hours are no broader lines of it: it is the rule's own strength, a must, all day."""
    data = shared(rota([MORNING, LATER]), rule(clocks=(EVENING, EVENING, ALL_DAY)))
    got = {n: in_force(data, data['shifts'][n]) for n in order}
    assert got == {0: {(2, True)}, 1: {(0, True), (1, False), (2, True)}}


def test_the_strength_follows_the_hours_in_every_order():
    in_every_order(rota([MORNING, LATER, LAST]), rule(), [MUST, ADVICE, ADVICE])


def test_a_night_over_midnight():
    """The night before still counts at 01:00, the morning does not, and the next night runs on into Tuesday."""
    times = [at(MONDAY, 1, 5), at(MONDAY, 6, 12), at(MONDAY, 22, 30)]
    in_every_order(rota(times), rule(clocks=(('22:00', '06:00'),) * 3), [ADVICE, MUST, ADVICE])


def test_a_night_that_runs_into_a_weekday_of_the_lines():
    """Both duties begin on Monday and the lines count Tuesdays: only the night reaches one."""
    in_every_order(rota([at(MONDAY, 8, 16), at(MONDAY, 20, 32)]), rule(clocks=(ALL_DAY,) * 3, weekdays=[1]), [MUST, ADVICE])


def test_the_hour_that_happens_twice():
    """London, 25 October 2026: both duties begin at 01:30 on the clock, an hour apart, and only the second goes on past 02:00."""
    times = [at('2026-10-25', 0.5, 1.5), at('2026-10-25', 1.5, 3)]
    in_every_order(rota(times, zone='Europe/London'), rule(clocks=(('02:00', '06:00'),) * 3), [MUST, ADVICE])



# Lines for these hours, and two duties of one day of which only the second reaches them. They share a start, an end, or both on the clock.
HALVES = {
    'the same start': ('Etc/UTC', EVENING, [at(MONDAY, 8, 12), at(MONDAY, 8, 20)]),
    'the same end': ('Etc/UTC', ('00:00', '12:00'), [at(MONDAY, 13, 17), at(MONDAY, 8, 17)]),
    # New York, 7 November 2027: from 00:30 to 01:30, before the clocks go back and after.
    'the same clock times': ('America/New_York', ('01:45', '06:00'), [at('2027-11-07', 4.5, 5.5), at('2027-11-07', 4.5, 6.5)]),
}


@pytest.mark.parametrize('case', HALVES)
def test_duties_that_share_a_start_or_an_end(case):
    """The start and the end of the stretch each count by themselves, as moments and not as clock times."""
    zone, clock, times = HALVES[case]
    in_every_order(rota(times, zone=zone), rule(clocks=(clock,) * 3), [MUST, ADVICE])


@pytest.mark.parametrize('engine', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
@pytest.mark.parametrize('clock,times', [(EVENING, [at(MONDAY, 8, 12), at(MONDAY, 8, 20), LAST]),
                                         (('00:00', '12:00'), [at(MONDAY, 13, 17), at(MONDAY, 9, 17), at(MONDAY, 6, 8)])], ids=['the same start', 'the same end'])
def test_no_schedule_breaks_the_must_where_duties_share_a_start_or_an_end(engine, clock, times):
    policy = rule(clocks=(clock,) * 3)
    for order in permutations(times):
        data = rota(order, placed=False)
        result = engine({**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)
        assert result['status'] == 'candidate_feasible'
        assert not broken(with_places(data, {(row['shift_id'], P0) for row in result['additions']}), policy), order


@pytest.mark.parametrize('clock,second,again', [(EVENING, LATER, False), (EVENING, LAST, True), (ALL_DAY, LATER, False)],
                         ids=['the same hours', 'other hours', 'other hours, lines for all hours'])
def test_an_answer_is_kept_where_it_is_the_same(monkeypatch, clock, second, again):
    first = MORNING if clock == ALL_DAY else LATER
    policy = rule(clocks=(clock,) * 3)
    data = shared(rota([first, second]), policy)
    asked, read = [], conditions.scope_matches_throughout

    def counted(*args, **more):
        asked.append(args)
        return read(*args, **more)
    monkeypatch.setattr(conditions, 'scope_matches_throughout', counted)
    assert taken(data, policy, data['shifts'][0]) == ADVICE
    once = len(asked)
    assert once
    assert taken(data, policy, data['shifts'][1]) == ADVICE
    assert (len(asked) > once) == again


def broken(data, policy):
    """(line, counted, allowed) of every must that the check finds broken."""
    found = evaluate({**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)]})['findings']
    return {(f['detail']['line'], f['detail']['actual'], f['detail']['maximum']) for f in found if f['rule_id'] == policy['id'] and f['severity'] == 'error'}


@pytest.mark.parametrize('order', list(permutations(range(3))))
def test_the_check_and_both_schedulers_keep_the_must_after_a_morning_duty(order):
    policy = rule(lines=[LINES[n] for n in order])
    # Of two lines that are as strict, one finding speaks for both: everyone's must, or the same number of a line that took it over.
    for times in permutations([MORNING, LATER, LAST]):
        assert broken(rota(times), policy) == {(order.index(0), 2, 1)}, times
        data = rota(times, placed=False)
        morning = data['shifts'][times.index(MORNING)]['id']
        for engine in (cp_sat, greedy):
            result = engine({**copy.deepcopy(data), 'policies': [copy.deepcopy(policy)]}, 5, deterministic=True)
            placed = {row['shift_id'] for row in result['additions']}
            assert result['status'] == 'candidate_feasible' and morning in placed and len(placed) == 2, (engine.__module__, times, result['status'])


@pytest.mark.parametrize('order', list(permutations(range(2))))
def test_an_advice_is_no_error_after_a_morning_duty(order):
    """The other direction: the morning's answer, the rule's own must, made an error of an advice."""
    policy = rule(lines=[((OF_RANK, 3, 'high'), (ONE, 1, BLANK))[n] for n in order])
    for times in permutations([MORNING, LATER, LAST]):
        assert broken(rota(times), policy) == set(), times


def test_the_night_the_clocks_go_back():
    """New York, 6 to 7 November 2027: 01:10 to 01:50 comes twice, and both of those duties are inside 00:30 to 06:00; the one before is not."""
    night = [datetime.fromisoformat(f'2027-11-0{day}T{clock}:00+00:00') for day, clock in (('7', '05:10'), ('7', '05:50'), ('7', '06:10'), ('7', '06:50'))]
    before = datetime.fromisoformat('2027-11-07T04:05:00+00:00'), datetime.fromisoformat('2027-11-07T04:25:00+00:00')
    for lines in permutations(LINES):
        policy = rule(clocks=(('00:30', '06:00'),) * 3, lines=lines)
        for times in permutations([before, (night[0], night[1]), (night[2], night[3])]):
            data = rota(times, zone='America/New_York')
            data['workspace'].update(starts_on='2027-11-01', ends_on='2027-11-15')
            assert broken(data, policy) == {(lines.index(LINES[0]), 2, 1)}, times


# Saturday 18 to 22 h, and Sunday 20 h until Monday 9 h. Every line counts weekend evenings only.
WEEKEND_NIGHTS = [at('2027-06-19', 18, 22), at('2027-06-20', 20, 33)]
WEEKEND_LINES = [(EVERYONE, 5, MUST, None, None), (OF_RANK, 7, ADVICE, None, '2027-06-28'), (ONE, 100, BLANK, None, None), (ONE, 90, BLANK, '2027-06-21', None)]


def weekend_rule(lines, settings):
    policy = rule(clocks=(('18:00', '24:00'),) * len(lines), lines=[row[:3] for row in lines], weekdays=[5, 6])
    for line, (*_, starts_on, ends_on) in zip(policy['definition']['rule']['lines'], lines):
        line.update(settings={'max_hours': copy.deepcopy(settings)}, starts_on=starts_on, ends_on=ends_on)
    return policy


@pytest.mark.parametrize('settings,lines', [({'window': 'week'}, WEEKEND_LINES), ({'window': 'day'}, WEEKEND_LINES[:3]),
                                            ({'window': 'rolling', 'window_days': 2}, WEEKEND_LINES[:3])], ids=['a week', 'a day', 'two days'])
def test_hours_of_weekend_nights_keep_the_must_in_every_order_of_the_lines(settings, lines):
    """No two duties of one day are needed: the stretch of a night in the next week, or on the Monday, is asked for on its own."""
    data = rota(WEEKEND_NIGHTS)
    data['workspace']['ends_on'] = '2027-07-05'
    found = [{row[1:] for row in broken(data, weekend_rule(order, settings))} for order in permutations(lines)]
    assert found[0] and all(rows == found[0] for rows in found), found
    assert {limit for _, limit in found[0]} == {5}


def nothing_kept(monkeypatch):
    """Every strength is asked for afresh, as if no answer had ever been given."""
    asked = conditions._inherited_level

    def afresh(data, value, person, a, b, **more):
        cache = data.get('_line_index_cache')
        entry = conditions.source_index(data.get('policies', []), cache)
        entry[4].clear()
        (entry[6] if cache is None else cache.get('timelines', {})).clear()
        return asked(data, value, person, a, b, **more)
    monkeypatch.setattr(conditions, '_inherited_level', afresh)


def test_drawn_rotas_read_the_same_with_nothing_kept(monkeypatch):
    draw, cases = random.Random(4802), []
    stretches = [(8, 12), (13, 16.5), (16.5, 18.5), (18.5, 22), (22.5, 30)]
    while len(cases) < 120:
        clock, weekdays = draw.choice([EVENING, ('00:00', '12:00'), ('18:00', '06:00'), ALL_DAY]), sorted(draw.sample(range(7), draw.choice([2, 4, 7])))
        if clock == ALL_DAY and len(weekdays) == 7:
            continue
        lines = [(EVERYONE, draw.randint(1, 2), draw.choice([MUST, MUST, ADVICE])), (OF_RANK, draw.randint(1, 4), draw.choice([ADVICE, 'high', MUST, BLANK])),
                 (ONE, draw.randint(1, 4), BLANK)]
        draw.shuffle(lines)
        policy = rule(clocks=(clock,) * 3, lines=lines, weekdays=weekdays)
        window = draw.choice([{'window': 'day'}, {'window': 'week'}, {'window': 'rolling', 'window_days': 3}])
        for line in policy['definition']['rule']['lines']:
            line['settings'] = {'max_duties': dict(window)}
        times = [at(f'2027-06-{day}', *hours) for day in draw.sample(range(18, 24), 3) for hours in draw.sample(stretches, 3)]
        draw.shuffle(times)
        cases.append((rota(times), policy))
    kept = [broken(*case) for case in cases]
    nothing_kept(monkeypatch)
    assert kept == [broken(*case) for case in cases]
    assert sum(map(bool, kept)) > 30

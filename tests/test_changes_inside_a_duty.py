"""A limit with weekdays or hours of its own, replaced for a clinic, and a duty over the edge of them in which something about the
person changes at midnight (#4930). What no rule asks changes nothing, and nobody's answer is another's."""
import copy
import itertools
import random
from datetime import datetime, timedelta, timezone

import pytest

from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.validation import evaluate
from tests.rota_strategies import DEPARTMENT, RANK, policy, uid
from tests.test_replaced_limits import CODES, DUTIES, OTHER_RANK, all_of, one_of, rota

MONDAY = datetime(2027, 6, 14, tzinfo=timezone.utc)
TIMES = {'day': (8, 16), 'evening': (18, 26), 'night': (20, 32)}
CLOCKS = [{'weekdays': [0, 1, 2, 3, 4]}, {'weekdays': [5, 6]}, {'weekdays': [1, 3, 5]}, {'start_time': '20:00', 'end_time': '24:00'},
          {'start_time': '00:00', 'end_time': '06:00'}, {'weekdays': [0, 1, 2, 3, 4], 'start_time': '00:00', 'end_time': '12:00'}]
MONTH = {'starts_on': '2027-06-01', 'ends_on': '2027-08-01', 'comparison': 'maximum'}
LIMITS = {  # the rule, its number, a looser one
    'hours a week': ({'kind': 'max_hours', 'window': 'week'}, 'hours', 5, 60),
    'hours in 7 days': ({'kind': 'max_hours', 'window': 'rolling', 'window_days': 7}, 'hours', 12, 60),
    'duties a week': ({'kind': 'max_duties', 'window': 'week'}, 'maximum', 1, 7),
    'days in a row': ({'kind': 'max_consecutive_days'}, 'maximum', 2, 7),
    'weekends in a row': ({'kind': 'max_consecutive_weekends'}, 'maximum', 1, 3),
    'hours a calendar week': ({'kind': 'block_quota', **MONTH, 'metric': 'scheduled_hours', 'window_alignment': 'calendar_week'}, 'amount', 5, 60),
    'duties a month': ({'kind': 'block_quota', **MONTH, 'metric': 'duties', 'window_alignment': 'calendar_month'}, 'amount', 2, 20)}
ASKED = {'nobody': None, 'rank': one_of('category_ids', RANK), 'programme': one_of('programme_ids', uid('programme')), 'tag': one_of('tags', 'synthetic')}
CHANGES = ('rank', 'programme', 'clinic', 'skill')


def world(work, limits, changes=(), first=('p0', 'p1')):
    """`work`: (day, time, clinic, people on it). `changes`: (person, what, day): from that midnight on. `first`: the order on a shared duty."""
    data = rota([(day, 'day', clinic) for day, _, clinic, _ in work], limits)
    for shift, (day, time, _, people) in zip(data['shifts'], work, strict=True):
        a, b = (MONDAY + timedelta(days=day, hours=hour) for hour in TIMES[time])
        [one] = shift['participants']
        shift.update(start=a.isoformat(), end=b.isoformat(), participants=[
            {**one, 'id': uid(f'{shift["id"]} {who}'), 'person_id': uid(who), 'start': a.isoformat(), 'end': b.isoformat()} for who in first if who in people])
    since = {'department_id': DEPARTMENT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': '2028-01-01'}
    data['programmes'] = {uid('programme'): {'id': uid('programme'), 'name': 'Synthetic programme', **since}}
    data['capabilities'] = {**data['capabilities'], uid('skill'): {'id': uid('skill'), 'name': 'Synthetic skill', **since}}
    for who, what, day in changes:
        on = (MONDAY + timedelta(days=day)).date().isoformat()
        row = {'id': uid(f'{who} {what} {day}'), 'person_id': uid(who), **since, 'starts_on': on}
        if what == 'rank':
            [mine] = [m for m in data['memberships'] if m['person_id'] == uid(who)]
            other = OTHER_RANK if mine['category_id'] == RANK else RANK
            data['memberships'] = [m for m in data['memberships'] if m is not mine] + [{**mine, 'ends_on': on}, {**mine, 'id': row['id'], 'starts_on': on, 'category_id': other}]
        elif what == 'programme':
            data['programme_memberships'] = [*data['programme_memberships'], {**row, 'programme_id': uid('programme')}]
        elif what == 'clinic':
            data['eligibilities'] = [*data['eligibilities'], {**row, 'service_id': data['shifts'][0]['service_ids'][0]}]
        else:
            data['grants'] = [*data['grants'], {**row, 'capability_id': uid('skill'), 'service_id': None, 'location_id': None, 'assignment_type_id': None, 'independent': True}]
    return data


def replaced(kind, clock, asked=None):
    """The limit, for some days or hours and perhaps for a group, and the clinic's looser number that replaces it."""
    rule, field, number, looser = LIMITS[kind]
    lines = [ASKED[asked]] if asked and ASKED[asked] else []
    general = policy('general', {**rule, field: number}, {**clock, **(all_of(*lines) if lines else {})})
    clinic = DUTIES['a clinic']['conditions']['conditions']
    return general, policy('clinic', {**rule, field: looser}, {**clock, **all_of(*lines, *clinic)}, overrides=[general['id']])


def said(data, who=None):
    return sorted((f['rule_id'], f['person_id'], f['start'], f['end'], f['detail'].get('actual', f['detail'].get('days', f['detail'].get('weekends'))))
                  for f in evaluate(data)['findings'] if f['code'] in CODES and f['severity'] == 'error' and who in (None, f['person_id']))


SUNDAY = [(5, 'night', 'elsewhere', ('p0', 'p1')), (6, 'evening', 'elsewhere', ('p0', 'p1')), (7, 'evening', 'elsewhere', ('p0', 'p1')),
          (11, 'night', 'elsewhere', ('p0', 'p1')), (12, 'evening', 'elsewhere', ('p0', 'p1')), (13, 'evening', 'elsewhere', ('p0', 'p1'))]


@pytest.mark.parametrize('what', CHANGES)
@pytest.mark.parametrize('kind', LIMITS)
def test_a_change_that_no_rule_asks_for_takes_no_limit_away(kind, what):
    """Sunday evening until Monday 02:00, a limit for Monday to Friday; at that midnight something changes for the first person."""
    limits = replaced(kind, {'weekdays': [5, 6] if 'weekend' in kind else [0, 1, 2, 3, 4]})
    alone = [said(world(SUNDAY, limits[:1]), uid(who)) for who in ('p0', 'p1')]
    assert all(alone)
    for first in (('p0', 'p1'), ('p1', 'p0')):
        data = world(SUNDAY, limits, [('p0', what, 7)], first)
        assert [said(data, uid(who)) for who in ('p0', 'p1')] == alone, first


def scheduled(engine, work, limits, changes):
    """How many duties each person gets where both may have every one. The check finds nothing against it."""
    data = world(work, limits, changes)
    mine = [row for row in data['eligibilities'] if row['person_id'] == uid('p0') and 'ends_on' in row]
    data['eligibilities'] += [{**row, 'id': uid('p1 ' + row['id']), 'person_id': uid('p1')} for row in mine]
    for shift in data['shifts']:
        shift['participants'] = []
        shift['type_snapshot']['definition']['requirements'][0]['target'] = 2
    result = engine(copy.deepcopy(data), 5, deterministic=True)
    by = {shift['id']: shift for shift in data['shifts']}
    for row in result['additions']:
        by[row['shift_id']]['participants'].append(row['participant'])
    assert said(data) == []
    return [sum(row['participant']['person_id'] == uid(who) for row in result['additions']) for who in ('p0', 'p1')]


@pytest.mark.parametrize('most', [2, 5])
@pytest.mark.parametrize('clock', [{}, {'weekdays': [0, 1, 2, 3, 4]}], ids=['every day', 'Monday to Friday'])
def test_a_rank_that_ends_at_midnight_ends_its_run_of_days_there_replaced_or_alone(clock, most):
    """Monday to the night of Friday, and the rank ends at the midnight inside it: Saturday is no day of this limit. Six days until
    Saturday are nobody's breach; the five until Friday are, where two are allowed, and with five allowed nothing is left."""
    general, clinic = replaced('days in a row', clock, 'rank')
    general['definition']['rule']['maximum'] = most
    work = [(day, 'day', 'elsewhere', ('p0',)) for day in range(4)] + [(4, 'night', 'elsewhere', ('p0',))]
    changes = [('p0', 'rank', 5)]
    alone = said(world(work, [general], changes))
    assert [row[4] for row in alone] == list(range(most + 1, 6))
    assert said(world(work, [general, clinic], changes)) == alone


@pytest.mark.parametrize('clock', [{}, {'start_time': '00:00', 'end_time': '06:00'}], ids=['all day', 'until six'])
@pytest.mark.parametrize('kind', ['hours a week', 'hours a calendar week', 'duties a week'])
def test_a_number_of_their_own_from_a_midnight_leaves_the_limit_as_alone(kind, clock):
    """The night before runs into the first day of the person's own number: every line of the limit alone stays, in the same periods.
    The count can be higher: a replaced limit counts all the work of a period in which it holds."""
    general, clinic = replaced(kind, clock)
    general['definition']['per_person'] = [{'person_id': uid('p0'), 'amount': LIMITS[kind][3], 'starts_on': '2027-06-21'}]
    work = [(day, 'night', 'elsewhere', ('p0',)) for day in (3, 5, 6)]
    alone, found = (said(world(work, limits)) for limits in ([general], [general, clinic]))
    assert alone and [row[:4] for row in found] == [row[:4] for row in alone]
    assert all(more[4] >= row[4] for more, row in zip(found, alone))


@pytest.mark.parametrize('engine', [basic, cp_sat], ids=['basic', 'cp_sat'])
@pytest.mark.parametrize('kind', LIMITS)
def test_both_schedulers_plan_as_with_the_limit_alone(kind, engine):
    """The clinic has no duty here, so its number lifts nothing: whoever changes at that midnight, first or second."""
    limits = replaced(kind, {'weekdays': [5, 6] if 'weekend' in kind else [0, 1, 2, 3, 4]})
    for changes in ((), (('p0', 'clinic', 7),), (('p1', 'skill', 7),)):
        found, alone = (scheduled(engine, SUNDAY, rules, changes) for rules in (limits, limits[:1]))
        assert found == alone and all(found), changes


def drawn(rng):
    """A world with all three: the limit's own days or hours, a duty over their edge, a change at the midnight inside it."""
    kind, clock, asked = rng.choice(list(LIMITS)), rng.choice(CLOCKS), rng.choice(['nobody', 'nobody', 'rank', 'programme', 'tag'])
    never = rng.choice([('p0',), ('p1',), ('p0', 'p1')])  # who has no duty at the clinic: the general limit alone is theirs
    work = []
    for day in range(14):
        for time in rng.sample(list(TIMES), 1) if rng.random() < .75 else ():
            people = rng.choice([('p0',), ('p1',), ('p0', 'p1')])
            at = 'own' if not set(people) & set(never) and rng.random() < .6 else 'elsewhere'
            work.append((day, time, at, people))
    inside = [(who, day + 1) for day, time, _, people in work if time != 'day' for who in people]
    changes = []
    for who, day in rng.sample(inside, min(len(inside), rng.choice([1, 2, 3]))):
        what = rng.choice(CHANGES)
        if (who, what) not in {(w, x) for w, x, _ in changes}:
            changes.append((who, what, day))
    return kind, clock, asked, never, work, changes


def over_the_edge(clock, day):
    """Whether the limit's days and hours are different before and after the midnight that begins this day."""
    def holds(at):
        minute = at.strftime('%H:%M')
        return at.weekday() in clock.get('weekdays', range(7)) and clock.get('start_time', '00:00') <= minute < clock.get('end_time', '24:00')
    midnight = MONDAY + timedelta(days=day)
    return holds(midnight - timedelta(minutes=30)) != holds(midnight + timedelta(minutes=30))


def faults(seed):
    """(what is wrong in this drawn world, whether it has all three things)."""
    kind, clock, asked, never, work, changes = drawn(random.Random(seed))
    if not work:
        return [], False
    limits, wrong = replaced(kind, clock, asked), []
    data = world(work, limits, changes)
    for who in never:
        if said(data, uid(who)) != said(world(work, limits[:1], changes), uid(who)):
            wrong.append('other than the limit alone')
    if said(world(work, limits, changes, ('p1', 'p0'))) != said(data):
        wrong.append('order')
    asked_for = [change for change in changes if change[1] == asked]
    if not asked_for and said(world(work, limits)) != said(data):
        wrong.append('a change nobody asks for')
    return wrong, any(over_the_edge(clock, day) for _, _, day in changes)


@pytest.mark.parametrize('part', range(4))
def test_drawn_changes_inside_duties(part):
    found = {seed: faults(seed) for seed in range(part * 40, part * 40 + 40)}
    assert not {seed: wrong for seed, (wrong, _) in found.items() if wrong}
    assert sum(three for _, three in found.values()) >= 15


@pytest.mark.parametrize('order', ['the first number first', 'the second number first'])
@pytest.mark.parametrize('first,second', [(1, 9), (9, 1), (3, 3)])
@pytest.mark.parametrize('kind', ['hours a week', 'duties a week'])
def test_a_night_over_the_edge_of_a_week_in_which_a_programme_begins(kind, first, second, order):
    """The second number has no hours of its own in the first week, though the night is its work too: the scheduler reads that week
    first, or after another number, and places as many duties as any choice that the check allows."""
    from packages.domain.cp_sat import generate
    from tests.test_lines_inside_a_week import catalogue, numbers
    rule, field, *_ = LIMITS[kind]
    one = 4 if field == 'hours' else 1
    lines = [('first', first * one, all_of({**ASKED['programme'], 'op': 'none'}), {}), ('second', second * one, all_of(ASKED['programme']), {})]

    def planned(work, placed=True):
        data = world([(day, time, 'elsewhere', ('p0',)) for day, time in work], catalogue(rule, field, *(lines if order.startswith('the first') else lines[::-1])),
                     [('p0', 'programme', 7)], first=('p0',))
        for shift in data['shifts'] if not placed else ():
            shift['participants'] = []
        return data
    for work in ([(6, 'night')], [(6, 'night'), (7, 'evening')], [(1, 'day'), (6, 'night'), (7, 'night')]):
        most = max(n for n in range(len(work) + 1) if any(not numbers(planned(chosen)) for chosen in itertools.combinations(work, n)) or not n)
        result = generate(planned(work, placed=False), 5, deterministic=True)
        assert result['status'] == 'candidate_feasible' and len(result['additions']) == most, work

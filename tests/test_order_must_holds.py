"""Allocation order: an advice never replaces a mandatory place (#4760).

Two people of one rank with one duty a week, two open sessions in North and two in South, each for one person."""
import copy
import random
from datetime import date
from types import SimpleNamespace

import pytest

from apps.api.services.rule_catalogue import _line_overlaps, _line_replaces
from packages.contracts.schemas import PolicyDefinition
from packages.domain import generation
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import attention, line_relations, outranking_by_number, winning_today
from packages.domain.time import aware
from packages.domain.validation import evaluate, policy_applies
from tests.rota_strategies import CLINIC as NORTH, RANK, policy, snapshot, uid, with_places

pytestmark = pytest.mark.unit

SOUTH = uid('south')
MUST, ADVICE, BLANK = 'mandatory', 'medium', None
OF_RANK, ONE = {'conditions': [{'field': 'category_ids', 'values': [RANK]}]}, {'conditions': [{'field': 'person_ids', 'values': [uid('p0')]}]}
EVERYONE = [(None, NORTH, 20, MUST), (None, SOUTH, 10, MUST)]
WEEKLY = policy('one duty', {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
SOUTH_FIRST, NORTH_FIRST = [[0, 0], [1, 1]], [[2, 0], [3, 1]]  # [session, person]: sessions 0 and 1 are South, 2 and 3 North


def world(placed=()):
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2, 'duties': [[day, 'day'] for day in range(4)], 'rules': [],
                     'leave': [], 'cover': {'day': [0, None]}, 'placed': [list(row) for row in placed]})
    data['services'][SOUTH] = {**data['services'][NORTH], 'id': SOUTH, 'name': 'South'}
    data['eligibilities'] += [{**row, 'id': uid('south' + row['id']), 'service_id': SOUTH} for row in data['eligibilities']]
    for n, shift in enumerate(data['shifts']):
        shift['service_ids'] = [SOUTH if n < 2 else NORTH]
    for definition in (*(row['definition'] for row in data['types'].values()), *(shift['type_snapshot']['definition'] for shift in data['shifts'])):
        definition['requirements'][0]['target'] = 1
    return data


def order(places):
    """`places`: (who, clinic, place, strength[, first day, end day]); the highest place is filled first, in the whole department."""
    lines = [{'id': uid(f'place-{n}'), 'who': who, 'where': {'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
              'numbers': {'session_priority': {'value': value, 'level': level}}, 'starts_on': dates[0] if dates else None,
              'ends_on': dates[1] if dates else None, 'settings': {'allocation_preference': {'order_scope': 'department'}}}
             for n, (who, clinic, value, level, *dates) in enumerate(places)]
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': 'allocation_order', 'catalogue_version': 2, 'on': True,
                                                           'settings': {}, 'lines': lines}}).model_dump(mode='json')
    return {**policy('order', {'kind': 'max_duties', 'maximum': 1}), 'kind': 'catalogue', 'definition': definition}


def each(rule, form):
    """The same places with "Count: Each", which packs all conditions of a line into one."""
    for line in rule['definition']['rule']['lines']:
        [clinic] = line['where']['conditions']
        counted = {**clinic, 'count': 'each'}
        line['where'] = {'a condition': {'match': 'all', 'conditions': [counted]},
                         'a group': {'match': 'any', 'count': 'each', 'conditions': [clinic]},
                         'inside a group': {'match': 'all', 'conditions': [{'match': 'any', 'conditions': [counted]}]}}[form]
    return rule


def breaches(placed, rule):
    found = evaluate({**world(placed), 'policies': [WEEKLY, copy.deepcopy(rule)]})['findings']
    return sorted((row['person_id'] or '', row['shift_id'] or '') for row in found if row['code'] == 'ALLOCATION_ORDER' and row['severity'] == 'error')


def chosen(schedule, rule):
    """The placements of a run, as `placed`."""
    data = world()
    at = {shift['id']: n for n, shift in enumerate(data['shifts'])}
    result = schedule({**data, 'policies': [WEEKLY, copy.deepcopy(rule)]}, 5, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    return sorted([at[row['shift_id']], [uid('p0'), uid('p1')].index(row['participant']['person_id'])] for row in result['additions'])


@pytest.mark.parametrize('narrow', [
    [(OF_RANK, NORTH, 5, ADVICE)],
    [(OF_RANK, NORTH, 5, 'low'), (OF_RANK, SOUTH, 30, 'critical')],
    [(OF_RANK, SOUTH, 30, 'high', '2027-06-15', None)],
    [(ONE, SOUTH, 30, ADVICE)],
], ids=['the example', 'both clinics', 'from a date', 'one person'])
def test_an_advice_leaves_the_mandatory_place_alone(narrow):
    rule = order([*EVERYONE, *narrow])
    assert breaches(SOUTH_FIRST, rule) == breaches(SOUTH_FIRST, order(EVERYONE)) and len(breaches(SOUTH_FIRST, rule)) == 2
    assert breaches(NORTH_FIRST, rule) == []
    for schedule in (cp_sat, greedy):
        assert {session for session, _ in chosen(schedule, rule)} == {2, 3}, schedule.__module__


@pytest.mark.parametrize('level', [MUST, BLANK])
def test_a_narrower_must_still_replaces_the_place(level):
    """A blank strength takes the must of everyone's line, so it is one of its own."""
    rule = order([*EVERYONE, (OF_RANK, NORTH, 5, level)])
    assert breaches(SOUTH_FIRST, rule) == [] and len(breaches(NORTH_FIRST, rule)) == 2
    for schedule in (cp_sat, greedy):
        assert {session for session, _ in chosen(schedule, rule)} == {0, 1}, schedule.__module__


@pytest.mark.parametrize('form', ['a condition', 'a group', 'inside a group'])
def test_count_each_keeps_the_mandatory_place_too(form):
    for narrow, holds in (((OF_RANK, NORTH, 5, ADVICE), True), ((OF_RANK, SOUTH, 30, 'high', '2027-06-15', None), True), ((OF_RANK, NORTH, 5, MUST), False)):
        rule = each(order([*EVERYONE, narrow]), form)
        assert (len(breaches(SOUTH_FIRST, rule)), len(breaches(NORTH_FIRST, rule))) == ((2, 0) if holds else (0, 2))
        for schedule in (cp_sat, greedy):
            assert {session for session, _ in chosen(schedule, rule)} == ({2, 3} if holds else {0, 1}), (schedule.__module__, narrow)


@pytest.mark.parametrize('schedule', [cp_sat, greedy], ids=['cp_sat', 'greedy'])
def test_a_wish_that_cannot_come_first_leaves_the_place_at_its_own_turn(schedule):
    """The rank wishes South first, everyone must fill North first. One duty each: one takes North, then the other South."""
    data = world()
    data['shifts'] = [data['shifts'][0], data['shifts'][2]]
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    result = schedule({**data, 'policies': [WEEKLY, order([*EVERYONE, (OF_RANK, SOUTH, 30, ADVICE)])]}, 5, deterministic=True)
    assert sorted(row['shift_id'] for row in result['additions']) == sorted(data['focus_ids'])
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']


WEST, OTHER_RANK = uid('west'), uid('other rank')
MONDAY_TO_FRIDAY = ['day'] * 5 + ['late'] * 4  # one duty a day, then a second one from Monday on
# (people, who of them has the rank, the clinic of each duty, the places): one duty a week each, more duties than people.
DEPARTMENTS = {
    'five people': (5, {0, 1, 3}, [SOUTH, SOUTH, SOUTH, SOUTH, NORTH, NORTH, NORTH],
                    [(None, NORTH, 14, MUST), (None, SOUTH, 11, MUST), (OF_RANK, SOUTH, 27, ADVICE)]),
    'three clinics': (5, {0, 2, 3}, [NORTH, SOUTH, NORTH, SOUTH, WEST, SOUTH, SOUTH, WEST, NORTH],
                      [(None, NORTH, 23, MUST), (None, SOUTH, 17, MUST), (None, WEST, 8, MUST), (OF_RANK, SOUTH, 28, 'high'), (ONE, WEST, 43, 'high')]),
    'six people': (6, {0, 2, 4, 5}, [SOUTH, NORTH, NORTH, SOUTH, SOUTH, WEST, WEST, NORTH],
                   [(None, NORTH, 24, MUST), (None, SOUTH, 20, MUST), (None, WEST, 12, MUST), (OF_RANK, NORTH, 1, 'low', '2027-06-14', '2027-06-20'),
                    (OF_RANK, SOUTH, 43, 'low', '2027-06-14', '2027-06-20'), (ONE, WEST, 41, ADVICE)]),
}


def department(count, ranked, clinics):
    """`count` people, those in `ranked` of the rank, and one duty for one person in each of `clinics`."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': count, 'duties': [[n % 5, kind] for n, kind in enumerate(MONDAY_TO_FRIDAY[:len(clinics)])],
                     'rules': [], 'leave': [], 'cover': {'day': [0, 1], 'late': [0, 1]}, 'placed': []})
    data['categories'][OTHER_RANK] = {**data['categories'][RANK], 'id': OTHER_RANK, 'name': 'Other rank'}
    for row in data['memberships']:
        if row['person_id'] not in {uid(f'p{n}') for n in ranked}:
            row['category_id'] = OTHER_RANK
    for clinic in (SOUTH, WEST):
        data['services'][clinic] = {**data['services'][NORTH], 'id': clinic, 'name': clinic}
    data['eligibilities'] = [{**row, 'id': uid(clinic + row['id']), 'service_id': clinic} for row in data['eligibilities'] for clinic in (NORTH, SOUTH, WEST)]
    for shift, clinic in zip(data['shifts'], clinics):
        shift['service_ids'] = [clinic]
        shift['type_snapshot']['definition']['requirements'][0]['target'] = 1
    return data


@pytest.mark.parametrize('name', DEPARTMENTS)
def test_wishes_leave_no_place_open_that_the_musts_alone_fill(name):
    count, ranked, clinics, places = DEPARTMENTS[name]
    data = department(count, ranked, clinics)
    musts = [WEEKLY, order([place for place in places if place[3] == MUST])]
    plain, wished = (greedy({**copy.deepcopy(data), 'policies': copy.deepcopy(rules)}, 5, deterministic=True)['additions'] for rules in (musts, [WEEKLY, order(places)]))
    assert len(wished) == len(plain) == count
    rota = with_places(copy.deepcopy(data), {(row['shift_id'], row['participant']['person_id']) for row in wished})
    assert [row for row in evaluate({**rota, 'policies': musts})['findings'] if row['severity'] == 'error'] == []


@pytest.fixture
def checks(monkeypatch):
    """The clock moves only with a check of the rota. `early` holds, for each pass, its tries of South while North is open."""
    seen, trial, one_pass = SimpleNamespace(clock=0, early=[]), generation.Recheck.trial, generation._generate

    def timed(self, changed, people):
        seen.clock += 1
        north_open = not any(s['participants'] for s in self.active.values() if s['service_ids'] == [NORTH])
        seen.early[-1] += changed[0]['service_ids'] == [SOUTH] and north_open
        return trial(self, changed, people)

    def counted(*args, **kwargs):
        seen.early.append(0)
        return one_pass(*args, **kwargs)
    monkeypatch.setattr(generation.Recheck, 'trial', timed)
    monkeypatch.setattr(generation, '_generate', counted)
    monkeypatch.setattr(generation.time, 'monotonic', lambda: seen.clock)

    def run(data, limit):
        seen.clock, seen.early = 0, []
        return greedy(copy.deepcopy(data), limit, deterministic=True), seen.early
    run.seen = seen
    return run


def test_a_slow_run_gives_up_a_wish_and_fills_the_places(checks):
    """The rank wishes South first, which nobody may have yet, then North."""
    ranked = {uid('p3'), uid('p4'), uid('p5')}
    data = {**department(6, {3, 4, 5}, [NORTH, SOUTH, SOUTH]), 'policies': [WEEKLY, order([*EVERYONE, (OF_RANK, SOUTH, 30, ADVICE), (OF_RANK, NORTH, 25, ADVICE)])]}

    def rank_in_north(limit):
        result, _ = checks(data, limit)
        assert result['status'] == 'candidate_feasible' and len(result['additions']) == 3
        return next(row['participant']['person_id'] in ranked for row in result['additions'] if row['shift_id'] == data['shifts'][0]['id'])
    assert (rank_in_north(1000), rank_in_north(6)) == (True, False)  # with little time somebody else, and no place open


@pytest.mark.parametrize('later_pass,limit', [('open places first', 7), ('the protected duty', 12)])
def test_all_passes_of_a_run_share_one_third_of_its_time_for_wishes(checks, later_pass, limit):
    rules = [WEEKLY, order([*EVERYONE, (OF_RANK, SOUTH, 30, ADVICE)])]
    if later_pass == 'open places first':  # every duty is required, and nobody may take the one in West
        data = department(4, {0, 1, 2, 3}, [NORTH, SOUTH, SOUTH, WEST])
        for shift in data['shifts']:
            shift['type_snapshot']['definition']['requirements'][0]['minimum'] = 1
        data['eligibilities'] = [row for row in data['eligibilities'] if row['service_id'] != WEST]
    else:  # somebody stands on two days in a row, which is forbidden, and the later one is to stay
        data = department(4, {1, 2, 3}, [NORTH, SOUTH, SOUTH, WEST, WEST])
        data = with_places(data, {(data['shifts'][n]['id'], uid('p0')) for n in (3, 4)})
        data['generation_options'] = {**(data.get('generation_options') or {}), 'mode': 'rebalance'}
        day = [data['shifts'][3]['assignment_type_id']]
        rules.append(policy('two days', {'kind': 'forbidden_transition', 'from_type_ids': day, 'to_type_ids': day, 'protected_side': 'later'}))
    data['policies'] = rules
    result, early = checks(data, 1000)
    assert len(early) == 2 and early[0] == early[1] >= 2  # with ample time the second pass tries every wish again
    placed = len(result['additions'])
    result, early = checks(data, limit)
    assert len(early) == 2 and 0 < sum(early) <= limit / 3 + 1  # a third, and the check that was running
    assert len(result['additions']) == placed and not [key for key in result if key.startswith('_')]


@pytest.mark.parametrize('limit,clinics', [(6, [NORTH, SOUTH]), (12, [NORTH, SOUTH, WEST])], ids=['one pass', 'two passes'])
def test_a_wish_without_time_is_not_tried_with_every_supervisor(checks, limit, clinics):
    """Six supervisors stand in South. The trainee wishes South first, but everyone must fill North first."""
    data, skill = department(7, {6}, clinics), uid('supervises')
    data['capabilities'][skill] = {'id': skill, 'name': 'Supervises', 'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['grants'] = [{'id': uid(f'grant {n}'), 'person_id': uid(f'p{n}'), 'department_id': data['department']['id'], 'service_id': None,
                       'capability_id': skill, 'starts_on': '2020-01-01', 'ends_on': None} for n in range(6)]
    for shift, required, wanted in zip(data['shifts'], (1, 6, 1), (1, 7, 1)):
        shift['type_snapshot']['definition']['requirements'][0].update(minimum=required, target=wanted, maximum=wanted)
    north, south = data['shifts'][:2]
    south['type_snapshot']['definition']['supervision'] = {'capability_id': skill, 'trainee_category_ids': [RANK], 'trainees_per_supervisor': 1, 'require_pairing': True}
    data['eligibilities'] = [row for row in data['eligibilities'] if row['service_id'] != WEST]  # a second pass: nobody may fill West
    data = with_places(data, {(south['id'], uid(f'p{n}')) for n in range(6)})
    data['policies'] = [policy('two duties', {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}), order([*EVERYONE, (OF_RANK, SOUTH, 30, ADVICE)])]
    _, early = checks(data, 1000)
    assert early == [6] * (len(clinics) - 1)  # with ample time every supervisor is tried
    result, early = checks(data, limit)
    assert 0 < sum(early) <= limit / 3 + 1
    assert north['id'] in {row['shift_id'] for row in result['additions']}


def test_a_wish_without_time_does_not_shut_out_a_colleague_of_the_same_kind(checks, monkeypatch):
    """South is to have one of the rank. The check of the first one's own duties uses up the time for wishes before South
    is tried with them. That says nothing about the other, whose own place in South comes at the same turn and is a must."""
    own_check, (first, other) = generation.own_duty_blocked, sorted([uid('p1'), uid('p2')])  # tried in this order

    def slow(data, shift, participant, *rest):
        checks.seen.clock += 4 if participant['person_id'] == first else 0
        return own_check(data, shift, participant, *rest)
    monkeypatch.setattr(generation, 'own_duty_blocked', slow)
    data = department(3, {1, 2}, [NORTH, SOUTH])
    north, south = data['shifts']
    south['type_snapshot']['definition']['requirements'][0]['target'] = 0
    mix = policy('mix', {'kind': 'max_duties', 'maximum': 1})
    mix = {**mix, 'kind': 'staffing_combinations', 'definition': PolicyDefinition.model_validate(
        {'rule': {'kind': 'staffing_combinations', 'groups': [OF_RANK], 'combinations': [[1]]}, 'scope': {'service_id': SOUTH}, 'severity': 'advisory'},
        context={'resolved_catalogue_line': True}).model_dump(mode='json')}
    wish, must = ({'conditions': [{'field': 'person_ids', 'values': [pid]}]} for pid in (first, other))
    data['policies'] = [WEEKLY, mix, order([*EVERYONE, (wish, SOUTH, 30, ADVICE), (must, SOUTH, 30, MUST)])]
    result, _ = checks(data, 12)
    assert {row['shift_id']: row['participant']['person_id'] for row in result['additions']} == {south['id']: other, north['id']: first}


def test_a_narrower_must_replaces_a_broader_advice():
    """As it always did: a person has one place in a session. Here the rank's place in North is a must, and last."""
    rule = order([(None, NORTH, 20, ADVICE), (None, SOUTH, 10, MUST), (OF_RANK, NORTH, 5, MUST)])
    assert breaches(SOUTH_FIRST, rule) == [] and len(breaches(NORTH_FIRST, rule)) == 2
    assert outranking_by_number(rule) == {(0, 'session_priority'): [2]}
    for schedule in (cp_sat, greedy):
        assert {session for session, _ in chosen(schedule, rule)} == {0, 1}, schedule.__module__


def test_a_blank_place_that_takes_an_advice_is_one():
    rule = order([*EVERYONE, (OF_RANK, NORTH, 5, ADVICE), (ONE, NORTH, 4, BLANK)])
    assert len(breaches(SOUTH_FIRST, rule)) == 2 and breaches(NORTH_FIRST, rule) == []


def test_the_page_never_says_that_the_place_gives_way():
    everyone, _, rank = ids = [uid(f'place-{n}') for n in range(3)]
    would = {line: {uid('p0'), uid('p1')} for line in ids}
    for level, gives_way in ((ADVICE, False), (MUST, True), (BLANK, True)):
        rule = order([*EVERYONE, (OF_RANK, NORTH, 5, level)])
        assert outranking_by_number(rule) == ({(0, 'session_priority'): [2]} if gives_way else {})
        assert bool(_line_replaces(rule, would)) is bool(_line_overlaps(rule, would)) is gives_way
        shadowed = [row for row in attention([rule], would, date(2027, 6, 14)) if row['kind'] == 'shadowed']
        assert [row['line_ids'] for row in shadowed] == ([[everyone]] if gives_way else [])
        assert bool(line_relations(rule)[rank]['overrides']) is gives_way


def test_a_blank_place_for_everyone_is_an_advice_and_gives_way_to_one():
    """Nothing broader lends it a strength, and this rule's own is an advice: the page says what the check does."""
    everyone, rank = ids = [uid(f'place-{n}') for n in range(2)]
    would = {line: {uid('p0'), uid('p1')} for line in ids}
    for level, gives_way in ((ADVICE, True), (BLANK, True), (MUST, False)):
        rule = order([(None, NORTH, 20, level), (OF_RANK, NORTH, 5, ADVICE)])
        assert winning_today(rule, would) == ({(0, 'session_priority'): {1: would[rank]}} if gives_way else {})
        assert bool(_line_overlaps(rule, would)) is bool(line_relations(rule)[rank]['overrides']) is gives_way
        assert [row['line_ids'] for row in attention([rule], would, date(2027, 6, 14)) if row['kind'] == 'shadowed'] == ([[everyone]] if gives_way else [])
        data = {**world(), 'policies': [rule]}
        north = data['shifts'][2]
        held = [row['definition']['rule']['session_priority'] for row in active_rules([rule], context=data)
                if policy_applies(data, row, uid('p0'), north, aware(north['start']), aware(north['end']))]
        assert sorted(held) == ([5] if gives_way else [5, 20])


def test_drawn_advice_changes_no_mandatory_order():
    draw = random.Random(4760)
    for _ in range(25):
        high, low = draw.sample(range(1, 10), 2)
        musts = [(None, NORTH, high, MUST), (None, SOUTH, low, MUST)]
        advice = [(who, clinic, draw.randint(1, 30), draw.choice(['low', 'medium', 'high'])) for who in (OF_RANK, ONE) for clinic in (NORTH, SOUTH)
                  if draw.random() < .6]
        rule, alone = order([*musts, *advice]), order(musts)
        for placed in (SOUTH_FIRST, NORTH_FIRST, [[0, 0], [2, 1]], [[2, 1]]):
            assert breaches(placed, rule) == breaches(placed, alone), (musts, advice, placed)
        for schedule in (cp_sat, greedy):
            assert breaches(chosen(schedule, rule), alone) == [], (schedule.__module__, musts, advice)

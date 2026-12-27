"""Allocation order: an advice never replaces a mandatory place (#4760).

Two people of one rank with one duty a week, two open sessions in North and two in South, each for one person."""
import copy
import random
from datetime import date

import pytest

from apps.api.services.rule_catalogue import _line_overlaps, _line_replaces
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as greedy
from packages.domain.rule_lines import attention, line_relations, outranking_by_number, winning_today
from packages.domain.time import aware
from packages.domain.validation import evaluate, policy_applies
from tests.rota_strategies import CLINIC as NORTH, RANK, policy, snapshot, uid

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

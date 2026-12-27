"""A maximum asks for a night twice: what holds when it starts, and what holds for all of it. With "Count: Each" both questions keep their own answer (#4887)."""
import copy

import pytest

from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic

from .rota_strategies import uid
from .test_blank_dated import ADVICE, BLANK, MUST, rule, world
from .test_dated_older_quota import told

pytestmark = pytest.mark.unit

NIGHTS = {'field': 'assignment_type_ids', 'op': 'any', 'values': [uid('night'), uid('day')]}
FORMS = {'together': [NIGHTS], 'each': [{**NIGHTS, 'count': 'each'}],
         'a group each': [{'match': 'any', 'count': 'each', 'conditions': [{**NIGHTS, 'values': [value]} for value in NIGHTS['values']]}]}
# The hours of the lines that a night from Tuesday (day 8) reaches only on Wednesday (day 9), when the person's own line is over.
HOURS = {'on Wednesdays': {'weekdays': [2]}, 'until noon': {'start_time': '00:00', 'end_time': '12:00'}}


@pytest.mark.parametrize('level', [MUST, BLANK], ids=['a must', 'no strength'])
@pytest.mark.parametrize('hours', HOURS)
@pytest.mark.parametrize('form', FORMS)
def test_a_night_whose_counted_hours_follow_the_own_line_stays_everyones(form, hours, level):
    policy = rule('a quota of the whole block', [(1, 0, MUST, None, None), (3, 5, level, None, 9)])
    for line in policy['definition']['rule']['lines']:
        line.update(copy.deepcopy(HOURS[hours]), where={'match': 'all', 'conditions': copy.deepcopy(FORMS[form])})
    assert told(world([8], duty='night'), policy) == {(0, 1): 1}
    for engine in (cp_sat, basic):
        empty = {**world([8], duty='night', placed=False), 'policies': [copy.deepcopy(policy)]}
        assert not engine(empty, 5, deterministic=True).get('additions'), engine.__module__


@pytest.mark.parametrize('form', FORMS)
def test_a_night_that_starts_in_the_hours_of_the_own_line_is_not_everyones(form):
    policy = rule('a quota of the whole block', [(1, 0, MUST, None, None), (3, 5, MUST, None, 9)])
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': copy.deepcopy(FORMS[form])}
    assert told(world([8], duty='night'), policy) == {}


# Nights by the day they start, the day on which the person's own line ends, everyone's maximum, and the nights that count for everyone. Wednesdays only.
CASES = {'three weeks': ((8, 15, 22), 9, 2, 3), 'one night': ((8,), 9, 0, 1), 'a night on the Wednesday too': ((8, 16), 9, 1, 2), 'an own line without an end': ((8, 15), None, 1, 0)}


def answers(policy, nights):
    """What the check says of these nights, and how many of them each scheduler gives."""
    empty = {**world(nights, duty='night', placed=False), 'policies': [copy.deepcopy(policy)]}
    return told(world(nights, duty='night'), policy), *(len(engine(empty, 5, deterministic=True).get('additions') or ()) for engine in (cp_sat, basic))


@pytest.mark.parametrize('form', FORMS)
@pytest.mark.parametrize('case', CASES)
def test_everyones_maximum_counts_the_same_nights_in_every_form(case, form):
    nights, until, most, counted = CASES[case]
    policy = rule('a quota of the whole block', [(1, most, MUST, None, None), (3, 9, MUST, None, until)], weekdays=[2])
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': copy.deepcopy(FORMS[form])}
    given = len(nights) - max(0, counted - most)
    assert answers(policy, nights) == ({(most, counted): 1} if counted > most else {}, given, given)


@pytest.mark.parametrize('form', FORMS)
def test_an_own_line_without_a_strength_under_an_advice_leaves_the_night_to_everyone(form):
    """A drawn set: the Tuesday nights of days 1 and 8 are in the own line, the second only until midnight. Everyone has it with those of
    days 13, 14 and 15, the last of which makes everyone's number count all five."""
    policy = rule('a quota of the whole block', [(1, 1, MUST, None, None), (2, 2, ADVICE, 9, None), (3, 4, BLANK, None, 9)], weekdays=[0, 2, 3, 6])
    for line in policy['definition']['rule']['lines']:
        line['where'] = {'match': 'all', 'conditions': copy.deepcopy(FORMS[form])}
    found, *given = answers(policy, [1, 8, 13, 14, 15, 18])
    assert found == {(1, 5): 1} and given == [2, 2]  # that of day 18 which no line counts, and one more

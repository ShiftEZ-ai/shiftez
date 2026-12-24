"""Asking whether any rule wants ranked turns never fails on a damaged stored rule, and never hides one (issue 4290)."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import RANKED_TURNS
from packages.domain.cp_sat import generate
from packages.domain.ranked_turns import ranked_goals, requires_ranked_solver
from packages.domain.validation import evaluate
from tests.golden_checks import place
from tests.test_ranked_turns_proof import decision, one_seat, supervision  # noqa: F401

LINE = {'id': 'synthetic-line', 'who': [], 'where': [], 'numbers': {}}
DAMAGE = {
    'no lines': {'lines': None}, 'lines are text': {'lines': 'x'}, 'lines are a number': {'lines': 5},
    'lines are an object': {'lines': {'a': 1}}, 'a line is nothing': {'lines': [None]}, 'a line is text': {'lines': ['x']},
    'settings are text': {'settings': 'x'}, 'the goal is text': {'settings': {'balance_goal': 'x'}},
    'the goal is a list': {'settings': {'balance_goal': [RANKED_TURNS]}},
}
# The expansion itself fails on these, whatever their state: here only the question is asked.
IN_A_LINE = {"a line's settings are text": {'lines': [{**LINE, 'settings': 'x'}]},
             "a line's goal is text": {'lines': [{**LINE, 'settings': {'balance_goal': 'x'}}]}}


def rota(supervision, damage=None, *, ranked, **state):  # noqa: F811
    """One booked seat, with or without a ranked rule. The damaged rule comes first: the question ends at the first yes."""
    data, duty, a, _ = one_seat(supervision)
    place(data, duty['id'], [a])
    [rule] = data['policies']
    data['policies'] = [rule] if ranked else []
    if damage is not None:
        definition = {**rule['definition'], 'rule': {'kind': 'catalogue', 'id': 'fair_share', 'version': 2, 'on': True,
                                                     'settings': {}, 'lines': [], **damage}}
        data['policies'].insert(0, {**deepcopy(rule), 'id': '00000000-0000-4000-8000-000000000001',
                                    'definition': definition, **state})
    return data


def outcome(data):
    check = evaluate(deepcopy(data))
    solved = generate(deepcopy(data), 5, deterministic=True)
    return (len(ranked_goals(deepcopy(data))), requires_ranked_solver(deepcopy(data)), check['valid'],
            decision(check) if check.get('ranked_turns') else None, solved['status'])


# The number of goals, whether they need the proving scheduler, the check, its decision and the scheduler's answer.
HEALTHY = {False: (0, False, True, None, 'candidate_feasible'),
           True: (1, True, True, ('proven', 'OPTIMAL'), 'candidate_feasible')}


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'a ranked rule'])
def test_the_rota_without_a_damaged_rule(supervision, ranked):  # noqa: F811
    assert outcome(rota(supervision, ranked=ranked)) == HEALTHY[ranked]


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'beside a ranked rule'])
@pytest.mark.parametrize('damage', DAMAGE.values(), ids=DAMAGE)
def test_a_damaged_rule_out_of_effect_changes_no_answer(supervision, damage, ranked):  # noqa: F811
    for state in ({'status': 'retired'}, {'active': False}):
        assert outcome(rota(supervision, damage, ranked=ranked, **state)) == HEALTHY[ranked]


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'beside a ranked rule'])
@pytest.mark.parametrize('damage', DAMAGE.values(), ids=DAMAGE)
def test_a_damaged_rule_in_effect_is_still_named_by_the_scheduler(supervision, damage, ranked):  # noqa: F811
    data = rota(supervision, damage, ranked=ranked)
    if not ranked:
        assert ranked_goals(deepcopy(data)) == []
    assert generate(data, 5, deterministic=True)['status'] == 'unsupported_rules'


@pytest.mark.parametrize('state', [{}, {'status': 'retired'}, {'active': False}], ids=['in effect', 'retired', 'off'])
@pytest.mark.parametrize('damage', [*DAMAGE.values(), *IN_A_LINE.values()], ids=[*DAMAGE, *IN_A_LINE])
def test_the_question_alone_never_fails(supervision, damage, state):  # noqa: F811
    assert ranked_goals(rota(supervision, damage, ranked=False, **state)) == []

"""Damaged Fair share rules never crash rota checks or schedulers, and active ones are named (issues 4290, 4421)."""
from copy import deepcopy

import pytest

from packages.contracts.schemas import RANKED_TURNS
from packages.domain.conditions import with_tags
from packages.domain.cp_sat import generate
from packages.domain.generation import generate as legacy_generate
from packages.domain.ranked_turns import ranked_goals, requires_ranked_solver
from packages.domain.validation import evaluate
from tests.golden_checks import place
from tests.test_ranked_turns_proof import decision, one_seat, supervision  # noqa: F401

DAMAGED_RULE_ID = '00000000-0000-4000-8000-000000000001'
LINE = {'id': 'synthetic-line', 'who': [], 'where': [], 'numbers': {}}
DAMAGE = {
    'no lines': {'lines': None}, 'lines are text': {'lines': 'x'}, 'lines are a number': {'lines': 5},
    'lines are an object': {'lines': {'a': 1}}, 'a line is nothing': {'lines': [None]}, 'a line is text': {'lines': ['x']},
    'settings are text': {'settings': 'x'}, 'the goal is text': {'settings': {'balance_goal': 'x'}},
    'the goal is a list': {'settings': {'balance_goal': [RANKED_TURNS]}},
}
IN_A_LINE = {
    "a line's settings are text": {'lines': [{**LINE, 'settings': 'x'}]},
    "a line's settings are a list": {'lines': [{**LINE, 'settings': ['x']}]},
    "a line's settings are a number": {'lines': [{**LINE, 'settings': 5}]},
    "a line's settings are null": {'lines': [{**LINE, 'settings': None}]},
    "a line's goal is text": {'lines': [{**LINE, 'settings': {'balance_goal': 'x'}}]},
    "a line's goal is a list": {'lines': [{**LINE, 'settings': {'balance_goal': [RANKED_TURNS]}}]},
    "a line's goal is a number": {'lines': [{**LINE, 'settings': {'balance_goal': 5}}]},
    "a line's goal is null": {'lines': [{**LINE, 'settings': {'balance_goal': None}}]},
    'rule settings are text with a line': {'settings': 'x', 'lines': [LINE]},
    'rule goal is text with a line': {'settings': {'balance_goal': 'x'}, 'lines': [LINE]},
}
ALL_DAMAGE = {**DAMAGE, **IN_A_LINE}


def rota(supervision, damage=None, *, ranked, **state):  # noqa: F811
    """One booked seat, with or without a ranked rule. The damaged rule comes first: the question ends at the first yes."""
    data, duty, a, _ = one_seat(supervision)
    place(data, duty['id'], [a])
    [rule] = data['policies']
    data['policies'] = [rule] if ranked else []
    if damage is not None:
        definition = {**rule['definition'], 'rule': {'kind': 'catalogue', 'id': 'fair_share', 'version': 2, 'on': True,
                                                     'settings': {}, 'lines': [], **damage}}
        data['policies'].insert(0, {**deepcopy(rule), 'id': DAMAGED_RULE_ID,
                                    'definition': definition, **state})
    return data


def outcome(data):
    check = evaluate(deepcopy(data))
    solved = generate(deepcopy(data), 5, deterministic=True)
    return (len(ranked_goals(deepcopy(data))), requires_ranked_solver(deepcopy(data)), check['valid'],
            decision(check) if check.get('ranked_turns') else None, solved['status'],
            [f['rule_id'] for f in check['findings'] if f.get('rule_id') == DAMAGED_RULE_ID])


# The number of goals, whether they need the proving scheduler, the check, its decision, the scheduler's answer, and damaged findings.
HEALTHY = {False: (0, False, True, None, 'candidate_feasible', []),
           True: (1, True, True, ('proven', 'OPTIMAL'), 'candidate_feasible', [])}


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'a ranked rule'])
def test_the_rota_without_a_damaged_rule(supervision, ranked):  # noqa: F811
    assert outcome(rota(supervision, ranked=ranked)) == HEALTHY[ranked]


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'beside a ranked rule'])
@pytest.mark.parametrize('damage', ALL_DAMAGE.values(), ids=ALL_DAMAGE)
def test_a_damaged_rule_out_of_effect_changes_no_answer(supervision, damage, ranked):  # noqa: F811
    for state in ({'status': 'retired'}, {'active': False}):
        data = rota(supervision, damage, ranked=ranked, **state)
        original = deepcopy(data)
        assert outcome(data) == HEALTHY[ranked]
        assert data == original


@pytest.mark.parametrize('ranked', [False, True], ids=['no ranked rule', 'beside a ranked rule'])
@pytest.mark.parametrize('damage', ALL_DAMAGE.values(), ids=ALL_DAMAGE)
def test_a_damaged_rule_in_effect_is_named_by_check_and_refused_by_scheduler(supervision, damage, ranked):  # noqa: F811
    data = rota(supervision, damage, ranked=ranked)
    original = deepcopy(data)
    if not ranked:
        assert ranked_goals(deepcopy(data)) == []
    else:
        assert len(ranked_goals(deepcopy(data))) == 1
    check = evaluate(deepcopy(data))
    named = [f for f in check['findings'] if f.get('rule_id') == DAMAGED_RULE_ID]
    assert len(named) == 1
    assert named[0]['code'] == 'FAIR_SHARE_GOAL_INVALID'
    assert named[0]['severity'] == 'warning'
    assert DAMAGED_RULE_ID in named[0]['message']
    if ranked:
        assert decision(check) == ('unverified', 'unsupported_rules')
    assert generate(deepcopy(data), 5, deterministic=True)['status'] == 'unsupported_rules'
    assert data == original


@pytest.mark.parametrize('state', [{}, {'status': 'retired'}, {'active': False}], ids=['in effect', 'retired', 'off'])
@pytest.mark.parametrize('damage', [
    IN_A_LINE["a line's settings are text"],
    IN_A_LINE["a line's goal is text"],
], ids=["a line's settings are text", "a line's goal is text"])
def test_both_schedulers_and_tags_handle_wrong_line_settings_shapes(supervision, damage, state):  # noqa: F811
    for ranked in (False, True):
        data = rota(supervision, damage, ranked=ranked, **state)
        person_id = next(iter(data['people']))
        data['tags'] = {'00000000-0000-4000-8000-000000000099': {'name': 'Synthetic tag', 'members': {'people': [person_id]}}}
        original = deepcopy(data)
        tagged = with_tags(deepcopy(data))
        check = evaluate(deepcopy(tagged))
        named = [f for f in check['findings'] if f.get('rule_id') == DAMAGED_RULE_ID]
        if state:
            assert named == []
            assert generate(deepcopy(tagged), 5, deterministic=True)['status'] == 'candidate_feasible'
            assert legacy_generate(deepcopy(tagged), 5, deterministic=True)['status'] == 'candidate_feasible'
        else:
            assert [f['code'] for f in named] == ['FAIR_SHARE_GOAL_INVALID']
            assert generate(deepcopy(tagged), 5, deterministic=True)['status'] == 'unsupported_rules'
            legacy = legacy_generate(deepcopy(tagged), 5, deterministic=True)
            assert legacy['status'] == ('unsupported_rules' if ranked else 'candidate_feasible')
        assert data == original


@pytest.mark.parametrize('state', [{}, {'status': 'retired'}, {'active': False}], ids=['in effect', 'retired', 'off'])
@pytest.mark.parametrize('damage', ALL_DAMAGE.values(), ids=ALL_DAMAGE)
def test_the_question_alone_never_fails(supervision, damage, state):  # noqa: F811
    assert ranked_goals(rota(supervision, damage, ranked=False, **state)) == []

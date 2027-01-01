"""Preparing the model reads who a person is thousands of times: the facts behind the answers are compared once."""
from collections import Counter

import pytest

from packages.domain import conditions, cp_sat, validation
from packages.domain.conditions import EvaluationSnapshot
from tests.rota_strategies import snapshot
from tests.test_blank_strength import ADVICE, MUST, rota, rule

pytestmark = pytest.mark.unit


def count_tokens(monkeypatch):
    calls, original = Counter(), conditions._fact_token

    def counted(data):
        calls['tokens'] += 1
        return original(data)
    monkeypatch.setattr(conditions, '_fact_token', counted)
    return calls


def crowd(people, days):
    """One duty a day, two places each, for these people."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': people, 'duties': [[day, 'day'] for day in range(days)],
                     'rules': [], 'leave': [], 'cover': {'day': [2, None]}, 'placed': []})
    data['quota_context'] = {'start': '2027-05-01T00:00:00+00:00', 'end': '2027-08-01T00:00:00+00:00', 'complete': True}
    data['policies'] = [rule('workload, duties', (MUST, ADVICE))]
    return data


def test_the_facts_are_not_compared_again_for_each_person_and_duty(monkeypatch):
    prepared, original = [], cp_sat._prepare
    calls = count_tokens(monkeypatch)

    def counted(*args, **kwargs):
        calls.clear()
        result = original(*args, **kwargs)
        prepared.append(sum(calls.values()))
        return result
    monkeypatch.setattr(cp_sat, '_prepare', counted)
    asked = Counter()
    categories = validation.categories_for

    def asking(*args, **kwargs):
        asked['categories'] += 1
        return categories(*args, **kwargs)
    monkeypatch.setattr(validation, 'categories_for', asking)
    # Shared rank answers avoid repeated lookups. Increase distinct people at the same duty load.
    for people in (4, 32):
        cp_sat.generate(crowd(people, 6), 5, deterministic=True)
    assert asked['categories'] > 200
    assert prepared[1] - prepared[0] < 60, prepared


@pytest.mark.parametrize('name', ['workload, duties', 'workload, a quota', 'days in a row'])
def test_a_run_never_changes_the_facts_it_fixed(name, monkeypatch):
    """From the first model to the final check, every table is read with the facts it was started with."""
    fixed, original = [], EvaluationSnapshot.__init__

    def recorded(self, facts):
        original(self, facts)
        fixed.append(self)
    monkeypatch.setattr(EvaluationSnapshot, '__init__', recorded)
    result = cp_sat.generate({**rota(name, placed=False), 'policies': [rule(name, (MUST, ADVICE))]}, 5, deterministic=True)
    assert result['validation'] and fixed
    assert all(data.fact_token == conditions._fact_token(data) for data in fixed)


def test_no_answer_of_the_model_build_reaches_the_final_check(monkeypatch):
    """The snapshot's own answers go with the build's tables, though they are no keys of it."""
    left, discard = [], cp_sat._discard_build_tables

    def discarded(data):
        wrong = object()
        for name in ('session_selectors', 'scope_answers', 'session_kinds'):
            getattr(data, name)['planted'] = wrong
        data.safety_view = planted = EvaluationSnapshot({})
        token = data.fact_token
        discard(data)
        assert data.fact_token == token == conditions._fact_token(data)
        left.append(['planted' in answers for answers in (data.session_selectors, data.scope_answers, data.session_kinds)]
                    + [data.safety_view is planted])
    monkeypatch.setattr(cp_sat, '_discard_build_tables', discarded)
    result = cp_sat.generate(crowd(4, 6), 5, deterministic=True)
    assert result['validation'] and left and not any(any(row) for row in left), left

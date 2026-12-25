"""A rota check asks each rule only about the duties it can reach, and each cause once per kind of duty."""
import copy
from datetime import timedelta

import pytest

from packages.domain import validation
from packages.domain.conditions import EvaluationSnapshot, scope_matches_throughout, setup_excludes
from packages.domain.time import aware
from tests.test_validation_evaluate_parity import varied_department
from tests.test_validation_score_wave2_equivalence import _id


def parts(shift):
    start, end = aware(shift['start']), aware(shift['end'])
    middle = start + (end - start) / 2
    return (start, end), (start, middle), (middle, end)


def counted(monkeypatch, module, name):
    calls, original = [], getattr(module, name)
    monkeypatch.setattr(module, name, lambda *args, **kwargs: (calls.append(args), original(*args, **kwargs))[1])
    return calls


@pytest.mark.parametrize('safety', [False, True])
def test_a_rule_is_only_left_out_of_duties_it_can_never_apply_to(safety):
    data, scopes = varied_department()
    spare = _id('parity:spare-type')
    data['types'][spare] = {**next(iter(data['types'].values())), 'id': spare}
    data['shifts'].append({**data['shifts'][0], 'id': 'spare', 'assignment_type_id': spare})
    scopes = [*scopes, {'assignment_type_id': spare}, {'assignment_type_id': spare, 'person_ids': ['someone']}]
    if safety:
        # Today's places differ from the captured ones, so a safety copy must be judged on its own places.
        data['_current_safety_scope_inputs'] = {'locations': {
            key: {**row, 'parent_id': None} for key, row in data['locations'].items()}}
        scopes = [{**scope, '_current_safety_scope': True} for scope in scopes]
    snapshot, people = EvaluationSnapshot({**data, '_line_index_cache': {}}), sorted(data['people'])[:5]
    left_out = 0
    for scope in scopes:
        for shift in data['shifts']:
            policy = {'definition': {'scope': scope}}
            if setup_excludes(snapshot, policy, shift):
                left_out += 1
                assert not any(scope_matches_throughout(data, scope, pid, shift, a, b)
                               for pid in (None, *people) for a, b in parts(shift)), scope
            assert not setup_excludes(data, policy, shift)  # Plain data is always asked in full.
    assert left_out
    projected = {**data['shifts'][0], '_date_projection': True}
    assert not any(setup_excludes(snapshot, {'definition': {'scope': scope}}, projected) for scope in scopes)


def test_a_clock_that_misses_one_duty_leaves_the_rule_on_the_next():
    data, _ = varied_department()
    shift = data['shifts'][0]
    later = {**shift, 'id': 'later', **{key: (aware(shift[key]) + timedelta(hours=12)).isoformat() for key in ('start', 'end')}}
    clock = {'start_time': '00:00', 'end_time': '01:00', 'service_ids': shift['service_ids']}
    snapshot, policy = EvaluationSnapshot(data), {'definition': {'scope': clock}}
    where = validation.policy_session_scope(snapshot, policy)
    assert not scope_matches_throughout(snapshot, where, None, shift, aware(shift['start']), aware(shift['end']))
    assert not setup_excludes(snapshot, policy, shift) and not setup_excludes(snapshot, policy, later)


def test_rules_for_other_duties_add_no_questions_to_a_check(monkeypatch):
    data, _ = varied_department()
    other = _id('parity:other-type')
    data['types'][other] = {**next(iter(data['types'].values())), 'id': other, 'name': 'Other'}
    calls = counted(monkeypatch, validation, 'staffing_applies')
    before = validation.evaluate(copy.deepcopy(data))
    asked = len(calls)
    source = data['policies'][-1]
    for n in range(40):
        data['policies'].append({**source, 'id': _id(f'parity:elsewhere-{n}'), 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {**source['definition'], 'scope': {**source['definition']['scope'], 'conditions': None,
                                                             'assignment_type_id': other}}})
    calls.clear()
    after = validation.evaluate(data)
    assert asked and len(calls) == asked
    assert after['findings'] == before['findings'] and after['coverage'] == before['coverage']

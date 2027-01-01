"""Immutable matching inputs may be shared, even when two people or parts of a duty get different answers."""
from copy import deepcopy

import pytest

from packages.domain import validation as v
from packages.domain.conditions import COUNTED, EvaluationSnapshot, resolved_rule_context
from packages.domain.time import aware
from tests.test_blank_strength import ADVICE, BLANK, EVERYONE, MUST, OF_RANK, rule
from tests.test_blank_strength_same_day_hours import P0, at, rota
from tests.test_validation_evaluate_parity import varied_department

pytestmark = pytest.mark.unit


def prepared(data, *, snapshot=True, people=False):
    view = {**data, '_line_index_cache': {}, '_person_dates_cache': {}, '_policy_applies_cache': {},
            '_policy_applies_people': people, '_scope_interval_cache': {}, '_restriction_interval_cache': {}}
    return EvaluationSnapshot(view) if snapshot else view


def test_policy_and_session_matches_agree_for_dated_and_static_inputs():
    data, scopes = varied_department()
    original, reference = deepcopy(data), dict(data)
    views = [prepared(data, snapshot=False), prepared(data), prepared(data, people=True)]
    people = sorted(data['people'])
    results = set()
    for shift in data['shifts'][::3]:
        a, b = aware(shift['start']), aware(shift['end'])
        for scope in scopes:
            expected = v.session_matches(reference, scope, shift)
            for view in views:
                assert v.session_matches(view, scope, shift) is expected
        for policy in data['policies']:
            for pid in (None, people[0], people[-1]):
                args = policy, pid, shift, a, b
                expected = v.policy_applies(reference, *args)
                results.add(expected)
                for view in views:
                    assert v.policy_applies(view, *args) is expected
    assert results == {True, False}
    assert data == original


@pytest.mark.parametrize('reverse', [False, True])
def test_inherited_strength_for_whole_duty_and_each_counted_week(reverse):
    policy = rule('workload, hours', (MUST, ADVICE, BLANK), whos=(EVERYONE, EVERYONE, OF_RANK), values=(24, 24, 16))
    first, second, _ = policy['definition']['rule']['lines']
    first['ends_on'] = second['starts_on'] = '2027-06-21'
    a, b = at('2027-06-20', 20, 32)
    data = resolved_rule_context({**rota([(a, b)]), 'policies': [policy]})
    [shift] = data['shifts']
    whole = shift, {}, a, b
    early, late = v.week_parts(data, data['policies'][0], [whole])
    assert early[3] == late[2] == aware('2027-06-21T00:00:00Z')
    assert early[0][COUNTED][1:] == late[0][COUNTED][1:] == (a, b)

    def in_force(view, entry):
        duty, _, lo, hi = entry
        return {(p['template_line']['line'], p['definition']['severity']) for p in data['policies']
                if v.policy_applies(view, p, P0, duty, lo, hi)}

    cases = [(whole, {(0, MUST), (2, MUST)}), (early, {(2, MUST)}), (late, {(0, MUST), (2, 'advisory')})]
    cached = prepared(data, people=True)
    for entry, expected in (reversed(cases) if reverse else cases):
        assert in_force(data, entry) == in_force(cached, entry) == expected


def restriction(scope, **fields):
    clock = {'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00'}
    return {'id': 'r', 'status': 'active', 'department_id': 'd', 'definition': {'scope': scope, 'rule': clock}, **fields}


@pytest.mark.parametrize('zone, midnight', [('UTC', '2027-03-15T00:00:00Z'), ('America/New_York', '2027-03-15T04:00:00Z')])
def test_restrictions_keep_local_effective_dates_and_dated_membership(zone, midnight):
    a, m, b = map(aware, ('2027-03-14T23:00:00Z', midnight, '2027-03-15T07:00:00Z'))
    shift = {'id': 's', 'assignment_type_id': 't', 'service_ids': ['clinic'], 'start': a.isoformat(), 'end': b.isoformat()}
    scope = {'programme_id': 'prog', 'rotation_type_id': 'rot', 'service_id': 'clinic'}
    day = '2027-03-15'
    membership = {'person_id': 'p', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01'}
    programme = {**membership, 'programme_id': 'prog'}
    rotation = {**membership, 'rotation_type_id': 'rot', 'cohort_id': 'c'}
    data = {'organisation': {'timezone': zone}, 'types': {'t': {'department_id': 'd'}}, 'policies': [],
            'people': {'p': {}, 'q': {}}, 'programmes': {'prog': {'active': True}},
            'rotation_types': {'rot': {'active': True}}, 'cohorts': {'c': {'starts_on': day}},
            'rotations': [rotation], 'programme_memberships': [programme]}
    view = prepared(data)
    view['_scope_membership_index'] = {('programme_id', 'p', 'prog'): [programme], ('rotation_type_id', 'p', 'rot'): [rotation]}
    for policy, expected in [
        (restriction(scope), [(m, b)]), (restriction(scope, ends_on=day), []),
        (restriction({}, ends_on=day), [(a, m)]), (restriction({}, starts_on=day), [(m, b)]),
        (restriction(scope, active=False), []), (restriction(scope, status='draft'), []),
        (restriction({**scope, 'assignment_type_id': 'other'}), []), (restriction({'service_ids': ['other']}), []),
    ]:
        args = policy, 'p', shift, a, b
        assert list(v.applicable_restriction_intervals(data, *args)) == expected
        for _ in range(2):
            assert list(v.applicable_restriction_intervals(view, *args)) == expected
    v.scope_intervals(view, scope, 'p', a, b).clear()
    assert v.scope_intervals(view, scope, 'q', a, b) == []
    assert v.scope_intervals(view, scope, 'p', a, b) == [(m, b)]


def test_named_people_are_read_once_for_policy_and_restrictions(monkeypatch):
    a, b = at('2027-06-20', 8, 16)
    shift = {'id': 's', 'assignment_type_id': 't', 'service_ids': [], 'start': a.isoformat(), 'end': b.isoformat()}
    scope = {'person_ids': ['p', 'q'], 'conditions': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': ['p', 'r']}]}}
    policy = restriction(scope)
    view = prepared({'organisation': {'timezone': 'UTC'}, 'types': {'t': {'department_id': 'd'}},
                     'people': {'p': {}, 'q': {}, 'r': {}}, 'policies': [policy]})
    original, calls = v.named_people, []

    def read(selected):
        calls.append(selected)
        return original(selected)

    monkeypatch.setattr(v, 'named_people', read)
    for person in ('q', 'p', 'r'):
        args = view, policy, person, shift, a, b
        assert v.policy_applies(*args) is (person == 'p')
        assert list(v.applicable_restriction_intervals(*args)) == ([(a, b)] if person == 'p' else [])
    assert calls == [scope]


@pytest.mark.parametrize('snapshot', [False, True])
@pytest.mark.parametrize('rooms', [('B', 'A'), ('A', 'B')])
@pytest.mark.parametrize('flat', [False, True])
def test_mixed_session_matches_room_without_catalogue_rows(snapshot, rooms, flat):
    data = {'organisation': {'timezone': 'UTC'}, 'locations': {}}
    view = prepared(data, snapshot=snapshot)
    lines = [{'field': 'person_ids', 'op': 'any', 'values': ['p']}]
    scope = {'conditions': {'match': 'all', 'conditions': lines}}
    if flat:
        scope['location_id'] = 'A'
        lines.append({'field': 'assignment_type_ids', 'op': 'any', 'values': ['t']})
    else:
        lines.append({'field': 'location_ids', 'op': 'any', 'values': ['A']})
    for room in rooms:
        shift = {'assignment_type_id': 't', 'service_ids': [], 'location_id': room}
        assert v.session_matches(data, scope, shift) is (room == 'A')
        assert v.session_matches(view, scope, shift) is (room == 'A')


def test_mixed_session_filter_reuses_setup_but_reads_current_safety_locations(monkeypatch):
    shift = {'id': 'a', 'assignment_type_id': 't', 'service_ids': ['first', 'second'], 'location_id': 'room'}
    scope = {'service_id': 'second', 'location_id': 'wing', 'conditions': {'match': 'all', 'conditions': [
        {'field': 'person_ids', 'op': 'any', 'values': ['p']},
        {'field': 'assignment_type_ids', 'op': 'any', 'values': ['t']}]}}
    data = {'organisation': {'timezone': 'UTC'}, 'locations': {'room': {'parent_id': 'wing'}, 'wing': {}},
            '_current_safety_scope_inputs': {'locations': {'room': {'parent_id': None}}}}
    view = prepared(data)
    original, calls = v.conditions_match, []

    def match(*args):
        calls.append(args[3]['id'])
        return original(*args)

    monkeypatch.setattr(v, 'conditions_match', match)
    assert v.session_matches(view, scope, shift)
    assert v.session_matches(view, scope, {**shift, 'id': 'b'})
    assert not v.session_matches(view, scope, {**shift, 'id': 'c', 'service_ids': ['first']})
    assert not v.session_matches(view, {**scope, '_current_safety_scope': True}, shift)
    assert calls == ['a']

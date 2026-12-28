"""An answer stored under an object's address belongs to that object alone (#4162).

Python may give a dead object's address to a new one. Here it always does, at once: every place that keys an answer by
address has to keep the object alive, or the second object gets the first one's answer."""
import weakref
from datetime import datetime, timedelta, timezone

import pytest

from packages.domain import (conditions, fairness, fairness_distribution, finding_causes, leadership, opposing_maximum, quota_capacity,
                             rule_lines, solver_provenance)


class Record(dict):
    __slots__ = ('__weakref__',)


class Rows(list):
    __slots__ = ('__weakref__',)


@pytest.fixture
def reused(monkeypatch):
    """`id` for one module: a new object takes the address of one that died."""
    known = []

    def address(value):
        if not isinstance(value, (Record, Rows)):
            return id(value)
        for ref, token in known:
            if ref() is value:
                return token
        dead = next((row for row in known if row[0]() is None), None)
        if dead:
            known.remove(dead)
        token = dead[1] if dead else -len(known) - 1
        known.append((weakref.ref(value), token))
        return token

    return lambda module: monkeypatch.setattr(module, 'id', address, raising=False)


def test_every_stored_rule_keeps_its_lines(monkeypatch, reused):
    reused(conditions)
    monkeypatch.setattr(rule_lines, 'source_lines', lambda policy: Record({policy['id']: {'line': 0}}))
    rules = [{'id': f'rule-{n}', 'status': 'active', 'definition': {'rule': {'kind': 'catalogue'}}} for n in range(5)]
    assert list(conditions.source_index(rules)[1]) == [rule['id'] for rule in rules]


def test_new_rules_get_their_own_measured_view(monkeypatch, reused):
    reused(fairness)
    monkeypatch.setattr(fairness, 'legacy_semantics', lambda data: False)
    monkeypatch.setattr(fairness, 'rota_dates', lambda data: ('2026-10-04', '2026-10-11'))
    rule = {'id': 'first', 'definition': {'rule': {'kind': 'max_duties'}}}
    data = {'policies': Rows([rule]), '_line_index_cache': {}}
    assert [row['id'] for row in fairness.measurement_context(data)['policies']] == ['first']
    data['policies'] = Rows([{**rule, 'id': 'second'}])
    assert [row['id'] for row in fairness.measurement_context(data)['policies']] == ['second']


def test_each_goal_gets_its_own_weight(monkeypatch, reused):
    reused(fairness_distribution)
    monkeypatch.setattr(fairness, 'strengths_of', lambda data: {'medium': 1})
    monkeypatch.setattr(fairness, 'goal_report', lambda data, policy, **_: policy['weight'])
    monkeypatch.setattr(fairness, 'report_weights', lambda report, strengths: {'person': report})
    monkeypatch.setattr(fairness_distribution, 'applies', lambda *args: True)
    monkeypatch.setattr(fairness_distribution, 'people_pair_affected', lambda *args: False)
    monkeypatch.setattr(fairness_distribution, 'people_marginal_cost', lambda *args: 1)
    data, shift = {'_distribution_cache': {}}, {'participants': []}
    person = {'person_id': 'a', 'start': '2026-10-04T08:00:00+00:00', 'end': '2026-10-04T12:00:00+00:00'}

    def priority(weight):
        goal = Record(weight=weight, definition={'rule': {'metric': 'duties'}})
        return fairness_distribution.marginal_priority(data, shift, person, goals=[goal])
    assert [priority(2), priority(7)] == [-2, -7]


def test_each_goal_gets_its_own_report(monkeypatch, reused):
    reused(fairness_distribution)
    monkeypatch.setattr(fairness, 'strengths_of', lambda data: {})
    monkeypatch.setattr(fairness, 'scoring_settings', lambda data: {'fairness_worst_off_emphasis': 1})
    # The report before the change is stored; the one after it is not.
    monkeypatch.setattr(fairness, 'goal_report', lambda data, policy: policy['value'] - ('trial' in data['shifts'][0]['participants'][-1]))
    monkeypatch.setattr(fairness, 'report_value', lambda report, strengths, emphasis: report)
    data = {'_distribution_cache': {}, 'shifts': [{'id': 's', 'participants': [{'person_id': 'b'}]}]}

    def cost(value):
        goal = Record(value=value, definition={'rule': {'metric': 'workload'}})
        return fairness_distribution.people_marginal_cost(data, goal, data['shifts'][0], {'person_id': 'a', 'trial': True})
    assert [cost(2), cost(7)] == [1, 1]


def test_each_duty_version_gets_its_own_lead_requirements(monkeypatch, reused):
    reused(leadership)
    a, b = '2026-10-04T08:00:00+00:00', '2026-10-04T12:00:00+00:00'
    monkeypatch.setattr(leadership, '_requirements', lambda data, shift, start, end: [
        {'start': start, 'end': end, 'minimum': shift['type_snapshot']['minimum']}])
    data = {'_leadership_cache': {}}

    def minimum(value):
        shift = {'id': 's', 'start': a, 'end': b, 'type_snapshot': Record(minimum=value)}
        return leadership.requirements(data, shift, a, b)[0]['minimum']
    assert [minimum(1), minimum(2)] == [1, 2]


def test_each_minimum_gets_its_own_ended_sessions(reused):
    reused(finding_causes)
    series = [{'id': kind, 'department_id': 'd', 'assignment_type_id': kind, 'active': True, 'starts_on': '2026-09-01',
               'ends_on': '2026-10-01'} for kind in ('ward', 'clinic')]
    causes = finding_causes.FindingCauses({'shifts': [], 'workspace': {'department_id': 'd'}, 'recurring_series': series})
    causes.pattern = lambda row, *_: [row]
    window = {'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'assignment_type_ids': []}

    def ended(kind):
        rule = Record(counts=kind)
        return [row['id'] for row in causes.ended_series(
            rule, 'a', 1, 2, window, lambda row: row['assignment_type_id'] == rule['counts'])]
    assert [ended('ward'), ended('clinic')] == [['ward'], ['clinic']]


def test_each_limit_gets_its_own_daily_ceiling(reused):
    reused(quota_capacity)
    capacity = quota_capacity.DutyCapacity({'organisation': {'timezone': 'UTC'}, 'workspace': {}, 'shifts': [], 'focus_ids': [], 'policies': []})
    a = datetime(2026, 10, 4, tzinfo=timezone.utc)

    def ceiling(maximum):
        return capacity._budget(Record(definition={'rule': {'kind': 'max_duties', 'maximum': maximum}}), 'a', a, a + timedelta(days=1))
    assert [ceiling(3), ceiling(1)] == [3, 1]


def test_each_minimum_gets_its_own_answer_about_a_maximum(reused):
    """Whether a maximum counts all the work of a minimum. One check can read the minima twice, from two lists."""
    reused(opposing_maximum)
    against = object.__new__(opposing_maximum.OpposingMaximum)
    against.data, against.zone, against.applies = {}, timezone.utc, {}
    a = datetime(2026, 10, 4, tzinfo=timezone.utc)
    b = a + timedelta(days=7)
    ward, clinic = ({'assignment_type_id': name} for name in ('ward', 'clinic'))

    def rule(scope):
        return {'scope': scope, 'rule': {'metric': 'duties', 'assignment_type_ids': [], 'participation': []}}
    maximum = {'definition': rule(ward)}

    def counts_everything(scope):
        return against._counts_everything(Record(definition=rule(scope)), 'a', a, b, [(maximum, a, b, 1)])
    assert [counts_everything(ward), counts_everything(clinic)] == [True, False]


def test_each_rule_is_named_by_its_own_definition(reused):
    reused(solver_provenance)

    def name(data, maximum):
        return solver_provenance.policy_name(Record(id='rule', revision=1, name='Synthetic', definition={
            'rule': {'kind': 'max_duties', 'maximum': maximum}}), data=data)
    shared = {'_policy_name_static': {}}
    first, second = name(shared, 3), name(shared, 1)
    assert first != second
    assert second == name({'_policy_name_static': {}}, 1)

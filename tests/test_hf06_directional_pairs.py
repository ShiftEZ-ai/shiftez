from datetime import datetime, timezone

from packages.domain import validation
from packages.contracts.schemas import Conditions


def row(sid, service):
    shift = {'id': sid, 'assignment_type_id': 'type', 'service_ids': [service]}
    return shift, {'overtime': False}, datetime(2026, 1, 1, tzinfo=timezone.utc), datetime(2026, 1, 1, 16, tzinfo=timezone.utc)


def policy(**rule):
    return {'status': 'active', 'department_id': 'dept', 'definition': {
        'scope': {'service_ids': ['service-a', 'service-b']},
        'rule': {'kind': 'min_rest', 'hours': 11, **rule},
    }}


def test_directional_match_defaults_to_any_target_and_is_not_reversed(monkeypatch):
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: (
        not scope or shift['service_ids'][0] in {c.values[0] for c in Conditions.model_validate(scope['conditions']).conditions}))
    data = {'organisation': {'timezone': 'UTC'}}
    previous, nxt = row('from', 'service-a'), row('to', 'service-c')
    assert validation.pair_matches(data, policy(from_where={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['service-a']}]}), 'person', previous, nxt)
    assert not validation.pair_matches(data, policy(from_where={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['service-a']} ]}), 'person', nxt, previous)


def test_directional_match_can_narrow_target_scope(monkeypatch):
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: (
        shift['service_ids'][0] in {c.values[0] for c in Conditions.model_validate(scope['conditions']).conditions}))
    target = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['service-a']}]}
    data = {'organisation': {'timezone': 'UTC'}}
    previous, service_c = row('from', 'service-a'), row('to-c', 'service-c')
    service_a = row('to-a', 'service-a')
    assert not validation.pair_matches(data, policy(from_where=target, to_where=target), 'person', previous, service_c)
    assert validation.pair_matches(data, policy(from_where=target, to_where=target), 'person', previous, service_a)

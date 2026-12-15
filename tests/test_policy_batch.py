import pytest
from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import policies
from packages.contracts.schemas import Command


def test_batch_impact_is_on_demand_and_activation_preserves_publications(h, monkeypatch):
    def propose(maximum):
        p = h.command('coordinator', 'policy.create', {'name': 'Batch limit', 'owner': 'QA',
            'source': 'Synthetic batch test', 'starts_on': '2020-01-01',
            'definition': {'rule': {'kind': 'max_duties', 'maximum': maximum, 'window': 'day'}}})['record']
        return Command(kind='policy.activate', target_id=p['id'], expected_revision=p['revision'],
                       payload={'reason': 'Independent test approval'})
    w = h.shift(h.workspace())['workspace']
    w = h.shift(w, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00')['workspace']
    h.publish(w)
    # The optional preview checks the draft. The published rota keeps its rules.
    h.shift(h.workspace(start='2026-10-11', end='2026-10-18'), start='2026-10-11T08:00:00+02:00', end='2026-10-11T12:00:00+02:00')
    client = h.client('approver')
    calls = []
    original = policies.evaluate
    def evaluate(data):
        calls.append(data)
        return original(data)
    monkeypatch.setattr(policies, 'evaluate', evaluate)
    commands = [propose(2), propose(3)]
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies['rota_session'])
        policies.policy_impact(db, actor, [db.get(m.Policy, c.target_id) for c in commands], details=False)
    assert len(calls) == 1  # One combined evaluation of the draft, none of the published rota.
    calls.clear()
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=True)
        result = policies.activate_policies(db, actor, commands)
        assert all(p['status'] == 'active' for p in result['records'])
    assert not calls
    # A stricter rule still activates: the published rota keeps the rules it was approved under.
    commands = [propose(4), propose(1)]
    with transaction(h.app.state.engine, write=True) as db:
        actor = authenticate(db, client.cookies['rota_session'], client.cookies['rota_csrf'], write=True)
        assert all(p['status'] == 'active' for p in policies.activate_policies(db, actor, commands)['records'])
    assert not calls

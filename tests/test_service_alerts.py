"""Service rules feed only bounded, department-scoped evidence to the monitor."""
from dataclasses import replace
import json
import logging
from pathlib import Path

import pytest
from sqlalchemy import select
import yaml

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import monitors
from packages.contracts import schemas as s
from .test_monitor_events import EVENTS, REASON, configure, external, post

SERVICE = Path('infra/service')
PRIVATE = 'synthetic-content-should-never-appear'


def notification(status='firing', **changes):
    alert = {
        'status': status,
        'startsAt': '2026-01-02T03:04:05.123456789Z',
        'endsAt': '0001-01-01T00:00:00Z' if status == 'firing' else '2026-01-02T04:00:00Z',
        'labels': {'alertname': 'ShiftEZApiErrors', 'service': 'shiftez', 'instance': PRIVATE},
        'annotations': {'summary': PRIVATE},
        'generatorURL': 'https://example.invalid/' + PRIVATE,
        'fingerprint': PRIVATE,
        **changes,
    }
    return {'version': '4', 'status': status, 'truncatedAlerts': 0, 'receiver': 'monitor',
            'alerts': [alert], 'externalURL': PRIVATE, 'commonLabels': {'organisation_id': PRIVATE},
            'commonAnnotations': {'note': PRIVATE}, 'groupKey': PRIVATE}


def service_rules(directory):
    return [rule for path in directory.rglob('*.rules.yml')
            for group in yaml.safe_load(path.read_text())['groups'] for rule in group['rules']]


def test_rule_catalogue_routes_to_bounded_sources_and_runbooks():
    rules = service_rules(SERVICE)
    assert len(rules) == len(monitors.SERVICE_ALERTS)
    assert {rule['alert'] for rule in rules} == monitors.SERVICE_ALERTS
    keys = set()
    for rule in rules:
        assert set(rule['labels']) == {'service', 'severity'}
        assert rule['labels']['service'] == 'shiftez'
        assert rule['labels']['severity'] in ('page', 'ticket')
        path, section = rule['annotations']['runbook'].split('#')
        assert '## ' + section.replace('-', ' ') in Path(path).read_text().lower().splitlines()
        for status, expected in [('firing', 'down'), ('resolved', 'up')]:
            body = notification(status, labels={'alertname': rule['alert'], **rule['labels']})
            payload, source, state, key = monitors.parse_payload(json.dumps(body))
            assert (source, state) == ('slo:' + rule['alert'], expected)
            assert set(payload) == {'source', 'state', 'event_id'}
            assert PRIVATE not in json.dumps(payload)
            # Concurrent alerts share a start time. Resolving one cannot close another.
            assert key not in keys
            keys.add(key)
            body['alerts'][0]['annotations'] = {}
            assert monitors.parse_payload(json.dumps(body)) == (payload, source, state, key)


def test_monitor_accepts_simultaneous_optional_alerts_and_independent_resolutions(h):
    token = configure(h)
    rules = service_rules(SERVICE / 'optional')
    assert rules
    expected = []
    with external(h) as client:
        for status, state in [('firing', 'down'), ('resolved', 'up')]:
            for rule in rules:
                body = notification(status, labels={'alertname': rule['alert'], **rule['labels']})
                assert post(client, token, body).json() == {'accepted': True, 'duplicate': False}
                expected.append(('slo:' + rule['alert'], state))
    incidents = h.get('auditor', EVENTS)['incidents']
    assert [(row['source'], row['state']) for row in incidents] == expected[::-1]
    assert PRIVATE not in json.dumps(incidents)


def test_generic_monitor_preserves_provider_truncation_metadata():
    event = {'truncatedAlerts': 0, 'source': 'synthetic', 'state': 'down'}
    parsed = monitors.parse_payload(json.dumps(event))
    assert parsed[:3] == (event, 'synthetic', 'down')
    assert monitors.parse_payload(json.dumps(event, sort_keys=True)) == parsed


def test_generic_fields_cannot_bypass_service_alert_validation():
    generic = {'source': 'synthetic', 'state': 'down'}
    for event in (
        {**generic, 'source': 'slo:ShiftEZApiErrors', 'truncatedAlerts': 0},
        {**generic, 'alerts': [], 'truncatedAlerts': 0},
        {**generic, 'alerts': [], 'version': '4'},
        {**generic, 'groupKey': PRIVATE, 'version': '4'},
        {**generic, **notification(), 'truncatedAlerts': 1},
        {**generic, **notification(), 'version': '5'},
    ):
        with pytest.raises(Problem) as error:
            monitors.parse_payload(json.dumps(event))
        assert (error.value.status, error.value.code) == (422, 'MONITOR_EVENT_INVALID')


def test_service_alert_lifecycle_deduplicates_and_discards_private_evidence(h, caplog):
    token = configure(h)
    firing = notification()
    firing['alerts'][0]['annotations']['secret'] = token
    with caplog.at_level(logging.INFO, logger='rota.api'), external(h) as client:
        assert post(client, 'wrong', firing).status_code == 403
        assert post(client, token, firing).json() == {'accepted': True, 'duplicate': False}
        assert post(client, token, notification(annotations={})).json()['duplicate'] is True
        assert post(client, token, notification('resolved')).json()['duplicate'] is False
        assert post(client, token, notification('resolved')).json()['duplicate'] is True
        assert post(client, token, notification(startsAt='2026-01-03T03:04:05Z')).json()['duplicate'] is False
    incidents = h.get('auditor', EVENTS)['incidents']
    assert [row['state'] for row in incidents] == ['down', 'up', 'down']
    assert {row['source'] for row in incidents} == {'slo:ShiftEZApiErrors'}
    with transaction(h.app.state.engine) as db:
        rows = list(db.scalars(select(m.MonitorIncident)))
        assert len(rows) == 3
        for row in rows:
            assert row.raw_payload == {'source': row.source, 'state': row.state,
                                       'event_id': row.raw_payload['event_id']}
            assert len(row.raw_payload['event_id']) == 64
    evidence = json.dumps([row.raw_payload for row in rows]) + json.dumps(incidents) + str(vars_for_logs(caplog))
    assert token not in evidence and PRIVATE not in evidence


def vars_for_logs(caplog):
    return [vars(record) for record in caplog.records]


def test_service_alert_rejects_invalid_ambiguous_and_oversized_notifications(h, caplog):
    token = configure(h)
    body = notification()
    invalid = [
        {'version': '5'}, {'alerts': []}, {'alerts': [None]}, {'alerts': body['alerts'] * 2},
        {'truncatedAlerts': 1}, {'truncatedAlerts': False}, {'status': 'resolved'},
        notification('unknown'), notification(labels={'service': 'shiftez', 'alertname': PRIVATE}),
        notification(labels={'service': 'other', 'alertname': 'ShiftEZApiErrors'}),
        notification(labels={'service': 'shiftez', 'alertname': []}), notification(labels=None),
        notification(startsAt='2026-15-01T03:04:05Z'), notification(startsAt=PRIVATE),
        notification(startsAt='2026-01-01T03:04:05'),
    ]
    with external(h) as client:
        for change in [*invalid, {'alerts': None}]:
            response = post(client, token, {**body, **change, 'source': 'generic', 'state': 'up'})
            assert response.status_code == 422
            assert PRIVATE not in response.text
        del body['alerts']
        assert post(client, token, {**body, 'source': 'generic', 'state': 'up'}).status_code == 422
        assert post(client, token, {'source': 'slo:ShiftEZApiErrors', 'state': 'up'}).status_code == 422
        oversized = notification(annotations={'value': 'x' * s.MONITOR_LIMITS['body_bytes']})
        assert post(client, token, oversized).status_code == 413
    assert PRIVATE not in str(vars_for_logs(caplog))
    assert h.get('operator', EVENTS)['incidents'] == []


def test_service_alert_routing_and_rate_limits_follow_bearer_only(h):
    token = configure(h)
    session = h.client('operator').cookies['rota_session']
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        other = m.Department(organisation_id=department.organisation_id, name='Synthetic second department')
        db.add(other)
        db.flush()
        actor = replace(authenticate(db, session), department_id=other.id)
        other_token = monitors.change_token(
            db, actor, s.MonitorTokenInput(rotate=True, reason=REASON), 'synthetic')['token']
    body = {**notification(), 'department_id': actor.department_id}
    object.__setattr__(h.settings, 'monitor_events_per_minute', 1)
    with external(h) as client:
        assert post(client, token, body).json()['duplicate'] is False
        assert post(client, token, body).status_code == 429
        assert post(client, other_token, body).json()['duplicate'] is False
        assert client.get(EVENTS).status_code == 401
    [own] = h.get('operator', EVENTS)['incidents']
    with transaction(h.app.state.engine) as db:
        [second] = monitors.incidents(db, actor, 0)['incidents']
        assert second['id'] != own['id']
        assert db.get(m.MonitorIncident, own['id']).department_id == h.seed['department_id']
        assert db.get(m.MonitorIncident, second['id']).department_id == actor.department_id

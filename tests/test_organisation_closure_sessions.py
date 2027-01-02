"""The closure archive must not read session records, even through their children."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import JSON, Column, ForeignKey, MetaData, String, Table, inspect, select
from sqlalchemy.sql import visitors

from apps.api import models as m, session_activity
from apps.api.auth import digest
from apps.api.db import transaction
from apps.api.services import jobs, organisation_closure as closure
from apps.api.services.export_projection import UnsafePushOutbox, project_push_outbox
from packages.contracts import tenancy

from .test_organisation_closure import _allow_retained, cleared, writers_ready  # noqa: F401


@pytest.mark.parametrize('activity', [m.SessionActivity, session_activity.local], ids=['regular', 'attached'])
def test_snapshot_skips_session_reads_but_scope_keeps_logical_and_cascade_keys(monkeypatch, activity):
    child = Table('synthetic_children', MetaData(),
                  Column('owner_id', String, ForeignKey(m.Session.id, ondelete='CASCADE'), primary_key=True),
                  Column('item', String, primary_key=True))
    monkeypatch.setitem(tenancy.TABLES, child.name, tenancy.Table(tenancy.via('owner_id', 'sessions')))
    tables = [m.Department.__table__, m.Session.__table__, m.SessionActivity, child,
              m.PushInstallation.__table__, m.PushSubscriptionVersion.__table__, m.PushEnrollment.__table__,
              m.PushDelivery.__table__, m.PushAttempt.__table__, m.PushTransportLease.__table__, m.Outbox.__table__]
    monkeypatch.setattr(m.Base, 'metadata', SimpleNamespace(tables={t.name: t for t in tables}))
    resolve = Mock(return_value=activity)
    monkeypatch.setattr(session_activity, 'table', resolve)
    rows = {
        'departments': {'id': 'dept'},
        'sessions': {'id': 'login', 'department_id': 'dept', 'device_label': 'private device'},
        'session_activity': {'session_id': 'login', 'policy_revision': 17},
        child.name: {'owner_id': 'login', 'item': 'private item'},
        'push_installations': {'id': 'install', 'department_id': 'dept', 'session_id': 'login'},
        'push_subscription_versions': {'id': 'subscription', 'installation_id': 'install'},
        'push_enrollments': {'id': 'enrolled', 'department_id': 'dept', 'installation_id': 'install'},
        'push_deliveries': {'id': 'delivery', 'department_id': 'dept', 'subscription_id': 'subscription'},
        'push_attempts': {'id': 'attempt', 'delivery_id': 'delivery'},
        'push_transport_leases': {'outbox_id': 'message', 'owner': 'owner'},
        'outbox': {'id': 'message', 'kind': 'publication', 'event_key': 'publication:one'},
    }
    reads = []

    def execute(query):
        table, = query.get_final_froms()
        reads.extend(node for node in visitors.iterate(query) if isinstance(node, Table))
        row = rows[table.name]
        return SimpleNamespace(mappings=lambda: [row], all=lambda: [tuple(row[c.name] for c in query.selected_columns)])

    db = Mock()
    db.execute.side_effect = execute
    org = 'synthetic'
    payload, encoded = closure._snapshot(db, org, datetime(2026, 1, 1, tzinfo=UTC))
    assert {t.name for t in reads} == {'departments', 'outbox'}
    resolve.assert_not_called()
    db.connection.assert_not_called()
    assert json.loads(encoded) == payload
    assert payload['tables'] == {name: [rows[name]] for name in ('departments', 'outbox')}
    assert payload['inventory'] == [{'table': name, 'rows': 1} for name in ('departments', 'outbox')]
    assert closure._scope(db, org) == {
        'departments': {('dept',)}, 'sessions': {('login',)}, 'session_activity': {('login',)},
        child.name: {('login', 'private item')},
        'push_installations': {('install',)}, 'push_subscription_versions': {('subscription',)},
        'push_enrollments': {('enrolled',)}, 'push_deliveries': {('delivery',)}, 'push_attempts': {('attempt',)},
        'push_transport_leases': {('message',)}, 'outbox': {('message',)},
    }
    resolve.assert_called_once_with(db.connection.return_value)
    assert activity in reads


def _outbox_snapshot(monkeypatch, rows):
    tables = [m.Department.__table__, m.Outbox.__table__]
    monkeypatch.setattr(m.Base, 'metadata', SimpleNamespace(tables={t.name: t for t in tables}))

    def execute(query):
        return SimpleNamespace(mappings=lambda: rows if query.get_final_froms() == [m.Outbox.__table__] else [])

    return closure._snapshot(SimpleNamespace(execute=execute), 'org', datetime(2026, 1, 1, tzinfo=UTC))


def test_export_projects_only_push_transport_fields_in_every_state(monkeypatch):
    parent = dict(id='parent', kind='publication', event_key='publication:shift', state='sent',
                  payload={'session_id': 'shift'}, last_error='preserved')
    children = [dict(id=key, kind=kind, event_key=event, state=state,
                     payload={'subscription_id': 'private'}, last_error='stale-private')
                for key, kind, event, state in (
                    ('one', 'push', 'push:note:private', 'sent'),
                    ('two', 'push', 'push-test:private', 'queued'),
                    ('three', 'push_test', 'push_test:private', 'failed'),
                    ('four', 'push', 'legacy-private', 'superseded'))]
    rows = [parent, *children]
    original = json.dumps(rows)
    payload, encoded = _outbox_snapshot(monkeypatch, rows)
    assert b'private' not in encoded
    expected = [dict(row, event_key='export-push:' + row['id'], payload={}, last_error=None) for row in children]
    assert payload['tables']['outbox'] == [parent, *expected]
    assert _outbox_snapshot(monkeypatch, payload['tables']['outbox'])[1] == encoded
    assert json.dumps(rows) == original


@pytest.mark.parametrize('key', ['export-push:private', 'push:note:private', 'push-test:private',
                                 ' Push_Test:private', 'push :private', 'push:', 'push:private', None])
def test_ambiguous_non_push_outbox_refuses_export_without_echoing_values(monkeypatch, key):
    row = dict(id='private', kind='publication', event_key=key)
    with pytest.raises(UnsafePushOutbox, match='^Unsafe push outbox record$'):
        _outbox_snapshot(monkeypatch, [row])


@pytest.mark.parametrize('field', ['id', 'kind', 'event_key'])
def test_outbox_import_projection_rejects_incomplete_rows(field):
    row = dict(id='message', kind='push', event_key='push-test:private')
    del row[field]
    with pytest.raises(UnsafePushOutbox, match='^Unsafe push outbox record$'):
        project_push_outbox(row)


def test_mixed_ownership_exports_through_independent_parent_only(monkeypatch):
    mixed = Table('synthetic_mixed', MetaData(), Column('id', String, primary_key=True),
                  Column('login_id', String, ForeignKey(m.Session.id)),
                  Column('department_id', String, ForeignKey(m.Department.id)), Column('data', JSON))
    owner = tenancy.Owner('organisation', parents=(('login_id', 'sessions'), ('department_id', 'departments')))
    monkeypatch.setitem(tenancy.TABLES, mixed.name, tenancy.Table(owner, 'data', secret_columns=('login_id',)))
    tables = [m.Department.__table__, m.Session.__table__, mixed]
    monkeypatch.setattr(m.Base, 'metadata', SimpleNamespace(tables={t.name: t for t in tables}))
    row = {'id': 'schedule', 'department_id': 'dept', 'data': {'session_id': 'shift'}}
    paths = []

    def execute(query):
        table, = query.get_final_froms()
        if table is mixed:
            paths.append({node.name for node in visitors.iterate(query) if isinstance(node, Table)})
            assert 'login_id' not in query.selected_columns
            return SimpleNamespace(mappings=lambda: [row], all=lambda: [('schedule',)])
        return SimpleNamespace(mappings=lambda: [], all=lambda: [])

    db = SimpleNamespace(execute=execute)
    payload, _ = closure._snapshot(db, 'org', datetime(2026, 1, 1, tzinfo=UTC))
    assert payload['tables'] == {mixed.name: [row]}
    assert paths == [{mixed.name, 'departments'}]
    assert closure._scope(db, 'org') == {mixed.name: {('schedule',)}}
    assert paths[-1] == {mixed.name, 'departments', 'sessions'}


def _consumers(session_id, identity_id):
    return [{'token_hash': digest(f'consumer-{released}-{session_id}'), 'identity_id': identity_id,
             'session_id': session_id, 'released': released} for released in (False, True)]


def test_job_export_omits_whole_consumer_list_only_from_frozen_inputs(monkeypatch):
    tables = [m.Department.__table__, m.Job.__table__]
    monkeypatch.setattr(m.Base, 'metadata', SimpleNamespace(tables={t.name: t for t in tables}))
    key = jobs._FILL_OPTIONS_CONSUMERS
    schedule = {'sessions': [{'session_id': 'shift'}], 'fingerprint': 'original'}
    result = {'session_id': 'shift', key: 'unrelated result field'}
    row = {'id': 'job', 'input_snapshot': {**schedule, key: _consumers('login', 'consumer')}, 'result': result}
    source = json.dumps(row)

    def execute(query):
        return SimpleNamespace(mappings=lambda: [row] if query.get_final_froms() == [m.Job.__table__] else [])

    payload, encoded = closure._snapshot(SimpleNamespace(execute=execute), 'org', datetime(2026, 1, 1, tzinfo=UTC))
    assert json.loads(encoded) == payload
    assert payload['tables'] == {'jobs': [{'id': 'job', 'input_snapshot': schedule, 'result': result}]}
    assert json.dumps(row) == source


def _push_history(db, install, subscription, shift_id, expiry):
    department = install.department_id
    parent = m.Outbox(department_id=department, kind='publication', event_key='publication:' + shift_id,
                      state='sent', payload={'session_id': shift_id})
    enrollment = m.PushEnrollment(department_id=department, installation_id=install.id)
    db.add_all([parent, enrollment])
    db.flush()
    note = m.Notification(outbox_id=parent.id, identity_id=install.identity_id, title='Schedule', message='Updated')
    db.add(note)
    db.flush()
    sent = m.Outbox(department_id=department, kind='push', event_key=f'push:{note.id}:{subscription.id}',
                    state='sent', attempts=1, payload={'installation_id': install.id}, last_error=subscription.id)
    queued = m.Outbox(department_id=department, kind='push', event_key='push-test:' + m.uid(), payload={})
    db.add_all([sent, queued])
    db.flush()
    common = dict(department_id=department, identity_id=install.identity_id, subscription_id=subscription.id,
                  detail_cap='generic', expires_at=expiry)
    delivery = m.PushDelivery(**common, outbox_id=sent.id, source_outbox_id=parent.id, notification_id=note.id,
                              event_id='publication', service_status=201)
    test = m.PushDelivery(**common, outbox_id=queued.id, source_outbox_id=queued.id, event_id='test')
    db.add_all([delivery, test])
    db.flush()
    attempt = m.PushAttempt(delivery_id=delivery.id, attempt=1, duration_ms=15, status=201, outcome='accepted')
    lease = m.PushTransportLease(outbox_id=queued.id, owner=m.uid(), generation=1, until=expiry)
    db.add_all([attempt, lease])
    db.flush()
    return parent, note, sent, queued, enrollment, delivery, test, attempt, lease


def _sources(db, ids, job_id, history):
    sessions = m.Session.__table__
    activity = session_activity.table(db.connection())
    keys = {}
    for row in history:
        keys.setdefault(row.__table__, []).append(inspect(row).identity[0])
    records = {}
    for table, values in keys.items():
        key, = table.primary_key
        records[table.name] = db.execute(select(table).where(key.in_(values)).order_by(key)).all()
        assert len(records[table.name]) == len(values)
    return (db.execute(select(sessions).where(sessions.c.id.in_(ids)).order_by(sessions.c.id)).all(),
            db.execute(select(activity).where(activity.c.session_id.in_(ids)).order_by(activity.c.session_id)).all(),
            db.execute(select(m.Job.__table__).where(m.Job.id == job_id)).one(), records)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_closure_download_and_retained_bytes_omit_sessions(h, branding_editor, writers_ready):
    workspace = h.workspace()
    client = h.client('admin')
    path = '/api/organisation/closure'
    client.post(path, json={'confirmation': True, 'reason': 'Synthetic archive test'}).raise_for_status()
    engine, org = h.app.state.engine, h.seed['organisation_id']
    own_id, other_id = m.uid(), m.uid()
    shift_id = m.uid()
    schedule = {'fill_options': {'workspace_id': workspace['id'], 'shift_id': shift_id,
                                 'expected_revision': workspace['revision']},
                'sessions': [{'session_id': shift_id}], 'fingerprint': 'synthetic-input'}
    identity = h.seed['identities']['staff']
    consumers = _consumers(own_id, identity)
    snapshot = {**schedule, jobs._FILL_OPTIONS_CONSUMERS: consumers}
    with transaction(engine, write=True) as db:
        neighbour = m.Organisation(name='Synthetic neighbour')
        db.add(neighbour)
        db.flush()
        other = m.Department(organisation_id=neighbour.id, name='Neighbour department')
        db.add(other)
        db.flush()
        active = m.now() - timedelta(minutes=1)
        expiry = active + timedelta(hours=2)
        for key, department in [(own_id, h.seed['department_id']), (other_id, other.id)]:
            db.add(m.Session(id=key, department_id=department, identity_id=h.seed['identities']['staff'],
                             token_hash=digest('token-' + key), csrf_hash=digest('csrf-' + key),
                             auth_method='oidc', oidc_id_token='synthetic-id-token-' + key, remember_me=True,
                             last_active_at=active, expires_at=expiry, device_label='Device ' + key,
                             network_label='Network ' + key[:12]))
            db.flush()
            session_activity.publish(db.connection(), key, 17, active, expiry)
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'], requested_by=identity,
                    kind='fill_options', input_fingerprint=schedule['fingerprint'], input_snapshot=snapshot)
        install = m.PushInstallation(identity_id=identity, department_id=h.seed['department_id'],
                                     installation_hint=m.uid(), session_id=own_id)
        db.add_all([job, install])
        db.flush()
        subscription = m.PushSubscriptionVersion(
            installation_id=install.id, endpoint_digest=digest(install.id), endpoint_ciphertext='synthetic endpoint',
            p256dh_ciphertext='synthetic key', auth_ciphertext='synthetic auth')
        db.add(subscription)
        db.flush()
        history = _push_history(db, install, subscription, shift_id, expiry)

    parent, note, sent, queued, enrollment, delivery, test, attempt, lease = history
    sources = ([own_id, other_id], job.id, [install, subscription, *history])
    with transaction(engine) as db:
        before = _sources(db, *sources)
        assert all(len(rows) == 2 for rows in before[:2])
        assert before[2].input_snapshot == snapshot
        assert before[3]['push_installations'][0].session_id == own_id
        assert before[3]['push_subscription_versions'][0].installation_id == install.id
        owned = closure._scope(db, org)
        for row in (job, install, subscription, *history):
            assert inspect(row).identity in owned[row.__tablename__]
        for name in ('sessions', 'session_activity'):
            assert (own_id,) in owned[name] and (other_id,) not in owned[name]

    response = client.post(path + '/export')
    response.raise_for_status()
    assert 'no-store' in response.headers['cache-control']
    payload = response.json()
    assert payload['organisation_id'] == org
    tables = payload['tables']
    assert h.seed['department_id'] in {row['id'] for row in tables['departments']}
    assert h.seed['people'][0] in {row['id'] for row in tables['people']}
    assert {'sessions', 'session_activity', 'push_installations', 'push_subscription_versions', 'push_enrollments',
            'push_deliveries', 'push_attempts', 'push_transport_leases'}.isdisjoint(tables)
    events = {row['id']: row for row in tables['outbox']}
    assert events[parent.id]['event_key'] == parent.event_key
    assert events[parent.id]['payload'] == parent.payload
    assert (note.id, parent.id) in {(row['id'], row['outbox_id']) for row in tables['notifications']}
    for child in (sent, queued):
        event = events[child.id]
        assert event['event_key'] == 'export-push:' + child.id
        assert event['kind'] == 'push' and event['state'] == child.state
        assert event['payload'] == {} and event['last_error'] is None
    exported, = [row for row in tables['jobs'] if row['id'] == job.id]
    assert exported['input_snapshot'] == schedule
    assert exported['kind'] == job.kind and exported['requested_by'] == identity
    assert payload['inventory'] == [{'table': name, 'rows': len(tables[name])} for name in sorted(tables)]
    for marker in (other.id, neighbour.id, other.name, own_id, other_id, 'synthetic-id-token-',
                   jobs._FILL_OPTIONS_CONSUMERS, *(c['token_hash'] for c in consumers),
                   install.id, install.installation_hint, subscription.id, subscription.endpoint_digest,
                   enrollment.id, delivery.id, test.id, attempt.id, lease.owner, sent.event_key, queued.event_key,
                   subscription.endpoint_ciphertext, subscription.p256dh_ciphertext, subscription.auth_ciphertext,
                   'Network ' + own_id[:12], digest('token-' + own_id), digest('csrf-' + own_id)):
        assert marker.encode() not in response.content
    with transaction(engine) as db:
        retained = db.scalars(select(m.OrganisationClosure).filter_by(organisation_id=org)).one()
        assert retained.export_artifact == response.content
        assert retained.export_sha256 == hashlib.sha256(response.content).hexdigest()
        assert _sources(db, *sources) == before
        assert db.get(m.Department, other.id).name == other.name
        assert db.scalar(select(m.OrganisationClosure).filter_by(organisation_id=neighbour.id)) is None


def test_ambiguous_key_prevents_export_replacement_and_purge(h, branding_editor, cleared, monkeypatch):
    client = h.client('admin')
    path = '/api/organisation/closure'
    client.post(path, json={'confirmation': True, 'reason': 'Synthetic archive test'}).raise_for_status()
    original = client.post(path + '/export')
    original.raise_for_status()
    engine, org = h.app.state.engine, h.seed['organisation_id']
    marker = m.uid()
    query = select(m.OrganisationClosure).filter_by(organisation_id=org)
    with transaction(engine, write=True) as db:
        db.add(m.Outbox(department_id=h.seed['department_id'], kind='publication',
                        event_key='export-push:' + marker, payload={}))
        db.scalar(query).purge_at = m.now() - timedelta(seconds=1)

    _allow_retained(monkeypatch)
    refused = client.post(path + '/export')
    assert refused.status_code == 409 and refused.json()['error']['code'] == 'CLOSURE_EXPORT_UNSAFE'
    assert marker not in refused.text
    assert not closure.purge_one(engine, organisation_id=org)
    with transaction(engine) as db:
        row = db.scalar(query)
        assert row.state == 'blocked' and row.export_artifact == original.content
        assert db.get(m.Organisation, org).closed_at is None
        events = db.scalars(select(m.OrganisationClosureEvent.detail).filter_by(organisation_id=org, action='blocked'))
        assert events.one() == {'reason': 'verified_export_stale'}

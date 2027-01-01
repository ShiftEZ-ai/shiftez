"""The closure archive must not read session records, even through their children."""
import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import JSON, Column, ForeignKey, MetaData, String, Table, select
from sqlalchemy.sql import visitors

from apps.api import models as m, session_activity
from apps.api.auth import digest
from apps.api.db import transaction
from apps.api.services import organisation_closure as closure
from packages.contracts import tenancy

from .test_organisation_closure import writers_ready  # noqa: F401


@pytest.mark.parametrize('activity', [m.SessionActivity, session_activity.local], ids=['regular', 'attached'])
def test_snapshot_skips_session_reads_but_scope_keeps_logical_and_cascade_keys(monkeypatch, activity):
    child = Table('synthetic_children', MetaData(),
                  Column('owner_id', String, ForeignKey(m.Session.id, ondelete='CASCADE'), primary_key=True),
                  Column('item', String, primary_key=True))
    monkeypatch.setitem(tenancy.TABLES, child.name, tenancy.Table(tenancy.via('owner_id', 'sessions')))
    tables = [m.Department.__table__, m.Session.__table__, m.SessionActivity, child]
    monkeypatch.setattr(m.Base, 'metadata', SimpleNamespace(tables={t.name: t for t in tables}))
    resolve = Mock(return_value=activity)
    monkeypatch.setattr(session_activity, 'table', resolve)
    rows = {
        'departments': {'id': 'dept'},
        'sessions': {'id': 'login', 'department_id': 'dept', 'device_label': 'private device'},
        'session_activity': {'session_id': 'login', 'policy_revision': 17},
        child.name: {'owner_id': 'login', 'item': 'private item'},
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
    assert {t.name for t in reads} == {'departments'}
    resolve.assert_not_called()
    db.connection.assert_not_called()
    assert json.loads(encoded) == payload
    assert payload['tables'] == {'departments': [rows['departments']]}
    assert payload['inventory'] == [{'table': 'departments', 'rows': 1}]
    assert closure._scope(db, org) == {
        'departments': {('dept',)}, 'sessions': {('login',)}, 'session_activity': {('login',)},
        child.name: {('login', 'private item')},
    }
    resolve.assert_called_once_with(db.connection.return_value)
    assert activity in reads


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


def _sources(db, ids):
    sessions = m.Session.__table__
    activity = session_activity.table(db.connection())
    return (db.execute(select(sessions).where(sessions.c.id.in_(ids)).order_by(sessions.c.id)).all(),
            db.execute(select(activity).where(activity.c.session_id.in_(ids)).order_by(activity.c.session_id)).all())


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_closure_download_and_retained_bytes_omit_sessions(h, branding_editor, writers_ready):
    client = h.client('admin')
    path = '/api/organisation/closure'
    client.post(path, json={'confirmation': True, 'reason': 'Synthetic archive test'}).raise_for_status()
    engine, org = h.app.state.engine, h.seed['organisation_id']
    own_id, other_id = m.uid(), m.uid()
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

    with transaction(engine) as db:
        before = _sources(db, [own_id, other_id])
        assert all(len(rows) == 2 for rows in before)
        owned = closure._scope(db, org)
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
    assert {'sessions', 'session_activity'}.isdisjoint(tables)
    assert payload['inventory'] == [{'table': name, 'rows': len(tables[name])} for name in sorted(tables)]
    for marker in (other.id, neighbour.id, other.name, own_id, other_id, 'synthetic-id-token-',
                   'Network ' + own_id[:12], digest('token-' + own_id), digest('csrf-' + own_id)):
        assert marker.encode() not in response.content
    with transaction(engine) as db:
        retained = db.scalars(select(m.OrganisationClosure).filter_by(organisation_id=org)).one()
        assert retained.export_artifact == response.content
        assert retained.export_sha256 == hashlib.sha256(response.content).hexdigest()
        assert _sources(db, [own_id, other_id]) == before
        assert db.get(m.Department, other.id).name == other.name
        assert db.scalar(select(m.OrganisationClosure).filter_by(organisation_id=neighbour.id)) is None

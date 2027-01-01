"""Golden clinic, seed zero. Each workflow starts on its own copy of the same open rota."""
import gzip
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.issues import stored_findings
from apps.api.snapshots import publication_snapshot
from packages.domain.time import aware
from scripts.golden_department import day
from tests.clock_support import freeze_clock
from tests.conftest import sqlite_harness
from tests.synthetic_departments import seed_synthetic
from tests.test_backend_scale import measure
from tests.test_shift_update_currency import edit_payload
from tests.unit_seed import seed_sqlite_scenario

pytestmark = pytest.mark.wall_benchmark


@pytest.fixture(scope='module', params=['s', 'm', 'l'])
def clinic(request, tmp_path_factory, database_template):
    def build(h):
        department = seed_synthetic(h, request.param, 'clinic', seed=0)
        data = department.snapshot()
        sessions = department.sessions(data)
        assert len(sessions) == len(data['focus_ids']) == department.spec['session_count']
        staff = {department.ids[k] for k in department.spec['people']}
        assert set(data['people']) == staff | set(h.seed['people'])
        assert {department.ids[k] for k in department.spec['expect']['bindings']} <= {
            rule['id'] for rule in data['policies']}
        return department.receipt['workspace'], department.ids, sessions, data

    return seed_sqlite_scenario(tmp_path_factory.mktemp('clinic'), database_template, build)


@pytest.fixture
def rota(clinic, tmp_path, monkeypatch, record_property):
    template, (workspace, ids, sessions, data) = clinic
    for key in ('people', 'policies'):
        record_property(key, len(data[key]))
    record_property('sessions', len(sessions))
    # Match the original clinic timings even on disposable runners.
    monkeypatch.setenv('ROTA_SQLITE_SYNCHRONOUS', 'NORMAL')
    for h in sqlite_harness(tmp_path, template):
        freeze_clock(monkeypatch)
        h.client('coordinator')
        yield h, workspace, ids, sessions, data


def request(h, record, name, method, path, **kwargs):
    client = h.client('coordinator')
    response, metrics = measure(h, name, lambda: client.request(method, path, **kwargs))
    assert response.status_code == 200
    for key in ('wall_seconds', 'cpu_seconds'):
        record(f'{name}_{key}', metrics[key])
    statements = sum(metrics['sql'].values())
    assert statements > 0
    record(f'{name}_sql', statements)
    record(f'{name}_bytes', len(response.content))
    record(f'{name}_gzip_bytes', len(gzip.compress(response.content, mtime=0)))
    return response.json()


def read_twice(h, record, method, path, **kwargs):
    first, warm = [request(h, record, name, method, path, **kwargs) for name in ('first', 'warm')]
    # Rule map reports its own elapsed time on every recomputation.
    first.pop('elapsed_ms', None)
    warm.pop('elapsed_ms', None)
    if first != warm:
        pytest.fail('Repeated read changed the response')
    return first


def test_readiness(rota, record_property):
    h, workspace, _, _, data = rota
    result = read_twice(h, record_property, 'POST', f"/api/workspaces/{workspace['id']}/readiness",
                        json={'expected_fingerprint': data['fingerprint']})
    assert result['fingerprint'] == data['fingerprint'] and result['candidate_pool_scanned']
    assert set(result['session_ids']) == set(data['focus_ids'])


def test_compact_schedule(rota, record_property):
    h, workspace, _, _, data = rota
    result = read_twice(h, record_property, 'GET', f"/api/workspaces/{workspace['id']}?view=schedule&wire=compact")
    assert result['_shift_wire']['field'] == 'shifts'
    assert {s['id'] for s in result['shifts']} == set(data['focus_ids'])


def test_rule_map(rota, record_property):
    h, workspace, _, _, data = rota
    result = read_twice(h, record_property, 'GET', f"/api/workspaces/{workspace['id']}/rule-map")
    assert set(result['shifts']) == set(data['focus_ids'])
    assert any(rule['sessions'] for rule in result['rules'])


@pytest.mark.parametrize('action', ['fill-options', 'why'])
def test_planner(rota, record_property, action):
    h, workspace, _, sessions, data = rota
    shift = sessions['clinic-0-mid', day(0)]
    assert not shift['participants']
    scope = {'shift_id': shift['id']} if action == 'fill-options' else {'shift_ids': [shift['id']]}
    result = read_twice(h, record_property, 'POST', f'/api/planner/{action}', json={
        'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], **scope})
    assert result['workspace_revision'] == workspace['revision']
    if action == 'fill-options':
        rows = result['candidates']
        assert result['shift_id'] == shift['id'] and any(r['status'] == 'ok' for r in rows)
    else:
        session, = result['sessions']
        rows = session['rows']
        assert session['shift_id'] == shift['id'] and any(r['group'] == 'free' for r in rows)
    assert {r['person_id'] for r in rows} == set(data['people'])


def test_replace_preview(rota, record_property):
    h, workspace, ids, sessions, _ = rota
    # The clinic opens unstaffed. Create 50 actual leave conflicts, then use
    # the check's own keys so a preview of unassigned gaps cannot look fast.
    duties = [row for (series, _), row in sorted(sessions.items())
              if series.startswith('daily-') or series == 'clinic-0-mid'][:50]
    person = ids['p001']
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Assignment(shift_id=s['id'], person_id=person, start=aware(s['start']), end=aware(s['end']))
                   for s in duties)
        db.add(m.Availability(person_id=person, department_id=h.seed['department_id'], kind='recorded_leave',
                              start=min(aware(s['start']) for s in duties), end=max(aware(s['end']) for s in duties),
                              private_reason='Synthetic leave', recorded_by=h.seed['identities']['coordinator']))
    h.command('coordinator', 'workspace.validate', {'reason': 'Check synthetic leave conflicts'},
              target=workspace['id'], revision=workspace['revision'], hydrate_validation=False)
    with transaction(h.app.state.engine) as db:
        findings = stored_findings(db.get(m.Workspace, workspace['id']))
    keys = [k for k, f in findings.items() if f['code'] == 'UNAVAILABLE' and f['person_id'] == person]
    assert len(keys) == len(duties) == 50
    result = read_twice(h, record_property, 'POST', '/api/planner/issues/replace-preview', json={
        'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], 'keys': keys})
    assert {row['shift_id'] for row in result['plan']} == {s['id'] for s in duties}
    assert result['replaceable'] == sum(bool(row['replacement_id']) for row in result['plan']) > 0
    record_property('replacements', result['replaceable'])


def issued_rota(h, workspace, data):
    # Preserve the unfilled workload without running a second solver. Only
    # the publication fixture is synthetic. The change uses the command API.
    with transaction(h.app.state.engine, write=True) as db:
        w = db.get(m.Workspace, workspace['id'])
        w.status = 'published'
        pub = m.Publication(workspace_id=w.id, department_id=w.department_id, sequence=1,
                            starts_on=w.starts_on, ends_on=w.ends_on, published_by=w.created_by,
                            snapshot=publication_snapshot(db, w, w.validation, data=data), validation=w.validation,
                            fingerprint=w.validation['fingerprint'])
        db.add(pub)
        db.flush()
        return pub.id


@pytest.mark.parametrize('kind', ['shift.update', 'publication.change'])
def test_assign(rota, record_property, kind):
    h, workspace, ids, sessions, data = rota
    published = kind == 'publication.change'
    target = issued_rota(h, workspace, data) if published else None
    revision = None if published else workspace['revision']
    for offset, phase in enumerate(('first', 'next')):
        shift = sessions['daily-response-am', day(offset)]
        assert not shift['participants']
        person = ids['p001']
        body = {'kind': kind, 'target_id': target, 'expected_revision': revision}
        if published:
            body['payload'] = {'kind': 'add', 'shift_id': shift['id'], 'person_id': person,
                               'reason': 'Cover an open duty'}
        else:
            body['expected_fingerprint'] = data['fingerprint']
            body['payload'] = edit_payload(workspace, shift, participants=[
                {'person_id': person, 'start': shift['start'], 'end': shift['end']}])
        result = request(h, record_property, phase, 'POST', '/api/commands',
                         headers={'Idempotency-Key': str(uuid4())}, json=body)
        saved = result['workspace']
        if revision is not None:
            assert saved['revision'] == revision + 1
        revision = saved['revision']
        data = h.snapshot(saved)
        edited, = [row for row in data['shifts'] if row['workspace_id'] == saved['id']
                   and row['series_id'] == shift['series_id'] and row['start'] == shift['start']]
        assert [p['person_id'] for p in edited['participants']] == [person]
        if published:
            assert saved['id'] != workspace['id'] and result['change']['kind'] == 'add'

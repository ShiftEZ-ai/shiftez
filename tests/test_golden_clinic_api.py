"""Golden clinic, seed zero. Each workflow starts on its own copy of the same open rota."""
import gzip
from uuid import uuid4

import pytest
from sqlalchemy import select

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
from tests.test_be18_command_latency import worker_up
from tests.test_draft_edit_scale import same_check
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
    # TestClient counts raw body chunks even on streams without Content-Length.
    encoding = response.headers.get('content-encoding', 'identity').lower()
    assert encoding in ('gzip', 'identity')
    record(f'{name}_encoded_body_bytes', response.num_bytes_downloaded)
    record(f'{name}_gzip_responses', int(encoding == 'gzip'))
    record(f'{name}_identity_responses', int(encoding == 'identity'))
    # Keep the historical series for decoded JSON and its level-9 recompression.
    record(f'{name}_bytes', len(response.content))
    recompressed = gzip.compress(response.content, compresslevel=9, mtime=0)
    record(f'{name}_gzip_bytes', len(recompressed))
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
    first = sessions['clinic-0-mid', day(0)]
    other = sessions['clinic-0-mid', day(1)]
    assert first['id'] != other['id']
    path = f'/api/planner/{action}'

    def payload(shift):
        assert not shift['participants'] and not shift.get('closed') and not shift.get('cancelled')
        scope = {'shift_id': shift['id']} if action == 'fill-options' else {'shift_ids': [shift['id']]}
        return {'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], **scope}

    result = read_twice(h, record_property, 'POST', path, json=payload(first))
    check_planner_result(result, action, workspace, first, data)
    result = request(h, record_property, 'different_duty', 'POST', path, json=payload(other))
    check_planner_result(result, action, workspace, other, data)
    if action == 'fill-options':
        assign_from_fill(h, record_property, workspace, other, result)


def check_planner_result(result, action, workspace, shift, data):
    assert result['workspace_id'] == workspace['id']
    assert result['workspace_revision'] == workspace['revision']
    if action == 'fill-options':
        assert not result['provisional_page']
        rows = result['candidates']
        assert result['shift_id'] == shift['id'] and any(r['status'] == 'ok' for r in rows)
    else:
        session, = result['sessions']
        rows = session['rows']
        assert session['shift_id'] == shift['id'] and any(r['group'] == 'free' for r in rows)
    assert {r['person_id'] for r in rows} == set(data['people'])


def assign_from_fill(h, record, workspace, shift, options):
    # Advertise a worker only for this save. Measure through commit and queueing, excluding worker execution.
    worker_up(h)
    person = next(row['person_id'] for row in options['candidates'] if row['status'] == 'ok')
    slot = options['slot']
    stamp = options['assignment_stamp']
    assert stamp
    saved = request(h, record, 'assign_from_fill', 'POST', '/api/commands',
                    headers={'Idempotency-Key': str(uuid4())}, json={
                        'kind': 'shift.update', 'expected_revision': options['workspace_revision'],
                        'expected_fingerprint': stamp,
                        'payload': edit_payload(workspace, shift, participants=[{**slot, 'person_id': person}])})
    assert saved['shift_id'] == shift['id'] and saved['workspace']['id'] == workspace['id']
    assert saved['workspace']['revision'] == workspace['revision'] + 1
    assert saved['validation']['scope'] == 'command_changes' and saved['validation']['stale_since']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, workspace['id']).revision == saved['workspace']['revision']
        row = db.scalars(select(m.Assignment).where(m.Assignment.shift_id == shift['id'])).one()
        assert row.person_id == person
        assert (aware(row.start), aware(row.end)) == (aware(slot['start']), aware(slot['end']))
        job = db.scalars(select(m.Job).where(
            m.Job.workspace_id == workspace['id'], m.Job.kind == 'validation', m.Job.status == 'queued')).one()
        assert job.input_snapshot['validation_basis'] == 'current'
        assert job.input_snapshot['workspace']['revision'] == saved['workspace']['revision']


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
        draft = db.get(m.Workspace, workspace['id'])
        findings = stored_findings(draft)
        before_check = draft.validation
        before = clinic_assignments(db, workspace['id'])
    keys = [k for k, f in findings.items() if f['code'] == 'UNAVAILABLE' and f['person_id'] == person]
    assert len(keys) == len(duties) == 50
    result = read_twice(h, record_property, 'POST', '/api/planner/issues/replace-preview', json={
        'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], 'keys': keys})
    assert {row['shift_id'] for row in result['plan']} == {s['id'] for s in duties}
    assert result['replaceable'] == sum(bool(row['replacement_id']) for row in result['plan']) > 0
    record_property('replacements', result['replaceable'])
    assert result['workspace_id'] == workspace['id'] and result['workspace_revision'] == workspace['revision']
    plan = result['plan']
    assert len(plan) == len(before) == len(keys)
    assert {row['assignment_id'] for row in plan} == before.keys()
    changed = {row['shift_id'] for row in plan if row['replacement_id']}
    assert result['open'] == len(plan) - len(changed)

    applied = request(h, record_property, 'apply', 'POST', '/api/commands',
                      headers={'Idempotency-Key': str(uuid4())}, json={
                          'kind': 'issues.resolve', 'expected_revision': result['workspace_revision'],
                          'payload': {'workspace_id': workspace['id'], 'action': 'replace', 'keys': keys,
                                      'plan_hash': result['plan_hash'], 'reason': 'Cover synthetic leave'}})
    saved = applied['workspace']
    assert saved['id'] == workspace['id'] and saved['revision'] == workspace['revision'] + 1
    assert applied['plan'] == plan
    assert {s['id'] for s in applied['shifts']} == changed
    assert set(keys).intersection(applied['issues']['removed']) == {k for k in keys if findings[k]['shift_id'] in changed}
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Workspace.revision).where(m.Workspace.id == saved['id'])) == saved['revision']
        current = clinic_assignments(db, saved['id'])
    assert current.keys() == before.keys()
    for row in plan:
        old, new = before[row['assignment_id']], current[row['assignment_id']]
        assert old['shift_id'] == new['shift_id'] == row['shift_id']
        assert old['person_id'] == row['person_id'] == person
        if row['replacement_id']:
            assert new['person_id'] == row['replacement_id'] != person
            assert (new['start'], new['end']) == (old['start'], old['end'])
        else:
            assert new == old

    undone = request(h, record_property, 'undo', 'POST', '/api/commands',
                     headers={'Idempotency-Key': str(uuid4())}, json={
                         'kind': 'workspace.undo', 'target_id': saved['id'], 'expected_revision': saved['revision'],
                         'payload': {'reason': 'Undo synthetic leave cover'}})
    restored = undone['workspace']
    assert restored['id'] == saved['id'] and restored['revision'] == saved['revision'] + 1
    with transaction(h.app.state.engine) as db:
        draft = db.get(m.Workspace, restored['id'])
        assert draft.revision == restored['revision']
        assert clinic_assignments(db, draft.id) == before
        assert same_check(draft.validation, before_check)
        assert draft.validation['score'] == before_check['score']


def clinic_assignments(db, workspace_id):
    from apps.api.serialization import record
    rows = select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == workspace_id)
    return {row.id: record(row) for row in db.scalars(rows)}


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
    # Keep the original saves on their own copy with no worker heartbeat.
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

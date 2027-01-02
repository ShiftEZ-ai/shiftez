"""Golden clinic, seed zero. Each workflow starts on its own copy of the same open rota."""
import gzip
from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import partial
from time import perf_counter
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import commands, models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planner_tools, planning, planning_preparation
from apps.api.services.issues import stored_findings
from apps.api.serialization import fast_json_bytes
from apps.api.snapshots import publication_snapshot
from packages.contracts.schemas import FINDING_MESSAGES
from packages.domain import rota_summary, validation_scope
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


def request(h, record, name, method, path, *, sql_counts=None, **kwargs):
    client = h.client('coordinator')
    response, metrics = measure(h, name, lambda: client.request(method, path, **kwargs), sql_counts=sql_counts)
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


def save_sizes(record, name, reply):
    """Compact JSON values only. Each __ child is already included in its parent's bytes."""
    def section(parent, key, prefix=''):
        size = len(fast_json_bytes(parent[key])) if key in parent else 0
        record(f'{name}_{prefix}{key}_json_bytes', size)

    def findings(prefix, rows):
        record(f'{name}_{prefix}_count', len(rows))
        # Only contract labels can enter property names, never IDs or free text.
        for field, allowed in (('severity', ('error', 'warning', 'info')), ('code', FINDING_MESSAGES)):
            counts = Counter(row[field] if row.get(field) in allowed else 'other' for row in rows)
            for label, count in counts.items():
                record(f'{name}_{prefix}_{field}_{label}_count', count)

    def items(value):
        # Delta includes scope IDs around each array. Count items, size the whole envelope.
        return value['items'] if isinstance(value, dict) else value or []

    for key in ('fix_list_delta', 'issues', 'validation', 'health', 'shifts', 'delta'):
        section(reply, key)
    record(f'{name}_delta_missing', int('delta' not in reply))
    record(f'{name}_delta_null', int('delta' in reply and reply['delta'] is None))
    record(f'{name}_delta_present', int(reply.get('delta') is not None))

    fix = reply.get('fix_list_delta') or {}
    for key in ('causes', 'changed'):
        section(fix, key, 'fix_list_delta__')
        record(f'{name}_fix_list_delta__{key}_count', len(fix.get(key, [])))
    issues = reply.get('issues') or {}
    findings('issues__added', issues.get('added', []))
    record(f'{name}_issues__removed_count', len(issues.get('removed', [])))
    for parent in ('validation', 'delta'):
        check = reply.get(parent) or {}
        for key in ('findings', 'coverage', 'quota_report'):
            section(check, key, f'{parent}__')
        findings(f'{parent}__findings', items(check.get('findings')))
        record(f'{name}_{parent}__coverage_count', len(items(check.get('coverage'))))
        record(f'{name}_{parent}__quota_report_rows_count', len((check.get('quota_report') or {}).get('rows', [])))
    section(reply.get('validation') or {}, 'fix_list_delta', 'validation__')


def save(h, record, name, body, *, pending=False):
    """One synchronous command. Each __ separates a child from its inclusive parent.

    Staged preparation includes rolled-back trials, detached checks and restoration.
    Assignment preparation is a separate read. Writer includes waiting, retries and commit.
    """
    counts, stages, stack = Counter(), defaultdict(Counter), []

    def timed(label, operation, /, *args, **kwargs):
        stack.append(label)
        started, before = perf_counter(), counts.total()
        try:
            return operation(*args, **kwargs)
        finally:
            # A trial normally ends by raising to hand off its pending checks.
            elapsed = perf_counter() - started
            stage = stages['__'.join(stack)]
            stack.pop()
            stage['calls'] += 1
            stage['wall_seconds'] += elapsed
            stage['sql'] += counts.total() - before

    # Time the actual callback, even when invoked after rollback. Registering or
    # replaying a prepared result is not another execution of the check.
    command_compute = planning.command_compute

    def observe_check(db, kind, data, compute, **options):
        return command_compute(db, kind, data, partial(timed, kind, compute), **options)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(planning, 'command_compute', observe_check)
        for module, attribute, label in (
            (planning, 'assignment_reply_available', 'eligibility'),
            (planning, 'prepare_assignment_edit', 'prepare_edit'),
            (planning_preparation, 'prepare_then_replay', 'prepare'),
            (planning_preparation, 'restore_replay', 'restore'),
            (commands, 'retry_write', 'writer'),
            (planner_tools, 'assert_precondition', 'precondition'),
            (snapshots, '_domain_snapshot_cached', 'snapshot'),
            (snapshots, 'prepared_edit_snapshot', 'edit_snapshot'),
            (snapshots, 'prepared_edit_snapshot_from_base', 'preview_snapshot'),
            (validation_scope, 'evaluate_assignments', 'evaluate_assignments'),
            (planning, 'evaluate_complete', 'evaluate_complete'),
            (rota_summary, 'remember_fix_list', 'remember_fix_list'),
            (planning, '_queue_edit_validation', 'queue_validation'),
        ):
            patch.setattr(module, attribute, partial(timed, label, getattr(module, attribute)))
        result = request(h, record, name, 'POST', '/api/commands', sql_counts=counts,
                         headers={'Idempotency-Key': str(uuid4())}, json=body)

    save_sizes(record, name, result)
    for path, metrics in stages.items():
        for key, value in metrics.items():
            record(f'{name}_{path}_{key}', value)
    assert stages['writer']['calls'] == 1 and stages['writer']['sql'] > 0
    if pending:
        assert {'prepare_edit', 'writer__snapshot', 'writer__queue_validation'} <= stages.keys()
        # The writer repeats admission if it cannot use the prepared verdict.
        assert {'prepare_edit__evaluate_assignments', 'writer__edit_admission__evaluate_assignments'} & stages.keys()
        assert 'prepare' not in stages
    else:
        assert {'prepare__snapshot', 'prepare__rota_check__evaluate_complete', 'prepare__restore'} <= stages.keys()
        assert 'prepare_edit' not in stages and 'writer__queue_validation' not in stages
        if body['kind'] == 'shift.update':
            assert 'prepare__edit_admission__evaluate_assignments' in stages
    return result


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


def week_validation(h, record, phase, workspace, start):
    """Every page of the Week's validation read, one after the other. Each number is the pages' total."""
    pages, totals = [], Counter()
    path = f"/api/workspaces/{workspace['id']}/parts?part=validation&start={start}&end={start + timedelta(days=7)}"
    while not pages or pages[-1]['has_more'] or pages[-1]['coverage_has_more']:
        offset = sum(page['limit'] for page in pages)
        pages.append(request(h, lambda key, value: totals.update({key: value}), phase, 'GET', f'{path}&offset={offset}'))
        assert pages[-1]['revision'] == workspace['revision'] and pages[-1]['offset'] == offset
    for key, value in {f'{phase}_pages': len(pages), **totals}.items():
        record(key, value)
    rows = {key: [row for page in pages for row in page[key]] for key in ('items', 'coverage')}
    assert [len(rows['items']), len(rows['coverage'])] == [pages[0]['total'], pages[0]['coverage_total']]
    return rows


def test_week_validation(rota, record_property):
    h, workspace, _, sessions, data = rota
    wednesday = date.fromisoformat(day(2))  # The Week the browser benchmark opens.
    start = wednesday - timedelta(days=(wednesday.weekday() - data['organisation']['week_start']) % 7)
    first, warm = [week_validation(h, record_property, phase, workspace, start) for phase in ('first', 'warm')]
    if first != warm:
        pytest.fail('Repeated read changed the response')
    assert first['items'] and sessions['clinic-0-mid', day(2)]['id'] in {row['shift_id'] for row in first['coverage']}
    for name, rows in first.items():
        record_property(f'{name}_count', len(rows))
        record_property(f'{name}_json_bytes', len(fast_json_bytes(rows)))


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


def assert_pending_assignment(db, result):
    saved = result['workspace']
    workspace = db.get(m.Workspace, saved['id'])
    assert workspace.revision == saved['revision']
    assert planning.assignment_check_pending(workspace)
    assert workspace.validation['scope'] == result['validation']['scope'] == 'command_changes'
    assert result['validation']['stale_since']
    assert workspace.validation['stale_since'] == result['validation']['stale_since']
    job = db.scalars(select(m.Job).where(
        m.Job.department_id == workspace.department_id, m.Job.workspace_id == workspace.id,
        m.Job.kind == 'validation', m.Job.status == 'queued')).one()
    assert job.input_snapshot['validation_basis'] == 'current'
    assert job.input_snapshot['workspace']['revision'] == saved['revision']


def assign_from_fill(h, record, workspace, shift, options):
    # Advertise a worker only for this save. Measure through commit and queueing, excluding worker execution.
    worker_up(h)
    person = next(row['person_id'] for row in options['candidates'] if row['status'] == 'ok')
    slot = options['slot']
    stamp = options['assignment_stamp']
    assert stamp
    saved = save(h, record, 'assign_from_fill', {
        'kind': 'shift.update', 'expected_revision': options['workspace_revision'],
        'expected_fingerprint': stamp,
        'payload': edit_payload(workspace, shift, participants=[{**slot, 'person_id': person}])}, pending=True)
    assert saved['shift_id'] == shift['id'] and saved['workspace']['id'] == workspace['id']
    assert saved['workspace']['revision'] == workspace['revision'] + 1
    with transaction(h.app.state.engine) as db:
        assert_pending_assignment(db, saved)
        row = db.scalars(select(m.Assignment).where(m.Assignment.shift_id == shift['id'])).one()
        assert row.person_id == person
        assert (aware(row.start), aware(row.end)) == (aware(slot['start']), aware(slot['end']))


def test_supervisor_options(rota, record_property):
    h, workspace, ids, sessions, _ = rota
    shift = sessions['clinic-0-teaching', day(0)]
    assert not shift['participants'] and not shift.get('closed') and not shift.get('cancelled')
    # Let the resident's rank and the consultant's grant decide, without forcing any roles.
    trainee, consultant, clinician = ids['p006'], ids['p001'], ids['p019']
    proposal = edit_payload(workspace, shift, participants=[
        {'person_id': person, 'start': shift['start'], 'end': shift['end']}
        for person in (trainee, consultant, clinician)])
    del proposal['workspace_id'], proposal['shift_id']
    result = read_twice(h, record_property, 'POST', '/api/planner/supervisor-options', json={
        'workspace_id': workspace['id'], 'shift_id': shift['id'],
        'expected_revision': workspace['revision'], 'trainee_person_id': trainee, 'shift': proposal})
    assert result['workspace_id'] == workspace['id'] and result['expected_revision'] == workspace['revision']
    assert result['trainee_person_id'] == trainee and result['supervision_configured'] and result['is_trainee']
    assert result['eligible_ids'] == [consultant]
    decisions = {row['supervisor_person_id']: row for row in result['decisions']}
    assert len(result['decisions']) == 2 and set(decisions) == {consultant, clinician}
    for person, eligible, codes in ((consultant, True, []), (clinician, False, ['GRANT_MISSING'])):
        row = decisions[person]
        interval, = row['intervals']
        assert row['eligible'] is interval['eligible'] is eligible
        assert (aware(interval['start']), aware(interval['end'])) == (aware(shift['start']), aware(shift['end']))
        assert [reason['code'] for reason in interval['reasons']] == codes

    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, workspace['id']).revision == workspace['revision']
        assert db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == shift['id'])) is None


def duties_of(db, workspace):
    a = m.Assignment
    return {row.id: tuple(row) for row in db.execute(select(a.id, a.shift_id, a.start, a.end, a.person_id).join(
        m.Shift, m.Shift.id == a.shift_id).where(m.Shift.workspace_id == workspace['id']))}


def apply_and_undo(h, record, result, keys):
    """Commit the previewed plan, then take it back. Returns the duties after each."""
    workspace, states = {'id': result['workspace_id'], 'revision': result['workspace_revision']}, []
    for name, body in (('apply', {'kind': 'issues.resolve', 'payload': {
            'workspace_id': workspace['id'], 'action': 'replace', 'keys': keys, 'plan_hash': result['plan_hash'],
            'reason': 'Cover synthetic leave'}}),
            ('undo', {'kind': 'workspace.undo', 'target_id': workspace['id'], 'payload': {'reason': 'Undo synthetic cover'}})):
        reply = request(h, record, name, 'POST', '/api/commands', headers={'Idempotency-Key': str(uuid4())},
                        json={**body, 'expected_revision': workspace['revision']})
        assert name == 'undo' or reply['plan'] == result['plan']
        assert reply['workspace']['revision'] == workspace['revision'] + 1
        workspace = reply['workspace']
        with transaction(h.app.state.engine) as db:
            states.append(duties_of(db, workspace))
    return states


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
        findings, check, before = stored_findings(draft), draft.validation, duties_of(db, workspace)
    keys = [k for k, f in findings.items() if f['code'] == 'UNAVAILABLE' and f['person_id'] == person]
    assert len(keys) == len(duties) == 50
    result = read_twice(h, record_property, 'POST', '/api/planner/issues/replace-preview', json={
        'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], 'keys': keys})
    assert {row['shift_id'] for row in result['plan']} == {s['id'] for s in duties}
    assert result['replaceable'] == sum(bool(row['replacement_id']) for row in result['plan']) > 0
    record_property('replacements', result['replaceable'])
    chosen = {row['assignment_id']: row['replacement_id'] for row in result['plan'] if row['replacement_id']}
    applied, undone = apply_and_undo(h, record_property, result, keys)
    assert applied == {key: (*duty[:-1], chosen.get(key, duty[-1])) for key, duty in before.items()}
    assert undone == before
    with transaction(h.app.state.engine) as db:
        restored = db.get(m.Workspace, workspace['id']).validation
        assert same_check(restored, check) and restored['score'] == check['score']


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


assignment_kinds = pytest.mark.parametrize('kind', ['shift.update', 'publication.change'])


@assignment_kinds
def test_assign(rota, record_property, kind):
    # Keep the original saves on their own copy with no worker heartbeat.
    exercise_assignments(rota, record_property, kind, heartbeat=False)


@assignment_kinds
def test_assign_with_worker(rota, record_property, kind):
    # Advertise availability only. No worker executes between the two saves.
    exercise_assignments(rota, record_property, kind, heartbeat=True)


def exercise_assignments(rota, record_property, kind, *, heartbeat):
    h, workspace, ids, sessions, data = rota
    published = kind == 'publication.change'
    target = issued_rota(h, workspace, data) if published else None
    if heartbeat:
        worker_up(h)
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
        result = save(h, record_property, phase, body, pending=heartbeat and not published)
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
            assert result['validation']['scope'] == 'published_changes'
        else:
            assert saved['id'] == workspace['id'] and result['shift_id'] == shift['id']
            if heartbeat:
                with transaction(h.app.state.engine) as db:
                    assert_pending_assignment(db, result)
            else:
                assert not result['validation'].get('scope')
                assert result['validation']['fingerprint'] == data['fingerprint']

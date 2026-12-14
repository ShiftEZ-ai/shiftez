"""Query/work budgets are deterministic on native, traced and shared CI runners."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from threading import Barrier, Event
import weakref

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import delete, event, select
from sqlalchemy.orm import defer
from starlette.concurrency import run_in_threadpool

from apps.api import main, models as m, snapshots
from apps.api.auth import digest
from apps.api.db import transaction
from apps.api.services import availability, rota_summary as service
from tests.test_backend_scale import measure, scale_department
from tests.test_fix_list_performance import backend
from tests.clock_support import freeze_clock


def test_department_workspace_reads_fetch_only_baseline_metadata(backend, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 15, tzinfo=timezone.utc))
    h = backend
    workspace, _, *_ = scale_department(h)
    client = h.client('coordinator')
    detail = f"/api/workspaces/{workspace['id']}"
    paths = [detail, detail + '?view=compact', '/api/workspaces?limit=100&offset=0']
    first = [client.get(path) for path in paths]
    assert all(response.status_code == 200 for response in first)
    reads = []

    def counted(_conn, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().startswith('SELECT') and 'workspace_baselines.canonical_payload' in statement:
            reads.append(path)

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', counted)
    try:
        for path, before in zip(paths, first, strict=True):
            after = client.get(path)
            assert (after.status_code, after.content) == (before.status_code, before.content)
    finally:
        event.remove(engine, 'before_cursor_execute', counted)
    assert not reads, f'Selected the baseline payload {len(reads)} times in warmed workspace reads'


def test_list_checks_stream_without_loading_workspace_validation_entities(backend):
    from apps.api.services.workspace_reads import stored_checks
    from apps.api.services.planning import health
    h = backend
    workspaces = [h.shift(h.workspace('Stream ' + str(n)))['workspace'] for n in range(3)]
    engine = h.app.state.engine
    with transaction(engine) as db:
        expected = {w['id']: health(db.get(m.Workspace, w['id'])) for w in workspaces}
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'stored_check'))
    queries = []

    def counted(_conn, _cursor, statement, _parameters, context, _many):
        if 'workspaces.validation' in statement:
            queries.append(context.execution_options.get('yield_per'))

    with transaction(engine) as db:
        rows = list(db.scalars(select(m.Workspace).options(defer(m.Workspace.validation)).where(
            m.Workspace.id.in_([w['id'] for w in workspaces]))))
        event.listen(engine, 'before_cursor_execute', counted)
        try:
            checks = stored_checks(db, rows)
        finally:
            event.remove(engine, 'before_cursor_execute', counted)
        assert {wid: check['health'] for wid, check in checks.items()} == expected
        assert all('validation' not in row.__dict__ for row in rows)
        assert queries == [1]  # Legacy acquisition still streams exactly once for the batch.
        queries.clear()
        assert stored_checks(db, rows) == checks
        assert queries == []
        assert snapshots.fingerprints(db, rows, checks=checks) == {
            row.id: snapshots.domain_snapshot(db, row)['fingerprint'] for row in rows}
        assert all('validation' not in row.__dict__ for row in rows)


def test_batch_fingerprints_release_each_rota_snapshot(backend, monkeypatch):
    h = backend
    workspaces = [h.shift(h.workspace('Batch ' + str(n)))['workspace'] for n in range(3)]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    original, references, retained = snapshots.domain_snapshot, [], []

    class Snapshot(dict):
        pass

    def tracked(*args, **kwargs):
        retained.append(sum(ref() is not None for ref in references))
        value = Snapshot(original(*args, **kwargs))
        references.append(weakref.ref(value))
        return value

    monkeypatch.setattr(snapshots, 'domain_snapshot', tracked)
    with transaction(h.app.state.engine) as db:
        rows = [db.get(m.Workspace, w['id']) for w in workspaces]
        expected = {w.id: original(db, w)['fingerprint'] for w in rows}
        assert snapshots.fingerprints(db, rows) == expected
        assert not db.info.get('read_snapshots')
    assert len(references) == len(workspaces)
    assert retained == [0] * len(workspaces)
    assert all(ref() is None for ref in references)


def test_collection_reads_rebuild_only_rotas_under_review(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    draft = h.shift(h.workspace('Draft'))['workspace']
    review = h.lifecycle(h.shift(h.workspace('Review'))['workspace'], 'submit')['workspace']
    # Any department input change makes every stored hint and projection stamp stale.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    rebuilt, original = [], snapshots.domain_snapshot
    def counted(db, workspace, *args, **kwargs):
        rebuilt.append(workspace.id)
        return original(db, workspace, *args, **kwargs)
    monkeypatch.setattr(snapshots, 'domain_snapshot', counted)
    listed = {w['id']: w for w in h.get('coordinator', '/api/workspaces')['workspaces']}
    strip = {w['id']: w for w in h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')['workspaces']}
    # Drafts can be many private copies: unconfirmed, never rebuilt. A rota under review keeps its exact currency.
    assert draft['id'] not in rebuilt and review['id'] in rebuilt
    assert listed[draft['id']]['health']['fresh'] is False and strip[draft['id']]['health']['fresh'] is False
    assert listed[review['id']]['outdated'] is False
    # Home's Needs you stays exact for drafts as well, so their blocking issues never drop out.
    assert review['id'] in str(h.get('approver', '/api/home'))
    # Once the worker warms the draft's projection, collections reuse it without a rebuild.
    from apps.api.services.read_projection_warming import warm_all
    warm_all(h.app.state.engine)
    rebuilt.clear()
    listed = {w['id']: w for w in h.get('coordinator', '/api/workspaces')['workspaces']}
    assert draft['id'] not in rebuilt and listed[draft['id']]['health']['fresh'] is True


def test_department_reads_reuse_current_work_without_snapshots_or_evaluation(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w, data, _, _ = scale_department(h)
    # The scale helper imports rows directly; model the input revision of the supported command path.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    paths = {'/api/workspaces': 25, f'/api/workspaces/{w["id"]}/fix-list': 40,
             f'/api/workspaces/{w["id"]}': 65, '/api/home': 120,
             '/api/home/rotas?start=2026-10-01&end=2026-11-01': 25, '/api/requests/all': 120}
    before = [h.get('coordinator', path) for path in paths]
    def forbidden(*args, **kwargs):
        pytest.fail('A repeated read must not rebuild a snapshot, evaluate or score')
    monkeypatch.setattr(snapshots, 'domain_snapshot', forbidden)
    monkeypatch.setattr(service, 'domain_snapshot', forbidden)
    monkeypatch.setattr(service, 'evaluate', forbidden)
    monkeypatch.setattr(service, 'schedule_score', forbidden)
    assert len(data['people']) >= 150 and len(data['focus_ids']) >= 500
    for path, expected in zip(paths, before):
        value, work = measure(h, path, lambda: h.get('coordinator', path))
        assert value == expected
        # Measured scratch baseline: 57–365 queries, plus repeated full scheduling acquisition.
        # A generous fixed query budget is independent of CPU speed/CI tracing.
        assert work['sql'].get('SELECT', 0) <= paths[path], (path, work)


def test_read_projection_stamp_ignores_deployment_source_digest(backend, monkeypatch):
    """Revision/toolchain currency keeps durable rows valid across an API-only restart."""
    from apps.api.services import read_projections
    h = backend
    workspace = h.workspace()
    with transaction(h.app.state.engine) as db:
        first = read_projections.input_stamp(db, db.get(m.Workspace, workspace['id']))
        monkeypatch.setattr(read_projections, 'source_identity', lambda _db: 'different-deploy-source')
        second = read_projections.input_stamp(db, db.get(m.Workspace, workspace['id']))
    assert first == second


def test_home_and_requests_use_durable_department_reads_after_process_cache_reset(h, monkeypatch):
    """Department reads remain shared when another API worker has no local cache."""
    h.workspace()  # Durable department projections use a workspace as their storage anchor.
    home_client = h.client('coordinator')
    first_home = home_client.get('/api/home')
    assert first_home.status_code == 200
    from apps.api.services import home as home_service
    home_service._HOME_CACHE.clear()
    monkeypatch.setattr(home_service, '_home_uncached',
                        lambda *_args, **_kwargs: pytest.fail('durable Home miss rebuilt the page'))
    assert home_client.get('/api/home').json() == first_home.json()

    request_client = h.client('coordinator')
    first_requests = request_client.get('/api/requests/all')
    assert first_requests.status_code == 200
    original = availability.list_all
    monkeypatch.setattr(availability, 'list_all',
                        lambda *_args, **_kwargs: pytest.fail('durable Requests miss rebuilt the page'))
    assert request_client.get('/api/requests/all').json() == first_requests.json()
    monkeypatch.setattr(availability, 'list_all', original)


@pytest.mark.postgres
def test_cached_requests_check_out_one_connection_at_a_time_and_record_activity(pg, monkeypatch):
    start = datetime(2026, 10, 15, tzinfo=timezone.utc)
    clock = [start]
    freeze_clock(monkeypatch, lambda: clock[0])
    pg.workspace()
    engine = pg.app.state.engine
    with transaction(engine, write=True) as db:
        department = db.get(m.Department, pg.seed['department_id'])
        department.session_idle_minutes, department.session_max_hours = 5, 1
        department.session_idle_unlimited = department.session_max_unlimited = False
    staff = pg.client('staff')
    token_hash = digest(staff.cookies['rota_session'])
    arrived = start + timedelta(minutes=4, seconds=50)
    clock[0] = arrived

    active = peak = bodies = 0
    writes, builds = [], []
    ready, finish = Event(), Event()
    list_all = availability.list_all

    def checkout(*_args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)

    def checkin(*_args):
        nonlocal active
        active -= 1

    def observe_sql(_conn, _cursor, statement, *_args):
        for prefix, kind in [('INSERT INTO session_activity', 'admission'), ('UPDATE sessions SET', 'activity'),
                             ('INSERT INTO workspace_read_projections', 'cache')]:
            if statement.startswith(prefix):
                writes.append((kind, bodies))

    def build(*args, **kwargs):
        assert writes == [('admission', 0)]
        builds.append(1)
        return list_all(*args, **kwargs)

    async def observe_response(scope, receive, send):
        async def record_body(message):
            nonlocal bodies
            final = message['type'] == 'http.response.body' and not message.get('more_body')
            if final and not bodies:
                ready.set()
                assert await run_in_threadpool(finish.wait, 10)
            await send(message)
            if final:
                bodies += 1
                clock[0] = arrived + timedelta(seconds=10)
        await pg.app(scope, receive, record_body)

    monkeypatch.setattr(availability, 'list_all', build)
    event.listen(engine, 'checkout', checkout)
    event.listen(engine, 'checkin', checkin)
    event.listen(engine, 'before_cursor_execute', observe_sql)
    client = TestClient(observe_response, base_url=pg.settings.public_origin)
    client.cookies.update(staff.cookies)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.get, '/api/requests/all')
            try:
                assert ready.wait(10)
                assert not pending.done()
                clock[0] = start + timedelta(minutes=5)
                pulse = staff.get('/api/pulse')
            finally:
                finish.set()
            miss = pending.result(timeout=10)
        hit = client.get('/api/requests/all')
    finally:
        client.close()
        event.remove(engine, 'before_cursor_execute', observe_sql)
        event.remove(engine, 'checkin', checkin)
        event.remove(engine, 'checkout', checkout)

    assert miss.status_code == hit.status_code == 200
    assert pulse.status_code == 200, pulse.text  # the old idle deadline has passed before the first read finishes
    assert miss.json() == hit.json()
    assert builds == [1]
    assert (active, peak, bodies) == (0, 1, 2)
    assert writes == [('admission', 0), ('activity', 0), ('cache', 1)]
    with transaction(engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.token_hash == token_hash))
        assert session.last_active_at == arrived
        assert session.expires_at == arrived + timedelta(minutes=5)
    clock[0] = start + timedelta(minutes=6)
    assert staff.get('/api/pulse').status_code == 200  # past the original idle deadline


def test_causes_summary_does_not_require_shift_rows(h):
    """The compact causes view deliberately omits shifts and still answers from a reusable check."""
    workspace = h.workspace('Causes without shifts')
    response = h.client('coordinator').get(f"/api/workspaces/{workspace['id']}/summary?view=causes")
    assert response.status_code == 200
    assert set(response.json()) == {'workspace_id', 'revision', 'fingerprint', 'observations',
                                    'repair_tasks', 'cause_groups'}


def test_rule_map_projection_hit_does_not_rebuild_snapshot(backend, monkeypatch):
    h = backend
    workspace = h.shift(h.workspace('Rule map projection'))['workspace']
    path = f'/api/workspaces/{workspace["id"]}/rule-map'
    calls, original = [], main.domain_snapshot

    def counted(*args, **kwargs):
        calls.append(1)
        return original(*args, **kwargs)

    monkeypatch.setattr(main, 'domain_snapshot', counted)
    first = h.get('coordinator', path)
    assert len(calls) == 1
    second = h.get('coordinator', path)
    assert len(calls) == 1
    assert second['rules'] == first['rules'] and second['markers'] == first['markers']


def test_rule_map_returns_uncached_data_when_projection_write_is_locked(backend, caplog):
    h = backend
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    workspace = h.shift(h.workspace('Rule map projection'))['workspace']
    path = f'/api/workspaces/{workspace["id"]}/rule-map'
    expected = h.get('coordinator', path)
    assert expected['rules']
    engine = h.app.state.engine
    projection = m.WorkspaceReadProjection
    key = (projection.workspace_id == workspace['id'], projection.kind == 'rule_map')
    with transaction(engine, write=True) as db:
        db.execute(delete(projection).where(*key))

    with engine.begin() as writer:
        if engine.dialect.name == 'sqlite':
            writer.exec_driver_sql('BEGIN IMMEDIATE')
        else:
            writer.exec_driver_sql('LOCK TABLE workspace_read_projections IN SHARE MODE')
        actual = h.get('coordinator', path)
        assert writer.scalar(select(projection.kind).where(*key)) is None

    actual.pop('elapsed_ms')
    expected.pop('elapsed_ms')
    assert actual == expected

    [warning] = [record for record in caplog.records if record.message == 'read_projection_store_skipped']
    assert warning.error_code == 'OperationalError' and warning.exc_info is None


def test_stale_summary_is_recomputed_once_without_replacing_clinical_evidence(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    stored = h.detail(w)['workspace']['validation']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    calls, evaluate = [], service.evaluate
    def counted(*args, **kwargs):
        calls.append(1)
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(service, 'evaluate', counted)
    first = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert first['fix_list'] == h.get('coordinator', f'/api/workspaces/{w["id"]}/fix-list')
    assert first == h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert calls == [1]
    assert h.detail(w)['workspace']['validation'] == stored
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    unrelated = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert unrelated == first and calls == [1]
    h.policy({'kind': 'maximum_participants', 'maximum': 0})
    changed = h.get('coordinator', f'/api/workspaces/{w["id"]}/summary')
    assert changed['fingerprint'] != first['fingerprint'] and calls == [1, 1]


@pytest.mark.postgres
def test_concurrent_stale_reads_do_not_wait_on_a_refresh_lock(pg, monkeypatch):
    h = pg
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    # Establish scoped currency first; its lock otherwise coalesces readers before the summary barrier.
    h.get('coordinator', '/api/workspaces')
    client = h.client('coordinator')
    ready, release, together = Event(), Event(), Barrier(4)
    readers, calls, evaluate = [], [], service.evaluate
    def queried(_conn, _cursor, statement, parameters, _context, _many):
        if ('FROM workspace_read_projections' in statement and 'FOR UPDATE' not in statement
                and 'summary_check' in str(parameters)):
            readers.append(1)
            if len(readers) == 4:
                ready.set()
    def counted(*args, **kwargs):
        calls.append(1)
        assert release.wait(60), 'Test did not release the shared refresh'
        return evaluate(*args, **kwargs)
    def read(_n):
        together.wait(60)
        response = client.get(f'/api/workspaces/{w["id"]}/summary')
        assert response.status_code == 200, response.text
        return response.json()
    monkeypatch.setattr(service, 'evaluate', counted)
    event.listen(h.app.state.engine, 'before_cursor_execute', queried)
    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(read, n) for n in range(4)]
            try:
                assert ready.wait(60), 'Concurrent readers never reached the shared projection'
            finally:
                release.set()
            values = [future.result() for future in futures]
    finally:
        release.set()
        event.remove(h.app.state.engine, 'before_cursor_execute', queried)
    assert 1 <= len(calls) <= 4 and all(value == values[0] for value in values)
    with transaction(h.app.state.engine) as db:
        row = db.scalar(select(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.workspace_id == w['id'], m.WorkspaceReadProjection.kind == 'summary_check'))
        assert row.value['validation']['fingerprint'] == values[0]['fingerprint']


@pytest.mark.postgres
def test_a_slow_read_never_holds_a_projection_row_that_a_writer_needs(pg, monkeypatch):
    """SW3-D-21: a writer holding the global write lock queued behind a read request's projection row locks."""
    h = pg
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace(), people=[])['workspace']
    h.policy({'kind': 'minimum_cover', 'minimum': 2})
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.workspace_id == w['id']))
    inside, release, evaluate = Event(), Event(), service.evaluate
    def slow(*args, **kwargs):
        inside.set()
        assert release.wait(60), 'Test did not release the reader'
        return evaluate(*args, **kwargs)
    monkeypatch.setattr(service, 'evaluate', slow)
    client = h.client('coordinator')
    with ThreadPoolExecutor(max_workers=1) as pool:
        reader = pool.submit(client.get, f'/api/workspaces/{w["id"]}/summary')
        try:
            # The reader has refreshed this rota's stored check and fingerprint and is now evaluating.
            assert inside.wait(60), 'The summary read never reached its evaluation'
            with transaction(engine, write=True) as db:
                workspace = db.get(m.Workspace, w['id'])
                assert workspace.validation is not None  # loaded, so the flush upserts its stored check
                workspace.name = 'Renamed while a summary is read'
        finally:
            release.set()
        assert reader.result().status_code == 200
    assert h.detail(w)['workspace']['name'] == 'Renamed while a summary is read'


def test_home_reads_use_worker_fingerprints_without_building_snapshots(backend, monkeypatch):
    from apps.api.services import planning
    from apps.api.services.read_projection_warming import warm_all

    h = backend
    engine = h.app.state.engine
    workspace = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    warm_all(engine)
    # An input revision can invalidate the hint while leaving the resolved token unchanged.
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    def forbidden(*args, **kwargs):
        pytest.fail('Home attempted scheduling work')

    def review_ids():
        with monkeypatch.context() as guard:
            guard.setattr(snapshots, 'domain_snapshot', forbidden)
            guard.setattr(planning, 'domain_snapshot', forbidden)
            guard.setattr(planning, 'evaluate', forbidden)
            guard.setattr(service, 'domain_snapshot', forbidden)
            guard.setattr(service, 'evaluate', forbidden)
            guard.setattr(main, 'evaluate', forbidden)
            return [item['rota_id'] for item in h.get('approver', '/api/home')['attention'] if item['key'] == 'reviews']

    # A cold Home read reaches the same verdict as the workspace list and detail.
    assert [item['rota_id'] for item in h.get('approver', '/api/home')['attention'] if item['key'] == 'reviews'] == [workspace['id']]
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(
            m.WorkspaceReadProjection.kind.in_(('home', 'review_currency', 'fingerprint'))))
    warm_all(engine)
    with transaction(engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'home'))
    assert review_ids() == [workspace['id']]


def test_review_reads_reuse_resolved_currency_without_changing_command_checks(backend, monkeypatch):
    from apps.api.services import reviews
    h = backend
    freeze_clock(monkeypatch)
    w = h.lifecycle(h.shift(h.workspace())['workspace'], 'submit')['workspace']
    paths = ['/api/home', f'/api/workspaces/{w["id"]}']
    before = [h.get('approver', path) for path in paths]
    with transaction(h.app.state.engine) as db:
        # The API adds the viewer's decision access to the shared progress.
        assert reviews.progress(db, db.get(m.Workspace, w['id'])).items() <= before[1]['review_progress'].items()
    assert before[1]['review_progress']['stale_inputs'] is False
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *a, **kw: pytest.fail('Repeated review snapshot'))
    assert [h.get('approver', path) for path in paths] == before


def test_generation_job_reads_reuse_resolved_currency(backend, monkeypatch):
    h = backend
    freeze_clock(monkeypatch)
    w = h.shift(h.workspace())['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'generation'},
                    revision=w['revision'])['job']
    paths = ['/api/jobs', '/api/jobs/' + job['id']]
    before = [h.get('coordinator', path) for path in paths]
    monkeypatch.setattr(snapshots, 'domain_snapshot', lambda *a, **kw: pytest.fail('Repeated job snapshot'))
    for path, expected in zip(paths, before):
        value, work = measure(h, 'job read', lambda: h.get('coordinator', path))
        assert value == expected and work['sql'].get('SELECT', 0) <= 30, work


def test_rule_review_polls_reuse_each_drafts_feasibility_inputs(backend, monkeypatch):
    """maintenance/SW3-B-19: every review poll rebuilt a full snapshot per overlapping draft."""
    from tests.test_rule_catalogue_api import line, propose, approve
    h = backend
    current = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 4}})])['record'])
    drafts = [h.shift(h.workspace(f'Review {n}'))['workspace'] for n in range(2)]
    pending = propose(h, 'duties_per_week', [line(numbers={'max': {'value': 3}})],
                      policy_id=current['id'], revision=current['revision'])['record']
    path = '/api/policies/' + pending['id'] + '/review'
    first = h.get('approver', path)
    assert {d['id'] for d in drafts} <= {e['workspace_id'] for e in first['effect']}
    built, original = [], snapshots.domain_snapshot
    def counted(db, workspace, *args, **kwargs):
        built.append(workspace.id)
        return original(db, workspace, *args, **kwargs)
    monkeypatch.setattr(snapshots, 'domain_snapshot', counted)
    assert h.get('approver', path) == first and built == []
    h.shift(drafts[0], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    built.clear()
    review = h.get('approver', path)
    assert built == []
    assert {effect['workspace_id']: effect['status'] for effect in review['effect']} == {
        draft['id']: 'not_checked' for draft in drafts}


def test_department_workspace_list_batches_stored_check_stamps(backend):
    h = backend
    workspace, _, *_ = scale_department(h)
    extra = [h.workspace(f'Scale draft {index}')['id'] for index in range(4)]
    client = h.client('coordinator')
    path = '/api/workspaces?limit=100&offset=0'
    first = client.get(path)
    assert first.status_code == 200
    assert {workspace['id'], *extra} <= {row['id'] for row in first.json()['workspaces']}
    stamp_reads = 0

    def count(_conn, _cursor, statement, _parameters, _context, _many):
        nonlocal stamp_reads
        columns = statement.split('FROM', 1)[0]
        if 'workspace_read_projections.stamp' in columns and 'workspace_read_projections.value' not in columns:
            stamp_reads += 1

    engine = h.app.state.engine
    event.listen(engine, 'before_cursor_execute', count)
    try:
        after = client.get(path)
    finally:
        event.remove(engine, 'before_cursor_execute', count)
    assert (after.status_code, after.content) == (first.status_code, first.content)
    assert stamp_reads <= 2, stamp_reads


def test_department_amendment_reads_its_shift_links_once(backend):
    h = backend
    original, *_ = scale_department(h)
    issued = h.publish(h.detail(original)['workspace'])['published_view']['publication_id']
    amendment = h.workspace('Synthetic amendment', start=original['starts_on'], end=original['ends_on'], base=issued)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        shift = db.scalar(select(m.Shift).where(m.Shift.workspace_id == amendment['id'])
                          .order_by(m.Shift.start, m.Shift.id).limit(1))
        shift.locked = True
        changed_id = shift.id
    h.command('coordinator', 'workspace.validate', {'reason': 'Check amended rota'},
              amendment['id'], amendment['revision'])
    assert h.detail(amendment)['workspace']['validation_current']
    links = []

    def count_links(_conn, _cursor, sql, _args, _context, _many):
        if 'FROM shift_services' in sql and 'UNION ALL' in sql:
            links.append(sql)

    event.listen(engine, 'before_cursor_execute', count_links)
    try:
        detail = h.detail(amendment)
    finally:
        event.remove(engine, 'before_cursor_execute', count_links)

    assert len(detail['shifts']) >= 500
    [change] = detail['change_diff']['sessions']
    assert change['after']['id'] == changed_id and change['after']['locked'] and not change['before']['locked']
    assert all('wish_effects' not in participant for participant in change['after']['participants'])
    assert len(links) == 1, 'The review and full rota share the current session links'


@pytest.mark.parametrize('change', ['first_baseline', 'clock', 'old_receipt'])
def test_background_warming_revisits_stale_fingerprint_without_revision_change(backend, monkeypatch, change):
    from apps.api.services.read_projection_warming import warm_all
    from apps.api.services.read_projections import CANONICAL_AUDIENCE
    from tests.test_events import event as create_event, event_type, repeat
    from tests.test_lifecycle_read_stamp import legacy_draft

    h = backend
    now = datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)
    engine = h.app.state.engine
    if change == 'clock':
        create_event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}), repeat=repeat())
        with transaction(engine, write=True) as db:
            db.execute(delete(m.EventOccurrence))
        draft = h.shift(h.workspace(start='2026-10-04', end='2026-10-18'))['workspace']
    else:
        draft = legacy_draft(h)
    wid = draft['id']
    h.lifecycle(draft, 'validate')

    def state():
        with transaction(engine) as db:
            row = db.get(m.Workspace, wid)
            org = db.get(m.Organisation, h.seed['organisation_id'])
            return (row.revision, row.content_revision, org.input_revision, org.availability_revision)

    def receipt():
        with transaction(engine) as db:
            row = db.get(m.WorkspaceReadProjection, (wid, CANONICAL_AUDIENCE, 'warm'))
            return row and (dict(row.value), row.stamp)

    def cached():
        with transaction(engine) as db:
            row = db.get(m.Workspace, wid)
            return snapshots.fingerprints(db, [row], rebuild=lambda _: False).get(wid)

    client = h.client('coordinator')

    def collections(fresh, previous=None):
        def forbidden(*args, **kwargs):
            pytest.fail('Ordinary collection read rebuilt a snapshot')
        with monkeypatch.context() as guard:
            guard.setattr(snapshots, '_domain_snapshot', forbidden)
            headers = {'If-None-Match': previous} if previous else {}
            response, work = measure(h, 'workspace list', lambda: client.get('/api/workspaces', headers=headers))
            assert response.status_code == 200
            assert work['sql'].get('SELECT', 0) <= 25, work
            for collection in (response.json(), h.get('coordinator', '/api/home/rotas?start=2026-10-01&end=2026-11-01')):
                row = next(w for w in collection['workspaces'] if w['id'] == wid)
                assert row['health']['checked'] and row['health']['fresh'] is fresh
            home, work = measure(h, 'HOME', lambda: h.get('coordinator', '/api/home'))
            assert work['sql'].get('SELECT', 0) <= 120, work
            assert (wid in {row['rota_id'] for row in home['attention'] if row['key'] == 'unchecked'}) is (not fresh)
            tag = response.headers['etag']
            assert client.get('/api/workspaces', headers={'If-None-Match': tag}).status_code == 304
            return tag

    assert warm_all(engine) == 1
    assert warm_all(engine) == 0
    original = cached()
    assert original == h.snapshot(draft)['fingerprint']
    tag = collections(True)
    revisions = state()
    initial_value, initial_stamp = receipt()
    if change == 'old_receipt':
        with transaction(engine, write=True) as db:
            W = m.WorkspaceReadProjection
            receipt = db.get(W, (wid, CANONICAL_AUDIENCE, 'warm'))
            receipt.value = {key: value for key, value in receipt.value.items()
                             if key not in {'fingerprint_version', 'baseline_id', 'baseline_hash', 'event_expiry'}}
        assert state() == revisions
        assert warm_all(engine) == 1
        assert warm_all(engine) == 0
        assert cached() == original
        return
    if change == 'first_baseline':
        h.command('coordinator', 'workspace.baseline.capture', {'reason': 'Capture the first baseline'},
                  wid, draft['revision'], hydrate_validation=False)
    else:
        now += timedelta(seconds=1)
    assert state() == revisions
    assert cached() is None
    stale = collections(False, tag)
    assert warm_all(engine) == 1
    assert warm_all(engine) == 0
    current = cached()
    assert current != original
    assert current == h.snapshot(draft)['fingerprint']
    collections(False, stale)
    warmed_value, warmed_stamp = receipt()
    assert warmed_stamp != initial_stamp
    if change == 'first_baseline':
        assert {key for key in initial_value if initial_value[key] != warmed_value[key]} == {
            'baseline_id', 'baseline_hash'}
    h.lifecycle(draft, 'validate')
    assert receipt() is None
    assert warm_all(engine) == 1
    assert receipt() == (warmed_value, warmed_stamp)
    assert warm_all(engine) == 0
    collections(True)



def test_only_a_visible_draft_projection_changes_the_list_validator(backend, monkeypatch):
    from apps.api.services.read_projections import CANONICAL_AUDIENCE
    from tests.governance_support import identity
    from tests.test_organisation_isolation import second_organisation
    from tests.test_planning_groups_drafts import private

    h = backend
    freeze_clock(monkeypatch, datetime(2026, 10, 5, 9, tzinfo=timezone.utc))
    engine = h.app.state.engine
    identity(h, 'peer-planner', ['coordinator'])
    C = m.WorkspaceReadProjection
    with transaction(engine, write=True) as db:
        foreign = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        imposter = foreign['identities']['b_coordinator']
        other = m.Workspace(id=m.uid(), department_id=foreign['department_id'], name='Foreign draft',
            created_by=imposter, last_edited_by=imposter, starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11),
            status='draft', revision=1, content_revision=1)
        db.add(other)
        db.flush()
        other_id = other.id
    shared = h.shift(h.workspace())['workspace']['id']
    hidden = private(h)['id']
    users = ('coordinator', 'peer-planner', 'approver', 'b_coordinator', 'staff')
    clients = {role: h.client(role) for role in users}
    path = '/api/workspaces'

    def list_state():
        tags = {}
        visible = {'coordinator': {shared, hidden}, 'peer-planner': {shared}, 'approver': {shared},
                   'b_coordinator': {other_id}}
        for role, expected in visible.items():
            reply = clients[role].get(path)
            assert reply.status_code == 200
            assert {w['id'] for w in reply.json()['workspaces']} == expected
            tags[role] = reply.headers['etag']
        assert clients['staff'].get(path).status_code == 403
        return tags

    def home_state():
        result = {}
        for role, client in clients.items():
            reply = client.get('/api/home')
            assert reply.status_code == 200
            assert hidden not in reply.text
            if role == 'b_coordinator':
                assert shared not in reply.text
            else:
                assert other_id not in reply.text
            result[role] = reply.json()
        with transaction(engine) as db:
            stamps = {(wid, audience): stamp for wid, audience, stamp in db.execute(
                select(C.workspace_id, C.audience, C.stamp).where(C.kind == 'home'))}
        assert stamps
        return result, stamps

    def update_fingerprint(wid):
        with transaction(engine, write=True) as db:
            assert db.get(C, (wid, CANONICAL_AUDIENCE, 'fingerprint')) is None
            db.add(C(workspace_id=wid, audience=CANONICAL_AUDIENCE, kind='fingerprint',
                     stamp='synthetic-outdated-stamp', value='synthetic-fingerprint'))

    def foreign_stored_check():
        with transaction(engine) as db:
            row = db.get(C, (other_id, CANONICAL_AUDIENCE, 'stored_check'))
            return row.stamp if row else None

    assert foreign_stored_check() is None
    initial = list_state()
    assert foreign_stored_check() is not None
    before_home = home_state()
    tags = list_state()
    assert initial['b_coordinator'] != tags['b_coordinator'], 'The raw draft was missing its stored check before the first read'
    for role, tag in tags.items():
        assert clients[role].get(path, headers={'If-None-Match': tag}).status_code == 304, role

    update_fingerprint(hidden)
    for role in users:
        if role == 'staff':
            assert clients[role].get(path, headers={'If-None-Match': tags['coordinator']}).status_code == 403
            continue
        response = clients[role].get(path, headers={'If-None-Match': tags[role]})
        assert response.status_code == (200 if role == 'coordinator' else 304), role
        if response.status_code == 200:
            assert {w['id'] for w in response.json()['workspaces']} == {shared, hidden}
    assert home_state() == before_home

    tags = list_state()
    update_fingerprint(other_id)
    for role, tag in tags.items():
        response = clients[role].get(path, headers={'If-None-Match': tag})
        assert response.status_code == (200 if role == 'b_coordinator' else 304), role
        if response.status_code == 200:
            assert {w['id'] for w in response.json()['workspaces']} == {other_id}



def test_clock_edge_revisits_only_ordinary_drafts_visible_to_each_reader(backend, monkeypatch):
    from apps.api.services.read_projection_warming import warm_all
    from tests.governance_support import identity
    from tests.test_events import event as create_event, event_type, repeat
    from tests.test_planning_groups_drafts import private

    h = backend
    engine = h.app.state.engine
    now = datetime(2026, 10, 11, 7, 59, 59, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, lambda: now)
    identity(h, 'peer-planner', ['coordinator'])
    create_event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}), repeat=repeat())
    with transaction(engine, write=True) as db:
        db.execute(delete(m.EventOccurrence))
    published = h.shift(h.workspace('Publish a rota'))['workspace']
    issue = h.publish(published)
    amendment = h.workspace('An amendment', base=issue['publication_id'])
    review = h.shift(h.workspace('A rota under review', start='2026-10-11', end='2026-10-18'),
                     '2026-10-12T10:00:00+02:00', '2026-10-12T12:00:00+02:00')['workspace']
    review = h.lifecycle(review, 'submit')['workspace']
    hidden = private(h)
    h.lifecycle(hidden, 'validate')
    expected = {published['id'], amendment['id'], review['id']}
    C = m.WorkspaceReadProjection

    def projections(kind):
        with transaction(engine) as db:
            return {(wid, audience): (stamp, value) for wid, audience, stamp, value in db.execute(
                select(C.workspace_id, C.audience, C.stamp, C.value).where(C.kind == kind))}

    assert warm_all(engine) == len(expected) + 1
    assert warm_all(engine) == 0
    warmed = projections('warm')
    assert {wid for wid, _ in warmed} == expected | {hidden['id']}
    draft_receipts = {'baseline_id', 'baseline_hash', 'event_expiry', 'fingerprint_version'}
    for (wid, _), (_, receipt) in warmed.items():
        if wid == hidden['id']:
            assert draft_receipts <= receipt.keys()
        else:
            assert draft_receipts.isdisjoint(receipt)

    path = '/api/workspaces'
    planner_roles = ('coordinator', 'peer-planner', 'approver')
    roles = (*planner_roles, 'staff')
    clients = {role: h.client(role) for role in roles}
    lists = {role: clients[role].get(path) for role in planner_roles}
    homes = {role: h.get(role, '/api/home') for role in roles}
    home_projections = projections('home')
    for role, reply in lists.items():
        assert reply.status_code == 200
        assert clients[role].get(path, headers={'If-None-Match': reply.headers['etag']}).status_code == 304
    now += timedelta(seconds=1)

    queries = []
    def observe(_conn, _cursor, statement, _params, _context, _many):
        if 'events.repeat' in statement:
            queries.append(statement)

    event.listen(engine, 'before_cursor_execute', observe)
    try:
        for role in ('peer-planner', 'approver'):
            assert clients[role].get(path, headers={'If-None-Match': lists[role].headers['etag']}).status_code == 304
        assert clients['staff'].get(path).status_code == 403
        assert {role: h.get(role, '/api/home') for role in roles} == homes
    finally:
        event.remove(engine, 'before_cursor_execute', observe)
    assert not queries
    assert projections('home') == home_projections
    changed = clients['coordinator'].get(path, headers={'If-None-Match': lists['coordinator'].headers['etag']})
    assert changed.status_code == 200
    assert {w['id'] for w in changed.json()['workspaces']} == {
        w['id'] for w in lists['coordinator'].json()['workspaces']}
    assert hidden['id'] in {w['id'] for w in changed.json()['workspaces']}
    assert warm_all(engine) == 1
    assert warm_all(engine) == 0
    current = projections('warm')
    assert {wid for (wid, audience) in current if current[wid, audience] != warmed[wid, audience]} == {hidden['id']}

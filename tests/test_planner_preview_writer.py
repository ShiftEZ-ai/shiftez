"""Synchronous impact previews roll back and leave the instance writer available."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import logging
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, func, select, text, update
from sqlalchemy.exc import OperationalError

from apps.api import commands, db as database, models as m
from apps.api.services import planner_tools, planning, planning_preparation
from tests.clock_support import freeze_clock
from tests.test_backend_scale import scale_department
from tests.test_be_wave4_draft_actions import command as move_command, pair
from tests.test_planner_tools import _assign_command


@pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
def test_preview_comparison_does_not_block_an_independent_session_save(scale_harness, database, monkeypatch):
    h = scale_harness(database)
    workspace, data, _, _ = scale_department(h)
    sid = min(data['focus_ids'])
    if database == 'pg':
        draft = h.shift(h.workspace('Independent draft', start='2026-12-06', end='2026-12-13'),
                        start='2026-12-06T08:00:00+02:00', end='2026-12-06T12:00:00+02:00',
                        people=[])['workspace']
        save = _assign_command(h, draft, h.detail(draft)['shifts'][0], h.seed['people'][0])
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [sid], 'action': 'cancel', 'reason': 'Trial change'}}
    client = h.client('coordinator')
    before = h.detail(workspace)
    freeze_clock(monkeypatch)
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text

    if database == 'h':
        # SQLite requires its database writer for the trial mutation.
        repeated = client.post('/api/planner/preview', headers=headers, json=preview)
        assert repeated.status_code == 200, repeated.text
        assert repeated.content == reference.content
        assert h.detail(workspace) == before
        return

    comparing, resume = Event(), Event()
    difference = planner_tools.difference

    def pause_comparison(*args):
        comparing.set()
        assert resume.wait(20), 'Concurrent save did not finish'
        return difference(*args)

    retry_write = commands.retry_write

    def save_with_short_budget(engine, operation, **options):
        settings = engine.get_execution_options()['rota_write_settings']
        bounded = engine.execution_options(rota_write_settings=replace(settings, command_write_budget_ms=2_000))
        return retry_write(bounded, operation, **options)

    monkeypatch.setattr(planner_tools, 'difference', pause_comparison)
    monkeypatch.setattr(commands, 'retry_write', save_with_short_budget)
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
            try:
                assert comparing.wait(20), 'Preview did not reach the comparison'
                saved = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=save)
            finally:
                resume.set()
            concurrent = result.result(timeout=20)
    assert concurrent.status_code == 200, concurrent.text
    assert concurrent.content == reference.content
    assert h.detail(workspace) == before
    assert saved.status_code == 200, saved.text


@pytest.mark.parametrize('hold_through_timeout', [False, True], ids=['release', 'timeout'])
def test_same_workspace_save_during_preview_trial(pg, monkeypatch, request, hold_through_timeout):
    # Before issue 98 the save waited on this trial and the 'timeout' case was refused with 503.
    # The case labels stay; 'release' holds the final comparison, 'timeout' holds the whole check.
    workspace = pg.shift(pg.workspace(), people=[])['workspace']
    workspace = pg.shift(workspace, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00',
                         people=[])['workspace']
    client = pg.client('coordinator')
    freeze_clock(monkeypatch)
    before = pg.detail(workspace)
    trial_shift, save_shift = before['shifts']
    person = pg.seed['people'][0]
    save = _assign_command(pg, workspace, save_shift, person)
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel', 'reason': 'Trial change'}}
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text

    engine = pg.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    budget_ms = 5_000
    engine.update_execution_options(rota_write_settings=replace(settings, command_write_budget_ms=budget_ms))
    comparing, resume = Event(), Event()
    run_preview, difference, evaluate = planner_tools.preview, planner_tools.difference, planning.evaluate

    def identify_trial(db, *args, **kwargs):
        trial_pids.append(db.scalar(text('SELECT pg_backend_pid()')))
        return run_preview(db, *args, **kwargs)

    def pause_comparison(*args):
        if not hold_through_timeout:
            comparing.set()
            assert resume.wait(15), 'Concurrent save did not finish'
        return difference(*args)

    def pause_check(*args, **kwargs):
        if hold_through_timeout and not comparing.is_set():
            comparing.set()
            assert resume.wait(15), 'Concurrent save did not finish'
        return evaluate(*args, **kwargs)

    def save_session():
        started = monotonic()
        reply = client.post('/api/commands', headers={'idempotency-key': str(uuid4())}, json=save)
        return reply, round((monotonic() - started) * 1000)

    trial_pids = []
    monkeypatch.setattr(planner_tools, 'preview', identify_trial)
    monkeypatch.setattr(planner_tools, 'difference', pause_comparison)
    monkeypatch.setattr(planning, 'evaluate', pause_check)
    with TestClient(pg.app, base_url=pg.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client, ThreadPoolExecutor(2) as pool:
        pending_preview = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
        try:
            assert comparing.wait(15), 'Preview did not finish its trial writes'
            pending_save = pool.submit(save_session)
            # Ordering, not a wall clock: the save commits within its budget while the preview stays held.
            saved, elapsed_ms = pending_save.result(timeout=budget_ms / 1000)
            preview_held = not pending_preview.done()
            with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as observer:
                waiting = observer.scalar(text("SELECT count(*) FROM pg_stat_activity "
                    "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                    "AND pg_blocking_pids(pid) && CAST(:trials AS integer[])"), {'trials': trial_pids})
        finally:
            resume.set()
        concurrent = pending_preview.result(timeout=15)

    request.node.user_properties.extend([('save_status', saved.status_code), ('save_elapsed_ms', elapsed_ms)])
    assert preview_held
    assert waiting == 0
    if hold_through_timeout:
        # The save landed during the check; the next pass reports the newer revision instead of waiting.
        assert concurrent.status_code == 409, concurrent.text
        assert concurrent.json()['error']['code'] == 'STALE_REVISION'
    else:
        # The comparison's snapshot predates the save, so its reply is unchanged.
        assert concurrent.status_code == 200, concurrent.text
        assert concurrent.content == reference.content
    assert saved.status_code == 200, saved.text
    detail = pg.detail(workspace)
    assert detail['workspace']['revision'] == before['workspace']['revision'] + 1
    assert detail['workspace']['content_revision'] == before['workspace']['content_revision'] + 1
    assert detail['shifts'][0] == trial_shift
    assert detail['shifts'][1]['revision'] == save_shift['revision'] + 1
    assert [row['person_id'] for row in detail['shifts'][1]['participants']] == [person]
    assert [row['id'] for row in detail['shifts']] == [trial_shift['id'], save_shift['id']]
    with engine.connect() as observer:
        assert observer.scalar(select(func.count()).select_from(m.ChangeSet).where(
            m.ChangeSet.workspace_id == workspace['id'],
            m.ChangeSet.resulting_content_revision > before['workspace']['content_revision'])) == 1


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_same_rota_shift_creation_gets_the_writer_while_preview_computes(h, monkeypatch, request, caplog):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    trial_shift, = h.detail(workspace)['shifts']
    client = h.client('coordinator')
    freeze_clock(monkeypatch)
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel', 'reason': 'Trial change'}}
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=preview)
    assert reference.status_code == 200, reference.text
    before = h.detail(workspace)

    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    # A save that waited past this budget would be refused with 503 COMMAND_WRITE_TIMEOUT.
    engine.update_execution_options(rota_write_settings=replace(settings, command_write_budget_ms=5_000))
    computing, resume = Event(), Event()
    evaluate = planning.evaluate
    open_transactions = []

    def pause_first_check(*args, **kwargs):
        if not computing.is_set():
            if engine.dialect.name == 'postgresql':
                with engine.connect() as observer:
                    open_transactions.append(observer.scalar(text(
                        "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                        "AND pid <> pg_backend_pid() AND state LIKE 'idle in transaction%'")))
            computing.set()
            assert resume.wait(20), 'The concurrent save did not finish'
        return evaluate(*args, **kwargs)

    monkeypatch.setattr(planning, 'evaluate', pause_first_check)
    caplog.set_level(logging.INFO, logger='rota.db')
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers={**client.headers, **headers}) as preview_client, ThreadPoolExecutor(1) as pool:
        pending = pool.submit(preview_client.post, '/api/planner/preview', json=preview)
        try:
            assert computing.wait(20), 'The preview did not start its check'
            save_log_start = len(caplog.records)
            created = h.shift(workspace, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00', people=[])
            # Ordering, not a wall clock: the save finished while the preview check was still paused.
            computed_after_save = not pending.done()
        finally:
            resume.set()
        stale = pending.result(timeout=20)

    assert computed_after_save
    # No preview transaction stayed open while its check computed.
    assert open_transactions == ([0] if engine.dialect.name == 'postgresql' else [])
    acquired, = [row for row in caplog.records[save_log_start:] if row.message == 'write_lock_acquired'
                 and getattr(row, 'command_kind', None) == 'shift.create']
    request.node.user_properties.append(('save_writer_wait_ms', acquired.lock_wait_ms))
    assert created['workspace']['revision'] == workspace['revision'] + 1
    # The preview was of the earlier revision; it reports that instead of saving or waiting.
    assert stale.status_code == 409, stale.text
    assert stale.json()['error']['code'] == 'STALE_REVISION', stale.text
    detail = h.detail(workspace)
    assert detail['shifts'][0] == trial_shift
    assert len(detail['shifts']) == 2
    with engine.connect() as observer:
        assert observer.scalar(select(func.count()).select_from(m.ChangeSet).where(
            m.ChangeSet.workspace_id == workspace['id'],
            m.ChangeSet.resulting_content_revision > before['workspace']['content_revision'])) == 1
    current = {**preview, 'expected_revision': detail['workspace']['revision']}
    again = client.post('/api/planner/preview', headers=headers, json=current)
    assert again.status_code == 200, again.text
    assert again.json()['impact']['changes'] == reference.json()['impact']['changes']
    assert h.detail(workspace) == detail


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_prepared_preview_matches_the_single_trial_preview(h, monkeypatch):
    workspace, source, target = pair(h)
    person = h.seed['people'][1]
    before = h.detail(workspace)
    shift_fields = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
    previews = [
        {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'shift_ids': [source['id']], 'action': 'cancel', 'reason': 'Trial change'}},
        _assign_command(h, workspace, target, person),
        move_command(workspace, source, target),
        {'kind': 'shift.copy', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], 'shift_ids': [source['id']], 'offset_days': 2, 'reason': 'Trial copy'}},
        {'kind': 'shift.create', 'expected_revision': workspace['revision'], 'payload': {
            'workspace_id': workspace['id'], **{key: source[key] for key in shift_fields},
            'start': '2026-10-06T08:00:00+02:00', 'end': '2026-10-06T12:00:00+02:00',
            'participants': [{'person_id': person, 'start': '2026-10-06T08:00:00+02:00',
                              'end': '2026-10-06T12:00:00+02:00'}]}},
    ]
    client = h.client('coordinator')
    freeze_clock(monkeypatch)
    headers = {'accept-encoding': 'identity'}

    def numbered_id(db):
        # Both routes then name the trial's new rows alike, so even content hashes must match.
        db.info['_test_next_id'] = db.info.get('_test_next_id', 0) + 1
        return str(uuid5(NAMESPACE_URL, 'preview-trial:%d' % db.info['_test_next_id']))

    monkeypatch.setattr(planning, 'command_id', numbered_id)
    prepared = [client.post('/api/planner/preview', headers=headers, json=value) for value in previews]
    # The earlier route: one trial whose checks compute inside the rolled-back savepoint.
    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', lambda _kind, attempt, **_: attempt(None, True))
    single = [client.post('/api/planner/preview', headers=headers, json=value) for value in previews]
    for value, new, old in zip(previews, prepared, single):
        assert (new.status_code, old.status_code) == (200, 200), (value['kind'], new.text, old.text)
        assert new.content == old.content, value['kind']
        # The after-state was kept before rollback; a read after rollback would show no change.
        assert any(new.json()['impact']['counts'].values()), value['kind']
    assert h.detail(workspace) == before


@pytest.mark.parametrize('attempts_in_conflict', [1, 3], ids=['recover', 'exhausted'])
def test_preview_returns_a_retriable_response_when_serialization_retries_are_exhausted(
        pg, monkeypatch, attempts_in_conflict):
    workspace = pg.shift(pg.workspace())['workspace']
    before = pg.detail(workspace)
    shift_id = before['shifts'][0]['id']
    preview = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [shift_id], 'action': 'cancel', 'reason': 'Trial change'}}
    client = pg.client('coordinator')
    freeze_clock(monkeypatch)
    reference = client.post('/api/planner/preview', json=preview)
    assert reference.status_code == 200, reference.text

    engine = pg.app.state.engine
    workspace_content = planner_tools.workspace_content
    conflicts = []

    def change_row_version(db, workspace):
        content = workspace_content(db, workspace)
        if len(conflicts) < attempts_in_conflict:
            # The backend replaces the row version after the preview has read its snapshot.
            with engine.begin() as other:
                other.execute(update(m.Shift).where(m.Shift.id == shift_id).values(revision=m.Shift.revision))
        return content

    def capture_conflict(context):
        if getattr(context.original_exception, 'sqlstate', None) == '40001':
            conflicts.append(True)

    monkeypatch.setattr(planner_tools, 'workspace_content', change_row_version)
    event.listen(engine, 'handle_error', capture_conflict)
    try:
        response = client.post('/api/planner/preview', json=preview)
    finally:
        event.remove(engine, 'handle_error', capture_conflict)
    assert len(conflicts) == attempts_in_conflict
    if attempts_in_conflict == 1:
        assert response.status_code == 200, response.text
        assert response.content == reference.content
    else:
        assert response.status_code == 503, response.text
        assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    assert pg.detail(workspace) == before


@pytest.mark.parametrize('sqlstates, passes, outcome', [
    (['40001'], 2, 'replayed'),
    (['40P01', '40001', '40001'], 3, 'timeout'),
    (['08006'], 1, 'raised'),
], ids=['conflict-restarts', 'conflicts-exhausted', 'other-error-raises'])
def test_preparation_restarts_only_on_serialization_conflicts(sqlstates, passes, outcome):
    attempts = []

    def attempt(plan, replay):
        attempts.append(replay)
        if len(attempts) <= len(sqlstates):
            raise OperationalError('synthetic', {}, SimpleNamespace(sqlstate=sqlstates[len(attempts) - 1]))
        return 'replayed' if replay else None

    if outcome == 'replayed':
        assert planning_preparation.prepare_then_replay('shift.action', attempt) == 'replayed'
    else:
        with pytest.raises(database.DatabaseWriteTimeout if outcome == 'timeout' else OperationalError):
            planning_preparation.prepare_then_replay('shift.action', attempt)
    # Each restart begins a fresh preparation pass; a non-conflict error is never retried.
    assert attempts.count(False) == passes


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_preview_checks_share_one_deadline(h, monkeypatch):
    workspace, source, target = pair(h)
    before = h.detail(workspace)
    client = h.client('coordinator')
    budget_ms = h.app.state.engine.get_execution_options()['rota_write_settings'].command_write_budget_ms
    clock = [0.0]
    evaluate = planning.evaluate
    completed = []

    def spend_check_time(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        completed.append(True)
        # Each check alone fits a budget; together they do not.
        clock[0] += budget_ms * 0.6 / 1000
        return result

    with monkeypatch.context() as patch:
        patch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
        patch.setattr(planning, 'evaluate', spend_check_time)
        response = client.post('/api/planner/preview', json=move_command(workspace, source, target))

    assert len(completed) == 2
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    assert h.detail(workspace) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_command_write_shares_the_preparation_deadline(h, monkeypatch):
    workspace, source, target = pair(h)
    before = h.detail(workspace)
    client = h.client('coordinator')
    budget_ms = h.app.state.engine.get_execution_options()['rota_write_settings'].command_write_budget_ms
    clock = [0.0]
    retry_write = commands.retry_write
    writes = []

    def start_final_write(*args, **kwargs):
        # Preparation used the whole budget, so the save has none left.
        writes.append(kwargs.get('deadline'))
        clock[0] += budget_ms / 1000
        return retry_write(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
        patch.setattr(commands, 'retry_write', start_final_write)
        response = client.post('/api/commands', json=move_command(workspace, source, target),
                               headers={'idempotency-key': str(uuid4())})

    assert writes == [budget_ms / 1000]
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    assert h.detail(workspace) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_preview_only_builds_impact_on_replay(h, monkeypatch):
    workspace, source, target = pair(h)
    before = h.detail(workspace)
    run_preview, difference, content = planner_tools.preview, planner_tools.difference, planner_tools.workspace_content
    passes, comparisons, reads = [], [], []

    def remember_pass(db, actor, command, plan=None, *, replay=False):
        passes.append(replay)
        result = run_preview(db, actor, command, plan, replay=replay)
        if not replay:
            assert result is None, 'Preparation has no reply to return'
        return result

    def compare(*args):
        comparisons.append(passes[-1])
        return difference(*args)

    def read_content(*args):
        reads.append(passes[-1])
        return content(*args)

    monkeypatch.setattr(planner_tools, 'preview', remember_pass)
    monkeypatch.setattr(planner_tools, 'difference', compare)
    monkeypatch.setattr(planner_tools, 'workspace_content', read_content)
    response = h.client('coordinator').post('/api/planner/preview', json=move_command(workspace, source, target))

    assert response.status_code == 200, response.text
    assert passes.count(False) >= 2 and passes[-1] is True
    assert comparisons == reads == [True]
    assert response.json()['impact']['counts']['changed'] == 2
    assert h.detail(workspace) == before


def _hold_the_rota(h, workspace_id, holder, start, *, until_done=False, seconds=30):
    """Hold the rota as a same-rota writer does while `start()` previews it, until the preview shows it waits out
    the writer past one lock limit, or with `until_done` until it ends. State, not a timer; `seconds` bounds a failure.

    PostgreSQL: two passes were refused at the lock limit, so each waited one limit and the next began afresh.
    SQLite: the pass waits for the writer with a busy limit beyond the lock limit, and an ordinary write given the
    lock limit is refused meanwhile. Returns the pending preview and whether it was still waiting at the release."""
    engine = h.app.state.engine
    postgres = engine.dialect.name == 'postgresql'
    lock_limit = engine.get_execution_options()['rota_write_settings'].command_lock_timeout_ms
    holding_thread, progress, refusals, waiting = get_ident(), Event(), [], []

    def refused(context):
        if getattr(context.original_exception, 'sqlstate', None) == '55P03':
            refusals.append(True)
            progress.set()

    def writer_wait(connection, _cursor, statement, *_):
        limits = (connection.info.get('rota_write') or {}).get('limits')
        if statement == 'BEGIN IMMEDIATE' and get_ident() != holding_thread and limits and limits[0] > lock_limit:
            waiting.append(limits[0])
            progress.set()

    def outlasted_a_lock_limit():
        if postgres:
            return len(refusals) >= 2
        if not waiting:
            return False
        with engine.connect() as ordinary:
            busy = ordinary.exec_driver_sql('PRAGMA busy_timeout').scalar()
            ordinary.exec_driver_sql(f'PRAGMA busy_timeout={lock_limit}')
            try:
                with pytest.raises(OperationalError, match='locked'):
                    ordinary.exec_driver_sql('BEGIN IMMEDIATE')
            finally:
                ordinary.exec_driver_sql(f'PRAGMA busy_timeout={busy}')
        return True

    event.listen(engine, 'handle_error', refused)
    event.listen(engine, 'before_cursor_execute', writer_wait)
    try:
        with engine.begin() as other:
            # A lock only, or a committed write, as a finished check stores.
            if postgres:
                other.execute(text('SELECT id FROM workspaces WHERE id = :id FOR UPDATE'), {'id': workspace_id})
            else:
                other.exec_driver_sql('BEGIN IMMEDIATE')
            if holder == 'write':
                other.execute(text('UPDATE workspaces SET validation = validation WHERE id = :id'), {'id': workspace_id})
            elif holder == 'change':
                # A writer that changes the rota: a later pass must refuse the impact as stale.
                other.execute(text('UPDATE workspaces SET revision = revision + 1 WHERE id = :id'), {'id': workspace_id})
            pending = start()
            pending.add_done_callback(lambda _: progress.set())
            deadline = monotonic() + seconds
            while monotonic() < deadline:
                progress.clear()
                if pending.done() or not until_done and outlasted_a_lock_limit():
                    break
                progress.wait(deadline - monotonic())
            held = not pending.done()
    finally:
        event.remove(engine, 'handle_error', refused)
        event.remove(engine, 'before_cursor_execute', writer_wait)
    return pending, held


def _short_limits(h, monkeypatch, **limits):
    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    # Engine options are immutable; restore the original set when the test ends.
    monkeypatch.setattr(engine, '_execution_options',
                        engine._execution_options.union({'rota_write_settings': replace(settings, **limits)}))


def _count_lock_refusals(engine, sqlstate='55P03'):
    refusals = []

    def remember(context):
        if getattr(context.original_exception, 'sqlstate', None) == sqlstate:
            refusals.append(True)

    event.listen(engine, 'handle_error', remember)
    return refusals, lambda: event.remove(engine, 'handle_error', remember)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('holder', ['lock', 'write'])
def test_preview_waits_out_a_same_rota_writer_past_the_lock_limit(h, monkeypatch, holder):
    freeze_clock(monkeypatch)
    workspace = h.shift(h.workspace(), people=[])['workspace']
    trial_shift, = h.detail(workspace)['shifts']
    command = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel',
        'reason': 'Trial change'}}
    client = h.client('coordinator')
    headers = {'accept-encoding': 'identity'}
    reference = client.post('/api/planner/preview', headers=headers, json=command)
    assert reference.status_code == 200, reference.text
    before = h.detail(workspace)
    engine = h.app.state.engine
    postgres = engine.dialect.name == 'postgresql'
    # Test-local: an ordinary statement gives up on a row lock after 100 ms.
    _short_limits(h, monkeypatch, command_lock_timeout_ms=100)
    lock_limits = []
    preview = planner_tools.preview

    def observe_limit(db, *args, **kwargs):
        if postgres:
            lock_limits.append(db.scalar(text('SHOW lock_timeout')))
        return preview(db, *args, **kwargs)

    monkeypatch.setattr(planner_tools, 'preview', observe_limit)
    refusals, stop_counting = _count_lock_refusals(engine)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                        headers={**client.headers, **headers}) as preview_client, ThreadPoolExecutor(1) as pool:
            pending, held = _hold_the_rota(
                h, workspace['id'], holder, lambda: pool.submit(preview_client.post, '/api/planner/preview', json=command))
            response = pending.result(timeout=60)
    finally:
        stop_counting()

    assert held, 'The preview finished while the rota was still held'
    assert response.status_code == 200, response.text
    shown = lambda reply: (reply['source_fingerprint'], reply['impact'], reply['counts'], reply['committed'])
    assert shown(response.json()) == shown(reference.json())
    if postgres:
        # Each pass kept the configured lock limit; a refused pass began again on a fresh snapshot.
        assert set(lock_limits) == {'100ms'}, lock_limits
        assert refusals and len(lock_limits) > len(refusals), (lock_limits, refusals)
    assert h.detail(workspace) == before


def _cancel_the_trial_shift(h):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    trial_shift, = h.detail(workspace)['shifts']
    return workspace, {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel',
        'reason': 'Trial change'}}


def _remember_deadlines(monkeypatch, *modules):
    """Record the request's deadline and the deadline of every transaction ``modules`` start."""
    write_deadline, requested, used = planning_preparation.write_deadline, [], []

    def remember_request_deadline(*args, **kwargs):
        requested.append(write_deadline(*args, **kwargs))
        return requested[-1]

    def remembering(transaction):
        def remember(*args, **kwargs):
            used.append(kwargs.get('deadline'))
            return transaction(*args, **kwargs)
        return remember

    monkeypatch.setattr(planning_preparation, 'write_deadline', remember_request_deadline)
    for module in modules:
        monkeypatch.setattr(module, 'transaction', remembering(module.transaction))
    return requested, used


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_preview_lock_refusals_repeat_until_the_request_deadline(h, monkeypatch):
    from apps.api import main

    workspace, command = _cancel_the_trial_shift(h)
    client = h.client('coordinator')
    reference = client.post('/api/planner/preview', json=command)
    assert reference.status_code == 200, reference.text
    before = h.detail(workspace)
    engine = h.app.state.engine
    postgres = engine.dialect.name == 'postgresql'
    # Test-local: a row lock is refused after 100 ms, and the whole request has 700 ms.
    lock_limit_ms, budget_ms = 100, 700
    configured = engine._execution_options
    _short_limits(h, monkeypatch, command_lock_timeout_ms=lock_limit_ms, command_write_budget_ms=budget_ms)
    preview_pass, preview = planning_preparation.preview_pass, planner_tools.preview
    pass_deadlines, pass_starts, lock_waits = [], [], []

    def remember_lock_limit(connection, *_):
        if limits := (connection.info.get('rota_write') or {}).get('limits'):
            lock_waits.append((database.time.monotonic(), limits[0]))

    def remember_pass_deadline(*args, **kwargs):
        pass_deadlines.append(kwargs.get('deadline'))
        return preview_pass(*args, **kwargs)

    def remember_pass_start(*args, **kwargs):
        pass_starts.append(database.time.monotonic())
        return preview(*args, **kwargs)

    requested, used = _remember_deadlines(monkeypatch, main)
    monkeypatch.setattr(planning_preparation, 'preview_pass', remember_pass_deadline)
    monkeypatch.setattr(planner_tools, 'preview', remember_pass_start)
    refusals, stop_counting = _count_lock_refusals(engine)
    cancellations, stop_counting_cancellations = _count_lock_refusals(engine, '57014')
    event.listen(engine, 'before_cursor_execute', remember_lock_limit)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                        headers=client.headers) as preview_client, ThreadPoolExecutor(1) as pool:
            pending, held = _hold_the_rota(
                h, workspace['id'], 'lock', lambda: pool.submit(preview_client.post, '/api/planner/preview', json=command),
                until_done=True)
            response = pending.result(timeout=60)
    finally:
        event.remove(engine, 'before_cursor_execute', remember_lock_limit)
        stop_counting_cancellations()
        stop_counting()

    # Ordering, not a wall clock: the request gave up while the rota was still held.
    assert not held
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    # One budget for the request, never renewed: admission and every pass ran under it.
    deadline, = requested
    assert deadline in used, used
    assert pass_deadlines and set(pass_deadlines) == {deadline}, (pass_deadlines, deadline)
    # No late pass: no pass, and no statement of one, began after the deadline.
    assert all(start < deadline for start in pass_starts), (pass_starts, deadline)
    assert lock_waits and all(at < deadline for at, _ in lock_waits), (lock_waits, deadline)
    if postgres:
        # Passes repeated after real lock refusals until the budget ran out: every pass but the last waited one 100 ms
        # limit and was refused (55P03), and the next began afresh on a new snapshot. The last pass alone could end
        # otherwise, given less than a limit: cancelled at the deadline (57014), or refused before its waiting
        # statement began. How many passes fit 700 ms depends on the runner; this relation does not.
        assert max(limit for _, limit in lock_waits) <= lock_limit_ms, lock_waits
        assert len(pass_starts) >= 2 and refusals, (pass_starts, refusals)
        assert len(pass_starts) - 1 <= len(refusals) <= len(pass_starts), (pass_starts, refusals)
        assert len(refusals) + len(cancellations) <= len(pass_starts) and len(cancellations) <= 1, (
            pass_starts, refusals, cancellations)
    else:
        # SQLite's single writer: the pass waited for it no longer than the time left.
        assert max(limit for _, limit in lock_waits) <= budget_ms, lock_waits
    # Nothing changed, and with the rota released and the configured limits back, the same preview succeeds again.
    assert h.detail(workspace) == before
    monkeypatch.setattr(engine, '_execution_options', configured)
    recovered = client.post('/api/planner/preview', json=command)
    assert recovered.status_code == 200, recovered.text
    shown = lambda reply: (reply['source_fingerprint'], reply['impact'], reply['counts'], reply['committed'])
    assert shown(recovered.json()) == shown(reference.json())
    assert h.detail(workspace) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_preview_lock_wait_ends_at_the_request_deadline_first(h, monkeypatch):
    workspace = h.shift(h.workspace(), people=[])['workspace']
    trial_shift, = h.detail(workspace)['shifts']
    command = {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [trial_shift['id']], 'action': 'cancel',
        'reason': 'Trial change'}}
    client = h.client('coordinator')
    assert client.post('/api/planner/preview', json=command).status_code == 200
    before = h.detail(workspace)
    engine = h.app.state.engine
    # Test-local: the lock limit outlasts the request's whole budget, so only the deadline can end its wait.
    lock_limit_ms, budget_ms = 10_000, 700
    _short_limits(h, monkeypatch, command_lock_timeout_ms=lock_limit_ms, command_write_budget_ms=budget_ms)
    write_deadline, preview_pass, preview = (planning_preparation.write_deadline, planning_preparation.preview_pass,
                                             planner_tools.preview)
    request_deadlines, pass_deadlines, pass_starts, lock_limits = [], [], [], []

    def remember_lock_limit(connection, *_):
        if limits := (connection.info.get('rota_write') or {}).get('limits'):
            lock_limits.append(limits[0])

    def remember_request_deadline(*args, **kwargs):
        request_deadlines.append(write_deadline(*args, **kwargs))
        return request_deadlines[-1]

    def remember_pass_deadline(*args, **kwargs):
        pass_deadlines.append(kwargs.get('deadline'))
        return preview_pass(*args, **kwargs)

    def remember_pass_start(*args, **kwargs):
        pass_starts.append(database.time.monotonic())
        return preview(*args, **kwargs)

    monkeypatch.setattr(planning_preparation, 'write_deadline', remember_request_deadline)
    monkeypatch.setattr(planning_preparation, 'preview_pass', remember_pass_deadline)
    monkeypatch.setattr(planner_tools, 'preview', remember_pass_start)
    refusals, stop_counting = _count_lock_refusals(engine)
    cancellations, stop_counting_cancellations = _count_lock_refusals(engine, '57014')
    event.listen(engine, 'before_cursor_execute', remember_lock_limit)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                        headers=client.headers) as preview_client, ThreadPoolExecutor(1) as pool:
            # A wait bounded only by the lock limit would still be waiting when the hold ends.
            pending, held = _hold_the_rota(
                h, workspace['id'], 'lock', lambda: pool.submit(preview_client.post, '/api/planner/preview', json=command),
                until_done=True, seconds=lock_limit_ms / 2000)
            response = pending.result(timeout=60)
    finally:
        event.remove(engine, 'before_cursor_execute', remember_lock_limit)
        stop_counting_cancellations()
        stop_counting()

    # Ordering, not a wall clock: the request gave up while the rota was still held.
    assert not held
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'DATABASE_READ_TIMEOUT'
    # One budget for the request, never renewed: every pass ran under it, and none began after it ended.
    deadline, = request_deadlines
    assert pass_deadlines and set(pass_deadlines) == {deadline}, (pass_deadlines, deadline)
    assert all(start < deadline for start in pass_starts), (pass_starts, deadline)
    # Every wait was cut to the time left, never the configured lock limit.
    assert lock_limits and max(lock_limits) <= budget_ms < lock_limit_ms, lock_limits
    if engine.dialect.name == 'postgresql':
        # Both limits were the time left; the statement's began first, so PostgreSQL cancelled the one pass at the
        # deadline (57014) rather than refusing its lock (55P03), and no pass followed.
        assert (len(pass_starts), cancellations, refusals) == (1, [True], []), (pass_starts, cancellations, refusals)
    assert h.detail(workspace) == before


@pytest.mark.postgres
def test_a_real_write_keeps_its_lock_refusal(pg, monkeypatch):
    from apps.api import db as database

    workspace = pg.workspace()
    engine = pg.app.state.engine
    # Test-local: the lock limit ends long before the write's budget.
    _short_limits(pg, monkeypatch, command_lock_timeout_ms=100, command_write_budget_ms=60_000)
    calls, lock_limits = [], []

    def write(db):
        calls.append(True)
        db.execute(update(m.Workspace).where(m.Workspace.id == workspace['id']).values(validation=m.Workspace.validation))

    def remember_lock_limit(connection, *_):
        if limits := (connection.info.get('rota_write') or {}).get('limits'):
            lock_limits.append(limits[0])

    refusals, stop_counting = _count_lock_refusals(engine)
    event.listen(engine, 'before_cursor_execute', remember_lock_limit)
    try:
        with engine.begin() as other:
            other.execute(text('SELECT id FROM workspaces WHERE id = :id FOR UPDATE'), {'id': workspace['id']})
            with pytest.raises(database.DatabaseWriteTimeout):
                database.retry_write(engine, write, serialize=False)
    finally:
        event.remove(engine, 'before_cursor_execute', remember_lock_limit)
        stop_counting()
    # PostgreSQL refused the row lock at the configured limit, not at the deadline.
    assert refusals == [True] and set(lock_limits) == {100}, (refusals, lock_limits)
    # Only rolled-back preview passes start again; a write that could commit is refused once.
    assert calls == [True]


@pytest.mark.parametrize('kind, payload, staged', [
    ('shift.action', {}, True),
    ('workspace.publish', {}, False),
    ('workspace.merge.apply', {}, False),
    ('workspace.merge.apply', {'background': False}, True),
    ('workspace.approve', {'decisions': [{'accept': True}]}, False),
    ('workspace.approve', {'decisions': [{'accept': False}]}, True),
    ('workspace.approve', {'rejected_review_item_ids': ['item']}, True),
    ('workspace.validate', {}, False),
])
def test_one_deadline_covers_the_commands_that_prepare_their_checks(kind, payload, staged):
    assert planning_preparation.may_stage(SimpleNamespace(kind=kind, payload=payload)) is staged


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_staged_command_carries_one_deadline_from_admission_to_its_save(h, monkeypatch):
    workspace, command = _cancel_the_trial_shift(h)
    client = h.client('coordinator')
    retry_write, writes = commands.retry_write, []

    def remember_write(*args, **kwargs):
        writes.append(kwargs.get('deadline'))
        return retry_write(*args, **kwargs)

    requested, used = _remember_deadlines(monkeypatch, commands)
    monkeypatch.setattr(commands, 'retry_write', remember_write)
    response = client.post('/api/commands', json=command, headers={'idempotency-key': str(uuid4())})

    assert response.status_code == 200, response.text
    # Admission, every preparation pass and the save all ran under the one deadline the request began with.
    deadline, = requested
    assert used and set(used) == {deadline}, (used, deadline)
    assert writes == [deadline], (writes, deadline)


# PostgreSQL only: on SQLite the held writer also blocks the request's rate-limit write before the command starts.
@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_command_preparation_ends_at_the_request_deadline_first(h, monkeypatch):
    workspace, command = _cancel_the_trial_shift(h)
    client = h.client('coordinator')
    before = h.detail(workspace)
    engine = h.app.state.engine
    # Test-local: the lock limit outlasts the request's whole budget, so only the deadline can end its wait.
    lock_limit_ms, budget_ms = 10_000, 700
    _short_limits(h, monkeypatch, command_lock_timeout_ms=lock_limit_ms, command_write_budget_ms=budget_ms)
    read_waits = []

    def remember_read_limit(connection, *_):
        if limits := (connection.info.get('rota_read_deadline') or {}).get('limits'):
            read_waits.append((database.time.monotonic(), limits[0]))

    requested, used = _remember_deadlines(monkeypatch, commands)
    refusals, stop_counting = _count_lock_refusals(engine)
    cancellations, stop_counting_cancellations = _count_lock_refusals(engine, '57014')
    event.listen(engine, 'before_cursor_execute', remember_read_limit)
    try:
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                        headers=client.headers) as command_client, ThreadPoolExecutor(1) as pool:
            # A preparation bounded only by the lock limit would still be waiting when the hold ends.
            pending, held = _hold_the_rota(
                h, workspace['id'], 'lock', lambda: pool.submit(
                    command_client.post, '/api/commands', json=command, headers={'idempotency-key': str(uuid4())}),
                until_done=True, seconds=lock_limit_ms / 2000)
            response = pending.result(timeout=60)
    finally:
        event.remove(engine, 'before_cursor_execute', remember_read_limit)
        stop_counting_cancellations()
        stop_counting()

    assert not held
    assert response.status_code == 503, response.text
    assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    # One deadline from the admission checkout through every preparation pass; the save never began.
    deadline, = requested
    assert used and set(used) == {deadline}, (used, deadline)
    if engine.dialect.name == 'postgresql':
        # Preparation is a read, not the instance writer, yet each statement waited no longer than the time left,
        # never the 10 s lock limit; PostgreSQL cancelled the waiting statement at the deadline.
        assert read_waits and max(limit for _, limit in read_waits) <= budget_ms < lock_limit_ms, read_waits
        assert all(at < deadline for at, _ in read_waits), (read_waits, deadline)
        assert (cancellations, refusals) == ([True], []), (cancellations, refusals)
    assert h.detail(workspace) == before

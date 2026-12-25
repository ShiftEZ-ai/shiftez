"""Synchronous impact previews roll back and leave the instance writer available."""
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import contextmanager, suppress
from dataclasses import replace
import logging
import sqlite3
import sys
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
    trial_evidence = planner_tools.trial_evidence
    conflicts = []

    def change_row_version(db, actor, workspace):
        evidence = trial_evidence(db, actor, workspace)
        if len(conflicts) < attempts_in_conflict:
            # The backend replaces the row version after the trial has read its snapshot, before it writes.
            with engine.begin() as other:
                other.execute(update(m.Shift).where(m.Shift.id == shift_id).values(revision=m.Shift.revision))
        return evidence

    def capture_conflict(context):
        if getattr(context.original_exception, 'sqlstate', None) == '40001':
            conflicts.append(True)

    monkeypatch.setattr(planner_tools, 'trial_evidence', change_row_version)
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

    pending = None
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
        # Released, the preview runs its remaining statements, and SQLAlchemy walks an engine's listeners without a
        # lock: removing one meanwhile fails that statement ("deque mutated during iteration"). `timeout` bounds a hang.
        if pending is not None:
            wait([pending], timeout=60)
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


@contextmanager
def _budget_spent_behind_the_held_rota(monkeypatch, engine):
    """After ``clock.hold()``, the request's budget stands still until it is about to wait for the held rota, so
    nothing before that wait (admission on a slow or stalled machine) can spend it. The wait itself is real time."""
    from tests.test_bounded_checkout import _controlled_clock
    clock, reached = _controlled_clock(monkeypatch), []

    def about_to_wait(_connection, _cursor, statement, *_):
        # SQLite waits for its one writer; on PostgreSQL the trial's first row that refers to the rota waits for its lock.
        if statement == 'BEGIN IMMEDIATE' or statement.startswith('INSERT INTO change_sets '):
            reached.append(statement)
            clock.run()

    event.listen(engine, 'before_cursor_execute', about_to_wait)
    try:
        yield clock
        assert reached, 'The request ended before it waited for the held rota'
    finally:
        event.remove(engine, 'before_cursor_execute', about_to_wait)


# How far before its deadline a request that ran out of time may end: PostgreSQL arms each limit in whole
# milliseconds, cut down from the time left, so it can fire a little early. Never used to widen a limit.
EXHAUSTION_TOLERANCE = 0.02


def _original_deadline(trace, budget_ms):
    """The one deadline the request ran under: started once, with its whole budget, before any transaction, never renewed.

    Measured where the server starts it. A runner can pause between the client's send and that moment for longer than
    any tolerance, and that wait is no part of the budget. Work before the deadline shows as a transaction without one."""
    assert trace['deadlines'] and None not in trace['deadlines'], 'missing deadline: a transaction ran without one'
    deadlines, starts = set(trace['deadlines']), trace['deadline_starts']
    assert len(deadlines) == 1, f'renewed: the request ran under {len(deadlines)} deadlines'
    assert len(starts) == 1, f'renewed: the request started {len(starts)} deadlines'
    (deadline,), ((before, after),) = deadlines, starts
    assert before + budget_ms / 1000 <= deadline <= after + budget_ms / 1000, ('not the original budget', deadline - before)
    return deadline


def _assert_lock_refusals_until_the_budget_ran_out(trace, *, budget_ms, lock_limit_ms):
    """The relation a preview behind a held rota must show, from its recorded transactions and events.

    ``trace``: ``deadline_starts`` ([before, after] each time the request started a deadline), ``finished`` (when it was
    answered), ``deadlines`` (the deadline of every transaction it started, None for one without), ``passes``
    ([transaction, began]), ``statements`` ([transaction, began, bounded], every statement the request sent but a
    rollback, through SQLAlchemy or straight to the driver; ``bounded`` is whether a deadline was in force for it),
    ``refusals`` ([transaction, statement began, refused, lock limit ms]), ``cancellations`` ([transaction, at]),
    ``standstills`` ([since, until] each time the process could not run) and the reply's ``status`` and ``code``."""
    deadline = _original_deadline(trace, budget_ms)
    started = trace['deadline_starts'][0][0]

    def late(at):
        """How long after the deadline, without the time in which the process stood still."""
        return at - deadline - sum(max(0, min(until, at) - max(since, deadline)) for since, until in trace['standstills'])

    assert all(bounded for *_, bounded in trace['statements']), (
        'missing deadline state: a request statement ran with no write or read deadline')
    passes, refusals = trace['passes'], trace['refusals']
    began = dict(passes)
    assert len(began) == len(passes), 'two passes shared a transaction'
    assert all(at < deadline for _, at in passes), 'late retry: a pass began after the deadline'
    assert trace['statements'] and all(at < deadline for _, at, _ in trace['statements']), (
        'late statement: a statement began after the deadline')
    assert len(refusals) >= 2, (f'aborted early: {len(refusals)} lock refusal(s) before giving up', {
        'passes_from_start': [round(at - started, 3) for _, at in passes],
        'refusals_from_start': [(round(since - started, 3), round(at - started, 3)) for _, since, at, _ in refusals],
        'deadline_from_start': round(deadline - started, 3), 'finished_from_start': round(trace['finished'] - started, 3)})
    refused_in = [transaction for transaction, *_ in refusals]
    assert len(set(refused_in)) == len(refused_in), 'two refusals in one transaction'
    for transaction, waiting_since, at, limit in refusals:
        assert transaction in began, 'a refusal outside any preview pass'
        assert limit == lock_limit_ms, f'refused under a {limit} ms lock limit'
        assert at - waiting_since >= lock_limit_ms / 1000 - 0.005, 'refused before waiting its lock limit'
        # The lock limit is whole while more than that is left, so the last wait can end just after the deadline.
        assert waiting_since < deadline, 'a lock wait began after the deadline'
        assert late(at) <= database._REPLY_ALLOWANCE, ('refused after the reply allowance', late(at))
    for (_, _, refused, _), (following, *_) in zip(refusals, refusals[1:]):
        assert began[following] > refused, 'a pass began before the previous one was refused'
    # Every pass but the last was refused; the last ended when the time ran out.
    assert len(refusals) >= len(passes) - 1, 'a pass ended without a refusal while time was left'
    assert len(trace['cancellations']) <= 1 and all(
        transaction == passes[-1][0] for transaction, _ in trace['cancellations']), 'cancelled before the last pass'
    assert (trace['status'], trace['code']) == (503, 'DATABASE_READ_TIMEOUT'), (trace['status'], trace['code'])
    assert trace['finished'] >= deadline - EXHAUSTION_TOLERANCE, 'aborted early: answered before the time ran out'
    # The rollback and cleanup that follow the deadline share one reply allowance; then the request answers.
    assert late(trace['finished']) <= database._REPLY_ALLOWANCE + RESPONSE_SLACK, (
        'late answer', trace['finished'] - deadline, 'without standstills', late(trace['finished']))


# Scheduling and response delivery on a shared runner after the request's last allowance; never widens a limit.
RESPONSE_SLACK = 0.15
# A thread that sleeps for WATCH seconds and wakes this much later could not run; nor could any other of the process.
WATCH, STANDSTILL = 0.005, 0.05


def _note_late_wakeups(now, wait, found):
    """Until ``wait``, a sleep of WATCH, says that it is over: add [since, until] to ``found`` for each wake-up too late."""
    last, ended = now(), False
    while not ended:
        ended = wait()
        at = now()
        if at - last > STANDSTILL:
            found.append((last + WATCH, at))
        last = at


@contextmanager
def _standstills(now):
    """[since, until] by ``now`` of each time this process stood still: a full garbage collection, or a machine that ran
    something else. A thread that only sleeps finds them. Whatever a request does or waits for (a statement, a sleep, more
    work) lets that thread run on, so such time is never among them. Threads take turns ten times as often meanwhile:
    at Python's usual 5 ms, several busy threads can keep it waiting for as long as a standstill."""
    found, over, turns = [], Event(), sys.getswitchinterval()
    with ThreadPoolExecutor(1) as pool:
        sys.setswitchinterval(turns / 10)
        watching = pool.submit(_note_late_wakeups, now, lambda: over.wait(WATCH), found)
        try:
            yield found
        finally:
            over.set()
            watching.result()
            sys.setswitchinterval(turns)


def test_only_a_wakeup_far_too_late_is_a_standstill():
    # Made-up seconds: on time, a little late, far too late, on time, and far too late again just as the watch ends.
    seconds, waits, found = iter([10, 10.005, 10.05, 10.35, 10.355, 11]), iter([False, False, False, False, True]), []
    _note_late_wakeups(lambda: next(seconds), lambda: next(waits), found)
    assert found == [(10.05 + WATCH, 10.35), (10.355 + WATCH, 11)]


TWO_REFUSALS = [(1, 0.02, 0.121, 100), (2, 0.13, 0.231, 100)]


def _a_trace(**changes):
    # Synthetic, in seconds from the request's arrival: two 100 ms refusals, then a pass cancelled at the 700 ms deadline.
    trace = {'deadline_starts': [(0.001, 0.003)], 'finished': 0.705, 'deadlines': [0.702, 0.702],
             'passes': [(1, 0.01), (2, 0.125), (3, 0.24)],
             'statements': [(1, 0.02, True), (2, 0.13, True), (3, 0.25, True)],
             'refusals': TWO_REFUSALS, 'cancellations': [(3, 0.702)],
             'standstills': [], 'status': 503, 'code': 'DATABASE_READ_TIMEOUT'}
    return {**trace, **changes}


@pytest.mark.parametrize('trace, failure', [
    (_a_trace(), None),
    (_a_trace(refusals=[(1, 0.02, 0.121, 100)], passes=[(1, 0.01)], cancellations=[], finished=0.122),
     'aborted early'),
    (_a_trace(finished=0.4, cancellations=[]), 'aborted early'),
    (_a_trace(deadlines=[0.702, 0.822]), 'renewed'),
    (_a_trace(deadline_starts=[(0.001, 0.003), (0.122, 0.124)]), 'renewed'),
    (_a_trace(deadline_starts=[(0.001, 0.003), (0.122, 0.124)], deadlines=[0.823]), 'renewed'),
    (_a_trace(deadlines=[0.902]), 'not the original budget'),
    (_a_trace(deadlines=[0.71]), 'not the original budget'),
    (_a_trace(deadlines=[0.602]), 'not the original budget'),
    (_a_trace(passes=[(1, 0.01), (2, 0.125), (3, 0.24), (4, 0.71)]), 'late retry'),
    (_a_trace(refusals=[(1, 0.02, 0.05, 100), (2, 0.13, 0.231, 100)]), 'before waiting its lock limit'),
    (_a_trace(deadlines=[0.702, None]), 'missing deadline'),
    (_a_trace(deadlines=[]), 'missing deadline'),
    (_a_trace(statements=[(1, 0.02, True), (2, 0.13, True), (3, 0.25, True), (3, 0.71, True)]), 'late statement'),
    (_a_trace(statements=[(1, 0.02, True), (2, 0.13, True), (3, 0.25, False)]), 'missing deadline state'),
    (_a_trace(finished=1.5), 'late answer'),
    (_a_trace(refusals=[*TWO_REFUSALS, (3, 0.6, 0.704, 100)], cancellations=[], finished=0.706), None),
    (_a_trace(refusals=[*TWO_REFUSALS, (3, 0.6, 0.97, 100)], cancellations=[], finished=0.98), 'after the reply allowance'),
    (_a_trace(refusals=[*TWO_REFUSALS, (3, 0.704, 0.81, 100)], cancellations=[], finished=0.82), 'began after the deadline'),
    (_a_trace(refusals=[*TWO_REFUSALS, (3, 0.6, 0.704, 100)], cancellations=[], finished=0.82,
              passes=[(1, 0.01), (2, 0.125), (3, 0.24), (4, 0.705)]), 'late retry'),
    (_a_trace(finished=1.5, standstills=[(0.6, 1.3)]), None),
    (_a_trace(finished=1.5, standstills=[(0.1, 0.7), (0.8, 1.1)]), 'late answer'),
], ids=['holds', 'early_abort', 'early_answer', 'renewal', 'unused_renewal', 'only_the_renewal', 'later_budget',
        'slightly_later_budget', 'shorter_budget', 'late_retry', 'short_wait',
        'missing_deadline', 'no_deadline', 'late_statement', 'unbounded_statement', 'late_answer',
        'refused_just_after_the_deadline', 'refused_after_the_allowance', 'late_lock_wait', 'late_retry_after_a_late_refusal',
        'stood_still_after_the_deadline', 'late_beside_a_standstill'])
def test_the_lock_refusal_relation_rejects_each_regression(trace, failure):
    # Deterministic controls: the check the database test relies on fails for each regression it guards against.
    if failure is None:
        _assert_lock_refusals_until_the_budget_ran_out(trace, budget_ms=700, lock_limit_ms=100)
    else:
        with pytest.raises(AssertionError, match=failure):
            _assert_lock_refusals_until_the_budget_ran_out(trace, budget_ms=700, lock_limit_ms=100)


def test_the_collector_records_each_request_statement_with_its_actual_deadline_state(monkeypatch, tmp_path):
    from apps.api import session_activity
    from apps.api.settings import Settings
    engine = database.make_engine('sqlite:///' + str(tmp_path / 'collector.db'), settings=Settings(environment='test'))
    try:
        trace, stop = _track_preview_passes(monkeypatch, engine)
        try:
            deadline = planning_preparation.write_deadline(engine)  # from here this thread handles the request
            with database.transaction(engine, deadline=deadline) as db:
                # A cold connection's setup, then the activity store's ATTACH and DETACH, straight to the driver.
                connection = db.connection()
                session_activity.table(connection)
                session_activity.detach_before_write(connection)
                db.execute(text('SELECT 1'))
            # The same request thread with no deadline in force: the state the relation must reject.
            with database.transaction(engine) as db:
                db.execute(text('SELECT 2'))
                session_activity.table(db.connection())
        finally:
            stop()
    finally:
        engine.dispose()
    assert trace['deadlines'] == [deadline, None], trace['deadlines']
    verbs = lambda bounded: {sql.split(None, 1)[0].upper() for _, state, _, sql in trace['driver'] if state is bounded}
    # SQLite's own record, bounded and not, includes the statements SQLAlchemy never sees.
    assert {'PRAGMA', 'ATTACH', 'DETACH', 'SELECT'} <= verbs(True), trace['driver']
    assert {'ATTACH', 'SELECT'} <= verbs(False), trace['driver']
    # Statements through SQLAlchemy carry their actual state too, and the relation rejects the unbounded one.
    states = [bounded for *_, bounded in trace['statements']]
    assert True in states and False in states, trace['statements']
    with pytest.raises(AssertionError, match='missing deadline state'):
        _assert_lock_refusals_until_the_budget_ran_out(
            _a_trace(statements=[(1, 0.02, bounded) for bounded in states]), budget_ms=700, lock_limit_ms=100)


def _track_preview_passes(monkeypatch, engine, *modules):
    """Until the returned stop is called: record when each deadline was started, each transaction's deadline, None for
    one without (from ``modules``' and the database module's own transactions), every preview pass, every statement
    the request's thread sends (rollbacks aside), whatever its deadline state, through SQLAlchemy or straight to the
    driver (limits, connection setup and health checks), with its transaction and whether a deadline bound it, and
    every lock refusal and cancellation in the transaction it ended.

    On SQLite, ``driver`` also has every statement SQLite itself reports running for the request's thread (its trace
    callback): PRAGMAs, ATTACH and DETACH of the activity store and connection setup included, as [began, bounded,
    cleanup, statement], ``cleanup`` once a transaction's rollback and cleanup began (until the next transaction)."""
    from apps.api import db as database_module
    trace = {'deadlines': [], 'deadline_starts': [], 'passes': [], 'statements': [], 'refusals': [], 'cancellations': [],
             'lock_waits': [], 'driver': []}
    transactions, current, statement_began, tracking = iter(range(1, 10_000)), {}, {}, [True]
    request_thread = []  # the thread that handles the request: the one that starts its deadline
    cleaning, traced = [], []  # the request's transaction is past its work; the SQLite connections traced

    def remembering(transaction):
        def remember(*args, **kwargs):
            if tracking:
                trace['deadlines'].append(kwargs.get('deadline'))
                if request_thread == [get_ident()]:
                    cleaning.clear()
            return transaction(*args, **kwargs)
        return remember

    def began(connection):
        current[id(connection)] = next(transactions)

    def requested(transaction, at, bounded, text_):
        if tracking and request_thread == [get_ident()] and not text_.lstrip().upper().startswith('ROLLBACK'):
            trace['statements'].append((transaction, at, bool(bounded)))

    def statement(connection, _cursor, text_, *_):
        statement_began[id(connection)] = database.time.monotonic()
        requested(current.get(id(connection)), statement_began[id(connection)],
                  connection.info.get('rota_write') or connection.info.get('rota_read_deadline'), text_)
        if limits := (connection.info.get('rota_write') or {}).get('limits'):
            trace['lock_waits'].append((statement_began[id(connection)], limits[0]))

    def ended(context):
        at, connection = database.time.monotonic(), context.connection
        code = getattr(context.original_exception, 'sqlstate', None)
        if connection is None or code not in {'55P03', '57014'}:
            return
        transaction = current.get(id(connection))
        if code == '55P03':
            limits = (connection.info.get('rota_write') or {}).get('limits') or (None,)
            trace['refusals'].append((transaction, statement_began.get(id(connection)), at, limits[0]))
        else:
            trace['cancellations'].append((transaction, at))

    preview = planner_tools.preview

    def remember_pass(db, *args, **kwargs):
        if tracking:
            trace['passes'].append((current.get(id(db.connection())), database.time.monotonic()))
        return preview(db, *args, **kwargs)

    write_deadline, write_timeouts, postgres_command = (planning_preparation.write_deadline,
                                                       database_module._write_timeouts, database_module._postgres_command)

    def start_deadline(*args, **kwargs):
        if tracking and not request_thread:
            request_thread.append(get_ident())
        before = database.time.monotonic()
        deadline = write_deadline(*args, **kwargs)
        if tracking:
            trace['deadline_starts'].append((before, database.time.monotonic()))
        return deadline

    prepare_then_replay = planning_preparation.prepare_then_replay

    def handled(*args, **kwargs):
        try:
            return prepare_then_replay(*args, **kwargs)
        finally:
            request_thread.append(None)  # the request's database work ended; later work on its thread is another's

    class Sent:
        """A driver cursor whose statements (limits set before each statement) are traced as sent."""

        def __init__(self, cursor, transaction, bounded):
            self.cursor, self.transaction, self.bounded = cursor, transaction, bounded

        def execute(self, text_, *args):
            requested(self.transaction, database.time.monotonic(), self.bounded, text_)
            return self.cursor.execute(text_, *args)

    def limits_sent(connection, cursor, state):
        # Bounded only if the limits' own state carries the request's deadline (a write's lock budget is not one).
        sent = Sent(cursor, current.get(id(connection)), state.get('deadline') is not None)
        return write_timeouts(connection, sent, state)

    allow_cleanup = database_module._allow_cleanup

    def cleanup_begins(*args, **kwargs):
        if tracking and request_thread == [get_ident()]:
            cleaning[:] = [True]
        return allow_cleanup(*args, **kwargs)

    def deadline_in_force():
        return any(scope.get() is not None for scope in (
            database_module._checkout_deadline, database_module._checkout_in_progress, database_module._reply_deadline))

    def ran(sql):
        if tracking and request_thread == [get_ident()]:
            trace['driver'].append((database.time.monotonic(), deadline_in_force(), bool(cleaning), sql.lstrip()))

    def trace_driver(dbapi_connection, *_):
        dbapi_connection.set_trace_callback(ran)
        traced.append(dbapi_connection)

    def command_sent(dbapi_connection, command):
        # Connection setup and health checks: bounded only by a checkout or reply deadline.
        requested(None, database.time.monotonic(), database_module._checkout_in_progress.get() is not None
                  or database_module._reply_deadline.get() is not None, command.decode())
        return postgres_command(dbapi_connection, command)

    def stop():
        tracking.clear()
        for name, listener in listeners:
            event.remove(engine, name, listener)
        for dbapi_connection in traced:
            with suppress(sqlite3.ProgrammingError):  # a connection discarded meanwhile is closed
                dbapi_connection.set_trace_callback(None)

    for module in (database_module, *modules):
        monkeypatch.setattr(module, 'transaction', remembering(module.transaction))
    monkeypatch.setattr(planner_tools, 'preview', remember_pass)
    monkeypatch.setattr(planning_preparation, 'write_deadline', start_deadline)
    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', handled)
    monkeypatch.setattr(database_module, '_write_timeouts', limits_sent)
    monkeypatch.setattr(database_module, '_postgres_command', command_sent)
    monkeypatch.setattr(database_module, '_allow_cleanup', cleanup_begins)
    listeners = [('begin', began), ('before_cursor_execute', statement), ('handle_error', ended)]
    for name, listener in listeners:
        event.listen(engine, name, listener)
    if engine.dialect.name == 'sqlite':
        # A new connection is traced before its own setup runs; a pooled one as it is lent.
        event.listen(engine, 'connect', trace_driver, insert=True)
        event.listen(engine, 'checkout', trace_driver)
        listeners += [('connect', trace_driver), ('checkout', trace_driver)]
    return trace, stop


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
    # Test-local: a row lock is refused after 100 ms. PostgreSQL's budget holds several whole passes, each with its real
    # work before the refusal, on a loaded runner too; SQLite's one pass waits out all of its budget.
    lock_limit_ms, budget_ms = 100, 3000 if postgres else 700
    configured = engine._execution_options
    _short_limits(h, monkeypatch, command_lock_timeout_ms=lock_limit_ms, command_write_budget_ms=budget_ms)

    def preview():
        clock.hold()
        try:
            return preview_client.post('/api/planner/preview', json=command)
        finally:
            trace['finished'] = clock.monotonic()

    # The collector runs as it normally does; the budget holds a few passes of real work regardless.
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers=client.headers) as preview_client, ThreadPoolExecutor(1) as pool, \
            _budget_spent_behind_the_held_rota(monkeypatch, engine) as clock, \
            _standstills(clock.monotonic) as standstills:
        # Tracked from here, after the client's start-up (process warm-up), which is not this request's work.
        trace, stop_tracking = _track_preview_passes(monkeypatch, engine, main)
        try:
            # Held until the request answers; `seconds` only turns a hang into a failure below.
            pending, held = _hold_the_rota(h, workspace['id'], 'lock', lambda: pool.submit(preview), until_done=True)
            response = pending.result(timeout=60)
        finally:
            stop_tracking()

    # Ordering, not a wall clock: the request gave up while the rota was still held.
    assert not held
    trace.update(status=response.status_code, code=response.json().get('error', {}).get('code'), standstills=standstills)
    if postgres:
        # Two or more real refusals, each after its own 100 ms wait in its own transaction, one after the other, all
        # under the request's original deadline; then the request ended because that time ran out. Every
        # transaction had that deadline, no statement began after it, and the answer followed within one allowance.
        _assert_lock_refusals_until_the_budget_ran_out(trace, budget_ms=budget_ms, lock_limit_ms=lock_limit_ms)
        assert trace['lock_waits'] and max(limit for _, limit in trace['lock_waits']) <= lock_limit_ms, trace
    else:
        # SQLite's single writer: the pass waited for it under the one deadline, no longer than the time left.
        assert (trace['status'], trace['code']) == (503, 'DATABASE_READ_TIMEOUT'), response.text
        deadline = _original_deadline(trace, budget_ms)
        assert trace['statements'] and all(bounded for *_, bounded in trace['statements']), trace
        # What SQLite itself ran for the request, PRAGMAs and the activity store's ATTACH and DETACH included: all of
        # it under the deadline or its reply allowance, and only rollback and cleanup once the deadline had passed.
        driver = trace['driver']
        assert any(sql.upper().startswith('PRAGMA') for *_, sql in driver), driver
        assert all(bounded for _, bounded, _, _ in driver), driver
        late = [('pass', *row) for row in trace['passes'] if row[1] >= deadline]
        late += [('statement', *row) for row in trace['statements'] if row[1] >= deadline]
        late += [('driver', *row) for row in driver if row[0] >= deadline and not row[2]]
        assert late == [], (late, deadline)
        assert trace['lock_waits'] and max(limit for _, limit in trace['lock_waits']) <= budget_ms, trace
        # It answered while the rota was still held (above), and not before its time ran out.
        early = trace['finished'] < deadline - EXHAUSTION_TOLERANCE
        assert not early, trace
    # Nothing changed, and with the rota released and the configured limits back, the same preview succeeds again.
    assert h.detail(workspace) == before
    monkeypatch.setattr(engine, '_execution_options', configured)
    recovered = client.post('/api/planner/preview', json=command)
    assert recovered.status_code == 200, recovered.text
    shown = lambda reply: (reply['source_fingerprint'], reply['impact'], reply['counts'], reply['committed'])
    assert shown(recovered.json()) == shown(reference.json())
    assert h.detail(workspace) == before


def test_replay_graphs_are_restored_before_each_replay_pass_and_never_after_the_deadline(monkeypatch):
    from tests.test_bounded_checkout import _controlled_clock
    clock = _controlled_clock(monkeypatch)
    attempts, restored = [], []
    monkeypatch.setattr(planning_preparation, 'restore_replay', lambda plan, *_: restored.append(len(attempts)))

    def attempt(plan, replay):
        attempts.append(replay)
        if replay:
            if attempts.count(True) == 2:
                clock.offset += 60  # the second replay pass used up the request's time
            raise planning_preparation.TrialLockBusy()  # refused at its lock limit
        return None

    with pytest.raises(database.DatabaseWriteTimeout):
        planning_preparation.prepare_then_replay('shift.update', attempt, deadline=clock.monotonic() + 30)
    # Graphs are restored before every replay pass, outside its transaction, and not again once time ran out.
    assert attempts == [False, True, True]
    assert restored == [1, 2]


class _Restored:
    """A prepared graph whose restoration takes ``seconds`` of the request's controlled clock."""

    def __init__(self, clock, seconds, log):
        self.clock, self.seconds, self.log = clock, seconds, log

    def __reduce__(self):
        return _restore_graph, (id(self.clock), self.seconds, id(self.log))


_RESTORING = {}


def _restore_graph(clock_id, seconds, log_id):
    clock, log = _RESTORING[clock_id], _RESTORING[log_id]
    log.append(seconds)
    clock.offset += seconds
    return seconds


@pytest.mark.parametrize('slow', ['first_snapshot', 'last_check'])
def test_no_restoration_or_replay_pass_starts_after_the_deadline(monkeypatch, slow):
    from tests.test_bounded_checkout import _controlled_clock
    import pickle
    clock = _controlled_clock(monkeypatch)
    restored, attempts = [], []
    _RESTORING.update({id(clock): clock, id(restored): restored})
    graph = lambda seconds: pickle.dumps(_Restored(clock, seconds, restored))
    # Restoring this graph uses up the request's time; nothing after it starts.
    snapshots = {0: ('snapshot', graph(60 if slow == 'first_snapshot' else 1)), 1: ('snapshot', graph(1))}
    checks = [('check', graph(1)), ('check', graph(60 if slow == 'last_check' else 1))]

    def attempt(plan, replay):
        attempts.append(replay)
        if not replay:
            plan.update(prepared_snapshots=snapshots)
            plan['checks'][:] = checks
            return None
        return 'saved'

    try:
        with pytest.raises(database.DatabaseWriteTimeout):
            planning_preparation.prepare_then_replay('shift.update', attempt, deadline=clock.monotonic() + 30)
    finally:
        _RESTORING.clear()
    # Each graph is restored only while time is left, and the replay pass never begins once restoring used it up.
    assert attempts == [False]
    assert restored == ([60] if slow == 'first_snapshot' else [1, 1, 1, 60])


# What happened to each _Recorded graph, in order: ('serialized', tag) or ('restored', tag).
PICKLE_EVENTS = []


def _restored(tag):
    PICKLE_EVENTS.append(('restored', tag))
    return tag


class _Recorded:
    """A prepared graph that records when it is serialized and when it is restored."""

    def __init__(self, tag):
        self.tag = tag

    def __reduce__(self):
        PICKLE_EVENTS.append(('serialized', self.tag))
        return _restored, (self.tag,)


@pytest.mark.parametrize('expired', [False, True], ids=['time_left', 'expired'])
def test_a_retried_replay_restores_a_consumed_check_only_while_time_is_left(monkeypatch, expired):
    import pickle
    from tests.test_bounded_checkout import _controlled_clock
    clock = _controlled_clock(monkeypatch)
    data = {'focus_ids': []}
    # The check's key, as the preparation pass that computed it saw it.
    preparing = SimpleNamespace(info={'_planning_preparation': {
        'checks': [], 'pending_checks': [], 'next_check': 0, 'replay': False, 'kind': 'shift.update'}})
    with pytest.raises(planning_preparation.ComputePreparation) as pending:
        planning_preparation.command_compute(preparing, 'validation', data, lambda: None, input_token='synthetic')
    serialized = pickle.dumps(_Recorded('check'))
    PICKLE_EVENTS.clear()
    deadline = clock.monotonic() + 30
    # The attempt before this one consumed its restored graph, so this retry would deserialize it again.
    replaying = SimpleNamespace(info={'_check_budget': lambda: database._remaining(deadline), '_planning_preparation': {
        'checks': [(pending.value.key, serialized)], 'pending_checks': [], 'next_check': 0, 'replay': True,
        'kind': 'shift.update', 'restored_checks': {}}})
    if expired:
        clock.offset += 60  # the retry began as the request's time ran out
        with pytest.raises(database.DatabaseWriteTimeout):
            planning_preparation.command_compute(replaying, 'validation', data, lambda: None, input_token='synthetic')
        assert PICKLE_EVENTS == []
    else:
        assert planning_preparation.command_compute(replaying, 'validation', data, lambda: None,
                                                    input_token='synthetic') == 'check'
        assert PICKLE_EVENTS == [('restored', 'check')]


def test_a_check_that_outlasts_the_deadline_is_never_serialized_or_replayed(monkeypatch):
    from tests.test_bounded_checkout import _controlled_clock
    clock = _controlled_clock(monkeypatch)
    serialized, attempts = [], []

    class Check:
        def __reduce__(self):
            serialized.append(True)
            return Check, ()

    def compute():
        clock.offset += 60  # the check itself outlasted the request's time
        return Check()

    def attempt(plan, replay):
        attempts.append(replay)
        raise planning_preparation.ComputePreparation('key', compute, final=True)

    with pytest.raises(database.DatabaseWriteTimeout):
        planning_preparation.prepare_then_replay('shift.update', attempt, deadline=clock.monotonic() + 30)
    assert (attempts, serialized) == ([False], [])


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
                        headers=client.headers) as preview_client, ThreadPoolExecutor(1) as pool, \
                _budget_spent_behind_the_held_rota(monkeypatch, engine) as clock:
            def start():
                clock.hold()
                return pool.submit(preview_client.post, '/api/planner/preview', json=command)

            # A wait bounded only by the lock limit would still be waiting when the hold ends.
            pending, held = _hold_the_rota(h, workspace['id'], 'lock', start, until_done=True,
                                           seconds=lock_limit_ms / 2000)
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


REJECTED = {'item_id': 'item', 'kind': 'gap', 'accept': False, 'reason': 'Not covered'}
MERGE_PREVIEW = {'source_workspace_id': str(uuid5(NAMESPACE_URL, 'merge-source')), 'reason': 'Merge the draft'}
MERGE_APPLY = {'merge_id': str(uuid5(NAMESPACE_URL, 'merge-preview')), 'reason': 'Merge the draft'}


@pytest.mark.parametrize('kind, payload, staged', [
    ('shift.action', {}, True),
    ('workspace.publish', {}, False),
    ('workspace.merge.apply', {**MERGE_APPLY}, False),
    ('workspace.merge.apply', {**MERGE_APPLY, 'background': False}, True),
    # As the handler's schema reads them: "false" and 0 run the merge in the request, so one deadline covers it.
    ('workspace.merge.apply', {**MERGE_APPLY, 'background': 'false'}, True),
    ('workspace.merge.apply', {**MERGE_APPLY, 'background': 0}, True),
    ('workspace.merge.apply', {**MERGE_APPLY, 'background': 'true'}, False),
    ('workspace.merge.preview', {**MERGE_PREVIEW}, False),
    ('workspace.merge.preview', {**MERGE_PREVIEW, 'background': 'false'}, True),
    ('workspace.merge.preview', {**MERGE_PREVIEW, 'background': 0}, True),
    # A merge the schema refuses is never staged; the handler refuses it after authentication.
    ('workspace.merge.apply', {'background': False}, False),
    ('workspace.merge.preview', {**MERGE_PREVIEW, 'background': 'maybe'}, False),
    ('workspace.approve', {'decisions': [{**REJECTED, 'accept': True}]}, False),
    ('workspace.approve', {'decisions': [REJECTED]}, True),
    ('workspace.approve', {'rejected_review_item_ids': ['item']}, True),
    # As the schema reads them: "false" and 0 are rejections.
    ('workspace.approve', {'decisions': [{**REJECTED, 'accept': 'false'}]}, True),
    ('workspace.approve', {'decisions': [{**REJECTED, 'accept': 0}]}, True),
    # Payloads the schema refuses are never staged; the handler refuses them after authentication.
    ('workspace.approve', {'decisions': None}, False),
    ('workspace.approve', {'decisions': 5}, False),
    ('workspace.approve', {'decisions': [{'accept': False}]}, False),
    ('workspace.approve', {'rejected_review_item_ids': None}, False),
    ('workspace.validate', {}, False),
], ids=['edit', 'publish', 'background_merge', 'merge', 'merge_false_text', 'merge_false_number', 'merge_true_text',
        'background_merge_preview', 'merge_preview_false_text', 'merge_preview_false_number', 'merge_without_preview',
        'merge_not_a_bool', 'accepted', 'rejected', 'rejected_ids', 'false_text', 'false_number', 'null_decisions',
        'number_decisions', 'incomplete_decision', 'null_ids', 'validate'])
def test_one_deadline_covers_the_commands_that_prepare_their_checks(kind, payload, staged):
    assert planning_preparation.may_stage(SimpleNamespace(kind=kind, payload=payload)) is staged


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('payload', [{'decisions': None}, {'decisions': 5},
                                     {'decisions': [{**REJECTED, 'accept': 'maybe'}]}, {'rejected_review_item_ids': None}],
                         ids=['null_decisions', 'number_decisions', 'not_a_bool', 'null_ids'])
def test_a_malformed_approval_is_refused_as_a_well_formed_one_is(h, payload):
    workspace = h.workspace()
    command = lambda body: {'kind': 'workspace.approve', 'target_id': workspace['id'],
                            'expected_revision': workspace['revision'], 'payload': body}
    anonymous = TestClient(h.app, base_url=h.settings.public_origin, headers={'origin': h.settings.public_origin})
    replies = {}
    for name, client in (('anonymous', anonymous), ('coordinator', h.client('coordinator')),
                         ('approver', h.client('approver'))):
        for form, body in (('malformed', payload), ('well_formed', {'decisions': [REJECTED]})):
            reply = client.post('/api/commands', json=command(body), headers={'idempotency-key': str(uuid4())})
            replies[name, form] = (reply.status_code, reply.json()['error']['code'])
    # Authentication, role and workflow state refuse it first, exactly as they refuse a well-formed approval;
    # reading the payload early never turns it into a server error.
    for name in ('anonymous', 'coordinator', 'approver'):
        assert replies[name, 'malformed'] == replies[name, 'well_formed'], replies
        assert replies[name, 'malformed'][0] < 500, replies


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('kind, payload', [('workspace.merge.apply', MERGE_APPLY),
                                           ('workspace.merge.preview', MERGE_PREVIEW)], ids=['apply', 'preview'])
def test_a_malformed_merge_is_refused_after_authentication_as_a_well_formed_one_is(h, kind, payload):
    workspace = h.workspace()
    command = lambda body: {'kind': kind, 'target_id': workspace['id'], 'expected_revision': workspace['revision'],
                            'payload': body}
    anonymous = TestClient(h.app, base_url=h.settings.public_origin, headers={'origin': h.settings.public_origin})
    replies = {}
    for name, client in (('anonymous', anonymous), ('staff', h.client('staff')), ('coordinator', h.client('coordinator'))):
        for form, body in (('malformed', {**payload, 'background': 'maybe'}), ('well_formed', {**payload, 'background': 'false'})):
            reply = client.post('/api/commands', json=command(body), headers={'idempotency-key': str(uuid4())})
            replies[name, form] = (reply.status_code, reply.json()['error']['code'])
    # Authentication and role refuse a malformed merge first, exactly as a well-formed one; only an authorised caller
    # learns that its payload is invalid, and reading it before authentication never becomes a server error.
    for name in ('anonymous', 'staff'):
        assert replies[name, 'malformed'] == replies[name, 'well_formed'], replies
        assert replies[name, 'malformed'][0] in {401, 403}, replies
    assert all(status < 500 for status, _ in replies.values()), replies


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_staged_command_carries_one_deadline_from_admission_to_its_save(h, monkeypatch):
    from apps.api import rate_limit

    workspace, command = _cancel_the_trial_shift(h)
    client = h.client('coordinator')
    retry_write, liveness_write, writes, limits = commands.retry_write, rate_limit.liveness_write, [], []

    def remember_write(*args, **kwargs):
        writes.append(kwargs.get('deadline'))
        return retry_write(*args, **kwargs)

    def remember_limit(*args, **kwargs):
        limits.append(kwargs.get('deadline'))
        return liveness_write(*args, **kwargs)

    requested, used = _remember_deadlines(monkeypatch, commands, rate_limit)
    monkeypatch.setattr(commands, 'retry_write', remember_write)
    monkeypatch.setattr(rate_limit, 'liveness_write', remember_limit)
    response = client.post('/api/commands', json=command, headers={'idempotency-key': str(uuid4())})

    assert response.status_code == 200, response.text
    # The session lookup and rate limit, before authentication, then admission, every preparation pass and the
    # save all ran under the one deadline the request began with.
    deadline, = requested
    assert used and set(used) == {deadline}, (used, deadline)
    assert limits == [deadline], (limits, deadline)
    assert writes == [deadline], (writes, deadline)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_an_assignment_only_save_shares_the_request_deadline(h, monkeypatch):
    from apps.api.services import planning
    from apps.worker.main import process_one
    from packages.contracts.schemas import ShiftInput
    from tests.test_be18_command_latency import optional_type
    from tests.test_fill_options_async import enqueue

    freeze_clock(monkeypatch)
    typ = optional_type(h)
    w = h.shift(h.workspace(), people=[], typ=typ)['workspace']
    shift, = h.detail(w)['shifts']
    job = enqueue(h, w, shift['id'])['job']
    assert process_one(h.app.state.engine)
    result = h.get('coordinator', f"/api/jobs/{job['id']}")['job']['result']
    candidate = next(row for row in result['candidates'] if row['status'] == 'ok')
    payload = {key: shift[key] for key in ShiftInput.model_fields}
    payload.update(workspace_id=w['id'], shift_id=shift['id'],
                   participants=[{**result['slot'], 'person_id': candidate['person_id']}])
    command = {'kind': 'shift.update', 'target_id': None, 'expected_revision': w['revision'], 'payload': payload,
               'expected_fingerprint': result.get('assignment_stamp', result['source_fingerprint'])}
    retry_write, save, writes, saves = commands.retry_write, planning.save_shift, [], []

    def remember_write(*args, **kwargs):
        writes.append(kwargs.get('deadline'))
        return retry_write(*args, **kwargs)

    def remember_save(db, *args, **kwargs):
        saves.append(bool(db.info.get('_assignment_reply')))
        return save(db, *args, **kwargs)

    requested, _ = _remember_deadlines(monkeypatch, commands)
    monkeypatch.setattr(commands, 'retry_write', remember_write)
    monkeypatch.setattr(planning, 'save_shift', remember_save)
    response = h.client('coordinator').post('/api/commands', json=command, headers={'idempotency-key': str(uuid4())})

    assert response.status_code == 200, response.text
    # The assignment-only path skips preparation, yet its save still ends by the request's one deadline.
    assert saves == [True], saves
    deadline, = requested
    assert writes == [deadline], (writes, deadline)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_lost_receipt_race_recovers_the_saved_reply_within_the_request_deadline(h, monkeypatch):
    from sqlalchemy.exc import IntegrityError

    workspace, command = _cancel_the_trial_shift(h)
    client = h.client('coordinator')
    key = str(uuid4())
    saved = client.post('/api/commands', json=command, headers={'idempotency-key': key})
    assert saved.status_code == 200, saved.text
    after = h.detail(workspace)

    def lose_the_race(*_args, **_kwargs):
        # Another request with the same key committed first; this save's receipt insert was refused.
        raise IntegrityError('INSERT INTO command_receipts', {}, Exception('duplicate key'))

    requested, used = _remember_deadlines(monkeypatch, commands)
    monkeypatch.setattr(commands, 'retry_write', lose_the_race)
    replayed = client.post('/api/commands', json=command, headers={'idempotency-key': key})

    assert replayed.status_code == 200, replayed.text
    assert replayed.json()['workspace']['revision'] == saved.json()['workspace']['revision']
    # The recovery read of the winner's receipt ran under the request's one deadline too; nothing was saved twice.
    deadline, = requested
    assert used and set(used) == {deadline}, (used, deadline)
    assert h.detail(workspace) == after


@pytest.mark.parametrize('h, contended', [
    ('sqlite', 'rate_limit'),
    pytest.param('postgresql', 'session_lookup', marks=pytest.mark.postgres),
    pytest.param('postgresql', 'rate_limit', marks=pytest.mark.postgres),
], indirect=['h'])
def test_a_staged_command_ends_at_its_deadline_behind_a_held_session_lookup_or_rate_limit(h, monkeypatch, contended):
    from concurrent.futures import TimeoutError as StillWaiting
    from contextlib import ExitStack
    from apps.api import main, rate_limit
    from apps.api.main import create_app
    from tests.test_bounded_checkout import _controlled_clock

    workspace, command = _cancel_the_trial_shift(h)
    signed_in = h.client('coordinator')
    before = h.detail(workspace)
    postgres = h.app.state.engine.dialect.name == 'postgresql'
    # Test-local: every lock wait could outlast the request's whole 700 ms budget, so only its deadline can end it.
    settings = replace(h.settings, command_lock_timeout_ms=10_000, command_write_budget_ms=700,
                       rate_commands_per_minute=1000)
    liveness_write, session_identity, limits, lookups = rate_limit.liveness_write, main.session_identity, [], []
    # The budget is spent behind the held table only: the request's clock stands still until it gets there.
    clock, waiting = _controlled_clock(monkeypatch), Event()

    def behind_the_hold():
        clock.run()
        waiting.set()

    def remember_limit(*args, **kwargs):
        limits.append(kwargs.get('deadline'))
        if contended == 'rate_limit':
            behind_the_hold()
        return liveness_write(*args, **kwargs)

    def remember_lookup(*args, **kwargs):
        lookups.append(kwargs.get('deadline'))
        if contended == 'session_lookup':
            behind_the_hold()
        return session_identity(*args, **kwargs)

    monkeypatch.setattr(rate_limit, 'liveness_write', remember_limit)
    monkeypatch.setattr(main, 'session_identity', remember_lookup)
    requested, _ = _remember_deadlines(monkeypatch)
    key = str(uuid4())
    with ExitStack() as resources:
        engine = database.make_engine(settings.database_url, settings=settings)
        resources.callback(engine.dispose)
        client = TestClient(create_app(settings, engine), base_url=settings.public_origin,
                            cookies=signed_in.cookies, headers=signed_in.headers)
        resources.callback(client.close)
        pool = resources.enter_context(ThreadPoolExecutor(1))
        with h.app.state.engine.begin() as holder:
            if contended == 'session_lookup':
                holder.execute(text('LOCK TABLE sessions IN ACCESS EXCLUSIVE MODE'))
            elif postgres:
                holder.execute(text('LOCK TABLE rate_limits IN EXCLUSIVE MODE'))
            else:
                holder.exec_driver_sql('BEGIN IMMEDIATE')
            clock.hold()
            pending = pool.submit(client.post, '/api/commands', json=command, headers={'idempotency-key': key})
            pending.add_done_callback(lambda _: waiting.set())  # a reply before the held table ends the test too
            assert waiting.wait(60), 'The request never reached the held table'
            try:
                # Held until the reply: a wait under the 10 s lock limit would still be pending here.
                response = pending.result(timeout=5)
            except StillWaiting:
                response = None
        if response is None:
            pending.result(timeout=60)
        assert response is not None, 'The request was still waiting when the hold ended'
        assert response.status_code == 503, response.text
        assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
        # One deadline for the whole request, fixed before authentication.
        deadline, = requested
        # The session lookup, and the rate limit once the lookup is through, waited under that same deadline.
        assert lookups == [deadline], (lookups, deadline)
        assert limits == ([deadline] if contended == 'rate_limit' else []), (limits, deadline)
        assert h.detail(workspace) == before
        assert engine.pool.checkedout() == 0
        # Released, and with the configured limits again on the same pool: the same client that timed out sends the
        # same request with the same key. It saves once; repeating it replays the saved reply.
        monkeypatch.setattr(engine, '_execution_options', engine._execution_options.union({
            'rota_write_settings': replace(settings, command_lock_timeout_ms=h.settings.command_lock_timeout_ms,
                                           command_write_budget_ms=h.settings.command_write_budget_ms)}))
        saved = client.post('/api/commands', json=command, headers={'idempotency-key': key})
        assert saved.status_code == 200, saved.text
        replayed = client.post('/api/commands', json=command, headers={'idempotency-key': key})
        assert replayed.status_code == 200, replayed.text
        assert replayed.json()['workspace']['revision'] == saved.json()['workspace']['revision']
        assert h.detail(workspace)['workspace']['revision'] == saved.json()['workspace']['revision']
        # One receipt for the key, and every connection of the pool returned.
        assert engine.pool.checkedout() == 0
        with engine.connect() as connection:
            receipts = connection.scalar(select(func.count()).select_from(m.CommandReceipt)
                                         .where(m.CommandReceipt.key == key))
        assert receipts == 1, receipts


def _out_of_time_in(module, clock, *, caller=None, name='evaluate'):
    """Wrap ``module.<name>`` (a check, ``evaluate`` by default) so the request's time runs out as it starts; record
    whether the check itself then stopped at the deadline. ``caller`` limits it to calls from that module."""
    evaluate, stopped = getattr(module, name), []

    def out_of_time(data, *args, **kwargs):
        called_from = sys._getframe(1).f_globals.get('__name__')
        if caller is not None and called_from != caller:
            return evaluate(data, *args, **kwargs)
        assert callable(data.get('_check_budget')), 'The check runs without the request budget'
        clock.offset += 3600  # this check outlasts the request's whole budget, whatever it is configured to
        try:
            result = evaluate(data, *args, **kwargs)
        except database.DatabaseWriteTimeout:
            stopped.append(True)
            raise
        stopped.append(('completed past the deadline', called_from))
        return result

    return out_of_time, stopped


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_an_approval_check_stops_at_the_request_deadline(h, monkeypatch):
    from tests.test_bounded_checkout import _controlled_clock
    from tests.test_self_approval import rota_review_access

    quota = {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties'}
    h.policy({**quota, 'comparison': 'minimum', 'amount': 3}, {'person_id': h.seed['people'][0]})
    target = h.policy({**quota, 'starts_on': '2026-10-01', 'ends_on': '2026-11-01', 'comparison': 'target',
                       'amount': 4, 'prorate_department_days': True}, severity='advisory')
    rota_review_access(h, second_reviewer=True)
    w = h.shift(h.workspace())['workspace']
    w = h.command('coordinator', 'workspace.target_override', {
        'policy_id': target['id'], 'person_id': h.seed['people'][1], 'amount': 2, 'reason': 'Adjust the planned target',
    }, w['id'], w['revision'])['workspace']
    cause, = [c for c in h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes'] if c['acknowledgeable']]
    submitted = h.command('coordinator', 'workspace.submit', {
        'reason': 'Submit for review', 'acknowledgements': [{'cause_id': cause['id'], 'reason': 'Acknowledge the shortfall'}],
    }, w['id'], w['revision'])
    w = submitted['workspace']
    rejected = next(item['id'] for item in submitted['review_items'] if item['kind'] == 'target_override')
    # Synthetic: the stored check no longer covers the rota's sessions, so the approval must check it again
    # rather than reuse it.
    engine = h.app.state.engine
    with engine.begin() as connection:
        stored = connection.execute(select(m.Workspace.validation).where(m.Workspace.id == w['id'])).scalar_one()
        connection.execute(update(m.Workspace).where(m.Workspace.id == w['id']).values(
            validation={**stored, 'coverage': []}))
    before = h.detail(w)
    approver = h.client('approver')
    clock = _controlled_clock(monkeypatch)
    out_of_time, stopped = _out_of_time_in(planning, clock)
    monkeypatch.setattr(planning, 'evaluate', out_of_time)
    response = approver.post('/api/commands', json={
        'kind': 'workspace.approve', 'target_id': w['id'], 'expected_revision': w['revision'],
        'payload': {'reason': 'Return the target change', 'rejected_review_item_ids': [rejected]}},
        headers={'idempotency-key': str(uuid4())})

    assert response.status_code == 503, (stopped, response.text[:300])
    assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    # The approval's revalidation ran under the request's budget and stopped at its deadline; nothing was saved.
    assert stopped == [True]
    assert h.detail(w) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_synchronous_merge_check_stops_at_the_request_deadline(h, monkeypatch):
    import packages.domain.validation as validation
    from tests.test_bounded_checkout import _controlled_clock
    from tests.test_p2_groups import REASON, edit, fork, integrated

    workspace, _, _ = integrated(h)
    source = fork(h, workspace)
    own = h.detail(source)['shifts'][0]
    source = edit(h, source, own, [{'person_id': h.seed['people'][0], 'start': own['start'], 'end': own['end']}])['workspace']
    before = h.detail(workspace)
    clock = _controlled_clock(monkeypatch)
    out_of_time, stopped = _out_of_time_in(validation, clock, caller='apps.api.services.workspace_merge')
    monkeypatch.setattr(validation, 'evaluate', out_of_time)
    # The synchronous merge preview computes the merge's check (applying it later reuses that check).
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'workspace.merge.preview', 'target_id': workspace['id'], 'expected_revision': workspace['revision'],
        'payload': {'source_workspace_id': source['id'], 'reason': REASON, 'background': False}})

    assert response.status_code == 503, (stopped, response.text[:300])
    assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    # The merge's check ran under the request's budget and stopped at its deadline; nothing was saved.
    assert stopped == [True]
    assert h.detail(workspace) == before


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_a_synchronous_merge_apply_stops_its_scoring_at_the_deadline_and_the_next_request_recovers(h, monkeypatch):
    import packages.domain.score as score
    from tests.test_bounded_checkout import _controlled_clock
    from tests.test_p2_groups import REASON, edit, fork, integrated, preview

    workspace, _, _ = integrated(h)
    source = fork(h, workspace)
    own = h.detail(source)['shifts'][0]
    source = edit(h, source, own, [{'person_id': h.seed['people'][0], 'start': own['start'], 'end': own['end']}])['workspace']
    proposal = preview(h, source, workspace)['merge']  # the preview completes as before; only the apply runs out
    engine = h.app.state.engine

    def stored_proposal():
        with engine.connect() as connection:
            return tuple(connection.execute(select(m.WorkspaceMergeProposal.status, m.WorkspaceMergeProposal.revision)
                                            .where(m.WorkspaceMergeProposal.id == proposal['id'])).one())

    before, source_before, proposal_before = h.detail(workspace), h.detail(source), stored_proposal()
    command = lambda: {'kind': 'workspace.merge.apply', 'target_id': workspace['id'],
                       'expected_revision': before['workspace']['revision'],
                       'payload': {'merge_id': proposal['id'], 'reason': REASON, 'background': False}}
    coordinator = h.client('coordinator')
    clock = _controlled_clock(monkeypatch)
    # Applying scores the merged rota (for_apply), a check of its own: the time runs out as that scoring starts.
    out_of_time, stopped = _out_of_time_in(score, clock, caller='apps.api.services.workspace_merge',
                                           name='schedule_score')
    with monkeypatch.context() as patch:
        patch.setattr(score, 'schedule_score', out_of_time)
        response = coordinator.post('/api/commands', json=command(), headers={'idempotency-key': str(uuid4())})

    assert response.status_code == 503, (stopped, response.text[:300])
    assert response.json()['error']['code'] == 'COMMAND_WRITE_TIMEOUT'
    assert stopped == [True]
    # Nothing was saved: the proposal is still an unused preview, and neither rota changed.
    assert proposal_before[0] == 'preview' and stored_proposal() == proposal_before
    assert (h.detail(workspace), h.detail(source)) == (before, source_before)
    # The expired request returned every connection it took; on that same pool, the next request's checks before
    # authentication (session lookup and rate limit) and the apply itself succeed.
    assert engine.pool.checkedout() == 0
    clock.offset = 0
    recovered = coordinator.post('/api/commands', json=command(), headers={'idempotency-key': str(uuid4())})
    assert recovered.status_code == 200, recovered.text[:300]
    assert stored_proposal()[0] == 'applied'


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
                        headers=client.headers) as command_client, ThreadPoolExecutor(1) as pool, \
                _budget_spent_behind_the_held_rota(monkeypatch, engine) as clock:
            def start():
                clock.hold()
                return pool.submit(command_client.post, '/api/commands', json=command,
                                   headers={'idempotency-key': str(uuid4())})

            # A preparation bounded only by the lock limit would still be waiting when the hold ends.
            pending, held = _hold_the_rota(h, workspace['id'], 'lock', start, until_done=True,
                                           seconds=lock_limit_ms / 2000)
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

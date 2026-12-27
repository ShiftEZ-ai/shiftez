"""A session edit seen in its impact preview saves once, on the assignment path, and is reviewable only once checked."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
from dataclasses import replace
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import delete, event, func, select, text

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.job_slots import CHECK_KINDS, check_slot_limit
from apps.worker.main import claim_job, heartbeat_job, process_one
from packages.contracts import schemas as s
from packages.domain.time import aware
from tests.clock_support import freeze_clock
from tests.test_be18_command_latency import worker_up
from tests.unit_seed import PgTemplatePool, SqliteScenarioPool, restore_scenario

DAY = ('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00')
NEXT = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
LATER = ('2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00')
SHIFT_FIELDS = ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')
POSTGRES = pytest.param('postgresql', marks=pytest.mark.postgres)


def _preview_base_setup(h):
    for role in ('coordinator', 'approver'):
        h.client(role)


def _refresh_worker(h):
    with transaction(h.app.state.engine, write=True) as db:
        heartbeat = db.get(m.WorkerHeartbeat, 'be18-test-worker')
        if heartbeat is None:
            raise RuntimeError('cached supervised draft has no worker heartbeat')
        heartbeat.last_seen_at = m.now()


@pytest.fixture(scope='module')
def _preview_sqlite_pool(tmp_path_factory, database_template):
    template_path, seed = database_template
    pool = SqliteScenarioPool(
        tmp_path_factory.mktemp('session-edit-preview-currency'),
        template_path,
        seed,
        base_setup=_preview_base_setup,
    )
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture(scope='module')
def _preview_pg_pool(postgres_worker_url, postgres_template):
    template_url, seed = postgres_template
    pool = PgTemplatePool(postgres_worker_url, template_url, seed, base_setup=_preview_base_setup)
    try:
        yield pool
    finally:
        pool.close()


@pytest.fixture
def h(request):
    if getattr(request, 'param', 'sqlite') == 'postgresql':
        pool = request.getfixturevalue('_preview_pg_pool')
        with pool.test_harness() as harness:
            yield harness
        return
    yield request.getfixturevalue('_preview_sqlite_pool').prepare_test()


def _build_supervised_draft(h, prepare=None):
    """A checked draft: a trainee named to the first of two supervisors (a lead), overtime on another session, a closure.

    `prepare(w, trainee, first, second)` adds rows before the check."""
    trainee, first, second = h.seed['people']
    h.command('coordinator', 'membership.create', {'person_id': trainee,
        'category_id': h.seed['trainee_category'], 'starts_on': '2020-01-01'})
    typ = h.configure('assignment_types', {'name': 'Synthetic supervised clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}], 'supervision': {
            'trainee_category_ids': [h.seed['trainee_category']], 'capability_id': h.seed['supervisor_capability'],
            'trainees_per_supervisor': 1, 'require_pairing': True}}})['record']['id']
    w = h.refresh_draft_baseline(h.workspace())
    at = lambda times: {'start': times[0], 'end': times[1]}
    w = h.shift(w, *DAY, typ=typ, people=[
        {'person_id': first, **at(DAY), 'participation': 'supervisor', 'team_lead': True},
        {'person_id': second, **at(DAY), 'participation': 'supervisor'},
        {'person_id': trainee, **at(DAY), 'participation': 'trainee', 'supervisor_person_id': first}])['workspace']
    w = h.shift(w, *NEXT, people=[{'person_id': first, **at(NEXT), 'overtime': True, 'team_lead': True},
                                   {'person_id': second, **at(NEXT)}])['workspace']
    w = h.shift(w, *LATER, people=[second])['workspace']
    closed = next(row for row in h.detail(w)['shifts'] if row['start'].startswith('2026-10-06'))
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [closed['id']],
        'action': 'cancel', 'reason': 'Synthetic closure'}, revision=w['revision'])['workspace']
    if prepare is not None:
        prepare(w, trainee, first, second)
    w = h.lifecycle(w, 'validate')['workspace']
    worker_up(h)
    session = next(row for row in h.detail(w)['shifts'] if any(p['person_id'] == trainee for p in row['participants']))
    return w, session, trainee, first, second


def supervised_draft(h, prepare=None):
    if prepare is None and getattr(h, '_pristine', False):
        result = restore_scenario(h, 'supervised_draft', _build_supervised_draft)
        _refresh_worker(h)
        return result
    return _build_supervised_draft(h, prepare)


def link_edit(w, session, trainee, supervisor):
    participants = [{key: p[key] for key in s.ParticipantInput.model_fields if key in p} for p in session['participants']]
    for participant in participants:
        if participant['person_id'] == trainee:
            participant['supervisor_person_id'] = supervisor
    return {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': {
        'workspace_id': w['id'], 'shift_id': session['id'], **{key: session[key] for key in SHIFT_FIELDS},
        'participants': participants}}


def lead_edit(w, session, lead):
    """The same session with `lead` as its only team lead: a role change, not a link change."""
    participants = [{**{key: p[key] for key in s.ParticipantInput.model_fields if key in p},
                     'team_lead': p['person_id'] == lead} for p in session['participants']]
    return {'kind': 'shift.update', 'expected_revision': w['revision'], 'payload': {
        'workspace_id': w['id'], 'shift_id': session['id'], **{key: session[key] for key in SHIFT_FIELDS},
        'participants': participants}}


def commit(h, edit, *, key=None, fingerprint=None, client=None, status=200):
    body = {**edit, **({'expected_fingerprint': fingerprint} if fingerprint else {})}
    reply = (client or h.client('coordinator')).post(
        '/api/commands', headers={'idempotency-key': key or str(uuid4())}, json=body)
    assert reply.status_code == status, reply.text
    return reply.json()


def stored(h, w):
    """Every saved fact of the rota, read back from the database."""
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        shifts = {row.id: (row.assignment_type_id, row.location_id, row.start, row.end, row.cancelled,
                           row.cancellation_reason, row.locked, row.attributes, row.type_revision)
                  for row in db.scalars(select(m.Shift).where(m.Shift.workspace_id == w['id']))}
        services = sorted(db.execute(select(m.ShiftService.shift_id, m.ShiftService.service_id)
                                     .join(m.Shift).where(m.Shift.workspace_id == w['id'])).all())
        assignments = {(row.shift_id, row.person_id): {
            'start': row.start, 'end': row.end, 'participation': row.participation, 'overtime': row.overtime,
            'fixed': row.fixed, 'team_lead': row.team_lead, 'segments': row.segments,
            'supervisor_person_id': row.supervisor_person_id}
            for row in db.scalars(select(m.Assignment).join(m.Shift).where(m.Shift.workspace_id == w['id']))}
        counts = {model.__name__: db.scalar(select(func.count()).select_from(model).where(model.workspace_id == w['id']))
                  for model in (m.ChangeSet, m.Job)}
        return {'status': workspace.status, 'revision': workspace.revision, 'archived_at': workspace.archived_at,
                'shifts': shifts, 'services': services, 'assignments': assignments, 'counts': counts}


def only_link_changed(before, after, session, trainee, supervisor):
    key = (session['id'], trainee)
    assert after['assignments'][key]['supervisor_person_id'] == supervisor
    relinked = {**after['assignments'], key: {**after['assignments'][key],
                'supervisor_person_id': before['assignments'][key]['supervisor_person_id']}}
    assert relinked == before['assignments']
    assert (after['shifts'], after['services'], after['status'], after['archived_at']) == (
        before['shifts'], before['services'], 'draft', None)


def binding_of(h, w, preview, binding):
    """What the save sends: the preview's assignment stamp, or the rota's full fingerprint a client may hold instead."""
    return preview['source_fingerprint'] if binding == 'stamp' else h.snapshot(w)['fingerprint']


def spy(monkeypatch, *names):
    calls = {name: 0 for name in names}
    for name in names:
        original = getattr(planning, name)

        def counted(*args, _name=name, _original=original, **kwargs):
            calls[_name] += 1
            return _original(*args, **kwargs)
        monkeypatch.setattr(planning, name, counted)
    return calls


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('binding', ['stamp', 'fingerprint'])
def test_previewed_supervisor_change_saves_on_the_assignment_path(h, monkeypatch, binding):
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    before = stored(h, w)
    previewed = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert previewed.status_code == 200, previewed.text
    preview = previewed.json()
    assert preview['committed'] is False and preview['source_revision'] == w['revision']
    assert preview['source_fingerprint'].startswith(s.ASSIGNMENT_STAMP_PREFIX)
    [change] = preview['impact']['changes']
    assert (change['before_id'], change['fields']) == (session['id'], ['participants'])
    assert stored(h, w) == before, 'A preview saves nothing'

    calls = spy(monkeypatch, 'pending_assignment_check', 'assignment_check')
    saved = commit(h, edit, fingerprint=binding_of(h, w, preview, binding))
    assert calls == {'pending_assignment_check': 1, 'assignment_check': 0}
    assert saved['workspace']['revision'] == w['revision'] + 1
    assert saved['delta'] and [row['id'] for row in saved['shifts']] == [session['id']]
    after = stored(h, w)
    only_link_changed(before, after, session, trainee, second)
    assert after['counts'] == {'ChangeSet': before['counts']['ChangeSet'] + 1, 'Job': before['counts']['Job'] + 1}
    reloaded = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    links = {p['person_id']: p.get('supervisor_person_id') for p in reloaded['participants']}
    assert links == {first: None, second: None, trainee: second}


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('binding', ['stamp', 'fingerprint'])
def test_stale_preview_binding_is_refused_without_a_write(h, monkeypatch, binding):
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    held = binding_of(h, w, h.client('coordinator').post('/api/planner/preview', json=edit).json(), binding)
    # A scheduling input changes after the preview; the rota revision does not.
    h.policy({'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, severity='advisory')
    before = stored(h, w)
    refused = commit(h, edit, fingerprint=held, status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW'
    assert stored(h, w) == before
    fresh = binding_of(h, w, h.client('coordinator').post('/api/planner/preview', json=edit).json(), binding)
    assert fresh != held
    saved = commit(h, edit, fingerprint=fresh)
    only_link_changed(before, stored(h, w), session, trainee, second)
    assert saved['workspace']['revision'] == w['revision'] + 1


def previewed(h, edit):
    reply = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert reply.status_code == 200, reply.text
    return reply.json()['source_fingerprint']


def assert_stale_then_saved_once(h, w, edit, held, change_inputs):
    """`held` no longer binds once `change_inputs()` has run, with the rota revision unchanged: the save is refused
    and writes nothing. A fresh preview binds again, and its save writes once. Returns what was stored before."""
    before = stored(h, w)
    change_inputs()
    refused = commit(h, edit, fingerprint=held, status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW', refused
    assert stored(h, w) == before
    fresh = previewed(h, edit)
    assert fresh != held
    saved = commit(h, edit, fingerprint=fresh)
    assert saved['workspace']['revision'] == before['revision'] + 1
    return before


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_preview_binding_lapses_when_a_protected_occurrence_ends_at_an_unchanged_revision(h, monkeypatch):
    from tests.test_events import event, event_type, repeat
    # A weekly protected event early on the edited session's day, clear of every session, ends minutes later. Made a
    # month before with a week's horizon, that day's occurrence is projected rather than stored (a stored occurrence
    # keeps its row after it ends), so only the clock ends it.
    start = datetime(2026, 10, 4, 3, 58, tzinfo=timezone.utc)
    freeze_clock(monkeypatch, start - timedelta(days=30))
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).event_horizon_days = 7
    protected = event(h, event_type(h, blocks_duties=True, default_audience={'everyone': True}),
                      start='2026-10-04T06:00:00+02:00', end='2026-10-04T06:05:00+02:00',
                      repeat=repeat(days=[{'weekday': 6, 'start_time': '06:00', 'end_time': '06:05'}]))['id']
    for role in ('admin', 'coordinator'):
        h.clients.pop(role).close()  # Signed in a month before; each signs in afresh on the day.
    freeze_clock(monkeypatch, start)
    w, session, trainee, _, second = supervised_draft(h)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.EventOccurrence.id).where(m.EventOccurrence.event_id == protected)) is None
    edit = link_edit(w, session, trainee, second)
    held = previewed(h, edit)
    # The clock alone changes these inputs, so no revision-keyed stamp stands for them: the full fingerprint binds.
    assert not held.startswith(s.ASSIGNMENT_STAMP_PREFIX)
    before = assert_stale_then_saved_once(h, w, edit, held,
                                          lambda: freeze_clock(monkeypatch, start + timedelta(minutes=8)))
    only_link_changed(before, stored(h, w), session, trainee, second)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_previewed_link_in_a_published_amendment_binds_by_its_full_fingerprint(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    amendment = h.workspace('Synthetic amendment', base=h.publish(w)['publication_id'])
    session = next(row for row in h.detail(amendment)['shifts']
                   if any(p['person_id'] == trainee for p in row['participants']))
    edit = link_edit(amendment, session, trainee, second)
    held = previewed(h, edit)
    # An amendment's inputs include its published base, so it binds the full fingerprint and saves on the full path.
    assert not held.startswith(s.ASSIGNMENT_STAMP_PREFIX)
    calls = spy(monkeypatch, 'pending_assignment_check')
    before = assert_stale_then_saved_once(h, amendment, edit, held, lambda: h.policy(
        {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, severity='advisory'))
    assert calls == {'pending_assignment_check': 0}
    only_link_changed(before, stored(h, amendment), session, trainee, second)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('case', ['structural edit', 'no live worker'])
def test_a_stamp_bound_edit_off_the_assignment_path_keeps_its_binding(h, monkeypatch, case):
    """A session's own fields changing, or no worker to run the deferred check, takes the save off the assignment
    path; the preview's assignment stamp still binds it, and a stale one is still refused."""
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    if case == 'structural edit':
        # The session, and everyone on it, ends half an hour early.
        end = (datetime.fromisoformat(session['end']) - timedelta(minutes=30)).isoformat()
        edit['payload']['end'] = end
        for participant in edit['payload']['participants']:
            if 'end' in participant:
                participant['end'] = end
    else:
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(delete(m.WorkerHeartbeat))
    held = previewed(h, edit)
    assert held.startswith(s.ASSIGNMENT_STAMP_PREFIX)
    calls = spy(monkeypatch, 'pending_assignment_check')
    before = assert_stale_then_saved_once(h, w, edit, held, lambda: h.policy(
        {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}, severity='advisory'))
    assert calls == {'pending_assignment_check': 0}
    after = stored(h, w)
    if case == 'no live worker':
        only_link_changed(before, after, session, trainee, second)
        return
    key = (session['id'], trainee)
    assert after['assignments'][key]['supervisor_person_id'] == second
    ended = datetime.fromisoformat(end)
    ends = {person: aware(row['end']) for (shift_id, person), row in after['assignments'].items()
            if shift_id == session['id']}
    assert set(ends.values()) == {ended}, ends
    assert aware(after['shifts'][session['id']][3]) == ended
    unchanged = lambda rows: {k: v for k, v in rows.items() if (k[0] if isinstance(k, tuple) else k) != session['id']}
    assert unchanged(after['assignments']) == unchanged(before['assignments'])
    assert unchanged(after['shifts']) == unchanged(before['shifts'])
    assert (after['services'], after['status']) == (before['services'], 'draft')


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_retried_supervisor_change_writes_once_and_never_replaces_a_newer_link(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    fingerprint = h.client('coordinator').post('/api/planner/preview', json=edit).json()['source_fingerprint']
    before = stored(h, w)
    key = str(uuid4())
    client = h.client('coordinator')
    # A retry that races the first attempt (a slow reply) joins it: one write, one reply.
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers=client.headers) as retry_client, ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda c: commit(h, edit, key=key, fingerprint=fingerprint, client=c),
                                (client, retry_client)))
    assert [reply['workspace']['revision'] for reply in replies] == [w['revision'] + 1] * 2
    once = stored(h, w)
    only_link_changed(before, once, session, trainee, second)
    assert once['counts']['ChangeSet'] == before['counts']['ChangeSet'] + 1
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.CommandReceipt).where(m.CommandReceipt.key == key)) == 1

    # A newer edit names the first supervisor again.
    current = replies[0]['workspace']
    relinked = next(row for row in h.detail(current)['shifts'] if row['id'] == session['id'])
    newer = commit(h, link_edit(current, relinked, trainee, first))
    latest = stored(h, w)
    assert latest['assignments'][session['id'], trainee]['supervisor_person_id'] == first
    # Retrying the older edit returns its receipt; a fresh key is stale; a changed body cannot reuse the key.
    again = commit(h, edit, key=key, fingerprint=fingerprint)
    assert again['workspace']['revision'] == w['revision'] + 1
    stale = commit(h, edit, fingerprint=fingerprint, status=409)
    assert stale['error']['code'] in {'STALE_PREVIEW', 'STALE_REVISION'}
    unbound = commit(h, edit, status=409)
    assert unbound['error']['code'] == 'STALE_REVISION' and unbound['error']['details']['recoverable'] is True
    reused = commit(h, link_edit(w, session, trainee, first), key=key, status=409)
    assert reused['error']['code'] == 'IDEMPOTENCY_CONFLICT'
    assert stored(h, w) == latest
    assert latest['revision'] == newer['workspace']['revision']


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_review_waits_for_the_check_of_the_saved_revision(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    fingerprint = h.client('coordinator').post('/api/planner/preview', json=edit).json()['source_fingerprint']
    w = commit(h, edit, fingerprint=fingerprint)['workspace']
    assert h.lifecycle(w, 'submit', status=409)['error']['code'] == 'CHECK_NOT_CURRENT'
    # A second edit while the first edit's check waits replaces that check; review still waits.
    current = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    w = commit(h, link_edit(w, current, trainee, first))['workspace']
    with transaction(h.app.state.engine) as db:
        jobs = sorted((row.status, row.error_code or '') for row in db.scalars(
            select(m.Job).where(m.Job.workspace_id == w['id'], m.Job.kind == 'validation', m.Job.status != 'succeeded')))
    assert jobs == [('failed', 'STALE_INPUTS'), ('queued', '')]
    assert h.lifecycle(w, 'submit', status=409)['error']['code'] == 'CHECK_NOT_CURRENT'
    assert process_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        assert not planning.assignment_check_pending(workspace)
        assert workspace.validation['fingerprint'] == h.snapshot(w)['fingerprint']
    submitted = h.lifecycle(w, 'submit')['workspace']
    assert submitted['status'] == 'submitted' and submitted['revision'] > w['revision']


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_superseded_running_check_frees_the_single_check_slot_at_once(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    assert check_slot_limit(h.settings) == 1
    engine = h.app.state.engine
    w = commit(h, link_edit(w, session, trainee, second))['workspace']
    with transaction(engine, write=True) as db:
        running = claim_job(db, kinds=CHECK_KINDS)  # a check lane is computing this one
    assert running['kind'] == 'validation'
    current = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    w = commit(h, link_edit(w, current, trainee, first))['workspace']
    # The newer edit's check is admitted while the obsolete one is still computing.
    with transaction(engine, write=True) as db:
        fresh = claim_job(db, kinds=CHECK_KINDS)
    assert fresh['kind'] == 'validation' and fresh['id'] != running['id']
    with transaction(engine, write=True) as db:
        old = db.get(m.Job, running['id'])
        assert (old.status, old.error_code) == ('failed', 'STALE_INPUTS')
        # Its next lease renewal stops the obsolete computation (the check budget raises Cancelled).
        assert heartbeat_job(db, running, {}) is False
        assert heartbeat_job(db, fresh, {}) is True


def shown(reply):
    """What the coordinator is shown: each trial creates its own row ids."""
    return (reply['source_fingerprint'], reply['impact'], reply['counts'], finding_keys(reply['validation']),
            reply['validation']['error_count'])


class TrialStatements:
    """The preview trial's write-transaction statements as the engine runs them.

    Each row records the lock wait in force (`lock_ms`: PostgreSQL's lock_timeout, SQLite's busy timeout), the trial's
    write phase ('lock' while it queues for SQLite's writer, then 'operation'), whether the rota was held when the
    statement started and ended, how long it took, and its error. Only write transactions are recorded, so the
    holder is not."""

    def __init__(self, engine):
        self.engine, self.rows, self.held, self.changed = engine, [], True, threading.Condition()
        self.listeners = (('before_cursor_execute', self.started), ('after_cursor_execute', self.ended),
                          ('handle_error', self.failed))

    def __enter__(self):
        for name, listener in self.listeners:
            event.listen(self.engine, name, listener)
        return self

    def __exit__(self, *exc):
        for name, listener in self.listeners:
            event.remove(self.engine, name, listener)

    def started(self, connection, cursor, statement, parameters, context, executemany):
        if state := connection.info.get('rota_write'):
            # The engine's own listener ran first and set this statement's limits.
            row = {'sql': statement.split(None, 2)[:2], 'lock_ms': (state.get('limits') or (None,))[0],
                   'phase': state.get('phase', 'lock'), 'held_at_start': self.held, 'at': time.monotonic()}
            context._trial_statement = row
            self.record(lambda: self.rows.append(row))

    def ended(self, connection, cursor, statement, parameters, context, executemany):
        if row := getattr(context, '_trial_statement', None):
            self.record(lambda: row.update(held_at_end=self.held, took=time.monotonic() - row['at'], error=None))

    def failed(self, context):
        if row := getattr(context.execution_context, '_trial_statement', None):
            self.record(lambda: row.update(held_at_end=self.held, took=time.monotonic() - row['at'],
                                           error=context.original_exception))

    def record(self, change):
        with self.changed:
            change()
            self.changed.notify_all()

    def release(self):
        self.record(lambda: setattr(self, 'held', False))

    def first(self, wanted, pending):
        """The first statement `wanted` accepts, once one is seen; None if the reply came first (bounded)."""
        pending.add_done_callback(lambda _: self.record(lambda: None))
        found = lambda: next((row for row in self.rows if wanted(row)), None)
        with self.changed:
            self.changed.wait_for(lambda: found() or pending.done(), timeout=60)
            return found()

    def unanswered_for(self, row, seconds):
        """Whether `row` is still running after `seconds`; returns as soon as it ends."""
        with self.changed:
            return not self.changed.wait_for(lambda: 'held_at_end' in row, timeout=seconds)

    def summary(self):
        return [(*row['sql'], row['lock_ms'], row['phase'], row['held_at_start'], row.get('held_at_end'),
                 type(row.get('error')).__name__) for row in self.rows]


def refused_by_the_held_rota(row):
    """A statement started while the rota was held and turned away at its lock wait, as lock_not_available
    (PostgreSQL) or a busy writer (SQLite)."""
    error = row.get('error')
    return row['held_at_start'] and error is not None and (
        getattr(error, 'sqlstate', None) == '55P03' or 'database is locked' in str(error))


def queued_for_the_held_writer(row):
    """SQLite's trial asking for the writer while the rota is held: it cannot proceed before the release."""
    return row['held_at_start'] and row['sql'] == ['BEGIN', 'IMMEDIATE']


def controlled_clock(monkeypatch):
    """The write budget's clock: real time plus the jumps `advance(seconds)` makes."""
    from apps.api import db as database
    real, offset = database.time, [0.0]
    monkeypatch.setattr(database, 'time', SimpleNamespace(monotonic=lambda: real.monotonic() + offset[0],
                                                          sleep=real.sleep))
    return lambda seconds: offset.__setitem__(0, offset[0] + seconds)


def preview_behind_a_writer(h, w, edit, holder, contending, *, then=None, **limits):
    """Preview `edit` while another connection holds the rota, under the given write `limits`.

    `holder` 'lock' only locks the rota; 'write' also commits a change to its row on release. The rota stays held
    until the trial is seen contending for it (`contending` accepts one of its statements), then
    `then(pending, statement, statements)` runs while it is still held. Returns the reply, that statement, whether the reply came while held, and all the
    trial's statements."""
    client = h.client('coordinator')
    engine = h.app.state.engine
    settings = engine.get_execution_options()['rota_write_settings']
    engine.update_execution_options(rota_write_settings=replace(settings, **limits))
    try:
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                        headers={**client.headers, 'accept-encoding': 'identity'}) as preview_client, \
                ThreadPoolExecutor(1) as pool, TrialStatements(engine) as statements:
            with engine.begin() as other:
                if engine.dialect.name == 'sqlite':
                    other.exec_driver_sql('BEGIN IMMEDIATE')
                else:
                    other.execute(text('SELECT id FROM workspaces WHERE id = :id FOR UPDATE'), {'id': w['id']})
                if holder == 'write':
                    # A finished background check stores its result on the rota row without a new revision.
                    other.execute(text('UPDATE workspaces SET validation = validation WHERE id = :id'), {'id': w['id']})
                pending = pool.submit(preview_client.post, '/api/planner/preview', json=edit)
                try:
                    contention = statements.first(contending, pending)
                    if contention is not None and then is not None:
                        then(pending, contention, statements)
                    answered_while_held = pending.done()
                finally:
                    statements.release()
            return pending.result(timeout=60), contention, answered_while_held, statements
    finally:
        engine.update_execution_options(rota_write_settings=settings)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('holder', ['lock', 'write'])
def test_preview_behind_a_same_rota_writer_keeps_the_configured_lock_limit(h, monkeypatch, holder):
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    reference = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert reference.status_code == 200, reference.text
    before = stored(h, w)
    postgres = h.app.state.engine.dialect.name == 'postgresql'

    def outlast_the_lock_limit(pending, queued, statements):
        # SQLite's trial asked for the writer while it was held: keep it held until that request has gone unanswered
        # for twice the lock limit. Ends at once (failing) if the request is answered first.
        assert statements.unanswered_for(queued, 0.2), statements.summary()
    # Held until the trial is seen contending for this rota, then released (its change committed for 'write').
    response, contention, answered_while_held, statements = preview_behind_a_writer(
        h, w, edit, holder, refused_by_the_held_rota if postgres else queued_for_the_held_writer,
        then=None if postgres else outlast_the_lock_limit, command_lock_timeout_ms=100)
    seen = (response.status_code, statements.summary())
    assert contention is not None, seen
    if postgres:
        # The snapshot trial takes no writer: inside its operation, the held row turned it away at the configured
        # lock limit (not the statement limit) while the rota was still held.
        assert (contention['phase'], contention['lock_ms'], contention['held_at_end']) == ('operation', 100, True), seen
        assert refused_by_the_held_rota(contention), seen
        # The refused pass saved nothing. With budget left, prepare_then_replay starts a fresh pass on a fresh
        # snapshot (preview_pass), which reads the released rota.
        assert not answered_while_held, seen
        assert any(row['phase'] == 'operation' and row['held_at_start'] is False for row in statements.rows), seen
    else:
        # SQLite's trial queues for the writer within its write budget, not the lock limit: it waited past the lock
        # limit, proceeded only once released, then its operation read the released rota.
        assert contention['lock_ms'] > 100 and contention['error'] is None, seen
        assert contention['held_at_end'] is False and not answered_while_held, seen
        assert any(row['phase'] == 'operation' and row['held_at_start'] is False for row in statements.rows), seen
    assert response.status_code == 200, response.text
    assert shown(response.json()) == shown(reference.json())
    assert stored(h, w) == before
    again = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert again.status_code == 200, again.text
    assert shown(again.json()) == shown(reference.json())


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('holder', ['lock', 'write'])
def test_preview_queued_for_the_writer_ends_with_its_write_budget(h, monkeypatch, holder):
    """One write budget bounds the trial's wait for a held rota: when it runs out, the preview answers busy while
    the rota is still held, and writes nothing."""
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    before = stored(h, w)
    advance = controlled_clock(monkeypatch)
    postgres = h.app.state.engine.dialect.name == 'postgresql'
    # PostgreSQL's budget sits far above its lock limit, so the request's own reads (slow under load in rounds 9 and
    # 10) cannot spend it before the trial meets the held row. SQLite's writer wait runs on SQLite's own busy timer,
    # not this clock, so its budget stays short. Either way the controlled clock then passes it without waiting.
    budget_ms = 10_000 if postgres else 300

    def exhaust_the_budget(pending, refusal, statements):
        # The trial was turned away with budget left. Its clock now passes the budget, so no fresh pass may start,
        # and the reply is awaited while the rota is still held.
        advance(budget_ms / 1000 + 1)
        pending.result(timeout=60)
    response, contention, answered_while_held, statements = preview_behind_a_writer(
        h, w, edit, holder, refused_by_the_held_rota, then=exhaust_the_budget,
        command_lock_timeout_ms=100, command_write_budget_ms=budget_ms)
    seen = (response.status_code, statements.summary())
    assert contention is not None and answered_while_held, seen
    if postgres:
        # PostgreSQL's operation was refused at the lock limit, well inside the budget.
        assert (contention['phase'], contention['lock_ms']) == ('operation', 100), seen
    else:
        # SQLite's wait for the writer was bounded by the budget, not the lock limit.
        assert contention['phase'] == 'lock' and contention['lock_ms'] <= 300, seen
    assert response.status_code == 503 and response.json()['error']['code'] == s.DATABASE_READ_TIMEOUT, response.text
    assert stored(h, w) == before


def finding_keys(validation):
    return sorted((f['code'], f.get('shift_id') or '', f.get('person_id') or '', f['severity'])
                  for f in validation['findings'])


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_session_edit_preview_leaves_a_running_check_alone(h, monkeypatch):
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    engine = h.app.state.engine
    w = commit(h, link_edit(w, session, trainee, second))['workspace']
    with transaction(engine, write=True) as db:
        running = claim_job(db, kinds=CHECK_KINDS)  # the saved edit's check is computing
    current = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    edit = link_edit(w, current, trainee, first)
    before = stored(h, w)
    previewed = h.client('coordinator').post('/api/planner/preview', json=edit)
    assert previewed.status_code == 200, previewed.text
    preview = previewed.json()
    assert stored(h, w) == before, 'A preview saves nothing'
    with transaction(engine) as db:
        assert db.get(m.Job, running['id']).status == 'running', 'A preview never replaces a running check'
    # The preview reports what the complete check of the saved edit finds.
    w = commit(h, edit, fingerprint=preview['source_fingerprint'])['workspace']
    assert process_one(engine)
    with transaction(engine) as db:
        checked = db.get(m.Workspace, w['id']).validation
    assert not checked.get('display_pending')
    assert finding_keys(preview['validation']) == finding_keys(checked)
    assert (preview['validation']['error_count'], preview['validation']['valid']) == (
        checked['error_count'], checked['valid'])


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_main_pass_claims_a_queued_edit_check_before_its_maintenance(h, monkeypatch):
    from apps.worker import main as worker
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    engine = h.app.state.engine
    calls = []
    claim_pending, housekeeping = worker.claim_pending, worker.housekeeping
    monkeypatch.setattr(worker, 'claim_pending', lambda *a, **k: calls.append('claim') or claim_pending(*a, **k))
    monkeypatch.setattr(worker, 'housekeeping', lambda *a, **k: calls.append('maintenance') or housekeeping(*a, **k))
    worker.process_one(engine)
    assert calls == ['maintenance', 'claim'], 'With nothing queued, maintenance runs first'
    calls.clear()
    w = commit(h, link_edit(w, session, trainee, second))['workspace']
    assert worker.process_one(engine)
    # The saved edit's check is claimed at once; this same pass still runs maintenance after it.
    assert calls == ['claim', 'maintenance']
    with transaction(engine) as db:
        assert not planning.assignment_check_pending(db.get(m.Workspace, w['id']))


def check_pending(h, w):
    with transaction(h.app.state.engine) as db:
        return planning.assignment_check_pending(db.get(m.Workspace, w['id']))


def live_checks(h, w):
    with transaction(h.app.state.engine) as db:
        return sorted((row.id, row.status, row.error_code or '') for row in db.scalars(select(m.Job).where(
            m.Job.workspace_id == w['id'], m.Job.kind == 'validation', m.Job.status.in_(('queued', 'running', 'failed')))))


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_pending_edit_patch_names_its_queued_check_to_its_author_only(h, monkeypatch):
    from apps.api.live import _workspace_edit_fields
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    preview = h.client('coordinator').post('/api/planner/preview', json=edit).json()
    assert 'validation_job_id' not in json.dumps(preview), 'A preview queues no check and names none'
    before = live_checks(h, w)
    key, client = str(uuid4()), h.client('coordinator')
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers=client.headers) as retry_client, ThreadPoolExecutor(2) as pool:
        replies = list(pool.map(lambda c: commit(h, edit, key=key, fingerprint=preview['source_fingerprint'], client=c),
                                (client, retry_client)))
    job_id = replies[0]['delta']['validation_job_id']
    # A joined retry names the one check its single write queued.
    assert [reply['delta']['validation_job_id'] for reply in replies] == [job_id] * 2
    assert live_checks(h, w) == sorted([*before, (job_id, 'queued', '')])
    # Named while pending only: review still waits for that check.
    assert check_pending(h, w)
    assert h.get('coordinator', f'/api/jobs/{job_id}/status')['job']['status'] == 'queued'
    h.get('approver', f'/api/jobs/{job_id}/status', status=403)
    # Other live subscribers never get the author's check. Its seated rows carry labels projected for each reader,
    # so subscribers get the bare invalidation and read afresh; the check itself stays a job that any reader
    # authorised for jobs may look up, as the coordinator did above.
    shared = _workspace_edit_fields({**replies[0], 'health': replies[0].get('health') or {},
                                     'fix_list_delta': replies[0].get('fix_list_delta') or {}})
    assert shared == {}
    unseated = {**replies[0]['delta'], 'shifts': [{**row, 'participants': []} for row in replies[0]['delta']['shifts']]}
    shared = _workspace_edit_fields({**replies[0], 'delta': unseated, 'health': replies[0].get('health') or {},
                                     'fix_list_delta': replies[0].get('fix_list_delta') or {}})
    assert shared['delta']['revision'] == replies[0]['delta']['revision']
    assert 'validation_job_id' not in shared['delta']

    # While the saved rows are still current, a same-key replay and then its receipt read each name exactly the
    # original queued check at the original committed revision, content and Undo identity, with no reread. Each is
    # checked before the next is sent: nothing is queued, written or recorded twice.
    held, queued, original = stored(h, w), live_checks(h, w), replies[0]['workspace']
    assert (job_id, 'queued', '') in queued

    def current_and_unchanged(receipt, step):
        assert 'workspace_reread_required' not in receipt, step
        assert receipt['delta']['validation_job_id'] == job_id, step
        assert (receipt['workspace']['id'], receipt['workspace']['revision'], receipt['workspace']['content_revision'],
                receipt['workspace']['undo_change_id']) == (original['id'], original['revision'],
                                                            original['content_revision'], original['undo_change_id']), step
        assert (stored(h, w), live_checks(h, w)) == (held, queued), step
        assert check_pending(h, w), step
        with transaction(h.app.state.engine) as db:
            assert db.scalar(select(func.count()).select_from(m.CommandReceipt)
                             .where(m.CommandReceipt.key == key)) == 1, step
    current_and_unchanged(commit(h, edit, key=key, fingerprint=preview['source_fingerprint']), 'same-key replay')
    read = h.client('coordinator').get(f'/api/commands/{key}')
    assert read.status_code == 200, read.text
    current_and_unchanged(read.json()['result'], 'receipt read')

    # A newer edit supersedes that check and names its own.
    current = next(row for row in h.detail(replies[0]['workspace'])['shifts'] if row['id'] == session['id'])
    newer = commit(h, link_edit(replies[0]['workspace'], current, trainee, first))
    fresh = newer['delta']['validation_job_id']
    assert fresh != job_id
    assert live_checks(h, w) == sorted([*before, (job_id, 'failed', 'STALE_INPUTS'), (fresh, 'queued', '')])
    # The older seated receipt's rows are no longer current. Its same-key replay and its receipt read each ask for a
    # reread at the original committed revision, content and Undo identity, with no patch, rows, check (even nested),
    # health, issue, fix-list, seat currency, rank or wish label, and neither check's job. Nothing is queued or written.
    def keys(value):
        if isinstance(value, dict):
            return set(value) | {name for item in value.values() for name in keys(item)}
        if isinstance(value, list):
            return {name for item in value for name in keys(item)}
        return set()
    kept, checks, original = stored(h, w), live_checks(h, w), replies[0]['workspace']
    replayed = commit(h, edit, key=key, fingerprint=preview['source_fingerprint'])
    status = h.client('coordinator').get(f'/api/commands/{key}')
    assert status.status_code == 200, status.text
    for receipt in (replayed, status.json()['result']):
        assert receipt['workspace_reread_required'] is True
        assert (receipt['delta'], receipt['shifts'], receipt['removed_shift_ids']) == (None, [], [])
        assert (receipt['workspace']['id'], receipt['workspace']['revision'], receipt['workspace']['content_revision'],
                receipt['workspace']['undo_change_id']) == (original['id'], original['revision'],
                                                            original['content_revision'], original['undo_change_id'])
        assert not {'validation', 'health', 'issues', 'fix_list', 'fix_list_delta', 'seat_currency', 'participants',
                    'rank', 'wish_effects', 'validation_job_id', 'job_id'} & keys(receipt)
        assert job_id not in json.dumps(receipt) and fresh not in json.dumps(receipt)
    assert (stored(h, w), live_checks(h, w)) == (kept, checks)
    assert h.get('coordinator', f'/api/jobs/{job_id}/status')['job']['status'] == 'failed'
    # A refused edit rolls back: no check is queued and none is named.
    refused = commit(h, edit, status=409)
    assert 'validation_job_id' not in json.dumps(refused)
    assert live_checks(h, w) == sorted([*before, (job_id, 'failed', 'STALE_INPUTS'), (fresh, 'queued', '')])


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_out_of_order_lead_and_link_previews_each_bind_the_rota_they_saw(h, monkeypatch):
    """A lead change and a link change on one session are previewed together and their replies read in reverse.
    Neither writes. The link saves with its own binding; the lead preview predates that save, so its save is refused
    and overwrites nothing. A fresh lead preview then saves, keeping both changes."""
    from threading import Barrier
    from apps.api.services import planning_preparation
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    link, lead = link_edit(w, session, trainee, second), lead_edit(w, session, second)
    before = stored(h, w)
    client = h.client('coordinator')
    # Deterministic overlap: both previews start before either computes, and both finish computing before either
    # replies. Each gate sits outside the preview's transactions, so neither holds the writer while it waits.
    started, finished, real = Barrier(2, timeout=120), Barrier(2, timeout=120), planning_preparation.prepare_then_replay

    def gated(*args, **kwargs):
        started.wait()
        result = real(*args, **kwargs)
        finished.wait()
        return result
    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', gated)
    with TestClient(h.app, base_url=h.settings.public_origin, cookies=client.cookies,
                    headers=client.headers) as other_tab, ThreadPoolExecutor(2) as pool:
        pending = [pool.submit(tab.post, '/api/planner/preview', json=edit) for tab, edit in ((client, lead),
                                                                                             (other_tab, link))]
        replies = [future.result(timeout=120) for future in reversed(pending)]
    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', real)
    assert [reply.status_code for reply in replies] == [200, 200], [reply.text for reply in replies]
    link_reply, lead_reply = (reply.json() for reply in replies)
    assert link_reply['source_revision'] == lead_reply['source_revision'] == w['revision']
    assert stored(h, w) == before, 'Neither preview writes'
    saved = commit(h, link, fingerprint=link_reply['source_fingerprint'])
    linked = stored(h, w)
    only_link_changed(before, linked, session, trainee, second)
    # The lead edit retried at the current revision still carries its older preview's binding: refused by it alone.
    rebased = {**lead, 'expected_revision': saved['workspace']['revision']}
    refused = commit(h, rebased, fingerprint=lead_reply['source_fingerprint'], status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW', refused
    assert stored(h, w) == linked, 'The older preview overwrote nothing'
    current = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == session['id'])
    fresh = lead_edit(saved['workspace'], current, second)
    commit(h, fresh, fingerprint=previewed(h, fresh))
    final = stored(h, w)['assignments']
    assert final[session['id'], trainee]['supervisor_person_id'] == second
    assert (final[session['id'], first]['team_lead'], final[session['id'], second]['team_lead']) == (False, True)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_only_a_change_to_the_same_rota_is_a_conflict(h, monkeypatch):
    """Another coordinator's save on a different rota leaves a preview's binding intact: no spurious conflict. Their
    save on this rota is a genuine one: the earlier preview is refused, their change is kept and nothing of ours is
    written."""
    from tests.governance_support import identity
    freeze_clock(monkeypatch)
    other = 'other-coordinator'
    identity(h, other, ['coordinator'])
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    held = previewed(h, edit)
    elsewhere = h.command(other, 'workspace.create', {'name': 'Synthetic other rota', 'starts_on': '2026-10-04',
                                                      'ends_on': '2026-10-11'})['workspace']
    h.shift(elsewhere, *LATER, people=[], role=other)
    w = commit(h, edit, fingerprint=held)['workspace']
    current = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    mine = link_edit(w, current, trainee, first)
    held = previewed(h, mine)
    theirs = h.command(other, 'shift.update', lead_edit(w, current, second)['payload'], revision=w['revision'])
    kept = stored(h, w)
    # Even at their new revision, our preview's binding no longer holds: refused by the binding itself.
    rebased = {**mine, 'expected_revision': theirs['workspace']['revision']}
    refused = commit(h, rebased, fingerprint=held, status=409)
    assert refused['error']['code'] == 'STALE_PREVIEW', refused
    assert stored(h, w) == kept
    assert kept['assignments'][session['id'], second]['team_lead'] is True
    assert kept['assignments'][session['id'], trainee]['supervisor_person_id'] == second


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_saved_link_reads_back_at_once_while_its_check_is_pending(h, monkeypatch):
    """The save is committed before its whole-rota check runs: a refresh shows the saved link straight away, with the
    check still pending; once the check has run, the same link is shown with the current rota's check."""
    freeze_clock(monkeypatch)
    w, session, trainee, _, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    saved = commit(h, edit, fingerprint=previewed(h, edit))

    def link_and_revision():
        detail = h.detail(w)
        row = next(row for row in detail['shifts'] if row['id'] == session['id'])
        return {p['person_id']: p.get('supervisor_person_id') for p in row['participants']}[trainee], \
            detail['workspace']['revision'], detail['workspace']['validation']
    link, revision, _ = link_and_revision()
    assert (link, revision) == (second, saved['workspace']['revision'])
    assert check_pending(h, w) and any(row[1] == 'queued' for row in live_checks(h, w))
    assert process_one(h.app.state.engine)
    link, revision, validation = link_and_revision()
    assert (link, revision) == (second, saved['workspace']['revision'])
    assert not check_pending(h, w) and validation['fingerprint'] == h.snapshot(w)['fingerprint']


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_saved_session_row_matches_a_reread_for_every_seat(h, monkeypatch):
    """The saved reply's session row and its pending patch replace the planner's copy whole, so every seat carries
    the dated rank label and wish effects a reread shows this viewer: the relinked trainee's seat and the unchanged
    supervisors' seats alike, with wishes on that day and ranks that start before and after it."""
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    labels = {}

    def prepare(w, trainee, first, second):
        for key, person, starts in (('earlier', first, '2026-10-01'), ('later', second, '2026-10-05')):
            name = f'Synthetic {key} rank'
            category = h.configure('categories', {'name': name, 'starts_on': '2020-01-01'})['record']['id']
            h.command('coordinator', 'membership.create', {'person_id': person, 'category_id': category,
                                                           'starts_on': starts})
            labels[key] = name
        labels['trainee wish'] = wish(h, '2026-10-04', kind='prefer_off')['wish']['id']  # the trainee's own
        labels['first wish'] = wish(h, '2026-10-04', kind='prefer_on', role='coordinator', person=first)['wish']['id']
    w, session, trainee, first, second = supervised_draft(h, prepare)
    edit = link_edit(w, session, trainee, second)
    saved = commit(h, edit, fingerprint=previewed(h, edit))
    reread = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == session['id'])
    [patched] = saved['delta']['shifts']
    replied = [row for row in saved.get('shifts', ()) if row['id'] == session['id']]  # the compact reply may omit it
    seats = {p['person_id']: p for p in reread['participants']}
    for row in (patched, *replied):
        mine = {p['person_id']: p for p in row['participants']}
        # The changed seat and the unchanged ones, each compared whole with the reread.
        assert mine[trainee] == seats[trainee]
        assert {pid: mine[pid] for pid in (first, second)} == {pid: seats[pid] for pid in (first, second)}
        assert row['participants'] == reread['participants']
    assert seats[trainee]['supervisor_person_id'] == second
    assert seats[trainee]['wish_effects'] == [{'wish_id': labels['trainee wish'], 'effect': 'against'}]
    assert seats[first]['wish_effects'] == [{'wish_id': labels['first wish'], 'effect': 'grants'}]
    assert seats[second]['wish_effects'] == []
    # Dated on the session's local day: a rank that started before it is shown, one starting after it is not.
    assert labels['earlier'] in seats[first]['rank'] and labels['later'] not in seats[second]['rank']


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_seat_projections_run_after_the_writer_and_only_for_a_current_reader(h, monkeypatch):
    """Many unrelated standing wishes: the save's writer does no new wish expansion (the reply's labels are projected
    in a read after it), the patch keeps its limits, and an authorised receipt read gets the same seats as a reread.
    Once the reader loses their role, neither a receipt read nor a replay returns anything, so no label leaks."""
    import inspect as stack_inspect
    from apps.api.services import wishes
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    noted = {}

    def prepare(w, trainee, first, second):
        with transaction(h.app.state.engine, write=True) as db:
            department = db.get(m.Department, h.seed['department_id'])
            others = [m.Person(organisation_id=department.organisation_id, display_name=f'Synthetic bystander {i}')
                      for i in range(12)]
            db.add_all(others)
            db.flush()
            db.add_all(m.Membership(person_id=p.id, category_id=h.seed['category'], department_id=department.id,
                                    starts_on=datetime(2020, 1, 1).date()) for p in others)
            ids = [p.id for p in others]
        for person in ids:  # standing wishes of people on no session of this edit
            h.command('coordinator', 'wish.create', {'person_id': person, 'kind': 'prefer_off',
                                                     'repeat': {'weekdays': [0, 1, 2, 3, 4, 5, 6], 'starts_on': '2026-10-01'}})
        noted['wish'] = wish(h, '2026-10-04', kind='prefer_off')['wish']['id']  # the trainee's own, relevant
    w, session, trainee, first, second = supervised_draft(h, prepare)
    calls, real = [], wishes.snapshot_wishes

    def spied(db, *args, **kwargs):
        caller = stack_inspect.stack()[1].function
        calls.append((caller, bool(db.connection().info.get('rota_write'))))
        return real(db, *args, **kwargs)
    monkeypatch.setattr(wishes, 'snapshot_wishes', spied)
    edit = link_edit(w, session, trainee, second)
    fingerprint = previewed(h, edit)
    calls.clear()
    key = str(uuid4())
    saved = commit(h, edit, key=key, fingerprint=fingerprint)
    projections = [in_writer for caller, in_writer in calls if caller == 'seat_projections']
    assert projections == [False], calls  # once, in its own read after the writer
    [patched] = saved['delta']['shifts']
    assert len(saved['delta']['findings']['items']) <= s.EDIT_DELTA_LIMITS['findings']
    reread = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == session['id'])
    assert patched['participants'] == reread['participants']
    assert {p['person_id']: p['wish_effects'] for p in reread['participants']}[trainee] == [
        {'wish_id': noted['wish'], 'effect': 'against'}]
    # The stored receipt holds no projected label; an authorised receipt read projects for its reader.
    with transaction(h.app.state.engine) as db:
        stored_receipt = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key)).result
    assert noted['wish'] not in json.dumps(stored_receipt)
    status = h.client('coordinator').get(f'/api/commands/{key}')
    assert status.status_code == 200, status.text
    assert status.json()['result']['delta']['shifts'][0]['participants'] == reread['participants']
    # The reader loses their role: no receipt read or replay returns the rows or their labels.
    with transaction(h.app.state.engine, write=True) as db:
        for binding in db.scalars(select(m.RoleBinding).where(
                m.RoleBinding.identity_id == h.seed['identities']['coordinator'])):
            binding.revoked = True
    for reply in (h.client('coordinator').get(f'/api/commands/{key}'),
                  h.client('coordinator').post('/api/commands', headers={'idempotency-key': key},
                                               json={**edit, 'expected_fingerprint': fingerprint})):
        assert reply.status_code in {401, 403, 404}, reply.text
        assert noted['wish'] not in reply.text and 'wish_effects' not in reply.text


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('wishes', ['none', 'unrelated only', 'own'])
def test_absent_and_empty_wish_effects_match_a_reread(h, monkeypatch, wishes):
    """With no funded wish at all, or funded wishes only for a bystander, every seat carries an explicit empty list,
    as the full reread does; the trainee's own funded wish gives that seat alone its effect. The saved patch agrees
    with the reread every time, and a bystander's wish never reaches the reply."""
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    noted = {}

    def prepare(w, trainee, first, second):
        if wishes in {'unrelated only', 'own'}:
            with transaction(h.app.state.engine, write=True) as db:
                department = db.get(m.Department, h.seed['department_id'])
                bystander = m.Person(organisation_id=department.organisation_id, display_name='Synthetic bystander')
                db.add(bystander)
                db.flush()
                db.add(m.Membership(person_id=bystander.id, category_id=h.seed['category'],
                                    department_id=department.id, starts_on=datetime(2020, 1, 1).date()))
                person = bystander.id
            noted['bystander'] = h.command('coordinator', 'wish.create', {
                'person_id': person, 'first_day': '2026-10-04', 'last_day': '2026-10-04', 'kind': 'prefer_off',
                'points': 1})['wish']['id']
        if wishes == 'own':
            noted['own'] = wish(h, '2026-10-04', kind='prefer_off')['wish']['id']  # the trainee's own
    w, session, trainee, first, second = supervised_draft(h, prepare)
    edit = link_edit(w, session, trainee, second)
    saved = commit(h, edit, fingerprint=previewed(h, edit))
    reread = next(row for row in h.detail(saved['workspace'])['shifts'] if row['id'] == session['id'])
    [patched] = saved['delta']['shifts']
    assert patched['participants'] == reread['participants'] and 'workspace_reread_required' not in saved
    replied = {p['person_id']: p['wish_effects'] for p in patched['participants']}
    assert replied == {p['person_id']: p['wish_effects'] for p in reread['participants']}
    own = [{'wish_id': noted['own'], 'effect': 'against'}] if wishes == 'own' else []
    assert replied == {trainee: own, first: [], second: []}
    if wishes != 'none':  # a bystander's funded wish labels no seat and never reaches the reply
        assert noted['bystander'] not in json.dumps(saved)


def interleaved(monkeypatch, after_commit):
    """Run `after_commit()` between the command's commit and its reply's seat projection."""
    from apps.api import main
    real = main.execute

    def execute(*args, **kwargs):
        result = real(*args, **kwargs)
        after_commit()
        return result
    monkeypatch.setattr(main, 'execute', execute)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
@pytest.mark.parametrize('race', ['role lost, login kept', 'rota changed', 'inputs changed'])
def test_a_reply_that_cannot_be_projected_asks_for_a_reread_and_stays_committed(h, monkeypatch, race):
    """Between the commit and the reply's projection the reader loses planning access (keeping their login), the rota
    moves on, or the inputs change: the committed save answers with `workspace_reread_required`, no patch, rows,
    fix-list or issue detail, and no label; the save, its revision and its Undo stand."""
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    noted = {}
    w, session, trainee, first, second = supervised_draft(
        h, lambda *_: noted.update(wish=wish(h, '2026-10-04', kind='prefer_off')['wish']['id']))
    edit = link_edit(w, session, trainee, second)
    fingerprint = previewed(h, edit)
    coordinator = h.seed['identities']['coordinator']

    def race_now():
        with transaction(h.app.state.engine, write=True) as db:
            if race == 'role lost, login kept':
                for binding in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == coordinator)):
                    db.add(m.RoleBinding(identity_id=coordinator, department_id=binding.department_id, role='staff',
                                         starts_on=binding.starts_on))
                    binding.revoked = True
            elif race == 'rota changed':
                db.get(m.Workspace, w['id']).revision += 1
            else:
                db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    interleaved(monkeypatch, race_now)
    key = str(uuid4())
    reply = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key},
                                         json={**edit, 'expected_fingerprint': fingerprint})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body['workspace_reread_required'] is True
    assert (body['delta'], body['shifts'], body['removed_shift_ids']) == (None, [], [])
    assert not {'fix_list_delta', 'fix_list', 'issues', 'seat_currency', 'validation', 'health'} & body.keys()
    assert 'validation' not in body['workspace'] and 'seat_currency' not in reply.text
    assert noted['wish'] not in reply.text and 'wish_effects' not in reply.text
    assert body['workspace']['revision'] == w['revision'] + 1 and body['workspace'].get('undo_change_id')
    if race == 'role lost, login kept':  # only the acknowledgement: no plan or person facts
        assert set(body) <= {'workspace', 'shift_id', 'workspace_reread_required', 'delta', 'shifts',
                             'removed_shift_ids'}
        assert set(body['workspace']) <= {'id', 'revision', 'content_revision', 'undo_change_id', 'can_undo'}
    reader = 'admin' if race == 'role lost, login kept' else 'coordinator'
    saved = next(row for row in h.get(reader, '/api/workspaces/' + w['id'])['shifts'] if row['id'] == session['id'])
    assert {p['person_id']: p.get('supervisor_person_id') for p in saved['participants']}[trainee] == second


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_receipts_project_only_while_their_rows_are_current_and_live_subscribers_reread(h, monkeypatch):
    """A receipt read right after the save projects its seats; once the inputs move it asks for a reread instead of
    attaching today's labels to the saved rows. The live change a second coordinator receives is the bare
    invalidation, and their reread shows the same labelled seats."""
    from apps.api import live
    from tests.governance_support import identity
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    identity(h, 'second-coordinator', ['coordinator'])
    noted = {}
    w, session, trainee, first, second = supervised_draft(
        h, lambda *_: noted.update(wish=wish(h, '2026-10-04', kind='prefer_off')['wish']['id']))
    signals, real_signal = [], live.signal

    def signal(db, department, **change):
        signals.append(change)
        return real_signal(db, department, **change)
    monkeypatch.setattr(live, 'signal', signal)
    edit = link_edit(w, session, trainee, second)
    key = str(uuid4())
    saved = commit(h, edit, key=key, fingerprint=previewed(h, edit))
    edits = [change for change in signals if change.get('scope') == 'workspace' and change.get('id') == w['id']]
    received = [live._change(change['scope'], change['id'], change.get('job_id'), delta=change.get('delta'),
                             workspace=change.get('workspace'), validation=change.get('validation'),
                             health=change.get('health'), fix_list_delta=change.get('fix_list_delta'), shared=True)
                for change in edits]
    assert received and all(set(change) == {'scope', 'id'} or 'delta' not in change for change in received)
    theirs = next(row for row in h.get('second-coordinator', '/api/workspaces/' + w['id'])['shifts']
                  if row['id'] == session['id'])
    [patched] = saved['delta']['shifts']
    assert theirs['participants'] == patched['participants']
    current = h.client('coordinator').get(f'/api/commands/{key}').json()['result']
    assert current['delta']['shifts'] == saved['delta']['shifts'] and 'workspace_reread_required' not in current
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    later = h.client('coordinator').get(f'/api/commands/{key}').json()['result']
    assert later['workspace_reread_required'] is True and later['delta'] is None and later['shifts'] == []
    assert not {'validation', 'health', 'seat_currency'} & later.keys() and 'validation' not in later['workspace']
    assert noted['wish'] not in json.dumps(later)


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_projection_reads_one_snapshot_and_a_change_after_its_check_only_moves_the_stamps(h, monkeypatch):
    """A rank recorded after the projection compared its stamps but before it read the ranks is not shown: the
    projection reads one consistent snapshot. That recording, a new wish and a standing wish's override each move
    the stamps, so the next receipt read asks for a reread instead."""
    from apps.api.services import people
    from tests.test_staff_wishes import wish
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    late_rank = h.configure('categories', {'name': 'Synthetic late rank', 'starts_on': '2020-01-01'})['record']['id']
    w = h.detail(w)['workspace']
    session = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])

    def stamps():
        with transaction(h.app.state.engine) as db:
            organisation = db.get(m.Organisation, h.seed['organisation_id'])
            return organisation.input_revision, organisation.availability_revision
    real, moved = people.duty_ranks, []

    def ranks_after_a_late_change(db, *args, **kwargs):
        if not moved:
            before = stamps()
            with transaction(h.app.state.engine, write=True) as writer:  # commits while the projection reads
                writer.add(m.Membership(person_id=first, category_id=late_rank, department_id=h.seed['department_id'],
                                        starts_on=datetime(2020, 1, 1).date()))
            moved.append(stamps() != before)
        return real(db, *args, **kwargs)
    monkeypatch.setattr(people, 'duty_ranks', ranks_after_a_late_change)
    edit = link_edit(w, session, trainee, second)
    key = str(uuid4())
    saved = commit(h, edit, key=key, fingerprint=previewed(h, edit))
    monkeypatch.setattr(people, 'duty_ranks', real)
    assert moved == [True], 'Recording the rank moved the input stamp'
    [patched] = saved['delta']['shifts']
    seats = {p['person_id']: p for p in patched['participants']}
    assert 'Synthetic late rank' not in seats[first]['rank'], 'One snapshot: the late rank is not projected'
    assert h.client('coordinator').get(f'/api/commands/{key}').json()['result']['workspace_reread_required'] is True
    # Wishes and a standing wish's override move the stamps too.
    before = stamps()
    wish(h, '2026-10-04', kind='prefer_off')
    after_wish = stamps()
    standing = h.command('coordinator', 'wish.create', {'person_id': first, 'kind': 'prefer_off',
                         'repeat': {'weekdays': [0, 1, 2, 3, 4, 5, 6], 'starts_on': '2026-10-01'}})['wish']
    after_standing = stamps()
    h.command('coordinator', 'wish.override', {'workspace_id': w['id'], 'skip': True}, standing['id'],
              standing['revision'])
    assert before < after_wish < after_standing < stamps()


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_a_failed_projection_acknowledges_the_committed_save_without_details_or_logged_values(h, monkeypatch, caplog):
    """An optional projection that fails leaves the save committed: the reply is the acknowledgement with the reread
    marker only, and the log names the error class, never its text."""
    import logging
    from apps.api.services import planning as planning_service
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    fingerprint = previewed(h, edit)

    def broken(*_args, **_kwargs):
        raise RuntimeError('synthetic-sensitive-value')
    monkeypatch.setattr(planning_service, 'seat_projections', broken)
    with caplog.at_level(logging.WARNING, logger='rota.api'):
        reply = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())},
                                             json={**edit, 'expected_fingerprint': fingerprint})
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert set(body) <= {'workspace', 'shift_id', 'workspace_reread_required', 'delta', 'shifts', 'removed_shift_ids'}
    assert body['workspace_reread_required'] is True and body['workspace']['revision'] == w['revision'] + 1
    logged = [record for record in caplog.records if record.getMessage() == 'reply_seat_projection_failed']
    assert logged and all(getattr(record, 'error', None) == 'RuntimeError' and not record.exc_info for record in logged)
    assert not any('synthetic-sensitive-value' in str(vars(record)) for record in caplog.records)
    saved = next(row for row in h.detail(w)['shifts'] if row['id'] == session['id'])
    assert {p['person_id']: p.get('supervisor_person_id') for p in saved['participants']}[trainee] == second


@pytest.mark.parametrize('h', ['sqlite', POSTGRES], indirect=True)
def test_no_public_response_carries_the_saved_stamps(h, monkeypatch):
    """The stamps a reply's rows were saved at stay internal: not in a preview, a fresh or replayed reply, a receipt
    read, a nested bulk reply or the stored rota."""
    freeze_clock(monkeypatch)
    w, session, trainee, first, second = supervised_draft(h)
    edit = link_edit(w, session, trainee, second)
    preview = h.client('coordinator').post('/api/planner/preview', json=edit)
    key = str(uuid4())
    fresh = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key},
                                         json={**edit, 'expected_fingerprint': preview.json()['source_fingerprint']})
    replay = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key},
                                          json={**edit, 'expected_fingerprint': preview.json()['source_fingerprint']})
    receipt = h.client('coordinator').get(f'/api/commands/{key}')
    w = fresh.json()['workspace']
    bulk = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'bulk.apply', 'target_id': None, 'expected_revision': None, 'payload': {'reason': 'Synthetic bulk', 'items': [{
            'item_kind': 'shift.create', 'target_id': w['id'], 'expected_revision': w['revision'], 'payload': {
                'workspace_id': w['id'], 'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
                'service_ids': [h.seed['services'][0]], 'start': LATER[0], 'end': LATER[1], 'attributes': {},
                'participants': [{'person_id': first, 'start': LATER[0], 'end': LATER[1]}]}}]}})
    detail = h.client('coordinator').get('/api/workspaces/' + w['id'])
    for reply in (preview, fresh, replay, receipt, bulk, detail):
        assert reply.status_code == 200, reply.text
        assert 'seat_currency' not in reply.text

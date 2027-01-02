"""Bounded outbox batches preserve recipient privacy, retries and delivery evidence."""
from datetime import date, timedelta
from time import perf_counter, process_time
from types import SimpleNamespace
import threading
import time
import uuid

import pytest
from sqlalchemy import func, insert, select, text

from apps.api import live, models as m
from apps.api.db import retry_write, transaction
from apps.api.services import announcements, audiences, event_delivery, events as event_service
from apps.api.version import build
from apps.worker import cover_alerts, main as worker
from packages.domain.time import aware
from tests.clock_support import freeze_clock
from tests.outbox_support import mature_undo_notifications
from tests.test_email_delivery import configuration
from tests.test_events import event, event_type, input_of, occurrences, repeat
from tests.test_organisation_isolation import OTHER, second_organisation
from tests.test_performance_budget import python_budget
from tests.test_event_delivery import scheduled


def enqueue(h, count):
    person = h.get('staff', '/api/me')['person_id']
    with transaction(h.app.state.engine, write=True) as db:
        events = [m.Outbox(department_id=h.seed['department_id'], event_key=uuid.uuid4().hex,
                          kind='availability', payload={'person_id': person,
                              'actor_id': h.seed['identities']['coordinator']}) for _ in range(count)]
        db.add_all(events)
        db.flush()
        return [event.id for event in events]


@pytest.fixture(scope="module")
def dispatched_department_notifications(scale_harness):
    pg = scale_harness('pg')
    # Each event reaches the staff member, approver and administrator, excluding its coordinator actor.
    event_ids = enqueue(pg, 100)
    started, wall_started = process_time(), perf_counter()
    processed = worker.process_one(pg.app.state.engine)
    elapsed = process_time() - started
    wall_elapsed = perf_counter() - wall_started
    print(f'300 notifications: {elapsed:.3f} CPU s / {wall_elapsed:.3f} wall s')
    return pg, event_ids, elapsed, processed, wall_elapsed


@pytest.mark.postgres
def test_300_notifications_dispatch_within_budget_postgres(dispatched_department_notifications):
    pg, _, _, processed, _ = dispatched_department_notifications
    assert processed
    with transaction(pg.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Notification)) == 300
        assert not db.scalar(select(m.Outbox.id).where(m.Outbox.state != 'available_in_app'))
        assert all(event.attempts == 1 for event in db.scalars(select(m.Outbox)))
    assert len(pg.get('staff', '/api/notifications')['notifications']) == 100
    assert pg.get('coordinator', '/api/notifications')['notifications'] == []
    # A second pass does not duplicate notifications or rewrite completed events.
    assert not worker.process_one(pg.app.state.engine)
    with transaction(pg.app.state.engine) as db:
        assert db.scalar(select(func.count()).select_from(m.Notification)) == 300
        assert all(event.attempts == 1 for event in db.scalars(select(m.Outbox)))


@pytest.mark.postgres
@pytest.mark.cpu_budget
def test_300_notifications_dispatch_within_budget_postgres_cpu_budget(dispatched_department_notifications):
    _, event_ids, elapsed, _, _ = dispatched_department_notifications
    assert elapsed < python_budget(3), (elapsed, len(event_ids))


@pytest.mark.postgres
@pytest.mark.wall_benchmark
def test_300_notifications_dispatch_within_budget_postgres_wall_benchmark(dispatched_department_notifications):
    _, event_ids, _, _, elapsed = dispatched_department_notifications
    assert elapsed < python_budget(3), (elapsed, len(event_ids))


@pytest.mark.postgres
def test_legacy_heartbeat_records_worker_release_postgres(pg, monkeypatch):
    engine = pg.app.state.engine
    monkeypatch.setenv('ROTA_BUILD_COMMIT', 'fedcba9876543210')
    with transaction(engine, write=True) as db:
        db.add(m.WorkerHeartbeat(worker_id=worker.WORKER_ID, started_at=m.now()-timedelta(days=1),
                                 last_seen_at=m.now()-timedelta(minutes=1), passes=39, release=None))
    worker._beat.pop(engine, None)
    before = m.now()
    worker.heartbeat(engine)
    with transaction(engine) as db:
        row = db.get(m.WorkerHeartbeat, worker.WORKER_ID)
        assert row.release == build()['release'] and row.passes == 40
        assert before <= row.last_seen_at <= m.now()
    assert pg.get('staff', '/api/about')['worker']['release'] == build()['release']


@pytest.mark.postgres
def test_batch_failure_isolated_and_retry_due_time_respected_postgres(pg, monkeypatch):
    engine = pg.app.state.engine
    first, failed, last, future = enqueue(pg, 4)
    moment = m.now()
    monkeypatch.setattr(m, 'now', lambda: moment)
    with transaction(engine, write=True) as db:
        db.get(m.Outbox, future).next_attempt_at = m.now()+timedelta(days=1)
    deliver = worker.deliver_notifications

    def fault(db, event, **recipients):
        deliver(db, event, **recipients)
        if event.id == failed:
            raise RuntimeError('Private failure text must stay out of retry evidence')

    with monkeypatch.context() as context:
        context.setattr(worker, 'deliver_notifications', fault)
        assert worker.process_one(engine)
    with transaction(engine) as db:
        assert db.get(m.Outbox, first).state == db.get(m.Outbox, last).state == 'available_in_app'
        row = db.get(m.Outbox, failed)
        assert row.state == 'retry' and row.attempts == 1 and row.last_error == 'RuntimeError'
        assert row.next_attempt_at > m.now()
        assert db.get(m.Outbox, future).state == 'queued'
        assert db.scalar(select(func.count()).select_from(m.Notification)) == 6
        assert not db.scalar(select(m.Notification.id).where(m.Notification.outbox_id == failed))
    assert not worker.process_one(engine)  # Neither future event nor retry is due yet.
    with transaction(engine, write=True) as db:
        db.get(m.Outbox, failed).next_attempt_at = m.now()-timedelta(seconds=1)
    assert worker.process_one(engine)
    with transaction(engine) as db:
        row = db.get(m.Outbox, failed)
        assert row.state == 'available_in_app' and row.attempts == 2 and row.last_error is None
        assert db.scalar(select(func.count()).select_from(m.Notification)) == 9


@pytest.mark.postgres
def test_reconcile_sql_failure_rolls_back_department_and_dispatches_outbox_postgres(pg, monkeypatch, caplog):
    engine = pg.app.state.engine
    event_id, = enqueue(pg, 1)
    private = 'synthetic-private-recipient@example.test'
    staff = pg.seed['identities']['staff']
    with transaction(engine, write=True) as db:
        healthy = m.Department(organisation_id=pg.seed['organisation_id'], name='Healthy test department')
        db.add(healthy)
        db.flush()
        db.add(m.RoleBinding(department_id=healthy.id, identity_id=staff, role='staff', starts_on=date(2020, 1, 1)))
        db.add(m.Identity(issuer='reconcile-test', subject=private, display_name='Synthetic private recipient'))
        bad = m.DepartmentContent(department_id=pg.seed['department_id'], name='Bad test notice', starts_on=date(2020, 1, 1))
        good = m.DepartmentContent(department_id=healthy.id, name='Healthy test notice', starts_on=date(2020, 1, 1))
        db.add_all([bad, good])
        db.flush()
        bad_id, good_id = bad.id, good.id
    sync_receipts = announcements.sync_receipts

    def fault(db, row, *args, **kwargs):
        targets, inserted = sync_receipts(db, row, *args, **kwargs)
        if row.id == bad_id:
            assert targets and inserted  # Receipt writes precede a real SQL error that aborts PostgreSQL's transaction.
            db.execute(insert(m.Identity).values(issuer='reconcile-test', subject=private,
                display_name='Synthetic private recipient'))
        return targets, inserted

    monkeypatch.setattr(announcements, 'sync_receipts', fault)
    assert worker.process_one(engine)
    with transaction(engine) as db:
        assert db.get(m.DepartmentContent, bad_id).receipts_checked_on is None
        assert not db.scalar(select(m.AnnouncementReceipt.id).where(m.AnnouncementReceipt.content_id == bad_id))
        assert db.get(m.DepartmentContent, good_id).receipts_checked_on is not None
        assert db.scalar(select(m.AnnouncementReceipt.identity_id).where(m.AnnouncementReceipt.content_id == good_id)) == staff
        assert db.get(m.Outbox, event_id).state == 'available_in_app'
        assert db.scalar(select(func.count()).select_from(m.Notification).where(m.Notification.outbox_id == event_id)) == 3
    failures = [record for record in caplog.records if getattr(record, 'error_code', None) == 'IntegrityError']
    assert len(failures) == 1
    assert private not in caplog.text and private not in repr([record.__dict__ for record in caplog.records])


def test_batch_leaves_events_after_limit_for_next_pass(h):
    enqueue(h, 4)
    assert retry_write(h.app.state.engine, lambda db: worker.dispatch_batch(db, limit=2)) == {h.seed['department_id']}
    with transaction(h.app.state.engine) as db:
        states = [row.state for row in db.scalars(select(m.Outbox))]
        assert states.count('available_in_app') == states.count('queued') == 2
        assert db.scalar(select(func.count()).select_from(m.Notification)) == 6


def defer_bad_recipient(db, outbox_id):
    # The violation survives RELEASE SAVEPOINT and surfaces only at the outer COMMIT.
    db.execute(text("PRAGMA defer_foreign_keys = ON"))
    db.add(m.Notification(outbox_id=outbox_id, identity_id='missing-identity', title='Synthetic', message='Private'))
    db.flush()


def test_a_failed_notice_does_not_hold_back_the_next_notice(h, monkeypatch, caplog):
    engine = h.app.state.engine
    first, bad, last = enqueue(h, 3)
    original = worker.deliver_notifications
    attempts = []

    def fail_at_commit(db, event, **kwargs):
        original(db, event, **kwargs)
        if event.id == bad:
            defer_bad_recipient(db, bad)
            attempts.append(db.info['rota_organisation_id'])

    monkeypatch.setattr(worker, 'deliver_notifications', fail_at_commit)
    assert worker.dispatch_pending(engine) == {h.seed['department_id']}
    assert attempts == [h.seed['organisation_id']] * 2
    assert 'notice_batch_rolled_back' in caplog.messages
    with transaction(engine) as db:
        failed = db.get(m.Outbox, bad)
        assert (failed.state, failed.attempts, failed.last_error) == ('retry', 1, 'IntegrityError')
        assert all(db.get(m.Outbox, ident).state == 'available_in_app' for ident in (first, last))
        assert dict(db.execute(select(m.Notification.outbox_id, func.count()).group_by(
            m.Notification.outbox_id)).all()) == {first: 3, last: 3}


def test_slow_commit_failure_isolates_one_notice_then_yields_to_next_organisation(h, monkeypatch):
    engine = h.app.state.engine
    now = freeze_clock(monkeypatch, aware('2026-10-03T07:00:00Z'))
    bad, waiting = enqueue(h, 2)
    with transaction(engine, write=True) as db:
        db.get(m.Outbox, bad).created_at = now - timedelta(seconds=2)
        db.get(m.Outbox, waiting).created_at = now - timedelta(seconds=1)
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
        healthy = m.Outbox(department_id=other['department_id'], kind='availability', event_key=m.uid(),
                           payload={'actor_id': other['identities'][OTHER + 'admin'], 'person_id': other['people'][0]})
        db.add(healthy)
        db.flush()
        good = healthy.id

    elapsed, delivered = 0, []
    original = worker.deliver_notifications

    def slow(db, event, **kwargs):
        nonlocal elapsed
        delivered.append(event.id)
        original(db, event, **kwargs)
        if event.id == bad:
            elapsed += worker.DISPATCH_SECONDS + 1
            defer_bad_recipient(db, bad)

    monkeypatch.setattr(worker, 'time', SimpleNamespace(monotonic=lambda: elapsed))
    monkeypatch.setattr(worker, 'deliver_notifications', slow)
    assert worker.dispatch_due(engine) == {h.seed['department_id']}
    assert delivered == [bad, waiting, bad]
    with transaction(engine) as db:
        failed = db.get(m.Outbox, bad)
        assert (failed.state, failed.attempts, failed.last_error) == ('retry', 1, 'IntegrityError')
        assert [db.get(m.Outbox, ident).state for ident in (waiting, good)] == ['queued', 'queued']
        assert db.scalar(select(m.Notification.id)) is None
    delivered.clear()
    assert worker.dispatch_due(engine) == {other['department_id'], h.seed['department_id']}
    assert delivered == [good, waiting]
    with transaction(engine) as db:
        assert set(db.scalars(select(m.Notification.outbox_id))) == {good, waiting}


def test_a_database_timeout_does_not_charge_a_notice(h, monkeypatch):
    engine = h.app.state.engine
    first, last = enqueue(h, 2)
    original = worker.deliver_notifications

    def timeout(db, event, **kwargs):
        original(db, event, **kwargs)
        if event.id == last:
            raise worker.DatabaseWriteTimeout()

    monkeypatch.setattr(worker, 'deliver_notifications', timeout)
    with pytest.raises(worker.DatabaseWriteTimeout):
        worker.dispatch_pending(engine)
    with transaction(engine) as db:
        assert [db.get(m.Outbox, ident).attempts for ident in (first, last)] == [0, 0]
        assert db.scalar(select(m.Notification.id)) is None


def test_unknown_notice_kind_fails_closed_without_recipients(h, caplog):
    engine = h.app.state.engine
    bad, good = enqueue(h, 2)
    private = 'synthetic-private-kind'
    with transaction(engine, write=True) as db:
        db.get(m.Outbox, bad).kind = private
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        row = db.get(m.Outbox, bad)
        assert (row.state, row.attempts, row.last_error) == ('failed', 1, 'UNKNOWN_OUTBOX_KIND')
        planner = h.seed['identities']['approver']
        assert worker.recipients_of(db, row, None, {planner: {'approver'}}) == set()
        assert set(db.scalars(select(m.Notification.outbox_id))) == {good}
        assert not db.scalar(select(m.Outbox.id).where(m.Outbox.kind.in_(['push', 'email'])))
    assert private not in repr([record.__dict__ for record in caplog.records])


def test_cover_alert_check_keeps_retrying_until_the_duty_starts(h, monkeypatch):
    engine = h.app.state.engine
    now = m.now()
    freeze_clock(monkeypatch, lambda: now)
    start = now + timedelta(seconds=40)
    good, = enqueue(h, 1)
    with transaction(engine, write=True) as db:
        row = m.Outbox(department_id=h.seed['department_id'], event_key='cover-retry-test',
                       kind=cover_alerts.cover.KIND, attempts=4,
                       payload={'publication_id': 'synthetic-publication', 'shift_id': 'synthetic-shift',
                                'duty_start': start.isoformat(), 'lead_hours': 2, 'every_rule': True})
        db.add(row)
        db.flush()
        event_id = row.id

    def unavailable(db, department_id, references):
        raise RuntimeError('synthetic check')

    monkeypatch.setattr(cover_alerts.cover, 'current_duties', unavailable)
    for attempts, wait in [(5, 32), (6, 8)]:
        worker.dispatch_pending(engine)
        with transaction(engine) as db:
            row = db.get(m.Outbox, event_id)
            assert (row.state, row.attempts, row.last_error) == ('retry', attempts, 'RuntimeError')
            assert aware(row.next_attempt_at) == now + timedelta(seconds=wait)
        now += timedelta(seconds=wait)
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        assert db.get(m.Outbox, event_id).state == 'superseded'
        assert set(db.scalars(select(m.Notification.outbox_id))) == {good}


def test_malformed_cover_check_does_not_poison_batch_or_retry_forever(h):
    engine = h.app.state.engine
    bad, good = enqueue(h, 2)
    with transaction(engine, write=True) as db:
        row = db.get(m.Outbox, bad)
        row.kind, row.attempts = cover_alerts.cover.KIND, 4
        row.payload = {'duty_start': 'invalid'}
    worker.dispatch_pending(engine)
    with transaction(engine) as db:
        assert db.get(m.Outbox, bad).state == 'failed'
        assert set(db.scalars(select(m.Notification.outbox_id))) == {good}


def test_repeating_event_delivery_is_bounded_and_resumes(h, monkeypatch):
    engine = h.app.state.engine
    configuration(h)
    monkeypatch.setattr(event_delivery, 'EVENT_OCCURRENCE_BATCH_SIZE', 2)
    event_id, ids = scheduled(h, occurrences=5)
    with transaction(engine, write=True) as db:
        parent = db.scalar(select(m.Outbox).where(m.Outbox.kind == 'event'))
        parent.next_attempt_at = m.now()
        parent_id = parent.id
        for item in db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == event_id)):
            item.data = {**item.data, 'also_email': True,
                         'type': {**item.data['type'], 'notify_inbox': item.id != ids[1]}}
        db.get(m.Department, h.seed['department_id']).events_checked_on = date.max
    loads, facts = [], audiences.recipient_facts

    def observe(db, department_id, **kwargs):
        loads.append(department_id)
        return facts(db, department_id, **kwargs)

    monkeypatch.setattr(audiences, 'recipient_facts', observe)
    for page, count in enumerate((2, 4, 5), 1):
        assert worker.dispatch_pending(engine) == {h.seed['department_id']}
        assert loads == [h.seed['department_id']] * page
        with transaction(engine) as db:
            row = db.get(m.Outbox, parent_id)
            assert (row.state, row.attempts) == (('queued', 0) if count < 5 else ('available_in_app', 1))
            assert (event_delivery.CURSOR in row.payload) == (count < 5)
            assert 'occurrence_ids' not in row.payload
            assert list(db.scalars(select(m.Notification.source_id))) == [ids[0]]
            assert set(db.scalars(select(m.AnnouncementReceipt.event_occurrence_id).where(
                m.AnnouncementReceipt.delivered_at.is_not(None)))) == set(ids[:count]) - {ids[1]}
            assert sorted(db.scalars(select(m.EmailDelivery.event_occurrence_id))) == sorted(ids[:count])


def test_edit_during_delivery_carries_only_unsent_and_changed_occurrences(h, monkeypatch):
    engine = h.app.state.engine
    monkeypatch.setattr(event_delivery, 'EVENT_OCCURRENCE_BATCH_SIZE', 2)
    event_id, ids = scheduled(h, occurrences=5)
    with transaction(engine, write=True) as db:
        parent = db.scalar(select(m.Outbox).where(m.Outbox.kind == 'event'))
        parent.next_attempt_at = m.now()
        parent.payload = {**parent.payload, 'occurrence_ids': ids[:4]}
    worker.dispatch_pending(engine)
    with transaction(engine, write=True) as db:
        event = db.get(m.Event, event_id)
        event.revision += 1
        actor = SimpleNamespace(department_id=event.department_id, identity_id=h.seed['identities']['coordinator'])
        event_delivery.queue(db, actor, event, [ids[0]])
        updated = db.scalar(select(m.Outbox).where(m.Outbox.event_key == f'event:{event_id}:2'))
        assert set(updated.payload['occurrence_ids']) == {ids[0], ids[2], ids[3]}


def test_daily_extension_does_not_repeat_the_edits_pending_email_children(h, monkeypatch):
    engine = h.app.state.engine
    freeze_clock(monkeypatch, aware('2026-10-03T07:00:00Z'))
    monkeypatch.setattr(event_delivery, 'EVENT_OCCURRENCE_BATCH_SIZE', 1)
    configuration(h)
    with transaction(engine, write=True) as db:
        department = db.get(m.Department, h.seed['department_id'])
        department.event_horizon_days, department.event_receipt_window_days = 7, 1
        staff = db.get(m.Identity, h.seed['identities']['staff'])
        db.get(m.Person, staff.person_id).work_email = 'staff@example.test'
        db.add(m.Account(identity_id=h.seed['identities']['coordinator'], username='series_recipient',
                         email='coordinator@example.test'))
    series = repeat(days=[{'weekday': day, 'start_time': '09:00', 'end_time': '10:00'} for day in (6, 0, 5)])
    row = event(h, event_type(h, also_email=True), audience={'roles': ['staff', 'coordinator']}, repeat=series)
    first, pending = occurrences(h)
    with transaction(engine, write=True) as db:
        mature_undo_notifications(db)
    worker.dispatch_due(engine)
    h.command('coordinator', 'event.occurrence.update', {'value': input_of(first['data'], heading='Edited occurrence'),
              'reason': 'Edit after first page'}, first['id'], first['revision'])
    freeze_clock(monkeypatch, aware('2026-10-04T06:00:00Z'))
    with transaction(engine, write=True) as db:
        assert event_service.reconcile(db, h.seed['organisation_id']) == {h.seed['department_id']}
        mature_undo_notifications(db)
        ids = list(db.scalars(select(m.EventOccurrence.id).where(m.EventOccurrence.event_id == row['id'])
                              .order_by(m.EventOccurrence.start)))
        assert ids[:2] == [first['id'], pending['id']] and len(ids) == 3
    for _ in range(2):
        worker.dispatch_due(engine)
    with transaction(engine) as db:
        edit, window = db.scalars(select(m.Outbox).where(m.Outbox.kind == 'event',
            m.Outbox.payload['revision'].as_integer() == 2).order_by(m.Outbox.created_at))
        deliveries = db.execute(select(m.EmailDelivery.identity_id, m.EmailDelivery.event_occurrence_id,
            m.EmailDelivery.source_outbox_id).where(m.EmailDelivery.source_outbox_id.in_([edit.id, window.id])))
        assert sorted(deliveries) == sorted((h.seed['identities'][role], ident, parent)
            for role in ('staff', 'coordinator') for ident, parent in zip(ids, (edit.id, edit.id, window.id), strict=True))


def test_event_reconcile_skips_one_invalid_stored_event(h, monkeypatch, caplog):
    engine = h.app.state.engine
    freeze_clock(monkeypatch, aware('2026-10-03T07:00:00Z'))
    event_id, [occurrence] = scheduled(h)
    private = 'synthetic-private-value'
    with transaction(engine, write=True) as db:
        good = db.get(m.Event, event_id)
        bad = m.Event(department_id=good.department_id, event_type_id=good.event_type_id, heading=private,
                      start=good.start, end=good.end, place=good.place, occurrence_data={'type': {'ends_on': private}})
        db.add(bad)
        db.flush()
        bad_id = bad.id
        db.get(m.Department, good.department_id).events_checked_on = None
    with transaction(engine, write=True) as db:
        assert event_service.reconcile(db, h.seed['organisation_id']) == {h.seed['department_id']}
    with transaction(engine) as db:
        assert db.get(m.Department, h.seed['department_id']).events_checked_on == date(2026, 10, 3)
        assert set(db.scalars(select(m.AnnouncementReceipt.event_occurrence_id))) == {occurrence}
    [warning] = [r for r in caplog.records if r.message == 'event_reconcile_event_failed']
    assert (warning.event_id, warning.error_code) == (bad_id, 'ValidationError')
    assert private not in repr(warning.__dict__)


@pytest.mark.postgres
def test_notifications_dispatch_while_generation_job_is_running_postgres(scale_harness):
    pg = scale_harness('pg')
    workspace = pg.workspace()
    pg.command('coordinator', 'job.create', {'workspace_id': workspace['id'], 'kind': 'generation'},
               revision=workspace['revision'])
    started, release = threading.Event(), threading.Event()
    result, failure = {}, []

    def scheduler(snapshot, **options):
        started.set()
        assert release.wait(8), 'long-job fixture was not released'
        return {'status': 'candidate_feasible', 'additions': [], 'removals': []}

    def run_job():
        try:
            result['worked'] = worker.process_one(pg.app.state.engine, scheduler=scheduler, settings=pg.settings)
        except BaseException as exc:  # surface worker failures after the timing assertion
            failure.append(exc)

    job_thread = threading.Thread(target=run_job)
    job_thread.start()
    assert started.wait(8), 'generation job did not enter its long-running phase'
    event_ids = enqueue(pg, 1)
    with transaction(pg.app.state.engine, write=True) as db:
        live.signal(db, pg.seed['department_id'], scope='inbox')
    stopped = threading.Event()
    dispatcher = threading.Thread(target=worker.notification_loop,
                                  args=(pg.app.state.engine, pg.settings, stopped))
    began = time.perf_counter()
    dispatcher.start()
    try:
        with transaction(pg.app.state.engine) as db:
            while time.perf_counter() - began < 2:
                if db.scalar(select(m.Notification.id).where(m.Notification.outbox_id.in_(event_ids)).limit(1)):
                    break
                threading.Event().wait(.02)
            assert db.scalar(select(m.Notification.id).where(m.Notification.outbox_id.in_(event_ids)).limit(1))
        elapsed = time.perf_counter() - began
        print(f'notification dispatch during long job: {elapsed:.3f}s')
    finally:
        stopped.set()
        release.set()
        dispatcher.join(timeout=8)
        job_thread.join(timeout=8)
    assert not failure, failure
    assert result.get('worked')
    return locals()


@pytest.mark.wall_benchmark
def test_notifications_dispatch_wall_budget(scale_harness):
    state = test_notifications_dispatch_while_generation_job_is_running_postgres(scale_harness)
    assert state['elapsed'] < python_budget(2)


@pytest.mark.postgres
def test_a_job_wakes_the_claim_loop_when_other_changes_commit_with_it_postgres(scale_harness, monkeypatch):
    """The listener reads every notification of a delivery; the wake of a job behind another change is not lost."""
    pg = scale_harness('pg')
    passes, sent, stopped, wake = [], threading.Event(), threading.Event(), threading.Event()

    def dispatch(*_args, **_options):
        passes.append(1)
        if len(passes) == 1:  # the listener is connected: commit now, so that all of it arrives together
            with transaction(pg.app.state.engine, write=True) as db:
                for scope in ('workspace', 'inbox', 'jobs'):
                    live.signal(db, pg.seed['department_id'], scope=scope, id=str(uuid.uuid4()))
            sent.set()
        return False

    monkeypatch.setattr(worker, 'process_push_one', dispatch)
    dispatcher = threading.Thread(target=worker.notification_loop, args=(pg.app.state.engine, pg.settings, stopped, wake))
    dispatcher.start()
    try:
        assert sent.wait(10)
        assert wake.wait(3), 'the job notification was dropped'
    finally:
        stopped.set()
        dispatcher.join(timeout=8)
    assert not dispatcher.is_alive()

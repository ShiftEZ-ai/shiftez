"""The notification loop never scans subscriptions. Main housekeeping visits one bounded page at a time."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import DatabaseWriteTimeout, OrganisationContextError, organisation_engine, transaction
from apps.api.services import subscription_lifecycle as lifecycle
from apps.api.settings import Settings, new_department_session_limits
from apps.worker import main as worker
from apps.worker.orderly_stop import OrderlyStop
from .background_readers import watched
from .test_postgres_roles import runtime  # noqa: F401
from .clock_support import freeze_clock
from .test_subscription_lifecycle import billing_recipient, seeded_subscription


@pytest.mark.parametrize("process", [lifecycle.process_due, lifecycle.process_outbox])
def test_scope_is_required_before_any_query(process):
    with Session(info={"rota_organisation_id": m.uid()}) as db:
        with pytest.raises(TypeError, match="organisation_id"):
            process(db)
        for other in (None, "", "invalid", m.uid()):
            with pytest.raises(OrganisationContextError):
                process(db, organisation_id=other)
        assert not db.in_transaction()


def test_notification_dispatch_never_runs_billing(monkeypatch):
    calls = []
    monkeypatch.setattr(worker, "dispatch_due", lambda engine: calls.append(engine) or {"department"})
    monkeypatch.setattr(worker, "catch_up_dropped_alerts", lambda engine: True)
    monkeypatch.setattr(worker, "process_subscription_dunning", lambda *args: pytest.fail("billing in notification loop"))
    assert worker.dispatch_pending("engine") == {"department"}
    assert calls == ["engine", "engine"]


@pytest.mark.parametrize("interrupt", ["stop", "deadline", "timeout", "local failure"])
def test_dunning_respects_stop_and_budget_and_isolates_faults(monkeypatch, interrupt):
    """A slow or broken first tenant gets one turn. No writes beyond the pass deadline, even for a checkpoint."""
    clock = SimpleNamespace(now=100)
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: clock.now))
    monkeypatch.setattr(worker, "_touch_alive_file", lambda: None)
    stop = OrderlyStop()
    calls, deadlines = [], []
    first, second = sorted([m.uid(), m.uid()])

    class Directory:
        def execution_options(self, *, rota_organisation_id):
            return SimpleNamespace(own=rota_organisation_id)

        def scalar(self, query):
            return None

        def scalars(self, query):
            return SimpleNamespace(all=lambda: [first, second])

    engine = Directory()

    def read(actual, *, deadline):
        assert actual is engine
        deadlines.append(deadline)
        return nullcontext(engine)

    def write(bound, run, *, deadline):
        deadlines.append(deadline)
        return run(bound)

    def process(bound, *, organisation_id, limit):
        calls.append((bound.own, organisation_id, limit))
        if organisation_id == first:
            if interrupt == "stop":
                stop.ask()
            elif interrupt == "deadline":
                clock.now += 2
            elif interrupt == "timeout":
                raise DatabaseWriteTimeout()
            else:
                raise ValueError("synthetic failure")
        return 1

    monkeypatch.setattr(worker, "transaction", read)
    monkeypatch.setattr(worker, "retry_write", write)
    monkeypatch.setattr(lifecycle, "process_due", process)

    def run(**kwargs):
        return worker.process_subscription_dunning(engine, stop=stop, settings=Settings(worker_batch_size=6),
                                                   budget_seconds=2, **kwargs)

    assert run(limit=0) == set() and deadlines == []
    changed = run()
    if interrupt == "local failure":
        assert changed == {second}
        assert calls == [(first, first, 3), (second, second, 3)]
        assert deadlines == [102, 102, 102]
        assert run() == set() and len(deadlines) == 3  # cooldown
    else:
        assert changed == (set() if interrupt == "timeout" else {first})
        assert calls == [(first, first, 3)]
        assert deadlines == [102, 102]
        if interrupt == "stop":
            assert run() == set() and len(deadlines) == 2


def accounts(h, number):
    first = h.seed["organisation_id"]
    seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        billing_recipient(db, h)
        plan = lifecycle.subscription(db, first).plan_id
        organisations = [m.Organisation(name=f"Synthetic account {i}") for i in range(number - 1)]
        db.add_all(organisations)
        db.flush()
        ids = sorted([first, *(org.id for org in organisations)])
        for org in organisations:
            department = m.Department(organisation_id=org.id, name="Synthetic department", **new_department_session_limits())
            recipient = m.Identity(issuer="synthetic", subject=org.id, display_name="Billing")
            db.add_all([department, recipient])
            db.flush()
            db.add(m.RoleBinding(department_id=department.id, identity_id=recipient.id, role="billing", starts_on=date(2020, 1, 1)))
            db.add(m.OrganisationSubscription(organisation_id=org.id, plan_id=plan, terms={}, started_on=m.now().date(),
                                              activated_on=m.now().date(), lifecycle_state="past_due"))
        for own in ids:
            lifecycle.configure_schedule(db, own, name="now", delay_seconds=0)
    return ids


def test_resume_after_restart_and_revisit_paused_or_failed_tenants(h, monkeypatch):
    engine = h.app.state.engine
    a, b, paused, broken, last = accounts(h, 5)
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, paused).paused_at = m.now()
    process = lifecycle.process_due
    visits = []

    def visit(db, *, organisation_id, **kwargs):
        visits.append((organisation_id, db.info["rota_organisation_id"]))
        count = process(db, organisation_id=organisation_id, **kwargs)
        if organisation_id == broken:
            raise ValueError("rollback this tenant")
        return count

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "process_due", visit)
        assert worker.process_subscription_dunning(engine, limit=2) == {a, b}
        restarted = engine.execution_options()
        assert worker.process_subscription_dunning(restarted, limit=2) == {last}
        assert worker.process_subscription_dunning(restarted, limit=2) == set()
    assert visits == [(own, own) for own in (a, b, broken, last)]
    with transaction(engine, write=True) as db:
        assert set(db.scalars(select(m.SubscriptionDunningOutbox.organisation_id))) == {a, b, last}
        db.get(m.Organisation, paused).paused_at = None
    # Fresh worker after a complete circuit starts at the beginning and finds both overdue accounts.
    assert worker.process_subscription_dunning(engine.execution_options()) == {paused, broken}
    with transaction(engine) as db:
        assert sorted(db.scalars(select(m.SubscriptionDunningOutbox.organisation_id))) == [a, b, paused, broken, last]
        assert sorted(db.scalars(select(m.Department.organisation_id).join(
            m.Outbox, m.Outbox.department_id == m.Department.id).where(
                m.Outbox.kind == "subscription_dunning"))) == [a, b, paused, broken, last]


@pytest.mark.parametrize("interruption", ["stop", "timeout"])
def test_interruption_mid_page_resumes_from_last_visit(h, monkeypatch, interruption):
    engine, stop = h.app.state.engine, OrderlyStop()
    a, b, c = accounts(h, 3)
    process = lifecycle.process_due

    def interrupt(db, **kwargs):
        if interruption == "stop":
            stop.ask()
        elif kwargs["organisation_id"] == b:
            raise DatabaseWriteTimeout()
        return process(db, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, "process_due", interrupt)
        assert worker.process_subscription_dunning(engine, stop=stop) == {a}
    assert worker.process_subscription_dunning(engine, limit=1) == {b}
    assert worker.process_subscription_dunning(engine, limit=1) == {c}


def test_process_outbox_is_bound_scoped_and_rechecks_pause(h):
    engine = h.app.state.engine
    a, b = accounts(h, 2)
    for own in (a, b):
        with transaction(engine, write=True) as db:
            assert lifecycle.enqueue_due(db, own) == 1
    with transaction(engine, write=True) as db:
        db.get(m.Organisation, b).paused_at = m.now()
    with transaction(engine, write=True) as db:
        assert lifecycle.process_due(db, organisation_id=b) == lifecycle.process_outbox(db, organisation_id=b) == 0
        assert db.info["rota_organisation_id"] == b
    with transaction(engine, write=True) as db:
        assert lifecycle.process_outbox(db, organisation_id=a) == 1
        with pytest.raises(OrganisationContextError):
            lifecycle.process_due(db, organisation_id=b)
    with transaction(engine) as db:
        item = m.SubscriptionDunningOutbox
        assert sorted(db.execute(select(item.organisation_id, item.state))) == [(a, "sent"), (b, "queued")]


def test_schedule_batch_skips_issued_disabled_and_future_but_no_overdue_rows(h):
    engine, own = h.app.state.engine, h.seed["organisation_id"]
    ident = seeded_subscription(h, state="past_due")
    now = m.now()
    with transaction(engine, write=True) as db:
        billing_recipient(db, h)
        db.get(m.OrganisationSubscription, ident).lifecycle_changed_at = now - timedelta(seconds=10)
        lifecycle.configure_schedule(db, own, name="off", delay_seconds=0, enabled=False)
        schedules = [lifecycle.configure_schedule(db, own, name=str(i), delay_seconds=i).id for i in (1, 2, 3, 4, 10, 11)]
    for count in (2, 4, 5, 5):
        with transaction(engine, write=True) as db:
            lifecycle.process_due(db, organisation_id=own, now=now, limit=2)
            assert sorted(db.scalars(select(m.SubscriptionDunningOutbox.schedule_id))) == sorted(schedules[:count])
            assert sorted(db.scalars(select(m.Outbox.payload["schedule_id"].as_string()).where(
                m.Outbox.kind == "subscription_dunning"))) == sorted(schedules[:count])


@pytest.mark.postgres
def test_two_workers_hand_off_once_under_row_security(pg, runtime):  # noqa: F811
    own = accounts(pg, 1)[0]
    engine = runtime.worker_engine
    ready = Barrier(2)

    def run():
        ready.wait(timeout=5)
        return worker.process_subscription_dunning(engine.execution_options())

    with watched(engine) as seen, ThreadPoolExecutor(max_workers=2) as pool:
        runs = [pool.submit(run) for _ in range(2)]
        assert sorted(len(run.result()) for run in runs) == [0, 1]
    assert seen.organisations == {own}
    with transaction(organisation_engine(engine, own)) as db:
        item, = db.scalars(select(m.SubscriptionDunningOutbox))
        assert (item.state, item.attempts) == ("sent", 1)
        event, = db.scalars(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert event.payload["dedupe_key"] == item.dedupe_key


@pytest.mark.parametrize("field", ["subscription_id", "schedule_id"])
def test_foreign_reference_cannot_authorise_a_handoff(h, field):
    engine, (own, other) = h.app.state.engine, accounts(h, 2)
    for ident in (own, other):
        with transaction(engine, write=True) as db:
            assert lifecycle.enqueue_due(db, ident) == 1
    with transaction(engine, write=True) as db:
        item, neighbour = db.scalars(select(m.SubscriptionDunningOutbox).order_by(m.SubscriptionDunningOutbox.organisation_id))
        setattr(item, field, getattr(neighbour, field))
        db.flush()
    with transaction(engine, write=True) as db:
        assert lifecycle.process_outbox(db, organisation_id=own) == 0
    with transaction(engine) as db:
        assert list(db.scalars(select(m.SubscriptionDunningOutbox.state).order_by(
            m.SubscriptionDunningOutbox.organisation_id))) == ["superseded", "queued"]
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.kind == "subscription_dunning")) is None


@pytest.mark.parametrize("state", ["active", "trialing", "restricted", "suspended"])
def test_housekeeping_leaves_paid_accounts_live_trials_and_manual_holds_alone(h, state):
    engine, own = h.app.state.engine, h.seed["organisation_id"]
    trial_end = m.now().date() + timedelta(days=1) if state == "trialing" else None
    seeded_subscription(h, state=state, trial_ends_on=trial_end)
    with transaction(engine, write=True) as db:
        lifecycle.configure_schedule(db, own, name="Immediate restriction", delay_seconds=0, target_state="read_only")
    assert worker.process_subscription_dunning(engine) == set()
    with transaction(engine) as db:
        row = lifecycle.subscription(db, own)
        assert (row.lifecycle_state, row.lifecycle_sequence, row.dunning_sequence) == (state, 0, None)
        assert db.scalar(select(m.SubscriptionDunningOutbox.id)) is None


@pytest.mark.parametrize("zone,day", [("Pacific/Kiritimati", date(2031, 1, 2)), ("Pacific/Honolulu", date(2031, 1, 1))])
def test_retry_uses_the_supplied_instant_on_the_organisation_day(h, monkeypatch, zone, day):
    midnight = datetime(2031, 1, 1, 10, tzinfo=UTC)
    before = freeze_clock(monkeypatch, midnight - timedelta(seconds=2))
    own, dept = h.seed["organisation_id"], h.seed["department_id"]
    seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, own).timezone = zone
        lifecycle.configure_schedule(db, own, name="Immediate", delay_seconds=0)
        old, new, revoked, disabled = [m.Identity(issuer="synthetic", subject=str(i), display_name="Billing")
                                       for i in range(4)]
        disabled.disabled = True
        db.add_all([old, new, revoked, disabled])
        db.flush()
        for person in (old, new, revoked, disabled):
            db.add(m.RoleBinding(department_id=dept, identity_id=person.id, role="billing", revoked=person is revoked,
                                 starts_on=day - timedelta(days=1) if person is old else day,
                                 ends_on=day if person is old else None))
        original = lifecycle._enqueue_dunning_delivery
        attempted = []

        def fail_after_insert(*args):
            original(*args)
            attempted.extend(db.scalar(select(m.Outbox.payload).where(m.Outbox.kind == "subscription_dunning"))["recipient_ids"])
            raise ValueError("rollback page")

        with monkeypatch.context() as patch:
            patch.setattr(lifecycle, "_enqueue_dunning_delivery", fail_after_insert)
            assert lifecycle.process_due(db, organisation_id=own, now=before) == 2
        assert attempted == [old.id]
    with transaction(h.app.state.engine, write=True) as db:
        assert lifecycle.process_due(db, organisation_id=own, now=before + timedelta(seconds=1)) == 0
        assert lifecycle.process_outbox(db, organisation_id=own, now=midnight) == 1
        assert lifecycle.process_due(db, organisation_id=own, now=midnight + timedelta(seconds=1)) == 0
        item, = db.scalars(select(m.SubscriptionDunningOutbox))
        assert (item.state, item.attempts, item.last_error) == ("sent", 2, None)
        event, = db.scalars(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert event.payload["dedupe_key"] == item.dedupe_key
        assert event.payload["recipient_ids"] == [new.id]
        assert event.next_attempt_at.replace(tzinfo=UTC) == midnight
        assert lifecycle.current_recipients(db, event) == set()
        freeze_clock(monkeypatch, midnight)
        assert lifecycle.current_recipients(db, event) == {new.id}


def test_empty_audience_retries_without_claiming_delivery(h, monkeypatch):
    now = freeze_clock(monkeypatch, datetime(2031, 2, 1, tzinfo=UTC))
    own = h.seed["organisation_id"]
    seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        lifecycle.configure_schedule(db, own, name="Immediate", delay_seconds=0)
        lifecycle.process_due(db, organisation_id=own)
        item, = db.scalars(select(m.SubscriptionDunningOutbox))
        assert (item.state, item.last_error) == ("failed", "DUNNING_NO_RECIPIENTS")
        assert db.scalar(select(m.Outbox.id).where(m.Outbox.kind == "subscription_dunning")) is None
        recipient = billing_recipient(db, h)
        assert lifecycle.process_due(db, organisation_id=own, now=now + timedelta(seconds=2)) == 1
        event, = db.scalars(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert item.state == "sent" and event.payload["recipient_ids"] == [recipient.identity_id]


def test_sparse_departments_and_overlapping_grants_resume_across_transactions(h, monkeypatch):
    now = freeze_clock(monkeypatch, datetime(2031, 2, 1, tzinfo=UTC))
    engine, own = h.app.state.engine, h.seed["organisation_id"]
    seeded_subscription(h, state="past_due")
    with transaction(engine, write=True) as db:
        db.add_all(m.Department(organisation_id=own, name=f"Sparse {i}", **new_department_session_limits()) for i in range(6))
        people = [m.Identity(issuer="synthetic", subject=str(i), display_name="Billing") for i in range(5)]
        db.add_all(people)
        db.flush()
        departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == own).order_by(m.Department.id)))
        expected = [(departments[3], person.id) for person in people] + [(departments[-1], people[0].id)]
        for dept, person in [*expected, *expected]:
            db.add(m.RoleBinding(department_id=dept, identity_id=person, role="billing", starts_on=now.date()))
        lifecycle.configure_schedule(db, own, name="Immediate", delay_seconds=0)
    previous = 0
    for _ in range(8):
        with transaction(engine, write=True) as db:
            lifecycle.process_due(db, organisation_id=own, limit=2)
            events = list(db.scalars(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning")))
            assert all(event.payload["recipient_ids"] for event in events)
            sent = [(event.department_id, person) for event in events for person in event.payload["recipient_ids"]]
            assert 0 <= len(sent) - previous <= 2
            previous = len(sent)
    assert sorted(sent) == sorted(expected)
    with transaction(engine) as db:
        assert db.scalar(select(m.SubscriptionDunningOutbox.state)) == "sent"

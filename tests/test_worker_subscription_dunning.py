"""The notification loop never scans subscriptions. Main housekeeping visits one bounded page at a time."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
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
from .test_subscription_lifecycle import seeded_subscription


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
        plan = lifecycle.subscription(db, first).plan_id
        organisations = [m.Organisation(name=f"Synthetic account {i}") for i in range(number - 1)]
        db.add_all(organisations)
        db.flush()
        ids = sorted([first, *(org.id for org in organisations)])
        for org in organisations:
            db.add(m.Department(organisation_id=org.id, name="Synthetic department", **new_department_session_limits()))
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


def test_retry_after_failed_handoff_is_due_once(h, monkeypatch):
    engine, (own,) = h.app.state.engine, accounts(h, 1)
    now = m.now()

    def fail(db, item):
        raise ValueError("synthetic handoff failure")

    with monkeypatch.context() as patch, transaction(engine, write=True) as db:
        patch.setattr(lifecycle, "_enqueue_dunning_delivery", fail)
        assert lifecycle.process_due(db, organisation_id=own, now=now) == 2
    with transaction(engine, write=True) as db:
        assert lifecycle.process_due(db, organisation_id=own, now=now + timedelta(seconds=1)) == 0
        assert lifecycle.process_due(db, organisation_id=own, now=now + timedelta(seconds=2)) == 1
        assert lifecycle.process_due(db, organisation_id=own, now=now + timedelta(seconds=3)) == 0
        item, = db.scalars(select(m.SubscriptionDunningOutbox))
        assert (item.state, item.attempts, item.last_error) == ("sent", 2, None)
        event, = db.scalars(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert event.payload["dedupe_key"] == item.dedupe_key


@pytest.mark.parametrize("state", ["active", "trialing", "restricted", "suspended"])
def test_housekeeping_leaves_paid_accounts_live_trials_and_manual_holds_alone(h, state):
    engine, own = h.app.state.engine, h.seed["organisation_id"]
    seeded_subscription(h, state=state, activated=state != "trialing")
    with transaction(engine, write=True) as db:
        lifecycle.configure_schedule(db, own, name="Immediate restriction", delay_seconds=0, target_state="read_only")
    assert worker.process_subscription_dunning(engine) == set()
    with transaction(engine) as db:
        row = lifecycle.subscription(db, own)
        assert (row.lifecycle_state, row.lifecycle_sequence, row.dunning_sequence) == (state, 0, None)
        assert db.scalar(select(m.SubscriptionDunningOutbox.id)) is None

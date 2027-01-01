"""Persisted subscription lifecycle and dunning regression coverage."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.commands import command_roles
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import billing, invoices, subscription_lifecycle as lifecycle
from apps.worker import email_delivery, main as worker
from migrations import safety
from packages.contracts import schemas as s
from packages.domain.time import aware
from tests.clock_support import freeze_clock
from tests.test_be_ui_followups import add_note, note_state, undo


def seeded_subscription(h, *, state="active", trial_ends_on=None):
    with transaction(h.app.state.engine, write=True) as db:
        plan = m.BillingPlan(name="Synthetic plan", currency="USD", interval="month", price_minor=0, trial_days=14)
        db.add(plan)
        db.flush()
        today = m.now().date()
        row = m.OrganisationSubscription(organisation_id=h.seed["organisation_id"], plan_id=plan.id, terms={},
            started_on=today, activated_on=None if trial_ends_on else today, trial_ends_on=trial_ends_on, lifecycle_state=state)
        db.add(row)
        db.flush()
        return row.id


def test_transition_key_is_idempotent_and_sequence_is_monotonic(h):
    subscription_id = seeded_subscription(h)
    with transaction(h.app.state.engine, write=True) as db:
        first = lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-payment-1")
        again = lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-payment-1")
        assert first.id == again.id and first.sequence == 1
        assert db.scalar(select(func.count()).select_from(m.SubscriptionTransition)) == 1
        row = db.get(m.OrganisationSubscription, subscription_id)
        assert row.lifecycle_state == "past_due" and row.lifecycle_sequence == 1


@pytest.fixture
def overdue(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 7, 1, 14, 59, tzinfo=UTC))
    return seeded_subscription(h, state="past_due")


def queue_reminder(db, overdue, **schedule):
    row = db.get(m.OrganisationSubscription, overdue)
    row.lifecycle_changed_at = m.now() - timedelta(hours=1)
    lifecycle.configure_schedule(db, row.organisation_id, name="hour", delay_seconds=3600, **schedule)
    assert lifecycle.enqueue_due(db, row.organisation_id) == 1
    return row


def test_dunning_runs_at_exact_boundary_once_and_recovery_is_allowed(h, overdue):
    with transaction(h.app.state.engine, write=True) as db:
        row = queue_reminder(db, overdue, target_state="restricted")
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 0
        assert row.lifecycle_state == "restricted"
        lifecycle.transition(db, h.seed["organisation_id"], "active", "synthetic-recovery")
        assert row.lifecycle_state == "active"
        assert db.scalar(select(func.count()).select_from(m.SubscriptionDunningOutbox)) == 1


def test_repeated_past_due_transitions_keep_one_occurrence_but_reentry_starts_one(h):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, subscription_id)
        entered = m.now() - timedelta(hours=1)
        row.lifecycle_changed_at = entered
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600)
        lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-repeat-1")
        lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-repeat-2")
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 1
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 0
        first = db.scalar(select(m.SubscriptionDunningOutbox))
        assert first.dedupe_key == f"{subscription_id}:{entered.isoformat()}:{first.schedule_id}"

        lifecycle.transition(db, h.seed["organisation_id"], "restricted", "synthetic-restrict")
        lifecycle.transition(db, h.seed["organisation_id"], "active", "synthetic-recover")
        lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-reentry",
                             occurred_at=m.now() - timedelta(hours=1))
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 1
        items = list(db.scalars(select(m.SubscriptionDunningOutbox).order_by(m.SubscriptionDunningOutbox.created_at)))
        assert len(items) == 2 and items[0].dedupe_key != items[1].dedupe_key
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
        assert [item.state for item in items] == ["superseded", "sent"]


@pytest.mark.parametrize("retry", [False, True])
def test_dunning_hands_off_to_notification_outbox(h, overdue, monkeypatch, retry):
    with transaction(h.app.state.engine, write=True) as db:
        queue_reminder(db, overdue)
        item = db.scalar(select(m.SubscriptionDunningOutbox))
        if retry:
            with monkeypatch.context() as patch:
                patch.setattr(lifecycle, "_enqueue_dunning_delivery",
                              lambda *_args: (_ for _ in ()).throw(RuntimeError("adapter unavailable")))
                assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
            assert (item.state, item.attempts, item.last_error) == ("failed", 1, "RuntimeError")
            assert aware(item.next_attempt_at) > m.now()
            freeze_clock(monkeypatch, aware(item.next_attempt_at))
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert item.state == "sent" and event.payload["dedupe_key"] == item.dedupe_key


def billing_recipient(db, h):
    reader = db.get(m.Identity, h.seed["identities"]["staff"])
    db.get(m.Person, reader.person_id).work_email = "billing-recipient@example.test"
    grant = m.RoleBinding(identity_id=reader.id, department_id=h.seed["department_id"], role=s.BILLING_ROLE,
                          starts_on=m.now().date())
    db.add(grant)
    return grant


@pytest.mark.parametrize("loss", ["revoked", "expired", "settled"])
def test_dunning_inbox_requires_current_grant_and_occurrence(h, overdue, monkeypatch, loss):
    org = h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, org).timezone = "Asia/Tokyo"
        grant = billing_recipient(db, h)
        if loss == "expired":
            grant.ends_on = m.now().date() + timedelta(days=1)
        queue_reminder(db, overdue)
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        worker.deliver_notifications(db, event)
        grant_id, payload = grant.id, event.payload
        local = db.get(m.OrganisationSubscription, overdue)
        other = m.Organisation(name="Synthetic neighbour")
        db.add(other)
        db.flush()
        foreign = m.OrganisationSubscription(id=m.uid(), organisation_id=other.id, plan_id=local.plan_id, terms={},
            started_on=local.started_on, activated_on=local.activated_on, lifecycle_state="past_due",
            dunning_sequence=local.dunning_sequence)
        db.add(foreign)
        foreign_payload = {**payload, "subscription_id": foreign.id}
    forged = add_note(h, outbox_kind="subscription_dunning", outbox_payload=foreign_payload)
    path = "/api/notifications"
    found = h.get("staff", path + "?search=payment")
    [note] = found["notifications"]
    assert note["title"] == "Subscription payment reminder" and found["unread_total"] == h.get("staff", "/api/pulse")["unread"] == 1
    h.command("staff", "notification.ack", target=forged["id"], revision=1, status=404)
    key = "read-payment-reminder"
    assert h.command("staff", "notification.ack", target=note["id"], revision=1, key=key)["notification"]["read_at"]
    marked = add_note(h, outbox_kind=note["kind"], outbox_payload=payload)["id"]
    batch = h.command("staff", "notification.ack_all")
    assert batch["notification_ids"] == [marked]
    pending = add_note(h, outbox_kind=note["kind"], outbox_payload=payload)["id"]
    ordinary = add_note(h)["id"]
    before = [note_state(h, ident) for ident in (marked, pending)]
    with transaction(h.app.state.engine, write=True) as db:
        if loss == "revoked":
            db.get(m.RoleBinding, grant_id).revoked = True
        elif loss == "settled":
            lifecycle.transition(db, org, "active", "settled")
        else:
            freeze_clock(monkeypatch, m.now() + timedelta(minutes=1))  # Tokyo midnight, same UTC day
    inbox = h.get("staff", path)
    assert [n["id"] for n in inbox["notifications"]] == [ordinary]
    assert inbox["total"] == inbox["unread_total"] == h.get("staff", "/api/pulse")["unread"] == 1
    assert h.get("staff", path + "?search=payment")["total"] == 0
    result = h.get("staff", "/api/commands/" + key)["result"]
    assert "notification" not in result and result["notifications"] == []
    h.command("staff", "notification.ack", target=pending, revision=1, key="denied-read", status=404)
    undo(h, batch, key="denied-undo", status=404)
    assert h.command("staff", "notification.ack_all")["notification_ids"] == [ordinary]
    assert [note_state(h, ident) for ident in (marked, pending)] == before
    with transaction(h.app.state.engine) as db:
        assert lifecycle.reminder_current(db, db.get(m.Outbox, note["outbox_id"])) == (loss != "settled")
        assert not lifecycle.reminder_current(db, db.get(m.Outbox, forged["outbox_id"]))
        assert not db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.key.in_(("denied-read", "denied-undo"))))


@pytest.mark.parametrize("channel,recovered", [("in_app", False), ("email", False), ("email", True)])
def test_dunning_uses_only_configured_email_handoff(h, overdue, monkeypatch, channel, recovered):
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.email_settings = {
            "smtp_enabled": True, "smtp_host": "127.0.0.1", "smtp_starttls": False,
            "sender_address": "billing@example.test", "sender_name": "Synthetic Billing",
        }
        billing_recipient(db, h)
        queue_reminder(db, overdue, channel=channel)
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
        worker.dispatch_batch(db)
        child = db.scalar(select(m.Outbox).where(m.Outbox.kind == "email"))
        if channel == "in_app":
            assert child is None
            return
        delivery = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.outbox_id == child.id))
        assert delivery is not None
        sent = []
        monkeypatch.setattr(email_delivery, "send", lambda _db, delivery, *_args: sent.append(delivery.address))
        if recovered:
            lifecycle.transition(db, h.seed["organisation_id"], "active", "recovered")
        email_delivery.dispatch(db, h.settings)
        if recovered:
            assert sent == [] and delivery.error_code == "EMAIL_ACCESS_ENDED"
        else:
            assert sent == ["billing-recipient@example.test"]
            assert delivery.state == "sent"


@pytest.mark.parametrize("kind", ["billing.subscription.transition", "billing.dunning.schedule.save"])
def test_enforcement_requires_an_operator_even_when_called_outside_dispatch(kind):
    command = s.Command(kind=kind)
    assert command_roles(command) == list(s.SYSTEM_ROLES)
    actor = Actor("billing-user", "dept", "org", "Synthetic", frozenset({s.BILLING_ROLE}), None, "session")
    with pytest.raises(Problem) as error:
        billing.command(None, actor, command, None)
    assert (error.value.status, error.value.code) == (403, "FORBIDDEN")


@pytest.mark.parametrize("state", ["past_due", "restricted", "read_only", "suspended", "closed"])
def test_plan_change_cannot_clear_enforcement(state):
    with pytest.raises(Problem) as error:
        lifecycle.require_plan_change(None, SimpleNamespace(lifecycle_state=state))
    assert (error.value.status, error.value.code) == (409, "SUBSCRIPTION_PLAN_LOCKED")


def test_expired_trial_conversion_rechecks_the_balance(monkeypatch):
    row = SimpleNamespace(lifecycle_state="trial_ended", organisation_id="org", agreement=0,
                          activated_on=None, ends_on=None, trial_ends_on=date(2026, 1, 1))
    monkeypatch.setattr(invoices, "balance", lambda db, org: 0)
    lifecycle.require_plan_change(None, row)
    monkeypatch.setattr(invoices, "balance", lambda db, org: 1)
    with pytest.raises(Problem) as error:
        lifecycle.require_plan_change(None, row)
    assert error.value.code == "SUBSCRIPTION_PLAN_LOCKED"


def test_restricted_state_blocks_unsafe_writes_but_keeps_billing_and_safety_commands(h):
    seeded_subscription(h, state="read_only")
    actor = SimpleNamespace(organisation_id=h.seed["organisation_id"])
    with transaction(h.app.state.engine) as db:
        for kind in ("billing.subscription.transition", "billing.details.save", "notification.ack",
                     "session.revoke", "account.end_other_sessions", "agent_grant.revoke", "calendar_feed.revoke"):
            lifecycle.enforce_write(db, actor, kind)
        with pytest.raises(Problem) as error:
            lifecycle.enforce_write(db, actor, "catalogue.update")
        assert error.value.code == "SUBSCRIPTION_READ_ONLY"


def test_null_lifecycle_state_derives_trialing_or_active_without_backfill(h):
    seeded_subscription(h, state=None, trial_ends_on=m.now().date() + timedelta(days=14))
    with transaction(h.app.state.engine, write=True) as db:
        assert lifecycle.state(db, h.seed["organisation_id"]) == "trialing"
        item = lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-legacy-trial")
        assert item.from_state == "trialing" and item.to_state == "past_due"
        assert lifecycle.state(db, h.seed["organisation_id"]) == "past_due"


@pytest.mark.parametrize("change", [
    {"activated_on": None}, {"activated_on": date(2026, 2, 2)}, {"ends_on": date(2026, 2, 1)},
    {"terms": {"price_minor": 0}}, {"lifecycle_state": "closed"},
])
def test_recovery_needs_a_current_paid_plan(change):
    row = SimpleNamespace(activated_on=date(2026, 1, 1), ends_on=None, terms={"person_price_minor": 100}, lifecycle_state="past_due")
    assert invoices.recoverable(row, date(2026, 2, 1))
    vars(row).update(change)
    assert not invoices.recoverable(row, date(2026, 2, 1))


def test_migration_0208_is_additive_and_declared():
    path = safety.VERSIONS / "0208_subscription_lifecycle.py"
    assert safety.classification(path) == "additive"
    assert safety.declaration_errors(path) == []
    assert not safety.needs_confirmation(path)


def test_only_explicit_unpaused_processing_expires_legacy_trial_rows(h):
    org = h.seed["organisation_id"]
    seeded_subscription(h, state=None, trial_ends_on=m.now().date() - timedelta(days=1))
    worker.dispatch_pending(h.app.state.engine)
    with transaction(h.app.state.engine, write=True) as db:
        row = lifecycle.subscription(db, org)
        assert row.lifecycle_sequence == 0
        tenant = db.get(m.Organisation, org)
        tenant.paused_at = m.now()
        assert lifecycle.process_due(db, organisation_id=org) == 0 and row.lifecycle_sequence == 0
        tenant.paused_at = None
        assert lifecycle.process_due(db, organisation_id=org) == 0
        assert lifecycle.effective_state(row) == "trial_ended" and row.dunning_sequence is None
        assert row.lifecycle_sequence == 1


def test_schedule_target_id_is_tenant_scoped_and_required_for_updates(h):
    seeded_subscription(h)
    with transaction(h.app.state.engine, write=True) as db:
        schedule = lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600)
        with pytest.raises(Problem) as error:
            lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=7200,
                                         target_id="synthetic-neighbour-schedule")
        assert error.value.code == "DUNNING_SCHEDULE_NOT_FOUND"
        assert schedule.delay_seconds == 3600


def test_transition_rejects_stale_sequence_and_terminal_recovery(h):
    seeded_subscription(h, state="active")
    with transaction(h.app.state.engine, write=True) as db:
        lifecycle.transition(db, h.seed["organisation_id"], "closed", "synthetic-close")
        with pytest.raises(Problem) as error:
            lifecycle.transition(db, h.seed["organisation_id"], "active", "synthetic-reopen")
        assert error.value.code == "INVALID_SUBSCRIPTION_TRANSITION"
        with pytest.raises(Problem) as error:
            lifecycle.transition(db, h.seed["organisation_id"], "closed", "synthetic-stale", source_sequence=1)
        assert error.value.code == "STALE_TRANSITION"

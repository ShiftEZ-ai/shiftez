"""Persisted subscription lifecycle and dunning regression coverage."""
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.commands import command_roles
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import billing, invoices, notifications, subscription_lifecycle as lifecycle
from migrations import safety
from packages.contracts import schemas as s


def seeded_subscription(h, *, state="active", activated=True, trial_ends_on=None, ends_on=None):
    with transaction(h.app.state.engine, write=True) as db:
        plan = m.BillingPlan(name="Synthetic lifecycle plan", currency="USD", interval="month", price_minor=0,
                             trial_days=14, limits={})
        db.add(plan)
        db.flush()
        today = m.now().date()
        row = m.OrganisationSubscription(
            organisation_id=h.seed["organisation_id"], plan_id=plan.id, terms={},
            started_on=today,
            activated_on=today if activated else None,
            trial_ends_on=None if activated else (trial_ends_on or today + timedelta(days=14)),
            ends_on=ends_on,
            lifecycle_state=state,
        )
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


def test_dunning_runs_at_exact_boundary_once_and_recovery_is_allowed(h):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600,
                                     target_state="restricted")
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 1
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
        billing_recipient(db, h)
        first_key = first.dedupe_key
        assert first_key == f"{subscription_id}:{entered.isoformat()}:{first.schedule_id}"

        lifecycle.transition(db, h.seed["organisation_id"], "restricted", "synthetic-restrict")
        lifecycle.transition(db, h.seed["organisation_id"], "active", "synthetic-recover")
        lifecycle.transition(db, h.seed["organisation_id"], "past_due", "synthetic-reentry",
                             occurred_at=m.now() - timedelta(hours=1))
        assert lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now()) == 1
        items = list(db.scalars(select(m.SubscriptionDunningOutbox).order_by(m.SubscriptionDunningOutbox.created_at)))
        assert len(items) == 2 and items[0].dedupe_key != items[1].dedupe_key
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"]) == 1
        assert [item.state for item in items] == ["superseded", "sent"]


def test_dunning_hands_off_to_notification_outbox(h):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        billing_recipient(db, h)
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600)
        lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now())
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"], now=m.now()) == 1
        item = db.scalar(select(m.SubscriptionDunningOutbox))
        assert item.state == "sent"
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        assert event is not None
        assert event.payload["dedupe_key"] == item.dedupe_key


def billing_recipient(db, h):
    person = m.Person(organisation_id=h.seed["organisation_id"], display_name="Synthetic billing person",
                      work_email="billing-recipient@example.test")
    db.add(person)
    db.flush()
    identity = m.Identity(issuer="synthetic", subject="billing-dunning", display_name="Synthetic billing manager", person_id=person.id)
    db.add(identity)
    db.flush()
    db.add(m.RoleBinding(identity_id=identity.id, department_id=h.seed["department_id"], role="billing", starts_on=date(2020, 1, 1)))
    return identity


def test_dunning_outbox_creates_billing_notification(h):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        billing = billing_recipient(db, h)
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600)
        lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now())
        lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"], now=m.now())
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        from apps.worker.main import deliver_notifications
        deliver_notifications(db, event)
        note = db.scalar(select(m.Notification).where(m.Notification.outbox_id == event.id,
                                                       m.Notification.identity_id == billing.id))
        assert note is not None
        assert note.title == "Subscription payment reminder"
        actor = Actor(billing.id, event.department_id, row.organisation_id, billing.display_name,
                      frozenset({s.BILLING_ROLE}), billing.person_id, "session")
        assert notifications.unread_total(db, actor) == 1
        lifecycle.transition(db, row.organisation_id, "active", "settled")
        assert notifications.unread_total(db, actor) == 0


@pytest.mark.parametrize("change", [None, "recovered", "revoked", "disabled", "before_dispatch"])
def test_email_dunning_uses_configured_provider_handoff(h, monkeypatch, change):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.email_settings = {
            "smtp_enabled": True, "smtp_host": "127.0.0.1", "smtp_starttls": False,
            "sender_address": "billing@example.test", "sender_name": "Synthetic Billing",
        }
        recipient = billing_recipient(db, h)
        db.add(m.RoleBinding(identity_id=recipient.id, department_id=department.id, role="staff", starts_on=date(2020, 1, 1)))
        grant = db.scalar(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == recipient.id, m.RoleBinding.role == s.BILLING_ROLE))
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600,
                                     channel="email")
        lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now())
        lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"], now=m.now())
        from apps.worker import email_delivery, main as worker
        from apps.api.services import pwa
        if change == "before_dispatch":
            grant.revoked = True
        worker.dispatch_batch(db)
        child = db.scalar(select(m.Outbox).where(m.Outbox.kind == "email"))
        event = db.scalar(select(m.Outbox).where(m.Outbox.kind == "subscription_dunning"))
        note = db.scalar(select(m.Notification).where(m.Notification.outbox_id == event.id))
        if change == "before_dispatch":
            assert child is note is None and event.state == "superseded"
            return
        assert pwa.notification_reaches(db, note)
        assert child is not None
        assert db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.outbox_id == child.id)) is not None
        sent = []
        monkeypatch.setattr(email_delivery, "send", lambda _db, delivery, *_args: sent.append(delivery.address))
        if change == "revoked":
            grant.revoked = True
        elif change == "disabled":
            recipient.disabled = True
        elif change == "recovered":
            lifecycle.transition(db, h.seed["organisation_id"], "active", "recovered")
        assert pwa.notification_reaches(db, note) is (change is None)
        email_delivery.dispatch(db, h.settings)
        delivery = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.outbox_id == child.id))
        if change:
            assert sent == [] and delivery.error_code == "EMAIL_ACCESS_ENDED"
        else:
            assert sent == ["billing-recipient@example.test"]
            assert delivery.state == "sent"


def test_in_app_dunning_never_crosses_into_email_delivery(h):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        department = db.get(m.Department, h.seed["department_id"])
        department.email_settings = {"smtp_enabled": True, "sender_address": "billing@example.test"}
        billing_recipient(db, h)
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600,
                                     channel="in_app")
        lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now())
        lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"], now=m.now())
        from apps.worker import main as worker
        worker.dispatch_batch(db)
        assert db.scalar(select(m.Outbox).where(m.Outbox.kind == "email")) is None


def test_dunning_handoff_failure_remains_retryable(h, monkeypatch):
    subscription_id = seeded_subscription(h, state="past_due")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, subscription_id)
        row.lifecycle_changed_at = m.now() - timedelta(hours=1)
        lifecycle.configure_schedule(db, h.seed["organisation_id"], name="hour", delay_seconds=3600)
        lifecycle.enqueue_due(db, h.seed["organisation_id"], now=m.now())
        monkeypatch.setattr(lifecycle, "_enqueue_dunning_delivery",
                            lambda *_args: (_ for _ in ()).throw(RuntimeError("adapter unavailable")))
        assert lifecycle.process_outbox(db, organisation_id=h.seed["organisation_id"], now=m.now()) == 1
        item = db.scalar(select(m.SubscriptionDunningOutbox))
        assert item.state == "failed"
        assert item.attempts == 1
        assert item.last_error == "RuntimeError"
        # SQLite returns timezone columns as naive values in this fixture.
        assert item.next_attempt_at > m.now().replace(tzinfo=None)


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
    seeded_subscription(h, state=None, activated=False)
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


def test_scoped_due_processing_expires_legacy_trial_rows(h):
    seeded_subscription(h, state=None, activated=False, trial_ends_on=m.now().date() - timedelta(days=1))
    with transaction(h.app.state.engine, write=True) as db:
        assert lifecycle.process_due(db, organisation_id=h.seed["organisation_id"], now=m.now()) == 0
        row = lifecycle.subscription(db, h.seed["organisation_id"])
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

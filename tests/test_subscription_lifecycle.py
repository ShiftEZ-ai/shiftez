"""Persisted subscription lifecycle and dunning regression coverage."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import subscription_lifecycle as lifecycle
from migrations import safety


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


def test_restricted_state_blocks_unsafe_writes_but_keeps_billing_commands(h):
    seeded_subscription(h, state="read_only")
    actor = SimpleNamespace(organisation_id=h.seed["organisation_id"])
    with transaction(h.app.state.engine) as db:
        lifecycle.enforce_write(db, actor, "billing.subscription.transition")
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


def test_migration_0191_is_additive_and_declared():
    path = safety.VERSIONS / "0191_subscription_lifecycle.py"
    assert safety.classification(path) == "additive"
    assert safety.declaration_errors(path) == []
    assert not safety.needs_confirmation(path)


def test_global_due_processing_expires_legacy_trial_rows(h):
    seeded_subscription(h, state=None, activated=False, trial_ends_on=m.now().date() - timedelta(days=1))
    with transaction(h.app.state.engine, write=True) as db:
        assert lifecycle.process_due(db, now=m.now()) == 0
        row = lifecycle.subscription(db, h.seed["organisation_id"])
        assert lifecycle.effective_state(row) == "past_due"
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

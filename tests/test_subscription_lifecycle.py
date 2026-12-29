"""Persisted subscription lifecycle and dunning regression coverage."""
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import subscription_lifecycle as lifecycle


def seeded_subscription(h, *, state="active"):
    with transaction(h.app.state.engine, write=True) as db:
        plan = m.BillingPlan(name="Synthetic lifecycle plan", currency="USD", interval="month", price_minor=0,
                             trial_days=0, limits={})
        db.add(plan)
        db.flush()
        row = m.OrganisationSubscription(organisation_id=h.seed["organisation_id"], plan_id=plan.id, terms={},
                                         started_on=m.now().date(), activated_on=m.now().date(), lifecycle_state=state)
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

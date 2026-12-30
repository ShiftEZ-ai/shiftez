"""Webhook fan-out and bounded delivery worker."""
from datetime import timedelta
import logging
import time

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import organisation_engine, retry_write, transaction
from apps.api.errors import Problem
from apps.api.services import webhooks
from apps.api.settings import Settings

log = logging.getLogger("rota.worker.webhooks")


def _organisations(engine):
    with transaction(engine) as db:
        # Webhook tables use organisation RLS, so they cannot be queried until a tenant
        # context exists. Discover the tenant ids from the platform-owned organisation
        # table, then bind each pass below before touching webhook rows.
        return list(db.scalars(select(m.Organisation.id).order_by(m.Organisation.id)))


def _pass(bound, settings, limit):
    def run(db):
        now = m.now()
        events = list(db.scalars(select(m.Outbox).where(
            m.Outbox.department_id.in_(select(m.Department.id).where(
                m.Department.organisation_id == db.info.get("rota_organisation_id"))),
            m.Outbox.state.in_(("available_in_app", "sent"))
        ).order_by(m.Outbox.created_at).limit(limit)))
        for event in events:
            webhooks.queue_for_event(db, event)
        deliveries = list(db.scalars(select(m.WebhookDelivery).where(
            m.WebhookDelivery.state.in_(("queued", "retry")), m.WebhookDelivery.next_attempt_at <= now,
            m.WebhookDelivery.department_id.in_(select(m.Department.id).where(
                m.Department.organisation_id == db.info.get("rota_organisation_id")))
        ).order_by(m.WebhookDelivery.created_at).limit(limit).with_for_update(skip_locked=True)))
        touched = set()
        for delivery in deliveries:
            delivery.attempts += 1
            started = time.monotonic()
            try:
                status, outcome, duration = webhooks.post_delivery(db, delivery, settings)
                delivery.last_status = status
                delivery.last_error = None if outcome == "delivered" else outcome
                db.add(m.WebhookAttempt(organisation_id=delivery.organisation_id, department_id=delivery.department_id,
                    delivery_id=delivery.id, attempt=delivery.attempts, status=status, outcome=outcome,
                    duration_ms=duration or round((time.monotonic() - started) * 1000)))
                if outcome == "delivered":
                    delivery.state, delivery.delivered_at = "delivered", m.now()
                elif outcome == "retryable" and delivery.attempts < webhooks.MAX_ATTEMPTS:
                    delivery.state, delivery.next_attempt_at = "retry", m.now() + timedelta(seconds=min(3600, 2 ** delivery.attempts))
                else:
                    delivery.state = "dlq"
                touched.add(delivery.department_id)
            except Exception as exc:
                delivery.last_error = type(exc).__name__
                db.add(m.WebhookAttempt(organisation_id=delivery.organisation_id, department_id=delivery.department_id,
                    delivery_id=delivery.id, attempt=delivery.attempts, status=None, outcome="error",
                    duration_ms=round((time.monotonic() - started) * 1000)))
                terminal = isinstance(exc, Problem)
                delivery.state = "dlq" if terminal or delivery.attempts >= webhooks.MAX_ATTEMPTS else "retry"
                if delivery.state == "retry":
                    delivery.next_attempt_at = m.now() + timedelta(seconds=min(3600, 2 ** delivery.attempts))
                log.warning("webhook_delivery_failed", extra={"delivery_id": delivery.id, "error_code": delivery.last_error,
                                                               "attempts": delivery.attempts})
        return touched
    return retry_write(bound, run)


def dispatch_pending(engine, settings=None, limit=None):
    settings = settings or engine.get_execution_options().get("rota_write_settings") or Settings.from_env()
    limit = limit or settings.worker_batch_size
    departments = set()
    for organisation_id in _organisations(engine):
        bound = organisation_engine(engine, organisation_id)
        departments |= _pass(bound, settings, limit)
    return departments


def replay(db, actor, delivery_id, correlation_id=""):
    row = db.scalar(select(m.WebhookDelivery).where(m.WebhookDelivery.id == delivery_id,
        m.WebhookDelivery.department_id == actor.department_id,
        m.WebhookDelivery.organisation_id == actor.organisation_id))
    if row is None:
        return False
    row.state, row.next_attempt_at, row.last_error = "queued", m.now(), None
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                        action="webhook.delivery.replay", target_id=row.id,
                        reason="Webhook delivery replay queued", detail={"delivery_key": row.delivery_key},
                        correlation_id=correlation_id or m.uid()))
    return True

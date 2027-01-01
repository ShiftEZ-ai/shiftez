"""Tenant-scoped fan-out, durable claims and fenced webhook receipts."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import logging

from sqlalchemy import and_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api import models as m
from apps.api.db import organisation_engine, retry_write, transaction
from apps.api.errors import Problem
from apps.api.services import webhooks
from apps.api.services.organisation_pause import not_paused
from apps.api.settings import Settings
from packages.domain.time import aware

log = logging.getLogger("rota.worker.webhooks")
Event, Sub, Endpoint = m.Outbox, m.WebhookSubscription, m.WebhookEndpoint
Delivery, Attempt, Catalog = m.WebhookDelivery, m.WebhookAttempt, m.PublicEventCatalog
MAX_ATTEMPTS = 8
# Start all claims immediately. A queued HTTP task could outlive its claim.
MAX_INFLIGHT = 4


def _organisations(engine):
    if bound := engine.get_execution_options().get("rota_organisation_id"):
        return [bound]
    with transaction(engine) as db:
        return list(db.scalars(select(m.Organisation.id).where(
            m.Organisation.paused_at.is_(None)).order_by(m.Organisation.id)))


def _eligible(db, *columns):
    return (select(*columns).select_from(Sub)
        .join(m.Department, and_(m.Department.id == Sub.department_id, m.Department.organisation_id == Sub.organisation_id))
        .join(Endpoint, and_(Endpoint.id == Sub.endpoint_id, Endpoint.organisation_id == Sub.organisation_id,
                             Endpoint.department_id == Sub.department_id))
        .join(Event, and_(Event.department_id == Sub.department_id, Event.kind == Sub.event_type))
        .join(Catalog, and_(Catalog.event_type == Sub.event_type, Catalog.version == Sub.catalog_version))
        .where(Sub.organisation_id == db.info["rota_organisation_id"], not_paused(Sub.department_id),
               Sub.state == "active", Endpoint.state == "active", Catalog.status == "active",
               Event.created_at >= Sub.created_at, Event.state.in_(("available_in_app", "sent"))))


def _current(db):
    return _eligible(db, Delivery, Endpoint, Catalog.schema_json, Event.kind, Event.created_at,
                     Sub.catalog_version).join(Delivery, and_(
        Delivery.event_id == Event.id, Delivery.subscription_id == Sub.id, Delivery.endpoint_id == Endpoint.id,
        Delivery.department_id == Sub.department_id, Delivery.organisation_id == Sub.organisation_id,
        Delivery.payload["version"].as_integer() == Sub.catalog_version))


def _payload(event_id, kind, created_at, version, data, schema):
    return {"id": event_id, "type": kind, "version": version, "occurred_at": aware(created_at).isoformat(),
            "data": webhooks._project_public_data(data, schema)}


def _queue(db, limit):
    missing = ~select(Delivery.id).where(Delivery.event_id == Event.id, Delivery.subscription_id == Sub.id).exists()
    rows = _eligible(db, Event, Sub, Catalog.schema_json).where(missing).order_by(
        Event.created_at, Event.id, Sub.id).limit(limit)
    batch = []
    for event, sub, schema in db.execute(rows):
        payload = _payload(event.id, event.kind, event.created_at, sub.catalog_version, event.payload, schema)
        batch.append(dict(organisation_id=sub.organisation_id, department_id=sub.department_id,
                          endpoint_id=sub.endpoint_id, subscription_id=sub.id, event_id=event.id,
                          delivery_key=f"{event.id}:{sub.id}", payload=payload))
    if batch:
        insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        db.execute(insert(Delivery).on_conflict_do_nothing(index_elements=["event_id", "subscription_id"]), batch)


def _claim(db, limit):
    limit = min(limit, MAX_INFLIGHT)
    _queue(db, limit)
    now = m.now()
    due = select(Delivery).where(
        Delivery.organisation_id == db.info["rota_organisation_id"], not_paused(Delivery.department_id),
        Delivery.state.in_(("queued", "retry")), Delivery.next_attempt_at <= now,
    ).order_by(Delivery.next_attempt_at, Delivery.id).limit(limit).with_for_update(skip_locked=True)
    claims = {}
    for row in db.scalars(due):
        # A worker can disappear after sending. Charge that attempt even without a receipt.
        if row.state == "retry" and row.attempts >= MAX_ATTEMPTS:
            row.state, row.last_error = "dlq", "unconfirmed"
            continue
        row.attempts += 1
        row.revision += 1
        row.state, row.next_attempt_at = "retry", now + timedelta(seconds=webhooks.DELIVERY_TIMEOUT * 3)
        db.add(Attempt(organisation_id=row.organisation_id, department_id=row.department_id,
                       delivery_id=row.id, attempt=row.attempts, outcome="unconfirmed"))
        claims[row.id] = row.revision
    return claims


def _prepare(db, claims):
    rows = db.execute(_current(db).where(Delivery.id.in_(claims), Delivery.state == "retry")).all()
    versions = webhooks.active_versions(db, [item[1] for item in rows])
    requests = {}
    for row, endpoint, schema, kind, created, version in rows:
        if row.revision == claims[row.id]:
            payload = _payload(row.event_id, kind, created, version, row.payload.get("data"), schema)
            requests[row.id] = endpoint, versions.get(endpoint.id, ()), row.delivery_key, payload, aware(row.next_attempt_at)
    return requests


def _send(request, settings):
    endpoint, versions, key, payload, until = request
    if m.now() + timedelta(seconds=webhooks.DELIVERY_TIMEOUT) >= until:
        return None, "expired", 0
    try:
        return webhooks.send(endpoint, versions, settings, key, payload)
    except Exception as exc:
        log.warning("webhook_delivery_failed", extra={"delivery_id": key, "error_code": type(exc).__name__})
        return None, "rejected" if isinstance(exc, Problem) else "retryable", 0


def _finish(db, claims, results):
    rows = select(Delivery, Attempt).join(Attempt, and_(
        Attempt.delivery_id == Delivery.id, Attempt.attempt == Delivery.attempts,
        Attempt.organisation_id == Delivery.organisation_id, Attempt.department_id == Delivery.department_id,
    )).where(Delivery.organisation_id == db.info["rota_organisation_id"], Delivery.id.in_(claims),
             Delivery.state == "retry", Attempt.outcome == "unconfirmed").with_for_update()
    touched = set()
    for row, attempt in db.execute(rows):
        if row.revision != claims[row.id]:
            continue
        status, outcome, duration = results.get(row.id, (None, "disabled", 0))
        attempt.status, attempt.outcome, attempt.duration_ms = status, outcome, duration
        row.last_status, row.last_error = status, None if outcome == "delivered" else outcome
        if outcome == "delivered":
            row.state, row.delivered_at = "delivered", m.now()
        elif outcome in ("retryable", "expired") and row.attempts < MAX_ATTEMPTS:
            row.next_attempt_at = m.now() + timedelta(seconds=2 ** row.attempts)
        else:
            row.state = "dlq"
        touched.add(row.department_id)
    return touched


def _pass(bound, settings, limit):
    claims = retry_write(bound, lambda db: _claim(db, limit))
    if not claims:
        return set()
    with transaction(bound) as db:
        requests = _prepare(db, claims)
    with ThreadPoolExecutor(max_workers=len(claims)) as pool:
        results = dict(zip(requests, pool.map(lambda req: _send(req, settings), requests.values()), strict=True))
    return retry_write(bound, lambda db: _finish(db, claims, results))


def dispatch_pending(engine, settings=None, limit=None):
    settings = settings or engine.get_execution_options().get("rota_write_settings") or Settings.from_env()
    limit = settings.worker_batch_size if limit is None else limit
    if limit <= 0:
        return set()
    departments = set()
    for organisation_id in _organisations(engine):
        departments |= _pass(organisation_engine(engine, organisation_id), settings, limit)
    return departments


def replay(db, actor, delivery_id, correlation_id=""):
    result = db.execute(_current(db).where(Delivery.id == delivery_id, Delivery.state == "dlq",
        Delivery.department_id == actor.department_id, Delivery.organisation_id == actor.organisation_id
    ).with_for_update(of=Delivery)).first()
    if result is None:
        return False
    row = result[0]
    row.state, row.next_attempt_at, row.last_error = "queued", m.now(), None
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                        action="webhook.delivery.replay", target_id=row.id,
                        reason="Webhook delivery replay queued", detail={"delivery_key": row.delivery_key},
                        correlation_id=correlation_id or m.uid()))
    return True

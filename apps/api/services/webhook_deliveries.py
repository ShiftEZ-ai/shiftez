"""Department delivery history and the eligibility checks shared with dispatch."""
from sqlalchemy import and_, select, tuple_
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.errors import Problem
from packages.contracts.schemas import PERMISSIONS
from packages.domain.time import aware

from . import audit_log
from .common import expected
from .organisation_pause import not_paused
from .signed_cursor import SignedCursor
from .webhooks import scope

Event, Sub, Endpoint = m.Outbox, m.WebhookSubscription, m.WebhookEndpoint
Delivery, Catalog = m.WebhookDelivery, m.PublicEventCatalog
_HISTORY = (Delivery.id, Delivery.endpoint_id, Delivery.state, Delivery.revision, Delivery.attempts,
            Delivery.last_status, Delivery.created_at, Delivery.next_attempt_at, Delivery.delivered_at)


def eligible(db, *columns):
    return (select(*columns).select_from(Sub)
        .join(m.Department, and_(m.Department.id == Sub.department_id, m.Department.organisation_id == Sub.organisation_id))
        .join(Endpoint, and_(Endpoint.id == Sub.endpoint_id, Endpoint.organisation_id == Sub.organisation_id,
                             Endpoint.department_id == Sub.department_id))
        .join(Event, and_(Event.department_id == Sub.department_id, Event.kind == Sub.event_type))
        .join(Catalog, and_(Catalog.event_type == Sub.event_type, Catalog.version == Sub.catalog_version))
        .where(Sub.organisation_id == db.info["rota_organisation_id"], not_paused(Sub.department_id),
               Sub.state == "active", Endpoint.state == "active", Catalog.status == "active",
               Event.created_at >= Sub.created_at, Event.state.in_(("available_in_app", "sent"))))


def current(db, *columns):
    return eligible(db, *columns).join(Delivery, and_(
        Delivery.event_id == Event.id, Delivery.subscription_id == Sub.id, Delivery.endpoint_id == Endpoint.id,
        Delivery.department_id == Sub.department_id, Delivery.organisation_id == Sub.organisation_id,
        Delivery.payload["version"].as_integer() == Sub.catalog_version))


def _replayable(db, actor):
    return current(db, Delivery.id).where(*scope(Delivery, actor), Delivery.state == "dlq")


def _view(row, can_replay):
    return {
        "id": row.id, "endpoint_id": row.endpoint_id, "state": row.state, "revision": row.revision,
        "attempts": row.attempts, "last_status": row.last_status, "created_at": aware(row.created_at),
        "next_attempt_at": aware(row.next_attempt_at) if row.state in ("queued", "retry") else None,
        "delivered_at": aware(row.delivered_at) if row.delivered_at else None, "can_replay": can_replay,
    }


def list_deliveries(db, actor, settings, endpoint_id, limit, cursor):
    positions = SignedCursor(settings, actor, purpose=b"webhook-delivery-cursor:v1",
                             filters={"endpoint_id": endpoint_id})
    query = select(*_HISTORY).where(*scope(Delivery, actor))
    if endpoint_id is not None:
        query = query.where(Delivery.endpoint_id == endpoint_id)
    if cursor is not None:
        query = query.where(tuple_(Delivery.created_at, Delivery.id) < positions.decode(cursor))
    rows = db.execute(query.order_by(Delivery.created_at.desc(), Delivery.id.desc()).limit(limit + 1)).all()
    page = rows[:limit]
    # Bound the eligibility joins to this page, even for a large backlog.
    replayable = set()
    candidates = [row.id for row in page if row.state == "dlq"]
    if (candidates and actor.permits(*PERMISSIONS["webhooks.manage"])
            and actor.support_grant_id is None and actor.agent_grant_id is None):
        replayable = set(db.scalars(_replayable(db, actor).where(Delivery.id.in_(candidates))))
    return {"deliveries": [_view(row, row.id in replayable) for row in page],
            "next_cursor": positions.encode(page[-1].created_at, page[-1].id) if len(rows) > limit else None}


def replay(db, actor, delivery_id, correlation_id, *, expected_revision=None):
    row = db.scalar(select(Delivery).options(load_only(*_HISTORY, raiseload=True)).where(
        *scope(Delivery, actor), Delivery.id == delivery_id).with_for_update(of=Delivery)
        .execution_options(populate_existing=True))
    if row is None:
        return None
    if expected_revision is not None:
        expected(row, expected_revision)
    # Retain the active configuration and source event until commit without serialising all
    # replays for the same catalogue entry. The delivery itself is already exclusively locked.
    active = _replayable(db, actor).where(Delivery.id == row.id).with_for_update(
        read=True, of=(Endpoint, Sub, Catalog, Event))
    if db.scalar(active) is None:
        if expected_revision is None:  # The original internal replay helper reports refusal as False.
            return None
        raise Problem(409, "WEBHOOK_NOT_REPLAYABLE", "This delivery cannot be replayed")
    row.state, row.next_attempt_at, row.last_error = "queued", m.now(), None
    row.revision += 1
    audit_log.record_event(db, actor, "webhook.delivery.replay", target_id=row.id,
                           reason="Webhook delivery replay queued", correlation_id=correlation_id,
                           detail={"endpoint_id": row.endpoint_id, "attempts": row.attempts, "revision": row.revision})
    return _view(row, False)

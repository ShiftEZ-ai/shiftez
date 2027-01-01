"""Department webhook administration. Only creation and rotation can issue a signing key."""
from datetime import timedelta
import secrets

import httpx
from fastapi import Query, Request
from sqlalchemy import func, select, update
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.auth import digest, require_permission
from apps.api.data_crypto import encrypt_secret
from apps.api.db import organisation_engine, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.rate_limit import enforce
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import audit_log, webhook_deliveries, webhooks
from .common import expected
from .webhooks import active_endpoint, scope, subscription_view

Endpoint, Sub, Version = m.WebhookEndpoint, m.WebhookSubscription, m.WebhookSecretVersion


def _audit(db, actor, correlation_id, target, action, reason, **detail):
    audit_log.record_event(db, actor, action, target_id=target.id, reason=reason,
                           detail={"revision": target.revision, **detail}, correlation_id=correlation_id)


def _views(db, actor, endpoints):
    grouped = {row.id: [] for row in endpoints}
    if grouped:
        for sub in db.scalars(select(Sub).where(*scope(Sub, actor), Sub.endpoint_id.in_(grouped.keys()))
                              .order_by(Sub.endpoint_id, Sub.event_type)):
            grouped[sub.endpoint_id].append(subscription_view(sub))
    return [{"id": row.id, "name": row.name, "state": row.state, "revision": row.revision,
             "last_ping_at": aware(row.last_ping_at) if row.last_ping_at else None, "last_ping_ok": row.last_ping_ok,
             "subscriptions": grouped[row.id]} for row in endpoints]


def list_endpoints(db, actor, offset, limit):
    query = select(Endpoint).options(load_only(
        Endpoint.id, Endpoint.revision, Endpoint.name, Endpoint.state, Endpoint.last_ping_at, Endpoint.last_ping_ok))
    page = db.scalars(query.where(*scope(Endpoint, actor)).order_by(Endpoint.name, Endpoint.id)
                      .offset(offset).limit(limit + 1)).all()
    return {"endpoints": _views(db, actor, page[:limit]), "has_more": len(page) > limit}


def _issue(db, actor, endpoint, settings, revision):
    secret = secrets.token_urlsafe(32)
    try:
        ciphertext = encrypt_secret(secret, f"webhook:{endpoint.id}:{revision}", settings)
    except RuntimeError:
        raise Problem(503, "WEBHOOK_KEY_UNAVAILABLE", "Signing key storage is unavailable") from None
    db.add(Version(organisation_id=actor.organisation_id, department_id=actor.department_id,
                   endpoint_id=endpoint.id, revision=revision, secret_digest=digest(secret), secret_ciphertext=ciphertext))
    return {"endpoint": _views(db, actor, [endpoint])[0], "secret": secret}


def create_endpoint(db, actor, correlation, value, settings):
    endpoint = Endpoint(organisation_id=actor.organisation_id, department_id=actor.department_id,
                        name=value.name, url=value.url)
    db.add(endpoint)
    db.flush()
    _audit(db, actor, correlation, endpoint, "webhook.endpoint.create", "Created webhook endpoint")
    return _issue(db, actor, endpoint, settings, 1)


def _retire(db, actor, endpoint_id, now, grace_seconds=0):
    keys = (*scope(Version, actor), Version.endpoint_id == endpoint_id, Version.retired_at.is_(None))
    if grace_seconds:
        # Never extend a prior grace window or sign with more than one previous key.
        current = db.scalar(select(Version.id).where(*keys, Version.grace_until.is_(None),
                            Version.active_from <= now).order_by(Version.revision.desc()).limit(1))
        if current:
            db.execute(update(Version).where(*keys, Version.id == current)
                       .values(grace_until=now + timedelta(seconds=grace_seconds)))
            keys = (*keys, Version.id != current)
    db.execute(update(Version).where(*keys).values(retired_at=now))


def rotate_secret(db, actor, correlation, endpoint, value, settings):
    latest = db.scalar(select(func.max(Version.revision)).where(*scope(Version, actor),
                                                               Version.endpoint_id == endpoint.id))
    _retire(db, actor, endpoint.id, m.now(), value.grace_seconds)
    endpoint.revision += 1
    endpoint.last_ping_at = endpoint.last_ping_ok = None
    _audit(db, actor, correlation, endpoint, "webhook.secret.rotate", "Rotated webhook signing key",
           grace_seconds=value.grace_seconds)
    return _issue(db, actor, endpoint, settings, (latest or 0) + 1)


def disable_endpoint(db, actor, correlation, endpoint):
    endpoint.state, endpoint.revision = "disabled", endpoint.revision + 1
    db.execute(update(Sub).where(*scope(Sub, actor), Sub.endpoint_id == endpoint.id, Sub.state == "active")
               .values(state="disabled", revision=Sub.revision + 1))
    _retire(db, actor, endpoint.id, m.now())
    _audit(db, actor, correlation, endpoint, "webhook.endpoint.disable", "Disabled webhook endpoint")
    return _views(db, actor, [endpoint])[0]


def _current(db, actor, endpoint_id, value):
    endpoint = active_endpoint(db, actor, endpoint_id)
    expected(endpoint, value.expected_revision)
    return endpoint


def _same_scope(actor, prior):
    require(actor.session_id == prior.session_id and actor.identity_id == prior.identity_id
            and actor.department_id == prior.department_id and actor.organisation_id == prior.organisation_id,
            "FORBIDDEN", "The session changed", 403)


def ping(engine, authorise, endpoint_id, value, settings, correlation):
    with transaction(engine) as db:
        prior = authorise(db)
    require(settings.rate_webhook_ping_per_minute > 0, "WEBHOOK_PING_DISABLED", "Test pings are disabled", 403)
    enforce(engine, "webhook-ping", [prior.department_id], settings.rate_webhook_ping_per_minute, 60,
            "Too many test pings. Try again in a minute")
    # The limiter may have waited on a write. Read the current authority, endpoint and keys just before send.
    with transaction(engine) as db:
        actor = authorise(db)
        _same_scope(actor, prior)
        endpoint = _current(db, actor, endpoint_id, value)
        versions = webhooks.active_versions(db, [endpoint]).get(endpoint.id, ())
    started = m.now()
    payload = {"id": m.uid(), "type": "webhook.test", "version": 1,
               "occurred_at": started.isoformat(), "data": {"test": True}}
    try:
        status, outcome, _ = webhooks.send(endpoint, versions, settings, f"ping:{endpoint.id}:{payload['id']}", payload)
    except (Problem, RuntimeError, ValueError, httpx.HTTPError, OSError):
        status, outcome = None, "failed"
    result = {"status": "delivered" if outcome == "delivered" else "failed", "http_status": status}

    def record(db):
        # A later ping, key rotation or disable can win while HTTP is in flight.
        db.execute(update(Endpoint).where(*scope(Endpoint, actor), Endpoint.id == endpoint.id,
                   Endpoint.revision == endpoint.revision, Endpoint.state == "active",
                   Endpoint.last_ping_at.is_(None) | (Endpoint.last_ping_at < started))
                   .values(last_ping_at=started, last_ping_ok=outcome == "delivered"))
        _audit(db, actor, correlation, endpoint, "webhook.endpoint.ping", "Tested webhook endpoint", **result)
        return result

    return retry_write(organisation_engine(engine, actor.organisation_id), record)


def register(app, actor_for, limit_command_request, cookie_name):
    engine, settings = app.state.engine, app.state.settings

    def authorised(request, db, *, write=False):
        actor = actor_for(request, db, write=write)
        require_permission(actor, "webhooks.manage" if write else "webhooks.read")
        return actor

    def admit(request):
        request.state.database.write_intent = True
        limit_command_request(request.cookies.get(cookie_name))

    def change(request, apply, *, destination=None):
        admit(request)
        with transaction(engine) as db:
            prior = authorised(request, db, write=True)
        if destination is not None:
            try:
                webhooks.validate_url(destination)
            except (Problem, ValueError, OSError):
                raise Problem(422, "WEBHOOK_URL_INVALID", "Use a public HTTPS destination") from None

        def save(db):
            actor = authorised(request, db, write=True)
            _same_scope(actor, prior)
            return apply(db, actor, request.state.correlation_id)

        return retry_write(engine, save)

    @app.get("/api/webhooks/catalog", response_model=s.PublicEventCatalogList)
    def webhook_catalog(request: Request):
        with transaction(engine) as db:
            authorised(request, db)
            catalog = m.PublicEventCatalog
            rows = db.scalars(select(catalog).where(catalog.status == "active")
                              .order_by(catalog.event_type, catalog.version))
            return {"events": [{"event_type": row.event_type, "version": row.version, "schema": row.schema_json}
                               for row in rows]}

    @app.get("/api/webhooks/deliveries", response_model=s.WebhookDeliveryList)
    def webhook_history(request: Request, endpoint_id: s.ID | None = None, limit: int = Query(50, ge=1, le=100),
                        cursor: str | None = Query(None, max_length=256)):
        with transaction(engine) as db:
            return webhook_deliveries.list_deliveries(db, authorised(request, db), settings, endpoint_id, limit, cursor)

    @app.post("/api/webhooks/deliveries/{delivery_id}/replay", response_model=s.WebhookDeliveryView)
    def replay_webhook_delivery(request: Request, delivery_id: s.ID, value: s.WebhookRevision):
        def queue(db, actor, cid):
            result = webhook_deliveries.replay(db, actor, delivery_id, cid, expected_revision=value.expected_revision)
            require(result is not None, "NOT_FOUND", "Webhook delivery not found", 404)
            return result

        return change(request, queue)

    @app.get("/api/webhooks/endpoints", response_model=s.WebhookEndpointList)
    def webhook_endpoints(request: Request, offset: int = Query(0, ge=0, le=1_000_000),
                          limit: int = Query(50, ge=1, le=100)):
        with transaction(engine) as db:
            return list_endpoints(db, authorised(request, db), offset, limit)

    @app.post("/api/webhooks/endpoints", response_model=s.WebhookSecretReply)
    def create_webhook_endpoint(request: Request, value: s.WebhookEndpointInput):
        return change(request, lambda db, actor, cid: create_endpoint(db, actor, cid, value, settings),
                      destination=value.url)

    @app.put("/api/webhooks/endpoints/{endpoint_id}", response_model=s.WebhookEndpointView)
    def update_webhook_endpoint(request: Request, endpoint_id: s.ID, value: s.WebhookEndpointUpdate):
        def rename(db, actor, cid):
            endpoint = _current(db, actor, endpoint_id, value)
            endpoint.name, endpoint.revision = value.name, endpoint.revision + 1
            _audit(db, actor, cid, endpoint, "webhook.endpoint.update", "Renamed webhook endpoint")
            return _views(db, actor, [endpoint])[0]

        return change(request, rename)

    @app.delete("/api/webhooks/endpoints/{endpoint_id}", response_model=s.WebhookEndpointView)
    def disable_webhook_endpoint(request: Request, endpoint_id: s.ID, value: s.WebhookRevision):
        return change(request, lambda db, actor, cid: disable_endpoint(db, actor, cid, _current(db, actor, endpoint_id, value)))

    @app.post("/api/webhooks/endpoints/{endpoint_id}/rotate", response_model=s.WebhookSecretReply)
    def rotate_webhook_secret(request: Request, endpoint_id: s.ID, value: s.WebhookRotationInput):
        def rotate(db, actor, cid):
            return rotate_secret(db, actor, cid, _current(db, actor, endpoint_id, value), value, settings)

        return change(request, rotate)

    @app.post("/api/webhooks/endpoints/{endpoint_id}/subscriptions", response_model=s.WebhookSubscriptionView)
    def create_webhook_subscription(request: Request, endpoint_id: s.ID, value: s.WebhookSubscriptionInput):
        return change(request, lambda db, actor, cid: webhooks.subscribe(
            db, actor, endpoint_id, value, cid, expected_revision=value.expected_revision))

    @app.delete("/api/webhooks/subscriptions/{subscription_id}", response_model=s.WebhookSubscriptionView)
    def disable_webhook_subscription(request: Request, subscription_id: s.ID, value: s.WebhookRevision):
        def disable(db, actor, cid):
            row = db.scalar(select(Sub).where(*scope(Sub, actor), Sub.id == subscription_id))
            require(row is not None, "NOT_FOUND", "Webhook subscription not found", 404)
            expected(row, value.expected_revision)
            row.state, row.revision = "disabled", row.revision + 1
            _audit(db, actor, cid, row, "webhook.subscription.disable", "Disabled webhook subscription")
            return subscription_view(row)

        return change(request, disable)

    @app.post("/api/webhooks/endpoints/{endpoint_id}/ping", response_model=s.WebhookPingReply)
    def ping_webhook_endpoint(request: Request, endpoint_id: s.ID, value: s.WebhookRevision):
        admit(request)
        return ping(engine, lambda db: authorised(request, db, write=True), endpoint_id, value,
                    settings, request.state.correlation_id)

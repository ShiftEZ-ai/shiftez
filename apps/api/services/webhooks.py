"""Tenant-scoped outbound webhook configuration and delivery primitives."""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import math
import secrets
import time
from datetime import UTC, timedelta
from types import SimpleNamespace

import httpx
from sqlalchemy import func, select

from apps.api import models as m, oidc
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.errors import require

log = logging.getLogger("rota.webhooks")
MAX_ATTEMPTS = 8
DELIVERY_TIMEOUT = 8.0
MAX_BODY = 512 * 1024


def validate_url(url: str) -> str:
    """Validate HTTPS and resolve every DNS answer before accepting an endpoint."""
    parsed = oidc._parse_public_endpoint(url, hostname_only=False)
    oidc._resolve_public(parsed)
    return url


def _secret(settings, endpoint: m.WebhookEndpoint, version: m.WebhookSecretVersion) -> str:
    return decrypt_secret(version.secret_ciphertext, f"webhook:{endpoint.id}:{version.revision}", settings)


def _active_secret(db, endpoint: m.WebhookEndpoint, settings):
    now = m.now()
    rows = list(db.scalars(select(m.WebhookSecretVersion).where(
        m.WebhookSecretVersion.endpoint_id == endpoint.id,
        m.WebhookSecretVersion.department_id == endpoint.department_id,
        m.WebhookSecretVersion.organisation_id == endpoint.organisation_id,
        m.WebhookSecretVersion.retired_at.is_(None),
        m.WebhookSecretVersion.active_from <= now,
        (m.WebhookSecretVersion.grace_until.is_(None) | (m.WebhookSecretVersion.grace_until >= now)),
    ).order_by(m.WebhookSecretVersion.revision.desc()).limit(2)))
    return [(row, _secret(settings, endpoint, row)) for row in rows]


def _view(db, endpoint):
    subscriptions = list(db.scalars(select(m.WebhookSubscription.event_type).where(
        m.WebhookSubscription.endpoint_id == endpoint.id, m.WebhookSubscription.department_id == endpoint.department_id,
        m.WebhookSubscription.state == "active").order_by(m.WebhookSubscription.event_type)))
    return {"id": endpoint.id, "name": endpoint.name, "url": endpoint.url, "state": endpoint.state,
            "revision": endpoint.revision, "subscriptions": subscriptions}


def list_endpoints(db, actor):
    return {"endpoints": [_view(db, row) for row in db.scalars(select(m.WebhookEndpoint).where(
        m.WebhookEndpoint.department_id == actor.department_id,
        m.WebhookEndpoint.organisation_id == actor.organisation_id).order_by(m.WebhookEndpoint.name))]}


def create_endpoint(db, actor, value, settings, correlation_id=""):
    validate_url(value.url)
    secret = value.secret or secrets.token_urlsafe(32)
    endpoint = m.WebhookEndpoint(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                 name=value.name, url=value.url)
    db.add(endpoint)
    db.flush()
    version = m.WebhookSecretVersion(organisation_id=actor.organisation_id, department_id=actor.department_id,
        endpoint_id=endpoint.id, revision=1, secret_digest=hashlib.sha256(secret.encode()).hexdigest(),
        secret_ciphertext=encrypt_secret(secret, f"webhook:{endpoint.id}:1", settings))
    db.add(version)
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.endpoint.create",
                        target_id=endpoint.id, reason="Webhook endpoint created", detail={"name": value.name},
                        correlation_id=correlation_id or m.uid()))
    return {**_view(db, endpoint), "secret": secret}


def rotate_secret(db, actor, endpoint_id, settings, grace_seconds=86400, correlation_id="", new_secret=None):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id,
        m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    validate_url(endpoint.url)
    secret = new_secret or secrets.token_urlsafe(32)
    require(32 <= len(secret) <= 512, "INVALID_SECRET", "Webhook secrets must be 32 to 512 characters", 422)
    revision = (db.scalar(select(func.max(m.WebhookSecretVersion.revision)).where(
        m.WebhookSecretVersion.endpoint_id == endpoint.id)) or 0) + 1
    previous = db.scalar(select(m.WebhookSecretVersion).where(m.WebhookSecretVersion.endpoint_id == endpoint.id,
        m.WebhookSecretVersion.retired_at.is_(None)).order_by(m.WebhookSecretVersion.revision.desc()))
    if previous:
        previous.grace_until = m.now() + timedelta(seconds=max(0, min(grace_seconds, 604800)))
    db.add(m.WebhookSecretVersion(organisation_id=actor.organisation_id, department_id=actor.department_id,
        endpoint_id=endpoint.id, revision=revision, secret_digest=hashlib.sha256(secret.encode()).hexdigest(),
        secret_ciphertext=encrypt_secret(secret, f"webhook:{endpoint.id}:{revision}", settings)))
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.secret.rotate",
                        target_id=endpoint.id, reason="Webhook secret rotated", detail={"grace_seconds": grace_seconds},
                        correlation_id=correlation_id or m.uid()))
    return {"endpoint_id": endpoint.id, "revision": revision, "secret": secret}


def update_endpoint(db, actor, endpoint_id, value, settings, correlation_id=""):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id, m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    validate_url(value.url)
    endpoint.name, endpoint.url, endpoint.revision = value.name, value.url, endpoint.revision + 1
    if value.secret:
        rotate_secret(db, actor, endpoint.id, settings, correlation_id=correlation_id, new_secret=value.secret)
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.endpoint.update",
                        target_id=endpoint.id, reason="Webhook endpoint updated", detail={"name": value.name},
                        correlation_id=correlation_id or m.uid()))
    return _view(db, endpoint)


def disable_endpoint(db, actor, endpoint_id, correlation_id=""):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id, m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    endpoint.state, endpoint.revision = "disabled", endpoint.revision + 1
    db.execute(m.WebhookSubscription.__table__.update().where(
        m.WebhookSubscription.endpoint_id == endpoint.id,
        m.WebhookSubscription.department_id == actor.department_id,
        m.WebhookSubscription.organisation_id == actor.organisation_id).values(state="disabled"))
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.endpoint.disable",
                        target_id=endpoint.id, reason="Webhook endpoint disabled", detail={},
                        correlation_id=correlation_id or m.uid()))
    return _view(db, endpoint)


def subscriptions(db, actor, endpoint_id):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id, m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    return [{"id": row.id, "endpoint_id": endpoint.id, "event_type": row.event_type,
             "catalog_version": row.catalog_version, "state": row.state}
            for row in db.scalars(select(m.WebhookSubscription).where(
                m.WebhookSubscription.endpoint_id == endpoint.id,
                m.WebhookSubscription.department_id == actor.department_id,
                m.WebhookSubscription.organisation_id == actor.organisation_id))]


def disable_subscription(db, actor, subscription_id, correlation_id=""):
    row = db.scalar(select(m.WebhookSubscription).where(m.WebhookSubscription.id == subscription_id,
        m.WebhookSubscription.department_id == actor.department_id, m.WebhookSubscription.organisation_id == actor.organisation_id))
    require(row is not None, "NOT_FOUND", "Webhook subscription not found", 404)
    row.state, row.revision = "disabled", row.revision + 1
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.subscription.disable",
                        target_id=row.id, reason="Webhook subscription disabled", detail={},
                        correlation_id=correlation_id or m.uid()))
    return {"id": row.id, "endpoint_id": row.endpoint_id, "event_type": row.event_type,
            "catalog_version": row.catalog_version, "state": row.state}


def subscribe(db, actor, endpoint_id, value, correlation_id=""):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id, m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    catalog = db.scalar(select(m.PublicEventCatalog).where(
        m.PublicEventCatalog.event_type == value.event_type, m.PublicEventCatalog.version == value.catalog_version,
        m.PublicEventCatalog.status == "active"))
    require(catalog is not None, "EVENT_NOT_PUBLIC", "Event type is not in the public event catalog", 422)
    row = db.scalar(select(m.WebhookSubscription).where(m.WebhookSubscription.endpoint_id == endpoint.id,
        m.WebhookSubscription.event_type == value.event_type))
    if row is None:
        row = m.WebhookSubscription(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                   endpoint_id=endpoint.id, event_type=value.event_type, catalog_version=value.catalog_version)
        db.add(row)
    else:
        row.catalog_version, row.state = value.catalog_version, "active"
        row.revision += 1
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.subscription.save",
                        target_id=endpoint.id, reason="Webhook subscription changed", detail={"event_type": value.event_type},
                        correlation_id=correlation_id or m.uid()))
    db.flush()
    return {"id": row.id, "endpoint_id": endpoint.id, "event_type": row.event_type,
            "catalog_version": row.catalog_version, "state": row.state}


def _project_public_data(value, schema):
    """Project internal event data to the fields declared by a public catalog schema."""
    omitted = object()  # A declared JSON null must survive filtering.

    def project(data, field):
        match field:
            case {"type": "object", "properties": dict(properties)} if isinstance(data, dict):
                # Even an open schema cannot authorize undeclared internal fields.
                return {
                    key: result for key, child in properties.items()
                    if key in data and (result := project(data[key], child)) is not omitted
                }
            case {"type": "array", "items": {"type": str()} as items} if isinstance(data, list):
                return [result for item in data if (result := project(item, items)) is not omitted]
            case {"type": "string"} if isinstance(data, str):
                return data
            case {"type": "boolean"} if isinstance(data, bool):
                return data
            case {"type": "integer" | "number"} if isinstance(data, int) and not isinstance(data, bool):
                return data
            case {"type": "number"} if isinstance(data, float) and math.isfinite(data):
                return data
            case {"type": "null"} if data is None:
                return None
            case _:
                return omitted

    result = project(value, schema)
    return {} if result is omitted else result


def queue_for_event(db, event: m.Outbox):
    """Fan out one outbox event exactly once to matching active subscriptions."""
    organisation_id = db.scalar(select(m.Department.organisation_id).where(m.Department.id == event.department_id))
    if organisation_id is None:
        return 0
    subscriptions = list(db.execute(select(m.WebhookSubscription, m.PublicEventCatalog.schema_json).join(
        m.WebhookEndpoint, m.WebhookEndpoint.id == m.WebhookSubscription.endpoint_id).join(
        m.PublicEventCatalog, (m.PublicEventCatalog.event_type == m.WebhookSubscription.event_type)
        & (m.PublicEventCatalog.version == m.WebhookSubscription.catalog_version)).where(
        m.WebhookSubscription.department_id == event.department_id, m.WebhookSubscription.state == "active",
        m.WebhookSubscription.organisation_id == organisation_id,
        m.WebhookEndpoint.department_id == event.department_id, m.WebhookEndpoint.organisation_id == organisation_id,
        m.WebhookEndpoint.state == "active", m.WebhookSubscription.event_type == event.kind,
        m.PublicEventCatalog.status.in_(("active", "retired")))))
    if not subscriptions:
        return 0
    made = 0
    for sub, schema in subscriptions:
        key = f"{event.id}:{sub.id}"
        if db.scalar(select(m.WebhookDelivery.id).where(m.WebhookDelivery.delivery_key == key)):
            continue
        endpoint = db.get(m.WebhookEndpoint, sub.endpoint_id)
        payload = {"id": event.id, "type": event.kind, "version": sub.catalog_version,
                   "occurred_at": event.created_at.astimezone(UTC).isoformat(),
                   "data": _project_public_data(event.payload, schema)}
        db.add(m.WebhookDelivery(organisation_id=endpoint.organisation_id, department_id=event.department_id,
            endpoint_id=endpoint.id, subscription_id=sub.id, event_id=event.id, delivery_key=key,
            payload=payload, next_attempt_at=m.now()))
        made += 1
    return made


def sign_payload(secret: str, timestamp: int, payload: dict) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def post_delivery(db, delivery: m.WebhookDelivery, settings):
    endpoint = db.get(m.WebhookEndpoint, delivery.endpoint_id)
    require(endpoint is not None and endpoint.department_id == delivery.department_id
            and endpoint.organisation_id == delivery.organisation_id and endpoint.state == "active",
            "WEBHOOK_DISABLED", "Webhook endpoint is disabled", 409)
    parsed = oidc._parse_public_endpoint(endpoint.url, hostname_only=False)
    addresses = oidc._resolve_public(parsed)
    timestamp = int(time.time())
    payload_bytes = json.dumps(delivery.payload, separators=(",", ":"), sort_keys=True).encode()
    secrets_for_signing = _active_secret(db, endpoint, settings)
    require(secrets_for_signing, "WEBHOOK_SECRET_MISSING", "Webhook endpoint has no active secret", 503)
    signatures = ",".join(sign_payload(secret, timestamp, delivery.payload) for _, secret in secrets_for_signing)
    target = httpx.URL(endpoint.url)
    headers = {"Content-Type": "application/json", "User-Agent": "ShiftEZ-Webhooks/1", "X-ShiftEZ-Timestamp": str(timestamp),
               "X-ShiftEZ-Signature": signatures, "X-ShiftEZ-Delivery": delivery.delivery_key,
               "Host": target.netloc.decode("ascii")}
    started = time.monotonic()
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=DELIVERY_TIMEOUT) as client:
        last = None
        for address in addresses:
            try:
                response = client.post(target.copy_with(host=address), content=payload_bytes, headers=headers,
                                       extensions={"sni_hostname": parsed.hostname})
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout,
                    httpx.WriteTimeout, httpx.PoolTimeout):
                continue
            last = response
            # A retry is never permitted to a new hostname resolution during this send.
            if 200 <= response.status_code < 300:
                return response.status_code, "delivered", round((time.monotonic() - started) * 1000)
            if response.status_code < 500:
                break
    if last is None:
        return None, "retryable", round((time.monotonic() - started) * 1000)
    return last.status_code, "retryable" if last.status_code >= 500 else "rejected", round((time.monotonic() - started) * 1000)


def ping(db, actor, endpoint_id, settings, correlation_id=""):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.department_id == actor.department_id, m.WebhookEndpoint.organisation_id == actor.organisation_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    delivery = SimpleNamespace(organisation_id=actor.organisation_id, department_id=actor.department_id,
        endpoint_id=endpoint.id, delivery_key=f"ping:{endpoint.id}:{m.uid()}",
        payload={"id": "ping", "type": "webhook.test", "version": 1,
        "occurred_at": m.now().astimezone(UTC).isoformat(), "data": {"test": True}})
    # Test ping is not retained as a normal event delivery and never changes retry state.
    try:
        status, outcome, _ = post_delivery(db, delivery, settings)
    except Exception as exc:
        endpoint.last_ping_at, endpoint.last_ping_ok = m.now(), False
        db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                            action="webhook.endpoint.ping", target_id=endpoint.id,
                            reason="Webhook endpoint ping failed", detail={"error_code": type(exc).__name__},
                            correlation_id=correlation_id or m.uid()))
        return {"status": "failed", "http_status": None}
    endpoint.last_ping_at, endpoint.last_ping_ok = m.now(), outcome == "delivered"
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                        action="webhook.endpoint.ping", target_id=endpoint.id,
                        reason="Webhook endpoint ping completed",
                        detail={"http_status": status, "outcome": outcome}, correlation_id=correlation_id or m.uid()))
    return {"status": "delivered" if outcome == "delivered" else "failed", "http_status": status}

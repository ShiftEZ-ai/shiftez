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

import httpx
from sqlalchemy import func, select, tuple_

from apps.api import models as m, oidc
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.db import organisation_engine, retry_write, transaction
from apps.api.errors import require

log = logging.getLogger("rota.webhooks")
DELIVERY_TIMEOUT = 8.0
MAX_BODY = 512 * 1024


def validate_url(url: str) -> str:
    """Validate HTTPS and resolve every DNS answer before accepting an endpoint."""
    parsed = oidc._parse_public_endpoint(url, hostname_only=False)
    oidc._resolve_public(parsed)
    return url


def active_versions(db, endpoints):
    """Read at most the current and grace key per endpoint in one tenant-bound query."""
    version = m.WebhookSecretVersion
    now = m.now()
    rank = func.row_number().over(partition_by=version.endpoint_id, order_by=version.revision.desc())
    active = select(version.id, rank.label("position")).where(
        version.organisation_id == db.info["rota_organisation_id"],
        tuple_(version.endpoint_id, version.department_id).in_([(e.id, e.department_id) for e in endpoints]),
        version.retired_at.is_(None), version.active_from <= now,
        version.grace_until.is_(None) | (version.grace_until >= now),
    ).subquery()
    groups = {}
    for row in db.scalars(select(version).join(active, active.c.id == version.id).where(
            active.c.position <= 2).order_by(active.c.position)):
        groups.setdefault(row.endpoint_id, []).append(row)
    return groups


def send(endpoint, versions, settings, key, payload):
    require(versions, "WEBHOOK_SECRET_MISSING", "Webhook endpoint has no active secret", 503)
    keys = [decrypt_secret(v.secret_ciphertext, f"webhook:{endpoint.id}:{v.revision}", settings) for v in versions]
    return post_delivery(endpoint.url, key, payload, keys)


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
    oidc._parse_public_endpoint(value.url, hostname_only=False)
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
    oidc._parse_public_endpoint(endpoint.url, hostname_only=False)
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
    oidc._parse_public_endpoint(value.url, hostname_only=False)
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
    require(endpoint.state == "active", "WEBHOOK_DISABLED", "Webhook endpoint is disabled", 409)
    catalog = db.scalar(select(m.PublicEventCatalog).where(
        m.PublicEventCatalog.event_type == value.event_type, m.PublicEventCatalog.version == value.catalog_version,
        m.PublicEventCatalog.status == "active"))
    require(catalog is not None, "EVENT_NOT_PUBLIC", "Event type is not in the public event catalog", 422)
    row = db.scalar(select(m.WebhookSubscription).where(m.WebhookSubscription.endpoint_id == endpoint.id,
        m.WebhookSubscription.organisation_id == actor.organisation_id, m.WebhookSubscription.department_id == actor.department_id,
        m.WebhookSubscription.event_type == value.event_type))
    if row is None:
        row = m.WebhookSubscription(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                   endpoint_id=endpoint.id, event_type=value.event_type, catalog_version=value.catalog_version)
        db.add(row)
    else:
        if row.state != "active" or row.catalog_version != value.catalog_version:
            # This row identifies the current subscription period. Audit retains earlier periods.
            row.created_at = m.now()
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


def sign_payload(secret: str, timestamp: int, payload: dict) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    digest = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256).hexdigest()
    return f"v1={digest}"


def post_delivery(url, key, payload, keys):
    parsed = oidc._parse_public_endpoint(url, hostname_only=False)
    addresses = oidc._resolve_public(parsed)
    timestamp = int(time.time())
    payload_bytes = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
    signatures = ",".join(sign_payload(secret, timestamp, payload) for secret in keys)
    target = httpx.URL(url)
    headers = {"Content-Type": "application/json", "User-Agent": "ShiftEZ-Webhooks/1", "X-ShiftEZ-Timestamp": str(timestamp),
               "X-ShiftEZ-Signature": signatures, "X-ShiftEZ-Delivery": key,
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


def ping(engine, authorise, endpoint_id, settings, correlation_id=""):
    with transaction(engine) as db:
        actor = authorise(db)
        query = select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
            m.WebhookEndpoint.department_id == actor.department_id,
            m.WebhookEndpoint.organisation_id == actor.organisation_id)
        endpoint = db.scalar(query)
        require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
        require(endpoint.state == "active", "WEBHOOK_DISABLED", "Webhook endpoint is disabled", 409)
        versions = active_versions(db, [endpoint]).get(endpoint.id, ())
    payload = {"id": "ping", "type": "webhook.test", "version": 1,
               "occurred_at": m.now().astimezone(UTC).isoformat(), "data": {"test": True}}
    try:
        status, outcome, _ = send(endpoint, versions, settings, f"ping:{endpoint.id}:{m.uid()}", payload)
    except Exception as exc:
        status, outcome = None, type(exc).__name__

    def record(db):
        current = db.scalar(query)
        if current is not None and current.revision == endpoint.revision:
            current.last_ping_at, current.last_ping_ok = m.now(), outcome == "delivered"
        db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id,
                            action="webhook.endpoint.ping", target_id=endpoint.id,
                            reason="Webhook endpoint ping completed", detail={"http_status": status, "outcome": outcome},
                            correlation_id=correlation_id or m.uid()))
        return {"status": "delivered" if outcome == "delivered" else "failed", "http_status": status}

    return retry_write(organisation_engine(engine, actor.organisation_id), record)

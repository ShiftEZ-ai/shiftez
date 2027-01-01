"""Tenant-scoped outbound webhook configuration and delivery primitives."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import time

import httpx
from sqlalchemy import func, select, tuple_

from apps.api import models as m, oidc
from apps.api.data_crypto import decrypt_secret
from apps.api.errors import require
from apps.api.services.common import expected

DELIVERY_TIMEOUT = 8.0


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


def scope(model, actor):
    return (model.organisation_id == actor.organisation_id, model.department_id == actor.department_id)


def active_endpoint(db, actor, endpoint_id):
    endpoint = db.scalar(select(m.WebhookEndpoint).where(*scope(m.WebhookEndpoint, actor),
                                                        m.WebhookEndpoint.id == endpoint_id))
    require(endpoint is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    require(endpoint.state == "active", "WEBHOOK_DISABLED", "Webhook endpoint is disabled", 409)
    return endpoint


def subscription_view(row):
    return {"id": row.id, "endpoint_id": row.endpoint_id, "event_type": row.event_type,
            "catalog_version": row.catalog_version, "state": row.state, "revision": row.revision}


def subscribe(db, actor, endpoint_id, value, correlation_id="", *, expected_revision=None):
    endpoint = active_endpoint(db, actor, endpoint_id)
    catalog = db.scalar(select(m.PublicEventCatalog).where(
        m.PublicEventCatalog.event_type == value.event_type, m.PublicEventCatalog.version == value.catalog_version,
        m.PublicEventCatalog.status == "active"))
    require(catalog is not None, "EVENT_NOT_PUBLIC", "Event type is not in the public event catalog", 422)
    row = db.scalar(select(m.WebhookSubscription).where(m.WebhookSubscription.endpoint_id == endpoint.id,
        *scope(m.WebhookSubscription, actor),
        m.WebhookSubscription.event_type == value.event_type))
    if row is None:
        require(expected_revision in (None, 0), "STALE_REVISION", "Reload the subscriptions", 409)
        row = m.WebhookSubscription(organisation_id=actor.organisation_id, department_id=actor.department_id,
                                   endpoint_id=endpoint.id, event_type=value.event_type, catalog_version=value.catalog_version)
        db.add(row)
    else:
        if expected_revision is not None:
            expected(row, expected_revision)
        if row.state != "active" or row.catalog_version != value.catalog_version:
            # This row identifies the current subscription period. Audit retains earlier periods.
            row.created_at = m.now()
        row.catalog_version, row.state = value.catalog_version, "active"
        row.revision += 1
    db.flush()
    db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="webhook.subscription.save",
                        target_id=row.id, reason="Webhook subscription changed",
                        detail={"endpoint_id": endpoint.id, "catalog_version": row.catalog_version, "revision": row.revision},
                        correlation_id=correlation_id or m.uid()))
    return subscription_view(row)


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

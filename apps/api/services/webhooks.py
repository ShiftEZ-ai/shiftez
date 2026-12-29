"""Versioned public event webhooks with tenant isolation and SSRF-safe transport."""
from datetime import timedelta
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.errors import require
from apps.api import oidc


PUBLIC_EVENT_CATALOG = {
    "rota.published": 1,
    "rota.changed": 1,
    "event.created": 1,
    "event.cancelled": 1,
}
MAX_ATTEMPTS = 8
DELIVERY_TIMEOUT = 10.0
RETRY_CAP_SECONDS = 3600


def validate_url(url: str) -> str:
    """Accept only HTTPS DNS names whose every current address is globally public."""
    parsed = oidc._parse_public_endpoint(url, hostname_only=True)
    oidc._resolve_public(parsed)
    return url


def _secret(endpoint, settings, *, previous=False):
    value = endpoint.previous_secret_ciphertext if previous else endpoint.secret_ciphertext
    if not value:
        return None
    return decrypt_secret(value, f"webhook:{endpoint.id}:{'previous' if previous else 'current'}", settings)


def sign_payload(secret: str, timestamp: int | str, payload: bytes | str) -> str:
    body = payload if isinstance(payload, bytes) else payload.encode()
    digest = hmac.new(secret.encode(), str(timestamp).encode() + b"." + body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_signature(secret: str, timestamp: int | str, payload: bytes | str, signature: str,
                     previous_secret: str | None = None, *, now: int | None = None, max_age: int = 300) -> bool:
    try:
        stamp = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs((int(time.time()) if now is None else now) - stamp) > max_age:
        return False
    candidates = [secret, previous_secret] if previous_secret else [secret]
    return any(hmac.compare_digest(sign_payload(value, stamp, payload), signature) for value in candidates)


def endpoint_view(row, *, secret=None):
    result = {"id": row.id, "name": row.name, "url": row.url, "active": row.active, "revision": row.revision,
              "created_at": row.created_at}
    if secret is not None:
        result["secret"] = secret
    return result


def subscription_view(row):
    return {"id": row.id, "endpoint_id": row.endpoint_id, "event_type": row.event_type,
            "event_version": row.event_version, "active": row.active, "revision": row.revision,
            "created_at": row.created_at}


def create_endpoint(db, actor, value, settings):
    validate_url(value.url)
    secret = value.secret or secrets.token_urlsafe(32)
    row = m.WebhookEndpoint(organisation_id=actor.organisation_id, department_id=actor.department_id,
        name=value.name, url=value.url, secret_ciphertext=encrypt_secret(secret, f"webhook:new:{actor.organisation_id}", settings))
    db.add(row)
    db.flush()
    # Re-encrypt with the stable row context once the generated id exists.
    row.secret_ciphertext = encrypt_secret(secret, f"webhook:{row.id}:current", settings)
    db.flush()
    return endpoint_view(row, secret=secret)


def rotate_endpoint(db, actor, endpoint_id, settings, secret=None):
    row = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.organisation_id == actor.organisation_id, m.WebhookEndpoint.department_id == actor.department_id))
    require(row is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    secret = secret or secrets.token_urlsafe(32)
    row.previous_secret_ciphertext = row.secret_ciphertext
    row.previous_secret_expires_at = m.now() + timedelta(days=7)
    row.secret_ciphertext = encrypt_secret(secret, f"webhook:{row.id}:current", settings)
    row.revision += 1
    return endpoint_view(row, secret=secret)


def list_endpoints(db, actor):
    return {"endpoints": [endpoint_view(row) for row in db.scalars(select(m.WebhookEndpoint).where(
        m.WebhookEndpoint.organisation_id == actor.organisation_id, m.WebhookEndpoint.department_id == actor.department_id).order_by(m.WebhookEndpoint.created_at))]}


def delete_endpoint(db, actor, endpoint_id):
    row = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == endpoint_id,
        m.WebhookEndpoint.organisation_id == actor.organisation_id, m.WebhookEndpoint.department_id == actor.department_id))
    require(row is not None, "NOT_FOUND", "Webhook endpoint not found", 404)
    row.active = False
    row.revision += 1
    return endpoint_view(row)


def create_subscription(db, actor, value):
    require(value.event_type in PUBLIC_EVENT_CATALOG, "INVALID_EVENT_TYPE", "Unknown public event type", 422)
    require(value.event_version == PUBLIC_EVENT_CATALOG[value.event_type], "INVALID_EVENT_VERSION", "Unsupported public event version", 422)
    endpoint = db.scalar(select(m.WebhookEndpoint).where(m.WebhookEndpoint.id == value.endpoint_id,
        m.WebhookEndpoint.organisation_id == actor.organisation_id, m.WebhookEndpoint.department_id == actor.department_id))
    require(endpoint is not None and endpoint.active, "NOT_FOUND", "Webhook endpoint not found", 404)
    row = m.WebhookSubscription(organisation_id=actor.organisation_id, department_id=actor.department_id,
        endpoint_id=endpoint.id, event_type=value.event_type, event_version=value.event_version)
    db.add(row)
    db.flush()
    return subscription_view(row)


def list_subscriptions(db, actor):
    return {"subscriptions": [subscription_view(row) for row in db.scalars(select(m.WebhookSubscription).where(
        m.WebhookSubscription.organisation_id == actor.organisation_id, m.WebhookSubscription.department_id == actor.department_id).order_by(m.WebhookSubscription.created_at))]}


def delete_subscription(db, actor, subscription_id):
    row = db.scalar(select(m.WebhookSubscription).where(m.WebhookSubscription.id == subscription_id,
        m.WebhookSubscription.organisation_id == actor.organisation_id, m.WebhookSubscription.department_id == actor.department_id))
    require(row is not None, "NOT_FOUND", "Webhook subscription not found", 404)
    row.active = False
    row.revision += 1
    return subscription_view(row)


def enqueue_for_event(db, event):
    """Fan out only catalogued public events. The subscription/event unique key is the dedupe boundary."""
    event_type = {"publication": "rota.published", "event": "event.created"}.get(event.kind)
    if not event_type or event_type not in PUBLIC_EVENT_CATALOG:
        return 0
    version = PUBLIC_EVENT_CATALOG[event_type]
    subscriptions = list(db.scalars(select(m.WebhookSubscription).where(
        m.WebhookSubscription.organisation_id == db.get(m.Department, event.department_id).organisation_id,
        m.WebhookSubscription.department_id == event.department_id,
        m.WebhookSubscription.event_type == event_type,
        m.WebhookSubscription.event_version == version,
        m.WebhookSubscription.active.is_(True))))
    created = 0
    for sub in subscriptions:
        payload = {"id": event.event_key, "type": event_type, "version": version,
                   "occurred_at": m.now().isoformat(), "data": {"source_id": event.id}}
        row = m.WebhookDelivery(organisation_id=sub.organisation_id, department_id=sub.department_id,
            endpoint_id=sub.endpoint_id, subscription_id=sub.id, event_id=event.event_key,
            event_type=event_type, event_version=version, payload=payload)
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
        except IntegrityError:
            continue
        created += 1
    return created


def _post(endpoint, delivery, settings):
    validate_url(endpoint.url)
    parsed = oidc._parse_public_endpoint(endpoint.url, hostname_only=True)
    addresses = oidc._resolve_public(parsed)
    body = json.dumps(delivery.payload, separators=(",", ":"), sort_keys=True).encode()
    timestamp = int(time.time())
    headers = {"Content-Type": "application/json", "User-Agent": "ShiftEZ-Webhooks/1", "X-ShiftEZ-Timestamp": str(timestamp),
               "X-ShiftEZ-Signature": sign_payload(_secret(endpoint, settings), timestamp, body),
               "Idempotency-Key": delivery.id}
    target = httpx.URL(endpoint.url)
    with httpx.Client(follow_redirects=False, trust_env=False, timeout=DELIVERY_TIMEOUT) as client:
        for address in addresses:
            try:
                response = client.post(target.copy_with(host=address), content=body,
                    headers={**headers, "Host": target.netloc.decode("ascii")},
                    extensions={"sni_hostname": parsed.hostname})
            except (httpx.ConnectError, httpx.ConnectTimeout):
                continue
            require(200 <= response.status_code < 300, "WEBHOOK_HTTP_ERROR", "Webhook endpoint returned an error", 502)
            return response.status_code
    raise httpx.ConnectError("Webhook endpoint unavailable")


def deliver_one(db, delivery, settings):
    endpoint = db.get(m.WebhookEndpoint, delivery.endpoint_id)
    if endpoint is None or not endpoint.active:
        delivery.state, delivery.last_error = "dead", "ENDPOINT_INACTIVE"
        return False
    attempt = delivery.attempts + 1
    try:
        status = _post(endpoint, delivery, settings)
    except Exception as exc:
        delivery.attempts = attempt
        delivery.last_error = type(exc).__name__
        delivery.state = "dead" if attempt >= MAX_ATTEMPTS else "retry"
        delivery.next_attempt_at = m.now() + timedelta(seconds=min(RETRY_CAP_SECONDS, 2 ** min(attempt, 10)))
        db.add(m.WebhookDeliveryAttempt(organisation_id=delivery.organisation_id, department_id=delivery.department_id,
            delivery_id=delivery.id, attempt=attempt, completed_at=m.now(), status="failed", error_code=type(exc).__name__))
        return False
    delivery.attempts, delivery.state, delivery.last_error = attempt, "succeeded", None
    db.add(m.WebhookDeliveryAttempt(organisation_id=delivery.organisation_id, department_id=delivery.department_id,
        delivery_id=delivery.id, attempt=attempt, completed_at=m.now(), status="succeeded", status_code=status))
    return True


def replay(db, actor, delivery_id):
    row = db.scalar(select(m.WebhookDelivery).where(m.WebhookDelivery.id == delivery_id,
        m.WebhookDelivery.organisation_id == actor.organisation_id, m.WebhookDelivery.department_id == actor.department_id))
    require(row is not None, "NOT_FOUND", "Webhook delivery not found", 404)
    row.state, row.next_attempt_at, row.last_error = "queued", m.now(), None
    row.revision += 1
    return {"id": row.id, "state": row.state}


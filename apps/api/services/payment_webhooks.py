"""Authenticated, idempotent payment event intake.

The endpoint stores the evidence first, then asks the provider for authoritative state before
touching a local payment. It never treats an unsigned callback body as a payment instruction.
"""
import hashlib
import hmac
import re
from datetime import UTC

from sqlalchemy import select

from apps.api import models as m
from apps.api.data_crypto import decrypt_secret
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem, require

from . import checkouts, invoices
from .payment_providers import PROVIDERS, AuthoritativeStatus

PAYMENT_CONTEXT = 'payment-provider'
EVENT_ID = re.compile(r'^[A-Za-z0-9_.:-]{1,160}$')
PAID = frozenset({'paid', 'captured', 'succeeded', 'authorized'})
REFUNDED = frozenset({'refunded', 'partially_refunded', 'refund'})
FAILED = frozenset({'failed', 'canceled', 'cancelled', 'expired', 'voided'})
TERMINAL = frozenset({'applied', 'ignored'})


def _header(headers, *names):
    for name in names:
        value = headers.get(name)
        if value:
            return value.strip()
    return ''


def _verify(raw, headers, secret):
    """Accept Moyasar's configured token and common HMAC-SHA256 delivery forms."""
    if not secret:
        return 'unconfigured'
    token = _header(headers, 'x-moyasar-token', 'x-moyasar-webhook-token', 'x-webhook-token')
    authorization = _header(headers, 'authorization')
    if authorization.lower().startswith('bearer '):
        token = token or authorization[7:].strip()
    if token and hmac.compare_digest(token, secret):
        return 'valid'
    signature = _header(headers, 'x-moyasar-signature', 'x-webhook-signature', 'x-signature')
    signature = signature.removeprefix('sha256=')
    expected = hmac.new(secret.encode('utf-8'), raw, hashlib.sha256).hexdigest()
    return 'valid' if signature and hmac.compare_digest(signature, expected) else 'invalid'


def _payload_parts(payload):
    body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
    event_id = payload.get('event_id') or payload.get('eventId') or payload.get('id')
    if not isinstance(event_id, str) and isinstance(body, dict):
        event_id = body.get('id')
    event_type = payload.get('event') or payload.get('event_type') or payload.get('type') or ''
    if not isinstance(event_type, str) and isinstance(body, dict):
        event_type = body.get('status') or ''
    return body, event_id, event_type


def _secret(row, settings):
    # Webhook delivery has its own credential boundary. The hosted checkout key is
    # never a valid fallback because it cannot identify a webhook configuration.
    ciphertext = row.webhook_secret_ciphertext
    if not ciphertext:
        return None
    try:
        return decrypt_secret(ciphertext, PAYMENT_CONTEXT + ':webhook', settings)
    except RuntimeError:
        raise Problem(503, 'PAYMENT_WEBHOOK_SECRET', 'The payment webhook secret cannot be read on this server') from None


def _received_at(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _owning_organisation(db, organisation_id, state: AuthoritativeStatus):
    """Resolve provider ownership from fetched state and local tenant records.

    A callback path is only a routing hint. A payment can cross that path after a
    provider misroute, so an absent or conflicting authoritative owner refuses the
    money transition instead of crediting the URL tenant.
    """
    candidates = []
    if state.organisation_id:
        candidates.append(state.organisation_id)
    references = tuple(reference for reference in (state.checkout_reference, state.reference) if reference)
    for reference in references:
        candidates.extend(db.scalars(select(m.BillingCheckout.organisation_id).where(
            m.BillingCheckout.provider == 'moyasar', m.BillingCheckout.reference == reference)).all())
    if state.reference:
        candidates.extend(db.scalars(select(m.BillingPayment.organisation_id).where(
            m.BillingPayment.source == 'moyasar', m.BillingPayment.reference == state.reference)).all())
    owners = {str(candidate) for candidate in candidates if candidate}
    require(owners, 'PAYMENT_WEBHOOK_TENANT',
            'The provider payment is not associated with an organisation', 409)
    require(owners == {organisation_id}, 'PAYMENT_WEBHOOK_TENANT',
            'The provider payment belongs to another organisation', 403)


def _refund_reference(payment_reference, cumulative_minor):
    """Return a bounded identity for one cumulative provider refund state."""
    prefix = _refund_prefix(payment_reference)
    reference = f'{prefix}{cumulative_minor}'
    return reference


def _refund_prefix(payment_reference):
    prefix = f'{payment_reference}:refund:'
    if len(f'{prefix}0') <= 120:
        return prefix
    digest = hashlib.sha256(payment_reference.encode('utf-8')).hexdigest()
    return f'moyasar_refund:{digest}:'


def _refunded_total(db, organisation_id, payment_reference):
    """Sum refund deltas already recorded for this payment's cumulative states."""
    prefix = _refund_prefix(payment_reference)
    rows = db.execute(select(m.BillingPayment.amount_minor, m.BillingPayment.reference).where(
        m.BillingPayment.organisation_id == organisation_id,
        m.BillingPayment.source == 'moyasar_refund')).all()
    return sum(-amount for amount, reference in rows if isinstance(amount, int) and amount < 0
               and isinstance(reference, str) and reference.startswith(prefix))


def _apply_payment(db, organisation_id, state: AuthoritativeStatus, event):
    if state.currency:
        rows = invoices._invoices(db, organisation_id)
        expected = rows[-1].currency if rows else None
        require(expected is None or state.currency == expected, 'PAYMENT_CURRENCY',
                'The provider reported another currency', 409)
    status = state.status.casefold()
    if status in PAID:
        require(isinstance(state.amount_minor, int) and state.amount_minor > 0,
                'PAYMENT_AMOUNT', 'The provider reported an invalid captured amount', 409)
        amount = state.amount_minor
        source, reference = 'moyasar', state.reference
    elif status in REFUNDED:
        require(isinstance(state.amount_minor, int) and state.amount_minor > 0,
                'PAYMENT_AMOUNT', 'The provider reported an invalid payment amount', 409)
        cumulative = state.refunded_minor
        if cumulative is None and state.refund_reference:
            # Keep hand-written adapters compatible while the Moyasar adapter always
            # supplies the documented cumulative `refunded` field.
            cumulative = state.amount_minor
        require(isinstance(cumulative, int) and 0 < cumulative <= state.amount_minor,
                'PAYMENT_AMOUNT', 'The provider reported an invalid cumulative refund', 409)
        # Serialize cumulative refund reads on the captured payment. The lock in
        # invoices.add_payment() happens after the delta has already been read.
        captured = db.scalar(select(m.BillingPayment).where(
            m.BillingPayment.organisation_id == organisation_id,
            m.BillingPayment.source == 'moyasar',
            m.BillingPayment.reference == state.reference,
            m.BillingPayment.amount_minor > 0).with_for_update())
        require(captured is not None, 'PAYMENT_REFUND_ORDER',
                'The captured payment has not been recorded yet; retry the refund', 409)
        already_refunded = _refunded_total(db, organisation_id, state.reference)
        delta = cumulative - already_refunded
        if delta <= 0:
            return False
        amount = -delta
        source = 'moyasar_refund'
        reference = _refund_reference(state.reference, cumulative)
    else:
        return False
    if not amount:
        return False
    _, new = invoices.add_payment(db, organisation_id, source, reference, amount,
                                  _received_at(m.now()).date())
    return new


def process_event(db, event, settings, *, adapter=None):
    """Reconcile one stored event. Safe to call repeatedly after a worker retry."""
    if event.processing_status in TERMINAL:
        return event.processing_status
    event.processing_status = 'processing'
    row = db.scalar(select(m.PaymentProviderSettings))
    if adapter is None:
        key = checkouts._key(row, settings)
        adapter = PROVIDERS[event.provider](key)
    try:
        state = adapter.authoritative_status(event.payload)
        _owning_organisation(db, event.organisation_id, state)
        event.customer_id = state.customer_id
        event.subscription_id = state.subscription_id
        event.processing_status = 'applied' if _apply_payment(db, event.organisation_id, state, event) else 'ignored'
        event.processing_error = None
    except Problem as exc:
        # Provider outages and malformed remote state stay retryable evidence. No local money
        # transition survives this transaction when reconciliation fails.
        event.processing_status = 'failed'
        event.processing_error = exc.code
    event.processed_at = m.now()
    return event.processing_status


def enabled(engine, organisation_id):
    """Return whether this tenant has the Moyasar webhook boundary enabled."""
    try:
        with transaction(engine) as db:
            bind_organisation(db, str(organisation_id))
            provider = db.scalar(select(m.PaymentProviderSettings))
            return provider is not None and provider.provider == 'moyasar'
    except (ValueError, RuntimeError):
        # Invalid path values and an unavailable tenant context are both closed to
        # the caller. The request handler authenticates before exposing any 503.
        return False


def receive(engine, organisation_id, raw, headers, settings):
    """Persist and process one request, returning ``duplicate`` or ``accepted``."""
    organisation_id = str(organisation_id)
    rejection = None
    with transaction(engine, write=True) as db:
        bind_organisation(db, organisation_id)
        provider = db.scalar(select(m.PaymentProviderSettings))
        require(provider is not None and provider.provider == 'moyasar', 'PAYMENT_WEBHOOK_OFF',
                'Moyasar payment webhooks are not configured', 503)
        try:
            import json
            payload = json.loads(raw)
        except (TypeError, ValueError):
            raise Problem(400, 'PAYMENT_WEBHOOK_BODY', 'Webhook body must be a JSON object') from None
        require(isinstance(payload, dict), 'PAYMENT_WEBHOOK_BODY', 'Webhook body must be a JSON object', 400)
        _body, event_id, event_type = _payload_parts(payload)
        declared_organisation = payload.get('organisation_id') or payload.get('organisationId')
        if isinstance(_body, dict):
            declared_organisation = declared_organisation or _body.get('organisation_id') or _body.get('organisationId')
        require(declared_organisation in (None, organisation_id), 'PAYMENT_WEBHOOK_TENANT',
                'Webhook event belongs to another organisation', 403)
        require(isinstance(event_id, str) and EVENT_ID.fullmatch(event_id), 'PAYMENT_WEBHOOK_ID',
                'Webhook event identity is missing or invalid', 400)
        require(isinstance(event_type, str) and len(event_type) <= 80, 'PAYMENT_WEBHOOK_TYPE',
                'Webhook event type is invalid', 400)
        signature = _verify(raw, headers, _secret(provider, settings))
        digest = hashlib.sha256(raw).hexdigest()
        existing = db.scalar(select(m.PaymentWebhookEvent).where(
            m.PaymentWebhookEvent.organisation_id == organisation_id,
            m.PaymentWebhookEvent.provider == 'moyasar',
            m.PaymentWebhookEvent.provider_event_id == event_id).with_for_update())
        if existing is not None:
            require(existing.payload_hash == digest, 'PAYMENT_WEBHOOK_REPLAY',
                    'The provider event identity was already used with different evidence', 409)
            require(signature == 'valid', 'PAYMENT_WEBHOOK_SIGNATURE',
                    'The webhook signature is invalid', 401)
            if existing.processing_status in TERMINAL:
                return 'duplicate'
            # A corrected webhook secret or a provider retry can recover the same
            # durable evidence. Only terminal successes stay idempotently untouched.
            existing.signature_result = 'valid'
            existing.processing_status = 'received'
            status = process_event(db, existing, settings)
            return 'retry' if status == 'failed' else 'duplicate'
        event = m.PaymentWebhookEvent(organisation_id=organisation_id, provider='moyasar',
            provider_event_id=event_id, event_type=event_type, payload_hash=digest, payload=payload,
            signature_result=signature, processing_status='received')
        db.add(event)
        db.flush()
        if signature != 'valid':
            event.processing_status, event.processed_at = 'rejected', m.now()
            db.flush()
            rejection = signature
        else:
            status = process_event(db, event, settings)
            result = 'retry' if status == 'failed' else 'accepted'
    if rejection == 'unconfigured':
        raise Problem(503, 'PAYMENT_WEBHOOK_SECRET', 'The payment webhook secret is not configured')
    if rejection is not None:
        raise Problem(401, 'PAYMENT_WEBHOOK_SIGNATURE', 'The webhook signature is invalid')
    return result

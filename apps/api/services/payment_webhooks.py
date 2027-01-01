"""Moyasar payment events. The shared token authenticates a lookup, never a money instruction.

https://docs.moyasar.com/docs/api/other/webhooks/webhook-reference
"""
import hmac
import json
from types import SimpleNamespace

from sqlalchemy import func, select
from sqlalchemy.orm import undefer

from apps.api import models as m
from apps.api.data_crypto import decrypt_secret
from apps.api.db import bind_organisation, retry_write
from apps.api.errors import Problem, require
from apps.api.request_context import RequestContext, get_request_context, reset_request_context, set_request_context
from scripts.system_command import maintenance_identity

from . import billing, checkouts, invoices
from .audit_log import record_event
from .departments import is_test_deployment
from .payment_providers import Moyasar
from .platform_organisations import PAYMENT, _first_department as first_department

PROVIDER = 'moyasar'
REFUND = PROVIDER + '_refund'
TERMINAL = ('applied', 'ignored')
EVENTS = ('payment_paid', 'payment_captured', 'payment_refunded', 'payment_failed',
          'payment_voided', 'payment_authorized', 'payment_verified')


def _provider(db, settings):
    # Keep real deployments closed until regional merchant routing is available.
    require(settings.environment == 'test' and is_test_deployment(settings), 'NOT_FOUND', 'Not found', 404)
    row = db.scalar(select(m.PaymentProviderSettings).options(undefer('*')).with_for_update(read=True))
    require(row is not None and row.enabled and row.provider == PROVIDER and not row.live and row.webhook_secret_ciphertext,
            'NOT_FOUND', 'Not found', 404)
    return row


def _unique_object(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError
    return obj


def _check_owner(data, organisation_id):
    metadata = data.get('metadata')
    require((metadata is None or isinstance(metadata, dict))
            and all(source.get(key, organisation_id) == organisation_id for source in (data, metadata or {})
                    for key in ('organisation_id', 'organisationId')),
            'PAYMENT_WEBHOOK_TENANT', 'The payment belongs to another organisation', 403)


def _evidence(raw, secret, live, organisation_id):
    try:
        body = json.loads(raw, object_pairs_hook=_unique_object)
    except (ValueError, RecursionError):
        raise Problem(400, 'PAYMENT_WEBHOOK_BODY', 'Invalid webhook body') from None
    token = body.get('secret_token') if isinstance(body, dict) else None
    require(isinstance(token, str) and token.isascii() and bool(secret) and hmac.compare_digest(token, secret),
            'PAYMENT_WEBHOOK_TOKEN', 'Invalid delivery token', 401)
    data = body.get('data')
    require(body.get('live') is live and body.get('type') in EVENTS and isinstance(data, dict)
            and data.get('live', live) is live and all(isinstance(value, str) and Moyasar.REFERENCE.fullmatch(value)
                    for value in (body.get('id'), data.get('id'), data.get('invoice_id'))),
            'PAYMENT_WEBHOOK_BODY', 'Invalid payment event', 400)
    _check_owner(body, organisation_id)
    _check_owner(data, organisation_id)
    return dict(provider_event_id=body['id'], event_type=body['type'], payment_reference=data['id'],
                checkout_reference=data['invoice_id'])


def _store(db, settings, organisation_id, raw):
    bind_organisation(db, organisation_id)
    provider = _provider(db, settings)
    try:
        secret = decrypt_secret(provider.webhook_secret_ciphertext, checkouts.WEBHOOK_CONTEXT, settings)
    except RuntimeError:
        raise Problem(503, 'PAYMENT_WEBHOOK_SECRET', 'The delivery credential cannot be read') from None
    evidence = _evidence(raw, secret, provider.live, organisation_id)
    # Lock the tenant even when no matching event exists yet. Different organisations can ingest independently.
    require(db.get(m.Organisation, organisation_id, with_for_update=True) is not None, 'NOT_FOUND', 'Not found', 404)
    event = db.scalar(select(m.PaymentWebhookEvent).filter_by(organisation_id=organisation_id, provider=PROVIDER,
                      provider_event_id=evidence['provider_event_id']).with_for_update())
    if event is None:
        event = m.PaymentWebhookEvent(organisation_id=organisation_id, provider=PROVIDER, **evidence)
        db.add(event)
        db.flush()
    else:
        require(all(getattr(event, key) == value for key, value in evidence.items()),
                'PAYMENT_WEBHOOK_REPLAY', 'Conflicting payment event', 409)
    return provider, event


def _audit(db, event, refund):
    department = first_department(db, event.organisation_id)
    identity = maintenance_identity(db, m, select)
    require(department is not None and identity.disabled, 'PAYMENT_AUDIT', 'Payment audit unavailable', 409)
    actor = SimpleNamespace(identity_id=identity.id, department_id=department.id, organisation_id=event.organisation_id)
    context = get_request_context()
    token = set_request_context(RequestContext(context.request_id, context.request_id, context.ip_address)) if context else None
    try:
        record_event(db, actor, PAYMENT, reason='Online refund' if refund else 'Online payment',
                     target_id=event.organisation_id, detail={'provider': event.provider}, correlation_id=event.id)
    finally:
        if token is not None:
            reset_request_context(token)


def _amounts(state, page):
    amount, captured, refunded = (state.get(key) for key in ('amount', 'captured', 'refunded'))
    status = state.get('status')
    require(isinstance(status, str) and (status in Moyasar.PAID or status == 'refunded'),
            'PAYMENT_STATUS', 'Provider has not confirmed settlement', 409)
    require(all(type(value) is int for value in (amount, captured, refunded))
            and 0 < amount == page.amount_minor and 0 <= captured <= amount
            and 0 <= refunded <= (captured or amount)
            and (status != 'captured' or captured > 0)
            and (status != 'paid' or captured in (0, amount))
            and (status == 'refunded') == (refunded > 0),
            'PAYMENT_AMOUNT', 'Inconsistent payment amounts', 409)
    # A direct sale reports captured=0. A manual capture may be less than the authorization.
    return captured or amount, refunded


def _refund_prefix(reference):
    return f'{reference}:refund:'


def _refunded_total(db, organisation_id, reference):
    # SQLite LIKE folds ASCII case even with escaped wildcards. Compare the complete prefix literally.
    prefix = _refund_prefix(reference)
    total = db.scalar(select(func.coalesce(func.sum(m.BillingPayment.amount_minor), 0)).where(
        m.BillingPayment.organisation_id == organisation_id, m.BillingPayment.source == REFUND,
        func.substr(m.BillingPayment.reference, 1, len(prefix)) == prefix))
    return -int(total)


def _refund_delta(db, organisation_id, reference, gross, cumulative):
    captured = db.scalar(select(m.BillingPayment).filter_by(organisation_id=organisation_id, source=PROVIDER,
                                                           reference=reference).with_for_update())
    require(captured is not None, 'PAYMENT_REFUND_ORDER', 'Capture has not been recorded yet', 409)
    require(cumulative <= captured.amount_minor == gross, 'PAYMENT_AMOUNT', 'Refund does not match capture', 409)
    previous = _refunded_total(db, organisation_id, reference)
    return max(0, cumulative - previous), f'{_refund_prefix(reference)}{cumulative}'


def _confirm_page(invoice, page, state, settings):
    payments = invoice.get('payments')
    matches = [p for p in payments if isinstance(p, dict) and p.get('id') == state['id']] if isinstance(payments, list) else []
    require(invoice.get('id') == page.reference and invoice.get('url') == page.url
            and type(invoice.get('amount')) is int and invoice['amount'] == page.amount_minor
            and invoice.get('callback_url') == checkouts.notice_url(settings, page.organisation_id, page.token)
            and len(matches) == 1 and all(matches[0].get(key) == state.get(key) for key in ('status', 'amount', 'currency', 'captured')),
            'PAYMENT_CHECKOUT', 'Provider did not confirm the original checkout', 409)


def _apply(db, event, provider, lookup, settings):
    state, invoice = lookup
    tenant, reference = event.organisation_id, event.payment_reference
    _check_owner(state, tenant)
    _check_owner(invoice, tenant)
    require(state.get('id') == reference and state.get('invoice_id') == event.checkout_reference
            and all(data.get('live', provider.live) is provider.live for data in (state, invoice)),
            'PAYMENT_REFERENCE', 'Provider payment does not match delivery', 409)
    subscription = billing._subscription(db, tenant, lock=True)
    pages = db.scalars(select(m.BillingCheckout).filter_by(organisation_id=tenant, provider=event.provider,
                       live=provider.live, reference=event.checkout_reference).limit(2).with_for_update()).all()
    require(len(pages) == 1 and subscription is not None, 'PAYMENT_CHECKOUT', 'No unique matching checkout', 409)
    page = pages[0]
    # A second merchant can have the same mode. Require the original hosted page and its private callback.
    _confirm_page(invoice, page, state, settings)
    require(state.get('currency') == invoice.get('currency') == page.currency == subscription.terms['currency'],
            'PAYMENT_CURRENCY', 'Inconsistent payment currency', 409)
    status = state.get('status')
    if status in ('failed', 'voided', 'authorized', 'verified') and event.event_type == f'payment_{status}':
        return False
    require(event.event_type != 'payment_refunded' or status == 'refunded',
            'PAYMENT_STATUS', 'Provider has not confirmed the refund', 409)
    gross, cumulative = _amounts(state, page)
    amount, source = gross, PROVIDER
    if cumulative:
        delta, reference = _refund_delta(db, tenant, reference, gross, cumulative)
        if not delta:
            return False
        amount, source = -delta, REFUND
    payment, new = invoices.add_payment(db, tenant, source, reference, amount, invoices._day(db.get(m.Organisation, tenant)))
    require(payment.amount_minor == amount, 'PAYMENT_AMOUNT', 'Conflicting recorded amount', 409)
    if invoice.get('status') in ('paid', 'refunded'):
        page.closed = True
    if new:
        _audit(db, event, amount < 0)
    return new


def _finish(db, settings, original, stored, *, state=None, error=None):
    bind_organisation(db, stored.organisation_id)
    event = db.get(m.PaymentWebhookEvent, stored.id, with_for_update=True)
    require(event is not None and event.organisation_id == stored.organisation_id and event.provider == PROVIDER,
            'PAYMENT_WEBHOOK_TENANT', 'Unknown event', 409)
    if event.processing_status in TERMINAL:
        return 'duplicate'
    if error:
        event.processing_status = 'failed'
    else:
        current = _provider(db, settings)
        require(current.id == original.id and current.revision == original.revision
                and current.secret_ciphertext == original.secret_ciphertext
                and current.webhook_secret_ciphertext == original.webhook_secret_ciphertext,
                'PAYMENT_PROVIDER_CHANGED', 'Payment provider changed during lookup', 409)
        event.processing_status = 'applied' if _apply(db, event, current, state, settings) else 'ignored'
    event.processing_error, event.processed_at = error, m.now()
    return 'retry' if error else 'accepted'


def receive(engine, organisation_id, raw, settings):
    require(Moyasar.REFERENCE.fullmatch(organisation_id), 'NOT_FOUND', 'Not found', 404)
    provider, event = retry_write(engine, lambda db: _store(db, settings, organisation_id, raw), serialize=False)
    if event.processing_status in TERMINAL:
        return 'duplicate'
    try:
        # Both initial and repeated delivery reach this point only after the evidence commit.
        state = Moyasar(checkouts._key(provider, settings)).payment(event.payment_reference, event.checkout_reference)
        return retry_write(engine, lambda db: _finish(db, settings, provider, event, state=state))
    except Problem as exc:
        # Roll back the whole application (including audit) before recording a retryable failure.
        code = exc.code
        return retry_write(engine, lambda db: _finish(db, settings, provider, event, error=code))

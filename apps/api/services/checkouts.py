"""Paying the balance on a provider's page, and recording what the provider says was paid.

A person opens the page and types the card there; nothing is ever charged by itself, and no card detail is stored. A
notice only makes the server ask the provider, so a forged, repeated or late one records nothing that was not paid,
and nothing twice.
"""
import base64
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import hmac
import secrets
import time
from typing import Literal
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import undefer

from apps.api import models as m
from apps.api.auth import purpose_key, require_permission
from apps.api.data_crypto import configured_data_key, decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.schema import require_current_schema
from packages.contracts import schemas as s
from .billing import _subscription
from .departments import is_test_deployment
from .invoices import _settings, add_payment, balance
from .payment_providers import PROVIDERS, RECONCILE, Invoice, Page, PageRequest, ProviderProblem, UnconfirmedPayment

SECRET_CONTEXT = 'payment-provider'
PAGE_LIFE = timedelta(hours=24)
MIN_REMAINING = timedelta(minutes=30)
# How long after a page expires the provider is still asked about it.
LATE = timedelta(days=7)


@dataclass(frozen=True)
class Prepared:
    organisation_id: str
    department_id: str
    identity_id: str
    session_id: str
    provider: str
    live: bool
    key: str = field(repr=False)
    token: str = field(repr=False)
    page: PageRequest = field(repr=False)
    expires_at: datetime


def _provider(db, *, lock: Literal['share', 'update'] | None = None, with_key=False):
    query = select(m.PaymentProviderSettings)
    if with_key:  # Read the key and its revision together, even on a read-only reconciliation pass.
        query = query.options(undefer(m.PaymentProviderSettings.secret_ciphertext))
    if lock:
        query = query.with_for_update(read=lock == 'share').execution_options(populate_existing=True)
    return db.scalar(query)


def provider_view(db):
    row = _provider(db)
    return None if row is None else s.PaymentProviderView.model_validate(
        {key: getattr(row, key) for key in s.PaymentProviderView.model_fields}).model_dump(mode='json')


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)  # SQLite keeps no zone


def _key(row, settings):
    try:
        return decrypt_secret(row.secret_ciphertext, SECRET_CONTEXT, settings)
    except RuntimeError:
        raise Problem(409, 'PAYMENT_PROVIDER_KEY', 'The saved provider key cannot be read on this server. '
                      'Ask a Developer to enter it again.') from None


def _usable(row, settings):
    """A test key pays with test money, so it settles nothing outside a test deployment."""
    return row is not None and (row.live or is_test_deployment(settings))


def reconciliation_pending(db, organisation_id):
    """A different key, mode or expiry window cannot resolve an earlier payment."""
    return db.scalar(select(m.BillingCheckout.id).where(
        m.BillingCheckout.organisation_id == organisation_id,
        m.BillingCheckout.reconciliation.is_not(None)).limit(1)) is not None


def open_checkouts(db, organisation_id, provider=None):
    """The pages the saved key can still be asked about: one opened with a test key is unknown to a live one."""
    provider = provider or _provider(db)
    if provider is None:
        return []
    rows = db.scalars(select(m.BillingCheckout).where(m.BillingCheckout.organisation_id == organisation_id,
        m.BillingCheckout.provider == provider.provider, m.BillingCheckout.live.is_(provider.live),
        or_(m.BillingCheckout.reconciliation.is_not(None),
            m.BillingCheckout.closed.is_(False) & (m.BillingCheckout.expires_at > m.now() - LATE))
    ).order_by(m.BillingCheckout.created_at))
    return list(rows)


def save_provider(db, actor, command, settings):
    require_permission(actor, 'billing.plans')
    value, row = s.PaymentProviderInput.model_validate(command.payload), _provider(db, lock='update')
    require((row.revision if row is not None else None) == command.expected_revision, 'STALE_REVISION',
            'Another session changed these settings; reload and try again', 409)
    if value.secret_key:
        require(configured_data_key(settings) is not None, 'INTEGRATION_KEY_MISSING',
                'The server needs ROTA_DATA_KEY before it can store a key', 409)
    require(value.secret_key or row is not None and row.provider == value.provider, 'PAYMENT_PROVIDER_KEY',
            "Enter the provider's secret key", 422)
    live = value.secret_key.startswith('sk_live_') if value.secret_key else row.live
    require(live or not value.enabled or is_test_deployment(settings), 'PAYMENT_PROVIDER_TEST_KEY',
            'A test key takes no real money, so it can be used on a test deployment only. Enter the live key', 422)
    if row is None:
        row = m.PaymentProviderSettings()
        db.add(row)
    else:
        row.revision += 1
    row.provider, row.enabled = value.provider, value.enabled
    if value.secret_key:
        row.secret_ciphertext = encrypt_secret(value.secret_key, SECRET_CONTEXT, settings)
        row.key_hint, row.live = value.secret_key[-4:], live
    db.flush()
    return {'record': provider_view(db)}


def _generation(row, key, organisation_id, settings):
    context = f'{organisation_id}:{row.id}:{row.revision}:{row.provider}:{row.live}:{key}'
    return hmac.digest(purpose_key(settings, b'checkout:v1'), context.encode(), 'sha256')


def _token(generation, nonce):
    # 63 characters including all 32 random bytes. No stable merchant identifier in the callback.
    tag = hmac.digest(generation, nonce.encode(), 'sha256')[:12]
    return f'v1.{nonce}.{base64.urlsafe_b64encode(tag).decode()}'


def _current(token, generation):
    nonce = token.partition('.')[2].partition('.')[0]
    return len(nonce) == 43 and token.isascii() and secrets.compare_digest(token, _token(generation, nonce))


def _notice_path(organisation_id, token):
    return f'/api/billing/notices/{organisation_id}/{token}'


def prepare(db, actor, settings, *, prepared=None) -> Prepared | str:
    """Both sides of the provider call take the same locks as invoice, payment and settings writers."""
    require_permission(actor, 'billing.manage')
    require_current_schema(db)
    organisation_id = actor.organisation_id
    if prepared is not None:
        require((organisation_id, actor.department_id, actor.identity_id, actor.session_id)
                == (prepared.organisation_id, prepared.department_id, prepared.identity_id, prepared.session_id),
                'FORBIDDEN', 'The signed-in session changed; try again', 403)
    subscription = _subscription(db, organisation_id, lock=True)
    row = _provider(db, lock='share', with_key=True)
    require(_usable(row, settings) and row.enabled, 'PAYMENT_PROVIDER_OFF', 'Online payment is not set up', 409)
    require(not reconciliation_pending(db, organisation_id), 'CHECKOUT_RECONCILIATION', RECONCILE, 409)
    owed = balance(db, organisation_id)
    require(subscription is not None and owed > 0, 'NOTHING_TO_PAY', 'Nothing is owed', 409)
    require(owed <= s.SIGNED_BIGINT_MAX, 'CHECKOUT_AMOUNT_LIMIT',
            'This balance is too large for one online payment. Contact billing to arrange a partial payment.', 409)
    currency = db.scalar(select(m.BillingInvoice.currency).where(
        m.BillingInvoice.organisation_id == organisation_id).order_by(
        m.BillingInvoice.agreement.desc(), m.BillingInvoice.period_starts_on.desc()).limit(1))
    require(currency, 'NOTHING_TO_PAY', 'There is no invoice to pay', 409)
    key = _key(row, settings)
    generation = _generation(row, key, organisation_id, settings)
    cutoff = m.now() + MIN_REMAINING
    if prepared is not None:
        require(_current(prepared.token, generation)
                and (prepared.page.amount_minor, prepared.page.currency) == (owed, currency)
                and prepared.expires_at > cutoff,
                'CHECKOUT_CHANGED', 'Payment details changed. Refresh the account and try again', 409)
    pages = open_checkouts(db, organisation_id, row)
    # The subscription and provider locks above may have waited across a migration.
    require_current_schema(db)
    for page in pages:
        if ((page.amount_minor, page.currency) == (owed, currency)
                and _aware(page.expires_at) > cutoff and _current(page.token, generation)):
            return page.url
    if prepared is not None:
        return prepared
    token, expires_at = _token(generation, secrets.token_urlsafe(32)), m.now() + PAGE_LIFE
    back = settings.public_origin + '/#configuration/plan-and-billing'
    seller = _settings(db)
    return Prepared(organisation_id, actor.department_id, actor.identity_id, actor.session_id, row.provider, row.live, key, token,
        PageRequest(owed, currency, f'{seller.name}: balance of {db.get(m.Organisation, organisation_id).name}', back, back,
                    settings.public_origin + _notice_path(organisation_id, token),
                    expires_at.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')), expires_at)


def _check_schema(engine):
    """A fresh check at a provider boundary, releasing the connection before any network call."""
    with transaction(engine) as db:
        require_current_schema(db)


def open_page(engine, prepared) -> Page:
    _check_schema(engine)  # Rate limiting runs in a separate transaction after preparation.
    return PROVIDERS[prepared.provider](prepared.key).open_page(prepared.page)


def keep(db, actor, prepared, page, settings):
    offer = prepare(db, actor, settings, prepared=prepared)
    if isinstance(offer, str):  # Another request already opened a matching page.
        return offer
    db.add(m.BillingCheckout(organisation_id=actor.organisation_id, provider=prepared.provider, live=prepared.live,
        token=prepared.token, reference=page.reference, url=page.url,
        amount_minor=prepared.page.amount_minor, currency=prepared.page.currency,
        expires_at=prepared.expires_at, opened_by=actor.identity_id))
    db.flush()
    require_current_schema(db)
    return page.url


def _audit(db, page):
    """In the name of the person who opened the page. Administrators read it, so it names no amount."""
    department = db.scalar(select(m.Department).where(m.Department.organisation_id == page.organisation_id).order_by(
        m.Department.created_at, m.Department.id).limit(1))
    db.add(m.AuditEvent(department_id=department.id, actor_id=page.opened_by, action='organisation.payment.record',
                        target_id=page.organisation_id, reason=f'Paid online with {s.PAYMENT_PROVIDERS[page.provider]}',
                        detail={'provider': page.provider}, correlation_id=page.id))


def _fingerprints(page, references):
    # Keep only page-specific equality checks, never provider responses or unverified IDs.
    return {sha256(f'{page.id}:{ref}'.encode()).hexdigest() for ref in references if ref is not None}


def _hold(page, *, settlements=(), pending=(), missing_total=False):
    prior = page.reconciliation or {}
    page.reconciliation = {
        'settlements': sorted(set(prior.get('settlements', ())) | _fingerprints(page, settlements)),
        'pending': sorted(set(prior.get('pending', ())) | _fingerprints(page, pending)),
        'unknown': prior.get('unknown', False) or None in settlements,
        'missing_total': prior.get('missing_total', False) or missing_total,
    }
    page.revision += 1


def _resolves(page, opened, outcome):
    # A lookup that started before the latest ambiguity cannot clear it.
    hold = page.reconciliation
    if hold is None:
        return True
    paid = _fingerprints(page, (p.reference for p in outcome.payments))
    # An attempt without an identity needs independent reconciliation. No later ID can match it.
    return (page.revision == opened.revision and not hold['unknown']
            and set(hold['settlements']) <= paid
            and set(hold['pending']) <= paid | _fingerprints(page, outcome.declined)
            and (not hold.get('missing_total') or outcome.paid_in_full))


class _PaymentConflict(Problem):
    """Only a known payment conflict rolls back one page and lets the next one proceed."""


def _record(db, opened, outcome, failure):
    organisation_id = opened.organisation_id
    bind_organisation(db, organisation_id)
    _subscription(db, organisation_id, lock=True)
    page = db.get(m.BillingCheckout, opened.id)
    if failure is not None:
        if isinstance(failure, UnconfirmedPayment):
            _hold(page, settlements=failure.references, pending=failure.pending, missing_total=failure.missing_total)
        else:
            _hold(page)
        return 0, Problem(failure.status, failure.code, RECONCILE)
    settlements = {p.reference for p in outcome.payments}
    if outcome.pending or not _resolves(page, opened, outcome):
        _hold(page, settlements=settlements, pending=outcome.pending)
        return 0, None if outcome.pending else Problem(502, 'CHECKOUT_RECONCILIATION', RECONCILE)

    new = 0
    try:
        # Keep the subscription lock and the hold outside the rollback of this page's payments and audit.
        with db.begin_nested():
            if outcome.payments:
                zone = ZoneInfo(db.get(m.Organisation, organisation_id).timezone)
                today = m.now().astimezone(zone).date()
            for paid in outcome.payments:
                if paid.currency != page.currency:
                    raise _PaymentConflict(409, 'PAYMENT_CURRENCY', RECONCILE)
                payment, created = add_payment(db, organisation_id, page.provider, paid.reference, paid.amount_minor, today)
                if payment.amount_minor != paid.amount_minor:
                    raise _PaymentConflict(502, 'PAYMENT_AMOUNT_MISMATCH', RECONCILE)
                if created:
                    new += 1
                    _audit(db, page)
    except _PaymentConflict as exc:
        _hold(page, settlements=settlements)
        return 0, exc
    if page.reconciliation is not None or outcome.closed:
        page.reconciliation = None
        page.closed = page.closed or outcome.closed
        page.revision += 1
    return new, None


def sync(engine, organisation_id, settings, token=None, until=None):
    """Ask the provider about this organisation's open pages (or the one a notice names) and record what was paid. A page
    the provider does not answer for keeps no other from being asked about; its problem is raised at the end. `until`
    (time.monotonic) leaves the pages not reached by then to the next pass."""
    with transaction(engine) as db:
        require_current_schema(db)
        bind_organisation(db, organisation_id)
        row = _provider(db, with_key=True)
        if not _usable(row, settings):
            return 0
        pages = [page for page in open_checkouts(db, organisation_id, row)
                 if token is None or secrets.compare_digest(page.token, token)]
        if not pages:
            return 0
        name, key = row.provider, _key(row, settings)
        generation = _generation(row, key, organisation_id, settings)
    received, problem = 0, None
    for opened in pages:
        _check_schema(engine)
        if until is not None and time.monotonic() > until:
            break
        invoice = Invoice(opened.reference, opened.url, opened.amount_minor, opened.currency,
                          _notice_path(organisation_id, opened.token), _current(opened.token, generation))
        try:
            outcome, failure = PROVIDERS[name](key).look_up(invoice), None
        except Exception as exc:
            _check_schema(engine)
            if not isinstance(exc, ProviderProblem):
                raise
            # A replacement merchant may not know the old invoice. Its refusal is not payment evidence.
            if not invoice.current_generation and opened.reconciliation is None and not isinstance(exc, UnconfirmedPayment):
                problem = problem or exc
                continue
            outcome, failure = None, exc

        def record(db, page=opened, result=outcome, issue=failure):
            require_current_schema(db)
            recorded = _record(db, page, result, issue)
            # Payments, closures and holds all commit only on the schema they were written for.
            db.flush()
            require_current_schema(db)
            return recorded
        if failure or outcome.payments or outcome.closed or outcome.pending or opened.reconciliation is not None:
            count, error = retry_write(engine, record)
            received += count
            problem = problem or error
        else:
            _check_schema(engine)
    if problem is not None:
        raise problem
    return received


def notice(engine, organisation_id, token, settings):
    """A provider's notice. An unknown address is not found; a page already closed has nothing left to ask."""
    try:
        known = str(uuid.UUID(organisation_id)) == organisation_id
    except ValueError:
        known = False
    require(known, 'NOT_FOUND', 'Not found', 404)
    with transaction(engine) as db:
        require_current_schema(db)
        bind_organisation(db, organisation_id)
        page = db.scalar(select(m.BillingCheckout).where(m.BillingCheckout.organisation_id == organisation_id,
                                                         m.BillingCheckout.token == token))
        require(page is not None, 'NOT_FOUND', 'Not found', 404)
    sync(engine, organisation_id, settings, token)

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

from sqlalchemy import func, or_, select
from sqlalchemy.orm import undefer

from apps.api import models as m
from apps.api.auth import purpose_key, refuse_support_change, require_permission
from apps.api.data_crypto import configured_data_key, decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.rate_limit import enforce
from apps.api.schema import require_current_schema
from packages.contracts import schemas as s
from .billing import _subscription
from .departments import is_test_deployment
from .invoices import _settings, add_payment, balance
from .payment_providers import PROVIDERS, RECONCILE, TIMEOUT, Invoice, Page, PageRequest, ProviderProblem, UnconfirmedPayment

SECRET_CONTEXT = 'payment-provider'
PAGE_LIFE = timedelta(hours=24)
MIN_REMAINING = timedelta(minutes=30)
# Automatic lookups stop after this interval. Explicit requests also check older unclosed pages.
LATE = timedelta(days=7)
CHECKOUTS_PER_HOUR = 20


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
    verified_pages: frozenset[tuple[str, int]]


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
    return row is not None and row.provider in PROVIDERS and (row.live or is_test_deployment(settings))


def reconciliation_pending(db, organisation_id):
    """A different key, mode or expiry window cannot resolve an earlier payment."""
    return db.scalar(select(m.BillingCheckout.id).where(
        m.BillingCheckout.organisation_id == organisation_id,
        m.BillingCheckout.reconciliation.is_not(None)).limit(1)) is not None


def open_checkouts(db, organisation_id, provider=None, *, historical=False):
    """A live key cannot look up a test page. Check current pages and holds before any historical backlog."""
    provider = provider or _provider(db)
    if provider is None:
        return []
    page = m.BillingCheckout
    current = or_(page.reconciliation.is_not(None), page.expires_at > m.now() - LATE)
    query = select(page).where(page.organisation_id == organisation_id, page.provider == provider.provider,
                               page.live.is_(provider.live), or_(page.reconciliation.is_not(None), page.closed.is_(False)))
    if historical:
        # At most one hour's issuance per request. A partial pass cannot confirm checkout eligibility.
        query = query.order_by(current.desc()).limit(CHECKOUTS_PER_HOUR + 1)
    else:
        query = query.where(current)
    return list(db.scalars(query.order_by(page.created_at, page.id)))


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


def _authorise(actor, previous=None):
    require_permission(actor, 'billing.manage')
    refuse_support_change(actor)
    if previous is not None:
        require((actor.organisation_id, actor.department_id, actor.identity_id, actor.session_id)
                == (previous.organisation_id, previous.department_id, previous.identity_id, previous.session_id),
                'FORBIDDEN', 'The signed-in session changed; try again', 403)


def _currency(db, organisation_id):
    return db.scalar(select(m.BillingInvoice.currency).where(
        m.BillingInvoice.organisation_id == organisation_id).order_by(
        m.BillingInvoice.agreement.desc(), m.BillingInvoice.period_starts_on.desc()).limit(1))


@dataclass(frozen=True)
class _Terms:
    subscription: m.OrganisationSubscription | None
    provider: m.PaymentProviderSettings | None
    owed: int
    currency: str | None
    held: bool

    def require_eligible(self, settings):
        require(not self.held, 'CHECKOUT_RECONCILIATION', RECONCILE, 409)
        require(_usable(self.provider, settings) and self.provider.enabled,
                'PAYMENT_PROVIDER_OFF', 'Online payment is not set up', 409)
        require(self.subscription is not None and self.owed > 0, 'NOTHING_TO_PAY', 'Nothing is owed', 409)
        require(self.owed <= s.SIGNED_BIGINT_MAX, 'CHECKOUT_AMOUNT_LIMIT',
                'This balance is too large for one online payment. Contact billing to arrange a partial payment.', 409)
        require(self.currency, 'NOTHING_TO_PAY', 'There is no invoice to pay', 409)


def _locked_terms(db, organisation_id):
    subscription = _subscription(db, organisation_id, lock=True)
    row = _provider(db, lock='share', with_key=True)
    require_current_schema(db)  # Waiting for either lock may have spanned a migration.
    return _Terms(subscription, row, balance(db, organisation_id), _currency(db, organisation_id),
                  reconciliation_pending(db, organisation_id))


@dataclass
class _Confirmation:
    """Only this pass's verified answers, adjusted for its own committed payments and page revisions."""
    generation: bytes = field(repr=False)
    owed: int
    currency: str | None
    pages: dict[str, int] = field(default_factory=dict)
    complete: bool = True


def _outstanding(db, organisation_id, provider):
    # Unheld test pages cannot take real money. A live page hidden by a switch to test still can.
    query = select(m.BillingCheckout.id).where(
        m.BillingCheckout.organisation_id == organisation_id, m.BillingCheckout.closed.is_(False))
    if provider is not None and provider.live:
        query = query.where(m.BillingCheckout.live.is_(True))
    return db.scalar(select(func.count()).select_from(query.limit(CHECKOUTS_PER_HOUR + 1).subquery()))


def _covers_attempts(db, organisation_id, provider, pages):
    return len(pages) <= CHECKOUTS_PER_HOUR and _outstanding(db, organisation_id, provider) == len(pages)


def _status(db, organisation_id, terms, settings, pages, confirmation, key=None):
    if terms.held or not _covers_attempts(db, organisation_id, terms.provider, pages):
        return 'reconciliation_required', None
    if not pages and terms.owed <= 0 and confirmation is None:
        return 'settled', None
    blocked = 'reconciliation_required' if pages else 'unavailable'
    if settings is None or not _usable(terms.provider, settings) or not terms.provider.enabled:
        return blocked, None
    try:
        if terms.owed > 0:
            terms.require_eligible(settings)
        if key is None:
            key = _key(terms.provider, settings)
    except Problem as exc:
        if exc.status != 409:
            raise
        return blocked, None
    if confirmation is not None and (
            not confirmation.complete
            or confirmation.generation != _generation(terms.provider, key, organisation_id, settings)
            or (confirmation.owed, confirmation.currency) != (terms.owed, terms.currency)
            or confirmation.pages != {page.id: page.revision for page in pages}):
        return ('refresh_required' if pages else 'unavailable'), None
    mode = ('live' if terms.provider.live else 'test') if terms.owed > 0 else None
    if pages and confirmation is None:
        return 'refresh_required', mode
    return ('available' if terms.owed > 0 else 'settled'), mode


def _view(db, organisation_id, terms, settings, confirmation=None):
    pages = open_checkouts(db, organisation_id, terms.provider, historical=True) if terms.provider is not None else []
    status, mode = _status(db, organisation_id, terms, settings, pages, confirmation)
    currency = terms.currency or (terms.subscription.terms['currency'] if terms.subscription is not None else None)
    cutoff = m.now() - LATE
    opened = any(p.reconciliation is not None or _aware(p.expires_at) > cutoff for p in pages)
    return {'checkout_status': status, 'pay_online': mode, 'balance_minor': terms.owed,
            'balance_minor_exact': str(terms.owed), 'currency': currency}, opened


def account_state(db, organisation_id, settings, currency):
    terms = _Terms(_subscription(db, organisation_id), _provider(db), balance(db, organisation_id),
                   currency, reconciliation_pending(db, organisation_id))
    view, opened = _view(db, organisation_id, terms, settings)
    return {**view, 'checkout_open': opened}


def prepare(db, actor, settings, *, prepared=None, confirmation=None, previous=None) -> Prepared | str:
    """Both sides of the provider call take the same locks as invoice, payment and settings writers."""
    _authorise(actor, prepared or previous)
    require_current_schema(db)
    organisation_id = actor.organisation_id
    terms = _locked_terms(db, organisation_id)
    row, owed, currency = terms.provider, terms.owed, terms.currency
    terms.require_eligible(settings)
    key = _key(row, settings)
    generation = _generation(row, key, organisation_id, settings)
    pages = open_checkouts(db, organisation_id, row, historical=True)
    status, _ = _status(db, organisation_id, terms, settings, pages, confirmation, key)
    require(status == 'available', 'CHECKOUT_RECONCILIATION', RECONCILE, 409)
    verified = frozenset((page.id, page.revision) for page in pages)
    cutoff = m.now() + MIN_REMAINING
    if prepared is not None:
        require(verified == prepared.verified_pages and _current(prepared.token, generation)
                and (prepared.page.amount_minor, prepared.page.currency) == (owed, currency)
                and prepared.expires_at > cutoff,
                'CHECKOUT_CHANGED', 'Payment details changed. Refresh the account and try again', 409)
        return prepared
    for page in pages:
        if ((page.amount_minor, page.currency) == (owed, currency)
                and _aware(page.expires_at) > cutoff and _current(page.token, generation)):
            return page.url
    token, expires_at = _token(generation, secrets.token_urlsafe(32)), m.now() + PAGE_LIFE
    back = settings.public_origin + '/#configuration/plan-and-billing'
    seller = _settings(db)
    return Prepared(organisation_id, actor.department_id, actor.identity_id, actor.session_id, row.provider, row.live, key, token,
        PageRequest(owed, currency, f'{seller.name}: balance of {db.get(m.Organisation, organisation_id).name}', back, back,
                    settings.public_origin + _notice_path(organisation_id, token),
                    expires_at.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')), expires_at, verified)


def _check_schema(engine):
    """A fresh check at a provider boundary, releasing the connection before any network call."""
    with transaction(engine) as db:
        require_current_schema(db)


def open_page(engine, prepared) -> Page:
    _check_schema(engine)  # Rate limiting runs in a separate transaction after preparation.
    return PROVIDERS[prepared.provider](prepared.key).open_page(prepared.page)


def keep(db, actor, prepared, page, settings, confirmation=None):
    prepare(db, actor, settings, prepared=prepared, confirmation=confirmation)
    db.add(m.BillingCheckout(organisation_id=actor.organisation_id, provider=prepared.provider, live=prepared.live,
        token=prepared.token, reference=page.reference, url=page.url,
        amount_minor=prepared.page.amount_minor, currency=prepared.page.currency,
        expires_at=prepared.expires_at, opened_by=actor.identity_id))
    db.flush()
    require_current_schema(db)
    return page.url


def checkout(engine, actor, settings, authorise):
    """Reconcile before offering a URL. An earlier page can still be paid while its replacement opens."""
    _authorise(actor)
    until = time.monotonic() + TIMEOUT

    def confirm():
        _, confirmation = _sync(engine, actor.organisation_id, settings, explicit=True, paying=True, until=until)
        return confirmation

    proof = confirm()
    prepared = retry_write(engine, lambda db: prepare(db, authorise(db), settings, previous=actor, confirmation=proof))
    if isinstance(prepared, str):
        return prepared
    enforce(engine, "billing-checkout", [actor.organisation_id], CHECKOUTS_PER_HOUR, 3600,
            "Too many payment pages were opened for this organisation; try again later")
    page = open_page(engine, prepared)
    final = confirm() if prepared.verified_pages else None
    return retry_write(engine, lambda db: keep(db, authorise(db), prepared, page, settings, final))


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


@dataclass(frozen=True)
class _Recorded:
    # A revision confirms this exact lookup. A stale answer may still have recorded a payment.
    revision: int | None = None
    received: int = 0
    credited: int = 0
    error: Problem | None = None


def _record(db, opened, outcome, failure):
    organisation_id = opened.organisation_id
    bind_organisation(db, organisation_id)
    _subscription(db, organisation_id, lock=True)
    page = db.get(m.BillingCheckout, opened.id)
    current = page.revision == opened.revision
    if failure is not None:
        if isinstance(failure, UnconfirmedPayment):
            _hold(page, settlements=failure.references, pending=failure.pending, missing_total=failure.missing_total)
        else:
            _hold(page)
        return _Recorded(error=Problem(failure.status, failure.code, RECONCILE))
    settlements = {p.reference for p in outcome.payments}
    if outcome.pending or not _resolves(page, opened, outcome):
        _hold(page, settlements=settlements, pending=outcome.pending)
        return _Recorded(error=None if outcome.pending else Problem(502, 'CHECKOUT_RECONCILIATION', RECONCILE))

    new = credited = 0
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
                    credited += paid.amount_minor
                    _audit(db, page)
    except _PaymentConflict as exc:
        _hold(page, settlements=settlements)
        return _Recorded(error=exc)
    if page.reconciliation is not None or outcome.closed:
        page.reconciliation = None
        page.closed = page.closed or outcome.closed
        page.revision += 1
    return _Recorded(page.revision if current else None, new, credited)


def sync(engine, organisation_id, settings, token=None, until=None):
    received, _ = _sync(engine, organisation_id, settings, token, until)
    return received


def refresh(engine, actor, settings, authorise):
    _authorise(actor)
    received, confirmation = _sync(engine, actor.organisation_id, settings, explicit=True, until=time.monotonic() + TIMEOUT)

    def finish(db):
        current = authorise(db)
        _authorise(current, actor)
        terms = _locked_terms(db, current.organisation_id)
        view, _ = _view(db, current.organisation_id, terms, settings, confirmation)
        return {'received': received, **view}

    return retry_write(engine, finish)


def _sync(engine, organisation_id, settings, token=None, until=None, *, explicit=False, paying=False):
    """Ask the provider about this organisation's open pages (or the one a notice names) and record what was paid. A page
    the provider does not answer for keeps no other from being asked about; its problem is raised at the end. `until`
    (time.monotonic) leaves the pages not reached by then to the next pass."""
    with transaction(engine, snapshot=explicit) as db:
        require_current_schema(db)
        bind_organisation(db, organisation_id)
        if token is not None:
            page = db.scalar(select(m.BillingCheckout).where(m.BillingCheckout.organisation_id == organisation_id,
                                                             m.BillingCheckout.token == token))
            require(page is not None, 'NOT_FOUND', 'Not found', 404)
            if page.closed and page.reconciliation is None:
                return 0, None
        row = _provider(db, with_key=True)
        if not _usable(row, settings) or (explicit and not row.enabled):
            return 0, None
        if token is not None:
            if (page.provider, page.live) != (row.provider, row.live):
                return 0, None
            pages = [page]
        else:
            pages = open_checkouts(db, organisation_id, row, historical=explicit)
        if paying:
            require(not reconciliation_pending(db, organisation_id) and _covers_attempts(db, organisation_id, row, pages),
                    'CHECKOUT_RECONCILIATION', RECONCILE, 409)
        if not pages:
            return 0, None
        try:
            name, key = row.provider, _key(row, settings)
        except Problem as exc:
            if explicit and exc.code == 'PAYMENT_PROVIDER_KEY':
                return 0, None  # The locked read reports the unavailable key or outstanding attempt.
            raise
        generation = _generation(row, key, organisation_id, settings)
        confirmation = _Confirmation(generation, balance(db, organisation_id), _currency(db, organisation_id)) if explicit else None
    received, problem = 0, None
    for index, opened in enumerate(pages):
        _check_schema(engine)
        if (explicit and index >= CHECKOUTS_PER_HOUR) or (until is not None and time.monotonic() > until):
            if confirmation is not None:
                confirmation.complete = False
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
        recorded = _Recorded(opened.revision)

        def record(db, page=opened, result=outcome, issue=failure):
            require_current_schema(db)
            written = _record(db, page, result, issue)
            # Payments, closures and holds all commit only on the schema they were written for.
            db.flush()
            require_current_schema(db)
            return written
        if failure or outcome.payments or outcome.closed or outcome.pending or opened.reconciliation is not None:
            recorded = retry_write(engine, record)
            received += recorded.received
            problem = problem or recorded.error
        else:
            _check_schema(engine)
        if confirmation is not None:
            if recorded.revision is None:
                confirmation.complete = False
                continue
            confirmation.owed -= recorded.credited
            if not outcome.closed and not opened.closed:
                confirmation.pages[opened.id] = recorded.revision
    if problem is not None:
        raise problem
    return received, confirmation


def notice(engine, organisation_id, token, settings):
    """A provider's notice. An unknown address is not found; a page already closed has nothing left to ask."""
    try:
        known = str(uuid.UUID(organisation_id)) == organisation_id
    except ValueError:
        known = False
    require(known, 'NOT_FOUND', 'Not found', 404)
    sync(engine, organisation_id, settings, token)

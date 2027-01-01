"""Paying the balance on a provider's page, and recording what the provider says was paid.

A person opens the page and types the card there; nothing is ever charged by itself, and no card detail is stored. A
notice only makes the server ask the provider, so a forged, repeated or late one records nothing that was not paid,
and nothing twice.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta, timezone
import secrets
import time
from types import SimpleNamespace
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.data_crypto import configured_data_key, decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.request_context import RequestContext, get_request_context, reset_request_context, set_request_context
from packages.contracts import schemas as s
from .audit_log import record_event
from .departments import is_test_deployment
from .invoices import _invoices, _settings, add_payment, balance
from .payment_providers import PROVIDERS, Page, PageRequest

SECRET_CONTEXT = 'payment-provider'
PAGE_LIFE = timedelta(hours=24)
# How long after a page expires the provider is still asked about it.
LATE = timedelta(days=7)


@dataclass(frozen=True)
class Prepared:
    organisation_id: str
    provider: str
    live: bool
    key: str
    token: str
    page: PageRequest
    expires_at: object


def _provider(db):
    return db.scalar(select(m.PaymentProviderSettings))


def provider_view(db):
    row = _provider(db)
    return None if row is None else s.PaymentProviderView.model_validate(
        {key: getattr(row, key) for key in s.PaymentProviderView.model_fields}).model_dump(mode='json')


def _aware(value):
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)  # SQLite keeps no zone


def _key(row, settings):
    try:
        return decrypt_secret(row.secret_ciphertext, SECRET_CONTEXT, settings)
    except RuntimeError:
        raise Problem(409, 'PAYMENT_PROVIDER_KEY', 'The saved provider key cannot be read on this server. '
                      'Ask a Developer to enter it again.') from None


def _usable(row, settings):
    """A test key pays with test money, so it settles nothing outside a test deployment."""
    return row is not None and (row.live or is_test_deployment(settings))


def open_checkouts(db, organisation_id):
    """The pages the saved key can still be asked about: one opened with a test key is unknown to a live one."""
    provider = _provider(db)
    if provider is None:
        return []
    rows = db.scalars(select(m.BillingCheckout).where(m.BillingCheckout.organisation_id == organisation_id,
        m.BillingCheckout.provider == provider.provider, m.BillingCheckout.live.is_(provider.live),
        m.BillingCheckout.closed.is_(False)).order_by(m.BillingCheckout.created_at))
    return [row for row in rows if _aware(row.expires_at) + LATE > m.now()]


def save_provider(db, actor, command, settings):
    require_permission(actor, 'billing.plans')
    value, row = s.PaymentProviderInput.model_validate(command.payload), _provider(db)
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


def prepare(db, actor, settings):
    """What to ask the provider for, or the address of a page that is still open for the same amount."""
    require_permission(actor, 'billing.manage')
    row, organisation_id = _provider(db), actor.organisation_id
    require(_usable(row, settings) and row.enabled, 'PAYMENT_PROVIDER_OFF', 'Online payment is not set up', 409)
    owed = balance(db, organisation_id)
    require(owed > 0, 'NOTHING_TO_PAY', 'Nothing is owed', 409)
    currency, now = _invoices(db, organisation_id)[-1].currency, m.now()
    for page in open_checkouts(db, organisation_id):
        if (page.amount_minor, page.currency) == (owed, currency) and _aware(page.expires_at) > now + timedelta(minutes=30):
            return page.url
    token, expires_at = secrets.token_urlsafe(32), now + PAGE_LIFE
    back = settings.public_origin + '/#configuration/plan-and-billing'
    seller = _settings(db)
    return Prepared(organisation_id, row.provider, row.live, _key(row, settings), token,
        PageRequest(owed, currency, f'{seller.name}: balance of {db.get(m.Organisation, organisation_id).name}', back, back,
                    f'{settings.public_origin}/api/billing/notices/{organisation_id}/{token}',
                    expires_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')), expires_at)


def open_page(prepared) -> Page:
    return PROVIDERS[prepared.provider](prepared.key).open_page(prepared.page)


@contextmanager
def _checkout_audit_context(checkout_id):
    """Use only server metadata, even for a worker where the recorder would fall back to session info."""
    context = get_request_context()
    request_id = context.request_id if context else checkout_id
    previous = set_request_context(RequestContext(
        request_id=request_id, trace_id=request_id, ip_address=context.ip_address if context else None))
    try:
        yield
    finally:
        reset_request_context(previous)


def keep(db, actor, prepared, page):
    require_permission(actor, 'billing.manage')
    require(actor.organisation_id == prepared.organisation_id, 'FORBIDDEN', 'The signed-in department changed; try again', 403)
    checkout = m.BillingCheckout(id=m.uid(), organisation_id=prepared.organisation_id, provider=prepared.provider, live=prepared.live,
        token=prepared.token, reference=page.reference, url=page.url, amount_minor=prepared.page.amount_minor, currency=prepared.page.currency,
        expires_at=prepared.expires_at, opened_by=actor.identity_id)
    db.add(checkout)
    with _checkout_audit_context(checkout.id):
        record_event(db, actor, 'billing.checkout.open', reason='Opened an online payment page',
                     target_type='billing_checkout', target_id=checkout.id, correlation_id=checkout.id)
    return page.url


def _audit(db, page):
    """In the name of the person who opened the page. Administrators read it, so it names no amount."""
    department = db.scalar(select(m.Department).where(m.Department.organisation_id == page.organisation_id).order_by(
        m.Department.created_at, m.Department.id).limit(1))
    # The notice, a refresh by another biller and the worker all reconcile the same opener's payment.
    opener = SimpleNamespace(organisation_id=page.organisation_id, department_id=department.id, identity_id=page.opened_by)
    with _checkout_audit_context(page.id):
        record_event(db, opener, 'organisation.payment.record', target_id=page.organisation_id,
                     reason=f'Paid online with {s.PAYMENT_PROVIDERS[page.provider]}',
                     detail={'provider': page.provider}, correlation_id=page.id)


def sync(engine, organisation_id, settings, token=None, until=None):
    """Ask the provider about this organisation's open pages (or the one a notice names) and record what was paid. A page
    the provider does not answer for keeps no other from being asked about; its problem is raised at the end. `until`
    (time.monotonic) leaves the pages not reached by then to the next pass."""
    with transaction(engine) as db:
        bind_organisation(db, organisation_id)
        row = _provider(db)
        pages = [(page.id, page.reference, page.currency) for page in open_checkouts(db, organisation_id)
                 if token is None or secrets.compare_digest(page.token, token)]
        if not pages or not _usable(row, settings):
            return 0
        name, key = row.provider, _key(row, settings)
    received, problem = 0, None
    for page_id, reference, currency in pages:
        if until is not None and time.monotonic() > until:
            break
        try:
            outcome = PROVIDERS[name](key).look_up(reference)
        except Problem as exc:
            problem = problem or exc
            continue

        def record(db, page_id=page_id, currency=currency, outcome=outcome):
            bind_organisation(db, organisation_id)
            page, zone, new = (db.get(m.BillingCheckout, page_id),
                               ZoneInfo(db.get(m.Organisation, organisation_id).timezone), 0)
            for paid in outcome.payments:
                require(paid.currency == currency, 'PAYMENT_CURRENCY', 'The provider reported another currency', 409)
                if add_payment(db, organisation_id, name, paid.reference, paid.amount_minor, m.now().astimezone(zone).date())[1]:
                    new += 1
                    _audit(db, page)
            if outcome.closed:
                page.closed = True
            return new
        if outcome.payments or outcome.closed:
            received += retry_write(engine, record)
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
        bind_organisation(db, organisation_id)
        page = db.scalar(select(m.BillingCheckout).where(m.BillingCheckout.organisation_id == organisation_id,
                                                         m.BillingCheckout.token == token))
        require(page is not None, 'NOT_FOUND', 'Not found', 404)
    sync(engine, organisation_id, settings, token)

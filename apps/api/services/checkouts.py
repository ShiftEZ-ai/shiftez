"""Paying the balance on a provider's page, and recording what the provider says was paid.

A person opens the page and types the card there; nothing is ever charged by itself, and no card detail is stored. A
notice only makes the server ask the provider, so a forged, repeated or late one records nothing that was not paid,
and nothing twice.
"""
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import secrets
import time
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import undefer

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.data_crypto import configured_data_key, decrypt_secret, encrypt_secret
from apps.api.data_regions import INCOMPATIBLE_DATA_REGION, bound_region
from apps.api.db import bind_organisation, retry_write, transaction
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from .departments import is_test_deployment
from .invoices import _invoices, _settings, add_payment, balance
from .payment_providers import PROVIDERS, Page, PageRequest

SECRET_CONTEXT = 'payment-provider'
PAGE_LIFE = timedelta(hours=24)
MIN_PAGE_LIFE = timedelta(minutes=30)
# How long after a page expires the provider is still asked about it.
LATE = timedelta(days=7)


@dataclass(frozen=True, repr=False)
class Prepared:
    organisation_id: str
    department_id: str
    provider: str
    live: bool
    revision: int
    token: str
    page: PageRequest
    expires_at: datetime


def _provider(db, *, with_key=False):
    query = select(m.PaymentProviderSettings).execution_options(populate_existing=True)
    if with_key:
        query = query.options(undefer(m.PaymentProviderSettings.secret_ciphertext))
    return db.scalar(query)


def provider_view(db):
    row = _provider(db)
    return None if row is None else s.PaymentProviderView.model_validate(
        {key: getattr(row, key) for key in s.PaymentProviderView.model_fields}).model_dump(mode='json')


def _key(row, settings):
    try:
        return decrypt_secret(row.secret_ciphertext, SECRET_CONTEXT, settings)
    except RuntimeError:
        raise Problem(409, 'PAYMENT_PROVIDER_KEY', 'The saved provider key cannot be read on this server. '
                      'Ask a Developer to enter it again.') from None


def _usable(row, settings):
    """A test key pays with test money, so it settles nothing outside a test deployment."""
    return row is not None and (row.live or is_test_deployment(settings))


def require_payment_provider(db, organisation_id, provider, regions, *, actor=None, writing=False):
    """Approve the adapter's actual destination before releasing a page or using a credential."""
    owner = bound_region(db, organisation_id, actor=actor, writing=writing)
    adapter = PROVIDERS.get(provider)
    require(owner is not None and regions.compatible(owner.data_region) and adapter is not None
            and regions.permits_provider('payment', adapter.BASE), INCOMPATIBLE_DATA_REGION,
            'This deployment cannot use online payment for this organisation', 409)
    return adapter


def _open_pages(organisation_id, token=None):
    """The pages the saved key can still be asked about: one opened with a test key is unknown to a live one."""
    page, provider = m.BillingCheckout, m.PaymentProviderSettings
    query = (select(page).join(provider, (page.provider == provider.provider) & (page.live == provider.live))
             .where(page.organisation_id == organisation_id, page.closed.is_(False), page.expires_at > m.now() - LATE)
             .order_by(page.created_at, page.id))
    return query.where(page.token == token) if token is not None else query


def open_checkouts(db, organisation_id):
    return list(db.scalars(_open_pages(organisation_id)))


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
    require_payment_provider(db, organisation_id, row.provider, settings.data_regions, actor=actor)
    owed = balance(db, organisation_id)
    require(owed > 0, 'NOTHING_TO_PAY', 'Nothing is owed', 409)
    currency, now = _invoices(db, organisation_id)[-1].currency, m.now()
    page = m.BillingCheckout
    reusable = _open_pages(organisation_id).where(
        page.provider == row.provider, page.live.is_(row.live), page.amount_minor == owed, page.currency == currency,
        page.expires_at > now + MIN_PAGE_LIFE, m.PaymentProviderSettings.enabled.is_(True),
        m.PaymentProviderSettings.revision == row.revision)
    url = db.scalar(reusable.with_only_columns(page.url).limit(1))
    if url is not None:
        return url
    token, expires_at = secrets.token_urlsafe(32), now + PAGE_LIFE
    back = settings.public_origin + '/#configuration/plan-and-billing'
    seller = _settings(db)
    return Prepared(organisation_id, actor.department_id, row.provider, row.live, row.revision, token,
        PageRequest(owed, currency, f'{seller.name}: balance of {db.get(m.Organisation, organisation_id).name}', back, back,
                    f'{settings.public_origin}/api/billing/notices/{organisation_id}/{token}',
                    expires_at.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')), expires_at)


def _current_provider(db, prepared, settings, *, writing=False):
    row = _provider(db, with_key=not writing)
    require(_usable(row, settings) and row.enabled and (row.provider, row.live, row.revision) ==
            (prepared.provider, prepared.live, prepared.revision), 'PAYMENT_PROVIDER_OFF',
            'Online payment settings changed; try again', 409)
    adapter = require_payment_provider(db, prepared.organisation_id, row.provider, settings.data_regions,
                                       actor=prepared, writing=writing)
    require(prepared.expires_at > m.now() + MIN_PAGE_LIFE, 'PAYMENT_PAGE_EXPIRED',
            'The payment page expired; try again', 409)
    return row, adapter


def open_page(engine, prepared, settings) -> Page:
    with transaction(engine) as db:
        bind_organisation(db, prepared.organisation_id)
        row, adapter = _current_provider(db, prepared, settings)
        key = _key(row, settings)
    return adapter(key).open_page(prepared.page)


def keep(db, actor, prepared, page, settings):
    require_permission(actor, 'billing.manage')
    require((actor.organisation_id, actor.department_id) == (prepared.organisation_id, prepared.department_id),
            'FORBIDDEN', 'The signed-in department changed; try again', 403)
    _current_provider(db, prepared, settings, writing=True)
    db.add(m.BillingCheckout(organisation_id=prepared.organisation_id, provider=prepared.provider, live=prepared.live,
        token=prepared.token, reference=page.reference, url=page.url, amount_minor=prepared.page.amount_minor, currency=prepared.page.currency,
        expires_at=prepared.expires_at, opened_by=actor.identity_id))
    return page.url


def _audit(db, page):
    """In the name of the person who opened the page. Administrators read it, so it names no amount."""
    department = db.scalar(select(m.Department).where(m.Department.organisation_id == page.organisation_id).order_by(
        m.Department.created_at, m.Department.id).limit(1))
    db.add(m.AuditEvent(department_id=department.id, actor_id=page.opened_by, action='organisation.payment.record',
                        target_id=page.organisation_id, reason=f'Paid online with {s.PAYMENT_PROVIDERS[page.provider]}',
                        detail={'provider': page.provider}, correlation_id=page.id))


def sync(engine, organisation_id, settings, token=None, until=None, *, actor=None):
    """Ask the provider about this organisation's open pages (or the one a notice names) and record what was paid. A page
    the provider does not answer for keeps no other from being asked about; its problem is raised at the end. `until`
    (time.monotonic) leaves the pages not reached by then to the next pass."""
    with transaction(engine) as db:
        bind_organisation(db, organisation_id)
        pages = list(db.scalars(_open_pages(organisation_id, token).with_only_columns(m.BillingCheckout.id)))
    received, problem = 0, None
    for page_id in pages:
        if until is not None and time.monotonic() > until:
            break
        # The previous network call may have outlived a page, a key or the organisation's assignment.
        with transaction(engine) as db:
            bind_organisation(db, organisation_id)
            query = (_open_pages(organisation_id, token).where(m.BillingCheckout.id == page_id)
                     .add_columns(m.PaymentProviderSettings).options(undefer(m.PaymentProviderSettings.secret_ciphertext)))
            candidate = db.execute(query).one_or_none()
            if candidate is None:
                continue
            page, row = candidate
            if not _usable(row, settings):
                break
            adapter = require_payment_provider(db, organisation_id, row.provider, settings.data_regions, actor=actor)
            key = _key(row, settings)
        if until is not None and time.monotonic() > until:
            break
        try:
            outcome = adapter(key).look_up(page.reference)
        except Problem as exc:
            problem = problem or exc
            continue

        def record(db, asked=page, outcome=outcome):
            # Policy controls sending. A confirmed payment still belongs to the exact page we asked about.
            bind_organisation(db, organisation_id)
            page = db.scalar(select(m.BillingCheckout).where(
                m.BillingCheckout.id == asked.id, m.BillingCheckout.organisation_id == organisation_id,
                m.BillingCheckout.provider == asked.provider, m.BillingCheckout.live.is_(asked.live),
                m.BillingCheckout.reference == asked.reference, m.BillingCheckout.currency == asked.currency))
            require(page is not None, 'PAYMENT_PAGE_CHANGED', 'The payment page changed; check the account again', 409)
            zone, new = ZoneInfo(db.get(m.Organisation, organisation_id).timezone), 0
            for paid in outcome.payments:
                require(paid.currency == page.currency, 'PAYMENT_CURRENCY', 'The provider reported another currency', 409)
                if add_payment(db, organisation_id, page.provider, paid.reference, paid.amount_minor, m.now().astimezone(zone).date())[1]:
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

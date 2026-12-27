"""Paying the balance on a provider's page, and recording what the provider says was paid.

A person opens the page and types the card there; nothing is ever charged by itself, and no card detail is stored. A
notice only makes the server ask the provider, so a forged, repeated or late one records nothing that was not paid,
and nothing twice.
"""
from dataclasses import dataclass
from datetime import timedelta, timezone
import secrets
import uuid
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation, retry_write, transaction
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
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
        require(bool(settings.fmuc_data_key), 'INTEGRATION_KEY_MISSING',
                'The server needs FMUC_DATA_KEY before it can store a key', 409)
    require(value.secret_key or row is not None and row.provider == value.provider, 'PAYMENT_PROVIDER_KEY',
            "Enter the provider's secret key", 422)
    if row is None:
        row = m.PaymentProviderSettings()
        db.add(row)
    else:
        row.revision += 1
    row.provider, row.enabled = value.provider, value.enabled
    if value.secret_key:
        row.secret_ciphertext = encrypt_secret(value.secret_key, SECRET_CONTEXT, settings)
        row.key_hint, row.live = value.secret_key[-4:], value.secret_key.startswith('sk_live_')
    db.flush()
    return {'record': provider_view(db)}


def prepare(db, actor, settings):
    """What to ask the provider for, or the address of a page that is still open for the same amount."""
    require_permission(actor, 'billing.manage')
    row, organisation_id = _provider(db), actor.organisation_id
    require(row is not None and row.enabled, 'PAYMENT_PROVIDER_OFF', 'Online payment is not set up', 409)
    owed = balance(db, organisation_id)
    require(owed > 0, 'NOTHING_TO_PAY', 'Nothing is owed', 409)
    currency, now = _invoices(db, organisation_id)[-1].currency, m.now()
    for page in open_checkouts(db, organisation_id):
        if (page.amount_minor, page.currency) == (owed, currency) and _aware(page.expires_at) > now + timedelta(minutes=30):
            return page.url
    token, expires_at = secrets.token_urlsafe(32), now + PAGE_LIFE
    back = settings.public_origin + '/#configuration/plan-and-billing'
    seller = _settings(db)
    return Prepared(organisation_id, row.provider, row.live, decrypt_secret(row.secret_ciphertext, SECRET_CONTEXT, settings), token,
        PageRequest(owed, currency, f'{seller.name}: balance of {db.get(m.Organisation, organisation_id).name}', back, back,
                    f'{settings.public_origin}/api/billing/notices/{organisation_id}/{token}',
                    expires_at.astimezone(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')), expires_at)


def open_page(prepared) -> Page:
    return PROVIDERS[prepared.provider](prepared.key).open_page(prepared.page)


def keep(db, actor, prepared, page):
    require_permission(actor, 'billing.manage')
    require(actor.organisation_id == prepared.organisation_id, 'FORBIDDEN', 'The signed-in department changed; try again', 403)
    db.add(m.BillingCheckout(organisation_id=prepared.organisation_id, provider=prepared.provider, live=prepared.live,
        token=prepared.token, reference=page.reference, url=page.url, amount_minor=prepared.page.amount_minor, currency=prepared.page.currency,
        expires_at=prepared.expires_at))
    return page.url


def sync(engine, organisation_id, settings, token=None):
    """Ask the provider about this organisation's open pages (or the one a notice names) and record what was paid. A page
    the provider does not answer for keeps no other from being asked about; its problem is raised at the end."""
    with transaction(engine) as db:
        bind_organisation(db, organisation_id)
        row = _provider(db)
        pages = [(page.id, page.reference, page.currency) for page in open_checkouts(db, organisation_id)
                 if token is None or secrets.compare_digest(page.token, token)]
        if not pages:
            return 0
        name, key = row.provider, decrypt_secret(row.secret_ciphertext, SECRET_CONTEXT, settings)
    received, problem = 0, None
    for page_id, reference, currency in pages:
        try:
            outcome = PROVIDERS[name](key).look_up(reference)
        except Problem as exc:
            problem = problem or exc
            continue

        def record(db, page_id=page_id, currency=currency, outcome=outcome):
            bind_organisation(db, organisation_id)
            zone, new = ZoneInfo(db.get(m.Organisation, organisation_id).timezone), 0
            for paid in outcome.payments:
                require(paid.currency == currency, 'PAYMENT_CURRENCY', 'The provider reported another currency', 409)
                new += add_payment(db, organisation_id, name, paid.reference, paid.amount_minor, m.now().astimezone(zone).date())[1]
            if outcome.closed:
                db.get(m.BillingCheckout, page_id).closed = True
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

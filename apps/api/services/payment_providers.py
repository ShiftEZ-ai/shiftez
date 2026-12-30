"""The companies that take card payments, each behind the same two calls.

`open_page` asks for a payment page and `look_up` asks what became of it. Card details are typed on the provider's own
page and never reach this server. To add a provider: write its class, add it to PROVIDERS and to PAYMENT_PROVIDERS in
the contract.
"""
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlsplit

import httpx

from apps.api.errors import Problem

TIMEOUT = 15


@dataclass(frozen=True)
class PageRequest:
    amount_minor: int
    currency: str
    description: str
    success_url: str
    back_url: str
    notice_url: str
    expires_at: str  # ISO 8601, in UTC


@dataclass(frozen=True)
class Page:
    reference: str
    url: str


@dataclass(frozen=True)
class Received:
    reference: str
    amount_minor: int
    currency: str
    customer_id: str | None = None
    subscription_id: str | None = None


@dataclass(frozen=True)
class AuthoritativeStatus:
    """Provider state fetched after an event, never inferred from the callback alone."""
    reference: str
    status: str
    amount_minor: int | None = None
    currency: str | None = None
    customer_id: str | None = None
    subscription_id: str | None = None
    # These values come from the provider response, never from the callback body. The
    # webhook reconciler matches them to the tenant-bound local checkout before money moves.
    organisation_id: str | None = None
    checkout_reference: str | None = None
    refund_reference: str | None = None
    # Moyasar reports this as the cumulative amount refunded for the payment.
    refunded_minor: int | None = None


class PaymentProviderAdapter(Protocol):
    def authoritative_status(self, payload: dict) -> AuthoritativeStatus:
        """Fetch and return the provider's current state for a received event."""


# Short name for integrations that register adapters without depending on the concrete provider.
ProviderAdapter = PaymentProviderAdapter


@dataclass(frozen=True)
class Outcome:
    payments: tuple[Received, ...]
    closed: bool  # nothing more can be paid on this page


def unavailable():
    return Problem(502, 'PAYMENT_PROVIDER_UNAVAILABLE', 'The payment provider did not answer. Nothing was charged here; try again.')


class Moyasar:
    """https://docs.moyasar.com: hosted invoices, with amounts in the currency's smallest unit."""
    BASE = 'https://api.moyasar.com/v1'
    PAID = frozenset({'paid', 'captured'})
    # Not 'failed': a refused card may be followed by another try on the same page.
    CLOSED = frozenset({'paid', 'refunded', 'canceled', 'expired', 'voided'})

    def __init__(self, key):
        self._key = key

    def _call(self, method, path, body=None):
        try:
            reply = httpx.request(method, self.BASE + path, json=body, auth=(self._key, ''), timeout=TIMEOUT, follow_redirects=False)
            data = reply.json() if reply.status_code < 300 else None
        except (httpx.HTTPError, ValueError):
            raise unavailable() from None
        if reply.status_code in {401, 403}:
            raise Problem(409, 'PAYMENT_PROVIDER_KEY', 'The payment provider refused the saved key. Ask a Developer to check it.')
        if 400 <= reply.status_code < 500 and reply.status_code != 429:
            raise Problem(409, 'PAYMENT_PROVIDER_REFUSED', 'The payment provider refused this amount or currency.')
        if not isinstance(data, dict):
            raise unavailable()
        return data

    def open_page(self, page: PageRequest) -> Page:
        data = self._call('POST', '/invoices', {'amount': page.amount_minor, 'currency': page.currency,
            'description': page.description, 'success_url': page.success_url, 'back_url': page.back_url,
            'callback_url': page.notice_url, 'expired_at': page.expires_at})
        reference, url = data.get('id'), data.get('url')
        if not (isinstance(reference, str) and reference.replace('-', '').isalnum() and isinstance(url, str)
                and urlsplit(url).scheme == 'https'):
            raise unavailable()
        return Page(reference, url)

    def look_up(self, reference) -> Outcome:
        data = self._call('GET', f'/invoices/{reference}')
        if data.get('id') != reference:
            raise unavailable()
        try:
            payments = tuple(Received(str(row['id']), int(row['amount']), str(row['currency']))
                             for row in data.get('payments') or [] if row['status'] in self.PAID)
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None
        if data.get('status') == 'paid' and not payments:  # not the whole answer yet: asked again later
            raise unavailable()
        return Outcome(payments, data.get('status') in self.CLOSED)

    def authoritative_status(self, payload: dict) -> AuthoritativeStatus:
        """Fetch a payment named by a webhook event before any local transition."""
        body = payload.get('data') if isinstance(payload.get('data'), dict) else payload
        reference = body.get('id') if isinstance(body, dict) else None
        if not isinstance(reference, str) or not reference or len(reference) > 160:
            raise unavailable()
        data = self._call('GET', f'/payments/{reference}')
        if data.get('id') != reference:
            raise unavailable()
        try:
            amount, currency, status = int(data['amount']), str(data['currency']), str(data['status'])
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None
        refunded = data.get('refunded')
        if refunded is not None:
            try:
                refunded = int(refunded)
            except (TypeError, ValueError):
                raise unavailable() from None
        source = data.get('source') if isinstance(data.get('source'), dict) else {}
        metadata = data.get('metadata') if isinstance(data.get('metadata'), dict) else {}
        invoice = data.get('invoice') if isinstance(data.get('invoice'), dict) else {}
        organisation_id = (data.get('organisation_id') or data.get('organisationId')
                           or metadata.get('organisation_id') or metadata.get('organisationId'))
        checkout_reference = (data.get('invoice_id') or data.get('invoiceId') or invoice.get('id')
                              or metadata.get('invoice_id') or metadata.get('invoiceId'))
        refund = data.get('refund') if isinstance(data.get('refund'), dict) else {}
        refund_reference = (data.get('refund_id') or data.get('refundId') or refund.get('id')
                            or metadata.get('refund_id') or metadata.get('refundId'))
        return AuthoritativeStatus(reference, status, amount, currency,
                                   data.get('customer_id') or source.get('customer_id'),
                                   data.get('subscription_id'), organisation_id, checkout_reference,
                                   refund_reference, refunded)


PROVIDERS = {'moyasar': Moyasar}

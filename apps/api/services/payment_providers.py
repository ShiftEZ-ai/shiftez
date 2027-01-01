"""The companies that take card payments, each behind the same two calls.

`open_page` asks for a payment page and `look_up` asks what became of it. Card details are typed on the provider's own
page and never reach this server. To add a provider: write its class, add it to PROVIDERS and to PAYMENT_PROVIDERS in
the contract.
"""
from dataclasses import dataclass, field
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from apps.api.errors import Problem
from packages.contracts.schemas import INVOICE_LIMITS, SIGNED_BIGINT_MAX

TIMEOUT = 15


@dataclass(frozen=True)
class PageRequest:
    amount_minor: int
    currency: str
    description: str
    success_url: str
    back_url: str
    notice_url: str = field(repr=False)
    expires_at: str  # ISO 8601, in UTC


@dataclass(frozen=True)
class Page:
    reference: str
    url: str


@dataclass(frozen=True)
class Invoice:
    """The local page a provider lookup must identify, including across settings changes."""
    reference: str
    url: str
    amount_minor: int
    currency: str
    notice_path: str = field(repr=False)
    current_generation: bool


@dataclass(frozen=True)
class Received:
    reference: str
    amount_minor: int
    currency: str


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
        if not (isinstance(reference, str) and reference.replace('-', '').isalnum() and isinstance(url, str)):
            raise unavailable()
        try:
            parsed = urlsplit(url)
        except ValueError:
            raise unavailable() from None
        if (parsed.scheme != 'https' or not parsed.hostname or data.get('callback_url') not in (None, page.notice_url)
                or not self._matches(data, Invoice(reference, url, page.amount_minor, page.currency,
                                                   urlsplit(page.notice_url).path, True))):
            raise unavailable()
        return Page(reference, url)

    @staticmethod
    def _matches(data, invoice):
        if data.get('id') != invoice.reference:
            return False
        amount = data.get('amount')
        if (amount is not None and (type(amount) is not int or amount != invoice.amount_minor)
                or data.get('currency') not in (None, invoice.currency)
                or data.get('url') not in (None, invoice.url)):
            return False
        # Only the top-level invoice callback identifies this page. Its origin may have moved.
        callback = data.get('callback_url')
        if callback is not None:
            if not isinstance(callback, str):
                return False
            try:
                parsed = urlsplit(callback)
            except ValueError:
                return False
            return (parsed.scheme in {'http', 'https'} and bool(parsed.hostname) and not parsed.query
                    and not parsed.fragment and parsed.path == invoice.notice_path)
        if invoice.current_generation:
            return True
        # Older invoices may omit the callback. Require the complete original hosted invoice
        # from this authenticated lookup before accepting a payment or a terminal status.
        try:
            return (str(UUID(invoice.reference)) == invoice.reference and amount == invoice.amount_minor
                    and data.get('currency') == invoice.currency and data.get('url') == invoice.url
                    and invoice.url.startswith('https://') and bool(urlsplit(invoice.url).hostname))
        except ValueError:
            return False

    @staticmethod
    def settled_amount(payment: dict) -> int:
        """A direct sale can report captured=0. A capture can settle less than the authorization."""
        amount = payment['amount']
        captured = payment.get('captured', 0)
        if type(amount) is not int or not 0 < amount <= SIGNED_BIGINT_MAX or type(captured) is not int:
            raise ValueError('Invalid payment amount')
        if payment['status'] == 'paid' and captured in (0, amount):
            return amount
        if payment['status'] == 'captured' and 0 < captured <= amount:
            return captured
        raise ValueError('Unconfirmed capture amount')

    def look_up(self, invoice: Invoice) -> Outcome:
        data = self._call('GET', f'/invoices/{invoice.reference}')
        attempts = data.get('payments', [])
        # Check every attempt before selecting payments or accepting a terminal invoice status.
        if (not self._matches(data, invoice) or not isinstance(attempts, list)
                or any(not isinstance(row, dict) or row.get('invoice_id', invoice.reference) != invoice.reference
                       for row in attempts)):
            raise Problem(502, 'PAYMENT_PAGE_UNCONFIRMED', 'The provider could not confirm this payment page. Try again later.')
        payments: dict[str, Received] = {}
        try:
            for row in attempts:
                reference = row['id']
                if (not isinstance(reference, str) or not 0 < len(reference) <= INVOICE_LIMITS['reference']
                        or reference != reference.strip() or not reference.isprintable()):
                    raise unavailable()
                if row['status'] in self.PAID:
                    paid = Received(reference, self.settled_amount(row), str(row['currency']))
                    if payments.setdefault(paid.reference, paid) != paid:
                        raise unavailable()
        except (KeyError, TypeError, ValueError):
            raise unavailable() from None
        if data.get('status') == 'paid' and not payments:  # not the whole answer yet: asked again later
            raise unavailable()
        return Outcome(tuple(payments.values()), data.get('status') in self.CLOSED)


PROVIDERS = {'moyasar': Moyasar}

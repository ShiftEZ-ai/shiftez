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
    pending: frozenset[str] = frozenset()
    declined: frozenset[str] = frozenset()
    paid_in_full: bool = False


RECONCILE = 'Do not pay again. Refresh the billing account or contact billing to confirm the previous payment.'


class ProviderProblem(Problem):
    """Only an individual provider lookup can be deferred while other pages are checked."""


class UnconfirmedPayment(ProviderProblem):
    """A reported settlement needs a corrected answer identifying the same transaction."""

    def __init__(self, references, pending=(), *, missing_total=False, code='PAYMENT_PROVIDER_UNAVAILABLE'):
        super().__init__(502, code, RECONCILE)
        self.references = references
        self.pending = pending
        self.missing_total = missing_total


def unavailable():
    return ProviderProblem(502, 'PAYMENT_PROVIDER_UNAVAILABLE', 'The provider did not confirm the payment page. ' + RECONCILE)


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
            raise ProviderProblem(409, 'PAYMENT_PROVIDER_KEY', 'The payment provider refused the saved key. Ask a Developer to check it.')
        if 400 <= reply.status_code < 500 and reply.status_code != 429:
            raise ProviderProblem(409, 'PAYMENT_PROVIDER_REFUSED', 'The payment provider refused this amount or currency.')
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
        invoice = Invoice(reference, url, page.amount_minor, page.currency, urlsplit(page.notice_url).path, True)
        if (parsed.scheme != 'https' or not parsed.hostname or data.get('callback_url') not in (None, page.notice_url)
                or not self._identifies(data, invoice) or not self._terms_match(data, invoice)):
            raise unavailable()
        return Page(reference, url)

    @staticmethod
    def _terms_match(data, invoice):
        amount = data.get('amount')
        return ((amount is None or type(amount) is int and amount == invoice.amount_minor)
                and data.get('currency') in (None, invoice.currency) and data.get('url') in (None, invoice.url))

    @staticmethod
    def _identifies(data, invoice):
        if data.get('id') != invoice.reference:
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
            return (str(UUID(invoice.reference)) == invoice.reference
                    and type(data.get('amount')) is int and data['amount'] == invoice.amount_minor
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
        identified = self._identifies(data, invoice)
        if not identified and not invoice.current_generation:
            # A different merchant's invoice is not evidence about this page.
            raise ProviderProblem(502, 'PAYMENT_PAGE_UNCONFIRMED', RECONCILE)
        attempts, state = data.get('payments'), data.get('status')
        # A settings save can change the generation without changing the merchant. Keep the
        # identified page's attempts even when contradictory terms prevent settlement.
        complete = (identified and self._terms_match(data, invoice) and isinstance(attempts, list) and isinstance(state, str)
                    and (state in self.CLOSED or state in {'initiated', 'failed'}))
        payments: dict[str, Received] = {}
        pending, declined, invalid = set(), set(), set()
        if not isinstance(attempts, list):
            if attempts:  # A malformed collection may hide an attempt we cannot identify.
                invalid.add(None)
            attempts = []
        # Even a rejected response may identify other payments that must be accounted for.
        for row in attempts:
            if not isinstance(row, dict):
                complete = False
                invalid.add(None)
                continue
            if row.get('invoice_id', invoice.reference) != invoice.reference:
                complete = False
            reference, status = row.get('id'), row.get('status')
            if (not isinstance(reference, str) or not 0 < len(reference) <= INVOICE_LIMITS['reference']
                    or reference != reference.strip() or not reference.isprintable()):
                invalid.add(None)
                continue
            if not isinstance(status, str):
                invalid.add(reference)
            elif status in self.PAID:
                try:
                    paid = Received(reference, self.settled_amount(row), row['currency'])
                except (KeyError, ValueError):
                    invalid.add(reference)
                    continue
                if payments.setdefault(reference, paid) != paid:
                    invalid.add(reference)
            elif status in {'failed', 'voided', 'canceled', 'expired'}:
                declined.add(reference)
            else:
                pending.add(reference)
        invalid.update(payments.keys() & (pending | declined))
        missing_total = state == 'paid' and not payments and not invalid
        if not complete or invalid or missing_total or pending & declined:
            code = 'PAYMENT_PROVIDER_UNAVAILABLE' if complete else 'PAYMENT_PAGE_UNCONFIRMED'
            raise UnconfirmedPayment(invalid | payments.keys(), pending, missing_total=missing_total, code=code)
        # A paid invoice summary with no attempts needs an itemized confirmation of the whole bill.
        full = (state == 'paid' and data.get('amount') == invoice.amount_minor and data.get('currency') == invoice.currency
                and sum(p.amount_minor for p in payments.values()) == invoice.amount_minor)
        return Outcome(tuple(payments.values()), state in self.CLOSED, frozenset(pending), frozenset(declined), full)


PROVIDERS = {'moyasar': Moyasar}

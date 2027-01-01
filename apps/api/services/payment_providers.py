"""Payment provider adapters for hosted checkout and verified payment lookups.

`open_page` asks for a payment page and `look_up` asks what became of it. Card details are typed on the provider's own
page and never reach this server. To add a provider: write its class, add it to PROVIDERS and to PAYMENT_PROVIDERS in
the contract.
"""
from dataclasses import dataclass
import re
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


@dataclass(frozen=True)
class Outcome:
    payments: tuple[Received, ...]
    closed: bool  # nothing more can be paid on this page


def unavailable():
    return Problem(502, 'PAYMENT_PROVIDER_UNAVAILABLE', 'The payment provider did not answer. Nothing was charged here; try again.')


class Moyasar:
    """https://docs.moyasar.com: hosted invoices, with amounts in the currency's smallest unit."""
    BASE = 'https://api.moyasar.com/v1'
    REFERENCE = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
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

    def payment(self, reference: str, invoice: str) -> tuple[dict, dict]:
        if not all(isinstance(key, str) and self.REFERENCE.fullmatch(key) for key in (reference, invoice)):
            raise unavailable()
        data = self._call('GET', f'/payments/{reference}')
        if data.get('id') != reference or data.get('invoice_id') != invoice:
            raise unavailable()
        return data, self._call('GET', f'/invoices/{invoice}')


PROVIDERS = {'moyasar': Moyasar}

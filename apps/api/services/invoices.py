"""Invoices, payments and the account they settle.

- A paid period is invoiced on its first day, by the change that starts it or by the worker. The subscription remembers
  up to which day it is invoiced, so no period is billed twice, and one that cost nothing is not billed later.
- Changing plan during a period starts a new one, and its invoice takes off the days of the old one that were not used,
  at the tax rate they were charged with. What the old plan still owed is invoiced first (billing.py).
- An invoice is never edited. Payments and credits settle the oldest invoice first, so what is owed is always the sum
  of the invoices less the sum of the payments.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from packages.contracts import schemas as s
from .billing import _count, _subscription, period
from .common import history

PARTY = tuple(s.InvoiceParty.model_fields)
RECORDED = 'recorded'  # a payment typed in by hand; a provider's payments carry its own name


def _share(amount, part, whole):
    return int((Decimal(amount) * part / whole).quantize(Decimal(1), ROUND_HALF_UP))


def _values(row, schema):
    return schema.model_validate({key: getattr(row, key) for key in schema.model_fields}).model_dump(mode='json')


def _settings(db, *, lock=False):
    query = select(m.InvoiceSettings)
    return db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def _details(db, organisation_id):
    return db.scalar(select(m.BillingDetails).where(m.BillingDetails.organisation_id == organisation_id))


def _invoices(db, organisation_id):
    return list(db.scalars(select(m.BillingInvoice).where(m.BillingInvoice.organisation_id == organisation_id).order_by(
        m.BillingInvoice.agreement, m.BillingInvoice.period_starts_on)))


def _lines(db, row, invoices, starts, day, tax_rate_bp):
    """The plan, each active person, and the unused days of the period this one cuts short."""
    terms, lines = row.terms, []

    def line(description, quantity, unit, rate=tax_rate_bp):
        lines.append({'description': description, 'quantity': quantity, 'unit_minor': unit, 'amount_minor': quantity * unit,
                      'tax_rate_bp': rate})

    if terms['price_minor']:
        line(terms['name'], 1, terms['price_minor'])
    if terms['person_price_minor'] and (people := _count(db, row.organisation_id, 'people', day)):
        line('Active people', people, terms['person_price_minor'])
    before = next((old for old in reversed(invoices) if old.agreement == row.agreement - 1), None)
    if before is not None and starts == row.activated_on and before.period_ends_on > starts:
        charges = [old for old in before.lines if old['amount_minor'] > 0]
        whole = (before.period_ends_on - before.period_starts_on).days
        # A time zone moved back can put today before the period: never more than was charged.
        unused = min(whole, (before.period_ends_on - starts).days)
        if credit := _share(sum(old['amount_minor'] for old in charges), unused, whole):
            line(f'{unused} unused days of invoice {before.number}', 1, -credit, charges[0]['tax_rate_bp'])
    return lines


def _taxes(lines):
    """The tax at each rate the lines carry, highest first."""
    return [{'rate_bp': rate, 'amount_minor': _share(sum(line['amount_minor'] for line in lines if line['tax_rate_bp'] == rate),
                                                     rate, 10_000)}
            for rate in sorted({line['tax_rate_bp'] for line in lines}, reverse=True)]


def ready(db):
    """Whether a Developer has saved who invoices are from, so that they can be issued."""
    return _settings(db) is not None


def issue_due(db, organisation_id, day):
    """Issue every period that has started and is not invoiced yet. Returns how many invoices were issued."""
    row = _subscription(db, organisation_id, lock=True)
    if row is None or row.activated_on is None:
        return 0
    invoices = _invoices(db, organisation_id)
    starts = row.invoiced_until or row.activated_on
    settings, issued = None, 0
    while starts <= day and (row.ends_on is None or starts < row.ends_on):
        # Its lock keeps the numbers in order without a gap, across every organisation.
        settings = settings or _settings(db, lock=True)
        if settings is None:
            return 0
        ends = period(row.activated_on, row.terms['interval'], starts)[1]
        lines = _lines(db, row, invoices, starts, day, settings.tax_rate_bp)
        if lines:
            subtotal = sum(line['amount_minor'] for line in lines)
            taxes = _taxes(lines)
            tax = sum(row['amount_minor'] for row in taxes)
            buyer = _details(db, organisation_id)
            invoice = m.BillingInvoice(organisation_id=organisation_id, number=f'{settings.number_prefix}{settings.next_number:06d}',
                agreement=row.agreement, period_starts_on=starts, period_ends_on=ends, issued_on=day,
                due_on=day + timedelta(days=settings.due_days), currency=row.terms['currency'], lines=lines,
                subtotal_minor=subtotal, tax_name=settings.tax_name, taxes=taxes, tax_minor=tax,
                total_minor=subtotal + tax, seller=_values(settings, s.InvoiceParty),
                buyer=_values(buyer, s.InvoiceParty) if buyer is not None else
                      {'name': db.get(m.Organisation, organisation_id).name, 'address': '', 'tax_number': ''})
            settings.next_number += 1
            db.add(invoice)
            db.flush()
            invoices.append(invoice)
            issued += 1
        row.invoiced_until = starts = ends
    return issued


def _day(organisation):
    return m.now().astimezone(ZoneInfo(organisation.timezone)).date()


def issue_for(db, organisation_id):
    """The worker's pass for one organisation, on that organisation's own day."""
    return issue_due(db, organisation_id, _day(db.get(m.Organisation, organisation_id)))


def add_payment(db, organisation_id, source, reference, amount_minor, received_on):
    """Add a payment once. Returns it and whether it is new: a repeated or late report finds the first one."""
    _subscription(db, organisation_id, lock=True)  # two reports of one payment take turns
    row = db.scalar(select(m.BillingPayment).where(m.BillingPayment.organisation_id == organisation_id,
        m.BillingPayment.source == source, m.BillingPayment.reference == reference))
    if row is not None:
        return row, False
    row = m.BillingPayment(organisation_id=organisation_id, source=source, reference=reference,
                           amount_minor=amount_minor, received_on=received_on)
    db.add(row)
    db.flush()
    return row, True


def settled(invoices, payments, day):
    """Each invoice with what has been paid of it and its status, oldest first."""
    left = sum(row.amount_minor for row in payments) - sum(min(0, row.total_minor) for row in invoices)
    rows = []
    for row in invoices:
        paid = max(0, min(left, row.total_minor))
        left -= paid
        status = ('credit' if row.total_minor <= 0 else 'paid' if paid == row.total_minor
                  else 'overdue' if day > row.due_on else 'open')
        rows.append({**{key: getattr(row, key) for key in s.Invoice.model_fields if key not in {'paid_minor', 'status'}},
                     'paid_minor': paid, 'status': status})
    return rows


def balance(db, organisation_id):
    billed, paid = (db.scalar(select(func.coalesce(func.sum(amount), 0)).where(owner == organisation_id)) for amount, owner in (
        (m.BillingInvoice.total_minor, m.BillingInvoice.organisation_id),
        (m.BillingPayment.amount_minor, m.BillingPayment.organisation_id)))
    return int(billed - paid)


def account(db, actor):
    require_permission(actor, 'billing.manage')
    return account_of(db, db.get(m.Organisation, actor.organisation_id))


def account_of(db, organisation):
    """One organisation's account. The caller has checked who asks and bound the transaction to that organisation."""
    from .checkouts import open_checkouts, provider_view
    organisation_id, day = organisation.id, _day(organisation)
    invoices, details = _invoices(db, organisation_id), _details(db, organisation_id)
    payments = list(db.scalars(select(m.BillingPayment).where(m.BillingPayment.organisation_id == organisation_id).order_by(
        m.BillingPayment.received_on.desc(), m.BillingPayment.created_at.desc(), m.BillingPayment.id)))
    row, owed, provider = _subscription(db, organisation_id), balance(db, organisation_id), provider_view(db)
    return {'organisation_name': organisation.name, 'today': day,
            'currency': invoices[-1].currency if invoices else row.terms['currency'] if row is not None else None,
            'balance_minor': owed, 'pay_online': None if owed <= 0 or provider is None or not provider['enabled']
                else 'live' if provider['live'] else 'test',
            'checkout_open': bool(open_checkouts(db, organisation_id)),
            'details': _values(details, s.BillingDetails) if details is not None else None,
            'invoices': settled(invoices, payments, day)[::-1],
            'payments': [_values(row, s.Payment) for row in payments]}


def settings_view(db, actor, settings):
    from .checkouts import provider_view
    require_permission(actor, 'billing.plans')
    row = _settings(db)
    return {'settings': _values(row, s.InvoiceSettings) if row is not None else None,
            'provider': provider_view(db), 'key_storage': bool(settings.fmuc_data_key)}


def _save(db, command, row, made, value):
    """Save the one record of its kind; `expected_revision` is null while there is none."""
    require((row.revision if row is not None else None) == command.expected_revision, 'STALE_REVISION',
            'Another session changed these details; reload and try again', 409)
    if row is None:
        row = made
        db.add(row)
    else:
        row.revision += 1
    for key, saved in value.model_dump(exclude={'reason'}).items():
        setattr(row, key, saved)
    db.flush()
    return row


def command(db, actor, command):
    if command.kind == 'billing.settings.save':
        require_permission(actor, 'billing.plans')
        value, row = s.InvoiceSettingsInput.model_validate(command.payload), _settings(db, lock=True)
        previous = _values(row, s.InvoiceSettings) if row is not None else None
        row = _save(db, command, row, m.InvoiceSettings(), value)
        history(db, actor, 'invoice_settings', row, value.reason)
        return {'record': _values(row, s.InvoiceSettings), 'previous': previous}
    require_permission(actor, 'billing.manage')
    value, row = s.BillingDetailsInput.model_validate(command.payload), _details(db, actor.organisation_id)
    previous = _values(row, s.BillingDetails) if row is not None else None
    row = _save(db, command, row, m.BillingDetails(organisation_id=actor.organisation_id), value)
    history(db, actor, 'billing_details', row, value.reason)
    return {'record': _values(row, s.BillingDetails), 'previous': previous}


def record_payment(db, actor, organisation, value):
    """Money that reached the seller's bank for one organisation. The caller has checked who records it and bound the
    transaction to that organisation; `actor` names a department there, which keeps the history."""
    require(db.scalar(select(func.count()).select_from(m.BillingInvoice).where(
        m.BillingInvoice.organisation_id == organisation.id)) > 0, 'NOTHING_TO_PAY',
        'This organisation has no invoice yet', 409)
    require(value.received_on <= _day(organisation), 'PAYMENT_DATE', 'Choose the day the money arrived, not a later one', 422)
    row, new = add_payment(db, organisation.id, RECORDED, value.reference.strip(), value.amount_minor, value.received_on)
    require(new, 'PAYMENT_RECORDED', f'A payment with the reference {row.reference} is already recorded', 409)
    history(db, actor, 'billing_payment', row, value.reason)

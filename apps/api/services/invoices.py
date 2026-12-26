"""Invoices, payments and the account they settle.

- A paid period is invoiced on its first day, by the change that starts it or by the worker. Issuing again finds the
  invoice already there, so it never bills a period twice.
- Changing plan during a period starts a new one, and its invoice takes off the days of the old one that were not used.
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
from .independence import today as local_today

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
        m.BillingInvoice.period_starts_on, m.BillingInvoice.agreement)))


def _lines(db, row, invoices, starts, day):
    """The plan, each active person, and the unused days of the period this one cuts short."""
    terms, lines = row.terms, []

    def line(description, quantity, unit):
        lines.append({'description': description, 'quantity': quantity, 'unit_minor': unit, 'amount_minor': quantity * unit})

    if terms['price_minor']:
        line(terms['name'], 1, terms['price_minor'])
    if terms['person_price_minor'] and (people := _count(db, row.organisation_id, 'people', day)):
        line('Active people', people, terms['person_price_minor'])
    before = next((old for old in reversed(invoices) if old.agreement < row.agreement), None)
    if before is not None and starts == row.activated_on and before.period_ends_on > starts:
        charged = sum(old['amount_minor'] for old in before.lines if old['amount_minor'] > 0)
        whole, unused = (before.period_ends_on - before.period_starts_on).days, (before.period_ends_on - starts).days
        if credit := _share(charged, unused, whole):
            line(f'{unused} unused days of invoice {before.number}', 1, -credit)
    return lines


def issue_due(db, organisation_id, day):
    """Issue every period that has started and has no invoice yet. Returns how many were issued."""
    row = _subscription(db, organisation_id, lock=True)
    if row is None or row.activated_on is None:
        return 0
    invoices = _invoices(db, organisation_id)
    latest = next((old for old in reversed(invoices) if old.agreement == row.agreement), None)
    starts = latest.period_ends_on if latest is not None else row.activated_on
    settings, issued = None, 0
    while starts <= day and (row.ends_on is None or starts < row.ends_on):
        # Its lock keeps the numbers in order without a gap, across every organisation.
        settings = settings or _settings(db, lock=True)
        if settings is None:
            return 0
        ends = period(row.activated_on, row.terms['interval'], starts)[1]
        lines = _lines(db, row, invoices, starts, day)
        if lines:
            subtotal = sum(line['amount_minor'] for line in lines)
            tax = _share(subtotal, settings.tax_rate_bp, 10_000)
            buyer = _details(db, organisation_id)
            invoice = m.BillingInvoice(organisation_id=organisation_id, number=f'{settings.number_prefix}{settings.next_number:06d}',
                agreement=row.agreement, period_starts_on=starts, period_ends_on=ends, issued_on=day,
                due_on=day + timedelta(days=settings.due_days), currency=row.terms['currency'], lines=lines,
                subtotal_minor=subtotal, tax_name=settings.tax_name, tax_rate_bp=settings.tax_rate_bp, tax_minor=tax,
                total_minor=subtotal + tax, seller=_values(settings, s.InvoiceParty),
                buyer=_values(buyer, s.InvoiceParty) if buyer is not None else
                      {'name': db.get(m.Organisation, organisation_id).name, 'address': '', 'tax_number': ''})
            settings.next_number += 1
            db.add(invoice)
            db.flush()
            invoices.append(invoice)
            issued += 1
        starts = ends
    return issued


def issue_for(db, organisation_id):
    """The worker's pass for one organisation, on that organisation's own day."""
    zone = ZoneInfo(db.get(m.Organisation, organisation_id).timezone)
    return issue_due(db, organisation_id, m.now().astimezone(zone).date())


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


def account(db, actor):
    require_permission(actor, 'billing.account')
    organisation_id, day = actor.organisation_id, local_today(db, actor.department_id)
    invoices, details = _invoices(db, organisation_id), _details(db, organisation_id)
    payments = list(db.scalars(select(m.BillingPayment).where(m.BillingPayment.organisation_id == organisation_id).order_by(
        m.BillingPayment.received_on.desc(), m.BillingPayment.created_at.desc(), m.BillingPayment.id)))
    row = _subscription(db, organisation_id)
    return {'organisation_name': db.get(m.Organisation, organisation_id).name, 'today': day,
            'currency': invoices[-1].currency if invoices else row.terms['currency'] if row is not None else None,
            'balance_minor': sum(row.total_minor for row in invoices) - sum(row.amount_minor for row in payments),
            'details': _values(details, s.BillingDetails) if details is not None else None,
            'invoices': settled(invoices, payments, day)[::-1],
            'payments': [_values(row, s.Payment) for row in payments]}


def settings_view(db, actor):
    require_permission(actor, 'billing.plans')
    row = _settings(db)
    return {'settings': _values(row, s.InvoiceSettings) if row is not None else None}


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
    if command.kind == 'billing.details.save':
        require_permission(actor, 'billing.manage')
        value, row = s.BillingDetailsInput.model_validate(command.payload), _details(db, actor.organisation_id)
        previous = _values(row, s.BillingDetails) if row is not None else None
        row = _save(db, command, row, m.BillingDetails(organisation_id=actor.organisation_id), value)
        history(db, actor, 'billing_details', row, value.reason)
        return {'record': _values(row, s.BillingDetails), 'previous': previous}
    require_permission(actor, 'billing.payments')
    value = s.PaymentInput.model_validate(command.payload)
    require(db.scalar(select(func.count()).select_from(m.BillingInvoice).where(
        m.BillingInvoice.organisation_id == actor.organisation_id)) > 0, 'NOTHING_TO_PAY',
        'This organisation has no invoice yet', 409)
    require(value.received_on <= local_today(db, actor.department_id), 'PAYMENT_DATE',
            'Choose the day the money arrived, not a later one', 422)
    row, new = add_payment(db, actor.organisation_id, RECORDED, value.reference.strip(), value.amount_minor, value.received_on)
    require(new, 'PAYMENT_RECORDED', f'A payment with the reference {row.reference} is already recorded', 409)
    history(db, actor, 'billing_payment', row, value.reason)
    return {'record': _values(row, s.Payment)}

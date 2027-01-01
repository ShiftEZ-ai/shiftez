"""Invoices, payments and the account they settle.

- A paid period is invoiced on its first day, by the change that starts it or by the worker. The subscription remembers
  up to which day it is invoiced, so no period is billed twice, and one that cost nothing is not billed later.
- Changing plan during a period starts a new one, and its invoice takes off the days of the old one that were not used,
  at the tax rate they were charged with. What the old plan still owed is invoiced first (billing.py).
- The days an organisation was paused all day are taken off when it is reactivated, unless that pause is billed: off the
  periods invoiced then, and as a credit for one invoiced before.
- An invoice is never edited. Payments and credits settle the oldest invoice first, so what is owed is always the sum
  of the invoices less the sum of the payments.
"""
from decimal import Decimal, ROUND_HALF_UP
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.data_crypto import configured_data_key
from apps.api.errors import require
from packages.contracts import schemas as s
from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT, maintenance_identity
from .audit_log import record_event
from .billing import _count, _subscription, period
from .common import history
from .organisations import first_department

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


def _charged(lines):
    return [line for line in lines if line['amount_minor'] > 0]


def _days(count, kind):
    return f"{count} {kind} day{'' if count == 1 else 's'}"


def _paused_days(paused, starts, ends):
    """How many days of a period lie in a pause: its first day, and the first day after it."""
    return max(0, (min(paused[1], ends) - max(paused[0], starts)).days) if paused else 0


def _lines(db, row, invoices, starts, ends, day, tax_rate_bp, paused):
    """The plan, each active person, the days paused, and the unused days of the period this one cuts short."""
    terms, lines = row.terms, []

    def line(description, quantity, unit, rate=tax_rate_bp):
        lines.append({'description': description, 'quantity': quantity, 'unit_minor': unit, 'amount_minor': quantity * unit,
                      'tax_rate_bp': rate})

    if terms['price_minor']:
        line(terms['name'], 1, terms['price_minor'])
    if terms['person_price_minor'] and (people := _count(db, row.organisation_id, 'people', day)):
        line('Active people', people, terms['person_price_minor'])
    if away := _paused_days(paused, starts, ends):
        whole = (ends - starts).days
        if away == whole:
            return []
        if credit := _share(sum(old['amount_minor'] for old in lines), away, whole):
            line(_days(away, 'paused'), 1, -credit)
    before = next((old for old in reversed(invoices) if old.agreement == row.agreement - 1 and _charged(old.lines)), None)
    if before is not None and starts == row.activated_on and before.period_ends_on > starts:
        charges = _charged(before.lines)
        whole = (before.period_ends_on - before.period_starts_on).days
        # A time zone moved back can put today before the period: never more than was charged.
        unused = min(whole, (before.period_ends_on - starts).days)
        if credit := _share(sum(old['amount_minor'] for old in charges), unused, whole):
            line(f"{_days(unused, 'unused')} of invoice {before.number}", 1, -credit, charges[0]['tax_rate_bp'])
    return lines


def _taxes(lines):
    """The tax at each rate the lines carry, highest first."""
    return [{'rate_bp': rate, 'amount_minor': _share(sum(line['amount_minor'] for line in lines if line['tax_rate_bp'] == rate),
                                                     rate, 10_000)}
            for rate in sorted({line['tax_rate_bp'] for line in lines}, reverse=True)]


def ready(db):
    """Whether a Developer has saved who invoices are from, so that they can be issued."""
    return _settings(db) is not None


def _issuer(db, organisation_id, actor):
    """Resolve attribution once, only when this batch actually issues something."""
    if actor is None:
        department = first_department(db, organisation_id)
        if department is None:
            raise ValueError('No department for invoice history')
        identity = maintenance_identity(db, m, select)
        actor = SimpleNamespace(identity_id=identity.id, department_id=department.id, organisation_id=organisation_id)
    else:
        department = db.get(m.Department, actor.department_id)
        if department is None or department.organisation_id != organisation_id or actor.organisation_id != organisation_id:
            raise ValueError('Invoice issuer does not belong to the billed organisation')
        # Recovery and system commands can supply the maintenance identity explicitly.
        identity = db.execute(select(m.Identity.issuer, m.Identity.subject, m.Identity.disabled)
                              .where(m.Identity.id == actor.identity_id)).one()
    if identity.issuer == MAINTENANCE_ISSUER:
        if identity.subject != MAINTENANCE_SUBJECT:
            raise ValueError('Unknown invoice maintenance identity')
        if not identity.disabled:
            raise ValueError('Invoice maintenance identity must be disabled')
    return actor


def _issue(db, row, settings, starts, ends, day, lines, issuer):
    subtotal = sum(line['amount_minor'] for line in lines)
    taxes = _taxes(lines)
    tax = sum(row['amount_minor'] for row in taxes)
    buyer = _details(db, row.organisation_id)
    invoice = m.BillingInvoice(organisation_id=row.organisation_id, number=f'{settings.number_prefix}{settings.next_number:06d}',
        agreement=row.agreement, period_starts_on=starts, period_ends_on=ends, issued_on=day,
        due_on=day + timedelta(days=settings.due_days), currency=row.terms['currency'], lines=lines,
        subtotal_minor=subtotal, tax_name=settings.tax_name, taxes=taxes, tax_minor=tax,
        total_minor=subtotal + tax, seller=_values(settings, s.InvoiceParty),
        buyer=_values(buyer, s.InvoiceParty) if buyer is not None else
              {'name': db.get(m.Organisation, row.organisation_id).name, 'address': '', 'tax_number': ''})
    settings.next_number += 1
    db.add(invoice)
    db.flush()
    credit = invoice.total_minor <= 0
    record_event(db, issuer, 'billing.credit.issue' if credit else 'billing.invoice.issue',
                 reason='Credit issued' if credit else 'Invoice issued', target_type='billing_invoice', target_id=invoice.id)
    return invoice


def pause_billed(db, organisation):
    """Whether this organisation pays for the days it is paused: what was chosen for this pause, else the invoice settings."""
    if organisation.pause_billed is not None:
        return organisation.pause_billed
    settings = _settings(db)
    return settings is not None and settings.bill_paused


def take_off_pause(db, organisation_id, paused_on, day, *, actor=None):
    """On reactivation: credit the paused days of a period already invoiced, then invoice the periods that started during
    the pause without theirs. The day of the pause and the day of the return were used, so they are not taken off."""
    row, paused = _subscription(db, organisation_id, lock=True), (paused_on + timedelta(days=1), day)
    if row is None or row.activated_on is None or paused[0] >= day:
        return
    issuer = None
    for old in _invoices(db, organisation_id):
        charges, away = _charged(old.lines), _paused_days(paused, old.period_starts_on, old.period_ends_on)
        if old.agreement != row.agreement or not charges or not away:
            continue
        credit = _share(sum(line['amount_minor'] for line in charges), away, (old.period_ends_on - old.period_starts_on).days)
        if credit:
            issuer = issuer or _issuer(db, organisation_id, actor)
            # Never the first day of the period: its own invoice has that one, and no two of an agreement share it.
            starts = max(paused[0], old.period_starts_on + timedelta(days=1))
            _issue(db, row, _settings(db, lock=True), starts, max(starts + timedelta(days=1), min(day, old.period_ends_on)), day, [
                {'description': f"{_days(away, 'paused')} of invoice {old.number}", 'quantity': 1, 'unit_minor': -credit,
                 'amount_minor': -credit, 'tax_rate_bp': charges[0]['tax_rate_bp']}], issuer)
    issue_due(db, organisation_id, day, paused, actor=actor)


def issue_due(db, organisation_id, day, paused=None, *, actor=None):
    """Issue every period that has started and is not invoiced yet, without the days of a pause that is not billed. Returns
    how many invoices were issued."""
    row = _subscription(db, organisation_id, lock=True)
    if row is None or row.activated_on is None:
        return 0
    invoices = _invoices(db, organisation_id)
    starts = row.invoiced_until or row.activated_on
    settings, issuer, issued = None, None, 0
    while starts <= day and (row.ends_on is None or starts < row.ends_on):
        # Its lock keeps the numbers in order without a gap, across every organisation.
        settings = settings or _settings(db, lock=True)
        if settings is None:
            return 0
        ends = period(row.activated_on, row.terms['interval'], starts)[1]
        lines = _lines(db, row, invoices, starts, ends, day, settings.tax_rate_bp, paused)
        if lines:
            issuer = issuer or _issuer(db, organisation_id, actor)
            invoices.append(_issue(db, row, settings, starts, ends, day, lines, issuer))
            issued += 1
        row.invoiced_until = starts = ends
    return issued


def _day(organisation):
    return m.now().astimezone(ZoneInfo(organisation.timezone)).date()


def issue_for(db, organisation_id):
    """The worker's pass for one organisation, on that organisation's own day. One paused since the pass began waits for its
    reactivation."""
    organisation = db.get(m.Organisation, organisation_id)
    return issue_due(db, organisation_id, _day(organisation)) if organisation.paused_at is None else 0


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
    from .departments import is_test_deployment
    require_permission(actor, 'billing.plans')
    row = _settings(db)
    return {'settings': _values(row, s.InvoiceSettings) if row is not None else None,
            'provider': provider_view(db), 'key_storage': configured_data_key(settings) is not None,
            'test_keys': is_test_deployment(settings)}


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

"""Invoices and payments: each period is billed once, each payment counts once, and the account always adds up."""
from datetime import date, timedelta
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services import invoices
from apps.worker import main as worker
from .test_billing_plans import REASON, choose, people, save_plan, shift_dates
from .test_organisation_isolation import OTHER, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from packages.contracts import schemas as s

SELLER = {"name": "Synthetic seller", "address": "1 Synthetic Street", "tax_number": "SYN-0001", "tax_name": "VAT",
          "tax_rate_bp": 1500, "due_days": 14, "number_prefix": "SYN-"}


def set_up(h, **changes):
    return h.command("operator", "billing.settings.save", {**SELLER, **changes, "reason": REASON})["record"]


def account(h, role="billing"):
    return h.get(role, "/api/billing/account")


def pay(h, amount, reference="SYNTHETIC-1", status=200, **changes):
    value = {"amount_minor": amount, "received_on": account(h, "operator")["today"], "reference": reference, "reason": REASON}
    return h.command("operator", "billing.payment.record", {**value, **changes}, status=status)


def run_worker(h):
    worker._invoices_issued.pop(h.app.state.engine, None)
    return worker.issue_invoices(h.app.state.engine)


def age(h, days):
    """As if everything so far had happened this many days earlier."""
    shift_dates(h, days)
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.BillingInvoice).order_by(m.BillingInvoice.period_starts_on)):
            for key in ("period_starts_on", "period_ends_on", "issued_on", "due_on"):
                setattr(row, key, getattr(row, key) - timedelta(days=days))


def test_a_paid_plan_is_invoiced_on_its_first_day_with_tax(h):
    set_up(h)
    h.command("billing", "billing.details.save", {"name": "Synthetic buyer", "tax_number": "SYN-0002", "reason": REASON})
    choose(h, save_plan(h))
    seen, count = account(h), people(h)
    invoice, = seen["invoices"]
    subtotal = 50000 + 1500 * count
    tax = (subtotal * 15 + 50) // 100
    assert (invoice["number"], invoice["status"]) == ("SYN-000001", "open")
    assert [(line["quantity"], line["amount_minor"]) for line in invoice["lines"]] == [(1, 50000), (count, 1500 * count)]
    assert (invoice["subtotal_minor"], invoice["tax_minor"], invoice["total_minor"]) == (subtotal, tax, subtotal + tax)
    assert invoice["seller"] == {key: SELLER[key] for key in ("name", "address", "tax_number")}
    assert invoice["buyer"] == {"name": "Synthetic buyer", "address": "", "tax_number": "SYN-0002"}
    assert date.fromisoformat(invoice["due_on"]) == date.fromisoformat(seen["today"]) + timedelta(days=14)
    assert seen["balance_minor"] == invoice["total_minor"]


def test_nothing_is_invoiced_for_a_trial_or_before_the_seller_is_known(h):
    plan = save_plan(h)
    choose(h, plan, trial=True)
    set_up(h)
    assert run_worker(h) == 0 and account(h)["invoices"] == []
    shift_dates(h, 20)
    assert run_worker(h) == 0, "an ended trial never becomes a charge"


def test_a_plan_chosen_before_the_seller_is_known_is_invoiced_afterwards(h):
    choose(h, save_plan(h))
    assert run_worker(h) == 0 and account(h)["invoices"] == []
    set_up(h)
    assert run_worker(h) == 1 and len(account(h)["invoices"]) == 1


def test_each_period_is_invoiced_once_however_often_the_worker_runs(h):
    set_up(h)
    choose(h, save_plan(h))
    assert run_worker(h) == run_worker(h) == 0
    age(h, 62)
    assert run_worker(h) == 2, "a worker that was away catches up"
    assert run_worker(h) == 0
    rows = account(h)["invoices"][::-1]
    assert [row["number"] for row in rows] == ["SYN-000001", "SYN-000002", "SYN-000003"]
    assert all(old["period_ends_on"] == new["period_starts_on"] for old, new in zip(rows, rows[1:]))


def test_a_paused_organisation_is_invoiced_when_it_is_active_again(h):
    set_up(h)
    choose(h, save_plan(h))
    age(h, 32)
    for paused, issued in ((m.now(), 0), (None, 1)):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Organisation, h.seed["organisation_id"]).paused_at = paused
        assert run_worker(h) == issued


def test_an_ended_plan_is_not_invoiced_again(h):
    set_up(h)
    row = choose(h, save_plan(h))["subscription"]
    h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], row["revision"])
    age(h, 40)
    assert run_worker(h) == 0 and len(account(h)["invoices"]) == 1


def test_changing_plan_gives_back_the_unused_days(h):
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, person_price_minor=0))
    first, = account(h)["invoices"]
    days = (date.fromisoformat(first["period_ends_on"]) - date.fromisoformat(first["period_starts_on"])).days
    age(h, 10)
    choose(h, save_plan(h, name="Smaller synthetic plan", price_minor=10000, person_price_minor=0))
    second = account(h)["invoices"][0]
    credit = round(50000 * (days - 10) / days)
    assert [line["amount_minor"] for line in second["lines"]] == [10000, -credit]
    assert second["status"] == "credit" and second["total_minor"] == 10000 - credit
    assert account(h)["balance_minor"] == 50000 + 10000 - credit
    pay(h, 50000)
    assert account(h)["balance_minor"] == 10000 - credit < 0
    age(h, 31)
    assert run_worker(h) == 1
    seen = account(h)
    assert seen["invoices"][0]["paid_minor"] == 10000 and seen["invoices"][0]["status"] == "paid"
    assert [line["amount_minor"] for line in seen["invoices"][0]["lines"]] == [10000], "the days are given back once"


def test_a_payment_counts_once_and_settles_the_oldest_invoice_first(h):
    set_up(h, tax_rate_bp=0)
    assert pay(h, 100, status=409)["error"]["code"] == "NOTHING_TO_PAY"
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 31)
    run_worker(h)
    assert [row["status"] for row in account(h)["invoices"]] == ["open", "overdue"]
    pay(h, 60000)
    assert [(row["paid_minor"], row["status"]) for row in account(h)["invoices"]] == [(10000, "open"), (50000, "paid")]
    assert pay(h, 60000, status=409)["error"]["code"] == "PAYMENT_RECORDED"
    assert pay(h, 1, "SYNTHETIC-2", status=422, received_on="2099-01-01")["error"]["code"] == "PAYMENT_DATE"
    pay(h, 0, "SYNTHETIC-3", status=422)
    pay(h, -60000, "SYNTHETIC-4")
    seen = account(h)
    assert seen["balance_minor"] == 100000 and len(seen["payments"]) == 2
    with transaction(h.app.state.engine, write=True) as db:
        args = (h.seed["organisation_id"], "provider", "late-report", 100000, date.fromisoformat(seen["today"]))
        assert [invoices.add_payment(db, *args)[1] for _ in range(3)] == [True, False, False]
    assert account(h)["balance_minor"] == 0


def test_the_audit_log_shows_an_admin_no_amount_or_bank_reference(h):
    set_up(h)
    choose(h, save_plan(h, price_minor=7654321, person_price_minor=0))
    pay(h, 7654321, "SYNTHETIC-BANK-REFERENCE")
    listed = [json.dumps(h.get("admin", "/api/audit" + group)) for group in ("", "?group=organisation", "?group=system")]
    assert "billing.payment.record" in listed[1]
    assert not any(text in page for page in listed for text in ("7654321", "SYNTHETIC-BANK-REFERENCE"))


def test_an_issued_invoice_keeps_what_it_said(h):
    first = set_up(h)
    choose(h, save_plan(h))
    before = account(h)["invoices"]
    h.command("operator", "billing.settings.save", {**SELLER, "name": "Renamed seller", "tax_rate_bp": 500, "reason": REASON},
              None, first["revision"])
    h.command("billing", "billing.details.save", {"name": "Renamed buyer", "reason": REASON})
    assert account(h)["invoices"] == before
    assert h.command("operator", "billing.settings.save", {**SELLER, "reason": REASON}, None, first["revision"], 409
                     )["error"]["code"] == "STALE_REVISION"


def test_an_invoiced_organisation_keeps_its_currency(h):
    set_up(h)
    choose(h, save_plan(h))
    assert choose(h, save_plan(h, name="Other currency", currency="USD"), status=409)["code"] == "PLAN_CURRENCY"


@pytest.mark.parametrize("role", ["admin", s.INSTALLATION_ADMIN_ROLE, "auditor", "staff"])
def test_only_billing_and_the_platform_read_the_account(h, role):
    assert h.get(role, "/api/billing/account", status=403)["error"]["code"] == "FORBIDDEN"


def test_only_the_side_that_receives_the_money_records_a_payment(h):
    payment = {"amount_minor": 1, "received_on": "2026-10-01", "reference": "SYNTHETIC-1", "reason": REASON}
    assert h.command("billing", "billing.payment.record", payment, status=403)["error"]["code"] == "FORBIDDEN"


def test_the_worker_invoices_each_organisation_on_its_own_account(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    with transaction(owner, write=True) as db:
        for person, department in ((h.seed["identities"]["admin"], h.seed["department_id"]),
                                   (other["identities"][OTHER + "admin"], other["department_id"])):
            db.add(m.RoleBinding(identity_id=person, department_id=department, role=s.BILLING_ROLE, starts_on=date(2020, 1, 1)))
        plan = m.BillingPlan(name="Synthetic plan", currency="SAR", interval="month", price_minor=50000,
                             limits={"people": None, "departments": None}, available=True)
        db.add(plan)
        db.flush()
        shown = {"id": plan.id, "revision": plan.revision}
    choose(h, shown, role="admin")
    choose(h, shown, role=OTHER + "admin")
    with transaction(owner, write=True) as db:
        db.add(m.InvoiceSettings(**SELLER))
    assert run_worker(h) == 2 and run_worker(h) == 0
    mine, theirs = account(h, "admin"), account(h, OTHER + "admin")
    assert {mine["invoices"][0]["number"], theirs["invoices"][0]["number"]} == {"SYN-000001", "SYN-000002"}
    assert len(mine["invoices"]) == len(theirs["invoices"]) == 1
    if owner.dialect.name != "postgresql":
        return
    for bound, visible in ((None, set()), (here, {here}), (there, {there})):
        with transaction(h.app.state.engine) as db:
            if bound:
                bind_organisation(db, bound)
            assert set(db.scalars(select(m.BillingInvoice.organisation_id))) == visible

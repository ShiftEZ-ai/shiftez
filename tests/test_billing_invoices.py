"""Invoices and payments: each period is billed once, each payment counts once, and the account always adds up."""
from datetime import date, timedelta
import json

import pytest
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import invoices, platform_organisations
from apps.worker import main as worker
from .test_billing_plans import PLAN, REASON, SELLER, choose, people, save_plan, shift_dates
from .test_organisation_isolation import OTHER, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from packages.contracts import schemas as s

TODAY = m.now().date()


def set_up(h, **changes):
    return h.command("operator", "billing.settings.save", {**SELLER, **changes, "reason": REASON})["record"]


def account(h, role="billing"):
    return h.get(role, "/api/billing/account")


def platform_path(h, organisation=None):
    return f"/api/platform/organisations/{organisation or h.seed['organisation_id']}"


def payment(h, amount, reference="SYNTHETIC-1", organisation=None, **changes):
    today = h.get("operator", platform_path(h, organisation) + "/billing")["today"]
    return {"amount_minor": amount, "received_on": today, "reference": reference, "reason": REASON, **changes}


def pay(h, amount, reference="SYNTHETIC-1", status=200, organisation=None, **changes):
    reply = h.client("operator").post(platform_path(h, organisation) + "/payments",
                                      json=payment(h, amount, reference, organisation, **changes))
    assert reply.status_code == status, reply.text
    return reply.json()


def run_worker(h):
    worker._invoices_issued.pop(h.app.state.engine, None)
    return worker.issue_invoices(h.app.state.engine)


def age(h, days):
    """As if everything so far had happened this many days earlier."""
    shift_dates(h, days)
    with transaction(h.app.state.engine, write=True) as db:
        guard = db.scalar(text("SELECT sql FROM sqlite_master WHERE name = 'billing_invoices_no_update'"))
        db.execute(text("DROP TRIGGER billing_invoices_no_update"))
        for row in db.scalars(select(m.BillingInvoice).order_by(m.BillingInvoice.period_starts_on)):
            for key in ("period_starts_on", "period_ends_on", "issued_on", "due_on"):
                setattr(row, key, getattr(row, key) - timedelta(days=days))
        db.flush()
        db.execute(text(guard))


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


def test_a_plan_with_a_price_waits_for_the_invoice_settings(h):
    """Until then its periods could not be invoiced, and a later change would lose them."""
    free, priced = save_plan(h, name="Free plan", price_minor=0, person_price_minor=0), save_plan(h)

    def ask(plan, seen=None, status=200):
        return h.command("billing", "billing.plan.choose", {"trial": False, "subscription_revision": seen, "reason": REASON},
                         plan["id"], plan["revision"], status)

    assert ask(priced, status=409)["error"]["code"] == "INVOICES_NOT_SET_UP"
    row = ask(free)["subscription"]
    set_up(h)
    ask(priced, row["revision"])
    assert len(account(h)["invoices"]) == 1


def test_changing_plan_first_invoices_what_the_old_one_owed(h):
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 70)
    choose(h, save_plan(h, name="Smaller synthetic plan", price_minor=10000, person_price_minor=0))
    rows = account(h)["invoices"][::-1]
    assert [row["lines"][0]["amount_minor"] for row in rows] == [50000, 50000, 50000, 10000]
    assert "unused days of invoice SYN-000003" in rows[-1]["lines"][1]["description"]


def test_a_period_that_cost_nothing_is_not_billed_later(h, monkeypatch):
    """A plan priced for each person, while nobody is active."""
    set_up(h)
    monkeypatch.setattr(invoices, "_count", lambda *args: 0)
    choose(h, save_plan(h, price_minor=0))
    age(h, 70)
    assert run_worker(h) == 0 and account(h)["invoices"] == []
    monkeypatch.undo()
    assert run_worker(h) == 0
    age(h, 31)
    assert run_worker(h) == 1


def test_unused_days_are_given_back_at_the_tax_rate_they_were_charged_with(h):
    row = set_up(h)
    choose(h, save_plan(h, person_price_minor=0))
    h.command("operator", "billing.settings.save", {**SELLER, "tax_rate_bp": 500, "reason": REASON}, None, row["revision"])
    choose(h, save_plan(h, name="Smaller synthetic plan", price_minor=10000, person_price_minor=0))
    second = account(h)["invoices"][0]
    assert second["taxes"] == [{"rate_bp": 1500, "amount_minor": -7500}, {"rate_bp": 500, "amount_minor": 500}]
    assert account(h)["balance_minor"] == 10500, "only the new plan is owed"


def test_no_more_is_given_back_than_was_charged(h):
    """A time zone moved back can put today before the first day of the period."""
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, person_price_minor=0))
    age(h, -1)
    choose(h, save_plan(h, name="Smaller synthetic plan", price_minor=10000, person_price_minor=0))
    assert account(h)["balance_minor"] == 10000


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
    assert "organisation.payment.record" in listed[1]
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
def test_only_the_billing_role_reads_its_account(h, role):
    assert h.get(role, "/api/billing/account", status=403)["error"]["code"] == "FORBIDDEN"


@pytest.mark.parametrize("role", ["billing", "admin", s.INSTALLATION_ADMIN_ROLE])
def test_only_the_side_that_receives_the_money_records_a_payment(h, role):
    value = payment(h, 1)
    assert h.client(role).post(platform_path(h) + "/payments", json=value).status_code == 403
    assert h.client(role).get(platform_path(h) + "/billing").status_code == 403


def billed_to(h, *, interval="month", activated="2027-01-01", invoiced_on="2027-01-01", tax=0):
    """A plan of 310.00 for each period, invoiced up to a day. Returns the organisation."""
    set_up(h, tax_rate_bp=tax)
    organisation = h.seed["organisation_id"]
    terms = {**PLAN, "price_minor": 31000, "person_price_minor": 0, "interval": interval}
    plan = save_plan(h, price_minor=31000, person_price_minor=0, interval=interval)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.OrganisationSubscription(organisation_id=organisation, plan_id=plan["id"], started_on=date.fromisoformat(activated),
                                          activated_on=date.fromisoformat(activated), terms=terms, agreement=1))
        db.flush()
        invoices.issue_due(db, organisation, date.fromisoformat(invoiced_on))
    return organisation


def after_pause(h, organisation, paused_on, day):
    with transaction(h.app.state.engine, write=True) as db:
        invoices.take_off_pause(db, organisation, date.fromisoformat(paused_on), date.fromisoformat(day))
    with transaction(h.app.state.engine) as db:
        return [(str(row.period_starts_on), str(row.period_ends_on), [line["amount_minor"] for line in row.lines])
                for row in db.scalars(select(m.BillingInvoice).order_by(m.BillingInvoice.number))][1:]


@pytest.mark.parametrize("paused_on, day, issued", [
    ("2027-01-10", "2027-01-10", []),
    ("2027-01-10", "2027-01-11", []),
    # Paused all day from the 11th to the 20th: ten of January's 31 days.
    ("2027-01-10", "2027-01-21", [("2027-01-11", "2027-01-21", [-10000])]),
    # The rest of January is credited, February is not invoiced at all, and March is without its first nine days.
    ("2027-01-10", "2027-03-10", [("2027-01-11", "2027-02-01", [-21000]), ("2027-03-01", "2027-04-01", [31000, -9000])]),
    # Back on the first day of a period: that period is whole.
    ("2027-01-10", "2027-03-01", [("2027-01-11", "2027-02-01", [-21000]), ("2027-03-01", "2027-04-01", [31000])]),
])
def test_paused_days_are_taken_off_what_a_plan_costs(h, paused_on, day, issued):
    organisation = billed_to(h)
    assert after_pause(h, organisation, paused_on, day) == issued
    with transaction(h.app.state.engine, write=True) as db:
        assert invoices.issue_due(db, organisation, date.fromisoformat(day)) == 0, "nothing skipped is invoiced later"


def test_a_period_invoiced_during_the_pause_is_credited_without_a_clash(h):
    organisation = billed_to(h, invoiced_on="2027-02-01")
    assert after_pause(h, organisation, "2027-01-31", "2027-02-05")[1:] == [("2027-02-02", "2027-02-05", [-4429])]
    assert after_pause(h, organisation, "2027-02-05", "2027-02-08")[2:] == [("2027-02-06", "2027-02-08", [-2214])]


def test_an_organisation_paused_during_the_workers_pass_is_not_invoiced(h):
    organisation = billed_to(h, activated=str(TODAY - timedelta(days=40)), invoiced_on=str(TODAY - timedelta(days=40)))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Organisation, organisation)
        row.paused_at = m.now()
        db.flush()
        assert invoices.issue_for(db, organisation) == 0
        row.paused_at = None
        db.flush()
        assert invoices.issue_for(db, organisation) == 1


def test_two_pauses_in_one_period_are_each_credited_once_at_its_own_tax_rate(h):
    organisation = billed_to(h, tax=1500)
    after_pause(h, organisation, "2027-01-02", "2027-01-05")
    rows = after_pause(h, organisation, "2027-01-05", "2027-01-08")
    assert rows == [("2027-01-03", "2027-01-05", [-2000]), ("2027-01-06", "2027-01-08", [-2000])]
    with transaction(h.app.state.engine) as db:
        credit = db.scalar(select(m.BillingInvoice).where(m.BillingInvoice.number == "SYN-000002"))
        assert credit.taxes == [{"rate_bp": 1500, "amount_minor": -300}] and credit.total_minor == -2300
        assert credit.lines[0]["description"] == "2 paused days of invoice SYN-000001"


def test_a_plan_changed_after_a_pause_still_gives_back_the_unused_days(h):
    """The credit for the pause is not mistaken for the invoice whose days are given back."""
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, price_minor=31000, person_price_minor=0))
    age(h, 10)
    after_pause(h, h.seed["organisation_id"], str(TODAY - timedelta(days=8)), str(TODAY - timedelta(days=5)))
    choose(h, save_plan(h, name="Smaller synthetic plan", price_minor=10000, person_price_minor=0))
    last = next(row for row in account(h)["invoices"] if row["lines"][0]["amount_minor"] == 10000)
    assert "unused days of invoice SYN-000001" in last["lines"][1]["description"]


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
        db.add(m.InvoiceSettings(**SELLER))
        for organisation in (here, there):
            db.add(m.OrganisationSubscription(organisation_id=organisation, plan_id=plan.id, started_on=TODAY, activated_on=TODAY,
                terms={key: getattr(plan, key) for key in s.PlanTerms.model_fields}, agreement=1))
    assert run_worker(h) == 2 and run_worker(h) == 0
    mine, theirs = account(h, "admin"), account(h, OTHER + "admin")
    assert {mine["invoices"][0]["number"], theirs["invoices"][0]["number"]} == {"SYN-000001", "SYN-000002"}
    assert len(mine["invoices"]) == len(theirs["invoices"]) == 1
    # A Developer reads and records for an organisation other than their own, and only that one's balance changes.
    assert h.get("operator", platform_path(h, there) + "/billing") == theirs
    assert pay(h, 57500, organisation=there)["balance_minor"] == 0
    assert account(h, "admin") == mine and account(h, OTHER + "admin")["invoices"][0]["status"] == "paid"
    # The same reference in two organisations represents two independent entries and two local receipts.
    for organisation, amount, role, expected in ((there, -300, OTHER + "admin", -300), (here, -750, "admin", 56750)):
        path = platform_path(h, organisation) + "/billing"
        payload = {"kind": "credit_note", "amount_minor": amount, "reference": "SHARED-REF",
                   "issued_on": mine["today"], "reason": REASON}
        result = h.client("operator").post(path + "/adjustments", json=payload)
        assert result.status_code == 200, result.text
        summary = h.get("operator", path + "/reconciliation")
        assert summary == h.get(role, "/api/billing/reconciliation")
        assert summary["reconciled"] and summary["balance_minor"] == expected
        assert summary["adjustments"] == {"count": 1, "amount_minor": amount}
        with transaction(owner) as db:
            event = db.scalars(select(m.AuditEvent).where(
                m.AuditEvent.correlation_id == result.headers["x-correlation-id"])).one()
            assert event.organisation_id == db.get(m.Department, event.department_id).organisation_id == organisation
            assert event.target_id == result.json()["adjustments"][0]["id"]
    assert account(h, OTHER + "admin")["balance_minor"] == -300
    # Not even the owner of the database edits or deletes what was issued or received.
    for statement in ("UPDATE billing_invoices SET total_minor = 0", "DELETE FROM billing_invoices",
                      "UPDATE billing_payments SET amount_minor = 1", "DELETE FROM billing_payments",
                      "UPDATE billing_adjustments SET amount_minor = -1", "DELETE FROM billing_adjustments"):
        with pytest.raises(DBAPIError, match="immutable billing_"), transaction(owner, write=True) as db:
            db.execute(text(statement))
    if owner.dialect.name != "postgresql":
        return
    for bound, visible in ((None, set()), (here, {here}), (there, {there})):
        with transaction(h.app.state.engine) as db:
            if bound:
                bind_organisation(db, bound)
            assert set(db.scalars(select(m.BillingInvoice.organisation_id))) == visible
            assert set(db.scalars(select(m.BillingAdjustment.organisation_id))) == visible


def test_finalized_invoice_keeps_explicit_billing_identity_snapshots(h):
    set_up(h)
    details = h.command("billing", "billing.details.save", {
        "name": "Synthetic buyer", "address": "Synthetic billing address", "tax_number": "VAT-SYN-001",
        "reason": REASON})
    choose(h, save_plan(h, person_price_minor=0))
    before = account(h)["invoices"][0]
    assert (before["billing_address"], before["vat_tax_id"]) == ("Synthetic billing address", "VAT-SYN-001")

    h.command("billing", "billing.details.save", {
        "name": "Changed synthetic buyer", "address": "Changed address", "tax_number": "VAT-SYN-002",
        "reason": REASON}, revision=details["record"]["revision"])
    after = account(h)["invoices"][0]
    assert (after["billing_address"], after["vat_tax_id"]) == ("Synthetic billing address", "VAT-SYN-001")


def credit_note(h):
    return {"kind": "credit_note", "amount_minor": -1000, "issued_on": account(h)["today"],
            "reference": "SYNTHETIC-CREDIT-1", "reason": REASON}


def test_credit_note_adjustment_is_idempotent_and_reconciles(h):
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, person_price_minor=0))
    invoice_total = account(h)["invoices"][0]["total_minor"]
    payload = {**credit_note(h), "reason": "Synthetic private correction 683912"}
    response = h.client("operator").post(platform_path(h) + "/billing/adjustments", json=payload)
    assert response.status_code == 200, response.text
    seen = response.json()
    assert seen["adjustments"] == [{"kind": "credit_note", "issued_on": payload["issued_on"],
                                    "amount_minor": -1000, "currency": "SAR",
                                    "reference": payload["reference"], "reason": payload["reason"],
                                    "id": seen["adjustments"][0]["id"]}]
    assert seen["balance_minor"] == invoice_total - 1000
    assert seen["invoices"][0]["paid_minor"] == 1000
    for retry in (payload, {**payload, "reference": "  " + payload["reference"] + "  ", "kind": "adjustment"}):
        duplicate = h.client("operator").post(platform_path(h) + "/billing/adjustments", json=retry)
        assert duplicate.status_code == 409 and duplicate.json()["error"]["code"] == "BILLING_ADJUSTMENT_RECORDED"
        assert payload["reference"] not in duplicate.text
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "billing.adjustment.record")).one()
        assert (event.target_type, event.target_id) == ("billing_adjustment", seen["adjustments"][0]["id"])
        assert event.actor_id == h.seed["identities"]["operator"]
        assert event.outcome == "success" and event.correlation_id == response.headers["x-correlation-id"]
        assert event.detail == {"platform": True, "kind": "credit_note"}
        assert event.reason == "Billing adjustment recorded"
    audit = json.dumps(h.get("admin", "/api/audit?group=organisation"))
    assert "billing.adjustment.record" in audit
    assert payload["reference"] not in audit and payload["reason"] not in audit
    assert h.client("operator").get("/api/billing/reconciliation").status_code == 403
    assert h.client("billing").get(platform_path(h) + "/billing/reconciliation").status_code == 403

    summary = h.get("billing", "/api/billing/reconciliation")
    assert h.get("operator", platform_path(h) + "/billing/reconciliation") == summary
    assert h.get("admin", platform_path(h) + "/billing/reconciliation", status=403)["error"]["code"] == "FORBIDDEN"
    assert summary["invoices"] == {"count": 1, "amount_minor": invoice_total}
    assert summary["payments"] == {"count": 0, "amount_minor": 0}
    assert summary["adjustments"] == {"count": 1, "amount_minor": -1000}
    assert summary["costs_minor"] is None and summary["balance_minor"] == invoice_total - 1000
    assert summary["reconciled"] is True
    with pytest.raises(DBAPIError, match="immutable billing_adjustments"), transaction(h.app.state.engine, write=True) as db:
        db.execute(text("INSERT OR REPLACE INTO billing_adjustments SELECT * FROM billing_adjustments"))


@pytest.mark.parametrize("credit,debit,payment,refund,expected", [
    (40, 0, 0, 0, [(40, "overdue"), (0, "open")]),
    (100, 0, 0, 0, [(100, "paid"), (0, "open")]),
    (150, 20, 0, 0, [(100, "paid"), (30, "open")]),
    (150, 20, 70, 0, [(100, "paid"), (100, "paid")]),
    (150, 20, 70, 120, [(80, "overdue"), (0, "open")]),
    (250, 0, 0, 0, [(100, "paid"), (100, "paid")]),
])
def test_signed_adjustments_settle_oldest_first(credit, debit, payment, refund, expected):
    day = date(2026, 2, 1)
    bills = [m.BillingInvoice(total_minor=100, due_on=due, buyer={"name": "Legacy buyer"})
             for due in (date(2026, 1, 1), day)]
    payments = [m.BillingPayment(amount_minor=value) for value in (payment, -refund) if value]
    entries = [m.BillingAdjustment(amount_minor=value) for value in (-credit, debit) if value]
    rows = invoices.settled(bills, payments, day, entries)
    assert [(row["paid_minor"], row["status"]) for row in rows] == expected
    assert rows[0]["billing_address"] == rows[0]["vat_tax_id"] == ""


def test_negative_invoice_and_credit_note_are_allocated_once_from_frozen_buyer():
    day = date(2026, 2, 1)
    buyer = {"name": "Legacy buyer", "address": "Original address", "tax_number": "VAT-OLD"}
    bills = [m.BillingInvoice(total_minor=value, buyer=buyer, due_on=day) for value in (100, -60, 100)]
    rows = invoices.settled(bills, [], day, [m.BillingAdjustment(amount_minor=-60)])
    assert [(row["paid_minor"], row["status"]) for row in rows] == [(100, "paid"), (0, "credit"), (20, "open")]
    assert (rows[0]["billing_address"], rows[0]["vat_tax_id"]) == ("Original address", "VAT-OLD")


def test_adjustment_input_normalizes_references_and_requires_signed_amounts():
    value = dict(kind="credit_note", reference=" ＳYN-1 ", reason=REASON, issued_on="2026-02-01", amount_minor=-100)
    assert s.BillingAdjustmentInput(**value).reference == "SYN-1"
    for bad in ({"amount_minor": 1}, {"amount_minor": 0}, {"amount_minor": True}, {"kind": "adjustment", "amount_minor": 0},
                {"reference": "  "}, {"reference": "a\x00b"}, {"reference": "a\nb"}, {"reference": "a" * 121}):
        with pytest.raises(ValidationError):
            s.BillingAdjustmentInput(**{**value, **bad})


def test_credit_before_first_invoice_pins_currency_and_clears_overdue_balance(h):
    payload = {**credit_note(h), "amount_minor": -50000}
    path = platform_path(h) + "/billing/adjustments"
    assert h.client("operator").post(path, json=payload).json()["error"]["code"] == "NO_BILLING_CURRENCY"
    set_up(h, tax_rate_bp=0)
    choose(h, save_plan(h, name="Free", person_price_minor=0, price_minor=0))
    before = h.client("operator").post(path, json=payload).json()
    assert before["invoices"] == [] and before["balance_minor"] == -50000
    assert choose(h, save_plan(h, name="Other currency", currency="USD"), status=409)["code"] == "PLAN_CURRENCY"
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 20)
    seen = account(h)
    assert seen["balance_minor"] == 0 and seen["invoices"][0]["status"] == "paid"
    debit = {**payload, "kind": "adjustment", "amount_minor": 500, "reference": "SYN-DEBIT"}
    seen = h.client("operator").post(path, json=debit).json()
    assert seen["balance_minor"] == 500 and seen["invoices"][0]["status"] == "overdue"
    assert pay(h, 500)["invoices"][0]["status"] == "paid"
    refunded = pay(h, -400, "SYN-REFUND")
    assert refunded["balance_minor"] == 400 and refunded["invoices"][0]["paid_minor"] == 49600
    summary = h.get("billing", "/api/billing/reconciliation")
    assert summary["reconciled"] and summary["balance_minor"] == 400
    with transaction(h.app.state.engine) as db:
        assert invoices.balance(db, h.seed["organisation_id"]) == 400


def test_adjustment_and_audit_commit_together(h, monkeypatch):
    choose(h, save_plan(h))
    before = account(h)

    def fail(*args, **kwargs):
        raise Problem(409, "AUDIT_UNAVAILABLE", "Synthetic failure")

    monkeypatch.setattr(platform_organisations, "record_event", fail)
    reply = h.client("operator").post(platform_path(h) + "/billing/adjustments", json=credit_note(h))
    assert reply.status_code == 409 and reply.json()["error"]["code"] == "AUDIT_UNAVAILABLE"
    assert account(h) == before


@pytest.mark.parametrize("missing", ["invoice_components", "payment_receipt", "payment_history", "adjustment_target"])
def test_independent_evidence_can_disprove_reconciliation(h, missing):
    choose(h, save_plan(h))
    owner = h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        if missing == "invoice_components":
            # Opposite errors would cancel if only the aggregate totals were compared.
            for agreement, total in ((2, 101), (3, 99)):
                db.add(m.BillingInvoice(organisation_id=owner, number=f"SYN-{agreement}", agreement=agreement,
                    period_starts_on=TODAY, period_ends_on=TODAY + timedelta(days=1), issued_on=TODAY, due_on=TODAY,
                    currency="SAR", lines=[], subtotal_minor=100, tax_name="VAT", taxes=[], tax_minor=0,
                    total_minor=total, seller={}, buyer={}))
        elif missing == "payment_receipt":
            invoices.add_payment(db, owner, "provider", "SYN-UNVERIFIED", 100, TODAY)
        elif missing == "payment_history":
            invoices.add_payment(db, owner, invoices.RECORDED, "SYN-NO-HISTORY", 100, TODAY)
            db.add(m.AuditEvent(department_id=h.seed["department_id"], actor_id=h.seed["identities"]["operator"],
                action="organisation.payment.record", target_id=owner, reason=REASON, detail={}, correlation_id=m.uid()))
        else:
            invoices.add_adjustment(db, owner, s.BillingAdjustmentInput(
                kind="credit_note", amount_minor=-100, reference="SYN-A", reason=REASON, issued_on=TODAY))
            db.add(m.AuditEvent(organisation_id=owner, department_id=h.seed["department_id"],
                actor_id=h.seed["identities"]["operator"], action="billing.adjustment.record",
                target_type="billing_adjustment", target_id=m.uid(), outcome="success", reason=REASON,
                detail={"kind": "credit_note"}, correlation_id=m.uid()))
    assert h.get("billing", "/api/billing/reconciliation")["reconciled"] is False


@pytest.mark.parametrize("amount,reference", [(1, "POSITIVE"), (0, "ZERO"), (-1, "  ")])
def test_database_rejects_invalid_credit_notes(h, amount, reference):
    with pytest.raises(DBAPIError, match="ck_billing_adjustments_"), transaction(h.app.state.engine, write=True) as db:
        db.add(m.BillingAdjustment(organisation_id=h.seed["organisation_id"], kind="credit_note", issued_on=TODAY,
                                   amount_minor=amount, currency="SAR", reference=reference, reason=REASON))
        db.flush()

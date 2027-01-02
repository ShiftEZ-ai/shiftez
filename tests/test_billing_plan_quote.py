"""A plan change quote previews the next invoice without performing any part of the change."""
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import invoices
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .governance_support import identity
from .test_billing_invoices import account, run_worker, set_up
from .test_billing_plans import REASON, SELLER, add_person, choose, legacy_subscription, people, save_plan
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def path(plan):
    return s.BILLING_PLAN_QUOTE.format(plan_id=plan["id"])


def evidence(plan, row):
    return {"plan_revision": plan["revision"], "subscription_id": row["id"], "subscription_revision": row["revision"]}


def quote(h, plan, row, status=200, **changes):
    response = h.client("billing").get(path(plan), params={**evidence(plan, row), **changes})
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "no-store"
    assert "set-cookie" not in response.headers
    return response.json() if status == 200 else response.json()["error"]["code"]


def compare_choice(h, plan, row, shown):
    """Compare with the invoice actually issued, separately from any balance already on the account."""
    previous = account(h)
    chosen = choose(h, plan, seen=row["revision"])["subscription"]
    current = account(h)
    assert len(current["invoices"]) == len(previous["invoices"]) + 1
    first = current["invoices"][0]
    assert first["number"] == f"SYN-{len(current['invoices']):06d}"
    assert shown["plan_id"] == chosen["plan_id"] == plan["id"]
    assert {key: shown[key] for key in evidence(plan, row)} == evidence(plan, row)
    for key in ("period_starts_on", "period_ends_on"):
        assert shown[key] == chosen[key] == first[key]
    assert shown["currency"] == first["currency"]
    assert shown["charges_minor"] == sum(max(0, line["amount_minor"]) for line in first["lines"])
    assert shown["unused_credit_minor"] == -sum(min(0, line["amount_minor"]) for line in first["lines"])
    assert shown["tax_minor"] == first["tax_minor"]
    assert shown["amount_minor"] == first["total_minor"] == current["balance_minor"] - previous["balance_minor"]
    return first


@pytest.mark.unit
@pytest.mark.parametrize("rate, expected_tax", [(1500, -1), (500, -2)])
def test_credit_rounds_half_up_before_tax_grouping(rate, expected_tax):
    # Half of 21 rounds to 11. At one rate, round 15% of (4 - 11) once.
    # At two rates, round 5% of 4 and 15% of -11 separately.
    previous = SimpleNamespace(number="SYN-1", period_starts_on=date(2027, 2, 1), period_ends_on=date(2027, 3, 1),
                               lines=[{"amount_minor": 21, "tax_rate_bp": 1500}])
    terms = {"name": "Example", "price_minor": 2, "person_price_minor": 1}
    lines = invoices._lines(terms, 2, previous, date(2027, 2, 15), date(2028, 2, 15), rate)
    assert [line["amount_minor"] for line in lines] == [2, 2, -11]
    totals = invoices._totals(lines)
    assert totals["tax_minor"] == expected_tax
    assert totals["total_minor"] == -7 + expected_tax


@pytest.mark.unit
@pytest.mark.parametrize("price, per_person, people, previous, pending", [
    (0, 0, 3, 0, False),
    (0, 100, 0, 0, False),
    (0, 100, 1, 0, True),
    (0, 0, 3, 3100, True),  # credit alone, even though the old invoice has since expired
    (100, 0, 3, 3100, True),  # zero total, but both the charge and the credit must be issued
    (0, 0, 3, 1, False),  # one unused day rounds to zero
])
def test_only_periods_with_invoice_lines_block_quotes(monkeypatch, price, per_person, people, previous, pending):
    activated = date(2026, 1, 31)
    terms = {"name": "Current", "interval": "month", "price_minor": price, "person_price_minor": per_person}
    row = SimpleNamespace(organisation_id="synthetic", agreement=2, activated_on=activated, ends_on=None,
                          invoiced_until=None, terms=terms)

    def prior_charge(db, organisation_id, agreement, starts):
        if previous and agreement == 1 and starts == activated:
            return SimpleNamespace(number="SYN-1", period_starts_on=date(2026, 1, 1), period_ends_on=date(2026, 2, 1),
                                   lines=[{"amount_minor": previous, "tax_rate_bp": 1500}])

    monkeypatch.setattr(invoices, "_previous_charge", prior_charge)
    target = {"name": "Next", "price_minor": 0, "person_price_minor": 0}
    rate = 1500 if price or per_person else None
    args = (None, row, target, people, date(2027, 1, 1), date(2027, 2, 1), rate)
    if pending:
        with pytest.raises(Problem) as refused:
            invoices.quote_amounts(*args)
        assert (refused.value.status, refused.value.code) == (409, "INVOICES_PENDING")
    else:
        assert invoices.quote_amounts(*args) == {
            "charges_minor": 0, "unused_credit_minor": 0, "tax_minor": 0, "amount_minor": 0,
        }
    assert row.invoiced_until is None


def test_mid_period_downgrade_quotes_the_full_new_year_less_unused_old_month(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2027, 1, 1, 12, tzinfo=UTC))
    seller = set_up(h)
    row = choose(h, save_plan(h, price_minor=50000, person_price_minor=0))["subscription"]
    # 23:30 UTC is already the 11th in the synthetic organisation.
    instant = freeze_clock(monkeypatch, datetime(2027, 1, 10, 23, 30, tzinfo=UTC))
    h.clients.clear()
    h.command("operator", "billing.settings.save", {**SELLER, "tax_rate_bp": 500, "reason": REASON},
              revision=seller["revision"])
    plan = save_plan(h, name="Smaller yearly plan", interval="year", price_minor=10000, person_price_minor=0)
    shown = quote(h, plan, row)
    # Multiplying the NEW price by 21/31 gave +6,774. The actual invoice is a credit.
    assert shown == {
        **evidence(plan, row), "plan_id": plan["id"], "quoted_at": instant.isoformat().replace("+00:00", "Z"),
        "period_starts_on": "2027-01-11", "period_ends_on": "2028-01-11", "currency": "SAR",
        "charges_minor": 10000, "unused_credit_minor": 33871, "tax_minor": -4581, "amount_minor": -28452,
    }
    first = compare_choice(h, plan, row, shown)
    assert first["taxes"] == [{"rate_bp": 1500, "amount_minor": -5081, "amount_minor_exact": "-5081"},
                              {"rate_bp": 500, "amount_minor": 500, "amount_minor_exact": "500"}]


def test_quote_recomputes_people_and_tax_at_unchanged_revisions(h, monkeypatch):
    start = freeze_clock(monkeypatch)
    settings = set_up(h, tax_rate_bp=0)
    old_people = people(h)
    row = choose(h, save_plan(h, price_minor=0, person_price_minor=200))["subscription"]
    plan = save_plan(h, name="By person", price_minor=100, person_price_minor=300)
    first = quote(h, plan, row)
    assert first["amount_minor"] == 100 + old_people * 100
    add_person(h)
    h.command("operator", "billing.settings.save", {**SELLER, "tax_rate_bp": 1000, "reason": REASON},
              revision=settings["revision"])
    freeze_clock(monkeypatch, start + timedelta(seconds=1))
    second = quote(h, plan, row)
    assert first["quoted_at"] != second["quoted_at"]
    assert first["unused_credit_minor"] == second["unused_credit_minor"] == old_people * 200
    assert second["charges_minor"] == 100 + (old_people + 1) * 300
    assert second["tax_minor"] == second["charges_minor"] // 10
    compare_choice(h, plan, row, second)


@pytest.mark.parametrize("when, credit", [
    ("2028-01-31", 29000),  # first day
    ("2028-02-28", 1000),  # last day before the leap-day renewal
    ("2028-02-29", 0),  # the old plan was set to end, so no renewal
])
def test_ending_subscription_boundaries_and_month_end(h, monkeypatch, when, credit):
    freeze_clock(monkeypatch, datetime(2028, 1, 31, 12, tzinfo=UTC))
    set_up(h, tax_rate_bp=0)
    row = choose(h, save_plan(h, price_minor=29000, person_price_minor=0))["subscription"]
    row = h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], row["revision"])["subscription"]
    freeze_clock(monkeypatch, datetime.fromisoformat(when + "T12:00:00+00:00"))
    h.clients.clear()
    plan = save_plan(h, name="Next plan", price_minor=29000, person_price_minor=0)
    shown = quote(h, plan, row)
    assert shown["unused_credit_minor"] == credit
    assert shown["amount_minor"] == 29000 - credit
    compare_choice(h, plan, row, shown)


def test_unissued_periods_block_the_quote_until_the_worker_catches_up(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2027, 1, 1, 12, tzinfo=UTC))
    set_up(h, tax_rate_bp=0)
    row = choose(h, save_plan(h, price_minor=31000, person_price_minor=0))["subscription"]
    plan = save_plan(h, name="No charge", price_minor=0, person_price_minor=0)
    freeze_clock(monkeypatch, datetime(2027, 3, 1, 12, tzinfo=UTC))
    h.clients.clear()
    before = account(h)
    assert quote(h, plan, row, 409) == "INVOICES_PENDING"
    assert account(h) == before
    assert run_worker(h) == 2
    shown = quote(h, plan, row)
    assert shown["amount_minor"] == -31000
    compare_choice(h, plan, row, shown)


@contextmanager
def assert_no_writes(engine):
    writes = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().split()[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"} or "FOR UPDATE" in statement:
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", capture)
    try:
        yield
    finally:
        event.remove(engine, "before_cursor_execute", capture)
    assert writes == []


def test_free_plan_change_needs_no_invoice_settings_or_worker(h, monkeypatch):
    freeze_clock(monkeypatch)
    first = save_plan(h, price_minor=0, person_price_minor=0)
    plan = save_plan(h, name="Another free plan", price_minor=0, person_price_minor=0)
    payload = {"trial": False, "subscription_revision": None, "reason": REASON}
    row = h.command("billing", "billing.plan.choose", payload, first["id"], first["revision"])["subscription"]
    assert h.get("operator", "/api/billing/settings")["settings"] is None
    before = account(h)
    with assert_no_writes(h.app.state.engine):
        shown = quote(h, plan, row)
    assert shown["charges_minor"] == shown["unused_credit_minor"] == shown["tax_minor"] == shown["amount_minor"] == 0
    assert account(h) == before
    assert h.get("billing", "/api/billing")["subscription"] == row
    chosen = h.command("billing", "billing.plan.choose", {**payload, "subscription_revision": row["revision"]},
                       plan["id"], plan["revision"])["subscription"]
    assert chosen["plan_id"] == shown["plan_id"] == plan["id"]
    assert account(h)["invoices"] == []
    assert h.get("operator", "/api/billing/settings")["settings"] is None

    # The same empty period must not block a priced quote once invoicing is configured.
    priced = save_plan(h, name="Paid plan", price_minor=1000, person_price_minor=0)
    assert quote(h, priced, chosen, 409) == "INVOICES_NOT_SET_UP"
    set_up(h, tax_rate_bp=500)
    shown = quote(h, priced, chosen)
    assert (shown["charges_minor"], shown["tax_minor"], shown["amount_minor"]) == (1000, 50, 1050)


def test_quote_never_writes_even_when_session_activity_is_due(h, monkeypatch):
    instant = freeze_clock(monkeypatch)
    row = choose(h, save_plan(h))["subscription"]
    plan = save_plan(h, name="New plan")
    before = account(h)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        session = db.scalar(select(m.Session).where(m.Session.identity_id == h.seed["identities"]["billing"]))
        session.last_active_at = instant - timedelta(minutes=2)
    with assert_no_writes(engine):
        assert quote(h, plan, row) == quote(h, plan, row)
        assert quote(h, plan, row, 409, subscription_revision=row["revision"] + 1) == "STALE_REVISION"
    assert account(h) == before
    assert h.get("billing", "/api/billing")["subscription"] == row


def test_subscription_evidence_is_required_and_prices_cannot_be_supplied(h):
    plan = save_plan(h)
    client = h.client("billing")
    assert quote(h, plan, {"id": m.uid(), "revision": 1}, 404) == "NOT_FOUND"
    row = choose(h, plan, trial=True)["subscription"]
    params = evidence(plan, row)
    for key in params:
        assert client.get(path(plan), params={k: v for k, v in params.items() if k != key}).status_code == 422
    for changes in ({"plan_revision": 0}, {"subscription_revision": -1}, {"price_minor": 1}, {"tax_rate_bp": 0},
                    {"organisation_id": m.uid()}, {"trial": True}, {"plan_revision": [2, 1]}):
        assert quote(h, plan, row, 422, **changes) == "SCHEMA_INVALID"
    assert quote(h, plan, row, 409) == "INVOICES_NOT_SET_UP"
    set_up(h)
    shown = quote(h, plan, row)
    assert shown["unused_credit_minor"] == 0
    compare_choice(h, plan, row, shown)
    assert quote(h, plan, row, 409) == "STALE_REVISION"


def test_ineligible_choice_and_quote_return_the_same_refusal(h):
    current = save_plan(h)
    row = choose(h, current)["subscription"]
    changed = save_plan(h, name="Changed price")
    save_plan(h, changed["id"], changed["revision"], price_minor=42)
    assert people(h) > 1
    for plan, code in (
        (current, "PLAN_UNCHANGED"),
        (changed, "STALE_REVISION"),
        (save_plan(h, name="Hidden", available=False), "PLAN_UNAVAILABLE"),
        (save_plan(h, name="Too small", limits={"people": 1}), "PLAN_TOO_SMALL"),
        (save_plan(h, name="Different currency", currency="USD"), "PLAN_CURRENCY"),
    ):
        assert quote(h, plan, row, 409) == code
        assert choose(h, plan, status=409)["code"] == code


def test_quote_reads_saved_terms_as_the_choice_does(h):
    plan, row = legacy_subscription(h, trial=False)
    # Period quotas missing from an older agreement are not a change of plan.
    assert quote(h, plan, row, 409) == choose(h, plan, status=409)["code"] == "PLAN_UNCHANGED"
    other = save_plan(h, name="Other plan", price_minor=60000)
    assert quote(h, other, row)["charges_minor"] >= 60000
    with transaction(h.app.state.engine, write=True) as db:
        saved = db.get(m.OrganisationSubscription, row["id"])
        saved.terms = {key: value for key, value in saved.terms.items() if key != "person_price_minor"}
    assert quote(h, other, row, 409) == "SUBSCRIPTION_TERMS_INVALID"
    assert choose(h, other, seen=row["revision"], status=409)["code"] == "SUBSCRIPTION_TERMS_INVALID"


def test_equal_revisions_do_not_share_credits_or_people_across_organisations(tenants, monkeypatch):  # noqa: F811
    h, _, other, _ = tenants
    freeze_clock(monkeypatch)
    role = OTHER + "billing"
    identity(h, role, ["billing"], department=other["department_id"])
    set_up(h, tax_rate_bp=0)
    mine = choose(h, save_plan(h, price_minor=10000, person_price_minor=0))["subscription"]
    theirs = choose(h, save_plan(h, name="Other plan", price_minor=40000, person_price_minor=0), role=role)["subscription"]
    assert mine["revision"] == theirs["revision"]
    plan = save_plan(h, name="Shared plan", price_minor=0, person_price_minor=100)
    assert quote(h, plan, mine)["amount_minor"] == people(h) * 100 - 10000
    assert quote(h, plan, theirs, 404) == "NOT_FOUND"
    client = h.client(role)
    assert client.get(path(plan), params=evidence(plan, mine)).status_code == 404
    assert client.get(path(plan), params=evidence(plan, theirs)).json()["amount_minor"] == 200 - 40000
    for denied in ("admin", "operator", "staff"):
        assert h.client(denied).get(path(plan), params=evidence(plan, mine)).status_code == 403

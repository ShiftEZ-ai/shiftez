"""Plans, trials and limits: chosen with consent, kept to one organisation, and never in the way of existing work."""
from datetime import date, timedelta
import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.serialization import record
from apps.api.services.billing import period, status
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .governance_support import identity
from .test_department_create import name_test_administrators, payload as department_payload, token
from .test_organisation_isolation import OTHER, create_sibling_department, tenants  # noqa: F401 (two organisations on SQLite and PostgreSQL)
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

REASON = "Synthetic billing change"
PLAN_WITHOUT_LIMITS = {"name": "Synthetic plan", "currency": "SAR", "interval": "month", "price_minor": 50000,
                       "person_price_minor": 1500, "trial_days": 14, "available": True}
PLAN = {**PLAN_WITHOUT_LIMITS, "limits": {"people": 50, "departments": 5}}


def save_plan(h, target=None, revision=None, status=200, **changes):
    reply = h.command("operator", "billing.plan.save", {**PLAN, **changes, "reason": REASON}, target, revision, status)
    return reply["record"] if status == 200 else reply["error"]


SELLER = {"name": "Synthetic seller", "address": "1 Synthetic Street", "tax_number": "SYN-0001", "tax_name": "VAT",
          "tax_rate_bp": 1500, "due_days": 14, "number_prefix": "SYN-"}


def ready(h):
    """Save the invoice settings, which a plan with a price needs, unless the test has."""
    with transaction(h.app.state.engine, write=True) as db:
        if db.scalar(select(m.InvoiceSettings.id)) is None:
            db.add(m.InvoiceSettings(**SELLER))


def choose(h, plan, *, trial=False, role="billing", status=200, seen=..., revision=None):
    if not trial:
        ready(h)
    if seen is ...:
        current = h.get(role, "/api/billing")["subscription"]
        seen = current and current["revision"]
    reply = h.command(role, "billing.plan.choose", {"trial": trial, "subscription_revision": seen, "reason": REASON},
                      plan["id"], revision or plan["revision"], status)
    return reply if status == 200 else reply["error"]


def add_person(h, name="Fictional new colleague", status=200, role="admin"):
    reply = h.command(role, "catalogue.create", {"catalogue": "people", "value": {"display_name": name},
                                                 "reason": REASON}, status=status)
    return reply if status == 200 else reply["error"]


def shift_dates(h, days):
    """As if the subscription had been taken this many days earlier."""
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.OrganisationSubscription))
        for key in ("started_on", "trial_ends_on", "activated_on", "invoiced_until", "ends_on"):
            if (value := getattr(row, key)) is not None:
                setattr(row, key, value - timedelta(days=days))


def today_of(h):
    return date.fromisoformat(h.get("billing", "/api/billing")["today"])


def people(h):
    return h.get("billing", "/api/billing")["usage"]["people"]["used"]


def test_without_a_subscription_nothing_is_limited(h):
    seen = h.get("billing", "/api/billing")
    assert (seen["status"], seen["subscription"], seen["plans"], seen["trial_available"]) == ("none", None, [], True)
    assert all(row["limit"] is None for row in seen["usage"].values())
    add_person(h)
    assert people(h) == seen["usage"]["people"]["used"] + 1


def test_a_trial_ends_on_its_day_without_becoming_a_paid_plan(h):
    plan = save_plan(h)
    reply = choose(h, plan, trial=True)
    today = today_of(h)
    assert reply["status"] == "trial" and reply["subscription"]["trial_ends_on"] == str(today + timedelta(days=14))
    assert reply["subscription"]["period_starts_on"] is None
    add_person(h, "Fictional colleague in the trial")
    shift_dates(h, 13)
    assert h.get("billing", "/api/billing")["status"] == "trial"
    shift_dates(h, 1)
    seen = h.get("billing", "/api/billing")
    assert seen["status"] == "trial_ended" and seen["subscription"]["period_starts_on"] is None
    assert not seen["trial_available"]
    refused = add_person(h, "Fictional colleague after the trial", status=409)
    assert refused["code"] == "PLAN_ENDED" and "trial has ended" in refused["message"]
    assert people(h) == seen["usage"]["people"]["used"]
    assert choose(h, plan, trial=True, status=409)["code"] == "TRIAL_UNAVAILABLE"
    # Everything already there keeps working: a rota is still written.
    h.shift(h.workspace())
    assert choose(h, plan)["status"] == "active"
    add_person(h, "Fictional colleague on the plan")


def test_a_limit_stops_growth_and_nothing_else(h):
    used = people(h)
    plan = save_plan(h, limits={"people": used + 1, "departments": None})
    choose(h, plan)
    person = add_person(h)["record"]
    refused = add_person(h, "Fictional colleague too many", status=409)
    assert refused["code"] == "PLAN_LIMIT_REACHED"
    assert f"allows {used + 1} active people" in refused["message"] and "Billing manager" in refused["message"]
    assert people(h) == used + 1
    leave = h.command("admin", "catalogue.update", {"catalogue": "people", "value": {**person_values(person), "active": False},
                                                    "reason": REASON}, person["id"], person["revision"])["record"]
    replacement = add_person(h, "Fictional replacement")["record"]
    back = h.command("admin", "catalogue.update", {"catalogue": "people", "value": {**person_values(leave), "active": True},
                                                   "reason": REASON}, leave["id"], leave["revision"], 409)
    assert back["error"]["code"] == "PLAN_LIMIT_REACHED"
    h.command("admin", "catalogue.update", {"catalogue": "people", "value": {**person_values(replacement),
              "display_name": "Fictional renamed colleague"}, "reason": REASON}, replacement["id"], replacement["revision"])


def person_values(row):
    return {key: row[key] for key in ("display_name", "active")}


def save_person(h, row, status=200, role="admin", **changes):
    value = {key: row[key] for key in ("display_name", "active", "inactive_from")} | changes
    reply = h.command(role, "catalogue.update", {"catalogue": "people", "value": value, "reason": REASON}, row["id"],
                      row["revision"], status)
    return reply["record"] if status == 200 else reply["error"]["code"]


def test_someone_with_a_later_leaving_date_counts_as_added(h):
    leaves = str(today_of(h) + timedelta(days=400))
    dated = {"display_name": "Fictional dated leaver", "active": False, "inactive_from": leaves}
    add = {"catalogue": "people", "value": dated, "reason": REASON}
    former = save_person(h, add_person(h, "Fictional former colleague")["record"], active=False)
    used = people(h)
    choose(h, save_plan(h, limits={"people": used + 1, "departments": None}))
    person = h.command("admin", "catalogue.create", add)["record"]
    assert people(h) == used + 1
    assert h.command("admin", "catalogue.create", add, status=409)["error"]["code"] == "PLAN_LIMIT_REACHED"
    assert save_person(h, former, 409, inactive_from=leaves) == "PLAN_LIMIT_REACHED"
    # Moving or clearing the leaving date of someone who already counts adds nobody.
    person = save_person(h, person, inactive_from=str(today_of(h) + timedelta(days=500)))
    save_person(h, person, active=True, inactive_from=None)
    assert people(h) == used + 1


def test_after_the_trial_a_slip_can_be_put_back_but_nobody_is_added(h):
    leaves = str(today_of(h) + timedelta(days=60))
    plan = save_plan(h)
    leaving = save_person(h, add_person(h, "Fictional leaver")["record"], active=False, inactive_from=leaves)
    colleague = add_person(h, "Fictional colleague switched off by mistake")["record"]
    former = h.command("admin", "catalogue.create", {"catalogue": "people", "reason": REASON, "value": {
        "display_name": "Fictional former colleague", "active": False}})["record"]
    choose(h, plan, trial=True)
    shift_dates(h, 14)
    used = people(h)
    save_person(h, leaving, active=True, inactive_from=None)
    off = save_person(h, colleague, active=False)
    assert people(h) == used - 1
    save_person(h, off, active=True)
    assert people(h) == used
    # A leaving date of today is not enough: this person never counted.
    former = save_person(h, former, inactive_from=str(today_of(h)))
    assert save_person(h, former, 409, active=True) == "PLAN_ENDED"
    assert people(h) == used


def test_a_slip_is_read_from_the_history_of_every_department_the_person_belongs_to(h, monkeypatch):
    sibling = create_sibling_department(h)["id"]
    identity(h, "home_admin", ["admin"])  # a sign-in of one department, so that signing in again asks for none
    identity(h, "sibling_admin", ["admin"], department=sibling)
    choose(h, save_plan(h), trial=True)
    person = add_person(h, "Fictional shared colleague")["record"]
    with transaction(h.app.state.engine, write=True) as db:
        rank = m.Category(department_id=sibling, name="Synthetic sibling rank", starts_on=date(2020, 1, 1))
        db.add(rank); db.flush()
        db.add(m.Membership(department_id=sibling, person_id=person["id"], category_id=rank.id, starts_on=date(2020, 1, 1)))
    shift_dates(h, 14)
    # The other department's slip is put back at once, although only this one saved the person before.
    off = save_person(h, person, role="sibling_admin", active=False)
    back = save_person(h, off, role="sibling_admin", active=True)
    # Someone it switched off weeks ago is not a slip here, although this department last saw them active.
    off = save_person(h, back, role="sibling_admin", active=False)
    freeze_clock(monkeypatch, m.now() + timedelta(days=40))
    h.clients.clear()
    assert save_person(h, off, 409, role="home_admin", active=True) == "PLAN_ENDED"


def test_an_admin_sees_in_the_audit_log_that_a_plan_was_chosen_but_not_its_price(h):
    plan = save_plan(h, price_minor=1234567)
    choose(h, plan)
    listed = h.get("admin", "/api/audit?group=organisation")
    assert "billing.plan.choose" in json.dumps(listed) and "billing.plan.save" not in json.dumps(listed)
    for group in ("", "?group=system", "?group=organisation"):
        assert "1234567" not in json.dumps(h.get("admin", "/api/audit" + group))


def test_the_departments_limit_stops_another_department_in_its_preview_and_its_save(h):
    name_test_administrators(h)
    choose(h, save_plan(h, limits={"people": None, "departments": 2}), trial=True)
    value = department_payload(h, name="Fictional extra department (test)", reason=REASON)

    def refused_preview():
        reply = h.client("operator").post("/api/commands/preview", json={"kind": "department.create", "payload": value})
        return reply.status_code, reply.json()["error"]["code"]

    seen = token(h, value)
    with transaction(h.app.state.engine, write=True) as db:  # another department arrives after the preview
        db.add(m.Department(organisation_id=h.seed["organisation_id"], name="Second department (test)"))
    refused = h.command("operator", "department.create", value, expected_fingerprint=seen, status=409)
    assert refused["error"]["code"] == "PLAN_LIMIT_REACHED"
    assert refused_preview() == (409, "PLAN_LIMIT_REACHED")
    shift_dates(h, 14)
    assert refused_preview() == (409, "PLAN_ENDED")
    assert h.get("billing", "/api/billing")["usage"]["departments"]["used"] == 2


def test_an_installation_admin_sees_and_revokes_the_billing_manager_they_appointed(h):
    row = h.command(s.INSTALLATION_ADMIN_ROLE, "role.grant", {"identity_id": h.seed["identities"]["staff"],
        "role": s.BILLING_ROLE, "starts_on": "2020-01-01", "reason": REASON})["record"]
    seen = h.get(s.INSTALLATION_ADMIN_ROLE, "/api/access")["bindings"]
    assert row["id"] in {binding["id"] for binding in seen}
    assert {binding["role"] for binding in seen} <= {s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE}
    h.command(s.INSTALLATION_ADMIN_ROLE, "role.revoke", {"reason": REASON}, row["id"], row["revision"])


def test_a_plan_smaller_than_the_organisation_is_refused(h):
    small = save_plan(h, limits={"people": 1})
    refused = choose(h, small, status=409)
    assert refused["code"] == "PLAN_TOO_SMALL" and f"has {people(h)}" in refused["message"]
    assert h.get("billing", "/api/billing")["status"] == "none"


@pytest.mark.parametrize("change, expected", [
    ({}, {"people": None, "departments": None, "solver_jobs": 12, "ai_jobs": 8, "api_jobs": 30}),
    ({"limits": {"people": 60}}, {"people": 60, "departments": None, "solver_jobs": 12, "ai_jobs": 8, "api_jobs": 30}),
    ({"limits": {"ai_jobs": None, "api_jobs": 40}},
     {"people": None, "departments": None, "solver_jobs": 12, "ai_jobs": None, "api_jobs": 40}),
])
def test_plan_edits_keep_omitted_job_quotas_for_future_agreements(h, change, expected):
    limits = {**PLAN["limits"], "solver_jobs": 12, "ai_jobs": 8, "api_jobs": 30}
    plan = save_plan(h, limits=limits)
    agreed = choose(h, plan, trial=True)["subscription"]
    payload = {**PLAN_WITHOUT_LIMITS, **change, "description": "Revised", "reason": REASON}
    reply = h.command("operator", "billing.plan.save", payload, plan["id"], plan["revision"])
    edited = reply["record"]
    assert reply["previous"] == plan
    assert edited == {**plan, "revision": plan["revision"] + 1, "description": "Revised", "limits": expected}
    assert save_plan(h, plan["id"], plan["revision"], status=409)["code"] == "STALE_REVISION"
    seen = h.get("billing", "/api/billing")
    assert seen["plans"] == [edited] and seen["subscription"] == agreed
    renewed = choose(h, edited, trial=True)["subscription"]
    assert renewed["terms"]["limits"] == expected
    undo = {key: value for key, value in reply["previous"].items() if key not in ("id", "revision")}
    restored = save_plan(h, edited["id"], edited["revision"], **undo)
    assert restored == {**plan, "revision": edited["revision"] + 1}
    assert h.get("billing", "/api/billing")["subscription"] == renewed


def test_new_plans_without_limits_default_to_unlimited(h):
    reply = h.command("operator", "billing.plan.save", {**PLAN_WITHOUT_LIMITS, "reason": REASON})
    assert reply["previous"] is None
    assert reply["record"]["limits"] == dict.fromkeys(s.PlanLimitValues.model_fields)


def test_nobody_agrees_to_a_price_they_did_not_see(h):
    plan = save_plan(h)
    dearer = save_plan(h, plan["id"], plan["revision"], price_minor=90000)
    assert choose(h, plan, status=409)["code"] == "STALE_REVISION"
    choose(h, dearer)
    save_plan(h, plan["id"], dearer["revision"], price_minor=99000, limits={"people": 1}, available=False)
    kept = h.get("billing", "/api/billing")
    assert kept["subscription"]["terms"]["price_minor"] == 90000 and kept["usage"]["people"]["limit"] == 50
    assert kept["plans"] == []
    hidden = h.get("operator", "/api/billing/plans")["plans"][0]
    assert choose(h, hidden, status=409)["code"] == "PLAN_UNAVAILABLE"


def test_a_repeated_or_outdated_choice_changes_nothing(h):
    plan, other = save_plan(h), save_plan(h, name="Second synthetic plan", price_minor=70000)
    body = {"trial": False, "subscription_revision": None, "reason": REASON}
    ready(h)
    first = h.command("billing", "billing.plan.choose", body, plan["id"], plan["revision"], key="synthetic-choice-1")
    again = h.command("billing", "billing.plan.choose", body, plan["id"], plan["revision"], key="synthetic-choice-1")
    assert again["subscription"] == first["subscription"]
    assert choose(h, other, seen=None, status=409)["code"] == "STALE_REVISION"
    assert choose(h, plan, status=409)["code"] == "PLAN_UNCHANGED"
    assert h.get("billing", "/api/billing")["subscription"] == first["subscription"]


def legacy_subscription(h, *, trial):
    plan = save_plan(h)
    subscription = choose(h, plan, trial=trial)["subscription"]
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.OrganisationSubscription, subscription["id"])
        # Agreements made before period quotas stored only the people and department limits.
        row.terms = {**row.terms, "limits": PLAN["limits"]}
    return plan, subscription


def choice_state(h):
    with transaction(h.app.state.engine) as db:
        return {
            "subscription": record(db.scalar(select(m.OrganisationSubscription))),
            "invoices": set(db.scalars(select(m.BillingInvoice.id))),
            "next_number": db.scalar(select(m.InvoiceSettings.next_number)),
            "history": set(db.scalars(select(m.DefinitionHistory.id).where(
                m.DefinitionHistory.kind == "organisation_subscription"))),
            "audit": set(db.scalars(select(m.AuditEvent.id).where(m.AuditEvent.action == "billing.plan.choose"))),
            "receipts": set(db.scalars(select(m.CommandReceipt.id).where(
                m.CommandReceipt.command_kind == "billing.plan.choose"))),
        }


@pytest.mark.parametrize("trial", [True, False])
def test_omitted_period_quotas_do_not_start_a_new_agreement(h, trial):
    plan, row = legacy_subscription(h, trial=trial)
    if not trial:
        h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], row["revision"])
    shift_dates(h, 1)
    before = choice_state(h)
    assert before["subscription"]["terms"]["limits"] == PLAN["limits"]
    assert len(before["invoices"]) == (0 if trial else 1)
    assert choose(h, plan, trial=trial, status=409)["code"] == "PLAN_UNCHANGED"
    assert choice_state(h) == before


@pytest.mark.parametrize("change", ["quota", "price", "conversion"])
def test_a_legacy_agreement_can_still_change(h, change):
    plan, row = legacy_subscription(h, trial=change == "conversion")
    if change == "quota":
        plan = save_plan(h, plan["id"], plan["revision"], limits={**plan["limits"], "solver_jobs": 7})
    elif change == "price":
        plan = save_plan(h, plan["id"], plan["revision"], price_minor=60000)
    reply = choose(h, plan)
    assert reply["status"] == "active"
    assert reply["subscription"]["revision"] == row["revision"] + 1
    assert reply["subscription"]["terms"] == {key: plan[key] for key in s.PlanTerms.model_fields}
    state = choice_state(h)
    assert state["subscription"]["agreement"] == len(state["invoices"]) == (1 if change == "conversion" else 2)


@pytest.mark.parametrize("field, value", [
    ("limits", ...), ("person_price_minor", ...), ("limits", {"solver_jobs": True}), ("limits", {"unknown_quota": 2}),
])
def test_invalid_saved_terms_cannot_be_overwritten_by_a_plan_choice(h, field, value):
    plan = save_plan(h)
    row = choose(h, plan)["subscription"]
    with transaction(h.app.state.engine, write=True) as db:
        saved = db.get(m.OrganisationSubscription, row["id"])
        terms = dict(saved.terms)
        if value is ...:
            del terms[field]
        else:
            terms[field] = value
        saved.terms = terms
    before = choice_state(h)
    assert choose(h, plan, seen=row["revision"], status=409)["code"] == "SUBSCRIPTION_TERMS_INVALID"
    assert choice_state(h) == before


def test_ending_a_plan_keeps_it_to_the_end_of_the_period_and_can_be_taken_back(h):
    row = choose(h, save_plan(h))["subscription"]
    ended = h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], row["revision"])
    assert ended["status"] == "active" and ended["subscription"]["ends_on"] == row["period_ends_on"]
    ended = ended["subscription"]
    kept = h.command("billing", "billing.subscription.resume", {"reason": REASON}, row["id"], ended["revision"])["subscription"]
    assert kept["ends_on"] is None
    h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], kept["revision"])
    shift_dates(h, 31)
    assert h.get("billing", "/api/billing")["status"] == "ended"
    assert add_person(h, status=409)["code"] == "PLAN_ENDED"


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_only_the_billing_role_sees_or_changes_the_plan(h, role):
    plan = save_plan(h)
    if role not in h.seed["identities"] and role not in {s.INSTALLATION_ADMIN_ROLE, s.BILLING_ROLE}:
        identity(h, role, [role])
    billing, plans = role == s.BILLING_ROLE, role == "operator"
    assert h.client(role).get("/api/billing").status_code == (200 if billing else 403)
    assert h.client(role).get("/api/billing/plans").status_code == (200 if plans else 403)
    choose(h, plan, role=role, seen=None, status=200 if billing else 403)
    h.command(role, "billing.plan.save", {**PLAN, "reason": REASON}, status=200 if plans else 403)


def test_an_admin_cannot_give_themselves_the_billing_role(h):
    payload = {"identity_id": h.seed["identities"]["admin"], "role": s.BILLING_ROLE, "starts_on": "2020-01-01",
               "reason": REASON}
    refused = h.command("admin", "role.grant", payload, status=403)["error"]
    assert "Installation admin" in refused["message"]
    h.command(s.INSTALLATION_ADMIN_ROLE, "role.grant", payload)
    assert h.get("admin", "/api/billing")["status"] == "none"


@pytest.mark.parametrize("change", [{"price_minor": -1}, {"price_minor": 1.5}, {"currency": "riyal"}, {"interval": "week"},
                                    {"trial_days": 366}, {"limits": {"people": 0}}, {"limits": {"rotas": 3}}, {"name": ""}])
def test_malformed_plans_are_refused(h, change):
    save_plan(h, status=422, **change)
    assert h.get("operator", "/api/billing/plans")["plans"] == []


def test_every_change_is_audited(h):
    plan = save_plan(h)
    row = choose(h, plan)["subscription"]
    h.command("billing", "billing.subscription.end", {"reason": REASON}, row["id"], row["revision"])
    with transaction(h.app.state.engine) as db:
        invoice = db.scalars(select(m.BillingInvoice.id)).one()
        found = [(event.action, event.target_id, event.reason) for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.startswith("billing.")).order_by(m.AuditEvent.seq))]
    assert found == [("billing.plan.save", plan["id"], REASON), ("billing.invoice.issue", invoice, "Invoice issued"),
                     ("billing.plan.choose", plan["id"], REASON),
                     ("billing.subscription.end", row["id"], REASON)]


def test_one_organisations_plan_never_reaches_another(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    here, there = h.seed["organisation_id"], other["organisation_id"]
    with transaction(owner, write=True) as db:
        for person, department in ((h.seed["identities"]["admin"], h.seed["department_id"]),
                                   (other["identities"][OTHER + "admin"], other["department_id"])):
            db.add(m.RoleBinding(identity_id=person, department_id=department, role=s.BILLING_ROLE,
                                 starts_on=date(2020, 1, 1)))
        plan = m.BillingPlan(**{**PLAN, "limits": {"people": None, "departments": None}})
        db.add(plan); db.flush()
        shown = {"id": plan.id, "revision": plan.revision}
    mine = choose(h, shown, role="admin")["subscription"]
    seen = h.get(OTHER + "admin", "/api/billing")
    assert (seen["status"], seen["subscription"], seen["usage"]["people"]["used"]) == ("none", None, 2)
    refused = h.command(OTHER + "admin", "billing.subscription.end", {"reason": REASON}, mine["id"], mine["revision"], 404)
    assert refused["error"]["code"] == "NOT_FOUND"
    choose(h, shown, role=OTHER + "admin", trial=True)
    assert h.get("admin", "/api/billing")["subscription"] == mine
    if owner.dialect.name != "postgresql":
        return
    for bound, visible in ((None, set()), (here, {here}), (there, {there})):
        with transaction(h.app.state.engine) as db:
            if bound:
                bind_organisation(db, bound)
            assert set(db.scalars(text("SELECT organisation_id FROM organisation_subscriptions"))) == visible
            with pytest.raises(DBAPIError) as error, db.begin_nested():
                db.execute(text("INSERT INTO organisation_subscriptions (id, revision, created_at, organisation_id, plan_id,"
                                " terms, started_on, activated_on) VALUES ('synthetic', 1, now(), :org, :plan, '{}',"
                                " current_date, current_date)"), {"org": here if bound == there else there, "plan": shown["id"]})
            assert error.value.orig.sqlstate == "42501"
            db.rollback()


@pytest.mark.parametrize("anchor, interval, day, expected", [
    ("2026-01-31", "month", "2026-02-27", ("2026-01-31", "2026-02-28")),
    ("2026-01-31", "month", "2026-02-28", ("2026-02-28", "2026-03-31")),
    ("2026-01-31", "month", "2026-03-31", ("2026-03-31", "2026-04-30")),
    ("2028-02-29", "year", "2029-02-27", ("2028-02-29", "2029-02-28")),
    ("2026-05-10", "year", "2026-05-10", ("2026-05-10", "2027-05-10")),
    ("2026-11-15", "month", "2027-01-20", ("2027-01-15", "2027-02-15")),
])
def test_a_period_never_drifts_after_a_short_month(anchor, interval, day, expected):
    assert period(date.fromisoformat(anchor), interval, date.fromisoformat(day)) == tuple(map(date.fromisoformat, expected))


def test_status_follows_the_dates():
    day = date(2026, 5, 10)
    row = m.OrganisationSubscription(trial_ends_on=day)
    assert status(None, day) == "none" and status(row, day) == "trial_ended" and status(row, day - timedelta(1)) == "trial"
    row.activated_on = day
    assert status(row, day) == "active"
    row.ends_on = day + timedelta(1)
    assert status(row, day) == "active" and status(row, day + timedelta(1)) == "ended"

def test_an_installation_admin_of_another_organisation_cannot_appoint_a_billing_manager_here(tenants):  # noqa: F811
    h, owner, other, _ = tenants
    h.client("coordinator")  # signed in here before holding a role in both organisations
    grant = {"identity_id": h.seed["identities"]["staff"], "role": s.BILLING_ROLE, "starts_on": "2020-01-01", "reason": REASON}
    for department, status in ((other["department_id"], 403), (h.seed["department_id"], 200)):
        with transaction(owner, write=True) as db:
            db.add(m.RoleBinding(identity_id=h.seed["identities"]["coordinator"], department_id=department,
                                 role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
        h.command("coordinator", "role.grant", grant, status=status)

"""Invoice evidence follows the financial row, including credits and worker catch-up."""
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import invoices
from packages.domain.time import aware
from scripts import manage, system_command
from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT
from .clock_support import freeze_clock
from .test_billing_invoices import account, age, run_worker, set_up
from .test_billing_plans import PLAN, REASON, choose, save_plan
from .test_platform_organisations import harbour, owner_engine, platform, post, runtime  # noqa: F401
from .test_support_access import ask, decide, enter

ISSUED = "billing.invoice.issue"
CREDIT = "billing.credit.issue"
LOG = "/api/audit?group=organisation"


def evidence(db):
    return list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.in_((ISSUED, CREDIT))).order_by(m.AuditEvent.seq)))


def test_free_periods_advance_without_issuance_evidence(h):
    set_up(h)
    choose(h, save_plan(h, price_minor=0, person_price_minor=0))
    age(h, 70)
    assert run_worker(h) == 0
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.BillingInvoice.id)) is None
        assert evidence(db) == []


def test_foreign_department_cannot_own_invoice_history(h):
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 40)
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        other = m.Organisation(name="Other organisation", timezone="UTC")
        db.add(other)
        db.flush()
        department = m.Department(organisation_id=other.id, name="Other department")
        db.add(department)
        db.flush()
        actor = SimpleNamespace(identity_id=h.seed["identities"]["billing"], department_id=department.id,
                                organisation_id=h.seed["organisation_id"])
    with pytest.raises(ValueError, match="Invoice issuer"), transaction(engine, write=True) as db:
        invoices.issue_due(db, actor.organisation_id, m.now().date(), actor=actor)
    with transaction(engine) as db:
        assert len(evidence(db)) == 1
        assert db.scalar(select(m.InvoiceSettings.next_number)) == 2


def test_plan_choice_audits_each_actual_document_once_including_old_periods(h):
    set_up(h)
    first = save_plan(h, price_minor=7654321, person_price_minor=0)
    body = {"trial": False, "subscription_revision": None, "reason": REASON}
    for _ in range(2):
        h.command("billing", "billing.plan.choose", body, first["id"], first["revision"], key="synthetic-invoice-choice")
    age(h, 40)
    cheaper = save_plan(h, name="Synthetic replacement", price_minor=100, person_price_minor=0)
    assert choose(h, cheaper, seen=None, status=409)["code"] == "STALE_REVISION"
    assert len(account(h)["invoices"]) == 1  # rejected after issuing the overdue period
    choose(h, cheaper)
    original, overdue, credit = account(h)["invoices"][::-1]
    assert credit["status"] == "credit"
    with transaction(h.app.state.engine) as db:
        events = evidence(db)
        assert [(e.action, e.target_id) for e in events] == [
            (ISSUED, original["id"]), (ISSUED, overdue["id"]), (CREDIT, credit["id"])]
        commands = dict(db.execute(select(m.AuditEvent.target_id, m.AuditEvent.request_id).where(
            m.AuditEvent.action == "billing.plan.choose")).all())
        assert [e.request_id for e in events] == [commands[first["id"]], commands[cheaper["id"]], commands[cheaper["id"]]]
        for e in events:
            assert (e.actor_id, e.department_id, e.organisation_id) == (
                h.seed["identities"]["billing"], h.seed["department_id"], h.seed["organisation_id"])
            assert (e.target_type, e.outcome, e.schema_version) == ("billing_invoice", "success", 1)
            assert e.trace_id and e.request_id and e.correlation_id
            assert e.detail == {} and e.before_summary is e.after_summary is None
            assert e.reason == ("Credit issued" if e.action == CREDIT else "Invoice issued")
    h.get("staff", LOG, status=403)
    for path in (LOG, "/api/audit.csv?group=organisation", "/api/audit.jsonl?group=organisation"):
        response = h.client("auditor").get(path)
        assert response.status_code == 200 and "Credit issued" in response.text and "Invoice issued" in response.text
        for private in ("7654321", first["name"], cheaper["name"], original["number"], original["tax_name"],
                        *original["seller"].values(), original["buyer"]["name"]):
            assert private not in response.text


@pytest.mark.parametrize("path, actions", [
    ("worker", [ISSUED]), ("recovery", [CREDIT, ISSUED]), ("plan", [ISSUED]),
])
def test_enabled_maintenance_cannot_issue_and_disabled_retry_succeeds(h, monkeypatch, path, actions):
    now = freeze_clock(monkeypatch)
    engine, organisation = h.app.state.engine, h.seed["organisation_id"]
    set_up(h)
    plan = save_plan(h, person_price_minor=0)
    if path == "plan":
        monkeypatch.setenv("ROTA_ENV", "test")
        monkeypatch.setenv("DATABASE_URL", h.settings.database_url)
        monkeypatch.delenv("DATABASE_URL_FILE", raising=False)
    else:
        choose(h, plan)
        age(h, 40)
    with transaction(engine, write=True) as db:
        maintenance = system_command.maintenance_identity(db, m, select)
        maintenance.disabled = False
        if path == "recovery":
            org = db.get(m.Organisation, organisation)
            org.paused_at, org.paused_reason, org.pause_billed = now - timedelta(days=35), REASON, False

    def issue():
        if path == "recovery":
            manage.reactivate_organisation(h.settings.database_url, organisation, REASON)
        elif path == "plan":
            system_command.run([{
                "kind": "billing.plan.choose", "target_id": plan["id"], "expected_revision": plan["revision"],
                "payload": {"trial": False, "subscription_revision": None, "reason": REASON},
            }], "synthetic-plan-choice")
        else:
            with transaction(engine, write=True) as db:
                invoices.issue_for(db, organisation)

    def state():
        with transaction(engine) as db:
            org = db.get(m.Organisation, organisation)
            return (org.paused_at, org.paused_reason, org.pause_billed, db.scalar(select(m.InvoiceSettings.next_number)),
                    db.execute(select(m.OrganisationSubscription.__table__)).all(),
                    set(db.scalars(select(m.BillingInvoice.id))), set(db.scalars(select(m.AuditEvent.id))),
                    set(db.scalars(select(m.CommandReceipt.id))))

    before = state()
    with pytest.raises(ValueError, match="Invoice maintenance identity must be disabled"):
        issue()
    assert state() == before
    with transaction(engine, write=True) as db:
        db.get(m.Identity, maintenance.id).disabled = True
    issue()
    with transaction(engine) as db:
        org = db.get(m.Organisation, organisation)
        assert (org.paused_at, org.paused_reason, org.pause_billed) == (None, None, None)
        documents = list(db.scalars(select(m.BillingInvoice).order_by(m.BillingInvoice.number)))
        assert db.scalar(select(m.InvoiceSettings.next_number)) == len(documents) + 1
        assert db.scalar(select(m.OrganisationSubscription.invoiced_until)) == documents[-1].period_ends_on
        events = [e for e in evidence(db) if e.actor_id == maintenance.id]
        assert [e.action for e in events] == actions
        assert [e.target_id for e in events] == [row.id for row in documents[-len(actions):]]


def test_another_disabled_subject_cannot_stand_in_for_maintenance(h):
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 40)
    with pytest.raises(ValueError, match="Unknown invoice maintenance identity"), transaction(h.app.state.engine, write=True) as db:
        identity = m.Identity(issuer=MAINTENANCE_ISSUER, subject="synthetic-other", display_name="Other", disabled=True)
        db.add(identity)
        db.flush()
        actor = SimpleNamespace(identity_id=identity.id, department_id=h.seed["department_id"],
                                organisation_id=h.seed["organisation_id"])
        invoices.issue_due(db, actor.organisation_id, m.now().date(), actor=actor)


def test_worker_catch_up_rolls_back_and_retries_as_disabled_maintenance(h):
    choose(h, save_plan(h, person_price_minor=0))
    age(h, 70)
    engine = h.app.state.engine
    with pytest.raises(RuntimeError, match="abort catch-up"), transaction(engine, write=True) as db:
        assert invoices.issue_for(db, h.seed["organisation_id"]) == 2
        assert len(evidence(db)) == 3
        raise RuntimeError("abort catch-up")
    with transaction(engine) as db:
        assert len(evidence(db)) == 1
        assert db.scalar(select(m.InvoiceSettings.next_number)) == 2
    assert run_worker(h) == 2 and run_worker(h) == 0
    rows = account(h)["invoices"][::-1]
    with transaction(engine) as db:
        first, *caught_up = evidence(db)
        assert first.target_id == rows[0]["id"]
        assert [(e.action, e.target_id) for e in caught_up] == [(ISSUED, row["id"]) for row in rows[1:]]
        maintenance = db.scalars(select(m.Identity).where(
            m.Identity.issuer == MAINTENANCE_ISSUER, m.Identity.subject == MAINTENANCE_SUBJECT)).one()
        assert maintenance.disabled
        for e in caught_up:
            assert (e.actor_id, e.department_id, e.organisation_id) == (
                maintenance.id, h.seed["department_id"], h.seed["organisation_id"])
            assert e.request_id and e.trace_id and e.detail == {}


def test_reactivation_credit_and_catch_up_belong_to_the_billed_tenant_only(harbour, owner_engine):  # noqa: F811
    h, organisation, admin = harbour
    department = admin.get("/api/me").json()["department"]["id"]
    set_up(h)
    plan = save_plan(h, person_price_minor=0)
    post(h, f"/{organisation}/pause", {"reason": REASON, "billed": False})
    with transaction(owner_engine, write=True) as db:
        org = db.get(m.Organisation, organisation)
        org.paused_at -= timedelta(days=35)
        starts = aware(org.paused_at).astimezone(ZoneInfo(org.timezone)).date() - timedelta(days=5)
        db.add(m.OrganisationSubscription(organisation_id=organisation, plan_id=plan["id"], started_on=starts,
                                          activated_on=starts, terms={**PLAN, "person_price_minor": 0}, agreement=1))
        db.flush()
        assert invoices.issue_due(db, organisation, starts) == 1
    post(h, f"/{organisation}/reactivate")
    post(h, f"/{organisation}/reactivate", status=409)
    with transaction(owner_engine) as db:
        original, credit, resumed = db.scalars(select(m.BillingInvoice).order_by(m.BillingInvoice.number))
        assert credit.total_minor < 0 < resumed.total_minor
        events = evidence(db)
        assert [(e.action, e.target_id) for e in events] == [
            (ISSUED, original.id), (CREDIT, credit.id), (ISSUED, resumed.id)]
        for e in events[1:]:
            assert (e.actor_id, e.department_id, e.organisation_id) == (
                h.seed["identities"]["operator"], department, organisation)
            assert e.detail == {} and e.request_id and e.trace_id
    assert {e["target_id"] for e in admin.get(LOG).json()["events"] if e["action"] in (ISSUED, CREDIT)} == {
        original.id, credit.id, resumed.id}
    assert not any(e["action"] in (ISSUED, CREDIT) for e in h.get("admin", LOG)["events"])
    grant = ask(h, organisation)
    decide(admin, grant)
    support = enter(h, organisation, grant)
    for path in (LOG, "/api/audit.csv?group=organisation", "/api/audit.jsonl?group=organisation", "/api/home"):
        reply = support.get(path)
        assert reply.status_code == 200
        assert all(value not in reply.text for value in (ISSUED, CREDIT, original.id, credit.id, resumed.id))

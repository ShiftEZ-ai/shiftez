"""Operator actions across a seeded department and a warehouse, using the restricted PostgreSQL API role."""
from datetime import date, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .governance_support import identity
from .test_accounts import PASSWORD, sign_in
from .test_billing_invoices import payment, set_up
from .test_billing_plans import add_person, choose, save_plan
from .test_organisation_isolation import digest
from .test_platform_organisations import (  # noqa: F401 (PostgreSQL fixtures)
    PATH, REASON, accept, harbour, owner_engine, platform, runtime, value,
)
from .test_support_access import OURS, adopt, ask, code, decide, enter

pytestmark = [pytest.mark.postgres, pytest.mark.parametrize("platform", ["postgres"], indirect=True)]


def home_rows(h, owner):
    return digest(owner, h.seed["organisation_id"], [h.seed["department_id"]])


def test_console_checks_the_caller_even_with_real_organisation_and_grant_ids(harbour, owner_engine):
    h, organisation, admin = harbour
    department = admin.get("/api/me").json()["department"]["id"]
    grant = decide(admin, ask(h, organisation))
    base = f"{PATH}/{organisation}"
    support = f"{base}/support/{grant['id']}"
    operator = h.client("operator")
    auditor = h.client("auditor")
    assert auditor.get("/api/operations").status_code == operator.get("/api/operations").status_code == 200
    assert operator.get("/api/system/auth-summary").status_code == 200
    assert code(auditor.get("/api/system/auth-summary"), 403) == "FORBIDDEN"
    assert operator.get(base + "/support").json()["grants"][0]["id"] == grant["id"]
    assert code(operator.get(OURS), 403) == "FORBIDDEN"

    # The invited administrator holds both customer admin roles. Staff and the operations
    # reader are signed in elsewhere. A valid grant does not give any of them a console.
    create = value(name="Another warehouse (test)", first_admin={
        "display_name": "Casey (test)", "username": "casey.test", "email": "casey@example.test"})
    reason = {"reason": REASON}
    writes = {
        PATH: create,
        base + "/pause": reason,
        base + "/reactivate": reason,
        base + "/invitation": reason,
        base + "/payments": payment(h, 100, organisation=organisation),
        base + "/support": {"department_id": department, "hours": 1, **reason},
        support + "/open": None,
        support + "/end": reason,
    }
    before = digest(owner_engine, organisation, [department])
    for caller in (admin, h.client("staff"), auditor):
        for path in (PATH, base, base + "/billing", base + "/support"):
            assert code(caller.get(path), 403) == "FORBIDDEN", path
        for path, body in writes.items():
            assert code(caller.post(path, json=body), 403) == "FORBIDDEN", path
    assert digest(owner_engine, organisation, [department]) == before
    assert {row["id"] for row in operator.get(PATH).json()["organisations"]} == {organisation, h.seed["organisation_id"]}


def audited(owner, response, department, actor, expected):
    """Match the HTTP request to its exact committed events, including any wrongly filed in another tenant."""
    assert response.status_code == 200, response.text
    with transaction(owner) as db:
        events = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.correlation_id == response.headers["x-correlation-id"])).all()
        assert sorted((row.action, row.target_id, row.department_id, row.actor_id, row.reason) for row in events) == sorted(
            (action, target, department, actor, REASON) for action, target in expected.items())


def test_platform_history_attributes_each_change_without_touching_home(platform, owner_engine):
    h = platform
    operator = h.client("operator")
    actor = h.seed["identities"]["operator"]
    request = value()
    organisation = request["id"]
    base = f"{PATH}/{organisation}"
    before = home_rows(h, owner_engine)
    created = operator.post(PATH, json=request)
    assert created.status_code == 200, created.text
    resent = operator.post(base + "/invitation", json={"reason": REASON})
    assert resent.status_code == 200, resent.text
    accept(h, resent.json()["one_time_link"])
    admin, status = sign_in(h, request["first_admin"]["username"], PASSWORD)
    assert status == 200
    me = admin.get("/api/me").json()
    department, invited = me["department"]["id"], me["identity_id"]
    audited(owner_engine, created, department, actor, {"organisation.create": organisation, "account.invite": invited})
    audited(owner_engine, resent, department, actor, {"account.resend": invited})
    for action in ("pause", "reactivate"):
        response = operator.post(f"{base}/{action}", json={"reason": REASON})
        audited(owner_engine, response, department, actor, {"organisation." + action: organisation})
        assert (response.json()["organisation"]["paused_at"] is not None) == (action == "pause")
        assert home_rows(h, owner_engine) == before
    admin.close()


def test_warehouse_settings_limits_and_payment_leave_home_intact(harbour, owner_engine):
    h, organisation, admin = harbour
    me = admin.get("/api/me").json()
    department = me["department"]["id"]
    h.clients["warehouse"] = admin
    identity(h, "warehouse_billing", [s.BILLING_ROLE], department=department)
    set_up(h)
    plan = save_plan(h, limits={"people": 1, "departments": 1}, person_price_minor=0)
    operator = h.client("operator")
    actor = h.seed["identities"]["operator"]
    before = home_rows(h, owner_engine)
    choose(h, plan, role="warehouse_billing")
    assert add_person(h, role="warehouse")["record"]["id"]
    assert add_person(h, "Synthetic excess", role="warehouse", status=409)["code"] == "PLAN_LIMIT_REACHED"

    base = f"{PATH}/{organisation}"
    balance = operator.get(base + "/billing").json()["balance_minor"]
    assert balance > 0
    paid = operator.post(base + "/payments", json=payment(h, balance, organisation=organisation, reason=REASON))
    audited(owner_engine, paid, department, actor, {"organisation.payment.record": organisation})
    assert paid.json()["balance_minor"] == 0

    # Use the same valid save against a foreign id, then the administrator's own organisation.
    settings = {"settings": {"invitation_days": 9}, "reason": REASON}
    own = admin.get("/api/me").json()["organisation"]
    error = h.command("warehouse", "organisation.settings", settings, h.seed["organisation_id"], own["revision"], 404)
    assert error["error"]["code"] == "NOT_FOUND"
    saved = admin.post("/api/commands", headers={"idempotency-key": str(uuid4())}, json={
        "kind": "organisation.settings", "payload": settings, "target_id": organisation, "expected_revision": own["revision"]})
    audited(owner_engine, saved, department, me["identity_id"], {"organisation.settings": organisation})
    assert admin.get("/api/organisation").json()["settings"]["invitation_days"] == 9
    assert home_rows(h, owner_engine) == before
    assert add_person(h, "Synthetic home colleague")["record"]["id"]


def test_support_reads_only_the_approved_departments_announcements(harbour, owner_engine):
    h, organisation, admin = harbour
    me = admin.get("/api/me").json()
    department = me["department"]["id"]
    with transaction(owner_engine, write=True) as db:
        sibling = m.Department(organisation_id=organisation, name="Shipping (test)")
        db.add(sibling)
        db.flush()
        shipping = sibling.id
        markers = {h.seed["department_id"]: "A home notice", department: "A warehouse notice",
                   shipping: "A shipping notice"}
        for department_id, marker in markers.items():
            db.add(m.DepartmentContent(department_id=department_id, name=marker, starts_on=date(2020, 1, 1)))
    identity(h, "shipping_staff", ["staff"], department=shipping)

    def notices(client, expected):
        reply = client.get("/api/content", params={"page_size": s.CONTENT_PAGE_SIZE})
        assert reply.status_code == 200, reply.text
        assert {key for key, name in markers.items() if name in reply.text} == {expected}

    notices(admin, department)
    notices(h.client("shipping_staff"), shipping)
    operator = h.client("operator")
    grant = ask(h, organisation)
    notices(operator, h.seed["department_id"])
    approved = admin.post(f"{OURS}/{grant['id']}/approve", json={"reason": REASON})
    audited(owner_engine, approved, department, me["identity_id"], {"support.approve": grant["id"]})
    notices(operator, h.seed["department_id"])
    support = enter(h, organisation, grant)
    notices(support, department)
    before = digest(owner_engine, organisation, [department, shipping])
    assert code(support.post(f"{PATH}/{organisation}/pause", json={"reason": REASON}), 403) == "SUPPORT_READ_ONLY"
    assert digest(owner_engine, organisation, [department, shipping]) == before
    left = support.post(OURS + "/leave")
    audited(owner_engine, left, department, h.seed["identities"]["operator"], {"support.leave": grant["id"]})
    adopt(support, left)
    notices(support, h.seed["department_id"])


def test_approval_cannot_be_reused_under_another_organisation_or_survive_revocation(harbour, owner_engine):
    h, organisation, admin = harbour
    me = admin.get("/api/me").json()
    department = me["department"]["id"]
    operator_id = h.seed["identities"]["operator"]
    grant = ask(h, organisation)
    grant_id = grant["id"]
    assert decide(admin, grant)["state"] == "active"
    operator = h.client("operator")
    wrong = f"{PATH}/{h.seed['organisation_id']}/support/{grant_id}"
    before = digest(owner_engine, organisation, [department])
    assert code(operator.post(wrong + "/open"), 404) == "NOT_FOUND"
    assert code(operator.post(wrong + "/end", json={"reason": REASON}), 404) == "NOT_FOUND"
    assert decide(h.client("admin"), grant, "end", 404) == "NOT_FOUND"
    assert digest(owner_engine, organisation, [department]) == before

    path = f"{PATH}/{organisation}/support/{grant_id}/open"
    other, status = sign_in(h, "operator", TEST_PASSWORD)
    assert status == 200
    h.assure_session(other.cookies["rota_session"])
    first = enter(h, organisation, grant)
    opened = other.post(path)
    audited(owner_engine, opened, department, operator_id, {"support.open": grant_id})
    adopt(other, opened)
    for client in (first, other):
        assert client.get("/api/me").json()["department"]["id"] == department
        assert client.get("/api/audit").status_code == 200
    ended = admin.post(f"{OURS}/{grant_id}/end", json={"reason": REASON})
    audited(owner_engine, ended, department, me["identity_id"], {"support.end": grant_id})
    with transaction(owner_engine) as db:
        assert db.scalars(select(m.Session.revoked).where(m.Session.support_grant_id == grant_id)).all() == [True, True]
    for client in (first, other):
        assert code(client.get("/api/audit"), 401) == "SESSION_EXPIRED"
        assert client.head("/auth/session").status_code == 401
        assert client.post("/auth/refresh").status_code == 401
    other.close()
    assert admin.get(OURS).json()["grants"][0]["state"] == "ended"


def test_support_expires_at_the_approved_instant_even_after_refresh(harbour, monkeypatch):
    h, organisation, admin = harbour
    start = freeze_clock(monkeypatch)
    request = ask(h, organisation)
    approved = decide(admin, request)
    expiry = datetime.fromisoformat(approved["expires_at"])
    assert expiry == start + timedelta(hours=request["hours"])
    # Sign in just before the cutoff so an idle or absolute session timeout cannot mask the grant check.
    freeze_clock(monkeypatch, expiry - timedelta(seconds=1))
    operator, status = sign_in(h, "operator", TEST_PASSWORD)
    assert status == 200
    h.assure_session(operator.cookies["rota_session"])
    path = f"{PATH}/{organisation}/support/{request['id']}/open"
    opened = operator.post(path)
    assert opened.status_code == 200, opened.text
    adopt(operator, opened)
    refreshed = operator.post("/auth/refresh")
    assert refreshed.status_code == 200, refreshed.text
    adopt(operator, refreshed)
    assert operator.get("/api/audit").status_code == 200
    assert operator.head("/auth/session").status_code == 204
    freeze_clock(monkeypatch, expiry)
    assert code(operator.get("/api/audit"), 401) == "SUPPORT_ENDED"
    assert operator.head("/auth/session").status_code == 401
    assert operator.post("/auth/refresh").status_code == 401
    operator.close()

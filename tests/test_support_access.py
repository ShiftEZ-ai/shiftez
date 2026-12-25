"""Support access: read only, one department, only while its organisation's approval lasts. Two synthetic organisations."""
from datetime import timedelta

import pytest
from sqlalchemy import select, text, update

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .test_accounts import PASSWORD, sign_in
from .test_platform_organisations import PATH, REASON, harbour, listed, platform, post, runtime  # noqa: F401 (fixtures)

OURS = "/api/support-access"


def code(response, status):
    assert response.status_code == status, response.text
    return response.json()["error"]["code"]


def ask(h, organisation, hours=4, status=200):
    department = h.get("operator", f"{PATH}/{organisation}/support")["departments"][0]["id"]
    answer = post(h, f"/{organisation}/support", {"department_id": department, "hours": hours, "reason": REASON}, status=status)
    return answer["grants"][0] if status == 200 else answer["error"]["code"]


def decide(client, grant, decision="approve", status=200):
    response = client.post(f"{OURS}/{grant['id']}/{decision}", json={"reason": REASON})
    assert response.status_code == status, response.text
    return response.json()["grants"][0] if status == 200 else response.json()["error"]["code"]


def enter(h, organisation, grant):
    """Open an approved request. The operator's own client becomes the support session."""
    client = h.client("operator")
    response = client.post(f"{PATH}/{organisation}/support/{grant['id']}/open")
    assert response.status_code == 200, response.text
    adopt(client, response)
    return client


def adopt(client, response):
    client.headers["x-csrf-token"] = next(value for name, value in client.cookies.items() if "csrf" in name)
    client.headers.pop("x-session-id", None)


def change(h, organisation, statement):
    with transaction(h.app.state.engine, write=True) as db:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {"id": organisation})
        db.execute(statement)


@pytest.fixture
def inside(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    decide(admin, grant)
    return h, organisation, admin, grant, enter(h, organisation, grant)


def test_nothing_is_readable_until_the_organisation_approves(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    assert (grant["state"], grant["mine"], grant["expires_at"]) == ("pending", True, None)
    assert code(h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/open"), 409) == "SUPPORT_STATE"
    assert ask(h, organisation, status=409) == "SUPPORT_OPEN"
    shown = admin.get(OURS).json()["grants"][0]
    assert (shown["id"], shown["state"], shown["mine"], shown["reason"]) == (grant["id"], "pending", False, REASON)
    needs = lambda: {row["key"]: row["count"] for row in admin.get("/api/home").json()["attention"]}
    assert needs()["support_requests"] == 1
    assert decide(admin, grant, "decline")["state"] == "declined"
    assert "support_requests" not in needs()
    assert code(h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/open"), 409) == "SUPPORT_STATE"
    assert decide(admin, grant, status=409) == "SUPPORT_STATE"
    assert ask(h, organisation)["state"] == "pending"


def test_an_approval_opens_one_department_to_read_and_nothing_to_change(inside):
    h, organisation, admin, grant, client = inside
    me = client.get("/api/me").json()
    assert me["organisation"]["id"] == organisation and me["roles"] == ["auditor"] and me["support"]["expires_at"]
    assert admin.get("/api/me").json()["support"] is None
    assert client.get("/api/audit").status_code == 200
    text_ = client.get("/api/audit").text + client.get("/api/me").text
    assert h.seed["department_id"] not in text_
    # The console, the approval itself and every kind of change are closed to it.
    assert code(client.get(PATH), 403) == "FORBIDDEN" and code(client.get(OURS), 403) == "FORBIDDEN"
    refused = [client.post(f"{OURS}/{grant['id']}/approve", json={"reason": REASON}),
               client.post(f"{PATH}/{organisation}/pause", json={"reason": REASON}),
               client.post("/api/commands", json={"kind": "catalogue.create", "payload": {"catalogue": "people", "value": {"display_name": "Synthetic"}, "reason": REASON}}, headers={"idempotency-key": "x" * 20}),
               client.post("/api/feedback", json={"kind": "problem", "message": "Synthetic", "route": "#home"})]
    assert [row.json()["error"]["code"] for row in refused] == ["SUPPORT_READ_ONLY"] * len(refused), [row.text for row in refused]


def test_leaving_returns_to_the_operators_own_organisation(inside):
    h, organisation, admin, grant, client = inside
    assert client.post("/auth/refresh").status_code == 200
    adopt(client, None)
    assert client.head("/auth/session").status_code == 204  # how an open page finds out that its renewed sign-in still works
    assert client.get("/api/me").json()["organisation"]["id"] == organisation
    left = client.post(OURS + "/leave")
    assert left.status_code == 200, left.text
    adopt(client, left)
    me = client.get("/api/me").json()
    assert me["organisation"]["id"] == h.seed["organisation_id"] and "operator" in me["roles"] and me["support"] is None
    assert code(client.post(OURS + "/leave"), 409) == "NOT_IN_SUPPORT"
    # The approval still stands, so it opens again without a second request.
    enter(h, organisation, grant)


def test_the_organisation_ends_access_at_once(inside):
    _, _, admin, grant, client = inside
    assert decide(admin, grant, "end")["state"] == "ended"
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/refresh").status_code == 401


@pytest.mark.parametrize("how,expected", [("expiry", "SUPPORT_ENDED"), ("role", "SUPPORT_ENDED"), ("pause", "ORGANISATION_PAUSED")])
def test_access_stops_when_the_time_the_role_or_the_organisation_does(inside, how, expected):
    h, organisation, admin, grant, client = inside
    past = m.now() - timedelta(minutes=1)
    change(h, organisation, {
        "expiry": update(m.SupportGrant).values(expires_at=past),
        "role": update(m.RoleBinding).where(m.RoleBinding.role == "operator").values(revoked=True),
        "pause": update(m.Organisation).where(m.Organisation.id == organisation).values(paused_at=past)}[how])
    assert code(client.get("/api/me"), 401) == expected
    assert code(client.get("/api/audit"), 401) == expected
    if how == "expiry":
        assert admin.get(OURS).json()["grants"][0]["state"] == "expired"
        assert decide(admin, grant, "end", 409) == "SUPPORT_STATE"


def test_an_unanswered_request_lapses(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    change(h, organisation, update(m.SupportGrant).values(created_at=m.now() - timedelta(days=s.SUPPORT_LIMITS["pending_days"], minutes=1)))
    assert admin.get(OURS).json()["grants"][0]["state"] == "lapsed"
    assert decide(admin, grant, status=409) == "SUPPORT_STATE"
    assert ask(h, organisation)["state"] == "pending"


def test_only_that_organisations_administrators_decide(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    for role in ("coordinator", "staff", "auditor", "operator"):
        assert code(h.client(role).get(OURS), 403) == "FORBIDDEN"
        assert decide(h.client(role), grant, status=403) == "FORBIDDEN"
    assert h.get("admin", OURS) == {"grants": []}
    assert decide(h.client("admin"), grant, status=404) == "NOT_FOUND"
    # Someone who administers the organisation still cannot answer their own request.
    change(h, organisation, update(m.SupportGrant).values(requested_by=admin.get("/api/me").json()["identity_id"]))
    assert decide(admin, grant, status=403) == "OWN_REQUEST"


def test_another_operator_cannot_open_the_approval(harbour):
    from .governance_support import identity
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    decide(admin, grant)
    identity(h, "second_operator", ["operator"])
    other = h.client("second_operator")
    assert code(other.post(f"{PATH}/{organisation}/support/{grant['id']}/open"), 404) == "NOT_FOUND"
    # They may still end it.
    assert other.post(f"{PATH}/{organisation}/support/{grant['id']}/end", json={"reason": REASON}).status_code == 200


def test_a_request_names_a_department_of_that_organisation_and_a_short_time(harbour):
    h, organisation, _ = harbour
    body = {"department_id": h.seed["department_id"], "hours": 4, "reason": REASON}
    assert post(h, f"/{organisation}/support", body, status=404)["error"]["code"] == "NOT_FOUND"
    assert post(h, f"/{h.seed['organisation_id']}/support", body, status=409)["error"]["code"] == "OWN_ORGANISATION"
    for hours in (0, s.SUPPORT_LIMITS["hours"] + 1):
        post(h, f"/{organisation}/support", {**body, "hours": hours}, status=422)


def test_every_step_is_audited_in_the_organisation_it_is_about(inside):
    h, organisation, admin, grant, client = inside
    adopt(client, client.post(OURS + "/leave"))
    assert h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/end", json={"reason": REASON}).status_code == 200
    events = [row for row in admin.get("/api/audit?group=organisation").json()["events"] if row["action"].startswith("support.")]
    assert sorted(row["action"] for row in events) == ["support." + verb for verb in ("approve", "end", "leave", "open", "request")]
    assert not [row for row in h.get("auditor", "/api/audit?group=organisation")["events"] if row["action"].startswith("support.")]


def test_opening_does_not_extend_the_sign_in(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    decide(admin, grant)
    mine = m.Session.identity_id == h.seed["identities"]["operator"]
    with transaction(h.app.state.engine) as db:
        began = db.scalars(select(m.Session.created_at).where(mine, m.Session.revoked.is_(False))).all()
    enter(h, organisation, grant)
    with transaction(h.app.state.engine) as db:
        rows = db.scalars(select(m.Session).where(mine, m.Session.support_grant_id.is_not(None))).all()
        assert len(rows) == 1 and rows[0].created_at in began and rows[0].remember_me is False


def test_a_pause_that_takes_no_administrator_away_is_not_refused(harbour):
    """No password administrator exists before either, here because the users file cannot be read."""
    h, organisation, _ = harbour
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuthConfiguration(id="environment", data=s.AuthSettings().model_dump(mode="json")))
        db.execute(update(m.RoleBinding).where(m.RoleBinding.role == "admin", m.RoleBinding.department_id.in_(
            select(m.Department.id).where(m.Department.organisation_id == h.seed["organisation_id"]))).values(revoked=True))
    h.users.write_text("not: [a users file", encoding="utf-8")
    post(h, f"/{organisation}/pause")
    assert listed(h)[organisation]["paused_at"]


def test_pausing_never_removes_the_only_administrator_whose_password_works(harbour):
    h, organisation, _ = harbour
    ours = (m.RoleBinding.role == "admin", m.RoleBinding.department_id == h.seed["department_id"])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuthConfiguration(id="environment", data=s.AuthSettings().model_dump(mode="json")))
        held = db.scalars(select(m.RoleBinding.id).where(*ours, m.RoleBinding.revoked.is_(False))).all()
        db.execute(update(m.RoleBinding).where(m.RoleBinding.id.in_(held)).values(revoked=True))
        db.execute(update(m.RoleBinding).where(m.RoleBinding.role == "admin", m.RoleBinding.department_id.in_(
            select(m.Department.id).where(m.Department.organisation_id == h.seed["organisation_id"]))).values(revoked=True))
    assert post(h, f"/{organisation}/pause", status=409)["error"]["code"] == "BREAK_GLASS_REQUIRED"
    assert listed(h)[organisation]["paused_at"] is None
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.RoleBinding).where(m.RoleBinding.id.in_(held)).values(revoked=False))
    post(h, f"/{organisation}/pause")
    assert listed(h)[organisation]["paused_at"]

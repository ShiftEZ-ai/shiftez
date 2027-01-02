"""Support access: read only, one department, only while its organisation's approval lasts. Two synthetic organisations."""
from datetime import timedelta

import pytest
from sqlalchemy import delete, select, text, update
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.auth import digest, session_actor
from apps.api.errors import Problem
from packages.contracts import schemas as s
from .test_accounts import PASSWORD, sign_in
from .test_platform_organisations import PATH, REASON, harbour, listed, platform, post, runtime  # noqa: F401 (fixtures)

OURS = "/api/support-access"
TICKET = "CASE-SYNTHETIC-3659"
REDACTED = ("requested_by", "decided_by", "reason", "ticket", "justification")


def code(response, status):
    assert response.status_code == status, response.text
    return response.json()["error"]["code"]


def support_request(department, minutes):
    return {"department_id": department, "duration_minutes": minutes, "ticket": TICKET, "justification": REASON}


def ask(h, organisation, minutes=30, status=200):
    department = h.get("operator", f"{PATH}/{organisation}/support")["departments"][0]["id"]
    answer = post(h, f"/{organisation}/support", support_request(department, minutes), status=status)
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


def test_organisation_support_keeps_the_legacy_list_shape(harbour):
    _, _, admin = harbour
    assert admin.get(OURS).json() == {"grants": []}


def test_platform_support_projection_redacts_requester_and_free_text(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    approved = decide(admin, grant)
    shown = h.get("operator", f"{PATH}/{organisation}/support")["grants"][0]
    assert shown["id"] == grant["id"] and shown["state"] == "active"
    assert all(row[key] is None for row in (grant, shown) for key in REDACTED)
    for row in (approved, admin.get(OURS).json()["grants"][0]):
        assert row["requested_by"] and row["decided_by"]
        assert row["ticket"] == TICKET and row["reason"] == row["justification"] == REASON


def test_platform_support_paginates_departments_beyond_the_first_page(harbour):
    h, organisation, _ = harbour
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Department(organisation_id=organisation, name=f"Synthetic department {number:03d}")
                   for number in range(1, 52))

    first = h.client("operator").get(f"{PATH}/{organisation}/support", params={"limit": 50})
    assert first.status_code == 200, first.text
    first_page = first.json()
    assert first_page["departments_next_cursor"]
    assert not any(row["name"] == "Synthetic department 051" for row in first_page["departments"])

    second = h.client("operator").get(f"{PATH}/{organisation}/support", params={
        "limit": 50, "department_cursor": first_page["departments_next_cursor"]})
    assert second.status_code == 200, second.text
    second_page = second.json()
    target = next(row for row in second_page["departments"] if row["name"] == "Synthetic department 051")
    requested = post(h, f"/{organisation}/support", support_request(target["id"], 15))
    assert requested["grants"][0]["department"] == "Synthetic department 051"


def test_an_approval_opens_one_department_to_read_and_nothing_to_change(inside):
    h, organisation, admin, grant, client = inside
    me = client.get("/api/me").json()
    assert me["organisation"]["id"] == organisation and me["roles"] == ["auditor"] and me["support"]["expires_at"]
    assert admin.get("/api/me").json()["support"] is None
    assert client.get("/api/audit").status_code == 200
    text_ = client.get("/api/audit").text + client.get("/api/me").text
    assert h.seed["department_id"] not in text_
    with transaction(h.app.state.engine, write=True) as db, pytest.raises(Problem) as error:
        session_actor(db, client.cookies["rota_session"], client.cookies["rota_csrf"], h.settings)
    assert error.value.code == "SUPPORT_READ_ONLY"
    # The console, the approval itself and every kind of change are closed to it.
    assert code(client.get(PATH), 403) == "FORBIDDEN" and code(client.get(OURS), 403) == "FORBIDDEN"
    assert code(client.get(f"{PATH}/{organisation}/entitlements"), 403) == "FORBIDDEN"
    refused = [client.post(f"{OURS}/{grant['id']}/approve", json={"reason": REASON}),
               client.post(f"{PATH}/{organisation}/pause", json={"reason": REASON}),
               client.post("/api/commands", json={"kind": "catalogue.create", "payload": {"catalogue": "people", "value": {"display_name": "Synthetic"}, "reason": REASON}}, headers={"idempotency-key": "x" * 20}),
               client.post("/api/feedback", json={"kind": "problem", "message": "Synthetic", "route": "#home"})]
    assert [row.json()["error"]["code"] for row in refused] == ["SUPPORT_READ_ONLY"] * len(refused), [row.text for row in refused]


@pytest.mark.parametrize("role_fields", [
    {"roles": ["Synthetic private role", {"role": "Synthetic private object"}]},
    {"role": "Synthetic private role"},
])
def test_a_refused_command_from_support_records_the_grant(inside, role_fields):
    h, organisation, _, grant, client = inside
    response = client.post(
        "/api/commands",
        json={"kind": "catalogue.create", "payload": {
            "catalogue": "people", "value": {"display_name": "Synthetic private nested name"},
            "display_name": "Synthetic private name", "reason": REASON, **role_fields}},
        headers={"idempotency-key": "support-refusal-regression", "user-agent": "SyntheticSupportAgent",
                 "x-impersonator-id": "untrusted-identity"},
    )
    assert response.status_code == 403 and response.json()["error"]["code"] == "SUPPORT_READ_ONLY"
    correlation_id = response.json()["correlation_id"]
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, organisation)
        event = db.scalar(select(m.AuditEvent).where(
            m.AuditEvent.correlation_id == correlation_id, m.AuditEvent.action == "command.refused"))
        assert event is not None
        assert event.organisation_id == organisation and event.support_grant_id == grant["id"]
        assert event.impersonator_id == event.actor_id == h.seed["identities"]["operator"]
        assert event.outcome == "denied" and event.user_agent == "SyntheticSupportAgent"
        assert event.detail["error_code"] == "SUPPORT_READ_ONLY"
        assert "Synthetic private" not in repr(event.detail)
        assert "target_label" not in event.detail and event.detail["roles"] == []
        event_id = event.id
    projected = client.get(f"/api/audit/{event_id}")
    assert projected.status_code == 200 and projected.json()["outcome"] == "denied"
    private = {"impersonator_id", "support_grant_id", "ip_address", "user_agent", "trace_id", "request_id"}
    assert private.isdisjoint(projected.json())
    assert "Synthetic private" not in projected.text
    listed = client.get("/api/audit")
    assert listed.status_code == 200 and event_id in listed.text
    assert "Synthetic private" not in listed.text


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
    h, organisation, admin, grant, client = inside
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.EventStreamLease(id=m.uid(), identity_id=h.seed["identities"]["operator"],
                                  expires_at=m.now() + timedelta(minutes=5)))
    assert decide(admin, grant, "end")["state"] == "ended"
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/refresh").status_code == 401
    with transaction(h.app.state.engine) as db:
        assert db.scalars(select(m.EventStreamLease).where(
            m.EventStreamLease.identity_id == h.seed["identities"]["operator"])).all() == []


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


def test_approval_rejects_a_persisted_duration_below_the_minimum(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    change(h, organisation, update(m.SupportGrant).where(m.SupportGrant.id == grant["id"])
           .values(duration_minutes=14))
    assert decide(admin, grant, status=409) == "SUPPORT_DURATION"


@pytest.mark.parametrize("invalid, error", [
    ({"ticket": None, "duration_minutes": None}, "SUPPORT_DURATION"),
    ({"ticket": "   "}, "SUPPORT_EVIDENCE"),
    ({"scoped_actions": ["write"]}, "SUPPORT_SCOPE"),
])
def test_legacy_or_unsafe_grant_cannot_be_approved_opened_or_used(harbour, invalid, error):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    row = update(m.SupportGrant).where(m.SupportGrant.id == grant["id"])
    valid = {"ticket": TICKET, "duration_minutes": grant["duration_minutes"], "scoped_actions": []}
    change(h, organisation, row.values(**invalid))
    assert decide(admin, grant, status=409) == error
    change(h, organisation, row.values(**valid))
    decide(admin, grant)
    change(h, organisation, row.values(**invalid))
    assert code(h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/open"), 409) == error
    assert h.get("operator", "/api/me")["support"] is None
    change(h, organisation, row.values(**valid))
    client = enter(h, organisation, grant)
    change(h, organisation, row.values(**invalid))
    assert code(client.get("/api/me"), 401) == "SUPPORT_ENDED"
    assert decide(admin, grant, "end")["state"] == "ended"


def test_future_approval_never_opens_or_sustains_a_session(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    decide(admin, grant)
    row = update(m.SupportGrant).where(m.SupportGrant.id == grant["id"])
    moment = m.now()
    future = row.values(decided_at=moment + timedelta(minutes=5), expires_at=moment + timedelta(minutes=20))
    change(h, organisation, future)
    path = f"{PATH}/{organisation}/support"
    assert h.get("operator", path)["grants"][0]["state"] == "invalid"
    assert admin.get(OURS).json()["grants"][0]["state"] == "invalid"
    operator = h.client("operator")
    token = operator.cookies["rota_session"]
    assert code(operator.post(f"{path}/{grant['id']}/open"), 409) == "SUPPORT_WINDOW"
    assert operator.cookies["rota_session"] == token and h.get("operator", "/api/me")["support"] is None
    change(h, organisation, row.values(decided_at=moment))
    client = enter(h, organisation, grant)
    change(h, organisation, future)
    assert code(client.get("/api/me"), 401) == "SUPPORT_ENDED"
    assert decide(admin, grant, "end")["state"] == "ended"


def test_reduced_deployment_limit_applies_to_every_step(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    object.__setattr__(h.settings, "support_max_minutes", 17)
    assert h.get("operator", f"{PATH}/{organisation}/support")["max_minutes"] == 17
    assert decide(admin, grant, status=409) == "SUPPORT_DURATION"
    object.__setattr__(h.settings, "support_max_minutes", 30)
    decide(admin, grant)
    object.__setattr__(h.settings, "support_max_minutes", 17)
    assert code(h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/open"), 409) == "SUPPORT_DURATION"
    object.__setattr__(h.settings, "support_max_minutes", 30)
    client = enter(h, organisation, grant)
    object.__setattr__(h.settings, "support_max_minutes", 17)
    assert code(client.get("/api/me"), 401) == "SUPPORT_ENDED"
    assert decide(admin, grant, "end")["state"] == "ended"


def test_deployment_limit_bounds_new_requests(harbour):
    h, organisation, _ = harbour
    object.__setattr__(h.settings, "support_max_minutes", 17)
    assert ask(h, organisation, minutes=18, status=422) == "SUPPORT_DURATION"
    assert ask(h, organisation, minutes=17)["duration_minutes"] == 17


def test_sql_cannot_rewrite_or_remove_support_evidence(harbour):
    h, organisation, _ = harbour
    grant = ask(h, organisation)
    evidence = m.SupportAuditEvent
    for statement in (update(evidence).values(justification="Replaced"), delete(evidence)):
        with pytest.raises(DBAPIError, match="immutable support audit evidence"):
            change(h, organisation, statement.where(evidence.support_grant_id == grant["id"]))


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
    # A platform operator cannot end another operator's cross-organisation grant.
    assert code(other.post(f"{PATH}/{organisation}/support/{grant['id']}/end", json={"reason": REASON}), 404) == "NOT_FOUND"
    assert next(row for row in admin.get(OURS).json()["grants"] if row["id"] == grant["id"])["state"] == "active"
    ended = h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/end", json={"reason": REASON})
    assert ended.status_code == 200, ended.text
    shown = ended.json()["grants"][0]
    assert all(shown[field] is None for field in REDACTED)
    assert shown["state"] == "ended"


def test_a_request_names_a_department_of_that_organisation_and_a_short_time(harbour):
    h, organisation, _ = harbour
    body = support_request(h.seed["department_id"], 30)
    assert post(h, f"/{organisation}/support", body, status=404)["error"]["code"] == "NOT_FOUND"
    assert post(h, f"/{h.seed['organisation_id']}/support", body, status=409)["error"]["code"] == "OWN_ORGANISATION"
    for minutes in (14, s.SUPPORT_LIMITS["minutes"] + 1):
        post(h, f"/{organisation}/support", {**body, "duration_minutes": minutes}, status=422)


def test_every_step_is_audited_in_the_organisation_it_is_about(inside):
    h, organisation, admin, grant, client = inside
    adopt(client, client.post(OURS + "/leave"))
    assert h.client("operator").post(f"{PATH}/{organisation}/support/{grant['id']}/end", json={"reason": REASON}).status_code == 200
    events = [row for row in admin.get("/api/audit?group=organisation").json()["events"] if row["action"].startswith("support.")]
    assert sorted(row["action"] for row in events) == ["support." + verb for verb in ("approve", "end", "leave", "open", "request")]
    assert all({"impersonator_id", "support_grant_id"}.isdisjoint(row) for row in events)
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, organisation)
        stored = db.scalars(select(m.AuditEvent).where(m.AuditEvent.id.in_([row["id"] for row in events]))).all()
        assert len(stored) == len(events)
        for event in stored:
            if event.action in {"support.open", "support.leave"}:
                assert event.support_grant_id == grant["id"]
                assert event.impersonator_id == event.actor_id == h.seed["identities"]["operator"]
            else:
                assert event.impersonator_id is None and event.support_grant_id is None
    assert not [row for row in h.get("auditor", "/api/audit?group=organisation")["events"] if row["action"].startswith("support.")]
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, organisation)
        evidence = db.scalars(select(m.SupportAuditEvent).where(
            m.SupportAuditEvent.support_grant_id == grant["id"]).order_by(m.SupportAuditEvent.seq)).all()
    assert [row.action for row in evidence] == ["request", "approve", "open", "leave", "revoke"]
    assert all(row.operator_id and row.requester == h.seed["identities"]["operator"]
               and row.target_org_id == organisation and row.ticket == "CASE-SYNTHETIC-3659"
               and row.scope == "read_only" and row.justification == REASON for row in evidence)
    assert evidence[1].approver == admin.get("/api/me").json()["identity_id"]
    assert evidence[2].opener == h.seed["identities"]["operator"]
    assert evidence[-1].revoker == h.seed["identities"]["operator"]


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


def test_linked_identity_is_treated_as_the_same_support_request_person(harbour):
    h, organisation, admin = harbour
    from .governance_support import identity

    with transaction(h.app.state.engine, write=True) as db:
        person = m.Person(organisation_id=organisation, display_name="Fictional support approver")
        db.add(person)
        db.flush()
        db.get(m.Identity, h.seed["identities"]["admin"]).person_id = person.id
        person_id = person.id
    department_id = admin.get("/api/me").json()["department"]["id"]
    linked_id = identity(h, "linked_support_admin", ["admin"], person=person_id, department=department_id)
    grant = ask(h, organisation)
    change(h, organisation, update(m.SupportGrant).where(m.SupportGrant.id == grant["id"]).values(
        requested_by=h.seed["identities"]["admin"]))

    linked = h.client("linked_support_admin")
    assert code(linked.post(f"{OURS}/{grant['id']}/approve", json={"reason": REASON}), 403) == "OWN_REQUEST"
    assert "support_requests" not in {row["key"] for row in linked.get("/api/home").json()["attention"]}
    shown = next(row for row in linked.get(OURS).json()["grants"] if row["id"] == grant["id"])
    assert shown["mine"] is True
    assert linked_id != h.seed["identities"]["admin"]


@pytest.mark.parametrize("ended_by", ["role", "expiry"])
def test_logout_revokes_an_ended_support_session(inside, ended_by):
    h, organisation, _, grant, client = inside
    token, csrf = client.cookies["rota_session"], client.cookies["rota_csrf"]
    if ended_by == "role":
        change(h, organisation, update(m.RoleBinding).where(
            m.RoleBinding.identity_id == h.seed["identities"]["operator"], m.RoleBinding.role == "operator").values(revoked=True))
    else:
        change(h, organisation, update(m.SupportGrant).where(m.SupportGrant.id == grant["id"]).values(
            expires_at=m.now() - timedelta(minutes=1)))

    client.headers.pop("x-csrf-token", None)
    assert code(client.post("/auth/logout"), 403) == "CSRF_FAILED"
    client.headers["x-csrf-token"] = "wrong-token"
    assert code(client.post("/auth/logout"), 403) == "CSRF_FAILED"
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Session.revoked).where(m.Session.token_hash == digest(token))) is False

    response = client.post("/auth/logout", headers={"x-csrf-token": csrf})
    assert response.status_code == 200, response.text
    assert "rota_session=" in response.headers.get("set-cookie", "")
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Session.revoked).where(m.Session.token_hash == digest(token))) is True
    if ended_by == "role":
        change(h, organisation, update(m.RoleBinding).where(
            m.RoleBinding.identity_id == h.seed["identities"]["operator"], m.RoleBinding.role == "operator").values(revoked=False))
    old = h.client("operator").get("/api/me", headers={"cookie": f"rota_session={token}"})
    assert old.status_code == 401


def test_leave_revokes_when_operator_home_is_unavailable(inside, monkeypatch):
    h, _, _, grant, client = inside
    from apps.api.services import support_access

    monkeypatch.setattr(support_access, "operator_home", lambda *_args: None)
    response = client.post(OURS + "/leave")
    assert code(response, 401) == "SUPPORT_ENDED"
    with transaction(h.app.state.engine) as db:
        session = db.scalar(select(m.Session).where(m.Session.support_grant_id == grant["id"]))
        assert session.revoked is True


def test_department_audience_distinguishes_support_session_state():
    from types import SimpleNamespace
    from apps.api.services.read_projections import department_audience

    common = {"identity_id": "identity-1", "person_id": "person-1", "department_id": "department-1",
              "roles": frozenset({"auditor"})}
    regular = SimpleNamespace(**common, support_grant_id=None)
    support = SimpleNamespace(**common, support_grant_id="grant-1")
    assert department_audience(None, regular) != department_audience(None, support)

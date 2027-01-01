"""An authenticated department change replaces one browser session and nothing else."""
from datetime import date, timedelta
from types import SimpleNamespace
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import auth, models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import auth_configuration, session_context
from apps.api.settings import Settings
from packages.domain.time import aware
from . import test_organisation_isolation as isolation
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_postgres_roles import runtime as runtime
from .test_signin_password import provider

tenants = isolation.tenants
PATH = "/api/me/context"


def scope(seed):
    return {key: seed[key] for key in ("organisation_id", "department_id")}


def grant(db, who, department, role="coordinator", **dates):
    row = m.RoleBinding(identity_id=who, department_id=department, role=role,
                        **{"starts_on": date(2020, 1, 1), **dates})
    db.add(row)
    db.flush()
    return row.id


def proof(client):
    return {"X-Session-Id": client.get("/api/me").headers["x-session-id"],
            "X-CSRF-Token": client.cookies["rota_csrf"]}


def assert_refused(reply, status, code):
    assert (reply.status_code, reply.json()["error"]["code"]) == (status, code), reply.text
    assert "set-cookie" not in reply.headers
    assert "x-session-id" not in reply.headers


def test_method_check_distinguishes_proposed_membership_from_live_recovery(monkeypatch):
    who, here, there = m.uid(), m.uid(), m.uid()
    settings = Settings(environment="test")
    identity = m.Identity(id=who, issuer="local-development", password_hash="synthetic", disabled=False)
    session = m.Session(identity_id=who, auth_method="password", revoked=False)
    db = SimpleNamespace(scalar=lambda query: None)
    held = {here: {"admin"}}
    monkeypatch.setattr(auth, "active_department_roles", lambda *args, **kwargs: (held, False))
    config = provider(who)
    monkeypatch.setattr(auth_configuration, "current", lambda *_: config)

    def allowed():
        return session_context.method_allowed(db, session, identity, there, settings)

    assert allowed() is False
    held[there] = {"staff"}
    assert allowed() is False
    held[there].add("admin")
    assert allowed() is True
    identity.password_hash = None
    assert allowed() is False
    identity.password_hash = "synthetic"
    del held[there]
    config = provider(m.uid())
    assert allowed() is True
    assert session_context._eligible_departments(db, session, identity, settings) == {here}
    session.auth_method = "oidc"
    assert allowed() is False
    config = provider(who)
    assert allowed() is True
    config.institutional_bindings[0].issuer = "https://other.example.test"
    assert allowed() is False


def test_switch_rotates_secrets_and_rebuilds_the_actor_and_audit_in_each_organisation(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    client = h.client("staff")
    moment = freeze_clock(monkeypatch)
    who, person = h.seed["identities"]["staff"], h.seed["people"][0]
    here, there = scope(h.seed), scope(other)
    source = proof(client)
    old_id, old_token = source["X-Session-Id"], client.cookies["rota_session"]
    with transaction(owner, write=True) as db:
        grant(db, who, there["department_id"])
        grant(db, who, there["department_id"], role="approver")
        grant(db, who, sibling["id"], role="auditor")
        old = db.get(m.Session, old_id)
        old.oidc_id_token = "synthetic-legacy-token"
        created = aware(old.created_at)
        org = db.get(m.Organisation, here["organisation_id"])
        department = db.get(m.Department, here["department_id"])
        original = {"id": org.id, "name": org.name, "departments": [
            {"id": department.id, "name": department.name}, {"id": sibling["id"], "name": sibling["name"]}]}
        original["departments"].sort(key=lambda item: item["name"])
        destination = db.get(m.Department, there["department_id"])
        destination.session_max_unlimited, destination.session_max_hours = False, 1
        destination.session_idle_unlimited = True
        target = {"id": destination.organisation_id, "name": db.get(m.Organisation, destination.organisation_id).name,
                  "departments": [{"id": destination.id, "name": destination.name}]}
    freeze_clock(monkeypatch, moment + timedelta(minutes=2))
    choices = client.get(PATH, headers=source)
    assert choices.headers["x-session-id"] == old_id
    assert choices.headers["cache-control"] == "no-store"
    assert choices.json() == {"current": here, "organisations": sorted([original, target], key=lambda item: item["name"])}
    reply = client.post(PATH, json=there, headers=source)
    assert reply.status_code == 200 and reply.json() == there
    new_id = reply.headers["x-session-id"]
    assert new_id != old_id
    assert client.cookies["rota_session"] != old_token
    assert client.cookies["rota_csrf"] != source["X-CSRF-Token"]
    assert any(cookie.startswith("rota_session=") and "HttpOnly" in cookie for cookie in reply.headers.get_list("set-cookie"))
    fresh = {"X-Session-Id": new_id, "X-CSRF-Token": client.cookies["rota_csrf"]}
    assert client.head("/auth/session", headers=fresh).status_code == 204
    me = client.get("/api/me", headers=fresh)
    assert me.json()["roles"] == ["approver", "coordinator"]
    assert me.json()["organisation"]["id"] == there["organisation_id"]
    assert me.json()["department"]["id"] == there["department_id"]
    assert me.json()["person_id"] is None and person not in me.text
    assert here["organisation_id"] not in me.text and here["department_id"] not in me.text
    assert client.get(PATH, headers=fresh).json()["current"] == there
    assert_refused(client.post(PATH, json=here, headers={**fresh, "X-Session-Id": old_id}), 401, "SESSION_EXPIRED")
    assert_refused(client.post(PATH, json=here, headers={**source, "X-Session-Id": new_id}), 403, "CSRF_FAILED")
    with TestClient(h.app, base_url=h.settings.public_origin) as obsolete:
        obsolete.cookies.set("rota_session", old_token)
        assert_refused(obsolete.get(PATH), 401, "SESSION_EXPIRED")
    with transaction(owner) as db:
        old, new = db.get(m.Session, old_id), db.get(m.Session, new_id)
        assert old.revoked and not new.revoked and new.identity_id == who
        assert old.oidc_id_token is None and new.oidc_id_token is None
        assert aware(new.created_at) == created and aware(new.expires_at) == created + timedelta(hours=1)
        events = {event.action: event for event in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.correlation_id == reply.headers["x-correlation-id"]))}
        assert set(events) == {"auth.sign_in", "auth.sign_out"}
        for action, session, local_person in (("auth.sign_out", old, person), ("auth.sign_in", new, None)):
            event = events[action]
            assert (event.department_id, event.target_id, event.actor_id) == (session.department_id, session.id, who)
            assert event.detail["context_switch"] is True
            assert event.detail["person_id"] == local_person
            assert old_token not in str(event.detail) and "synthetic-legacy-token" not in str(event.detail)
    assert client.post(PATH, json=here, headers=fresh).json() == here
    assert client.get("/api/me").json()["person_id"] == person


def test_discovery_and_switch_use_live_local_grants_and_never_reveal_a_refused_target(tenants, monkeypatch):
    h, owner, other, sibling = tenants
    client = h.client("staff")
    headers, target = proof(client), scope(other)
    moment = freeze_clock(monkeypatch)
    # Pick a date across UTC midnight from the server, regardless of the time of the run.
    zone = "Pacific/Kiritimati" if moment.hour >= 10 else "Pacific/Pago_Pago"
    today = moment.astimezone(ZoneInfo(zone)).date()
    assert today != moment.date()
    who, department_id = h.seed["identities"]["staff"], target["department_id"]

    def hidden():
        answer = client.get(PATH, headers=headers)
        assert answer.status_code == 200
        assert all(value not in answer.text for value in (*target.values(), sibling["id"]))
        response = client.post(PATH, json=target, headers=headers)
        assert_refused(response, 404, "NOT_FOUND")
        assert all(value not in response.text for value in (*target.values(), "Second synthetic organisation"))
        return response.json()["error"]

    denied = hidden()
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, target["organisation_id"]).timezone = zone
        grant(db, who, department_id, starts_on=today + timedelta(days=1))
        grant(db, who, department_id, ends_on=today)
        grant(db, who, department_id, revoked=True)
    assert hidden() == denied
    with transaction(owner, write=True) as db:
        binding = grant(db, who, department_id, starts_on=today, ends_on=today + timedelta(days=1))
    assert department_id in client.get(PATH).text
    for key in target:
        response = client.post(PATH, json={**target, key: scope(h.seed)[key]}, headers=headers)
        assert_refused(response, 404, "NOT_FOUND")
        assert response.json()["error"] == denied
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, target["organisation_id"]).paused_at = moment
    assert hidden() == denied
    with transaction(owner, write=True) as db:
        db.get(m.Organisation, target["organisation_id"]).paused_at = None
        db.get(m.RoleBinding, binding).revoked = True
    assert hidden() == denied
    assert proof(client) == headers


def test_switch_requires_both_proofs_and_a_live_source(tenants):
    h, owner, other, _ = tenants
    client = h.client("staff")
    headers, target = proof(client), scope(other)
    who = h.seed["identities"]["staff"]
    with transaction(owner, write=True) as db:
        grant(db, who, other["department_id"])
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as anonymous:
        assert_refused(anonymous.post(PATH, json=target, headers=headers), 401, "AUTH_REQUIRED")
    assert_refused(client.post(PATH, json=target), 401, "SESSION_EXPIRED")
    for key, value, status, error in (("X-Session-Id", str(uuid4()), 401, "SESSION_EXPIRED"),
                                      ("X-CSRF-Token", "", 403, "CSRF_FAILED"),
                                      ("X-CSRF-Token", "bad", 403, "CSRF_FAILED")):
        assert_refused(client.post(PATH, json=target, headers={**headers, key: value}), status, error)
    assert_refused(client.post(PATH, json={**target, "identity_id": who}, headers=headers), 422, "SCHEMA_INVALID")
    assert proof(client) == headers
    with transaction(owner, write=True) as db:
        db.get(m.Identity, who).disabled = True
    assert_refused(client.post(PATH, json=target, headers=headers), 401, "ACCESS_REVOKED")


def test_password_choices_recheck_recovery_after_discovery(tenants):
    h, owner, other, _ = tenants
    client = h.client("staff")
    headers, target = proof(client), scope(other)
    who, department = h.seed["identities"]["staff"], target["department_id"]
    with transaction(owner, write=True) as db:
        grant(db, who, department)
        grant(db, who, h.seed["department_id"], role="admin")
        binding = grant(db, who, department, role="admin")
        db.add(m.AuthConfiguration(id="environment", data=provider(who).model_dump(mode="json")))
    assert department in client.get(PATH, headers=headers).text
    with transaction(owner, write=True) as db:
        db.get(m.RoleBinding, binding).revoked = True
    reply = client.post(PATH, json=target, headers=headers)
    assert_refused(reply, 404, "NOT_FOUND")
    unknown = client.post(PATH, json={**target, "department_id": m.uid()}, headers=headers)
    assert_refused(unknown, 404, "NOT_FOUND")
    assert reply.json()["error"] == unknown.json()["error"]
    choices = client.get(PATH, headers=headers)
    assert choices.status_code == 200
    assert [d["id"] for org in choices.json()["organisations"] for d in org["departments"]] == [h.seed["department_id"]]
    assert all(value not in choices.text for value in (*target.values(), "Second synthetic organisation"))
    assert proof(client) == headers
    with transaction(owner, write=True) as db:
        db.get(m.RoleBinding, binding).revoked = False
    reply = client.post(PATH, json=target, headers=headers)
    assert reply.status_code == 200 and reply.json() == target


def test_switch_fails_closed_on_insufficient_method_or_age_and_uses_current_oidc_link(tenants, monkeypatch):
    h, owner, other, _ = tenants
    client = h.client("staff")
    headers, target = proof(client), scope(other)
    who, session_id = h.seed["identities"]["staff"], headers["X-Session-Id"]
    moment = freeze_clock(monkeypatch)
    issuer = "https://idp.example.test"
    config = {"mode": "institutional_only", "institutional_enabled": True, "issuer": issuer,
              "client_id": "synthetic", "allowed_hosts": ["idp.example.test"]}

    def refused(status=404, code="NOT_FOUND"):
        choices = client.get(PATH, headers=headers)
        assert choices.status_code == 200
        assert all(value not in choices.text for value in (*target.values(), "Second synthetic organisation"))
        assert_refused(client.post(PATH, json=target, headers=headers), status, code)
        assert proof(client) == headers

    with transaction(owner, write=True) as db:
        grant(db, who, h.seed["department_id"], role="admin")
        grant(db, who, target["department_id"])
        db.add(m.AuthConfiguration(id="environment", data=config))
    refused()  # A password recovery role here cannot waive the institutional requirement there.
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as direct:
        credentials = {"username": "staff", "password": TEST_PASSWORD}
        assert direct.post("/auth/login", json=credentials).status_code == 200
        assert direct.get(PATH).json()["current"] == scope(h.seed)
        reply = direct.post("/auth/login", json={**credentials, "department_id": target["department_id"]})
        assert_refused(reply, 401, "INVALID_LOGIN")
    for method in (None, "oidc"):
        with transaction(owner, write=True) as db:
            db.get(m.Session, session_id).auth_method = method
        refused()
    with transaction(owner, write=True) as db:
        db.get(m.AuthConfiguration, "environment").data = {
            **config, "institutional_bindings": [{"identity_id": who, "issuer": issuer, "subject": "member"}]}
        old = db.get(m.Session, session_id)
        old.oidc_id_token = "synthetic-provider-token"
        old.created_at = moment - timedelta(hours=2)
        department = db.get(m.Department, target["department_id"])
        department.session_max_unlimited, department.session_max_hours = False, 1
    refused(409, "SIGN_IN_AGAIN")
    with transaction(owner, write=True) as db:
        db.get(m.Department, target["department_id"]).session_max_hours = 3
    assert target["department_id"] in client.get(PATH, headers=headers).text
    reply = client.post(PATH, json=target, headers=headers)
    assert reply.status_code == 200 and reply.json() == target
    with transaction(owner) as db:
        new = db.get(m.Session, reply.headers["x-session-id"])
        assert new.auth_method == "oidc" and new.oidc_id_token is None


def test_destination_audit_failure_rolls_back_every_session_change(tenants, monkeypatch):
    h, owner, other, _ = tenants
    client = h.client("staff")
    headers, target = proof(client), scope(other)
    who = h.seed["identities"]["staff"]
    with transaction(owner, write=True) as db:
        grant(db, who, target["department_id"])
        original_ids = set(db.scalars(select(m.Session.id)))
    record = auth.session_event

    def fail_after_recording(db, session, *args, **kwargs):
        record(db, session, *args, **kwargs)
        if session.department_id == target["department_id"]:
            db.flush()
            raise Problem(409, "AUDIT_FAILED", "Synthetic audit failure")

    monkeypatch.setattr(auth, "session_event", fail_after_recording)
    reply = client.post(PATH, json=target, headers=headers)
    assert_refused(reply, 409, "AUDIT_FAILED")
    assert proof(client) == headers
    with transaction(owner) as db:
        assert set(db.scalars(select(m.Session.id))) == original_ids
        assert not db.get(m.Session, headers["X-Session-Id"]).revoked
        assert not db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.correlation_id == reply.headers["x-correlation-id"]))


def test_fresh_sign_in_and_account_wide_revocation_keep_person_ids_local(tenants):
    from apps.api.services.accounts import end_sessions
    h, owner, other, _ = tenants
    who = h.seed["identities"]["staff"]
    original = proof(h.client("staff"))["X-Session-Id"]
    with transaction(owner, write=True) as db:
        grant(db, who, other["department_id"])
        second = auth.issue_session(db, db.get(m.Identity, who), other["department_id"], h.settings, method="password")
        end_sessions(db, who)
        db.flush()
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id.in_([original, second["session_id"]]))).all()
        assert all("context_switch" not in event.detail for event in events)
        assert {(event.department_id, event.action, event.detail["person_id"]) for event in events} == {
            (department, action, person)
            for department, person in ((h.seed["department_id"], h.seed["people"][0]), (other["department_id"], None))
            for action in ("auth.sign_in", "auth.session_revoke")
        }

"""Session lifecycle through the supported operator and browser flows."""
from datetime import timedelta
from uuid import uuid4

import pytest
from sqlalchemy import select, text

from apps.api import auth, models as m
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from packages.domain.time import aware
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .test_accounts import anonymous
from .test_platform_organisations import PATH, harbour, owner_engine, platform, runtime  # noqa: F401
from .test_session_hardening import cookie_ages
from .test_support_access import OURS, adopt, ask, code, decide


def approved(harbour):
    h, organisation, admin = harbour
    grant = ask(h, organisation)
    decide(admin, grant)
    return f"{PATH}/{organisation}/support/{grant['id']}/open"


def sign_in(h, remember=False):
    client = anonymous(h)
    response = client.post("/auth/login", json={"username": "operator", "password": TEST_PASSWORD,
                                                "remember_me": remember})
    assert response.status_code == 200
    adopt(client, response)
    return client


def session_id(client):
    check = client.head("/auth/session")
    assert check.status_code == 204
    return check.headers["x-session-id"]


def move(client, path):
    original = session_id(client)
    token, csrf = client.cookies["rota_session"], client.cookies["rota_csrf"]
    response = client.post(path, headers={"x-session-id": original})
    assert response.status_code == 200
    assert set(response.json()) == {"expires_at", "display_name"}
    assert (original == response.headers["x-session-id"]) == (path == "/auth/refresh")
    assert client.cookies["rota_session"] != token and client.cookies["rota_csrf"] != csrf
    adopt(client, response)
    assert session_id(client) == response.headers["x-session-id"]
    return response


@pytest.mark.parametrize("remember", [False, True])
@pytest.mark.parametrize("earlier", ["original", "destination"])
def test_continued_sign_in_uses_the_earlier_term(harbour, monkeypatch, remember, earlier):
    h, organisation, _ = harbour
    path = approved(harbour)
    clock = [m.now()]
    start = freeze_clock(monkeypatch, lambda: clock[0])
    with transaction(h.app.state.engine, write=True) as db:
        home = db.get(m.Department, h.seed["department_id"])
        home.session_idle_unlimited, home.session_max_hours = True, 3
        destination = db.scalar(select(m.Department).where(m.Department.organisation_id == organisation))
        destination.session_idle_minutes = 5
        destination.session_max_hours = 1 if earlier == "destination" else 6
        destination_id = destination.id
    client = sign_in(h, remember)
    original = session_id(client)
    with transaction(h.app.state.engine, write=True) as db:
        source = db.get(m.Session, original)
        assert aware(source.authentication_expires_at) == start + (
            timedelta(days=30) if remember else timedelta(hours=3))
        if earlier == "original" and remember:
            # A fixed term from an earlier writer must stay fixed, even after the installation setting changes.
            source.authentication_expires_at = None
            source.expires_at = start + timedelta(hours=2)
    hours = 1 if earlier == "destination" else (2 if remember else 3)
    cap = start + timedelta(hours=hours)
    entered = move(client, path)
    assert aware(entered.json()["expires_at"]) == start + timedelta(minutes=5)
    assert cookie_ages(entered) == {"rota_session": hours * 3600, "rota_csrf": hours * 3600}
    clock[0] += timedelta(minutes=4)
    assert client.get("/api/me").status_code == 200
    renewed = move(client, "/auth/refresh")
    assert aware(renewed.json()["expires_at"]) == start + timedelta(minutes=9)
    assert set(cookie_ages(renewed).values()) == {hours * 3600 - 240}
    with transaction(h.app.state.engine, write=True) as db:
        destination = db.get(m.Department, destination_id)
        destination.session_idle_unlimited = destination.session_max_unlimited = True
        auth.reconcile_session_limits(db, destination_id, (5, destination.session_max_hours), (None, None))
    assert aware(move(client, "/auth/refresh").json()["expires_at"]) == cap
    left = move(client, OURS + "/leave")
    assert aware(left.json()["expires_at"]) == cap
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Session, left.headers["x-session-id"])
        assert row.remember_me is remember and aware(row.created_at) == start
        assert aware(row.authentication_expires_at) == cap
        assert db.get(m.Session, original).revoked
    clock[0] = cap
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/refresh").status_code == 401
    assert sign_in(h, remember).get("/api/me").status_code == 200


def test_declined_move_retains_both_credentials(harbour, monkeypatch):
    h, organisation, _ = harbour
    path = approved(harbour)
    clock = [m.now()]
    freeze_clock(monkeypatch, lambda: clock[0])
    client = sign_in(h, True)
    original = session_id(client)
    with transaction(h.app.state.engine, write=True) as db:
        destination = db.scalar(select(m.Department).where(m.Department.organisation_id == organisation))
        destination.session_max_hours = 1
    clock[0] += timedelta(hours=1)
    refused = client.post(path)
    assert code(refused, 409) == "SIGN_IN_AGAIN" and "set-cookie" not in refused.headers
    assert session_id(client) == original
    move(client, "/auth/refresh")


@pytest.mark.parametrize("stage", ["refresh", "enter", "leave"])
def test_sign_out_is_local_to_one_continued_sign_in(harbour, monkeypatch, stage):
    h, organisation, _ = harbour
    path = approved(harbour)
    freeze_clock(monkeypatch)
    client, other = sign_in(h), sign_in(h)
    if stage == "leave":
        move(client, path)
    original = session_id(client)
    pending = {"cookie": "rota_session=" + client.cookies["rota_session"],
               "x-csrf-token": client.cookies["rota_csrf"], "x-session-id": original}
    move(client, {"refresh": "/auth/refresh", "enter": path, "leave": OURS + "/leave"}[stage])
    if stage == "refresh":
        move(client, path)
        move(client, OURS + "/leave")
    move(client, "/auth/refresh")
    current = session_id(client)
    assert current != original
    assert client.head("/auth/session", headers={"x-session-id": original}).status_code == 401
    pending_client = anonymous(h)
    assert pending_client.get("/api/me", headers=pending).status_code == 401
    assert pending_client.post("/auth/refresh", headers=pending).status_code == 401
    for bad, status in [({"x-csrf-token": client.cookies["rota_csrf"]}, 403), ({"x-session-id": current}, 401)]:
        denied = pending_client.post("/auth/logout", headers={**pending, **bad})
        assert denied.status_code == status and "set-cookie" not in denied.headers
        assert session_id(client) == current
    done = pending_client.post("/auth/logout", headers=pending)
    assert done.status_code == 200 and done.json() == {"signed_out": True}
    assert client.get("/api/me").status_code == 401
    assert client.post("/auth/refresh").status_code == 401
    fresh = sign_in(h)
    assert pending_client.post("/auth/logout", headers=pending).status_code == 200
    assert fresh.get("/api/me").status_code == other.get("/api/me").status_code == 200
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, organisation if stage == "enter" else h.seed["organisation_id"])
        session = db.get(m.Session, current)
        assert session.revoked
        event = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == current, m.AuditEvent.action == "auth.sign_out")).one()
        assert event.department_id == session.department_id and event.actor_id == session.identity_id
        assert event.correlation_id == done.headers["x-correlation-id"]
        assert {"continuation_id", "csrf_hash", "token_hash", "active_token_hash"}.isdisjoint(event.detail)


@pytest.mark.parametrize("first", ["logout", "refresh"])
def test_waiting_move_rechecks_the_presented_session(harbour, first):
    h, organisation, _ = harbour
    client = h.client("operator")
    token = client.cookies["rota_session"]
    with transaction(h.app.state.engine) as db:
        actor = auth.session_actor(db, token, client.cookies["rota_csrf"], h.settings)
        destination = db.scalar(select(m.Department.id).where(m.Department.organisation_id == organisation))
    assert client.post("/auth/" + first).status_code == 200
    with transaction(h.app.state.engine, write=True) as db, pytest.raises(Problem) as error:
        auth.replace_session(db, actor, destination, h.settings, presented_token=token)
    assert error.value.code == "SESSION_EXPIRED"
    assert client.get("/api/me").status_code == (401 if first == "logout" else 200)


def test_previous_writer_session_can_continue_and_be_pruned(harbour, owner_engine):
    h, _, _ = harbour
    path = approved(harbour)
    client = anonymous(h)
    token, csrf, original = str(uuid4()), str(uuid4()), str(uuid4())
    start = m.now()
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(text("""
            INSERT INTO sessions (id, identity_id, department_id, token_hash, csrf_hash, created_at, last_active_at,
                                  expires_at, revoked, revision)
            VALUES (:id, :identity, :department, :token, :csrf, :start, :start, :end, false, 1)
        """), {"id": original, "identity": h.seed["identities"]["operator"], "department": h.seed["department_id"],
               "token": auth.digest(token), "csrf": auth.digest(csrf), "start": start, "end": start + timedelta(hours=8)})
        row = db.get(m.Session, original)
        assert row.authentication_expires_at is None and not row.context_changed
        row.oidc_id_token = "synthetic-legacy-claim"
    client.cookies.set("rota_session", token, domain=client.base_url.host, path="/")
    client.cookies.set("rota_csrf", csrf, domain=client.base_url.host, path="/")
    client.headers["x-csrf-token"] = csrf
    move(client, path)
    current = session_id(client)
    with transaction(owner_engine) as db:
        assert db.get(m.SessionLogoutProof, auth._logout_key(token)).continuation_id == original
    with transaction(getattr(h, "worker_engine", h.app.state.engine), write=True) as db:
        assert db.get(m.Session, current).oidc_id_token is None
        assert db.get(m.Session, original).oidc_id_token is None
        db.delete(db.get(m.Session, original))
    pending = {"cookie": "rota_session=" + token, "x-csrf-token": csrf, "x-session-id": original}
    assert anonymous(h).post("/auth/logout", headers=pending).status_code == 200
    with transaction(getattr(h, "worker_engine", h.app.state.engine), write=True) as db:
        session = db.get(m.Session, current)
        assert session.revoked
        db.delete(session)
    with transaction(owner_engine) as db:
        assert db.get(m.SessionLogoutProof, auth._logout_key(token)) is None
        assert db.get(m.SessionContinuation, original) is None


def test_waiting_tab_uses_current_pair_only_with_a_related_binding(harbour):
    h, _, _ = harbour
    path = approved(harbour)
    client, independent = sign_in(h), sign_in(h)
    binding = {"x-session-id": session_id(client)}
    move(client, path)
    move(client, "/auth/refresh")
    current = session_id(client)
    assert client.get("/api/me", headers=binding).status_code == 401
    assert client.post("/auth/refresh", headers=binding).status_code == 401
    assert client.post("/auth/logout", headers={**binding, "x-csrf-token": "wrong"}).status_code == 403
    assert client.post("/auth/logout", headers={"x-session-id": session_id(independent)}).status_code == 401
    assert session_id(client) == current
    assert client.post("/auth/logout", headers=binding).status_code == 200
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Session, current).revoked
    for browser in (independent, sign_in(h)):
        before = session_id(browser)
        assert browser.post("/auth/logout", headers=binding).status_code == 401
        assert session_id(browser) == before


def test_refresh_keeps_the_binding_and_signs_out_once(h):
    client = h.client("staff")
    original = session_id(client)
    pending = {"cookie": "rota_session=" + client.cookies["rota_session"],
               "x-csrf-token": client.cookies["rota_csrf"], "x-session-id": original}
    move(client, "/auth/refresh")
    assert anonymous(h).post("/auth/logout", headers=pending).status_code == 200
    assert client.head("/auth/session").status_code == 401
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Session, original).revoked


def test_failed_move_rolls_back_the_continuation_and_session(harbour, monkeypatch, owner_engine):
    from apps.api.services import support_access

    h, _, _ = harbour
    path = approved(harbour)
    client = h.client("operator")
    before = session_id(client)
    key = auth._logout_key(client.cookies["rota_session"])

    def refuse(*_args, **_kwargs):
        raise Problem(409, "SUPPORT_STATE", "Refresh the page")

    with monkeypatch.context() as patch:
        patch.setattr(support_access, "_record", refuse)
        refused = client.post(path)
        assert code(refused, 409) == "SUPPORT_STATE" and "set-cookie" not in refused.headers
    assert session_id(client) == before
    with transaction(owner_engine) as db:
        assert db.get(m.SessionLogoutProof, key) is None
        assert db.get(m.SessionContinuation, before) is None
    move(client, path)


def test_waiting_tab_pair_can_itself_be_replaced(harbour):
    h, _, _ = harbour
    path = approved(harbour)
    client, independent = sign_in(h), sign_in(h)
    original = session_id(client)
    move(client, path)
    pending = {"cookie": "rota_session=" + client.cookies["rota_session"],
               "x-csrf-token": client.cookies["rota_csrf"], "x-session-id": original}
    move(client, OURS + "/leave")
    later = session_id(client)
    move(client, "/auth/refresh")
    current = session_id(client)
    waiting = anonymous(h)
    assert waiting.get("/api/me", headers=pending).status_code == 401
    assert waiting.post("/auth/refresh", headers=pending).status_code == 401
    for invalid, status in [({"x-session-id": later}, 401), ({"x-session-id": session_id(independent)}, 401),
                            ({"x-csrf-token": client.cookies["rota_csrf"]}, 403)]:
        assert waiting.post("/auth/logout", headers={**pending, **invalid}).status_code == status
        assert session_id(client) == current
    assert waiting.post("/auth/logout", headers=pending).status_code == 200
    assert client.get("/api/me").status_code == 401
    assert independent.get("/api/me").status_code == 200

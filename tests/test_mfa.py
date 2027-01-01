"""Exercise real sign-in transactions, including the unprivileged PostgreSQL runtime."""
import base64
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.auth import digest
from apps.api.db import OrganisationContextError, bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services import mfa
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD, grant_branding_editor
from .governance_support import identity
from .test_organisation_settings import save
from .test_password_login import client_for, load_cookie
from .test_postgres_roles import runtime  # noqa: F401
from .test_signin_password import provider

KEY = "ab" * 32
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()
SETUP = "/api/me/mfa/totp/"
DATABASES = ["h", pytest.param("runtime", marks=pytest.mark.postgres)]


def login(client, role="staff", **proof):
    return client.post("/auth/login", json={"username": role, "password": TEST_PASSWORD, **proof})


def setup(client, role="staff"):
    assert login(client, role).status_code == 200
    client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
    start = client.post(SETUP + "enroll")
    assert start.status_code == 200 and start.headers["cache-control"] == "no-store"
    ticket = start.json()
    code = mfa._totp(ticket["secret"], int(m.now().timestamp()) // 30)
    confirm = client.post(SETUP + "verify", json={"ticket": ticket["ticket"], "code": code})
    assert confirm.status_code == 200 and confirm.headers["cache-control"] == "no-store"
    codes = confirm.json()["codes"]
    assert len(set(codes)) == 10
    return ticket["secret"], code, codes


def test_browser_binding_expires_server_side(monkeypatch):
    start = freeze_clock(monkeypatch, datetime.fromtimestamp(3000, UTC))
    token = mfa.new_browser_token()
    assert mfa.browser_binding(token) == digest(token)
    freeze_clock(monkeypatch, start + mfa.VALIDITY)
    assert mfa.browser_binding(token) is None


def test_totp_rfc6238_six_digits():
    assert mfa._totp(RFC_SECRET, 59 // 30) == "287082"
    assert mfa._totp(RFC_SECRET, 1111111109 // 30) == "081804"


def test_totp_drift_and_monotonic_counter(monkeypatch):
    freeze_clock(monkeypatch, datetime.fromtimestamp(3000, UTC))
    for counter in (99, 100, 101):
        code = mfa._totp(RFC_SECRET, counter)
        assert mfa._counter(RFC_SECRET, code) == counter
        with pytest.raises(Problem, match=mfa.INVALID):
            mfa._counter(RFC_SECRET, code, counter)
    for counter in (98, 102):
        with pytest.raises(Problem, match=mfa.INVALID):
            mfa._counter(RFC_SECRET, mfa._totp(RFC_SECRET, counter))


def test_billing_setup_replacement_and_fresh_signin(h, monkeypatch):
    start = freeze_clock(monkeypatch)
    identity(h, "billing_only", ["billing"])
    with client_for(h, replace(h.settings, fmuc_data_key=KEY, password_login_progressive_delay=False)) as client:
        _, _, codes = setup(client, "billing_only")
        pending = client.post(SETUP + "enroll").json()
        assert pending["replacing"]
        body = {"ticket": pending["ticket"], "code": mfa._totp(pending["secret"], int(start.timestamp()) // 30)}
        assert client.post(SETUP + "verify", json=body).json()["error"]["code"] == "MFA_INVALID"
        body["current_code"] = codes[0]
        replacement = client.post(SETUP + "verify", json=body)
        assert replacement.status_code == 200
        assert client.post(SETUP + "verify", json=body).json()["error"]["code"] == "MFA_SETUP_EXPIRED"
        freeze_clock(monkeypatch, start + mfa.VALIDITY)
        assert client.post(SETUP + "enroll").json()["error"]["code"] == "SIGN_IN_AGAIN"
        challenge = login(client, "billing_only").json()["error"]["details"]["challenge"]
        rejected = login(client, "billing_only", mfa_challenge=challenge, mfa_code=codes[1])
        assert rejected.json()["error"]["code"] == "MFA_INVALID"
        assert login(client, "billing_only", mfa_challenge=challenge, mfa_code=replacement.json()["codes"][0]).is_success


def test_repeating_first_factor_does_not_reset_mfa_budget(h, monkeypatch):
    freeze_clock(monkeypatch)
    settings = replace(h.settings, fmuc_data_key=KEY, password_login_account_limit=2,
                       password_login_progressive_delay=False)
    with client_for(h, settings) as client:
        _, _, codes = setup(client)
        client.cookies.clear()
        for _ in range(2):
            challenge = login(client).json()["error"]["details"]["challenge"]
            rejected = login(client, mfa_code="INVALID", mfa_challenge=challenge)
            assert rejected.json()["error"]["code"] == "MFA_INVALID"
        limited = login(client, mfa_code=codes[0], mfa_challenge=challenge)
        assert limited.status_code == 429 and limited.json()["error"]["code"] == "RATE_LIMITED"
        assert set(client.cookies) == {"rota_mfa"}


def test_no_key_cannot_enroll_or_lock_out_the_admin(branding_editor):
    h = branding_editor
    assert h.client("admin").post(SETUP + "enroll").status_code == 503
    result = save(h, settings={"mfa_required": True}, status=409)
    assert result["error"]["code"] == "MFA_NOT_ENROLLED"
    assert login(h.client("staff")).status_code == 200


@pytest.mark.parametrize("database", DATABASES)
def test_password_mfa_single_use_and_encrypted_storage(request, database, monkeypatch):
    h = request.getfixturevalue(database)
    start = freeze_clock(monkeypatch)
    settings = replace(h.settings, fmuc_data_key=KEY, password_login_progressive_delay=False)
    with client_for(h, settings) as client:
        secret, code, codes = setup(client)
        with transaction(h.app.state.engine) as db:
            bind_organisation(db, h.seed["organisation_id"])
            factor = db.scalar(select(m.MfaFactor))
            assert secret not in factor.secret_encrypted and factor.recovery_hashes == list(map(digest, codes))
        client.cookies.clear()
        preset = mfa.new_browser_token()
        load_cookie(client, "rota_mfa", preset, "Path=/")
        first = login(client)
        assert first.cookies["rota_mfa"] != preset
        assert first.status_code == 401 and first.json()["error"]["code"] == "MFA_REQUIRED"
        assert set(client.cookies) == {"rota_mfa"}
        challenge = first.json()["error"]["details"]["challenge"]

        with client_for(h, settings) as other:
            for token in (None, preset):
                if token:
                    load_cookie(other, "rota_mfa", token, "Path=/")
                foreign = login(other, mfa_code=codes[0], mfa_challenge=challenge)
                assert foreign.json()["error"]["code"] == "MFA_REQUIRED" and not foreign.cookies
                assert foreign.json()["error"]["details"] is None and "rota_session" not in other.cookies

        def attempt(value, token=None):
            return login(client, mfa_code=value, mfa_challenge=token or challenge)

        assert attempt(codes[0], "0" * 64).json()["error"]["code"] == "MFA_REQUIRED"
        assert attempt(code).json()["error"]["code"] == "MFA_INVALID"
        freeze_clock(monkeypatch, start + timedelta(seconds=30))
        new = mfa._totp(secret, int(m.now().timestamp()) // 30)
        assert attempt(new).status_code == 200 and "rota_mfa" not in client.cookies
        challenge = login(client).json()["error"]["details"]["challenge"]
        assert attempt(new).json()["error"]["code"] == "MFA_INVALID"
        assert attempt(codes[0]).status_code == 200
        challenge = login(client).json()["error"]["details"]["challenge"]
        assert attempt(codes[0]).json()["error"]["code"] == "MFA_INVALID"
        with transaction(h.app.state.engine) as db:
            bind_organisation(db, h.seed["organisation_id"])
            records = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.like("auth.mfa_%"))).all()
            assert all(r.organisation_id == h.seed["organisation_id"] and r.outcome == "success" for r in records)
            assert sorted((r.action, r.detail["method"]) for r in records) == [
                ("auth.mfa_enroll", "totp"), ("auth.mfa_verify", "recovery"), ("auth.mfa_verify", "totp")]


@pytest.mark.parametrize("database", DATABASES)
def test_password_choice_binds_proof_and_preserves_remember_me(request, database):
    h = request.getfixturevalue(database)
    with client_for(h, replace(h.settings, fmuc_data_key=KEY)) as client:
        _, _, codes = setup(client)
        client.cookies.clear()
        with transaction(h.app.state.engine, write=True) as db:
            selected, staff = m.uid(), h.seed["identities"]["staff"]
            db.add(m.Department(id=selected, organisation_id=h.seed["organisation_id"], name="Other department"))
            db.flush()
            db.add(m.RoleBinding(identity_id=staff, department_id=selected, role="staff", starts_on=date(2020, 1, 1)))
        assert login(client).json()["error"]["code"] == "DEPARTMENT_REQUIRED"
        stale = login(client, department_id=selected).json()["error"]["details"]["challenge"]
        challenge = login(client, department_id=selected).json()["error"]["details"]["challenge"]
        assert login(client, department_id=selected, mfa_challenge=stale, mfa_code=codes[0]).json()["error"]["code"] == "MFA_REQUIRED"
        proof = {"mfa_challenge": challenge, "mfa_code": codes[0]}
        wrong = login(client, department_id=h.seed["department_id"], **proof)
        assert wrong.json()["error"]["code"] == "MFA_REQUIRED" and set(client.cookies) == {"rota_mfa"}
        assert login(client, department_id=selected, remember_me=True, **proof).status_code == 200
        with transaction(h.app.state.engine, write=True) as db:
            session = db.scalar(select(m.Session).where(m.Session.token_hash == digest(client.cookies["rota_session"])))
            assert session.department_id == selected and session.remember_me
            db.add(m.RoleBinding(identity_id=staff, department_id=selected, role="admin", starts_on=date(2020, 1, 1)))
            db.add(m.AuthConfiguration(id="environment", data=provider(staff).model_dump(mode="json")))
        client.cookies.clear()
        challenge = login(client).json()["error"]["details"]["challenge"]
        assert login(client, department_id=selected, mfa_challenge=challenge, mfa_code=codes[1]).status_code == 200
        denied = login(client, department_id=h.seed["department_id"])
        assert denied.json()["error"]["code"] == "INVALID_LOGIN" and not denied.cookies


@pytest.mark.postgres
def test_runtime_login_binds_before_policy_or_factor_lookup(runtime):  # noqa: F811
    h = grant_branding_editor(runtime)
    engine = h.app.state.engine
    with client_for(h, replace(h.settings, fmuc_data_key=KEY)) as client:
        _, _, codes = setup(client, "admin")
        h.clients["admin"] = client
        save(h, settings={"mfa_required": True})
        for context in (None, m.uid()):
            with transaction(engine, write=True) as db:
                if context:
                    bind_organisation(db, context)
                assert db.scalar(text("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class "
                                      "WHERE oid='mfa_factors'::regclass"))
                assert db.scalar(select(m.MfaFactor)) is None
                assert db.scalar(select(m.OrganisationSettings)) is None
                with pytest.raises(DBAPIError) as denied, db.begin_nested():
                    db.add(m.MfaFactor(organisation_id=h.seed["organisation_id"], identity_id=h.seed["identities"]["staff"],
                                       secret_encrypted="synthetic", last_counter=1, recovery_hashes=[]))
                    db.flush()
                assert denied.value.orig.sqlstate == "42501"
        client.cookies.clear()
        assert login(client).json()["error"]["code"] == "MFA_NOT_ENROLLED"
        required = login(client, "admin").json()["error"]
        assert required["code"] == "MFA_REQUIRED" and set(client.cookies) == {"rota_mfa"}
        assert login(client, "admin", mfa_challenge=required["details"]["challenge"], mfa_code=codes[0]).status_code == 200
        assert client.get("/api/me").json()["identity_id"] == h.seed["identities"]["admin"]


@pytest.mark.postgres
def test_login_diagnostic_rollback_keeps_tenant_binding(runtime):  # noqa: F811
    organisation_id = runtime.seed["organisation_id"]
    setting = text("SELECT current_setting('rota.organisation_id', true)")
    with transaction(runtime.app.state.engine, write=True, context={"lock_diagnostic": True}) as db:
        state = db.connection().info["rota_write"]
        original = state["lock_diagnostic_savepoint"]
        with db.begin_nested() as caller:
            with pytest.raises(OrganisationContextError, match="before any savepoint"):
                bind_organisation(db, organisation_id)
            assert caller.is_active and not db.scalar(setting)
        bind_organisation(db, organisation_id)
        replacement = state["lock_diagnostic_savepoint"]
        assert not original.is_active and replacement is db.get_nested_transaction()
        assert db.scalar(setting) == organisation_id
        replacement.rollback()
        assert db.scalar(setting) == organisation_id
        with pytest.raises(OrganisationContextError, match="another organisation"):
            bind_organisation(db, m.uid())

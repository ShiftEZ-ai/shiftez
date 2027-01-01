"""Two verified HTTPS origins, including the production-shaped non-owner PostgreSQL role."""
from datetime import date
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m, oidc
from apps.api.db import bind_organisation, organisation_engine, transaction
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.services import auth_configuration, email_messages
from packages.contracts import schemas as s
from .conftest import TEST_PASSWORD
from .test_branding_configuration import names, upload
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_signin_config import PATH, SECRET, payload, provider

FIRST, SECOND = "https://first.example", "https://second.example"


def test_secrets_are_scoped_and_excluded_from_generic_records(monkeypatch):
    from types import SimpleNamespace
    settings = SimpleNamespace(public_origin=FIRST, fmuc_data_key="00" * 32)
    row = m.OrganisationAuthConfiguration(organisation_id="first", previous={"secret_ciphertext": "old"})
    other = m.OrganisationAuthConfiguration(organisation_id="second")
    row.secret_ciphertext = encrypt_secret(SECRET, auth_configuration._context(row), settings)
    assert decrypt_secret(row.secret_ciphertext, auth_configuration._context(row), settings) == SECRET
    with pytest.raises(RuntimeError, match="cannot be decrypted"):
        decrypt_secret(row.secret_ciphertext, auth_configuration._context(other), settings)
    for config in (row, m.AuthConfiguration(previous=row.previous, secret_ciphertext=row.secret_ciphertext)):
        assert {"data", "previous", "secret_ciphertext"}.isdisjoint(record(config))
    assert "secret_ciphertext" not in record(m.PaymentProviderSettings(secret_ciphertext="encrypted"))
    with pytest.raises(ValueError, match="verified"):
        record(m.OrganisationAuthDomain(hostname="first.example"))
    with pytest.raises(Problem, match="verified sign-in"):
        auth_configuration.login_host(SimpleNamespace(scalar=lambda _: ""), "first")
    row.secret_ciphertext, row.data = "", {}
    monkeypatch.setattr(auth_configuration, "configuration", lambda db: row)
    with pytest.raises(Problem, match="data key"):
        auth_configuration.effective(SimpleNamespace(info={}), settings, secret=True)


@pytest.fixture
def routed(tenants):
    h, owner, other, sibling = tenants
    object.__setattr__(h.settings, "fmuc_data_key", "00" * 32)
    for seed, prefix, host in [(h.seed, "", FIRST), (other, OTHER, SECOND)]:
        with transaction(owner, write=True) as db:
            bind_organisation(db, seed["organisation_id"])
            db.add(m.OrganisationAuthDomain(organisation_id=seed["organisation_id"], hostname=urlparse(host).hostname))
            db.add(m.RoleBinding(identity_id=seed["identities"][prefix + "admin"], role=s.INSTALLATION_ADMIN_ROLE,
                                 department_id=seed["department_id"], starts_on=date(2020, 1, 1)))
    with transaction(owner, write=True) as db:
        db.add(m.ApplicationBranding(id="application", data={"app_name": "Private legacy name"}))
        db.add(m.AuthConfiguration(id="environment", data=s.AuthSettings.model_validate({
            key: value for key, value in provider(h).items() if key in s.AuthSettings.model_fields
        }).model_dump(), secret_ciphertext="unreadable", previous={"data": {}}))
    return h, owner, other, sibling


def test_scoped_admin_test_reset_undo_and_runtime_rls(routed, monkeypatch):
    h, _, other, _ = routed
    a, b = h.client("admin"), h.client(OTHER + "admin")
    assert h.client("coordinator").get(PATH).status_code == 403
    initial = b.get(PATH).json()
    assert initial["institutional_bindings"] == [] and not initial["client_secret_set"] and not initial["can_undo"]
    assert initial["issuer"] == "" and initial["redirect_uri"] == SECOND + "/auth/callback"
    assert a.put(PATH, json=provider(h, login_hosts=["second.example"])).status_code == 422
    saved = a.put(PATH, json=provider(h, client_secret=SECRET))
    assert saved.status_code == 200 and SECRET not in saved.text and saved.json()["client_secret_set"]
    redirected = provider(h, expected_revision=1, discovery_url="https://other.test/discovery",
                          allowed_hosts=["idp.test", "other.test"])
    assert a.put(PATH, json=redirected).json()["error"]["code"] == "AUTH_SECRET_REPLACE"
    assert b.get(PATH).json() == initial
    assert b.put(PATH, json=provider(h)).status_code == 404
    assert b.post(PATH + "/undo", json=payload()).status_code == 409
    seen = []
    monkeypatch.setattr(oidc, "document", lambda cfg: seen.append(cfg.oidc_redirect_uri) or {"jwks_uri": "keys"})
    monkeypatch.setattr(oidc, "signing_keys", lambda *_: {"keys": [{}]})
    assert a.post(PATH + "/test-connection", json={"expected_revision": 1}).json()["ok"]
    assert seen == [FIRST + "/auth/callback"]
    assert a.request("DELETE", PATH, json=payload(expected_revision=1)).status_code == 200
    with transaction(organisation_engine(h.app.state.engine, h.seed["organisation_id"])) as db:
        ciphertext = auth_configuration.configuration(db).previous["secret_ciphertext"]
    for suffix in ("csv", "jsonl"):
        audit = a.get(f"/api/audit.{suffix}?action=auth")
        assert audit.status_code == 200 and "auth.config.reset" in audit.text
        assert all(v not in audit.text for v in (SECRET, ciphertext, "secret_ciphertext", "hospital-staff-subject", "first.example"))
    assert a.post(PATH + "/undo", json=payload(expected_revision=2)).json()["client_secret_set"]
    assert b.get(PATH).json() == initial
    with transaction(organisation_engine(h.app.state.engine, h.seed["organisation_id"])) as db:
        row = auth_configuration.configuration(db)
        assert row.secret_ciphertext == ciphertext and SECRET not in ciphertext and ciphertext != "unreadable"
        assert auth_configuration.effective(db, h.settings, secret=True).oidc_client_secret == SECRET
    if h.app.state.engine.dialect.name == "postgresql":
        with transaction(organisation_engine(h.app.state.engine, other["organisation_id"])) as db:
            assert db.scalar(text("SELECT row_security_active('organisation_auth_configurations')"))
            assert db.scalar(select(m.OrganisationAuthConfiguration.id)) is None
            assert db.scalars(select(m.OrganisationAuthDomain.hostname)).all() == ["second.example"]
            assert not db.scalar(text("SELECT has_table_privilege('organisation_auth_domains', 'UPDATE')"))
        with pytest.raises(DBAPIError, match="row-level security"), transaction(h.app.state.engine, write=True) as db:
            bind_organisation(db, other["organisation_id"])
            db.add(m.OrganisationBranding(organisation_id=h.seed["organisation_id"], data={}))
            db.flush()


def test_branding_assets_history_and_defaults(routed):
    h, _, _, _ = routed
    image = upload(h)
    change = names(app_name="First only", short_name="First team", emblem_image_id=image["image_id"])
    h.command("admin", "branding.update", change, revision=1)
    h.command(OTHER + "admin", "branding.update", change, revision=1, status=404)
    h.command(OTHER + "admin", "branding.update", names(app_name="Second only"), revision=1)
    with transaction(organisation_engine(h.app.state.engine, h.seed["organisation_id"])) as db:
        assert email_messages.acknowledgement(db, h.settings, "/n/example") == {
            "acknowledge_url": FIRST + "/n/example", "short_name": "First team"}
    with TestClient(h.app, base_url=FIRST) as a, TestClient(h.app, base_url=SECOND) as b:
        assert a.get("/api/branding").json()["app_name"] == "First only"
        assert b.get("/api/branding").json()["app_name"] == "Second only"
        manifest = a.get("/assets/manifest.webmanifest").json()
        assert manifest["name"] == "First only"
        for url in (image["url"], manifest["icons"][0]["src"]):
            assert a.get(url).status_code == 200 and b.get(url).status_code == 404
        assert "First only" not in h.client(OTHER + "admin").get("/api/admin/branding/history").text
        h.command("admin", "branding.undo", {"reason": "Restore prior name"}, revision=2)
        assert a.get("/api/branding").json()["app_name"] == s.BRANDING_DEFAULTS["app_name"]
        assert b.get("/api/branding").json()["app_name"] == "Second only"
        assert h.client("admin").get("/api/branding").json()["app_name"] == s.BRANDING_DEFAULTS["app_name"]


def test_password_choice_rechecks_destination_policy(routed):
    h, owner, other, sibling = routed
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["staff"], department_id=other["department_id"],
                             role="staff", starts_on=date(2020, 1, 1)))
    login = {"username": "staff", "password": TEST_PASSWORD, "remember_me": True}
    origin = h.settings.public_origin
    with TestClient(h.app, base_url=origin, headers={"origin": origin}) as client:
        response = client.post("/auth/login", json=login)
        assert response.status_code == 409 and "rota_session" not in client.cookies
        assert {d["id"] for d in response.json()["error"]["details"]["departments"]} == {
            h.seed["department_id"], other["department_id"]}
        assert h.client("admin").put(PATH, json=provider(h, mode="institutional_only", institutional_bindings=[])).status_code == 200
        for request in (login, {**login, "department_id": other["department_id"]}):
            assert client.post("/auth/login", json=request).status_code == 200
            assert client.get("/api/me").json()["organisation"]["id"] == other["organisation_id"]
        assert client.post("/auth/login", json={**login, "department_id": h.seed["department_id"]}).status_code == 401
    with TestClient(h.app, base_url=FIRST, headers={"origin": FIRST}) as client:
        admin = {**login, "username": "admin"}
        response = client.post("/auth/login", json=admin)
        assert response.status_code == 409
        assert {d["id"] for d in response.json()["error"]["details"]["departments"]} == {
            h.seed["department_id"], sibling["id"]}
        assert client.post("/auth/login", json={**admin, "department_id": sibling["id"]}).status_code == 200


def test_host_bound_callback_and_department_choice(routed, monkeypatch):
    h, owner, other, sibling = routed
    assert h.client("admin").put(PATH, json=provider(h, client_secret=SECRET)).status_code == 200
    assert h.client(OTHER + "admin").put(PATH, json=provider(h, institutional_bindings=[])).status_code == 200
    with transaction(owner, write=True) as db:
        for department in (sibling["id"], other["department_id"]):
            db.add(m.RoleBinding(identity_id=h.seed["identities"]["staff"], department_id=department,
                                 role="staff", starts_on=date(2020, 1, 1)))
    monkeypatch.setattr(oidc, "document", lambda _: {"authorization_endpoint": "https://idp.test/authorize"})
    exchanged = []
    monkeypatch.setattr(oidc, "exchange", lambda cfg, *_: exchanged.append(cfg.oidc_client_secret)
                        or ({"sub": "hospital-staff-subject"}, None))
    with TestClient(h.app, base_url=FIRST, headers={"origin": FIRST}, follow_redirects=False) as a, \
            TestClient(h.app, base_url=SECOND, headers={"origin": SECOND}, follow_redirects=False) as b:
        for host in ("unknown.example", "second.example@first.example", "first.example/path"):
            assert a.get("/auth/config", headers={"host": host}).status_code == 400
        assert a.get("/auth/config").json()["institutional_login"]
        assert h.client("admin").get("/auth/start?identifier=a@first.example").status_code == 404
        assert a.post("/auth/identify", json={"identifier": "staff"}).json() == a.post(
            "/auth/identify", json={"identifier": "unknown"}).json()
        assert a.post("/auth/login", json={"username": OTHER + "admin", "password": TEST_PASSWORD}).status_code == 403
        started = a.get("/auth/start?identifier=someone@second.example")
        query = parse_qs(urlparse(started.headers["location"]).query)
        assert query["redirect_uri"] == [FIRST + "/auth/callback"]
        state = query["state"][0]
        b.cookies.set("rota_oidc_browser", a.cookies["rota_oidc_browser"])
        params = {"state": state, "code": "synthetic"}
        assert b.get("/auth/callback", params=params).headers["location"] == "/?signin_error=expired"
        assert not exchanged
        assert b.post("/auth/oidc/cancel", json={"continuation": state}).status_code == 200
        b.cookies.set("rota_oidc_browser", a.cookies["rota_oidc_browser"])
        assert "signin_choice=" in a.get("/auth/callback", params=params).headers["location"]
        assert exchanged == [SECRET]
        choice = {"continuation": state}
        assert b.get("/auth/oidc/departments", params=choice).status_code == 401
        choices = a.get("/auth/oidc/departments", params=choice).json()["departments"]
        assert {item["id"] for item in choices} == {sibling["id"], h.seed["department_id"]}
        url = "/auth/oidc/department"
        assert a.post(url, json={**choice, "department_id": other["department_id"]}).status_code == 403
        assert a.post(url, json={**choice, "department_id": sibling["id"]}).status_code == 200
        assert a.get("/api/me").json()["organisation"]["id"] == h.seed["organisation_id"]

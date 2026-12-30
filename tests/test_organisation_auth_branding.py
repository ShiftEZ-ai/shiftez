from types import SimpleNamespace

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.services import auth_configuration, branding
from packages.contracts.schemas import AuthSettings, BrandingSettings


def _settings():
    return SimpleNamespace(
        fmuc_data_key="00" * 32,
        public_origin="https://rota.test",
        environment="test",
        deployment="test",
        oidc_issuer="",
        oidc_client_id="",
        oidc_client_secret="",
    )


def test_organisation_effective_auth_isolated_and_falls_back_to_system():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    with Session(engine) as db:
        first, second = m.Organisation(id=m.uid(), name="First"), m.Organisation(id=m.uid(), name="Second")
        db.add_all([first, second, m.AuthConfiguration(id="environment", data=AuthSettings(issuer="https://system.example").model_dump())])
        secret = encrypt_secret("first-secret", auth_configuration.SECRET_CONTEXT, _settings())
        db.add(m.OrganisationAuthConfiguration(organisation_id=first.id, data=AuthSettings(
            issuer="https://first.example", institutional_enabled=True, mode="institutional_only",
            client_id="first", allowed_hosts=["first.example"]).model_dump(), secret_ciphertext=secret))
        db.commit()
        assert auth_configuration.current(db, _settings(), first.id).issuer == "https://first.example"
        assert auth_configuration.current(db, _settings(), second.id).issuer == "https://system.example"
        effective = auth_configuration.effective(db, _settings(), organisation_id=first.id, secret=True)
        assert effective.oidc_client_secret == "first-secret"
        assert auth_configuration.effective(db, _settings(), organisation_id=second.id).oidc_issuer == "https://system.example"


def test_discovery_and_branding_never_cross_organisation():
    engine = create_engine("sqlite://")
    m.Base.metadata.create_all(engine)
    with Session(engine) as db:
        first, second = m.Organisation(id=m.uid(), name="First"), m.Organisation(id=m.uid(), name="Second")
        db.add_all([first, second])
        db.add_all([
            m.OrganisationAuthDomain(organisation_id=first.id, hostname="first.example"),
            m.OrganisationAuthDomain(organisation_id=second.id, hostname="second.example"),
            m.ApplicationBranding(id="application", data=BrandingSettings(app_name="System").model_dump()),
            m.OrganisationBranding(organisation_id=first.id, data=BrandingSettings(app_name="First").model_dump()),
        ])
        db.commit()
        assert auth_configuration.discover_organisation(db, "first.example") == first.id
        assert auth_configuration.discover_organisation(db, "unknown.example") is None
        assert branding.settings(db, first.id)["app_name"] == "First"
        assert branding.settings(db, second.id)["app_name"] == "System"


def test_auth_config_api_selects_verified_organisation_host(h):
    from fastapi.testclient import TestClient
    from apps.api.db import transaction

    second_id = m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Organisation(id=second_id, name="Second"))
        db.add(m.OrganisationAuthDomain(organisation_id=second_id, hostname="second.example"))
        db.add(m.OrganisationAuthConfiguration(organisation_id=second_id, data=AuthSettings(
            issuer="https://second.example", institutional_enabled=True, mode="institutional_only",
            client_id="second", allowed_hosts=["second.example"]).model_dump()))
    response = TestClient(h.app, base_url="https://second.example").get("/auth/config")
    assert response.status_code == 200
    assert response.json()["institutional_login"] is True

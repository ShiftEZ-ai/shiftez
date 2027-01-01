"""Behaviour and security tests for the four previously uncovered API routes.

Refs #109. Covers:
- POST /api/admin/auth-config/test-connection
- GET /api/absence-report-settings
- GET /api/reference-imports
- GET /api/staff-imports/template.csv
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from apps.api import models as m, oidc
from apps.api.db import transaction
from apps.api.services import staff_import
from packages.contracts import schemas as s
from .api_security_support import db_digest
from .governance_support import identity
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def _install_admin_roles(h):
    identity(h, "programme_lead", ["programme_lead"], person=h.seed["people"][0])
    if s.INSTALLATION_ADMIN_ROLE not in h.seed["identities"]:
        identity(h, s.INSTALLATION_ADMIN_ROLE, [s.INSTALLATION_ADMIN_ROLE])


@pytest.mark.usefixtures("public_oidc_dns")
def test_auth_config_test_connection_behaviour_and_access(h, monkeypatch):
    _install_admin_roles(h)
    path = "/api/admin/auth-config/test-connection"
    origin = {"origin": h.settings.public_origin}

    # Signed out -> 401; missing origin -> 403 ORIGIN_REJECTED; missing CSRF -> 403.
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        assert anon.post(path, json={"expected_revision": 0}).status_code == 403
        resp = anon.post(path, headers=origin, json={"expected_revision": 0})
        assert resp.status_code == 401 and resp.json()["error"]["code"] == "AUTH_REQUIRED"

    inst = h.client(s.INSTALLATION_ADMIN_ROLE)
    no_csrf = inst.post(path, headers={**origin, "x-csrf-token": ""}, json={"expected_revision": 0})
    assert no_csrf.status_code == 403 and no_csrf.json()["error"]["code"] == "CSRF_FAILED"

    # Every role outside access.installation_admin is refused with 403 FORBIDDEN.
    allowed_auth_admin = set(s.PERMISSIONS["access.installation_admin"])
    for role in s.ROLE_NAMES:
        if role in allowed_auth_admin:
            continue
        client = h.client(role)
        resp = client.post(
            path,
            headers={**origin, "x-csrf-token": client.cookies["rota_csrf"]},
            json={"expected_revision": 0},
        )
        assert resp.status_code == 403 and resp.json()["error"]["code"] == "FORBIDDEN", role

    csrf_headers = {**origin, "x-csrf-token": inst.cookies["rota_csrf"]}

    # Unconfigured OIDC -> 409 OIDC_UNCONFIGURED.
    unconfigured = inst.post(path, headers=csrf_headers, json={"expected_revision": 0})
    assert unconfigured.status_code == 409
    assert unconfigured.json()["error"]["code"] == "OIDC_UNCONFIGURED"

    # Save a synthetic OIDC configuration via PUT /api/admin/auth-config.
    saved = inst.put(
        "/api/admin/auth-config",
        headers=csrf_headers,
        json={
            "expected_revision": 0,
            "confirmed": True,
            "reason": "Synthetic OIDC setup for connection test",
            "mode": "password_only",
            "institutional_enabled": True,
            "issuer": "https://idp.test",
            "client_id": "shiftez-synthetic-client",
            "allowed_hosts": ["idp.test"],
            "institutional_bindings": [
                {"identity_id": h.seed["identities"]["staff"], "subject": "synthetic-staff-sub"},
            ],
        },
    )
    assert saved.status_code == 200, saved.text
    revision = saved.json()["revision"]

    # Stale revision -> 409.
    stale = inst.post(path, headers=csrf_headers, json={"expected_revision": revision + 99})
    assert stale.status_code == 409

    # Mocked discovery + JWKS success -> 200 ok=True, leaves DB unchanged.
    monkeypatch.setattr(oidc, "document", lambda _settings: {"jwks_uri": "https://idp.test/jwks"})
    monkeypatch.setattr(oidc, "signing_keys", lambda _settings, _uri: {"keys": [{"kid": "k1", "kty": "RSA"}]})
    before = db_digest(h.app.state.engine)
    ok_resp = inst.post(path, headers=csrf_headers, json={"expected_revision": revision})
    assert ok_resp.status_code == 200, ok_resp.text
    result = s.AuthConnectionResult.model_validate(ok_resp.json())
    assert result.ok is True and result.revision == revision
    assert "verified" in result.message.lower()
    assert db_digest(h.app.state.engine) == before

    # Empty signing keys -> 200 ok=False with fixed sanitized message (no leaked internals).
    monkeypatch.setattr(oidc, "signing_keys", lambda _settings, _uri: {"keys": []})
    empty_keys = inst.post(path, headers=csrf_headers, json={"expected_revision": revision})
    assert empty_keys.status_code == 200
    assert empty_keys.json()["ok"] is False

    # Unexpected exception carrying secret-like text -> fixed sanitized message without leaking exception text.
    def boom(_settings):
        raise ConnectionError("https://internal-secret-token.invalid/fail")

    monkeypatch.setattr(oidc, "document", boom)
    failed = inst.post(path, headers=csrf_headers, json={"expected_revision": revision})
    assert failed.status_code == 200
    assert failed.json()["ok"] is False
    assert "internal-secret-token" not in failed.text


def test_absence_report_settings_behaviour_and_tenant_isolation(tenants):
    h, owner, other, sibling = tenants
    _install_admin_roles(h)
    path = "/api/absence-report-settings"

    # Signed out -> 401.
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        resp = anon.get(path)
        assert resp.status_code == 401 and resp.json()["error"]["code"] == "AUTH_REQUIRED"

    # Default value across every department role; the Billing manager is refused.
    h.get(s.BILLING_ROLE, path, status=403)
    for role in s.DEPARTMENT_MEMBER_ROLES:
        body = h.get(role, path)
        assert body == {"document_required": False, "revision": 1}, role

    # Admin updates local department setting; non-admin roles cannot update it.
    h.command("staff", "absence_report.settings", {"document_required": True, "reason": "Unauthorized"},
              revision=1, status=403)
    updated = h.command("admin", "absence_report.settings", {"document_required": True, "reason": "Require note"},
                        revision=1)
    assert updated["document_required"] is True and updated["revision"] == 2
    assert h.get("staff", path) == {"document_required": True, "revision": 2}

    # Sibling department and second organisation remain unaffected.
    sibling_coord = "abs_settings_sibling_coord"
    identity(h, sibling_coord, ["coordinator"], department=sibling["id"])
    assert h.get(sibling_coord, path) == {"document_required": False, "revision": 1}
    assert h.get(OTHER + "admin", path) == {"document_required": False, "revision": 1}

    # Undo restores original value and bumps revision.
    undo = updated["undo"]
    restored = h.command("admin", undo["kind"], undo["payload"], revision=undo["expected_revision"])
    assert restored["document_required"] is False and restored["revision"] == 3
    assert h.get("coordinator", path) == {"document_required": False, "revision": 3}


def test_reference_imports_behaviour_and_tenant_isolation(tenants):
    h, owner, other, sibling = tenants
    _install_admin_roles(h)
    path = "/api/reference-imports"

    # Signed out -> 401.
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        resp = anon.get(path)
        assert resp.status_code == 401 and resp.json()["error"]["code"] == "AUTH_REQUIRED"

    # Role enforcement: only coordinator (and admin inheriting coordinator) may read.
    for role in s.ROLE_NAMES:
        if role in {"admin", "coordinator"}:
            assert h.get(role, path) == {"imports": []}, role
        else:
            resp = h.client(role).get(path)
            assert resp.status_code == 403 and resp.json()["error"]["code"] == "FORBIDDEN", role

    # Seed one non-rotation reference import and one rotation-format import in local dept,
    # plus one in sibling dept and one in second org.
    with transaction(owner, write=True) as db:
        local_ref = m.ReferenceImport(
            department_id=h.seed["department_id"],
            archive_sha256="1" * 64,
            source_name="local-reference.zip",
            manifest={"files": [{"path": "data/local.json"}]},
        )
        rotation_ref = m.ReferenceImport(
            department_id=h.seed["department_id"],
            archive_sha256="2" * 64,
            source_name="rotation-only.zip",
            manifest={"format": s.ROTATION_REFERENCE_FORMAT, "files": []},
        )
        sibling_ref = m.ReferenceImport(
            department_id=sibling["id"],
            archive_sha256="3" * 64,
            source_name="sibling-reference.zip",
            manifest={"files": [{"path": "data/sibling.json"}]},
        )
        org2_ref = m.ReferenceImport(
            department_id=other["department_id"],
            archive_sha256="4" * 64,
            source_name="org2-reference.zip",
            manifest={"files": [{"path": "data/org2.json"}]},
        )
        db.add_all([local_ref, rotation_ref, sibling_ref, org2_ref])
        db.flush()
        local_id, sibling_id, org2_id = local_ref.id, sibling_ref.id, org2_ref.id

    local_body = h.get("coordinator", path)
    assert [row["id"] for row in local_body["imports"]] == [local_id]
    assert local_body["imports"][0]["source_name"] == "local-reference.zip"
    assert "sibling-reference.zip" not in str(local_body)
    assert "org2-reference.zip" not in str(local_body)

    sibling_coord = "ref_imports_sibling_coord"
    identity(h, sibling_coord, ["coordinator"], department=sibling["id"])
    assert [row["id"] for row in h.get(sibling_coord, path)["imports"]] == [sibling_id]
    assert [row["id"] for row in h.get(OTHER + "coordinator", path)["imports"]] == [org2_id]


def test_staff_import_template_csv_behaviour_and_access(h):
    _install_admin_roles(h)
    path = "/api/staff-imports/template.csv"

    # Signed out -> 401.
    with TestClient(h.app, base_url=h.settings.public_origin) as anon:
        resp = anon.get(path)
        assert resp.status_code == 401 and resp.json()["error"]["code"] == "AUTH_REQUIRED"

    allowed = {"admin", "coordinator", "credentialer"}
    for role in s.ROLE_NAMES:
        resp = h.client(role).get(path)
        if role in allowed:
            assert resp.status_code == 200, role
            assert resp.headers["content-type"].startswith("text/csv")
            assert resp.headers["content-disposition"] == 'attachment; filename="staff-import-template.csv"'
            header_line = resp.text.lstrip("\ufeff").splitlines()[0]
            import csv
            assert next(csv.reader([header_line])) == list(staff_import.COLUMNS)
            parsed = staff_import.parse(resp.text)
            assert len(parsed) == 1
            assert parsed[0][1]["display_name"]
        else:
            assert resp.status_code == 403 and resp.json()["error"]["code"] == "FORBIDDEN", role

"""Focused regression coverage for Gate 0A v2 server plumbing."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from fastapi.testclient import TestClient

from apps.api import main
from apps.api import models as m
from apps.api.db import transaction
from apps.api.settings import Settings
from packages.web_assets import has_v2_bundle, v2_asset_manifest


def run_local_command(
    command: list[str], *, check: bool
) -> subprocess.CompletedProcess:
    """Run a fixed local test command without invoking a shell."""
    return subprocess.run(command, check=check)  # noqa: S603


def test_v2_static_shell_and_assets_are_strict_and_fail_closed(
    h, monkeypatch, tmp_path
):
    v2 = tmp_path / "v2"
    (v2 / "assets-v2").mkdir(parents=True)
    (v2 / "assets-v2" / "app.js").write_text("synthetic", encoding="utf-8")
    (v2 / "index.html").write_text("<!doctype html><title>v2</title>", encoding="utf-8")
    (v2 / "asset-manifest.json").write_text('{"entry":"app.js"}', encoding="utf-8")
    v1 = tmp_path / "v1"
    v1.mkdir()
    (v1 / "index.html").write_text("<!doctype html><title>v1</title>", encoding="utf-8")
    monkeypatch.setattr(main, "WEB", v1)
    monkeypatch.setattr(main, "WEB_V2", v2)
    h.app = main.create_app(h.settings, engine=h.app.state.engine)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get("/v2")
        assert response.status_code == 200
        assert response.text.endswith("</title>")
        assert response.headers["content-security-policy"] == main.V2_CSP
        assert response.headers["cache-control"] == "no-store"
        assert client.get("/assets-v2/app.js").text == "synthetic"
    assert has_v2_bundle(v2)
    assert v2_asset_manifest(v2) == {"entry": "app.js"}


def test_missing_v2_shell_is_a_clear_404(h, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "WEB_V2", tmp_path / "absent")
    h.app = main.create_app(h.settings, engine=h.app.state.engine)
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get("/v2")
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "WEB_V2_NOT_BUILT"


def test_authenticated_preference_requires_csrf_and_sets_cookie(
    h, monkeypatch, tmp_path
):
    (tmp_path / "index.html").write_text("v2", encoding="utf-8")
    monkeypatch.setattr(main, "WEB_V2", tmp_path)
    h.app = main.create_app(h.settings, engine=h.app.state.engine)
    client = h.client("staff")
    response = client.post("/api/ui-preference", json={"ui": "v2"})
    assert response.status_code == 200
    assert "rota_ui=v2" in response.headers["set-cookie"]
    assert client.post("/api/ui-preference", json={"ui": "invalid"}).status_code == 422
    without_csrf = TestClient(h.app, base_url=h.settings.public_origin)
    without_csrf.cookies.update(client.cookies)
    without_csrf.headers["origin"] = h.settings.public_origin
    assert (
        without_csrf.post("/api/ui-preference", json={"ui": "auto"}).status_code == 403
    )


def test_billing_preference_keeps_session_and_role_checks(h):
    client = h.client("billing")
    path, body = "/api/ui-preference", {"ui": "v1"}
    assert client.post(path, json=body, headers={"x-csrf-token": ""}).status_code == 403
    assert client.post(path, json=body, headers={"x-session-id": "stale"}).status_code == 401
    assert "rota_ui" not in client.cookies
    response = client.post(path, json=body)
    assert response.status_code == 200 and response.cookies["rota_ui"] == "v1"
    for route in ("/api/billing/settings", "/api/home", "/api/notifications"):
        assert client.get(route).status_code == 403, route


def test_production_v2_preference_cannot_bypass_organisation_rollout(
    h, monkeypatch, tmp_path
):
    (tmp_path / "index.html").write_text("v2", encoding="utf-8")
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "index.html").write_text("v1", encoding="utf-8")
    monkeypatch.setattr(main, "WEB_V2", tmp_path)
    monkeypatch.setattr(main, "WEB", legacy)
    monkeypatch.setattr(Settings, "check", lambda self, **kwargs: None)
    production = replace(
        h.settings,
        environment="production",
        deployment="production",
        public_origin="https://rota.test",
    )
    app = main.create_app(production, engine=h.app.state.engine)

    def shell_for(role):
        source = h.client(role)
        client = TestClient(app, base_url=production.public_origin)
        client.cookies.set("__Host-rota", source.cookies["rota_session"])
        client.cookies.set("__Host-rota_ui", "v2")
        return client.get("/")

    for role in ("operator", "staff"):
        assert shell_for(role).text == "v1"
    with transaction(h.app.state.engine, write=True) as db:
        db.add(
            m.OrganisationFeatureFlag(
                organisation_id=h.seed["organisation_id"],
                flag_key="web_v2",
                enabled=True,
            )
        )
    for role in ("operator", "staff"):
        assert shell_for(role).text == "v2"


def test_contract_edits_change_only_their_registry_row(monkeypatch):
    from packages.contracts import schemas
    from scripts import generate_web_v2_contracts as generator

    def changed_rows(before, after):
        return [
            (old.strip().rstrip(","), new.strip().rstrip(","))
            for old, new in zip(before.splitlines(), after.splitlines(), strict=True)
            if old != new
        ]

    def collections(*_):
        return {"other": {}, "sample": {"label": label}}

    monkeypatch.setattr(schemas, "bulk_collection_registry", collections)
    label = "Before"
    before = generator.descriptor_file()
    label = "After"
    assert changed_rows(before, generator.descriptor_file()) == [
        (
            '"sample": {"json_schema":{},"label":"Before"}',
            '"sample": {"json_schema":{},"label":"After"}',
        )
    ]

    monkeypatch.setattr(generator, "model_schemas", lambda: {})
    limits = {"count": 1}
    monkeypatch.setattr(schemas, "SAMPLE_LIMITS", limits, raising=False)
    before = generator.type_file()
    limits["count"] = 2
    assert changed_rows(before, generator.type_file()) == [
        ('"SAMPLE_LIMITS": {"count":1}', '"SAMPLE_LIMITS": {"count":2}')
    ]


def test_generated_contracts_compile_with_typescript(tmp_path):
    script = Path(__file__).parents[1] / "scripts/generate_web_v2_contracts.py"
    out = tmp_path / "contracts"
    run_local_command([sys.executable, str(script), "--out", str(out)], check=True)
    tsc = Path(__file__).parents[1] / "node_modules" / ".bin" / "tsc"
    run_local_command(
        [
            str(tsc),
            "--noEmit",
            "--strict",
            "--skipLibCheck",
            str(out / "types.ts"),
            str(out / "descriptors.ts"),
            str(out / "openapi.ts"),
        ],
        check=True,
    )


def test_contract_generator_is_deterministic_and_check_detects_drift(tmp_path):
    script = Path(__file__).parents[1] / "scripts/generate_web_v2_contracts.py"
    out = tmp_path / "contracts"
    command = [sys.executable, str(script), "--out", str(out)]
    run_local_command(command, check=True)
    first = {path.name: path.read_bytes() for path in out.iterdir()}
    run_local_command(command + ["--check"], check=True)
    (out / "types.ts").write_text(
        (out / "types.ts").read_text(encoding="utf-8") + "\n", encoding="utf-8"
    )
    assert run_local_command(command + ["--check"], check=False).returncode == 1
    run_local_command(command, check=True)
    assert first == {path.name: path.read_bytes() for path in out.iterdir()}
    assert "ApiPaths" in (out / "openapi.ts").read_text(encoding="utf-8")
    assert "COLLECTION_DESCRIPTORS" in (out / "descriptors.ts").read_text(
        encoding="utf-8"
    )

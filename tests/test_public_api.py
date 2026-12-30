from types import SimpleNamespace

import pytest
from starlette.requests import Request

from apps.api.public_api import (
    PREFIX,
    _json_schema,
    _openapi,
    _tiers,
    bind_idempotency_key,
)
from apps.api.settings import Settings

from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def _request(path="/api/v1/commands", method="POST"):
    return Request({"type": "http", "method": method, "path": path, "raw_path": path.encode(),
                    "query_string": b"", "headers": [], "app": SimpleNamespace(state=SimpleNamespace(settings=Settings()))})


def test_public_discovery_contains_only_allowlisted_routes():
    document = _openapi()
    assert set(document["paths"]) == {
        "/api/v1", "/api/v1/health", "/api/v1/branding", "/api/v1/branding/images/{image_id}", "/api/v1/commands",
        "/api/v1/openapi.json", "/api/v1/schemas.json",
    }
    assert all(not path.startswith("/api/") or path.startswith(PREFIX) for path in document["paths"])
    assert "Command" in _json_schema()["schemas"]


def test_public_idempotency_key_binds_method_and_route():
    first = bind_idempotency_key(_request(), "a" * 16)
    second = bind_idempotency_key(_request("/api/v1/other"), "a" * 16)
    assert first != second
    assert len(first) == 64


def test_public_application_tiers_are_validated():
    assert _tiers(Settings(public_api_application_tiers='{"default": 10, "scheduler": 100}'))["scheduler"] == 100
    with pytest.raises(ValueError):
        _tiers(Settings(public_api_application_tiers='{"default": 0}'))


def test_public_discovery_documents_runtime_auth_contract():
    document = _openapi()
    scheme = document["components"]["securitySchemes"]["session"]
    assert scheme == {"type": "apiKey", "in": "cookie", "name": "__Host-rota"}
    parameters = document["paths"]["/api/v1/commands"]["post"]["parameters"]
    assert next(item for item in parameters if item["name"] == "X-CSRF-Token")["required"] is True


def test_public_command_succeeds_replays_and_rejects_conflicting_payload(tenants):  # noqa: F811
    h, *_ = tenants
    client = h.client("staff")
    headers = {"idempotency-key": "public-command-key-01"}
    body = {"kind": "notification.ack_all", "payload": {}}
    first = client.post("/api/v1/commands", headers=headers, json=body)
    assert first.status_code == 200, first.text
    assert first.headers["Idempotency-Replayed"] == "false"
    assert "scope=tenant" in first.headers["RateLimit-Policy"]
    replay = client.post("/api/v1/commands", headers=headers, json=body)
    assert replay.status_code == 200, replay.text
    assert replay.headers["Idempotency-Replayed"] == "true"
    conflict = client.post("/api/v1/commands", headers=headers,
                           json={"kind": "notification.ack", "payload": {}})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    other_client = h.client("b_staff")
    other = other_client.post("/api/v1/commands", headers={"idempotency-key": "other-public-key-01"}, json=body)
    assert other.status_code == 200, other.text
    assert other.headers["RateLimit-Remaining"] == "119"


def test_public_quota_ignores_spoofed_application_and_api_key_headers(tenants):  # noqa: F811
    h, *_ = tenants
    client = h.client("staff")
    clean = client.get("/api/v1/health")
    spoofed = client.get("/api/v1/health", headers={"X-Application": "scheduler", "X-API-Key": "forged"})
    assert clean.status_code == spoofed.status_code == 200
    assert clean.headers["RateLimit-Limit"] == spoofed.headers["RateLimit-Limit"] == "120"
    assert "scope=application" in spoofed.headers["RateLimit-Policy"]

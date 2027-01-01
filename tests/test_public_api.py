from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from starlette.requests import Request

from apps.api import models as m, public_api
from apps.api.db import transaction
from apps.api.public_api import (
    PREFIX,
    _json_schema,
    _openapi,
    _tiers,
    bind_idempotency_key,
)
from apps.api.settings import Settings

from .clock_support import freeze_clock
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_rate_limits import limit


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
    assert first != bind_idempotency_key(_request(method="PUT"), "a" * 16)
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
    h, owner, *_ = tenants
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
    assert replay.json() == first.json()
    conflict = client.post("/api/v1/commands", headers=headers,
                           json={"kind": "notification.ack", "payload": {}})
    assert conflict.status_code == 409
    assert conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    with transaction(owner) as db:
        assert db.scalars(select(m.AuditEvent.correlation_id).where(
            m.AuditEvent.action == body["kind"], m.AuditEvent.actor_id == h.seed["identities"]["staff"],
            m.AuditEvent.department_id == h.seed["department_id"])).all() == [first.headers["X-Correlation-ID"]]

    other_client = h.client("b_staff")
    other = other_client.post("/api/v1/commands", headers=headers, json=body)
    assert other.status_code == 200, other.text
    assert other.headers["Idempotency-Replayed"] == "false"
    assert other.headers["RateLimit-Remaining"] == "119"


def test_public_replay_header_tracks_the_receipt_at_commit(h, monkeypatch):
    client = h.client("staff")
    headers = {"Idempotency-Key": "public-concurrent-command"}
    body = {"kind": "notification.ack_all"}
    execute = public_api.execute

    def commit_other_request_first(*args, **kwargs):
        # Another request wins the key after admission, before this one reaches the command writer.
        monkeypatch.setattr(public_api, "execute", execute)
        winner = client.post("/api/v1/commands", headers=headers, json=body)
        assert winner.status_code == 200 and winner.headers["Idempotency-Replayed"] == "false"
        return execute(*args, **kwargs)

    monkeypatch.setattr(public_api, "execute", commit_other_request_first)
    response = client.post("/api/v1/commands", headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.headers["Idempotency-Replayed"] == "true"


def test_public_command_authentication_and_allowlist(h):
    client = h.client("staff")
    body = {"kind": "notification.ack_all"}
    headers = {"Idempotency-Key": "public-authentication"}
    for supplied, command, status, code in (
        (headers | {"X-CSRF-Token": "wrong"}, body, 403, "CSRF_FAILED"),
        (headers | {"X-Session-Id": "stale"}, body, 401, "SESSION_EXPIRED"),
        ({}, body, 428, "IDEMPOTENCY_KEY_REQUIRED"),
        (headers, {"kind": "calendar_feed.revoke"}, 404, "PUBLIC_ROUTE_NOT_AVAILABLE"),
    ):
        response = client.post("/api/v1/commands", headers=supplied, json=command)
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code


def test_public_tenant_quota_is_shared_across_actors_and_resets(tenants, monkeypatch):  # noqa: F811
    h, *_ = tenants
    start = freeze_clock(monkeypatch)
    limit(h, public_api_application_tiers='{"default": 1}')

    def send(role):
        return h.client(role).post("/api/v1/commands", headers={"Idempotency-Key": "public-quota-command"},
                                   json={"kind": "notification.ack_all"})

    assert send("staff").status_code == 200
    blocked = send("coordinator")
    assert blocked.status_code == 429, blocked.text
    assert blocked.json()["error"]["code"] == "RATE_LIMITED"
    assert blocked.headers["RateLimit-Remaining"] == "0"
    assert blocked.headers["RateLimit-Policy"] == "1;w=60;scope=application, 1;w=60;scope=tenant"
    assert 1 <= int(blocked.headers["Retry-After"]) <= 60
    assert send("b_staff").status_code == 200
    freeze_clock(monkeypatch, start + timedelta(minutes=1))
    after_reset = send("coordinator")
    assert after_reset.status_code == 200, after_reset.text
    assert after_reset.headers["Idempotency-Replayed"] == "false"


def test_public_quota_ignores_spoofed_application_and_api_key_headers(tenants):  # noqa: F811
    h, *_ = tenants
    client = h.client("staff")
    clean = client.get("/api/v1/health")
    spoofed = client.get("/api/v1/health", headers={"X-Application": "scheduler", "X-API-Key": "forged"})
    assert clean.status_code == spoofed.status_code == 200
    assert clean.headers["RateLimit-Limit"] == spoofed.headers["RateLimit-Limit"] == "120"
    assert "scope=application" in spoofed.headers["RateLimit-Policy"]

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.openapi.models import OpenAPI
from jsonschema import Draft202012Validator
from pydantic import TypeAdapter
from sqlalchemy import select
from starlette.requests import Request

from apps.api import models as m, public_api
from apps.api.db import transaction
from apps.api.errors import Problem, problem_payload, validation_issues
from apps.api.public_api import (
    PREFIX,
    _tiers,
    bind_idempotency_key,
)
from apps.api.settings import Settings
from packages.contracts import schemas as s

from .clock_support import freeze_clock
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_rate_limits import limit


def _request(path="/api/v1/commands", method="POST"):
    return Request({"type": "http", "method": method, "path": path, "raw_path": path.encode(),
                    "query_string": b"", "headers": [], "app": SimpleNamespace(state=SimpleNamespace(settings=Settings()))})


def _discovery(monkeypatch, environment="development"):
    # Call the registered handlers directly, without opening a database for quota accounting.
    app = FastAPI()
    app.state.settings, app.state.engine = Settings(environment=environment), None
    monkeypatch.setattr(public_api, "admit", lambda request: None)
    public_api.register(app)

    def read(path):
        route = next(route for route in app.routes if route.path == path)
        request = _request(path, "GET")
        request.scope["app"] = app
        return json.loads(route.endpoint(request).body)

    return app, read("/api/v1/openapi.json"), read("/api/v1/schemas.json")


def test_public_discovery_contains_only_allowlisted_routes(monkeypatch):
    app, document, standalone = _discovery(monkeypatch)
    assert set(document["paths"]) == {
        "/api/v1", "/api/v1/health", "/api/v1/branding", "/api/v1/branding/images/{image_id}", "/api/v1/commands",
        "/api/v1/openapi.json", "/api/v1/schemas.json",
    }
    assert all(not path.startswith("/api/") or path.startswith(PREFIX) for path in document["paths"])
    assert standalone["routes"] == sorted(document["paths"])
    routes = {(route.path, method.lower()) for route in app.routes if route.path.startswith(PREFIX)
              for method in route.methods}
    assert routes == {(path, method) for path, operations in document["paths"].items() for method in operations}
    assert not app.openapi()["paths"]


def test_public_image_parameter_matches_the_runtime_id(monkeypatch):
    _, document, _ = _discovery(monkeypatch)
    image = document["paths"]["/api/v1/branding/images/{image_id}"]["get"]
    assert image["parameters"] == [{
        "in": "path", "name": "image_id", "required": True, "schema": TypeAdapter(s.ID).json_schema(),
    }]
    assert "image/png" in image["responses"]["200"]["content"]


@pytest.mark.parametrize("source", ["openapi", "schemas"])
def test_public_command_schema_accepts_only_public_kinds(source, monkeypatch):
    _, openapi, standalone = _discovery(monkeypatch)
    document = openapi if source == "openapi" else standalone
    command = document.get("components", document)["schemas"]["Command"]
    Draft202012Validator.check_schema(command)
    assert command["properties"]["kind"]["enum"] == sorted(public_api.PUBLIC_COMMAND_KINDS)
    validator = Draft202012Validator(command)
    for kind in public_api.PUBLIC_COMMAND_KINDS:
        validator.validate({"kind": kind, "payload": {}})
    assert not validator.is_valid({"kind": "calendar_feed.revoke"})
    assert "calendar_feed.revoke" not in json.dumps(document)
    assert not validator.is_valid({"kind": "notification.ack", "target_id": "invalid"})
    assert "enum" not in s.Command.model_json_schema()["properties"]["kind"]


def test_public_documents_are_valid_and_references_resolve(monkeypatch):
    _, document, standalone = _discovery(monkeypatch)
    OpenAPI.model_validate(document)
    Draft202012Validator.check_schema(standalone)
    assert standalone["schemas"] == document["components"]["schemas"]
    for schema in standalone["schemas"].values():
        Draft202012Validator.check_schema(schema)

    def check_references(node, root):
        if isinstance(node, dict):
            if "$ref" in node:
                assert node["$ref"].startswith("#/")
                target = root
                for key in node["$ref"][2:].split("/"):
                    target = target[key]
                assert isinstance(target, dict)
            for child in node.values():
                check_references(child, root)
        elif isinstance(node, list):
            for child in node:
                check_references(child, root)

    for root in (document, standalone):
        check_references(root, root)


def _validate_command_error(document, status, body):
    response = document["paths"]["/api/v1/commands"]["post"]["responses"][str(status)]
    schema = response["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/Error"}
    Draft202012Validator(document).evolve(schema=schema).validate(body)


def test_public_error_schema_matches_problem_and_validation_envelopes(monkeypatch):
    _, document, standalone = _discovery(monkeypatch)
    validator = Draft202012Validator(standalone["schemas"]["Error"])
    for status, details in (
        (403, None), (409, None), (429, {"retry_after": 5}),
        (422, validation_issues([{"loc": ("body", "kind"), "type": "missing", "msg": "Field required"}])),
    ):
        error = problem_payload(Problem(status, "REFUSED", "Request refused", details))
        body = {"error": error, "correlation_id": "synthetic"}
        validator.validate(body)
        _validate_command_error(document, status, body)
    assert not validator.is_valid({"error": error | {"details": "raw"}, "correlation_id": "synthetic"})
    assert not validator.is_valid(error)
    assert not validator.is_valid({"error": error})
    assert not validator.is_valid({"error": {"message": "Refused"}, "correlation_id": "synthetic"})
    assert not validator.is_valid({"error": {"code": "REFUSED"}, "correlation_id": "synthetic"})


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


@pytest.mark.parametrize(("environment", "cookie"), [("development", "rota_session"), ("production", "__Host-rota")])
def test_public_discovery_documents_runtime_auth_contract(environment, cookie, monkeypatch):
    _, document, _ = _discovery(monkeypatch, environment)
    scheme = document["components"]["securitySchemes"]["session"]
    assert scheme == {"type": "apiKey", "in": "cookie", "name": cookie}
    command = document["paths"]["/api/v1/commands"]["post"]
    assert command["security"] == [{"session": []}]
    assert command["requestBody"]["required"] is True
    schema = command["requestBody"]["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/Command"}
    required = {item["name"]: item["schema"] for item in command["parameters"] if item["in"] == "header" and item["required"]}
    assert required.keys() == {"Origin", "X-CSRF-Token", "Idempotency-Key"}
    key = Draft202012Validator(required["Idempotency-Key"])
    assert key.is_valid("a" * 16) and key.is_valid("b" * 128)
    assert not any(key.is_valid(value) for value in ("a" * 15, "b" * 129, "é" * 16, "a" * 16 + "\t"))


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
    _validate_command_error(client.get("/api/v1/openapi.json").json(), 409, conflict.json())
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
    document = client.get("/api/v1/openapi.json").json()
    command_schema = client.get("/api/v1/schemas.json").json()["schemas"]["Command"]
    validator = Draft202012Validator(command_schema)
    assert document["components"]["securitySchemes"]["session"]["name"] in client.cookies
    for supplied, command, status, code in (
        (headers | {"Origin": "https://other.invalid"}, body, 403, "ORIGIN_REJECTED"),
        (headers, {"kind": "notification.ack", "target_id": "invalid"}, 422, "SCHEMA_INVALID"),
        (headers | {"X-CSRF-Token": "wrong"}, body, 403, "CSRF_FAILED"),
        (headers | {"X-Session-Id": "stale"}, body, 401, "SESSION_EXPIRED"),
        ({}, body, 428, "IDEMPOTENCY_KEY_REQUIRED"),
        (headers, {"kind": "calendar_feed.revoke"}, 404, "PUBLIC_ROUTE_NOT_AVAILABLE"),
    ):
        response = client.post("/api/v1/commands", headers=supplied, json=command)
        assert response.status_code == status, response.text
        assert response.json()["error"]["code"] == code
        assert response.json()["correlation_id"] == response.headers["X-Correlation-ID"]
        _validate_command_error(document, status, response.json())
        assert validator.is_valid(command) == (status not in {404, 422})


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

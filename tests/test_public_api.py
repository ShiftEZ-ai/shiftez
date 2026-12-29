from types import SimpleNamespace

import pytest
from starlette.requests import Request

from apps.api.public_api import PREFIX, _json_schema, _openapi, bind_idempotency_key, _tiers
from apps.api.settings import Settings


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

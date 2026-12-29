"""Regression guard for audit coverage at every mutation-capable API boundary."""
from __future__ import annotations

from fastapi import FastAPI

from apps.api.main import create_app
from apps.api.settings import Settings
from tests.api_mutation_audit_inventory import (
    ROUTE_CLASSIFICATIONS,
    SURFACE_ROUTES,
    assert_inventory,
    route_key,
)
from tests.api_security_support import enumerate_routes

# A POST/PUT/PATCH/DELETE is a candidate even when it is a preview.  The explicit
# GET set covers handlers that write protocol, housekeeping, or receipt state behind a read verb.
_MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
_MUTATING_GETS = {
    ("GET", path) for method, path in ROUTE_CLASSIFICATIONS if method == "GET"
}


def _mutation_route_keys(app: FastAPI) -> set[tuple[str, str]]:
    return {
        route_key(method, path)
        for method, path, _route in enumerate_routes(app)
        if method in _MUTATING_METHODS or (method, path) in _MUTATING_GETS
    }


def test_every_mutation_boundary_has_audit_coverage_classification():
    app = create_app(Settings(environment="test", database_url="sqlite:///:memory:"))
    assert_inventory(_mutation_route_keys(app))


def test_track_five_surfaces_are_in_the_classified_inventory():
    classified = set(ROUTE_CLASSIFICATIONS)
    for surface, keys in SURFACE_ROUTES.items():
        assert keys <= classified, f"{surface} has an unclassified mutation boundary: {sorted(keys - classified)}"


def test_unregistered_mutation_boundary_fails_closed():
    app = FastAPI()
    app.add_api_route("/api/new-mutating-boundary", lambda: None, methods=["POST"])
    keys = _mutation_route_keys(app) | {("POST", "/api/new-mutating-boundary")}
    try:
        assert_inventory(keys)
    except AssertionError as error:
        assert "new-mutating-boundary" in str(error)
    else:
        raise AssertionError("a newly introduced mutation route must be classified before it can merge")

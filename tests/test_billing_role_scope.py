"""Billing role access boundaries and preservation of a second role."""
from __future__ import annotations

from packages.contracts import schemas as s
from .api_security_support import enumerate_routes, seed_security_world
from .test_organisation_isolation import tenants  # noqa: F401
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, _dynamic_params, _resolve_path
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .governance_support import identity


BILLING_GET_ALLOWLIST = frozenset({"/api/billing", "/api/billing/plans", "/api/me"})
PUBLIC_GET_ROUTES = frozenset(path for method, path in PUBLIC_ROUTES if method == "GET")
# These authenticated metadata endpoints contain no department records and are part of the public API surface.
PUBLIC_METADATA_ROUTES = frozenset({"/api/about", "/api/conditions/catalogue", "/api/contracts", "/api/openapi.json", "/api/time/resolve"})


def test_billing_manager_routes_match_plan_allowlist(tenants):
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)
    client = h.client(s.BILLING_ROLE)
    routes = [(method, path) for method, path, _ in enumerate_routes(h.app) if method == "GET"]
    private_routes = [(method, path) for method, path in routes if path not in PUBLIC_GET_ROUTES]
    assert set(path for _, path in private_routes) == set(GET_EXPECTATIONS)

    failures: list[str] = []
    for _, template in private_routes:
        spec = GET_EXPECTATIONS[template]
        path = _resolve_path(template, world, spec)
        response = client.get(path, params={**spec.params, **_dynamic_params(world, template)})
        if template in BILLING_GET_ALLOWLIST or template in PUBLIC_METADATA_ROUTES:
            if not 200 <= response.status_code < 300:
                failures.append(f"{template} expected a successful response, got {response.status_code}")
        elif 200 <= response.status_code < 300:
            failures.append(f"{template} returned {response.status_code}")
    assert not failures, "\n".join(failures)


def test_billing_manager_with_second_role_keeps_role_access(tenants):
    h, owner, other, sibling = tenants
    identity(h, "billing_coordinator", [s.BILLING_ROLE, "coordinator"])
    client = h.client("billing_coordinator")

    assert client.get("/api/billing").status_code == 200
    assert client.get("/api/workspaces").status_code == 200
    response = client.post(
        "/api/commands",
        headers={"idempotency-key": "billing-coordinator-workspace"},
        json={
            "kind": "workspace.create",
            "payload": {"name": "Synthetic billing coordinator rota", "starts_on": "2026-10-12", "ends_on": "2026-10-19"},
        },
    )
    assert response.status_code == 200, response.text

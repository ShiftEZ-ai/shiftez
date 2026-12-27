"""Billing role access boundaries and preservation of a second role."""
from __future__ import annotations

from sqlalchemy import event, select
import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_security_support import enumerate_routes, seed_security_world
from .test_organisation_isolation import tenants  # noqa: F401,F811
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, _dynamic_params, _resolve_path
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .governance_support import identity


BILLING_GET_ALLOWLIST = frozenset(path for method, path in s.BILLING_ROUTE_ALLOWLIST if method == "GET")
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
            own_unlinked_profile = template == "/api/me/profile" and response.status_code == 403 \
                and response.json().get("error", {}).get("code") == "PERSON_REQUIRED"
            if not own_unlinked_profile and not 200 <= response.status_code < 300:
                failures.append(f"{template} expected a successful response, got {response.status_code}")
        elif response.status_code != 403:
            failures.append(f"{template} returned {response.status_code}, expected 403")
    assert not failures, "\n".join(failures)


@pytest.mark.parametrize("second_role", ["staff", "coordinator"])
def test_billing_manager_with_second_role_keeps_role_access(tenants, second_role):
    h, *_ = tenants
    person_id = h.get(second_role, "/api/me").get("person_id")
    identity(h, "billing_" + second_role, [s.BILLING_ROLE, second_role], person=person_id)
    client = h.client("billing_" + second_role)

    assert client.get("/api/billing").status_code == 200
    role_client = h.client(second_role)
    for path in ("/api/workspaces", "/api/requests/all"):
        combined = client.get(path)
        single = role_client.get(path)
        assert combined.status_code == single.status_code
        if combined.status_code == 200:
            assert combined.json() == single.json(), path


def test_billing_only_account_has_no_operational_stream_notice_or_push_access(tenants):
    h, *_ = tenants
    client = h.client(s.BILLING_ROLE)
    for method, path, kwargs in (
        ("GET", "/api/events", {"params": {"once": "true"}}),
        ("GET", "/api/notifications", {}),
        ("GET", "/api/me/notification-preferences", {}),
        ("GET", "/api/me/push", {}),
        ("GET", "/api/pulse", {}),
        ("GET", "/api/home", {}),
    ):
        response = client.request(method, path, **kwargs)
        assert response.status_code == 403, (method, path, response.status_code, response.text)
    for kind in ("push.subscribe", "notification.ack", "account.end_other_sessions"):
        response = client.post("/api/commands", headers={"idempotency-key": "billing-" + kind},
                               json={"kind": kind, "payload": {}})
        assert response.status_code == 403, (kind, response.status_code, response.text)


def test_billing_and_department_role_have_parity_on_department_reads(tenants):
    h, *_ = tenants
    identity(h, "billing_coordinator", [s.BILLING_ROLE, "coordinator"])
    billing_coordinator = h.client("billing_coordinator")
    coordinator = h.client("coordinator")
    for path in ("/api/workspaces", "/api/requests/all"):
        combined = billing_coordinator.get(path)
        single = coordinator.get(path)
        assert combined.status_code == single.status_code == 200, (path, combined.text, single.text)
        assert combined.json() == single.json(), path


def test_ordinary_signed_in_get_uses_the_same_statement_budget(h):
    def read_count(client):
        statements = []

        def count(_connection, _cursor, statement, *_args):
            statements.append(statement)

        event.listen(h.app.state.engine, "after_cursor_execute", count)
        try:
            response = client.get("/api/requests/all")
        finally:
            event.remove(h.app.state.engine, "after_cursor_execute", count)
        return response, len(statements)

    ordinary, ordinary_count = read_count(h.client("staff"))
    person_id = h.get("staff", "/api/me").get("person_id")
    identity(h, "billing_staff", [s.BILLING_ROLE, "staff"], person=person_id)
    combined, combined_count = read_count(h.client("billing_staff"))
    assert ordinary.status_code == combined.status_code == 200
    assert combined_count == ordinary_count


def test_stored_billing_contact_visibility_loads_and_saves_cleanly(h):
    contact_id = next(row["id"] for row in s.DEFAULT_CONTACT_TYPES if row["legacy_field"] == "work_phone")
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.ContactType).where(m.ContactType.department_id == h.seed["department_id"],
                                                    m.ContactType.id == contact_id))
        row.visibility = {"mode": "roles", "roles": [s.BILLING_ROLE]}
    loaded = next(row for row in h.get("admin", "/api/contact-types")["contact_types"] if row["id"] == contact_id)
    assert loaded["visibility"] == {"mode": "roles", "roles": [s.BILLING_ROLE]}
    saved = h.configure("contact_types", {key: loaded[key] for key in s.ContactTypeInput.model_fields},
                        loaded["id"], loaded["revision"])["record"]
    assert saved["visibility"] == {"mode": "roles", "roles": [s.BILLING_ROLE]}


def test_stored_billing_audience_remains_a_valid_contract():
    audience = s.Audience.model_validate({"roles": [s.BILLING_ROLE]})
    assert audience.roles == [s.BILLING_ROLE]

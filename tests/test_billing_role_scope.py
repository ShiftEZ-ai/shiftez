"""Billing role access boundaries and preservation of a second role."""
from __future__ import annotations

from contextlib import closing
from uuid import uuid4

from fastapi.testclient import TestClient
from sqlalchemy import event, select
import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_security_support import enumerate_routes, seed_security_world
from .conftest import TEST_PASSWORD
from .test_organisation_isolation import tenants  # noqa: F401,F811
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS, _dynamic_params, _resolve_path
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_billing_plans import choose, ready, save_plan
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
    for kind in ("push.subscribe", "notification.ack"):
        response = client.post("/api/commands", headers={"idempotency-key": "billing-" + kind},
                               json={"kind": kind, "payload": {}})
        assert response.status_code == 403, (kind, response.status_code, response.text)


def test_billing_manager_uses_their_own_invoices_and_nothing_of_the_seller(tenants):
    """Everything the plan page reads and saves works for this role alone; prices, invoice settings and payments are the seller's."""
    h, _, other, _ = tenants
    client, reason = h.client(s.BILLING_ROLE), {"reason": "Synthetic invoice access"}
    assert h.get(s.BILLING_ROLE, "/api/me")["roles"] == [s.BILLING_ROLE]
    ready(h)
    assert client.get("/api/billing/account").json()["invoices"] == []
    saved = h.command(s.BILLING_ROLE, "billing.details.save", {"name": "Synthetic buyer", **reason})["record"]
    row = choose(h, save_plan(h))["subscription"]
    account = client.get("/api/billing/account")
    assert account.status_code == 200 and account.json()["details"] == saved
    assert [invoice["buyer"]["name"] for invoice in account.json()["invoices"]] == ["Synthetic buyer"]
    row = h.command(s.BILLING_ROLE, "billing.subscription.end", reason, row["id"], row["revision"])["subscription"]
    h.command(s.BILLING_ROLE, "billing.subscription.resume", reason, row["id"], row["revision"])
    # Paying is theirs as well: no provider is set up here, which is what the answer says (test_billing_online_payment.py pays).
    checkout = client.post("/api/billing/checkout")
    assert (checkout.status_code, checkout.json()["error"]["code"]) == (409, "PAYMENT_PROVIDER_OFF")
    refreshed = client.post("/api/billing/checkout/refresh")
    owed = account.json()["balance_minor"]
    assert (refreshed.status_code, refreshed.json()) == (200, {
        "received": 0, "checkout_status": "unavailable", "balance_minor": owed,
        "balance_minor_exact": str(owed), "currency": "SAR", "pay_online": None})

    for kind in ("billing.settings.save", "billing.plan.save", "billing.provider.save"):
        assert h.command(s.BILLING_ROLE, kind, reason, status=403)["error"]["code"] == "FORBIDDEN", kind
    payment = {"amount_minor": 1, "received_on": account.json()["today"], "reference": "SYNTHETIC-1", **reason}
    for organisation in (h.seed["organisation_id"], other["organisation_id"]):
        path = f"/api/platform/organisations/{organisation}"
        assert client.get(path).status_code == client.get(path + "/billing").status_code == 403
        assert client.post(path + "/payments", json=payment).status_code == 403
    for path in ("/api/billing/plans", "/api/billing/settings", "/api/platform/organisations"):
        assert client.get(path).status_code == 403, path
    after = client.get("/api/billing/account").json()
    assert (after["invoices"], after["payments"]) == (account.json()["invoices"], [])


def test_billing_manager_ends_only_their_own_sessions(tenants):
    h, owner, *_ = tenants
    name = "billing_devices"
    own_id = identity(h, name, [s.BILLING_ROLE], person=h.seed["people"][1])
    client = h.client(name)

    def another_device():
        device = TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin})
        assert device.post("/auth/login", json={"username": name, "password": TEST_PASSWORD}).status_code == 200
        assert device.get("/api/me").status_code == 200
        return device

    def sessions():
        with transaction(owner) as db:
            return {row.id: (row.identity_id, row.revoked, row.revision) for row in db.scalars(select(m.Session))}

    def send(kind, status, payload=None, target=None, revision=None):
        reply = client.post("/api/commands", headers={"idempotency-key": str(uuid4())}, json={
            "kind": kind, "payload": {"reason": "Lost device", **(payload or {})}, "target_id": target, "expected_revision": revision})
        assert reply.status_code == status, (kind, target, reply.status_code, reply.text)
        return reply.json()

    # Everybody else's sessions and accounts: refused, whatever part of the request names them, and nothing changes.
    others = {role: h.seed["identities"][role] for role in ("staff", "coordinator", "admin")}
    for role in others:
        h.client(role)
    with closing(another_device()) as device:
        before = sessions()
        for role, other in others.items():
            theirs = next(key for key, (holder, revoked, _) in before.items() if holder == other and not revoked)
            linked = h.get(role, "/api/me")["person_id"] is not None
            send("session.revoke", 403 if linked else 404, target=theirs, revision=before[theirs][2])
            send("account.end_other_sessions", 403, target=other)
            send("account.end_sessions", 403, target=other)
            send("account.end_other_sessions", 422, {"session_id": theirs})
            send("session.revoke", 422, {"session_id": theirs}, target=theirs, revision=before[theirs][2])
        assert sessions() == before
        assert device.get("/api/me").status_code == 200

        # Their own: the other device is signed out at once, this one stays.
        ended = send("account.end_other_sessions", 200)
        assert (ended["identity_id"], ended["ended"]) == (own_id, 1)
        assert device.get("/api/me").status_code == 401 and client.get("/api/me").status_code == 200
    with closing(another_device()) as device:
        known = sessions()
        mine, = [key for key, (holder, revoked, _) in known.items() if holder == own_id and not revoked and key not in before]
        assert send("session.revoke", 200, target=mine, revision=known[mine][2])["session"]["revoked"] is True
        assert device.get("/api/me").status_code == 401 and client.get("/api/me").status_code == 200
        after = sessions()
    assert {key: row for key, row in after.items() if row[0] != own_id} == {
        key: row for key, row in before.items() if row[0] != own_id}


def test_a_withdrawn_billing_role_or_session_is_refused_by_the_account_read(tenants):
    h, owner, *_ = tenants
    for name in ("billing_role_withdrawn", "billing_session_withdrawn"):
        identity(h, name, [s.BILLING_ROLE])
        assert h.get(name, "/api/me")["roles"] == [s.BILLING_ROLE]
    with transaction(owner, write=True) as db:
        for row in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == h.seed["identities"]["billing_role_withdrawn"])):
            db.delete(row)
        for row in db.scalars(select(m.Session).where(m.Session.identity_id == h.seed["identities"]["billing_session_withdrawn"])):
            row.revoked = True
    h.get("billing_role_withdrawn", "/api/me", status=403)
    h.get("billing_session_withdrawn", "/api/me", status=401)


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

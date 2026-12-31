from datetime import timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from apps.api.auth import developer_scope_for, digest
from apps.api.commands import require_developer_command_scope
from apps.api.errors import Problem
from apps.api.services import developer_credentials

from .test_organisation_isolation import tenants


class _Rows:
    def all(self):
        return []


class _DB:
    def __init__(self, app):
        self.app = app
        self.info = {}
        self.added = []

    def scalar(self, query):
        return self.app

    def scalars(self, query):
        return _Rows()

    def add(self, row):
        if getattr(row, "id", None) is None:
            row.id = "00000000-0000-0000-0000-000000000001"
        self.added.append(row)

    def flush(self):
        return None


def _actor():
    return SimpleNamespace(identity_id="00000000-0000-0000-0000-000000000002",
                           organisation_id="00000000-0000-0000-0000-000000000003",
                           department_id="00000000-0000-0000-0000-000000000004",
                           roles=frozenset({"admin"}), permits=lambda *roles: "admin" in roles)


def test_scopes_reject_unknown_values():
    assert developer_credentials._scopes(["schedule.read"]) == ["schedule.read"]
    with pytest.raises(Problem, match="supported"):
        developer_credentials._scopes(["tenant.root"])


def test_issue_returns_secret_once_and_stores_only_sha256():
    app = SimpleNamespace(id="00000000-0000-0000-0000-000000000005", organisation_id=_actor().organisation_id,
                          department_id=_actor().department_id, kind="service_token", name="Automation",
                          scopes=["schedule.read"], redirect_uris=[], client_id=None, revoked_at=None,
                          created_at=None, revision=1)
    db = _DB(app)
    result = developer_credentials.issue(db, _actor(), app.id)
    credential = next(row for row in db.added if row.__class__.__name__ == "DeveloperCredentialVersion")
    assert result["revealed_once"] is True
    assert result["secret"]
    assert result["secret"] not in credential.secret_hash
    assert credential.secret_hash == digest(result["secret"])
    assert result["prefix"] == result["secret"].rsplit(".", 1)[1][:10]


def test_issue_rejects_an_expiry_in_the_past():
    app = SimpleNamespace(id="00000000-0000-0000-0000-000000000005", organisation_id=_actor().organisation_id,
                          department_id=_actor().department_id, kind="service_token", name="Automation",
                          scopes=["schedule.read"], redirect_uris=[], client_id=None, revoked_at=None,
                          created_at=None, revision=1)
    with pytest.raises(Problem, match="future"):
        developer_credentials.issue(_DB(app), _actor(), app.id, expires_at=developer_credentials.m.now() - timedelta(seconds=1))


@pytest.mark.parametrize(("path", "method", "scope"), [
    ("/api/schedule/days", "GET", "schedule.read"),
    ("/api/people/summary", "GET", "people.read"),
    ("/api/commands", "POST", "schedule.write"),
])
def test_developer_scope_route_map_is_explicit(path, method, scope):
    request = SimpleNamespace(method=method, url=SimpleNamespace(path=path), scope={})
    assert developer_scope_for(request) == scope


@pytest.mark.parametrize("path", [
    "/api/workspaces/{workspace_id}",
    "/api/workspaces/{workspace_id}/summary",
    "/api/workspaces/{workspace_id}/fix-list",
    "/api/workspaces/{workspace_id}/quotas",
    "/api/workspaces/{workspace_id}/review",
    "/api/workspaces/{workspace_id}/shifts/{shift_id}/history",
    "/api/workspaces/{workspace_id}/shifts/{shift_id}/rules",
    "/api/people/{person_id}/trainee-notes",
    "/api/people/{person_id}/agent-grants",
    "/api/people/{person_id}/contacts/history",
    "/api/people/{person_id}/accounts",
    "/api/people/{person_id}/auth-activity",
])
def test_developer_scope_route_map_denies_administrative_and_sensitive_reads(path):
    request = SimpleNamespace(method="GET", url=SimpleNamespace(path=path), scope={})
    assert developer_scope_for(request) is None


def test_bearer_reader_cannot_reach_workspace_or_sensitive_people_routes(h):
    admin = h.client("admin")
    application = admin.post("/api/developer/applications", json={
        "name": "Synthetic people reader",
        "kind": "service_token",
        "scopes": ["people.read"],
    })
    assert application.status_code == 200, application.text
    issued = admin.post(f"/api/developer/applications/{application.json()['id']}/credentials", json={})
    assert issued.status_code == 200, issued.text
    bearer = {"authorization": f"Bearer {issued.json()['secret']}"}
    reader = h.client("admin")

    # This remains an intended people read and proves the bearer transport is
    # authenticated before checking the narrower route allowlist.
    summary = reader.get("/api/people/summary", headers=bearer)
    assert summary.status_code == 200, summary.text

    sensitive = (
        "/api/workspaces/00000000-0000-0000-0000-000000000001",
        "/api/workspaces/00000000-0000-0000-0000-000000000001/summary",
        "/api/workspaces/00000000-0000-0000-0000-000000000001/fix-list",
        "/api/workspaces/00000000-0000-0000-0000-000000000001/quotas",
        "/api/workspaces/00000000-0000-0000-0000-000000000001/review",
        "/api/people/00000000-0000-0000-0000-000000000002/trainee-notes",
        "/api/people/00000000-0000-0000-0000-000000000002/agent-grants",
    )
    for path in sensitive:
        denied = reader.get(path, headers=bearer)
        assert denied.status_code == 403, (path, denied.text)
        assert denied.json()["error"]["code"] == "INSUFFICIENT_SCOPE"


@pytest.mark.parametrize("kind", ["workspace.create", "shift.update", "availability.update", "request.create"])
def test_schedule_write_maps_only_supported_schedule_commands(kind):
    actor = SimpleNamespace(developer_credential_id="credential", developer_scopes=frozenset({"schedule.write"}))
    require_developer_command_scope(actor, SimpleNamespace(kind=kind))


@pytest.mark.parametrize("kind", [
    "account.end_other_sessions", "organisation.settings", "role.grant", "identity.bind",
    "billing.plan.save", "department.sessions", "unknown.mutation",
])
def test_schedule_write_denies_administrative_and_unmapped_commands(kind):
    actor = SimpleNamespace(developer_credential_id="credential", developer_scopes=frozenset({"schedule.write"}))
    with pytest.raises(Problem, match="command scope"):
        require_developer_command_scope(actor, SimpleNamespace(kind=kind))


def test_bearer_credentials_authenticate_real_routes_and_enforce_scopes(h):
    admin = h.client("admin")
    application = admin.post("/api/developer/applications", json={
        "name": "Synthetic schedule integration",
        "kind": "service_token",
        "scopes": ["schedule.read"],
    })
    assert application.status_code == 200, application.text
    issued = admin.post(f"/api/developer/applications/{application.json()['id']}/credentials", json={})
    assert issued.status_code == 200, issued.text
    bearer = {"authorization": f"Bearer {issued.json()['secret']}"}
    schedule = h.client("admin")
    response = schedule.get("/api/schedule/days?start=2026-10-04&end=2026-10-05", headers=bearer)
    assert response.status_code == 200, response.text
    rotated = admin.post(f"/api/developer/applications/{application.json()['id']}/rotate", json={"grace_hours": 1})
    assert rotated.status_code == 200, rotated.text
    assert schedule.get("/api/schedule/days?start=2026-10-04&end=2026-10-05", headers=bearer).status_code == 200
    denied = schedule.get("/api/people/summary", headers=bearer)
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
    command = schedule.post("/api/commands", headers={**bearer, "idempotency-key": "developer-command-read"}, json={
        "kind": "workspace.create",
        "payload": {"name": "Bearer denied command", "starts_on": "2026-10-04", "ends_on": "2026-10-11"},
    })
    assert command.status_code == 403 and command.json()["error"]["code"] == "INSUFFICIENT_SCOPE"

    writable = admin.post("/api/developer/applications", json={
        "name": "Synthetic command writer", "kind": "service_token", "scopes": ["schedule.write"],
    })
    assert writable.status_code == 200, writable.text
    issued_writer = admin.post(f"/api/developer/applications/{writable.json()['id']}/credentials", json={})
    assert issued_writer.status_code == 200, issued_writer.text
    writer = {"authorization": f"Bearer {issued_writer.json()['secret']}"}
    key = "developer-command-write"
    body = {"kind": "workspace.create",
            "payload": {"name": "Bearer command success", "starts_on": "2026-10-04", "ends_on": "2026-10-11"}}
    created = schedule.post("/api/commands", headers={**writer, "idempotency-key": key}, json=body)
    assert created.status_code == 200, created.text
    replay = schedule.post("/api/commands", headers={**writer, "idempotency-key": key}, json=body)
    assert replay.status_code == 200 and replay.json() == created.json()
    conflict = schedule.post("/api/commands", headers={**writer, "idempotency-key": key}, json={
        **body, "payload": {**body["payload"], "name": "Bearer command conflict"},
    })
    assert conflict.status_code == 409 and conflict.json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"
    for number, kind in enumerate((
        "account.end_other_sessions", "organisation.settings", "role.grant", "identity.bind",
        "billing.plan.save", "department.sessions", "unknown.mutation",
    )):
        denied = schedule.post("/api/commands", headers={
            **writer, "idempotency-key": f"developer-command-denied-{number}"
        }, json={"kind": kind, "payload": {}})
        assert denied.status_code == 403, (kind, denied.text)
        assert denied.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
    management = schedule.post("/api/developer/applications", headers=bearer,
                               json={"name": "No", "kind": "service_token", "scopes": ["schedule.read"]})
    assert management.status_code == 403 and management.json()["error"]["code"] == "INSUFFICIENT_SCOPE"
    revoked = admin.post(f"/api/developer/applications/{application.json()['id']}/credentials/{issued.json()['credential_id']}/revoke")
    assert revoked.status_code == 200, revoked.text
    assert schedule.get("/api/schedule/days?start=2026-10-04&end=2026-10-05", headers=bearer).status_code == 401


def test_bearer_commands_allow_server_transport_reject_browser_origin_and_rate_limit(h):
    admin = h.client("admin")
    application = admin.post("/api/developer/applications", json={
        "name": "Synthetic limited command writer",
        "kind": "service_token",
        "scopes": ["schedule.write"],
    })
    assert application.status_code == 200, application.text
    issued = admin.post(f"/api/developer/applications/{application.json()['id']}/credentials", json={})
    assert issued.status_code == 200, issued.text
    bearer = {"authorization": f"Bearer {issued.json()['secret']}"}
    body = {"kind": "workspace.create",
            "payload": {"name": "Bearer server transport", "starts_on": "2026-10-04", "ends_on": "2026-10-11"}}

    # Server-to-server bearer transport has no ambient browser Origin header.
    with TestClient(h.app, base_url=h.settings.public_origin) as server:
        first = server.post("/api/commands", headers={**bearer, "idempotency-key": "bearer-rate-one-1"}, json=body)
    assert first.status_code == 200, first.text

    object.__setattr__(h.settings, "rate_commands_per_minute", 1)
    with TestClient(h.app, base_url=h.settings.public_origin) as server:
        limited = server.post("/api/commands", headers={**bearer, "idempotency-key": "bearer-rate-two-2"}, json=body)
    assert limited.status_code == 429, limited.text
    assert limited.json()["error"]["code"] == "RATE_LIMITED"

    # A cookie-session browser request remains subject to the Origin boundary.
    browser = h.client("admin")
    browser.headers.pop("origin")
    refused = browser.post("/api/commands", headers={"idempotency-key": "browser-origin-refused"}, json=body)
    assert refused.status_code == 403
    assert refused.json()["error"]["code"] == "ORIGIN_REJECTED"


def test_bearer_command_cannot_cross_organisation_boundary(tenants):
    h, _owner, _other, _sibling = tenants
    admin = h.client("admin")
    application = admin.post("/api/developer/applications", json={
        "name": "Synthetic tenant-bound writer", "kind": "service_token", "scopes": ["schedule.write"],
    })
    assert application.status_code == 200, application.text
    issued = admin.post(f"/api/developer/applications/{application.json()['id']}/credentials", json={})
    assert issued.status_code == 200, issued.text
    foreign = h.command("b_coordinator", "workspace.create", {
        "name": "Foreign synthetic rota", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
    })["workspace"]
    response = h.client("b_coordinator").post("/api/commands", headers={
        "authorization": f"Bearer {issued.json()['secret']}", "idempotency-key": "developer-cross-tenant",
    }, json={"kind": "workspace.archive", "target_id": foreign["id"], "expected_revision": foreign["revision"],
             "payload": {"reason": "Synthetic cross-tenant probe"}})
    assert response.status_code == 404, response.text
    assert response.json()["error"]["code"] == "NOT_FOUND"


def test_cookie_billing_command_is_not_blocked_by_bearer_pre_dispatch(h):
    """The bearer command boundary must not apply the billing route allowlist to cookie sessions."""
    from .route_seed import add_plan

    add_plan(h)

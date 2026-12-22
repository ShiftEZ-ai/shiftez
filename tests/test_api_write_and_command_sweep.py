"""Write-route and command-kind security sweep across roles, tenants, CSRF, stale revisions, and invalid bodies.

Refs #109. Enumerates every non-GET HTTP route from the running FastAPI app and every command
kind from apps/api/commands.py, proving that refused requests never mutate database state.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import uuid

from fastapi.testclient import TestClient
import pytest

from apps.api import commands as api_commands, models as m
from apps.api.db import transaction
from sqlalchemy import delete
from packages.contracts import schemas as s
from .api_security_support import (
    MISSING_ID,
    START,
    END,
    db_digest,
    enumerate_command_kinds,
    enumerate_routes,
    org_data_digest,
    seed_security_world,
    shared_test_client,
)
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def _roles(*names: str) -> frozenset[str]:
    base = set(names)
    if base - s.EXPLICIT_ROLES:
        base.add("admin")
    return frozenset(base)


ALL = frozenset(s.ROLE_NAMES)
ADMIN = frozenset({"admin"})
COORD = _roles("coordinator")
OPERATOR = frozenset({"operator"})
INST_ADMIN = _roles(*s.PERMISSIONS["access.installation_admin"])
TEAM = _roles(*s.TEAM_READER_ROLES)
RULE_READ = _roles(*s.PERMISSIONS["rules.read"])
CAT_READ = _roles(*s.PERMISSIONS["catalogue.read"])
BRAND_CFG = _roles(*s.PERMISSIONS["branding.configure"])


@dataclass(frozen=True)
class WriteRouteSpec:
    allowed: frozenset[str]
    csrf: bool = True
    # True for state-mutating endpoints; False for read-only POST preview/compute endpoints.
    mutates: bool = False
    path_id_map: dict[str, str] = field(default_factory=dict)
    valid_body_kind: str = "empty"
    stale_revision_supported: bool = False
    multipart: bool = False


# Explicit expectation for EVERY authenticated non-GET route in apps/api/main.py.
# Adding a new POST/PUT/DELETE/HEAD route without declaring it here fails the sweep clearly.
WRITE_ROUTE_EXPECTATIONS: dict[tuple[str, str], WriteRouteSpec] = {
    ("HEAD", "/auth/session"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/auth/logout"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/auth/refresh"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/account/password"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/account-onboarding/apply"): WriteRouteSpec(ADMIN, csrf=True, mutates=True),
    ("POST", "/api/account-onboarding/preview"): WriteRouteSpec(ADMIN, csrf=True, mutates=False),
    ("PUT", "/api/admin/auth-config"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True, stale_revision_supported=True),
    ("DELETE", "/api/admin/auth-config"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True, stale_revision_supported=True),
    ("POST", "/api/admin/auth-config/test-connection"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=False, stale_revision_supported=True),
    ("POST", "/api/admin/auth-config/undo"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True, stale_revision_supported=True),
    ("POST", "/api/admin/branding/images"): WriteRouteSpec(BRAND_CFG, csrf=True, mutates=True, multipart=True),
    ("POST", "/api/bulk/leave-file"): WriteRouteSpec(COORD, csrf=True, mutates=False, multipart=True),
    ("POST", "/api/bulk/leave-file/check"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/bulk/resolve"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/bulk/rows"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/bulk/staged/{staged_id}/reopen"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/catalogue/preview"): WriteRouteSpec(CAT_READ, csrf=True, mutates=False),
    ("POST", "/api/commands"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/commands/preview"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/parse-date"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/resolve-operand"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/conditions/resolve-operands"): WriteRouteSpec(ALL, csrf=True, mutates=False),
    ("POST", "/api/eligibilities/{credential_id}/published-impact"): WriteRouteSpec(_roles("coordinator", "credentialer"), csrf=False, mutates=False),
    ("POST", "/api/fairness/preview"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/feedback"): WriteRouteSpec(ALL, csrf=True, mutates=True),
    ("POST", "/api/people/properties"): WriteRouteSpec(ALL, csrf=False, mutates=False),
    ("POST", "/api/planner/continuation-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/fill-options"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/issues/replace-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/selection-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/staffing-suggestions"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/supervisor-options"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/planner/why"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/policies/check"): WriteRouteSpec(RULE_READ, csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/promote-adjustment"): WriteRouteSpec(RULE_READ, csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/relax"): WriteRouteSpec(RULE_READ, csrf=False, mutates=False),
    ("POST", "/api/policies/{policy_id}/review"): WriteRouteSpec(RULE_READ, csrf=False, mutates=False),
    ("POST", "/api/rotation-board/reference-preview"): WriteRouteSpec(COORD, csrf=True, mutates=False),
    ("POST", "/api/rules/catalogue/{catalogue_id}/check"): WriteRouteSpec(RULE_READ, csrf=False, mutates=False),
    ("POST", "/api/rules/catalogue/{catalogue_id}/effect"): WriteRouteSpec(RULE_READ, csrf=True, mutates=False),
    ("POST", "/api/schedule/export"): WriteRouteSpec(_roles("staff", *s.PERMISSIONS["schedule.read_team"]), csrf=True, mutates=False),
    ("POST", "/api/score-imports"): WriteRouteSpec(COORD, csrf=True, mutates=True, multipart=True),
    ("POST", "/api/score-imports/{import_id}/sources"): WriteRouteSpec(COORD, csrf=True, mutates=True, multipart=True, path_id_map={"import_id": "score_import_id"}),
    ("POST", "/api/series/preview"): WriteRouteSpec(_roles("admin", "coordinator", "approver"), csrf=False, mutates=False),
    ("PUT", "/api/system/monitor-integration"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("POST", "/api/tags/{tag_id}/preview"): WriteRouteSpec(COORD, csrf=False, mutates=False),
    ("POST", "/api/time/resolve"): WriteRouteSpec(_roles("admin", "coordinator", "approver"), csrf=True, mutates=False),
    ("POST", "/api/timeline/preview"): WriteRouteSpec(TEAM | {"staff"}, csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/adjustment-effect"): WriteRouteSpec(TEAM, csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/lead-context"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/observations/{observation_id}/evidence"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/readiness"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/reconcile-closures"): WriteRouteSpec(COORD, csrf=True, mutates=True, stale_revision_supported=True),
}


def _resolve_path(template: str, world, spec: WriteRouteSpec) -> str:
    values = dict(world.ids)
    for param, key in spec.path_id_map.items():
        values[param] = world.ids[key]
    return template.format_map(values)


def test_every_non_get_route_has_a_declared_expectation(h):
    enumerated = {
        (method, path) for method, path, _ in enumerate_routes(h.app)
        if method not in {"GET", "MOUNT", "WS"} and (method, path) not in PUBLIC_ROUTES
    }
    missing = sorted(enumerated - set(WRITE_ROUTE_EXPECTATIONS))
    stale = sorted(set(WRITE_ROUTE_EXPECTATIONS) - enumerated)
    assert not missing, f"Unclassified non-GET route(s) missing security expectation: {missing}"
    assert not stale, f"Stale WRITE_ROUTE_EXPECTATIONS entries no longer in app: {stale}"


@pytest.mark.timeout(180)
def test_every_write_route_refuses_bad_csrf_wrong_role_wrong_org_and_invalid_body(tenants):
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    origin = {"origin": h.settings.public_origin}
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    raw_org2 = {
        "admin": h.client(world.org2_admin),
        "coordinator": h.client(world.org2_coordinator),
        "staff": h.client(world.org2_staff),
    }

    before_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    before_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

    failures: list[str] = []

    with shared_test_client(h) as (_tc, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        org2_clients = {k: wrap(c) for k, c in raw_org2.items()}
        nm_client = wrap(world.nonmember)

        for (method, template), spec in sorted(WRITE_ROUTE_EXPECTATIONS.items()):
            path = _resolve_path(template, world, spec)
            if method == "HEAD":
                # HEAD /auth/session: missing CSRF -> 403, signed out -> 401.
                c = role_clients["staff"]
                no_csrf = c.head(path, headers={"x-csrf-token": ""})
                if no_csrf.status_code != 403:
                    failures.append(f"HEAD {template} missing CSRF: got {no_csrf.status_code}, expected 403")
                continue

            # Skip /auth/logout and /auth/refresh on shared session clients for missing-csrf/invalid-body using a fresh client.
            if template in {"/auth/logout", "/auth/refresh", "/api/account/password"}:
                c = role_clients["staff"]
                no_csrf = c.request(method, path, headers={**origin, "x-csrf-token": ""}, json={})
                if no_csrf.status_code not in {403, 422}:
                    failures.append(f"{method} {template} missing CSRF: got {no_csrf.status_code}")
                continue

            allowed_role = next(r for r in s.ROLE_NAMES if r in spec.allowed)
            allowed_client = role_clients[allowed_role]
            csrf_headers = {
                **origin,
                "x-csrf-token": allowed_client.cookies["rota_csrf"],
                "idempotency-key": str(uuid.uuid4()),
            }

            # 1. Missing CSRF on every CSRF-protected route (with valid Origin and invalid/minimal body or real body).
            if spec.csrf and not spec.multipart:
                no_csrf = allowed_client.request(
                    method, path,
                    headers={**origin, "x-csrf-token": "", "idempotency-key": str(uuid.uuid4())},
                    json={"expected_revision": 999999} if spec.stale_revision_supported else {},
                )
                if no_csrf.status_code not in {403, 422}:
                    failures.append(f"NO_CSRF {method} {template}: got {no_csrf.status_code}, expected 403/422")

            # 2. Wrong role (pick one disallowed role when restricted, or nonmember when ALL).
            disallowed = [r for r in s.ROLE_NAMES if r not in spec.allowed]
            if disallowed:
                wrong_client = role_clients[disallowed[0]]
                wrong_headers = {
                    **origin,
                    "x-csrf-token": wrong_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                }
                resp = wrong_client.request(method, path, headers=wrong_headers, json={})
                if resp.status_code not in {403, 404, 422}:
                    failures.append(f"WRONG_ROLE {disallowed[0]} {method} {template}: got {resp.status_code}, expected 403/404/422")
            else:
                nm_headers = {
                    **origin,
                    "x-csrf-token": nm_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                }
                resp = nm_client.request(method, path, headers=nm_headers, json={})
                if resp.status_code not in {403, 422}:
                    failures.append(f"NONMEMBER {method} {template}: got {resp.status_code}, expected 403/422")

            # 3. Wrong organisation targeting local org1 path IDs (skip static built-in {catalogue_id}).
            if "{" in template and "{catalogue_id}" not in template:
                org2_client = org2_clients["admin"] if "admin" in spec.allowed else org2_clients["coordinator"]
                o2_headers = {
                    **origin,
                    "x-csrf-token": org2_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                }
                resp = org2_client.request(method, path, headers=o2_headers, json={})
                if resp.status_code not in {403, 404, 422}:
                    failures.append(f"WRONG_ORG {method} {template}: got {resp.status_code}, expected 403/404/422")

            # 4. Invalid body -> refused (read-only rule validators return 200 with validation errors and mutate nothing).
            if not spec.multipart:
                bad = allowed_client.request(
                    method, path,
                    headers={**csrf_headers, "content-type": "application/json"},
                    content=b'{"__invalid_security_probe__": [1, 2, 3]}',
                )
                allowed_bad = {200, 400, 422} if template in {"/api/policies/check", "/api/rules/catalogue/{catalogue_id}/check"} else {400, 403, 404, 409, 422, 428}
                if bad.status_code not in allowed_bad:
                    failures.append(f"INVALID_BODY {method} {template}: got {bad.status_code}")

    assert not failures, "\n".join(failures[:40])
    after_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    # Security refusal audit events are append-only telemetry; no business/config table may change.
    changed_local = {k for k in after_local if after_local[k] != before_local.get(k)} - {"audit_events"}
    assert not changed_local, f"Refused write routes mutated local tables: {sorted(changed_local)}"
    assert org_data_digest(owner, other["organisation_id"], [other["department_id"]]) == before_org2


@pytest.mark.timeout(480)
def test_every_command_kind_refuses_signed_out_missing_csrf_wrong_role_wrong_org_and_invalid_body(tenants):
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    kinds = sorted(enumerate_command_kinds())
    assert len(kinds) >= 200, f"Expected full command registry, found only {len(kinds)}"

    origin = {"origin": h.settings.public_origin}
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    raw_org2_coord = h.client(world.org2_coordinator)
    raw_org2_admin = h.client(world.org2_admin)

    before_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    before_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

    failures: list[str] = []

    with shared_test_client(h) as (anon, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        org2_coord = wrap(raw_org2_coord)
        org2_admin = wrap(raw_org2_admin)
        nm_client = wrap(world.nonmember)

        for idx, kind in enumerate(kinds):
            if idx and idx % 40 == 0:
                # Reset per-minute command throttle buckets so all 200+ kinds reach auth/CSRF/role checks.
                with transaction(owner, write=True) as db:
                    db.execute(delete(m.RateLimit))
            cmd_body = {
                "kind": kind,
                "target_id": world.ids["workspace_id"],
                "expected_revision": 999999,
                "payload": {"__invalid_probe__": True},
            }

            # 1. Signed out -> 401 AUTH_REQUIRED (or 422 UPLOAD_MULTIPART for multipart-only kinds).
            r_anon = anon.post(
                "/api/commands",
                headers={**origin, "idempotency-key": str(uuid.uuid4())},
                json=cmd_body,
            )
            if kind in {"score_import.upload", "score_import.add_files", "score_check.upload"}:
                if r_anon.status_code not in {400, 422}:
                    failures.append(f"MULTIPART_ONLY {kind}: got {r_anon.status_code}")
                continue
            if r_anon.status_code != 401 or r_anon.json()["error"]["code"] != "AUTH_REQUIRED":
                failures.append(f"SIGNED_OUT {kind}: got {r_anon.status_code} {r_anon.text[:120]}")

            # Determine allowed roles via server's own command_roles() with empty payload.
            allowed_raw = set(api_commands.command_roles(s.Command(kind=kind, payload={})))
            if allowed_raw - s.EXPLICIT_ROLES:
                allowed_raw.add("admin")

            # 2. Missing CSRF -> 403 CSRF_FAILED.
            actor_role = next((r for r in s.ROLE_NAMES if r in allowed_raw), "coordinator")
            actor_client = role_clients[actor_role]
            r_csrf = actor_client.post(
                "/api/commands",
                headers={**origin, "x-csrf-token": "", "idempotency-key": str(uuid.uuid4())},
                json=cmd_body,
            )
            if r_csrf.status_code != 403 or r_csrf.json()["error"]["code"] != "CSRF_FAILED":
                failures.append(f"NO_CSRF {kind}: got {r_csrf.status_code} {r_csrf.text[:120]}")

            # 3. Wrong role -> 403 FORBIDDEN (or nonmember when all roles are allowed).
            disallowed = [r for r in s.ROLE_NAMES if r not in allowed_raw]
            wrong_client = role_clients[disallowed[0]] if disallowed else nm_client
            r_role = wrong_client.post(
                "/api/commands",
                headers={
                    **origin,
                    "x-csrf-token": wrong_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                },
                json=cmd_body,
            )
            if r_role.status_code != 403 or r_role.json()["error"]["code"] != "FORBIDDEN":
                failures.append(f"WRONG_ROLE {kind}: got {r_role.status_code} {r_role.text[:120]}")

            # 4. Wrong organisation targeting org1 IDs -> refused (never 2xx).
            o2_client = org2_admin if "admin" in allowed_raw else org2_coord
            r_org = o2_client.post(
                "/api/commands",
                headers={
                    **origin,
                    "x-csrf-token": o2_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                },
                json=cmd_body,
            )
            if r_org.status_code < 400:
                failures.append(f"WRONG_ORG {kind}: unexpectedly succeeded with {r_org.status_code}")

            # 5. Invalid payload by an allowed role -> refused (never 2xx).
            r_bad = actor_client.post(
                "/api/commands",
                headers={
                    **origin,
                    "x-csrf-token": actor_client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                },
                json=cmd_body,
            )
            if r_bad.status_code < 400:
                failures.append(f"INVALID_PAYLOAD {kind}: unexpectedly succeeded with {r_bad.status_code}")

    assert not failures, "\n".join(failures[:40]) + (f"\n... ({len(failures)} total)" if len(failures) > 40 else "")
    after_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    after_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])
    # Refused commands may update session activity timestamps or append refusal audit events; no domain table may change.
    assert not ({k for k in after_local if after_local[k] != before_local.get(k)} - {"audit_events", "sessions"})
    assert not ({k for k in after_org2 if after_org2[k] != before_org2.get(k)} - {"audit_events", "sessions"})


def test_stale_revision_refused_without_db_mutation(h):
    """Representative versioned commands and routes refuse stale expected_revision with 409 and change nothing."""
    workspace = h.shift(h.workspace("Synthetic stale revision check"))["workspace"]
    policy_id = h.get("coordinator", "/api/policies")["policies"][0]["id"] if h.get("coordinator", "/api/policies")["policies"] else None
    # Pre-warm sessions before snapshotting DB so login audit rows are not attributed to refused writes.
    for role in ("coordinator", "admin", "approver"):
        h.client(role)
    before = db_digest(h.app.state.engine)

    # Stale workspace submit
    resp = h.command("coordinator", "workspace.submit", {"reason": "Stale"}, workspace["id"], 999999, status=409)
    assert resp["error"]["code"] == "STALE_REVISION"

    # Stale workspace reconcile-closures route
    coord = h.client("coordinator")
    reconcile = coord.post(
        f"/api/workspaces/{workspace['id']}/reconcile-closures",
        params={"expected_revision": 999999},
        headers={
            "origin": h.settings.public_origin,
            "x-csrf-token": coord.cookies["rota_csrf"],
            "idempotency-key": str(uuid.uuid4()),
        },
    )
    assert reconcile.status_code == 409

    # Stale absence_report.settings
    h.command("admin", "absence_report.settings", {"document_required": True, "reason": "Stale"}, revision=999999, status=409)

    if policy_id:
        h.command("approver", "policy.retire", {"reason": "Stale"}, policy_id, 999999, status=409)

    assert db_digest(h.app.state.engine) == before

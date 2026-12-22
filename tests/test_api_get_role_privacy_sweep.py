"""Comprehensive GET route sweep across every role in ROLE_NAMES, non-member, sibling department, and second organisation.

Refs #109. Enumerates every GET route from the running FastAPI app and requires an explicit
security expectation for every non-public GET route. Asserts status codes AND response-body
privacy/tenant boundaries on both SQLite and PostgreSQL (with non-owner runtime role + RLS).
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any

import pytest

from packages.contracts import schemas as s
from .api_security_support import (
    COMPETING_WISH_REASON,
    END,
    LOCAL_LEAVE_REASON,
    ORG2_CONTACT,
    ORG2_LEAVE_REASON,
    ORG2_NOTICE_TEXT,
    PEER_LEAVE_REASON,
    PEER_PRIVATE_CONTACT,
    PERIOD,
    SIBLING_LEAVE_REASON,
    SIBLING_NOTICE_TEXT,
    START,
    enumerate_routes,
    seed_security_world,
    shared_test_client,
    text_body,
)
from .test_api_route_signed_out_sweep import PUBLIC_ROUTES
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


def _roles(*names: str) -> frozenset[str]:
    """Expand role names with admin inheritance for department roles (matching apps.api.auth._effective)."""
    base = set(names)
    if base - s.EXPLICIT_ROLES:
        base.add("admin")
    return frozenset(base)


ALL = frozenset(s.ROLE_NAMES)
ADMIN = frozenset({"admin"})
COORD = _roles("coordinator")
APPROVER = _roles("approver")
OPERATOR = frozenset({"operator"})
INST_ADMIN = _roles(*s.PERMISSIONS["access.installation_admin"])
AUDITOR = frozenset({"auditor"})
TEAM = _roles(*s.TEAM_READER_ROLES)
PLAN_READ = _roles(*s.PERMISSIONS["planning.read"])
CAT_READ = _roles(*s.PERMISSIONS["catalogue.read"])
RULE_READ = _roles(*s.PERMISSIONS["rules.read"])
PUB_TEAM = _roles(*s.PERMISSIONS["publications.read_team"])
PUB_ALL = _roles("staff", *s.PERMISSIONS["publications.read_team"])
SCHED_ALL = _roles("staff", *s.PERMISSIONS["schedule.read_team"])
AUDIT_READ = _roles(*s.PERMISSIONS["audit.read"])
BRAND_READ = _roles(*s.PERMISSIONS["branding.configure"])
AI_READ = _roles(*s.PERMISSIONS["ai.providers"])
GH_READ = _roles(*s.PERMISSIONS["integrations.github"])
ACCESS_READ = _roles("admin", *s.PERMISSIONS["access.system_roles"], *s.PERMISSIONS["access.installation_admin"])
STAFF_IMP = _roles("admin", "coordinator", "credentialer")
COORD_APPROVER = _roles("coordinator", "approver")
TEAM_STAFF = _roles("admin", "coordinator", "approver", "staff")
PROG_LEAD = _roles("programme_lead")
DEV_AND_COORD = _roles("coordinator", "operator")
SWAP_ROLES = _roles("staff", "coordinator", "approver")


@dataclass(frozen=True)
class GetSpec:
    allowed: frozenset[str]
    params: dict[str, str] = field(default_factory=dict)
    path_id_map: dict[str, str] = field(default_factory=dict)
    allowed_statuses: tuple[int, ...] = (200,)
    denied_statuses: tuple[int, ...] = (403,)
    # True when path contains a local object ID that cross-dept/cross-org callers must not resolve.
    object_scoped: bool = False
    # True when path targets a person intentionally shared with the sibling department (org2 must still get 403/404).
    sibling_shared_person: bool = False
    # Some routes (e.g. installation-wide /api/admin/auth-config, /api/about) are not department-object-scoped.
    installation_scoped: bool = False


def _dynamic_params(world, template: str) -> dict[str, str]:
    if template == "/api/workspaces/{workspace_id}/compare":
        return {"other_id": world.ids["other_workspace_id"]}
    if template in ("/api/fairness/sessions", "/api/policies/applies"):
        return {"person_id": world.ids["person_id"]}
    if template == "/api/benchmark":
        return {"workspace": world.ids["workspace_id"]}
    if template == "/api/requests/all":
        return {"id": world.ids["local_leave_id"]}
    if template == "/api/bulk/rows":
        return {"query": json.dumps({"selection": {"collection": "people"}, "limit": 1})}
    if template == "/api/search/references":
        return {"collection": "people", "kind": "people", "q": "Synthetic"}
    return {}


# Explicit security expectation for EVERY authenticated GET route in apps/api/main.py.
# Adding a new GET route without declaring its expectation here fails the sweep with a clear message.
GET_EXPECTATIONS: dict[str, GetSpec] = {
    "/api/about": GetSpec(ALL, installation_scoped=True),
    "/api/absence-report-settings": GetSpec(ALL),
    "/api/access": GetSpec(ACCESS_READ),
    "/api/admin/auth-config": GetSpec(INST_ADMIN, installation_scoped=True),
    "/api/admin/branding": GetSpec(BRAND_READ | ADMIN, installation_scoped=True),
    "/api/admin/branding/history": GetSpec(BRAND_READ, installation_scoped=True),
    "/api/admin/notifications/policy": GetSpec(ADMIN),
    "/api/admin/notifications/policy/history": GetSpec(ADMIN),
    "/api/agent-grants": GetSpec(ADMIN, allowed_statuses=(200, 404)),
    "/api/ai-providers": GetSpec(AI_READ, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/ai-providers/calls": GetSpec(AI_READ, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/audit": GetSpec(AUDIT_READ),
    "/api/audit.csv": GetSpec(AUDIT_READ),
    "/api/availability": GetSpec(TEAM_STAFF, params=PERIOD),
    "/api/availability-patterns": GetSpec(ALL),
    "/api/benchmark": GetSpec(COORD, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/benchmarks": GetSpec(COORD, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/benchmarks/{result_id}": GetSpec(COORD, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/bulk/collections": GetSpec(ALL),
    "/api/bulk/rows": GetSpec(_roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/bulk/settings": GetSpec(ALL),
    "/api/bulk/staged": GetSpec(ALL),
    "/api/calendar": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/calendar-feed": GetSpec(ALL),
    "/api/catalogues": GetSpec(CAT_READ),
    "/api/catalogues/categories/duplicate-codes": GetSpec(_roles("admin", "coordinator", "auditor")),
    "/api/catalogues/{kind}/{object_id}/history": GetSpec(CAT_READ, object_scoped=True),
    "/api/commands/{operation_key}": GetSpec(ALL, denied_statuses=(403, 404), allowed_statuses=(200, 404), object_scoped=True),
    "/api/conditions/catalogue": GetSpec(ALL),
    "/api/contact-types": GetSpec(ALL),
    "/api/content": GetSpec(ALL),
    "/api/content/{content_id}/draft.eml": GetSpec(COORD, object_scoped=True),
    "/api/content/{content_id}/email-preview": GetSpec(COORD, object_scoped=True),
    "/api/content/{content_id}/receipts": GetSpec(COORD, object_scoped=True),
    "/api/contracts": GetSpec(ALL, installation_scoped=True),
    "/api/date-sets": GetSpec(ALL),
    "/api/date-sets/resolved": GetSpec(ALL, params=PERIOD),
    "/api/department/display/versions": GetSpec(ADMIN),
    "/api/directory": GetSpec(ALL),
    "/api/email/microsoft": GetSpec(COORD),
    "/api/email/microsoft/callback": GetSpec(COORD, params={"state": "invalid-state"}, allowed_statuses=(200, 303, 400, 404, 422)),
    "/api/email/settings": GetSpec(ADMIN),
    "/api/event-types": GetSpec(ALL),
    "/api/events": GetSpec(ALL, params={"once": "true"}),
    "/api/events/definitions/{event_id}": GetSpec(COORD, object_scoped=True),
    "/api/events/occurrences": GetSpec(ALL, params={"starts_on": START, "ends_on": END}),
    "/api/events/{event_id}/draft.eml": GetSpec(COORD, object_scoped=True),
    "/api/events/{event_id}/email-preview": GetSpec(COORD, object_scoped=True),
    "/api/events/{occurrence_id}/receipts": GetSpec(COORD, object_scoped=True),
    "/api/exceptions/{exception_id}/approval": GetSpec(_roles("coordinator", "approver", "auditor"), object_scoped=True),
    "/api/fairness/distribution": GetSpec(TEAM | {"staff"}),
    "/api/fairness/exposure": GetSpec(TEAM | {"staff"}),
    "/api/fairness/goals": GetSpec(TEAM | {"staff"}),
    "/api/fairness/sessions": GetSpec(TEAM | {"staff"}),
    "/api/feedback": GetSpec(ALL),
    "/api/feedback/{report_id}": GetSpec(ALL, allowed_statuses=(200, 403, 404), object_scoped=True),
    "/api/feedback/{report_id}/screenshot": GetSpec(ALL, allowed_statuses=(200, 403, 404), object_scoped=True),
    "/api/home": GetSpec(ALL),
    "/api/home/expiring-credentials": GetSpec(_roles("admin", "credentialer")),
    "/api/home/rotas": GetSpec(TEAM, params=PERIOD),
    "/api/imports": GetSpec(COORD),
    "/api/imports/{batch_id}": GetSpec(COORD, path_id_map={"batch_id": "import_batch_id"}, object_scoped=True),
    "/api/integrations/github": GetSpec(GH_READ),
    "/api/jobs": GetSpec(_roles("coordinator", "operator", "approver")),
    "/api/jobs/{job_id}": GetSpec(COORD, object_scoped=True),
    "/api/jobs/{job_id}/evidence": GetSpec(COORD, allowed_statuses=(200, 404), object_scoped=True),
    "/api/jobs/{job_id}/input-changes": GetSpec(COORD, allowed_statuses=(200, 409), object_scoped=True),
    "/api/jobs/{job_id}/reconciliation": GetSpec(COORD, allowed_statuses=(200, 404, 409), object_scoped=True),
    "/api/jobs/{job_id}/status": GetSpec(COORD, object_scoped=True),
    "/api/leave-balance-settings": GetSpec(ADMIN),
    "/api/leave-types": GetSpec(ALL),
    "/api/me": GetSpec(ALL),
    "/api/me/notification-preferences": GetSpec(ALL),
    "/api/me/notification-preferences/history": GetSpec(ALL),
    "/api/me/profile": GetSpec(frozenset({"staff"})),
    "/api/me/push": GetSpec(ALL),
    "/api/my-leave-balances": GetSpec(ALL),
    "/api/notifications": GetSpec(ALL),
    "/api/notifications/{notification_id}/destination": GetSpec(ALL, allowed_statuses=(200, 404), object_scoped=True),
    "/api/openapi.json": GetSpec(ALL, installation_scoped=True),
    "/api/operations": GetSpec(OPERATOR | AUDITOR),
    "/api/operator/pwa": GetSpec(OPERATOR, installation_scoped=True),
    "/api/operator/pwa/history": GetSpec(OPERATOR, installation_scoped=True),
    "/api/people-picker": GetSpec(ALL, allowed_statuses=(200, 403)),
    "/api/people/summary": GetSpec(_roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/people/{person_id}/accounts": GetSpec(_roles("admin", "staff", "programme_lead"), object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/agent-grants": GetSpec(ALL, allowed_statuses=(200, 403, 404), object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/auth-activity": GetSpec(_roles("admin", "staff", "programme_lead"), object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/availability": GetSpec(TEAM_STAFF, params=PERIOD, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/card": GetSpec(ALL, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/contacts/history": GetSpec(_roles("admin", "coordinator", "staff", "programme_lead"), object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/fairness": GetSpec(TEAM | {"staff"}, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/rotations": GetSpec(TEAM | {"staff", "credentialer"}, params=PERIOD, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/scheduling-facts": GetSpec(TEAM | {"staff"}, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/score": GetSpec(TEAM | {"staff"}, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/sessions": GetSpec(_roles("admin", "staff", "programme_lead"), object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/timeline": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/people/{person_id}/trainee-notes": GetSpec(ADMIN, object_scoped=True, sibling_shared_person=True),
    "/api/people/{person_id}/workload": GetSpec(TEAM | {"staff"}, object_scoped=True, sibling_shared_person=True),
    "/api/planner/generation-sequences/{sequence_id}": GetSpec(COORD, allowed_statuses=(200, 404), object_scoped=True),
    "/api/planner/views": GetSpec(ALL),
    "/api/planning-groups": GetSpec(TEAM),
    "/api/planning-settings": GetSpec(TEAM),
    "/api/policies": GetSpec(RULE_READ),
    "/api/policies/applies": GetSpec(RULE_READ),
    "/api/policies/capabilities": GetSpec(RULE_READ),
    "/api/policies/groups": GetSpec(COORD_APPROVER),
    "/api/policies/reach": GetSpec(RULE_READ),
    "/api/policies/{policy_id}/impact": GetSpec(COORD_APPROVER, object_scoped=True),
    "/api/policies/{policy_id}/restoration": GetSpec(APPROVER, allowed_statuses=(200, 409), object_scoped=True),
    "/api/policies/{policy_id}/retirement": GetSpec(APPROVER, allowed_statuses=(200, 409), object_scoped=True),
    "/api/policies/{policy_id}/review": GetSpec(COORD_APPROVER, object_scoped=True),
    "/api/programme-calendar-entries/{entry_id}/protections": GetSpec(_roles("admin", "coordinator", "approver", "auditor"), object_scoped=True),
    "/api/publications": GetSpec(PUB_ALL),
    "/api/publications/{publication_id}": GetSpec(PUB_ALL, object_scoped=True),
    "/api/publications/{publication_id}/changes": GetSpec(PUB_TEAM, object_scoped=True),
    "/api/publications/{publication_id}/coverage": GetSpec(PUB_ALL, object_scoped=True),
    "/api/publications/{publication_id}/pending-changes": GetSpec(TEAM, object_scoped=True),
    "/api/pulse": GetSpec(ALL),
    "/api/reference-imports": GetSpec(COORD),
    "/api/reports/{publication_id}": GetSpec(PUB_ALL, object_scoped=True),
    "/api/requests": GetSpec(_roles("admin", "coordinator", "approver", "programme_lead", "staff")),
    "/api/requests/all": GetSpec(TEAM_STAFF, denied_statuses=(403, 404)),
    "/api/requests/overtime-eligibility": GetSpec(_roles("staff", "coordinator"), params={"starts_on": START, "ends_on": END}, allowed_statuses=(200, 422)),
    "/api/requests/{request_id}/absence-replacement": GetSpec(COORD, allowed_statuses=(200, 404, 409)),
    "/api/requests/{request_id}/leave-balances": GetSpec(_roles("admin", "approver", "staff", "programme_lead"), object_scoped=True),
    "/api/review-delegations": GetSpec(_roles("admin", "approver", "programme_lead", "auditor")),
    "/api/review-routes": GetSpec(TEAM),
    "/api/rotation-board": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/rules-explained": GetSpec(RULE_READ),
    "/api/rules/catalogue": GetSpec(RULE_READ),
    "/api/rules/catalogue/conversions": GetSpec(RULE_READ),
    "/api/rules/catalogue/conversions/{conversion_id}": GetSpec(RULE_READ, path_id_map={"conversion_id": "sequence_id"}, allowed_statuses=(200, 404), object_scoped=True),
    "/api/rules/catalogue/migration": GetSpec(_roles("admin", "coordinator", "approver", "auditor")),
    "/api/rules/catalogue/{catalogue_id}/detail": GetSpec(RULE_READ),
    "/api/rules/catalogue/{catalogue_id}/history": GetSpec(RULE_READ),
    "/api/rules/duty-staffing-proposals": GetSpec(APPROVER),
    "/api/schedule/days": GetSpec(SCHED_ALL, params=PERIOD),
    "/api/schedule/overlaps": GetSpec(_roles("coordinator", "approver", "programme_lead", "auditor"), params={"starts_on": START, "ends_on": END}),
    "/api/schedule/sessions": GetSpec(SCHED_ALL, params=PERIOD),
    "/api/scheduling-facts/{fact_id}": GetSpec(_roles("admin", "coordinator", "approver", "auditor", "staff"), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-checks": GetSpec(COORD, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/score-checks/{batch_id}": GetSpec(COORD, path_id_map={"batch_id": "score_import_id"}, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-extraction-jobs/{job_id}": GetSpec(_roles("coordinator", *s.PERMISSIONS["ai.providers"]), path_id_map={"job_id": "extraction_job_id"}, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-imports/providers": GetSpec(COORD, allowed_statuses=(200, 404), denied_statuses=(403, 404)),
    "/api/score-imports/{import_id}": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-imports/{import_id}/check": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-imports/{import_id}/matches": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, allowed_statuses=(200, 404), denied_statuses=(403, 404), object_scoped=True),
    "/api/score-settings": GetSpec(TEAM),
    "/api/search/references": GetSpec(_roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/self-approval": GetSpec(_roles("admin", "approver", "programme_lead", "auditor")),
    "/api/series/{series_id}/preview": GetSpec(_roles("admin", "coordinator", "approver"), allowed_statuses=(200, 422), object_scoped=True),
    "/api/staff-imports": GetSpec(STAFF_IMP),
    "/api/staff-imports/template.csv": GetSpec(STAFF_IMP),
    "/api/staff-imports/{batch_id}": GetSpec(STAFF_IMP, path_id_map={"batch_id": "staff_import_batch_id"}, object_scoped=True),
    "/api/swaps": GetSpec(SWAP_ROLES),
    "/api/swaps/options": GetSpec(frozenset({"staff"})),
    "/api/swaps/{swap_id}": GetSpec(SWAP_ROLES, object_scoped=True),
    "/api/system/monitor-events": GetSpec(OPERATOR | AUDITOR),
    "/api/system/monitor-integration": GetSpec(OPERATOR),
    "/api/system/status-files": GetSpec(OPERATOR | AUDITOR, installation_scoped=True),
    "/api/table-views": GetSpec(ALL, params={"table": "people"}),
    "/api/time/resolve": GetSpec(ALL, params={"local": START + "T12:00"}),
    "/api/timeline": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/wishes": GetSpec(TEAM | {"staff"}),
    "/api/workspaces": GetSpec(TEAM),
    "/api/workspaces/{workspace_id}": GetSpec(PLAN_READ, object_scoped=True),
    "/api/workspaces/{workspace_id}/baseline": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/baseline/refresh-preview": GetSpec(COORD, allowed_statuses=(200, 409), object_scoped=True),
    "/api/workspaces/{workspace_id}/closure-proposal": GetSpec(COORD, allowed_statuses=(200, 409), object_scoped=True),
    "/api/workspaces/{workspace_id}/compare": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/fix-list": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/inputs": GetSpec(COORD, object_scoped=True),
    "/api/workspaces/{workspace_id}/parts": GetSpec(TEAM, params={**PERIOD, "part": "shifts"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/publication-audience": GetSpec(_roles(*s.PERMISSIONS["workspace.publish"]), allowed_statuses=(200, 409), object_scoped=True),
    "/api/workspaces/{workspace_id}/quotas": GetSpec(PLAN_READ, allowed_statuses=(200, 404), object_scoped=True),
    "/api/workspaces/{workspace_id}/review": GetSpec(PLAN_READ, object_scoped=True),
    "/api/workspaces/{workspace_id}/rule-map": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/rules-explained": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/score-review": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/shifts/{shift_id}/history": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/shifts/{shift_id}/rules": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/summary": GetSpec(TEAM, object_scoped=True),
}


def _resolve_path(template: str, world, spec: GetSpec) -> str:
    values = dict(world.ids)
    for param, key in spec.path_id_map.items():
        values[param] = world.ids[key]
    return template.format_map(values)


def test_every_authenticated_get_route_has_a_declared_expectation(h):
    enumerated_gets = {
        path for method, path, _ in enumerate_routes(h.app)
        if method == "GET" and ("GET", path) not in PUBLIC_ROUTES
    }
    missing = sorted(enumerated_gets - set(GET_EXPECTATIONS))
    stale = sorted(set(GET_EXPECTATIONS) - enumerated_gets)
    assert not missing, f"Unclassified GET route(s) missing security expectation: {missing}"
    assert not stale, f"Stale GET_EXPECTATIONS entries no longer in app: {stale}"


@pytest.mark.timeout(480)
def test_every_get_route_enforces_roles_privacy_and_tenant_boundaries(tenants, tmp_path, monkeypatch):
    from apps.api.services import branding as branding_service
    from packages import web_assets
    if not (web_assets.WEB / "index.html").exists():
        (tmp_path / "index.html").write_text(
            '<script type="module" src="/assets/' + "a" * 64 + '/app.js"></script>', encoding="utf-8"
        )
        monkeypatch.setattr(branding_service, "asset_url", lambda name: web_assets.asset_url(name, web=tmp_path))
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    enumerated_gets = sorted(
        path for method, path, _ in enumerate_routes(h.app)
        if method == "GET" and ("GET", path) not in PUBLIC_ROUTES
    )
    assert set(enumerated_gets) == set(GET_EXPECTATIONS)

    org2_markers = (
        ORG2_LEAVE_REASON,
        ORG2_CONTACT,
        ORG2_NOTICE_TEXT,
        world.org2_ids["organisation_id"],
        world.org2_ids["department_id"],
        world.org2_ids["workspace_id"],
        world.org2_ids["person_id"],
    )
    sibling_markers = (
        SIBLING_LEAVE_REASON,
        SIBLING_NOTICE_TEXT,
        world.sibling_ids["workspace_id"],
    )
    local_private_markers = (
        LOCAL_LEAVE_REASON,
        PEER_LEAVE_REASON,
        PEER_PRIVATE_CONTACT,
        COMPETING_WISH_REASON,
    )
    local_object_markers = (
        world.ids["workspace_id"],
        world.ids["publication_id"],
        world.ids["job_id"],
    )

    # Pre-warm authenticated sessions once, then share ONE entered TestClient portal across all requests.
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    raw_sibling = (h.client(world.sibling_coordinator),)
    raw_org2 = (h.client(world.org2_admin),)

    failures: list[str] = []

    with shared_test_client(h) as (_tc, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        nm_client = wrap(world.nonmember)
        sibling_clients = tuple(wrap(c) for c in raw_sibling)
        org2_clients = tuple(wrap(c) for c in raw_org2)

        for template in enumerated_gets:
            spec = GET_EXPECTATIONS[template]
            path = _resolve_path(template, world, spec)
            params = {**spec.params, **_dynamic_params(world, template)}

            # 1. Every role in ROLE_NAMES
            for role in s.ROLE_NAMES:
                resp = role_clients[role].get(path, params=params)
                body = text_body(resp)
                if role in spec.allowed:
                    if resp.status_code not in spec.allowed_statuses:
                        failures.append(f"ALLOWED {role} GET {template}: got {resp.status_code}, expected {spec.allowed_statuses}")
                else:
                    if resp.status_code not in spec.denied_statuses:
                        failures.append(f"DENIED {role} GET {template}: got {resp.status_code}, expected {spec.denied_statuses}")

                # Cross-org & cross-dept leak check on EVERY response.
                for marker in (*org2_markers, *sibling_markers):
                    if marker in body:
                        failures.append(f"TENANT_LEAK {role} GET {template}: leaked {marker}")

                # Privacy checks on staff and non-admin responses.
                if role == "staff":
                    for marker in (PEER_LEAVE_REASON, COMPETING_WISH_REASON, PEER_PRIVATE_CONTACT):
                        if marker in body:
                            failures.append(f"PRIVACY_LEAK staff GET {template}: leaked {marker}")
                elif role != "admin":
                    if PEER_PRIVATE_CONTACT in body:
                        failures.append(f"CONTACT_LEAK {role} GET {template}: leaked {PEER_PRIVATE_CONTACT}")

            # 2. Non-member (revoked binding) must be refused on every department-scoped route.
            nm_resp = nm_client.get(path, params=params)
            nm_body = text_body(nm_resp)
            if nm_resp.status_code != 403:
                failures.append(f"NONMEMBER GET {template}: got {nm_resp.status_code}, expected 403")
            for marker in (*local_private_markers, *org2_markers, *sibling_markers):
                if marker in nm_body:
                    failures.append(f"NONMEMBER_LEAK GET {template}: leaked {marker}")

            # 3. Sibling department probing local object IDs / collections.
            for label, client in zip(("sibling_coord",), sibling_clients):
                s_resp = client.get(path, params=params)
                s_body = text_body(s_resp)
                if spec.object_scoped and not spec.installation_scoped and not spec.sibling_shared_person:
                    if s_resp.status_code not in {403, 404}:
                        failures.append(f"SIBLING_OBJ {label} GET {template}: got {s_resp.status_code}, expected 403/404")
                for marker in (*local_private_markers, *local_object_markers, *org2_markers):
                    if marker in s_body:
                        failures.append(f"SIBLING_LEAK {label} GET {template}: leaked {marker}")

            # 4. Second organisation probing local object IDs / collections.
            for label, client in zip(("org2_admin",), org2_clients):
                o_resp = client.get(path, params=params)
                o_body = text_body(o_resp)
                if spec.object_scoped and not spec.installation_scoped:
                    if o_resp.status_code not in {403, 404}:
                        failures.append(f"ORG2_OBJ {label} GET {template}: got {o_resp.status_code}, expected 403/404")
                for marker in (*local_private_markers, *local_object_markers, *sibling_markers,
                               h.seed["department_id"], h.seed["organisation_id"]):
                    if marker in o_body:
                        failures.append(f"ORG2_LEAK {label} GET {template}: leaked {marker}")

    assert not failures, "\n".join(failures)

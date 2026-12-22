"""Comprehensive GET route sweep across every role in ROLE_NAMES, non-member, sibling department, and second organisation.

Refs #109. Enumerates every GET route from the running FastAPI app and requires an explicit
single-status-per-role expectation for every non-public GET route (or an explicit entry in
UNEXERCISED_GET_ROUTES with a reason). Verifies positive controls for every private/tenant marker
and shards the sweep into parametrised groups so CI can run them in parallel.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_reviewed_roles import (ADMIN, ALL, APPROVER, AUDIT_READ, AUDITOR, CAT_READ, COORD, INST_ADMIN, OPERATOR, PLAN_READ,
                                 PUB_TEAM, RULE_READ, SCHEDULE, TEAM, roles)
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
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


PUB_ALL = PUB_TEAM | {"staff"}
STAFF_IMP = roles("coordinator", "credentialer")
COORD_APPROVER = roles("coordinator", "approver")
TEAM_STAFF = SWAP_ROLES = roles("coordinator", "approver", "staff")
FEEDBACK_READERS = AUDIT_READ | {"staff"}

# Who may read what the first two people keep private: nobody else may find it in any answer. "staff" is the first person.
# This department shows leave details to those who read its planning findings (apps/api/services/leave_disclosure.py).
MARKER_READERS = {
    LOCAL_LEAVE_REASON: TEAM | {"staff"},
    PEER_LEAVE_REASON: TEAM,
    COMPETING_WISH_REASON: TEAM,
    PEER_PRIVATE_CONTACT: ADMIN,
}

NUM_GET_GROUPS = 6


@dataclass(frozen=True)
class GetSpec:
    allowed: frozenset[str]
    params: dict[str, str] = field(default_factory=dict)
    path_id_map: dict[str, str] = field(default_factory=dict)
    # Exact single HTTP status expected for allowed roles (default 200) and denied roles (default 403).
    allowed_status: int = 200
    denied_status: int = 403
    # Optional exact per-role status overrides when different roles receive different status codes.
    role_statuses: dict[str, int] = field(default_factory=dict)
    # True when path contains a local object ID that cross-dept/cross-org callers must not resolve.
    object_scoped: bool = False
    # True for installation-wide routes not scoped to one department object.
    installation_scoped: bool = False
    # The operator console alone: it names organisations and departments by id (and a job by its id) across the deployment.
    # Every other marker of another organisation still fails the sweep here.
    cross_organisation_ids: bool = False
    # The refusal a neighbour gets for this department's record.
    foreign: tuple[int, str] = (404, "NOT_FOUND")
    # The code of a 403, for the roles that get another one than FORBIDDEN.
    denied_codes: dict[str, str] = field(default_factory=dict)

    @property
    def exercised(self) -> bool:
        return self.allowed_status == 200

    def expected_status(self, role: str) -> int:
        if role in self.role_statuses:
            return self.role_statuses[role]
        return self.allowed_status if role in self.allowed else self.denied_status


# Routes whose rightful role gets no 200 here, each with its reason. They still run through the sweep.
UNEXERCISED_GET_ROUTES: dict[str, str] = {
    "/api/email/microsoft/callback": "Consumes a one-use sign-in state from Microsoft; test_mailboxes.py covers it with one",
}


def _dynamic_params(world, template: str) -> dict[str, str]:
    if template == "/api/workspaces/{workspace_id}/compare":
        return {"other_id": world.ids["other_workspace_id"]}
    if template in ("/api/fairness/sessions", "/api/policies/applies", "/api/requests/overtime-eligibility"):
        return {"person_id": world.ids["person_id"]}
    if template == "/api/benchmark":
        return {"workspace": world.ids["imported_workspace_id"]}
    if template == "/api/requests/all":
        return {"id": world.ids["local_leave_id"]}
    if template == "/api/bulk/rows":
        return {"query": json.dumps({"selection": {"collection": "people"}, "limit": 1})}
    if template == "/api/search/references":
        return {"collection": "people", "kind": "people", "q": "Synthetic"}
    return {}


# Explicit single-status-per-role security expectation for EVERY authenticated GET route.
# Adding a new GET route without declaring its expectation here fails the sweep with a clear message.
GET_EXPECTATIONS: dict[str, GetSpec] = {
    "/api/about": GetSpec(ALL, installation_scoped=True),
    "/api/absence-report-settings": GetSpec(ALL),
    "/api/access": GetSpec(ADMIN | INST_ADMIN),
    "/api/admin/auth-config": GetSpec(INST_ADMIN, installation_scoped=True),
    "/api/admin/branding": GetSpec(INST_ADMIN | ADMIN, installation_scoped=True),
    "/api/admin/branding/history": GetSpec(INST_ADMIN, denied_codes=dict.fromkeys(ALL - INST_ADMIN, "APPLICATION_ADMIN_REQUIRED"), installation_scoped=True),
    "/api/admin/notifications/policy": GetSpec(ADMIN),
    "/api/admin/notifications/policy/history": GetSpec(ADMIN),
    "/api/agent-grants": GetSpec(ADMIN),
    "/api/ai-providers": GetSpec(OPERATOR),
    "/api/ai-providers/calls": GetSpec(OPERATOR),
    "/api/audit": GetSpec(AUDIT_READ),
    "/api/audit.csv": GetSpec(AUDIT_READ),
    "/api/availability": GetSpec(TEAM_STAFF, params=PERIOD),
    "/api/availability-patterns": GetSpec(ALL),
    "/api/benchmark": GetSpec(TEAM, object_scoped=True),
    "/api/benchmarks": GetSpec(TEAM),
    "/api/benchmarks/{result_id}": GetSpec(TEAM, object_scoped=True),
    "/api/bulk/collections": GetSpec(ALL),
    "/api/bulk/rows": GetSpec(roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/bulk/settings": GetSpec(ALL),
    "/api/bulk/staged": GetSpec(ALL),
    "/api/calendar": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/calendar-feed": GetSpec(ALL),
    "/api/catalogues": GetSpec(CAT_READ),
    "/api/catalogues/categories/duplicate-codes": GetSpec(roles("admin", "coordinator", "auditor")),
    "/api/catalogues/{kind}/{object_id}/history": GetSpec(CAT_READ, object_scoped=True),
    "/api/commands/{operation_key}": GetSpec(frozenset({"coordinator"}), foreign=(404, "RECEIPT_NOT_FOUND"), denied_status=404, object_scoped=True),
    "/api/conditions/catalogue": GetSpec(ALL),
    "/api/console/config-revisions": GetSpec(OPERATOR, installation_scoped=True, cross_organisation_ids=True),
    "/api/console/incidents": GetSpec(OPERATOR, installation_scoped=True, cross_organisation_ids=True),
    "/api/console/jobs": GetSpec(OPERATOR, installation_scoped=True, cross_organisation_ids=True),
    "/api/console/jobs/{job_id}/trace": GetSpec(OPERATOR, installation_scoped=True, cross_organisation_ids=True),
    "/api/console/overview": GetSpec(OPERATOR, installation_scoped=True, cross_organisation_ids=True),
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
    "/api/email/microsoft/callback": GetSpec(COORD, params={"state": "invalid-state"}, allowed_status=422, denied_status=403),
    "/api/email/settings": GetSpec(ADMIN),
    "/api/event-types": GetSpec(ALL),
    "/api/events": GetSpec(ALL, params={"once": "true"}),
    "/api/events/definitions/{event_id}": GetSpec(COORD, object_scoped=True),
    "/api/events/occurrences": GetSpec(ALL, params={"starts_on": START, "ends_on": END}),
    "/api/events/{event_id}/draft.eml": GetSpec(COORD, object_scoped=True),
    "/api/events/{event_id}/email-preview": GetSpec(COORD, object_scoped=True),
    "/api/events/{occurrence_id}/receipts": GetSpec(COORD, object_scoped=True),
    "/api/exceptions/{exception_id}/approval": GetSpec(roles("coordinator", "approver", "auditor"), object_scoped=True),
    "/api/fairness/distribution": GetSpec(TEAM | {"staff"}),
    "/api/fairness/exposure": GetSpec(TEAM | {"staff"}),
    "/api/fairness/goals": GetSpec(TEAM | {"staff"}),
    "/api/fairness/sessions": GetSpec(TEAM | {"staff"}, object_scoped=True),
    "/api/feedback": GetSpec(ALL),
    "/api/feedback/{report_id}": GetSpec(FEEDBACK_READERS, denied_status=404, object_scoped=True),
    "/api/feedback/{report_id}/screenshot": GetSpec(FEEDBACK_READERS, denied_status=404, object_scoped=True),
    "/api/home": GetSpec(ALL),
    "/api/home/expiring-credentials": GetSpec(roles("admin", "credentialer")),
    "/api/home/rotas": GetSpec(TEAM, params=PERIOD),
    "/api/imports": GetSpec(COORD),
    "/api/imports/{batch_id}": GetSpec(COORD, path_id_map={"batch_id": "import_batch_id"}, object_scoped=True),
    "/api/integrations/github": GetSpec(OPERATOR),
    "/api/jobs": GetSpec(roles("coordinator", "operator", "approver")),
    "/api/jobs/{job_id}": GetSpec(COORD, object_scoped=True),
    "/api/jobs/{job_id}/evidence": GetSpec(COORD, object_scoped=True),
    "/api/jobs/{job_id}/input-changes": GetSpec(COORD, object_scoped=True),
    "/api/jobs/{job_id}/reconciliation": GetSpec(COORD, object_scoped=True),
    "/api/jobs/{job_id}/status": GetSpec(COORD, object_scoped=True),
    "/api/leave-balance-settings": GetSpec(ADMIN),
    "/api/leave-types": GetSpec(ALL),
    "/api/me": GetSpec(ALL),
    "/api/me/notification-preferences": GetSpec(ALL),
    "/api/me/notification-preferences/history": GetSpec(ALL),
    "/api/me/profile": GetSpec(frozenset({"staff"}), denied_codes={"admin": "PERSON_REQUIRED"}),
    "/api/me/push": GetSpec(ALL),
    "/api/my-leave-balances": GetSpec(ALL),
    "/api/notifications": GetSpec(ALL),
    "/api/notifications/{notification_id}/destination": GetSpec(frozenset({"staff"}), denied_status=404, object_scoped=True),
    "/api/openapi.json": GetSpec(ALL, installation_scoped=True),
    "/api/operations": GetSpec(OPERATOR | AUDITOR),
    "/api/operator/pwa": GetSpec(OPERATOR, installation_scoped=True),
    "/api/operator/pwa/history": GetSpec(OPERATOR, installation_scoped=True),
    "/api/organisation/feature-flags": GetSpec(ADMIN | {"installation_admin"}),
    "/api/people-picker": GetSpec(ADMIN),
    "/api/people/summary": GetSpec(roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/people/{person_id}/accounts": GetSpec(roles("admin", "staff", "programme_lead"), object_scoped=True),
    "/api/people/{person_id}/agent-grants": GetSpec(roles("admin", "staff", "programme_lead"), object_scoped=True),
    "/api/people/{person_id}/auth-activity": GetSpec(roles("admin", "staff", "programme_lead"), object_scoped=True),
    "/api/people/{person_id}/availability": GetSpec(TEAM_STAFF, params=PERIOD, object_scoped=True),
    "/api/people/{person_id}/card": GetSpec(ALL, object_scoped=True),
    "/api/people/{person_id}/contacts/history": GetSpec(roles("admin", "coordinator", "staff", "programme_lead"), object_scoped=True),
    "/api/people/{person_id}/fairness": GetSpec(TEAM | {"staff"}, object_scoped=True),
    "/api/people/{person_id}/rotations": GetSpec(TEAM | {"staff", "credentialer"}, params=PERIOD, foreign=(403, "FORBIDDEN"), object_scoped=True),
    "/api/people/{person_id}/scheduling-facts": GetSpec(TEAM | {"staff"}, object_scoped=True),
    "/api/people/{person_id}/score": GetSpec(TEAM | {"staff"}, object_scoped=True),
    "/api/people/{person_id}/sessions": GetSpec(roles("admin", "staff", "programme_lead"), object_scoped=True),
    "/api/people/{person_id}/timeline": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/people/{person_id}/trainee-notes": GetSpec(ADMIN, object_scoped=True),
    "/api/people/{person_id}/workload": GetSpec(TEAM | {"staff"}, object_scoped=True),
    "/api/planner/generation-sequences/{sequence_id}": GetSpec(COORD, object_scoped=True),
    "/api/planner/views": GetSpec(ALL),
    "/api/planning-groups": GetSpec(TEAM),
    "/api/planning-settings": GetSpec(TEAM),
    "/api/policies": GetSpec(RULE_READ),
    "/api/policies/applies": GetSpec(RULE_READ, object_scoped=True),
    "/api/policies/capabilities": GetSpec(RULE_READ),
    "/api/policies/groups": GetSpec(COORD_APPROVER),
    "/api/policies/reach": GetSpec(RULE_READ),
    "/api/policies/{policy_id}/impact": GetSpec(COORD_APPROVER, object_scoped=True),
    "/api/policies/{policy_id}/restoration": GetSpec(APPROVER, path_id_map={"policy_id": "retired_policy_id"}, object_scoped=True),
    "/api/policies/{policy_id}/retirement": GetSpec(APPROVER, object_scoped=True),
    "/api/policies/{policy_id}/review": GetSpec(COORD_APPROVER, object_scoped=True),
    "/api/programme-calendar-entries/{entry_id}/protections": GetSpec(roles("admin", "coordinator", "approver", "auditor"), object_scoped=True),
    "/api/publications": GetSpec(PUB_ALL),
    "/api/publications/{publication_id}": GetSpec(PUB_ALL, object_scoped=True),
    "/api/publications/{publication_id}/changes": GetSpec(PUB_TEAM, object_scoped=True),
    "/api/publications/{publication_id}/coverage": GetSpec(PUB_ALL, object_scoped=True),
    "/api/publications/{publication_id}/pending-changes": GetSpec(TEAM, object_scoped=True),
    "/api/pulse": GetSpec(ALL),
    "/api/reference-imports": GetSpec(COORD),
    "/api/reports/{publication_id}": GetSpec(PUB_ALL, object_scoped=True),
    "/api/requests": GetSpec(roles("admin", "coordinator", "approver", "programme_lead", "staff")),
    "/api/requests/all": GetSpec(
        TEAM_STAFF,
        role_statuses={"auditor": 404, "programme_lead": 404},
        object_scoped=True,
    ),
    "/api/requests/overtime-eligibility": GetSpec(roles("staff", "coordinator"), params={"starts_on": START, "ends_on": END}, object_scoped=True),
    "/api/requests/{request_id}/absence-replacement": GetSpec(COORD),
    "/api/requests/{request_id}/leave-balances": GetSpec(roles("admin", "approver", "staff", "programme_lead"), object_scoped=True),
    "/api/review-delegations": GetSpec(roles("admin", "approver", "programme_lead", "auditor")),
    "/api/review-routes": GetSpec(TEAM),
    "/api/rotation-board": GetSpec(TEAM | {"staff"}, params=PERIOD),
    "/api/rules-explained": GetSpec(RULE_READ),
    "/api/rules/catalogue": GetSpec(RULE_READ),
    "/api/rules/catalogue/conversions": GetSpec(RULE_READ),
    "/api/rules/catalogue/conversions/{conversion_id}": GetSpec(RULE_READ, object_scoped=True),
    "/api/rules/catalogue/migration": GetSpec(roles("admin", "coordinator", "approver", "auditor")),
    "/api/rules/catalogue/{catalogue_id}/detail": GetSpec(RULE_READ),
    "/api/rules/catalogue/{catalogue_id}/history": GetSpec(RULE_READ),
    "/api/rules/duty-staffing-proposals": GetSpec(APPROVER),
    "/api/schedule/days": GetSpec(SCHEDULE, params=PERIOD),
    "/api/schedule/overlaps": GetSpec(roles("coordinator", "approver", "programme_lead", "auditor"), params={"starts_on": START, "ends_on": END}),
    "/api/schedule/sessions": GetSpec(SCHEDULE, params=PERIOD),
    "/api/scheduling-facts/{fact_id}": GetSpec(
        roles("admin", "coordinator", "approver", "auditor", "staff"),
        denied_status=404,
        object_scoped=True,
    ),
    "/api/score-checks": GetSpec(COORD),
    "/api/score-checks/{batch_id}": GetSpec(COORD, path_id_map={"batch_id": "score_import_id"}, object_scoped=True),
    "/api/score-extraction-jobs/{job_id}": GetSpec(COORD | OPERATOR, path_id_map={"job_id": "extraction_job_id"}, object_scoped=True),
    "/api/score-imports/providers": GetSpec(COORD),
    "/api/score-imports/{import_id}": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, object_scoped=True),
    "/api/score-imports/{import_id}/check": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, object_scoped=True),
    "/api/score-imports/{import_id}/matches": GetSpec(COORD, path_id_map={"import_id": "score_import_id"}, object_scoped=True),
    "/api/score-settings": GetSpec(TEAM),
    "/api/search/references": GetSpec(roles("admin", "coordinator", "approver", "credentialer", "auditor", "programme_lead")),
    "/api/self-approval": GetSpec(roles("admin", "approver", "programme_lead", "auditor")),
    "/api/series/{series_id}/preview": GetSpec(roles("admin", "coordinator", "approver"), object_scoped=True),
    "/api/staff-imports": GetSpec(STAFF_IMP),
    "/api/staff-imports/template.csv": GetSpec(STAFF_IMP),
    "/api/staff-imports/{batch_id}": GetSpec(STAFF_IMP, path_id_map={"batch_id": "staff_import_batch_id"}, object_scoped=True),
    "/api/swaps": GetSpec(SWAP_ROLES),
    "/api/swaps/options": GetSpec(frozenset({"staff"}), denied_codes={"admin": "STAFF_BINDING_REQUIRED"}),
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
    "/api/workspaces/{workspace_id}/baseline/dependencies": GetSpec(TEAM, params={"limit": "500"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/baseline/refresh-preview": GetSpec(COORD, path_id_map={"workspace_id": "other_workspace_id"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/closure-proposal": GetSpec(COORD, path_id_map={"workspace_id": "other_workspace_id"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/compare": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/fix-list": GetSpec(TEAM, object_scoped=True),
    "/api/workspaces/{workspace_id}/inputs": GetSpec(COORD, object_scoped=True),
    "/api/workspaces/{workspace_id}/parts": GetSpec(TEAM, params={**PERIOD, "part": "shifts"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/publication-audience": GetSpec(COORD_APPROVER, path_id_map={"workspace_id": "approved_workspace_id"}, object_scoped=True),
    "/api/workspaces/{workspace_id}/quotas": GetSpec(PLAN_READ, object_scoped=True),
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

    # Every route whose rightful role does not get 200 must be explicitly justified in UNEXERCISED_GET_ROUTES.
    non_200 = {p for p, spec in GET_EXPECTATIONS.items() if spec.allowed_status != 200 or not spec.allowed}
    unexplained = sorted(non_200 - set(UNEXERCISED_GET_ROUTES))
    stale_unexercised = sorted(set(UNEXERCISED_GET_ROUTES) - non_200)
    assert not unexplained, f"GET routes not returning 200 must be listed in UNEXERCISED_GET_ROUTES: {unexplained}"
    assert not stale_unexercised, f"Stale UNEXERCISED_GET_ROUTES entries that now return 200: {stale_unexercised}"


def test_private_and_tenant_markers_have_positive_controls(tenants):
    """Prove every canary marker actually appears in an authorised response so its absence elsewhere is meaningful."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    checks = [
        ("coordinator", f"/api/requests/all?id={world.ids['local_leave_id']}", LOCAL_LEAVE_REASON),
        ("coordinator", f"/api/requests/all?id={world.ids['peer_leave_id']}", PEER_LEAVE_REASON),
        (world.sibling_coordinator, f"/api/requests/all?id={world.sibling_ids['leave_id']}", SIBLING_LEAVE_REASON),
        (world.org2_coordinator, f"/api/requests/all?id={world.org2_ids['leave_id']}", ORG2_LEAVE_REASON),
        ("coordinator", "/api/wishes", COMPETING_WISH_REASON),
        ("admin", "/api/directory", PEER_PRIVATE_CONTACT),
        (world.org2_admin, "/api/directory", ORG2_CONTACT),
        (world.sibling_coordinator, "/api/content", SIBLING_NOTICE_TEXT),
        (world.org2_coordinator, "/api/content", ORG2_NOTICE_TEXT),
        # The record ids the sweep looks for, each where its own department lists it.
        (world.org2_admin, "/api/me", world.org2_ids["organisation_id"]),
        (world.org2_admin, "/api/me", world.org2_ids["department_id"]),
        (world.org2_coordinator, "/api/workspaces", world.org2_ids["workspace_id"]),
        (world.org2_admin, "/api/directory", world.org2_ids["person_id"]),
        (world.sibling_coordinator, "/api/workspaces", world.sibling_ids["workspace_id"]),
        ("admin", "/api/me", h.seed["organisation_id"]),
        ("admin", "/api/me", h.seed["department_id"]),
        ("coordinator", "/api/workspaces", world.ids["workspace_id"]),
        ("coordinator", "/api/publications", world.ids["publication_id"]),
        ("coordinator", "/api/jobs", world.ids["job_id"]),
    ]
    # The names that no refusal of the command and write route sweeps may carry.
    with transaction(owner) as db:
        checks += [("coordinator", "/api/directory", name) for name in db.scalars(
            select(m.Person.display_name).where(m.Person.id.in_(h.seed["people"])))]
    for role, path, marker in checks:
        resp = h.client(role).get(path)
        assert resp.status_code == 200, (role, path, resp.status_code)
        assert marker in text_body(resp), f"Positive control failed: {marker!r} absent for {role} on {path}"


def test_baseline_evidence_names_rows_without_their_content(tenants):
    """The evidence behind a draft lists which rows it used. No role finds a value of one there, whatever it may read
    elsewhere, nor any row of leave, requests, wishes or contacts."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)
    path = f"/api/workspaces/{world.ids['workspace_id']}/baseline"
    with transaction(owner) as db:
        private = {row for model in (m.Availability, m.RequestRecord, m.StaffWish, m.WishOverride, m.PersonContact)
                   for row in db.scalars(select(model.id))}
        names = set(db.scalars(select(m.Person.display_name)))
    assert private and names
    for role in sorted(TEAM):
        client = h.client(role)
        pages = [client.get(f"{path}/dependencies", params={"limit": 500})]
        while pages[-1].json()["has_more"]:
            pages.append(client.get(f"{path}/dependencies", params={"limit": 500, "offset": 500 * len(pages)}))
        items = [item for page in pages for item in page.json()["items"]]
        assert len(items) == pages[0].json()["total"] > 0
        for item in items:
            assert set(item) == {"id", "source_family", "source", "row_id", "row_revision", "mode",
                                 "field_scope", "definition_history_id", "metadata"} and set(item["metadata"]) == {"entity_kind"}
        assert not {item["row_id"] for item in items} & private, role
        for response in (*pages, client.get(path)):
            assert response.status_code == 200, (role, response.text)
            for value in (LOCAL_LEAVE_REASON, PEER_LEAVE_REASON, PEER_PRIVATE_CONTACT, COMPETING_WISH_REASON, *names):
                assert value not in response.text, (role, value)


@pytest.mark.parametrize("group", range(NUM_GET_GROUPS))
@pytest.mark.timeout(180)
def test_every_get_route_enforces_roles_privacy_and_tenant_boundaries(tenants, group, tmp_path, monkeypatch):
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
    slice_gets = [p for i, p in enumerate(enumerated_gets) if i % NUM_GET_GROUPS == group]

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

    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    raw_neighbours = {(scope, role): h.client(prefix + role) for scope, prefix in (("sibling", "sec_sweep_sibling_"), ("org2", OTHER))
                      for role in s.ROLE_NAMES}

    failures: list[str] = []

    with shared_test_client(h) as (_tc, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        nm_client = wrap(world.nonmember)
        neighbours = {key: wrap(client) for key, client in raw_neighbours.items()}

        for template in slice_gets:
            spec = GET_EXPECTATIONS[template]
            path = _resolve_path(template, world, spec)
            named = {world.org2_ids["organisation_id"], world.org2_ids["department_id"], h.seed["organisation_id"],
                     h.seed["department_id"], world.ids["job_id"]} if spec.cross_organisation_ids else set()
            params = {**spec.params, **_dynamic_params(world, template)}

            # 1. Every role in ROLE_NAMES must match its exact pinned status.
            for role in s.ROLE_NAMES:
                resp = role_clients[role].get(path, params=params)
                body = text_body(resp)
                expected = spec.expected_status(role)
                if resp.status_code != expected:
                    failures.append(f"ROLE {role} GET {template}: got {resp.status_code}, expected {expected}")
                elif expected == 403 and resp.json()["error"]["code"] != spec.denied_codes.get(role, "FORBIDDEN"):
                    failures.append(f"ROLE {role} GET {template}: refused with {resp.json()['error']['code']}")

                for marker in (*org2_markers, *sibling_markers):
                    if marker in body and not (role in spec.allowed and marker in named):
                        failures.append(f"TENANT_LEAK {role} GET {template}: leaked {marker}")

                for marker, readers in MARKER_READERS.items():
                    if marker in body and role not in readers:
                        failures.append(f"PRIVACY_LEAK {role} GET {template}: leaked {marker}")

            # 2. Non-member (revoked binding) must be refused with 403 FORBIDDEN.
            nm_resp = nm_client.get(path, params=params)
            nm_body = text_body(nm_resp)
            if nm_resp.status_code != 403 or nm_resp.json()["error"]["code"] != "FORBIDDEN":
                failures.append(f"NONMEMBER GET {template}: got {nm_resp.status_code}")
            for marker in (*local_private_markers, *org2_markers, *sibling_markers):
                if marker in nm_body:
                    failures.append(f"NONMEMBER_LEAK GET {template}: leaked {marker}")

            # 3. The neighbours, each with a role this route admits: only the record's scope can refuse them.
            role = next(role for role in ("coordinator", "admin", *s.ROLE_NAMES) if spec.expected_status(role) == 200 or not spec.exercised)
            for scope, foreign in (("sibling", org2_markers), ("org2", (*sibling_markers, h.seed["department_id"], h.seed["organisation_id"]))):
                resp = neighbours[scope, role].get(path, params=params)
                body = text_body(resp)
                if spec.object_scoped:
                    code = resp.json()["error"]["code"] if resp.status_code >= 400 else None
                    if (resp.status_code, code) != spec.foreign:
                        failures.append(f"{scope} OBJ GET {template} as {role}: got {resp.status_code} {code}")
                elif resp.status_code != 200 and spec.exercised:
                    failures.append(f"{scope} GET {template} as {role}: got {resp.status_code} {body[:120]}")
                for marker in (*local_private_markers, *local_object_markers, *foreign):
                    if marker in body and marker not in named:
                        failures.append(f"{scope} LEAK GET {template}: leaked {marker}")

    assert not failures, "\n".join(failures)

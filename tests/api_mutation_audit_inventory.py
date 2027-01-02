"""The deliberate audit-coverage inventory for mutation-capable API boundaries.

This is a small, reviewable source of truth for Track 5.  ``common_writer`` means the
route enters the serialized writer used by audited services.  ``command_receipt``
means the route delegates to the command bus, whose receipt is the audit boundary.
``non_business`` is reserved for protocol/session state, previews, validation,
operational telemetry, and external connection work that is not tenant business data.
Every non-business entry has a reason so a new route cannot silently inherit one.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

Coverage = Literal["common_writer", "command_receipt", "non_business"]
RouteKey = tuple[str, str]


@dataclass(frozen=True)
class MutationClassification:
    coverage: Coverage
    reason: str


def _keys(method: str, *paths: str) -> tuple[RouteKey, ...]:
    return tuple((method, path) for path in paths)


# These routes persist tenant or organisation business state through the shared writer.
_COMMON_WRITER = (
    *_keys("POST", "/api/admin/branding/images", "/auth/refresh", "/auth/logout",
           "/api/account-links/{token}", "/api/account/password", "/auth/oidc/department",
           "/auth/oidc/cancel", "/api/score-imports", "/api/score-imports/{import_id}/sources",
           "/api/billing/checkout", "/api/billing/checkout/refresh",
           "/api/billing/notices/{organisation_id}/{token}", "/api/organisation/compliance-floors",
           "/api/organisation/compliance-floors/{floor_id}/activate",
           "/api/organisation/compliance-floors/{floor_id}/retire",
           "/api/organisation/compliance-floors/{floor_id}/restore",
           "/api/organisation/policy-blueprints",
           "/api/organisation/policy-blueprints/{blueprint_id}/publish",
           "/api/organisation/policy-blueprints/{blueprint_id}/archive",
           "/api/organisation/policy-blueprints/{blueprint_id}/adopt",
           "/api/organisation/policy-blueprints/{blueprint_id}/resync",
           "/api/platform/organisations",
           "/api/platform/organisations/{organisation_id}/pause",
           "/api/platform/organisations/{organisation_id}/reactivate",
           "/api/platform/organisations/{organisation_id}/payments",
           "/api/platform/organisations/{organisation_id}/invitation",
           "/api/platform/organisations/{organisation_id}/support",
           "/api/platform/organisations/{organisation_id}/support/{grant_id}/end",
           "/api/platform/organisations/{organisation_id}/support/{grant_id}/open",
           "/api/support-access/leave", "/api/support-access/{grant_id}/{decision}",
           "/api/bulk/jobs/{job_id}/cancel", "/api/capacity-slot-absence-closures",
           "/api/agent-consents/{consent_id}", "/oauth/token",
           "/api/bulk/staged/{staged_id}/reopen"),
    *_keys("PUT", "/api/admin/auth-config", "/api/organisation/feature-flags/{flag_key}",
           "/api/feature-rollouts/{flag_key}", "/api/organisation/policy-blueprints/{blueprint_id}",
           "/api/releases/{version}", "/api/system/monitor-integration"),
    *_keys("PATCH", "/api/capacity-slot-absence-closures/{closure_id}"),
    *_keys("DELETE", "/api/admin/auth-config", "/api/feature-rollouts/{flag_key}",
           "/api/capacity-slot-absence-closures/{closure_id}"),
    *_keys("POST", "/api/admin/auth-config/undo", "/auth/oidc/department"),
    *_keys("GET", "/auth/start", "/auth/callback", "/api/email/microsoft",
           "/api/email/microsoft/callback", "/api/feedback/{report_id}/screenshot",
           "/api/catalogues", "/api/workspaces/{workspace_id}/fix-list/export",
           "/api/reports/{publication_id}", "/calendar/{token}.ics",
           "/api/score-imports/{import_id}/check", "/api/bulk/staged", "/oauth/authorize",
           "/api/agent-consents/{consent_id}"),
)

# These boundaries use execute(), which creates the idempotent command receipt and its audit event.
_COMMAND_RECEIPT = (
    *_keys("POST", "/api/feedback", "/api/catalogue/preview",
           "/api/planner/supervisor-options", "/api/planner/selection-preview",
           "/api/planner/continuation-preview", "/api/workspaces/{workspace_id}/reconcile-closures",
           "/api/commands", "/api/v1/commands", "/api/account-onboarding/apply"),
)

# POST is also used for reads and ephemeral preparation.  The live event stream is a GET
# because it follows SSE conventions, but it acquires, renews, and releases protocol state.
# These routes are explicitly documented because they may update rate limits, caches, or
# protocol state but do not change business data.
_NON_BUSINESS = (
    *_keys("POST", "/auth/identify", "/api/admin/auth-config/test-connection", "/auth/login",
           "/api/ui-preference",
           "/api/time/resolve", "/api/schedule/export", "/api/people/properties",
           "/api/eligibilities/{credential_id}/published-impact", "/api/planner/staffing-suggestions",
           "/api/planner/fill-options", "/api/planner/issues/replace-preview", "/api/planner/why",
           "/api/planner/preview", "/api/workspaces/{workspace_id}/lead-context",
           "/api/workspaces/{workspace_id}/readiness", "/api/workspaces/{workspace_id}/leave-preview",
           "/api/workspaces/{workspace_id}/observations/{observation_id}/evidence",
           "/api/fairness/preview", "/api/policies/check", "/api/timeline/preview",
           "/api/rotation-board/reference-preview", "/api/rules/catalogue/{catalogue_id}/check",
           "/api/rules/catalogue/{catalogue_id}/effect",
           "/api/workspaces/{workspace_id}/adjustment-effect", "/api/policies/{policy_id}/review",
           "/api/policies/{policy_id}/relax", "/api/policies/{policy_id}/promote-adjustment",
           "/api/tags/{tag_id}/preview", "/api/series/preview", "/api/organisation/policy-blueprints/{blueprint_id}/preview-adopt",
           "/api/system/monitor-events", "/api/telemetry/rum", "/api/commands/preview", "/api/account-onboarding/preview",
           "/api/bulk/resolve", "/api/bulk/request-file", "/api/bulk/leave-file", "/api/bulk/leave-file/check", "/api/bulk/leave-file/changes",
           "/api/conditions/resolve-operand", "/api/conditions/resolve-operands",
           "/api/conditions/parse-date", "/api/bulk/rows", "/mcp"),
    *_keys("GET", "/api/events"),
    *_keys("DELETE", "/mcp"),
)

_NON_BUSINESS_REASON = {
    "auth": "Authentication and session protocol state is operational identity data, not tenant business data.",
    "preview": "This is a read, validation, or ephemeral preparation boundary and does not commit a business change.",
    "monitor": "Monitor ingestion stores operational telemetry and has no tenant business mutation or audit subject.",
    "transport": "The agent transport records protocol telemetry and tool-call provenance outside tenant business data.",
}


def _reason(key: RouteKey) -> str:
    _method, path = key
    if path in {"/auth/identify", "/auth/login", "/api/admin/auth-config/test-connection"}:
        return _NON_BUSINESS_REASON["auth"]
    if path == "/api/system/monitor-events":
        return _NON_BUSINESS_REASON["monitor"]
    if path == "/api/telemetry/rum":
        return "Browser telemetry only updates rate limits and logs measurements for the caller's organisation."
    if path == "/api/events":
        return ("The SSE stream acquires, renews, and releases per-identity protocol "
                "leases; it does not mutate tenant business data.")
    if path == "/mcp":
        return _NON_BUSINESS_REASON["transport"]
    if path == "/api/ui-preference":
        return (
            "The preference stores the browser's selected shell for this identity; "
            "it does not change tenant business data or operational records."
        )
    return _NON_BUSINESS_REASON["preview"]


ROUTE_CLASSIFICATIONS: dict[RouteKey, MutationClassification] = {
    **{key: MutationClassification("common_writer", "The endpoint enters the shared audited writer.")
       for key in _COMMON_WRITER},
    **{key: MutationClassification("command_receipt", "The endpoint delegates to execute(), which stores the command receipt and audit event.")
       for key in _COMMAND_RECEIPT},
    **{key: MutationClassification("non_business", _reason(key)) for key in _NON_BUSINESS},
}

# Findings are grouped by the affected boundary so a future route in one of the
# reviewed surfaces is visible in the same diff as its coverage classification.
SURFACE_ROUTES: dict[str, frozenset[RouteKey]] = {
    "auth_oidc": frozenset((*_keys("POST", "/auth/login", "/auth/refresh", "/auth/logout",
                               "/auth/oidc/department", "/auth/oidc/cancel",
                               "/api/admin/auth-config/undo"),
                            *_keys("PUT", "/api/admin/auth-config"),
                            *_keys("DELETE", "/api/admin/auth-config"),
                            *_keys("GET", "/auth/start", "/auth/callback"))),
    "oauth_api_key": frozenset((*_keys("GET", "/oauth/authorize", "/api/agent-consents/{consent_id}"),
                                 *_keys("POST", "/oauth/token", "/api/agent-consents/{consent_id}", "/api/commands"))),
    "billing_webhook": frozenset(_keys("POST", "/api/billing/checkout", "/api/billing/checkout/refresh",
                                        "/api/billing/notices/{organisation_id}/{token}")),
    "mailbox_integration": frozenset(_keys("GET", "/api/email/microsoft", "/api/email/microsoft/callback")),
    "onboarding_import": frozenset((*_keys("POST", "/api/account-onboarding/preview", "/api/account-onboarding/apply",
                                            "/api/score-imports", "/api/score-imports/{import_id}/sources"),
                                    *_keys("GET", "/api/score-imports/{import_id}/check"))),
    "monitor_ingestion": frozenset((*_keys("PUT", "/api/system/monitor-integration"),
                                    *_keys("POST", "/api/system/monitor-events"))),
}


def route_key(method: str, path: str) -> RouteKey:
    return method.upper(), path


def assert_inventory(route_keys: set[RouteKey], classifications: dict[RouteKey, MutationClassification] | None = None) -> None:
    """Fail closed when a mutation route is added or an old classification goes stale."""
    current = ROUTE_CLASSIFICATIONS if classifications is None else classifications
    missing = sorted(route_keys - set(current))
    stale = sorted(set(current) - route_keys)
    assert not missing, f"Unaudited mutation route(s) missing classification: {missing}"
    assert not stale, f"Stale mutation classification(s): {stale}"
    for key in sorted(route_keys):
        entry = current[key]
        assert entry.coverage in {"common_writer", "command_receipt", "non_business"}
        assert entry.reason and len(entry.reason) >= 20

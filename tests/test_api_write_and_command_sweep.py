"""Write-route and command-kind security sweep: pinned role tables, every disallowed role, CSRF, and valid cross-org write probes.

Refs #109. Enumerates every non-GET HTTP route from the running FastAPI app and every command
kind from apps/api/commands.py. Role expectations are pinned independently from ROLE_NAMES
and cross-checked against command_roles() to prevent circular drift.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import uuid

import pytest
from sqlalchemy import delete

from apps.api import commands as api_commands, models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_security_support import (
    END,
    START,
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
APPROVER = _roles("approver")
CRED = _roles("credentialer")
OPERATOR = frozenset({"operator"})
INST_ADMIN = _roles(*s.PERMISSIONS["access.installation_admin"])
TEAM = _roles(*s.TEAM_READER_ROLES)
RULE_READ = _roles(*s.PERMISSIONS["rules.read"])
CAT_READ = _roles(*s.PERMISSIONS["catalogue.read"])
BRAND_CFG = _roles(*s.PERMISSIONS["branding.configure"])

# Reviewed, independently pinned command-kind -> effective allowed roles table built from ROLE_NAMES.
# Never derived at test time from command_roles(); test_command_roles_matches_pinned_expectations
# fails with a clear diff if any command's authority is widened, narrowed, added, or removed.
COMMAND_ROLE_EXPECTATIONS: dict[str, frozenset[str]] = {
    **dict.fromkeys((
        "availability.undo_update", "availability.update", "availability_pattern.decide",
        "availability_pattern.undo", "calendar.protection.propose", "closure.create",
        "department_content.remind", "draft.move", "draft.swap", "email.microsoft.connect",
        "email.microsoft.disconnect", "event.occurrence.update", "exception.create",
        "exception.create_many", "generation.apply", "generation.sequence.start",
        "import.apply", "import.preview", "import.reference_preview", "import.refresh",
        "issues.resolve", "job.add_time", "job.attach", "job.continue", "job.create",
        "job.dismiss", "job.release", "job.stop_keep_best", "membership.bulk_create",
        "membership.create", "membership.end", "membership.restore", "membership.undo_create",
        "membership.update_dates", "membership.withdraw", "person.overtime.propose",
        "person.workload.propose", "policy.create", "policy.group", "publication.change",
        "publication.change.undo", "publication.changes.prepare", "publication.changes.submit",
        "publication.changes.withdraw", "request.link_rota", "rule.acknowledge",
        "rule.migrate_to_catalogue", "rule.propose",
        "rule.unacknowledge", "score_check.add_missing", "score_check.upload",
        "score_check.auto", "score_check.benchmark", "score_check.check", "score_check.decide",
        "score_check.save", "score_check.undo", "score_check.update",
        "score_import.add_files", "score_import.check", "score_import.decide", "score_import.discard",
        "score_import.profile", "score_import.remove_source", "score_import.restore",
        "score_import.restore_source", "score_import.save", "score_import.time",
        "score_import.update_source", "score_import.upload", "series.expand", "series.reconcile",
        "shift.action", "shift.copy", "shift.create", "shift.undo_batch", "shift.update",
        "swap.prepare", "tag.members", "workspace.archive", "workspace.archive_due",
        "workspace.baseline.capture", "workspace.baseline.refresh.apply",
        "workspace.baseline.refresh.preview", "workspace.input.preview", "workspace.context",
        "workspace.create", "workspace.delete_draft", "workspace.designate",
        "workspace.input.keep", "workspace.input.use_all_defaults", "workspace.input.use_default",
        "workspace.merge.apply", "workspace.merge.preview", "workspace.reconcile_closures",
        "workspace.redo", "workspace.resolve_overlap", "workspace.restore",
        "workspace.rule_adjust", "workspace.share", "workspace.submit",
        "workspace.target_override", "workspace.undo", "workspace.validate",
    ), COORD),
    **dict.fromkeys((
        "absence_report.settings", "account.end_sessions", "account.invite", "account.resend",
        "account.reset_link", "account.revoke_invite", "account.test_classification",
        "catalogue.bulk_update", "catalogue.create", "catalogue.undo_create", "catalogue.update",
        "date_set.adjust", "date_set.copy_next_year", "date_set.delete", "date_set.entry.create",
        "date_set.entry.delete", "date_set.entry.update", "date_set.import",
        "department.bulk_settings", "department.display", "department.display.restore",
        "department.leave_balance_settings", "department.sessions", "department.settings",
        "email.settings", "event_types.import_defaults", "identity.bind", "identity.disable",
        "identity.enable", "identity.link_person", "notification.policy.undo",
        "notification.policy.update", "person.anonymise", "planning.settings",
        "planning.settings.rollback", "planning_group.create", "planning_group.rollback",
        "planning_group.update", "review_route.create", "review_route.update",
        "score.settings", "score.settings.rollback", "self_approval.grant",
        "self_approval.restore", "self_approval.revoke", "series.occurrence.cancel",
    ), ADMIN),
    **dict.fromkeys((
        "account.end_other_sessions", "agent_grant.revoke", "bulk.apply", "bulk.staged.drop",
        "calendar_feed.create", "calendar_feed.revoke", "calendar_feed.settings",
        "department_content.seen", "event.rsvp", "feedback.create", "notification.ack",
        "notification.ack_all", "notification.acknowledge", "notification.preferences.undo",
        "notification.preferences.update", "notification.unack", "person.contact.set",
        "push.rotate", "push.subscribe", "push.test", "push.unsubscribe", "request.undo",
        "session.revoke", "table_view.create", "table_view.delete", "table_view.set_default",
        "table_view.update",
    ), ALL),
    **dict.fromkeys((
        "calendar.protection.decline", "calendar.protection.restore_proposal",
        "calendar.protection.undo", "exception.end", "exception.undo", "person.overtime.decline",
        "person.overtime.restore_proposal", "person.overtime.undo", "person.workload.decline",
        "person.workload.restore_proposal", "person.workload.undo", "policy.decline",
        "policy.restore_proposal", "rule.catalogue.check", "rule.catalogue.decline",
        "swap.reject", "workspace.publish",
    ), _roles("coordinator", "approver")),
    **dict.fromkeys((
        "calendar.protection.activate", "calendar.protection.retire", "exception.approve",
        "person.overtime.activate", "person.overtime.retire", "person.workload.activate",
        "person.workload.retire", "policy.activate", "policy.activate_many", "policy.restore",
        "policy.retire", "policy.withdraw_approval", "review_route.activate",
        "review_route.retire", "rule.catalogue.activate", "rule.catalogue.retire", "rule.catalogue.undo",
    ), APPROVER),
    **dict.fromkeys((
        "ai_provider.delete", "ai_provider.enabled", "ai_provider.key", "ai_provider.restore",
        "ai_provider.save", "ai_provider.test", "department.create", "feedback.export_github",
        "feedback.undo", "feedback.update", "integration.github.connect",
        "integration.github.disconnect", "integration.github.test", "outbox.retry",
        "pwa.provider.resume", "pwa.system.update",
    ), OPERATOR),
    **dict.fromkeys((
        "eligibility.bulk_create", "eligibility.create", "eligibility.end", "eligibility.extend",
        "eligibility.programme", "eligibility.restore", "eligibility.undo_create",
        "eligibility.update_dates", "eligibility.withdraw", "grant.bulk_create", "grant.create",
        "grant.restore", "grant.revoke", "grant.undo_create", "grant.update_dates",
    ), CRED),
    **dict.fromkeys((
        "availability.record", "availability.restore", "availability.retract",
        "availability.undo_create", "programme_membership.restore",
        "programme_membership.withdraw", "rotation.copy", "rotation.import_reference",
        "rotation.plan", "rotation.remove", "rotation.restore", "rotation.undo_plan",
    ), _roles("coordinator", "programme_lead")),
    **dict.fromkeys((
        "availability_pattern.end", "availability_pattern.propose",
        "availability_pattern.restore", "request.create", "request.edit", "request.undo_edit",
        "wish.create", "wish.override", "wish.restore", "wish.update", "wish.withdraw",
    ), _roles("staff", "coordinator")),
    **dict.fromkeys((
        "swap.accept", "swap.confirm", "swap.counteroffer", "swap.offer", "swap.withdraw",
    ), _roles("staff")),
    **dict.fromkeys((
        "trainee_note.create", "trainee_note.delete", "trainee_note.restore", "trainee_note.update",
    ), _roles("programme_lead")),
    **dict.fromkeys((
        "review_delegation.create", "review_delegation.restore", "review_delegation.revoke",
        "workspace.approve",
    ), _roles("approver", "programme_lead")),
    **dict.fromkeys(("role.grant", "role.restore", "role.revoke"), _roles("admin", "operator", s.INSTALLATION_ADMIN_ROLE)),
    **dict.fromkeys(("planner_view.create", "planner_view.delete", "planner_view.update"), TEAM),
    **dict.fromkeys(("request.decide", "request.decide_many", "workspace.reopen"), _roles("coordinator", "approver", "programme_lead")),
    **dict.fromkeys(("staff_import.apply", "staff_import.preview", "staff_import.undo"), _roles("coordinator", "credentialer")),
    **dict.fromkeys(("rotation.request_change", "rotation.swap", "timeline.rotation"), _roles("staff", "coordinator", "programme_lead")),
    **dict.fromkeys(("branding.undo", "branding.update"), BRAND_CFG),
    "job.cancel": _roles("coordinator", "operator"),
    "bulk.stage": _roles("coordinator", "approver", "credentialer", "programme_lead", "operator"),
    "swap.undo": _roles("staff", "coordinator", "approver"),
}

NUM_COMMAND_SHARDS = 4


@dataclass(frozen=True)
class WriteRouteSpec:
    allowed: frozenset[str]
    csrf: bool = True
    mutates: bool = False
    path_id_map: dict[str, str] = field(default_factory=dict)
    stale_revision_supported: bool = False
    multipart: bool = False


# Explicit expectation for EVERY authenticated non-GET route in apps/api/main.py.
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
    ("PUT", "/api/organisation/feature-flags/{flag_key}"): WriteRouteSpec(INST_ADMIN, csrf=True, mutates=True),
    ("PUT", "/api/system/monitor-integration"): WriteRouteSpec(OPERATOR, csrf=True, mutates=True),
    ("POST", "/api/tags/{tag_id}/preview"): WriteRouteSpec(COORD, csrf=False, mutates=False),
    ("POST", "/api/time/resolve"): WriteRouteSpec(_roles("admin", "coordinator", "approver"), csrf=True, mutates=False),
    ("POST", "/api/timeline/preview"): WriteRouteSpec(TEAM | {"staff"}, csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/adjustment-effect"): WriteRouteSpec(TEAM, csrf=True, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/lead-context"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/observations/{observation_id}/evidence"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/readiness"): WriteRouteSpec(TEAM, csrf=False, mutates=False),
    ("POST", "/api/workspaces/{workspace_id}/reconcile-closures"): WriteRouteSpec(COORD, csrf=True, mutates=True, stale_revision_supported=True, path_id_map={"workspace_id": "other_workspace_id"}),
}

# Object-scoped non-GET routes whose valid cross-org probe cannot be constructed without feature flags or multipart files.
UNEXERCISED_OBJECT_WRITE_ROUTES: dict[tuple[str, str], str] = {
    ("POST", "/api/score-imports/{import_id}/sources"): "score_check_enabled is False in default settings and requires multipart upload",
    ("POST", "/api/workspaces/{workspace_id}/observations/{observation_id}/evidence"): "Requires a solver-generated observation ID from a completed validation/generation run",
    ("POST", "/api/policies/{policy_id}/promote-adjustment"): "Requires a workspace rule adjustment matching the policy",
    ("POST", "/api/policies/{policy_id}/relax"): "Requires a bound catalogue rule line ID matching the policy",
    ("POST", "/api/workspaces/{workspace_id}/adjustment-effect"): "Requires an active workspace rule adjustment payload matching a live policy",
}


def _resolve_path(template: str, world, spec: WriteRouteSpec) -> str:
    values = dict(world.ids)
    for param, key in spec.path_id_map.items():
        values[param] = world.ids[key]
    return template.format_map(values)


def test_command_roles_matches_pinned_expectations():
    """Fail with a clear diff if any command kind's allowed roles drift from the reviewed pinned table."""
    enumerated = enumerate_command_kinds()
    missing = sorted(enumerated - set(COMMAND_ROLE_EXPECTATIONS))
    stale = sorted(set(COMMAND_ROLE_EXPECTATIONS) - enumerated)
    assert not missing, f"Unclassified command kind(s) missing from COMMAND_ROLE_EXPECTATIONS: {missing}"
    assert not stale, f"Stale COMMAND_ROLE_EXPECTATIONS entries no longer in commands.py: {stale}"

    diffs: list[str] = []
    for kind in sorted(enumerated):
        raw = set(api_commands.command_roles(s.Command(kind=kind, payload={})))
        if raw - s.EXPLICIT_ROLES:
            raw.add("admin")
        expected = COMMAND_ROLE_EXPECTATIONS[kind]
        if frozenset(raw) != expected:
            diffs.append(f"{kind}: server={sorted(raw)} != pinned={sorted(expected)}")
    assert not diffs, "Command role authority drifted from pinned table:\n" + "\n".join(diffs)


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
def test_every_write_route_refuses_missing_csrf_every_disallowed_role_and_invalid_body(tenants):
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    origin = {"origin": h.settings.public_origin}
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}

    before_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    before_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

    failures: list[str] = []

    with shared_test_client(h) as (_tc, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        nm_client = wrap(world.nonmember)

        for (method, template), spec in sorted(WRITE_ROUTE_EXPECTATIONS.items()):
            path = _resolve_path(template, world, spec)
            if method == "HEAD":
                no_csrf = role_clients["staff"].head(path, headers={"x-csrf-token": ""})
                if no_csrf.status_code != 403:
                    failures.append(f"HEAD {template} missing CSRF: got {no_csrf.status_code}, expected 403")
                continue

            if template in {"/auth/logout", "/auth/refresh", "/api/account/password"}:
                no_csrf = role_clients["staff"].request(method, path, headers={**origin, "x-csrf-token": ""}, json={})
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

            # 1. Missing CSRF on every CSRF-protected route.
            if spec.csrf and not spec.multipart:
                no_csrf = allowed_client.request(
                    method, path,
                    headers={**origin, "x-csrf-token": "", "idempotency-key": str(uuid.uuid4())},
                    json={"expected_revision": 999999} if spec.stale_revision_supported else {},
                )
                if no_csrf.status_code not in {403, 422}:
                    failures.append(f"NO_CSRF {method} {template}: got {no_csrf.status_code}, expected 403/422")
                elif no_csrf.status_code == 403 and no_csrf.json()["error"]["code"] != "CSRF_FAILED":
                    failures.append(f"NO_CSRF_CODE {method} {template}: {no_csrf.json()['error']['code']}")

            # 2. EVERY disallowed role in ROLE_NAMES (and nonmember when ALL roles are allowed).
            disallowed = [r for r in s.ROLE_NAMES if r not in spec.allowed]
            for wrong_role in disallowed:
                wc = role_clients[wrong_role]
                resp = wc.request(
                    method, path,
                    headers={**origin, "x-csrf-token": wc.cookies["rota_csrf"], "idempotency-key": str(uuid.uuid4())},
                    json={},
                )
                if resp.status_code not in {403, 404, 422}:
                    failures.append(f"WRONG_ROLE {wrong_role} {method} {template}: got {resp.status_code}, expected 403/404/422")
            if not disallowed:
                resp = nm_client.request(
                    method, path,
                    headers={**origin, "x-csrf-token": nm_client.cookies["rota_csrf"], "idempotency-key": str(uuid.uuid4())},
                    json={},
                )
                if resp.status_code not in {403, 422}:
                    failures.append(f"NONMEMBER {method} {template}: got {resp.status_code}, expected 403/422")

            # 3. Invalid body -> refused with 4xx (never 5xx).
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
    assert not ({k for k in after_local if after_local[k] != before_local.get(k)} - {"audit_events", "sessions"})
    assert org_data_digest(owner, other["organisation_id"], [other["department_id"]]) == before_org2


@pytest.mark.timeout(180)
def test_valid_object_write_routes_refuse_wrong_org_and_sibling_before_succeeding_for_owner(tenants):
    """Send VALID requests to object-scoped non-GET routes: prove org2 and sibling get 403/404, then rightful actor gets 200."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    proposed_pol = h.command("coordinator", "policy.create", {
        "name": "Synthetic proposed policy for review",
        "owner": "Synthetic owner",
        "source": "Synthetic source",
        "starts_on": "2020-01-01",
        "definition": {"rule": {"kind": "minimum_cover", "minimum": 1}, "scope": {}, "severity": "mandatory", "exception_allowed": False},
    })["record"]
    ws_fp = h.snapshot({"id": world.ids["workspace_id"]})["fingerprint"]

    # (method, route_template, rightful_role, path_id_overrides, query_params, json_body, expected_cross_codes)
    valid_write_cases = [
        (
            "POST", "/api/workspaces/{workspace_id}/reconcile-closures", "coordinator",
            {"workspace_id": world.ids["other_workspace_id"]}, {"expected_revision": 1}, None, {403, 404},
        ),
        (
            "POST", "/api/workspaces/{workspace_id}/lead-context", "coordinator",
            {"workspace_id": world.ids["workspace_id"]}, {},
            {"shift": {
                "assignment_type_id": world.ids["assignment_type_id"],
                "location_id": world.ids["location_id"],
                "start": "2026-10-05T08:00:00+02:00",
                "end": "2026-10-05T12:00:00+02:00",
                "service_ids": [world.ids["service_id"]],
                "participants": [{
                    "person_id": world.ids["person_id"],
                    "start": "2026-10-05T08:00:00+02:00",
                    "end": "2026-10-05T12:00:00+02:00",
                }],
            }},
            {403, 404},
        ),
        (
            "POST", "/api/workspaces/{workspace_id}/readiness", "coordinator",
            {"workspace_id": world.ids["workspace_id"]}, {}, {"expected_fingerprint": ws_fp}, {403, 404},
        ),
        (
            "POST", "/api/policies/{policy_id}/review", "coordinator",
            {"policy_id": proposed_pol["id"]}, {}, {"replaces_ids": []}, {403, 404},
        ),
        (
            "POST", "/api/tags/{tag_id}/preview", "coordinator",
            {"tag_id": world.ids["tag_id"]}, {},
            {"add": [{"kind": "people", "id": world.ids["person_id"]}], "remove": []},
            {403, 404},
        ),
        (
            "POST", "/api/eligibilities/{credential_id}/published-impact", "credentialer",
            {"credential_id": world.ids["credential_id"]}, {},
            {"ends_on": END, "reason": "Synthetic impact preview"},
            {403, 404},
        ),
        (
            "POST", "/api/bulk/staged/{staged_id}/reopen", "coordinator",
            {"staged_id": world.ids["staged_id"]}, {}, None, {403, 404},
        ),
    ]

    # Verify every object-scoped non-GET route (excluding static {catalogue_id}) is covered or explicitly listed.
    object_write_routes = {
        (mth, tmpl) for (mth, tmpl) in WRITE_ROUTE_EXPECTATIONS
        if "{" in tmpl and "{catalogue_id}" not in tmpl
    }
    covered = {(mth, tmpl) for mth, tmpl, *_ in valid_write_cases}
    missing = sorted(object_write_routes - covered - set(UNEXERCISED_OBJECT_WRITE_ROUTES))
    assert not missing, f"Object-scoped write routes missing valid cross-org test or UNEXERCISED entry: {missing}"

    origin = {"origin": h.settings.public_origin}
    raw_rightful = {role: h.client(role) for role in {"coordinator", "credentialer", "admin"}}
    raw_sibling = h.client(world.sibling_coordinator)
    raw_org2 = h.client(world.org2_admin)

    before_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    before_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

    with shared_test_client(h) as (_tc, wrap):
        rightful_clients = {r: wrap(c) for r, c in raw_rightful.items()}
        sibling_client = wrap(raw_sibling)
        org2_client = wrap(raw_org2)

        for method, template, role, path_vals, params, body, cross_codes in valid_write_cases:
            path = template.format_map({**world.ids, **path_vals})
            for label, client in (("org2_admin", org2_client), ("sibling_coord", sibling_client)):
                headers = {
                    **origin,
                    "x-csrf-token": client.cookies["rota_csrf"],
                    "idempotency-key": str(uuid.uuid4()),
                }
                resp = client.request(method, path, params=params, headers=headers, json=body)
                assert resp.status_code in cross_codes, (
                    f"{label} {method} {template}: got {resp.status_code} ({resp.text[:160]}), expected {cross_codes}"
                )
                assert resp.json()["error"]["code"] in {"NOT_FOUND", "FORBIDDEN"}, (label, template, resp.text)

        # Prove none of the refused cross-org / sibling calls mutated any domain table.
        mid_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
        assert not ({k for k in mid_local if mid_local[k] != before_local.get(k)} - {"audit_events", "sessions"})
        assert org_data_digest(owner, other["organisation_id"], [other["department_id"]]) == before_org2

        # Now prove the EXACT SAME requests succeed (200) for the rightful local actor.
        for method, template, role, path_vals, params, body, _ in valid_write_cases:
            path = template.format_map({**world.ids, **path_vals})
            client = rightful_clients[role]
            headers = {
                **origin,
                "x-csrf-token": client.cookies["rota_csrf"],
                "idempotency-key": str(uuid.uuid4()),
            }
            resp = client.request(method, path, params=params, headers=headers, json=body)
            assert resp.status_code == 200, f"Positive validity check failed for {role} {method} {template}: {resp.status_code} {resp.text[:200]}"


@pytest.mark.parametrize("shard", range(NUM_COMMAND_SHARDS))
@pytest.mark.timeout(240)
def test_every_command_kind_refuses_signed_out_missing_csrf_and_every_disallowed_role(tenants, shard):
    """For every command kind: verify signed-out 401, missing-CSRF 403, and EVERY disallowed role 403 (never 5xx)."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    all_kinds = sorted(enumerate_command_kinds())
    kinds = [k for i, k in enumerate(all_kinds) if i % NUM_COMMAND_SHARDS == shard]

    origin = {"origin": h.settings.public_origin}
    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}

    before_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    before_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

    failures: list[str] = []

    with shared_test_client(h) as (anon, wrap):
        role_clients = {role: wrap(c) for role, c in raw_roles.items()}
        nm_client = wrap(world.nonmember)

        for idx, kind in enumerate(kinds):
            if idx and idx % 15 == 0:
                with transaction(owner, write=True) as db:
                    db.execute(delete(m.RateLimit))

            cmd_body = {
                "kind": kind,
                "target_id": world.ids["workspace_id"],
                "expected_revision": 1,
                "payload": {},
            }

            # 1. Signed out -> exact 401 AUTH_REQUIRED (or 422 UPLOAD_MULTIPART for multipart-only kinds).
            r_anon = anon.post(
                "/api/commands",
                headers={**origin, "idempotency-key": str(uuid.uuid4())},
                json=cmd_body,
            )
            if kind in {"score_import.upload", "score_import.add_files", "score_check.upload"}:
                if r_anon.status_code != 422 or r_anon.json()["error"]["code"] != "UPLOAD_MULTIPART":
                    failures.append(f"MULTIPART_ONLY {kind}: got {r_anon.status_code} {r_anon.text[:120]}")
                continue
            if r_anon.status_code != 401 or r_anon.json()["error"]["code"] != "AUTH_REQUIRED":
                failures.append(f"SIGNED_OUT {kind}: got {r_anon.status_code} {r_anon.text[:120]}")

            allowed = COMMAND_ROLE_EXPECTATIONS[kind]

            # 2. Missing CSRF -> exact 403 CSRF_FAILED.
            actor_role = next(r for r in s.ROLE_NAMES if r in allowed)
            r_csrf = role_clients[actor_role].post(
                "/api/commands",
                headers={**origin, "x-csrf-token": "", "idempotency-key": str(uuid.uuid4())},
                json=cmd_body,
            )
            if r_csrf.status_code != 403 or r_csrf.json()["error"]["code"] != "CSRF_FAILED":
                failures.append(f"NO_CSRF {kind}: got {r_csrf.status_code} {r_csrf.text[:120]}")

            # 3. EVERY disallowed role in ROLE_NAMES -> exact 403 FORBIDDEN (and nonmember for ALL-role kinds).
            disallowed = [r for r in s.ROLE_NAMES if r not in allowed]
            for wrong_role in disallowed:
                wc = role_clients[wrong_role]
                r_role = wc.post(
                    "/api/commands",
                    headers={**origin, "x-csrf-token": wc.cookies["rota_csrf"], "idempotency-key": str(uuid.uuid4())},
                    json=cmd_body,
                )
                if r_role.status_code != 403 or r_role.json()["error"]["code"] != "FORBIDDEN":
                    failures.append(f"WRONG_ROLE {wrong_role} {kind}: got {r_role.status_code} {r_role.text[:120]}")
            if not disallowed:
                r_nm = nm_client.post(
                    "/api/commands",
                    headers={**origin, "x-csrf-token": nm_client.cookies["rota_csrf"], "idempotency-key": str(uuid.uuid4())},
                    json=cmd_body,
                )
                if r_nm.status_code != 403 or r_nm.json()["error"]["code"] != "FORBIDDEN":
                    failures.append(f"NONMEMBER {kind}: got {r_nm.status_code} {r_nm.text[:120]}")

    assert not failures, "\n".join(failures[:40]) + (f"\n... ({len(failures)} total)" if len(failures) > 40 else "")
    after_local = org_data_digest(owner, h.seed["organisation_id"], [h.seed["department_id"], sibling["id"]])
    after_org2 = org_data_digest(owner, other["organisation_id"], [other["department_id"]])
    assert not ({k for k in after_local if after_local[k] != before_local.get(k)} - {"audit_events", "sessions"})
    assert not ({k for k in after_org2 if after_org2[k] != before_org2.get(k)} - {"audit_events", "sessions"})

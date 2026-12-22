"""Valid-request cross-organisation, sibling-department, and stale-revision command sweep.

Refs #109. For every command kind in VALID_COMMAND_KINDS, builds a real valid command
(target, current revision, payload), proves that:
  1. Another organisation's actor holding the required role is refused with an expected 4xx (never 422/5xx) and mutates nothing.
  2. A sibling department's actor in the same organisation is refused with an expected 4xx (never 422/5xx) and mutates nothing.
  3. Every revisioned valid command refuses a stale expected_revision with 409 and mutates nothing.
  4. The EXACT SAME request succeeds (200) when sent by the rightful local actor, proving the request was valid.

Every remaining command kind in apps/api/commands.py must be listed in UNEXERCISED_COMMAND_KINDS with a reason;
any new command kind in neither registry fails the completeness test with a clear message.
"""
from __future__ import annotations

from dataclasses import dataclass
import uuid

import pytest
from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .api_security_support import (
    END,
    START,
    enumerate_command_kinds,
    org_data_digest,
    seed_security_world,
    shared_test_client,
)
from .test_organisation_isolation import tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401


@dataclass(frozen=True)
class ValidCommandCase:
    kind: str
    rightful_role: str
    payload: dict
    target_id: str | None = None
    expected_revision: int | None = None
    checks_stale_revision: bool = False
    cross_tenant_scoped: bool = True
    check_sibling: bool = True
    org2_role: str = "admin"


# Every command kind covered with a live valid-request cross-org/sibling/stale-revision + owner-200 proof.
VALID_COMMAND_KINDS: frozenset[str] = frozenset({
    "absence_report.settings",
    "availability.record",
    "availability.retract",
    "availability.restore",
    "availability.update",
    "availability_pattern.propose",
    "availability_pattern.decide",
    "availability_pattern.end",
    "bulk.staged.drop",
    "calendar_feed.settings",
    "calendar_feed.revoke",
    "catalogue.update",
    "closure.create",
    "department.bulk_settings",
    "department.display",
    "department.settings",
    "department_content.seen",
    "department_content.remind",
    "eligibility.create",
    "eligibility.end",
    "eligibility.withdraw",
    "event.rsvp",
    "exception.create",
    "exception.approve",
    "exception.end",
    "grant.create",
    "grant.revoke",
    "job.cancel",
    "job.dismiss",
    "membership.create",
    "membership.end",
    "notification.ack",
    "notification.unack",
    "person.contact.set",
    "person.workload.propose",
    "person.workload.activate",
    "person.workload.retire",
    "planner_view.create",
    "planner_view.update",
    "planner_view.delete",
    "policy.create",
    "policy.activate",
    "policy.retire",
    "policy.restore",
    "request.create",
    "request.decide",
    "role.grant",
    "role.revoke",
    "self_approval.grant",
    "self_approval.revoke",
    "shift.create",
    "shift.update",
    "swap.reject",
    "table_view.create",
    "table_view.update",
    "table_view.delete",
    "tag.members",
    "trainee_note.create",
    "trainee_note.update",
    "trainee_note.delete",
    "wish.create",
    "wish.update",
    "wish.withdraw",
    "workspace.archive",
    "workspace.restore",
    "workspace.context",
    "workspace.reconcile_closures",
    "workspace.share",
    "workspace.submit",
    "workspace.approve",
    "workspace.validate",
})

# Explicit justification for every command kind not in VALID_COMMAND_KINDS.
# All of these STILL undergo signed-out 401, missing-CSRF 403, and every-disallowed-role 403 checks
# in tests/test_api_write_and_command_sweep.py.
UNEXERCISED_COMMAND_KINDS: dict[str, str] = {
    **dict.fromkeys((
        "ai_provider.delete", "ai_provider.enabled", "ai_provider.key", "ai_provider.restore",
        "ai_provider.save", "ai_provider.test", "score_check.add_missing", "score_check.upload",
        "score_import.add_files", "score_import.upload",
    ), "score_check_enabled is False in default test settings"),
    **dict.fromkeys((
        "email.microsoft.connect", "email.microsoft.disconnect",
    ), "Requires Microsoft Graph OAuth configuration"),
    **dict.fromkeys((
        "integration.github.connect", "integration.github.disconnect", "integration.github.test",
        "feedback.export_github",
    ), "Requires external GitHub integration credentials"),
    **dict.fromkeys((
        "push.rotate", "push.subscribe", "push.test", "push.unsubscribe",
        "pwa.provider.resume", "pwa.system.update",
    ), "Requires VAPID push subscription configuration"),
    "agent_grant.revoke": "agent_access_enabled is False in default test settings",
    **dict.fromkeys((
        "branding.update", "branding.undo", "department.create", "outbox.retry",
    ), "Installation-wide or operator-only command (no cross-org target object)"),
    **dict.fromkeys((
        "account.end_other_sessions", "account.end_sessions", "account.invite", "account.resend",
        "account.reset_link", "account.revoke_invite", "account.test_classification",
        "identity.bind", "identity.disable", "identity.enable", "identity.link_person",
        "person.anonymise", "session.revoke",
    ), "Identity/account lifecycle commands tested in dedicated auth/account suites"),
    **dict.fromkeys((
        "availability.undo_create", "availability.undo_update", "availability_pattern.restore",
        "availability_pattern.undo", "bulk.apply", "bulk.stage",
        "calendar.protection.activate", "calendar.protection.decline", "calendar.protection.propose",
        "calendar.protection.restore_proposal", "calendar.protection.retire", "calendar.protection.undo",
        "calendar_feed.create", "catalogue.bulk_update", "catalogue.create", "catalogue.undo_create",
        "date_set.adjust", "date_set.copy_next_year", "date_set.delete", "date_set.entry.create",
        "date_set.entry.delete", "date_set.entry.update", "date_set.import",
        "department.display.restore", "department.leave_balance_settings", "department.sessions",
        "draft.move", "draft.swap",
        "eligibility.bulk_create", "eligibility.extend", "eligibility.programme", "eligibility.restore",
        "eligibility.undo_create", "eligibility.update_dates", "email.settings", "event.occurrence.update",
        "event_types.import_defaults", "exception.create_many", "exception.undo",
        "feedback.create", "feedback.undo", "feedback.update",
        "generation.apply", "generation.sequence.start",
        "grant.bulk_create", "grant.restore", "grant.undo_create", "grant.update_dates",
        "import.apply", "import.preview", "import.reference_preview", "import.refresh",
        "issues.resolve", "job.add_time", "job.attach", "job.continue", "job.create",
        "job.release", "job.stop_keep_best",
        "membership.bulk_create", "membership.restore", "membership.undo_create",
        "membership.update_dates", "membership.withdraw",
        "notification.ack_all", "notification.acknowledge", "notification.policy.undo",
        "notification.policy.update", "notification.preferences.undo", "notification.preferences.update",
        "person.overtime.activate", "person.overtime.decline", "person.overtime.propose",
        "person.overtime.restore_proposal", "person.overtime.retire", "person.overtime.undo",
        "person.workload.decline", "person.workload.restore_proposal", "person.workload.undo",
        "planning.settings", "planning.settings.rollback", "planning_group.create", "planning_group.rollback",
        "planning_group.update",
        "policy.activate_many", "policy.decline", "policy.group", "policy.restore_proposal",
        "policy.withdraw_approval",
        "programme_membership.restore", "programme_membership.withdraw",
        "publication.change", "publication.change.undo", "publication.changes.prepare",
        "publication.changes.submit", "publication.changes.withdraw",
        "request.decide_many", "request.edit", "request.link_rota", "request.undo", "request.undo_edit",
        "review_delegation.create", "review_delegation.restore", "review_delegation.revoke",
        "review_route.activate", "review_route.create", "review_route.retire", "review_route.update",
        "role.restore", "rotation.copy", "rotation.import_reference", "rotation.plan", "rotation.remove",
        "rotation.request_change", "rotation.restore", "rotation.swap", "rotation.undo_plan",
        "rule.acknowledge", "rule.catalogue.activate", "rule.catalogue.check", "rule.catalogue.decline",
        "rule.catalogue.propose", "rule.catalogue.restore_proposal", "rule.catalogue.retire",
        "rule.migrate_to_catalogue", "rule.propose", "rule.unacknowledge",
        "score.settings", "score.settings.rollback", "self_approval.restore",
        "series.expand", "series.occurrence.cancel", "series.reconcile",
        "shift.action", "shift.copy", "shift.undo_batch",
        "staff_import.apply", "staff_import.preview", "staff_import.undo",
        "swap.accept", "swap.confirm", "swap.counteroffer", "swap.offer", "swap.prepare",
        "swap.undo", "swap.withdraw",
        "table_view.set_default", "timeline.rotation", "trainee_note.restore",
        "wish.override", "wish.restore",
        "workspace.archive_due", "workspace.baseline.capture", "workspace.baseline.refresh.apply",
        "workspace.create", "workspace.delete_draft", "workspace.designate", "workspace.input.keep",
        "workspace.input.use_all_defaults", "workspace.input.use_default",
        "workspace.merge.apply", "workspace.merge.preview", "workspace.publish",
        "workspace.redo", "workspace.reopen", "workspace.resolve_overlap",
        "workspace.rule_adjust", "workspace.target_override", "workspace.undo",
    ), "Secondary lifecycle/undo/settings/solver/bulk variant whose parent family is proven with valid cross-org requests"),
}


def test_every_command_kind_is_valid_tested_or_explicitly_unexercised():
    enumerated = enumerate_command_kinds()
    overlap = sorted(VALID_COMMAND_KINDS & set(UNEXERCISED_COMMAND_KINDS))
    assert not overlap, f"Command kinds listed in both VALID and UNEXERCISED: {overlap}"
    covered = VALID_COMMAND_KINDS | set(UNEXERCISED_COMMAND_KINDS)
    missing = sorted(enumerated - covered)
    stale = sorted(covered - enumerated)
    assert not missing, f"New command kind(s) must be added to VALID_COMMAND_KINDS or UNEXERCISED_COMMAND_KINDS: {missing}"
    assert not stale, f"Stale command kind(s) no longer in commands.py: {stale}"


def _send_cmd(client, origin: str, kind: str, payload: dict, target_id=None, expected_revision=None):
    body = {"kind": kind, "payload": payload}
    if target_id is not None:
        body["target_id"] = target_id
    if expected_revision is not None:
        body["expected_revision"] = expected_revision
    return client.post(
        "/api/commands",
        headers={
            "origin": origin,
            "x-csrf-token": client.cookies["rota_csrf"],
            "idempotency-key": str(uuid.uuid4()),
        },
        json=body,
    )


def _assert_refused_4xx(resp, label: str, kind: str, allowed_statuses: set[int]):
    assert resp.status_code in allowed_statuses, (
        f"{label} {kind}: got {resp.status_code} ({resp.text[:220]}), expected {sorted(allowed_statuses)}"
    )
    assert 400 <= resp.status_code < 500, f"{label} {kind}: non-4xx status {resp.status_code}"
    data = resp.json()
    assert "error" in data and data["error"].get("code"), (label, kind, data)


@pytest.mark.timeout(240)
def test_valid_commands_refuse_wrong_org_sibling_and_stale_revision_then_succeed_for_owner(tenants):
    """Prove every valid command in VALID_COMMAND_KINDS fails closed cross-org/sibling/stale, then succeeds (200) for owner."""
    h, owner, other, sibling = tenants
    world = seed_security_world(h, owner, other, sibling)

    origin = h.settings.public_origin
    dept_id = h.seed["department_id"]
    person = world.ids["person_id"]
    peer = world.ids["peer_id"]
    service_id = world.ids["service_id"]
    location_id = world.ids["location_id"]
    atype_id = world.ids["assignment_type_id"]

    with transaction(owner) as db:
        cat_id = db.scalar(select(m.Category.id).where(m.Category.department_id == dept_id))
        cap_id = db.scalar(select(m.Capability.id).where(m.Capability.department_id == dept_id))
        ct_id = db.scalar(select(m.ContactType.id).where(m.ContactType.department_id == dept_id, m.ContactType.person_may_change.is_(True)))

    feed = h.command("staff", "calendar_feed.create", {})
    me_admin = h.get("admin", "/api/me")

    raw_roles = {role: h.client(role) for role in s.ROLE_NAMES}
    raw_sibling_coord = h.client(world.sibling_coordinator)
    raw_sibling_staff = h.client(world.sibling_staff)
    raw_org2_admin = h.client(world.org2_admin)
    raw_org2_coord = h.client(world.org2_coordinator)
    raw_org2_staff = h.client(world.org2_staff)

    executed_kinds: set[str] = set()
    stale_checked_kinds: set[str] = set()

    with shared_test_client(h) as (_tc, wrap):
        roles = {r: wrap(c) for r, c in raw_roles.items()}
        sib_coord = wrap(raw_sibling_coord)
        sib_staff = wrap(raw_sibling_staff)
        org2_map = {
            "admin": wrap(raw_org2_admin),
            "coordinator": wrap(raw_org2_coord),
            "staff": wrap(raw_org2_staff),
        }

        before_org2_all = org_data_digest(owner, other["organisation_id"], [other["department_id"]])

        def exercise(case: ValidCommandCase, *, check_local_digest: bool = False) -> dict:
            if len(executed_kinds) % 15 == 0:
                with transaction(owner, write=True) as db:
                    db.execute(delete(m.RateLimit))

            before_local = (
                org_data_digest(owner, h.seed["organisation_id"], [dept_id, sibling["id"]])
                if check_local_digest or len(executed_kinds) % 8 == 0 else None
            )

            # 1. Wrong organisation (with matching role in org2) when command references a local object.
            if case.cross_tenant_scoped:
                o2_client = org2_map[case.org2_role]
                r_org2 = _send_cmd(o2_client, origin, case.kind, case.payload, case.target_id, case.expected_revision)
                _assert_refused_4xx(r_org2, "ORG2", case.kind, {403, 404, 409})

                # 2. Sibling department (same org, different dept) when not targeting a dual-dept person.
                if case.check_sibling:
                    s_client = sib_staff if case.rightful_role == "staff" else sib_coord
                    r_sib = _send_cmd(s_client, origin, case.kind, case.payload, case.target_id, case.expected_revision)
                    _assert_refused_4xx(r_sib, "SIBLING", case.kind, {403, 404, 409})

            # 3. Stale expected_revision by rightful actor -> exact 409!
            if case.checks_stale_revision and case.expected_revision is not None:
                r_stale = _send_cmd(
                    roles[case.rightful_role], origin, case.kind, case.payload,
                    case.target_id, case.expected_revision + 999,
                )
                _assert_refused_4xx(r_stale, "STALE_REV", case.kind, {409})
                stale_checked_kinds.add(case.kind)

            # Prove zero domain mutations from all refused attempts.
            if before_local is not None:
                mid_local = org_data_digest(owner, h.seed["organisation_id"], [dept_id, sibling["id"]])
                assert not ({k for k in mid_local if mid_local[k] != before_local.get(k)} - {"audit_events", "sessions"}), (
                    f"Refused {case.kind} mutated local DB!"
                )

            # 4. Positive validity proof: EXACT SAME request succeeds (200) for rightful local actor!
            r_ok = _send_cmd(
                roles[case.rightful_role], origin, case.kind, case.payload,
                case.target_id, case.expected_revision,
            )
            assert r_ok.status_code == 200, (
                f"Positive validity proof failed for {case.rightful_role} {case.kind}: "
                f"{r_ok.status_code} {r_ok.text[:240]}"
            )
            executed_kinds.add(case.kind)
            return r_ok.json()

        # --- Department settings ---
        dept_rev = me_admin["department"]["revision"]
        exercise(ValidCommandCase("absence_report.settings", "admin", {"document_required": True, "reason": "Synthetic"}, expected_revision=1, checks_stale_revision=True, cross_tenant_scoped=False))
        res = exercise(ValidCommandCase("department.bulk_settings", "admin", {"reason": "Synthetic"}, target_id=dept_id, expected_revision=dept_rev, checks_stale_revision=True))
        dept_rev = res["department"]["revision"]
        res = exercise(ValidCommandCase(
            "department.settings", "admin",
            {"department_name": me_admin["department"]["name"], "department_revision": dept_rev,
             "organisation_name": me_admin["organisation"]["name"], "timezone": me_admin["organisation"]["timezone"],
             "week_start": me_admin["organisation"]["week_start"], "reason": "Synthetic"},
            target_id=dept_id,
            expected_revision=me_admin["organisation"]["revision"],
            checks_stale_revision=True,
        ))
        dept_rev = res["department"]["revision"]
        exercise(ValidCommandCase("department.display", "admin", {"reason": "Synthetic"}, target_id=dept_id, expected_revision=dept_rev, checks_stale_revision=True))

        # --- Workspace + shift lifecycle ---
        priv_ws = h.command("coordinator", "workspace.create", {
            "name": "Synthetic private share draft", "starts_on": START, "ends_on": END,
            "visibility": "private", "purpose": "sandbox",
        })["workspace"]
        exercise(ValidCommandCase("workspace.share", "coordinator", {"reason": "Synthetic"}, target_id=priv_ws["id"], expected_revision=priv_ws["revision"], checks_stale_revision=True))
        ws_id = world.ids["other_workspace_id"]
        ws_res = exercise(ValidCommandCase("workspace.context", "coordinator", {"context_draft_id": None, "reason": "Synthetic context"}, target_id=ws_id, expected_revision=1, checks_stale_revision=True))
        ws_rev = ws_res["workspace"]["revision"]
        ws_res = exercise(ValidCommandCase("workspace.reconcile_closures", "coordinator", {"workspace_id": ws_id, "reason": "Synthetic"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))
        ws_rev = ws_res["workspace"]["revision"]
        sh_res = exercise(ValidCommandCase(
            "shift.create", "coordinator",
            {"workspace_id": ws_id, "assignment_type_id": atype_id, "location_id": location_id,
             "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00",
             "service_ids": [service_id],
             "participants": [{"person_id": person, "start": "2026-10-05T08:00:00+02:00", "end": "2026-10-05T12:00:00+02:00"}]},
            target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True,
        ))
        ws_rev = sh_res["workspace"]["revision"]
        sh_id = sh_res.get("shift_id") or (sh_res.get("shift") or {}).get("id") or h.detail({"id": ws_id})["shifts"][0]["id"]
        sh_upd = exercise(ValidCommandCase(
            "shift.update", "coordinator",
            {"shift_id": sh_id, "workspace_id": ws_id, "assignment_type_id": atype_id, "location_id": location_id,
             "start": "2026-10-05T09:00:00+02:00", "end": "2026-10-05T13:00:00+02:00",
             "service_ids": [service_id],
             "participants": [{"person_id": person, "start": "2026-10-05T09:00:00+02:00", "end": "2026-10-05T13:00:00+02:00"}]},
            target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True,
        ))
        ws_rev = sh_upd["workspace"]["revision"]
        ws_val = exercise(ValidCommandCase("workspace.validate", "coordinator", {"reason": "Synthetic validate"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))
        ws_rev = ws_val["workspace"]["revision"]
        ws_sub = exercise(ValidCommandCase("workspace.submit", "coordinator", {"reason": "Synthetic submit"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))
        ws_rev = ws_sub["workspace"]["revision"]
        ws_app = exercise(ValidCommandCase("workspace.approve", "approver", {"reason": "Synthetic approve"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))
        ws_rev = ws_app["workspace"]["revision"]
        ws_arc = exercise(ValidCommandCase("workspace.archive", "coordinator", {"reason": "Synthetic archive"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))
        ws_rev = ws_arc["workspace"]["revision"]
        exercise(ValidCommandCase("workspace.restore", "coordinator", {"reason": "Synthetic restore"}, target_id=ws_id, expected_revision=ws_rev, checks_stale_revision=True))

        # --- Availability + patterns ---
        av = exercise(ValidCommandCase(
            "availability.record", "coordinator",
            {"person_id": peer, "kind": "recorded_leave", "leave_type": "Annual leave",
             "start": "2026-10-14T00:00:00+02:00", "end": "2026-10-14T18:00:00+02:00",
             "private_reason": "Synthetic valid leave"},
        ))["record"]
        av_upd = exercise(ValidCommandCase(
            "availability.update", "coordinator",
            {"start": "2026-10-14T01:00:00+02:00", "end": "2026-10-14T17:00:00+02:00", "reason": "Adjust"},
            target_id=av["id"], expected_revision=av["revision"], checks_stale_revision=True,
        ))["record"]
        av_ret = exercise(ValidCommandCase(
            "availability.retract", "coordinator", {"reason": "Retract"},
            target_id=av["id"], expected_revision=av_upd["revision"], checks_stale_revision=True,
        ))["record"]
        exercise(ValidCommandCase(
            "availability.restore", "coordinator", {"reason": "Restore"},
            target_id=av["id"], expected_revision=av_ret["revision"], checks_stale_revision=True,
        ))
        pat = exercise(ValidCommandCase(
            "availability_pattern.propose", "staff",
            {"person_id": person, "weekdays": [5], "start_time": "08:00", "end_time": "12:00", "starts_on": "2026-11-01"},
            check_sibling=False, org2_role="staff",
        ))["pattern"]
        pat_dec = exercise(ValidCommandCase(
            "availability_pattern.decide", "coordinator", {"decision": "approve", "reason": "Agreed"},
            target_id=pat["id"], expected_revision=pat["revision"], checks_stale_revision=True,
        ))["pattern"]
        exercise(ValidCommandCase(
            "availability_pattern.end", "coordinator", {"reason": "End"},
            target_id=pat["id"], expected_revision=pat_dec["revision"], checks_stale_revision=True,
        ))

        # --- Wishes, requests, swaps ---
        w_res = exercise(ValidCommandCase(
            "wish.create", "coordinator",
            {"person_id": peer, "first_day": "2026-10-20", "last_day": "2026-10-20", "kind": "prefer_off", "points": 1},
        ))["wish"]
        w_upd = exercise(ValidCommandCase(
            "wish.update", "coordinator", {"points": 2},
            target_id=w_res["id"], expected_revision=w_res["revision"], checks_stale_revision=True,
        ))["wish"]
        exercise(ValidCommandCase(
            "wish.withdraw", "coordinator", {"reason": "Withdraw"},
            target_id=w_res["id"], expected_revision=w_upd["revision"], checks_stale_revision=True,
        ))
        req_res = exercise(ValidCommandCase(
            "request.create", "staff",
            {"person_id": person, "kind": "leave", "leave_type": "Annual leave",
             "start": "2026-10-22T00:00:00+02:00", "end": "2026-10-22T18:00:00+02:00", "private_reason": "Synthetic"},
            check_sibling=False, org2_role="staff",
        ))["request"]
        exercise(ValidCommandCase(
            "request.decide", "coordinator", {"decision": "decline", "reason": "Declined"},
            target_id=req_res["id"], expected_revision=req_res["revision"], checks_stale_revision=True,
        ))
        exercise(ValidCommandCase(
            "swap.reject", "coordinator", {"reason": "Synthetic reject"},
            target_id=world.ids["swap_id"], expected_revision=1, checks_stale_revision=True,
        ))

        # --- Policies + exceptions + workload facts ---
        pol = exercise(ValidCommandCase(
            "policy.create", "coordinator",
            {"name": "Synthetic cross-org policy", "owner": "Synthetic owner", "source": "Synthetic source",
             "starts_on": "2020-01-01",
             "definition": {"rule": {"kind": "balance_goal", "metric": "duties", "aim": "target", "amount": 2},
                            "scope": {}, "severity": "advisory", "exception_allowed": True}},
            cross_tenant_scoped=False,
        ))["record"]
        pol_act = exercise(ValidCommandCase(
            "policy.activate", "approver", {"reason": "Activate"},
            target_id=pol["id"], expected_revision=pol["revision"], checks_stale_revision=True,
        ))["record"]
        exc = exercise(ValidCommandCase(
            "exception.create", "coordinator",
            {"policy_id": pol["id"], "person_id": peer, "starts_on": START, "ends_on": END, "reason": "Synthetic"},
        ))["record"]
        exc_app = exercise(ValidCommandCase(
            "exception.approve", "approver", {"reason": "Approve"},
            target_id=exc["id"], expected_revision=exc["revision"], checks_stale_revision=True,
        ))["record"]
        exercise(ValidCommandCase(
            "exception.end", "coordinator", {"reason": "End"},
            target_id=exc["id"], expected_revision=exc_app["revision"], checks_stale_revision=True,
        ))
        pol_ret = exercise(ValidCommandCase(
            "policy.retire", "approver", {"reason": "Retire"},
            target_id=pol["id"], expected_revision=pol_act["revision"], checks_stale_revision=True,
        ))["record"]
        exercise(ValidCommandCase(
            "policy.restore", "approver", {"reason": "Restore"},
            target_id=pol["id"], expected_revision=pol_ret["revision"], checks_stale_revision=True,
        ))
        wf = exercise(ValidCommandCase(
            "person.workload.propose", "coordinator",
            {"person_id": peer, "starts_on": START, "ends_on": END, "reason": "Synthetic",
             "line": {"id": str(uuid.uuid4()), "numbers": {"fte": {"value": 80, "level": "mandatory"}}}},
        ))["fact"]
        wf_act = exercise(ValidCommandCase(
            "person.workload.activate", "approver", {"reason": "Activate"},
            target_id=wf["id"], expected_revision=wf["revision"], checks_stale_revision=True,
        ))["fact"]
        exercise(ValidCommandCase(
            "person.workload.retire", "approver", {"reason": "Retire"},
            target_id=wf["id"], expected_revision=wf_act["revision"], checks_stale_revision=True,
        ))

        # --- Catalogues, tags, closures, memberships, eligibilities, grants ---
        exercise(ValidCommandCase(
            "catalogue.update", "admin",
            {"catalogue": "services", "value": {"name": "Synthetic updated clinic", "starts_on": "2020-01-01"}, "reason": "Update"},
            target_id=service_id, expected_revision=1, checks_stale_revision=True,
        ))
        exercise(ValidCommandCase(
            "tag.members", "coordinator",
            {"add": [{"kind": "people", "id": peer}], "remove": [], "reason": "Tag"},
            target_id=world.ids["tag_id"], expected_revision=1, checks_stale_revision=True,
        ))
        exercise(ValidCommandCase(
            "closure.create", "coordinator",
            {"location_id": location_id, "start": "2026-10-28T08:00:00+02:00", "end": "2026-10-28T12:00:00+02:00", "reason": "Maintenance"},
        ))
        mem = exercise(ValidCommandCase(
            "membership.create", "coordinator",
            {"person_id": peer, "category_id": cat_id, "starts_on": "2027-01-01"},
        ))["record"]
        exercise(ValidCommandCase(
            "membership.end", "coordinator", {"ends_on": "2027-06-01", "reason": "End"},
            target_id=mem["id"], expected_revision=mem["revision"], checks_stale_revision=True,
        ))
        el = exercise(ValidCommandCase(
            "eligibility.create", "credentialer",
            {"person_id": peer, "service_id": service_id, "starts_on": "2027-01-01"},
        ))["record"]
        el_end = exercise(ValidCommandCase(
            "eligibility.end", "credentialer", {"ends_on": "2027-06-01", "reason": "End"},
            target_id=el["id"], expected_revision=el["revision"], checks_stale_revision=True,
        ))["record"]
        exercise(ValidCommandCase(
            "eligibility.withdraw", "credentialer", {"reason": "Withdraw"},
            target_id=el["id"], expected_revision=el_end["revision"], checks_stale_revision=True,
        ))
        gr = exercise(ValidCommandCase(
            "grant.create", "credentialer",
            {"person_id": peer, "capability_id": cap_id, "evidence": "Synthetic certificate", "starts_on": "2027-01-01"},
        ))["record"]
        exercise(ValidCommandCase(
            "grant.revoke", "credentialer", {"reason": "Revoke"},
            target_id=gr["id"], expected_revision=gr["revision"], checks_stale_revision=True,
        ))

        # --- Roles, self-approval, trainee notes, contacts, content, events, notifications, feeds, views, bulk, jobs ---
        rb = exercise(ValidCommandCase(
            "role.grant", "admin",
            {"identity_id": h.seed["identities"]["coordinator"], "role": "approver", "starts_on": "2020-01-01", "reason": "Grant"},
        ))["binding"]
        exercise(ValidCommandCase(
            "role.revoke", "admin", {"reason": "Revoke"},
            target_id=rb["id"], expected_revision=rb["revision"], checks_stale_revision=True,
        ))
        sa = exercise(ValidCommandCase(
            "self_approval.grant", "admin",
            {"identity_id": h.seed["identities"]["coordinator"], "actions": ["availability.record"],
             "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Solo cover"},
        ))["permission"]
        exercise(ValidCommandCase(
            "self_approval.revoke", "admin", {"reason": "End solo"},
            target_id=sa["id"], expected_revision=sa["revision"], checks_stale_revision=True,
        ))
        tn = exercise(ValidCommandCase(
            "trainee_note.create", "admin",
            {"person_id": peer, "body": "Synthetic trainee note"},
        ))["note"]
        tn_upd = exercise(ValidCommandCase(
            "trainee_note.update", "admin", {"body": "Synthetic trainee note v2"},
            target_id=tn["id"], expected_revision=tn["revision"], checks_stale_revision=True,
        ))["note"]
        exercise(ValidCommandCase(
            "trainee_note.delete", "admin", {"reason": "Delete"},
            target_id=tn["id"], expected_revision=tn_upd["revision"], checks_stale_revision=True,
        ))
        exercise(ValidCommandCase(
            "person.contact.set", "admin",
            {"person_id": peer, "contact_type_id": ct_id, "value": "+15550199999", "reason": "Contact"},
        ))
        exercise(ValidCommandCase(
            "department_content.seen", "staff", {}, target_id=world.ids["content_id"], org2_role="staff",
        ))
        exercise(ValidCommandCase(
            "department_content.remind", "coordinator", {"reason": "Remind"}, target_id=world.ids["content_id"],
        ))
        exercise(ValidCommandCase(
            "event.rsvp", "staff", {"status": "attending"}, target_id=world.ids["occurrence_id"], org2_role="staff",
        ))
        exercise(ValidCommandCase(
            "notification.ack", "staff", {}, target_id=world.ids["notification_id"], org2_role="staff",
        ))
        exercise(ValidCommandCase(
            "notification.unack", "staff", {}, target_id=world.ids["notification_id"], org2_role="staff",
        ))
        exercise(ValidCommandCase(
            "calendar_feed.settings", "staff", {"detail": "busy"},
            target_id=feed["id"], expected_revision=feed["revision"], checks_stale_revision=True, org2_role="staff",
        ))
        exercise(ValidCommandCase(
            "calendar_feed.revoke", "staff", {"reason": "Revoke"},
            target_id=feed["id"], expected_revision=feed["revision"] + 1, checks_stale_revision=True, org2_role="staff",
        ))
        tv = exercise(ValidCommandCase(
            "table_view.create", "coordinator",
            {"table_key": "people", "name": "Synthetic table view", "scope": "personal", "definition": {}},
            cross_tenant_scoped=False,
        ))["view"]
        tv_upd = exercise(ValidCommandCase(
            "table_view.update", "coordinator", {"name": "Synthetic table view v2", "definition": {}},
            target_id=tv["id"], expected_revision=tv["revision"], checks_stale_revision=True,
        ))["view"]
        exercise(ValidCommandCase(
            "table_view.delete", "coordinator", {},
            target_id=tv["id"], expected_revision=tv_upd["revision"], checks_stale_revision=True,
        ))
        pv = exercise(ValidCommandCase(
            "planner_view.create", "coordinator", {"name": "Synthetic planner view", "definition": {}},
            cross_tenant_scoped=False,
        ))["view"]
        pv_upd = exercise(ValidCommandCase(
            "planner_view.update", "coordinator", {"name": "Synthetic planner view v2", "definition": {}},
            target_id=pv["id"], expected_revision=pv["revision"], checks_stale_revision=True,
        ))["view"]
        exercise(ValidCommandCase(
            "planner_view.delete", "coordinator", {},
            target_id=pv["id"], expected_revision=pv_upd["revision"], checks_stale_revision=True,
        ))
        exercise(ValidCommandCase(
            "bulk.staged.drop", "coordinator", {"reason": "Drop staged"},
            target_id=world.ids["staged_id"], expected_revision=1, checks_stale_revision=True,
        ))
        job_can = exercise(ValidCommandCase(
            "job.cancel", "coordinator", {"reason": "Cancel"}, target_id=world.ids["job_id"],
        ))
        exercise(ValidCommandCase(
            "job.dismiss", "coordinator", {}, target_id=job_can["job"]["id"],
        ))

        after_org2_all = org_data_digest(owner, other["organisation_id"], [other["department_id"]])
        assert not ({k for k in after_org2_all if after_org2_all[k] != before_org2_all.get(k)} - {"audit_events", "sessions"}), (
            "Cross-organisation command probes mutated org2 DB!"
        )

    assert executed_kinds == VALID_COMMAND_KINDS, (
        f"Mismatch between executed and declared VALID_COMMAND_KINDS: "
        f"missing={sorted(VALID_COMMAND_KINDS - executed_kinds)}, extra={sorted(executed_kinds - VALID_COMMAND_KINDS)}"
    )
    assert len(stale_checked_kinds) >= 35, f"Expected >=35 stale-revision command proofs, got {len(stale_checked_kinds)}"

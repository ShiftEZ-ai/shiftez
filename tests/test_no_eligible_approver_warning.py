"""A submitted change cannot wait silently for someone who may never approve it."""
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import reviews, swaps
from apps.worker.main import deliver_notifications
from .governance_support import identity, route, transition
from .test_review_routes import delegation
from .test_self_approval import grant
from .test_staff_swaps import _w2a_swaps_sqlite_pool, accepted, fixed_clock, h  # noqa: F401
from .unit_seed import fast_lifecycle, fast_shift, fast_workspace


def blocked_event(db, workspace):
    return db.scalar(select(m.Outbox).where(
        m.Outbox.event_key.like(f"review:{workspace['id']}:%"),
        m.Outbox.payload["action"].as_string() == "no_eligible_approver",
    ))


def deliver(h, workspace):
    with transaction(h.app.state.engine, write=True) as db:
        blocked = blocked_event(db, workspace)
        assert blocked is not None
        deliver_notifications(db, blocked)
        return {note.identity_id: note.message for note in db.scalars(
            select(m.Notification).where(m.Notification.outbox_id == blocked.id))}


def test_only_approver_in_swap_warns_coordinator_with_candidates(h):
    row, _ = accepted(h)
    # The admin who prepares the change contributes to it. Both sign-ins
    # for the proposer are excluded, even with self-approval permission.
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["approver"]).person_id = h.seed["people"][0]
    grant(h, actions=("rota.approve",), role="approver")
    candidate = identity(h, "eligible_staff", ["staff"])
    disabled = identity(h, "aaa_disabled", ["staff"])
    invited = identity(h, "aaa_invited", ["approver"])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, disabled).disabled = True
        db.add(m.Account(identity_id=invited, username="aaa_invited", email="invited@example.invalid"))
    prepared = transition(h, row, "prepare", "admin")["workspace"]
    key = str(uuid4())
    result = h.command("coordinator", "workspace.submit", {"reason": "Review this exchange"},
                       prepared["id"], prepared["revision"], key=key, hydrate_validation=False)
    warning = result["approval_warning"]
    assert result["workspace"]["status"] == "submitted"
    assert warning["code"] == "NO_ELIGIBLE_APPROVER"
    assert warning["is_next_step"] and warning["role"] == "approver"
    assert "Nobody can take the next approval step" in warning["message"]
    assert "Approver role" in warning["message"]
    assert "Fictional eligible_staff" in warning["suggestion"]
    for name in ("aaa_disabled", "staff_two", "Staff · Demo", "Approver · Demo", "Admin · Demo", "Coordinator · Demo"):
        assert name not in warning["suggestion"]
    assert h.committed("coordinator", key)["approval_warning"] == warning
    with transaction(h.app.state.engine) as db:
        saved = db.scalar(select(m.CommandReceipt).where(m.CommandReceipt.key == key))
        assert "suggestion" not in saved.result["approval_warning"]
        assert "eligible_staff" not in str(blocked_event(db, prepared).payload)
    refused = fast_lifecycle(h, result["workspace"], "approve", "approver", status=403)
    assert refused["error"]["code"] == "SELF_APPROVAL"
    notes = deliver(h, prepared)
    assert set(notes) == {h.seed["identities"]["admin"]}
    assert candidate not in notes and "eligible_staff" not in str(notes)


def test_multistep_swap_later_step_unfillable_at_submission(h):
    row, _ = accepted(h)
    identity(h, "swap_lead", ["programme_lead"], person=h.seed["people"][0])
    identity(h, "free_member", ["staff"])
    route(h, [
        {"key": "clinical", "label": "Clinical review", "role": "approver"},
        {"key": "programme", "label": "Programme review", "role": "programme_lead"},
    ])
    prepared = transition(h, row, "prepare", "admin")["workspace"]
    warning = fast_lifecycle(h, prepared, "submit", "admin")["approval_warning"]
    assert warning["step_key"] == "programme" and not warning["is_next_step"]
    assert "later approval step (Programme review)" in warning["message"]
    assert "Programme lead role" in warning["message"]
    assert "Fictional free_member" in warning["suggestion"]
    assert "swap_lead" not in warning["suggestion"]
    assert "Approver · Demo" not in warning["suggestion"]
    # A grant made before the worker runs clears the shortage.
    identity(h, "new_lead", ["programme_lead"])
    assert deliver(h, prepared) == {}


def blocked_after_advancement(h):
    identity(h, "dual_lead", ["approver", "programme_lead"])
    candidate = identity(h, "other_staff", ["staff"])
    route(h, [
        {"key": "clinical", "label": "Clinical review", "role": "approver"},
        {"key": "programme", "label": "Programme review", "role": "programme_lead"},
    ])
    workspace = fast_shift(h, fast_workspace(h))["workspace"]
    # The submitter inherits both roles. The ordinary approver and dual
    # reviewer can cover these two steps, but only in that order.
    submitted = fast_lifecycle(h, workspace, "submit", "admin")
    assert "approval_warning" not in submitted
    approved = fast_lifecycle(h, submitted["workspace"], "approve", "dual_lead")
    assert approved["workspace"]["status"] == "submitted"
    return workspace, candidate, approved


def test_advancement_warns_without_leaking_candidates_to_non_coordinator(h):
    workspace, candidate, approved = blocked_after_advancement(h)
    warning = approved["approval_warning"]
    assert warning["step_key"] == "programme" and warning["is_next_step"]
    assert "Nobody can take the next approval step (Programme review)" in warning["message"]
    assert "suggestion" not in warning and "other_staff" not in str(warning)
    with transaction(h.app.state.engine, write=True) as db:
        system = swaps.system_actor(db, h.seed["department_id"])
        assert reviews.review_approver_warning(db, db.get(m.Workspace, workspace["id"]), actor=system) == warning
        assert "other_staff" not in str(blocked_event(db, workspace).payload)
    notes = deliver(h, workspace)
    assert set(notes) == {h.seed["identities"][role] for role in ("coordinator", "admin")}
    assert all("Programme lead role" in message and "other_staff" not in message for message in notes.values())
    notice, = h.get("coordinator", "/api/notifications?kind=review")["notifications"]
    assert notice["link"] == {"workspace_id": workspace["id"], "blocked_step": "programme"}
    path = "/api/workspaces/" + notice["link"]["workspace_id"]
    response = h.client("coordinator").get(path)
    assert response.status_code == 200
    live = response.json()["review_progress"]["approval_warning"]
    assert {key: value for key, value in live.items() if key != "suggestion"} == warning
    assert "Fictional other_staff" in live["suggestion"]
    assert "dual_lead" not in live["suggestion"]
    assert h.get("admin", path + "?view=compact")["review_progress"]["approval_warning"] == live
    for suffix in ("", "?view=compact"):
        progress = h.get("dual_lead", path + suffix)["review_progress"]
        assert "approval_warning" not in progress and "other_staff" not in str(progress)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=candidate, department_id=h.seed["department_id"],
                             role="programme_lead", starts_on=m.now().date() - timedelta(days=1)))
    resolved = h.client("coordinator").get(path, headers={"If-None-Match": response.headers["etag"]})
    assert resolved.status_code == 200
    assert "approval_warning" not in resolved.json()["review_progress"]
    assert "approval_warning" not in h.get("admin", path + "?view=compact")["review_progress"]


def test_delegation_cannot_turn_one_authority_into_two_approvals(h):
    identity(h, "programme", ["programme_lead"])
    review = route(h, [{"key": "programme", "label": "Programme review", "role": "programme_lead",
                        "approvals_required": 2}])
    delegation(h, review)
    workspace = fast_shift(h, fast_workspace(h))["workspace"]
    warning = fast_lifecycle(h, workspace, "submit", "admin")["approval_warning"]
    assert "Too few people can complete the next approval step" in warning["message"]


def test_healthy_swap_submission_has_no_false_positive_warning(h):
    row, _ = accepted(h)
    prepared = transition(h, row, "prepare", "coordinator")["workspace"]
    submitted = fast_lifecycle(h, prepared, "submit")
    assert "approval_warning" not in submitted
    with transaction(h.app.state.engine) as db:
        assert blocked_event(db, prepared) is None

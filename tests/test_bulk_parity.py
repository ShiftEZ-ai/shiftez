"""Permanent parity guards for the bulk registry and its canonical command boundary."""

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import bulk_selection
from apps.api.commands import command_roles
from packages.contracts import schemas as s


def test_bulk_registry_and_selection_models_are_one_to_one():
    assert set(s.BULK_COLLECTIONS) == set(bulk_selection.MODELS)


def test_every_tag_kind_has_parent_selection_and_tag_members_action():
    assert set(s.TAG_KINDS) <= set(s.BULK_COLLECTIONS["tags"]["children"])
    for kind in s.TAG_KINDS:
        assert s.BULK_COLLECTIONS[kind]["parent_of"]["tags"] == "tag_id"
        assert s.BULK_COLLECTIONS[kind]["actions"]["tag"]["kind"] == "tag.members"


def test_every_registered_action_has_a_command_role_and_reverse_kind():
    for collection, entry in s.BULK_COLLECTIONS.items():
        for action in entry["actions"].values():
            assert action["kind"] in s.BULK_ITEM_KINDS
            assert command_roles(s.Command(kind=action["kind"], payload={"catalogue": collection}))
            assert action["kind"] in s.BULK_REVERSE_KINDS


def test_new_collections_are_tenant_scoped_and_revision_bound(h):
    reason = "Bulk parity synthetic audit"
    original_reason = "Original room refurbishment"
    closure = h.command("coordinator", "closure.create", {
        "location_id": h.seed["locations"][0], "start": "2026-11-10T08:00:00+00:00",
        "end": "2026-11-10T10:00:00+00:00", "reason": original_reason})["record"]
    selection = {"collection": "closures", "include_ids": [closure["id"]]}
    resolved = h.client("coordinator").post("/api/bulk/resolve", json=selection).json()
    assert resolved["count"] == 1 and resolved["sample"][0]["id"] == closure["id"]
    changed = h.command("coordinator", "bulk.apply", {
        "item_kind": "closure.update", "items": [{"target_id": closure["id"],
            "expected_revision": closure["revision"], "changes": [{"field": "end", "how": "set",
            "value": "2026-11-10T11:00:00+00:00"}]}], "reason": reason})
    assert changed["counts"]["changed"] == 1
    assert changed["items"][0]["before"]["end"] == closure["end"]
    assert changed["items"][0]["after"]["end"] == "2026-11-10T11:00:00+00:00"
    assert changed["items"][0]["record"]["reason"] == original_reason
    with transaction(h.app.state.engine) as db:
        saved = db.get(m.LocationClosure, closure["id"])
        assert saved.department_id == h.seed["department_id"] and saved.reason == original_reason
        assert saved.end.isoformat().startswith("2026-11-10T11:00:00")
        stale = saved.revision
    refused = h.command("coordinator", "bulk.apply", {
        "item_kind": "closure.update", "items": [{"target_id": closure["id"],
            "expected_revision": stale - 1, "payload": {"location_id": closure["location_id"],
                "start": closure["start"], "end": closure["end"], "reason": "Stale"}}], "reason": reason}, status=409)
    assert refused["error"]["code"] == "STALE_REVISION"
    undone = h.command("coordinator", **changed["undo"])
    assert undone["counts"]["changed"] == 1
    with transaction(h.app.state.engine) as db:
        restored = db.get(m.LocationClosure, closure["id"])
        assert restored.reason == original_reason and restored.end.isoformat().startswith("2026-11-10T10:00:00")

    from .test_planning_groups_drafts import group
    planning_group = group(h)
    selected = h.client("coordinator").post("/api/bulk/resolve", json={
        "collection": "planning_groups", "include_ids": [planning_group["id"]]}).json()
    assert selected["count"] == 1
    updated = {**planning_group["definition"], "name": "Bulk parity group"}
    h.command("admin", "bulk.apply", {"item_kind": "planning_group.update", "items": [{
        "target_id": planning_group["id"], "expected_revision": planning_group["revision"],
        "payload": {"definition": updated}}], "reason": reason})
    with transaction(h.app.state.engine) as db:
        latest = db.scalar(select(m.PlanningGroupVersion).where(
            m.PlanningGroupVersion.group_id == planning_group["group_id"]).order_by(m.PlanningGroupVersion.revision.desc()))
        assert latest.department_id == h.seed["department_id"] and latest.definition["name"] == "Bulk parity group"
        latest_id, latest_revision = latest.id, latest.revision
    changed_via_nested_action = h.command("admin", "bulk.apply", {"items": [{
        "target_id": latest_id, "expected_revision": latest_revision,
        "changes": [{"item_kind": "planning_group.update", "payload": {
            "definition": {**updated, "name": "Bulk parity group v3"}}}]}], "reason": reason})
    assert changed_via_nested_action["counts"]["changed"] == 1
    assert changed_via_nested_action["items"][0]["after"]["definition"]["name"] == "Bulk parity group v3"
    h.command("admin", **changed_via_nested_action["undo"])
    with transaction(h.app.state.engine) as db:
        restored = db.scalar(select(m.PlanningGroupVersion).where(
            m.PlanningGroupVersion.group_id == planning_group["group_id"]).order_by(m.PlanningGroupVersion.revision.desc()))
        assert restored.definition["name"] == "Bulk parity group"


def test_bulk_safety_refusal_reaches_the_real_policy_handler(h):
    from .governance_support import identity

    reviewer = identity(h, "bulk_safety_reviewer", ["coordinator", "approver"])
    h.command("admin", "self_approval.grant", {"identity_id": reviewer,
              "actions": ["rule.activate"], "starts_on": "2026-01-01", "ends_on": "2027-01-01",
              "reason": "Synthetic bulk safety review"})
    active = h.policy({"kind": "min_rest", "hours": 12})
    proposal = h.command("bulk_safety_reviewer", "policy.create", {
        "name": "Synthetic weaker rest proposal", "owner": "Synthetic owner",
        "source": "Synthetic bulk safety regression", "starts_on": "2020-01-01",
        "definition": {"severity": "mandatory", "scope": {}, "rule": {"kind": "min_rest", "hours": 8}}})["record"]
    refused = h.command("bulk_safety_reviewer", "bulk.apply", {"items": [{
        "item_kind": "policy.activate", "target_id": proposal["id"], "expected_revision": proposal["revision"],
        "payload": {"replaces_ids": [active["id"]]}}], "reason": "Synthetic bulk safety review"}, status=403)
    assert refused["error"]["code"] == "SELF_APPROVAL"
    assert "weakens a safety rule" in refused["error"]["message"]

"""Permanent parity guards for the bulk registry and its canonical command boundary."""

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import bulk_selection
from apps.api.commands import command_roles
from packages.contracts import schemas as s
from .governance_support import identity, second_department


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

    stale = h.command("admin", "bulk.apply", {"item_kind": "planning_group.update", "items": [{
        "target_id": planning_group["group_id"], "expected_revision": planning_group["revision"],
        "payload": {"definition": {**updated, "name": "Stale overwrite"}}}], "reason": reason}, status=409)
    assert stale["error"]["code"] == "STALE_REVISION"
    with transaction(h.app.state.engine) as db:
        latest = db.scalar(select(m.PlanningGroupVersion).where(
            m.PlanningGroupVersion.group_id == planning_group["group_id"]).order_by(m.PlanningGroupVersion.revision.desc()))
        assert latest.definition["name"] == restored.definition["name"]
        assert latest.revision == restored.revision


def test_bulk_closures_and_planning_groups_reject_cross_department_targets(h):
    other = second_department(h)
    separate_coordinator = identity(h, "separate-coordinator", ["coordinator"], department=other)
    other_type = h.configure("location_types", {"name": "Second department location type", "starts_on": "2020-01-01"}, role="separate-admin")["record"]
    other_location = h.configure("locations", {"name": "Second department location", "location_type_id": other_type["id"], "starts_on": "2020-01-01"}, role="separate-admin")["record"]
    foreign_person = h.configure("people", {"display_name": "Second department planner"}, role="separate-admin")["record"]
    foreign_closure = h.command("separate-admin", "closure.create", {
        "location_id": other_location["id"], "start": "2026-11-10T08:00:00+00:00",
        "end": "2026-11-10T10:00:00+00:00", "reason": "Foreign department closure"})["record"]
    h.command("separate-admin", "planning.settings", {"definition": {
        "coordinator_identity_ids": [separate_coordinator]}, "reason": "Foreign department settings"})
    foreign_group = h.command("separate-admin", "planning_group.create", {"definition": {
        "name": "Foreign department group", "starts_on": "2020-01-01", "membership": {"match": "all", "conditions": [
            {"field": "person_ids", "values": [foreign_person["id"]]}]},
        "owner_identity_ids": [separate_coordinator], "primary_priority": 10},
        "reason": "Foreign department group"})["group"]
    for collection, ident in (("closures", foreign_closure["id"]), ("planning_groups", foreign_group["id"])):
        resolved = h.client("coordinator").post("/api/bulk/resolve", json={
            "collection": collection, "include_ids": [ident]})
        assert resolved.status_code == 200
        assert resolved.json()["count"] == 0
    with transaction(h.app.state.engine) as db:
        closure_revision = db.get(m.LocationClosure, foreign_closure["id"]).revision
        group_revision = db.scalar(select(m.PlanningGroupVersion).where(
            m.PlanningGroupVersion.group_id == foreign_group["group_id"]).order_by(m.PlanningGroupVersion.revision.desc())).revision
    refused = h.command("coordinator", "bulk.apply", {"item_kind": "closure.update", "items": [{
        "target_id": foreign_closure["id"], "expected_revision": closure_revision,
        "payload": {"location_id": other_location["id"], "start": foreign_closure["start"],
                    "end": foreign_closure["end"], "reason": "Cross-department write"}}],
        "reason": "Cross-department write"}, status=404)
    assert refused["error"]["code"] == "NOT_FOUND"
    refused = h.command("admin", "bulk.apply", {"item_kind": "planning_group.update", "items": [{
        "target_id": foreign_group["group_id"], "expected_revision": foreign_group["revision"],
        "payload": {"definition": {**foreign_group["definition"], "name": "Cross-department write"}}}],
        "reason": "Cross-department write"}, status=404)
    assert refused["error"]["code"] == "NOT_FOUND"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.LocationClosure, foreign_closure["id"]).revision == closure_revision
        latest = db.scalar(select(m.PlanningGroupVersion).where(
            m.PlanningGroupVersion.group_id == foreign_group["group_id"]).order_by(m.PlanningGroupVersion.revision.desc()))
        assert latest.definition["name"] == "Foreign department group"
        assert latest.revision == group_revision


def test_bulk_tag_parent_traversal_and_policy_tag_undo(h):
    from .test_events import event

    tag = h.configure("tags", {"name": "Bulk parity shared tag", "labels": ["policies", "events", "department_content"]})["record"]
    policy = h.policy({"kind": "min_rest", "hours": 12})
    event_row = event(h)
    notice = h.configure("department_content", {"name": "Bulk parity notice", "starts_on": "2020-01-01"}, role="coordinator")["record"]
    seeded = h.command("coordinator", "tag.members", {"add": [
        {"kind": "policies", "id": policy["id"]}, {"kind": "events", "id": event_row["id"]},
        {"kind": "department_content", "id": notice["id"]}], "reason": "Bulk parity tag seed"}, tag["id"], tag["revision"])
    for collection, ident in (("policies", policy["id"]), ("events", event_row["id"]), ("department_content", notice["id"])):
        resolved = h.client("coordinator").post("/api/bulk/resolve", json={
            "collection": collection, "parent": {"collection": "tags", "selection": {
                "collection": "tags", "include_ids": [tag["id"]]}}}).json()
        assert ident in {row["id"] for row in resolved["sample"]}
    h.command("coordinator", "tag.members", {"add": [], "remove": [{"kind": "policies", "id": policy["id"]}],
        "reason": "Bulk parity tag action seed"}, tag["id"], seeded["record"]["revision"])
    payload = {"item_kind": "catalogue.update", "selection": {"collection": "policies", "include_ids": [policy["id"]]},
               "changes": [{"action": "tag", "how": "add", "value": [tag["id"]]}], "reason": "Bulk parity tag action"}
    checked = h.client("coordinator").post("/api/commands/preview", json={"kind": "bulk.apply", "payload": payload}).json()
    changed = h.command("coordinator", "bulk.apply", payload, expected_fingerprint=checked["source_fingerprint"])
    assert changed["counts"]["changed"] >= 1
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.TagMember.id).where(m.TagMember.tag_id == tag["id"],
            m.TagMember.kind == "policies", m.TagMember.member_id == policy["id"]))
    h.command("coordinator", **changed["undo"])
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.TagMember.id).where(m.TagMember.tag_id == tag["id"],
            m.TagMember.kind == "policies", m.TagMember.member_id == policy["id"])) is None


def test_bulk_scheduling_fact_family_actions_and_mismatch_refusal(h):
    from .test_bulk_reverse_transitions import fact_payload

    for family in ("person.workload", "person.overtime", "calendar.protection"):
        row = h.command("coordinator", family + ".propose", fact_payload(h, family))["fact"]
        declined = h.command("coordinator", "bulk.apply", {"item_kind": family + ".decline", "items": [{
            "target_id": row["id"], "expected_revision": row["revision"], "payload": {"reason": "Bulk parity decline"}}],
            "reason": "Bulk parity decline"})
        assert declined["counts"]["changed"] == 1
        restored = h.command("coordinator", "bulk.apply", declined["undo"]["payload"])
        assert restored["counts"]["changed"] == 1
        with transaction(h.app.state.engine) as db:
            assert db.get(m.SchedulingFact, row["id"]).status == "proposed"
    workload = h.command("coordinator", "person.workload.propose", fact_payload(h, "person.workload"))["fact"]
    refused = h.command("coordinator", "bulk.apply", {"item_kind": "person.overtime.decline", "items": [{
        "target_id": workload["id"], "expected_revision": workload["revision"], "payload": {"reason": "Wrong family"}}],
        "reason": "Wrong family"}, status=422)
    assert refused["error"]["code"] == "FACT_KIND"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.SchedulingFact, workload["id"]).status == "proposed"


def test_bulk_closure_remove_undo_preserves_reason(h):
    closure = h.command("coordinator", "closure.create", {
        "location_id": h.seed["locations"][0], "start": "2026-11-10T08:00:00+00:00",
        "end": "2026-11-10T10:00:00+00:00", "reason": "Scheduled maintenance"})["record"]
    removed = h.command("coordinator", "bulk.apply", {"item_kind": "closure.remove", "items": [{
        "target_id": closure["id"], "expected_revision": closure["revision"], "payload": {"reason": "Remove closure"}}],
        "reason": "Remove closure"})
    assert removed["counts"]["changed"] == 1
    with transaction(h.app.state.engine) as db:
        assert db.get(m.LocationClosure, closure["id"]) is None
    h.command("coordinator", **removed["undo"])
    with transaction(h.app.state.engine) as db:
        restored = db.scalar(select(m.LocationClosure).where(
            m.LocationClosure.location_id == closure["location_id"],
            m.LocationClosure.reason == "Scheduled maintenance"))
        assert restored is not None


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

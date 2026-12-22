"""Issue 195: per-item draft configuration commands (use default, keep, use all defaults) and their read."""
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import func, select

from apps.api import baseline_manifest, models as m
from apps.api.db import transaction
from apps.api.snapshots import snapshot_inputs
from apps.api.workspace_baselines import capture
from .clock_support import freeze_clock
from .governance_support import identity, retire_rule
from .test_resources_calendars import pool, update

pytestmark = pytest.mark.parametrize("h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)],
                                     indirect=True)
REASON = "Use the department value for this draft"


def items_path(draft):
    return f"/api/workspaces/{draft['id']}/inputs"


def read(h, draft, role="coordinator"):
    return h.get(role, items_path(draft))


def row(preview, item):
    return next((entry for entry in preview["items"] if entry["item"] == item), None)


def command(h, kind, payload, draft, revision=None, status=200, role="coordinator"):
    return h.command(role, f"workspace.input.{kind}", payload, draft["id"],
                     draft["revision"] if revision is None else revision, status=status)


def stored(h, draft):
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        baselines = db.execute(select(m.WorkspaceBaseline.id, m.WorkspaceBaseline.payload_hash)
                               .where(m.WorkspaceBaseline.workspace_id == workspace.id)
                               .order_by(m.WorkspaceBaseline.workspace_revision)).all()
        changes = db.scalar(select(func.count()).select_from(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id))
        return {"revision": workspace.revision, "content_revision": workspace.content_revision,
                "entries": workspace.input_entries, "rule_adjustments": workspace.rule_adjustments,
                "target_overrides": workspace.target_overrides, "baselines": [tuple(b) for b in baselines],
                "changes": changes}


def audit(h, draft, action):
    with transaction(h.app.state.engine) as db:
        return db.execute(select(m.AuditEvent.detail, m.AuditEvent.reason).where(
            m.AuditEvent.target_id == draft["id"], m.AuditEvent.action == f"workspace.input.{action}")
            .order_by(m.AuditEvent.created_at)).all()


def two_department_changes(h):
    """A pool (duties, safety) and a category (duties) captured, then both changed by the department."""
    resource = pool(h, capacity=2)
    category = h.configure("categories", {"name": "Synthetic captured rank", "starts_on": "2020-01-01"})["record"]
    draft = h.workspace("Per-item defaults")
    update(h, "resource_pools", resource, capacity=3)
    update(h, "categories", category, name="Synthetic renamed rank")
    return draft, f"resource_pools.{resource['id']}", f"categories.{category['id']}"


def set_generation_defaults(h, value):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed["department_id"]).generation_defaults = value


def test_one_item_use_default_changes_only_that_item_and_is_one_audited_undo_step(h):
    draft, pool_item, category_item = two_department_changes(h)
    preview = read(h, draft)
    assert not preview["read_only"]
    pooled, ranked = row(preview, pool_item), row(preview, category_item)
    assert pooled["status"] == ranked["status"] == "department"
    assert pooled["default_changed"] and pooled["differs_from_default"] and pooled["safety"]
    assert not ranked["safety"] and ranked["groups"] == ["duties"]
    assert preview["groups"]["duties"]["default_changed"] == 2
    ident = pool_item.split(".")[1]
    assert h.snapshot(draft)["categories"][category_item.split(".")[1]]["name"] == "Synthetic captured rank"
    before = stored(h, draft)

    # A safety item needs a reason under the default department settings.
    refused = command(h, "use_default", {"items": [pool_item], "comparison_hash": pooled["comparison_hash"]},
                      draft, status=422)
    assert refused["error"]["code"] == "REASON_REQUIRED"
    reply = command(h, "use_default", {"items": [pool_item], "comparison_hash": pooled["comparison_hash"],
                                       "reason": REASON}, draft)
    assert reply["workspace"]["revision"] == draft["revision"] + 1
    assert reply["baseline"]["id"] == preview["baseline"]["id"] and reply["snapshot_hash"] == preview["baseline_hash"]
    [touched] = reply["items"]
    assert touched["item"] == pool_item and touched["status"] == "unchanged" and not touched["default_changed"]
    assert reply["groups"]["duties"]["default_changed"] == 1
    assert "health" in reply and "issues" in reply
    after = stored(h, draft)
    assert after["content_revision"] == before["content_revision"] + 1 and after["changes"] == before["changes"] + 1
    [entry] = after["entries"]
    assert entry["item"] == pool_item and entry["action"] == "use_default" and entry["value"]["capacity"] == 3
    assert entry["department_hash"] == pooled["department_hash"] and entry["reason"] == REASON
    snapshot = h.snapshot(draft)
    assert snapshot["resource_pools"][ident]["capacity"] == 3
    assert snapshot["categories"][category_item.split(".")[1]]["name"] == "Synthetic captured rank"
    now = read(h, draft)
    assert row(now, pool_item) is None and row(now, category_item)["status"] == "department"
    [(detail, reason)] = audit(h, draft, "use_default")
    assert reason == REASON
    assert detail["input_change"]["selection"] == {"items": [pool_item]}
    assert detail["input_change"]["items"] == [{"item": pool_item, "before": pooled["draft_hash"],
                                                "after": pooled["department_hash"]}]
    assert all(set(change) == {"item", "before", "after"} for change in detail["input_change"]["items"])


def test_group_use_default_changes_one_group_and_shared_generation_defaults_appear_once(h):
    set_generation_defaults(h, {"mode": "fill_gaps", "scoring": {"wish_debt_cap": 2}})
    resource = pool(h, capacity=2)
    draft = h.workspace("Group defaults")
    update(h, "resource_pools", resource, capacity=3)
    set_generation_defaults(h, {"mode": "rebalance", "scoring": {"wish_debt_cap": 7}})
    preview = read(h, draft)
    shared = [entry for entry in preview["items"] if entry["item"] == "departments.generation_defaults"]
    assert len(shared) == 1 and shared[0]["groups"] == ["score", "auto"]
    assert preview["groups"]["score"]["default_changed"] == preview["groups"]["auto"]["default_changed"] == 1
    assert preview["groups"]["score"]["comparison_hash"] == preview["groups"]["auto"]["comparison_hash"]
    reply = command(h, "use_default", {"group": "score", "comparison_hash": preview["groups"]["score"]["comparison_hash"]},
                    draft)
    assert reply["groups"]["score"]["changed"] == reply["groups"]["auto"]["changed"] == 0
    now = read(h, draft)
    assert row(now, "departments.generation_defaults") is None
    assert row(now, f"resource_pools.{resource['id']}")["status"] == "department"
    snapshot = h.snapshot(h.detail(draft)["workspace"])
    assert snapshot["department"]["generation_defaults"]["mode"] == "rebalance"
    assert snapshot["resource_pools"][resource["id"]]["capacity"] == 2
    with transaction(h.app.state.engine) as db:
        from apps.api.workspace_baselines import workspace_generation_defaults
        workspace = db.get(m.Workspace, draft["id"])
        assert workspace_generation_defaults(db, workspace, db.get(m.Department, workspace.department_id))["mode"] == "rebalance"


def test_use_all_defaults_captures_again_clears_entries_and_keeps_rota_rules(h):
    rule = h.policy({"kind": "max_hours", "hours": 12, "window_days": 7})
    draft, pool_item, category_item = two_department_changes(h)
    own = h.policy({"kind": "max_hours", "hours": 30, "window_days": 7}, workspace_id=draft["id"])
    draft = h.detail(draft)["workspace"]
    draft = h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "off",
                      "reason": "Rule paused for this rota"}, draft["id"], draft["revision"])["workspace"]
    preview = read(h, draft)
    draft = command(h, "use_default", {"items": [pool_item], "comparison_hash": row(preview, pool_item)["comparison_hash"],
                                       "reason": REASON}, draft)["workspace"]
    before = stored(h, draft)
    assert before["entries"]
    preview = read(h, draft)
    assert row(preview, f"policies.{own['id']}") is None, "a rota's own rules have no default"
    refused = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"]}, draft, status=422)
    assert refused["error"]["code"] == "REASON_REQUIRED"
    reply = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft)
    after = stored(h, draft)
    assert after["entries"] is None
    assert after["rule_adjustments"] == before["rule_adjustments"] and after["target_overrides"] == before["target_overrides"]
    assert len(after["baselines"]) == len(before["baselines"]) + 1
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, draft["id"])
        fresh = capture(db, workspace, h.seed["identities"]["coordinator"], None, workspace_revision=workspace.revision + 1,
                        payload=snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"])))
        assert fresh.payload_hash == after["baselines"][-1][1] == reply["snapshot_hash"]
        db.rollback()
    assert read(h, reply["workspace"])["items"] == []
    snapshot = h.snapshot(reply["workspace"])
    assert snapshot["categories"][category_item.split(".")[1]]["name"] == "Synthetic renamed rank"
    assert own["id"] in {policy["id"] for policy in snapshot["policies"]}
    assert rule["id"] not in {policy["id"] for policy in snapshot["policies"]}, "the rota still switches it off"
    [(detail, reason)] = audit(h, draft, "use_all_defaults")
    assert reason == REASON and detail["input_change"]["selection"] == {"all": True}


def evidence(h, draft):
    """Per baseline of the draft, oldest first: its evidence rows without their ids, the stored rows, the hash and whether
    the product's own check accepts them. None for a baseline without a manifest."""
    row = m.WorkspaceBaselineDependency
    found = []
    with transaction(h.app.state.engine) as db:
        for ident, _ in stored(h, draft)["baselines"]:
            manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(m.WorkspaceBaselineManifest.baseline_id == ident))
            if manifest is None:
                found.append(None)
                continue
            rows = [dict(value) for value in db.execute(select(row.__table__).where(row.manifest_id == manifest.id)
                                                        .order_by(row.source, row.entity_kind, row.entity_id)).mappings()]
            content = [{key: value for key, value in value.items() if key not in {"id", "manifest_id", "created_at"}}
                       for value in rows]
            found.append({"content": content, "rows": rows, "hash": manifest.manifest_hash, "counts": manifest.source_counts,
                          "complete": manifest.completeness == "complete" and manifest.dependency_count == len(rows) > 0,
                          "intact": baseline_manifest.manifest_is_intact(db, manifest)})
    return found


def step(h, draft, kind):
    return h.command("coordinator", f"workspace.{kind}", {"reason": f"Synthetic {kind}"}, draft["id"],
                     draft["revision"])["workspace"]


def take_all_defaults(h, draft):
    preview = read(h, draft)
    return command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "reason": REASON,
                                           "comparison_hash": preview["comparison_hash"]}, draft)["workspace"]


def test_undo_and_redo_of_use_all_defaults_carry_the_evidence_of_the_baseline_they_restore(h):
    draft, *_ = two_department_changes(h)
    draft = take_all_defaults(h, draft)
    earlier, captured = history = evidence(h, draft)
    assert earlier["content"] != captured["content"] and earlier["hash"] != captured["hash"]
    for kind, source in (("undo", earlier), ("redo", captured)):
        draft = step(h, draft, kind)
        *before, latest = evidence(h, draft)
        assert before == history, "the earlier baselines' evidence is history and never changes"
        assert latest["complete"] and latest["intact"]
        assert {key: latest[key] for key in ("content", "hash", "counts")} == {
            key: source[key] for key in ("content", "hash", "counts")}
        page = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies?limit=500")
        assert page["total"] == len(source["rows"]) and page["manifest"]["manifest_hash"] == source["hash"]
        history = [*before, latest]
    assert all(found["complete"] and found["intact"] for found in history)


def test_a_baseline_from_before_manifests_is_restored_without_one(h, monkeypatch):
    with monkeypatch.context() as patch:
        patch.setattr(baseline_manifest, "capture_manifest", lambda *_: None)
        draft, *_ = two_department_changes(h)
    original = stored(h, draft)["baselines"][-1][1]
    draft = step(h, take_all_defaults(h, draft), "undo")
    assert stored(h, draft)["baselines"][-1][1] == original
    earlier, captured, restored = evidence(h, draft)
    assert earlier is None and captured["intact"] and restored is None
    page = h.get("coordinator", f"/api/workspaces/{draft['id']}/baseline/dependencies")
    assert (page["items"], page["total"], page["manifest"]) == ([], 0, None)


def test_a_changed_missing_or_added_evidence_row_fails_the_manifest_check(h, monkeypatch):
    draft = h.workspace("Synthetic evidence check")
    with transaction(h.app.state.engine) as db:
        manifest = db.scalar(select(m.WorkspaceBaselineManifest).where(m.WorkspaceBaselineManifest.workspace_id == draft["id"]))
        rows = baseline_manifest._evidence(db, manifest)
        # The forms the database could change: no field list, a list of fields, and no history record.
        assert {type(row["field_scope"]) for row in rows} == {type(None), list} and None in {row["history_id"] for row in rows}

        def intact(found):
            monkeypatch.setattr(baseline_manifest, "_evidence", lambda *_: found)
            return baseline_manifest.manifest_is_intact(db, manifest)

        assert intact(rows) and intact(rows[::-1]), "the order of the rows says nothing"
        for name, value in (("row_hash", "0" * 64), ("entity_revision", 99), ("mode", "derived"), ("field_scope", ["added"])):
            assert not intact([{**rows[0], name: value}, *rows[1:]]) or rows[0][name] == value, name
        assert not intact(rows[1:])
        assert not intact([*rows, {**rows[0], "entity_id": "added"}])


def test_a_generation_snapshot_is_held_to_the_manifest_it_names(h):
    from apps.api.errors import Problem
    from apps.api.workspace_baselines import baseline_reference, latest, verify_generation_snapshot

    draft = step(h, take_all_defaults(h, two_department_changes(h)[0]), "undo")  # the latest baseline is a copy
    with transaction(h.app.state.engine) as db:
        workspace, baseline = db.get(m.Workspace, draft["id"]), latest(db, draft["id"])
        summary = baseline_manifest.baseline_manifest_summary(baseline)
        snapshot = lambda manifest: {"baseline": {**baseline_reference(baseline), "manifest": manifest}}
        assert verify_generation_snapshot(db, workspace, snapshot(summary)).id == baseline.id
        with pytest.raises(Problem, match="no longer matches its reference") as refused:
            verify_generation_snapshot(db, workspace, snapshot({**summary, "manifest_hash": "0" * 64}))
        assert refused.value.code == "BASELINE_INVALID"


def test_undo_and_redo_restore_entries_keep_state_and_baseline_exactly(h):
    draft, pool_item, category_item = two_department_changes(h)
    original = stored(h, draft)

    def undo_redo(workspace, expected_before, expected_after):
        undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the configuration change"},
                           workspace["id"], workspace["revision"])["workspace"]
        state = stored(h, undone)
        assert state["entries"] == expected_before["entries"]
        assert state["baselines"][-1][1] == expected_before["baselines"][-1][1]
        redone = h.command("coordinator", "workspace.redo", {"reason": "Redo the configuration change"},
                           undone["id"], undone["revision"])["workspace"]
        state = stored(h, redone)
        assert state["entries"] == expected_after["entries"]
        assert state["baselines"][-1][1] == expected_after["baselines"][-1][1]
        return redone

    preview = read(h, draft)
    draft = command(h, "use_default", {"items": [pool_item], "comparison_hash": row(preview, pool_item)["comparison_hash"],
                                       "reason": REASON}, draft)["workspace"]
    used = stored(h, draft)
    draft = undo_redo(draft, original, used)

    preview = read(h, draft)
    draft = command(h, "keep", {"items": [category_item], "comparison_hash": row(preview, category_item)["comparison_hash"]},
                    draft)["workspace"]
    kept = stored(h, draft)
    assert kept["content_revision"] == used["content_revision"] + 2, "use default, its undo and redo; keep is content-free"
    assert row(read(h, draft), category_item)["kept"]
    draft = undo_redo(draft, used, kept)
    assert row(read(h, draft), category_item)["kept"]

    preview = read(h, draft)
    draft = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft)["workspace"]
    captured = stored(h, draft)
    assert captured["entries"] is None and captured["baselines"][-1][1] != kept["baselines"][-1][1]
    draft = undo_redo(draft, kept, captured)
    restored = h.command("coordinator", "workspace.undo", {"reason": "Undo use all defaults"},
                         draft["id"], draft["revision"])["workspace"]
    state = stored(h, restored)
    assert state["entries"] == kept["entries"] and state["baselines"][-1][1] == kept["baselines"][-1][1]
    assert row(read(h, restored), category_item)["kept"]


def test_keep_holds_until_a_further_department_change_and_undo_clears_it(h):
    category = h.configure("categories", {"name": "Synthetic kept rank", "starts_on": "2020-01-01"})["record"]
    draft = h.workspace("Keep visibility")
    category = update(h, "categories", category, name="Synthetic first rename")
    item = f"categories.{category['id']}"
    preview = read(h, draft)
    first = row(preview, item)
    reply = command(h, "keep", {"items": [item], "comparison_hash": first["comparison_hash"]}, draft)
    [(detail, _)] = audit(h, draft, "keep")
    assert detail["input_change"]["selection"] == {"items": [item]}
    assert detail["input_change"]["items"] == [{"item": item, "before": first["draft_hash"],
                                                "after": first["draft_hash"]}]
    kept = row(read(h, reply["workspace"]), item)
    assert kept["kept"] and not kept["default_changed"] and kept["status"] == "kept" and kept["differs_from_default"]
    assert h.snapshot(reply["workspace"])["categories"][category["id"]]["name"] == "Synthetic kept rank"
    assert stored(h, draft)["content_revision"] == draft["content_revision"]
    update(h, "categories", category, name="Synthetic second rename")
    again = row(read(h, reply["workspace"]), item)
    assert again["default_changed"] and not again["kept"] and again["status"] == "department"
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo keep"}, draft["id"],
                       reply["workspace"]["revision"])["workspace"]
    assert stored(h, undone)["entries"] is None
    assert row(read(h, undone), item)["default_changed"]


def test_old_revisions_and_department_changes_after_the_read_are_refused(h):
    draft, pool_item, category_item = two_department_changes(h)
    preview = read(h, draft)
    payload = {"items": [category_item], "comparison_hash": row(preview, category_item)["comparison_hash"]}
    stale = command(h, "keep", payload, draft, revision=draft["revision"] + 1, status=409)
    assert stale["error"]["code"] == "STALE_REVISION"
    category = next(r for r in h.get("admin", "/api/catalogues")["categories"] if r["id"] == category_item.split(".")[1])
    update(h, "categories", category, name="Synthetic rename after the read")
    moved = command(h, "keep", payload, draft, status=409)
    assert moved["error"]["code"] == "STALE_BASELINE"
    refused = command(h, "use_all_defaults", {"baseline_hash": "0" * 64, "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft, status=409)
    assert refused["error"]["code"] == "STALE_BASELINE"
    assert stored(h, draft)["entries"] is None


def test_selection_identity_and_limit_refusals(h):
    draft, pool_item, category_item = two_department_changes(h)
    preview = read(h, draft)
    token = row(preview, category_item)["comparison_hash"]
    for payload, code in (
            ({"comparison_hash": token}, "SELECTION_REQUIRED"),
            ({"items": [category_item], "group": "duties", "comparison_hash": token}, "SELECTION_REQUIRED"),
            ({"items": ["people." + h.seed["people"][0]], "comparison_hash": token}, "INVALID_INPUT_ITEM"),
            ({"items": ["departments.swap_offer_window_days"], "comparison_hash": token}, "INVALID_INPUT_ITEM"),
            ({"items": ["categories.not a key"], "comparison_hash": token}, "INVALID_INPUT_ITEM"),
            ({"items": [category_item] * 2, "comparison_hash": token}, "INVALID_INPUT_ITEM"),
            ({"items": [f"x.{n}" for n in range(201)], "comparison_hash": token}, "INVALID_INPUT_ITEM")):
        refused = command(h, "use_default", payload, draft, status=422)
        assert refused["error"]["code"] == code, payload
    missing = command(h, "use_default", {"items": ["categories." + h.seed["department_id"]], "comparison_hash": token},
                      draft, status=409)
    assert missing["error"]["code"] == "INPUT_ITEM_MISSING"
    nothing = command(h, "keep", {"group": "rules", "comparison_hash": preview["groups"]["rules"]["comparison_hash"]},
                      draft, status=409)
    assert nothing["error"]["code"] == "INPUT_ITEM_MISSING"
    from packages.contracts import schemas as s
    limit = s.DRAFT_CONFIG_LIMITS["entries"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, draft["id"]).input_entries = [
            {"item": f"categories.{n:08d}", "action": "keep", "department_hash": "0" * 64} for n in range(limit)]
    full = command(h, "keep", {"items": [category_item], "comparison_hash": token}, draft, status=409)
    assert full["error"]["code"] == "INPUT_ENTRY_LIMIT" and full["error"]["details"] == {"limit": limit}


def test_staff_are_refused_and_a_viewer_who_cannot_edit_reads_only(h):
    from apps.api.services.workspace_access import append_access

    draft, pool_item, category_item = two_department_changes(h)
    preview = read(h, draft)
    assert h.get("staff", items_path(draft), status=403)["error"]["code"] == "FORBIDDEN"
    h.command("staff", "workspace.input.keep", {"group": "duties", "comparison_hash": preview["comparison_hash"]},
              draft["id"], draft["revision"], status=403)
    h.command("staff", "workspace.input.preview", {}, draft["id"], status=403)
    identity(h, "other_coordinator", ["coordinator"])
    with transaction(h.app.state.engine, write=True) as db:
        from apps.api.auth import authenticate
        actor = authenticate(db, h.client("coordinator").cookies.get("rota_session"), settings=h.settings)
        workspace = db.get(m.Workspace, draft["id"])
        append_access(db, actor, workspace, "shared", "sandbox", "Synthetic sandbox sharing")
        revision = workspace.revision
    viewer = read(h, draft, role="other_coordinator")
    assert viewer["read_only"] and viewer["items"] == preview["items"]
    assert h.command("other_coordinator", "workspace.input.preview", {}, draft["id"]) == viewer
    denied = h.command("other_coordinator", "workspace.input.keep",
                       {"group": "duties", "comparison_hash": viewer["groups"]["duties"]["comparison_hash"]},
                       draft["id"], revision, status=403)
    assert denied["error"]["code"] == "DRAFT_OWNER_ONLY"


def test_adopting_a_rule_version_without_an_adjusted_rule_is_refused(h):
    rule = h.policy({"kind": "max_hours", "hours": 12, "window_days": 7})
    draft = h.workspace("Stale adjustment")
    draft = h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "off",
                      "reason": "Rule paused for this rota"}, draft["id"], draft["revision"])["workspace"]
    retire_rule(h, rule, "Synthetic retirement")
    item = f"policies.{rule['id']}"
    preview = read(h, draft)
    entry = row(preview, item)
    assert entry and entry["status"] == "department"
    refused = command(h, "use_default", {"items": [item], "comparison_hash": entry["comparison_hash"]}, draft, status=409)
    assert refused["error"]["code"] == "ADJUSTMENT_STALE"
    assert [stale["policy_id"] for stale in refused["error"]["details"]["adjustments"]] == [rule["id"]]
    refused = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft,
                      status=409)
    assert refused["error"]["code"] == "ADJUSTMENT_STALE"
    assert stored(h, draft)["entries"] is None


def needs_approval(h, use_default="needs_approval", **window):
    """An active department draft settings version that asks for approval before a draft adopts a safety default."""
    with transaction(h.app.state.engine, write=True) as db:
        S = m.DepartmentDraftSettings
        revision = db.scalar(select(func.max(S.revision)).where(S.department_id == h.seed["department_id"])) or 0
        approver = h.seed["identities"]["approver"]
        db.add(S(department_id=h.seed["department_id"], revision=revision + 1, status="active",
                 safety_use_default=use_default, actor_id=approver, proposed_by=approver, approved_by=approver,
                 approved_at=m.now(), reason="Synthetic safety default approval",
                 **{"starts_on": date(2020, 1, 1), **window}))


def loosened_rest_rule(h):
    """A minimum rest rule captured by a new draft, then loosened by the department."""
    from .test_mandatory_safety_rules import _rewrite_safety_rule, _safety_change
    from .test_rule_safety_audit import safety_policy

    policy = safety_policy(h, "min_rest")
    draft = h.workspace("Safety default draft")
    _rewrite_safety_rule(h, policy["id"], _safety_change("min_rest", h.seed["people"][0], looser=True))
    return draft, f"policies.{policy['id']}"


def refused_for_safety(reply, items):
    assert reply["error"]["code"] == "SAFETY_RULE" and reply["error"]["details"] == {"items": items}


def test_refresh_passes_the_same_safety_gate_as_the_item_commands(h):
    draft, item = loosened_rest_rule(h)
    needs_approval(h)
    before = stored(h, draft)
    preview = h.command("coordinator", "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    refused = h.command("coordinator", "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": {source: "use_department" for source in preview["conflicts"]},
        "reason": "Refresh after the department rule changed"}, draft["id"], draft["revision"], status=409)
    refused_for_safety(refused, [item])
    assert stored(h, draft)["baselines"] == before["baselines"]


def test_a_changed_date_set_in_a_safety_rule_scope_needs_approval_on_every_reset(h):
    from .test_date_sets_api import change, date_set, entry

    tuesday = date_set(h, name="Synthetic protected days",
                       entries=[entry(first_day="2026-10-06", last_day="2026-10-06")])
    rule = h.policy({"kind": "restriction"}, {"conditions": {"conditions": [
        {"field": "date_set_ids", "values": [tuesday["id"]], "entry_names": ["Public holiday"]}]}})
    draft = h.workspace("Scoped safety reset")
    change(h, tuesday, "entry.update",
           entry={**tuesday["entries"][0], "first_day": "2026-10-07", "last_day": "2026-10-07"})
    needs_approval(h)
    item = f"date_sets.{tuesday['id']}"
    preview = read(h, draft)
    found = row(preview, item)
    assert found["default_changed"] and not found["safety"], "the date set itself is ordinary configuration"
    for kind, payload in (
            ("use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}),
            ("use_default", {"group": "calendars", "comparison_hash": preview["groups"]["calendars"]["comparison_hash"]}),
            ("use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"]})):
        refused_for_safety(command(h, kind, {**payload, "reason": REASON}, draft, status=409),
                           [f"policies.{rule['id']}"])
    assert stored(h, draft)["entries"] is None


def test_redo_rechecks_the_safety_setting_in_force_at_redo(h):
    draft, item = loosened_rest_rule(h)
    found = row(read(h, draft), item)
    draft = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                       "reason": REASON}, draft)["workspace"]
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the safety default"},
                       draft["id"], draft["revision"])["workspace"]
    needs_approval(h)
    refused = h.command("coordinator", "workspace.redo", {"reason": "Redo the safety default"},
                        undone["id"], undone["revision"], status=409)
    refused_for_safety(refused, [item])
    assert stored(h, undone)["entries"] is None


def test_the_item_read_holds_converted_rules_whose_bindings_have_no_id(h):
    from .test_rule_catalogue_v2_api import proposed

    source = h.policy({"kind": "max_duties", "maximum": 5, "window": "week"})
    proposal = proposed(h)
    h.command("approver", "rule.catalogue.activate", {"reason": "Independent conversion review"},
              proposal["id"], proposal["revision"])
    draft = h.workspace("Converted rules")
    with transaction(h.app.state.engine) as db:
        current = snapshot_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))
    bindings = [binding for binding in current["source_bindings"] if binding["source_policy_id"] == source["id"]]
    assert bindings and all("id" not in binding for binding in bindings), "the stored binding shape has no id"
    assert source["id"] in {policy["id"] for policy in current["policies"]}
    preview = read(h, draft)
    assert preview["groups"]["rules"]["changed"] == 0


def test_workspace_records_never_carry_raw_configuration_entries(h):
    draft, pool_item, _ = two_department_changes(h)
    found = row(read(h, draft), pool_item)
    reply = command(h, "use_default", {"items": [pool_item], "comparison_hash": found["comparison_hash"],
                                       "reason": REASON}, draft)
    assert stored(h, draft)["entries"]
    assert "input_entries" not in reply["workspace"]
    assert "input_entries" not in h.detail(reply["workspace"])["workspace"]


def test_a_group_editor_cannot_replace_an_integrated_rotas_baseline(h):
    from .test_planning_groups_drafts import integrated

    workspace, _, _ = integrated(h)
    before = stored(h, workspace)
    assert before["entries"] is None
    preview = read(h, workspace)
    refused = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON},
                      workspace, status=403)
    assert refused["error"]["code"] == "ROTA_COORDINATOR_ONLY"
    assert stored(h, workspace)["baselines"] == before["baselines"]
    command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON}, workspace,
            role="admin")
    assert len(stored(h, workspace)["baselines"]) == len(before["baselines"]) + 1


def test_a_fork_keeps_entries_only_for_the_groups_it_captures(h):
    set_generation_defaults(h, {"mode": "fill_gaps", "scoring": {"wish_debt_cap": 2}})
    resource = pool(h, capacity=2)
    source = h.workspace("Fork source")
    update(h, "resource_pools", resource, capacity=3)
    set_generation_defaults(h, {"mode": "rebalance", "scoring": {"wish_debt_cap": 7}})
    pool_item = f"resource_pools.{resource['id']}"
    for item in ("departments.generation_defaults", pool_item):
        found = row(read(h, source), item)
        source = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                            "reason": REASON}, source)["workspace"]
    assert {entry["item"] for entry in stored(h, source)["entries"]} == {"departments.generation_defaults", pool_item}
    fork = h.command("coordinator", "workspace.create", {
        "name": "Fork without score or auto", "starts_on": source["starts_on"], "ends_on": source["ends_on"],
        "purpose": "sandbox", "visibility": "private",
        "fork_from": {"workspace_id": source["id"], "revision": source["revision"]},
        "baseline": {"mode": "custom", "sources": ["duties", "calendars", "rules", "display"]}})["workspace"]
    assert [entry["item"] for entry in stored(h, fork)["entries"]] == [pool_item]


def test_a_retired_safety_rule_needs_approval_on_every_reset(h):
    safety = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Retired safety rule under approval")
    retire_rule(h, safety, "Synthetic safety retirement")
    needs_approval(h)
    item = f"policies.{safety['id']}"
    before = stored(h, draft)
    preview = read(h, draft)
    refused_for_safety(command(h, "use_default", {"items": [item], "comparison_hash": row(preview, item)["comparison_hash"],
                                                  "reason": REASON}, draft, status=409), [item])
    refused_for_safety(command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON},
                               draft, status=409), [item])
    assert stored(h, draft)["baselines"] == before["baselines"]


def test_draft_settings_start_and_end_at_organisation_local_midnight(h, monkeypatch):
    from apps.api.services.workspace_inputs import draft_settings

    needs_approval(h, starts_on=date(2026, 3, 10), ends_on=date(2026, 3, 12))
    with transaction(h.app.state.engine) as db:
        zone = ZoneInfo(db.get(m.Organisation, h.seed["organisation_id"]).timezone)
    for day, clock, expected in ((date(2026, 3, 9), time(23, 59, 59), "allowed"),
                                 (date(2026, 3, 10), time(0), "needs_approval"),
                                 (date(2026, 3, 11), time(23, 59, 59), "needs_approval"),
                                 (date(2026, 3, 12), time(0), "allowed")):
        freeze_clock(monkeypatch, datetime.combine(day, clock, zone))
        with transaction(h.app.state.engine) as db:
            assert draft_settings(db, h.seed["department_id"])["safety_use_default"] == expected, (day, clock)


def refresh_baseline(h, draft, *, role="coordinator", status=200):
    preview = h.command(role, "workspace.baseline.refresh.preview", {}, draft["id"], draft["revision"])
    return h.command(role, "workspace.baseline.refresh.apply", {
        "expected_baseline_hash": preview["baseline"]["snapshot_hash"],
        "expected_comparison_hash": preview["comparison_hash"],
        "decisions": dict.fromkeys(preview["conflicts"], "use_department"),
        "reason": "Refresh the reviewed department defaults",
    }, draft["id"], draft["revision"], status=status)


def use_item_default(h, draft, item, *, status=200):
    found = row(read(h, draft), item)
    assert found is not None and found["default_changed"], item
    return command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                       "reason": REASON}, draft, status=status)


@pytest.mark.parametrize("redo", [False, True], ids=["reset", "redo"])
def test_safety_scope_uses_skills_granted_after_capture(h, redo):
    from packages.domain.validation import evaluate, finding_observations

    person = h.seed["people"][0]
    skill = h.configure("capabilities", {"name": "Synthetic restricted skill", "starts_on": "2020-01-01"})["record"]
    scope = {"conditions": {"conditions": [{"field": "capability_ids", "values": [skill["id"]]}]}}
    policy = h.policy({"kind": "restriction"}, scope)
    draft = h.shift(h.workspace("Restricted skill after capture"), people=[person])["workspace"]
    h.command("credentialer", "grant.create", {"person_id": person, "capability_id": skill["id"],
        "starts_on": "2020-01-01", "evidence": "Synthetic qualification granted after capture"})
    update(h, "capabilities", skill, ends_on="2026-10-04")
    item = f"capabilities.{skill['id']}"
    if redo:
        draft = use_item_default(h, draft, item)["workspace"]
        draft = h.command("coordinator", "workspace.undo", {"reason": "Undo the skill reset"},
                          draft["id"], draft["revision"])["workspace"]

    before = stored(h, draft)
    assert any(finding.get("rule_id") == policy["id"] and finding["code"] == "RESTRICTION"
               and finding["severity"] == "error" for finding in finding_observations(evaluate(h.snapshot(draft))))
    needs_approval(h)
    if redo:
        reply = h.command("coordinator", "workspace.redo", {"reason": "Redo the skill reset"},
                          draft["id"], draft["revision"], status=409)
    else:
        reply = use_item_default(h, draft, item, status=409)
    refused_for_safety(reply, [f"policies.{policy['id']}"])
    assert stored(h, draft) == before


def test_refresh_cuts_undo_history_before_entries_can_change_baselines(h):
    from .test_mandatory_safety_rules import _rewrite_safety_rule

    policy = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Rest defaults across a refresh")
    item = f"policies.{policy['id']}"

    def rest(hours):
        _rewrite_safety_rule(h, policy["id"], lambda definition: {
            **definition, "rule": {**definition["rule"], "hours": hours}})

    for hours in (8, 14):
        rest(hours)
        draft = use_item_default(h, draft, item)["workspace"]
    rest(13)
    draft = refresh_baseline(h, draft)["workspace"]
    rest(10)
    needs_approval(h)

    before = stored(h, draft)
    reply = h.command("coordinator", "workspace.undo", {"reason": "Undo the last item reset"},
                      draft["id"], draft["revision"], status=409)
    assert reply["error"]["code"] == "NO_UNDO"
    assert stored(h, draft) == before
    rules = h.snapshot(draft)["policies"]
    assert any(rule["id"] == policy["id"] and rule["definition"]["rule"]["hours"] == 13 for rule in rules)
    assert not h.detail(draft)["workspace"]["can_undo"]

    edited = h.shift(draft, people=[])["workspace"]
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the post-refresh session"},
                       edited["id"], edited["revision"])["workspace"]
    assert not undone["can_undo"]
    assert h.detail(undone)["shifts"] == []


def test_a_group_editor_cannot_apply_a_legacy_refresh_to_the_integrated_rota(h):
    from .test_planning_groups_drafts import integrated

    category = h.configure("categories", {"name": "Synthetic captured category", "starts_on": "2020-01-01"})["record"]
    draft, _, _ = integrated(h)
    update(h, "categories", category, name="Synthetic renamed category")

    before = stored(h, draft)
    reply = refresh_baseline(h, draft, status=403)
    assert reply["error"]["code"] == "ROTA_COORDINATOR_ONLY"
    assert stored(h, draft) == before
    applied = refresh_baseline(h, draft, role="admin")
    assert applied["baseline"]["id"] != before["baselines"][-1][0]


def test_legacy_refresh_cannot_adopt_a_retired_safety_rule_under_allowed(h):
    policy = h.policy({"kind": "min_rest", "hours": 12})
    draft = h.workspace("Retired safety default under allowed")
    retire_rule(h, policy, "Synthetic independently approved rule retirement")
    before = stored(h, draft)

    refused_for_safety(refresh_baseline(h, draft, status=409), [f"policies.{policy['id']}"])
    assert stored(h, draft) == before
    preview = read(h, draft)
    reset = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft)
    assert policy["id"] not in {rule["id"] for rule in h.snapshot(reset["workspace"])["policies"]}


def test_catalogue_conversion_is_a_selectable_draft_item(h):
    from .test_rule_catalogue_v2_api import proposed

    h.policy({"kind": "max_duties", "maximum": 5, "window": "week"})
    draft = h.workspace("Before catalogue conversion approval")
    proposal = proposed(h)
    item = f"catalogue_conversions.{proposal['id']}"
    assert row(read(h, draft), item) is None
    h.command("approver", "rule.catalogue.activate", {"reason": "Independent conversion review"},
              proposal["id"], proposal["revision"])

    applied = use_item_default(h, draft, item)
    [entry] = stored(h, draft)["entries"]
    assert entry["item"] == item and entry["value"]["status"] == "active"
    assert {"plan", "proof", "manifest"}.isdisjoint(entry["value"])
    assert row(read(h, applied["workspace"]), item) is None


def test_use_all_defaults_is_bound_to_the_department_values_the_user_reviewed(h):
    safety = h.policy({"kind": "min_rest", "hours": 12})
    category = h.configure("categories", {"name": "Synthetic reviewed rank", "starts_on": "2020-01-01"})["record"]
    draft = h.workspace("Reviewed full reset")
    before = stored(h, draft)

    def reviewed():
        preview = read(h, draft)
        return {"baseline_hash": preview["baseline_hash"], "comparison_hash": preview["comparison_hash"],
                "reason": REASON}

    for change in (lambda: update(h, "categories", category, name="Synthetic rename after the read"),
                   lambda: retire_rule(h, safety, "Synthetic safety retirement after the read")):
        payload = reviewed()
        change()
        stale = command(h, "use_all_defaults", payload, draft, status=409)
        assert stale["error"]["code"] == "STALE_BASELINE"
        assert stale["error"]["details"] == {"comparison_hash": read(h, draft)["comparison_hash"]}
        assert stored(h, draft) == before
    reply = command(h, "use_all_defaults", reviewed(), draft)
    snapshot = h.snapshot(reply["workspace"])
    assert snapshot["categories"][category["id"]]["name"] == "Synthetic rename after the read"
    assert safety["id"] not in {rule["id"] for rule in snapshot["policies"]}


def services_tag(h, *members):
    tag = h.configure("tags", {"name": "Synthetic clinic group", "labels": ["services"]})["record"]
    return add_tag_members(h, tag, *members)


def add_tag_members(h, tag, *members):
    return h.command("admin", "tag.members", {"add": [{"kind": "services", "id": member} for member in members],
                                                "remove": [], "reason": "Synthetic tag setup"}, tag["id"], tag["revision"])["record"]


def test_a_tag_membership_needs_its_tag_and_alone_is_refused_without_writing(h):
    from apps.api.services.workspace_inputs import selection_hash

    first, second = h.seed["services"][:2]
    draft = h.workspace("Tag added after capture")
    tag = services_tag(h, first)
    tag_item, member = f"tags.{tag['id']}", f"tag_members.{tag['id']}.services.{first}"
    preview = read(h, draft)
    parent, found = row(preview, tag_item), row(preview, member)
    assert parent["in_department"] and not parent["in_draft"] and found and not found["in_draft"]
    before = stored(h, draft)
    refused = command(h, "use_default", {"items": [member], "comparison_hash": found["comparison_hash"]}, draft,
                      status=409)
    assert refused["error"]["code"] == "INPUT_PARENT_REQUIRED"
    assert refused["error"]["details"] == {"items": [member], "parents": [tag_item]}
    assert stored(h, draft) == before and audit(h, draft, "use_default") == []

    reply = command(h, "use_default", {"items": [tag_item, member], "comparison_hash": selection_hash([parent, found])},
                    draft)
    assert h.snapshot(reply["workspace"])["tags"][tag["id"]]["members"]["services"] == [first]
    now = read(h, reply["workspace"])
    assert row(now, tag_item) is None and row(now, member) is None
    [(detail, _)] = audit(h, draft, "use_default")
    assert detail["input_change"]["items"] == [
        {"item": tag_item, "before": parent["draft_hash"], "after": parent["department_hash"]},
        {"item": member, "before": found["draft_hash"], "after": found["department_hash"]}]

    # Once the draft holds the tag, a later membership alone is an ordinary item.
    add_tag_members(h, tag, second)
    later = f"tag_members.{tag['id']}.services.{second}"
    found = row(read(h, reply["workspace"]), later)
    alone = command(h, "use_default", {"items": [later], "comparison_hash": found["comparison_hash"]},
                    reply["workspace"])
    assert sorted(h.snapshot(alone["workspace"])["tags"][tag["id"]]["members"]["services"]) == sorted([first, second])
    assert audit(h, draft, "use_default")[-1][0]["input_change"]["items"] == [
        {"item": later, "before": found["draft_hash"], "after": found["department_hash"]}]


def test_another_drafts_own_safety_rule_does_not_hold_a_date_set_reset(h):
    from .test_date_sets_api import change, date_set, entry

    days = date_set(h, name="Synthetic shared days", entries=[entry(first_day="2026-10-06", last_day="2026-10-06")])
    other = h.workspace("Draft with its own safety rule")
    own = h.policy({"kind": "restriction"}, {"conditions": {"conditions": [
        {"field": "date_set_ids", "values": [days["id"]], "entry_names": ["Public holiday"]}]}}, workspace_id=other["id"])
    other = h.detail(other)["workspace"]
    draft = h.workspace("Draft resetting the shared days")
    change(h, days, "entry.update", entry={**days["entries"][0], "first_day": "2026-10-07", "last_day": "2026-10-07"})
    needs_approval(h)
    item = f"date_sets.{days['id']}"

    def reset(workspace, status):
        found = row(read(h, workspace), item)
        return command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                          "reason": REASON}, workspace, status=status)

    refused_for_safety(reset(other, 409), [f"policies.{own['id']}"])
    assert stored(h, other)["entries"] is None
    reply = reset(draft, 200)
    [entry_row] = stored(h, reply["workspace"])["entries"]
    assert entry_row["item"] == item and entry_row["action"] == "use_default"


def test_a_safety_rule_activated_after_capture_binds_and_keep_leaves_it_binding(h):
    from .test_mandatory_safety_rules import _effective_rows
    from .test_rule_safety_audit import safety_policy

    draft = h.workspace("Safety rule after capture")
    policy = safety_policy(h, "min_rest")
    item = f"policies.{policy['id']}"
    found = row(read(h, draft), item)
    assert found["safety"] and found["in_department"] and not found["in_draft"]
    assert found["default_changed"] and found["status"] == "department" and found["department_binds"]
    reply = command(h, "keep", {"items": [item], "comparison_hash": found["comparison_hash"], "reason": REASON}, draft)
    kept = row(read(h, reply["workspace"]), item)
    assert kept["kept"] and not kept["default_changed"] and kept["department_binds"]
    assert _effective_rows(h, reply["workspace"], policy["id"]), "the live overlay binds the new safety rule"


def test_a_stale_adjustment_on_a_retired_rule_clears_by_identity_then_the_reset_applies(h):
    rule = h.policy({"kind": "max_hours", "hours": 12, "window_days": 7})
    draft = h.workspace("Clear a retired rule's adjustment")
    draft = h.command("coordinator", "workspace.rule_adjust", {"policy_id": rule["id"], "mode": "off",
                      "reason": "Rule paused for this rota"}, draft["id"], draft["revision"])["workspace"]
    [adjustment] = draft["rule_adjustments"]
    retire_rule(h, rule, "Synthetic retirement")
    item = f"policies.{rule['id']}"
    found = row(read(h, draft), item)
    refused = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, draft, status=409)
    assert refused["error"]["code"] == "ADJUSTMENT_STALE"
    assert refused["error"]["details"] == {"adjustments": [{"id": adjustment["id"], "policy_id": rule["id"],
                                                           "line_id": None}]}
    cleared = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": rule["id"], "mode": "clear", "adjustment_id": adjustment["id"],
        "reason": "Clear the adjustment on the retired rule"}, draft["id"], draft["revision"])["workspace"]
    assert cleared["rule_adjustments"] == []
    found = row(read(h, cleared), item)
    reply = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, cleared)
    assert rule["id"] not in {policy["id"] for policy in h.snapshot(reply["workspace"])["policies"]}
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the reset"}, cleared["id"],
                       reply["workspace"]["revision"])["workspace"]
    assert undone["rule_adjustments"] == [] and stored(h, undone)["entries"] is None


def test_a_stale_catalogue_line_adjustment_clears_by_identity_then_the_reset_applies(h):
    from uuid import uuid4
    from .test_be5_governance import binding_fixture
    from .test_be5_rota_adjustments import scoped_payload
    from .test_mandatory_safety_rules import _rewrite_safety_rule

    binding, policy, rota = binding_fixture(h)
    rota = h.command("coordinator", "workspace.rule_adjust", scoped_payload(policy, binding, h.seed["people"][0]),
                     rota["id"], rota["revision"])["workspace"]
    [adjustment] = rota["rule_adjustments"]
    replacement = str(uuid4())

    def drop_line(definition):
        definition["rule"]["lines"][0]["id"] = replacement
        return definition

    _rewrite_safety_rule(h, policy["id"], drop_line)
    item = f"policies.{policy['id']}"
    found = row(read(h, rota), item)
    refused = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, rota, status=409)
    assert refused["error"]["code"] == "ADJUSTMENT_STALE"
    assert refused["error"]["details"] == {"adjustments": [{"id": adjustment["id"], "policy_id": policy["id"],
                                                           "line_id": binding["id"]}]}
    cleared = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": policy["id"], "mode": "clear", "adjustment_id": adjustment["id"],
        "reason": "Clear the adjustment on the removed line"}, rota["id"], rota["revision"])["workspace"]
    assert cleared["rule_adjustments"] == []
    missing = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": policy["id"], "mode": "clear", "adjustment_id": adjustment["id"],
        "reason": "Clear it twice"}, cleared["id"], cleared["revision"], status=422)
    assert missing["error"]["code"] == "ADJUSTMENT_MISSING"
    found = row(read(h, cleared), item)
    reply = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, cleared)
    [rule] = [p for p in h.snapshot(reply["workspace"])["policies"] if p["id"] == policy["id"]]
    assert [line["id"] for line in rule["definition"]["rule"]["lines"]] == [replacement]


def test_the_rules_page_draft_view_follows_an_item_reset(h):
    from apps.api.auth import authenticate
    from apps.api.services.rule_catalogue import rules_source
    from .test_be5_governance import binding_fixture
    from .test_mandatory_safety_rules import _rewrite_safety_rule

    binding, policy, rota = binding_fixture(h)

    def raise_cap(definition):
        definition["rule"]["lines"][0]["numbers"]["max"]["value"] = 3
        return definition

    _rewrite_safety_rule(h, policy["id"], raise_cap)

    def draft_cap():
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, h.client("coordinator").cookies["rota_session"])
            [rule] = [p for p in rules_source(db, actor, rota["id"]).policies if p["id"] == policy["id"]]
            return rule["definition"]["rule"]["lines"][0]["numbers"]["max"]["value"]

    def changed():
        options = h.get("coordinator", "/api/rules/catalogue")["source_options"]
        return next(option for option in options if option["workspace_id"] == rota["id"])["changed"]

    assert (draft_cap(), changed()) == (1, 1)
    item = f"policies.{policy['id']}"
    found = row(read(h, rota), item)
    command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, rota)
    assert (draft_cap(), changed()) == (3, 0)


def test_generation_provenance_tells_runs_apart_across_an_item_reset(h):
    from apps.worker.main import claim_job, prepare_deferred_generation

    draft, pool_item, category_item = two_department_changes(h)
    draft = h.shift(draft)["workspace"]

    def manifest(job):
        with transaction(h.app.state.engine) as db:
            return db.get(m.Job, job["id"]).input_snapshot["generation_manifest"]

    first = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                      revision=draft["revision"])["job"]
    before = manifest(first)
    h.command("coordinator", "job.cancel", {"reason": "Cancel before the reset"}, first["id"])
    draft = h.detail(draft)["workspace"]
    found = row(read(h, draft), category_item)
    draft = command(h, "use_default", {"items": [category_item], "comparison_hash": found["comparison_hash"]},
                    draft)["workspace"]
    second = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "generation"},
                       revision=draft["revision"])["job"]
    after = manifest(second)
    assert after["baseline"] == before["baseline"], "an item reset keeps the captured baseline"
    assert before["effective_inputs"] == {"hash": before["baseline"]["hash"], "entries_hash": None}
    assert after["effective_inputs"]["entries_hash"]
    assert after["effective_inputs"]["hash"] not in (before["effective_inputs"]["hash"], after["baseline"]["hash"])
    with transaction(h.app.state.engine) as db:
        claim = claim_job(db)
        assert claim and claim["id"] == second["id"]
    prepare_deferred_generation(h.app.state.engine, claim, h.settings)
    with transaction(h.app.state.engine) as db:
        frozen = db.get(m.Job, second["id"]).input_snapshot
    assert frozen["effective_inputs"] == after["effective_inputs"]
    assert frozen["generation_manifest"]["effective_inputs"] == after["effective_inputs"]


def test_keep_all_acknowledges_every_changed_default_in_one_undo_step(h):
    draft, pool_item, category_item = two_department_changes(h)
    preview = read(h, draft)
    before = stored(h, draft)
    reply = command(h, "keep", {"all": True, "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft)
    now = read(h, reply["workspace"])
    assert row(now, pool_item)["kept"] and row(now, category_item)["kept"]
    assert not any(entry["default_changed"] for entry in now["items"])
    after = stored(h, draft)
    assert after["changes"] == before["changes"] + 1 and after["content_revision"] == before["content_revision"]
    assert sorted((entry["item"], entry["action"]) for entry in after["entries"]) == [
        (category_item, "keep"), (pool_item, "keep")]
    [(detail, reason)] = audit(h, draft, "keep")
    assert reason == REASON and detail["input_change"]["selection"] == {"all": True}
    assert detail["input_change"]["count"] == 2
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo keep all"}, draft["id"],
                       reply["workspace"]["revision"])["workspace"]
    assert stored(h, undone)["entries"] is None
    assert all(row(read(h, undone), item)["default_changed"] for item in (pool_item, category_item))


def test_use_all_defaults_keeps_populated_target_overrides_and_undo_restores_them(h):
    from .test_block_quotas import quota

    policy = quota(h, scope={}, comparison="target", severity="advisory", amount=16, prorate_department_days=True)
    category = h.configure("categories", {"name": "Synthetic target rank", "starts_on": "2020-01-01"})["record"]
    draft = h.shift(h.workspace("Targets across a full reset"))["workspace"]
    update(h, "categories", category, name="Synthetic renamed target rank")
    draft = h.command("coordinator", "workspace.target_override", {
        "policy_id": policy["id"], "person_id": h.seed["people"][1], "amount": 6,
        "reason": "Synthetic target for this rota"}, draft["id"], draft["revision"])["workspace"]
    before = stored(h, draft)
    assert len(before["target_overrides"]) == 1
    preview = read(h, draft)
    reply = command(h, "use_all_defaults", {"baseline_hash": preview["baseline_hash"],
                                            "comparison_hash": preview["comparison_hash"], "reason": REASON}, draft)
    after = stored(h, draft)
    assert after["target_overrides"] == before["target_overrides"] and after["entries"] is None
    snapshot = h.snapshot(reply["workspace"])
    assert snapshot["categories"][category["id"]]["name"] == "Synthetic renamed target rank"
    assert snapshot["workspace"]["target_overrides"] == before["target_overrides"]
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the full reset"}, draft["id"],
                       reply["workspace"]["revision"])["workspace"]
    restored = stored(h, undone)
    assert restored["target_overrides"] == before["target_overrides"]
    assert restored["baselines"][-1][1] == before["baselines"][-1][1]


def test_an_adopted_deletion_stays_distinct_from_the_capture_through_reappearance_and_undo(h):
    from .test_tags import members

    first = h.seed["services"][0]
    tag = services_tag(h, first)
    draft = h.workspace("Adopted deletion")
    tag = members(h, tag, remove=[("services", first)])["record"]
    item = f"tag_members.{tag['id']}.services.{first}"
    found = row(read(h, draft), item)
    assert found["in_draft"] and not found["in_department"] and found["default_changed"]
    assert found["department_hash"] and found["department_hash"] != found["captured_hash"], "absent is a real value"
    reply = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"]}, draft)
    [entry] = stored(h, draft)["entries"]
    assert entry["absent"] and entry["department_hash"] == found["department_hash"]
    assert row(read(h, reply["workspace"]), item) is None
    # The department restores the member: its default changed against the adopted deletion, not the capture.
    members(h, tag, add=[("services", first)])
    back = row(read(h, reply["workspace"]), item)
    assert back["default_changed"] and back["differs_from_default"] and back["status"] == "department"
    assert back["reference_hash"] == found["department_hash"] != back["captured_hash"] == back["department_hash"]
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the adopted deletion"}, draft["id"],
                       reply["workspace"]["revision"])["workspace"]
    assert stored(h, undone)["entries"] is None
    assert row(read(h, undone), item) is None, "the draft holds the captured member, as the department does again"


def shared_days_safety_rule(h):
    from .test_date_sets_api import date_set, entry

    days = date_set(h, name="Synthetic protected days", entries=[entry(first_day="2026-10-06", last_day="2026-10-06")])
    rule = h.policy({"kind": "restriction"}, {"conditions": {"conditions": [
        {"field": "date_set_ids", "values": [days["id"]], "entry_names": ["Public holiday"]}]}})
    return days, rule


def move_days(h, days):
    from .test_date_sets_api import change

    change(h, days, "entry.update", entry={**days["entries"][0], "first_day": "2026-10-07", "last_day": "2026-10-07"})


def test_a_draft_following_department_rules_checks_their_scope_on_a_date_set_reset(h):
    days, rule = shared_days_safety_rule(h)
    draft = h.command("coordinator", "workspace.create", {
        "name": "Calendars only", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
        "baseline": {"mode": "custom", "sources": ["calendars"]}}, hydrate_validation=False)["workspace"]
    move_days(h, days)
    needs_approval(h)
    item = f"date_sets.{days['id']}"
    preview = read(h, draft)
    assert "rules" not in preview["baseline"]["included_sources"], "the draft follows the department's rules"
    found = row(preview, item)
    refused_for_safety(command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                                  "reason": REASON}, draft, status=409), [f"policies.{rule['id']}"])
    assert stored(h, draft)["entries"] is None


def test_a_protected_fact_in_a_changed_date_set_needs_approval_on_reset(h):
    from uuid import uuid4
    from apps.api.services.workspace_inputs import ItemRead, apply_input_entries, safety_refusals
    from apps.api.snapshots import _baseline_inputs_view
    from packages.contracts.schemas import DRAFT_CONFIG_DEFAULTS
    from .test_date_sets_api import date_set, entry

    days = date_set(h, name="Synthetic teaching days", entries=[entry(first_day="2026-10-06", last_day="2026-10-06")])
    draft = h.workspace("Protected time on moved days")
    move_days(h, days)
    item = f"date_sets.{days['id']}"
    fact = {"id": str(uuid4()), "revision": 1, "department_id": h.seed["department_id"], "kind": "protected_time",
            "status": "active", "on": True, "person_id": h.seed["people"][0],
            "data": {"catalogue_id": "protected_time", "catalogue_version": 1, "line": {
                "id": str(uuid4()), "weekdays": [1], "start_time": "08:00", "end_time": "12:00",
                "where": {"conditions": [{"field": "date_set_ids", "values": [days["id"]],
                                          "entry_names": ["Public holiday"]}]},
                "numbers": {"apply": {"value": None, "level": "mandatory"}}}}}
    settings = {**DRAFT_CONFIG_DEFAULTS, "safety_use_default": "needs_approval"}
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, draft["id"])
        read_ = ItemRead(db, workspace)
        found = read_.row(item)
        adopted = apply_input_entries(_baseline_inputs_view(read_.base), [
            {"item": item, "action": "use_default", "department_hash": found["department_hash"],
             "value": found["_values"][2]}], workspace.department_id)

        def refusals(facts):
            live = {**read_.current, "scheduling_facts": [*(read_.current.get("scheduling_facts") or ()), *facts]}
            return safety_refusals(settings, read_.draft, adopted, workspace.department_id, read_.included,
                                   live=live, workspace_id=workspace.id)

        assert refusals([]) == []
        assert refusals([fact]) == [f"scheduling_facts.{fact['id']}"]
        assert refusals([{**fact, "status": "retired"}]) == [], "only an active protected fact binds"


def test_undo_of_a_reset_rechecks_safety_under_approval(h):
    from .test_mandatory_safety_rules import _rewrite_safety_rule, _safety_change
    from .test_rule_safety_audit import safety_policy

    policy = safety_policy(h, "min_rest")
    draft = h.workspace("Undo a stricter default")
    _rewrite_safety_rule(h, policy["id"], _safety_change("min_rest", h.seed["people"][0], looser=False))
    item = f"policies.{policy['id']}"
    found = row(read(h, draft), item)
    reply = command(h, "use_default", {"items": [item], "comparison_hash": found["comparison_hash"],
                                       "reason": REASON}, draft)["workspace"]
    adopted = stored(h, reply)
    needs_approval(h)
    refused = h.command("coordinator", "workspace.undo", {"reason": "Undo the stricter default"}, reply["id"],
                        reply["revision"], status=409)
    refused_for_safety(refused, [item])
    assert stored(h, reply) == adopted
    needs_approval(h, "allowed")  # a newer settings version allows safety defaults again
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the stricter default"}, reply["id"],
                       reply["revision"])["workspace"]
    assert stored(h, undone)["entries"] is None


def versioned_rest_rule(h, hours):
    """A catalogue rest rule (11 hours) a new draft captures, then a versioned update to `hours`: rule.propose and
    policy.activate retire the captured rule and activate its replacement (`replaces_id`)."""
    from .test_rule_catalogue_api import approve, line, propose

    original = line(numbers={"min": {"value": 11, "level": "mandatory"}})
    current = approve(h, propose(h, "rest_between_duties", [original])["record"])
    draft = h.workspace("Versioned safety rule draft")
    change = propose(h, "rest_between_duties", [{**original, "numbers": {"min": {"value": hours, "level": "mandatory"}}}],
                     policy_id=current["id"], revision=current["revision"], reason="Adjust the rest limit")["record"]
    replacement = approve(h, change)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Policy, current["id"]).status != "active"
        assert db.get(m.Policy, replacement["id"]).status == "active"
    return draft, current, replacement


def use_rules_defaults(h, draft, *, status=200):
    preview = read(h, draft)
    return command(h, "use_default", {"group": "rules", "comparison_hash": preview["groups"]["rules"]["comparison_hash"],
                                       "reason": REASON}, draft, status=status)


@pytest.mark.parametrize("path", ["refresh", "rules_group"])
@pytest.mark.parametrize("setting,hours,refused", [
    ("allowed", 12, False), ("allowed", 9, False),
    ("needs_approval", 12, False), ("needs_approval", 9, True),
])
def test_a_versioned_safety_rule_update_is_adopted_with_its_replacement(h, path, setting, hours, refused):
    """Versioned updates are not retirements: the replacement carries the obligation. Under needs_approval it must
    hold the retired rule's obligation at least as strictly (11 -> 12 hours tightens; 11 -> 9 hours weakens)."""
    draft, current, replacement = versioned_rest_rule(h, hours)
    needs_approval(h, setting)
    before = stored(h, draft)
    apply = refresh_baseline if path == "refresh" else use_rules_defaults
    reply = apply(h, draft, status=409 if refused else 200)
    if refused:
        refused_for_safety(reply, [f"policies.{current['id']}"])
        assert stored(h, draft) == before
        return
    effective = h.snapshot(reply["workspace"])["policies"]
    active = {row["id"] for row in effective if row.get("status") == "active"}
    assert replacement["id"] in active and current["id"] not in active


@pytest.mark.parametrize("setting", ["allowed", "needs_approval"])
def test_an_unreplaced_safety_retirement_or_a_predecessor_alone_is_still_refused(h, setting):
    from .test_rule_safety_audit import safety_policy

    # Retired with no replacement: the draft keeps its rule.
    policy = safety_policy(h, "min_rest")
    draft = h.workspace("Unreplaced safety retirement")
    retire_rule(h, policy, "Synthetic retirement without a replacement")
    needs_approval(h, setting)
    refused_for_safety(refresh_baseline(h, draft, status=409), [f"policies.{policy['id']}"])
    # A versioned update adopted one item at a time: the retired predecessor without its replacement is refused.
    versioned, current, _ = versioned_rest_rule(h, 12)
    refused_for_safety(use_item_default(h, versioned, f"policies.{current['id']}", status=409),
                       [f"policies.{current['id']}"])


@pytest.mark.parametrize("setting", ["allowed", "needs_approval"])
def test_grouping_safety_rules_and_its_undo_carry_the_obligation_through_a_refresh(h, setting):
    """Grouping retires safety rules into one rule naming them (`merged_ids`); its Undo retires that rule and restores
    them. Either way the obligation moves between versions, so a refresh adopts it, under needs_approval too."""
    from .test_rule_templates import activate, propose

    names = {p["id"]: p["display_name"] for p in h.get("coordinator", "/api/catalogues")["people"]}
    a, _, c = h.seed["people"]
    for who, weekday in ((a, 1), (c, 2)):
        activate(h, propose(h, {"kind": "restriction"}, {"person_id": who, "weekdays": [weekday]},
                            name=f"{names[who]} · No clinic day"))
    draft = h.workspace("Grouped safety rules draft")
    needs_approval(h, setting)
    [group] = [g for g in h.get("coordinator", "/api/policies/groups")["groups"] if "payload" in g]
    [grouped] = h.command("coordinator", "policy.group", {"groups": [group["rule_ids"]],
                                                          "reason": "One rule for similar rules"})["records"]
    grouped = activate(h, grouped)
    draft = refresh_baseline(h, draft)["workspace"]
    assert {row["id"] for row in h.snapshot(draft)["policies"] if row.get("status") == "active"} >= {grouped["id"]}
    restored = retire_rule(h, grouped, "Undo the grouping")["restored_ids"]
    draft = refresh_baseline(h, draft)["workspace"]
    active = {row["id"] for row in h.snapshot(draft)["policies"] if row.get("status") == "active"}
    assert set(restored) <= active and grouped["id"] not in active


def undone_grouping(h):
    """A draft capturing a grouped safety rule G (merged from R1 and R2); the department then undoes the grouping, so
    G is retired and R1 and R2 are active again."""
    from .test_rule_templates import activate, propose

    names = {p["id"]: p["display_name"] for p in h.get("coordinator", "/api/catalogues")["people"]}
    a, _, c = h.seed["people"]
    first, second = (activate(h, propose(h, {"kind": "restriction"}, {"person_id": who, "weekdays": [weekday]},
                                         name=f"{names[who]} · No clinic day")) for who, weekday in ((a, 1), (c, 2)))
    [group] = [g for g in h.get("coordinator", "/api/policies/groups")["groups"] if "payload" in g]
    [grouped] = h.command("coordinator", "policy.group", {"groups": [group["rule_ids"]],
                                                          "reason": "One rule for similar rules"})["records"]
    grouped = activate(h, grouped)
    draft = h.workspace("Undone grouping draft")
    needs_approval(h, "allowed")
    assert sorted(retire_rule(h, grouped, "Undo the grouping")["restored_ids"]) == sorted([first["id"], second["id"]])
    return draft, grouped, first, second


def test_undoing_a_grouping_with_a_constituent_retired_is_refused(h):
    draft, grouped, _, second = undone_grouping(h)
    live = next(p for p in h.get("approver", "/api/policies?status=active")["policies"] if p["id"] == second["id"])
    retire_rule(h, live, "Synthetic retirement without a replacement")
    before = stored(h, draft)
    # The grouped rule loses R2's obligation; R2 itself (still active in the draft) is an unreplaced retirement too.
    items = sorted(f"policies.{ident}" for ident in (grouped["id"], second["id"]))
    refused_for_safety(refresh_baseline(h, draft, status=409), items)
    refused_for_safety(use_rules_defaults(h, draft, status=409), items)
    assert stored(h, draft) == before


def test_an_undone_grouping_is_adopted_item_by_item_only_with_every_constituent(h):
    draft, grouped, first, second = undone_grouping(h)
    # The grouped rule alone: neither constituent carries its obligation in the draft.
    refused_for_safety(use_item_default(h, draft, f"policies.{grouped['id']}", status=409), [f"policies.{grouped['id']}"])
    # One constituent restored is not enough: the other's obligation would be dropped.
    draft = use_item_default(h, draft, f"policies.{first['id']}")["workspace"]
    refused_for_safety(use_item_default(h, draft, f"policies.{grouped['id']}", status=409), [f"policies.{grouped['id']}"])
    # With both restored, the grouped rule's retirement drops nothing.
    draft = use_item_default(h, draft, f"policies.{second['id']}")["workspace"]
    draft = use_item_default(h, draft, f"policies.{grouped['id']}")["workspace"]
    active = {row["id"] for row in h.snapshot(draft)["policies"] if row.get("status") == "active"}
    assert {first["id"], second["id"]} <= active and grouped["id"] not in active


def _rule(ident, kind, status="active", replaces=None):
    """A synthetic policy row as the snapshot stores it. "declined" is a declined proposal's real shape: retired,
    switched off and never approved."""
    rule = {"kind": "min_rest", "hours": 11} if kind == "safety" else {"kind": "max_hours", "hours": 40, "window_days": 7}
    definition = {"rule": rule, "scope": {}, "severity": "mandatory", **({"replaces_id": replaces} if replaces else {})}
    if status == "declined":
        return {"id": ident, "status": "retired", "active": False, "approved_by": None, "definition": definition}
    approved = None if status == "proposed" else "synthetic-approver"
    return {"id": ident, "status": status, "active": status != "proposed", "approved_by": approved,
            "definition": definition}


@pytest.mark.parametrize("bridge,carried", [
    (("safety", "retired"), True),        # a retired safety version is followed to its active heir
    (("non_safety", "retired"), False),   # a retired non-safety version bridges nothing
    (("safety", "proposed"), False),      # an unapproved proposal bridges nothing
    (("safety", "declined"), False),      # a declined proposal (retired, never approved) bridges nothing
])
def test_a_retired_safety_rule_is_carried_only_through_retired_safety_versions(h, bridge, carried):
    """X (retired) <- M (the bridge) <- Y (active safety): Y carries X only when M is a retired safety version."""
    from apps.api.services.workspace_inputs import _successors

    retired = _rule("x", "safety", "retired")
    rows = [retired, _rule("m", bridge[0], bridge[1], replaces="x"), _rule("y", "safety", replaces="m")]
    successors = _successors(retired, {row["id"]: {"policy": row} for row in rows})
    assert [row["id"] for row in successors] == (["y"] if carried else [])


def test_an_active_non_safety_heir_never_carries_a_safety_rule(h):
    from apps.api.services.workspace_inputs import _successors

    retired = _rule("x", "safety", "retired")
    rows = [retired, _rule("y", "non_safety", replaces="x")]
    assert _successors(retired, {row["id"]: {"policy": row} for row in rows}) == []
    # An undone grouping restoring a constituent through a non-safety version drops its obligation too.
    grouped = {**_rule("g", "safety", "retired"), "definition": {**_rule("g", "safety")["definition"], "merged_ids": ["a", "b"]}}
    rows = [grouped, _rule("a", "safety"), _rule("b", "safety", "retired"), _rule("b2", "non_safety", replaces="b")]
    assert _successors(grouped, {row["id"]: {"policy": row} for row in rows}) == []

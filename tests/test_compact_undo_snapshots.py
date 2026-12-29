"""Issue #4447: Compact, lossless, fail-closed ChangeSet.before_snapshot storage for Undo and Redo."""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.change_snapshots import (
    ADDED_SHIFT_IDS_KEY,
    AFTER_SHIFT_COUNT_KEY,
    BEFORE_SHIFT_COUNT_KEY,
    DELTA_FORMAT,
    FULL_FORMAT,
    SERIES_SNAPSHOTS_KEY,
    SERIES_SNAPSHOT_REF_KEY,
    SNAPSHOT_FORMAT_KEY,
    TYPE_SNAPSHOTS_KEY,
    TYPE_SNAPSHOT_REF_KEY,
    compact_before_snapshot,
    materialize_before_snapshot,
    metadata_only_before_snapshot,
)
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.snapshots import workspace_content
from tests.test_assignment_override_reason import payload as shift_edit_payload
from tests.test_planner_redo import redo, undo

REASON = "Synthetic compact undo check"


def _sample_shift(shift_id: str, start: str, *, type_snapshot: dict | None = None,
                  series_snapshot: dict | None = None, locked: bool = False, note: str = "") -> dict:
    return {
        "id": shift_id,
        "workspace_id": "ws-1",
        "lineage_id": None,
        "assignment_type_id": "type-1",
        "type_revision": 1,
        "type_snapshot": type_snapshot if type_snapshot is not None else {"id": "type-1", "name": "Clinic", "definition": {"requirements": []}},
        "location_id": "loc-1",
        "start": start,
        "end": start[:11] + "12:00:00+00:00",
        "cancelled": False,
        "locked": locked,
        "attributes": {"note": note},
        "cancellation_reason": None,
        "closure_source_absences": None,
        "closure_policy_id": None,
        "auto_closed": False,
        "series_id": "ser-1" if series_snapshot is not None else None,
        "series_revision": 1 if series_snapshot is not None else None,
        "series_snapshot": series_snapshot,
        "occurrence_on": start[:10] if series_snapshot is not None else None,
        "series_modified": False,
        "template_skipped": [],
        "created_at": "2026-10-01T08:00:00+00:00",
        "revision": 1,
        "service_ids": ["svc-1"],
        "participants": [],
    }


def _sample_workspace(revision: int = 1, content_revision: int = 1) -> dict:
    return {
        "id": "ws-1",
        "revision": revision,
        "content_revision": content_revision,
        "status": "draft",
        "starts_on": "2026-10-04",
        "ends_on": "2026-10-11",
        "target_overrides": [],
        "rule_adjustments": [],
        "accepted_issues": [],
        "input_entries": None,
        "replaces_publication_id": None,
        "context_draft_id": None,
    }


def _db_content(h, workspace_id: str) -> dict:
    with transaction(h.app.state.engine) as db:
        return workspace_content(db, db.get(m.Workspace, workspace_id))


def _latest_change(h, workspace_id: str) -> m.ChangeSet:
    with transaction(h.app.state.engine) as db:
        return db.scalars(
            select(m.ChangeSet)
            .where(m.ChangeSet.workspace_id == workspace_id)
            .order_by(m.ChangeSet.seq.desc())
            .limit(1)
        ).first()


def _snapshot_bytes(snapshot: dict) -> int:
    return len(json.dumps(snapshot).encode())


# ---------------------------------------------------------------------------
# Pure unit tests: encoding, deduplication, immutability, and fail-closed guards
# ---------------------------------------------------------------------------

@pytest.mark.unit
def test_compact_and_materialize_do_not_mutate_inputs_and_ignore_derived_overlays():
    shared_type = {"id": "type-1", "name": "Clinic", "definition": {"requirements": [{"minimum": 1}]}}
    shared_series = {"id": "ser-1", "definition": {"days": [{"weekday": 0}]}}
    before_shifts = [
        _sample_shift(f"s-{i}", f"2026-10-{5 + i:02d}T08:00:00+00:00",
                      type_snapshot=copy.deepcopy(shared_type),
                      series_snapshot=copy.deepcopy(shared_series))
        for i in range(6)
    ]
    before = {
        "workspace": _sample_workspace(revision=3, content_revision=2),
        "shifts": before_shifts,
        "_baseline_id": "base-1",
    }
    # After: s-1 modified, s-6 created, s-5 removed, untouched shifts carry derived overlays.
    after_shifts = [
        {**copy.deepcopy(before_shifts[0]), "closed": False, "closure_reason": None, "double_booking_conflicts": []},
        {**copy.deepcopy(before_shifts[1]), "locked": True, "revision": 2, "closed": False},
        copy.deepcopy(before_shifts[2]),
        copy.deepcopy(before_shifts[3]),
        copy.deepcopy(before_shifts[4]),
        _sample_shift("s-6", "2026-10-12T08:00:00+00:00", type_snapshot=copy.deepcopy(shared_type)),
    ]
    before_frozen = copy.deepcopy(before)
    after_frozen = copy.deepcopy(after_shifts)

    compact = compact_before_snapshot(before, after_shifts, edit_action="shift.update")
    assert before == before_frozen
    assert after_shifts == after_frozen

    assert compact[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert compact["_edit_action"] == "shift.update"
    assert compact["_baseline_id"] == "base-1"
    assert [row["id"] for row in compact["shifts"]] == ["s-1", "s-5"]
    assert compact[ADDED_SHIFT_IDS_KEY] == ["s-6"]
    assert compact[BEFORE_SHIFT_COUNT_KEY] == 6
    assert compact[AFTER_SHIFT_COUNT_KEY] == 6
    assert len(compact[TYPE_SNAPSHOTS_KEY]) == 1
    assert len(compact[SERIES_SNAPSHOTS_KEY]) == 1
    assert all(TYPE_SNAPSHOT_REF_KEY in row and "type_snapshot" not in row for row in compact["shifts"])
    assert all(SERIES_SNAPSHOT_REF_KEY in row and "series_snapshot" not in row for row in compact["shifts"])

    compact_frozen = copy.deepcopy(compact)
    current_raw = {"workspace": _sample_workspace(revision=4, content_revision=3),
                   "shifts": [
                       {k: v for k, v in row.items() if k not in ("closed", "closure_reason", "double_booking_conflicts")}
                       for row in after_shifts
                   ]}
    current_frozen = copy.deepcopy(current_raw)
    restored = materialize_before_snapshot(compact, current_raw)
    assert compact == compact_frozen
    assert current_raw == current_frozen
    assert restored["workspace"] == before["workspace"]
    assert restored["shifts"] == before["shifts"]
    assert restored["_edit_action"] == "shift.update"
    assert restored["_baseline_id"] == "base-1"


@pytest.mark.unit
def test_deduplication_keeps_distinct_type_snapshots_even_with_same_id_and_revision():
    type_a = {"id": "type-1", "revision": 1, "name": "Variant A", "definition": {"requirements": [{"minimum": 1}]}}
    type_b = {"id": "type-1", "revision": 1, "name": "Variant B", "definition": {"requirements": [{"minimum": 2}]}}
    before_shifts = [
        _sample_shift("s-0", "2026-10-05T08:00:00+00:00", type_snapshot=copy.deepcopy(type_a)),
        _sample_shift("s-1", "2026-10-06T08:00:00+00:00", type_snapshot=copy.deepcopy(type_a)),
        _sample_shift("s-2", "2026-10-07T08:00:00+00:00", type_snapshot=copy.deepcopy(type_b)),
        _sample_shift("s-3", "2026-10-08T08:00:00+00:00", type_snapshot=copy.deepcopy(type_b)),
    ]
    before = {"workspace": _sample_workspace(), "shifts": before_shifts}
    after_shifts = [{**row, "locked": True} for row in before_shifts]

    compact = compact_before_snapshot(before, after_shifts)
    assert compact[SNAPSHOT_FORMAT_KEY] == FULL_FORMAT
    assert len(compact[TYPE_SNAPSHOTS_KEY]) == 2
    restored = materialize_before_snapshot(compact, {"workspace": _sample_workspace(2, 2), "shifts": after_shifts})
    assert restored["shifts"] == before_shifts


@pytest.mark.unit
def test_legacy_and_metadata_only_snapshots_round_trip():
    legacy = {
        "workspace": _sample_workspace(),
        "shifts": [_sample_shift("s-0", "2026-10-05T08:00:00+00:00")],
    }
    assert materialize_before_snapshot(legacy, {"workspace": _sample_workspace(2, 2), "shifts": []}) is legacy

    meta_empty = metadata_only_before_snapshot(_sample_workspace(), shift_count=0)
    assert meta_empty[SNAPSHOT_FORMAT_KEY] == FULL_FORMAT and meta_empty["shifts"] == []

    current_shifts = [_sample_shift("s-0", "2026-10-05T08:00:00+00:00")]
    meta_nonempty = metadata_only_before_snapshot(_sample_workspace(), shift_count=1)
    assert meta_nonempty[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT and meta_nonempty["shifts"] == []
    restored = materialize_before_snapshot(meta_nonempty, {"workspace": _sample_workspace(2, 1), "shifts": current_shifts})
    assert restored["shifts"] == current_shifts


@pytest.mark.unit
@pytest.mark.parametrize("mutator", [
    lambda snap: {**snap, SNAPSHOT_FORMAT_KEY: "delta_v99"},
    lambda snap: {**snap, SNAPSHOT_FORMAT_KEY: 123},
    lambda snap: {**snap, SNAPSHOT_FORMAT_KEY: {"bad": 1}},
    lambda snap: {**snap, SNAPSHOT_FORMAT_KEY: ["delta_v1"]},
    lambda snap: {**snap, BEFORE_SHIFT_COUNT_KEY: 999},
    lambda snap: {**snap, AFTER_SHIFT_COUNT_KEY: 999},
    lambda snap: {**snap, BEFORE_SHIFT_COUNT_KEY: True},
    lambda snap: {k: v for k, v in snap.items() if k != BEFORE_SHIFT_COUNT_KEY},
    lambda snap: {**snap, ADDED_SHIFT_IDS_KEY: ["nonexistent-shift"]},
    lambda snap: {**snap, ADDED_SHIFT_IDS_KEY: ["s-0"]},
    lambda snap: {**snap, "shifts": [*snap["shifts"], snap["shifts"][0]]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], TYPE_SNAPSHOT_REF_KEY: "missing"}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], SERIES_SNAPSHOT_REF_KEY: "missing"}]},
    lambda snap: {**snap, "shifts": [{"id": "s-0"}]},
    lambda snap: {**snap, "shifts": [{"start": "2026-10-05T08:00:00+00:00"}]},
    lambda snap: {**snap, "shifts": [{"id": 123, "start": "2026-10-05T08:00:00+00:00"}]},
    lambda snap: {**snap, "shifts": [{"id": {}, "start": "2026-10-05T08:00:00+00:00"}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], "start": "garbage"}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], "start": None}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], "start": 123}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], "start": ""}]},
    lambda snap: {**snap, "shifts": [{**snap["shifts"][0], "start": "9999-12-31T23:59:59-12:00"}]},
    lambda snap: {**snap, "workspace": None},
])
def test_materialize_fails_closed_on_malformed_or_unknown_compact_snapshot(mutator):
    before_shifts = [
        _sample_shift("s-0", "2026-10-05T08:00:00+00:00"),
        _sample_shift("s-1", "2026-10-06T08:00:00+00:00"),
        _sample_shift("s-2", "2026-10-07T08:00:00+00:00"),
    ]
    after_shifts = [
        {**before_shifts[0], "locked": True},
        before_shifts[1],
        before_shifts[2],
    ]
    compact = compact_before_snapshot({"workspace": _sample_workspace(), "shifts": before_shifts}, after_shifts)
    corrupted = mutator(copy.deepcopy(compact))
    with pytest.raises(Problem) as exc_info:
        materialize_before_snapshot(corrupted, {"workspace": _sample_workspace(2, 2), "shifts": after_shifts})
    assert exc_info.value.status == 409
    assert exc_info.value.code == "UNDO_SNAPSHOT_INVALID"


@pytest.mark.unit
@pytest.mark.parametrize("bad_start", ["garbage", None, 123, ""])
def test_materialize_fails_closed_on_malformed_start_in_full_v1_and_current(bad_start):
    before_shifts = [
        _sample_shift("s-0", "2026-10-05T08:00:00+00:00"),
        _sample_shift("s-1", "2026-10-06T08:00:00+00:00"),
    ]
    full_snap = {
        SNAPSHOT_FORMAT_KEY: FULL_FORMAT,
        "workspace": _sample_workspace(),
        "shifts": [{**before_shifts[0], "start": bad_start}, before_shifts[1]],
    }
    with pytest.raises(Problem) as exc_info:
        materialize_before_snapshot(full_snap, {"workspace": _sample_workspace(2, 2), "shifts": before_shifts})
    assert exc_info.value.status == 409
    assert exc_info.value.code == "UNDO_SNAPSHOT_INVALID"

    delta_snap = compact_before_snapshot(
        {"workspace": _sample_workspace(), "shifts": before_shifts},
        [{**before_shifts[0], "locked": True}, before_shifts[1]],
    )
    bad_current_shifts = [{**before_shifts[0], "locked": True}, {**before_shifts[1], "start": bad_start}]
    with pytest.raises(Problem) as exc_info:
        materialize_before_snapshot(delta_snap, {"workspace": _sample_workspace(2, 2), "shifts": bad_current_shifts})
    assert exc_info.value.status == 409
    assert exc_info.value.code == "UNDO_SNAPSHOT_INVALID"


@pytest.mark.unit
@pytest.mark.parametrize("bad_current_row", [
    "not-a-dict",
    {"start": "2026-10-06T08:00:00+00:00"},
    {"id": 123, "start": "2026-10-06T08:00:00+00:00"},
    {"id": {}, "start": "2026-10-06T08:00:00+00:00"},
    {"id": "s-0", "start": "2026-10-06T08:00:00+00:00"},
])
def test_materialize_fails_closed_on_malformed_current_shift_rows(bad_current_row):
    before_shifts = [
        _sample_shift("s-0", "2026-10-05T08:00:00+00:00"),
        _sample_shift("s-1", "2026-10-06T08:00:00+00:00"),
    ]
    delta_snap = compact_before_snapshot(
        {"workspace": _sample_workspace(), "shifts": before_shifts},
        [{**before_shifts[0], "locked": True}, before_shifts[1]],
    )
    bad_current = {"workspace": _sample_workspace(2, 2), "shifts": [{**before_shifts[0], "locked": True}, bad_current_row]}
    with pytest.raises(Problem) as exc_info:
        materialize_before_snapshot(delta_snap, bad_current)
    assert exc_info.value.status == 409
    assert exc_info.value.code == "UNDO_SNAPSHOT_INVALID"


# ---------------------------------------------------------------------------
# Integration tests: full Undo/Redo chains, branching, baselines, amendments,
# legacy mixed chains, size bounds, and API fail-closed behavior
# ---------------------------------------------------------------------------

def test_edit_chain_undo_redo_and_branching_preserve_exact_state(h):
    p0, p1, p2 = h.seed["people"][:3]
    w = h.workspace("Compact undo chain", "2026-10-04", "2026-10-18")
    states = [_db_content(h, w["id"])]

    # Step 1: create shift A
    w = h.shift(w, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    states.append(_db_content(h, w["id"]))
    shift_a = states[-1]["shifts"][0]

    # Step 2: create shift B (delta_v1 with _added_shift_ids)
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[p1])["workspace"]
    states.append(_db_content(h, w["id"]))
    shift_b = next(row for row in states[-1]["shifts"] if row["id"] != shift_a["id"])
    c2 = _latest_change(h, w["id"])
    assert c2.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert c2.before_snapshot["shifts"] == []
    assert c2.before_snapshot[ADDED_SHIFT_IDS_KEY] == [shift_b["id"]]

    # Step 3: create shift C
    w = h.shift(w, "2026-10-07T08:00:00+02:00", "2026-10-07T12:00:00+02:00", people=[])["workspace"]
    states.append(_db_content(h, w["id"]))
    shift_c = next(row for row in states[-1]["shifts"] if row["id"] not in {shift_a["id"], shift_b["id"]})

    # Step 4: update shift A (change assignee + time)
    w = h.command("coordinator", "shift.update", {
        **shift_edit_payload(h, w, shift_a, people=[p2]),
        "start": "2026-10-05T09:00:00+02:00",
        "end": "2026-10-05T13:00:00+02:00",
        "participants": [{"person_id": p2, "start": "2026-10-05T09:00:00+02:00", "end": "2026-10-05T13:00:00+02:00"}],
    }, revision=w["revision"])["workspace"]
    states.append(_db_content(h, w["id"]))
    c4 = _latest_change(h, w["id"])
    assert c4.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert [row["id"] for row in c4.before_snapshot["shifts"]] == [shift_a["id"]]

    # Step 5: draft.swap between shift A and shift B
    current_a = next(row for row in states[-1]["shifts"] if row["id"] == shift_a["id"])
    current_b = next(row for row in states[-1]["shifts"] if row["id"] == shift_b["id"])
    w = h.command("coordinator", "draft.swap", {
        "workspace_id": w["id"],
        "first_assignment_id": current_a["participants"][0]["id"],
        "second_assignment_id": current_b["participants"][0]["id"],
        "reason": REASON,
    }, revision=w["revision"])["workspace"]
    states.append(_db_content(h, w["id"]))
    c5 = _latest_change(h, w["id"])
    assert c5.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert {row["id"] for row in c5.before_snapshot["shifts"]} == {shift_a["id"], shift_b["id"]}

    # Step 6: lock shift B
    w = h.command("coordinator", "shift.action", {
        "workspace_id": w["id"], "shift_ids": [shift_b["id"]], "action": "lock", "reason": REASON,
    }, revision=w["revision"])["workspace"]
    states.append(_db_content(h, w["id"]))

    # Step 7: remove shift C
    w = h.command("coordinator", "shift.action", {
        "workspace_id": w["id"], "shift_ids": [shift_c["id"]], "action": "remove", "reason": REASON,
    }, revision=w["revision"])["workspace"]
    states.append(_db_content(h, w["id"]))
    c7 = _latest_change(h, w["id"])
    assert c7.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert [row["id"] for row in c7.before_snapshot["shifts"]] == [shift_c["id"]]

    # Full Undo chain: every single step restores exact pre-edit shifts (IDs, revisions, timestamps, participants, ordering).
    for expected in reversed(states[:-1]):
        w = undo(h, w)["workspace"]
        assert _db_content(h, w["id"])["shifts"] == expected["shifts"]
    assert h.detail(w)["workspace"]["can_undo"] is False

    # Redo restores the last undone step (step 1).
    w = redo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == states[1]["shifts"]
    # Undo back to empty, then redo again.
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == states[0]["shifts"]
    w = redo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == states[1]["shifts"]

    # Branching redo stack: make a new edit, undo it, redo it, undo partway, make another edit.
    branch_base = _db_content(h, w["id"])["shifts"]
    w = h.shift(w, "2026-10-08T08:00:00+02:00", "2026-10-08T12:00:00+02:00", people=[p1])["workspace"]
    branch_1 = _db_content(h, w["id"])["shifts"]
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == branch_base
    assert h.detail(w)["can_redo"] is True

    # New edit clears redo stack and is itself cleanly undoable/redoable.
    w = h.shift(w, "2026-10-09T08:00:00+02:00", "2026-10-09T12:00:00+02:00", people=[p2])["workspace"]
    assert h.detail(w)["can_redo"] is False
    branch_2 = _db_content(h, w["id"])["shifts"]
    assert branch_2 != branch_1
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == branch_base
    w = redo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == branch_2


def test_undo_and_redo_across_baseline_refresh_use_all_defaults_and_amendment(h):
    p0, p1 = h.seed["people"][:2]
    w = h.shift(h.workspace("Baseline & amendment", "2026-10-04", "2026-10-18"), people=[p0])["workspace"]
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[p1])["workspace"]

    # Change department config so baseline refresh & use_all_defaults have a real diff.
    h.policy({"kind": "max_hours", "hours": 40, "window": "week"})
    refreshed = h.refresh_draft_baseline(w)
    refresh_change = _latest_change(h, refreshed["id"])
    assert refresh_change.undone is True
    assert refresh_change.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert refresh_change.before_snapshot["shifts"] == []
    assert h.detail(refreshed)["workspace"]["can_undo"] is False

    # Edit after refreshed baseline -> Undo -> Redo.
    before_post_refresh = _db_content(h, refreshed["id"])["shifts"]
    s0 = before_post_refresh[0]
    edited = h.command("coordinator", "shift.update", shift_edit_payload(h, refreshed, s0, people=[p1]),
                       revision=refreshed["revision"])["workspace"]
    after_post_refresh = _db_content(h, edited["id"])["shifts"]
    undone = undo(h, edited)["workspace"]
    assert _db_content(h, undone["id"])["shifts"] == before_post_refresh
    redone = redo(h, undone)["workspace"]
    assert _db_content(h, redone["id"])["shifts"] == after_post_refresh

    # Use all defaults (_baseline_id) -> Undo -> Redo.
    h.policy({"kind": "max_duties", "maximum": 5, "window": "week"}, severity="advisory")
    preview = h.get("coordinator", f"/api/workspaces/{redone['id']}/inputs")
    applied = h.command("coordinator", "workspace.input.use_all_defaults", {
        "baseline_hash": preview["baseline_hash"],
        "comparison_hash": preview["comparison_hash"],
        "reason": REASON,
    }, redone["id"], redone["revision"])["workspace"]
    defaults_change = _latest_change(h, applied["id"])
    assert defaults_change.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert defaults_change.before_snapshot["shifts"] == []
    assert defaults_change.before_snapshot.get("_baseline_id")
    undone_defaults = undo(h, applied)["workspace"]
    assert _db_content(h, undone_defaults["id"])["shifts"] == after_post_refresh
    redone_defaults = redo(h, undone_defaults)["workspace"]
    assert _db_content(h, redone_defaults["id"])["shifts"] == after_post_refresh

    # Published-base amendment workspace: edit -> Undo -> Redo.
    pub = h.publish(redone_defaults)["publication_id"]
    amend = h.workspace("Amendment undo", "2026-10-04", "2026-10-18", base=pub)
    before_amend = _db_content(h, amend["id"])["shifts"]
    a0 = before_amend[0]
    edited_amend = h.command("coordinator", "shift.update", shift_edit_payload(h, amend, a0, people=[]),
                             revision=amend["revision"])["workspace"]
    after_amend = _db_content(h, edited_amend["id"])["shifts"]
    amend_change = _latest_change(h, edited_amend["id"])
    assert amend_change.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
    assert [row["id"] for row in amend_change.before_snapshot["shifts"]] == [a0["id"]]
    undone_amend = undo(h, edited_amend)["workspace"]
    assert _db_content(h, undone_amend["id"])["shifts"] == before_amend
    redone_amend = redo(h, undone_amend)["workspace"]
    assert _db_content(h, redone_amend["id"])["shifts"] == after_amend


def test_backward_compatibility_with_legacy_and_mixed_chains_and_session_history(h):
    p0, p1, p2 = h.seed["people"][:3]
    w = h.shift(h.workspace("Mixed chain", "2026-10-04", "2026-10-18"),
                "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[p0])["workspace"]
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[p1])["workspace"]
    s0, s1 = _db_content(h, w["id"])["shifts"]

    # Step A: make an edit and rewrite its ChangeSet into a legacy full snapshot (no _snapshot_format).
    before_a = _db_content(h, w["id"])
    w = h.command("coordinator", "shift.update", shift_edit_payload(h, w, s0, people=[p2]), revision=w["revision"])["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        legacy_row = db.get(m.ChangeSet, w["undo_change_id"])
        legacy_row.before_snapshot = {**before_a, "_edit_action": "shift.update"}
    after_a = _db_content(h, w["id"])["shifts"]

    # Step B: compact delta_v1 edit on s1.
    w = h.command("coordinator", "shift.action", {
        "workspace_id": w["id"], "shift_ids": [s1["id"]], "action": "lock", "reason": "Compact delta lock",
    }, revision=w["revision"])["workspace"]
    after_b = _db_content(h, w["id"])["shifts"]
    assert _latest_change(h, w["id"]).before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT

    # Step C: compact full_v1 edit (modify both shifts so full_v1 with deduped type_snapshot is chosen).
    w = h.command("coordinator", "shift.action", {
        "workspace_id": w["id"], "shift_ids": [s0["id"], s1["id"]], "action": "unlock", "reason": "Compact full unlock",
    }, revision=w["revision"])["workspace"]
    c_row = _latest_change(h, w["id"])
    assert c_row.before_snapshot[SNAPSHOT_FORMAT_KEY] == FULL_FORMAT
    assert len(c_row.before_snapshot[TYPE_SNAPSHOTS_KEY]) == 1

    # Session and day history read seamlessly across legacy + delta_v1 + full_v1!
    s0_hist = h.get("auditor", f"/api/workspaces/{w['id']}/shifts/{s0['id']}/history")["entries"]
    s1_hist = h.get("auditor", f"/api/workspaces/{w['id']}/shifts/{s1['id']}/history")["entries"]
    day5_hist = h.get("auditor", f"/api/workspaces/{w['id']}/days/2026-10-05/history")["entries"]
    day6_hist = h.get("auditor", f"/api/workspaces/{w['id']}/days/2026-10-06/history")["entries"]
    assert any("Removed " in c for e in s0_hist for c in e["changes"])
    assert [e["changes"] for e in s1_hist[:2]] == [["Unlocked"], ["Locked"]]
    assert any(e["session"]["id"] == s0["id"] for e in day5_hist)
    assert any(e["session"]["id"] == s1["id"] for e in day6_hist)

    # Undo all three steps across full_v1 -> delta_v1 -> legacy full!
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == after_b
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == after_a
    w = undo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == before_a["shifts"]

    # Redo back into Step A works cleanly too.
    w = redo(h, w)["workspace"]
    assert _db_content(h, w["id"])["shifts"] == after_a


def test_single_edit_snapshot_size_is_o1_and_bulk_deduplicates_duty_types(h):
    def build_rota(name: str, count: int):
        w = h.workspace(name, "2026-10-04", "2026-11-01")
        with transaction(h.app.state.engine, write=True) as db:
            typ = db.get(m.AssignmentType, h.seed["type"])
            type_snap = record(typ)
            base_start = datetime(2026, 10, 5, 8, 0, tzinfo=timezone.utc)
            for idx in range(count):
                day_offset = idx % 20
                hour_offset = (idx // 20) % 10
                start = base_start + timedelta(days=day_offset, hours=hour_offset)
                shift = m.Shift(
                    id=m.uid(), workspace_id=w["id"], assignment_type_id=typ.id,
                    type_revision=typ.revision, type_snapshot=type_snap,
                    location_id=h.seed["locations"][0], start=start, end=start + timedelta(hours=2),
                )
                db.add(shift)
                db.add(m.ShiftService(shift_id=shift.id, service_id=h.seed["services"][0]))
        return h.detail(w)

    small = build_rota("Small 20", 20)
    large = build_rota("Large 200", 200)

    def single_edit_bytes(detail):
        w = detail["workspace"]
        s0 = detail["shifts"][0]
        saved = h.command("coordinator", "shift.update", shift_edit_payload(h, w, s0, people=[h.seed["people"][0]]),
                          revision=w["revision"])["workspace"]
        change = _latest_change(h, saved["id"])
        assert change.before_snapshot[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
        assert len(change.before_snapshot["shifts"]) == 1
        return _snapshot_bytes(change.before_snapshot), saved

    small_bytes, _ = single_edit_bytes(small)
    large_bytes, large_w = single_edit_bytes(large)
    assert small_bytes < 8_000
    assert large_bytes < 8_000
    # O(1) w.r.t. rota size: 10x more sessions changes stored bytes by < 10%.
    assert abs(large_bytes - small_bytes) < 500

    # Bulk edit across all 200 sessions deduplicates the shared type_snapshot into 1 table entry.
    full_before_raw = _snapshot_bytes(_db_content(h, large_w["id"]))
    all_ids = [row["id"] for row in large["shifts"]]
    bulk_saved = h.command("coordinator", "shift.action", {
        "workspace_id": large_w["id"], "shift_ids": all_ids, "action": "lock", "reason": "Bulk lock 200",
    }, revision=large_w["revision"])["workspace"]
    bulk_change = _latest_change(h, bulk_saved["id"])
    assert bulk_change.before_snapshot[SNAPSHOT_FORMAT_KEY] == FULL_FORMAT
    assert len(bulk_change.before_snapshot[TYPE_SNAPSHOTS_KEY]) == 1
    bulk_bytes = _snapshot_bytes(bulk_change.before_snapshot)
    assert bulk_bytes < full_before_raw


def test_api_undo_redo_and_history_fail_closed_on_corrupted_compact_snapshot(h):
    p0, p1 = h.seed["people"][:2]
    w = h.shift(h.workspace("Fail closed", "2026-10-04", "2026-10-18"), people=[p0])["workspace"]
    w = h.shift(w, "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[p1])["workspace"]
    s0 = _db_content(h, w["id"])["shifts"][0]

    edited = h.command("coordinator", "shift.update", shift_edit_payload(h, w, s0, people=[p1]),
                       revision=w["revision"])["workspace"]
    after_edit = _db_content(h, edited["id"])["shifts"]

    # 1. Unknown _snapshot_format refuses Undo and session history without mutating the rota.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.ChangeSet, edited["undo_change_id"])
        original = copy.deepcopy(row.before_snapshot)
        row.before_snapshot = {**original, SNAPSHOT_FORMAT_KEY: "delta_v99"}
    err = undo(h, edited, status=409)["error"]
    assert err["code"] == "UNDO_SNAPSHOT_INVALID"
    assert _db_content(h, edited["id"])["shifts"] == after_edit
    assert h.detail(edited)["workspace"]["revision"] == edited["revision"]
    hist_err = h.get("auditor", f"/api/workspaces/{edited['id']}/shifts/{s0['id']}/history", status=409)["error"]
    assert hist_err["code"] == "UNDO_SNAPSHOT_INVALID"

    # 2. Corrupted shift count refuses Undo without mutating the rota.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.ChangeSet, edited["undo_change_id"])
        row.before_snapshot = {**original, BEFORE_SHIFT_COUNT_KEY: 999}
    err = undo(h, edited, status=409)["error"]
    assert err["code"] == "UNDO_SNAPSHOT_INVALID"
    assert _db_content(h, edited["id"])["shifts"] == after_edit

    # 3. Malformed delta_v1 shift timestamp refuses Undo with 409 UNDO_SNAPSHOT_INVALID (never 422 VALUE_INVALID).
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.ChangeSet, edited["undo_change_id"])
        assert original[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
        row.before_snapshot = {
            **original,
            "shifts": [{**original["shifts"][0], "start": "garbage"}, *original["shifts"][1:]],
        }
    err = undo(h, edited, status=409)["error"]
    assert err["code"] == "UNDO_SNAPSHOT_INVALID"
    assert _db_content(h, edited["id"])["shifts"] == after_edit

    # 4. Restore valid snapshot, Undo cleanly, then corrupt the Undo ChangeSet (both format and timestamp)
    #    and verify Redo fails closed with 409 UNDO_SNAPSHOT_INVALID.
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.ChangeSet, edited["undo_change_id"])
        row.before_snapshot = original
    undone = undo(h, edited)["workspace"]
    after_undo = _db_content(h, undone["id"])["shifts"]
    with transaction(h.app.state.engine, write=True) as db:
        undo_row = db.scalars(
            select(m.ChangeSet).where(m.ChangeSet.workspace_id == undone["id"])
            .order_by(m.ChangeSet.seq.desc()).limit(1)
        ).first()
        undo_original = copy.deepcopy(undo_row.before_snapshot)
        assert undo_original[SNAPSHOT_FORMAT_KEY] == DELTA_FORMAT
        undo_row.before_snapshot = {
            **undo_original,
            "shifts": [{**undo_original["shifts"][0], "start": "garbage"}, *undo_original["shifts"][1:]],
        }
    redo_err = redo(h, undone, status=409)["error"]
    assert redo_err["code"] == "UNDO_SNAPSHOT_INVALID"
    assert _db_content(h, undone["id"])["shifts"] == after_undo
    assert h.detail(undone)["workspace"]["revision"] == undone["revision"]

    with transaction(h.app.state.engine, write=True) as db:
        undo_row = db.scalars(
            select(m.ChangeSet).where(m.ChangeSet.workspace_id == undone["id"])
            .order_by(m.ChangeSet.seq.desc()).limit(1)
        ).first()
        undo_row.before_snapshot = {**undo_original, SNAPSHOT_FORMAT_KEY: "delta_v99"}
    redo_err = redo(h, undone, status=409)["error"]
    assert redo_err["code"] == "UNDO_SNAPSHOT_INVALID"
    assert _db_content(h, undone["id"])["shifts"] == after_undo
    assert h.detail(undone)["workspace"]["revision"] == undone["revision"]

"""Deterministic query-budget, response-equivalence, and cache-isolation tests for Lane R read speedups."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, datetime, timezone
import hashlib
import threading
from uuid import uuid4

from fastapi.responses import JSONResponse
import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.serialization import fast_json_response, projection_json_value
from apps.api.services import (
    leadership,
    planner_tools,
    schedule_view,
    workspace_reads,
)
from apps.api.services.read_projections import source_identity
from packages.contracts import schemas as s
from packages.domain.input_manifest import digest
from tests.clock_support import freeze_clock
from tests.governance_support import identity
from tests.unit_seed import fast_publish, fast_shift, fast_workspace


def _count_queries(engine, fn):
    statements = []

    def listener(_conn, _cur, stmt, _params, _ctx, _many):
        statements.append(stmt)

    event.listen(engine, "before_cursor_execute", listener)
    try:
        result = fn()
    finally:
        event.remove(engine, "before_cursor_execute", listener)
    return result, statements


def _publish_single_shift(h, name="Schedule pub", start="2027-02-01", end="2027-03-01",
                          shift_start="2027-02-10T08:00:00+00:00", shift_end="2027-02-10T12:00:00+00:00"):
    w = fast_workspace(h, name, start=start, end=end)
    res = fast_shift(h, w, shift_start, shift_end)
    w = res["workspace"]
    shift_id = res["shifts"][0]["id"]
    pub = fast_publish(h, w)
    return w, pub, shift_id


def test_shift_rules_loads_only_target_shift_and_matches_full_snapshot(h, monkeypatch):
    """GET /shifts/{id}/rules loads 1 shift (no full-rota or external-shift scan) with identical JSON."""
    freeze_clock(monkeypatch, datetime(2027, 2, 15, 10, 0, tzinfo=timezone.utc))
    h.policy({"kind": "min_rest", "hours": 11}, severity="mandatory")
    h.policy({"kind": "max_duties", "maximum": 3, "window": "week"}, severity="advisory")
    # Create a published neighbour in the same window to ensure external shifts are skipped.
    _publish_single_shift(h, "Neighbour pub", "2027-02-01", "2027-03-01",
                          "2027-02-28T08:00:00+00:00", "2027-02-28T12:00:00+00:00")

    w = fast_workspace(h, "Rules target draft", start="2027-03-01", end="2027-03-20")
    shift_ids = []
    for day in range(2, 12):
        res = fast_shift(h, w, f"2027-03-{day:02d}T08:00:00+00:00", f"2027-03-{day:02d}T12:00:00+00:00")
        w = res["workspace"]
        shift_ids.append(res["shifts"][0]["id"])
    w = h.lifecycle(w, "validate")["workspace"]
    target_id = shift_ids[0]
    client = h.client("coordinator")

    # Capture calls to domain_snapshot to verify own_shifts has length 1 and include_external=False.
    calls = []
    orig_snapshot = snapshots.domain_snapshot

    def spy_snapshot(*args, **kwargs):
        calls.append({
            "own_len": len(kwargs["own_shifts"]) if kwargs.get("own_shifts") is not None else None,
            "include_external": kwargs.get("include_external", True),
            "include_manifest": kwargs.get("include_manifest", True),
            "include_fairness": kwargs.get("include_fairness", True),
            "include_objectives": kwargs.get("include_objectives", True),
        })
        return orig_snapshot(*args, **kwargs)

    monkeypatch.setattr(snapshots, "domain_snapshot", spy_snapshot)
    fast_resp = client.get(f"/api/workspaces/{w['id']}/shifts/{target_id}/rules")
    assert fast_resp.status_code == 200
    assert len(calls) == 1
    assert calls[0] == {
        "own_len": 1,
        "include_external": False,
        "include_manifest": False,
        "include_fairness": False,
        "include_objectives": False,
    }

    # Compare against forcing full domain_snapshot (all shifts + external + manifest).
    def full_snapshot(db, workspace, *args, **kwargs):
        return orig_snapshot(db, workspace)

    monkeypatch.setattr(snapshots, "domain_snapshot", full_snapshot)
    slow_resp = client.get(f"/api/workspaces/{w['id']}/shifts/{target_id}/rules")
    assert slow_resp.status_code == 200
    assert fast_resp.json() == slow_resp.json()

    # 404 for unknown shift id still holds.
    missing = client.get(f"/api/workspaces/{w['id']}/shifts/{uuid4()}/rules")
    assert missing.status_code == 404


def test_lead_context_loads_only_target_shift_and_matches_full_snapshot(h, monkeypatch):
    """POST /lead-context skips full-rota shifts and manifest when fingerprint is cached, with exact equality."""
    freeze_clock(monkeypatch, datetime(2027, 2, 15, 10, 0, tzinfo=timezone.utc))
    w = fast_workspace(h, "Lead ctx draft", start="2027-03-01", end="2027-03-20")
    shift_ids = []
    for day in range(2, 10):
        res = fast_shift(h, w, f"2027-03-{day:02d}T08:00:00+00:00", f"2027-03-{day:02d}T12:00:00+00:00")
        w = res["workspace"]
        shift_ids.append(res["shifts"][0]["id"])
    w = h.lifecycle(w, "validate")["workspace"]
    detail = h.detail(w)
    target = next(sh for sh in detail["shifts"] if sh["id"] == shift_ids[0])
    body = {
        "shift_id": target["id"],
        "shift": {
            "assignment_type_id": target["assignment_type_id"],
            "location_id": target["location_id"],
            "service_ids": target["service_ids"],
            "start": target["start"],
            "end": target["end"],
            "attributes": target["attributes"],
            "participants": [
                {k: p[k] for k in s.ParticipantInput.model_fields if k in p}
                for p in target["participants"]
            ],
        },
        "person_ids": list(h.seed["people"][:3]),
    }
    client = h.client("coordinator")

    calls = []
    orig_snapshot = leadership.domain_snapshot

    def spy_snapshot(*args, **kwargs):
        calls.append({
            "own_len": len(kwargs["own_shifts"]) if kwargs.get("own_shifts") is not None else None,
            "include_external": kwargs.get("include_external", True),
            "include_manifest": kwargs.get("include_manifest", True),
        })
        return orig_snapshot(*args, **kwargs)

    monkeypatch.setattr(leadership, "domain_snapshot", spy_snapshot)
    fast_resp = client.post(f"/api/workspaces/{w['id']}/lead-context", json=body)
    assert fast_resp.status_code == 200
    assert len(calls) == 1
    assert calls[0] == {"own_len": 1, "include_external": False, "include_manifest": False}

    # New (unsaved) shift with shift_id=None loads 0 shifts.
    calls.clear()
    new_body = {**body, "shift_id": None}
    fast_new = client.post(f"/api/workspaces/{w['id']}/lead-context", json=new_body)
    assert fast_new.status_code == 200
    assert calls[0]["own_len"] == 0

    # Compare both responses against forcing full domain_snapshot.
    monkeypatch.setattr(leadership, "domain_snapshot", lambda db, ws, *a, **kw: orig_snapshot(db, ws, include_manifest=True))
    monkeypatch.setattr(leadership, "clock_projected_inputs", lambda db, ws: True)
    slow_resp = client.post(f"/api/workspaces/{w['id']}/lead-context", json=body)
    slow_new = client.post(f"/api/workspaces/{w['id']}/lead-context", json=new_body)
    assert slow_resp.status_code == 200 and slow_new.status_code == 200
    assert fast_resp.json() == slow_resp.json()
    assert fast_new.json() == slow_new.json()


def test_workspace_read_avoids_check_stamp_and_matches_projection_json(h, monkeypatch):
    """GET /api/workspaces/{id} skips check_stamp when stored_check exists and emits byte-identical JSON."""
    w = fast_shift(h, fast_workspace(h, "Fast JSON workspace"))["workspace"]
    w = h.lifecycle(w, "validate")["workspace"]
    client = h.client("coordinator")

    stamp_calls = []
    orig_check_stamp = workspace_reads.check_stamp

    def spy_stamp(*args, **kwargs):
        stamp_calls.append(True)
        return orig_check_stamp(*args, **kwargs)

    monkeypatch.setattr(workspace_reads, "check_stamp", spy_stamp)
    resp = client.get(f"/api/workspaces/{w['id']}")
    assert resp.status_code == 200
    assert not stamp_calls, "Warm GET /api/workspaces/{id} should not recompute check_stamp"

    # Byte-for-byte equality between fast_json_response and JSONResponse(projection_json_value(...)).
    payload = resp.json()
    fast_bytes = fast_json_response(payload).body
    slow_bytes = JSONResponse(projection_json_value(payload)).body
    assert fast_bytes == slow_bytes


def test_compact_check_stamp_detects_every_semantic_change_and_keeps_legacy_fallback(h):
    """Compact check_stamp invalidates on every semantic mutation while preserving legacy fallback."""
    w = fast_shift(h, fast_workspace(h, "Compact stamp test"))["workspace"]
    w = h.lifecycle(w, "validate")["workspace"]
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, w["id"])
        base_val = deepcopy(ws.validation)
        base_stamp = workspace_reads.check_stamp(db, ws, validation=base_val)

        # Mutate finding message
        v1 = deepcopy(base_val)
        v1["findings"].append({"code": "MIN_REST", "severity": "error", "shift_id": "s1",
                               "person_id": "p1", "rule_id": "r1", "message": "Rest violated"})
        assert workspace_reads.check_stamp(db, ws, validation=v1) != base_stamp

        # Mutate coverage status
        v2 = deepcopy(base_val)
        if v2["coverage"]:
            v2["coverage"][0]["status"] = "mutated_status"
        else:
            v2["coverage"].append({"shift_id": "s1", "status": "gap", "required": 1, "available": 0})
        assert workspace_reads.check_stamp(db, ws, validation=v2) != base_stamp

        # Mutate stale_shift_ids
        v3 = deepcopy(base_val)
        v3["stale_shift_ids"] = ["s-changed"]
        assert workspace_reads.check_stamp(db, ws, validation=v3) != base_stamp

        # Mutate score
        v4 = deepcopy(base_val)
        v4["score"] = {**(v4.get("score") or {}), "score": -999}
        assert workspace_reads.check_stamp(db, ws, validation=v4) != base_stamp

        # Non-structured payload keeps exact legacy digest format (test_workspace_validation_stamp contract).
        legacy = {"writer": "apps/api/services/planning.py:changed"}
        assert workspace_reads.check_stamp(db, ws, validation=legacy) == digest(
            [source_identity(db), ws.revision, ws.accepted_issues, legacy]
        )


def test_schedule_view_304_zero_shift_loads_and_invalidation_and_isolation(h, monkeypatch):
    """Schedule 304 skips shift loading/overlap work, enforces org/role isolation, and invalidates immediately."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 30, tzinfo=timezone.utc))
    w, pub, shift_id = _publish_single_shift(
        h, "Feb Schedule", "2027-02-01", "2027-03-01",
        "2027-02-10T08:00:00+00:00", "2027-02-10T12:00:00+00:00",
    )
    client = h.client("coordinator")
    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"
    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"

    # Prime caches with 200 responses.
    r_sess = client.get(sess_url)
    r_days = client.get(days_url)
    assert r_sess.status_code == 200 and r_days.status_code == 200
    sess_etag = r_sess.headers["etag"]
    days_etag = r_days.headers["etag"]

    # 304 must NOT load shifts or call session_overlap_flags / published_operational.project.
    overlap_calls = []
    orig_overlap = schedule_view.session_overlap_flags
    monkeypatch.setattr(schedule_view, "session_overlap_flags",
                        lambda *a, **kw: (overlap_calls.append(True), orig_overlap(*a, **kw))[1])

    r_sess_304, sess_sql = _count_queries(
        h.app.state.engine,
        lambda: client.get(sess_url, headers={"If-None-Match": sess_etag}),
    )
    r_days_304, days_sql = _count_queries(
        h.app.state.engine,
        lambda: client.get(days_url, headers={"If-None-Match": days_etag}),
    )
    assert r_sess_304.status_code == 304 and r_days_304.status_code == 304
    assert not overlap_calls, "304 must skip session_overlap_flags"
    assert not any("FROM shifts" in sql for sql in sess_sql), "sessions 304 must not query shifts"
    assert not any("FROM shifts" in sql for sql in days_sql), "days 304 must not query shifts"
    monkeypatch.setattr(schedule_view, "session_overlap_flags", orig_overlap)

    # Immediate invalidation on Availability (leave) added overlapping the published duty.
    person_id = r_sess.json()["shifts"][0]["participants"][0]["person_id"]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(
            department_id=h.seed["department_id"],
            person_id=person_id,
            kind="approved_leave",
            start=datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc),
            end=datetime(2027, 2, 10, 11, 0, tzinfo=timezone.utc),
            counts_as_unavailable=True,
            retracted=False,
            private_reason="",
            recorded_by=h.seed["identities"]["coordinator"],
        ))
        org = db.get(m.Organisation, h.seed["organisation_id"])
        org.availability_revision += 1

    r_sess_after_leave = client.get(sess_url, headers={"If-None-Match": sess_etag})
    r_days_after_leave = client.get(days_url, headers={"If-None-Match": days_etag})
    assert r_sess_after_leave.status_code == 200
    assert r_days_after_leave.status_code == 200
    assert r_sess_after_leave.headers["etag"] != sess_etag
    assert r_days_after_leave.headers["etag"] != days_etag
    # Confirm the operational warning is present at 09:00 before leave end (11:00).
    sess_warn_etag = r_sess_after_leave.headers["etag"]
    days_warn_etag = r_days_after_leave.headers["etag"]
    assert r_days_after_leave.json()["sources"][0]["operational"]["conflicting_assignments"] == 1

    # Clock advancing past warning end (11:00 -> 11:05) MUST invalidate cached ETag and operational cache!
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 11, 5, tzinfo=timezone.utc))
    r_days_expired = client.get(days_url, headers={"If-None-Match": days_warn_etag})
    r_sess_expired = client.get(sess_url, headers={"If-None-Match": sess_warn_etag})
    assert r_days_expired.status_code == 200
    assert r_sess_expired.status_code == 200
    assert r_days_expired.json()["sources"][0]["operational"]["conflicting_assignments"] == 0

    # Role / access-change invalidation: demoting coordinator -> auditor/staff or revoking role invalidates ETag.
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 30, tzinfo=timezone.utc))
    staff_client = h.client("staff")
    r_staff = staff_client.get(days_url)
    assert r_staff.status_code == 200
    staff_etag = r_staff.headers["etag"]
    assert staff_etag != days_warn_etag
    # Sending coordinator's ETag as staff must NOT return 304.
    assert staff_client.get(days_url, headers={"If-None-Match": days_warn_etag}).status_code == 200

    # Granting coordinator role to staff changes their effective roles and MUST invalidate their old ETag.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(
            identity_id=h.seed["identities"]["staff"],
            department_id=h.seed["department_id"],
            role="coordinator",
            starts_on=date(2020, 1, 1),
        ))
    r_staff_promoted = staff_client.get(days_url, headers={"If-None-Match": staff_etag})
    assert r_staff_promoted.status_code == 200
    assert r_staff_promoted.headers["etag"] != staff_etag

    # Revoking ALL roles from an identity returns 403 even with a previously valid ETag.
    temp_id = identity(h, "temp_reader", ["auditor"], None)
    revoked_client = h.client("temp_reader")
    r_temp = revoked_client.get(days_url)
    assert r_temp.status_code == 200
    temp_etag = r_temp.headers["etag"]
    with transaction(h.app.state.engine, write=True) as db:
        for rb in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == temp_id)):
            db.delete(rb)
    assert revoked_client.get(days_url, headers={"If-None-Match": temp_etag}).status_code == 403

    # Immediate invalidation on publication effective_until change (even without bumping revision).
    cur_etag = client.get(sess_url).headers["etag"]
    with transaction(h.app.state.engine, write=True) as db:
        p_row = db.scalar(select(m.Publication).where(m.Publication.workspace_id == w["id"]))
        p_row.effective_until = date(2027, 2, 20)
    assert client.get(sess_url, headers={"If-None-Match": cur_etag}).status_code == 200


def test_cross_organisation_cache_isolation(h, monkeypatch):
    """Caches (_summaries, _schedule_etags, _operational_cache, _SHARED_INPUTS_CACHE) are isolated by organisation_id."""
    from apps.api.auth import PASSWORDS
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import second_organisation

    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 30, tzinfo=timezone.utc))
    _publish_single_shift(
        h, "Org1 Pub", "2027-02-01", "2027-03-01",
        "2027-02-10T08:00:00+00:00", "2027-02-10T12:00:00+00:00",
    )
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
        org1 = db.get(m.Organisation, h.seed["organisation_id"])
        org2 = db.get(m.Organisation, other["organisation_id"])
        s1 = workspace_reads.cached_shared_inputs(db, org1)
        s2 = workspace_reads.cached_shared_inputs(db, org2)
        assert s1["organisation"]["id"] == org1.id
        assert s2["organisation"]["id"] == org2.id
        assert set(s1["people"]).isdisjoint(set(s2["people"]))

        # Mutating org2 person invalidates org2 cache without leaking org1 data.
        p2 = m.Person(organisation_id=org2.id, display_name="Org2 Synthetic")
        db.add(p2)
        db.flush()
        org2_id = org2.id
        p2_id = p2.id
    h.seed["identities"].update(other["identities"])
    with transaction(h.app.state.engine) as db:
        org2 = db.get(m.Organisation, org2_id)
        s2_after = workspace_reads.cached_shared_inputs(db, org2)
        assert p2_id in s2_after["people"]
        assert p2_id not in workspace_reads.cached_shared_inputs(db, db.get(m.Organisation, h.seed["organisation_id"]))["people"]

    # Prime schedule caches for org1, then verify org2 gets isolated 200 responses and distinct cache keys.
    org1_client = h.client("coordinator")
    org2_client = h.client("b_coordinator")
    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"
    r1_days = org1_client.get(days_url)
    r1_sess = org1_client.get(sess_url)
    assert r1_days.status_code == 200 and len(r1_days.json()["sources"]) == 1
    assert r1_sess.status_code == 200 and len(r1_sess.json()["shifts"]) == 1

    r2_days = org2_client.get(days_url, headers={"If-None-Match": r1_days.headers["etag"]})
    r2_sess = org2_client.get(sess_url, headers={"If-None-Match": r1_sess.headers["etag"]})
    assert r2_days.status_code == 200 and r2_days.json()["sources"] == []
    assert r2_sess.status_code == 200 and r2_sess.json()["shifts"] == []
    assert r2_days.headers["etag"] != r1_days.headers["etag"]
    assert r2_sess.headers["etag"] != r1_sess.headers["etag"]
    # Verify _summaries, _schedule_etags, and _operational_cache keys explicitly carry organisation_id.
    assert any(k[1] == h.seed["organisation_id"] for k in schedule_view._summaries)
    etag_org_ids = {(k[4][0] if k[1] == "days" else k[3][0]) for k in schedule_view._schedule_etags}
    assert h.seed["organisation_id"] in etag_org_ids
    assert org2_id in etag_org_ids
    assert any(k[3][0] == h.seed["organisation_id"] for k in schedule_view._operational_cache)


def test_planner_tools_difference_equivalence():
    """O(K) difference() produces exact same changes, counts, and unchanged tally across all pairing cases."""
    base_shift = {
        "assignment_type_id": "t1", "type_revision": 1, "type_snapshot": {"id": "t1", "name": "Clinic"},
        "location_id": "l1", "service_ids": ["s1"],
        "start": "2027-03-01T08:00:00+00:00", "end": "2027-03-01T12:00:00+00:00",
        "attributes": {}, "cancelled": False, "locked": False, "series_id": None,
        "participants": [],
    }
    before = [
        {"id": "same-1", **base_shift},
        {"id": "clone-a", **base_shift, "start": "2027-03-02T08:00:00+00:00", "end": "2027-03-02T12:00:00+00:00"},
        {"id": "clone-b", **base_shift, "start": "2027-03-02T08:00:00+00:00", "end": "2027-03-02T12:00:00+00:00"},
        {"id": "mod-1", **base_shift, "start": "2027-03-03T08:00:00+00:00", "end": "2027-03-03T12:00:00+00:00"},
        {"id": "anchor-1", **base_shift, "start": "2027-03-04T08:00:00+00:00", "end": "2027-03-04T12:00:00+00:00"},
        {"id": "removed-1", **base_shift, "start": "2027-03-05T08:00:00+00:00", "end": "2027-03-05T12:00:00+00:00"},
    ]
    after = [
        {"id": "same-1", **base_shift},
        {"id": "clone-x", **base_shift, "start": "2027-03-02T08:00:00+00:00", "end": "2027-03-02T12:00:00+00:00"},
        {"id": "mod-1", **base_shift, "start": "2027-03-03T08:00:00+00:00", "end": "2027-03-03T12:00:00+00:00", "locked": True},
        {"id": "anchor-new", **base_shift, "start": "2027-03-04T08:00:00+00:00", "end": "2027-03-04T12:00:00+00:00", "cancelled": True},
        {"id": "added-1", **base_shift, "start": "2027-03-06T08:00:00+00:00", "end": "2027-03-06T12:00:00+00:00"},
    ]
    diff = planner_tools.difference(before, after)
    assert diff["unchanged"] == 2  # same-1 + one clone
    assert diff["counts"] == {"added": 1, "removed": 2, "changed": 2}
    bases = {(c["before_id"], c["after_id"]): c["basis"] for c in diff["changes"] if c["kind"] == "changed"}
    assert bases == {
        ("mod-1", "mod-1"): "stable_session_id",
        ("anchor-1", "anchor-new"): "unique_type_location_time_anchor",
    }
    assert diff["ambiguous_pairing"] is False


def test_process_caches_enforce_lru_bounds_engine_and_input_revision_isolation(h, monkeypatch):
    """Process-level caches enforce LRU bounds, engine/org/dept/input-revision keys, and write-session bypass."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 30, tzinfo=timezone.utc))
    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        before = workspace_reads.cached_shared_inputs(db, org)
        # Second read in a clean session hits _SHARED_INPUTS_CACHE.
        before_2 = workspace_reads.cached_shared_inputs(db, org)
        assert before == before_2

    # Mutating a department catalogue input (Location) invalidates _SHARED_INPUTS_CACHE immediately.
    with transaction(h.app.state.engine, write=True) as db:
        loc = db.get(m.Location, h.seed["locations"][0])
        loc.name = "Renamed Synthetic Location"
        loc.revision += 1
        # Dirty/write session must bypass the cache and see the uncommitted edit.
        org = db.get(m.Organisation, h.seed["organisation_id"])
        in_write = workspace_reads.cached_shared_inputs(db, org)
        assert in_write["locations"][loc.id]["name"] == "Renamed Synthetic Location"

    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        after = workspace_reads.cached_shared_inputs(db, org)
        assert after["locations"][h.seed["locations"][0]]["name"] == "Renamed Synthetic Location"
        # Old revision for the same (engine, org) was evicted rather than retained.
        same_org_keys = [k for k in workspace_reads._SHARED_INPUTS_CACHE
                         if k[0]() is h.app.state.engine and k[1] == org.id]
        assert len(same_org_keys) == 1

    # Verify bounded LRU caps across all Lane R process caches.
    assert len(workspace_reads._SHARED_INPUTS_CACHE) <= 16
    assert len(schedule_view._summaries) <= 64
    assert len(schedule_view._operational_cache) <= 128
    assert len(schedule_view._schedule_etags) <= 256


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def _shared_inputs_cache_hashes(engine):
    with workspace_reads._SHARED_INPUTS_LOCK:
        return {
            key: hashlib.sha256(val).hexdigest()
            for key, val in workspace_reads._SHARED_INPUTS_CACHE.items()
            if key[0]() is engine and isinstance(val, bytes)
        }


def test_cached_shared_inputs_immutable_across_all_rota_states_and_concurrent_threads(backend, monkeypatch):
    """cached_shared_inputs stores immutable bytes, never aliases nested rows, and stays unchanged across
    draft, submitted, published, amendment, and capacity-override rotas as well as concurrent threads."""
    h = backend
    freeze_clock(monkeypatch, datetime(2027, 2, 15, 10, 0, tzinfo=timezone.utc))
    h.policy({"kind": "min_rest", "hours": 11}, severity="mandatory")

    # 1. Direct mutation test on both cold miss and warm hit.
    workspace_reads._SHARED_INPUTS_CACHE.clear()
    pid = h.seed["people"][0]
    lid = h.seed["locations"][0]
    with transaction(h.app.state.engine) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        first = workspace_reads.cached_shared_inputs(db, org)
        orig_person = first["people"][pid]["display_name"]
        orig_loc = first["locations"][lid]["name"]
        hashes_after_miss = _shared_inputs_cache_hashes(h.app.state.engine)
        assert hashes_after_miss, "cached_shared_inputs must store immutable bytes"

        # Mutating returned nested dicts from the miss call must not alter the cache.
        first["people"][pid]["display_name"] = "MUTATED_AFTER_MISS"
        first["locations"][lid]["name"] = "MUTATED_LOC_MISS"
        assert _shared_inputs_cache_hashes(h.app.state.engine) == hashes_after_miss

        second = workspace_reads.cached_shared_inputs(db, org)
        assert second["people"][pid]["display_name"] == orig_person
        assert second["locations"][lid]["name"] == orig_loc
        assert second["people"][pid] is not first["people"][pid]

        # Mutating returned nested dicts from a warm hit must not alter subsequent hits.
        second["people"][pid]["display_name"] = "MUTATED_AFTER_HIT"
        second["locations"][lid]["name"] = "MUTATED_LOC_HIT"
        third = workspace_reads.cached_shared_inputs(db, org)
        assert third["people"][pid]["display_name"] == orig_person
        assert third["locations"][lid]["name"] == orig_loc
        assert _shared_inputs_cache_hashes(h.app.state.engine) == hashes_after_miss

    # 2. Build all 5 rota states: draft, submitted, published, amendment, and capacity-override draft.
    start_iso, end_iso = "2027-03-04T08:00:00+00:00", "2027-03-04T12:00:00+00:00"
    w_draft = fast_workspace(h, "Immut Draft", start="2027-03-01", end="2027-03-10")
    r_draft = fast_shift(h, w_draft, start_iso, end_iso)
    w_draft = h.lifecycle(r_draft["workspace"], "validate")["workspace"]
    s_draft = r_draft["shifts"][0]["id"]

    w_sub = fast_workspace(h, "Immut Submitted", start="2027-03-11", end="2027-03-20")
    r_sub = fast_shift(h, w_sub, "2027-03-12T08:00:00+00:00", "2027-03-12T12:00:00+00:00")
    w_sub = h.lifecycle(r_sub["workspace"], "submit")["workspace"]
    s_sub = r_sub["shifts"][0]["id"]

    w_pub = fast_workspace(h, "Immut Published", start="2027-03-21", end="2027-03-30")
    r_pub = fast_shift(h, w_pub, "2027-03-22T08:00:00+00:00", "2027-03-22T12:00:00+00:00")
    pub_res = fast_publish(h, r_pub["workspace"])
    w_pub = h.detail(r_pub["workspace"])["workspace"]
    s_pub = r_pub["shifts"][0]["id"]

    w_amend = h.workspace("Immut Amendment", start="2027-03-21", end="2027-03-30", base=pub_res["publication_id"])
    am_detail = h.detail(w_amend)
    s_amend = am_detail["shifts"][0]["id"]

    # Capacity-override draft: create draft (capturing location capacity), then mutate live location capacity
    # so domain_snapshot runs booked_catalogue_row / _complete_draft_location_ancestry / live_safety_inputs.
    w_cap = fast_workspace(h, "Immut Capacity Override", start="2027-04-01", end="2027-04-10")
    r_cap = fast_shift(h, w_cap, "2027-04-02T08:00:00+00:00", "2027-04-02T12:00:00+00:00")
    w_cap = h.lifecycle(r_cap["workspace"], "validate")["workspace"]
    s_cap = r_cap["shifts"][0]["id"]
    with transaction(h.app.state.engine, write=True) as db:
        loc = db.get(m.Location, lid)
        loc.capacity = (loc.capacity or 2) + 5
        loc.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1

    rotas = [
        ("draft", w_draft["id"], s_draft, start_iso, end_iso),
        ("submitted", w_sub["id"], s_sub, "2027-03-12T08:00:00+00:00", "2027-03-12T12:00:00+00:00"),
        ("published", w_pub["id"], s_pub, "2027-03-22T08:00:00+00:00", "2027-03-22T12:00:00+00:00"),
        ("amendment", w_amend["id"], s_amend, "2027-03-22T08:00:00+00:00", "2027-03-22T12:00:00+00:00"),
        ("capacity_override", w_cap["id"], s_cap, "2027-04-02T08:00:00+00:00", "2027-04-02T12:00:00+00:00"),
    ]

    coord = h.client("coordinator")

    def lead_body(sid, s_iso, e_iso):
        return {
            "shift_id": sid,
            "shift": {
                "assignment_type_id": h.seed["type"],
                "location_id": lid,
                "service_ids": [h.seed["services"][0]],
                "start": s_iso,
                "end": e_iso,
                "participants": [{"person_id": pid, "start": s_iso, "end": e_iso}],
            },
            "person_ids": [pid],
        }

    # Prime the cache on the first rota, record hashes, then hit BOTH endpoints across ALL 5 rotas.
    workspace_reads._SHARED_INPUTS_CACHE.clear()
    prime = coord.get(f"/api/workspaces/{w_draft['id']}/shifts/{s_draft}/rules")
    assert prime.status_code == 200
    warm_hashes = _shared_inputs_cache_hashes(h.app.state.engine)
    assert len(warm_hashes) == 1

    warm_answers = {}
    for label, wid, sid, s_iso, e_iso in rotas:
        r_rules = coord.get(f"/api/workspaces/{wid}/shifts/{sid}/rules")
        assert r_rules.status_code == 200, f"{label} rules failed: {r_rules.text}"
        assert _shared_inputs_cache_hashes(h.app.state.engine) == warm_hashes, f"{label} rules mutated cache"

        r_lead = coord.post(f"/api/workspaces/{wid}/lead-context", json=lead_body(sid, s_iso, e_iso))
        assert r_lead.status_code == 200, f"{label} lead-context failed: {r_lead.text}"
        assert _shared_inputs_cache_hashes(h.app.state.engine) == warm_hashes, f"{label} lead-context mutated cache"
        warm_answers[label] = (r_rules.json(), r_lead.json())

    # 3. Concurrent two-thread check on a warm cache (using separate TestClient instances sharing the app).
    from fastapi.testclient import TestClient
    cookies = dict(coord.cookies)
    headers = {"origin": h.settings.public_origin, "x-csrf-token": cookies["rota_csrf"]}
    barrier = threading.Barrier(2)

    def run_thread(kind):
        with TestClient(h.app, base_url=h.settings.public_origin, cookies=cookies, headers=headers) as cl:
            barrier.wait(timeout=10)
            if kind == "rules":
                resp = cl.get(f"/api/workspaces/{w_cap['id']}/shifts/{s_cap}/rules")
            else:
                resp = cl.post(
                    f"/api/workspaces/{w_sub['id']}/lead-context",
                    json=lead_body(s_sub, "2027-03-12T08:00:00+00:00", "2027-03-12T12:00:00+00:00"),
                )
            assert resp.status_code == 200, resp.text
            return resp.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_rules = pool.submit(run_thread, "rules")
        f_lead = pool.submit(run_thread, "lead")
        concurrent_rules = f_rules.result()
        concurrent_lead = f_lead.result()

    assert _shared_inputs_cache_hashes(h.app.state.engine) == warm_hashes
    assert concurrent_rules == warm_answers["capacity_override"][0]
    assert concurrent_lead == warm_answers["submitted"][1]

    # 4. Compare second rota answers against a cold cache (0 differences).
    for label, wid, sid, s_iso, e_iso in rotas:
        workspace_reads._SHARED_INPUTS_CACHE.clear()
        cold_rules = coord.get(f"/api/workspaces/{wid}/shifts/{sid}/rules")
        workspace_reads._SHARED_INPUTS_CACHE.clear()
        cold_lead = coord.post(f"/api/workspaces/{wid}/lead-context", json=lead_body(sid, s_iso, e_iso))
        assert cold_rules.status_code == 200 and cold_lead.status_code == 200
        assert cold_rules.json() == warm_answers[label][0], f"{label} rules differed from cold cache"
        assert cold_lead.json() == warm_answers[label][1], f"{label} lead-context differed from cold cache"


def test_warm_cache_invalidation_on_role_membership_and_share_revocation(backend, monkeypatch):
    """On a warm cache (SQLite and PostgreSQL), revoking a role, revoking a membership, or revoking
    a workspace share immediately refuses or invalidates If-None-Match reads."""
    h = backend
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 30, tzinfo=timezone.utc))
    a, b = h.seed["people"][0], h.seed["people"][1]
    w_pub = fast_workspace(h, "Revocation Pub", start="2027-02-01", end="2027-03-01")
    r_pub = fast_shift(h, w_pub, "2027-02-10T08:00:00+00:00", "2027-02-10T12:00:00+00:00", people=[a, b])
    fast_publish(h, r_pub["workspace"])

    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"
    colleague_url = sess_url + "&include_colleagues=true"

    # 1. Role revocation on warm cache (both downgrade and full revocation).
    temp_coord_id = identity(h, "warm_revoke_coord", ["coordinator", "staff"], a)
    temp_client = h.client("warm_revoke_coord")
    r_days = temp_client.get(days_url)
    r_sess = temp_client.get(sess_url)
    assert r_days.status_code == 200 and r_sess.status_code == 200
    days_etag, sess_etag = r_days.headers["etag"], r_sess.headers["etag"]
    assert temp_client.get(days_url, headers={"If-None-Match": days_etag}).status_code == 304
    assert temp_client.get(sess_url, headers={"If-None-Match": sess_etag}).status_code == 304

    # Revoke coordinator role (leaving staff) -> immediate 200 with new ETag, never stale 304.
    with transaction(h.app.state.engine, write=True) as db:
        for rb in db.scalars(select(m.RoleBinding).where(
            m.RoleBinding.identity_id == temp_coord_id, m.RoleBinding.role == "coordinator"
        )):
            db.delete(rb)
    r_days_down = temp_client.get(days_url, headers={"If-None-Match": days_etag})
    r_sess_down = temp_client.get(sess_url, headers={"If-None-Match": sess_etag})
    assert r_days_down.status_code == 200 and r_days_down.headers["etag"] != days_etag
    assert r_sess_down.status_code == 200 and r_sess_down.headers["etag"] != sess_etag

    # Revoke remaining staff role -> immediate 403 even with fresh warm ETag.
    staff_days_etag = r_days_down.headers["etag"]
    staff_sess_etag = r_sess_down.headers["etag"]
    assert temp_client.get(days_url, headers={"If-None-Match": staff_days_etag}).status_code == 304
    with transaction(h.app.state.engine, write=True) as db:
        for rb in db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id == temp_coord_id)):
            db.delete(rb)
    assert temp_client.get(days_url, headers={"If-None-Match": staff_days_etag}).status_code == 403
    assert temp_client.get(sess_url, headers={"If-None-Match": staff_sess_etag}).status_code == 403

    # 2. Membership revocation on warm cache -> immediate invalidation (200 with new ETag) across
    # schedule/sessions?include_colleagues=true, schedule/days (with live draft), and workspaces/{id}.
    draft_w = fast_workspace(h, "Membership Draft", start="2027-02-01", end="2027-03-01")
    draft_w = fast_shift(h, draft_w, "2027-02-11T08:00:00+00:00", "2027-02-11T12:00:00+00:00", people=[a, b])["workspace"]
    draft_w = h.lifecycle(draft_w, "validate")["workspace"]
    draft_url = f"/api/workspaces/{draft_w['id']}"

    staff_client = h.client("staff")
    coord_client = h.client("coordinator")
    r_col = staff_client.get(colleague_url)
    r_coord_days = coord_client.get(days_url)
    r_draft_ws = coord_client.get(draft_url)
    assert r_col.status_code == 200 and r_coord_days.status_code == 200 and r_draft_ws.status_code == 200
    col_etag = r_col.headers["etag"]
    coord_days_etag = r_coord_days.headers["etag"]
    draft_etag = r_draft_ws.headers["etag"]
    assert staff_client.get(colleague_url, headers={"If-None-Match": col_etag}).status_code == 304
    assert coord_client.get(days_url, headers={"If-None-Match": coord_days_etag}).status_code == 304
    assert coord_client.get(draft_url, headers={"If-None-Match": draft_etag}).status_code == 304

    with transaction(h.app.state.engine, write=True) as db:
        mem = db.scalar(select(m.Membership).where(
            m.Membership.department_id == h.seed["department_id"], m.Membership.person_id == b
        ))
        assert mem is not None
        mem.withdrawn = True
        mem.revision += 1
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1
    r_col_after = staff_client.get(colleague_url, headers={"If-None-Match": col_etag})
    r_coord_days_after = coord_client.get(days_url, headers={"If-None-Match": coord_days_etag})
    r_draft_after = coord_client.get(draft_url, headers={"If-None-Match": draft_etag})
    assert r_col_after.status_code == 200 and r_col_after.headers["etag"] != col_etag
    assert r_coord_days_after.status_code == 200 and r_coord_days_after.headers["etag"] != coord_days_etag
    assert r_draft_after.status_code == 200 and r_draft_after.headers["etag"] != draft_etag

    # 3. Share revocation (WorkspaceAccessVersion visibility shared -> private) on warm cache.
    peer_id = identity(h, "warm_share_peer", ["coordinator"], None)
    peer_client = h.client("warm_share_peer")
    shared_w = fast_workspace(h, "Shared Draft", start="2027-02-01", end="2027-03-01")
    shared_r = fast_shift(h, shared_w, "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00", people=[a])
    shared_w = h.lifecycle(shared_r["workspace"], "validate")["workspace"]
    shared_shift_id = shared_r["shifts"][0]["id"]
    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, shared_w["id"])
        ws.created_by = h.seed["identities"]["coordinator"]
        av = m.WorkspaceAccessVersion(
            id=m.uid(), workspace_id=ws.id, revision=1, visibility="shared", purpose="alternative",
            previous_id=ws.access_version_id, actor_id=h.seed["identities"]["coordinator"], reason="Share test",
        )
        db.add(av)
        db.flush()
        ws.access_version_id = av.id

    # Peer primes warm caches for workspace detail, shift rules, and schedule days.
    ws_url = f"/api/workspaces/{shared_w['id']}"
    rules_url = f"/api/workspaces/{shared_w['id']}/shifts/{shared_shift_id}/rules"
    r_peer_ws = peer_client.get(ws_url)
    r_peer_days = peer_client.get(days_url)
    r_peer_rules = peer_client.get(rules_url)
    assert r_peer_ws.status_code == 200 and r_peer_days.status_code == 200 and r_peer_rules.status_code == 200
    assert any(src["id"] == shared_w["id"] for src in r_peer_days.json()["sources"])
    peer_ws_etag = r_peer_ws.headers["etag"]
    peer_days_etag = r_peer_days.headers["etag"]
    assert peer_client.get(ws_url, headers={"If-None-Match": peer_ws_etag}).status_code == 304
    assert peer_client.get(days_url, headers={"If-None-Match": peer_days_etag}).status_code == 304

    # Revoke the share (visibility -> private owned by coordinator A, not peer_id).
    with transaction(h.app.state.engine, write=True) as db:
        ws = db.get(m.Workspace, shared_w["id"])
        av_priv = m.WorkspaceAccessVersion(
            id=m.uid(), workspace_id=ws.id, revision=2, visibility="private", purpose="sandbox",
            previous_id=ws.access_version_id, actor_id=h.seed["identities"]["coordinator"], reason="Revoke share",
        )
        db.add(av_priv)
        db.flush()
        ws.access_version_id = av_priv.id

    # Warm If-None-Match must immediately refuse workspace/rules (404) and drop draft from schedule/days (200).
    assert peer_client.get(ws_url, headers={"If-None-Match": peer_ws_etag}).status_code == 404
    assert peer_client.get(rules_url).status_code == 404
    r_peer_days_after = peer_client.get(days_url, headers={"If-None-Match": peer_days_etag})
    assert r_peer_days_after.status_code == 200
    assert r_peer_days_after.headers["etag"] != peer_days_etag
    assert all(src["id"] != shared_w["id"] for src in r_peer_days_after.json()["sources"])
    assert peer_id != h.seed["identities"]["coordinator"]


def test_planner_tools_difference_treats_int_and_equivalent_float_as_equal():
    """difference() must treat numerically equal values (1 vs 1.0) across cloned shifts as unchanged."""
    base_shift = {
        "id": "s-left",
        "assignment_type_id": "t1",
        "type_revision": 1,
        "type_snapshot": {"name": "Day"},
        "location_id": "l1",
        "service_ids": ["sv1"],
        "start": "2027-02-04T08:00:00+00:00",
        "end": "2027-02-04T12:00:00+00:00",
        "cancelled": False,
        "locked": False,
        "attributes": {"n": 1},
        "series_id": None,
        "participants": [{"person_id": "p1", "start": "2027-02-04T08:00:00+00:00", "end": "2027-02-04T12:00:00+00:00"}],
    }
    cloned_float = {**base_shift, "id": "s-right", "attributes": {"n": 1.0}}
    diff_equal = planner_tools.difference([base_shift], [cloned_float])
    assert diff_equal["counts"] == {"added": 0, "removed": 0, "changed": 0}
    assert diff_equal["unchanged"] == 1
    assert diff_equal["changes"] == []

    cloned_changed = {**base_shift, "id": "s-right-2", "attributes": {"n": 2}}
    diff_changed = planner_tools.difference([base_shift], [cloned_changed])
    assert diff_changed["counts"] == {"added": 0, "removed": 0, "changed": 1}
    assert diff_changed["unchanged"] == 0
    assert diff_changed["changes"][0]["fields"] == ["attributes"]


def test_schedule_days_warm_operational_cache_preserves_z_as_of_suffix(h, monkeypatch):
    """Warm _operational_cache hits in schedule_view.days() keep Pydantic's 'Z' UTC suffix on as_of."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    a = h.seed["people"][0]
    w = fast_workspace(h, "AsOf Z Pub", start="2027-02-01", end="2027-03-01")
    r = fast_shift(h, w, "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00", people=[a])
    fast_publish(h, r["workspace"])

    url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    schedule_view._operational_cache.clear()
    schedule_view._schedule_etags.clear()
    client = h.client("coordinator")

    cold = client.get(url)
    assert cold.status_code == 200
    cold_sources = [src for src in cold.json()["sources"] if src["kind"] == "published"]
    assert cold_sources and cold_sources[0]["operational"]["as_of"] == "2027-02-10T09:00:00Z"

    # Advance clock slightly and clear only _schedule_etags so _operational_cache serves the warm hit.
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 5, tzinfo=timezone.utc))
    schedule_view._schedule_etags.clear()
    warm = client.get(url)
    assert warm.status_code == 200
    warm_sources = [src for src in warm.json()["sources"] if src["kind"] == "published"]
    assert warm_sources and warm_sources[0]["operational"]["as_of"] == "2027-02-10T09:05:00Z"
    assert not warm_sources[0]["operational"]["as_of"].endswith("+00:00")


def test_serialization_normalizes_non_utc_datetimes_to_utc_and_preserves_fingerprints(backend, monkeypatch):
    """record() and shift_link_rows() normalize non-UTC aware datetimes to UTC (+00:00), keeping
    fingerprints, lead-context hashes, and rule freshness identical on non-UTC PostgreSQL sessions."""
    from datetime import timedelta
    from sqlalchemy import event as sql_event, text
    from apps.api.serialization import record, shift_link_rows

    # 1. Direct unit check on record() with a +01:00 aware datetime.
    bst = timezone(timedelta(hours=1))
    dt_bst = datetime(2026, 10, 20, 10, 0, tzinfo=bst)
    row = m.Shift(
        id="sh-tz",
        workspace_id="ws-tz",
        assignment_type_id="at-tz",
        type_revision=1,
        type_snapshot={"name": "Day"},
        location_id="loc-tz",
        start=dt_bst,
        end=datetime(2026, 10, 20, 14, 0, tzinfo=bst),
        created_at=dt_bst,
    )
    projected = record(row)
    assert projected["start"] == "2026-10-20T09:00:00+00:00"
    assert projected["end"] == "2026-10-20T13:00:00+00:00"
    assert projected["created_at"] == "2026-10-20T09:00:00+00:00"

    # 2. End-to-end check: validate in UTC, then read under a non-UTC session (PostgreSQL SET TIME ZONE).
    h = backend
    freeze_clock(monkeypatch, datetime(2026, 10, 20, 9, 0, tzinfo=timezone.utc))
    h.policy({"kind": "min_rest", "hours": 11}, severity="mandatory")
    a = h.seed["people"][0]
    w = fast_workspace(h, "TZ Parity Rota", start="2026-10-18", end="2026-10-25")
    r = fast_shift(h, w, "2026-10-20T08:00:00+00:00", "2026-10-20T12:00:00+00:00", people=[a])
    w = h.lifecycle(r["workspace"], "validate")["workspace"]
    sid = r["shifts"][0]["id"]

    client = h.client("coordinator")
    lead_payload = {
        "shift_id": sid,
        "shift": {
            "assignment_type_id": h.seed["type"],
            "location_id": h.seed["locations"][0],
            "service_ids": [h.seed["services"][0]],
            "start": "2026-10-20T08:00:00+00:00",
            "end": "2026-10-20T12:00:00+00:00",
            "participants": [{"person_id": a, "start": "2026-10-20T08:00:00+00:00", "end": "2026-10-20T12:00:00+00:00"}],
        },
        "person_ids": [a],
    }

    utc_ws = client.get(f"/api/workspaces/{w['id']}").json()
    utc_rules = client.get(f"/api/workspaces/{w['id']}/shifts/{sid}/rules").json()
    utc_lead = client.post(f"/api/workspaces/{w['id']}/lead-context", json=lead_payload).json()
    assert utc_rules["fresh"] is True

    if h.app.state.engine.dialect.name == "postgresql":
        def set_london_tz(dbapi_conn, _conn_record, _conn_proxy):
            with dbapi_conn.cursor() as cur:
                cur.execute("SET TIME ZONE 'Europe/London'")
            if not getattr(dbapi_conn, "autocommit", False):
                dbapi_conn.commit()

        sql_event.listen(h.app.state.engine, "checkout", set_london_tz)
        try:
            workspace_reads._SHARED_INPUTS_CACHE.clear()
            with transaction(h.app.state.engine) as db:
                assert db.scalar(text("SHOW TIME ZONE")) == "Europe/London"
                links = list(shift_link_rows(db, [sid], include_participants=True))
                assigns = [item for _, _, item in links if item is not None]
                assert assigns and assigns[0]["start"].endswith("+00:00")
                assert assigns[0]["created_at"].endswith("+00:00")
            london_ws = client.get(f"/api/workspaces/{w['id']}").json()
            london_rules = client.get(f"/api/workspaces/{w['id']}/shifts/{sid}/rules").json()
            london_lead = client.post(f"/api/workspaces/{w['id']}/lead-context", json=lead_payload).json()
            assert london_ws["workspace"]["created_at"] == utc_ws["workspace"]["created_at"]
            assert london_ws["current_fingerprint"] == utc_ws["current_fingerprint"]
            assert london_rules == utc_rules
            assert london_lead == utc_lead
        finally:
            sql_event.remove(h.app.state.engine, "checkout", set_london_tz)
            h.app.state.engine.dispose()


def test_schedule_caches_respect_etag_version_and_4048_staff_finding_allowlist(h, monkeypatch):
    """Bumping _SESSIONS_ETAG_VERSION invalidates both _schedule_etags and _operational_cache, and
    staff /api/schedule/sessions applies #4048's explicit finding allowlist and fixed lead copy."""
    from types import SimpleNamespace

    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    a, b = h.seed["people"][0], h.seed["people"][1]
    with transaction(h.app.state.engine) as db:
        b_name = db.get(m.Person, b).display_name

    # Author allowlisted personal quota + non-allowlisted colleague-naming BALANCE_PAIR policies.
    h.policy({
        "kind": "block_quota", "metric": "duties", "comparison": "maximum", "amount": 1,
        "starts_on": "2027-02-01", "ends_on": "2027-03-01",
    }, {"person_id": a}, severity="advisory")
    h.policy({
        "kind": "balance_goal", "metric": "pair_exposure", "aim": "min_per_pair", "amount": 2,
        "period": "rota", "pairing": "present",
        "partners": {"match": "all", "conditions": [{"field": "person_ids", "values": [b]}]},
    }, {"conditions": {"match": "all", "conditions": [{"field": "person_ids", "values": [a]}]}},
        severity="advisory")

    w = fast_workspace(h, "V5 Allowlist Pub", start="2027-02-01", end="2027-03-01")
    r1 = fast_shift(h, w, "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00", people=[a])
    r2 = fast_shift(h, r1["workspace"], "2027-02-13T08:00:00+00:00", "2027-02-13T12:00:00+00:00", people=[a])
    sid = r1["shifts"][0]["id"]
    fast_publish(h, r2["workspace"])

    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"
    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    staff = h.client("staff")
    schedule_view._schedule_etags.clear()
    schedule_view._operational_cache.clear()

    # 1. Verify #4048 allowlist on /api/schedule/sessions (keeps QUOTA_ABOVE_MAXIMUM, hides BALANCE_PAIR).
    r_v5 = staff.get(sess_url)
    assert r_v5.status_code == 200
    findings = r_v5.json()["findings"]
    codes = {f["code"] for f in findings}
    assert "QUOTA_ABOVE_MAXIMUM" in codes
    assert "BALANCE_PAIR" not in codes
    assert all(b_name not in (f.get("message") or "") for f in findings)

    # Also verify staff_safe_findings directly for LEAD_NOT_QUALIFIED fixed copy and unlisted shift/period codes.
    with transaction(h.app.state.engine) as db:
        staff_actor = SimpleNamespace(
            organisation_id=h.seed["organisation_id"], department_id=h.seed["department_id"],
            identity_id=h.seed["identities"]["staff"], person_id=a, roles=frozenset({"staff"}),
            permits=lambda *r: "staff" in r,
        )
        safe = schedule_view.staff_safe_findings(db, staff_actor, [
            {"code": "LEAD_NOT_QUALIFIED", "severity": "error", "message": "Internal detail about colleague X",
             "shift_id": sid, "person_id": a},
            {"code": "UNLISTED_PLANNER_SECRET", "severity": "warning", "message": "Secret",
             "shift_id": sid, "person_id": a},
            {"code": "UNLISTED_PERIOD_CODE", "severity": "warning", "message": "Secret period",
             "shift_id": None, "person_id": a},
        ], own_shift_ids={sid})
        assert len(safe) == 1 and safe[0]["code"] == "LEAD_NOT_QUALIFIED"
        assert safe[0]["message"] == schedule_view._STAFF_LEAD_MESSAGE
        assert "colleague X" not in safe[0]["message"]

    # Prime warm caches under simulated pre-#4048 version ("v4").
    monkeypatch.setattr(schedule_view, "_SESSIONS_ETAG_VERSION", "v4")
    r_sess_v4 = staff.get(sess_url)
    r_days_v4 = staff.get(days_url)
    assert r_sess_v4.status_code == 200 and r_days_v4.status_code == 200
    etag_sess_v4 = r_sess_v4.headers["etag"]
    etag_days_v4 = r_days_v4.headers["etag"]
    assert staff.get(sess_url, headers={"If-None-Match": etag_sess_v4}).status_code == 304
    assert staff.get(days_url, headers={"If-None-Match": etag_days_v4}).status_code == 304

    # Poison the v4 _operational_cache entry with a sentinel so a stale hit would be immediately visible.
    with schedule_view._SCHEDULE_CACHE_LOCK:
        assert schedule_view._operational_cache
        for k, (projs, created, exp) in list(schedule_view._operational_cache.items()):
            poisoned = {pid: {**proj, "fingerprint": "STALE_PRE_4048"} for pid, proj in projs.items()}
            schedule_view._operational_cache[k] = (poisoned, created, exp)

    # 2. Switch to "v5" (#4048): warm v4 entries in _schedule_etags and _operational_cache must NEVER hit.
    monkeypatch.setattr(schedule_view, "_SESSIONS_ETAG_VERSION", "v5")
    r_sess_after = staff.get(sess_url, headers={"If-None-Match": etag_sess_v4})
    assert r_sess_after.status_code == 200
    assert r_sess_after.headers["etag"] != etag_sess_v4

    r_days_after = staff.get(days_url)
    assert r_days_after.status_code == 200
    pub_sources = [src for src in r_days_after.json()["sources"] if src["kind"] == "published"]
    assert pub_sources and pub_sources[0]["operational"]["fingerprint"] != "STALE_PRE_4048"

    # Bumping _DAYS_ETAG_VERSION also invalidates warm days If-None-Match immediately.
    monkeypatch.setattr(schedule_view, "_DAYS_ETAG_VERSION", schedule_view._DAYS_ETAG_VERSION + "-next")
    r_days_next = staff.get(days_url, headers={"If-None-Match": etag_days_v4})
    assert r_days_next.status_code == 200
    assert r_days_next.headers["etag"] != etag_days_v4


def test_schedule_caches_never_serve_stale_data_across_undo_restore_and_different_edit(h, monkeypatch):
    """edit -> read -> Undo -> different edit -> read (plus archive -> restore where content_revision repeats)
    must never serve a stale cached answer from _schedule_etags, _operational_cache, or _summaries."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    person = h.seed["people"][0]
    w, pub_res, _ = _publish_single_shift(
        h, "Undo Cache Pub", "2027-02-01", "2027-03-01",
        "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00",
    )
    pub_id = pub_res["publication_id"]
    h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "actual_absence",
        "start": "2027-02-12T09:00:00+00:00", "end": "2027-02-12T10:00:00+00:00",
        "private_reason": "Synthetic absence for undo cache test",
    })
    amendment = fast_workspace(h, "Undo Cache Amendment", start="2027-02-01", end="2027-03-01", base=pub_id)
    clone, = h.detail(amendment)["shifts"]
    client = h.client("coordinator")
    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"

    def warning_state(resp):
        pub_src = next(src for src in resp.json()["sources"] if src["id"] == pub_id)
        return pub_src["operational"]["warnings"][0]["action"]["amendment_shift_state"]

    # Prime warm caches at initial matched state.
    r0_days = client.get(days_url)
    r0_sess = client.get(sess_url)
    assert warning_state(r0_days) == warning_state(r0_sess) == "matched"

    # 1. First edit (cancel the cloned duty) -> read (warms caches at first edit).
    edit1 = h.command("coordinator", "shift.action", {
        "workspace_id": amendment["id"], "shift_ids": [clone["id"]],
        "action": "cancel", "reason": "First edit before undo",
    }, revision=amendment["revision"])["workspace"]
    r1_days = client.get(days_url, headers={"If-None-Match": r0_days.headers["etag"]})
    r1_sess = client.get(sess_url, headers={"If-None-Match": r0_sess.headers["etag"]})
    assert r1_days.status_code == 200 and r1_sess.status_code == 200
    assert warning_state(r1_days) == warning_state(r1_sess) == "changed_or_missing"
    assert r1_days.json()["days"].get("2027-02-12", [])
    e1_days, e1_sess = r1_days.headers["etag"], r1_sess.headers["etag"]

    # 2. Undo -> read (returns to matched, must invalidate first edit's caches).
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo first edit"},
                       target=amendment["id"], revision=edit1["revision"])["workspace"]
    r2_days = client.get(days_url, headers={"If-None-Match": e1_days})
    r2_sess = client.get(sess_url, headers={"If-None-Match": e1_sess})
    assert r2_days.status_code == 200 and r2_sess.status_code == 200
    assert warning_state(r2_days) == warning_state(r2_sess) == "matched"
    e2_days, e2_sess = r2_days.headers["etag"], r2_sess.headers["etag"]

    # 3. Different edit (add a second duty on Feb 13 instead of cancelling Feb 12) -> read.
    edit2 = fast_shift(h, undone, "2027-02-13T08:00:00+00:00", "2027-02-13T12:00:00+00:00")["workspace"]
    r3_days = client.get(days_url, headers={"If-None-Match": e1_days})
    r3_sess = client.get(sess_url, headers={"If-None-Match": e1_sess})
    assert r3_days.status_code == 200 and r3_sess.status_code == 200
    assert client.get(days_url, headers={"If-None-Match": e2_days}).status_code == 200
    assert warning_state(r3_days) == warning_state(r3_sess) == "matched"
    # The draft day summary must reflect the new Feb 13 duty, never the undone Feb 12 cancel.
    feb13_draft = [row for row in r3_days.json()["days"].get("2027-02-13", []) if row["source"] == amendment["id"]]
    assert feb13_draft and feb13_draft[0]["sessions"] == 1

    # 4. Archive -> restore repeats content_revision while advancing monotonic revision: must never collide.
    archived = h.command("coordinator", "workspace.archive", {"reason": "Archive before restore"},
                         target=amendment["id"], revision=edit2["revision"])["workspace"]
    r_arch_days = client.get(days_url, headers={"If-None-Match": r3_days.headers["etag"]})
    r_arch_sess = client.get(sess_url, headers={"If-None-Match": r3_sess.headers["etag"]})
    assert r_arch_days.status_code == 200 and r_arch_sess.status_code == 200
    assert warning_state(r_arch_days) == warning_state(r_arch_sess) == "not_created"

    restored = h.command("coordinator", "workspace.restore", {"reason": "Restore amendment"},
                         target=amendment["id"], revision=archived["revision"])["workspace"]
    assert restored["content_revision"] == edit2["content_revision"]
    assert restored["revision"] > edit2["revision"]
    r_rest_days = client.get(days_url, headers={"If-None-Match": r_arch_days.headers["etag"]})
    r_rest_sess = client.get(sess_url, headers={"If-None-Match": r_arch_sess.headers["etag"]})
    assert r_rest_days.status_code == 200 and r_rest_sess.status_code == 200
    assert warning_state(r_rest_days) == warning_state(r_rest_sess) == "matched"


def test_amendment_attributes_and_type_definition_commands_invalidate_warm_schedule_caches(h, monkeypatch):
    """Real shift.update (custom attributes) and shift.action refresh_types (type_snapshot) commands on an
    amendment draft immediately invalidate warm _schedule_etags and _operational_cache."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    person = h.seed["people"][0]
    typ = h.configure("assignment_types", {
        "name": "Custom Demand Type", "starts_on": "2020-01-01",
        "definition": {"fields": [{"key": "focus", "label": "Focus", "kind": "text"}]},
    })["record"]
    w = fast_workspace(h, "AttrType Pub", start="2027-02-01", end="2027-03-01")
    w = fast_shift(h, w, "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00", typ=typ["id"])["workspace"]
    pub_id = fast_publish(h, w)["publication_id"]
    h.command("coordinator", "availability.record", {
        "person_id": person, "kind": "actual_absence",
        "start": "2027-02-12T09:00:00+00:00", "end": "2027-02-12T10:00:00+00:00",
        "private_reason": "Synthetic absence for attr/type invalidation",
    })
    amendment = fast_workspace(h, "AttrType Amendment", start="2027-02-01", end="2027-03-01", base=pub_id)
    clone, = h.detail(amendment)["shifts"]
    client = h.client("coordinator")
    days_url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    sess_url = "/api/schedule/sessions?start=2027-02-01&end=2027-03-01"

    def action_of(resp):
        return next(src for src in resp.json()["sources"] if src["id"] == pub_id)["operational"]["warnings"][0]["action"]

    # Prime warm caches.
    r0_days = client.get(days_url)
    r0_sess = client.get(sess_url)
    assert action_of(r0_days)["amendment_shift_state"] == "matched"
    assert action_of(r0_sess)["amendment_shift_state"] == "matched"

    # 1. Real shift.update changing custom attributes.
    updated_ws = h.command("coordinator", "shift.update", {
        "workspace_id": amendment["id"], "shift_id": clone["id"],
        "assignment_type_id": clone["assignment_type_id"], "location_id": clone["location_id"],
        "service_ids": clone["service_ids"], "start": clone["start"], "end": clone["end"],
        "attributes": {"focus": "changed"},
        "participants": [{k: p[k] for k in s.ParticipantInput.model_fields if k in p} for p in clone["participants"]],
        "override_reason": "Synthetic attribute demand edit",
    }, revision=amendment["revision"])["workspace"]
    r1_days = client.get(days_url, headers={"If-None-Match": r0_days.headers["etag"]})
    r1_sess = client.get(sess_url, headers={"If-None-Match": r0_sess.headers["etag"]})
    assert r1_days.status_code == 200 and r1_sess.status_code == 200
    assert action_of(r1_days)["amendment_shift_state"] == "changed_or_missing"
    assert action_of(r1_sess)["amendment_shift_state"] == "changed_or_missing"

    # Undo back to matched, warm caches again, then change type_snapshot via real shift.action(refresh_types).
    undone_ws = h.command("coordinator", "workspace.undo", {"reason": "Undo attribute edit"},
                          target=amendment["id"], revision=updated_ws["revision"])["workspace"]
    r2_days = client.get(days_url)
    r2_sess = client.get(sess_url)
    assert action_of(r2_days)["amendment_shift_state"] == "matched"
    assert action_of(r2_sess)["amendment_shift_state"] == "matched"

    h.configure("assignment_types", {
        "name": "Renamed Custom Demand Type", "starts_on": "2020-01-01",
        "definition": {"fields": [{"key": "focus", "label": "Focus", "kind": "text"}]},
    }, typ["id"], typ["revision"])
    h.command("coordinator", "shift.action", {
        "workspace_id": amendment["id"], "shift_ids": [clone["id"]],
        "action": "refresh_types", "reason": "Refresh duty type snapshot",
    }, revision=undone_ws["revision"])
    r3_days = client.get(days_url, headers={"If-None-Match": r2_days.headers["etag"]})
    r3_sess = client.get(sess_url, headers={"If-None-Match": r2_sess.headers["etag"]})
    assert r3_days.status_code == 200 and r3_sess.status_code == 200
    assert action_of(r3_days)["amendment_shift_state"] == "changed_or_missing"
    assert action_of(r3_sess)["amendment_shift_state"] == "changed_or_missing"


def test_schedule_revision_stamp_is_one_query_and_never_reads_shifts(h, monkeypatch):
    """_schedule_revision_stamp runs as one compact UNION ALL and never touches shifts, assignments, or shift_services."""
    from apps.api.auth import authenticate

    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    _, pub_res, _ = _publish_single_shift(
        h, "Stamp Pub", "2027-02-01", "2027-03-01",
        "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00",
    )
    fast_workspace(h, "Stamp Amendment", start="2027-02-01", end="2027-03-01",
                   base=pub_res["publication_id"])
    client = h.client("coordinator")
    start_d, end_d = date(2027, 2, 1), date(2027, 3, 1)

    for drafts in (False, True):
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, client.cookies["rota_session"])
            zone, rows = schedule_view.sources(db, actor, start_d, end_d, drafts=drafts)
            org = db.get(m.Organisation, actor.organisation_id)
            dept = db.get(m.Department, actor.department_id)
            _, sql = _count_queries(
                h.app.state.engine,
                lambda: schedule_view._schedule_revision_stamp(db, actor, zone, start_d, end_d, org, dept, rows),
            )
        assert len(sql) == 1, f"Expected 1 SQL query for _schedule_revision_stamp (drafts={drafts}), got {len(sql)}"
        lowered = sql[0].lower()
        assert "from shifts" not in lowered and "join shifts" not in lowered
        assert "from assignments" not in lowered and "from shift_services" not in lowered


def test_schedule_revision_stamp_builds_its_statement_once_and_binds_each_readers_values(h, monkeypatch):
    """Readers share the statement (#4299), never its values: each department and window keeps its own stamp."""
    from dataclasses import replace
    from apps.api.auth import authenticate

    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    _publish_single_shift(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Department(organisation_id=h.seed["organisation_id"], name="Synthetic other department")
        db.add(other)
        db.flush()
        other_id = other.id
        db.add(m.Availability(
            department_id=h.seed["department_id"], person_id=h.seed["people"][0], kind="approved_leave",
            start=datetime(2027, 2, 10, 9, tzinfo=timezone.utc), end=datetime(2027, 2, 10, 11, tzinfo=timezone.utc),
            counts_as_unavailable=True, retracted=False, private_reason="",
            recorded_by=h.seed["identities"]["coordinator"]))
    client = h.client("coordinator")
    february, april = (date(2027, 2, 1), date(2027, 3, 1)), (date(2027, 4, 1), date(2027, 5, 1))
    with transaction(h.app.state.engine) as db:
        actor = authenticate(db, client.cookies["rota_session"])
        org = db.get(m.Organisation, actor.organisation_id)

        def stamp(window, department_id=actor.department_id):
            department = db.get(m.Department, department_id)
            return schedule_view._schedule_revision_stamp(
                db, replace(actor, department_id=department_id), "UTC", *window, org, department, [])

        asked = [(february,), (april,), (february, other_id)]
        fresh = []
        for args in asked:
            schedule_view._revision_stamp_query.cache_clear()
            fresh.append(stamp(*args))
        assert len(set(fresh)) == 3

        def rebuilt(*_args):
            raise AssertionError("the stamp's statement was built again")

        monkeypatch.setattr(schedule_view, "union_all", rebuilt)
        assert [stamp(*args) for args in asked] == fresh
        assert [stamp(*args) for args in reversed(asked)] == fresh[::-1]


def test_days_without_a_published_source_skip_the_stamp_and_are_never_out_of_date(h, monkeypatch):
    """With no projection to reuse the tag itself is the currency check (#4299): 304 only while the answer is the same."""
    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    stamps, original = [], schedule_view._schedule_revision_stamp
    monkeypatch.setattr(schedule_view, "_schedule_revision_stamp",
                        lambda *a, **kw: (stamps.append(1), original(*a, **kw))[1])
    url = "/api/schedule/days?start=2027-02-01&end=2027-03-01"
    planner, staff = h.client("coordinator"), h.client("staff")
    workspace = fast_workspace(h, "Draft only", start="2027-02-01", end="2027-03-01")
    first = fast_shift(h, workspace, "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00")["workspace"]

    def read(client, tag=None):
        response = client.get(url, headers={"If-None-Match": tag} if tag else {})
        if tag is None or response.status_code == 304:
            return response
        assert response.status_code == 200 and response.headers["etag"] != tag
        assert client.get(url, headers={"If-None-Match": response.headers["etag"]}).status_code == 304
        return response

    def draft_days(response):
        return {day: rows[0]["sessions"] for day, rows in response.json()["days"].items()}

    before, empty = read(planner), read(staff)
    assert draft_days(before) == {"2027-02-12": 1} and empty.json()["sources"] == [] == list(empty.json()["days"])
    assert read(planner, before.headers["etag"]).status_code == 304
    assert read(staff, empty.headers["etag"]).status_code == 304

    second = fast_shift(h, first, "2027-02-13T08:00:00+00:00", "2027-02-13T12:00:00+00:00")["workspace"]
    edited = read(planner, before.headers["etag"])
    assert draft_days(edited) == {"2027-02-12": 1, "2027-02-13": 1}
    # A draft is private to planners: the member of staff on it learns nothing, not even that something changed.
    assert read(staff, empty.headers["etag"]).status_code == 304
    undone = h.command("coordinator", "workspace.undo", {"reason": "Undo the second duty"},
                       target=workspace["id"], revision=second["revision"])["workspace"]
    restored = read(planner, edited.headers["etag"])
    assert draft_days(restored) == {"2027-02-12": 1}
    h.configure("date_sets", {"name": "Synthetic dates", "entries": [
        {"name": "Synthetic day", "first_day": "2027-02-20", "last_day": "2027-02-20"}]})
    marked = read(planner, restored.headers["etag"])
    assert list(marked.json()["date_set_markers"]) == ["2027-02-20"]
    assert not stamps

    # The first publication turns the stamp on, and reaches everyone who held an earlier answer.
    fast_publish(h, undone)
    published = read(planner, marked.headers["etag"])
    assert published.json()["sources"][0]["kind"] == "published"
    assert read(staff, empty.headers["etag"]).json()["days"]
    assert stamps


def test_readers_in_turn_see_only_their_own_published_duties_and_the_amended_ones(h, monkeypatch):
    """One warm published source: every reader gets their own duties, and an amendment moves a duty between them at once."""
    from dataclasses import replace
    from apps.api.auth import authenticate

    freeze_clock(monkeypatch, datetime(2027, 2, 10, 9, 0, tzinfo=timezone.utc))
    people = h.seed["people"][:3]
    workspace = fast_workspace(h, "Shared source", start="2027-02-01", end="2027-03-01")
    for index, person in enumerate(people):
        day = f"2027-02-{12 + index}"
        workspace = fast_shift(h, workspace, f"{day}T08:00:00+00:00", f"{day}T12:00:00+00:00",
                               people=[person])["workspace"]
    publication = fast_publish(h, workspace)["publication_id"]
    client = h.client("staff")
    with transaction(h.app.state.engine) as db:
        actor = replace(authenticate(db, client.cookies["rota_session"]), roles=frozenset({"staff"}))

    def read(person, tag=None):
        with transaction(h.app.state.engine) as db:
            new_tag, body = schedule_view.days(db, replace(actor, person_id=person), date(2027, 2, 1), date(2027, 3, 1),
                                               if_none_match=tag)
        return new_tag, body and {day: [duty["shift_id"] for row in rows for duty in row["duties"]]
                                  for day, rows in body["days"].items()}

    warm = [read(person) for person in people]
    assert [list(days) for _, days in warm] == [["2027-02-12"], ["2027-02-13"], ["2027-02-14"]]
    assert len({shift for _, days in warm for shifts in days.values() for shift in shifts}) == 3
    assert [read(person)[1] for person in people] == [days for _, days in warm]
    assert [read(person, tag) for person, (tag, _) in zip(people, warm)] == [(tag, None) for tag, _ in warm]
    # Another reader's tag never answers for this one.
    assert read(people[1], warm[0][0]) == warm[1]

    amendment = fast_workspace(h, "Move one duty", start="2027-02-01", end="2027-03-01", base=publication)
    duty = next(row for row in h.detail(amendment)["shifts"] if row["start"].startswith("2027-02-12"))
    kept = {key: duty["participants"][0][key] for key in s.ParticipantInput.model_fields if key in duty["participants"][0]}
    amendment = h.command("coordinator", "shift.update", {
        "workspace_id": amendment["id"], "shift_id": duty["id"], "assignment_type_id": duty["assignment_type_id"],
        "location_id": duty["location_id"], "service_ids": duty["service_ids"], "start": duty["start"], "end": duty["end"],
        "attributes": duty["attributes"], "participants": [{**kept, "person_id": people[1]}],
        "override_reason": "Synthetic move between readers",
    }, revision=amendment["revision"])["workspace"]
    # Unpublished, it stays private to planners.
    assert [read(person)[1] for person in people] == [days for _, days in warm]
    fast_publish(h, amendment)
    moved = [read(person, tag)[1] for person, (tag, _) in zip(people, warm)]
    assert [list(days) for days in moved] == [[], ["2027-02-12", "2027-02-13"], ["2027-02-14"]]

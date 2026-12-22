"""Deterministic query-budget, response-equivalence, and cache-isolation tests for Lane R read speedups."""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from uuid import uuid4

from fastapi.responses import JSONResponse
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.serialization import fast_json_response, projection_json_value, record
from apps.api.services import (
    availability,
    leadership,
    planner_tools,
    schedule_view,
    swaps,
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
    assert any(k[2][0] == h.seed["organisation_id"] for k in schedule_view._schedule_etags)
    assert any(k[2][0] == org2_id for k in schedule_view._schedule_etags)
    assert any(k[1][0] == h.seed["organisation_id"] for k in schedule_view._operational_cache)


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


def test_swap_offered_duty_precheck_matches_pair_path(h, monkeypatch):
    """Swaps _offered_duty_precheck returns identical eligibility verdicts to pair() for blocked recipients."""
    freeze_clock(monkeypatch, datetime(2027, 2, 1, 9, 0, tzinfo=timezone.utc))
    p0, p1 = h.seed["people"][0], h.seed["people"][1]
    w = fast_workspace(h, "Swap eq", start="2027-02-01", end="2027-03-01")
    r1 = fast_shift(h, w, "2027-02-10T08:00:00+00:00", "2027-02-10T12:00:00+00:00", people=[p0])
    r2 = fast_shift(h, r1["workspace"], "2027-02-12T08:00:00+00:00", "2027-02-12T12:00:00+00:00", people=[p1])
    pub = fast_publish(h, r2["workspace"])

    # Block p1 during p0's offered duty with unavailability.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(
            department_id=h.seed["department_id"], person_id=p1, kind="approved_leave",
            start=datetime(2027, 2, 10, 8, 0, tzinfo=timezone.utc),
            end=datetime(2027, 2, 10, 12, 0, tzinfo=timezone.utc),
            counts_as_unavailable=True, retracted=False, private_reason="",
            recorded_by=h.seed["identities"]["coordinator"],
        ))
        first_aid = db.scalar(select(m.Assignment.id).where(m.Assignment.shift_id == r1["shifts"][0]["id"]))

    with transaction(h.app.state.engine) as db:
        pub_row = db.scalar(select(m.Publication).where(m.Publication.workspace_id == r2["workspace"]["id"]))
        elig = swaps.Eligibility(db, pub_row, audience=True)
        for kind in ("give", "exchange"):
            fast_res = elig.recipient(first_aid, p1, kind=kind)
            # Disable precheck and compare against slow pair() path.
            monkeypatch.setattr(elig, "_offered_duty_precheck", lambda *a, **kw: None)
            slow_res = elig.recipient(first_aid, p1, kind=kind)
            monkeypatch.undo()
            assert fast_res["eligible"] == slow_res["eligible"] is False
            assert {f["code"] for f in fast_res["findings"]} <= {f["code"] for f in slow_res["findings"]}
            assert "UNAVAILABLE" in {f["code"] for f in fast_res["findings"]}

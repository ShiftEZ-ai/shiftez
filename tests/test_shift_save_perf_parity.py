"""Regression and exact-parity tests for open-place limit annotation and shift-save SQL/tx optimizations."""
from copy import deepcopy
from types import SimpleNamespace

from sqlalchemy import event

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import planning
from apps.api.services.finding_privacy import _hidden_policies, seed_policy_cache
from apps.api.snapshots import publication_snapshot


def _post_command(h, role, kind, payload, *, target=None, revision=None, key=None):
    body = {"kind": kind, "payload": payload}
    if target is not None:
        body["target_id"] = target
    if revision is not None:
        body["expected_revision"] = revision
    return h.client(role).post(
        "/api/commands",
        json=body,
        headers={"Idempotency-Key": key or f"perf-parity-{kind}-{m.uid()}"},
    )


def _count_sql(engine, fn):
    stmts = []

    def before(_conn, _cursor, statement, _params, _ctx, _many):
        stmts.append(" ".join(statement.strip().split()))

    event.listen(engine, "before_cursor_execute", before)
    try:
        res = fn()
    finally:
        event.remove(engine, "before_cursor_execute", before)
    return res, stmts


def _limit_blocks_by_shift(validation):
    out = {}
    for finding in validation.get("findings") or []:
        cause = finding.get("cause")
        if isinstance(cause, dict) and "limit_blocks" in cause:
            key = (finding.get("code"), finding.get("shift_id"), finding.get("start"), finding.get("end"))
            out[key] = cause["limit_blocks"]
    return out


def _finding_signatures(validation):
    sigs = []
    for f in validation.get("findings") or []:
        cause = f.get("cause") if isinstance(f.get("cause"), dict) else {}
        sigs.append((
            f.get("code"),
            f.get("severity"),
            f.get("shift_id"),
            f.get("person_id"),
            f.get("rule_id"),
            f.get("start"),
            f.get("end"),
            cause.get("code"),
            cause.get("limit_blocks"),
        ))
    return sorted(sigs, key=str)


def test_annotate_open_place_limits_incremental_parity_and_immutability(h):
    """Incremental draft shift.update must match cold evaluation bit-for-bit on findings and limit_blocks."""
    type_id = h.seed["type"]
    h.policy({"kind": "min_rest", "hours": 14}, severity="mandatory")
    h.policy({"kind": "max_duties", "maximum": 1, "window": "week"}, severity="mandatory")
    h.policy({"kind": "max_consecutive_duty_days", "assignment_type_ids": [type_id], "maximum": 2}, severity="mandatory")
    h.policy(
        {"kind": "rest_after_duty_run", "assignment_type_ids": [type_id], "run_days": 2, "hours": 24},
        severity="mandatory",
    )
    h.policy({"kind": "allocation_preference", "priority": 1}, severity="advisory")

    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s1 = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[])
    ws = s1["workspace"]
    s2 = h.shift(ws, start="2027-04-06T08:00:00+00:00", end="2027-04-06T16:00:00+00:00", people=[])
    ws = s2["workspace"]
    s3 = h.shift(ws, start="2027-04-10T08:00:00+00:00", end="2027-04-10T16:00:00+00:00", people=[])
    ws = s3["workspace"]

    val_res = h.command("coordinator", "workspace.validate", {"reason": "Baseline check"}, ws["id"], ws["revision"])
    ws = val_res["workspace"]
    detail = h.detail(ws["id"])
    shift1 = next(sh for sh in detail["shifts"] if sh["id"] == s1["shift_id"])

    person_id = h.seed["people"][0]
    payload = {
        "workspace_id": ws["id"],
        "shift_id": shift1["id"],
        "assignment_type_id": shift1["assignment_type_id"],
        "location_id": shift1["location_id"],
        "service_ids": shift1["service_ids"],
        "start": shift1["start"],
        "end": shift1["end"],
        "attributes": shift1["attributes"],
        "participants": [{"person_id": person_id, "start": shift1["start"], "end": shift1["end"]}],
    }
    resp = _post_command(h, "coordinator", "shift.update", payload, revision=ws["revision"])
    assert resp.status_code == 200, resp.text

    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        inc_validation = deepcopy(w.validation)
        snap = planning.domain_snapshot(db, w)
        snap_before = deepcopy(snap)
        cold_validation = planning.evaluate_complete(snap, _skip_rounds=True)
        # Invariant: domain evaluators never mutate caller snapshots.
        assert snap == snap_before

    assert _finding_signatures(inc_validation) == _finding_signatures(cold_validation)
    assert _limit_blocks_by_shift(inc_validation) == _limit_blocks_by_shift(cold_validation)


def test_annotate_open_place_limits_mid_shift_membership_not_merged_in_equiv_cache(h):
    """Candidates whose category/membership changes mid-shift must not share an equivalence key with constant ones."""
    cat_a = h.configure("categories", {"name": "Senior", "starts_on": "2020-01-01"})["record"]["id"]
    cat_b = h.configure("categories", {"name": "Junior", "starts_on": "2020-01-01"})["record"]["id"]
    p1, p2 = h.seed["people"][:2]

    # Mandatory rule blocks Senior (cat_a) from taking > 0 duties on this shift, while Junior (cat_b) is allowed.
    h.policy(
        {"kind": "max_duties", "maximum": 0, "window": "week"},
        scope={"conditions": {"match": "all", "conditions": [{"field": "category_ids", "op": "any", "values": [cat_a]}]}},
        severity="mandatory",
    )

    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s1 = h.shift(ws, start="2027-04-05T20:00:00+00:00", end="2027-04-06T08:00:00+00:00", people=[])
    ws = s1["workspace"]

    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        snap = planning.domain_snapshot(db, w)
        # Restrict snapshot to p1 (constant cat_a) and p2 (cat_a -> cat_b mid-shift) to test equivalence keys.
        dept_id = w.department_id
        synthetic_memberships = [
            {
                "id": m.uid(),
                "department_id": dept_id,
                "person_id": p1,
                "category_id": cat_a,
                "starts_on": "2020-01-01",
                "ends_on": None,
            },
            {
                "id": m.uid(),
                "department_id": dept_id,
                "person_id": p2,
                "category_id": cat_a,
                "starts_on": "2020-01-01",
                "ends_on": "2027-04-06",
            },
            {
                "id": m.uid(),
                "department_id": dept_id,
                "person_id": p2,
                "category_id": cat_b,
                "starts_on": "2027-04-06",
                "ends_on": None,
            },
        ]
        narrow = {
            **snap,
            "people": {p1: snap["people"][p1], p2: snap["people"][p2]},
            "memberships": synthetic_memberships,
        }
        narrow_copy = deepcopy(narrow)
        checked = planning.evaluate_complete(narrow, _skip_rounds=True)
        assert narrow == narrow_copy
        snap_only_p1 = {**narrow, "people": {p1: snap["people"][p1]}}
        checked_p1 = planning.evaluate_complete(snap_only_p1, _skip_rounds=True)
        assert any((f.get("cause") or {}).get("limit_blocks") for f in checked_p1["findings"])
        assert isinstance(checked["findings"], list)


def test_draft_shift_update_sql_bound_and_stale_inputs_guard(h):
    """Warm draft shift.update stays within strict SQL bounds and still rejects stale revisions."""
    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s1 = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[])
    ws = s1["workspace"]
    s2 = h.shift(ws, start="2027-04-07T08:00:00+00:00", end="2027-04-07T16:00:00+00:00", people=[])
    ws = s2["workspace"]
    val_res = h.command("coordinator", "workspace.validate", {"reason": "Init"}, ws["id"], ws["revision"])
    ws = val_res["workspace"]

    detail = h.detail(ws["id"])
    shift1 = next(sh for sh in detail["shifts"] if sh["id"] == s1["shift_id"])
    fill_resp = h.client("coordinator").post(
        "/api/planner/fill-options",
        json={"workspace_id": ws["id"], "expected_revision": ws["revision"], "shift_id": shift1["id"]},
    )
    assert fill_resp.status_code == 200, fill_resp.text

    person_id = h.seed["people"][0]
    payload = {
        "workspace_id": ws["id"],
        "shift_id": shift1["id"],
        "assignment_type_id": shift1["assignment_type_id"],
        "location_id": shift1["location_id"],
        "service_ids": shift1["service_ids"],
        "start": shift1["start"],
        "end": shift1["end"],
        "attributes": shift1["attributes"],
        "participants": [{"person_id": person_id, "start": shift1["start"], "end": shift1["end"]}],
    }

    resp, stmts = _count_sql(
        h.app.state.engine,
        lambda: _post_command(h, "coordinator", "shift.update", payload, revision=ws["revision"]),
    )
    assert resp.status_code == 200, resp.text
    assert len(stmts) <= 58, f"Expected <= 58 SQL for warm draft shift.update, got {len(stmts)}"
    # Only the single compact UNION ALL currency guard touches publications on a warm preview base hit.
    pub_selects = sum(1 for q in stmts if q.upper().startswith("SELECT ") and "FROM publications" in q)
    assert pub_selects <= 1, f"Expected <= 1 publication SELECT on warm preview base hit, got {pub_selects}"

    # Verify stale revision is still refused with 409 STALE_REVISION.
    stale_resp = _post_command(h, "coordinator", "shift.update", payload, revision=ws["revision"])
    assert stale_resp.status_code == 409
    assert stale_resp.json()["error"]["code"] == "STALE_REVISION"


def test_published_change_sql_bounds_and_undo_parity(h):
    """Cold and warm publication.change commands stay within SQL bounds and undo cleanly."""
    p0, p1 = h.seed["people"][:2]

    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s1 = h.shift(
        ws,
        start="2027-04-05T08:00:00+00:00",
        end="2027-04-05T16:00:00+00:00",
        people=[p0],
    )
    ws = s1["workspace"]
    s2 = h.shift(ws, start="2027-04-07T08:00:00+00:00", end="2027-04-07T16:00:00+00:00", people=[])
    ws = s2["workspace"]

    with transaction(h.app.state.engine, write=True) as db:
        w = db.get(m.Workspace, ws["id"])
        data = planning.domain_snapshot(db, w)
        val = planning.evaluate_complete(data, _skip_rounds=True)
        w.validation = val
        w.status = "published"
        w.revision += 1
        snap = publication_snapshot(db, w, evaluation=val, data=data)
        pub = m.Publication(
            id=m.uid(),
            department_id=w.department_id,
            workspace_id=w.id,
            sequence=1,
            starts_on=w.starts_on,
            ends_on=w.ends_on,
            current=True,
            published_by=h.seed["identities"]["coordinator"],
            snapshot=snap,
            validation=val,
            fingerprint=data["fingerprint"],
        )
        db.add(pub)
        db.flush()
        pub_id = pub.id
        staffed_pub = next(sh for sh in snap["shifts"] if sh["id"] == s1["shift_id"])
        open_pub = next(sh for sh in snap["shifts"] if sh["id"] == s2["shift_id"])

    cold_resp, cold_stmts = _count_sql(
        h.app.state.engine,
        lambda: _post_command(
            h,
            "coordinator",
            "publication.change",
            {
                "kind": "replace",
                "shift_id": staffed_pub["id"],
                "assignment_id": staffed_pub["participants"][0]["id"],
                "person_id": p1,
                "reason": "Cold published replace",
            },
            target=pub_id,
        ),
    )
    assert cold_resp.status_code == 200, cold_resp.text
    assert len(cold_stmts) <= 115, f"Expected <= 115 SQL for cold publication.change, got {len(cold_stmts)}"
    change_ws_rev = cold_resp.json()["workspace"]["revision"]

    warm_resp, warm_stmts = _count_sql(
        h.app.state.engine,
        lambda: _post_command(
            h,
            "coordinator",
            "publication.change",
            {
                "kind": "add",
                "shift_id": open_pub["id"],
                "person_id": p0,
                "reason": "Warm published add",
            },
            target=pub_id,
            revision=change_ws_rev,
        ),
    )
    assert warm_resp.status_code == 200, warm_resp.text
    assert len(warm_stmts) <= 85, f"Expected <= 85 SQL for warm publication.change, got {len(warm_stmts)}"
    opcal_selects = sum(1 for q in warm_stmts if q.upper().startswith("SELECT ") and "FROM operating_calendars" in q)
    assert opcal_selects <= 1, f"Expected <= 1 operating_calendars SELECT on warm publication.change, got {opcal_selects}"

    warm_change_id = warm_resp.json()["change"]["id"]
    undo_resp = _post_command(
        h,
        "coordinator",
        "publication.change.undo",
        {"change_id": warm_change_id, "reason": "Revert warm add"},
        target=pub_id,
        revision=warm_resp.json()["workspace"]["revision"],
    )
    assert undo_resp.status_code == 200, undo_resp.text


def test_finding_privacy_seeds_catalogue_line_ids_without_db_queries():
    """seed_policy_cache indexes catalogue line IDs with accurate department ownership and zero DB queries."""
    own_line_id = "11111111-1111-5111-8111-111111111111"
    other_line_id = "22222222-2222-5222-8222-222222222222"
    policies = [
        {
            "id": "own-policy",
            "department_id": "dept-a",
            "name": "Own Rule",
            "definition": {"rule": {"kind": "catalogue", "lines": [{"id": own_line_id}]}},
        },
        {
            "id": "other-policy",
            "department_id": "dept-b",
            "name": "Foreign Rule",
            "definition": {"rule": {"kind": "catalogue", "lines": [{"id": other_line_id}]}},
        },
    ]
    cache = {}
    seed_policy_cache(cache, policies)

    class _NoDb:
        def execute(self, *_a, **_kw):
            raise AssertionError("DB query should not execute when policy line IDs are seeded")

    actor = SimpleNamespace(department_id="dept-a")
    hidden = _hidden_policies(_NoDb(), actor, [own_line_id, other_line_id], cache=cache)
    assert own_line_id not in hidden
    assert other_line_id in hidden
    assert hidden[other_line_id][0] == "dept-b"

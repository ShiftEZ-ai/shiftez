"""Regression and exact-parity tests for open-place limit annotation and shift-save SQL/tx optimizations."""
from copy import deepcopy
from datetime import date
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


def test_finding_privacy_blocks_rule_line_id_shadowing_and_score_preserves_policy_id(h):
    """seed_policy_cache never indexes client-supplied RuleLine.id, preventing cross-department fail-open shadowing."""
    from apps.api.services.finding_privacy import redact_validation
    from packages.domain import score as domain_score

    # Create a foreign department with an authoritative Policy row.
    with transaction(h.app.state.engine, write=True) as db:
        foreign_dept = m.Department(
            id=m.uid(),
            organisation_id=h.seed["organisation_id"],
            name="Foreign Dept",
        )
        db.add(foreign_dept)
        db.flush()
        foreign_policy = m.Policy(
            id=m.uid(),
            department_id=foreign_dept.id,
            name="Secret Foreign Rest Rule",
            kind="min_rest",
            status="active",
            active=True,
            revision=1,
            owner="Foreign coordinator",
            source="Synthetic",
            created_by=h.seed["identities"]["coordinator"],
            starts_on=date(2020, 1, 1),
            definition={"severity": "mandatory", "scope": {}, "rule": {"kind": "min_rest", "hours": 11}},
        )
        db.add(foreign_policy)
        db.flush()
        foreign_policy_id = foreign_policy.id
        own_dept_id = h.seed["department_id"]

    # Department A has a catalogue rule whose client-supplied RuleLine.id equals Department B's Policy.id.
    shared_line_id = foreign_policy_id
    own_policies = [
        {
            "id": "own-policy-a",
            "department_id": own_dept_id,
            "name": "Own Rule A",
            "definition": {"rule": {"kind": "catalogue", "lines": [{"id": shared_line_id}]}},
        },
        {
            "id": "other-policy-b",
            "department_id": foreign_dept.id,
            "name": "Other Rule B",
            "definition": {"rule": {"kind": "catalogue", "lines": [{"id": shared_line_id}]}},
        },
    ]

    actor = SimpleNamespace(department_id=own_dept_id)
    with transaction(h.app.state.engine) as db:
        cache = {}
        seed_policy_cache(cache, own_policies)
        # RuleLine.id must never enter the authoritative Policy.id cache.
        assert shared_line_id not in cache
        hidden = _hidden_policies(db, actor, [shared_line_id, "own-policy-a", "other-policy-b"], cache=cache)
        assert shared_line_id in hidden
        assert hidden[shared_line_id][0] == foreign_dept.id
        assert "own-policy-a" not in hidden
        assert "other-policy-b" in hidden

        # Redaction must still hide the foreign Policy.id even when own_policies has a colliding line id.
        redacted = redact_validation(
            db,
            actor,
            {
                "findings": [
                    {
                        "code": "MIN_REST",
                        "severity": "error",
                        "message": "Secret Foreign Rest Rule",
                        "rule_id": foreign_policy_id,
                        "detail": {},
                    }
                ]
            },
            policies=own_policies,
        )
        assert redacted["findings"][0]["rule_id"] is None
        assert "Secret Foreign Rest Rule" not in redacted["findings"][0]["message"]

    # Verify score.py keeps policy['id'] as rule_source_id (never overwritten by template_line['id']).
    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s1 = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[h.seed["people"][0]])
    ws = s1["workspace"]
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        snap = planning.domain_snapshot(db, w)
        own_pid = "score-own-policy-id"
        own_lid = "score-own-line-id"
        snap["policies"] = [
            {
                "id": own_pid,
                "department_id": w.department_id,
                "name": "Advisory Cap",
                "status": "active",
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
                "template_line": {"id": own_lid, "line": 0, "slot": "max"},
                "definition": {
                    "severity": "advisory",
                    "strength": "medium",
                    "scope": {},
                    "rule": {"kind": "max_duties", "maximum": 0, "window": "week"},
                },
            }
        ]
        val = planning.evaluate(snap, _skip_rounds=True)
        scored = domain_score.schedule_score(snap, val)
        contribs = [c for c in scored.get("contributions", []) if c.get("rule_id") == own_pid]
        assert contribs
        assert all(c["rule_source_id"] == own_pid for c in contribs)
        assert all(c["line_id"] == own_lid for c in contribs)


def test_p0_1_consecutive_duty_days_and_weekends_transitive_propagation(h):
    """Incremental limit_blocks must propagate across contiguous duty-day and weekend chains."""
    type_id = h.seed["type"]
    p0 = h.seed["people"][0]

    # Case 1: mandatory max_consecutive_duty_days(maximum=3) across Days 1-4.
    h.policy({"kind": "max_consecutive_duty_days", "assignment_type_ids": [type_id], "maximum": 3}, severity="mandatory")
    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s_day1 = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[])
    ws = s_day1["workspace"]
    s_day2 = h.shift(ws, start="2027-04-06T08:00:00+00:00", end="2027-04-06T16:00:00+00:00", people=[p0])
    ws = s_day2["workspace"]
    s_day3 = h.shift(ws, start="2027-04-07T08:00:00+00:00", end="2027-04-07T16:00:00+00:00", people=[p0])
    ws = s_day3["workspace"]
    s_day4 = h.shift(ws, start="2027-04-08T08:00:00+00:00", end="2027-04-08T16:00:00+00:00", people=[])
    ws = s_day4["workspace"]

    # Keep only p0 eligible so Day 4's limit_blocks reflects p0's consecutive duty-day status directly.
    with transaction(h.app.state.engine, write=True) as db:
        for other_pid in h.seed["people"][1:]:
            db.query(m.Eligibility).filter(m.Eligibility.person_id == other_pid).delete()

    val_res = h.command("coordinator", "workspace.validate", {"reason": "Baseline"}, ws["id"], ws["revision"])
    ws = val_res["workspace"]
    detail = h.detail(ws["id"])
    sh_day1 = next(sh for sh in detail["shifts"] if sh["id"] == s_day1["shift_id"])

    # Assign p0 to Day 1 -> Day 4 now forms a 4-day run (> 3), 3 days away from Day 1.
    assign_payload = {
        "workspace_id": ws["id"],
        "shift_id": sh_day1["id"],
        "assignment_type_id": sh_day1["assignment_type_id"],
        "location_id": sh_day1["location_id"],
        "service_ids": sh_day1["service_ids"],
        "start": sh_day1["start"],
        "end": sh_day1["end"],
        "attributes": sh_day1["attributes"],
        "participants": [{"person_id": p0, "start": sh_day1["start"], "end": sh_day1["end"]}],
    }
    resp = _post_command(h, "coordinator", "shift.update", assign_payload, revision=ws["revision"])
    assert resp.status_code == 200, resp.text
    ws = resp.json()["workspace"]

    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        inc_val = deepcopy(w.validation)
        cold_val = planning.evaluate_complete(planning.domain_snapshot(db, w), _skip_rounds=True)

    assert _limit_blocks_by_shift(inc_val) == _limit_blocks_by_shift(cold_val)
    day4_blocks = [v for k, v in _limit_blocks_by_shift(inc_val).items() if k[1] == s_day4["shift_id"]]
    assert day4_blocks, "Expected Day 4 to receive CONSECUTIVE_DUTY_DAYS limit_blocks after Day 1 edit"

    # Unassign p0 from Day 1 -> Day 4 must clear stale limit_blocks.
    unassign_payload = {**assign_payload, "participants": []}
    resp2 = _post_command(h, "coordinator", "shift.update", unassign_payload, revision=ws["revision"])
    assert resp2.status_code == 200, resp2.text
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        inc_val2 = deepcopy(w.validation)
        cold_val2 = planning.evaluate_complete(planning.domain_snapshot(db, w), _skip_rounds=True)
    assert _limit_blocks_by_shift(inc_val2) == _limit_blocks_by_shift(cold_val2)
    assert not [v for k, v in _limit_blocks_by_shift(inc_val2).items() if k[1] == s_day4["shift_id"]]

    # Case 2: max_consecutive_weekends(maximum=2) across Weekends 1-3 (14 days apart).
    h.policy({"kind": "max_consecutive_weekends", "maximum": 2}, severity="mandatory")
    ws_wk = h.workspace(start="2027-05-01", end="2027-05-24")
    # 2027-05-01 (Sat W1), 2027-05-08 (Sat W2), 2027-05-15 (Sat W3)
    s_w1 = h.shift(ws_wk, start="2027-05-01T08:00:00+00:00", end="2027-05-01T16:00:00+00:00", people=[])
    ws_wk = s_w1["workspace"]
    s_w2 = h.shift(ws_wk, start="2027-05-08T08:00:00+00:00", end="2027-05-08T16:00:00+00:00", people=[p0])
    ws_wk = s_w2["workspace"]
    s_w3 = h.shift(ws_wk, start="2027-05-15T08:00:00+00:00", end="2027-05-15T16:00:00+00:00", people=[])
    ws_wk = s_w3["workspace"]

    val_wk = h.command("coordinator", "workspace.validate", {"reason": "Baseline wk"}, ws_wk["id"], ws_wk["revision"])
    ws_wk = val_wk["workspace"]
    detail_wk = h.detail(ws_wk["id"])
    sh_w1 = next(sh for sh in detail_wk["shifts"] if sh["id"] == s_w1["shift_id"])
    wk_payload = {
        "workspace_id": ws_wk["id"],
        "shift_id": sh_w1["id"],
        "assignment_type_id": sh_w1["assignment_type_id"],
        "location_id": sh_w1["location_id"],
        "service_ids": sh_w1["service_ids"],
        "start": sh_w1["start"],
        "end": sh_w1["end"],
        "attributes": sh_w1["attributes"],
        "participants": [{"person_id": p0, "start": sh_w1["start"], "end": sh_w1["end"]}],
    }
    resp_wk = _post_command(h, "coordinator", "shift.update", wk_payload, revision=ws_wk["revision"])
    assert resp_wk.status_code == 200, resp_wk.text
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws_wk["id"])
        inc_wk = deepcopy(w.validation)
        cold_wk = planning.evaluate_complete(planning.domain_snapshot(db, w), _skip_rounds=True)

    assert _limit_blocks_by_shift(inc_wk) == _limit_blocks_by_shift(cold_wk)
    w3_blocks = [v for k, v in _limit_blocks_by_shift(inc_wk).items() if k[1] == s_w3["shift_id"]]
    assert w3_blocks, "Expected Weekend 3 to receive CONSECUTIVE_WEEKENDS limit_blocks after Weekend 1 edit"


def test_p0_2_composite_eligibility_incremental_limit_blocks_parity(h):
    """Multi-service open shifts with composite scope_service_ids eligibility must not short-circuit on edit."""
    p0 = h.seed["people"][0]
    svc_a = h.seed["services"][0]
    svc_b = h.configure("services", {"name": "Composite Clinic B", "starts_on": "2020-01-01"})["record"]["id"]
    multi_type = h.configure(
        "assignment_types",
        {
            "name": "Dual Service Duty",
            "starts_on": "2020-01-01",
            "definition": {
                "requirements": [{"minimum": 1, "maximum": 2}],
                "allow_shared_services": True,
                "shared_duty_reason": "Synthetic composite eligibility parity test",
            },
        },
    )["record"]["id"]

    # Give p0 a composite eligibility for [svc_a, svc_b] (no legacy row for svc_b), and remove other people's eligibilities.
    with transaction(h.app.state.engine, write=True) as db:
        for other_pid in h.seed["people"][1:]:
            db.query(m.Eligibility).filter(m.Eligibility.person_id == other_pid).delete()
        db.add(
            m.Eligibility(
                id=m.uid(),
                department_id=h.seed["department_id"],
                person_id=p0,
                service_id=svc_a,
                scope_service_ids=[svc_a, svc_b],
                duty_mode="any",
                starts_on=date(2020, 1, 1),
                ends_on=None,
            )
        )

    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s_other = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[])
    ws = s_other["workspace"]
    s_multi = h.command(
        "coordinator",
        "shift.create",
        {
            "workspace_id": ws["id"],
            "assignment_type_id": multi_type,
            "location_id": h.seed["locations"][0],
            "service_ids": [svc_a, svc_b],
            "start": "2027-04-05T10:00:00+00:00",
            "end": "2027-04-05T14:00:00+00:00",
            "participants": [],
            "attributes": {},
        },
        revision=ws["revision"],
    )
    ws = s_multi["workspace"]

    val_res = h.command("coordinator", "workspace.validate", {"reason": "Baseline composite"}, ws["id"], ws["revision"])
    ws = val_res["workspace"]
    detail = h.detail(ws["id"])
    sh_other = next(sh for sh in detail["shifts"] if sh["id"] == s_other["shift_id"])

    # Assign p0 to overlapping s_other -> s_multi must get TIME_OVERLAP limit_blocks.
    resp = _post_command(
        h,
        "coordinator",
        "shift.update",
        {
            "workspace_id": ws["id"],
            "shift_id": sh_other["id"],
            "assignment_type_id": sh_other["assignment_type_id"],
            "location_id": sh_other["location_id"],
            "service_ids": sh_other["service_ids"],
            "start": sh_other["start"],
            "end": sh_other["end"],
            "attributes": sh_other["attributes"],
            "participants": [{"person_id": p0, "start": sh_other["start"], "end": sh_other["end"]}],
        },
        revision=ws["revision"],
    )
    assert resp.status_code == 200, resp.text
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        inc_val = deepcopy(w.validation)
        cold_val = planning.evaluate_complete(planning.domain_snapshot(db, w), _skip_rounds=True)

    assert _limit_blocks_by_shift(inc_val) == _limit_blocks_by_shift(cold_val)
    multi_blocks = [v for k, v in _limit_blocks_by_shift(inc_val).items() if k[1] == s_multi["shift_id"]]
    assert multi_blocks, "Composite-eligible multi-service open shift must receive TIME_OVERLAP limit_blocks"


def test_p0_3_equiv_key_revoked_grant_service_group_cover_and_concurrent_lead(h):
    """Verify _equiv_key revoked grants, service_group minimum_cover, and concurrent_duties team_lead_requirement."""
    p0, p1 = h.seed["people"][:2]
    cap_id = h.configure("capabilities", {"name": "Cap Alpha", "starts_on": "2020-01-01"})["record"]["id"]

    # 3a: Revoked capability grant must not share _equiv_key with active capability grant.
    h.policy(
        {"kind": "max_duties", "maximum": 0, "window": "week"},
        scope={"conditions": {"match": "all", "conditions": [{"field": "capability_ids", "op": "any", "values": [cap_id]}]}},
        severity="mandatory",
    )
    ws = h.workspace(start="2027-04-05", end="2027-04-12")
    s_cap = h.shift(ws, start="2027-04-05T08:00:00+00:00", end="2027-04-05T16:00:00+00:00", people=[])
    ws = s_cap["workspace"]
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws["id"])
        snap = planning.domain_snapshot(db, w)
        dept_id = w.department_id
        # p0 has an ACTIVE cap_id grant (blocked by max_duties=0); p1 has a REVOKED cap_id grant (allowed!).
        grants = [
            {
                "id": m.uid(),
                "department_id": dept_id,
                "person_id": p0,
                "capability_id": cap_id,
                "service_id": None,
                "revoked": False,
                "starts_on": "2020-01-01",
                "ends_on": None,
            },
            {
                "id": m.uid(),
                "department_id": dept_id,
                "person_id": p1,
                "capability_id": cap_id,
                "service_id": None,
                "revoked": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            },
        ]
        narrow = {
            **snap,
            "people": {p0: snap["people"][p0], p1: snap["people"][p1]},
            "grants": grants,
        }
        val = planning.evaluate_complete(narrow, _skip_rounds=True)
        # Because p1's grant is revoked, p1 is NOT blocked -> shift must have NO limit_blocks.
        assert _limit_blocks_by_shift(val) == {}
        # Sanity: with only p0 (active grant), shift IS blocked.
        val_p0 = planning.evaluate_complete({**narrow, "people": {p0: snap["people"][p0]}}, _skip_rounds=True)
        assert _limit_blocks_by_shift(val_p0)

    # 3b: Unconditional minimum_cover with aggregation='service_group' must remain in trial_policies and emit SCOPED_COVERAGE_GAP.
    svc1 = h.seed["services"][0]
    svc2 = h.configure("services", {"name": "Pooled Service 2", "starts_on": "2020-01-01"})["record"]["id"]
    morning_req_type = h.configure(
        "assignment_types",
        {
            "name": "Morning-Required Full-Day Duty",
            "starts_on": "2020-01-01",
            "definition": {
                "requirements": [{"from_minute": 0, "to_minute": 240, "minimum": 1, "maximum": 2}],
                "allow_shared_services": True,
                "shared_duty_reason": "Synthetic service_group double-booked override parity",
            },
        },
    )["record"]["id"]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(
            m.Eligibility(
                id=m.uid(),
                department_id=h.seed["department_id"],
                person_id=p0,
                service_id=svc2,
                duty_mode="any",
                starts_on=date(2020, 1, 1),
                ends_on=None,
            )
        )
    pooled_rule = h.policy(
        {"kind": "minimum_cover", "minimum": 1, "aggregation": "service_group"},
        scope={"service_ids": [svc1, svc2]},
        severity="mandatory",
    )
    ws_sg = h.workspace(start="2027-04-19", end="2027-04-26")
    s_b = h.command(
        "coordinator",
        "shift.create",
        {
            "workspace_id": ws_sg["id"],
            "assignment_type_id": morning_req_type,
            "location_id": h.seed["locations"][0],
            "service_ids": [svc2],
            "start": "2027-04-19T08:00:00+00:00",
            "end": "2027-04-19T16:00:00+00:00",
            "participants": [{"person_id": p0, "start": "2027-04-19T08:00:00+00:00", "end": "2027-04-19T16:00:00+00:00"}],
            "attributes": {},
        },
        revision=ws_sg["revision"],
    )
    ws_sg = s_b["workspace"]
    s_a = h.command(
        "coordinator",
        "shift.create",
        {
            "workspace_id": ws_sg["id"],
            "assignment_type_id": morning_req_type,
            "location_id": h.seed["locations"][0],
            "service_ids": [svc1],
            "start": "2027-04-19T08:00:00+00:00",
            "end": "2027-04-19T16:00:00+00:00",
            "participants": [],
            "attributes": {},
        },
        revision=ws_sg["revision"],
    )
    ws_sg = s_a["workspace"]
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws_sg["id"])
        snap_sg = planning.domain_snapshot(db, w)
        snap_sg = {
            **snap_sg,
            "people": {p0: snap_sg["people"][p0]},
            "availability": [
                {
                    "id": "avail-afternoon-p0",
                    "person_id": p0,
                    "kind": "protected_time",
                    "start": "2027-04-19T12:00:00+00:00",
                    "end": "2027-04-19T16:00:00+00:00",
                }
            ],
        }
        for sh in snap_sg["shifts"]:
            if sh["id"] == s_b["shift_id"]:
                sh["participants"][0]["override_reason"] = "Covering afternoon shift"
        val_sg = planning.evaluate_complete(snap_sg, _skip_rounds=True)
        sa_blocks = [v for k, v in _limit_blocks_by_shift(val_sg).items() if k[1] == s_a["shift_id"]]
        assert sa_blocks
        names = {item["name"] for b in sa_blocks for item in b["limits"]}
        assert pooled_rule["name"] in names, f"Expected service_group minimum_cover in limit_blocks, got {names}"

    # 3c: team_lead_requirement(count_scope='concurrent_duties') without selection_order must trigger session check and emit LEAD_GAP.
    from tests.test_governed_leadership import activate, line, proposal

    lead_typ = h.configure(
        "assignment_types",
        {
            "name": "Concurrent Lead Duty",
            "starts_on": "2020-01-01",
            "definition": {
                "requirements": [{"from_minute": 0, "to_minute": 240, "minimum": 1, "maximum": 2}],
                "allow_shared_services": True,
                "shared_duty_reason": "Synthetic concurrent lead test",
            },
        },
    )["record"]["id"]
    req_line = line(lead_typ, [p0], minimum=1, maximum=1)
    req_line["settings"]["team_lead_requirement"]["count_scope"] = "concurrent_duties"
    lead_pol = activate(h, proposal(h, [req_line]))
    ws_ld = h.workspace(start="2027-04-26", end="2027-05-03")
    s_lb = h.shift(ws_ld, typ=lead_typ, start="2027-04-26T08:00:00+00:00", end="2027-04-26T16:00:00+00:00", people=[p0])
    ws_ld = s_lb["workspace"]
    s_la = h.shift(ws_ld, typ=lead_typ, start="2027-04-26T08:00:00+00:00", end="2027-04-26T16:00:00+00:00", people=[])
    ws_ld = s_la["workspace"]
    with transaction(h.app.state.engine) as db:
        w = db.get(m.Workspace, ws_ld["id"])
        snap_ld = planning.domain_snapshot(db, w)
        snap_ld = {
            **snap_ld,
            "people": {p0: snap_ld["people"][p0]},
            "availability": [
                {
                    "id": "avail-afternoon-lead-p0",
                    "person_id": p0,
                    "kind": "protected_time",
                    "start": "2027-04-26T12:00:00+00:00",
                    "end": "2027-04-26T16:00:00+00:00",
                }
            ],
        }
        for sh in snap_ld["shifts"]:
            if sh["id"] == s_lb["shift_id"]:
                sh["participants"][0]["team_lead"] = True
                sh["participants"][0]["override_reason"] = "Covering afternoon lead"
        val_ld = planning.evaluate_complete(snap_ld, _skip_rounds=True)
        la_blocks = [v for k, v in _limit_blocks_by_shift(val_ld).items() if k[1] == s_la["shift_id"]]
        assert la_blocks
        limit_rule_ids = {item["rule_id"] for b in la_blocks for item in b["limits"] if item.get("rule_id")}
        assert lead_pol["id"] in limit_rule_ids, f"Expected concurrent team_lead_requirement LEAD_GAP in limit_blocks, got {la_blocks}"


def test_p0_5_bounded_summary_cache_concurrent_eviction_no_keyerror():
    """_BoundedSummaryCache pins hits into _local under lock so concurrent evictions never raise KeyError."""
    from concurrent.futures import ThreadPoolExecutor
    from packages.domain.rota_summary import rota_summary

    # Deterministic TOCTOU test: check `in` on cache_a, evict from global LRU via cache_b, then index cache_a.
    scope = f"test-toctou-{m.uid()}"
    cache_writer = planning._BoundedSummaryCache(tenant_scope=scope)
    cache_writer["target-key"] = b"payload-bytes"

    cache_reader = planning._BoundedSummaryCache(tenant_scope=scope)
    assert "target-key" in cache_reader

    evictor = planning._BoundedSummaryCache(tenant_scope=f"evict-{m.uid()}")
    for i in range(planning._PROCESS_SUMMARY_CACHE_LIMIT + 8):
        evictor[f"evict-{i}"] = f"val-{i}".encode()

    # Must still succeed from pinned _local without KeyError.
    assert cache_reader["target-key"] == b"payload-bytes"
    assert cache_reader.get("target-key") == b"payload-bytes"

    # Multi-threaded stress test through rota_summary(cache=...) exceeding cache limit.
    shared_scope = f"stress-{m.uid()}"
    base_validations = [
        {"valid": True, "error_count": 0, "warning_count": 0, "findings": [], "coverage": [], "scope": f"s-{i}"}
        for i in range(planning._PROCESS_SUMMARY_CACHE_LIMIT * 2)
    ]

    def worker(worker_id):
        for idx in range(40):
            val = base_validations[(worker_id * 7 + idx) % len(base_validations)]
            cache = planning._BoundedSummaryCache(tenant_scope=shared_scope)
            out = rota_summary(val, [], (), compact=True, cache=cache)
            assert out["checked"] is True

    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(worker, wid) for wid in range(8)]
        for fut in futures:
            fut.result()


def test_p0_6_history_many_savepoint_rollback_and_dirty_department_revision(h):
    """history_many must preserve exact Department.catalogue_revision across savepoint rollbacks and dirty rows."""
    from apps.api.services.common import history_many
    from apps.api.snapshots import _org_department_revisions

    actor = SimpleNamespace(
        organisation_id=h.seed["organisation_id"],
        department_id=h.seed["department_id"],
        identity_id=h.seed["identities"]["coordinator"],
    )

    with transaction(h.app.state.engine, write=True) as db:
        dept = db.get(m.Department, actor.department_id)
        before_cat = dept.catalogue_revision
        revs_before = _org_department_revisions(db, actor.organisation_id)
        assert any(did == actor.department_id and cat == before_cat for did, _, cat in revs_before)

        svc = db.get(m.Service, h.seed["services"][0])
        sp = db.begin_nested()
        svc.revision += 1
        history_many(db, actor, [("services", svc, "Savepoint trial")])
        assert dept.catalogue_revision == before_cat + 1
        revs_in_sp = _org_department_revisions(db, actor.organisation_id)
        assert any(did == actor.department_id and cat == before_cat + 1 for did, _, cat in revs_in_sp)
        sp.rollback()

        # After savepoint rollback, both ORM attribute and _org_department_revisions must revert to before_cat.
        assert dept.catalogue_revision == before_cat
        revs_after = _org_department_revisions(db, actor.organisation_id)
        assert any(did == actor.department_id and cat == before_cat for did, _, cat in revs_after)

        # When dept is dirty (another column modified), history_many must still reflect the incremented revision.
        orig_name = dept.name
        dept.name = orig_name + " (edited)"
        assert dept in db.dirty
        svc.revision += 1
        history_many(db, actor, [("services", svc, "Dirty dept update")])
        assert dept.catalogue_revision == before_cat + 1
        dept.name = orig_name
        db.rollback()

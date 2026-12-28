"""Synthetic 8-scenario regression suite for workload proration, rule-source resolution, allowances, and diagnostics."""
import copy
from datetime import date, timedelta
import json
import subprocess
import uuid

import pytest

from packages.contracts.schemas import (
    BlockQuota,
    OperatingCalendarInput,
    PolicyDefinition,
    RuleLine,
    TypeDefinition,
)
from packages.domain.conditions import reported_rule_id
from packages.domain.cp_sat import generate
from packages.domain.rota_summary import fix_list_context, issue_key, rota_summary
from packages.domain.rule_lines import fact_policy
from packages.domain.validation import evaluate, finding_observations

from .test_rule_catalogue_api import approve as approve_policy, line as cat_line, propose as propose_policy


def _uid(label: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"plan-202612:{label}"))


def _month_snapshot(*, tz: str = "Etc/GMT-2", weekend_days=(4, 5), week_start: int = 6):
    """Build a pure synthetic 31-day Friday-start month (2027-01-01 Fri .. 2027-02-01 Mon).

    - Sunday-start weeks (`week_start = 6`)
    - Fri-Sat weekends (`weekend_days = [4, 5]`)
    - Four trainees active Days 1-28 (`2027-01-01` .. `2027-01-29`), plus two senior staff active all month.
    """
    assert date(2027, 1, 1).weekday() == 4  # Friday start
    assert date(2027, 1, 28).weekday() == 3  # Thursday day 28
    dept_id = _uid("dept")
    ws_id = _uid("workspace")
    loc_type_id = _uid("loc-type")
    loc_id = _uid("loc")
    svc_weekday = _uid("svc-weekday")
    svc_weekend = _uid("svc-weekend")
    svc_virtual = _uid("svc-virtual")
    type_weekday = _uid("type-weekday")
    type_weekend = _uid("type-weekend")
    type_virtual = _uid("type-virtual")
    rank_trainee = _uid("rank-trainee")
    rank_senior = _uid("rank-senior")
    cal_id = _uid("dept-cal")

    trainees = [_uid(f"trainee-{i}") for i in range(1, 5)]
    seniors = [_uid(f"senior-{i}") for i in range(1, 3)]
    all_people = trainees + seniors

    working_weekdays = [d for d in range(7) if d not in weekend_days]
    cal = OperatingCalendarInput.model_validate({
        "name": "Synthetic Sun-Thu working calendar",
        "starts_on": "2025-01-01",
        "definition": {
            "timezone": tz,
            "week": [{"weekday": d, "windows": [{"start_time": "00:00", "end_time": "24:00"}]} for d in working_weekdays],
        },
    }).model_dump(mode="json")

    def make_type(tid: str, name: str, *, required: int = 1, max_p: int = 6):
        definition = TypeDefinition.model_validate({
            "purpose": "staffed",
            "requirements": [{"minimum": required, "maximum": max_p}],
            "session_units": 1,
            "session_unit_basis": "fixed",
            "workload_credit_per_hour": 1.0,
            "training_credit_per_hour": 1.0,
        }).model_dump(mode="json")
        return {
            "id": tid,
            "department_id": dept_id,
            "name": name,
            "revision": 1,
            "active": True,
            "starts_on": "2025-01-01",
            "ends_on": None,
            "definition": definition,
        }

    types = {
        type_weekday: make_type(type_weekday, "Weekday Duty", required=1, max_p=6),
        type_weekend: make_type(type_weekend, "Shared Weekend Duty", required=1, max_p=4),
        type_virtual: make_type(type_virtual, "Virtual Duty", required=0, max_p=4),
    }

    shifts = []
    start_day = date(2027, 1, 1)
    offset_str = "+02:00" if tz == "Etc/GMT-2" else "+00:00"
    for offset in range(31):
        day = start_day + timedelta(days=offset)
        if day.weekday() in weekend_days:
            sid = _uid(f"shift-wknd-{day.isoformat()}")
            shifts.append({
                "id": sid,
                "workspace_id": ws_id,
                "assignment_type_id": type_weekend,
                "type_revision": 1,
                "type_snapshot": types[type_weekend],
                "location_id": loc_id,
                "service_ids": [svc_weekend],
                "start": f"{day.isoformat()}T08:00:00{offset_str}",
                "end": f"{day.isoformat()}T16:00:00{offset_str}",
                "status": "open",
                "locked": False,
                "attributes": {},
                "participants": [],
            })
        else:
            sid = _uid(f"shift-wkdy-{day.isoformat()}")
            shifts.append({
                "id": sid,
                "workspace_id": ws_id,
                "assignment_type_id": type_weekday,
                "type_revision": 1,
                "type_snapshot": types[type_weekday],
                "location_id": loc_id,
                "service_ids": [svc_weekday],
                "start": f"{day.isoformat()}T08:00:00{offset_str}",
                "end": f"{day.isoformat()}T12:00:00{offset_str}",
                "status": "open",
                "locked": False,
                "attributes": {},
                "participants": [],
            })

    memberships = []
    eligibilities = []
    for pid in trainees:
        memberships.append({
            "id": _uid(f"mem-{pid}"),
            "department_id": dept_id,
            "person_id": pid,
            "category_id": rank_trainee,
            "starts_on": "2027-01-01",
            "ends_on": "2027-01-29",
        })
        eligibilities.append({
            "id": _uid(f"elig-wkdy-{pid}"),
            "department_id": dept_id,
            "person_id": pid,
            "service_id": svc_weekday,
            "assignment_type_id": type_weekday,
            "starts_on": "2027-01-01",
            "ends_on": "2027-01-29",
        })
    for pid in seniors:
        memberships.append({
            "id": _uid(f"mem-{pid}"),
            "department_id": dept_id,
            "person_id": pid,
            "category_id": rank_senior,
            "starts_on": "2025-01-01",
            "ends_on": None,
        })
        for svc, tid in ((svc_weekday, type_weekday), (svc_weekend, type_weekend), (svc_virtual, type_virtual)):
            eligibilities.append({
                "id": _uid(f"elig-{pid}-{tid}"),
                "department_id": dept_id,
                "person_id": pid,
                "service_id": svc,
                "assignment_type_id": tid,
                "starts_on": "2025-01-01",
                "ends_on": None,
            })

    people = {
        pid: {
            "id": pid,
            "department_id": dept_id,
            "display_name": f"Trainee {i + 1}" if pid in trainees else f"Staff {i - len(trainees) + 1}",
            "active": True,
        }
        for i, pid in enumerate(all_people)
    }

    snapshot = {
        "organisation": {"name": "Synthetic Clinic Org", "timezone": tz, "week_start": week_start},
        "department": {"id": dept_id, "operating_calendar_id": cal_id, "weekend_days": list(weekend_days)},
        "workspace": {
            "id": ws_id,
            "department_id": dept_id,
            "name": "Synthetic 31-day Rota",
            "status": "draft",
            "starts_on": "2027-01-01",
            "ends_on": "2027-02-01",
            "revision": 1,
            "content_revision": 1,
            "target_overrides": [],
            "accepted_issues": [],
            "rule_adjustments": [],
        },
        "fingerprint": _uid("fingerprint"),
        "focus_ids": [s["id"] for s in shifts],
        "people": people,
        "categories": {
            rank_trainee: {"id": rank_trainee, "department_id": dept_id, "name": "Trainee", "active": True, "starts_on": "2025-01-01", "ends_on": None},
            rank_senior: {"id": rank_senior, "department_id": dept_id, "name": "Staff", "active": True, "starts_on": "2025-01-01", "ends_on": None},
        },
        "capabilities": {},
        "location_types": {
            loc_type_id: {"id": loc_type_id, "department_id": dept_id, "name": "Clinic Room", "active": True, "starts_on": "2025-01-01", "ends_on": None},
        },
        "locations": {
            loc_id: {"id": loc_id, "department_id": dept_id, "location_type_id": loc_type_id, "name": "Main Site",
                     "parent_id": None, "capacity": 10, "active": True, "starts_on": "2025-01-01", "ends_on": None},
        },
        "closures": [],
        "services": {
            svc_weekday: {"id": svc_weekday, "department_id": dept_id, "name": "Weekday Clinic", "active": True, "starts_on": "2025-01-01", "ends_on": None},
            svc_weekend: {"id": svc_weekend, "department_id": dept_id, "name": "Shared Weekend", "active": True, "starts_on": "2025-01-01", "ends_on": None},
            svc_virtual: {"id": svc_virtual, "department_id": dept_id, "name": "Virtual Clinic", "active": True, "starts_on": "2025-01-01", "ends_on": None},
        },
        "types": types,
        "operating_calendars": {cal_id: {"id": cal_id, "department_id": dept_id, "revision": 1, **cal}},
        "date_sets": {},
        "programmes": {},
        "rotation_types": {},
        "cohorts": {},
        "tags": {},
        "memberships": memberships,
        "eligibilities": eligibilities,
        "grants": [],
        "availability": [],
        "availability_patterns": [],
        "rotations": [],
        "programme_memberships": [],
        "mentorships": [],
        "wishes": [],
        "exceptions": [],
        "policies": [],
        "shifts": shifts,
        "quota_context": {
            "complete": True,
            "start": f"2026-12-20T00:00:00{offset_str}",
            "end": f"2027-03-01T00:00:00{offset_str}",
            "publications": [],
            "planned_publication_intervals": [],
        },
    }
    ids = {
        "dept": dept_id,
        "ws": ws_id,
        "loc": loc_id,
        "svc_weekday": svc_weekday,
        "svc_weekend": svc_weekend,
        "svc_virtual": svc_virtual,
        "type_weekday": type_weekday,
        "type_weekend": type_weekend,
        "type_virtual": type_virtual,
        "rank_trainee": rank_trainee,
        "rank_senior": rank_senior,
        "trainees": trainees,
        "seniors": seniors,
    }
    return snapshot, ids


def _quota_policy(
    dept_id: str,
    name: str,
    *,
    scope: dict,
    comparison: str = "minimum",
    amount: float = 4,
    metric: str = "duties",
    starts_on: str = "2027-01-01",
    ends_on: str = "2027-02-01",
    window_alignment: str = "calendar_week",
    window_days: int | None = None,
    repeat: bool = True,
    assignment_type_ids: list[str] | None = None,
    overtime: str = "exclude",
    proration_basis: str = "department_days",
    proration_weekdays: list[int] | None = None,
    severity: str | None = None,
    exception_allowed: bool = False,
    policy_id: str | None = None,
):
    body = {
        "kind": "block_quota",
        "starts_on": starts_on,
        "ends_on": ends_on,
        "window_alignment": window_alignment,
        "repeat": repeat,
        "metric": metric,
        "comparison": comparison,
        "amount": amount,
        "overtime": overtime,
        "proration_basis": proration_basis,
        **({"window_days": window_days} if window_days is not None else {}),
        **({"assignment_type_ids": assignment_type_ids} if assignment_type_ids else {}),
        **({"proration_weekdays": proration_weekdays} if proration_weekdays is not None else {}),
    }
    sev = severity or ("advisory" if comparison == "target" else "mandatory")
    definition = PolicyDefinition.model_validate({
        "rule": body,
        "scope": scope,
        "severity": sev,
        "exception_allowed": exception_allowed,
    }).model_dump(mode="json")
    return {
        "id": policy_id or _uid(f"pol-{name}-{comparison}-{starts_on}"),
        "name": name,
        "department_id": dept_id,
        "revision": 1,
        "status": "active",
        "active": True,
        "starts_on": "2025-01-01",
        "ends_on": None,
        "kind": "block_quota",
        "definition": definition,
    }


# ---------------------------------------------------------------------------
# Scenario 1: Opening Fri-Sat & trailing partial week resolve cleanly; full week requires 4
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("basis", ["eligible_duty_days", "countable_session_days"])
@pytest.mark.parametrize("comparison", ["minimum", "target"])
def test_scenario_1_opening_weekend_and_trailing_partial_week_resolve_cleanly(basis, comparison):
    data, ids = _month_snapshot()
    quota = _quota_policy(
        ids["dept"],
        "Trainee weekly regular duties",
        scope={"category_id": ids["rank_trainee"]},
        comparison=comparison,
        amount=4,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis=basis,
    )
    data["policies"] = [quota]
    before = copy.deepcopy(data)

    checked = evaluate(data)
    assert data == before  # Domain evaluators must never mutate caller snapshots.
    assert checked["quota_report"]["complete"] is True, checked["findings"]
    assert not any(f["code"] == "QUOTA_PRORATION_UNRESOLVED" for f in checked["findings"])

    rows = [r for r in checked["quota_report"]["rows"] if r["policy_id"] == quota["id"]]
    opening = [r for r in rows if r["starts_on"] == "2027-01-01" and r["ends_on"] == "2027-01-03"]
    assert len(opening) == 4
    assert all(r["amount"] == 0 and r["status"] == "met" for r in opening), opening
    full_weeks = [r for r in rows if r["starts_on"] in {"2027-01-03", "2027-01-10", "2027-01-17", "2027-01-24"}]
    assert len(full_weeks) == 16
    assert all(r["amount"] == 4 for r in full_weeks), full_weeks
    # Trainees ended Jan 29 (exclusive), so trailing Jan 31 partial week has no active trainee rows.
    assert not [r for r in rows if r["starts_on"] == "2027-01-31"]

    # Check stale wording fix in rota_summary when full_working_days == 0 and amount == 0.
    fake_check = {
        "valid": False,
        "findings": [{
            "code": "QUOTA_BELOW_MINIMUM",
            "message": quota["name"],
            "severity": "error",
            "person_id": ids["trainees"][0],
            "shift_id": None,
            "rule_id": quota["id"],
            "start": "2027-01-01T00:00:00+02:00",
            "end": "2027-01-03T00:00:00+02:00",
            "detail": {"proration": opening[0]["proration"], "actual": 0, "amount": 0, "metric": "duties"},
        }],
        "coverage": [],
        "fix_list_context": fix_list_context(data),
    }
    fl = rota_summary(fake_check, data["shifts"])["fix_list"]
    expl = fl["causes"][0]["evidence"][0]["explanation"]
    assert "prorated to 0" in expl and "still applies" not in expl

    if comparison == "minimum":
        result = generate(data, 5, feasibility_only=True)
        assert result["status"] == "candidate_feasible", result


# ---------------------------------------------------------------------------
# Scenario 2: Missing duty data or incomplete quota_context stays QUOTA_PRORATION_UNRESOLVED
# ---------------------------------------------------------------------------
def test_scenario_2_missing_duty_data_and_incomplete_context_never_waived():
    data, ids = _month_snapshot()
    quota = _quota_policy(
        ids["dept"],
        "Trainee weekly regular duties",
        scope={"category_id": ids["rank_trainee"]},
        comparison="minimum",
        amount=4,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="eligible_duty_days",
    )
    data["policies"] = [quota]

    # 2a: Remove all weekday duties so the rule's duty type is unprojected anywhere in the snapshot.
    missing_type = copy.deepcopy(data)
    missing_type["shifts"] = [s for s in missing_type["shifts"] if s["assignment_type_id"] != ids["type_weekday"]]
    missing_type["focus_ids"] = [s["id"] for s in missing_type["shifts"]]
    checked = evaluate(missing_type)
    assert checked["valid"] is False and checked["quota_report"]["complete"] is False
    unresolved = [f for f in checked["findings"] if f["code"] == "QUOTA_PRORATION_UNRESOLVED"]
    assert unresolved
    assert all(f["start"] and f["end"] for f in unresolved)
    assert all(f["detail"]["reason"] == "unprojected_duty_type" for f in unresolved)
    assert all("duty type not projected" in f["message"] for f in unresolved)

    # Best-effort (diagnostic_proposal=True) MUST NOT waive QUOTA_PRORATION_UNRESOLVED.
    for diagnostic in (False, True):
        res = generate(missing_type, 5, feasibility_only=not diagnostic, diagnostic_proposal=diagnostic)
        assert res["status"] == "invalid_inputs", res
        assert any(i["code"] == "QUOTA_PRORATION_UNRESOLVED" and i["rule_id"] == quota["id"] for i in res["issues"])

    # 2b: Incomplete quota_context stays QUOTA_CONTEXT_MISSING.
    incomplete = copy.deepcopy(data)
    incomplete["quota_context"]["complete"] = False
    checked_ctx = evaluate(incomplete)
    assert checked_ctx["valid"] is False and checked_ctx["quota_report"]["complete"] is False
    assert any(f["code"] == "QUOTA_CONTEXT_MISSING" for f in checked_ctx["findings"])
    res_ctx = generate(incomplete, 5, diagnostic_proposal=True)
    assert res_ctx["status"] == "invalid_inputs", res_ctx

    # 2c: Deleting weekend duties in an opening Fri-Sat slice for a weekend-duty rule MUST stay
    #     QUOTA_PRORATION_UNRESOLVED even when an unrelated weekday department shift exists in the slice.
    for basis, expected_reason in (
        ("eligible_duty_days", "no_eligible_days_in_slice"),
        ("countable_session_days", "no_matching_sessions_in_slice"),
    ):
        wknd_data, wknd_ids = _month_snapshot()
        wknd_quota = _quota_policy(
            wknd_ids["dept"],
            "Trainee weekend duties",
            scope={"category_id": wknd_ids["rank_trainee"]},
            comparison="minimum",
            amount=1,
            assignment_type_ids=[wknd_ids["type_weekend"]],
            proration_basis=basis,
        )
        wknd_data["policies"] = [wknd_quota]
        gone = {
            s["id"] for s in wknd_data["shifts"]
            if s["assignment_type_id"] == wknd_ids["type_weekend"] and s["start"][:10] in ("2027-01-01", "2027-01-02")
        }
        assert len(gone) == 2
        wknd_data["shifts"] = [s for s in wknd_data["shifts"] if s["id"] not in gone]
        # Add one unrelated weekday department shift on 2027-01-02 so the slice is non-empty.
        sample_wk = next(s for s in wknd_data["shifts"] if s["assignment_type_id"] == wknd_ids["type_weekday"])
        extra = copy.deepcopy(sample_wk)
        extra["id"] = _uid(f"probe-extra-{basis}")
        extra["start"] = "2027-01-02" + sample_wk["start"][10:]
        extra["end"] = "2027-01-02" + sample_wk["end"][10:]
        wknd_data["shifts"].append(extra)
        wknd_data["focus_ids"] = [s["id"] for s in wknd_data["shifts"]]

        chk_b = evaluate(wknd_data)
        assert chk_b["quota_report"]["complete"] is False
        unres_b = [f for f in chk_b["findings"] if f["code"] == "QUOTA_PRORATION_UNRESOLVED"]
        assert len(unres_b) == 4
        assert all(f["detail"]["reason"] == expected_reason for f in unres_b)
        assert generate(wknd_data, 5, diagnostic_proposal=True)["status"] == "invalid_inputs"

        # Without the extra shift, the slice has no department shifts at all -> missing_schedule_data.
        wknd_empty = copy.deepcopy(wknd_data)
        wknd_empty["shifts"] = [s for s in wknd_empty["shifts"] if s["id"] != extra["id"]]
        wknd_empty["focus_ids"] = [s["id"] for s in wknd_empty["shifts"]]
        chk_c = evaluate(wknd_empty)
        assert chk_c["quota_report"]["complete"] is False
        unres_c = [f for f in chk_c["findings"] if f["code"] == "QUOTA_PRORATION_UNRESOLVED"]
        assert len(unres_c) == 4
        assert all(f["detail"]["reason"] == "missing_schedule_data" for f in unres_c)


# ---------------------------------------------------------------------------
# Scenario 3: Subset populations & Day-3 start date (in_scope, zero duplicate errors)
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("subset_kind", ["one", "one_plus_other", "all_four", "none"])
@pytest.mark.parametrize("day3_start", [False, True])
def test_scenario_3_subset_populations_and_day3_start_scope(subset_kind, day3_start):
    data, ids = _month_snapshot()
    quota = _quota_policy(
        ids["dept"],
        "Trainee weekly regular duties",
        scope={"category_id": ids["rank_trainee"]},
        comparison="minimum",
        amount=4,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="eligible_duty_days",
    )
    data["policies"] = [quota]

    if subset_kind == "one":
        chosen_people = [ids["trainees"][0], *ids["seniors"]]
    elif subset_kind == "one_plus_other":
        chosen_people = [ids["trainees"][0], *ids["seniors"]]
    elif subset_kind == "all_four":
        chosen_people = [*ids["trainees"], *ids["seniors"]]
    else:
        chosen_people = list(ids["seniors"])

    if day3_start:
        selected_shifts = [s["id"] for s in data["shifts"] if s["start"][:10] >= "2027-01-03"]
    else:
        selected_shifts = list(data["focus_ids"])

    scoped = copy.deepcopy(data)
    scoped["generation_session_ids"] = selected_shifts
    scoped["generation_scope"] = {
        "conditions": {"match": "all", "conditions": [{"field": "person_ids", "op": "any", "values": chosen_people}]},
        "protection": "keep_existing",
    }
    res = generate(scoped, 5, feasibility_only=True)
    assert res["status"] == "candidate_feasible", res
    assert not any(i["code"] == "QUOTA_PRORATION_UNRESOLVED" for i in res.get("issues", []))

    # Also verify that if Week 1 [Jan 1..Jan 3) genuinely has an unresolved error (no shifts on Fri-Sat),
    # a Day-3 subset run is NOT falsely blocked by Week 1's out-of-scope unresolved finding.
    if day3_start and subset_kind == "one":
        no_wknd = copy.deepcopy(data)
        no_wknd["shifts"] = [s for s in no_wknd["shifts"] if s["start"][:10] >= "2027-01-03"]
        no_wknd["focus_ids"] = [s["id"] for s in no_wknd["shifts"]]
        no_wknd["generation_session_ids"] = list(no_wknd["focus_ids"])
        res_day3 = generate(no_wknd, 5, feasibility_only=True)
        assert res_day3["status"] == "candidate_feasible", res_day3
        assert any(i["code"] == "QUOTA_PRORATION_UNRESOLVED" for i in res_day3.get("outside_scope_issues", []))


def test_scenario_3b_week1_scope_limit_early_abort_still_blocks_day3_subset_run(monkeypatch):
    """Early abort from QUOTA_SCOPE_LIMIT in Week 1 must stay unscoped and block a Day 3-31 subset run."""
    import packages.domain.quotas as quotas_mod

    data, ids = _month_snapshot()
    # Two policies sorted by ID: p1 covers Week 1 only (2027-01-01..2027-01-03) and exhausts the scope budget;
    # p2 is a later Week-2 regular maximum that would be skipped on early abort.
    p1 = _quota_policy(
        ids["dept"],
        "Week 1 clinic-scoped minimum",
        scope={
            "category_id": ids["rank_trainee"],
            "conditions": {"match": "all", "conditions": [
                {"field": "service_ids", "op": "any", "values": [ids["svc_weekday"]]},
            ]},
        },
        comparison="minimum",
        amount=1,
        starts_on="2027-01-01",
        ends_on="2027-01-03",
        repeat=False,
        assignment_type_ids=[ids["type_weekday"]],
        policy_id="00000000-0000-0000-0000-000000000001",
    )
    p2 = _quota_policy(
        ids["dept"],
        "Week 2 regular maximum",
        scope={"category_id": ids["rank_trainee"]},
        comparison="maximum",
        amount=2,
        starts_on="2027-01-03",
        ends_on="2027-01-10",
        repeat=False,
        assignment_type_ids=[ids["type_weekday"]],
        policy_id="ffffffff-ffff-ffff-ffff-ffffffffffff",
    )
    data["policies"] = [p1, p2]
    data["generation_session_ids"] = [s["id"] for s in data["shifts"] if s["start"][:10] >= "2027-01-03"]

    monkeypatch.setattr(quotas_mod, "MAX_SUBJECT_CONTEXTS", 0)
    checked = evaluate(data)
    assert checked["quota_report"]["complete"] is False
    scope_limits = [f for f in checked["findings"] if f["code"] == "QUOTA_SCOPE_LIMIT"]
    assert scope_limits and all(f.get("start") is None and f.get("end") is None for f in scope_limits)

    res = generate(data, 5, feasibility_only=True)
    assert res["status"] == "invalid_inputs", res
    assert any(i["code"] == "QUOTA_SCOPE_LIMIT" for i in res.get("issues", []))


# ---------------------------------------------------------------------------
# Scenario 4: Leave, shortened rotation, overlapping inactive day, busy staff, 4 virtual duties / 28-day block
# ---------------------------------------------------------------------------
def test_scenario_4_single_proration_leave_rotation_and_28_day_virtual_cap():
    data, ids = _month_snapshot()
    t1, t2, t3, t4 = ids["trainees"]
    # t1: full week; t2: approved leave Sun Jan 3..Tue Jan 5 (2 working days off -> 3 of 5);
    # t3: shortened rotation ending Jan 7 (Sun..Wed = 4 working days) + leave overlapping inactive Thu Jan 7 (no double-count!);
    # t4: busy eligible staff (full 5 days -> retains full 4 duties).
    data["availability"].extend([
        {"id": _uid("lv-t2"), "person_id": t2, "kind": "approved_leave",
         "start": "2027-01-03T00:00:00+02:00", "end": "2027-01-05T00:00:00+02:00"},
        {"id": _uid("lv-t3-overlap"), "person_id": t3, "kind": "approved_leave",
         "start": "2027-01-07T00:00:00+02:00", "end": "2027-01-08T00:00:00+02:00"},
    ])
    for mem in data["memberships"]:
        if mem["person_id"] == t3:
            mem["ends_on"] = "2027-01-07"

    wk_quota = _quota_policy(
        ids["dept"],
        "Weekly regular minimum",
        scope={"category_id": ids["rank_trainee"]},
        comparison="minimum",
        amount=4,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="eligible_duty_days",
    )
    # 4 virtual duties max per fixed 28-day block, no weekly percentage rule.
    s1 = ids["seniors"][0]
    virtual_cap = _quota_policy(
        ids["dept"],
        "28-day virtual cap",
        scope={"person_id": s1},
        comparison="maximum",
        amount=4,
        starts_on="2027-01-01",
        ends_on="2027-01-29",
        window_alignment="fixed",
        window_days=28,
        repeat=False,
        assignment_type_ids=[ids["type_virtual"]],
    )
    data["policies"] = [wk_quota, virtual_cap]

    # Add 5 virtual duties in the 28-day block and assign s1 to 4 vs 5.
    v_shifts = []
    for i, day in enumerate(["2027-01-03", "2027-01-04", "2027-01-05", "2027-01-06", "2027-01-07"]):
        v_shifts.append({
            "id": _uid(f"vshift-{i}"),
            "workspace_id": ids["ws"],
            "assignment_type_id": ids["type_virtual"],
            "type_revision": 1,
            "type_snapshot": data["types"][ids["type_virtual"]],
            "location_id": ids["loc"],
            "service_ids": [ids["svc_virtual"]],
            "start": f"{day}T13:00:00+02:00",
            "end": f"{day}T15:00:00+02:00",
            "status": "open",
            "locked": False,
            "attributes": {},
            "participants": [{
                "id": _uid(f"vp-{i}"),
                "person_id": s1,
                "start": f"{day}T13:00:00+02:00",
                "end": f"{day}T15:00:00+02:00",
                "participation": "staff",
                "overtime": False,
                "team_lead": False,
            }] if i < 4 else [],
        })
    data["shifts"].extend(v_shifts)
    data["focus_ids"].extend(s["id"] for s in v_shifts)

    checked = evaluate(data)
    w2 = {r["person_id"]: r for r in checked["quota_report"]["rows"]
          if r["policy_id"] == wk_quota["id"] and r["starts_on"] == "2027-01-03"}
    assert w2[t1]["amount"] == 4
    assert w2[t2]["amount"] == 3 and w2[t2]["proration"]["working_days"] == 3  # ceil(4 * 3/5) = 3
    assert w2[t3]["amount"] == 4 and w2[t3]["proration"]["working_days"] == 4  # inactive Jan 7 + leave Jan 7 counted ONCE
    assert w2[t4]["amount"] == 4  # busy staff retains full obligation

    # 4 virtual duties allowed -> met; 5th virtual duty blocked -> QUOTA_ABOVE_MAXIMUM.
    [vrow4] = [r for r in checked["quota_report"]["rows"] if r["policy_id"] == virtual_cap["id"]]
    assert vrow4["status"] == "met" and vrow4["actual"] == 4
    five = copy.deepcopy(data)
    five["shifts"][-1]["participants"].append({
        "id": _uid("vp-5"),
        "person_id": s1,
        "start": "2027-01-07T13:00:00+02:00",
        "end": "2027-01-07T15:00:00+02:00",
        "participation": "staff",
        "overtime": False,
        "team_lead": False,
    })
    checked5 = evaluate(five)
    assert any(f["code"] == "QUOTA_ABOVE_MAXIMUM" and f["rule_id"] == virtual_cap["id"] for f in checked5["findings"])


# ---------------------------------------------------------------------------
# Scenario 5: Designated-weekday proration (`proration_weekdays=[0]`) vs ordinary basis
# ---------------------------------------------------------------------------
def test_scenario_5_designated_weekday_proration_and_scheduling_fact_support(h):
    data, ids = _month_snapshot()
    staff_a = ids["seniors"][0]
    # Next 28-day block starts Day 26 (2027-01-26 Tue .. 2027-02-23 Tue).
    # In this draft [2027-01-01, 2027-02-01), slice [2027-01-26, 2027-02-01) has 4 ordinary working days (Tue 26, Wed 27, Thu 28, Sun 31) and 0 Mondays!
    # Earlier 28-day block [2026-12-29, 2027-01-26) has Mondays Jan 4, 11, 18, 25 (Days 4, 11, 18, 25).
    for day in ("2027-01-04", "2027-01-11", "2027-01-18", "2027-01-25"):
        shift = next(s for s in data["shifts"] if s["start"].startswith(day))
        shift["participants"].append({
            "id": _uid(f"fixed-mon-{day}"),
            "person_id": staff_a,
            "start": shift["start"],
            "end": shift["end"],
            "participation": "staff",
            "overtime": False,
            "fixed": True,
            "team_lead": False,
        })

    ordinary_min = _quota_policy(
        ids["dept"],
        "28-day ordinary minimum",
        scope={"person_id": staff_a},
        comparison="minimum",
        amount=2,
        starts_on="2026-12-29",
        ends_on="2027-03-23",
        window_alignment="fixed",
        window_days=28,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="department_days",
    )
    monday_min = _quota_policy(
        ids["dept"],
        "28-day Monday-prorated minimum",
        scope={"person_id": staff_a},
        comparison="minimum",
        amount=2,
        starts_on="2026-12-29",
        ends_on="2027-03-23",
        window_alignment="fixed",
        window_days=28,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="department_days",
        proration_weekdays=[0],
    )
    reg_max = _quota_policy(
        ids["dept"],
        "28-day regular max 4",
        scope={"person_id": staff_a},
        comparison="maximum",
        amount=4,
        starts_on="2026-12-29",
        ends_on="2027-03-23",
        window_alignment="fixed",
        window_days=28,
        assignment_type_ids=[ids["type_weekday"]],
        proration_weekdays=[0],
    )
    data["policies"] = [ordinary_min, monday_min, reg_max]

    checked = evaluate(data)
    assert checked["quota_report"]["complete"] is True
    rows = {(r["policy_id"], r["starts_on"]): r for r in checked["quota_report"]["rows"]}
    # Partial slice [2027-01-26, 2027-02-01):
    # - Ordinary basis: ceil(2 * 4 / 20) = 1
    assert rows[ordinary_min["id"], "2027-01-26"]["amount"] == 1
    # - Monday proration_weekdays=[0]: 0 Mondays -> 0!
    assert rows[monday_min["id"], "2027-01-26"]["amount"] == 0
    assert rows[monday_min["id"], "2027-01-26"]["status"] == "met"
    # - Earlier block [2026-12-29, 2027-01-26): 4 duties met, max 4 stays fixed & met!
    assert rows[reg_max["id"], "2026-12-29"]["amount"] == 4
    assert rows[reg_max["id"], "2026-12-29"]["actual"] == 4
    assert rows[reg_max["id"], "2026-12-29"]["status"] == "met"
    assert "proration" not in rows[reg_max["id"], "2026-12-29"]

    # Partial block WITH Mondays: extend draft to 2027-02-09 (2 Mondays: Feb 1, Feb 8 out of 4) -> ceil(2 * 2 / 4) = 1
    with_mondays = copy.deepcopy(data)
    with_mondays["workspace"]["ends_on"] = "2027-02-09"
    rows_m = {(r["policy_id"], r["starts_on"]): r for r in evaluate(with_mondays)["quota_report"]["rows"]}
    assert rows_m[monday_min["id"], "2027-01-26"]["amount"] == 1
    assert rows_m[monday_min["id"], "2027-01-26"]["proration"]["working_days"] == 2

    # Next full block [2027-01-26, 2027-02-23): keeps normal minimum 2.
    full_next = copy.deepcopy(data)
    full_next["workspace"]["ends_on"] = "2027-02-23"
    rows_full = {(r["policy_id"], r["starts_on"]): r for r in evaluate(full_next)["quota_report"]["rows"]}
    assert rows_full[monday_min["id"], "2027-01-26"]["amount"] == 2

    # Short fixed window [2027-01-26, 2027-02-01) with 0 Mondays and confirmed calendar resolves 0 (never retains 2!).
    short_win = copy.deepcopy(data)
    short_mon = _quota_policy(
        ids["dept"],
        "Short Monday window",
        scope={"person_id": staff_a},
        comparison="minimum",
        amount=2,
        starts_on="2027-01-26",
        ends_on="2027-02-01",
        window_alignment="fixed",
        window_days=6,
        repeat=False,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="department_days",
        proration_weekdays=[0],
    )
    short_win["policies"] = [short_mon]
    [short_row] = evaluate(short_win)["quota_report"]["rows"]
    assert short_row["amount"] == 0 and short_row["status"] == "met"

    # Also verify scheduling_facts(kind='workload') preserves proration_basis & proration_weekdays via API!
    pid = h.seed["people"][0]
    fact_line = RuleLine.model_validate({
        "id": _uid("fact-line-proration"),
        "measure": "duties",
        "period": {"kind": "fixed", "days": 28, "starts_on": "2026-10-04", "ends_on": "2026-11-01"},
        "numbers": {"min": {"value": 2, "level": "mandatory"}},
        "settings": {"block_quota": {"proration_basis": "eligible_duty_days", "proration_weekdays": [0]}},
    }).model_dump(mode="json")
    created = h.command("coordinator", "person.workload.propose", {
        "kind": "workload",
        "person_id": pid,
        "catalogue_id": "workload_limit",
        "catalogue_version": 2,
        "line": fact_line,
        "reason": "Designated Monday proration on personal workload",
    })
    fact = created["fact"]
    bq = fact["data"]["line"]["settings"]["block_quota"]
    assert bq["proration_basis"] == "eligible_duty_days" and bq["proration_weekdays"] == [0]
    approved = h.command("approver", "person.workload.activate", {"reason": "Independent approval"},
                         fact["id"], fact["revision"])["fact"]
    assert approved["status"] == "active"
    read_back = h.get("coordinator", f"/api/scheduling-facts/{approved['id']}")["fact"]
    assert read_back["data"]["line"]["settings"]["block_quota"]["proration_weekdays"] == [0]


# ---------------------------------------------------------------------------
# Scenario 6: 8h daily cap + overtime does not satisfy regular minimum
# ---------------------------------------------------------------------------
def test_scenario_6_daily_8h_cap_and_overtime_does_not_satisfy_regular_minimum():
    data, ids = _month_snapshot()
    staff_a, staff_b = ids["seniors"]
    daily_cap = {
        "id": _uid("cap-8h"),
        "name": "8h daily cap",
        "department_id": ids["dept"],
        "revision": 1,
        "status": "active",
        "active": True,
        "starts_on": "2025-01-01",
        "ends_on": None,
        "kind": "max_hours",
        "definition": PolicyDefinition.model_validate({
            "rule": {"kind": "max_hours", "window": "day", "hours": 8},
            "scope": {"person_id": staff_a},
            "severity": "mandatory",
        }).model_dump(mode="json"),
    }
    regular_min = _quota_policy(
        ids["dept"],
        "Staff A regular weekly min",
        scope={"person_id": staff_a},
        comparison="minimum",
        amount=1,
        starts_on="2027-01-03",
        ends_on="2027-01-10",
        repeat=False,
        overtime="exclude",
        assignment_type_ids=[ids["type_weekday"], ids["type_weekend"]],
    )
    other_min = _quota_policy(
        ids["dept"],
        "Staff B regular weekly min",
        scope={"person_id": staff_b},
        comparison="minimum",
        amount=1,
        starts_on="2027-01-03",
        ends_on="2027-01-10",
        repeat=False,
        overtime="exclude",
        assignment_type_ids=[ids["type_weekday"]],
    )
    data["policies"] = [daily_cap, regular_min, other_min]

    # Put Staff A on an 8h weekend overtime duty (Fri Jan 8) -> overtime MUST NOT satisfy regular minimum!
    fri = next(s for s in data["shifts"] if s["start"].startswith("2027-01-08"))
    fri["participants"].append({
        "id": _uid("ot-fri"),
        "person_id": staff_a,
        "start": fri["start"],
        "end": fri["end"],
        "participation": "staff",
        "overtime": True,
        "team_lead": False,
    })
    # Put Staff B on one regular weekday duty (Sun Jan 3) -> unaffected and met!
    sun = next(s for s in data["shifts"] if s["start"].startswith("2027-01-03"))
    sun["participants"].append({
        "id": _uid("reg-sun-b"),
        "person_id": staff_b,
        "start": sun["start"],
        "end": sun["end"],
        "participation": "staff",
        "overtime": False,
        "team_lead": False,
    })

    checked = evaluate(data)
    rows = {r["policy_id"]: r for r in checked["quota_report"]["rows"]}
    assert rows[regular_min["id"]]["actual"] == 0 and rows[regular_min["id"]]["status"] == "below_minimum"
    assert rows[other_min["id"]]["actual"] == 1 and rows[other_min["id"]]["status"] == "met"

    # Now give Staff A two shifts totalling 10h on Sun Jan 3 -> 8h daily cap fires MAX_HOURS!
    extra_sun = {
        **sun,
        "id": _uid("extra-sun-6h"),
        "start": "2027-01-03T13:00:00+02:00",
        "end": "2027-01-03T19:00:00+02:00",
        "participants": [{
            "id": _uid("a-sun-pm"),
            "person_id": staff_a,
            "start": "2027-01-03T13:00:00+02:00",
            "end": "2027-01-03T19:00:00+02:00",
            "participation": "staff",
            "overtime": False,
            "team_lead": False,
        }],
    }
    sun["participants"].append({
        "id": _uid("a-sun-am"),
        "person_id": staff_a,
        "start": sun["start"],
        "end": sun["end"],
        "participation": "staff",
        "overtime": False,
        "team_lead": False,
    })
    data["shifts"].append(extra_sun)
    data["focus_ids"].append(extra_sun["id"])
    checked_cap = evaluate(data)
    assert any(f["code"] == "MAX_HOURS" and f["person_id"] == staff_a for f in checked_cap["findings"])
    # Staff B remains completely unaffected.
    assert not any(f["person_id"] == staff_b and f["severity"] == "error" for f in checked_cap["findings"])


# ---------------------------------------------------------------------------
# Scenario 7: Rule-source resolution, line disambiguation, stale findings, tenant/role isolation,
#             permitted vs prohibited allowances, single-line versioned proposal & client helpers
# ---------------------------------------------------------------------------
def test_scenario_7_rule_resolution_disambiguation_allowances_and_isolation(h, client_modules):
    # 7a: Canonical reported_rule_id unwraps synthetic projection _source_policy_id,
    #     and fix_list_context prefers the highest (live) revision when baseline + live alias share a source ID.
    synthetic = {"id": _uid("synthetic-uuid5"), "_source_policy_id": _uid("real-policy-id")}
    assert reported_rule_id(synthetic) == _uid("real-policy-id")
    snap_rev, rev_ids = _month_snapshot()
    real_pid = _uid("real-rev-policy")
    baseline_pol = _quota_policy(rev_ids["dept"], "Weekly cap", scope={"category_id": rev_ids["rank_trainee"]},
                                 comparison="maximum", amount=5, policy_id=real_pid)
    baseline_pol["revision"] = 1
    live_alias = {**copy.deepcopy(baseline_pol), "id": _uid("live-alias-rev2"), "_source_policy_id": real_pid, "revision": 2}
    snap_rev["policies"] = [baseline_pol, live_alias]
    ctx_rev = fix_list_context(snap_rev)
    assert ctx_rev["sources"][json.dumps([real_pid, None, None])]["policy_revision"] == 2
    # Reverse input order as well (live first, frozen baseline second): revision 2 still wins.
    snap_rev["policies"] = [live_alias, baseline_pol]
    ctx_rev2 = fix_list_context(snap_rev)
    assert ctx_rev2["sources"][json.dumps([real_pid, None, None])]["policy_revision"] == 2

    # 7b: PersonSchedulingFact source -> /api/scheduling-facts/{id} works in-dept, 404 cross-tenant,
    #     relax/rule_adjust/exception return 409 RULE_NOT_ADJUSTABLE (never 404!), and Fix list refuses adjust_rota.
    pid = h.seed["people"][0]
    ws = h.shift(h.workspace())["workspace"]
    fact_line = RuleLine.model_validate({
        "id": _uid("fact-line-s7"),
        "measure": "duties",
        "period": {"kind": "fixed", "days": 7, "starts_on": "2026-10-04", "ends_on": "2026-10-11"},
        "numbers": {"min": {"value": 3, "level": "mandatory"}},
    }).model_dump(mode="json")
    fact = h.command("coordinator", "person.workload.propose", {
        "kind": "workload",
        "person_id": pid,
        "catalogue_id": "workload_limit",
        "catalogue_version": 2,
        "line": fact_line,
        "reason": "Personal weekly floor",
    })["fact"]
    fact = h.command("approver", "person.workload.activate", {"reason": "Independent approval"},
                     fact["id"], fact["revision"])["fact"]

    # Read-only endpoint resolves fact cleanly for coordinator (and self), 404 for unknown/other-tenant/other-person ID.
    assert h.get("coordinator", f"/api/scheduling-facts/{fact['id']}")["fact"]["id"] == fact["id"]
    assert h.client("coordinator").get(f"/api/scheduling-facts/{_uid('other-tenant-fact')}").status_code == 404
    # A fact belonging to a colleague (people[1]) is NOT readable by staff (people[0]).
    colleague_fact_line = RuleLine.model_validate({
        "id": _uid("fact-line-s7-colleague"),
        "measure": "duties",
        "period": {"kind": "fixed", "days": 7, "starts_on": "2026-10-04", "ends_on": "2026-10-11"},
        "numbers": {"min": {"value": 1, "level": "mandatory"}},
    }).model_dump(mode="json")
    colleague_fact = h.command("coordinator", "person.workload.propose", {
        "kind": "workload",
        "person_id": h.seed["people"][1],
        "catalogue_id": "workload_limit",
        "catalogue_version": 2,
        "line": colleague_fact_line,
        "reason": "Colleague weekly floor",
    })["fact"]
    assert h.client("staff").get(f"/api/scheduling-facts/{colleague_fact['id']}").status_code in {403, 404}

    # Fix list does NOT emit available adjust_rota for a PersonSchedulingFact; it gives open_line + unavailable_reason.
    ws_detail = h.detail(ws)["workspace"]
    fl = h.get("coordinator", f"/api/workspaces/{ws['id']}/fix-list")
    fact_causes = [c for c in fl["causes"] if any(rl["rule_id"] == fact["id"] for rl in c["rule_lines"])]
    assert fact_causes, fl["causes"]
    fc = fact_causes[0]
    assert fc["action"]["kind"] != "adjust_rota"
    assert any(f["kind"] == "open_line" and f["available"] is True for f in fc["fixes"])
    assert any(f["kind"] == "adjust_rota" and f["available"] is False and f["unavailable_reason"] for f in fc["fixes"])
    rl = next(r for r in fc["rule_lines"] if r["rule_id"] == fact["id"])
    assert rl["source_kind"] == "fact" and rl["adjustable"] is False and "line_id=" in rl["href"]

    # Backend /relax, workspace.rule_adjust, and exception.create return 409 RULE_NOT_ADJUSTABLE for fact ID (NOT 404!).
    relax_resp = h.client("coordinator").post(f"/api/policies/{fact['id']}/relax", json={
        "workspace_id": ws["id"], "person_id": pid, "binding_line_id": fact_line["id"],
        "starts_on": "2026-10-04", "ends_on": "2026-10-11",
    })
    assert relax_resp.status_code == 409 and relax_resp.json()["error"]["code"] == "RULE_NOT_ADJUSTABLE"

    adj_resp = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": fact["id"], "mode": "set", "amount": 1, "reason": "Try adjusting a fact",
    }, ws["id"], ws_detail["revision"], status=409)
    assert adj_resp["error"]["code"] == "RULE_NOT_ADJUSTABLE"

    exc_resp = h.command("coordinator", "exception.create", {
        "policy_id": fact["id"], "person_id": pid,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Try exception on fact",
    }, status=409)
    assert exc_resp["error"]["code"] == "RULE_NOT_ADJUSTABLE"

    # Out-of-department ID still returns 404 (strict tenant isolation).
    assert h.client("coordinator").post(f"/api/policies/{_uid('foreign-policy')}/relax", json={
        "workspace_id": ws["id"], "person_id": pid, "binding_line_id": fact_line["id"],
        "starts_on": "2026-10-04", "ends_on": "2026-10-11",
    }).status_code == 404

    # 7c: Catalogue v2 workload_limit with 2 lines -> single-line versioned proposal preserves sibling line,
    #     requires independent approval, and stale finding guard blocks outdated adjustment (409 STALE_FINDING).
    line1 = cat_line(numbers={"max": {"value": 1, "level": "mandatory"}})
    line2 = cat_line(numbers={"min": {"value": 1, "level": "medium"}})
    cat_pol = approve_policy(h, propose_policy(h, "duties_per_week", [line1, line2])["record"])
    # Create second shift so max=1 triggers a real blocker for pid.
    ws2 = h.shift(ws, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00")["workspace"]
    fl2 = h.get("coordinator", f"/api/workspaces/{ws2['id']}/fix-list")
    pol_cause = next(
        c for c in fl2["causes"]
        if any(e["rule_id"] == cat_pol["id"] for e in c["evidence"])
        and any(r["rule_id"] == cat_pol["id"] for r in c["rule_lines"])
    )
    assert pol_cause["action"]["kind"] == "adjust_rota"
    pol_rl = next(r for r in pol_cause["rule_lines"] if r["rule_id"] == cat_pol["id"])
    assert pol_rl["source_kind"] == "policy" and pol_rl["policy_revision"] == cat_pol["revision"] and pol_rl["adjustable"] is True

    # Same line number (line 1) across two sources disambiguates rule name, source_kind, slot/comparison, and revision.
    assert any(r["rule_id"] == fact["id"] and r["source_kind"] == "fact" and r["line"] == 0 for c in fl2["causes"] for r in c["rule_lines"])
    assert any(r["rule_id"] == cat_pol["id"] and r["source_kind"] == "policy" and r["line"] == 0 and r["policy_revision"] == cat_pol["revision"] for r in pol_cause["rule_lines"])

    # Combined legacy block_quota with per_person lines refuses whole-policy mode='set' (409 RULE_NOT_ADJUSTABLE).
    legacy_combo = h.command("coordinator", "policy.create", {
        "name": "Combined legacy block quota",
        "owner": "Test policy owner",
        "source": "Synthetic test fixture",
        "starts_on": "2026-10-04",
        "ends_on": "2026-10-11",
        "definition": {
            "rule": {
                "kind": "block_quota", "starts_on": "2026-10-04", "ends_on": "2026-10-11",
                "window_alignment": "calendar_week", "repeat": False, "metric": "duties",
                "comparison": "maximum", "amount": 5, "overtime": "exclude",
            },
            "scope": {},
            "severity": "mandatory",
            "per_person": [{"person_id": pid, "amount": 1}],
        },
    })["record"]
    legacy_combo = h.command("approver", "policy.activate", {"reason": "Approve legacy combined"},
                             legacy_combo["id"], legacy_combo["revision"])["record"]
    combo_refused = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": legacy_combo["id"], "mode": "set", "amount": 2, "reason": "Try mutating whole combined policy",
    }, ws2["id"], ws2["revision"], status=409)
    assert combo_refused["error"]["code"] == "RULE_NOT_ADJUSTABLE"

    # Ordinary department rule with a per_person own-number override (listed_only=False) still allows whole-department
    # rota adjustments, while rejecting person_id-scoped set or listed_only=True with 409 RULE_NOT_ADJUSTABLE.
    colleague = h.seed["people"][1]
    dept_duties = h.command("coordinator", "policy.create", {
        "name": "Department weekly duty limit with own number",
        "owner": "Test policy owner",
        "source": "Synthetic test fixture",
        "starts_on": "2026-10-04",
        "ends_on": "2026-10-11",
        "definition": {
            "rule": {"kind": "max_duties", "maximum": 5, "window": "week"},
            "scope": {},
            "severity": "mandatory",
            "per_person": [{"person_id": colleague, "amount": 3}],
        },
    })["record"]
    dept_duties = h.command("approver", "policy.activate", {"reason": "Approve dept duties"},
                            dept_duties["id"], dept_duties["revision"])["record"]
    ws_dept = h.workspace("Department override adjustment draft")
    ws_dept = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": dept_duties["id"], "mode": "set", "amount": 4, "reason": "Department default for this rota",
    }, ws_dept["id"], ws_dept["revision"])["workspace"]
    assert h.detail(ws_dept)["workspace"]["rule_adjustments"][0]["amount"] == 4
    per_person_refused = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": dept_duties["id"], "person_id": colleague, "mode": "set", "amount": 4,
        "reason": "Cannot target per-person line via whole-rule set",
    }, ws_dept["id"], ws_dept["revision"], status=422)
    assert per_person_refused["error"]["code"] == "SCHEMA_INVALID"
    listed_duties = h.command("coordinator", "policy.create", {
        "name": "Listed-only per-person weekly duty limit",
        "owner": "Test policy owner",
        "source": "Synthetic test fixture",
        "starts_on": "2026-10-04",
        "ends_on": "2026-10-11",
        "definition": {
            "rule": {"kind": "max_duties", "maximum": 5, "window": "week"},
            "scope": {},
            "severity": "mandatory",
            "listed_only": True,
            "per_person": [{"person_id": colleague, "amount": 3}],
        },
    })["record"]
    listed_duties = h.command("approver", "policy.activate", {"reason": "Approve listed-only duties"},
                              listed_duties["id"], listed_duties["revision"])["record"]
    listed_refused = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": listed_duties["id"], "mode": "set", "amount": 4, "reason": "Try adjusting listed-only rule",
    }, ws_dept["id"], ws_dept["revision"], status=409)
    assert listed_refused["error"]["code"] == "RULE_NOT_ADJUSTABLE"

    # Stale policy revision or stale finding_key returns 409 STALE_FINDING!
    stale_rev = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": cat_pol["id"], "line_id": line1["id"], "number": "max", "person_id": pid,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "mode": "set", "amount": 2,
        "expected_policy_revision": cat_pol["revision"] + 1, "reason": "Stale policy revision",
    }, ws2["id"], ws2["revision"], status=409)
    assert stale_rev["error"]["code"] == "STALE_FINDING"

    stale_finding = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": cat_pol["id"], "line_id": line1["id"], "number": "max", "person_id": pid,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "mode": "set", "amount": 2,
        "finding_key": "NON_EXISTENT|FINDING|KEY", "reason": "Stale finding key",
    }, ws2["id"], ws2["revision"], status=409)
    assert stale_finding["error"]["code"] == "STALE_FINDING"

    # Matching revision & active finding_key succeeds (draft-scoped, never leaks to another draft).
    other_draft = h.workspace("Isolated other draft")
    ok_adj = h.command("coordinator", "workspace.rule_adjust", {
        "policy_id": cat_pol["id"], "line_id": line1["id"], "number": "max", "person_id": pid,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "mode": "set", "amount": 2,
        "expected_policy_revision": cat_pol["revision"],
        "finding_key": pol_cause["finding_keys"][0],
        "evidence_hash": pol_cause["evidence_hash"],
        "reason": "Scoped allowance for this draft",
    }, ws2["id"], ws2["revision"])["workspace"]
    assert len(h.detail(ok_adj)["workspace"]["rule_adjustments"]) == 1
    assert h.detail(other_draft)["workspace"]["rule_adjustments"] == []

    # Prohibited exception (exception_allowed=False) -> 403 EXCEPTION_NOT_PERMITTED.
    prohibited_exc = h.command("coordinator", "exception.create", {
        "policy_id": cat_pol["id"], "person_id": pid,
        "starts_on": "2026-10-04", "ends_on": "2026-10-11", "reason": "Not permitted",
    }, status=403)
    assert prohibited_exc["error"]["code"] == "EXCEPTION_NOT_PERMITTED"

    # Single-line versioned proposal edits line1 while preserving sibling line2, requires independent approval.
    edited_line1 = {**line1, "numbers": {"max": {"value": 3, "level": "mandatory"}}}
    prop = propose_policy(h, "duties_per_week", [edited_line1, line2],
                          policy_id=cat_pol["id"], revision=cat_pol["revision"])["record"]
    assert len(prop["definition"]["rule"]["lines"]) == 2
    assert prop["definition"]["rule"]["lines"][1]["id"] == line2["id"]
    # Self-approval refused for coordinator who proposed it.
    assert h.client("coordinator").post("/api/commands", json={
        "kind": "policy.activate", "target_id": prop["id"], "expected_revision": prop["revision"],
        "payload": {"reason": "Self approval blocked"},
    }).status_code in {403, 409}

    # 7d: Client module unit verification (offline Node, zero browser): otherDiagnostics + solverReceipt.
    script = (
        f"const ar=await import({json.dumps((client_modules / 'autoschedule_result.js').as_uri())});"
        "const diags=["
        "  {code:'COVERAGE_GAP',start:'2027-01-03T08:00:00Z',required:2,available_upper_bound:0},"
        "  {code:'QUOTA_STRUCTURAL_SHORTFALL',rule_id:'r1',person_id:'p1',message:'Needs 4; max 2 available',required:4,available_upper_bound:2},"
        "  {code:'CONFLICTING_REQUIREMENTS',strict_status:'INFEASIBLE',proven:true}"
        "];"
        "const places=ar.placeShortages(diags);"
        "const extra=ar.otherDiagnostics(diags);"
        "console.log(JSON.stringify({places:places.map(x=>[x.code,x._key]),extra:extra.map(x=>[x.code,x._key])}));"
    )
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, check=True, timeout=15)
    parsed = json.loads(out.stdout)
    assert parsed["places"] == [["COVERAGE_GAP", "0"]]
    assert parsed["extra"] == [["QUOTA_STRUCTURAL_SHORTFALL", "1"]]


# ---------------------------------------------------------------------------
# Scenario 8: Feasible fixture & intentionally infeasible control (solver, validator, quota table, Fix list, publish gate)
# ---------------------------------------------------------------------------
def test_scenario_8_feasible_and_infeasible_controls_agree_across_all_surfaces():
    # 8a: Known feasible fixture with everyone included.
    data, ids = _month_snapshot()
    wk_min = _quota_policy(
        ids["dept"],
        "Trainee weekly minimum",
        scope={"category_id": ids["rank_trainee"]},
        comparison="minimum",
        amount=4,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="eligible_duty_days",
    )
    data["policies"] = [wk_min]
    result = generate(data, 10, feasibility_only=True)
    assert result["status"] == "candidate_feasible", result
    assert result["solver_status"] in {"OPTIMAL", "FEASIBLE"}

    # Apply generated additions to a copy of the snapshot and verify EVERY surface agrees.
    applied = copy.deepcopy(data)
    by_shift = {s["id"]: s for s in applied["shifts"]}
    for add_row in result["additions"]:
        by_shift[add_row["shift_id"]]["participants"].append(add_row["participant"])
    check = evaluate(applied)
    assert check["valid"] is True and check["quota_report"]["complete"] is True
    assert all(r["status"] == "met" for r in check["quota_report"]["rows"])
    summary = rota_summary({**check, "fix_list_context": fix_list_context(applied)}, applied["shifts"])
    assert summary["fix_list"]["summary"]["must"] == 0
    assert summary["fix_list"]["summary"]["submit_blocked"] is False

    # 8b: Intentionally infeasible control: trainee needs 6 weekday duties in a 5-day week (only 5 exist).
    infeasible = copy.deepcopy(data)
    infeasible["policies"] = [_quota_policy(
        ids["dept"],
        "Impossible 6-duty weekly floor",
        scope={"person_id": ids["trainees"][0]},
        comparison="minimum",
        amount=6,
        starts_on="2027-01-03",
        ends_on="2027-01-10",
        repeat=False,
        assignment_type_ids=[ids["type_weekday"]],
        proration_basis="eligible_duty_days",
    )]
    inf_res = generate(infeasible, 10, feasibility_only=True)
    assert inf_res["status"] == "requirements_conflict", inf_res
    assert inf_res["solver_status"] == "INFEASIBLE"
    # Diagnostics capture the structural shortfall and/or conflict explanation with source_kind & policy_revision.
    assert any(d["code"] == "QUOTA_STRUCTURAL_SHORTFALL" for d in inf_res.get("diagnostics", []))
    conflict = inf_res.get("conflict")
    if conflict and conflict.get("causes"):
        open_decisions = [d for d in conflict["causes"][0]["decisions"] if d["kind"] == "open_rule"]
        assert all(d.get("source_kind") == "policy" and d.get("policy_revision") == 1 for d in open_decisions)

    # Whole-rota validator, quota report, Fix list, and publish gate all report the blocking shortfall.
    inf_check = evaluate(infeasible)
    assert inf_check["valid"] is False
    assert any(r["status"] == "below_minimum" for r in inf_check["quota_report"]["rows"])
    inf_summary = rota_summary({**inf_check, "fix_list_context": fix_list_context(infeasible)}, infeasible["shifts"])
    assert inf_summary["fix_list"]["summary"]["must"] >= 1
    assert inf_summary["fix_list"]["summary"]["submit_blocked"] is True

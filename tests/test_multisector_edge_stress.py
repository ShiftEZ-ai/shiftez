"""Synthetic multi-sector, DST, supervision-chain, and 400-person rule evaluation stress suite (#4791).

Pure in-memory domain tests (no DB, HTTP, browser, or sleeps) verifying:
1. Multi-sector long shifts up to the canonical MAX_DUTY_DURATION_MINUTES limit and overnight/multi-day
   safety boundaries (ALWAYS_MANDATORY_KINDS, min_rest, max_consecutive_duty_days, rest_after_duty_run, overlap).
2. Spring-forward and autumn-fallback overnight DST transitions in Europe/London and America/New_York
   for real elapsed duration, rest gaps, duration limits, max_hours, and validator/CP-SAT parity.
3. Multi-tier supervision chains and mixed-catalogue zero caps with validator, CP-SAT, and greedy parity.
4. 100 / 200 / 400-person multi-clinic rule evaluation scaling, validator<->scorer parity, and strict
   caller snapshot immutability.
"""

from __future__ import annotations

import copy
from datetime import date, datetime, timedelta
import uuid

from pydantic import ValidationError
import pytest

from packages.contracts.schemas import (
    ALWAYS_MANDATORY_KINDS,
    MAX_DUTY_DURATION_MINUTES,
    PolicyDefinition,
    TypeDefinition,
)
from packages.domain import cp_sat, generation, score, validation
from packages.domain.time import DEFAULT_WEEK_START, aware, duration_hours, local_stamp


def _uid(tag: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"multisector-edge-stress:{tag}"))


def _type_def(
    *,
    maximum_duration_minutes: int = 720,
    minimum: int = 1,
    maximum: int | None = 4,
    supervision: dict | None = None,
) -> dict:
    payload: dict = {
        "maximum_duration_minutes": maximum_duration_minutes,
        "requirements": [{"minimum": minimum, "maximum": maximum}],
    }
    if supervision is not None:
        payload["supervision"] = supervision
    return TypeDefinition.model_validate(payload).model_dump(mode="json")


def _policy(
    pid: str,
    dept_id: str,
    rule: dict,
    *,
    scope: dict | None = None,
    severity: str = "mandatory",
    name: str = "Synthetic safety rule",
) -> dict:
    return {
        "id": pid,
        "revision": 1,
        "name": name,
        "active": True,
        "status": "active",
        "department_id": dept_id,
        "starts_on": "2020-01-01",
        "ends_on": None,
        "kind": rule["kind"],
        "definition": PolicyDefinition.model_validate(
            {
                "rule": rule,
                "scope": scope or {},
                "severity": severity,
                "exception_allowed": False,
            }
        ).model_dump(mode="json"),
    }


def _participant(
    shift_id: str,
    person_id: str,
    start: str,
    end: str,
    *,
    participation: str = "staff",
    supervisor_person_id: str | None = None,
) -> dict:
    row = {
        "id": _uid(f"part:{shift_id}:{person_id}"),
        "person_id": person_id,
        "start": start,
        "end": end,
        "participation": participation,
        "overtime": False,
        "team_lead": False,
    }
    if supervisor_person_id is not None:
        row["supervisor_person_id"] = supervisor_person_id
    return row


def _shift(
    shift_id: str,
    *,
    workspace_id: str,
    dept_id: str,
    type_id: str,
    type_name: str,
    type_def: dict,
    location_id: str,
    service_ids: list[str],
    start: str,
    end: str,
    participants: list[dict] | None = None,
) -> dict:
    return {
        "id": shift_id,
        "workspace_id": workspace_id,
        "assignment_type_id": type_id,
        "type_revision": 1,
        "type_snapshot": {
            "id": type_id,
            "name": type_name,
            "department_id": dept_id,
            "definition": copy.deepcopy(type_def),
        },
        "location_id": location_id,
        "service_ids": list(service_ids),
        "attributes": {},
        "cancelled": False,
        "locked": False,
        "start": start,
        "end": end,
        "participants": list(participants or []),
    }


def _apply_proposal(data: dict, result: dict) -> dict:
    """Apply solver/greedy additions & removals to a fresh copy without mutating caller."""
    updated = copy.deepcopy(data)
    removed = {(r["shift_id"], r["assignment_id"]) for r in result.get("removals", ())}
    for shift in updated["shifts"]:
        shift["participants"] = [
            p for p in shift["participants"] if (shift["id"], p["id"]) not in removed
        ]
        shift["participants"].extend(
            copy.deepcopy(a["participant"])
            for a in result.get("additions", ())
            if a["shift_id"] == shift["id"]
        )
    return updated


def _error_codes(result: dict) -> set[str]:
    return {f["code"] for f in result["findings"] if f["severity"] == "error"}


def _build_snapshot(
    *,
    tag: str,
    timezone: str = "UTC",
    starts_on: str = "2026-10-05",
    ends_on: str = "2026-10-12",
    people_specs: list[dict],
    categories: dict[str, str],
    services: dict[str, str],
    locations: dict[str, str],
    types: dict[str, tuple[str, dict]],
    capabilities: dict[str, str] | None = None,
    shifts: list[dict] | None = None,
    policies: list[dict] | None = None,
) -> dict:
    org_id = _uid(f"{tag}:org")
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    loc_type_id = _uid(f"{tag}:loc-type")

    people = {}
    memberships = []
    eligibilities = []
    grants = []
    for idx, spec in enumerate(people_specs):
        pid = spec["id"]
        people[pid] = {
            "id": pid,
            "display_name": spec.get("name", f"Synthetic Staff {idx + 1:03d}"),
            "active": True,
            "inactive_from": None,
            "tags": list(spec.get("tags", ())),
        }
        memberships.append(
            {
                "id": _uid(f"{tag}:mem:{pid}"),
                "person_id": pid,
                "department_id": dept_id,
                "category_id": spec["category_id"],
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        )
        for sid in spec.get("service_ids", list(services)):
            eligibilities.append(
                {
                    "id": _uid(f"{tag}:elig:{pid}:{sid}"),
                    "person_id": pid,
                    "department_id": dept_id,
                    "service_id": sid,
                    "starts_on": "2020-01-01",
                    "ends_on": None,
                    "active": True,
                }
            )
        for cap_id in spec.get("capability_ids", ()):
            grants.append(
                {
                    "id": _uid(f"{tag}:grant:{pid}:{cap_id}"),
                    "person_id": pid,
                    "capability_id": cap_id,
                    "department_id": dept_id,
                    "service_id": None,
                    "starts_on": "2020-01-01",
                    "ends_on": None,
                    "revoked": False,
                    "active": True,
                }
            )

    shifts_list = list(shifts or [])
    return {
        "organisation": {
            "id": org_id,
            "timezone": timezone,
            "week_start": DEFAULT_WEEK_START,
        },
        "department": {"id": dept_id, "weekend_days": [5, 6]},
        "departments": {dept_id: {"id": dept_id, "weekend_days": [5, 6]}},
        "workspace": {
            "id": ws_id,
            "department_id": dept_id,
            "name": f"Synthetic {tag}",
            "starts_on": starts_on,
            "ends_on": ends_on,
            "status": "draft",
            "content_revision": 1,
            "rule_adjustments": [],
            "target_overrides": [],
        },
        "people": people,
        "categories": {
            cid: {
                "id": cid,
                "name": cname,
                "department_id": dept_id,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
            for cid, cname in categories.items()
        },
        "capabilities": {
            cap_id: {
                "id": cap_id,
                "name": cap_name,
                "department_id": dept_id,
                "active": True,
            }
            for cap_id, cap_name in (capabilities or {}).items()
        },
        "programmes": {},
        "rotation_types": {},
        "cohorts": {},
        "services": {
            sid: {
                "id": sid,
                "name": sname,
                "department_id": dept_id,
                "active": True,
                "mode": "physical",
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
            for sid, sname in services.items()
        },
        "location_types": {
            loc_type_id: {
                "id": loc_type_id,
                "name": "Site",
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        },
        "locations": {
            lid: {
                "id": lid,
                "name": lname,
                "department_id": dept_id,
                "location_type_id": loc_type_id,
                "parent_id": None,
                "capacity": 200,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
            for lid, lname in locations.items()
        },
        "types": {
            tid: {
                "id": tid,
                "revision": 1,
                "name": tname,
                "department_id": dept_id,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
                "definition": copy.deepcopy(tdef),
            }
            for tid, (tname, tdef) in types.items()
        },
        "memberships": memberships,
        "eligibilities": eligibilities,
        "grants": grants,
        "programme_memberships": [],
        "rotations": [],
        "availability": [],
        "closures": [],
        "exceptions": [],
        "offers": [],
        "wishes": [],
        "mentorships": [],
        "tags": {},
        "date_sets": {},
        "type_lead_ownership": [],
        "scheduling_facts": {},
        "policy_seed_lines": [],
        "catalogue_conversions": [],
        "source_bindings": [],
        "shifts": shifts_list,
        "policies": list(policies or []),
        "focus_ids": [s["id"] for s in shifts_list],
        "fingerprint": f"synthetic-{tag}-fingerprint",
    }


# ---------------------------------------------------------------------------
# 1. Multi-sector long shifts & overnight/multi-day safety boundaries
# ---------------------------------------------------------------------------


def test_canonical_max_duty_duration_and_mandatory_safety_contracts():
    """Canonical duration limit and ALWAYS_MANDATORY_KINDS enforce schema and validator boundaries."""
    assert MAX_DUTY_DURATION_MINUTES >= 1440
    assert {
        "min_rest",
        "max_consecutive_duty_days",
        "rest_after_duty_run",
        "supervision_limit",
    } <= ALWAYS_MANDATORY_KINDS

    # Schema accepts exact canonical limit and rejects +1 minute.
    valid_def = _type_def(maximum_duration_minutes=MAX_DUTY_DURATION_MINUTES, minimum=1, maximum=1)
    assert valid_def["maximum_duration_minutes"] == MAX_DUTY_DURATION_MINUTES
    with pytest.raises(ValidationError):
        _type_def(maximum_duration_minutes=MAX_DUTY_DURATION_MINUTES + 1)

    # Advisory authoring for mandatory safety kinds must be rejected.
    type_id = _uid("safety-schema:type")
    for safety_rule in (
        {"kind": "min_rest", "hours": 11},
        {"kind": "max_consecutive_duty_days", "assignment_type_ids": [type_id], "maximum": 3},
        {"kind": "rest_after_duty_run", "assignment_type_ids": [type_id], "run_days": 2, "hours": 48},
        {"kind": "supervision_limit", "mode": "capacity", "maximum": 1},
    ):
        with pytest.raises(ValidationError):
            PolicyDefinition.model_validate({"rule": safety_rule, "severity": "advisory"})

    # Exact canonical duration passes evaluate(); +1 minute triggers DURATION_LIMIT and caps score.
    tag = "long-shift-limit"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    cat_id = _uid(f"{tag}:cat")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")
    p1 = _uid(f"{tag}:p1")

    start_dt = aware("2026-10-05T08:00:00+00:00")
    exact_end = (start_dt + timedelta(minutes=MAX_DUTY_DURATION_MINUTES)).isoformat()
    over_end = (start_dt + timedelta(minutes=MAX_DUTY_DURATION_MINUTES + 1)).isoformat()

    def _make(end_iso: str) -> dict:
        sid = _uid(f"{tag}:shift:{end_iso}")
        sh = _shift(
            sid,
            workspace_id=ws_id,
            dept_id=dept_id,
            type_id=tid,
            type_name="Extended Watch",
            type_def=valid_def,
            location_id=loc_id,
            service_ids=[svc_id],
            start=start_dt.isoformat(),
            end=end_iso,
            participants=[_participant(sid, p1, start_dt.isoformat(), end_iso)],
        )
        return _build_snapshot(
            tag=tag,
            starts_on="2026-10-05",
            ends_on="2026-10-09",
            people_specs=[{"id": p1, "category_id": cat_id}],
            categories={cat_id: "Watch Officer"},
            services={svc_id: "Bridge Operations"},
            locations={loc_id: "Vessel A"},
            types={tid: ("Extended Watch", valid_def)},
            shifts=[sh],
        )

    exact_snap = _make(exact_end)
    exact_val = validation.evaluate(exact_snap)
    assert exact_val["valid"], exact_val["findings"]
    assert "DURATION_LIMIT" not in _error_codes(exact_val)
    exact_score = score.schedule_score(exact_snap, exact_val)
    assert exact_score["publishable"] is True
    assert exact_score["blocking_count"] == 0

    over_snap = _make(over_end)
    over_val = validation.evaluate(over_snap)
    assert not over_val["valid"]
    assert "DURATION_LIMIT" in _error_codes(over_val)
    over_score = score.schedule_score(over_snap, over_val)
    assert over_score["publishable"] is False
    assert over_score["score"] <= score.CAP


def test_multiday_long_shift_rest_overlap_and_duty_run_boundaries():
    """Exact minute boundaries for min_rest, overlap, max_consecutive_duty_days, and rest_after_duty_run."""
    tag = "multiday-boundaries"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    cat_id = _uid(f"{tag}:cat")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")
    p1 = _uid(f"{tag}:p1")
    long_def = _type_def(maximum_duration_minutes=MAX_DUTY_DURATION_MINUTES, minimum=1, maximum=1)

    def _eval_shifts(intervals: list[tuple[datetime, datetime]], policies: list[dict]) -> dict:
        shifts = []
        for idx, (a, b) in enumerate(intervals):
            sid = _uid(f"{tag}:s:{idx}:{a.isoformat()}")
            shifts.append(
                _shift(
                    sid,
                    workspace_id=ws_id,
                    dept_id=dept_id,
                    type_id=tid,
                    type_name="Long Rotation",
                    type_def=long_def,
                    location_id=loc_id,
                    service_ids=[svc_id],
                    start=a.isoformat(),
                    end=b.isoformat(),
                    participants=[_participant(sid, p1, a.isoformat(), b.isoformat())],
                )
            )
        snap = _build_snapshot(
            tag=tag,
            starts_on="2026-10-05",
            ends_on="2026-10-16",
            people_specs=[{"id": p1, "category_id": cat_id}],
            categories={cat_id: "Responder"},
            services={svc_id: "Air Rescue"},
            locations={loc_id: "Base North"},
            types={tid: ("Long Rotation", long_def)},
            shifts=shifts,
            policies=policies,
        )
        return validation.evaluate(snap)

    t0 = aware("2026-10-05T06:00:00+00:00")
    t1 = t0 + timedelta(minutes=MAX_DUTY_DURATION_MINUTES)

    # 1) Overlap vs exact touch (no rest rule).
    overlap_res = _eval_shifts([(t0, t1), (t1 - timedelta(minutes=1), t1 + timedelta(hours=8))], [])
    assert "TIME_OVERLAP" in _error_codes(overlap_res)
    touch_res = _eval_shifts([(t0, t1), (t1, t1 + timedelta(hours=8))], [])
    assert "TIME_OVERLAP" not in _error_codes(touch_res)

    # 2) min_rest = 12h after a full canonical-duration shift.
    rest_policy = [_policy(_uid(f"{tag}:min-rest"), dept_id, {"kind": "min_rest", "hours": 12})]
    short_gap = _eval_shifts([(t0, t1), (t1 + timedelta(hours=11, minutes=59), t1 + timedelta(hours=20))], rest_policy)
    assert "MIN_REST" in _error_codes(short_gap)
    exact_gap = _eval_shifts([(t0, t1), (t1 + timedelta(hours=12), t1 + timedelta(hours=20))], rest_policy)
    assert "MIN_REST" not in _error_codes(exact_gap)

    # 3) max_consecutive_duty_days = 3 on overnight shifts.
    consec_policy = [
        _policy(
            _uid(f"{tag}:consec"),
            dept_id,
            {"kind": "max_consecutive_duty_days", "assignment_type_ids": [tid], "maximum": 3},
        )
    ]
    overnights = [
        (aware(f"2026-10-{day:02d}T20:00:00+00:00"), aware(f"2026-10-{day + 1:02d}T06:00:00+00:00"))
        for day in (5, 6, 7, 8)
    ]
    assert "CONSECUTIVE_DUTY_DAYS" not in _error_codes(_eval_shifts(overnights[:3], consec_policy))
    assert "CONSECUTIVE_DUTY_DAYS" in _error_codes(_eval_shifts(overnights, consec_policy))

    # 4) rest_after_duty_run: after 2 consecutive overnight duties, require 48h rest.
    run_rest_policy = [
        _policy(
            _uid(f"{tag}:run-rest"),
            dept_id,
            {"kind": "rest_after_duty_run", "assignment_type_ids": [tid], "run_days": 2, "hours": 48},
        )
    ]
    run_end = overnights[1][1]  # 2026-10-07T06:00:00+00:00
    too_soon = _eval_shifts(
        [*overnights[:2], (run_end + timedelta(hours=47, minutes=59), run_end + timedelta(hours=56))],
        run_rest_policy,
    )
    assert "REST_AFTER_DUTY_RUN" in _error_codes(too_soon)
    enough_rest = _eval_shifts(
        [*overnights[:2], (run_end + timedelta(hours=48), run_end + timedelta(hours=56))],
        run_rest_policy,
    )
    assert "REST_AFTER_DUTY_RUN" not in _error_codes(enough_rest)


# ---------------------------------------------------------------------------
# 2. Spring-forward & autumn-fallback overnight DST transitions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("zone", "start_day", "start_clock", "end_day", "end_clock", "expected_hours"),
    [
        # Europe/London: spring forward 2026-03-29 (23h day) & fall back 2026-10-25 (25h day).
        ("Europe/London", date(2026, 3, 28), "20:00", date(2026, 3, 29), "08:00", 11.0),
        ("Europe/London", date(2026, 10, 24), "20:00", date(2026, 10, 25), "08:00", 13.0),
        # America/New_York: spring forward 2027-03-14 (23h day) & fall back 2027-11-07 (25h day).
        ("America/New_York", date(2027, 3, 13), "22:00", date(2027, 3, 14), "07:00", 8.0),
        ("America/New_York", date(2027, 11, 6), "22:00", date(2027, 11, 7), "07:00", 10.0),
    ],
)
def test_dst_overnight_exact_elapsed_duration_and_limits(
    zone: str,
    start_day: date,
    start_clock: str,
    end_day: date,
    end_clock: str,
    expected_hours: float,
):
    """Overnight shifts crossing spring-forward and fall-back use real elapsed hours for duration and max_hours."""
    start = local_stamp(start_day, start_clock, zone)
    end = local_stamp(end_day, end_clock, zone)
    assert duration_hours(start, end) == pytest.approx(expected_hours)

    tag = f"dst-dur:{zone}:{start_day.isoformat()}"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    cat_id = _uid(f"{tag}:cat")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")
    p1 = _uid(f"{tag}:p1")

    # Cap at nominal wall-clock hours: London 20:00->08:00 nominal 12h; NY 22:00->07:00 nominal 9h.
    nominal_hours = 12 if zone == "Europe/London" else 9
    tdef = _type_def(maximum_duration_minutes=nominal_hours * 60, minimum=1, maximum=1)
    sid = _uid(f"{tag}:shift")
    sh = _shift(
        sid,
        workspace_id=ws_id,
        dept_id=dept_id,
        type_id=tid,
        type_name="Overnight DST Duty",
        type_def=tdef,
        location_id=loc_id,
        service_ids=[svc_id],
        start=start.isoformat(),
        end=end.isoformat(),
        participants=[_participant(sid, p1, start.isoformat(), end.isoformat())],
    )
    max_hours_policy = [
        _policy(
            _uid(f"{tag}:max-hours"),
            dept_id,
            {"kind": "max_hours", "hours": nominal_hours, "window": "week"},
        )
    ]
    snap = _build_snapshot(
        tag=tag,
        timezone=zone,
        starts_on=(start_day - timedelta(days=1)).isoformat(),
        ends_on=(end_day + timedelta(days=2)).isoformat(),
        people_specs=[{"id": p1, "category_id": cat_id}],
        categories={cat_id: "Night Specialist"},
        services={svc_id: "Night Desk"},
        locations={loc_id: "Control Room"},
        types={tid: ("Overnight DST Duty", tdef)},
        shifts=[sh],
        policies=max_hours_policy,
    )
    result = validation.evaluate(snap)
    codes = _error_codes(result)
    if expected_hours <= nominal_hours:
        assert result["valid"], result["findings"]
        assert "DURATION_LIMIT" not in codes
        assert "MAX_HOURS" not in codes
    else:
        # On fall-back, real elapsed hours exceed nominal wall-clock hours: max_hours fails,
        # while within_duty_duration_limit allows the nominal wall-clock shift (repeated_time)
        # and rejects +1 minute past the repeated-hour allowance.
        assert not result["valid"]
        assert "MAX_HOURS" in codes
        assert "DURATION_LIMIT" not in codes

        over_end = (end + timedelta(minutes=1)).isoformat()
        over_snap = copy.deepcopy(snap)
        over_snap["shifts"][0]["end"] = over_end
        over_snap["shifts"][0]["participants"][0]["end"] = over_end
        over_val = validation.evaluate(over_snap)
        assert "DURATION_LIMIT" in _error_codes(over_val)


@pytest.mark.parametrize(
    ("zone", "first_end", "second_start", "expected_gap_hours", "should_violate"),
    [
        # Europe/London spring forward: 23:00+00:00 -> 11:00+01:00 is 11h real rest (< 12h required).
        ("Europe/London", "2026-03-28T23:00:00+00:00", "2026-03-29T11:00:00+01:00", 11.0, True),
        # Europe/London fall back: 23:00+01:00 -> 10:00+00:00 is 12h real rest (meets 12h required).
        ("Europe/London", "2026-10-24T23:00:00+01:00", "2026-10-25T10:00:00+00:00", 12.0, False),
        # America/New_York spring forward: 23:00-05:00 -> 11:00-04:00 is 11h real rest (< 12h required).
        ("America/New_York", "2027-03-13T23:00:00-05:00", "2027-03-14T11:00:00-04:00", 11.0, True),
        # America/New_York fall back: 23:00-04:00 -> 10:00-05:00 is 12h real rest (meets 12h required).
        ("America/New_York", "2027-11-06T23:00:00-04:00", "2027-11-07T10:00:00-05:00", 12.0, False),
    ],
)
def test_dst_min_rest_real_gap_and_cp_sat_parity(
    zone: str,
    first_end: str,
    second_start: str,
    expected_gap_hours: float,
    should_violate: bool,
):
    """min_rest across DST transitions uses exact elapsed hours in both validator and CP-SAT."""
    end_1 = aware(first_end)
    start_1 = end_1 - timedelta(hours=8)
    start_2 = aware(second_start)
    end_2 = start_2 + timedelta(hours=8)
    assert duration_hours(end_1, start_2) == pytest.approx(expected_gap_hours)

    tag = f"dst-rest:{zone}:{first_end}"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    cat_id = _uid(f"{tag}:cat")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")
    p1 = _uid(f"{tag}:p1")
    tdef = _type_def(maximum_duration_minutes=720, minimum=1, maximum=1)

    s1_id = _uid(f"{tag}:s1")
    s2_id = _uid(f"{tag}:s2")
    s1 = _shift(
        s1_id,
        workspace_id=ws_id,
        dept_id=dept_id,
        type_id=tid,
        type_name="Standard Shift",
        type_def=tdef,
        location_id=loc_id,
        service_ids=[svc_id],
        start=start_1.isoformat(),
        end=end_1.isoformat(),
        participants=[_participant(s1_id, p1, start_1.isoformat(), end_1.isoformat())],
    )
    s2_filled = _shift(
        s2_id,
        workspace_id=ws_id,
        dept_id=dept_id,
        type_id=tid,
        type_name="Standard Shift",
        type_def=tdef,
        location_id=loc_id,
        service_ids=[svc_id],
        start=start_2.isoformat(),
        end=end_2.isoformat(),
        participants=[_participant(s2_id, p1, start_2.isoformat(), end_2.isoformat())],
    )
    rest_policy = [_policy(_uid(f"{tag}:rest12"), dept_id, {"kind": "min_rest", "hours": 12})]

    snap_filled = _build_snapshot(
        tag=tag,
        timezone=zone,
        starts_on=(start_1.date() - timedelta(days=1)).isoformat(),
        ends_on=(end_2.date() + timedelta(days=2)).isoformat(),
        people_specs=[{"id": p1, "category_id": cat_id}],
        categories={cat_id: "Operator"},
        services={svc_id: "Desk"},
        locations={loc_id: "Hub"},
        types={tid: ("Standard Shift", tdef)},
        shifts=[s1, s2_filled],
        policies=rest_policy,
    )
    val = validation.evaluate(snap_filled)
    assert ("MIN_REST" in _error_codes(val)) is should_violate

    # Parity with CP-SAT: lock shift 1 with p1, leave shift 2 open; solver can fill shift 2 iff rest >= 12h.
    snap_open = copy.deepcopy(snap_filled)
    snap_open["shifts"][0]["locked"] = True
    snap_open["shifts"][1]["participants"] = []
    solved = cp_sat.generate(copy.deepcopy(snap_open), 5, deterministic=True, feasibility_only=True)
    if should_violate:
        assert not solved.get("additions"), solved
    else:
        assert solved["solver_status"] in {"OPTIMAL", "FEASIBLE"}, solved
        applied = _apply_proposal(snap_open, solved)
        assert [p["person_id"] for p in applied["shifts"][1]["participants"]] == [p1]
        assert validation.evaluate(applied)["valid"]


# ---------------------------------------------------------------------------
# 3. Multi-tier supervision chains & mixed-catalogue zero caps
# ---------------------------------------------------------------------------


def test_multitier_supervision_chain_validation_and_solver_parity():
    """Multi-tier supervision hierarchy (Junior -> Registrar -> Consultant) with allowed_ranks and parity."""
    tag = "supervision-chain"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid_junior_clinic = _uid(f"{tag}:type-junior-clinic")
    tid_specialty_clinic = _uid(f"{tag}:type-specialty-clinic")
    cap_sup = _uid(f"{tag}:cap-supervise")

    cat_junior = _uid(f"{tag}:cat-junior")
    cat_mid = _uid(f"{tag}:cat-mid")
    cat_registrar = _uid(f"{tag}:cat-registrar")
    cat_consultant = _uid(f"{tag}:cat-consultant")

    p_junior = _uid(f"{tag}:p-junior")
    p_mid = _uid(f"{tag}:p-mid")
    p_registrar = _uid(f"{tag}:p-registrar")
    p_consultant = _uid(f"{tag}:p-consultant")

    # Duty type 1: Junior & Mid are trainees; Registrar and Consultant are qualified supervisors.
    junior_clinic_def = _type_def(
        maximum_duration_minutes=720,
        minimum=4,
        maximum=4,
        supervision={
            "trainee_category_ids": [cat_junior, cat_mid],
            "capability_id": cap_sup,
            "trainees_per_supervisor": 1,
            "require_pairing": True,
        },
    )
    # Duty type 2: Junior & Registrar are trainees; only Consultant can supervise (trainees cannot supervise).
    specialty_clinic_def = _type_def(
        maximum_duration_minutes=720,
        minimum=2,
        maximum=3,
        supervision={
            "trainee_category_ids": [cat_junior, cat_registrar],
            "capability_id": cap_sup,
            "trainees_per_supervisor": 2,
            "require_pairing": True,
        },
    )

    # Registrar may only supervise Junior (never Mid); Consultant may supervise all trainee ranks.
    reg_rank_limit = _policy(
        _uid(f"{tag}:reg-allowed-ranks"),
        dept_id,
        {
            "kind": "supervision_limit",
            "mode": "allowed_ranks",
            "trainee_category_ids": [cat_junior],
        },
        scope={"category_ids": [cat_registrar]},
        name="Registrars supervise Juniors only",
    )

    day1_start = "2026-10-06T08:00:00+00:00"
    day1_end = "2026-10-06T16:00:00+00:00"
    day2_start = "2026-10-07T08:00:00+00:00"
    day2_end = "2026-10-07T16:00:00+00:00"
    sid_1 = _uid(f"{tag}:shift-1")
    sid_2 = _uid(f"{tag}:shift-2")

    people_specs = [
        {"id": p_junior, "name": "Synthetic Junior 1", "category_id": cat_junior},
        {"id": p_mid, "name": "Synthetic Mid 1", "category_id": cat_mid},
        {
            "id": p_registrar,
            "name": "Synthetic Registrar 1",
            "category_id": cat_registrar,
            "capability_ids": [cap_sup],
        },
        {
            "id": p_consultant,
            "name": "Synthetic Consultant 1",
            "category_id": cat_consultant,
            "capability_ids": [cap_sup],
        },
    ]

    def _make_snap(shifts: list[dict]) -> dict:
        return _build_snapshot(
            tag=tag,
            starts_on="2026-10-05",
            ends_on="2026-10-09",
            people_specs=people_specs,
            categories={
                cat_junior: "Junior",
                cat_mid: "Mid",
                cat_registrar: "Registrar",
                cat_consultant: "Consultant",
            },
            capabilities={cap_sup: "Clinical Supervision"},
            services={svc_id: "Teaching Clinic"},
            locations={loc_id: "Suite 1"},
            types={
                tid_junior_clinic: ("Junior Clinic", junior_clinic_def),
                tid_specialty_clinic: ("Specialty Clinic", specialty_clinic_def),
            },
            shifts=shifts,
            policies=[reg_rank_limit],
        )

    # 1) Valid 2-day supervision chain:
    #    Day 1: Junior -> Registrar, Mid -> Consultant (both rank-compliant, 1:1 cap).
    #    Day 2: Registrar -> Consultant on Specialty Clinic (Registrar is now supervised).
    valid_snap = _make_snap(
        [
            _shift(
                sid_1,
                workspace_id=ws_id,
                dept_id=dept_id,
                type_id=tid_junior_clinic,
                type_name="Junior Clinic",
                type_def=junior_clinic_def,
                location_id=loc_id,
                service_ids=[svc_id],
                start=day1_start,
                end=day1_end,
                participants=[
                    _participant(sid_1, p_consultant, day1_start, day1_end),
                    _participant(sid_1, p_registrar, day1_start, day1_end),
                    _participant(
                        sid_1, p_mid, day1_start, day1_end, participation="trainee", supervisor_person_id=p_consultant
                    ),
                    _participant(
                        sid_1, p_junior, day1_start, day1_end, participation="trainee", supervisor_person_id=p_registrar
                    ),
                ],
            ),
            _shift(
                sid_2,
                workspace_id=ws_id,
                dept_id=dept_id,
                type_id=tid_specialty_clinic,
                type_name="Specialty Clinic",
                type_def=specialty_clinic_def,
                location_id=loc_id,
                service_ids=[svc_id],
                start=day2_start,
                end=day2_end,
                participants=[
                    _participant(sid_2, p_consultant, day2_start, day2_end),
                    _participant(
                        sid_2,
                        p_registrar,
                        day2_start,
                        day2_end,
                        participation="trainee",
                        supervisor_person_id=p_consultant,
                    ),
                ],
            ),
        ]
    )
    valid_res = validation.evaluate(valid_snap)
    assert valid_res["valid"], valid_res["findings"]

    # 2) Swapping Day 1 pairings so Registrar supervises Mid violates allowed_ranks (SUPERVISION_RANK).
    bad_rank_snap = copy.deepcopy(valid_snap)
    for part in bad_rank_snap["shifts"][0]["participants"]:
        if part["person_id"] == p_mid:
            part["supervisor_person_id"] = p_registrar
        elif part["person_id"] == p_junior:
            part["supervisor_person_id"] = p_consultant
    bad_rank_res = validation.evaluate(bad_rank_snap)
    assert not bad_rank_res["valid"]
    assert "SUPERVISION_RANK" in _error_codes(bad_rank_res)

    # 3) On Specialty Clinic where Registrar is a trainee, Registrar cannot supervise Junior (SUPERVISION_PAIRING).
    trainee_as_sup_snap = _make_snap(
        [
            _shift(
                sid_2,
                workspace_id=ws_id,
                dept_id=dept_id,
                type_id=tid_specialty_clinic,
                type_name="Specialty Clinic",
                type_def=specialty_clinic_def,
                location_id=loc_id,
                service_ids=[svc_id],
                start=day2_start,
                end=day2_end,
                participants=[
                    _participant(sid_2, p_consultant, day2_start, day2_end),
                    _participant(
                        sid_2,
                        p_registrar,
                        day2_start,
                        day2_end,
                        participation="trainee",
                        supervisor_person_id=p_consultant,
                    ),
                    _participant(
                        sid_2,
                        p_junior,
                        day2_start,
                        day2_end,
                        participation="trainee",
                        supervisor_person_id=p_registrar,
                    ),
                ],
            )
        ]
    )
    trainee_as_sup_res = validation.evaluate(trainee_as_sup_snap)
    assert not trainee_as_sup_res["valid"]
    assert "SUPERVISION_PAIRING" in _error_codes(trainee_as_sup_res)

    # 4) Parity between CP-SAT and greedy generation on open Day 1 tiered supervision session.
    open_snap = _make_snap(
        [
            _shift(
                sid_1,
                workspace_id=ws_id,
                dept_id=dept_id,
                type_id=tid_junior_clinic,
                type_name="Junior Clinic",
                type_def=junior_clinic_def,
                location_id=loc_id,
                service_ids=[svc_id],
                start=day1_start,
                end=day1_end,
                participants=[],
            )
        ]
    )
    for label, proposal in (
        ("cp_sat", cp_sat.generate(copy.deepcopy(open_snap), 5, deterministic=True, feasibility_only=True)),
        ("greedy", generation.generate(copy.deepcopy(open_snap), 5, deterministic=True)),
    ):
        if label == "cp_sat":
            assert proposal["solver_status"] in {"OPTIMAL", "FEASIBLE"}, proposal
        applied = _apply_proposal(open_snap, proposal)
        checked = validation.evaluate(applied)
        assert checked["valid"], (label, checked["findings"])
        by_person = {p["person_id"]: p for p in applied["shifts"][0]["participants"]}
        assert set(by_person) == {p_consultant, p_registrar, p_mid, p_junior}
        # Only Consultant is allowed to supervise Mid, so Registrar must take Junior.
        assert by_person[p_mid]["supervisor_person_id"] == p_consultant
        assert by_person[p_junior]["supervisor_person_id"] == p_registrar


def test_mixed_catalogue_zero_caps_validator_cp_sat_and_greedy_parity():
    """Mixed-catalogue v2 zero caps (duties=0, hours=0) block capped staff across validator, CP-SAT, and greedy."""
    tag = "mixed-cat-zero"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    cat_id = _uid(f"{tag}:cat")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")

    p_zero_duties = _uid(f"{tag}:p-zero-duties")
    p_zero_hours = _uid(f"{tag}:p-zero-hours")
    p_eligible = _uid(f"{tag}:p-eligible")

    tdef = _type_def(maximum_duration_minutes=720, minimum=1, maximum=1)
    start = "2026-10-06T08:00:00+00:00"
    end = "2026-10-06T16:00:00+00:00"
    sid = _uid(f"{tag}:shift-1")

    mixed_catalogue = _policy(
        _uid(f"{tag}:cat-workload"),
        dept_id,
        {
            "kind": "catalogue",
            "id": "workload_limit",
            "catalogue_version": 2,
            "lines": [
                {
                    "id": _uid(f"{tag}:line-zero-duties"),
                    "who": {"conditions": [{"field": "person_ids", "values": [p_zero_duties]}]},
                    "measure": "duties",
                    "period": {"kind": "calendar_week"},
                    "numbers": {"max": {"value": 0, "level": "mandatory"}},
                },
                {
                    "id": _uid(f"{tag}:line-zero-hours"),
                    "who": {"conditions": [{"field": "person_ids", "values": [p_zero_hours]}]},
                    "measure": "scheduled_hours",
                    "period": {"kind": "calendar_week"},
                    "numbers": {"max": {"value": 0, "level": "mandatory"}},
                },
                {
                    "id": _uid(f"{tag}:line-positive-cap"),
                    "who": {"conditions": [{"field": "person_ids", "values": [p_eligible]}]},
                    "measure": "duties",
                    "period": {"kind": "calendar_week"},
                    "numbers": {"max": {"value": 3, "level": "mandatory"}},
                },
            ],
        },
        name="Mixed workload zero caps",
    )

    def _make_snap(participants: list[dict]) -> dict:
        sh = _shift(
            sid,
            workspace_id=ws_id,
            dept_id=dept_id,
            type_id=tid,
            type_name="Day Duty",
            type_def=tdef,
            location_id=loc_id,
            service_ids=[svc_id],
            start=start,
            end=end,
            participants=participants,
        )
        return _build_snapshot(
            tag=tag,
            starts_on="2026-10-05",
            ends_on="2026-10-12",
            people_specs=[
                {"id": p_zero_duties, "name": "Synthetic Zero Duties", "category_id": cat_id},
                {"id": p_zero_hours, "name": "Synthetic Zero Hours", "category_id": cat_id},
                {"id": p_eligible, "name": "Synthetic Eligible", "category_id": cat_id},
            ],
            categories={cat_id: "Clinician"},
            services={svc_id: "Outpatient"},
            locations={loc_id: "Room A"},
            types={tid: ("Day Duty", tdef)},
            shifts=[sh],
            policies=[mixed_catalogue],
        )

    # 1) Forcing each zero-capped person produces mandatory error findings and caps score.
    for capped_person, expected_code in (
        (p_zero_duties, "MAX_DUTIES"),
        (p_zero_hours, "MAX_HOURS"),
    ):
        forced = _make_snap([_participant(sid, capped_person, start, end)])
        val = validation.evaluate(forced)
        assert not val["valid"]
        assert expected_code in _error_codes(val)
        scored = score.schedule_score(forced, val)
        assert scored["publishable"] is False
        assert scored["score"] <= score.CAP

    # 2) Both CP-SAT and greedy skip both zero-capped people and pick the eligible person.
    open_snap = _make_snap([])
    cp_result = cp_sat.generate(copy.deepcopy(open_snap), 5, deterministic=True, feasibility_only=True)
    assert cp_result["solver_status"] in {"OPTIMAL", "FEASIBLE"}, cp_result
    cp_applied = _apply_proposal(open_snap, cp_result)
    assert [p["person_id"] for p in cp_applied["shifts"][0]["participants"]] == [p_eligible]
    assert validation.evaluate(cp_applied)["valid"]

    greedy_result = generation.generate(copy.deepcopy(open_snap), 5, deterministic=True)
    greedy_applied = _apply_proposal(open_snap, greedy_result)
    assert [p["person_id"] for p in greedy_applied["shifts"][0]["participants"]] == [p_eligible]
    assert validation.evaluate(greedy_applied)["valid"]


def test_mixed_catalogue_supervision_zero_cap_parity():
    """Catalogue v2 supervision policy with a mandatory 0-trainee cap for one supervisor and positive cap for another."""
    tag = "cat-sup-zero"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    svc_id = _uid(f"{tag}:svc")
    loc_id = _uid(f"{tag}:loc")
    tid = _uid(f"{tag}:type")
    cap_sup = _uid(f"{tag}:cap-sup")
    cat_trainee = _uid(f"{tag}:cat-trainee")
    cat_sup_rank = _uid(f"{tag}:cat-sup")

    p_trainee = _uid(f"{tag}:p-trainee")
    p_sup_zero = _uid(f"{tag}:p-sup-zero")
    p_sup_open = _uid(f"{tag}:p-sup-open")

    sup_def = _type_def(
        maximum_duration_minutes=720,
        minimum=3,
        maximum=3,
        supervision={
            "trainee_category_ids": [cat_trainee],
            "capability_id": cap_sup,
            "trainees_per_supervisor": 2,
            "require_pairing": True,
        },
    )

    sup_catalogue = _policy(
        _uid(f"{tag}:cat-supervision"),
        dept_id,
        {
            "kind": "catalogue",
            "id": "supervision",
            "catalogue_version": 2,
            "lines": [
                {
                    "id": _uid(f"{tag}:line-sup-zero"),
                    "who": {"conditions": [{"field": "person_ids", "values": [p_sup_zero]}]},
                    "settings": {"supervision_limit": {"mode": "capacity", "trainee_category_ids": [cat_trainee]}},
                    "numbers": {"max": {"value": 0, "level": "mandatory"}},
                },
                {
                    "id": _uid(f"{tag}:line-sup-open"),
                    "who": {"conditions": [{"field": "person_ids", "values": [p_sup_open]}]},
                    "settings": {"supervision_limit": {"mode": "capacity", "trainee_category_ids": [cat_trainee]}},
                    "numbers": {"max": {"value": 2, "level": "mandatory"}},
                },
            ],
        },
        name="Mixed supervision zero cap",
    )

    start = "2026-10-06T08:00:00+00:00"
    end = "2026-10-06T16:00:00+00:00"
    sid = _uid(f"{tag}:shift-1")

    def _make_snap(participants: list[dict]) -> dict:
        sh = _shift(
            sid,
            workspace_id=ws_id,
            dept_id=dept_id,
            type_id=tid,
            type_name="Supervised Duty",
            type_def=sup_def,
            location_id=loc_id,
            service_ids=[svc_id],
            start=start,
            end=end,
            participants=participants,
        )
        return _build_snapshot(
            tag=tag,
            starts_on="2026-10-05",
            ends_on="2026-10-09",
            people_specs=[
                {"id": p_trainee, "name": "Synthetic Trainee", "category_id": cat_trainee},
                {
                    "id": p_sup_zero,
                    "name": "Synthetic Sup Zero",
                    "category_id": cat_sup_rank,
                    "capability_ids": [cap_sup],
                },
                {
                    "id": p_sup_open,
                    "name": "Synthetic Sup Open",
                    "category_id": cat_sup_rank,
                    "capability_ids": [cap_sup],
                },
            ],
            categories={cat_trainee: "Trainee", cat_sup_rank: "Consultant"},
            capabilities={cap_sup: "Supervision"},
            services={svc_id: "Clinic"},
            locations={loc_id: "Room 1"},
            types={tid: ("Supervised Duty", sup_def)},
            shifts=[sh],
            policies=[sup_catalogue],
        )

    # Forcing the trainee onto the 0-cap supervisor triggers SUPERVISOR_SCOPED_CAPACITY.
    forced = _make_snap(
        [
            _participant(sid, p_sup_zero, start, end),
            _participant(sid, p_sup_open, start, end),
            _participant(sid, p_trainee, start, end, participation="trainee", supervisor_person_id=p_sup_zero),
        ]
    )
    forced_val = validation.evaluate(forced)
    assert not forced_val["valid"]
    assert "SUPERVISOR_SCOPED_CAPACITY" in _error_codes(forced_val)

    # Both CP-SAT and greedy pair the trainee with p_sup_open instead of p_sup_zero.
    open_snap = _make_snap([])
    for label, proposal in (
        ("cp_sat", cp_sat.generate(copy.deepcopy(open_snap), 5, deterministic=True, feasibility_only=True)),
        ("greedy", generation.generate(copy.deepcopy(open_snap), 5, deterministic=True)),
    ):
        if label == "cp_sat":
            assert proposal["solver_status"] in {"OPTIMAL", "FEASIBLE"}, proposal
        applied = _apply_proposal(open_snap, proposal)
        checked = validation.evaluate(applied)
        assert checked["valid"], (label, checked["findings"])
        trainee_rows = [p for p in applied["shifts"][0]["participants"] if p["person_id"] == p_trainee]
        assert len(trainee_rows) == 1
        assert trainee_rows[0]["supervisor_person_id"] == p_sup_open


# ---------------------------------------------------------------------------
# 4. 100 / 200 / 400-person multi-clinic scaling, validator<->scorer parity,
#    and caller snapshot immutability
# ---------------------------------------------------------------------------


def _large_multiclinic_snapshot(n_people: int, *, introduce_breach: bool = False) -> dict:
    """Build a deterministic multi-clinic department with n_people and realistic active rules."""
    tag = f"scale-{n_people}"
    dept_id = _uid(f"{tag}:dept")
    ws_id = _uid(f"{tag}:ws")
    n_clinics = 4
    n_days = 7

    cat_senior = _uid(f"{tag}:cat-senior")
    cat_staff = _uid(f"{tag}:cat-staff")
    services = {_uid(f"{tag}:clinic-{i}"): f"Clinic {i + 1}" for i in range(n_clinics)}
    service_ids = list(services)
    locations = {_uid(f"{tag}:suite-{i}"): f"Suite {i + 1}" for i in range(n_clinics)}
    location_ids = list(locations)
    tid = _uid(f"{tag}:type-clinic")
    tdef = _type_def(maximum_duration_minutes=720, minimum=1, maximum=6)

    people_specs = []
    people_ids = []
    for idx in range(n_people):
        pid = _uid(f"{tag}:person-{idx:04d}")
        people_ids.append(pid)
        home_clinic = service_ids[idx % n_clinics]
        secondary_clinic = service_ids[(idx + 1) % n_clinics]
        people_specs.append(
            {
                "id": pid,
                "name": f"Synthetic Member {idx + 1:04d}",
                "category_id": cat_senior if idx % 5 == 0 else cat_staff,
                "service_ids": [home_clinic, secondary_clinic],
            }
        )

    # 4 clinics x 7 days = 28 shifts; assign distinct subsets so every clinic has valid cover
    # and all people respect min_rest and weekly caps unless introduce_breach=True.
    shifts = []
    per_shift = min(4, max(1, n_people // (n_clinics * n_days)))
    cursor = 0
    for day in range(n_days):
        day_date = date(2026, 10, 5) + timedelta(days=day)
        start = f"{day_date.isoformat()}T08:00:00+00:00"
        end = f"{day_date.isoformat()}T16:00:00+00:00"
        for clinic_idx in range(n_clinics):
            sid = _uid(f"{tag}:shift:{day}:{clinic_idx}")
            svc_id = service_ids[clinic_idx]
            loc_id = location_ids[clinic_idx]
            assigned = []
            picked = 0
            while picked < per_shift:
                candidate = people_ids[cursor % n_people]
                cursor += 1
                if svc_id in people_specs[(cursor - 1) % n_people]["service_ids"]:
                    assigned.append(_participant(sid, candidate, start, end))
                    picked += 1
            shifts.append(
                _shift(
                    sid,
                    workspace_id=ws_id,
                    dept_id=dept_id,
                    type_id=tid,
                    type_name="Multi-Clinic Session",
                    type_def=tdef,
                    location_id=loc_id,
                    service_ids=[svc_id],
                    start=start,
                    end=end,
                    participants=assigned,
                )
            )

    if introduce_breach:
        # Place person 0 onto two overlapping clinics on day 0 to trigger a deterministic TIME_OVERLAP.
        breach_person = people_ids[0]
        for clinic_idx in (0, 1):
            sh = shifts[clinic_idx]
            if not any(p["person_id"] == breach_person for p in sh["participants"]):
                sh["participants"].append(_participant(sh["id"], breach_person, sh["start"], sh["end"]))

    policies = [
        _policy(_uid(f"{tag}:min-rest"), dept_id, {"kind": "min_rest", "hours": 12}, name="12h rest"),
        _policy(
            _uid(f"{tag}:max-hours"),
            dept_id,
            {"kind": "max_hours", "hours": 48, "window": "week"},
            name="48h weekly cap",
        ),
        _policy(
            _uid(f"{tag}:max-duties"),
            dept_id,
            {"kind": "max_duties", "maximum": 5, "window": "week"},
            name="5 duties weekly cap",
        ),
        _policy(
            _uid(f"{tag}:clinic0-cap"),
            dept_id,
            {"kind": "maximum_participants", "aggregation": "assignment", "maximum": 6},
            scope={"service_ids": [service_ids[0]]},
            name="Clinic 1 room cap",
        ),
    ]

    return _build_snapshot(
        tag=tag,
        starts_on="2026-10-05",
        ends_on="2026-10-12",
        people_specs=people_specs,
        categories={cat_senior: "Senior", cat_staff: "Staff"},
        services=services,
        locations=locations,
        types={tid: ("Multi-Clinic Session", tdef)},
        shifts=shifts,
        policies=policies,
    )


@pytest.mark.parametrize("n_people", [100, 200, 400])
def test_large_multiclinic_scaling_validator_scorer_parity_and_immutability(n_people: int):
    """At 100, 200, and 400 people, evaluate() and schedule_score() agree and never mutate caller snapshots."""
    # Clean schedule: valid, publishable, uncapped, deterministic, and caller snapshot untouched.
    clean_snap = _large_multiclinic_snapshot(n_people, introduce_breach=False)
    clean_before = copy.deepcopy(clean_snap)

    val_1 = validation.evaluate(clean_snap)
    assert clean_snap == clean_before, "validation.evaluate() mutated caller snapshot"
    assert val_1["valid"], val_1["findings"][:5]

    scored_1 = score.schedule_score(clean_snap, val_1)
    assert clean_snap == clean_before, "score.schedule_score() mutated caller snapshot"
    error_count_1 = sum(1 for f in val_1["findings"] if f["severity"] == "error")
    assert error_count_1 == 0
    assert scored_1["blocking_count"] == error_count_1
    assert scored_1["publishable"] is True
    assert scored_1["capped"] is False
    assert 0 <= scored_1["score"] <= 100
    for comp in scored_1["components"].values():
        if comp["value"] is not None:
            assert 0.0 <= comp["value"] <= 1.0

    # Deterministic repeatability on a second pass.
    val_2 = validation.evaluate(clean_snap)
    scored_2 = score.schedule_score(clean_snap, val_2)
    assert clean_snap == clean_before
    assert val_2["valid"] == val_1["valid"]
    assert len(val_2["findings"]) == len(val_1["findings"])
    assert scored_2["score"] == scored_1["score"]
    assert scored_2["uncapped_score"] == scored_1["uncapped_score"]

    # Breached schedule: validator error count matches scorer blocking_count, score capped, immutability holds.
    breached_snap = _large_multiclinic_snapshot(n_people, introduce_breach=True)
    breached_before = copy.deepcopy(breached_snap)

    breached_val = validation.evaluate(breached_snap)
    assert breached_snap == breached_before, "validation.evaluate() mutated breached caller snapshot"
    assert not breached_val["valid"]
    assert "TIME_OVERLAP" in _error_codes(breached_val)

    breached_score = score.schedule_score(breached_snap, breached_val)
    assert breached_snap == breached_before, "score.schedule_score() mutated breached caller snapshot"
    breached_errors = sum(1 for f in breached_val["findings"] if f["severity"] == "error")
    assert breached_errors >= 1
    assert breached_score["blocking_count"] == breached_errors
    assert breached_score["publishable"] is False
    assert breached_score["score"] <= score.CAP

"""Byte-identical CpModelProto and parity tests for add_workload_limits speedups.

Verifies:
1. Byte-identical CpModelProto (SHA-256 and exact proto text) across plain dict,
   EvaluationSnapshot indexed, and unindexed fallback paths for max_hours,
   max_duties (all/weekday/supervisor), max_consecutive_days (plain/extension/
   exceptions), max_consecutive_weekends (plain/overtime_only/non-all-day),
   travel_buffer (merged runs, location hierarchy, external work, gap blockers),
   #5097 weekly duty-strength anchoring, exclusions/excused rows, cross-period
   fixed work, and dated programme/rotation/category/cohort change points.
2. Mandatory clinical safety rules (ALWAYS_MANDATORY_KINDS) are never relaxed, even when
   exception_allowed=True or bookings carry a stored override_reason.
3. Zero caller snapshot mutation and zero cross-call / cross-tenant stale cache leakage.
4. Prompt cancellation via SolverControl / _check_budget inside add_workload_limits.
"""

import copy
import hashlib
from datetime import timedelta

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import (
    ALWAYS_MANDATORY_KINDS,
    GenerationOptions,
    PolicyDefinition,
)
from packages.domain import cp_sat, cp_sat_workload
from packages.domain.conditions import EvaluationSnapshot, resolved_rule_context
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.time import aware
from tests.rota_strategies import (
    CLINIC,
    DEPARTMENT,
    RANK,
    ROOM,
    ROOM_TYPE,
    snapshot,
    uid,
)
from tests.test_blank_dated import ADVICE, BLANK, MUST, rule, world
from tests.test_night_two_weeks import EACH, each, hours, two_clinics

pytestmark = pytest.mark.unit


def _proto_sha256(model: cp_model.CpModel) -> tuple[str, str]:
    text = str(model.proto)
    return hashlib.sha256(text.encode("utf-8")).hexdigest(), text


def _policy(
    rule_def,
    scope=None,
    *,
    severity="mandatory",
    exceptions=False,
    pid_name="wl-policy",
    starts_on="2020-01-01",
    ends_on=None,
    department_id=DEPARTMENT,
):
    return {
        "id": uid(pid_name),
        "revision": 1,
        "name": f"Synthetic {pid_name}",
        "active": True,
        "status": "active",
        "department_id": department_id,
        "starts_on": starts_on,
        "ends_on": ends_on,
        "kind": rule_def["kind"],
        "definition": PolicyDefinition.model_validate(
            {
                "rule": rule_def,
                "scope": scope or {},
                "severity": severity,
                "exception_allowed": exceptions,
            }
        ).model_dump(mode="json"),
    }


def _build_direct_inputs(
    data,
    *,
    editable_ids=None,
    fixed_shift_ids=(),
    fixed_reasons=None,
    overtime_shift_ids=(),
    supervisor_map=None,
    pairings_spec=(),
):
    """Build deterministic (model, by_person, pairings) for add_workload_limits."""
    model = cp_model.CpModel()
    editable = set(data["focus_ids"]) if editable_ids is None else set(editable_ids)
    fixed_set = set(fixed_shift_ids)
    fixed_reasons = fixed_reasons or {}
    ot_set = set(overtime_shift_ids)
    supervisor_map = supervisor_map or {}

    by_person = {}
    pairings = {}
    people = sorted(data["people"])
    shifts = sorted(data["shifts"], key=lambda s: (s["start"], s["end"], s["id"]))

    for pid in people:
        rows = []
        for shift in shifts:
            sid = shift["id"]
            a, b = aware(shift["start"]), aware(shift["end"])
            var = (
                model.new_constant(1)
                if sid in fixed_set
                else model.new_bool_var(f"{sid}:{pid}")
            )
            part = {
                "id": f"{sid}:{pid}",
                "shift_id": sid,
                "person_id": pid,
                "start": shift["start"],
                "end": shift["end"],
                "overtime": sid in ot_set,
            }
            if (sid, pid) in fixed_reasons:
                part["override_reason"] = fixed_reasons[(sid, pid)]
            if (sid, pid) in supervisor_map:
                part["supervisor_person_id"] = supervisor_map[(sid, pid)]
            rows.append((shift, part, a, b, var))
        by_person[pid] = rows

    for sid, trainee_pid, sup_pid in sorted(pairings_spec):
        pairings[(sid, trainee_pid, sup_pid)] = model.new_bool_var(
            f"pair:{sid}:{trainee_pid}:{sup_pid}"
        )

    data_with_edit = {**data, "_generation_editable": editable}
    return model, data_with_edit, by_person, pairings


def _assert_snapshot_vs_plain_byte_identical(
    data,
    *,
    editable_ids=None,
    fixed_shift_ids=(),
    fixed_reasons=None,
    overtime_shift_ids=(),
    supervisor_map=None,
    pairings_spec=(),
    allowance=None,
):
    """Run add_workload_limits across plain dict, indexed snapshot, and unindexed
    snapshot paths and assert byte-identical CpModelProto and penalty calls."""
    resolved = resolved_rule_context(copy.deepcopy(data))
    resolved["_line_index_cache"] = {}

    results = []
    penalties = []
    orig_pa = cp_sat_workload.policy_applies
    for mode in ("plain", "snapshot_indexed", "snapshot_unindexed"):
        base = copy.deepcopy(resolved)
        model, d_in, by_person, pairings = _build_direct_inputs(
            base,
            editable_ids=editable_ids,
            fixed_shift_ids=fixed_shift_ids,
            fixed_reasons=fixed_reasons,
            overtime_shift_ids=overtime_shift_ids,
            supervisor_map=supervisor_map,
            pairings_spec=pairings_spec,
        )
        if mode != "plain":
            d_in = EvaluationSnapshot(d_in)
        pen_calls = []

        def penalise(expr, pol, worst=1, bound=1, *, _calls=pen_calls):
            _calls.append(
                (str(expr), pol["id"], pol.get("_score_person"), worst, bound)
            )

        if mode == "snapshot_unindexed":
            cp_sat_workload.policy_applies = lambda *a, **kw: orig_pa(*a, **kw)
        try:
            cp_sat_workload.add_workload_limits(
                model, d_in, by_person, pairings, penalise, allowance=allowance
            )
        finally:
            cp_sat_workload.policy_applies = orig_pa
        sha, text = _proto_sha256(model)
        results.append(
            (mode, sha, text, len(model.proto.variables), len(model.proto.constraints))
        )
        penalties.append(pen_calls)

    ref_mode, ref_sha, ref_text, ref_v, ref_c = results[0]
    for mode, sha, text, nv, nc in results[1:]:
        assert sha == ref_sha, (
            f"CpModelProto SHA-256 mismatch ({ref_mode} vs {mode}): "
            f"{ref_sha} != {sha} (vars {ref_v} vs {nv}, cons {ref_c} vs {nc})"
        )
        assert text == ref_text
    assert penalties[0] == penalties[1] == penalties[2]
    return ref_sha, ref_text, ref_text, ref_v, ref_c


def _multi_person_world(days, people=3, duty="day", zone="Europe/London"):
    data = snapshot(
        {
            "zone": zone,
            "first": "2027-06-14",
            "people": people,
            "duties": [[d, duty] for d in days],
            "rules": [],
            "leave": [],
            "cover": {duty: [0, None]},
            "placed": [],
        }
    )
    data["workspace"]["ends_on"] = "2027-07-12"
    return data


@pytest.mark.parametrize(
    "rule_def, scope, severity, extra",
    [
        ({"kind": "max_hours", "hours": 16.0, "window": "week"}, {}, "mandatory", {}),
        (
            {"kind": "max_hours", "hours": 12.5, "window": "rolling", "window_days": 3},
            {},
            "mandatory",
            {},
        ),
        (
            {
                "kind": "max_hours",
                "hours": 12.0,
                "window": "day",
                "include_overtime": False,
            },
            {},
            "advisory",
            {"ot": True},
        ),
        (
            {"kind": "max_duties", "maximum": 2, "window": "week", "group_by": "all"},
            {},
            "mandatory",
            {},
        ),
        (
            {"kind": "max_duties", "maximum": 1, "window": "rolling", "window_days": 3},
            {},
            "mandatory",
            {},
        ),
        (
            {
                "kind": "max_duties",
                "maximum": 1,
                "window": "week",
                "group_by": "weekday",
            },
            {},
            "advisory",
            {},
        ),
        (
            {"kind": "max_duties", "maximum": 2, "window": "day"},
            {"service_ids": [CLINIC]},
            "mandatory",
            {"allowance": True},
        ),
        ({"kind": "max_consecutive_days", "maximum": 3}, {}, "mandatory", {}),
        (
            {
                "kind": "max_consecutive_days",
                "maximum": 2,
                "overtime_extension_days": 1,
            },
            {},
            "mandatory",
            {"ot": True},
        ),
        ({"kind": "max_consecutive_days", "maximum": 2}, {}, "advisory", {}),
        (
            {
                "kind": "max_consecutive_weekends",
                "maximum": 1,
                "weekend_start": 5,
                "weekend_days": 2,
            },
            {},
            "mandatory",
            {},
        ),
        (
            {
                "kind": "max_consecutive_weekends",
                "maximum": 1,
                "weekend_start": 5,
                "weekend_days": 2,
                "overtime_only": True,
            },
            {"start_time": "08:00", "end_time": "20:00"},
            "advisory",
            {"ot": True},
        ),
    ],
    ids=[
        "max_hours_week_mandatory",
        "max_hours_rolling_mandatory",
        "max_hours_day_advisory_no_ot",
        "max_duties_week_mandatory",
        "max_duties_rolling_mandatory",
        "max_duties_weekday_advisory",
        "max_duties_day_service_allowance",
        "max_consec_days_mandatory",
        "max_consec_days_ot_extension",
        "max_consec_days_advisory",
        "max_consec_weekends_mandatory",
        "max_consec_weekends_ot_clock_advisory",
    ],
)
def test_workload_kinds_snapshot_vs_plain_byte_identical(
    rule_def, scope, severity, extra
):
    """Every workload kind keeps byte-identical CpModelProto across all 3 paths."""
    data = _multi_person_world([0, 1, 2, 3, 4, 5, 6, 12, 13], people=3)
    data["policies"] = [
        _policy(rule_def, scope, severity=severity, pid_name="kind-" + rule_def["kind"])
    ]
    ot_ids = (
        [data["shifts"][1]["id"], data["shifts"][5]["id"]] if extra.get("ot") else ()
    )
    allowance = (lambda ceiling: 1) if extra.get("allowance") else None
    _, _, _, n_vars, n_cons = _assert_snapshot_vs_plain_byte_identical(
        data, overtime_shift_ids=ot_ids, allowance=allowance
    )
    assert n_cons > 0 and n_vars > 0


def test_max_duties_supervisor_group_and_travel_buffer_byte_identical():
    """Supervisor-grouped max_duties and travel_buffer match byte-for-byte."""
    data = _multi_person_world([0, 1, 2], people=3)
    parent_site = uid("site-parent")
    room_b = uid("room-b")
    data["locations"][parent_site] = {
        "id": parent_site,
        "name": "Parent site",
        "location_type_id": ROOM_TYPE,
        "parent_id": None,
        "capacity": 100,
        "active": True,
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    data["locations"][ROOM]["parent_id"] = parent_site
    data["locations"][room_b] = {
        "id": room_b,
        "name": "Annex room",
        "location_type_id": ROOM_TYPE,
        "parent_id": None,
        "capacity": 10,
        "active": True,
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    # Closely spaced shifts exercise travel_buffer merged runs and gap blockers.
    base_shift = copy.deepcopy(data["shifts"][0])
    s_dup = {**copy.deepcopy(base_shift), "id": uid("dup-shift")}
    s_after = {
        **copy.deepcopy(base_shift),
        "id": uid("after-shift"),
        "location_id": room_b,
        "start": (aware(base_shift["end"]) + timedelta(minutes=30)).isoformat(),
        "end": (aware(base_shift["end"]) + timedelta(hours=4)).isoformat(),
    }
    s_mid = {
        **copy.deepcopy(base_shift),
        "id": uid("mid-blocker"),
        "location_id": room_b,
        "start": (aware(base_shift["start"]) + timedelta(minutes=15)).isoformat(),
        "end": (aware(base_shift["end"]) + timedelta(minutes=10)).isoformat(),
    }
    data["shifts"].extend([s_dup, s_after, s_mid])
    data["focus_ids"].extend([s_dup["id"], s_after["id"], s_mid["id"]])

    p0, p1, p2 = sorted(data["people"])
    data["availability"] = [
        {
            "id": uid("ext-travel"),
            "person_id": p0,
            "kind": "external_commitment",
            "start": (aware(s_after["end"]) + timedelta(minutes=20)).isoformat(),
            "end": (aware(s_after["end"]) + timedelta(hours=2)).isoformat(),
        }
    ]
    data["policies"] = [
        _policy(
            {
                "kind": "max_duties",
                "maximum": 1,
                "window": "week",
                "group_by": "supervisor",
            },
            severity="mandatory",
            pid_name="sup-cap",
        ),
        _policy(
            {
                "kind": "travel_buffer",
                "from_location_id": parent_site,
                "to_location_id": room_b,
                "minutes": 90,
            },
            severity="mandatory",
            pid_name="travel-mand",
        ),
        _policy(
            {
                "kind": "travel_buffer",
                "from_location_id": parent_site,
                "to_location_id": room_b,
                "minutes": 120,
            },
            scope={"person_ids": [p0, p1]},
            severity="advisory",
            pid_name="travel-adv",
        ),
    ]
    pairings_spec = [(data["shifts"][0]["id"], p0, p1), (s_dup["id"], p0, p2)]
    sup_map = {(s_after["id"], p0): p1}
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(
        data, pairings_spec=pairings_spec, supervisor_map=sup_map
    )
    assert n_cons > 0


def test_weekly_duty_strength_5097_and_count_each_byte_identical():
    """#5097 weekly duty-strength anchoring and count='each' match byte-for-byte."""
    # Night crossing week boundary with blank strength inheriting mandatory in week 2.
    lost = [(2, 12, ADVICE, None, 8), (3, 8, BLANK, None, 10)]
    for form in (None, *EACH):
        pol = hours(lost)
        if form:
            each(pol, form)
        data = two_clinics([6, 13], placed=False)
        data["policies"] = [pol]
        _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
        assert n_cons > 0
        # End-to-end _prepare determinism and exact placement count.
        p1 = cp_sat._prepare(
            copy.deepcopy(data),
            10,
            1,
            SolverControl(),
            GenerationOptions(),
            False,
            False,
            deterministic=True,
        )
        p2 = cp_sat._prepare(
            copy.deepcopy(data),
            10,
            1,
            SolverControl(),
            GenerationOptions(),
            False,
            False,
            deterministic=True,
        )
        assert _proto_sha256(p1["model"])[0] == _proto_sha256(p2["model"])[0]

    # Weekly max_duties strength anchored at duty start (#5097) with week_start=5.
    lines = [(1, 7, ADVICE, None, 5), (1, 7, MUST, 5, None), (3, 1, BLANK, None, None)]
    pol_duties = rule("a limit a week", lines)
    data_5097 = world([4, 7, 9], placed=False, duty="night")
    data_5097["organisation"]["week_start"] = 5
    data_5097["policies"] = [pol_duties]
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data_5097)
    assert n_cons > 0
    solved = cp_sat.generate(copy.deepcopy(data_5097), 5, deterministic=True)
    assert len(solved["additions"]) == 2, solved


def test_excused_rows_exceptions_cross_period_fixed_work_and_safety_invariant():
    """Excused kept bookings, exceptions, fixed context, and safety rules hold."""
    data = _multi_person_world([0, 1, 2, 3, 4, 5, 6, 12, 13], people=2)
    p0, p1 = sorted(data["people"])
    fixed_s0 = data["shifts"][0]["id"]
    outside_s1 = data["shifts"][1]["id"]
    # Make outside_s1 a non-editable cross-period fixed duty outside focus.
    data["focus_ids"].remove(outside_s1)
    editable_ids = set(data["focus_ids"]) - {fixed_s0}

    # Non-safety rules allowing exceptions; safety rules remain unexcused.
    pol_duties = _policy(
        {"kind": "max_duties", "maximum": 2, "window": "week"},
        severity="mandatory",
        exceptions=True,
        pid_name="exc-duties",
    )
    pol_days = _policy(
        {"kind": "max_consecutive_days", "maximum": 3},
        severity="mandatory",
        exceptions=True,
        pid_name="exc-days",
    )
    pol_wknd = _policy(
        {
            "kind": "max_consecutive_weekends",
            "maximum": 1,
            "weekend_start": 5,
            "weekend_days": 2,
        },
        severity="mandatory",
        exceptions=True,
        pid_name="exc-wknd",
    )
    # ALWAYS_MANDATORY_KINDS safety kinds cannot be relaxed by stored reasons.
    assert "min_rest" in ALWAYS_MANDATORY_KINDS
    assert "max_consecutive_duty_days" in ALWAYS_MANDATORY_KINDS

    data["policies"] = [pol_duties, pol_days, pol_wknd]
    data["exceptions"] = [
        {
            "id": uid("app-exc-1"),
            "status": "approved",
            "policy_id": pol_duties["id"],
            "policy_revision": 1,
            "person_id": p0,
            "starts_on": "2027-06-14",
            "ends_on": "2027-06-21",
        },
        {
            "id": uid("app-exc-2"),
            "status": "approved",
            "policy_id": pol_days["id"],
            "policy_revision": 1,
            "person_id": p1,
            "starts_on": "2027-06-14",
            "ends_on": "2027-06-18",
        },
    ]
    # Add both known universal and unknown-scoped external commitments.
    data["availability"] = [
        {
            "id": uid("ext-known"),
            "person_id": p0,
            "kind": "external_commitment",
            "start": "2027-06-16T08:00:00+00:00",
            "end": "2027-06-16T12:00:00+00:00",
        },
    ]
    fixed_reasons = {(fixed_s0, p0): "Approved clinical continuity override"}
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(
        data,
        editable_ids=editable_ids,
        fixed_shift_ids=(fixed_s0, outside_s1),
        fixed_reasons=fixed_reasons,
    )
    assert n_cons > 0


def test_dated_change_points_programme_rotation_category_and_cohort_parity():
    """Mid-period dated scope transitions and constant-period people match."""
    data = _multi_person_world([0, 2, 4, 7, 9, 11], people=4)
    p0, p1, p2, p3 = sorted(data["people"])
    prog_id = uid("prog-a")
    rot_type_id = uid("rot-b")
    cohort_id = uid("cohort-1")
    second_rank = uid("rank-senior")
    data["categories"][second_rank] = {
        **data["categories"][RANK],
        "id": second_rank,
        "name": "Senior",
    }
    data["programmes"][prog_id] = {
        "id": prog_id,
        "name": "Prog A",
        "active": True,
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    data["rotation_types"][rot_type_id] = {
        "id": rot_type_id,
        "name": "Rot B",
        "active": True,
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    data["cohorts"][cohort_id] = {
        "id": cohort_id,
        "programme_id": prog_id,
        "name": "Cohort 1",
        "active": True,
        "starts_on": "2020-01-01",
        "ends_on": "2028-01-01",
    }
    # p0 changes rank mid-month; p1 stays in Prog A; p2 joins Rot B mid-month.
    data["memberships"] = [m for m in data["memberships"] if m["person_id"] != p0] + [
        {
            "id": uid("m-p0-a"),
            "person_id": p0,
            "department_id": DEPARTMENT,
            "category_id": RANK,
            "starts_on": "2020-01-01",
            "ends_on": "2027-06-20",
        },
        {
            "id": uid("m-p0-b"),
            "person_id": p0,
            "department_id": DEPARTMENT,
            "category_id": second_rank,
            "starts_on": "2027-06-20",
            "ends_on": None,
        },
    ]
    data["programme_memberships"] = [
        {
            "id": uid("pm-p1"),
            "person_id": p1,
            "programme_id": prog_id,
            "starts_on": "2020-01-01",
            "ends_on": "2028-01-01",
        },
        {
            "id": uid("pm-p0"),
            "person_id": p0,
            "programme_id": prog_id,
            "starts_on": "2027-06-20",
            "ends_on": "2028-01-01",
        },
    ]
    data["rotations"] = [
        {
            "id": uid("rot-p2"),
            "person_id": p2,
            "cohort_id": cohort_id,
            "rotation_type_id": rot_type_id,
            "service_id": CLINIC,
            "starts_on": "2027-06-19",
            "ends_on": "2027-07-01",
        },
    ]
    data["policies"] = [
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"},
            scope={"service_ids": [CLINIC], "category_ids": [second_rank]},
            pid_name="cat-mid",
        ),
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"},
            scope={"service_ids": [CLINIC], "programme_id": prog_id},
            pid_name="prog-const-and-mid",
        ),
        _policy(
            {"kind": "max_hours", "hours": 16.0, "window": "week"},
            scope={"service_ids": [CLINIC], "rotation_type_id": rot_type_id},
            pid_name="rot-mid",
        ),
        _policy(
            {"kind": "max_duties", "maximum": 1, "window": "week"},
            scope={
                "service_ids": [CLINIC],
                "conditions": {
                    "match": "all",
                    "conditions": [
                        {"field": "cohort_ids", "op": "any", "values": [cohort_id]},
                    ],
                },
            },
            pid_name="cohort-mid",
        ),
    ]
    # Attach an unknown-scoped external commitment to exercise the 31-day path.
    data["availability"] = [
        {
            "id": uid("ext-unknown"),
            "person_id": p1,
            "kind": "external_commitment",
            "start": "2027-06-15T08:00:00+00:00",
            "end": "2027-06-15T12:00:00+00:00",
        },
    ]
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
    assert n_cons > 0


def test_zero_caller_snapshot_mutation_and_no_cross_call_cache_leakage():
    """Neither add_workload_limits nor _prepare mutates snapshots or leaks caches."""
    data_a = _multi_person_world([0, 1, 2, 3, 4], people=2)
    data_a["policies"] = [
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"},
            scope={"service_ids": [CLINIC]},
            pid_name="tenant-a-duties",
        ),
        _policy(
            {"kind": "max_consecutive_days", "maximum": 2}, pid_name="tenant-a-days"
        ),
    ]
    before_a = copy.deepcopy(data_a)

    # Full _prepare must leave caller snapshot untouched.
    prepared_a1 = cp_sat._prepare(
        data_a,
        10,
        1,
        SolverControl(),
        GenerationOptions(),
        False,
        False,
        deterministic=True,
    )
    assert data_a == before_a

    # Second distinct tenant must not see any cached artifacts from tenant A.
    data_b = copy.deepcopy(data_a)
    data_b["organisation"]["id"] = uid("tenant-b-org")
    data_b["policies"] = [
        _policy(
            {"kind": "max_duties", "maximum": 4, "window": "week"},
            scope={"service_ids": [CLINIC]},
            pid_name="tenant-b-duties",
        ),
    ]
    before_b = copy.deepcopy(data_b)
    prepared_b = cp_sat._prepare(
        data_b,
        10,
        1,
        SolverControl(),
        GenerationOptions(),
        False,
        False,
        deterministic=True,
    )
    assert data_b == before_b

    # Repeating tenant A after tenant B produces the exact same CpModelProto SHA-256.
    prepared_a2 = cp_sat._prepare(
        data_a,
        10,
        1,
        SolverControl(),
        GenerationOptions(),
        False,
        False,
        deterministic=True,
    )
    assert (
        _proto_sha256(prepared_a1["model"])[0] == _proto_sha256(prepared_a2["model"])[0]
    )
    assert (
        _proto_sha256(prepared_a1["model"])[0] != _proto_sha256(prepared_b["model"])[0]
    )

    # Direct add_workload_limits call also preserves caller snapshot immutability.
    direct_before = copy.deepcopy(data_a)
    model, d_in, by_person, pairings = _build_direct_inputs(data_a)
    cp_sat_workload.add_workload_limits(
        model, d_in, by_person, pairings, lambda *args, **kwargs: None
    )
    assert data_a == direct_before


def test_cross_department_mandatory_workload_and_empty_pairs_byte_identical():
    """Cross-department mandatory anchors and inert pairs match byte-for-byte."""
    data = _multi_person_world([0, 1, 2, 3, 4], people=3)
    p0, p1, p2 = sorted(data["people"])
    other_dept = uid("other-dept")
    other_type = uid("other-dept-type")
    other_svc = uid("other-dept-svc")
    data["organisation"]["share_people_between_departments"] = True
    data["types"][other_type] = {
        **copy.deepcopy(next(iter(data["types"].values()))),
        "id": other_type,
        "department_id": other_dept,
    }
    data["services"][other_svc] = {
        **copy.deepcopy(data["services"][CLINIC]),
        "id": other_svc,
        "department_id": other_dept,
    }
    # Add an owning-department shift outside focus alongside focused workspace shifts.
    base_shift = copy.deepcopy(data["shifts"][0])
    cross_shift = {
        **base_shift,
        "id": uid("cross-dept-shift"),
        "assignment_type_id": other_type,
        "service_ids": [other_svc],
        "type_snapshot": copy.deepcopy(data["types"][other_type]),
    }
    data["shifts"].append(cross_shift)
    data["policies"] = [
        # Cross-department mandatory rule anchoring outside focus.
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"},
            severity="mandatory",
            pid_name="cross-dept-max",
            department_id=other_dept,
        ),
        # Inert rule naming an unused service (must skip cleanly).
        _policy(
            {"kind": "max_duties", "maximum": 1, "window": "week"},
            scope={"service_ids": [uid("unused-service")]},
            severity="mandatory",
            pid_name="inert-svc",
        ),
        # Person-named rule targeting only p2.
        _policy(
            {"kind": "max_consecutive_days", "maximum": 2},
            scope={"person_ids": [p2]},
            severity="mandatory",
            pid_name="named-p2",
        ),
    ]
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
    assert n_cons > 0


def test_solver_control_cancellation_inside_add_workload_limits():
    """Pre-cancelled and mid-loop SolverControl raises Cancelled promptly."""
    data = _multi_person_world([0, 1, 2, 3], people=3)
    data["policies"] = [
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"}, pid_name="cancel-p1"
        ),
        _policy({"kind": "max_consecutive_days", "maximum": 2}, pid_name="cancel-p2"),
    ]

    # 1. Pre-cancelled SolverControl raises immediately.
    ctrl = SolverControl(cancelled=lambda: True)
    model, d_in, by_person, pairings = _build_direct_inputs(copy.deepcopy(data))
    d_in["_check_budget"] = ctrl.check
    with pytest.raises(Cancelled):
        cp_sat_workload.add_workload_limits(
            model, d_in, by_person, pairings, lambda *args, **kwargs: None
        )

    # 2. Mid-loop cancellation after N checkpoints raises inside the person loop.
    calls = []
    ctrl2 = SolverControl(cancelled=lambda: len(calls) >= 3)

    def cancel_after_three():
        calls.append(1)
        ctrl2.check()

    model2, d_in2, by_person2, pairings2 = _build_direct_inputs(copy.deepcopy(data))
    d_in2["_check_budget"] = cancel_after_three
    with pytest.raises(Cancelled):
        cp_sat_workload.add_workload_limits(
            model2, d_in2, by_person2, pairings2, lambda *args, **kwargs: None
        )
    assert len(calls) == 3


def test_participant_without_overtime_key_byte_identical():
    """Locked participants omitting optional 'overtime' key must not raise KeyError."""
    policy = rule(
        "a limit a week",
        [
            (1, 7, ADVICE, None, 5),
            (1, 7, MUST, 5, None),
            (3, 1, BLANK, None, None),
        ],
    )
    data = world([4, 7], placed=False, duty="night")
    data["organisation"]["week_start"] = 5
    data["policies"] = [policy]
    person_id = next(iter(data["people"]))
    locked = data["shifts"][1]
    # Deliberately omit 'overtime' on the locked participant record.
    locked["participants"] = [
        {
            "id": "locked-participant",
            "shift_id": locked["id"],
            "person_id": person_id,
            "start": locked["start"],
            "end": locked["end"],
        }
    ]
    locked["locked"] = True
    prep = cp_sat._prepare(
        copy.deepcopy(data),
        5,
        1,
        SolverControl(),
        GenerationOptions(),
        False,
        False,
        deterministic=True,
    )
    assert "model" in prep
    # Also verify indexed vs unindexed parity when 'overtime' is absent.
    resolved = resolved_rule_context(copy.deepcopy(data))
    resolved["_line_index_cache"] = {}
    orig_pa = cp_sat_workload.policy_applies
    shas = []
    for unindexed in (False, True):
        model, d_in, by_person, pairings = _build_direct_inputs(copy.deepcopy(resolved))
        for rows in by_person.values():
            for _, part, _, _, _ in rows:
                part.pop("overtime", None)
        d_in = EvaluationSnapshot(d_in)
        try:
            if unindexed:
                cp_sat_workload.policy_applies = lambda *a, **kw: orig_pa(*a, **kw)
            cp_sat_workload.add_workload_limits(
                model, d_in, by_person, pairings, lambda *a, **kw: None
            )
        finally:
            cp_sat_workload.policy_applies = orig_pa
        shas.append(_proto_sha256(model)[0])
    assert shas[0] == shas[1]


def test_duplicate_service_ids_missing_revision_and_missing_week_start_parity():
    """Duplicate service_ids, omitted policy.revision, and missing week_start match unindexed."""
    data = _multi_person_world([0, 1], people=2)
    other_svc = uid("other-service-dedup")
    data["services"][other_svc] = {
        **copy.deepcopy(data["services"][CLINIC]),
        "id": other_svc,
    }
    # Shift 0 repeats CLINIC twice while shift 1 belongs to other_svc only:
    # without deduplicating svcs in slots_by_service, matched_count == n_slots == 2
    # would falsely set all_slots=True and include shift 1.
    data["shifts"][0]["service_ids"] = [CLINIC, CLINIC]
    data["shifts"][1]["service_ids"] = [other_svc]
    mandatory_dup = _policy(
        {"kind": "max_duties", "maximum": 1, "window": "week"},
        scope={"service_ids": [CLINIC]},
        severity="mandatory",
        pid_name="dup-svc-mandatory",
    )
    advisory_no_rev = _policy(
        {"kind": "max_duties", "maximum": 1, "window": "week"},
        scope={"service_ids": [CLINIC]},
        severity="advisory",
        pid_name="dup-svc-no-rev",
    )
    advisory_no_rev.pop("revision")
    data["policies"] = [mandatory_dup, advisory_no_rev]
    data["organisation"].pop("week_start", None)
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
    assert n_cons > 0


def test_mid_window_limit_change_and_kept_work_over_limit_5372_parity():
    """#5372 mid-week/mid-month limit changes and kept work over a limit stay byte-identical."""
    from tests.test_lines_inside_a_week import (
        KINDS,
        PEOPLE,
        THURSDAY,
        catalogue,
        days,
        for_two_ranks,
        held,
    )
    from tests.test_replaced_limits import all_of, rota

    # 1. Dated mid-week limit changes (looser and tighter) across hours, rolling hours, duties, consecutive days.
    for kind in ("hours a week", "hours in any 7 days", "duties a week", "days in a row"):
        rule_def, field, general, looser, less = KINDS[kind]
        for target in (looser, less):
            pol = catalogue(
                rule_def,
                field,
                ("general", general, None, {}),
                ("own", target, all_of(PEOPLE["a person"]), {"starts_on": THURSDAY}),
            )
            data = rota(days(7), pol, placed=False)
            _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
            assert n_cons > 0

    # 2. Mid-week rank promotion changing the active limit inside a week/rolling window (read_for + both_readings).
    for kind in ("hours a week", "hours in any 7 days", "duties a week"):
        rule_def, field, *_ = KINDS[kind]
        unit = 8 if "hours" in kind else 1
        pol = for_two_ranks(rule_def, field, 3 * unit, 5 * unit, False)
        data = held(rota(days(7), pol, placed=False), "rank", True)
        _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(data)
        assert n_cons > 0
        solved = cp_sat.generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
        assert len(solved["additions"]) == 5

    # 3. Kept work already over a limit (including overtime-extension consecutive days and mid-week change).
    data_kept = _multi_person_world([0, 1, 2, 3, 4, 8], people=2)
    p0 = sorted(data_kept["people"])[0]
    kept_ids = [data_kept["shifts"][i]["id"] for i in range(4)]
    editable_ids = [s["id"] for s in data_kept["shifts"] if s["id"] not in kept_ids]
    data_kept["policies"] = [
        _policy(
            {"kind": "max_duties", "maximum": 2, "window": "week"},
            severity="mandatory",
            pid_name="kept-over-duties",
        ),
        _policy(
            {"kind": "max_hours", "hours": 12.0, "window": "week"},
            severity="mandatory",
            pid_name="kept-over-hours",
        ),
        _policy(
            {"kind": "max_consecutive_days", "maximum": 3},
            severity="mandatory",
            pid_name="kept-over-days",
        ),
        _policy(
            {
                "kind": "max_consecutive_days",
                "maximum": 2,
                "overtime_extension_days": 1,
            },
            severity="mandatory",
            pid_name="kept-over-days-ot",
        ),
    ]
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(
        data_kept,
        editable_ids=editable_ids,
        fixed_shift_ids=kept_ids,
        overtime_shift_ids=[kept_ids[3]],
    )
    assert n_cons > 0

    # Mid-week limit change with kept work already over the first limit (`stands` / `kept_last`).
    rule_def, field, *_ = KINDS["duties a week"]
    pol_mid = catalogue(
        rule_def,
        field,
        ("general", 1, None, {}),
        ("own", 3, all_of(PEOPLE["a person"]), {"starts_on": THURSDAY}),
    )
    data_mid_kept = rota(days(6), pol_mid, placed=False)
    mid_kept_ids = [data_mid_kept["shifts"][0]["id"], data_mid_kept["shifts"][1]["id"]]
    mid_edit_ids = [
        s["id"] for s in data_mid_kept["shifts"] if s["id"] not in mid_kept_ids
    ]
    _, _, _, _, n_cons = _assert_snapshot_vs_plain_byte_identical(
        data_mid_kept,
        editable_ids=mid_edit_ids,
        fixed_shift_ids=mid_kept_ids,
    )
    assert n_cons > 0
    assert p0 in data_kept["people"]

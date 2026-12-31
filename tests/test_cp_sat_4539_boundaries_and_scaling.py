"""Regression tests for Issue #4539 PR 1: interval merging, GCD scaling, solver."""

import copy
from datetime import datetime, timedelta
from itertools import product
from types import SimpleNamespace
from uuid import uuid5, NAMESPACE_URL

from ortools.sat.python import cp_model
import pytest

from packages.domain import cp_sat, cp_sat_workload
from packages.domain.cp_sat import generate
from packages.domain.cp_sat_score import SCORE_ABSOLUTE_GAP_LIMIT
from packages.domain.solver_control import SolverControl
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations
from tests.test_hotfix_placement_seniority import _base_snapshot


def _uid(name: str) -> str:
    return str(uuid5(NAMESPACE_URL, "cp-sat-4539-pr1:" + name))


def _max_linear_magnitude(model) -> int:
    peak = 0
    for constraint in model.proto.constraints:
        if not constraint.has_linear():
            continue
        for coeff in constraint.linear.coeffs:
            peak = max(peak, abs(coeff))
        for bound in constraint.linear.domain:
            if abs(bound) < 10**18:
                peak = max(peak, abs(bound))
    return peak


def _staggered_world(
    *,
    days: int = 2,
    people_count: int = 12,
    starts=(
        ("08:00", "16:00"),
        ("08:30", "16:30"),
        ("09:00", "17:00"),
        ("09:30", "17:30"),
        ("10:00", "18:00"),
        ("11:00", "19:00"),
        ("12:00", "20:00"),
    ),
    minimum: int = 1,
    target: int | None = 2,
    maximum: int = 2,
    with_capability: bool = True,
    max_hours_week: float | None = 40,
):
    people_ids = [_uid(f"p-{i}") for i in range(people_count)]
    cap_id = _uid("cap")
    loc_id = _uid("loc")
    srv_id = _uid("srv")
    type_id = _uid("type")
    shifts = []
    for d in range(days):
        day = f"2027-01-{4 + d:02d}"
        for k, (st, en) in enumerate(starts):
            shifts.append(
                {
                    "id": _uid(f"s-{d}-{k}"),
                    "assignment_type_id": type_id,
                    "location_id": loc_id,
                    "service_ids": [srv_id],
                    "start": f"{day}T{st}:00+00:00",
                    "end": f"{day}T{en}:00+00:00",
                    "participants": [],
                }
            )
    req = {"minimum": minimum, "maximum": maximum}
    if target is not None:
        req["target"] = target
    if with_capability:
        req["capabilities"] = [{"capability_id": cap_id, "minimum": 1}]
    data = _base_snapshot(
        people_specs=[
            {"id": pid, "name": f"Synthetic {i}"} for i, pid in enumerate(people_ids)
        ],
        locations=[{"id": loc_id, "name": "Synthetic Clinic"}],
        services=[{"id": srv_id, "name": "Synthetic Service"}],
        types=[
            {
                "id": type_id,
                "name": "Staggered Clinic",
                "definition": {"requirements": [req]},
            }
        ],
        shifts=shifts,
        availability=[],
    )
    dept_id = data["workspace"]["department_id"]
    if with_capability:
        data["capabilities"][cap_id] = {
            "id": cap_id,
            "name": "Synthetic Cap",
            "starts_on": "2020-01-01",
            "ends_on": None,
        }
        for pid in people_ids[: max(1, (people_count * 3) // 4)]:
            data["grants"].append(
                {
                    "id": _uid("grant-" + pid),
                    "person_id": pid,
                    "department_id": dept_id,
                    "service_id": None,
                    "capability_id": cap_id,
                    "starts_on": "2020-01-01",
                    "ends_on": None,
                }
            )
    if max_hours_week is not None:
        data["policies"].append(
            {
                "id": _uid("max-hours"),
                "revision": 1,
                "name": "Max weekly hours",
                "kind": "max_hours",
                "status": "active",
                "active": True,
                "department_id": dept_id,
                "starts_on": "2020-01-01",
                "ends_on": None,
                "definition": {
                    "scope": {},
                    "severity": "mandatory",
                    "rule": {
                        "kind": "max_hours",
                        "hours": max_hours_week,
                        "window": "week",
                    },
                },
            }
        )
    data["focus_ids"] = [s["id"] for s in shifts]
    data["locations"][loc_id]["capacity"] = 1000
    data["place_capacity"]["limits"][loc_id] = 1000
    return data, shifts, people_ids


def test_staggered_clinics_merge_identical_adjacent_intervals_and_preserve_optimality():
    data, shifts, _ = _staggered_world(days=2, people_count=16)
    captured = {}

    def on_objectives(model, tiers):
        captured["desired_cover_vars"] = sum(
            v.name == "desired_cover" for v in model.proto.variables
        )
        captured["variables"] = len(model.proto.variables)
        captured["constraints"] = len(model.proto.constraints)
        captured["max_coeff"] = _max_linear_magnitude(model)

    ready = generate(
        copy.deepcopy(data),
        10,
        workers=1,
        deterministic=True,
        _on_objectives=on_objectives,
    )
    assert ready["status"] == "model_ready"
    # 7 staggered clinics/day * 2 days = 14 shifts. Unmerged shared_boundaries makes
    # ~7 intervals/shift (~98 desired_cover vars); merging collapses each shift to 1.
    assert captured["desired_cover_vars"] == len(shifts), captured
    # Microsecond workload coefficients (144_000_000_003) are GCD-scaled down; max
    # linear magnitude stays <= SCORE_SCALE order.
    assert captured["max_coeff"] < 100_000_000, captured

    result = generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
    assert result["status"] == "candidate_feasible", result
    assert result["solver_status"] == "OPTIMAL", result
    assert result["algorithm_version"] == COMPILER_VERSION
    assert result["validation"]["valid"], result["validation"]["findings"]


def test_partial_absence_and_scoped_rule_keep_real_cuts_merging_unrelated_stagger():
    data, shifts, people = _staggered_world(
        days=1,
        people_count=10,
        starts=(
            ("08:00", "16:00"),
            ("09:00", "17:00"),
            ("10:00", "18:00"),
            ("11:00", "19:00"),
        ),
        minimum=1,
        target=2,
        maximum=3,
        with_capability=False,
        max_hours_week=None,
    )
    dept_id = data["workspace"]["department_id"]
    # Kept participant on shift 0 (08:00-16:00) is on recorded leave from 12:00-16:00.
    # Unrelated staggered starts at 09:00, 10:00, 11:00 merge; 12:00 must stay cut.
    data["shifts"][0]["participants"] = [
        {
            "id": _uid("kept-a0"),
            "shift_id": shifts[0]["id"],
            "person_id": people[0],
            "start": shifts[0]["start"],
            "end": shifts[0]["end"],
            "participation": "staff",
            "overtime": False,
            "revision": 1,
            "fixed": True,
        }
    ]
    data["availability"].append(
        {
            "id": _uid("leave-p0"),
            "person_id": people[0],
            "kind": "recorded_leave",
            "start": "2027-01-04T12:00:00+00:00",
            "end": "2027-01-04T16:00:00+00:00",
        }
    )
    # Time-scoped rule active 10:00-14:00 requires 2 people during 10:00-14:00 only.
    # That must keep 10:00 and 14:00, while merging unrelated staggered starts/ends.
    data["policies"].append(
        {
            "id": _uid("scoped-midday"),
            "revision": 1,
            "name": "Midday cover",
            "kind": "minimum_cover",
            "status": "active",
            "active": True,
            "department_id": dept_id,
            "starts_on": "2020-01-01",
            "ends_on": None,
            "definition": {
                "scope": {"start_time": "10:00", "end_time": "14:00"},
                "severity": "mandatory",
                "rule": {"kind": "minimum_cover", "minimum": 2},
            },
        }
    )

    captured = {}

    def on_objectives(model, tiers):
        captured["desired_cover_vars"] = sum(
            v.name == "desired_cover" for v in model.proto.variables
        )

    ready = generate(
        copy.deepcopy(data),
        10,
        workers=1,
        deterministic=True,
        _on_objectives=on_objectives,
    )
    assert ready["status"] == "model_ready", ready
    # Shift 0: [08-10, 10-12, 12-14, 14-16] (4: 10/14 rule + 12 leave; 09/11 merged)
    # Shift 1: [09-10, 10-14, 14-17] (3: 11:00/16:00 merged!)
    # Shift 2: [10-14, 14-18] (2: 11:00/16:00/17:00 merged!)
    # Shift 3: [11-14, 14-19] (2: 16:00/17:00/18:00 merged!)
    assert captured["desired_cover_vars"] == 4 + 3 + 2 + 2, captured

    result = generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
    assert result["solver_status"] == "OPTIMAL", result
    assert result["status"] in {"candidate_feasible", "candidate_with_gaps"}, result
    codes = [
        f["code"]
        for f in finding_observations(result["validation"])
        if f["severity"] == "error"
    ]
    assert "COVERAGE_GAP" not in codes and "SCOPED_COVERAGE_GAP" not in codes, codes


def test_supervision_and_lead_boundaries_merge_unrelated_cuts_and_stay_valid():
    data, shifts, people = _staggered_world(
        days=1,
        people_count=6,
        starts=(
            ("08:00", "16:00"),
            ("09:00", "17:00"),
            ("10:00", "18:00"),
            ("11:00", "19:00"),
        ),
        minimum=1,
        target=2,
        maximum=2,
        with_capability=False,
        max_hours_week=None,
    )
    dept_id = data["workspace"]["department_id"]
    trainee_cat = _uid("trainee-cat")
    sup_cap = _uid("sup-cap")
    data["categories"][trainee_cat] = {
        "id": trainee_cat,
        "name": "Synthetic Trainee",
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    data["capabilities"][sup_cap] = {
        "id": sup_cap,
        "name": "Synthetic Sup",
        "starts_on": "2020-01-01",
        "ends_on": None,
    }
    for m in data["memberships"]:
        if m["person_id"] == people[0]:
            m["category_id"] = trainee_cat
    for pid in people[1:]:
        data["grants"].append(
            {
                "id": _uid("sup-grant-" + pid),
                "person_id": pid,
                "department_id": dept_id,
                "service_id": None,
                "capability_id": sup_cap,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        )
    type_id = shifts[0]["assignment_type_id"]
    supervision_cfg = {
        "trainee_category_ids": [trainee_cat],
        "capability_id": sup_cap,
        "trainees_per_supervisor": 1,
        "require_pairing": True,
    }
    data["types"][type_id]["definition"]["supervision"] = supervision_cfg
    for s in data["shifts"]:
        s["type_snapshot"]["definition"]["supervision"] = supervision_cfg
    # Local team lead policy active 08:00-12:00 only.
    data["policies"].append(
        {
            "id": _uid("lead-morning"),
            "revision": 1,
            "name": "Morning lead",
            "kind": "team_lead_requirement",
            "status": "active",
            "active": True,
            "department_id": dept_id,
            "starts_on": "2020-01-01",
            "ends_on": None,
            "definition": {
                "scope": {"start_time": "08:00", "end_time": "12:00"},
                "severity": "mandatory",
                "rule": {
                    "kind": "team_lead_requirement",
                    "minimum": 1,
                    "maximum": 1,
                    "continuity": "continuous",
                },
            },
        }
    )

    captured = {}

    def on_objectives(model, tiers):
        captured["desired_cover_vars"] = sum(
            v.name == "desired_cover" for v in model.proto.variables
        )

    ready = generate(
        copy.deepcopy(data),
        10,
        workers=1,
        deterministic=True,
        _on_objectives=on_objectives,
    )
    assert ready["status"] == "model_ready", ready
    # Shift 0 (08-16): [08-12, 12-16] -> 2 (09/10/11 merged)
    # Shift 1 (09-17): [09-12, 12-17] -> 2 (10/11/16 merged)
    # Shift 2 (10-18): [10-12, 12-18] -> 2 (11/16/17 merged)
    # Shift 3 (11-19): [11-12, 12-19] -> 2 (16/17/18 merged)
    assert captured["desired_cover_vars"] == 8, captured

    result = generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
    assert result["status"] == "candidate_feasible", result
    assert result["solver_status"] == "OPTIMAL", result
    assert result["validation"]["valid"], result["validation"]["findings"]


def test_duration_weighted_coverage_shortfall_is_exact_when_staggered_intervals_merge():
    # 5 staggered 8h clinics on one day, minimum=1 each, 1 person available ->
    # 4 shifts uncovered (4 * 480 = 1920 seat-minutes).
    data, shifts, _ = _staggered_world(
        days=1,
        people_count=1,
        starts=(
            ("08:00", "16:00"),
            ("09:00", "17:00"),
            ("10:00", "18:00"),
            ("11:00", "19:00"),
            ("12:00", "20:00"),
        ),
        minimum=1,
        target=None,
        maximum=1,
        with_capability=False,
        max_hours_week=None,
    )
    result = generate(
        copy.deepcopy(data), 10, workers=1, deterministic=True, diagnostic_proposal=True
    )
    assert result["status"] == "candidate_with_gaps", result
    assert result["solver_status"] == "OPTIMAL", result
    coverage_tier = next(
        row for row in result["objectives"] if row["name"] == "coverage"
    )
    assert coverage_tier["value"] == 4 * 480, coverage_tier
    assert len(result["additions"]) == 1


def test_service_group_pooled_cover_stays_aligned_while_merging_unrelated_stagger():
    srv_a, srv_b = _uid("sg-srv-a"), _uid("sg-srv-b")
    loc = _uid("sg-loc")
    type_a1, type_a2, type_b = _uid("sg-t-a1"), _uid("sg-t-a2"), _uid("sg-t-b")
    people = [_uid(f"sg-p-{i}") for i in range(4)]
    shifts = [
        {
            "id": _uid("sg-s1"),
            "assignment_type_id": type_a1,
            "location_id": loc,
            "service_ids": [srv_a],
            "start": "2027-01-04T08:00:00+00:00",
            "end": "2027-01-04T16:00:00+00:00",
            "participants": [],
        },
        {
            "id": _uid("sg-s2"),
            "assignment_type_id": type_a2,
            "location_id": loc,
            "service_ids": [srv_a],
            "start": "2027-01-04T08:00:00+00:00",
            "end": "2027-01-04T16:00:00+00:00",
            "participants": [],
        },
        {
            "id": _uid("sg-s3"),
            "assignment_type_id": type_b,
            "location_id": loc,
            "service_ids": [srv_b],
            "start": "2027-01-04T09:00:00+00:00",
            "end": "2027-01-04T17:00:00+00:00",
            "participants": [],
        },
    ]
    data = _base_snapshot(
        people_specs=[
            {"id": pid, "name": f"Synth {i}"} for i, pid in enumerate(people)
        ],
        locations=[{"id": loc, "name": "Clinic"}],
        services=[{"id": srv_a, "name": "Pool A"}, {"id": srv_b, "name": "Other B"}],
        types=[
            # S1 has a local requirement split at 10:00 (from_minute=120); S2 does not.
            {
                "id": type_a1,
                "name": "Pool Split",
                "definition": {
                    "requirements": [
                        {
                            "minimum": 0,
                            "maximum": 2,
                            "from_minute": 0,
                            "to_minute": 120,
                        },
                        {
                            "minimum": 0,
                            "maximum": 2,
                            "from_minute": 120,
                            "to_minute": 480,
                        },
                    ]
                },
            },
            {
                "id": type_a2,
                "name": "Pool Plain",
                "definition": {"requirements": [{"minimum": 0, "maximum": 2}]},
            },
            {
                "id": type_b,
                "name": "Unrelated Stagger",
                "definition": {"requirements": [{"minimum": 1, "maximum": 1}]},
            },
        ],
        shifts=shifts,
        availability=[],
    )
    dept_id = data["workspace"]["department_id"]
    data["policies"].append(
        {
            "id": _uid("sg-policy"),
            "revision": 1,
            "name": "Pooled A",
            "kind": "minimum_cover",
            "status": "active",
            "active": True,
            "department_id": dept_id,
            "starts_on": "2020-01-01",
            "ends_on": None,
            "definition": {
                "scope": {"service_ids": [srv_a]},
                "severity": "mandatory",
                "rule": {
                    "kind": "minimum_cover",
                    "minimum": 2,
                    "aggregation": "service_group",
                },
            },
        }
    )
    data["focus_ids"] = [s["id"] for s in shifts]
    data["locations"][loc]["capacity"] = 1000
    data["place_capacity"]["limits"][loc] = 1000

    # Test both strict feasible and diagnostic shortfall (proves
    # _required_coverage_deficit never double-counts).
    strict = generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
    assert (
        strict["status"] == "candidate_feasible"
        and strict["solver_status"] == "OPTIMAL"
    ), strict
    assert strict["validation"]["valid"], strict["validation"]["findings"]

    short = copy.deepcopy(data)
    keep = people[:1]
    short["people"] = {pid: short["people"][pid] for pid in keep}
    short["memberships"] = [r for r in short["memberships"] if r["person_id"] in keep]
    short["eligibilities"] = [
        r for r in short["eligibilities"] if r["person_id"] in keep
    ]
    diag = generate(short, 10, workers=1, deterministic=True, diagnostic_proposal=True)
    assert (
        diag["status"] == "candidate_with_gaps" and diag["solver_status"] == "OPTIMAL"
    ), diag


def _enumerate_workload_rosters(data, rows, *, allowance=None):
    model = cp_model.CpModel()
    entries = [
        (
            shift,
            participant,
            aware(shift["start"]),
            aware(shift["end"]),
            model.new_bool_var(f"x_{i}"),
        )
        for i, (shift, participant) in enumerate(rows)
    ]
    choices = [row[4] for row in entries]
    penalties = []

    def penalise(expr, policy, worst=1, bound=1):
        penalties.append((expr, worst, bound))

    cp_sat_workload.add_workload_limits(
        model,
        data,
        {rows[0][1]["person_id"]: entries},
        {},
        penalise,
        allowance=allowance,
    )
    peak_coeff = _max_linear_magnitude(model)

    class Collector(cp_model.CpSolverSolutionCallback):
        def __init__(self):
            super().__init__()
            self.rosters = set()

        def on_solution_callback(self):
            self.rosters.add(tuple(self.value(x) for x in choices))

    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.enumerate_all_solutions = True
    collector = Collector()
    status = solver.solve(model, collector)
    assert status == cp_model.OPTIMAL
    return collector.rosters, peak_coeff, model, choices, penalties


def _single_person_workload_world(
    shift_specs, hours, *, timezone="UTC", window="week", severity="mandatory"
):
    pid = _uid("wl-person")
    loc, srv, typ = _uid("wl-loc"), _uid("wl-srv"), _uid("wl-typ")
    shifts = []
    rows = []
    for i, (start_iso, end_iso) in enumerate(shift_specs):
        sid = _uid(f"wl-s-{i}")
        shift = {
            "id": sid,
            "assignment_type_id": typ,
            "location_id": loc,
            "service_ids": [srv],
            "start": start_iso,
            "end": end_iso,
            "participants": [],
        }
        participant = {
            "id": _uid(f"wl-part-{i}"),
            "shift_id": sid,
            "person_id": pid,
            "start": start_iso,
            "end": end_iso,
            "participation": "staff",
            "overtime": False,
            "revision": 1,
        }
        shifts.append(shift)
        rows.append((shift, participant))
    data = _base_snapshot(
        people_specs=[{"id": pid, "name": "Synthetic Worker"}],
        locations=[{"id": loc, "name": "Room"}],
        services=[{"id": srv, "name": "Service"}],
        types=[
            {
                "id": typ,
                "name": "Duty",
                "definition": {"requirements": [{"minimum": 0, "maximum": 1}]},
            }
        ],
        shifts=shifts,
        availability=[],
    )
    data["organisation"]["timezone"] = timezone
    data["focus_ids"] = [s["id"] for s in shifts]
    data["_generation_editable"] = set(data["focus_ids"])
    policy_id = _uid("wl-policy")
    data["policies"].append(
        {
            "id": policy_id,
            "revision": 1,
            "name": "Max hours",
            "kind": "max_hours",
            "status": "active",
            "active": True,
            "department_id": data["workspace"]["department_id"],
            "starts_on": "2020-01-01",
            "ends_on": None,
            "definition": {
                "scope": {},
                "severity": severity,
                "rule": {"kind": "max_hours", "hours": hours, "window": window},
            },
        }
    )
    return data, rows, policy_id


def _validator_allowed_rosters(data, rows, policy_id):
    allowed = set()
    for bits in product((0, 1), repeat=len(rows)):
        witness = copy.deepcopy(
            {k: v for k, v in data.items() if k != "_generation_editable"}
        )
        by_id = {s["id"]: s for s in witness["shifts"]}
        for (shift, participant), chosen in zip(rows, bits, strict=True):
            if chosen:
                by_id[shift["id"]]["participants"].append(dict(participant))
        findings = evaluate(witness)["findings"]
        if not any(f.get("rule_id") == policy_id for f in findings):
            allowed.add(bits)
    return allowed


@pytest.mark.parametrize(
    "label, shift_specs, hours, max_expected_coeff",
    [
        (
            "whole_hours",
            [
                (
                    f"2027-01-{4 + d:02d}T08:00:00+00:00",
                    f"2027-01-{4 + d:02d}T16:00:00+00:00",
                )
                for d in range(4)
            ],
            16,
            4,
        ),
        (
            "fractional_cap_whole_hours",
            [
                (
                    f"2027-01-{4 + d:02d}T08:00:00+00:00",
                    f"2027-01-{4 + d:02d}T16:00:00+00:00",
                )
                for d in range(4)
            ],
            12.5,
            4,
        ),
        (
            "quarter_hour_durations",
            [
                ("2027-01-04T08:00:00+00:00", "2027-01-04T15:45:00+00:00"),  # 7.75h
                ("2027-01-05T08:00:00+00:00", "2027-01-05T15:45:00+00:00"),  # 7.75h
                ("2027-01-06T08:00:00+00:00", "2027-01-06T12:00:00+00:00"),  # 4.00h
            ],
            15.5,
            80,
        ),
        (
            "one_minute_durations",
            [
                ("2027-01-04T08:00:00+00:00", "2027-01-04T09:01:00+00:00"),  # 61m
                ("2027-01-05T08:00:00+00:00", "2027-01-05T09:00:00+00:00"),  # 60m
                ("2027-01-06T08:00:00+00:00", "2027-01-06T09:00:00+00:00"),  # 60m
            ],
            2,
            130,
        ),
        (
            "dst_spring_forward_23h_day",
            [
                (
                    "2026-03-07T22:00:00-05:00",
                    "2026-03-08T07:00:00-04:00",
                ),  # 8h actual across spring forward
                ("2026-03-08T10:00:00-04:00", "2026-03-08T18:00:00-04:00"),  # 8h
                ("2026-03-09T08:00:00-04:00", "2026-03-09T16:00:00-04:00"),  # 8h
            ],
            16,
            4,
        ),
        (
            "dst_fall_back_25h_day",
            [
                (
                    "2026-10-31T22:00:00-04:00",
                    "2026-11-01T06:00:00-05:00",
                ),  # 9h actual across fall back
                ("2026-11-01T10:00:00-05:00", "2026-11-01T18:00:00-05:00"),  # 8h
                ("2026-11-02T08:00:00-05:00", "2026-11-02T16:00:00-05:00"),  # 8h
            ],
            16,
            20,
        ),
    ],
)
def test_workload_max_hours_gcd_scaling_matches_validator_exactly(
    label, shift_specs, hours, max_expected_coeff
):
    tz = "America/New_York" if label.startswith("dst_") else "UTC"
    data, rows, policy_id = _single_person_workload_world(
        shift_specs, hours, timezone=tz
    )
    rosters, peak_coeff, _, _, _ = _enumerate_workload_rosters(data, rows)
    expected = _validator_allowed_rosters(data, rows, policy_id)
    assert rosters == expected, (label, rosters ^ expected)
    assert peak_coeff <= max_expected_coeff, (label, peak_coeff)


def test_workload_max_hours_gcd_preserves_slack_variable_and_scales_advisory_excess():
    specs = [
        (f"2027-01-{4 + d:02d}T08:00:00+00:00", f"2027-01-{4 + d:02d}T16:00:00+00:00")
        for d in range(3)
    ]

    # 1) IntVar slack allowance: must NOT divide the slack variable without scaling.
    data, rows, _ = _single_person_workload_world(specs, 8, severity="mandatory")
    model = cp_model.CpModel()
    entries = [
        (
            shift,
            participant,
            aware(shift["start"]),
            aware(shift["end"]),
            model.new_bool_var(f"x_{i}"),
        )
        for i, (shift, participant) in enumerate(rows)
    ]
    slacks = []

    def slack_allowance(ceiling):
        var = model.new_int_var(0, ceiling, "observed_excess")
        slacks.append(var)
        return var

    cp_sat_workload.add_workload_limits(
        model,
        data,
        {rows[0][1]["person_id"]: entries},
        {},
        lambda *a: None,
        allowance=slack_allowance,
    )
    assert slacks
    # Force all 3 shifts (24h > 8h -> 16h excess = 57_600_000_000 - 3 microseconds).
    for row in entries:
        model.add(row[4] == 1)
    model.minimize(slacks[0])
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.value(slacks[0]) == 16 * 3_600_000_000 - 3

    # 2) Advisory max_hours: scaled excess domain is tiny and (excess > 0) matches
    # validator breaches on every roster.
    adv_data, adv_rows, adv_policy_id = _single_person_workload_world(
        specs, 12.5, severity="advisory"
    )
    adv_model = cp_model.CpModel()
    adv_entries = [
        (
            shift,
            participant,
            aware(shift["start"]),
            aware(shift["end"]),
            adv_model.new_bool_var(f"x_{i}"),
        )
        for i, (shift, participant) in enumerate(adv_rows)
    ]
    recorded = []
    cp_sat_workload.add_workload_limits(
        adv_model,
        adv_data,
        {adv_rows[0][1]["person_id"]: adv_entries},
        {},
        lambda expr, policy, worst=1, bound=1: recorded.append((expr, worst, bound)),
    )
    assert len(recorded) == 1
    excess_var, _, bound = recorded[0]
    assert bound <= 21  # 7 days / 8h unit = 21, not 604_800_000_000 microseconds!
    assert _max_linear_magnitude(adv_model) <= 30
    allowed = _validator_allowed_rosters(adv_data, adv_rows, adv_policy_id)
    for bits in product((0, 1), repeat=len(adv_entries)):
        probe = adv_model.clone()
        for row, bit in zip(adv_entries, bits, strict=True):
            probe.add(probe.get_int_var_from_proto_index(row[4].index) == bit)
        s = cp_model.CpSolver()
        s.parameters.num_workers = 1
        assert s.solve(probe) == cp_model.OPTIMAL
        breached = s.value(probe.get_int_var_from_proto_index(excess_var.index)) > 0
        assert (not breached) is (bits in allowed), (bits, breached)


@pytest.mark.parametrize("workers", [1, 4])
def test_solver_sets_zero_absolute_gap_limit_and_worker_aware_core_subsolvers(
    monkeypatch, workers
):
    assert SCORE_ABSOLUTE_GAP_LIMIT == 0
    data, _, _ = _staggered_world(
        days=1,
        people_count=4,
        starts=(("08:00", "16:00"), ("09:00", "17:00")),
        minimum=1,
        target=2,
        maximum=2,
        with_capability=False,
        max_hours_week=None,
    )
    original = SolverControl._solve_once
    observed = []

    def spy(control, solver, model, tier, *, extend_slice=True):
        name = (
            control.context["objective_names"][tier] if isinstance(tier, int) else tier
        )
        observed.append(
            (
                name,
                solver.parameters.absolute_gap_limit,
                list(solver.parameters.subsolvers),
                list(solver.parameters.extra_subsolvers),
            )
        )
        return original(control, solver, model, tier, extend_slice=extend_slice)

    monkeypatch.setattr(SolverControl, "_solve_once", spy)
    first = generate(copy.deepcopy(data), 10, workers=workers, deterministic=True)
    assert (
        first["status"] == "candidate_feasible" and first["solver_status"] == "OPTIMAL"
    )
    assert observed
    assert all(agl == 0 for _, agl, _, _ in observed), observed
    coverage_calls = [row for row in observed if row[0] == "coverage"]
    assert coverage_calls
    if workers == 1:
        assert all(
            subs == ["core"] and extras == [] for _, _, subs, extras in coverage_calls
        ), coverage_calls
    else:
        assert all(
            subs == [] and extras == ["core"] for _, _, subs, extras in coverage_calls
        ), coverage_calls

    if workers == 1:
        second = generate(copy.deepcopy(data), 10, workers=1, deterministic=True)
        assert first["deterministic_build"] == second["deterministic_build"]
        assert first["additions"] == second["additions"]
        assert first["objectives"] == second["objectives"]


def test_infeasibility_confirmation_clears_and_restores_extra_subsolvers():
    modes = []

    class FakeSolver:
        def __init__(self):
            self.parameters = SimpleNamespace(
                max_time_in_seconds=5,
                max_deterministic_time=float("inf"),
                cp_model_presolve=True,
                subsolvers=[],
                extra_subsolvers=["core"],
                interleave_search=False,
            )
            self.response_proto = SimpleNamespace(deterministic_time=0.0)
            self._calls = 0

        def solve(self, model, callback):
            modes.append(
                (
                    list(self.parameters.subsolvers),
                    list(self.parameters.extra_subsolvers),
                )
            )
            self._calls += 1
            return cp_model.INFEASIBLE

        def stop_search(self):
            pass

    solver = FakeSolver()
    assert SolverControl().solve(solver, None, "diagnostics") == cp_model.INFEASIBLE
    assert modes == [([], ["core"]), ([], [])]
    assert solver.parameters.extra_subsolvers == ["core"]

"""Canonical missing/None organisation.week_start handling (#4686)."""

import copy
from datetime import date
from pathlib import Path
import re
from types import SimpleNamespace

from apps.api.services import audiences, person_card, person_workload
from packages.contracts.schemas import PolicyDefinition, TypeDefinition
from packages.domain import (
    conditions,
    fairness,
    fairness_distribution,
    fill_priority,
    finding_causes,
    generation,
    opposing_maximum,
    quota_capacity,
    quotas,
    reports,
    rota_summary,
    rule_map,
    staffing_selection,
    validation,
    work_limits,
)
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as greedy_generate
from packages.domain.time import (
    DEFAULT_WEEK_START,
    aware,
    local_midnight,
    week_start_of,
)
from .engine_runs import COMPLETE, finished_run

ORG_ID = "00000000-0000-4000-8000-000000004600"
DEPT_ID = "00000000-0000-4000-8000-000000004601"
WS_ID = "00000000-0000-4000-8000-000000004602"
P1 = "00000000-0000-4000-8000-000000004611"
P2 = "00000000-0000-4000-8000-000000004612"
CAT_ID = "00000000-0000-4000-8000-000000004621"
SVC_ID = "00000000-0000-4000-8000-000000004631"
LOC_TYPE_ID = "00000000-0000-4000-8000-000000004640"
LOC_ID = "00000000-0000-4000-8000-000000004641"
TYPE_ID = "00000000-0000-4000-8000-000000004651"


def _policy(pid, rule, scope=None, *, severity="mandatory", name="Synthetic week rule"):
    return {
        "id": pid,
        "revision": 1,
        "name": name,
        "active": True,
        "status": "active",
        "department_id": DEPT_ID,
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


_TYP_DEF = TypeDefinition.model_validate(
    {"requirements": [{"minimum": 1, "maximum": 1}]}
).model_dump(mode="json")


def _shift(sid, start, end, people=()):
    return {
        "id": sid,
        "workspace_id": WS_ID,
        "assignment_type_id": TYPE_ID,
        "type_revision": 1,
        "type_snapshot": {
            "id": TYPE_ID,
            "name": "Synthetic week duty",
            "department_id": DEPT_ID,
            "definition": copy.deepcopy(_TYP_DEF),
        },
        "location_id": LOC_ID,
        "service_ids": [SVC_ID],
        "attributes": {},
        "cancelled": False,
        "locked": False,
        "start": start,
        "end": end,
        "participants": [
            {
                "id": f"part-{sid}-{pid[-4:]}",
                "person_id": pid,
                "start": start,
                "end": end,
                "participation": "regular",
                "overtime": False,
                "team_lead": False,
            }
            for pid in people
        ],
    }


def _snapshot(shifts, policies, *, people_ids=(P1, P2)):
    return {
        "organisation": {
            "id": ORG_ID,
            "timezone": "UTC",
            "week_start": DEFAULT_WEEK_START,
        },
        "department": {"id": DEPT_ID, "weekend_days": [5, 6]},
        "departments": {DEPT_ID: {"id": DEPT_ID, "weekend_days": [5, 6]}},
        "workspace": {
            "id": WS_ID,
            "department_id": DEPT_ID,
            "name": "Synthetic week rota",
            "starts_on": "2026-10-04",
            "ends_on": "2026-10-12",
            "status": "draft",
            "target_overrides": [],
        },
        "people": {
            pid: {
                "id": pid,
                "display_name": f"Synthetic Staff {i + 1}",
                "active": True,
                "inactive_from": None,
                "tags": [],
            }
            for i, pid in enumerate(people_ids)
        },
        "categories": {
            CAT_ID: {
                "id": CAT_ID,
                "name": "Clinician",
                "department_id": DEPT_ID,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        },
        "capabilities": {},
        "programmes": {},
        "rotation_types": {},
        "cohorts": {},
        "services": {
            SVC_ID: {
                "id": SVC_ID,
                "name": "Clinic",
                "department_id": DEPT_ID,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        },
        "location_types": {
            LOC_TYPE_ID: {
                "id": LOC_TYPE_ID,
                "name": "Room",
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        },
        "locations": {
            LOC_ID: {
                "id": LOC_ID,
                "name": "Room 1",
                "department_id": DEPT_ID,
                "location_type_id": LOC_TYPE_ID,
                "parent_id": None,
                "capacity": 1,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
        },
        "types": {
            TYPE_ID: {
                "id": TYPE_ID,
                "revision": 1,
                "name": "Synthetic week duty",
                "department_id": DEPT_ID,
                "active": True,
                "starts_on": "2020-01-01",
                "ends_on": None,
                "definition": copy.deepcopy(_TYP_DEF),
            }
        },
        "memberships": [
            {
                "id": f"mem-{pid[-4:]}",
                "person_id": pid,
                "department_id": DEPT_ID,
                "category_id": CAT_ID,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
            for pid in people_ids
        ],
        "eligibilities": [
            {
                "id": f"el-{pid[-4:]}",
                "person_id": pid,
                "department_id": DEPT_ID,
                "service_id": SVC_ID,
                "starts_on": "2020-01-01",
                "ends_on": None,
            }
            for pid in people_ids
        ],
        "grants": [],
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
        "shifts": list(shifts),
        "policies": list(policies),
        "focus_ids": [s["id"] for s in shifts],
        "fingerprint": "synthetic-week-start-fingerprint",
    }


def _variants(snapshot):
    """Return (monday, missing, explicit_none) copies without mutating caller."""
    monday = copy.deepcopy(snapshot)
    monday["organisation"]["week_start"] = DEFAULT_WEEK_START
    missing = copy.deepcopy(snapshot)
    missing["organisation"].pop("week_start", None)
    explicit_none = copy.deepcopy(snapshot)
    explicit_none["organisation"]["week_start"] = None
    return monday, missing, explicit_none


def test_week_start_of_canonical_defaults():
    assert DEFAULT_WEEK_START == 0
    for day in range(7):
        snap = {"organisation": {"timezone": "UTC", "week_start": day}}
        before = copy.deepcopy(snap)
        assert week_start_of(snap) == day
        assert snap == before
        assert week_start_of({"timezone": "UTC", "week_start": day}) == day
        assert week_start_of(SimpleNamespace(week_start=day)) == day
        assert week_start_of(SimpleNamespace(organisation={"week_start": day})) == day

    for empty in (
        None,
        {},
        {"organisation": None},
        {"organisation": {}},
        {"organisation": {"timezone": "UTC"}},
        {"organisation": {"timezone": "UTC", "week_start": None}},
        {"organisation": {"timezone": "UTC"}, "week_start": "2026-10-05"},
        {"timezone": "UTC"},
        {"timezone": "UTC", "week_start": None},
        {"timezone": "UTC", "week_start": True},
        SimpleNamespace(week_start=None),
        SimpleNamespace(organisation=SimpleNamespace(week_start=None)),
    ):
        before = copy.deepcopy(empty)
        assert week_start_of(empty) == DEFAULT_WEEK_START
        assert empty == before

    # Functions reading only week_start handle missing/None org without error.
    for no_org in ({}, {"organisation": None}):
        assert (
            fairness_distribution.bucket_of(
                no_org, {"distribution_period": "week"}, date(2026, 10, 4)
            )
            == "2026-09-28"
        )
        quota_policy = _policy(
            "00000000-0000-4000-8000-000000004689",
            {
                "kind": "block_quota",
                "metric": "duties",
                "comparison": "maximum",
                "amount": 2,
                "starts_on": "2026-10-05",
                "ends_on": "2026-10-19",
                "window_alignment": "calendar_week",
                "repeat": True,
            },
        )
        ws = {
            "department_id": DEPT_ID,
            "starts_on": "2026-10-05",
            "ends_on": "2026-10-12",
        }
        assert quotas.applicable_policies(
            {**no_org, "workspace": ws, "policies": [quota_policy]}
        ) == quotas.applicable_policies(
            {
                "organisation": {"week_start": 0},
                "workspace": ws,
                "policies": [quota_policy],
            }
        )
    assert validation.workload_windows(
        "2026-10-04T08:00:00+00:00",
        "2026-10-04T14:00:00+00:00",
        {"window": "week"},
        "UTC",
        None,
    ) == validation.workload_windows(
        "2026-10-04T08:00:00+00:00",
        "2026-10-04T14:00:00+00:00",
        {"window": "week"},
        "UTC",
        0,
    )


def test_no_unguarded_snapshot_week_start_reads():
    """Every domain/API snapshot organisation week_start read uses week_start_of."""
    root = Path(__file__).resolve().parents[1]
    pattern = re.compile(
        r"""\[['"]organisation['"]\](?:\[['"]week_start['"]\]|\.get\(['"]week_start['"])"""
        r"""|\b(?:org|organisation)(?:\[['"]week_start['"]\]|\.get\(['"]week_start['"])"""
    )
    offenders = []
    for base in (root / "packages" / "domain", root / "apps" / "api"):
        for path in sorted(base.rglob("*.py")):
            if path.relative_to(root).as_posix() == "packages/domain/time.py":
                continue
            for lineno, line in enumerate(
                path.read_text(encoding="utf-8").splitlines(), 1
            ):
                if pattern.search(line):
                    offenders.append(
                        f"{path.relative_to(root)}:{lineno}: {line.strip()}"
                    )
    assert offenders == [], (
        "Use packages.domain.time.week_start_of instead of direct week_start reads:\n"
        + "\n".join(offenders)
    )


def test_validation_reports_and_helpers_without_week_start_match_monday():
    # Sun Oct 4, Mon Oct 5, Tue Oct 6: under Monday week_start=0, Sun is Sep 28..Oct 5
    # and Mon+Tue are Oct 5..Oct 12 (12h > 10h cap, 2 duties > 1 duty cap).
    shifts = [
        _shift(
            "s-sun",
            "2026-10-04T08:00:00+00:00",
            "2026-10-04T14:00:00+00:00",
            people=[P1],
        ),
        _shift(
            "s-mon",
            "2026-10-05T08:00:00+00:00",
            "2026-10-05T14:00:00+00:00",
            people=[P1],
        ),
        _shift(
            "s-tue",
            "2026-10-06T08:00:00+00:00",
            "2026-10-06T14:00:00+00:00",
            people=[P1],
        ),
        _shift(
            "s-wed", "2026-10-07T08:00:00+00:00", "2026-10-07T14:00:00+00:00", people=[]
        ),
    ]
    max_hours = _policy(
        "00000000-0000-4000-8000-000000004681",
        {"kind": "max_hours", "window": "week", "hours": 10},
        name="Weekly hours cap",
    )
    max_duties = _policy(
        "00000000-0000-4000-8000-000000004682",
        {"kind": "max_duties", "window": "week", "maximum": 1},
        name="Weekly duty cap",
    )
    quota_min = _policy(
        "00000000-0000-4000-8000-000000004683",
        {
            "kind": "block_quota",
            "metric": "duties",
            "comparison": "minimum",
            "amount": 2,
            "starts_on": "2026-10-05",
            "ends_on": "2026-10-12",
            "window_alignment": "calendar_week",
            "repeat": True,
        },
        name="Weekly minimum quota",
    )
    fair_share = _policy(
        "00000000-0000-4000-8000-000000004684",
        {
            "kind": "balance_goal",
            "metric": "duties",
            "aim": "equal_share",
            "period": "rota",
            "distribution": "period_spread",
            "distribution_period": "week",
        },
        severity="advisory",
        name="Weekly fair share",
    )
    selection_rule = _policy(
        "00000000-0000-4000-8000-000000004685",
        {
            "kind": "minimum_cover",
            "minimum": 1,
            "selection_period": "week",
            "selection_order": [
                {
                    "match": "all",
                    "conditions": [
                        {"field": "person_ids", "op": "any", "values": [P2]}
                    ],
                }
            ],
        },
        name="Weekly tiered cover",
    )

    data = _snapshot(
        shifts, [max_hours, max_duties, quota_min, fair_share, selection_rule]
    )
    monday, missing, explicit_none = _variants(data)
    monday_before, missing_before, none_before = (
        copy.deepcopy(x) for x in (monday, missing, explicit_none)
    )

    expected_check = validation.evaluate(monday, explain_findings=True)
    assert any(f["code"] == "MAX_HOURS" for f in expected_check["findings"])
    assert any(f["code"] == "MAX_DUTIES" for f in expected_check["findings"])
    expected_summary = rota_summary.rota_summary(expected_check, monday["shifts"])
    expected_fix = rota_summary.fix_list(
        rota_summary.with_fix_list_context(expected_check, monday),
        expected_summary,
    )
    expected_shortfalls = finding_causes.quota_shortfalls(monday)
    expected_goals = fairness.goal_reports(monday)
    expected_turns = fairness.turn_periods(monday, {"turn_period": "week"})
    expected_bucket = fairness_distribution.bucket_of(
        monday, {"distribution_period": "week"}, date(2026, 10, 4)
    )
    assert expected_bucket == "2026-09-28"
    expected_alloc_week = fill_priority.allocation_week(monday, monday["shifts"][0])
    assert expected_alloc_week == date(2026, 9, 28)
    expected_pref = generation.preference_window(
        monday,
        {"definition": {"rule": {"balance_window": "week"}}},
        monday["shifts"][0],
    )
    expected_tier = staffing_selection.selected_tier(
        monday,
        selection_rule,
        monday["shifts"][0],
        aware(monday["shifts"][0]["start"]),
        aware(monday["shifts"][0]["end"]),
    )
    expected_quotas = quotas.applicable_policies(monday)
    expected_ctx = conditions._rule_context(
        copy.deepcopy(monday), monday["shifts"][0], monday["shifts"][0]["start"]
    )
    expected_limits = work_limits.WorkLimits(
        monday, DEPT_ID, date(2026, 10, 4), date(2026, 10, 12)
    )
    expected_reach = rule_map.reach(
        monday,
        monday["policies"],
        local_midnight(date(2026, 10, 4), "UTC"),
        local_midnight(date(2026, 10, 12), "UTC"),
    )
    cap_monday = quota_capacity.DutyCapacity(monday)
    expected_cap_bound = cap_monday.bound(
        P2, quota_min["definition"]["rule"], [s["id"] for s in monday["shifts"][1:]]
    )
    expected_cap_ceiling = opposing_maximum.OpposingMaximum(monday, cap_monday).find(
        quota_min,
        P2,
        local_midnight(date(2026, 10, 5), "UTC"),
        local_midnight(date(2026, 10, 12), "UTC"),
        2,
        3,
        {s["id"]: 1 for s in monday["shifts"][1:]},
    )
    assert expected_cap_ceiling is not None and expected_cap_ceiling[0] == 1

    entries = [
        (s, s["participants"][0], aware(s["start"]), aware(s["end"]))
        for s in monday["shifts"][:3]
    ]
    expected_usage = list(
        person_workload._limit_usage(
            monday,
            max_hours,
            P1,
            entries,
            local_midnight(date(2026, 10, 5), "UTC"),
            local_midnight(date(2026, 10, 12), "UTC"),
        )
    )
    expected_aud_cal = audiences._calendar(monday["organisation"], date(2026, 10, 4))

    for label, variant in (("missing", missing), ("none", explicit_none)):
        check = validation.evaluate(variant, explain_findings=True)
        assert check == expected_check, label
        summary = rota_summary.rota_summary(check, variant["shifts"])
        assert summary == expected_summary, label
        assert (
            rota_summary.fix_list(
                rota_summary.with_fix_list_context(check, variant),
                summary,
            )
            == expected_fix
        ), label
        assert finding_causes.quota_shortfalls(variant) == expected_shortfalls, label
        assert fairness.goal_reports(variant) == expected_goals, label
        assert (
            fairness.turn_periods(variant, {"turn_period": "week"}) == expected_turns
        ), label
        assert (
            fairness_distribution.bucket_of(
                variant, {"distribution_period": "week"}, date(2026, 10, 4)
            )
            == expected_bucket
        ), label
        assert (
            fill_priority.allocation_week(variant, variant["shifts"][0])
            == expected_alloc_week
        ), label
        assert (
            generation.preference_window(
                variant,
                {"definition": {"rule": {"balance_window": "week"}}},
                variant["shifts"][0],
            )
            == expected_pref
        ), label
        assert (
            staffing_selection.selected_tier(
                variant,
                selection_rule,
                variant["shifts"][0],
                aware(variant["shifts"][0]["start"]),
                aware(variant["shifts"][0]["end"]),
            )
            == expected_tier
        ), label
        assert quotas.applicable_policies(variant) == expected_quotas, label
        ctx = conditions._rule_context(
            copy.deepcopy(variant), variant["shifts"][0], variant["shifts"][0]["start"]
        )
        assert ctx == expected_ctx, label
        limits = work_limits.WorkLimits(
            variant, DEPT_ID, date(2026, 10, 4), date(2026, 10, 12)
        )
        assert limits.week_start == expected_limits.week_start == DEFAULT_WEEK_START, (
            label
        )
        assert (
            rule_map.reach(
                variant,
                variant["policies"],
                local_midnight(date(2026, 10, 4), "UTC"),
                local_midnight(date(2026, 10, 12), "UTC"),
            )
            == expected_reach
        ), label
        cap_variant = quota_capacity.DutyCapacity(variant)
        assert (
            cap_variant.bound(
                P2,
                quota_min["definition"]["rule"],
                [s["id"] for s in variant["shifts"][1:]],
            )
            == expected_cap_bound
        ), label
        cap_ceiling = opposing_maximum.OpposingMaximum(variant, cap_variant).find(
            quota_min,
            P2,
            local_midnight(date(2026, 10, 5), "UTC"),
            local_midnight(date(2026, 10, 12), "UTC"),
            2,
            3,
            {s["id"]: 1 for s in variant["shifts"][1:]},
        )
        assert cap_ceiling == expected_cap_ceiling, label
        v_entries = [
            (s, s["participants"][0], aware(s["start"]), aware(s["end"]))
            for s in variant["shifts"][:3]
        ]
        assert (
            list(
                person_workload._limit_usage(
                    variant,
                    max_hours,
                    P1,
                    v_entries,
                    local_midnight(date(2026, 10, 5), "UTC"),
                    local_midnight(date(2026, 10, 12), "UTC"),
                )
            )
            == expected_usage
        ), label
        assert (
            audiences._calendar(variant["organisation"], date(2026, 10, 4))
            == expected_aud_cal
        ), label
        shared_snap = person_card._rules_snapshot_from_shared(
            variant,
            {k: [] for k in person_card._PERIOD_KEYS},
            date(2026, 10, 4),
            variant["people"][P1],
        )
        assert shared_snap["organisation"]["week_start"] == DEFAULT_WEEK_START, label

    assert monday == monday_before
    assert missing == missing_before
    assert explicit_none == none_before


def test_both_schedulers_without_week_start_match_monday():
    # Sun Oct 4 and Mon Oct 5: with max 1 duty per calendar week and 1 person:
    # - Monday week_start=0 splits Sun and Mon -> BOTH filled (2 additions, feasible)
    # - Sunday week_start=6 puts both in one week -> only 1 filled (non-vacuous!)
    shifts = [
        _shift(
            "s-sun", "2026-10-04T08:00:00+00:00", "2026-10-04T14:00:00+00:00", people=[]
        ),
        _shift(
            "s-mon", "2026-10-05T08:00:00+00:00", "2026-10-05T14:00:00+00:00", people=[]
        ),
    ]
    policies = [
        _policy(
            "00000000-0000-4000-8000-000000004686",
            {"kind": "max_duties", "window": "week", "maximum": 1},
            name="One duty per week",
        ),
        _policy(
            "00000000-0000-4000-8000-000000004687",
            {"kind": "max_hours", "window": "week", "hours": 8},
            name="Eight hours per week",
        ),
    ]
    data = _snapshot(shifts, policies, people_ids=(P1,))
    monday, missing, explicit_none = _variants(data)
    sunday = copy.deepcopy(data)
    sunday["organisation"]["week_start"] = 6

    for engine in (cp_sat_generate, greedy_generate):
        expected = finished_run(
            engine, monday, additions=2, ends=COMPLETE, case="monday"
        )
        for label, variant in (("missing", missing), ("none", explicit_none)):
            before = copy.deepcopy(variant)
            actual = finished_run(
                engine, variant, additions=2, ends=COMPLETE, case=label
            )
            assert actual["status"] == expected["status"], label
            assert actual["additions"] == expected["additions"], label
            assert variant == before, label
        sunday_result = engine(
            copy.deepcopy(sunday),
            2 if engine is cp_sat_generate else 60,
            deterministic=True,
        )
        assert len(sunday_result["additions"]) < 2


def test_published_reports_without_week_start_match_monday():
    person = "00000000-0000-0000-0000-000000000001"
    # Starts Thu 2026-10-01 so Monday=0 differs from begin.weekday()=3.
    base = {
        "metric_version": "scheduled-v3",
        "timezone": "UTC",
        "week_start": 0,
        "input_revision": 1,
        "availability_revision": 1,
        "workspace": {
            "name": "Synthetic report rota",
            "starts_on": "2026-10-01",
            "ends_on": "2026-10-12",
            "status": "published",
        },
        "people": {person: {"display_name": "Synthetic Staff"}},
        "locations": {"l1": {"name": "Room 1"}},
        "services": {},
        "overtime_offered_intervals": {person: []},
        "shifts": [
            {
                "id": "s-sun",
                "cancelled": False,
                "location_id": "l1",
                "attributes": {},
                "start": "2026-10-04T08:00:00+00:00",
                "end": "2026-10-04T12:00:00+00:00",
                "service_ids": [],
                "type_snapshot": {"name": "Day", "definition": {"fields": []}},
                "participants": [
                    {
                        "person_id": person,
                        "start": "2026-10-04T08:00:00+00:00",
                        "end": "2026-10-04T12:00:00+00:00",
                    }
                ],
            },
            {
                "id": "s-mon",
                "cancelled": False,
                "location_id": "l1",
                "attributes": {},
                "start": "2026-10-05T08:00:00+00:00",
                "end": "2026-10-05T12:00:00+00:00",
                "service_ids": [],
                "type_snapshot": {"name": "Day", "definition": {"fields": []}},
                "participants": [
                    {
                        "person_id": person,
                        "start": "2026-10-05T08:00:00+00:00",
                        "end": "2026-10-05T12:00:00+00:00",
                    }
                ],
            },
        ],
    }
    missing = {k: v for k, v in copy.deepcopy(base).items() if k != "week_start"}
    explicit_none = {**copy.deepcopy(base), "week_start": None}

    expected_breakdown = {
        k: v
        for k, v in reports.workload_breakdown(base, grouping="week").items()
        if k != "as_of"
    }
    assert [row["period_start"] for row in expected_breakdown["rows"]] == [
        "2026-10-01",
        "2026-10-05",
    ]
    expected_print = reports.schedule_print(
        base, 1, True, layout="week", stylesheet_url="/print.css"
    )

    for label, variant in (("missing", missing), ("none", explicit_none)):
        before = copy.deepcopy(variant)
        actual_breakdown = {
            k: v
            for k, v in reports.workload_breakdown(variant, grouping="week").items()
            if k != "as_of"
        }
        assert actual_breakdown == expected_breakdown, label
        assert (
            reports.schedule_print(
                variant, 1, True, layout="week", stylesheet_url="/print.css"
            )
            == expected_print
        ), label
        assert variant == before, label

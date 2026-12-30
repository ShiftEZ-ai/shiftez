"""One synthetic schedule must retain the same facts in every projection."""
import csv
from datetime import date
import io

import pytest

from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import fairness
from packages.domain import reports, schedule_export, schedule_facts
from packages.domain.schedule_facts import canonical_schedule_facts, session_facts, session_units
from .export_layout_support import run as run_client


P1, P2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"


def _snapshot(*, include_organisation=True):
    participant = {"id": "a1", "person_id": P1, "start": "2026-10-05T08:00:00+00:00",
                   "end": "2026-10-05T16:00:00+00:00", "participation": "supervisor",
                   "team_lead": True, "overtime": False,
                   "segments": [{"start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00"},
                                {"start": "2026-10-05T12:01:00+00:00", "end": "2026-10-05T16:00:00+00:00"}]}
    closed = {"id": "closed", "assignment_type_id": "type", "type_snapshot": {"name": "Virtual clinic",
              "definition": {"session_units": 2, "fields": []}}, "service_ids": ["virtual"], "location_id": "room",
              "start": "2026-10-06T08:00:00+00:00", "end": "2026-10-06T16:00:00+00:00", "closed": True,
              "attributes": {},
              "participants": [{k: v for k, v in {**participant, "id": "a2", "start": "2026-10-06T08:00:00+00:00",
                                  "end": "2026-10-06T16:00:00+00:00"}.items() if k != "segments"}]}
    snap = {"metric_version": reports.METRIC_VERSION, "timezone": "UTC", "week_start": 0,
            "input_revision": 1, "availability_revision": 1, "overtime_offered_intervals": {},
            "workspace": {"id": "ws", "name": "Synthetic", "department_id": "dept", "status": "draft",
                          "starts_on": "2026-10-05", "ends_on": "2026-10-12"},
            "people": {P1: {"display_name": "Alpha"}, P2: {"display_name": "Beta"}},
            "services": {"virtual": {"name": "Remote", "mode": "virtual"}},
            "locations": {"room": {"name": "Room"}}, "types": {"type": {"department_id": "dept"}},
            "policies": ({"id": "closure", "status": "active", "department_id": "dept",
                          "definition": {"scope": {}, "rule": {"kind": "absence_closure",
                          "exclude_from_workload_targets": False}}},),
            "shifts": [{"id": "open", "assignment_type_id": "type", "type_snapshot": {"name": "Clinic",
                       "definition": {"session_units": 2, "fields": []}}, "service_ids": ["virtual"],
                       "location_id": "room", "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T16:00:00+00:00",
                       "attributes": {}, "required": 2, "available": 1, "participants": [participant, {"id": "a3",
                       "person_id": P2, "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T16:00:00+00:00",
                       "overtime": False, "participation": "trainee", "supervisor_person_id": P1}]}, closed]}
    if include_organisation:
        snap["organisation"] = {"timezone": "UTC", "id": "org"}
    return snap


@pytest.mark.parametrize("include_organisation", [True, False], ids=["with-organisation", "timezone-only"])
def test_canonical_facts_are_unchanged_by_export_projection_or_cell_expansion(client_modules, include_organisation):
    snapshot = _snapshot(include_organisation=include_organisation)
    facts = canonical_schedule_facts(snapshot)
    assert [f["id"] for f in facts] == ["open", "closed"]
    assert [(f["units"], f["open"], f["state"], f["draft"], f["counts_in_workload"]) for f in facts] == [
        (2, 1, "scheduled", True, True),
        (2, 0, "closed", True, True),
    ]
    assert facts[0]["virtual"] is True
    assert len(facts[0]["participants"][0]["presence_intervals"]) == 2
    assert facts[0]["supervision"]["supervisor_count"] == 1

    # These are the API viewer's session facts and the Insights drill-down's
    # counted rows. Both must retain the closed session covered by policy.
    viewer_rows = [(f["id"], f["state"], f["units"]) for f in facts]
    drilldown_rows = [
        (f["id"], p["person_id"], f["units"])
        for f in facts if f["counts_in_workload"]
        for p in f["participants"] if p["person_id"] == P1
    ]
    assert viewer_rows == [("open", "scheduled", 2), ("closed", "closed", 2)]
    assert drilldown_rows == [("open", P1, 2), ("closed", P1, 2)]

    # Workload, breakdown, print HTML, assignments CSV, and tabular schedule export
    # must all handle policy-counted closed shifts consistently — with or without top-level organisation.
    workload = reports.workload(snapshot)
    assert {row["person_id"]: row["assignments"] for row in workload["rows"]} == {P1: 2, P2: 1}
    assert {row["person_id"]: row["session_units"] for row in workload["rows"]} == {P1: 4, P2: 2}
    assert {row["person_id"]: row["lead_turns"] for row in workload["rows"]} == {P1: 2, P2: 0}

    breakdown = reports.workload_breakdown(snapshot, grouping="week")
    assert {row["person_id"]: row["assignments"] for row in breakdown["rows"]} == {P1: 2, P2: 1}
    assert {row["person_id"]: row["session_units"] for row in breakdown["rows"]} == {P1: 4, P2: 2}

    html = reports.schedule_print(snapshot, 1, True, layout="week", stylesheet_url="/print.css")
    assert html.count("Virtual clinic") == 1
    assert '<tr class="print-closed">' in html
    assert '<span class="print-status">(Closed)</span>' in html
    assert "style=" not in html

    assign_rows = list(csv.DictReader(io.StringIO(reports.assignments_csv(snapshot, "pub-1", 1).lstrip("\ufeff"))))
    assert {row["shift_id"] for row in assign_rows} == {"open", "closed"}
    assert [row["shift_id"] for row in assign_rows if row["person"] == "Alpha"] == ["open", "open", "closed"]

    # Policy-counted presence_rows retains the participant row with Closed status, including under person filter.
    counted_rows = list(schedule_export.presence_rows(
        snapshot["shifts"], {P1: "Alpha", P2: "Beta"}, {"room": "Room"}, {"virtual": "Remote"}, "UTC",
        snapshot=snapshot,
    ))
    closed_counted = [row for row in counted_rows if row.cells[1] == "closed"]
    assert len(closed_counted) == 1
    assert closed_counted[0].cells[5] == "Closed"
    assert closed_counted[0].cells[8] == "Alpha"
    assert closed_counted[0].cells[19] == 2
    assert type(closed_counted[0].cells[19]) is int

    p1_counted_rows = list(schedule_export.presence_rows(
        snapshot["shifts"], {P1: "Alpha", P2: "Beta"}, {"room": "Room"}, {"virtual": "Remote"}, "UTC",
        person_id=P1, snapshot=snapshot,
    ))
    assert {row.cells[1] for row in p1_counted_rows} == {"open", "closed"}
    assert {row.cells[5] for row in p1_counted_rows if row.cells[1] == "closed"} == {"Closed"}

    # Without a counting closure policy, closed shifts still emit a closed session row with no participants.
    uncounted_rows = list(schedule_export.presence_rows(
        snapshot["shifts"], {P1: "Alpha", P2: "Beta"}, {"room": "Room"}, {"virtual": "Remote"}, "UTC",
    ))
    assert {row.cells[1] for row in uncounted_rows} == {"open", "closed"}
    assert {row.cells[5] for row in uncounted_rows} == {"Scheduled", "Closed"}
    assert [row.cells[8] for row in uncounted_rows if row.cells[1] == "closed"] == [""]
    assert {row.cells[19] for row in uncounted_rows} == {2}
    csv_rows = list(csv.reader(io.StringIO(schedule_export.schedule_csv(counted_rows, "day").decode())))
    assert {cell for row in csv_rows[1:] for cell in row if cell in {"open", "closed"}} == {"open", "closed"}
    assert {row[4] for row in csv_rows[1:]} == {"Scheduled", "Closed"}
    assert {row[18] for row in csv_rows[1:]} == {"2"}

    client = run_client(
        client_modules,
        """
        const people = Object.values(input.people);
        const ctx = {
            me: {organisation: {timezone: input.timezone, week_start: 0}, department: {}},
            catalogues: {
                people, services: Object.values(input.services), locations: Object.values(input.locations),
                assignment_types: [], categories: [], memberships: [], tags: [], tag_members: [],
            },
        };
        const data = {workspace: {id: input.workspace.id, status: input.workspace.status, validation: null}, shifts: input.shifts};
        const paper = buildPrintData(ctx, data, {
            mode: 'week', days: input.days, weekStart: 0,
            label: {parts: ['full'], honorific: 'none'}, checks: false,
        });
        return paper.sessions.map(s => ({id: s.id, units: s.session_units, closed: !!s.closed}));
        """,
        {**snapshot, "days": ["2026-10-05", "2026-10-06"]},
        buildPrintData="schedule_print",
    )
    assert client == [
        {"id": "open", "units": 2, "closed": False},
        {"id": "closed", "units": 2, "closed": True},
    ]


def test_fairness_sessions_and_live_exports_include_policy_counted_closed_shifts_in_force_and_archived(h):
    """Regression for #5393 + live publication reports/exports across in-force and archived rotas."""
    person = h.seed["people"][0]
    double_type = h.configure("assignment_types", {
        "name": "Synthetic Double Clinic",
        "starts_on": "2020-01-01",
        "definition": {"session_units": 2.0, "session_unit_basis": "fixed"},
    })["record"]["id"]
    h.policy({"kind": "absence_closure", "exclude_from_workload_targets": False})
    workload_policy = h.policy({
        "kind": "balance_goal",
        "metric": "workload",
        "aim": "workload_spread",
        "period": "rota",
        "share_by": "equal",
    }, severity="advisory")

    # Pinned test clock is Saturday 2026-10-03 09:00; Friday 2026-10-02 is a worked weekend day.
    w = h.workspace("Closure Parity Rota", "2026-09-28", "2026-10-07")
    created = h.command("coordinator", "shift.create", {
        "workspace_id": w["id"],
        "assignment_type_id": double_type,
        "location_id": h.seed["locations"][0],
        "service_ids": [h.seed["services"][0]],
        "start": "2026-10-02T08:00:00+02:00",
        "end": "2026-10-02T12:00:00+02:00",
        "participants": [{"person_id": person, "start": "2026-10-02T08:00:00+02:00",
                          "end": "2026-10-02T12:00:00+02:00"}],
    }, revision=w["revision"])
    closed_shift_id = created["shift_id"]
    w = created["workspace"]
    w = h.command("coordinator", "shift.action", {
        "workspace_id": w["id"],
        "shift_ids": [closed_shift_id],
        "action": "cancel",
        "reason": "Usual clinician unavailable",
    }, revision=w["revision"])["workspace"]
    published = h.publish(w)
    pub_id = published["publication_id"]
    pub_ws = published["workspace"]

    goals = h.get("coordinator", f"/api/fairness/goals?workspace_id={w['id']}")["goals"]
    goal_id = next(g["goal_id"] for g in goals if g["policy_id"] == workload_policy["id"])

    period = "starts_on=2026-09-28&ends_on=2026-10-08"

    def assert_all_four_metrics(stage: str):
        expected = {
            "duties": 1.0,
            "hours": 4.0,
            "weekends": 1.0,
            "workload": 4.0,
        }
        for metric, expected_value in expected.items():
            extra = f"&workspace_id={w['id']}&goal_id={goal_id}" if metric == "workload" else ""
            body = h.get("coordinator", f"/api/fairness/sessions?person_id={person}&metric={metric}&{period}{extra}")
            assert body["metric_value"] == expected_value, (stage, metric, body)
            assert body["total"] == 1, (stage, metric, body)
            session_ids = [s["shift_id"] for pub in body["publications"] for s in pub["sessions"]]
            assert session_ids == [closed_shift_id], (stage, metric, body)

            # Also verify direct service invocation of fairness.sessions().
            with transaction(h.app.state.engine) as db:
                actor = Actor(
                    identity_id="test-coord",
                    organisation_id=h.seed["organisation_id"],
                    department_id=h.seed["department_id"],
                    roles=frozenset({"coordinator"}),
                    person_id=None,
                    display_name="Synthetic Coordinator",
                    session_id="test-session",
                )
                svc = fairness.sessions(
                    db, actor, person, metric=metric,
                    starts_on=date(2026, 9, 28), ends_on=date(2026, 10, 8),
                    workspace_id=w["id"] if metric == "workload" else None,
                    goal_id=goal_id if metric == "workload" else None,
                )
            assert svc["metric_value"] == expected_value, (stage, "service", metric, svc)
            assert svc["total"] == 1, (stage, "service", metric, svc)
            assert [s["shift_id"] for pub in svc["publications"] for s in pub["sessions"]] == [closed_shift_id]

    # 1. In-force published rota: all 4 metrics in GET /api/fairness/sessions and fairness.sessions().
    assert_all_four_metrics("in-force")

    # 2. Live publication report & export endpoints must agree on the counted closed shift.
    report_json = h.get("coordinator", f"/api/reports/{pub_id}?format=json")
    assert {r["person_id"]: (r["assignments"], r["scheduled_hours"], r["session_units"]) for r in report_json["rows"]} == {
        person: (1, 4.0, 2.0),
    }

    breakdown_json = h.get("coordinator", f"/api/reports/{pub_id}?format=json&grouping=week")
    assert {r["person_id"]: (r["assignments"], r["scheduled_hours"], r["session_units"]) for r in breakdown_json["rows"]} == {
        person: (1, 4.0, 2.0),
    }

    print_html = h.client("coordinator").get(f"/api/reports/{pub_id}?format=print&layout=week&on=2026-10-02")
    assert print_html.status_code == 200
    assert "Synthetic Double Clinic" in print_html.text
    assert '<span class="print-status">(Cancelled)</span>' in print_html.text

    assign_resp = h.client("coordinator").get(f"/api/reports/{pub_id}?format=assignments")
    assert assign_resp.status_code == 200
    assign_rows = list(csv.DictReader(io.StringIO(assign_resp.text.lstrip("\ufeff"))))
    assert [r["shift_id"] for r in assign_rows] == [closed_shift_id]
    assert assign_rows[0]["session_units"] == "2"

    person_wl = h.get("coordinator", f"/api/people/{person}/workload?on=2026-10-02")
    this_rota = next(p for p in person_wl["periods"] if p["key"] == "this_rota")
    assert this_rota["totals"]["duties"] == 1
    assert this_rota["totals"]["hours"] == 4.0
    assert this_rota["totals"]["session_units"] == 2.0

    pub_export = h.client("coordinator").post("/api/schedule/export", json={
        "source": {
            "kind": "published",
            "id": pub_id,
            "sequence": published["sequence"],
            "current": True,
            "in_force_until": "2026-10-07",
        },
        "format": "csv",
        "grouping": "day",
        "range": {"start": "2026-09-28", "end": "2026-10-07"},
    })
    assert pub_export.status_code == 200, pub_export.text
    exported_rows = list(csv.DictReader(io.StringIO(pub_export.text.lstrip("\ufeff"))))
    assert [r["Session ID"] for r in exported_rows] == [closed_shift_id]
    assert exported_rows[0]["Status"] == "Cancelled"
    assert exported_rows[0]["Person"] != ""
    assert exported_rows[0]["Session units"] == "2"

    # 3. Archive the published rota (Friday 2026-10-02 was worked): all 4 metrics must STILL match!
    h.command("coordinator", "workspace.archive", {"reason": "Archive worked rota for parity test"},
              pub_ws["id"], pub_ws["revision"])
    assert_all_four_metrics("archived")


def test_schedule_facts_units_counts_capacity_and_presence_rows_hot_loop(monkeypatch):
    # session_units: explicit None in definition falls back to shift.session_units then 1;
    # guards non-finite floats; rounds before integer check (1.99999 -> int(2)).
    assert session_units({"type_snapshot": {"definition": {"session_units": None}}, "session_units": 3}) == 3
    assert type(session_units({"type_snapshot": {"definition": {"session_units": None}}, "session_units": 3})) is int
    assert session_units({"type_snapshot": {"definition": {"session_units": None}}}) == 1
    rounded_two = session_units({"type_snapshot": {"definition": {"session_units": 1.99999}}})
    assert rounded_two == 2 and type(rounded_two) is int
    assert session_units({"type_snapshot": {"definition": {"session_units": float("nan")}}}) == 1
    assert session_units({"type_snapshot": {"definition": {"session_units": float("inf")}}}) == 1
    assert session_units({"type_snapshot": {"definition": {"session_units": float("-inf")}}}) == 1
    assert session_units({"type_snapshot": {"definition": {"session_units": 1.5}}}) == 1.5

    # counts_in_workload when snapshot is None: False for closed/cancelled, True for active.
    assert session_facts({"id": "c1", "closed": True})["counts_in_workload"] is False
    assert session_facts({"id": "c2", "cancelled": True})["counts_in_workload"] is False
    assert session_facts({"id": "a1"})["counts_in_workload"] is True

    # _capacity aggregates ALL coverage rows for a shift_id (not just the first), skips cancelled rows,
    # respects places_needed/places_open/places_filled, uncapped overfill, and SCOPED_COVERAGE_GAP.
    validation = {
        "coverage": [
            {"shift_id": "multi", "status": "cancelled", "required": 9, "available_eligible": 0},
            {"shift_id": "multi", "status": "covered", "required": 2, "available_eligible": 3,
             "places_needed": 2, "places_filled": 2, "places_open": 0},
            {"shift_id": "multi", "status": "gap", "required": 2, "available_eligible": 2,
             "places_needed": 2, "places_filled": 1, "places_open": 1},
            {"shift_id": "overfilled", "status": "covered", "required": 2, "available_eligible": 7,
             "places_needed": 2, "places_filled": 2, "places_open": 0},
            {"shift_id": "cancelled_only", "status": "cancelled", "required": 3, "available_eligible": 0},
        ],
        "findings": [
            {"code": "SCOPED_COVERAGE_GAP", "severity": "error",
             "detail": {"affected_shift_ids": ["pooled"], "required": 3, "available": 1}},
        ],
    }
    multi_fact = session_facts({"id": "multi"}, validation=validation)
    assert (multi_fact["required"], multi_fact["available"], multi_fact["open"], multi_fact["over"]) == (2, 1, 1, 0)

    over_fact = session_facts({"id": "overfilled"}, validation=validation)
    assert (over_fact["required"], over_fact["available"], over_fact["open"], over_fact["over"]) == (2, 7, 0, 5)

    cancelled_fact = session_facts({"id": "cancelled_only", "required": 3}, validation=validation)
    assert (cancelled_fact["required"], cancelled_fact["available"], cancelled_fact["open"], cancelled_fact["over"]) == (0, 0, 0, 0)

    pooled_fact = session_facts({"id": "pooled"}, validation=validation)
    assert (pooled_fact["required"], pooled_fact["available"], pooled_fact["open"], pooled_fact["over"]) == (3, 1, 2, 0)

    # presence_rows must NOT eagerly call session_facts(shift) and must clean unit numbers.
    def _forbidden(*args, **kwargs):
        raise AssertionError("presence_rows must not invoke full session_facts in its hot loop")

    monkeypatch.setattr(schedule_facts, "session_facts", _forbidden)
    shift = {
        "id": "s1",
        "assignment_type_id": "type",
        "type_snapshot": {"name": "Clinic", "definition": {"session_units": 1.99999}},
        "service_ids": ["svc"],
        "location_id": "room",
        "start": "2026-10-05T08:00:00+00:00",
        "end": "2026-10-05T12:00:00+00:00",
        "participants": [{
            "id": "a1", "person_id": P1,
            "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00",
        }],
    }
    rows = list(schedule_export.presence_rows([shift], {P1: "Alpha"}, {"room": "Room"}, {"svc": "Clinic"}, "UTC"))
    assert len(rows) == 1
    assert rows[0].cells[5] == "Scheduled"
    assert rows[0].cells[19] == 2 and type(rows[0].cells[19]) is int

"""One synthetic schedule must retain the same facts in every projection."""
import csv
import io

from packages.domain import reports, schedule_export
from packages.domain.schedule_facts import canonical_schedule_facts
from .export_layout_support import run as run_client


P1, P2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"


def _snapshot():
    participant = {"id": "a1", "person_id": P1, "start": "2026-10-05T08:00:00+00:00",
                   "end": "2026-10-05T16:00:00+00:00", "participation": "supervisor",
                   "team_lead": True,
                   "segments": [{"start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T12:00:00+00:00"},
                                {"start": "2026-10-05T12:01:00+00:00", "end": "2026-10-05T16:00:00+00:00"}]}
    closed = {"id": "closed", "assignment_type_id": "type", "type_snapshot": {"name": "Virtual clinic",
              "definition": {"session_units": 2, "fields": []}}, "service_ids": ["virtual"], "location_id": "room",
              "start": "2026-10-06T08:00:00+00:00", "end": "2026-10-06T16:00:00+00:00", "closed": True,
              "participants": [{k: v for k, v in {**participant, "id": "a2", "start": "2026-10-06T08:00:00+00:00",
                                  "end": "2026-10-06T16:00:00+00:00"}.items() if k != "segments"}]}
    return {"metric_version": reports.METRIC_VERSION, "timezone": "UTC", "week_start": 0,
            "input_revision": 1, "availability_revision": 1, "overtime_offered_intervals": {},
            "organisation": {"timezone": "UTC", "id": "org"},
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
                       "required": 2, "available": 1, "participants": [participant, {"id": "a3", "person_id": P2,
                       "start": "2026-10-05T08:00:00+00:00", "end": "2026-10-05T16:00:00+00:00",
                       "participation": "trainee", "supervisor_person_id": P1}]}, closed]}


def test_canonical_facts_are_unchanged_by_export_projection_or_cell_expansion(client_modules):
    snapshot = _snapshot()
    facts = canonical_schedule_facts(snapshot)
    assert [f["id"] for f in facts] == ["open", "closed"]
    assert [(f["units"], f["open"], f["state"], f["draft"]) for f in facts] == [(2, 1, "scheduled", True), (2, 0, "closed", True)]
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

    workload = reports.workload(snapshot)
    assert {row["person_id"]: row["assignments"] for row in workload["rows"]} == {P1: 2, P2: 1}
    assert {row["person_id"]: row["session_units"] for row in workload["rows"]} == {P1: 4, P2: 2}
    html = reports.schedule_print(snapshot, 1, True, layout="week", stylesheet_url="/print.css")
    assert html.count("Virtual clinic") == 1
    rows = list(schedule_export.presence_rows(snapshot["shifts"], {P1: "Alpha", P2: "Beta"}, {"room": "Room"},
                                              {"virtual": "Remote"}, "UTC"))
    assert {row.cells[1] for row in rows} == {"open", "closed"}
    assert {row.cells[5] for row in rows} == {"Scheduled", "Closed"}
    assert {row.cells[19] for row in rows} == {2}
    csv_rows = list(csv.reader(io.StringIO(schedule_export.schedule_csv(rows, "day").decode())))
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

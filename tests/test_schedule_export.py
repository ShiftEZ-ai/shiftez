"""Schedule downloads keep the selected source, its visible duties and its audit boundary."""
from collections import Counter
import copy
import csv
import re
from datetime import date, datetime, timedelta, timezone
from io import BytesIO, StringIO
from urllib.parse import unquote
from xml.etree import ElementTree as ET
from zipfile import ZipFile
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain import schedule_export as files
from packages.domain.input_manifest import FORMAT
from packages.domain.validation import ENGINE_VERSION, check_contracts
from . import once_a_minute
from .clock_support import freeze_clock
from .conftest import TEST_PASSWORD
from .governance_support import add_department_people, identity
from .test_organisation_isolation import OTHER, tenants
from .test_postgres_roles import runtime  # noqa: F401 (used by the tenant fixture)


def draft_source(workspace):
    return {"kind": "draft", "id": workspace["id"], "revision": workspace["revision"]}


def published_source(h, publication_id):
    value = h.get("coordinator", f"/api/publications/{publication_id}")["publication"]
    return {"kind": "published", "id": publication_id, "sequence": value["sequence"], "current": value["current"],
            "in_force_until": value["effective_until"] or value["ends_on"]}


def download(h, role, source, *, status=200, **scope):
    response = h.client(role).post(s.SCHEDULE_EXPORT_PATH, json={
        "source": source, "format": "csv", "grouping": "day", **scope,
    })
    assert response.status_code == status, response.text
    if status != 200:
        assert "content-disposition" not in response.headers
        assert response.json()["error"]["code"]
    return response


def csv_rows(response):
    assert response.headers["content-type"] == "text/csv; charset=utf-8"
    assert response.content.startswith(b"\xef\xbb\xbf") and response.content.endswith(b"\r\n")
    return list(csv.DictReader(StringIO(response.content.decode("utf-8-sig"), newline="")))


def coverage_of(row):
    """Its head says when the check is not current. None: a file without the column."""
    return next((value for name, value in row.items() if name.startswith("Coverage")), None)


def workbook_rows(content):
    # Follow the actual OPC relationships and require all strings to be inline, including hostile labels.
    with ZipFile(BytesIO(content)) as workbook:
        assert workbook.testzip() is None
        types = ET.fromstring(workbook.read("[Content_Types].xml"))
        declared = {part.attrib["PartName"] for part in types.findall("{*}Override")}
        root_links = list(ET.fromstring(workbook.read("_rels/.rels")))
        assert len(root_links) == 1 and root_links[0].attrib["Type"].endswith("/officeDocument")
        book_path = root_links[0].attrib["Target"]
        assert declared >= {"/" + book_path}
        sheets = ET.fromstring(workbook.read(book_path)).findall(".//{*}sheet")
        links = ET.fromstring(workbook.read("xl/_rels/workbook.xml.rels"))
        assert all(link.attrib["Type"].endswith(("/worksheet", "/styles")) and "TargetMode" not in link.attrib for link in links)
        paths = {link.attrib["Id"]: "xl/" + link.attrib["Target"] for link in links}
        styled = "xl/styles.xml" in workbook.namelist()
        assert (["xl/styles.xml"] if styled else []) == [p for p in paths.values() if p.endswith("styles.xml")]
        formats = [f.attrib["formatCode"].replace("\\", "") for f in ET.fromstring(workbook.read("xl/styles.xml")).findall(".//{*}numFmt")] if styled else []
        assert set(workbook.namelist()) == {"[Content_Types].xml", "_rels/.rels", book_path,
                                              "xl/_rels/workbook.xml.rels", *paths.values()}
        result = {}
        for sheet in sheets:
            rel_id = next(value for key, value in sheet.attrib.items() if key.endswith("}id"))
            path = paths[rel_id]
            assert "/" + path in declared
            root = ET.fromstring(workbook.read(path))
            assert not root.findall(".//{*}f") and not root.findall(".//{*}hyperlink")
            rows = []
            for row in root.findall(".//{*}row"):
                values = []
                for cell in row:
                    if cell.attrib.get("t") == "inlineStr":
                        values.append(cell.find("{*}is/{*}t").text or "")
                    else:
                        assert set(cell.attrib) <= {"r", "s"}
                        value = cell.find("{*}v").text
                        if style := int(cell.attrib.get("s", 0)):  # a date or a local time, as its format shows it
                            at = datetime(1899, 12, 30) + timedelta(seconds=round(float(value) * 86400))
                            value = at.strftime(formats[style - 1].replace("yyyy", "%Y").replace("hh:mm", "%H:%M").replace("mm", "%m").replace("dd", "%d"))
                        values.append(value)
                rows.append(values)
            result[sheet.attrib["name"]] = [dict(zip(rows[0], cells)) for cells in rows[1:]]
        return result


def as_in_workbook(rows):
    """CSV rows as the workbook shows them: the same values, each instant by the department's clock without its offset."""
    return [{k: v[:16].replace("T", " ") if k in files.TIME_COLUMNS else v for k, v in row.items()} for row in rows]


def events(h):
    with transaction(h.app.state.engine) as db:
        return list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "schedule.export")
                               .order_by(m.AuditEvent.seq)))


def test_workbook_and_grouped_csv_share_one_scoped_presence_projection(h):
    people = h.seed["people"]
    arabic = 'عيادة "& < >"'
    hostile = '  ＝1+1'
    with transaction(h.app.state.engine, write=True) as db:
        for pid, label in zip(people, ("Zulu", "Alpha", hostile)):
            db.get(m.Person, pid).display_name = label
            db.get(m.Person, pid).work_phone = "Synthetic private contact"
        db.get(m.Service, h.seed["services"][0]).name = arabic
        db.get(m.Service, h.seed["services"][1]).name = "Alpha service"
    duty_type = h.configure("assignment_types", {
        "name": "Synthetic shared duty", "starts_on": "2020-01-01",
        "definition": {"allow_shared_services": True, "shared_duty_reason": "Synthetic shared coverage",
                       "fields": [{"key": "note", "label": "Plan note", "kind": "text",
                                   "visibility": "planners", "export": True}]},
    })["record"]["id"]
    workspace = h.workspace('فريق " / \\ sample\r\nX-Example: value · swap week')
    start, end = "2026-10-04T08:00:00+03:00", "2026-10-04T12:00:00+03:00"
    made = h.command("coordinator", "shift.create", {
        "workspace_id": workspace["id"], "assignment_type_id": duty_type,
        "location_id": h.seed["locations"][0], "service_ids": list(h.seed["services"]),
        "start": start, "end": end, "attributes": {"note": "Synthetic private custom field"}, "participants": [
            {"person_id": people[0], "start": start, "end": end, "segments": [
                {"start": start, "end": "2026-10-04T09:00:00+03:00"},
                {"start": "2026-10-04T11:00:00+03:00", "end": end},
            ]},
            {"person_id": people[1], "start": start, "end": end},
        ],
    }, revision=workspace["revision"])
    multi = made["shift_id"]
    earlier_service = h.shift(made["workspace"], "2026-10-05T08:00:00+03:00", "2026-10-05T12:00:00+03:00",
                              people=[people[2]], service=1)
    open_shift = h.shift(earlier_service["workspace"], "2026-10-06T08:00:00+03:00", "2026-10-06T12:00:00+03:00",
                         people=[])
    closed = h.shift(open_shift["workspace"], "2026-10-07T08:00:00+03:00", "2026-10-07T12:00:00+03:00")
    workspace = h.command("coordinator", "shift.action", {
        "workspace_id": workspace["id"], "action": "cancel", "shift_ids": [closed["shift_id"]],
        "reason": "Synthetic private cancellation detail",
    }, revision=closed["workspace"]["revision"])["workspace"]

    source = draft_source(workspace)
    reply = download(h, "coordinator", source, format="xlsx", grouping=None)
    assert reply.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert reply.headers["cache-control"] == "private, no-store"
    fallback, encoded = reply.headers["content-disposition"].split("; filename*=UTF-8''")
    assert fallback == 'attachment; filename="rota-draft.xlsx"'
    filename = unquote(encoded)
    assert "فريق-sample" in filename and not set('/\\:"\r\n') & set(filename)
    assert "swap-week" in filename
    assert "x-example" not in reply.headers
    workbook = workbook_rows(reply.content)
    assert list(workbook) == ["Schedule"]
    day = workbook["Schedule"]
    assert list(day[0])[0] == "Date" and list(day[0])[-1] == "Session ID"
    assert Counter(row["Session ID"] for row in day) == Counter({
        multi: 3, earlier_service["shift_id"]: 1, open_shift["shift_id"]: 1, closed["shift_id"]: 1,
    })
    assert [row["Status"] for row in day] == ["Scheduled"] * 4 + ["Unassigned", "Cancelled"]
    assert {row["Services"] for row in day[:3]} == {"Alpha service | " + arabic}
    split = [row for row in day if row["Person"] == "Zulu"]
    zone = ZoneInfo(h.get("coordinator", "/api/me")["organisation"]["timezone"])

    def local(instant):
        return datetime.fromisoformat(instant).astimezone(zone).strftime("%Y-%m-%d %H:%M")

    assert [(row["Presence start"], row["Presence end"], row["Presence interval"]) for row in split] == [
        (local(start), local("2026-10-04T09:00:00+03:00"), "1"),
        (local("2026-10-04T11:00:00+03:00"), local(end), "2"),
    ]
    assert [(row["Reserved start"], row["Reserved end"]) for row in split] == [(local(start), local(end))] * 2
    assert all(row["Person"] == "" for row in day[-2:])
    assert [coverage_of(row) for row in day if row["Status"] == "Cancelled"] == [""]
    assert "Synthetic private" not in repr(workbook)

    expected = [{**row, "Person": "'" + hostile} if row["Person"] == hostile else row for row in day]
    in_order = {}
    for grouping in ("day", "person", "service"):  # the same rows in each order; the sheet has them by day
        in_order[grouping] = as_in_workbook(csv_rows(download(h, "coordinator", source, grouping=grouping)))
        assert sorted(map(str, in_order[grouping])) == sorted(map(str, in_order["day"]))
    assert in_order["day"] == expected
    assert in_order["service"][0]["Session ID"] == earlier_service["shift_id"] and in_order["person"][0]["Person"] == "'" + hostile
    assert [event.detail["row_count"] for event in events(h)] == [6] * 4
    assert all(event.target_id == workspace["id"] for event in events(h))
    assert "Synthetic private" not in repr([event.detail for event in events(h)])


def test_csv_typed_numbers_and_text_stay_distinct():
    values = ("\tplain", "\rfirst\nsecond", "  ＋9", "−2", "-5", -5, 'عطلة "طبيب"')
    row = files.ScheduleExportRow(datetime(2026, 10, 4, tzinfo=timezone.utc), ("", ""), (), values)
    cells = list(csv.reader(StringIO(files.schedule_csv([row], "day").decode("utf-8-sig"), newline="")))[1]
    assert cells == ["'\tplain", "'\rfirst\nsecond", "'  ＋9", "−2", "'-5", "-5", 'عطلة "طبيب"']


def issue_rota(h):
    mine, peer, _ = h.seed["people"]
    workspace = h.workspace("Synthetic published rota")
    both = h.shift(workspace, people=[mine, peer])
    other = h.shift(both["workspace"], "2026-10-06T08:00:00+03:00", "2026-10-06T12:00:00+03:00", people=[peer])
    issued = h.publish(other["workspace"])
    return published_source(h, issued["publication_id"]), issued["workspace"], both["shift_id"], other["shift_id"]


@pytest.fixture
def publication(h):
    return issue_rota(h)


@pytest.mark.parametrize("role", s.ROLE_NAMES)
def test_download_authority_by_source(h, publication, role):
    if role not in h.seed["identities"]:
        identity(h, role, [role])
    source, _, both, other = publication
    draft = h.shift(h.workspace("Synthetic shared draft"), "2026-10-07T08:00:00+03:00",
                    "2026-10-07T12:00:00+03:00")["workspace"]
    download(h, role, draft_source(draft),
             status=200 if role in ("admin", "coordinator", "approver", "programme_lead", "auditor") else 403)
    if role == "staff":
        rows = csv_rows(download(h, role, source))
        assert [row["Session ID"] for row in rows] == [both]
        screen = h.get(role, "/api/schedule/sessions?start=2026-10-04&end=2026-10-11")
        assert [row["Person"] for row in rows] == [screen["people"][h.seed["people"][0]]["display_name"]]
    elif role in ("admin", "coordinator", "approver", "programme_lead", "auditor"):
        rows = csv_rows(download(h, role, source))
        assert Counter(row["Session ID"] for row in rows) == {both: 2, other: 1}
    else:
        download(h, role, source, status=403)


def test_selection_empty_dates_stale_and_staff_id_probes(h, publication):
    source, _, both, other = publication
    mine, peer, unassigned = h.seed["people"]
    limited = download(h, "coordinator", source, shift_ids=[both], person_id=peer,
                       range={"start": "2026-10-04", "end": "2026-10-05"})
    assert [row["Session ID"] for row in csv_rows(limited)] == [both]
    assert csv_rows(download(h, "coordinator", source, shift_ids=[])) == []
    assert csv_rows(download(h, "coordinator", source, person_id=unassigned)) == []
    failures = [
        ("staff", source, {"person_id": peer}, 403),
        ("staff", source, {"shift_ids": [other], "person_id": mine}, 404),
        ("coordinator", source, {"range": {"start": "2026-10-04", "end": "2026-10-05"}, "shift_ids": [other]}, 404),
        ("coordinator", source, {"range": {"start": "2026-10-03", "end": "2026-10-06"}}, 422),
        ("coordinator", source, {"shift_ids": None}, 422),
        ("coordinator", source, {"shift_ids": [both, both]}, 422),
        ("coordinator", source, {"grouping": "list"}, 422),
        ("coordinator", source, {"format": "xlsx"}, 422),
        ("coordinator", source, {"include_colleagues": True}, 422),
        ("staff", {**source, "sequence": source["sequence"] + 1}, {}, 409),
    ]
    for role, target, arguments, status in failures:
        download(h, role, target, status=status, **arguments)
    identity(h, "unlinked", ["staff"])
    download(h, "unlinked", source, status=403)
    identity(h, "unassigned", ["staff"], person=unassigned)
    download(h, "unassigned", {**source, "sequence": source["sequence"] + 1}, status=404)
    assert len(events(h)) == 3


def test_coverage_labels_are_published_and_hidden_from_personal_exports(h, publication):
    source, _, both, other = publication

    team = csv_rows(download(h, "coordinator", source))
    assert {row["Session ID"] for row in team} == {both, other}
    assert {row["Coverage"] for row in team} == {"Covered"}

    personal = csv_rows(download(h, "staff", source))
    assert [row["Session ID"] for row in personal] == [both]
    assert "Coverage" not in personal[0]


def test_published_coverage_exports_a_mandatory_gap_label(h, publication, monkeypatch):
    source, _, both, other = publication
    with transaction(h.app.state.engine) as db:
        validation = copy.deepcopy(db.get(m.Publication, source["id"]).validation)
    target = next(row for row in validation["coverage"] if row["shift_id"] == both)
    validation["coverage"] = [
        {**row, "status": "gap", "required": 3, "available_eligible": 2, "places_open": 1} if row["shift_id"] == both else row
        for row in validation["coverage"]
    ]
    validation["findings"] = [*validation["findings"], {
        "code": "COVERAGE_GAP", "severity": "error", "shift_id": both,
        "start": target["start"], "end": target["end"],
    }]
    from apps.api.services import schedule_export
    monkeypatch.setattr(schedule_export, "_live_validation", lambda *_: (files.coverage_index(validation), ""))
    rows = csv_rows(download(h, "coordinator", source))
    assert {row["Coverage"] for row in rows if row["Session ID"] == both} == {"Mandatory headcount gap"}
    assert {row["Coverage"] for row in rows if row["Session ID"] == other} == {"Covered"}


def test_draft_coverage_requires_a_current_complete_check(h):
    draft = h.shift(h.workspace("Synthetic checked draft"), people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    source = draft_source(checked)
    shift_id = h.detail(checked)["shifts"][0]["id"]

    fresh = csv_rows(download(h, "coordinator", source))
    assert {row["Coverage"] for row in fresh} == {"Covered"}

    with transaction(h.app.state.engine) as db:
        original = copy.deepcopy(db.get(m.Workspace, checked["id"]).validation)
    h.policy({"kind": "min_rest", "hours": 11})
    stale = csv_rows(download(h, "coordinator", source))
    assert {coverage_of(item) for item in stale} == {"Unknown"} and "Coverage" not in stale[0]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, checked["id"]).validation == original
    for mutation in (
        lambda value: {**value, "fingerprint": "0" * 64},
        lambda value: {key: item for key, item in value.items() if key != "_session_parts"},
        lambda value: {**value, "scope": "command_changes"},
        lambda value: {**value, "coverage": [{"shift_id": shift_id, "status": None}]},
    ):
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, checked["id"]).validation = mutation(copy.deepcopy(original))
        assert {coverage_of(item) for item in csv_rows(download(h, "coordinator", source))} == {"Unknown"}
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, checked["id"]).validation = original


def test_current_checked_export_has_batched_database_reads(h):
    draft = h.shift(h.workspace("Synthetic current check"), people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    statements = []

    def observe(conn, cursor, sql, bindings, context, executemany):
        statements.append(sql)

    once_a_minute.listen(h.app.state.engine, observe)
    try:
        response = download(h, "coordinator", draft_source(checked), format="xlsx", grouping=None)
    finally:
        once_a_minute.remove(h.app.state.engine, observe)
    assert len(statements) < 80, f"One current-check download made {len(statements)} SQL statements"
    assert [len(rows) for rows in workbook_rows(response.content).values()] == [1]


def test_coverage_does_not_hide_a_gap_from_an_unrelated_error(h, publication):
    source, _, shift_id, _ = publication
    with transaction(h.app.state.engine) as db:
        validation = copy.deepcopy(db.get(m.Publication, source["id"]).validation)
    validation["coverage"] = [
        {"shift_id": shift_id, "start": "2026-10-04T08:00:00+00:00", "end": "2026-10-04T12:00:00+00:00",
         "status": "covered"},
        {"shift_id": shift_id, "start": "2026-10-04T12:00:00+00:00", "end": "2026-10-04T16:00:00+00:00",
         "status": "gap"},
    ]
    validation["findings"] = [
        {"code": "SUPERVISOR_CAPACITY", "severity": "error", "shift_id": shift_id,
         "start": "2026-10-04T12:00:00+00:00", "end": "2026-10-04T16:00:00+00:00"},
        {"code": "COVERAGE_TARGET", "severity": "warning", "shift_id": shift_id,
         "start": "2026-10-04T12:00:00+00:00", "end": "2026-10-04T16:00:00+00:00"},
    ]
    shift = {"id": shift_id, "start": "2026-10-04T08:00:00+00:00", "end": "2026-10-04T16:00:00+00:00"}
    assert files._coverage_value(shift, validation) == "Must fix"
    validation["findings"] = []
    assert files._coverage_value(shift, validation) == "Unknown"


def test_an_error_that_names_no_session_leaves_each_session_as_the_list_shows_it():
    receipt = {
        "fingerprint": "f",
        "input_manifest": {"format": FORMAT, "token": "f",
                           "components": {key: "x" for key in
                                          ("content", "mandatory_inputs", "objective_inputs", "toolchain")}},
        "engine_version": ENGINE_VERSION,
        "contracts": check_contracts(),
        "evaluated_at": "2026-01-01T00:00:00Z",
        "findings": [{"severity": "error", "code": "UNRELATED_VALIDATION_ERROR"}],
        "coverage": [{"shift_id": "shift", "start": "2026-01-01T08:00:00Z",
                      "end": "2026-01-01T09:00:00Z", "status": "covered"}],
    }
    shift = {"id": "shift", "start": "2026-01-01T08:00:00Z", "end": "2026-01-01T09:00:00Z"}
    assert files._coverage_value(shift, receipt) == "Covered"
    malformed = {**receipt, "findings": ["not a finding"]}
    assert files._coverage_value(shift, malformed) == "Unknown"
    malformed_nested = {**receipt, "findings": [{
        "severity": "error", "code": "X", "detail": {"derived_findings": ["not a finding"]},
    }]}
    assert files._coverage_value(shift, malformed_nested) == "Unknown"
    malformed_affected_ids = {**receipt, "findings": [{
        "severity": "error", "code": "X", "detail": {"affected_shift_ids": "shift"},
    }]}
    assert files._coverage_value(shift, malformed_affected_ids) == "Unknown"


def _minimal_receipt(**overrides):
    base = {
        "fingerprint": "f",
        "input_manifest": {"format": FORMAT, "token": "f",
                           "components": {key: "x" for key in
                                          ("content", "mandatory_inputs", "objective_inputs", "toolchain")}},
        "engine_version": ENGINE_VERSION,
        "contracts": check_contracts(),
        "evaluated_at": "2026-10-04T00:00:00Z",
        "findings": [],
        "coverage": [{"shift_id": "shift", "start": "2026-10-04T08:00:00Z",
                      "end": "2026-10-04T12:00:00Z", "status": "covered"}],
    }
    return {**base, **overrides}


def test_incomplete_or_malformed_coverage_intervals_export_unknown(h):
    from apps.api.services import schedule_export

    shift = {"id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T12:00:00Z"}
    # Contiguous sub-intervals spanning the full shift prove cover.
    contiguous = _minimal_receipt(coverage=[
        {"shift_id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T10:00:00Z", "status": "covered"},
        {"shift_id": "shift", "start": "2026-10-04T10:00:00Z", "end": "2026-10-04T12:00:00Z", "status": "covered"},
    ])
    assert files._coverage_value(shift, contiguous) == "Covered"

    # Partial span, internal gap, reversed interval, zero-length interval, and invalid timestamp all fail closed.
    for bad_coverage in (
        [{"shift_id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T10:00:00Z", "status": "covered"}],
        [
            {"shift_id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T09:30:00Z", "status": "covered"},
            {"shift_id": "shift", "start": "2026-10-04T10:00:00Z", "end": "2026-10-04T12:00:00Z", "status": "covered"},
        ],
        [{"shift_id": "shift", "start": "2026-10-04T12:00:00Z", "end": "2026-10-04T08:00:00Z", "status": "covered"}],
        [{"shift_id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T08:00:00Z", "status": "covered"}],
        [{"shift_id": "shift", "start": "not-a-timestamp", "end": "2026-10-04T12:00:00Z", "status": "covered"}],
    ):
        bad_receipt = _minimal_receipt(coverage=bad_coverage)
        assert files._coverage_value(shift, bad_receipt) == "Unknown"
        assert schedule_export._complete_coverage_proof(bad_receipt, [shift]) is None

    # API gate also rejects partial interval evidence on a stored draft check.
    draft = h.shift(h.workspace("Synthetic partial interval draft"), people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    source = draft_source(checked)
    with transaction(h.app.state.engine) as db:
        original = copy.deepcopy(db.get(m.Workspace, checked["id"]).validation)
    truncated = copy.deepcopy(original)
    for row in truncated["coverage"]:
        start = datetime.fromisoformat(row["start"])
        row["end"] = (start + timedelta(hours=2)).isoformat()
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, checked["id"]).validation = truncated
    try:
        rows = csv_rows(download(h, "coordinator", source))
        assert {coverage_of(row) for row in rows} == {"Unknown"}
    finally:
        with transaction(h.app.state.engine, write=True) as db:
            db.get(m.Workspace, checked["id"]).validation = original


def test_malformed_findings_and_stored_checks_fail_closed(h):
    from types import SimpleNamespace
    from sqlalchemy import update
    from apps.api.services import schedule_export
    from apps.api.services.rota_summary import reusable_check

    shift = {"id": "shift", "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T12:00:00Z"}
    for bad_finding in (
        {"severity": "bogus", "code": "X"},
        {"code": "X"},
        {"severity": "error"},
        {"severity": "error", "code": "   "},
        {"severity": "warning", "code": "COVERAGE_TARGET", "shift_id": "shift",
         "start": "not-a-timestamp", "end": "2026-10-04T12:00:00Z"},
        {"severity": "warning", "code": "COVERAGE_TARGET", "shift_id": "shift",
         "start": "2026-10-04T08:00:00Z", "end": ""},
        {"severity": "warning", "code": "COVERAGE_TARGET", "shift_id": "shift",
         "start": "2026-10-04T12:00:00Z", "end": "2026-10-04T08:00:00Z"},
        {"severity": "error", "code": "COVERAGE_GAP", "shift_id": "shift",
         "start": "2026-10-04T08:00:00Z", "end": "2026-10-04T08:00:00Z"},
        {"severity": "error", "code": "COVERAGE_GAP", "shift_id": "shift",
         "detail": {"derived_findings": [{"severity": "bogus", "code": "CAPABILITY_GAP"}]}},
        {"severity": "error", "code": "COVERAGE_GAP", "shift_id": "shift",
         "detail": {"derived_findings": [{"severity": "warning", "code": "COVERAGE_TARGET", "shift_id": "shift",
                                          "start": "2026-10-04T10:00:00Z", "end": "2026-10-04T10:00:00Z"}]}},
    ):
        assert files._coverage_value(shift, _minimal_receipt(findings=[bad_finding])) == "Unknown"

    # Malformed stored checks on a draft or publication must degrade to Unknown, never raise.
    draft = h.shift(h.workspace("Synthetic malformed check draft"), people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    source = draft_source(checked)
    detail = h.detail(checked)["shifts"][0]
    shift_id = detail["id"]
    with transaction(h.app.state.engine) as db:
        original = copy.deepcopy(db.get(m.Workspace, checked["id"]).validation)
    assert not reusable_check("not-a-dict", original["fingerprint"], {}, publication=True)
    assert not reusable_check({**original, "findings": [{"code": "X"}]},
                              original["fingerprint"], original["score_dependencies"]["options"], publication=True)
    assert not reusable_check({**original, "quota_report": None},
                              original["fingerprint"], {"bad": "options"}, publication=True)
    pub_stub = SimpleNamespace(fingerprint=original["fingerprint"])
    mutations = (
        lambda value: {**value, "findings": [{"severity": "bogus", "code": "X"}]},
        lambda value: {**value, "findings": [{"code": "COVERAGE_GAP", "shift_id": shift_id}]},
        lambda value: {**value, "findings": [{"severity": "warning", "code": "COVERAGE_TARGET",
                                              "shift_id": shift_id, "start": "bad-ts",
                                              "end": "2026-10-04T12:00:00Z"}]},
        lambda value: {**value, "quota_report": None, "fix_list_context": "corrupt"},
        lambda value: {**value, "score_dependencies": {"options": {"weight_profile": "invalid-profile"}}},
    )
    try:
        for mutation in mutations:
            mutated = mutation(copy.deepcopy(original))
            assert schedule_export._published_validation(pub_stub, [detail], mutated) is None
            with transaction(h.app.state.engine, write=True) as db:
                db.execute(update(m.Workspace).where(m.Workspace.id == checked["id"]).values(validation=mutated))
            rows = csv_rows(download(h, "coordinator", source))
            assert {coverage_of(row) for row in rows} == {"Unknown"}
    finally:
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(update(m.Workspace).where(m.Workspace.id == checked["id"]).values(validation=original))


def test_private_draft_and_archived_sources_fail_closed(h, publication):
    published, issued, _, _ = publication
    private = h.command("coordinator", "workspace.create", {
        "name": "Synthetic private rota", "starts_on": "2026-10-12", "ends_on": "2026-10-19",
        "visibility": "private", "purpose": "sandbox",
    })["workspace"]
    identity(h, "other-coordinator", ["coordinator"])
    for role in ("other-coordinator", "approver", "auditor"):
        download(h, role, draft_source(private), status=404)
    download(h, "coordinator", {**draft_source(private), "revision": private["revision"] + 1}, status=409)
    download(h, "coordinator", draft_source(private), status=200)
    event, = events(h)
    assert event.target_id is None and event.detail == {"private": True}
    h.lifecycle(issued, "archive")
    for role in ("staff", "coordinator"):
        download(h, role, published, status=404)
    assert len(events(h)) == 1


def test_trimmed_and_superseded_publications_use_the_pinned_effective_range(h, publication):
    source, _, both, other = publication
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, source["id"]).effective_until = date(2026, 10, 6)
    download(h, "coordinator", source, status=409)
    trimmed = {**source, "in_force_until": "2026-10-06"}
    assert {row["Session ID"] for row in csv_rows(download(h, "admin", trimmed))} == {both}
    download(h, "coordinator", trimmed, shift_ids=[other], status=404)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Publication, source["id"]).current = False
    download(h, "coordinator", trimmed, status=409)
    history = {**trimmed, "current": False}
    assert {row["Session ID"] for row in csv_rows(download(h, "auditor", history))} == {both}
    for role in ("staff", "programme_lead"):
        if role not in h.seed["identities"]:
            identity(h, role, [role])
        download(h, role, history, status=404)
    assert len(events(h)) == 2


def test_other_department_and_organisation_cannot_download_either_source(tenants):
    h, owner, _, sibling = tenants
    published, _, both, _ = issue_rota(h)
    draft = h.workspace("Synthetic shared draft")
    with transaction(owner, write=True) as db:
        db.add(m.RoleBinding(identity_id=h.seed["identities"]["admin"], department_id=sibling["id"],
                             role="coordinator", starts_on=date(2020, 1, 1)))
    with TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin}) as client:
        logged_in = client.post("/auth/login", json={
            "username": "admin", "password": TEST_PASSWORD, "department_id": sibling["id"],
        })
        assert logged_in.status_code == 200
        client.headers["x-csrf-token"] = client.cookies["rota_csrf"]
        for source in (draft_source(draft), published):
            assert client.post(s.SCHEDULE_EXPORT_PATH, json={
                "source": source, "format": "csv", "grouping": "day",
            }).status_code == 404
    download(h, OTHER + "coordinator", draft_source(draft), status=404)
    download(h, OTHER + "coordinator", published, shift_ids=[both], status=404)
    with transaction(owner) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == "schedule.export")) is None
    assert csv_rows(download(h, "coordinator", draft_source(draft))) == []
    assert len(csv_rows(download(h, "coordinator", published, shift_ids=[both]))) == 2


def test_csrf_rate_limit_and_serialization_failure_leave_no_audit(h, monkeypatch):
    from apps.api import main

    draft = h.workspace("Synthetic audit fixture")
    value = {"source": draft_source(draft), "format": "csv", "grouping": "day"}
    anonymous = TestClient(h.app, base_url=h.settings.public_origin, headers={"origin": h.settings.public_origin})
    assert anonymous.post(s.SCHEDULE_EXPORT_PATH, json=value).status_code == 401
    client = h.client("coordinator")
    assert client.post(s.SCHEDULE_EXPORT_PATH, json=value, headers={"x-csrf-token": ""}).status_code == 403
    assert client.post(s.SCHEDULE_EXPORT_PATH + "?include_colleagues=true", json=value).status_code == 422

    def fail(*args, **kwargs):
        raise ValueError("Synthetic serialization failure")

    with monkeypatch.context() as patch:
        patch.setattr(files, "schedule_csv", fail)
        download(h, "coordinator", value["source"], status=422)
    assert events(h) == []

    freeze_clock(monkeypatch)
    real = main.enforce
    monkeypatch.setattr(main, "enforce", lambda engine, scope, keys, limit, window, message:
                        real(engine, scope, keys, 1 if scope == "exports" else limit, window, message))
    h.get("approver", f'/api/reports/{m.uid()}', status=404)
    reply = download(h, "approver", value["source"], status=429)
    assert reply.headers["retry-after"]
    assert events(h) == []


def test_export_limit_rejects_full_scope_and_accepts_an_explicit_subset(h, publication, monkeypatch):
    from apps.api.services import schedule_export

    source, _, _, other = publication
    monkeypatch.setattr(schedule_export, "MAX_ROWS", 2)
    refused = download(h, "coordinator", source, status=422)
    assert refused.json()["error"]["code"] == "EXPORT_LIMIT"
    assert events(h) == []
    assert [row["Session ID"] for row in csv_rows(download(h, "coordinator", source, shift_ids=[other]))] == [other]


def test_month_export_has_batched_database_reads(h):
    workspace = h.workspace("Synthetic month", start="2026-10-01", end="2026-11-01")
    h.client("coordinator")
    engine = h.app.state.engine
    with transaction(engine, write=True) as db:
        people = [m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Staff {i:03} (test)")
                  for i in range(150)]
        add_department_people(h, db, people)
        duty = db.get(m.AssignmentType, h.seed["type"])
        first = datetime(2026, 10, 1, 6, tzinfo=timezone.utc)
        shifts = []
        for i in range(500):
            start = first + timedelta(days=i // 20, minutes=30 * (i % 20))
            end = start + timedelta(minutes=30)
            shifts.append(m.Shift(id=m.uid(), workspace_id=workspace["id"], assignment_type_id=duty.id,
                type_revision=duty.revision, type_snapshot={"name": duty.name, "definition": duty.definition},
                location_id=h.seed["locations"][0], start=start, end=end, attributes={}))
        db.add_all(shifts)
        db.flush()
        for i, shift in enumerate(shifts):
            db.add(m.ShiftService(shift_id=shift.id, service_id=h.seed["services"][i % 2]))
            db.add_all(m.Assignment(shift_id=shift.id, person_id=people[(i * 4 + j) % len(people)].id,
                                   start=shift.start, end=shift.end) for j in range(4))
    statements = []

    def observe(conn, cursor, sql, bindings, context, executemany):
        statements.append(sql)

    once_a_minute.listen(engine, observe)
    try:
        response = download(h, "coordinator", draft_source(workspace), format="xlsx", grouping=None)
    finally:
        once_a_minute.remove(engine, observe)
    assert len(statements) < 80, f"One rota download made {len(statements)} SQL statements"
    assert len(response.content) < 1_000_000
    assert [len(rows) for rows in workbook_rows(response.content).values()] == [2000]


def test_the_workbook_shows_dates_by_the_departments_clock_and_stays_one_table():
    """A night across two dates in a zone ahead of UTC, and one across a clock change: what a planner reads on the wall."""
    def night(start, end):
        return {"id": "s", "start": start, "end": end, "type_snapshot": {"name": "Night", "definition": {}}, "location_id": "l",
                "service_ids": [], "participants": [{"id": "a", "person_id": "p", "start": start, "end": end}]}
    for zone, start, end, shown in (("Asia/Riyadh", "2026-12-21T17:00:00Z", "2026-12-22T05:00:00Z", ("2026-12-21", "2026-12-21 20:00", "2026-12-22 08:00")),
                                    ("Europe/Oslo", "2026-10-24T18:00:00Z", "2026-10-25T07:00:00Z", ("2026-10-24", "2026-10-24 20:00", "2026-10-25 08:00"))):
        rows = list(files.presence_rows([night(start, end)], {"p": "=Synthetic"}, {"l": "Room"}, {}, zone))
        content = files.schedule_xlsx(rows)
        [row] = workbook_rows(content)["Schedule"]
        assert (row["Date"], row["Session start"], row["Session end"]) == shown and row["Person"] == "=Synthetic"
        with ZipFile(BytesIO(content)) as book:
            sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
        assert [part.tag.split("}")[1] for part in sheet] == ["sheetViews", "cols", "sheetData", "autoFilter"]  # the order Excel requires
        assert sheet.find("{*}autoFilter").attrib["ref"] == "A1:U2" and sheet.find(".//{*}pane").attrib["state"] == "frozen"
    assert workbook_rows(files.schedule_xlsx([])) == {"Schedule": []}


def _stored(content, column):
    """The numbers written in a column of the first sheet, as they are in the file."""
    with ZipFile(BytesIO(content)) as book:
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    return [cell.find("{*}v").text for cell in sheet.findall(".//{*}c") if re.fullmatch(column + r"(?!1$)\d+", cell.attrib["r"])]


def test_every_minute_is_stored_as_itself_and_never_a_moment_before():
    """A program that shows a time cuts off what is under the minute, so 07:59:59.7 reads 07:59. Each minute of a day, and of both
    nights the clocks change, is stored to less than a thousandth of a second."""
    zone = ZoneInfo("Europe/Oslo")
    for night in ("2026-12-21", "2026-03-29", "2026-10-25"):
        begins = datetime.fromisoformat(night).replace(tzinfo=zone).astimezone(timezone.utc)
        instants = [begins + timedelta(minutes=n) for n in range(1440)]
        shifts = [{"id": f"s{n:04}", "start": at.isoformat(), "end": (at + timedelta(hours=8)).isoformat(), "type_snapshot": {"name": "Duty", "definition": {}},
                   "location_id": "l", "service_ids": [], "participants": []} for n, at in enumerate(instants)]
        stored = _stored(files.schedule_xlsx(list(files.presence_rows(shifts, {}, {"l": "Room"}, {}, "Europe/Oslo"))), "F")
        wall = [at.astimezone(zone).replace(tzinfo=None) for at in instants]
        assert len(stored) == 1440 and len({(w.hour, w.minute) for w in wall}) == {"2026-03-29": 1380}.get(night, 1440 if night == "2026-12-21" else 1380)
        for text, at in zip(stored, wall):
            stored_at = float(text) * 86400
            whole = (at - datetime(1899, 12, 30)).total_seconds()
            assert abs(stored_at - whole) < .001 and int(stored_at + .0005) // 60 == whole // 60, (text, at)


def test_findings_in_the_workbook_have_the_departments_clock_too():
    finding = {"code": "MAX_DUTIES", "severity": "warning", "message": "Synthetic", "start": "2026-10-25T00:30:00Z", "end": "2026-10-25T07:00:00+00:00", "finding_key": "k"}
    dated = {**finding, "start": "2026-10-04", "end": ""}
    rows = workbook_rows(files.schedule_xlsx([], findings=[finding, dated], timezone="Europe/Oslo"))["Findings"]
    assert [(r["Start"], r["End"]) for r in rows] == [("2026-10-25 02:30", "2026-10-25 08:00"), ("2026-10-04", "")]


def test_what_a_filter_leaves_out_never_moves_a_table_a_program_reads():
    """Excel says it on a sheet of its own: the schedule's sheet is the same, byte for byte, and the app's own score check reads it
    as before."""
    from apps.api.services import score_check_parser
    at = datetime(2026, 10, 4, 8, tzinfo=timezone.utc)
    shift = {"id": "s", "start": at.isoformat(), "end": (at + timedelta(hours=4)).isoformat(), "type_snapshot": {"name": "Early", "definition": {}}, "location_id": "l", "service_ids": [],
             "participants": [{"id": "a", "person_id": "p", "start": at.isoformat(), "end": (at + timedelta(hours=4)).isoformat()}]}
    rows = list(files.presence_rows([shift], {"p": "Alex"}, {"l": "Room"}, {}, "UTC"))
    whole = files.schedule_xlsx(rows, findings=[])
    for line in ("Clinic A · 2 of 5 sessions", "=1+1 · 2 of 5 sessions", "＝1+1", "<b> & \"x\""):
        content = files.schedule_xlsx(rows, findings=[], filtered=line)
        with ZipFile(BytesIO(content)) as book, ZipFile(BytesIO(whole)) as plain:
            assert book.read("xl/worksheets/sheet1.xml") == plain.read("xl/worksheets/sheet1.xml")
            said = ET.fromstring(book.read("xl/worksheets/sheet2.xml"))
            names = [sheet.attrib["name"] for sheet in ET.fromstring(book.read("xl/workbook.xml")).findall(".//{*}sheet")]
        assert names == ["Schedule", "Filtered", "Findings"] and not said.findall(".//{*}f")
        assert ["".join(cell.itertext()) for cell in said.findall(".//{*}c")] == ["Filtered", line]
        read, before = (score_check_parser.prepare_score_check_file(data, "rota.xlsx") for data in (content, whole))
        assert read.sheets["Schedule"] == before.sheets["Schedule"]
    assert files.schedule_xlsx(rows, filtered="") == files.schedule_xlsx(rows)


def test_a_download_of_a_filtered_view_says_so_in_its_name_and_its_data_keeps_its_columns(h, publication):
    source, _, _, other = publication
    line = "Synthetic clinic\r\n · 1 of 2 sessions"
    named = lambda response: re.search(r"filename\*=UTF-8''(\S+)", response.headers["content-disposition"])[1]
    filtered, whole = download(h, "coordinator", source, shift_ids=[other], filtered=line), download(h, "coordinator", source, shift_ids=[other])
    assert filtered.content == whole.content
    assert named(filtered) == named(whole).replace(".csv", "-filtered.csv") and "clinic" not in named(filtered)
    book = download(h, "coordinator", source, format="xlsx", grouping=None, shift_ids=[other], filtered=line)
    assert named(book).endswith("-filtered.xlsx") and workbook_rows(book.content)["Filtered"] == [{"Filtered": "Synthetic clinic · 1 of 2 sessions"}]
    assert "Filtered" not in workbook_rows(download(h, "coordinator", source, format="xlsx", grouping=None).content)
    download(h, "coordinator", source, filtered="x" * (s.SCHEDULE_EXPORT_FILTERED_MAX + 1), status=422)
    assert events(h) and not any("Synthetic clinic" in str(event.detail) for event in events(h))  # a name in a filter stays out of the audit


def test_a_filtered_file_of_an_old_check_says_both(h):
    """What is left out never hides that nothing is known of the cover: the one is on its own sheet, the other in the table."""
    draft = h.shift(h.workspace("Synthetic checked draft"), people=[h.seed["people"][0]])["workspace"]
    draft = h.shift(draft, "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    kept = h.detail(checked)["shifts"][0]["id"]
    book = lambda: workbook_rows(download(h, "coordinator", draft_source(checked), format="xlsx", grouping=None, shift_ids=[kept], filtered="Clinic A · 1 of 2 sessions").content)
    now = book()
    h.policy({"kind": "min_rest", "hours": 11})  # the check no longer holds
    old = book()
    assert [{coverage_of(row) for row in file["Schedule"]} for file in (now, old)] == [{"Covered"}, {"Unknown"}]
    assert "Coverage" in now["Schedule"][0] and "Coverage (not checked since the last change)" in old["Schedule"][0]
    assert now["Filtered"] == old["Filtered"] == [{"Filtered": "Clinic A · 1 of 2 sessions"}]


def test_a_finding_names_a_person_only_where_the_schedule_beside_it_does(h, publication, monkeypatch):
    """One of the days asked for names both; one of a day with the colleague alone names no one else. The number is last."""
    source, _, both, other = publication
    mine, peer = h.seed["people"][:2]
    from apps.api.services import former_staff
    found = [{"code": "MAX_DUTIES", "severity": "warning", "message": "Synthetic", "shift_id": None, "person_id": pid,
              "start": "2026-10-04T06:00:00+00:00", "end": "2026-10-11T06:00:00+00:00"} for pid in (mine, peer)]
    stored = former_staff.publication_checks
    monkeypatch.setattr(former_staff, "publication_checks", lambda db, ids: {
        key: {**check, "findings": found} for key, check in stored(db, ids).items()})
    with transaction(h.app.state.engine) as db:
        names = [db.get(m.Person, pid).display_name for pid in (mine, peer)]
    for scope, said in (({}, names), ({"shift_ids": [other]}, ["", names[1]]), ({"person_id": peer}, [names[1]])):
        book = workbook_rows(download(h, "coordinator", source, format="xlsx", grouping=None, include_findings=True, **scope).content)
        assert [row["Person"] for row in book["Findings"]] == said
        text = download(h, "coordinator", source, include_findings=True, **scope).content.decode("utf-8-sig")
        lines = list(csv.reader(StringIO(text, newline="")))
        at = lines.index(["Validation findings"]) + 1
        assert [dict(zip(lines[at], row))["Person"] for row in lines[at + 1:]] == said
        assert lines[0][-1] == lines[at][-1] == list(book["Schedule"][0])[-1] == list(book["Findings"][0])[-1] == "Session ID"
        assert mine not in text and peer not in text


@pytest.mark.parametrize("role", ["staff", "coordinator", "approver", "programme_lead", "auditor", "admin"])
def test_the_names_in_the_findings_are_those_of_the_schedule_beside_them(h, publication, monkeypatch, role):
    """For a published rota and for a draft, in both files. One finding is about somebody on none of these duties: no name."""
    if role not in h.seed["identities"]:
        identity(h, role, [role])
    source, _, both, other = publication
    draft = h.shift(h.workspace("Synthetic draft"), "2026-10-07T08:00:00+03:00", "2026-10-07T12:00:00+03:00", people=h.seed["people"][:2])
    duty, draft = draft["shift_id"], h.lifecycle(draft["workspace"], "validate")["workspace"]
    mine, peer, elsewhere = h.seed["people"]
    with transaction(h.app.state.engine) as db:
        name = {pid: db.get(m.Person, pid).display_name for pid in h.seed["people"]}
    assert len(set(name.values())) == 3

    def about(*pairs):
        return [{"code": "MAX_DUTIES", "severity": "warning", "message": "Synthetic", "shift_id": sid, "person_id": pid,
                 "start": "2026-10-04T06:00:00+00:00", "end": "2026-10-11T06:00:00+00:00"} for sid, pid in pairs]

    from apps.api.services import former_staff
    stored = former_staff.publication_checks
    monkeypatch.setattr(former_staff, "publication_checks", lambda db, ids: {
        key: {**check, "findings": about((both, mine), (both, peer), (other, peer), (None, elsewhere))} for key, check in stored(db, ids).items()})
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, draft["id"])
        row.validation = {**row.validation, "findings": about((duty, mine), (duty, peer), (None, elsewhere))}

    own = role == "staff"
    for asked, said in ((source, [(both, name[mine])] if own else [(both, name[mine]), (both, name[peer]), (other, name[peer]), ("", "")]),
                        (draft_source(draft), None if own else [(duty, name[mine]), (duty, name[peer]), ("", "")])):
        if said is None:
            download(h, role, asked, include_findings=True, status=403)
            continue
        text = download(h, role, asked, include_findings=True).content.decode("utf-8-sig")
        lines = list(csv.reader(StringIO(text, newline="")))
        at = next(i for i, line in enumerate(lines) if line and line[0].startswith("Validation findings"))
        table = [[dict(zip(head, line)) for line in part] for head, part in ((lines[0], lines[1:at - 1]), (lines[at + 1], lines[at + 2:]))]
        book = workbook_rows(download(h, role, asked, format="xlsx", grouping=None, include_findings=True).content)
        for schedule, findings in (table, (book["Schedule"], next(rows for sheet, rows in book.items() if sheet.startswith("Findings")))):
            assert [(row["Session ID"], row["Person"]) for row in findings] == said
            assert {row["Person"] for row in findings} - {""} == {row["Person"] for row in schedule}
        everything = text + str(book)
        assert not [value for value in (*h.seed["people"], name[elsewhere], *([name[peer]] if own else [])) if value in everything]


def test_schedule_export_filename_strips_legacy_swap_names_from_amendment(h):
    base = h.shift(h.workspace("Ward · swap week"), "2026-10-04T08:00:00+03:00", "2026-10-04T12:00:00+03:00",
                   people=[h.seed["people"][0]])["workspace"]
    pub = h.publish(base)
    with transaction(h.app.state.engine, write=True) as db:
        amend = m.Workspace(
            department_id=h.seed["department_id"], created_by=h.seed["identities"]["coordinator"],
            last_edited_by=h.seed["identities"]["coordinator"],
            name="Ward · swap week · swap Synthetic peer name",
            starts_on=db.get(m.Workspace, base["id"]).starts_on,
            ends_on=db.get(m.Workspace, base["id"]).ends_on,
            base_publication_id=pub["publication_id"],
        )
        db.add(amend)
        db.flush()
        amend_id = amend.id
    reply = download(h, "coordinator", draft_source(h.detail(amend_id)["workspace"]), format="xlsx", grouping=None)
    _, encoded = reply.headers["content-disposition"].split("; filename*=UTF-8''")
    filename = unquote(encoded)
    assert "Ward-swap-week" in filename
    assert "Synthetic-peer-name" not in filename

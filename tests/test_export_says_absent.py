"""Every file says who is absent as the Schedule's List says it to the same reader, never why."""
import csv
from datetime import timedelta
from io import StringIO
import json
import subprocess

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import PWA_DETAIL_LEVELS
from packages.domain import schedule_export as files
from packages.domain.time import aware
from .governance_support import identity
from .test_home_team_payload import supervision_type
from .test_series_overlap_publications import imported_publication
from .test_schedule_export import coverage_of, csv_rows, download, draft_source, issue_rota, published_source, workbook_rows

TEAM = ("coordinator", "approver", "admin", "programme_lead", "auditor")
PRIVATE = "Synthetic private explanation"
NEEDS_COVER = "Absent · needs cover"


@pytest.fixture
def rota(h):
    """One session with two people, one with the second alone; each person signs in."""
    source, _, both, other = issue_rota(h)
    identity(h, "staff_two", ["staff"], person=h.seed["people"][1])
    for role in TEAM:
        if role not in h.seed["identities"]:
            identity(h, role, [role])
    return source, both, other


def report(h, source, shift_id, role="staff", person=0):
    shift = next(row for row in h.get("coordinator", f"/api/publications/{source['id']}")["snapshot"]["shifts"]
                 if row["id"] == shift_id)
    mine = next(p for p in shift["participants"] if p["person_id"] == h.seed["people"][person])
    return h.command(role, "request.create", {"kind": "absence_report", "publication_id": source["id"], "category": "sick",
                                              "assignment_id": mine["id"], "reason": PRIVATE, "note": PRIVATE})["record"]


def away(h, person, start, end):
    """Leave recorded after publication, in the department's own words for it."""
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Availability(person_id=h.seed["people"][person], department_id=h.seed["department_id"], start=aware(start),
                              end=aware(end), kind="recorded_leave", leave_type="Synthetic sick leave", private_reason=PRIVATE,
                              recorded_by=h.seed["identities"]["coordinator"]))


def statuses(h, source, role="coordinator", **scope):
    """{session: ({person: status}, coverage)} of the grouped CSV, which the workbook repeats."""
    rows = csv_rows(download(h, role, source, **scope))
    book = next(iter(workbook_rows(download(h, role, source, format="xlsx", grouping=None, **scope).content).values()))
    assert sorted((r["Session ID"], r["Person"], r["Status"], coverage_of(r) or "") for r in rows) == sorted(
        (r["Session ID"], r["Person"], r["Status"], coverage_of(r) or "") for r in book)
    result = {}
    for row in rows:
        result.setdefault(row["Session ID"], ({}, coverage_of(row)))[0][row["Person"]] = row["Status"]
    return result


def client_says(client_modules, shifts, coverage=()):
    """The compiled client's own answers for these sessions: who is absent, the List's state and the grid's open places."""
    script = (f"const logic=await import({json.dumps((client_modules / 'planner_logic.js').as_uri())}),"
              f"clash=await import({json.dumps((client_modules / 'double_booking.js').as_uri())}),"
              f"week=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});"
              "const {shifts,coverage}=JSON.parse(process.argv[1]),out={};"
              "const cover=week.coverOf({workspace:{status:'published',validation:{coverage,findings:[]}},shifts});"
              "for(const s of shifts){const away=logic.absentFrom(s,'published');"
              "out[s.id]={absent:[...away],state:clash.sessionNow(s,away),open:cover.get(s.id)?.open??null};}"
              "console.log(JSON.stringify(out));")
    out = subprocess.run(["node", "--input-type=module", "-e", script, json.dumps({"shifts": shifts, "coverage": list(coverage)})],
                         capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def on_screen(h, client_modules, role):
    """What the List reads from the same reader's own Schedule answer."""
    read = h.get(role, "/api/schedule/sessions?start=2026-10-04&end=2026-10-11")
    names = {pid: person["display_name"] for pid, person in read["people"].items()}
    return {sid: ({names[pid] for pid in row["absent"]}, row["state"])
            for sid, row in client_says(client_modules, read["shifts"]).items()}


LEAVE, ROTATION, CLASH = ([{"person_id": "a", "code": code}] for code in ("UNAVAILABLE", "EXTERNAL_ROTATION", "TIME_OVERLAP"))
REPORTED = [{"person_id": "a", "status": "submitted"}]
# (what is known now, people needed, places the check found filled, people on it), as both sides are given them.
CASES = {
    "nobody absent": ({}, 1, 1, ("a",)),
    "alone, on leave": ({"double_booking_conflicts": LEAVE}, 1, 1, ("a",)),
    "alone, on a rotation": ({"double_booking_conflicts": ROTATION}, 1, 1, ("a",)),
    "alone, reported": ({"absence_reports": REPORTED}, 1, 1, ("a",)),
    "on leave and reported": ({"double_booking_conflicts": LEAVE, "absence_reports": REPORTED}, 1, 1, ("a",)),
    "one of two needed": ({"absence_reports": REPORTED}, 2, 2, ("a", "b")),
    "one of two, one needed": ({"absence_reports": REPORTED}, 1, 2, ("a", "b")),
    "the check knew already": ({"double_booking_conflicts": LEAVE}, 1, 0, ("a",)),
    "double-booked": ({"double_booking_conflicts": CLASH}, 1, 1, ("a",)),
    "double-booked and on leave": ({"double_booking_conflicts": [*CLASH, *LEAVE]}, 1, 1, ("a",)),
    "placed by hand during leave": ({"double_booking_conflicts": LEAVE, "override": "Synthetic agreed cover"}, 1, 1, ("a",)),
    "somebody else is away": ({"double_booking_conflicts": [{"person_id": "z", "code": "UNAVAILABLE"}]}, 1, 1, ("a",)),
}


def test_the_file_and_the_client_agree_on_every_case(client_modules):
    start, end = "2026-10-04T08:00:00+00:00", "2026-10-04T12:00:00+00:00"
    shifts, coverage = [], []
    for sid, (now, needed, filled, people) in CASES.items():
        now = dict(now)
        reason = now.pop("override", None)
        shifts.append({"id": sid, "start": start, "end": end, "location_id": "l", "service_ids": [], "session_units": 1,
                       "type_snapshot": {"name": "Synthetic duty", "definition": {}}, **now, "participants": [
                           {"id": pid, "person_id": pid, "start": start, "end": end, "override_reason": reason} for pid in people]})
        gap = filled < needed
        coverage.append({"shift_id": sid, "start": start, "end": end, "status": "gap" if gap else "covered", "required": needed,
                         "scheduled": len(people), "available_eligible": filled, "places_needed": needed, "places_filled": filled,
                         "places_open": max(0, needed - filled)})
    checked = files.CoverageIndex({row["shift_id"]: (row,) for row in coverage}, {})
    status, covers = (files.COLUMNS.index(name) for name in ("Status", "Coverage"))
    rows = {}
    for row in files.presence_rows(shifts, {pid: pid for pid in "abz"}, {"l": "Synthetic place"}, {}, "Etc/GMT-2",
                                   validation=checked):
        rows.setdefault(row.cells[1], {})[row.person_key[1]] = row.cells[status], row.cells[covers]
    client = client_says(client_modules, shifts, coverage)
    for sid, people in rows.items():
        said, (label,) = client[sid], {cover for _, cover in people.values()}
        assert {pid for pid, (state, _) in people.items() if state == "Absent"} == set(said["absent"]), sid
        assert label == (said["state"] or "Covered"), sid
        # Never "Covered" while the grid counts an open place.
        assert not (label == "Covered" and said["open"]), sid
    assert rows.keys() == client.keys() == CASES.keys()


def test_an_absent_supervisor_is_not_named_as_there():
    from packages.domain import reports
    from packages.domain.participation import mark_absent
    from .test_supervision_team_reports import snapshot
    data = snapshot()
    shift = next(row for row in data["shifts"] if any(p.get("supervisor_person_id") for p in row["participants"]))
    boss = next(p["supervisor_person_id"] for p in shift["participants"] if p.get("supervisor_person_id"))
    name, flags = data["people"][boss]["display_name"], [{"person_id": boss, "status": "submitted"}]
    away = {**data, "shifts": mark_absent([{**row, "absence_reports": flags} if row is shift else row for row in data["shifts"]])}

    def supervisors(value):
        rows = csv.DictReader(StringIO(reports.assignments_csv(value, "p", 1).lstrip("\ufeff")))
        printed = reports.schedule_print(value, 1, True, stylesheet_url="/print.css")
        people = {pid: person["display_name"] for pid, person in data["people"].items()}
        cells = [row.cells for row in files.presence_rows(
            [{**row, "absence_reports": flags} if value is away and row["id"] == shift["id"] else row for row in value["shifts"]],
            people, {}, {}, data["timezone"])]
        return ({row["supervisor"] for row in rows if row["supervisor"]}, {row["team"] for row in csv.DictReader(StringIO(
            reports.assignments_csv(value, "p", 1).lstrip("\ufeff"))) if name in row["team"]}, printed,
            {row[files.COLUMNS.index("Supervisor")] for row in cells} - {""})

    column, _, printed, book = supervisors(data)
    assert name in column and name in book and "(absent)" not in printed
    column, teams, printed, book = supervisors(away)
    assert name not in column | book and f"{name} (absent)" in column & book
    assert teams and all(f"Supervisor: {name} (absent)" in team for team in teams)
    assert f"supervisor: {name} (absent)" in printed and f"supervisor: {name})" not in printed


def test_each_role_reads_in_the_file_what_its_list_says(h, rota, client_modules):
    source, both, other = rota
    report(h, source, both)
    for role in (*TEAM, "staff", "staff_two"):
        screen, saved = on_screen(h, client_modules, role), statuses(h, source, role)
        assert saved.keys() == screen.keys(), role
        for sid, (people, coverage) in saved.items():
            absent, state = screen[sid]
            assert {name for name, status in people.items() if status == "Absent"} == absent, role
            assert set(people.values()) <= {"Absent", "Scheduled"}
            if role in TEAM:
                assert coverage == (state or "Covered"), role
        # A colleague never learns of it, on the screen or in a file.
        assert any(state for _, state in screen.values()) == (role != "staff_two")


def test_no_file_says_why(h, rota):
    source, both, _ = rota
    report(h, source, both)
    away(h, 1, "2026-10-06T00:00:00+03:00", "2026-10-07T00:00:00+03:00")
    me, peer = h.seed["people"][:2]
    base = f"/api/reports/{source['id']}?format="
    token = h.command("staff", "calendar_feed.create", {})["path"]
    for role in (*TEAM, "staff", "staff_two"):
        bodies = [download(h, role, source).text, download(h, role, source, include_findings=True).text]
        if role not in ("admin", "programme_lead"):
            own = {"staff": me, "staff_two": peer}.get(role)
            for path in ("assignments", "print", *([f"ics&person_id={own}"] if own else [f"ics&person_id={me}", f"ics&person_id={peer}"])):
                answer = h.client(role).get(base + path)
                assert answer.status_code == 200, answer.text
                bodies.append(answer.text)
        for body in (*bodies, h.client(role).get(token).text):
            assert PRIVATE not in body and "sick" not in body.lower(), role


def test_the_other_files_mark_the_same_person(h, rota):
    source, both, _ = rota
    me, peer = h.seed["people"][:2]
    base = f"/api/reports/{source['id']}?format="

    def marks():
        """Who each file marks: the Duties CSV, the printed sheet and the downloaded calendar files."""
        rows = csv_rows(h.client("coordinator").get(base + "assignments"))
        assert list(rows[0])[-1] == "absent"  # after every older column
        calendars = [h.client("coordinator").get(base + "ics&person_id=" + person).text for person in (me, peer)]
        return ({(row["shift_id"], row["person"]) for row in rows if row["absent"] == "true"},
                h.client("coordinator").get(base + "print&on=2026-10-04").text.count("; absent)"),
                [text.count("SUMMARY:Absent · ") for text in calendars])

    assert marks() == (set(), 0, [0, 0])
    report(h, source, both)
    name = next(iter(next(people for people, _ in statuses(h, source, "staff").values())))
    assert marks() == ({(both, name)}, 1, [1, 0])
    own = csv_rows(h.client("staff").get(base + "assignments"))
    assert [(row["person"], row["absent"]) for row in own] == [(name, "true")]
    # The colleague on the same duty does not see it on their Schedule, nor in a file of theirs.
    assert {row["absent"] for row in csv_rows(h.client("staff_two").get(base + "assignments"))} == {"false"}
    for kind in ("print", f"ics&person_id={peer}"):
        assert "bsent)" not in (text := h.client("staff_two").get(base + kind).text) and "Absent · " not in text


@pytest.mark.parametrize("detail", PWA_DETAIL_LEVELS)
def test_a_subscribed_calendar_never_tells_of_an_absence(h, rota, detail):
    """The link may have been handed on: reporting an absence does not change what it serves."""
    source, both, _ = rota
    path = h.command("staff", "calendar_feed.create", {})["path"]
    with transaction(h.app.state.engine, write=True) as db:
        db.scalar(select(m.CalendarFeed)).detail = detail
    before = h.client("staff").get(path).text
    assert before.count("BEGIN:VEVENT") == 1
    report(h, source, both)
    assert h.client("staff").get(path).text == before


def test_an_absence_taken_back_or_covered_is_over(h, rota):
    source, both, other = rota
    before = statuses(h, source)
    assert before[both][1] == "Covered"
    request = report(h, source, both)
    assert statuses(h, source)[both][1] == NEEDS_COVER
    h.command("staff", "request.decide", {"decision": "withdraw", "reason": "Synthetic change of plan"},
              target=request["id"], revision=request["revision"])
    assert statuses(h, source) == before

    report(h, source, both)
    shift = next(row for row in h.get("coordinator", f"/api/publications/{source['id']}")["snapshot"]["shifts"] if row["id"] == both)
    mine = next(p for p in shift["participants"] if p["person_id"] == h.seed["people"][0])
    changed = h.command("coordinator", "publication.change", {"kind": "replace", "shift_id": both, "assignment_id": mine["id"],
        "person_id": h.seed["people"][2], "reason": "Synthetic cover"}, target=source["id"])
    # Cover that is still a draft is not cover: the published file stays as it was.
    assert statuses(h, source)[both][1] == NEEDS_COVER
    sent = h.command("coordinator", "publication.changes.submit", {"reason": "Synthetic cover is ready"},
                     target=source["id"], revision=changed["workspace"]["revision"])
    approved = h.lifecycle(sent["workspace"], "approve", "approver")["workspace"]
    now = published_source(h, h.lifecycle(approved, "publish")["publication_id"])
    covered = statuses(h, now)
    assert len(covered) == 2 and all(set(people.values()) == {"Scheduled"} for people, _ in covered.values())
    assert {coverage for _, coverage in covered.values()} == {"Covered"}


@pytest.mark.parametrize("scope", ["session", "sessions", "dates", "person", "session and dates"])
def test_an_absence_shows_in_every_narrower_download(h, rota, scope):
    source, both, other = rota
    me, peer = h.seed["people"][:2]
    asked = {"session": {"shift_ids": [both]}, "sessions": {"shift_ids": [both, other]},
             "dates": {"range": {"start": "2026-10-04", "end": "2026-10-05"}}, "person": {"person_id": me},
             "session and dates": {"shift_ids": [both], "range": {"start": "2026-10-04", "end": "2026-10-05"}}}[scope]
    before = statuses(h, source, **asked)
    assert before[both][1] == "Covered" and set(before[both][0].values()) == {"Scheduled"}
    report(h, source, both)
    people, coverage = statuses(h, source, **asked)[both]
    assert coverage == NEEDS_COVER
    assert sorted(people.values()) == (["Absent"] if scope == "person" else ["Absent", "Scheduled"])
    # Their own file says it too; a colleague's file of the same duty, asked for in the same way, does not.
    for role, own, status in (("staff", me, "Absent"), ("staff_two", peer, "Scheduled")):
        mine = {**asked, **({"person_id": own} if "person_id" in asked else {}),
                **({"shift_ids": [both]} if "shift_ids" in asked else {})}
        assert set(statuses(h, source, role, **mine)[both][0].values()) == {status}


def test_away_for_part_of_the_duty_is_absent_as_on_the_screen(h, rota, client_modules):
    source, both, other = rota
    away(h, 1, "2026-10-06T09:00:00+03:00", "2026-10-06T10:00:00+03:00")
    people, coverage = statuses(h, source)[other]
    assert (list(people.values()), coverage) == (["Absent"], NEEDS_COVER)
    assert on_screen(h, client_modules, "coordinator")[other][1] == NEEDS_COVER
    assert statuses(h, source)[both][1] == "Covered"


def test_a_double_booking_is_said_though_its_other_session_is_left_out(h, client_modules):
    """An older publication can hold one; the check it was issued with never says "Covered" over it."""
    me, peer = h.seed["people"][:2]
    identity(h, "staff_two", ["staff"], person=peer)
    first = h.shift(h.workspace("Synthetic older rota"), people=[me, peer])
    second = h.shift(first["workspace"], "2026-10-04T11:00:00+02:00", "2026-10-04T14:00:00+02:00", people=[peer], service=1, location=1)
    both, source = first["shift_id"], published_source(h, imported_publication(h, h.lifecycle(second["workspace"], "validate")["workspace"]))
    for scope in ({}, {"shift_ids": [both]}):
        people, coverage = statuses(h, source, **scope)[both]
        assert sorted(people.values()) == ["Double-booked", "Scheduled"] and coverage == "Double-booked"
    assert set(statuses(h, source, "staff_two")[both][0].values()) == {"Double-booked"}
    assert set(statuses(h, source, "staff")[both][0].values()) == {"Scheduled"}
    assert on_screen(h, client_modules, "coordinator")[both][1] == "Double-booked"


def test_a_draft_says_who_is_away_too(h):
    draft = h.shift(h.workspace("Synthetic draft"), people=[h.seed["people"][0]])["workspace"]
    checked = h.lifecycle(draft, "validate")["workspace"]
    away(h, 0, "2026-10-04T00:00:00+03:00", "2026-10-05T00:00:00+03:00")
    (people, coverage), = statuses(h, draft_source(checked)).values()
    assert (list(people.values()), coverage) == (["Absent"], NEEDS_COVER)


@pytest.mark.parametrize("part", ["one session", "one day"])
def test_part_of_a_draft_says_a_double_booking_with_a_session_left_out(h, part):
    """The night runs into the next day, where the other session is."""
    me = h.seed["people"][0]
    night = h.shift(h.workspace("Synthetic nights"), "2026-10-04T20:00:00+02:00", "2026-10-05T02:00:00+02:00", people=[me])
    early = h.shift(night["workspace"], "2026-10-05T01:00:00+02:00", "2026-10-05T05:00:00+02:00", people=[me], service=1, location=1)
    source = draft_source(h.lifecycle(early["workspace"], "validate")["workspace"])
    asked = {"shift_ids": [night["shift_id"]]} if part == "one session" else {"range": {"start": "2026-10-04", "end": "2026-10-05"}}
    whole, chosen = statuses(h, source), statuses(h, source, **asked)
    assert chosen == {night["shift_id"]: whole[night["shift_id"]]}
    people, coverage = chosen[night["shift_id"]]
    assert (list(people.values()), coverage) == (["Double-booked"], "Double-booked")


def test_a_file_about_one_person_does_not_say_that_a_colleague_is_absent(h, rota):
    source, both, _ = rota
    me, peer = h.seed["people"][:2]
    report(h, source, both)
    assert statuses(h, source, person_id=me)[both][1] == NEEDS_COVER
    people, coverage = statuses(h, source, person_id=peer)[both]
    assert (list(people.values()), coverage) == (["Scheduled"], "Needs cover")
    assert "bsent" not in download(h, "coordinator", source, person_id=peer).text


def test_a_file_about_one_person_does_not_say_that_a_colleague_is_double_booked(h):
    me, peer = h.seed["people"][:2]
    first = h.shift(h.workspace("Synthetic older rota"), people=[me, peer])
    second = h.shift(first["workspace"], "2026-10-04T11:00:00+02:00", "2026-10-04T14:00:00+02:00", people=[peer], service=1, location=1)
    both, source = first["shift_id"], published_source(h, imported_publication(h, h.lifecycle(second["workspace"], "validate")["workspace"]))
    assert statuses(h, source, person_id=peer)[both] == ({name_of(h, peer): "Double-booked"}, "Double-booked")
    people, coverage = statuses(h, source, person_id=me)[both]
    assert people == {name_of(h, me): "Scheduled"} and coverage not in ("Double-booked", "Covered")
    assert "ouble-booked" not in download(h, "coordinator", source, person_id=me).text


@pytest.mark.parametrize("beside", ["the earlier session", "the later session"])
def test_beside_a_colleagues_clash_coverage_reads_must_fix_for_either_session(h, beside):
    """A clash is one error, under one of its two sessions. The person working beside it on the other one is told as well."""
    me, peer = h.seed["people"][:2]
    early, late = ([me, peer], [peer]) if beside == "the earlier session" else ([peer], [me, peer])
    first = h.shift(h.workspace("Synthetic older rota"), people=early)
    second = h.shift(first["workspace"], "2026-10-04T11:00:00+02:00", "2026-10-04T14:00:00+02:00", people=late, service=1, location=1)
    mine = (first if beside == "the earlier session" else second)["shift_id"]
    source = published_source(h, imported_publication(h, h.lifecycle(second["workspace"], "validate")["workspace"]))
    evaluation = h.get("coordinator", f"/api/publications/{source['id']}/coverage")["evaluation"]
    assert [f["code"] for f in evaluation["findings"] if f["severity"] == "error"] == ["TIME_OVERLAP"]
    assert statuses(h, source, person_id=me) == {mine: ({name_of(h, me): "Scheduled"}, "Must fix")}


def test_coverage_beside_a_colleagues_clash_needs_no_error_of_its_own():
    """The check finds the session covered and names no error at all; the file about one person still does not say so."""
    start, end = "2026-10-04T08:00:00+00:00", "2026-10-04T12:00:00+00:00"
    shift = {"id": "s", "start": start, "end": end, "participants": [{"person_id": "a"}, {"person_id": "b"}],
             "double_booking_conflicts": [{"person_id": "b", "code": "TIME_OVERLAP"}]}
    checked = files.CoverageIndex({"s": ({"shift_id": "s", "start": start, "end": end, "status": "covered", "required": 1,
                                          "available_eligible": 1, "places_open": 0},)}, {})
    said = {person: files._coverage_value(shift, checked, person_id=person) for person in (None, "a", "b")}
    assert said == {None: "Double-booked", "a": "Must fix", "b": "Double-booked"}
    assert files._coverage_value({**shift, "double_booking_conflicts": []}, checked, person_id="a") == "Covered"


@pytest.mark.parametrize("kind", ["assignments", "print&on=2026-10-04"])
def test_a_report_about_one_person_marks_that_person_only(h, kind):
    """Asked for through the page's own address, by somebody who reads the whole team."""
    trainee, supervisor, _ = h.seed["people"]
    start, end = "2026-10-04T08:00:00+02:00", "2026-10-04T12:00:00+02:00"
    rota = h.shift(h.workspace("Synthetic teaching rota"), typ=supervision_type(h), people=[
        {"person_id": trainee, "start": start, "end": end, "participation": "trainee", "supervisor_person_id": supervisor},
        {"person_id": supervisor, "start": start, "end": end, "participation": "supervisor"}])["workspace"]
    pub = h.publish(rota)["publication_id"]
    away(h, 1, "2026-10-04T00:00:00+02:00", "2026-10-05T00:00:00+02:00")
    boss = name_of(h, supervisor)

    def report_of(person=None):
        answer = h.client("coordinator").get(f"/api/reports/{pub}?format={kind}" + (f"&person_id={person}" if person else ""))
        assert answer.status_code == 200, answer.text
        return answer.text

    def marked(text):
        """Whoever a report marks: a column of its own in the CSV, words beside the name on paper."""
        if kind == "assignments":
            rows = csv.DictReader(StringIO(text.lstrip("\ufeff"), newline=""))
            return {row["person"] for row in rows if row["absent"] == "true"} | ({boss} if "(absent)" in text else set())
        return {boss} if "(absent)" in text or "absent; " in text or "; absent)" in text else set()

    assert marked(report_of()) == {boss}
    alone = report_of(trainee)
    assert boss in alone and name_of(h, trainee) in alone and marked(alone) == set()
    assert marked(report_of(supervisor)) == {boss}


def name_of(h, person):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Person, person).display_name


def test_no_file_about_one_person_marks_their_supervisor_as_absent():
    """The file may be passed on to that person; one about everybody marks both."""
    from packages.domain import reports
    from packages.domain.participation import mark_absent
    from .test_supervision_team_reports import snapshot
    data = snapshot()
    shift = next(row for row in data["shifts"] if any(p.get("supervisor_person_id") for p in row["participants"]))
    trainee = next(p for p in shift["participants"] if p.get("supervisor_person_id"))
    who, boss = trainee["person_id"], trainee["supervisor_person_id"]
    flagged = [{**row, "absence_reports": [{"person_id": boss, "status": "submitted"}]} if row is shift else row for row in data["shifts"]]
    people = {pid: person["display_name"] for pid, person in data["people"].items()}

    def texts(person):
        marked = {**data, "shifts": mark_absent(flagged, person)}
        rows = files.presence_rows(flagged, people, {}, {}, data["timezone"], person, include_coverage=True)
        return (reports.assignments_csv(marked, "p", 1, person), files.schedule_csv(rows, "day").decode(),
                reports.schedule_print(marked, 1, True, person_id=person, stylesheet_url="/print.css"))

    assert all("(absent)" in text for text in texts(None))
    for text in texts(who):
        assert people[boss] in text and "bsent)" not in text and "Absent" not in text
    # Their own absence stays marked in a file about them.
    assert all("bsent" in text for text in texts(boss))


def test_the_file_reads_no_more_often_for_more_sessions(h):
    draft = h.shift(h.workspace("Synthetic fuller rota"), people=[h.seed["people"][0]])
    engine, reads, ids = h.app.state.engine, [], [draft["shift_id"]]
    with transaction(engine, write=True) as db:
        first = db.get(m.Shift, draft["shift_id"])
        for n in range(60):
            start = first.start + timedelta(days=1 + n // 20, minutes=30 * (n % 20))
            row = m.Shift(id=m.uid(), workspace_id=first.workspace_id, assignment_type_id=first.assignment_type_id,
                          type_revision=first.type_revision, type_snapshot=first.type_snapshot, location_id=first.location_id,
                          start=start, end=start + timedelta(minutes=30), attributes={})
            db.add(row)
            db.flush()
            db.add(m.ShiftService(shift_id=row.id, service_id=h.seed["services"][0]))
            db.add(m.Assignment(shift_id=row.id, person_id=h.seed["people"][2], start=row.start, end=row.end))
            ids.append(row.id)
    source = published_source(h, imported_publication(h, h.lifecycle(draft["workspace"], "validate")["workspace"]))
    report(h, source, ids[0])

    def observe(conn, cursor, sql, bindings, context, executemany):
        reads.append(sql)

    def count(**scope):
        reads.clear()
        event.listen(engine, "before_cursor_execute", observe)
        try:
            assert len(statuses_of(download(h, "coordinator", source, **scope))) == len(scope.get("shift_ids", ids))
        finally:
            event.remove(engine, "before_cursor_execute", observe)
        return len(reads)

    count()  # what the first request reads once
    assert count(shift_ids=ids[:3]) == count(shift_ids=ids[:40])
    assert count() < 80


def statuses_of(response):
    return {row["Session ID"] for row in csv_rows(response)}

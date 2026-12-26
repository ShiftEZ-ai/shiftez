"""The schedule files take a published session's coverage from the check the List reads, in the List's words."""
from datetime import date
from itertools import product
import json
import subprocess

import pytest
from sqlalchemy import delete, select, update

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_coverage, schedule_export
from packages.domain import schedule_export as files
from packages.domain.validation import ENGINE_VERSION, check_contracts
from .governance_support import identity
from .test_be18_command_latency import edit, worker_up
from .test_print_paper_layout_defects import PRINT_DOM
from .test_published_staffing import approval_ends, at
from .test_schedule_export import coverage_of, csv_rows, download, draft_source, issue_rota, published_source
from .test_series_overlap_publications import imported_publication

WINDOW = "/api/schedule/sessions?start=2026-10-04&end=2026-10-11"


def the_list_says(client_modules, shifts, check, *, status="published", fresh=True, ended=False):
    """{session: Status} from the drawn List's own column: what it filters by, without the count of further things wrong
    that it adds behind. `ended`: the new check of a changed draft is over without a result."""
    module = lambda name: json.dumps((client_modules / name).as_uri())
    script = f"""{PRINT_DOM}
const {{scheduleView}}=await import({module('planner_tools.js')}),{{weekView}}=await import({module('planner_week.js')}),{{setCheckEnded}}=await import({module('planner_logic.js')});
const {{shifts,check,status,fresh,ended}}=JSON.parse((await import('node:fs')).readFileSync(0,'utf8'));
const days=[...new Set(shifts.map(s=>s.start.slice(0,10)))].sort(),at=globalThis.document.createElement('div');
const ctx={{me:{{organisation:{{timezone:'UTC',week_start:0}},department:{{}}}},permits:()=>false,navigate(){{}},catalogues:{{people:[],assignment_types:[],services:[],
  locations:[],categories:[],memberships:[],rotation_types:[],programmes:[],programme_memberships:[]}}}};
const data={{workspace:{{id:'w',name:'Rota',revision:1,status,starts_on:days[0],ends_on:days.at(-1),validation:check}},shifts,wishes:[],leave:[]}};
const hooks={{name:()=>'',code:()=>'',details(){{}},view(){{}},menu:()=>[],refresh(){{}},selected:new Set(),editable:false,dnd:n=>n,fresh,checks:true}};
setCheckEnded(()=>ended);
let columns;const enough=new Error('The columns are all this needs');weekView.look={{list:own=>{{columns=own;throw enough;}}}};
try{{scheduleView(ctx,at,data,{{}},'list','rota',0,()=>{{}},hooks,{{unit:'week',days,page:0,has_previous:false,has_next:false}});}}catch(e){{if(e!==enough)throw e;}}
const {{facet,text}}=columns.find(c=>c.key==='status');
process.stdout.write(JSON.stringify(Object.fromEntries(shifts.map(s=>[s.id,[facet(s),text(s)]]))),()=>process.exit(0));"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=60, input=json.dumps(
        {"shifts": shifts, "check": check, "status": status, "fresh": fresh, "ended": ended}))
    assert out.returncode == 0, out.stderr[-3000:]
    said = json.loads(out.stdout)
    assert not [text for _, text in said.values() if text.startswith("Covered · ")]  # the file would leave out what is wrong
    return {sid: shown for sid, (shown, _) in said.items()}


START, END = "2026-10-04T08:00:00+00:00", "2026-10-04T12:00:00+00:00"
HOURS = {"its own": (START, END), "before it": ("2026-10-03T20:00:00+00:00", START), "after it": (END, "2026-10-05T04:00:00+00:00"),
         "none": (None, None), "no length": (END, END)}
# What became of a session since an earlier check: nothing, a change, a change after which its places were counted again.
SINCE = ("unchanged", "changed", "counted")


@pytest.mark.parametrize("moment", ["checked", "checking", "ended"])
def test_every_combination_reads_the_same_in_the_file_and_in_the_list(client_modules, moment):
    rows = {"covered": ("covered", 1, 1, 0), "nobody needed": ("not_staffed", 0, 0, 0), "short": ("gap", 2, 1, 1),
            "role": ("gap", 1, 1, 0), "both": ("gap", 3, 2, 2)}
    found = [(code, severity) for code in ("COVERAGE_GAP", "LEAD_NOT_QUALIFIED", "SCOPED_COVERAGE_GAP", "COVERAGE_TARGET", "MIN_REST")
             for severity in ("error", "warning")]
    shifts, coverage, findings, since, bare = [], [], [], {name: [] for name in SINCE}, []
    for number, (row, first, second, third) in enumerate(product(rows, [None, *found], [None, *found], HOURS if moment == "checked" else SINCE)):
        when = third if moment == "checked" else "its own"
        if when == "no length" and {first, second} - {None, ("MIN_REST", "error"), ("MIN_REST", "warning")}:
            continue  # missing cover lasts some time
        sid = f"s{number}"
        since.setdefault(third, []).append(sid)
        if row == "nobody needed" and not first and not second:
            bare.append(sid)
        status, required, available, places = rows[row]
        shifts.append({"id": sid, "start": START, "end": END, "assignment_type_id": "t", "type_snapshot": {"name": "Duty", "definition": {}},
                       "service_ids": [], "location_id": "l", "participants": [
                           {"id": f"{sid}-{n}", "person_id": f"p{n}", "start": START, "end": END, "participation": "staff"} for n in range(available)]})
        coverage.append({"shift_id": sid, "start": START, "end": END, "status": status, "required": required,
                         "available_eligible": available, "places_open": places})
        findings += [{"code": pair[0], "severity": pair[1], "shift_id": sid, "start": HOURS[when][0], "end": HOURS[when][1], "message": "Synthetic"}
                     for pair in dict.fromkeys((first, second)) if pair]
    # The one intended difference: the usual colleague is away and the place is filled. Only the file says whose place it was.
    shifts.append({**shifts[0], "id": "usual", "usual_assignee_unavailability": [{"person_id": "away"}]})
    coverage.append({**coverage[0], "shift_id": "usual"})
    # One that names no session, and one that reaches sessions through the scope they share.
    findings.append({"code": "MAX_HOURS", "severity": "error"})
    findings.append({"code": "SCOPED_COVERAGE_GAP", "severity": "error", "detail": {
        "affected_shift_ids": ["s0", "s1", "s2"], "required": 2, "available": 1}})
    # An error about something else that sessions share: it names none of them as its own.
    findings.append({"code": "HANDOVER_OVERLAP", "severity": "error", "message": "Synthetic", "detail": {"affected_shift_ids": bare}})
    # What is grouped under a finding, in short form or naming a session of its own.
    findings.append({"code": "MIN_REST", "severity": "warning", "shift_id": "s3", "detail": {"derived_findings": [
        {"message": "Synthetic", "detail": {}}, {"code": "MIN_REST", "severity": "error", "shift_id": "s4", "person_id": None, "rule_id": None, "detail": {}},
        {"code": "LEAD_GAP", "severity": "error", "shift_id": "s5", "person_id": None, "rule_id": None, "detail": {}}]}})
    check = {"engine_version": ENGINE_VERSION, "contracts": check_contracts(), "coverage": coverage, "findings": findings}
    if moment == "checked":
        index = files.live_coverage_index(check)
    else:
        check |= {"stale_shift_ids": since["changed"] + since["counted"], "counted_shift_ids": since["counted"]}
        index = files.earlier_coverage_index(check, running=moment == "checking")
    assert index is not None and len(bare) >= 3
    said = the_list_says(client_modules, shifts, check, status="draft", fresh=moment == "checked", ended=moment == "ended")
    in_files = {shift["id"]: files._coverage_value(shift, index) for shift in shifts}
    different = {sid: (value, said[sid]) for sid, value in in_files.items() if value != said[sid]}
    assert different == ({"usual": ("Covered usual absence", "Covered")} if moment == "checked" else {}), (
        len(different), dict(list(different.items())[:5]))
    expected = {"checked": {"Covered", "Must fix", "Advisory gap", "Mandatory headcount gap"},
                "checking": {"Unknown", "Must fix", "Checking", "Mandatory headcount gap · Checking"},
                "ended": {"Unknown", "Must fix", "Not checked since the last change", "Must fix · Not checked since the last change",
                          "Mandatory headcount gap · Not checked since the last change"}}[moment]
    assert expected <= set(said.values()), set(said.values())
    assert {said[sid] for sid in bare} == {"checked": {"Must fix"}, "checking": {"Must fix", "Checking"},
                                           "ended": {"Must fix", "Must fix · Not checked since the last change"}}[moment]
    assert moment == "checked" or not [value for value in said.values() if value.startswith("Covered")]


@pytest.fixture
def rota(h):
    identity(h, "programme_lead", ["programme_lead"])
    source, _, both, other = issue_rota(h)
    return source, both, other


def in_file(h, source, role="coordinator", **scope):
    return {row["Session ID"]: coverage_of(row) for row in csv_rows(download(h, role, source, **scope))}


def in_list(h, client_modules, source, role="coordinator"):
    read = h.get(role, WINDOW)
    check = {"coverage": read["coverage"], "findings": read["findings"]} if role == "programme_lead" else h.get(
        role, f"/api/publications/{source['id']}/coverage")["evaluation"]
    return the_list_says(client_modules, read["shifts"], check)


def end_permission(h, person):
    """The person may no longer work in the clinic: nobody is absent, yet the duty is not covered any more."""
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == h.seed["people"][person])):
            row.ends_on = date(2026, 10, 5)
        db.get(m.Organisation, h.seed["organisation_id"]).input_revision += 1


def test_what_changed_since_publication_is_in_the_file_as_in_the_list(h, rota, client_modules):
    source, both, other = rota
    assert in_file(h, source) == in_list(h, client_modules, source) == {both: "Covered", other: "Covered"}
    assert heads(h, source) == ["Coverage"]
    end_permission(h, 1)
    now = in_file(h, source)
    assert now == in_list(h, client_modules, source) and now[both] == "Covered" and now[other] not in ("Covered", "Unknown")
    # Who reads the stored check in the List reads it in the file as well.
    assert in_file(h, source, "programme_lead") == in_list(h, client_modules, source, "programme_lead")


def test_files_give_staff_the_staffing_as_published(h, monkeypatch):
    """As the Schedule does: a coordinator's file has the staffing as it stands now, a programme lead's as it was published.
    A staff member's file is about their duties alone, stays as it was, and asks for no new check."""
    own, peer = h.seed["people"][:2]
    identity(h, "programme_lead", ["programme_lead"])
    two = h.configure("assignment_types", {"name": "Synthetic duty for two", "starts_on": "2020-01-01",
                                           "definition": {"requirements": [{"minimum": 2}]}})["record"]["id"]
    rota = h.shift(h.workspace("Synthetic duties"), at(6, 8), at(6, 12), people=[own, peer], typ=two)
    duty = rota["shift_id"]
    source = published_source(h, h.publish(h.lifecycle(rota["workspace"], "validate")["workspace"])["publication_id"])

    def staff_reads():
        staffing = h.get("staff", f"/api/publications/{source['id']}/coverage")["evaluation"]["coverage"]
        assert [(row["shift_id"], row["places_open"], row["status"]) for row in staffing] == [(duty, 0, "covered")]
        return download(h, "staff", source, include_findings=True).text

    published = staff_reads()
    assert "Coverage" not in published and [row["Session ID"] for row in csv_rows(download(h, "staff", source))] == [duty]
    assert in_file(h, source) == in_file(h, source, "programme_lead") == {duty: "Covered"}
    approval_ends(h, peer, "2026-10-05")
    assert in_file(h, source)[duty] not in ("Covered", "Unknown")
    assert in_file(h, source, "programme_lead") == {duty: "Covered"}
    monkeypatch.setattr(published_coverage, "evaluate", lambda *a, **k: pytest.fail("Staff read what was published"))
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection))
    assert staff_reads() == published


def test_somebody_in_three_sessions_at_once_leaves_the_other_sessions_their_coverage(h, client_modules):
    """The check groups the clashes of one person under one finding, the further ones in short form."""
    me, peer = h.seed["people"][:2]
    rota = h.shift(h.workspace("Synthetic older rota"), "2026-10-05T08:00:00+02:00", "2026-10-05T12:00:00+02:00", people=[peer])
    apart = rota["shift_id"]
    for place in (0, 1, 1):
        rota = h.shift(rota["workspace"], people=[me], service=place, location=place)
    checked = h.lifecycle(rota["workspace"], "validate")["workspace"]
    source = published_source(h, imported_publication(h, checked))
    evaluation = h.get("coordinator", f"/api/publications/{source['id']}/coverage")["evaluation"]
    assert any((f.get("detail") or {}).get("derived_findings") for f in evaluation["findings"])
    said = in_file(h, source)
    assert said == in_list(h, client_modules, source)
    assert said.pop(apart) == "Covered" and list(said.values()) == ["Double-booked"] * 3


@pytest.mark.parametrize("starts, ends", [("12:00", "15:00"), ("14:00", "17:00")])
def test_too_little_rest_is_said_of_its_session_and_of_no_other(h, client_modules, starts, ends):
    """The hours of a short rest are those between the two duties: outside both, and none at all when they follow directly."""
    me, peer = h.seed["people"][:2]
    h.policy({"kind": "min_rest", "hours": 11})
    rota = h.shift(h.workspace("Synthetic older rota"), "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[peer])
    apart = rota["shift_id"]
    rota = h.shift(rota["workspace"], people=[me])
    rota = h.shift(rota["workspace"], f"2026-10-04T{starts}:00+02:00", f"2026-10-04T{ends}:00+02:00", people=[me])
    source = published_source(h, imported_publication(h, h.lifecycle(rota["workspace"], "validate")["workspace"]))
    evaluation = h.get("coordinator", f"/api/publications/{source['id']}/coverage")["evaluation"]
    assert [f["shift_id"] for f in evaluation["findings"] if f["code"] == "MIN_REST"] == [rota["shift_id"]]
    said = in_file(h, source)
    assert said == in_list(h, client_modules, source)
    assert said[rota["shift_id"]] == "Must fix" and said[apart] == "Covered"


def test_a_missed_travel_time_leaves_a_published_rota_its_coverage(h, client_modules):
    """As advice it can be published. Two duties directly after each other leave no time at all, which is no broken check."""
    me, peer = h.seed["people"][:2]
    here, there = h.seed["locations"][:2]
    h.policy({"kind": "travel_buffer", "from_location_id": here, "to_location_id": there, "minutes": 30}, severity="advisory")
    rota = h.shift(h.workspace("Synthetic two places"), "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[peer])
    rota = h.shift(rota["workspace"], people=[me])
    rota = h.shift(rota["workspace"], "2026-10-04T12:00:00+02:00", "2026-10-04T15:00:00+02:00", people=[me], location=1)
    source = published_source(h, h.publish(rota["workspace"])["publication_id"])
    identity(h, "programme_lead", ["programme_lead"])
    for role in ("coordinator", "programme_lead"):
        said = in_file(h, source, role)
        assert said == in_list(h, client_modules, source, role) and set(said.values()) == {"Covered"} and len(said) == 3


def test_the_lists_check_is_used_again_and_a_refused_download_makes_none(h, rota, monkeypatch):
    source, both, other = rota
    h.get("coordinator", f"/api/publications/{source['id']}/coverage")
    monkeypatch.setattr(published_coverage, "evaluate", lambda *a, **k: pytest.fail("The List has made this check"))
    assert in_file(h, source) == {both: "Covered", other: "Covered"}
    end_permission(h, 1)
    outside = {"start": "2026-10-04", "end": "2026-12-01"}
    for asked, scope, status in (({"sequence": source["sequence"] + 1}, {}, 409), ({"current": False}, {}, 409),
                                 ({"in_force_until": "2026-10-09"}, {}, 409), ({}, {"range": outside}, 422),
                                 ({}, {"shift_ids": [m.uid()]}, 404)):
        download(h, "coordinator", {**source, **asked}, status=status, **scope)
    assert csv_rows(download(h, "coordinator", source, shift_ids=[])) == []  # nothing to say, so nothing to check
    assert set(in_file(h, source, "programme_lead").values()) == {"Covered"}


def test_a_check_that_takes_too_long_is_left_out(h, rota, monkeypatch):
    source, both, other = rota
    monkeypatch.setattr(schedule_export, "CHECK_SECONDS", -1)
    assert in_file(h, source) == {both: "Unknown", other: "Unknown"}
    assert heads(h, source) == [LATE]
    # The findings are the ones the rota was published with, whatever became of the new check.
    assert '"Validation findings"' in download(h, "coordinator", source, include_findings=True).text.splitlines()


def test_a_change_between_the_check_and_the_file_leaves_it_out(h, rota, monkeypatch):
    source, both, other = rota
    made = schedule_export.coverage_check

    def overtaken(db, actor, value):
        return {**made(db, actor, value), "stamp": "older"}

    monkeypatch.setattr(schedule_export, "coverage_check", overtaken)
    assert in_file(h, source) == {both: "Unknown", other: "Unknown"} and heads(h, source) == [LATE]


def test_the_check_is_made_before_the_audited_write(h, rota, monkeypatch):
    source, both, other = rota
    order, evaluate, record = [], published_coverage.evaluate, schedule_export._record_export_audit
    monkeypatch.setattr(published_coverage, "evaluate", lambda *a, **k: (order.append("check"), evaluate(*a, **k))[1])
    begin = schedule_export.download
    monkeypatch.setattr(schedule_export, "download", lambda *a, **k: (order.append("write"), begin(*a, **k))[1])
    monkeypatch.setattr(schedule_export, "_record_export_audit", lambda *a, **k: (order.append("audit"), record(*a, **k))[1])
    in_file(h, source)
    assert order == ["check", "write", "audit"]


LATE = "Coverage (check not finished, download again)"


def heads(h, source):
    return [name for name in csv_rows(download(h, "coordinator", source))[0] if name.startswith("Coverage")]


def test_an_older_check_says_what_is_wrong_and_that_it_is_old(h, client_modules):
    """Never better than the List, and never an old answer without a word."""
    h.policy({"kind": "minimum_cover", "minimum": 2})
    me, peer, _ = h.seed["people"]
    short = h.shift(h.workspace("Synthetic draft"), people=[me])
    full = h.shift(short["workspace"], "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[me, peer])
    short, full = short["shift_id"], full["shift_id"]
    draft = h.lifecycle(h.detail(full_workspace(h, full))["workspace"], "validate")["workspace"]
    source = draft_source(draft)
    assert heads(h, source) == ["Coverage"]
    detail = h.detail(draft)
    before = in_file(h, source)
    assert before == the_list_says(client_modules, detail["shifts"], detail["workspace"]["validation"], status="draft")
    assert before[short].startswith("Mandatory headcount gap") and before[full] == "Covered"

    h.policy({"kind": "min_rest", "hours": 11})
    running = h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "validation"},
                        revision=h.detail(draft)["workspace"]["revision"])["job"]
    source = draft_source(h.detail(draft)["workspace"])
    assert heads(h, source) == ["Coverage (being checked)"]
    was = {short: before[short], full: "Unknown"}
    detail = h.detail(draft)
    assert in_file(h, source) == was == the_list_says(
        client_modules, detail["shifts"], detail["workspace"]["validation"], status="draft", fresh=False)

    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job).where(m.Job.id == running["id"]).values(status="cancelled", completed_at=m.now()))
    assert heads(h, source) == ["Coverage (not checked since the last change)"]
    detail = h.detail(draft)
    assert detail["workspace"]["validation_current"] is False
    assert in_file(h, source) == was == the_list_says(
        client_modules, detail["shifts"], detail["workspace"]["validation"], status="draft", fresh=False)


def test_a_session_changed_since_the_check_says_nothing_old(h, client_modules):
    """While the new check is on its way: only the places counted open after the change. If it ends without a result, both
    changed sessions still wait. The session nobody touched keeps what was found."""
    me = h.seed["people"][0]
    emptied = h.shift(h.workspace("Synthetic draft"), people=[me])
    filled = h.shift(emptied["workspace"], "2026-10-06T08:00:00+02:00", "2026-10-06T12:00:00+02:00", people=[])
    same = h.shift(filled["workspace"], "2026-10-07T08:00:00+02:00", "2026-10-07T12:00:00+02:00", people=[])
    emptied, filled, same = (made["shift_id"] for made in (emptied, filled, same))
    draft = h.lifecycle(h.detail(full_workspace(h, same))["workspace"], "validate")["workspace"]
    was = in_file(h, draft_source(draft))
    assert was == {emptied: "Covered", filled: "Mandatory headcount gap", same: "Mandatory headcount gap"}
    worker_up(h)

    def both(ended):
        detail = h.detail(draft)
        said = in_file(h, draft_source(detail["workspace"]))
        assert said == the_list_says(client_modules, detail["shifts"], detail["workspace"]["validation"], status="draft",
                                     fresh=False, ended=ended)
        return said, heads(h, draft_source(detail["workspace"]))

    for sid, people in ((emptied, []), (filled, [me])):
        shift = next(row for row in h.detail(draft)["shifts"] if row["id"] == sid)
        edit(h, h.detail(draft)["workspace"], shift, [{"person_id": person, "start": shift["start"], "end": shift["end"]} for person in people])
    said, head = both(ended=False)
    assert head == ["Coverage (being checked)"]
    assert said == {emptied: "Mandatory headcount gap · Checking", filled: "Checking", same: was[same]}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(update(m.Job).where(m.Job.workspace_id == draft["id"], m.Job.status.in_(["queued", "running"])).values(
            status="failed", completed_at=m.now()))
    said, head = both(ended=True)
    assert head == ["Coverage (not checked since the last change)"]
    assert {said[emptied], said[filled]} <= {"Mandatory headcount gap · Not checked since the last change", "Not checked since the last change"}
    assert said[same] == was[same]


def full_workspace(h, shift_id):
    with transaction(h.app.state.engine) as db:
        return db.get(m.Shift, shift_id).workspace_id


def test_a_draft_never_checked_says_so(h):
    draft = h.shift(h.workspace("Synthetic new draft"))["workspace"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Workspace, draft["id"]).validation = None
    assert heads(h, draft_source(draft)) == ["Coverage (not checked yet)"]
    assert set(in_file(h, draft_source(draft)).values()) == {"Unknown"}
    h.command("coordinator", "job.create", {"workspace_id": draft["id"], "kind": "validation"}, revision=h.detail(draft)["workspace"]["revision"])
    source = draft_source(h.detail(draft)["workspace"])
    assert heads(h, source) == ["Coverage (being checked)"] and set(in_file(h, source).values()) == {"Unknown"}


def test_a_checked_change_to_a_published_rota_has_its_coverage(h, rota):
    source, both, other = rota
    shift = next(s for s in h.get("coordinator", f"/api/publications/{source['id']}")["snapshot"]["shifts"] if s["id"] == both)
    mine = next(p for p in shift["participants"] if p["person_id"] == h.seed["people"][0])
    changed = h.command("coordinator", "publication.change", {"kind": "replace", "shift_id": both, "assignment_id": mine["id"],
        "person_id": h.seed["people"][2], "reason": "Synthetic cover"}, target=source["id"])["workspace"]
    detail = h.detail(changed)
    assert detail["workspace"]["validation"]["scope"] == "published_changes"
    current = detail["workspace"]["validation_current"] or (detail.get("health") or {}).get("fresh") is True
    assert current and heads(h, draft_source(detail["workspace"])) == ["Coverage"]
    assert set(in_file(h, draft_source(detail["workspace"])).values()) == {"Covered"}

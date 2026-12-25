"""The schedule files take a published session's coverage from the check the List reads, in the List's words."""
from datetime import date
from itertools import product
import json
import subprocess

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_coverage, schedule_export
from packages.domain import schedule_export as files
from packages.domain.validation import ENGINE_VERSION, check_contracts
from .governance_support import identity
from .test_client_app_fragments import cut
from .test_schedule_export import csv_rows, download, issue_rota, published_source
from .test_series_overlap_publications import imported_publication

WINDOW = "/api/schedule/sessions?start=2026-10-04&end=2026-10-11"


def the_list_says(client_modules, shifts, check):
    """{session: Status} from the List's own compiled lines (planner_tools.ts scheduleView)."""
    source = (client_modules / "planner_tools.js").read_text(encoding="utf-8")
    module = lambda name: json.dumps((client_modules / name).as_uri())
    script = (f"const {{coverageProjection,coverageText,ownDutyCoverage,absentFrom}}=await import({module('planner_logic.js')}),"
              f"{{sessionNow}}=await import({module('double_booking.js')}),{{LEVEL_WORDS}}=await import({module('issue_marker.js')}),"
              "{shifts,check:v}=JSON.parse((await import('node:fs')).readFileSync(0,'utf8')),"
              "data={workspace:{status:'published',validation:v}},week={checks:true,fresh:true},"
              "errs=new Set((v.findings||[]).filter(f=>f.severity==='error'&&f.shift_id).map(f=>f.shift_id));\n"
              + cut(source, r"\n( *const findingsOf = new Map\(\);.*?)\n *const toneOf = ")
              + "\nconsole.log(JSON.stringify(Object.fromEntries(shifts.map(s=>[s.id,state(s)]))));")
    out = subprocess.run(["node", "--input-type=module", "-e", script], input=json.dumps({"shifts": shifts, "check": check}),
                         capture_output=True, text=True, timeout=60)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


def test_every_combination_reads_the_same_in_the_file_and_in_the_list(client_modules):
    start, end = "2026-10-04T08:00:00+00:00", "2026-10-04T12:00:00+00:00"
    hours = {"its own": (start, end), "before it": ("2026-10-03T20:00:00+00:00", start), "after it": (end, "2026-10-05T04:00:00+00:00"),
             "none": (None, None), "no length": (end, end)}
    rows = {"covered": ("covered", 1, 1, 0), "nobody needed": ("not_staffed", 0, 0, 0), "short": ("gap", 2, 1, 1),
            "role": ("gap", 1, 1, 0), "both": ("gap", 3, 2, 2)}
    found = [(code, severity) for code in ("COVERAGE_GAP", "LEAD_NOT_QUALIFIED", "SCOPED_COVERAGE_GAP", "COVERAGE_TARGET", "MIN_REST")
             for severity in ("error", "warning")]
    shifts, coverage, findings = [], [], []
    for number, (row, first, second, when) in enumerate(product(rows, [None, *found], [None, *found], hours)):
        if when == "no length" and {first, second} - {None, ("MIN_REST", "error"), ("MIN_REST", "warning")}:
            continue  # missing cover lasts some time
        sid = f"s{number}"
        status, required, available, places = rows[row]
        shifts.append({"id": sid, "start": start, "end": end, "participants": []})
        coverage.append({"shift_id": sid, "start": start, "end": end, "status": status, "required": required,
                         "available_eligible": available, "places_open": places})
        findings += [{"code": pair[0], "severity": pair[1], "shift_id": sid, "start": hours[when][0], "end": hours[when][1]}
                     for pair in dict.fromkeys((first, second)) if pair]
    # One that names no session, and one that reaches a session through the scope it shares.
    findings.append({"code": "MAX_HOURS", "severity": "error"})
    findings.append({"code": "SCOPED_COVERAGE_GAP", "severity": "error", "detail": {"affected_shift_ids": ["s0"], "required": 2, "available": 1}})
    # What is grouped under a finding, in short form or naming a session of its own.
    findings.append({"code": "MIN_REST", "severity": "warning", "shift_id": "s1", "detail": {"derived_findings": [
        {"message": "Synthetic"}, {"code": "MIN_REST", "severity": "error", "shift_id": "s2", "person_id": None, "rule_id": None},
        {"code": "LEAD_GAP", "severity": "error", "shift_id": "s3", "person_id": None, "rule_id": None}]}})
    index = files.live_coverage_index({"engine_version": ENGINE_VERSION, "contracts": check_contracts(), "coverage": coverage,
                                       "findings": findings})
    assert index is not None
    said = the_list_says(client_modules, shifts, {"coverage": coverage, "findings": findings})
    different = {shift["id"]: (files._coverage_value(shift, index), said[shift["id"]]) for shift in shifts
                 if files._coverage_value(shift, index) != said[shift["id"]]}
    assert not different, dict(list(different.items())[:5])
    assert {"Covered", "Must fix", "Advisory gap", "Mandatory headcount gap"} <= set(said.values())


@pytest.fixture
def rota(h):
    identity(h, "programme_lead", ["programme_lead"])
    source, _, both, other = issue_rota(h)
    return source, both, other


def in_file(h, source, role="coordinator", **scope):
    return {row["Session ID"]: row["Coverage"] for row in csv_rows(download(h, role, source, **scope))}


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
    end_permission(h, 1)
    now = in_file(h, source)
    assert now == in_list(h, client_modules, source) and now[both] == "Covered" and now[other] not in ("Covered", "Unknown")
    # Who reads the stored check in the List reads it in the file as well.
    assert in_file(h, source, "programme_lead") == in_list(h, client_modules, source, "programme_lead")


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


def test_the_lists_check_is_used_again_and_a_refused_download_makes_none(h, rota, monkeypatch):
    source, both, other = rota
    h.get("coordinator", f"/api/publications/{source['id']}/coverage")
    monkeypatch.setattr(published_coverage, "evaluate", lambda *a, **k: pytest.fail("The List has made this check"))
    assert in_file(h, source) == {both: "Covered", other: "Covered"}
    end_permission(h, 1)
    download(h, "coordinator", {**source, "sequence": source["sequence"] + 1}, status=409)
    assert set(in_file(h, source, "programme_lead").values()) == {"Covered"}


def test_a_check_that_takes_too_long_is_left_out(h, rota, monkeypatch):
    source, both, other = rota
    monkeypatch.setattr(schedule_export, "CHECK_SECONDS", -1)
    assert in_file(h, source) == {both: "Unknown", other: "Unknown"}


def test_a_change_between_the_check_and_the_file_leaves_it_out(h, rota, monkeypatch):
    source, both, other = rota
    made = schedule_export.coverage_check

    def overtaken(db, actor, value):
        return {**made(db, actor, value), "stamp": "older"}

    monkeypatch.setattr(schedule_export, "coverage_check", overtaken)
    assert in_file(h, source) == {both: "Unknown", other: "Unknown"}


def test_the_check_is_made_before_the_audited_write(h, rota, monkeypatch):
    source, both, other = rota
    order, evaluate, record = [], published_coverage.evaluate, schedule_export._record_export_audit
    monkeypatch.setattr(published_coverage, "evaluate", lambda *a, **k: (order.append("check"), evaluate(*a, **k))[1])
    begin = schedule_export.download
    monkeypatch.setattr(schedule_export, "download", lambda *a, **k: (order.append("write"), begin(*a, **k))[1])
    monkeypatch.setattr(schedule_export, "_record_export_audit", lambda *a, **k: (order.append("audit"), record(*a, **k))[1])
    in_file(h, source)
    assert order == ["check", "write", "audit"]

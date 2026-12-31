"""Regression coverage for durable request/leave provenance lifecycle semantics."""
from datetime import datetime, timedelta, UTC
from itertools import combinations
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.request_leave_provenance import effective_status, provenance_values, row_is_operational
from packages.domain.time import now
from packages.domain.validation import attendance_blockers


def test_request_and_availability_have_the_same_durable_provenance_columns():
    expected = {"source_kind", "source_ref", "import_batch_id", "import_row_no", "category",
                "effective_from", "effective_until", "unresolved"}
    assert expected <= set(m.RequestRecord.__table__.columns.keys())
    assert expected <= set(m.Availability.__table__.columns.keys())


def test_import_provenance_is_typed_and_traceable():
    values = provenance_values(source_kind="import", source_ref="leave.csv#row-7",
                               import_batch_id="batch-1", import_row_no=7, category="leave")
    assert values == {
        "source_kind": "import", "source_ref": "leave.csv#row-7", "import_batch_id": "batch-1",
        "import_row_no": 7, "category": "leave", "unresolved": False,
        "effective_from": None, "effective_until": None,
    }


def test_unresolved_period_is_fail_closed_and_visible():
    row = SimpleNamespace(unresolved=True, status="unresolved", retracted=False,
                          effective_until=None, end=None)
    assert effective_status(row) == "unresolved"
    assert row_is_operational(row)


def test_effective_until_retires_without_mutating_the_row():
    until = now() - timedelta(days=1)
    row = SimpleNamespace(unresolved=False, status="approved", retracted=False,
                          effective_until=until, end=until + timedelta(days=2))
    assert effective_status(row) == "retired"
    assert row.status == "approved"
    assert row_is_operational(row) is False


def test_snapshot_mapping_preserves_unresolved_and_retired_states():
    unresolved = {"unresolved": True, "status": "unresolved", "effective_until": None, "retracted": False}
    retired = {"unresolved": False, "status": "approved", "effective_until": now() - timedelta(days=1),
               "retracted": False}
    assert effective_status(unresolved) == "unresolved"
    assert effective_status(retired) == "retired"
    assert row_is_operational(unresolved)
    assert not row_is_operational(retired)


def test_unresolved_period_is_explicit_in_preflight_blocker_message():
    data = {
        "people": {"p1": {"active": True}},
        "availability": [{"id": "a1", "person_id": "p1", "start": "2026-01-01T08:00:00+00:00",
                           "end": "2026-01-01T12:00:00+00:00", "unresolved": True, "status": "unresolved",
                           "effective_until": None, "retracted": False}],
    }
    shift = {"start": "2026-01-01T09:00:00+00:00", "end": "2026-01-01T10:00:00+00:00"}
    blockers = list(attendance_blockers(data, shift, {}, "p1",
                                        datetime(2026, 1, 1, 9, tzinfo=UTC),
                                        datetime(2026, 1, 1, 10, tzinfo=UTC)))
    assert any("Unresolved" in message for _, message, _, _ in blockers)


def test_unresolved_availability_with_false_count_is_kept_and_blocks_generation(h):
    """Snapshot projection must keep unresolved leave even when its count flag is false."""
    from packages.domain.cp_sat import generate
    from packages.domain.validation import evaluate
    from packages.domain.time import aware

    people = [h.seed['people'][0]]
    workspace = h.shift(h.workspace(), people=people)['workspace']
    start, end = aware('2026-10-04T08:00:00+02:00'), aware('2026-10-04T12:00:00+02:00')
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Availability(
            department_id=h.seed['department_id'], person_id=person, start=start, end=end,
            kind='recorded_leave', counts_as_unavailable=False, private_reason='Synthetic unresolved leave',
            recorded_by=h.seed['identities']['coordinator'], status='unresolved', unresolved=True,
        ) for person in h.seed['people'])
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        organisation.availability_revision += 1

    snapshot = h.snapshot(workspace)
    rows = [row for row in snapshot['availability'] if row['unresolved']]
    assert {row['person_id'] for row in rows} == set(h.seed['people'])
    assert all(not row['counts_as_unavailable'] for row in rows)
    evaluation = evaluate(snapshot, explain_findings=False)
    assert any(row['code'] == 'UNAVAILABLE' for row in evaluation['findings'])
    result = generate(snapshot, 5, workers=1, deterministic=True)
    assert not result['additions']


def test_a_snapshot_row_retires_by_its_iso_text():
    row = {"unresolved": False, "status": "approved", "retracted": False,
           "effective_until": (now() - timedelta(days=1)).isoformat()}
    assert effective_status(row) == "retired"
    assert effective_status(row, now() - timedelta(days=2)) == "approved"


@pytest.mark.parametrize("harness", ["h", pytest.param("pg", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"])
def test_an_unresolved_request_is_stored_and_listed_on_the_migrated_schema(harness, request):
    """The first schema's status check refused both new states until 0195 replaced it."""
    h = request.getfixturevalue(harness)
    made = h.command("staff", "request.create", {
        "person_id": h.seed["people"][0], "start": "2026-10-08T00:00:00+03:00", "end": "2026-10-09T00:00:00+03:00",
        "private_reason": "Synthetic unresolved period", "unresolved": True})["record"]
    assert made["status"] == "unresolved" and made["source_kind"] == "unresolved_source"
    listed, = [row for row in h.get("staff", "/api/requests/all")["items"] if row["id"] == made["id"]]
    assert (listed["stage"], listed["effective_status"]) == ("unresolved", "unresolved")


def test_bulk_reads_the_dates_of_an_absence_and_not_its_provenance(h):
    from apps.api.services import bulk_selection as bulk
    from packages.domain.time import aware
    from .test_bulk_selection import actor

    states = {"2026-10-01": "ended", "2026-10-04": "current", "2026-10-06": "future"}
    with transaction(h.app.state.engine, write=True) as db:
        rows = {}
        for day, expected in states.items():
            row = m.Availability(
                department_id=h.seed["department_id"], person_id=h.seed["people"][0], start=aware(day + "T08:00:00+00:00"),
                end=aware(day + "T12:00:00+00:00"), kind="recorded_leave", private_reason="Synthetic absence",
                recorded_by=h.seed["identities"]["coordinator"], status="unresolved", unresolved=True)
            db.add(row)
            db.flush()
            rows[row.id] = expected
    with transaction(h.app.state.engine) as db:
        found = bulk.rows(db, actor(db, h, "coordinator"), {"selection": {"collection": "availability",
            "where": {"as_of": "2026-10-04"}}, "columns": ["status"], "limit": 100})["rows"]
    assert {row["id"]: row["status"] for row in found} == rows


@pytest.mark.parametrize("bad", [-1, "1"])
def test_import_row_number_is_rejected(bad):
    with pytest.raises(ValueError):
        provenance_values(source_kind="import", import_row_no=bad)


HARNESSES = ["h", pytest.param("pg", marks=pytest.mark.postgres)]


@pytest.mark.parametrize("harness", HARNESSES, ids=["sqlite", "postgres"])
def test_every_mix_of_stages_lists_and_counts_a_recorded_absence_once(harness, request):
    """A mixed choice asked for one retracted value and one status together, so it hid rows that matched either."""
    h = request.getfixturevalue(harness)
    stage_of = {}
    for day, (unresolved, retracted, stage) in enumerate([
            (False, False, "approved"), (True, False, "unresolved"), (False, True, "withdrawn"), (True, True, "withdrawn")], 1):
        row = h.command("coordinator", "availability.record", {
            "person_id": h.seed["people"][0], "kind": "recorded_leave", "start": f"2026-10-{day:02}T00:00:00+02:00",
            "end": f"2026-10-{day:02}T12:00:00+02:00", "private_reason": "Synthetic leave", "unresolved": unresolved})["record"]
        if retracted:
            h.command("coordinator", "availability.retract", {"reason": "Synthetic retraction"}, row["id"], row["revision"])
        stage_of[row["id"]] = stage
    totals = {"approved": 1, "unresolved": 1, "withdrawn": 2}
    choices = ("waiting", "approved", "declined", "withdrawn", "unresolved", "expired")
    for size in range(len(choices) + 1):
        for chosen in combinations(choices, size):
            page = h.get("coordinator", "/api/requests/all" + ("?status=" + ",".join(chosen) if chosen else ""))
            expected = {ident: stage for ident, stage in stage_of.items() if not chosen or stage in chosen}
            assert {row["id"]: row["stage"] for row in page["items"]} == expected, chosen
            assert page["total"] == len(expected), chosen
            assert {stage: n for stage, n in page["counts"]["stages"].items() if n} == totals, chosen


SOURCE = "Synthetic typed source"


def stored_texts(h):
    """Every table that holds the typed source, read as text."""
    with transaction(h.app.state.engine) as db:
        return {table.name for table in m.Base.metadata.sorted_tables
                if SOURCE in json.dumps([list(row) for row in db.execute(select(table))], default=str)}


@pytest.mark.parametrize("harness", HARNESSES, ids=["sqlite", "postgres"])
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_a_typed_source_lives_only_on_its_record_and_goes_with_the_leaver(harness, bulk, request):
    h = request.getfixturevalue(harness)
    pid, reason = h.seed["people"][0], {"reason": "Synthetic change"}

    def run(role, kind, payload, row=None):
        if not bulk:
            return h.command(role, kind, payload, *((row["id"], row["revision"]) if row else ()))["record"]
        item = {"payload": payload, **({"target_id": row["id"], "expected_revision": row["revision"]} if row else {})}
        return h.command(role, "bulk.apply", {"item_kind": kind, "items": [item], **reason})["items"][0]["results"][0]["record"]

    period = lambda day: {"person_id": pid, "start": f"2026-10-{day}T08:00:00+02:00", "end": f"2026-10-{day}T12:00:00+02:00",  # noqa: E731
                          "private_reason": "Synthetic private reason", "source_ref": SOURCE}
    leave = run("coordinator", "availability.record", {**period("04"), "kind": "recorded_leave"})
    leave = run("coordinator", "availability.update", {"end": "2026-10-04T13:00:00+02:00", **reason}, leave)
    leave = run("coordinator", "availability.retract", reason, leave)
    leave = run("coordinator", "availability.restore", reason, leave)

    asked = h.command("staff", "request.create", period("08"))["record"]
    changed = {key: value for key, value in period("09").items() if key != "source_ref"}
    edited = h.command("staff", "request.edit", changed, asked["id"], asked["revision"])
    undo = edited["undo"]
    asked = h.command("staff", undo["kind"], undo["payload"], undo["target_id"], undo["expected_revision"])["record"]
    decided = run("approver", "request.decide", {"decision": "approve", "reason": "Synthetic approval"}, asked)
    assert decided["status"] == "approved"

    # A check keeps the inputs it read, this person's leave among them.
    workspace = h.shift(h.workspace(), people=[h.seed["people"][1]])["workspace"]
    h.command("coordinator", "job.create", {"workspace_id": workspace["id"], "kind": "feasibility"},
              workspace["id"], workspace["revision"])
    with transaction(h.app.state.engine) as db:
        assert [db.get(m.Availability, leave["id"]).source_ref, db.get(m.RequestRecord, asked["id"]).source_ref] == [SOURCE] * 2
        assert db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.object_id == leave["id"]).limit(1))
        assert leave["id"] in json.dumps(list(db.scalars(select(m.CommandReceipt.result))))
        assert leave["id"] in json.dumps(list(db.scalars(select(m.Job.input_snapshot))))
    assert stored_texts(h) == {"availability", "requests"}

    person = next(row for row in h.get("admin", "/api/catalogues?include=people&people_scope=department")["people"] if row["id"] == pid)
    person = h.configure("people", {"display_name": person["display_name"], "active": False}, pid, person["revision"])["record"]
    if bulk:
        h.command("admin", "bulk.apply", {"item_kind": "person.anonymise", "items": [
            {"target_id": pid, "expected_revision": person["revision"], "payload": reason}], **reason})
    else:
        h.command("admin", "person.anonymise", reason, pid, person["revision"])
    assert stored_texts(h) == set()


def test_changing_a_request_keeps_where_it_came_from(h):
    period = {"person_id": h.seed["people"][0], "start": "2026-10-08T08:00:00+02:00", "end": "2026-10-08T12:00:00+02:00",
              "private_reason": "Synthetic private reason"}
    row = h.command("staff", "request.create", {**period, "source_ref": SOURCE})["record"]
    refused = h.command("staff", "request.edit", {**period, "source_ref": "Another source"}, row["id"], row["revision"], status=422)
    assert refused["error"]["code"] == "REQUEST_SOURCE_CHANGED"
    refused = h.command("staff", "request.edit", period, row["id"], row["revision"], status=422)
    assert refused["error"]["code"] == "NOTHING_TO_CHANGE"
    h.command("staff", "request.edit", {**period, "end": "2026-10-08T13:00:00+02:00", "source_ref": SOURCE},
              row["id"], row["revision"])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, row["id"]).source_ref == SOURCE

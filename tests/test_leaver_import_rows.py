"""person.anonymise also empties the rows stored imports recorded for the person; those rows then plan nothing."""
import json

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from apps.api.services.audit_log import former_staff_label
from tests.test_bulk_nested_limits import limits
from tests.governance_support import identity, second_department
from tests.test_leaver_contacts import DATABASES, PEOPLE, REASON, anonymise, current, leave
from tests.test_leaver_field_classification import PERSONAL, texts
from tests.test_organisation_isolation import second_organisation
from tests.test_staff_import import apply, csv_of, preview, row, setup_catalogue

NAME = PERSONAL["display_name"]
# Every sheet column that holds a personal field, from the one classification of person fields.
CELLS = {"display_name": NAME, "title": PERSONAL["title"], "staff_number": PERSONAL["staff_number"],
         "short_code": PERSONAL["short_code"], "rota_name": PERSONAL["rota_name"], "tags": PERSONAL["tags"][0],
         "pager": PERSONAL["pager"], "work_email": PERSONAL["work_email"], "email": PERSONAL["work_email"],
         "rota_aliases": json.dumps(PERSONAL["rota_aliases"]).replace('"', '""')}
OTHER = {"display_name": "Synthetic colleague", "staff_number": "SYNTH-COLLEAGUE", "title": "Synthetic colleague title"}


@pytest.fixture(params=DATABASES)
def database(request):
    return request.getfixturevalue(request.param)


def stored(h, batch):
    with transaction(h.app.state.engine) as db:
        return record(db.get(m.StaffImportBatch, batch["id"]))


def review(h, batch, role="coordinator"):
    return h.get(role, "/api/staff-imports/" + batch["id"])


def undo(h, batch, role="coordinator"):
    return h.command(role, "staff_import.undo", REASON, batch["id"], batch["revision"])["batch"]


def people(h, name):
    return [person for person in h.get("admin", PEOPLE)["people"] if person["display_name"] == name]


def absent(payload):
    """No personal value of the leaver, in any text however deep."""
    private = {text for value in PERSONAL.values() for text in texts(value)} - {PERSONAL["colour"]}
    return not [value for value in private if value in json.dumps(payload)]


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_anonymising_empties_the_persons_rows_in_every_applied_import(database, bulk):
    h = database
    department = second_department(h)
    identity(h, "separate-coordinator", ["coordinator"], department=department)
    # The person existed before the first import, which changes them and adds a colleague.
    existing = h.configure("people", {"display_name": NAME, "staff_number": CELLS["staff_number"],
                                      "title": "Synthetic earlier title"})["record"]
    applied = apply(h, "coordinator", preview(h, csv_of(row(**CELLS), row(**OTHER)))["batch"])["batch"]
    unchanged = apply(h, "coordinator", preview(h, csv_of(row(**CELLS), row(display_name="Synthetic third"))
                                                )["batch"])["batch"]
    undone = undo(h, apply(h, "coordinator", preview(h, csv_of(row(**{**CELLS, "title": "Synthetic undone title"}),
                                                               row(**{**OTHER, "title": "Synthetic undone colleague"}))
                                                     )["batch"])["batch"])
    # A second department shares the person; another organisation holds a sheet with the same cells and its own link.
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.DefinitionHistory(department_id=department, kind="people", object_id=existing["id"], object_revision=100,
            snapshot={}, actor_id=h.seed["identities"]["separate-admin"], reason="Synthetic shared person"))
        tenant = second_organisation(db, "synthetic")
        foreign = m.StaffImportBatch(department_id=tenant["department_id"], source_name="Synthetic", source_hash="0" * 64,
            rows=[{"row_number": 2, "data": {"display_name": NAME}, "person_id": tenant["people"][0]}],
            applied={"applications": []}, status="applied", created_by=next(iter(tenant["identities"].values())))
        db.add(foreign)
        db.flush()
        foreign = record(foreign)
    elsewhere = apply(h, "separate-coordinator", preview(h, csv_of(row(display_name=NAME, staff_number=CELLS["staff_number"],
        title="Synthetic separate title")), role="separate-coordinator")["batch"])["batch"]
    batches = {"applied": applied, "unchanged": unchanged, "undone": undone, "elsewhere": elsewhere}
    before = {name: stored(h, batch) for name, batch in batches.items()}
    assert all(sheet["rows"][0]["person_id"] == existing["id"] for sheet in before.values())
    assert "Synthetic earlier title" in json.dumps(before["applied"]["applied"])

    result = anonymise(h, leave(h, existing["id"]), bulk)

    counted = result["items"][0]["results"][0] if bulk else result
    assert counted["scrubbed"]["staff_import_batches"] == len(batches)
    for name, batch in batches.items():
        after, old = stored(h, batch), before[name]
        assert after["rows"][0] == {"row_number": 2, "data": {}, "person_id": existing["id"]}, name
        assert after["rows"][1:] == old["rows"][1:] and after["revision"] == old["revision"] + 1
        assert absent(after) and "Synthetic earlier title" not in json.dumps(after), name
        for entry, earlier in zip(after["applied"]["applications"], old["applied"]["applications"], strict=True):
            for item, was in zip(entry["people_updated"], earlier["people_updated"], strict=True):
                assert item == ({**was, "previous": {}} if was["id"] == existing["id"] else was)
            assert {**entry, "people_updated": []} == {**earlier, "people_updated": []}
        shown = review(h, batch, "separate-coordinator" if name == "elsewhere" else "coordinator")
        assert absent(shown) and shown["summary"]["rows"] == len(old["rows"])
        assert shown["rows"][0]["person"] == {"id": existing["id"], "by": "import", "action": "removed", "changes": {}}
        assert shown["rows"][0]["errors"] == {}
    assert stored(h, foreign) == foreign
    # The import and the audit log both name the person from the directory, in the one wording for removed people.
    assert current(h, existing["id"])["display_name"] == former_staff_label(existing["id"])
    if not bulk:
        again = anonymise(h, current(h, existing["id"]))
        assert again["scrubbed"]["staff_import_batches"] == 0
        assert stored(h, applied)["revision"] == before["applied"]["revision"] + 1


def test_only_the_recorded_person_decides_never_a_shared_name(database):
    h = database
    twins = [{"display_name": NAME, "staff_number": number, "pager": pager}
             for number, pager in (("SYNTH-TWIN-1", "77001101"), ("SYNTH-TWIN-2", "77001102"))]
    batch = apply(h, "coordinator", preview(h, csv_of(*(row(**twin) for twin in twins)))["batch"])["batch"]
    waiting = preview(h, csv_of(row(**twins[0]), row(display_name="Synthetic never applied")))["batch"]
    first, second = (next(person for person in people(h, NAME) if person["staff_number"] == twin["staff_number"])
                     for twin in twins)
    untouched = stored(h, waiting)
    anonymise(h, leave(h, first["id"]))
    rows = stored(h, batch)["rows"]
    assert rows[0]["data"] == {} and rows[0]["person_id"] == first["id"]
    assert rows[1]["data"]["pager"] == "77001102" and rows[1]["person_id"] == second["id"]
    # An open import has recorded nobody yet, so nothing says whose row this is.
    assert stored(h, waiting) == untouched
    assert current(h, second["id"]) == second


@pytest.mark.parametrize("back", [False, True], ids=["left", "switched-back-on"])
def test_undoing_and_applying_again_leaves_the_removed_row_out_and_keeps_the_others_working(database, back):
    h = database
    updated = h.configure("people", {"display_name": NAME, "staff_number": CELLS["staff_number"]})["record"]
    created = {"display_name": "Synthetic created leaver", "staff_number": "SYNTH-CREATED"}
    batch = apply(h, "coordinator", preview(h, csv_of(row(**CELLS), row(**created), row(**OTHER)))["batch"])["batch"]
    added, = people(h, created["display_name"])
    for person_id in (updated["id"], added["id"]):
        anonymise(h, leave(h, person_id))
        if back:
            person = current(h, person_id)
            h.configure("people", {"display_name": person["display_name"], "active": True}, person_id, person["revision"])
    removed = [current(h, person_id) for person_id in (updated["id"], added["id"])]
    count = len(h.get("admin", PEOPLE)["people"])
    assert people(h, OTHER["display_name"])[0]["active"] is True

    undone = undo(h, review(h, batch)["batch"])
    colleague, = people(h, OTHER["display_name"])
    assert undone["status"] == "undone" and colleague["active"] is False
    planned = review(h, undone)
    assert [line["person"]["action"] for line in planned["rows"]] == ["removed", "removed", "update"]
    assert planned["summary"]["new_people"] == 0 and planned["summary"]["updated_people"] == 1
    again = apply(h, "coordinator", undone)
    assert again["applied"]["new_people"] == 0 and again["applied"]["updated_people"] == 1
    assert again["batch"]["status"] == "applied"
    assert current(h, colleague["id"])["active"] is True
    assert [current(h, person["id"]) for person in removed] == removed
    assert len(h.get("admin", PEOPLE)["people"]) == count
    assert not people(h, NAME) and not people(h, created["display_name"])
    assert [line["row_number"] for line in stored(h, batch)["rows"]] == [2, 3, 4]


def test_the_credentials_part_still_applies_to_the_other_rows(database):
    h = database
    setup_catalogue(h)
    work = {"clinics": "Minor injuries", "clinics_from": "2026-10-01"}
    partly = apply(h, "coordinator", preview(h, csv_of(row(**CELLS, **work), row(**OTHER, **work)))["batch"])["batch"]
    assert partly["status"] == "partly_applied"
    leaver, = people(h, NAME)
    anonymise(h, leave(h, leaver["id"]))
    shown = review(h, partly, "credentialer")
    assert shown["summary"]["eligibilities"] == 1 and shown["summary"]["error_rows"] == 0
    done = apply(h, "credentialer", shown["batch"])
    assert done["applied"]["eligibilities"] == 1 and done["batch"]["status"] == "applied"
    held = h.get("admin", "/api/catalogues?people_scope=department")["eligibilities"]
    assert not [grant for grant in held if grant["person_id"] == leaver["id"]]


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_a_failed_anonymisation_keeps_every_import_row(database, bulk, monkeypatch):
    from apps.api.services import auth_configuration

    h = database
    batch = apply(h, "coordinator", preview(h, csv_of(row(**CELLS)))["batch"])["batch"]
    person = leave(h, people(h, NAME)[0]["id"])
    before = stored(h, batch)

    def refuse(*_):
        raise Problem(409, "SYNTHETIC_FAILURE", "Synthetic failure after the import rows were emptied")
    monkeypatch.setattr(auth_configuration, "protect_break_glass", refuse)
    anonymise(h, person, bulk, status=409)
    assert stored(h, batch) == before and before["rows"][0]["data"]["display_name"] == NAME


def import_counts(reply, table="staff_import_batches"):
    """Each person's cleared imports and affected records, as the bulk reply says them."""
    return {row["target_id"]: (part["scrubbed"][table], part["affected_count"])
            for row in reply["items"] for part in row.get("results", []) if "scrubbed" in part}


def test_one_bulk_change_counts_an_import_for_each_of_its_people_but_once_against_the_limit(database):
    h = database
    second = "Synthetic second leaver"
    sheet = csv_of(row(display_name=NAME, staff_number=CELLS["staff_number"]),
                   row(display_name=second, staff_number="SYNTH-SECOND"), row(**OTHER))
    shared = apply(h, "coordinator", preview(h, sheet)["batch"])["batch"]
    own = apply(h, "coordinator", preview(h, csv_of(row(display_name=NAME, staff_number=CELLS["staff_number"])))["batch"])["batch"]
    leavers = [leave(h, people(h, name)[0]["id"]) for name in (NAME, second)]
    colleague, = people(h, OTHER["display_name"])
    before = {batch["id"]: stored(h, batch) for batch in (shared, own)}

    def body(*chosen):
        return {"item_kind": "person.anonymise", "items": [
            {"target_id": person["id"], "expected_revision": person["revision"]} for person in chosen], **REASON}

    def previewed(*chosen):
        return h.client("admin").post("/api/commands/preview", json={"kind": "bulk.apply", "payload": body(*chosen)}).json()
    # The first person is in both imports, the second in the shared one; each also counts as one affected record.
    expected = {leavers[0]["id"]: (2, 3), leavers[1]["id"]: (1, 2)}
    # Two people and two imports are four affected records of the change, although the people count three imports.
    limits(h, 3)
    assert h.command("admin", "bulk.apply", body(*leavers), status=422)["error"]["code"] == "BULK_ITEM_LIMIT"
    limits(h, 4)
    clean = previewed(*leavers)
    assert clean["counts"]["problem"] == 0 and import_counts(clean) == expected
    mixed = previewed(*leavers, colleague)  # one row is refused: the colleague has not left
    assert mixed["counts"]["problem"] == 1 and import_counts(mixed) == expected
    assert {batch_id: stored(h, {"id": batch_id}) for batch_id in before} == before
    reads = []

    def read(_connection, _cursor, statement, *_):
        if "FROM staff_import_batches" in statement:
            reads.append(statement)
    event.listen(h.app.state.engine, "before_cursor_execute", read)
    try:
        key = m.uid()
        done = h.command("admin", "bulk.apply", body(*leavers), key=key)
    finally:
        event.remove(h.app.state.engine, "before_cursor_execute", read)
    assert len(reads) == 1, "one pass over the imports, however many people"
    assert import_counts(done) == import_counts(h.committed("admin", key)) == expected
    assert absent(done) and second not in json.dumps(done)
    assert all(set(part) == {"scrubbed", "affected_count"} for line in done["items"] for part in line["results"])
    after = {batch_id: stored(h, {"id": batch_id}) for batch_id in before}
    assert [bool(line["data"]) for line in after[shared["id"]]["rows"]] == [False, False, True]
    assert [bool(line["data"]) for line in after[own["id"]]["rows"]] == [False]
    assert all(after[batch_id]["revision"] == old["revision"] + 1 for batch_id, old in before.items())


def test_receipts_hold_no_sheet_rows_and_repeated_replies_follow_the_import(database):
    h = database
    h.configure("people", {"display_name": NAME, "staff_number": CELLS["staff_number"], "title": "Synthetic earlier title"})
    sheet = {"source_name": "Staff list", "csv_text": csv_of(row(**CELLS), row(**OTHER))}
    keys = {"preview": m.uid(), "apply": m.uid()}
    first = h.command("coordinator", "staff_import.preview", sheet, key=keys["preview"])
    assert h.command("coordinator", "staff_import.preview", sheet, key=keys["preview"]) == first
    batch = first["batch"]
    h.command("coordinator", "staff_import.apply", REASON, batch["id"], batch["revision"], key=keys["apply"],
              expected_fingerprint=first["source_fingerprint"])
    assert "Synthetic earlier title" in json.dumps(h.committed("coordinator", keys["apply"]))
    with transaction(h.app.state.engine) as db:
        receipts = [record(receipt) for receipt in db.scalars(select(m.CommandReceipt).where(
            m.CommandReceipt.key.in_(keys.values())))]
    assert len(receipts) == 2 and absent(receipts) and "Synthetic earlier title" not in json.dumps(receipts)
    anonymise(h, leave(h, people(h, NAME)[0]["id"]))
    replies = [h.committed("coordinator", key) for key in keys.values()]
    assert absent(replies) and "Synthetic earlier title" not in json.dumps(replies)
    assert replies[0]["rows"][1]["data"]["display_name"] == OTHER["display_name"]


def session_import(h, person_ids):
    """A saved session import with one row for each person, and the cells every row holds."""
    data = {"assignment_type": "Synthetic type", "location": "Synthetic room", "service": "Synthetic clinic",
            "person": NAME, "start": "2026-10-04T08:00:00+02:00", "end": "2026-10-04T12:00:00+02:00", "overtime": "false",
            "source_note": "Synthetic note about " + NAME}
    workspace = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        batch = m.ImportBatch(department_id=h.seed["department_id"], workspace_id=workspace["id"], source_name="Synthetic",
            source_hash="1" * 64, status="saved_draft", created_by=h.seed["identities"]["coordinator"], workspace_revision=1,
            rows=[{"row_number": number, "data": data, "errors": [], "resolved": {"row_number": number, "person_id": person_id}}
                  for number, person_id in enumerate(person_ids, 2)])
        db.add(batch)
        db.flush()
        return record(batch), data


def test_session_import_rows_lose_the_person_and_note_and_keep_the_duty(database):
    h = database
    leaver_id, colleague_id = h.seed["people"][:2]
    before, data = session_import(h, [leaver_id, colleague_id])
    result = anonymise(h, leave(h, leaver_id))
    assert result["scrubbed"]["import_batches"] == 1
    assert anonymise(h, current(h, leaver_id))["scrubbed"]["import_batches"] == 0
    after = h.get("coordinator", "/api/imports/" + before["id"])["batch"]
    assert after["rows"] == [{**before["rows"][0], "data": {**data, "person": "", "source_note": ""}}, before["rows"][1]]


def test_one_bulk_change_empties_several_people_in_the_same_session_import(database):
    h = database
    first, second, stays = [h.configure("people", {"display_name": f"Synthetic session person {number}"})["record"]["id"]
                            for number in range(3)]
    before, data = session_import(h, [first, stays, second])
    leavers = [leave(h, person_id) for person_id in (first, second)]
    body = {"item_kind": "person.anonymise", "items": [
        {"target_id": person["id"], "expected_revision": person["revision"]} for person in leavers], **REASON}
    # Two people and the import they share are three affected records; each person counts the import and themselves.
    limits(h, 2)
    assert h.command("admin", "bulk.apply", body, status=422)["error"]["code"] == "BULK_ITEM_LIMIT"
    assert h.get("coordinator", "/api/imports/" + before["id"])["batch"]["rows"] == before["rows"]
    limits(h, 3)
    assert import_counts(h.command("admin", "bulk.apply", body), "import_batches") == {first: (1, 2), second: (1, 2)}
    after = h.get("coordinator", "/api/imports/" + before["id"])["batch"]
    emptied = {**data, "person": "", "source_note": ""}
    assert after["rows"] == [{**before["rows"][0], "data": emptied}, before["rows"][1], {**before["rows"][2], "data": emptied}]
    assert after["revision"] == before["revision"] + 1

"""person.anonymise also empties the person's stored contact values, everywhere, and nothing fills them again."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.serialization import record
from packages.contracts import schemas as s
from tests.governance_support import second_department
from tests.test_organisation_isolation import second_organisation

DATABASES = ["h", pytest.param("pg", marks=pytest.mark.postgres)]
REASON = {"reason": "Synthetic leaver decision"}
VALUES = {"work_email": "synthetic.leaver@example.test", "work_phone": "+1 555 0142", "work_extension": "55501427",
          "pager": "55501438"}
TYPES = {row["legacy_field"]: row["id"] for row in s.DEFAULT_CONTACT_TYPES}
CUSTOM = {"admin": "+1 555 0177 41", "separate-admin": "+1 555 0188 52"}
ELSEWHERE = {field: "9" + value for field, value in VALUES.items()}
OLD = {*VALUES.values(), *ELSEWHERE.values(), *CUSTOM.values()}
PEOPLE = "/api/catalogues?include=people&people_scope=department"


@pytest.fixture(params=DATABASES)
def database(request):
    return request.getfixturevalue(request.param)


def set_contact(h, person_id, type_id, value, role="admin", revision=None, **extra):
    return h.command(role, "person.contact.set", {"person_id": person_id, "contact_type_id": type_id, "value": value,
                                                  "reason": "Synthetic contact", **extra}, revision=revision)


def contact_rows(h, person_id):
    with transaction(h.app.state.engine) as db:
        return {row.id: record(row) for row in db.scalars(select(m.PersonContact).where(
            m.PersonContact.person_id == person_id))}


def current(h, person_id):
    return next(row for row in h.get("admin", PEOPLE)["people"] if row["id"] == person_id)


def leave(h, person_id):
    person = current(h, person_id)
    return h.configure("people", {"display_name": person["display_name"], "active": False},
                       person_id, person["revision"])["record"]


def anonymise(h, person, bulk=False, **kwargs):
    if bulk:
        return h.command("admin", "bulk.apply", {"item_kind": "person.anonymise", "items": [
            {"target_id": person["id"], "expected_revision": person["revision"]}], **REASON}, **kwargs)
    return h.command("admin", "person.anonymise", REASON, person["id"], person["revision"], **kwargs)


def leaver(h, **values):
    """An anonymised person who held the default contact values, and the edit that set them."""
    person = h.configure("people", {"display_name": "Synthetic leaver"})["record"]
    saved = h.configure("people", {"display_name": "Synthetic leaver", **VALUES, **values},
                        person["id"], person["revision"])
    anonymise(h, leave(h, person["id"]))
    return person["id"], saved


def assert_cleared(h, person_id):
    rows = contact_rows(h, person_id)
    assert rows and all(row["value"] == "" and row["visibility_override"] is None for row in rows.values())
    with transaction(h.app.state.engine) as db:
        assert not any(getattr(db.get(m.Person, person_id), field) for field in VALUES)


def absent(payload):
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return not [value for value in OLD if value in text]


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_anonymising_clears_contact_values_in_every_department_and_leaves_others_alone(database, bulk):
    h = database
    other_department = second_department(h)
    person_id, colleague_id = h.seed["people"][:2]
    with transaction(h.app.state.engine, write=True) as db:
        for shared in (person_id, colleague_id):
            db.add(m.DefinitionHistory(department_id=other_department, kind="people", object_id=shared, object_revision=100,
                snapshot={}, actor_id=h.seed["identities"]["separate-admin"], reason="Synthetic shared person"))
        tenant = second_organisation(db, "synthetic")
        foreign_id = tenant["people"][0]
        db.add(m.PersonContact(person_id=foreign_id, department_id=tenant["department_id"],
                               contact_type_id=TYPES["pager"], value=VALUES["pager"]))
    override = {"visibility_override": {"mode": "everyone"}}
    for role, legacy in (("admin", VALUES), ("separate-admin", ELSEWHERE)):
        custom = h.configure("contact_types", {"name": "Synthetic other contact", "kind": "phone", "starts_on": "2020-01-01",
            "person_may_change": True, "visibility": {"mode": "everyone"}}, role=role)["record"]
        for subject in (person_id, colleague_id):
            for field, value in legacy.items():
                set_contact(h, subject, TYPES[field], value, role)
            set_contact(h, subject, custom["id"], CUSTOM[role], role, **override)
    published = h.publish(h.shift(h.workspace(), people=[person_id])["workspace"])["publication_id"]

    def reads(role):
        client = h.client(role)
        rows = client.post("/api/bulk/rows", json={"selection": {"collection": "people", "include_ids": [person_id]}})
        assert rows.status_code == 200, rows.text
        return {"directory": [row for row in h.get(role, "/api/directory")["people"] if row["id"] == person_id],
                "people": [row for row in h.get(role, PEOPLE)["people"] if row["id"] == person_id],
                "card": h.get(role, f"/api/people/{person_id}/card"), "rows": rows.json()["rows"],
                "history": h.get(role, f"/api/people/{person_id}/contacts/history")}

    def exports():
        client = h.client("coordinator")
        sessions = client.get("/api/schedule/sessions?start=2026-10-01&end=2026-11-01")
        report = client.get(f"/api/reports/{published}?format=assignments")
        assert sessions.status_code == report.status_code == 200
        return [sessions.json()["people"][person_id], report.text]

    for role in ("admin", "separate-admin"):
        assert CUSTOM[role] in json.dumps(reads(role)["directory"])
    assert VALUES["pager"] in json.dumps(exports()[0])
    before, colleague, foreign = (contact_rows(h, ident) for ident in (person_id, colleague_id, foreign_id))
    assert {row["department_id"] for row in before.values()} == {h.seed["department_id"], other_department}
    assert len(before) == len(colleague) == 10 and sum(row["visibility_override"] is not None for row in before.values()) == 2
    with transaction(h.app.state.engine) as db:
        evidence = {row.id: record(row) for row in db.scalars(select(m.DefinitionHistory))}

    person = leave(h, person_id)
    result = anonymise(h, person, bulk)

    assert contact_rows(h, person_id) == {ident: {**row, "value": "", "visibility_override": None, "revision": row["revision"] + 1}
                                          for ident, row in before.items()}
    assert_cleared(h, person_id)
    assert contact_rows(h, colleague_id) == colleague and contact_rows(h, foreign_id) == foreign
    if not bulk:
        assert result["scrubbed"]["person_contacts"] == 10 and result["affected_count"] >= 11
    assert absent(result)
    for role in ("admin", "separate-admin"):
        for name, shown in reads(role).items():
            assert absent(shown), (role, name)
    assert absent(exports())
    with transaction(h.app.state.engine) as db:
        assert all(record(db.get(m.DefinitionHistory, ident)) == row for ident, row in evidence.items())
        added = [record(row) for row in db.scalars(select(m.DefinitionHistory).where(m.DefinitionHistory.id.not_in(evidence)))]
        assert not [row for row in added if row["kind"] == "person_contacts"]
        events = [record(row) for row in db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == person_id,
                                                                            m.AuditEvent.action == "person.anonymise"))]
        assert len(events) == 1 and absent(events)
    if not bulk:
        # Nothing is left to clear, so a repeat leaves the rows and their revisions as they are.
        cleared = contact_rows(h, person_id)
        assert anonymise(h, current(h, person_id))["scrubbed"]["person_contacts"] == 0
        assert contact_rows(h, person_id) == cleared


def test_a_contact_edit_earlier_in_the_same_batch_is_cleared_and_not_copied_into_the_receipt(database):
    h = database
    person = h.configure("people", {"display_name": "Synthetic leaver", "active": False})["record"]
    result = h.command("admin", "bulk.apply", {"items": [
        {"item_kind": "catalogue.update", "target_id": person["id"], "expected_revision": person["revision"],
         "payload": {"catalogue": "people"}, "changes": [{"field": "work_phone", "value": VALUES["work_phone"]}]},
        {"item_kind": "person.anonymise", "target_id": person["id"], "expected_revision": person["revision"]}], **REASON})
    assert absent(result) and result["undo"] is None
    assert_cleared(h, person["id"])
    with transaction(h.app.state.engine) as db:
        assert absent(record(db.get(m.CommandReceipt, result["receipt_id"])))


@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_a_failed_anonymisation_restores_every_contact_value(database, bulk, monkeypatch):
    from apps.api.services import auth_configuration

    h = database
    person_id = h.configure("people", {"display_name": "Synthetic leaver", **VALUES})["record"]["id"]
    leave(h, person_id)
    person, before = current(h, person_id), contact_rows(h, person_id)
    assert {row["value"] for row in before.values()} == set(VALUES.values())

    def refuse(*_):
        raise Problem(409, "SYNTHETIC_FAILURE", "Synthetic failure after the contact values were cleared")
    monkeypatch.setattr(auth_configuration, "protect_break_glass", refuse)
    anonymise(h, person, bulk, status=409)
    assert contact_rows(h, person_id) == before and current(h, person_id) == person


def test_later_edits_and_saved_undo_steps_cannot_fill_the_values_again(database):
    h = database
    person = h.configure("people", {"display_name": "Synthetic leaver"})["record"]
    person_id = person["id"]
    pager = set_contact(h, person_id, TYPES["pager"], VALUES["pager"])["record"]
    contact_undo = set_contact(h, person_id, TYPES["pager"], "55501499", revision=pager["revision"])["undo"]
    person = current(h, person_id)
    h.configure("people", {"display_name": "Synthetic leaver", **VALUES}, person_id, person["revision"])
    person = current(h, person_id)
    cleared_by_bulk = h.command("admin", "bulk.apply", {"item_kind": "catalogue.update", "common": {"catalogue": "people"},
        "items": [{"target_id": person_id, "expected_revision": person["revision"],
                   "changes": [{"field": "work_phone", "how": "clear"}]}], **REASON})
    person = current(h, person_id)
    single = h.configure("people", {"display_name": "Synthetic leaver", "work_email": ""}, person_id, person["revision"])
    previous = single["previous_value"]
    assert previous["work_email"] == VALUES["work_email"]
    assert VALUES["work_phone"] in json.dumps(cleared_by_bulk["undo"])
    anonymise(h, leave(h, person_id))
    cleared, now = contact_rows(h, person_id), current(h, person_id)
    value = {"display_name": now["display_name"]}

    # Saved Undo steps, first as they were saved and then moved on to the current revision.
    h.command("admin", contact_undo["kind"], contact_undo["payload"], contact_undo["target_id"],
              contact_undo["expected_revision"], status=(403, 409))
    pager = next(row for row in cleared.values() if row["contact_type_id"] == TYPES["pager"])
    h.command("admin", contact_undo["kind"], contact_undo["payload"], pager["id"], pager["revision"], status=403)
    h.configure("people", previous, person_id, single["record"]["revision"], status=409)
    refused = h.configure("people", previous, person_id, now["revision"], status=409)
    assert refused["error"]["code"] == "PERSON_ANONYMISED"
    undo = cleared_by_bulk["undo"]
    h.command("admin", undo["kind"], undo["payload"], status=409)
    h.command("admin", undo["kind"], {**undo["payload"], "items": [
        {**item, "expected_revision": now["revision"]} for item in undo["payload"]["items"]]}, status=409)

    # New writes: one person, many people, and a batch.
    for field, text in VALUES.items():
        refused = h.configure("people", {**value, field: text}, person_id, now["revision"], status=409)
        assert refused["error"]["code"] == "PERSON_ANONYMISED" and text not in json.dumps(refused)
        set_status = h.client("admin").post("/api/commands", headers={"idempotency-key": m.uid()}, json={
            "kind": "person.contact.set", "payload": {"person_id": person_id, "contact_type_id": TYPES[field],
                                                      "value": text, "reason": "Synthetic contact"}}).status_code
        assert set_status == 403
    h.command("admin", "catalogue.bulk_update", {"catalogue": "people", "items": [
        {"id": person_id, "revision": now["revision"]}], "set": {"pager": VALUES["pager"]}, **REASON}, status=409)
    h.command("admin", "bulk.apply", {"item_kind": "catalogue.update", "common": {"catalogue": "people"}, "items": [
        {"target_id": person_id, "expected_revision": now["revision"],
         "changes": [{"field": "pager", "value": VALUES["pager"]}]}], **REASON}, status=409)
    assert contact_rows(h, person_id) == cleared and current(h, person_id) == now

    # Other edits, blank contact fields included, still save; so does the same contact edit for a colleague.
    h.configure("people", {**value, "directory_order": 7, **dict.fromkeys(VALUES, "")}, person_id, now["revision"])
    colleague = current(h, h.seed["people"][1])
    h.configure("people", {"display_name": colleague["display_name"], "pager": VALUES["pager"]}, colleague["id"], colleague["revision"])
    assert current(h, colleague["id"])["pager"] == VALUES["pager"]
    assert_cleared(h, person_id)


def test_an_edit_after_anonymisation_in_the_same_batch_is_refused_as_a_whole(database):
    h = database
    person_id = h.configure("people", {"display_name": "Synthetic leaver", **VALUES})["record"]["id"]
    leave(h, person_id)
    person, before = current(h, person_id), contact_rows(h, person_id)
    h.command("admin", "bulk.apply", {"items": [
        {"item_kind": "person.anonymise", "target_id": person_id, "expected_revision": person["revision"]},
        {"item_kind": "catalogue.update", "target_id": person_id, "expected_revision": person["revision"],
         "payload": {"catalogue": "people"}, "changes": [{"field": "pager", "value": "55501499"}]}], **REASON}, status=409)
    assert contact_rows(h, person_id) == before and current(h, person_id) == person


@pytest.mark.parametrize("back", [False, True], ids=["left", "switched-back-on"])
def test_reapplying_an_undone_import_does_not_bring_contact_values_back(database, back):
    from tests.test_staff_import import apply, csv_of, preview, row

    h = database
    sheet = csv_of(row(display_name="Synthetic imported leaver", staff_number="SYNTH-7", pager=VALUES["pager"],
                       work_email=VALUES["work_email"]))
    batch = apply(h, "coordinator", preview(h, sheet)["batch"])["batch"]
    person_id = next(p["id"] for p in h.get("admin", PEOPLE)["people"] if p["display_name"] == "Synthetic imported leaver")
    undone = h.command("coordinator", "staff_import.undo", REASON, batch["id"], batch["revision"])["batch"]
    anonymise(h, current(h, person_id))
    if back:
        person = current(h, person_id)
        h.configure("people", {"display_name": person["display_name"], "active": True}, person_id, person["revision"])
    planned, = h.get("coordinator", "/api/staff-imports/" + batch["id"])["rows"]
    assert planned["person"]["id"] == person_id and not VALUES.keys() & planned["person"]["changes"].keys()
    assert planned["person"]["action"] == ("update" if back else "left")
    apply(h, "coordinator", undone)
    assert current(h, person_id)["active"] is back
    assert_cleared(h, person_id)


def test_import_reads_do_not_return_the_values_an_import_replaced(database):
    from tests.test_staff_import import csv_of, preview, row

    h, key = database, m.uid()
    person_id = h.configure("people", {"display_name": "Synthetic imported leaver", "staff_number": "SYNTH-8", **VALUES})["record"]["id"]
    reviewed = preview(h, csv_of(row(display_name="Synthetic imported leaver", staff_number="SYNTH-8", pager="77001122")))
    batch = reviewed["batch"]
    h.command("coordinator", "staff_import.apply", REASON, batch["id"], batch["revision"], key=key,
              expected_fingerprint=reviewed["source_fingerprint"])
    reads = lambda: [h.get("coordinator", "/api/staff-imports/" + batch["id"]), h.committed("coordinator", key)]  # noqa: E731
    assert all(VALUES["pager"] in json.dumps(shown) for shown in reads())
    anonymise(h, leave(h, person_id))
    assert absent(reads())
    with transaction(h.app.state.engine) as db:  # The import's own record is kept as it was.
        assert VALUES["pager"] in json.dumps(db.get(m.StaffImportBatch, batch["id"]).applied)


def test_reads_hide_a_removed_persons_contacts_whatever_the_row_holds(database):
    """The second barrier does not depend on the stored rows being empty."""
    h = database
    person_id, _ = leaver(h)
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.PersonContact).where(m.PersonContact.person_id == person_id)):
            row.value = next(VALUES[field] for field, type_id in TYPES.items() if type_id == row.contact_type_id)
    assert absent(h.get("admin", "/api/directory")) and absent(current(h, person_id))
    assert absent(h.get("admin", f"/api/people/{person_id}/card"))

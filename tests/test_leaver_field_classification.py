"""Every field of a person record and of the directory is classified; anonymising a leaver clears each personal one."""
import json

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

# A value nobody else has, for each field that identifies or describes the person.
PERSONAL = {
    "display_name": "Synthetic Leaver Displayname", "given_name": "Synthetic Givenname", "family_name": "Synthetic Familyname",
    "title": "Synthetic Jobtitle", "staff_number": "SYNTH-STAFFNO", "directory_section": "Synthetic Section",
    "short_code": "ZQXWV", "rota_name": "Synthetic Rotaname", "rota_aliases": ["Synthetic Alias"],
    "tags": ["Synthetic Persontag"], "colour": "violet", "work_email": "synthetic.leaver@example.test",
    "work_phone": "+1 555 0142", "work_extension": "55501427", "pager": "55501438",
}
# Record keeping and settings that say nothing about who the person is.
NOT_PERSONAL = {"id", "organisation_id", "revision", "created_at", "active", "inactive_from", "is_test",
                "directory_order"}
# Containers of the fields above, checked through the values they carry.
CONTAINERS = {"contacts"}
CONTACT_FIELDS = {row["legacy_field"]: row["id"] for row in s.DEFAULT_CONTACT_TYPES}


def texts(value):
    """Every text a value holds, however deep."""
    if isinstance(value, dict):
        return [text for item in value.values() for text in texts(item)]
    if isinstance(value, (list, tuple)):
        return [text for item in value for text in texts(item)]
    return [value] if isinstance(value, str) else []


def test_every_person_and_directory_field_is_classified():
    fields = ({column.key for column in m.Person.__mapper__.column_attrs} | set(s.PersonInput.model_fields)
              | set(s.DirectoryPerson.model_fields))
    assert not PERSONAL.keys() & NOT_PERSONAL
    assert fields == PERSONAL.keys() | NOT_PERSONAL | CONTAINERS, "classify each new field as personal or not"


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)], ids=["sqlite", "postgres"])
def harness(request):
    return request.getfixturevalue(request.param)


def test_anonymising_a_leaver_clears_every_personal_field_on_the_record_and_in_api_reads(harness):
    h = harness
    people = "/api/catalogues?include=people&people_scope=department"
    listed = lambda: next(row for row in h.get("admin", people)["people"] if row["id"] == pid)  # noqa: E731
    pid = h.configure("people", {key: value for key, value in PERSONAL.items() if key not in CONTACT_FIELDS})["record"]["id"]
    for field, type_id in CONTACT_FIELDS.items():
        h.command("admin", "person.contact.set", {"person_id": pid, "contact_type_id": type_id, "value": PERSONAL[field],
                                                  "reason": "Synthetic contact"})

    def reads():
        card = h.client("admin").get(f"/api/people/{pid}/card")
        rows = h.client("admin").post("/api/bulk/rows", json={"selection": {"collection": "people", "include_ids": [pid]}})
        assert rows.status_code == 200, rows.text
        return {"people": listed(), "card": card.json(), "bulk": rows.json()["rows"],
                "directory": [row for row in h.get("admin", "/api/directory")["people"] if row["id"] == pid]}

    def record():
        with transaction(h.app.state.engine) as db:
            return {column.key: getattr(db.get(m.Person, pid), column.key) for column in m.Person.__mapper__.column_attrs}

    before = reads()
    assert {field: record()[field] for field in PERSONAL} == PERSONAL
    for field in PERSONAL.keys() & s.DirectoryPerson.model_fields.keys():
        assert PERSONAL[field] in texts(before["directory"]), field
    kept = {field: value for field, value in record().items() if field in NOT_PERSONAL - {"revision", "active", "inactive_from"}}

    person = listed()
    person = h.configure("people", {"display_name": person["display_name"], "active": False}, pid, person["revision"])["record"]
    reply = h.command("admin", "person.anonymise", {"reason": "Synthetic leaver"}, pid, person["revision"])

    after, label = record(), f"Former staff member {pid[:8]}"
    assert {field: after[field] for field in PERSONAL} == {
        **{field: [] if isinstance(value, list) else "" for field, value in PERSONAL.items()}, "display_name": label}
    assert {field: after[field] for field in kept} == kept
    with transaction(h.app.state.engine) as db:
        assert not list(db.scalars(select(m.TagMember).where(m.TagMember.member_id == pid)))
    private = {text for value in PERSONAL.values() for text in texts(value)}
    for name, shown in {**reads(), "reply": reply}.items():
        assert not private & set(texts(shown)), name
        assert not [value for value in private if len(value) > 6 and value in json.dumps(shown)], name

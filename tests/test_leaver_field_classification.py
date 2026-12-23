"""Every field of a person record and of the directory is classified; anonymising a leaver clears each personal one."""
import csv
import io
import json
from urllib.parse import quote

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


# Words somebody typed about the person, beside the numbers of a rule.
TYPED = {"name": "Synthetic Rulename", "owner": "Synthetic Ruleowner", "source": "Synthetic Rulesource",
         "note": "Synthetic Linenote", "reason": "Synthetic Exceptionreason"}


def publish_with_rules_about(h, pid):
    """A published rota whose check used a rule and an exception for this person; returns the kept row's text."""
    category = h.configure("categories", {"name": "Synthetic rank", "starts_on": "2020-01-01"})["record"]["id"]
    h.command("admin", "membership.create", {"person_id": pid, "category_id": category, "starts_on": "2020-01-01", "ends_on": None})
    about = {"conditions": [{"field": "person_ids", "values": [pid]}]}
    proposal = h.command("coordinator", "policy.create", {**{key: TYPED[key] for key in ("name", "owner", "source")},
        "starts_on": "2020-01-01", "definition": {"exception_allowed": True, "scope": {"person_id": pid},
            "rule": {"kind": "max_duties", "maximum": 5, "window": "week"}}})["record"]
    rule = h.command("approver", "policy.activate", {"reason": "Independent review"}, proposal["id"], proposal["revision"])["record"]
    asked = h.command("coordinator", "exception.create", {"policy_id": rule["id"], "person_id": pid, "starts_on": "2026-10-04",
                                                          "ends_on": "2026-10-11", "reason": TYPED["reason"]})["record"]
    h.command("approver", "exception.approve", {"reason": TYPED["reason"]}, asked["id"], asked["revision"])
    line = {"id": rule["id"], "who": about, "numbers": {"min": {"value": 8, "level": "mandatory"}}, "note": TYPED["note"]}
    listed = h.command("coordinator", "rule.propose", {"catalogue_id": "rest_between_duties", "expected_policy_id": None,
        "expected_revision": None, "lines": [line], "reason": "Synthetic review"})["record"]
    h.command("approver", "policy.activate", {"reason": "Independent review"}, listed["id"], listed["revision"])
    publication = h.publish(h.shift(h.workspace())["workspace"])["publication_id"]
    with transaction(h.app.state.engine) as db:
        kept = json.dumps(db.get(m.PublicationRules, publication).rules)
    assert pid in kept and rule["id"] in kept and asked["id"] in kept and listed["id"] in kept
    return kept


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

    # The rules kept with a publication never change, so no word about the person may be in them, now or later.
    kept_rules = publish_with_rules_about(h, pid)
    words = [text for value in (PERSONAL, TYPED) for text in texts(value) if len(text) > 6]
    assert not [word for word in words if word in kept_rules]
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


def test_audit_endpoints_name_removed_people_consistently_without_mutating_stored_events(harness, tmp_path):
    from datetime import timedelta
    from tests.test_accounts import with_users_file
    from tests.test_review_routes import route

    h = with_users_file(harness, tmp_path)
    distinctive = "Synthetic Zephyr Quartz"
    person = h.configure("people", {"display_name": distinctive})["record"]
    pid = person["id"]

    # Invite the person (creates account.invite with stored detail.target_label), grant a role,
    # add a self-approval permission, delegate a review step to them, and record a notification-style audit event.
    invited = h.command("admin", "account.invite", {
        "username": "zephyr.quartz",
        "display_name": distinctive,
        "email": "zephyr.quartz@example.test",
        "roles": ["staff"],
        "person_id": pid,
        "reason": "Synthetic invite",
    })["record"]
    identity_id = invited["id"]
    h.command("admin", "role.grant", {
        "identity_id": identity_id,
        "role": "approver",
        "starts_on": "2026-10-01",
        "reason": "Synthetic role grant",
    })
    h.command("admin", "self_approval.grant", {
        "identity_id": identity_id,
        "actions": ["request.decide"],
        "starts_on": "2026-10-01",
        "reason": "Synthetic self approval",
    })
    review_route = route(h, [{"key": "approver_step", "label": "Department approval", "role": "approver"}])
    h.command("approver", "review_delegation.create", {
        "route_id": review_route["id"],
        "step_key": "approver_step",
        "delegate_id": identity_id,
        "starts_at": (m.now() - timedelta(minutes=1)).isoformat(),
        "expires_at": (m.now() + timedelta(days=1)).isoformat(),
        "reason": "Synthetic delegation",
    })

    # Record a notification/outbox-shaped audit event referencing the person with name fields in detail.
    notif_event_id = m.uid()
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.AuditEvent(
            id=notif_event_id,
            department_id=h.seed["department_id"],
            actor_id=h.seed["identities"]["admin"],
            action="notification.acknowledge",
            target_id=identity_id,
            reason="Synthetic notification record",
            detail={
                "person_id": pid,
                "target_label": distinctive,
                "person_name": distinctive,
                "display_name": distinctive,
                "invitee_name": distinctive,
                "recipient_name": distinctive,
            },
            correlation_id="corr-synth-notif-leaver",
        ))

    # Capture stored AuditEvent details before anonymisation.
    with transaction(h.app.state.engine) as db:
        invite_before = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.department_id == h.seed["department_id"],
            m.AuditEvent.action == "account.invite",
            m.AuditEvent.target_id == identity_id,
        )).one()
        invite_event_id = invite_before.id
        invite_detail_before = dict(invite_before.detail)
        assert distinctive in invite_detail_before["target_label"]

    # Mark inactive and anonymise via person.anonymise.
    listed = next(row for row in h.get("admin", "/api/catalogues?include=people&people_scope=department")["people"] if row["id"] == pid)
    inactive = h.configure("people", {"display_name": listed["display_name"], "active": False}, pid, listed["revision"])["record"]
    h.command("admin", "person.anonymise", {"reason": "Synthetic removal"}, pid, inactive["revision"])

    expected_name = f"Former staff member {pid[:8]}"

    # Read all three audit endpoints: /api/audit, /api/audit.csv, and /api/audit.jsonl.
    api_resp = h.client("auditor").get("/api/audit?limit=100")
    assert api_resp.status_code == 200, api_resp.text
    api_json = api_resp.json()
    api_raw = json.dumps(api_json)

    csv_resp = h.client("auditor").get("/api/audit.csv")
    assert csv_resp.status_code == 200, csv_resp.text
    csv_text = csv_resp.text
    csv_rows = list(csv.DictReader(io.StringIO(csv_text)))

    jsonl_resp = h.client("auditor").get("/api/audit.jsonl")
    assert jsonl_resp.status_code == 200, jsonl_resp.text
    jsonl_text = jsonl_resp.text
    jsonl_rows = [json.loads(line) for line in jsonl_text.splitlines() if line]

    # Former name must not appear anywhere in any of the three responses.
    assert distinctive not in api_raw
    assert distinctive not in csv_text
    assert distinctive not in jsonl_text

    # Searching by the former name must not surface the removed person's events.
    search_resp = h.get("auditor", "/api/audit?people=false&q=" + quote(distinctive))
    assert not any(ev["id"] in {invite_event_id, notif_event_id} for ev in search_resp["events"])

    # Canonical "Former staff member" naming appears consistently across all three endpoints.
    api_invite = next(ev for ev in api_json["events"] if ev["id"] == invite_event_id)
    jsonl_invite = next(ev for ev in jsonl_rows if ev["id"] == invite_event_id)
    csv_invite = next(row for row in csv_rows if row["action"] == "account.invite" and expected_name in row["what_changed"])

    assert api_invite["target_label"] == f"{expected_name} · Staff"
    assert api_invite["detail"]["target_label"] == api_invite["target_label"]
    assert jsonl_invite["detail"]["target_label"] == api_invite["target_label"]
    assert api_invite["summary"] == jsonl_invite["summary"] == csv_invite["what_changed"]
    assert "Former staff member" in api_invite["summary"]

    # Notification/detail name fields are consistently projected in both /api/audit and /api/audit.jsonl.
    api_notif = next(ev for ev in api_json["events"] if ev["id"] == notif_event_id)
    jsonl_notif = next(ev for ev in jsonl_rows if ev["id"] == notif_event_id)
    for ev in (api_notif, jsonl_notif):
        for key in ("target_label", "person_name", "display_name", "invitee_name", "recipient_name"):
            assert ev["detail"][key] == expected_name

    # Role, self-approval, and delegation summaries also use the canonical label consistently across all three.
    for action in ("role.grant", "self_approval.grant", "review_delegation.create"):
        api_match = [ev["summary"] for ev in api_json["events"] if ev["action"] == action and expected_name in ev["summary"]]
        jsonl_match = [ev["summary"] for ev in jsonl_rows if ev["action"] == action and expected_name in ev["summary"]]
        csv_match = [row["what_changed"] for row in csv_rows if row["action"] == action and expected_name in row["what_changed"]]
        assert api_match and api_match == jsonl_match and set(api_match) == set(csv_match), action

    # Stored AuditEvent rows in the database remain strictly immutable (never mutated by read projection).
    with transaction(h.app.state.engine) as db:
        invite_after = db.get(m.AuditEvent, invite_event_id)
        assert invite_after.detail == invite_detail_before
        notif_after = db.get(m.AuditEvent, notif_event_id)
        assert notif_after.detail["target_label"] == distinctive
        assert notif_after.detail["recipient_name"] == distinctive

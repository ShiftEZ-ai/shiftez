"""API and service tests for issue 173 (D-167): scheduling fact proposer display names,
proposer display-name search, auditor/role read scope, and organisation isolation."""
from datetime import date, timedelta
import uuid

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from packages.domain.time import now as clock_now
from tests.governance_support import identity
from tests.test_scheduling_fact_approvals import calendar_entry, propose
from tests.test_scheduling_facts_api import workload


def _set_identity_handle(h, role, handle, person_id):
    with transaction(h.app.state.engine, write=True) as db:
        ident = db.get(m.Identity, h.seed["identities"][role])
        ident.display_name = handle
        ident.person_id = person_id


def test_auditor_and_team_readers_see_display_names_and_preserve_read_boundaries(h):
    person_one, person_two, _ = h.seed["people"]
    identity(h, "linked_coord", ["coordinator"], person_two)
    _set_identity_handle(h, "linked_coord", "raw_coord_login", person_two)

    # Linked coordinator proposes a person-scoped fact and a calendar-scoped protection fact.
    person_fact = h.command("linked_coord", "person.workload.propose", workload(h, person_id=person_one))["fact"]
    entry = calendar_entry(h, name="Synthetic teaching block")
    cal_fact = h.command("linked_coord", "calendar.protection.propose", {
        "kind": "protected_time", "calendar_entry_id": entry["id"], "catalogue_id": "protected_time",
        "line": {"id": str(uuid.uuid4()), "weekdays": [1], "start_time": "09:00", "end_time": "11:00",
                 "starts_on": entry["starts_on"], "ends_on": entry["ends_on"],
                 "numbers": {"apply": {"value": None, "level": "mandatory"}}},
        "reason": "Synthetic calendar protection",
    })["fact"]

    # Unlinked coordinator proposes a separate fact (must keep display label with proposer_person_id=None).
    unlinked_fact = propose(h, "overtime_offer", person=person_one)

    # Private operational requests for person_one are visible to an auditor only
    # through the department request projection, with private fields redacted.
    day = (clock_now().date() + timedelta(days=10)).isoformat()
    next_day = (clock_now().date() + timedelta(days=11)).isoformat()
    private_leave = h.command("staff", "request.create", {
        "person_id": person_one, "kind": "leave",
        "start": f"{day}T00:00:00+02:00", "end": f"{next_day}T00:00:00+02:00",
        "private_reason": "Private staff leave reason",
    })["record"]
    h.command("staff", "availability_pattern.propose", {
        "person_id": person_one, "weekdays": [2], "start_time": "13:00", "end_time": "17:00", "starts_on": day,
    })
    h.command("staff", "wish.create", {
        "person_id": person_one, "first_day": day, "last_day": day, "kind": "prefer_off", "points": 1,
    })

    # Auditor reads department scheduling facts and requests, with private request
    # fields redacted just as the request projection requires.
    auditor_page = h.get("auditor", "/api/requests/all")
    s.RequestListPage.model_validate(auditor_page)
    auditor_ids = {item["id"] for item in auditor_page["items"]}
    assert auditor_ids == {item["id"] for item in h.get("approver", "/api/requests/all")["items"]}
    assert {person_fact["id"], cal_fact["id"], unlinked_fact["id"], private_leave["id"]} <= auditor_ids
    assert {item["source"] for item in auditor_page["items"]} == {"scheduling_fact", "request", "pattern", "wish"}
    assert next(item for item in auditor_page["items"] if item["id"] == private_leave["id"]).get("private_reason") is None
    assert "raw_coord_login" not in str(auditor_page)
    auditor_leave = h.get("auditor", "/api/requests/all?id=" + private_leave["id"])
    assert auditor_leave["item"].get("private_reason") is None

    by_id = {item["id"]: item for item in auditor_page["items"]}
    assert by_id[person_fact["id"]]["person_id"] == person_one
    assert by_id[person_fact["id"]]["person_name"] == "Staff 01(test)"
    assert by_id[person_fact["id"]]["proposer_name"] == "Staff 02(test)"
    assert by_id[person_fact["id"]]["proposer_person_id"] == person_two
    assert by_id[cal_fact["id"]]["person_id"] is None
    assert by_id[cal_fact["id"]]["calendar_entry_name"] == "Synthetic teaching block"
    assert by_id[cal_fact["id"]]["proposer_name"] == "Staff 02(test)"
    assert by_id[cal_fact["id"]]["proposer_person_id"] == person_two
    assert by_id[unlinked_fact["id"]]["proposer_name"] == "Coordinator · Demo"
    assert by_id[unlinked_fact["id"]]["proposer_person_id"] is None

    # Auditor detail read also resolves linked proposer display name in both item and history.
    auditor_detail = h.get("auditor", "/api/requests/all?id=" + cal_fact["id"])
    s.RequestListDetail.model_validate(auditor_detail)
    assert auditor_detail["item"]["proposer_name"] == "Staff 02(test)"
    assert auditor_detail["item"]["proposer_person_id"] == person_two
    assert auditor_detail["history"][0]["actor"] == "Staff 02(test)"
    assert auditor_detail["history"][0]["actor_person_id"] == person_two
    assert "raw_coord_login" not in str(auditor_detail)

    # Approver and coordinator see both facts (with linked display name) and private requests.
    for role in ("approver", "coordinator"):
        page = h.get(role, "/api/requests/all")
        items = {item["id"]: item for item in page["items"]}
        assert {person_fact["id"], cal_fact["id"], private_leave["id"]} <= set(items)
        assert items[person_fact["id"]]["proposer_name"] == "Staff 02(test)"
        assert items[person_fact["id"]]["proposer_person_id"] == person_two
        assert "raw_coord_login" not in str(page)

    # Plain staff see own requests, never scheduling facts.
    staff_page = h.get("staff", "/api/requests/all")
    assert all(item["source"] != "scheduling_fact" for item in staff_page["items"])
    h.get("staff", "/api/requests/all?id=" + person_fact["id"], status=404)

    # Programme lead without membership in that programme sees neither the fact nor the private leave.
    other_prog = h.configure("programmes", {"name": "Other synthetic programme", "starts_on": "2026-01-01"})["record"]
    lead_person = h.seed["people"][2]
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.ProgrammeMembership(
            department_id=h.seed["department_id"], person_id=lead_person,
            programme_id=other_prog["id"], starts_on=date(2026, 1, 1), ends_on=date(2027, 1, 1),
        ))
    identity(h, "other_lead", ["programme_lead"], person=lead_person)
    assert h.get("other_lead", "/api/requests/all")["items"] == []


def test_scheduling_fact_search_matches_linked_proposer_display_name_not_raw_login(h):
    person_one, person_two, _ = h.seed["people"]
    identity(h, "linked_proposer", ["coordinator"], person_two)
    _set_identity_handle(h, "linked_proposer", "raw_hidden_login", person_two)

    fact = h.command("linked_proposer", "person.workload.propose", workload(h, person_id=person_one))["fact"]
    entry = calendar_entry(h, name="Synthetic calendar search block")
    cal_fact = h.command("linked_proposer", "calendar.protection.propose", {
        "kind": "protected_time", "calendar_entry_id": entry["id"], "catalogue_id": "protected_time",
        "line": {"id": str(uuid.uuid4()), "weekdays": [3], "start_time": "10:00", "end_time": "12:00",
                 "starts_on": entry["starts_on"], "ends_on": entry["ends_on"],
                 "numbers": {"apply": {"value": None, "level": "mandatory"}}},
        "reason": "Synthetic search check",
    })["fact"]

    for role in ("auditor", "approver"):
        by_proposer_display = h.get(role, "/api/requests/all?q=Staff+02")
        found_ids = {item["id"] for item in by_proposer_display["items"]}
        assert {fact["id"], cal_fact["id"]} <= found_ids

        # Searching the raw login handle must not match when the identity is linked to a department person.
        by_raw_login = h.get(role, "/api/requests/all?q=raw_hidden_login")
        assert by_raw_login["items"] == []

        by_calendar = h.get(role, "/api/requests/all?q=Synthetic+calendar+search")
        assert [item["id"] for item in by_calendar["items"]] == [cal_fact["id"]]


def test_scheduling_fact_list_and_search_preserve_organisation_isolation(h):
    with transaction(h.app.state.engine, write=True) as db:
        foreign_org = m.Organisation(name="Foreign Fact Org", timezone="UTC", week_start=0)
        db.add(foreign_org)
        db.flush()
        foreign_person = m.Person(organisation_id=foreign_org.id, display_name="Foreign Secret Clinician")
        db.add(foreign_person)
        db.flush()
        foreign_person_id = foreign_person.id

    identity(h, "cross_org_proposer", ["coordinator"], None)
    _set_identity_handle(h, "cross_org_proposer", "Local Coordinator Account", foreign_person_id)

    fact = h.command("cross_org_proposer", "person.workload.propose",
                     workload(h, person_id=h.seed["people"][0]))["fact"]

    for role in ("auditor", "approver", "coordinator"):
        listed = h.get(role, "/api/requests/all")
        detail = h.get(role, "/api/requests/all?id=" + fact["id"])
        for payload in (listed, detail):
            text = str(payload)
            assert "Foreign Secret Clinician" not in text
            assert foreign_person_id not in text
        item = next(row for row in listed["items"] if row["id"] == fact["id"])
        assert item["proposer_name"] == "Local Coordinator Account"
        assert item["proposer_person_id"] is None

        # Foreign person display name must not be searchable either.
        assert h.get(role, "/api/requests/all?q=Foreign+Secret")["items"] == []
        matched = h.get(role, "/api/requests/all?q=Local+Coordinator")["items"]
        assert any(row["id"] == fact["id"] for row in matched)

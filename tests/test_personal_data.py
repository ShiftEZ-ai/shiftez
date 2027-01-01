"""The session decides whose data may leave the service. Verification returns no personal values."""
from datetime import date

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .conftest import TEST_PASSWORD
from .test_organisation_isolation import OTHER, tenants  # noqa: F401
from .test_postgres_roles import runtime  # noqa: F401
from .test_self_profile import facts  # noqa: F401
from .test_leaver_contacts import TYPES, anonymise, leave

EXPORT = "/api/me/personal-data"


def verify(h, person_id, expected):
    response = h.client("admin").post(f"/api/people/{person_id}/verify-erasure", json={})
    assert response.status_code == 200, response.text
    assert response.json() == {"person_id": person_id, "scope": "leaver_database_records", "verified": expected}
    assert "no-store" in response.headers["cache-control"]


def test_download_has_only_self_records_in_the_active_department(tenants, caplog):
    h, owner, other, sibling = tenants
    pid, peer = h.seed["people"][:2]
    staff = h.seed["identities"]["staff"]
    client = h.client("staff")
    own = "personal-only@example.test"
    markers = ["sibling@example.test", "colleague@example.test", "legacy@example.test"]
    with transaction(owner, write=True) as db:
        db.get(m.Person, pid).work_email = markers[2]
        for dept, person, value in [(h.seed["department_id"], pid, own), (sibling["id"], pid, markers[0]),
                                    (h.seed["department_id"], peer, markers[1])]:
            db.add(m.PersonContact(department_id=dept, person_id=person, contact_type_id=TYPES["work_email"], value=value))
        for dept in (sibling["id"], other["department_id"]):
            db.add(m.RoleBinding(identity_id=staff, department_id=dept, role="staff", starts_on=date(2020, 1, 1)))
        receipts = set(db.scalars(select(m.CommandReceipt.id)))
    response = client.post(EXPORT, json={})
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    assert response.headers["content-disposition"] == 'attachment; filename="personal-data.json"'
    data = response.json()
    assert data["person_id"] == data["person"]["id"] == pid
    assert (data["organisation_id"], data["department_id"]) == (h.seed["organisation_id"], h.seed["department_id"])
    assert own in [row["value"] for row in data["contacts"]]
    assert data["records"]["memberships"]
    assert {row["person_id"] for rows in data["records"].values() for row in rows} == {pid}
    assert not any(value in response.text for value in [*markers, peer, staff, sibling["id"], other["organisation_id"],
                                                        "legal_hold", "password_hash", "private_reason", "token_hash"])
    assert own not in caplog.text
    with transaction(owner) as db:
        assert set(db.scalars(select(m.CommandReceipt.id))) == receipts
        audit = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "person.dsar.export")).one()
        assert (audit.actor_id, audit.target_id, audit.organisation_id) == (staff, pid, h.seed["organisation_id"])
        assert audit.department_id == h.seed["department_id"] and audit.request_id and audit.trace_id
        assert audit.detail == {} and own not in audit.reason

    for dept, status in ((sibling["id"], 200), (other["department_id"], 404)):
        with TestClient(h.app, base_url=h.settings.public_origin) as switched:
            switched.headers["origin"] = h.settings.public_origin
            login = switched.post("/auth/login", json={"username": "staff", "password": TEST_PASSWORD,
                                                       "department_id": dept})
            assert login.status_code == 200, login.text
            switched.headers["x-csrf-token"] = switched.cookies["rota_csrf"]
            reply = switched.post(EXPORT, json={})
            assert reply.status_code == status, reply.text
            assert own not in reply.text and markers[2] not in reply.text
            if status == 200:
                assert markers[0] in reply.text and reply.json()["records"]["memberships"] == []
            else:
                assert pid not in reply.text
    foreign = h.client(OTHER + "staff").post(EXPORT, json={})
    assert foreign.status_code == 200 and foreign.json()["person_id"] == other["people"][0]
    assert h.client("admin").post(f"/api/people/{other['people'][0]}/verify-erasure", json={}).status_code == 404
    assert h.client(OTHER + "admin").post(f"/api/people/{pid}/verify-erasure", json={}).status_code == 404


def test_download_rejects_target_overrides_unlinked_staff_and_agent_tokens(h, tmp_path):
    from .governance_support import identity
    from .test_agent_oauth import enable, tokens_for

    identity(h, "unlinked", ["staff"])
    assert h.client("unlinked").post(EXPORT, json={}).status_code == 403
    client = h.client("staff")
    target = {"person_id": h.seed["people"][1]}
    assert client.post(EXPORT, json=target).status_code == 422
    assert client.post(EXPORT, params=target, json={}).status_code == 422
    enable(h, tmp_path)
    token = tokens_for(h)["access_token"]
    with TestClient(h.app, base_url=h.settings.public_origin) as agent:
        agent.headers.update({"authorization": f"Bearer {token}", "origin": h.settings.public_origin})
        for path in (EXPORT, f"/api/people/{h.seed['people'][0]}/verify-erasure"):
            assert agent.post(path, json={}).status_code in {401, 403}


@pytest.mark.parametrize("bulk", [False, True])
def test_verification_requires_audited_erasure_and_no_mutable_remnants(tenants, bulk):
    h, owner, _, _ = tenants
    pid = h.seed["people"][0]
    request = h.command("staff", "request.create", {"person_id": pid, "kind": "meeting",
        "start": "2026-10-07T08:00:00+02:00", "end": "2026-10-07T12:00:00+02:00",
        "private_reason": "Synthetic private meeting"})["record"]
    h.command("staff", "calendar_feed.create", {})
    person = leave(h, pid)
    verify(h, pid, False)
    anonymise(h, person, bulk)
    verify(h, pid, True)
    with transaction(owner, write=True) as db:
        db.get(m.RequestRecord, request["id"]).private_undo_note = "Synthetic remnant"
    verify(h, pid, False)
    with transaction(owner, write=True) as db:
        row = db.get(m.RequestRecord, request["id"])
        assert row.private_undo_note == "Synthetic remnant"
        row.private_undo_note = None
        db.scalars(select(m.CalendarFeed).where(m.CalendarFeed.person_id == pid)).one().revoked = False
    verify(h, pid, False)
    with transaction(owner, write=True) as db:
        db.scalars(select(m.CalendarFeed).where(m.CalendarFeed.person_id == pid)).one().revoked = True
        db.get(m.Identity, h.seed["identities"]["staff"]).subject = "Synthetic remaining sign-in"
    verify(h, pid, False)
    with transaction(owner) as db:
        events = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "person.dsar.verify")
                            .order_by(m.AuditEvent.seq))
        assert [row.detail for row in events] == [{"verified": value} for value in [False, True, False, False, False]]


def test_retained_absence_notes_follow_the_current_organisation_setting(h):
    from .conftest import grant_branding_editor
    from .test_leaver_absence_notes import SETTING, TEXTS, reported, stored
    from .test_organisation_settings import save

    grant_branding_editor(h)
    pid, request = reported(h)
    save(h, settings={SETTING: False})
    anonymise(h, leave(h, pid))
    assert TEXTS.items() <= stored(h, request)[1].items()
    verify(h, pid, True)
    save(h, settings={SETTING: True})
    verify(h, pid, False)
    assert TEXTS.items() <= stored(h, request)[1].items()


@pytest.mark.parametrize("clear, expected", [(True, {"document_reference", "note"}), (False, set())])
def test_only_recognised_absence_categories_survive_erasure(clear, expected):
    from apps.api.services.leavers import absence_fields_to_remove

    details = {"note": "Private", "document_reference": "Synthetic", "reporter_category": "sick"}
    assert absence_fields_to_remove(details, clear) == expected
    details["reporter_category"] = "Unrecognised private text"
    assert absence_fields_to_remove(details, clear) == expected | {"reporter_category"}


def test_verification_checks_storage_when_the_directory_hides_contact_remnants(h):
    from .test_leaver_contacts import current, leaver

    pid, _ = leaver(h)
    verify(h, pid, True)
    with transaction(h.app.state.engine, write=True) as db:
        contact = db.scalar(select(m.PersonContact).where(m.PersonContact.person_id == pid))
        contact.value = "5550111"
    assert "5550111" not in str(current(h, pid))
    verify(h, pid, False)


def test_export_excludes_mentors_trainees_and_verification_evidence(h, facts):
    reply = h.client("staff").post(EXPORT, json={})
    assert reply.status_code == 200, reply.text
    assert facts["rotation"] in reply.text and facts["grant"] in reply.text
    assert "PRIVATE" not in reply.text
    assert not any(key in reply.text for key in facts["peers"] | facts["other_grants"] | facts["attachments"])

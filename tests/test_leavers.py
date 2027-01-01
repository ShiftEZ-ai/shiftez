"""person.anonymise: a leaver's personal details are removed; rotas, publications and the audit log stay intact."""
import json
import re
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import date, timedelta
from threading import Event
from time import monotonic
import pytest
from sqlalchemy import delete, insert, select, text
from apps.api import models as m
from apps.api.auth import CATALOGUE_READ_ROLES, _local_today
from apps.api.db import transaction
from apps.api.identity_store import IdentityStoreError
from apps.api.serialization import record
from apps.api.services import access, leavers
from packages.contracts.schemas import DEFAULT_CONTACT_TYPES, DEPARTMENT_MEMBER_ROLES, INSTALLATION_ADMIN_ROLE, PersonInput
from tests.governance_support import identity, second_department
from tests.test_accounts import PASSWORD, accepted, invite, sign_in, users_file, with_users_file
from tests.test_bulk import preview


def test_anonymisation_requires_affiliation_with_the_session_department(h):
    second_department(h)
    person = h.configure('people', {'display_name': 'Synthetic inactive person', 'active': False},
                         role='separate-admin')['record']
    def anonymise(role, status):
        return h.command(role, 'person.anonymise', {'reason': 'Synthetic leaver decision'},
                         person['id'], person['revision'], status=status)

    assert anonymise('admin', 404)['error']['code'] == 'NOT_FOUND'
    assert anonymise('staff', 403)['error']['code'] == 'FORBIDDEN'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Person, person['id']).display_name == person['display_name']
    anonymise('separate-admin', 200)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Person, person['id']).display_name.startswith('Former staff member')

FIELDS = ("display_name", "title", "directory_section", "staff_number")
CONTACT_VALUES = {
    "work_email": "leaver@example.test",
    "work_phone": "+1 555 0103",
    "work_extension": "1234",
    "pager": "4321",
}
UUID_TOKEN = re.compile(r"(?<![0-9a-f-])[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}(?![0-9a-f-])")
ISO_TIMESTAMP = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?(?!\d)")


def assert_details_absent(payload, original, *, former_label=None):
    text = json.dumps(payload)
    assert all(value not in text for value in original.values())
    # A short contact number may be digits inside a UUID, an ISO timestamp, or the allowed anonymised label.
    contact_text = ISO_TIMESTAMP.sub("", UUID_TOKEN.sub("", text))
    if former_label is not None:
        contact_text = contact_text.replace(json.dumps(former_label), '""')
    for field, value in CONTACT_VALUES.items():
        assert value not in contact_text, field


def test_leaver_contact_check_distinguishes_identifier_digits_from_values():
    pid = "43210000-1234-4000-8000-000000000000"
    label = f"Former staff member {pid[:8]}"
    row = {
        "id": pid,
        "display_name": label,
        "created_at": "2026-10-03T06:03:40.612346+00:00",
        "updated_at": "2026-10-03T06:03:40.432100Z",
    }
    assert_details_absent(row, {}, former_label=label)
    for field in ("work_extension", "pager"):
        with pytest.raises(AssertionError, match=field):
            assert_details_absent({**row, field: CONTACT_VALUES[field]}, {}, former_label=label)


def set_contact(h, person_id, legacy_field, value):
    assert legacy_field in leavers.ANONYMISED_FIELDS
    contact_type = next(row for row in DEFAULT_CONTACT_TYPES if row["legacy_field"] == legacy_field)
    return h.command("admin", "person.contact.set", {
        "person_id": person_id, "contact_type_id": contact_type["id"], "value": value,
        "reason": "Synthetic leaver contact",
    })


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("role", tuple(role for role in DEPARTMENT_MEMBER_ROLES if role != "admin"))
def test_anonymised_leaver_is_absent_from_other_directory_and_people_reads(request, role, backend):
    h = request.getfixturevalue(backend)
    if role not in h.seed["identities"]:
        identity(h, role, [role])
    if role == 'billing':
        response = h.client(role).get('/api/directory')
        assert response.status_code == 403 and response.json()['error']['code'] == 'FORBIDDEN'
        return
    original = {
        "display_name": "Fictional leaver with private details",
        "given_name": "Fictional", "family_name": "Leaver", "title": "Private title",
        "staff_number": "PRIVATE-LEAVER", "directory_section": "Private section",
        "short_code": "PLV", "rota_name": "Private rota", "colour": "blue",
    }
    person = h.configure("people", original)["record"]
    for field, value in CONTACT_VALUES.items():
        set_contact(h, person["id"], field, value)
    managed = "/api/catalogues?include=people&people_scope=department"
    person = next(row for row in h.get("admin", managed)["people"] if row["id"] == person["id"])
    person = h.configure("people", {"display_name": person["display_name"], "active": False},
                         person["id"], person["revision"])["record"]
    h.command("admin", "person.anonymise", {"reason": "Remove synthetic leaver details"}, person["id"], person["revision"])

    directory = h.get(role, "/api/directory")["people"]
    assert person["id"] not in {row["id"] for row in directory}
    assert_details_absent(directory, original)

    if role in CATALOGUE_READ_ROLES:
        people = h.get(role, "/api/catalogues?include=people")["people"]
        assert person["id"] not in {row["id"] for row in people}
        assert_details_absent(people, original)
    if role == "coordinator":
        row = next(row for row in h.get(role, managed)["people"] if row["id"] == person["id"])
        former_label = f"Former staff member {person['id'][:8]}"
        assert row["display_name"] == former_label
        assert all(row.get(field, "") == "" for field in leavers.ANONYMISED_FIELDS)
        assert_details_absent(row, original, former_label=former_label)

    admin_row = next(row for row in h.get("admin", managed)["people"] if row["id"] == person["id"])
    assert admin_row["display_name"] == f"Former staff member {person['id'][:8]}"
    assert all(admin_row.get(field, "") == "" for field in leavers.ANONYMISED_FIELDS)


def test_anonymising_a_leaver_preserves_the_last_installation_admin(h):
    person_id = h.seed["people"][0]
    grant = {"role": INSTALLATION_ADMIN_ROLE, "starts_on": "2020-01-01", "reason": "Synthetic installation grant"}
    h.command("operator", "role.grant", {**grant, "identity_id": h.seed["identities"]["staff"]})
    other = h.command("operator", "role.grant", {**grant, "identity_id": h.seed["identities"]["coordinator"]})["record"]
    person = next(p for p in h.get("admin", "/api/catalogues")["people"] if p["id"] == person_id)
    person = h.configure("people", {"display_name": person["display_name"], "active": False},
                         person_id, person["revision"])["record"]
    reason = {"reason": "Remove synthetic leaver details"}
    refused = h.command("admin", "person.anonymise", reason, person_id, person["revision"], status=403)
    assert refused["error"]["code"] == "FORBIDDEN"

    h.command("operator", "role.revoke", {"reason": "End synthetic access"}, other["id"], other["revision"])
    with transaction(h.app.state.engine) as db:
        ends_on = _local_today(db, h.seed["department_id"]) + timedelta(days=30)
    h.command("operator", "role.grant", {**grant, "identity_id": h.seed["identities"]["admin"],
        "ends_on": ends_on.isoformat()})
    refused = h.command("admin", "person.anonymise", reason, person_id, person["revision"], status=409)
    assert refused["error"]["code"] == "LAST_INSTALLATION_ADMIN"
    assert h.get("staff", "/api/admin/branding")["can_edit"]


def test_anonymising_a_leaver_cannot_remove_the_last_auditor(h):
    person = h.configure("people", {"display_name": "Synthetic auditor leaver", "active": False})["record"]
    auditor_id = identity(h, "auditor-leaver", ["auditor"], person=person["id"])
    with transaction(h.app.state.engine) as db:
        seeded_auditor = h.seed["identities"]["auditor"]
        seeded_revision = db.get(m.Identity, seeded_auditor).revision
        revision = db.get(m.Person, person["id"]).revision

    h.command("admin", "identity.disable", {"reason": "Set up sole Auditor regression"},
              seeded_auditor, seeded_revision)

    refused = h.command("admin", "person.anonymise", {"reason": "Remove synthetic former staff details"},
                        person["id"], revision, status=409)
    assert refused["error"]["code"] == "LAST_AUDITOR"
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Identity, auditor_id).disabled is False


# Each refusal says what has to happen first.
LAST_ADMIN = (409, "LAST_ADMIN", "Keep at least one admin: first give the Admin role, with no end date, to someone else "
              "who can sign in. Then remove this person's details")
WORKS_ELSEWHERE = (403, "OPERATOR_REQUIRED", "This person still has a rank, a programme or a role in another department. "
                   "Ask an admin there to end it first. Then remove this person's details")


def leaving_person(h, *roles, department=None, username="leaving-sign-in"):
    """A person marked inactive by this department who still holds private values, with a sign-in when roles are given."""
    person = h.configure("people", {"display_name": "Synthetic protected leaver", "title": "Synthetic title",
                                    "staff_number": "SYNTH-KEPT"})["record"]
    set_contact(h, person["id"], "pager", CONTACT_VALUES["pager"])
    if roles:
        identity(h, username, roles, person=person["id"], department=department)
    managed = h.get("admin", "/api/catalogues?include=people&people_scope=department")["people"]
    person = next(row for row in managed if row["id"] == person["id"])
    return h.configure("people", {**{key: person[key] for key in FIELDS}, "active": False},
                       person["id"], person["revision"])["record"]


def stored_details(h, person_id):
    """The person, their contact values and everything their sign-ins hold, exactly as stored."""
    with transaction(h.app.state.engine) as db:
        identities = list(db.scalars(select(m.Identity).where(m.Identity.person_id == person_id)))
        rows = [db.get(m.Person, person_id), *identities]
        rows += db.scalars(select(m.PersonContact).where(m.PersonContact.person_id == person_id))
        owned = [row.id for row in identities]
        rows += db.scalars(select(m.RoleBinding).where(m.RoleBinding.identity_id.in_(owned)))
        # Reading as this person moves their session's activity, so only whether it still holds is compared.
        sessions = {row.id: row.revoked for row in db.scalars(select(m.Session).where(m.Session.identity_id.in_(owned)))}
        return {"sessions": sessions, **{(type(row).__name__, row.id): record(row) for row in rows}}


def make_acting_admin_temporary(h, username="admin"):
    """The acting admin's own access ends later, so only another sign-in can be a lasting admin."""
    with transaction(h.app.state.engine, write=True) as db:
        acting = db.scalars(select(m.RoleBinding).where(m.RoleBinding.role == "admin",
            m.RoleBinding.identity_id == h.seed["identities"][username])).one()
        acting.ends_on = _local_today(db, h.seed["department_id"]) + timedelta(days=30)


def remove_details(h, person, *, bulk, refused=None):
    """Remove a person's details alone or in a bulk change; a refusal must leave every stored value as it was."""
    reason, before = "Synthetic leaver decision", stored_details(h, person["id"])
    if bulk:
        body = {"item_kind": "person.anonymise", "reason": reason,
                "items": [{"target_id": person["id"], "expected_revision": person["revision"]}]}
        checked = preview(h, "admin", body)
        assert checked["counts"]["problem"] == int(refused is not None)
        if refused:
            issue = checked["items"][0]["issues"][0]
            assert (issue["code"], issue["message"]) == refused[1:]
        # A bulk change answers with the item's own status, or 409 when its check before writing refuses it.
        reply = h.command("admin", "bulk.apply", body, status=(refused[0], 409) if refused else 200)
    else:
        reply = h.command("admin", "person.anonymise", {"reason": reason}, person["id"], person["revision"],
                          status=refused[0] if refused else 200)
    if refused:
        assert (reply["error"]["code"], reply["error"]["message"]) == refused[1:]
        assert stored_details(h, person["id"]) == before
    else:
        with transaction(h.app.state.engine) as db:
            assert db.get(m.Person, person["id"]).display_name == f"Former staff member {person['id'][:8]}"
    return reply


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_removing_a_leavers_details_keeps_the_departments_last_admin(request, backend, bulk):
    h = request.getfixturevalue(backend)
    person = leaving_person(h, "admin")
    make_acting_admin_temporary(h)
    remove_details(h, person, bulk=bulk, refused=LAST_ADMIN)
    identity(h, "next-admin", ["admin"])
    remove_details(h, person, bulk=bulk)


@pytest.mark.parametrize("acting_admin", ["lasting", "temporary"])
@pytest.mark.parametrize("leavers_role", ["ends-later", "starts-later", "ended"])
def test_a_dated_admin_role_asks_for_a_lasting_admin_until_it_has_ended(h, leavers_role, acting_admin):
    person = leaving_person(h, "admin")
    with transaction(h.app.state.engine, write=True) as db:
        today = _local_today(db, h.seed["department_id"])
        role = db.scalars(select(m.RoleBinding).join(m.Identity, m.Identity.id == m.RoleBinding.identity_id).where(
            m.Identity.person_id == person["id"])).one()
        if leavers_role == "starts-later":
            role.starts_on = today + timedelta(days=10)
        else:
            role.ends_on = today + timedelta(days=10) if leavers_role == "ends-later" else today
    if acting_admin == "temporary":
        make_acting_admin_temporary(h)
    refused = LAST_ADMIN if acting_admin == "temporary" and leavers_role != "ended" else None
    remove_details(h, person, bulk=False, refused=refused)


@pytest.mark.postgres
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
def test_two_admins_removed_at_the_same_time_leave_one(pg, monkeypatch, bulk):
    identity(pg, "second-acting-admin", ["admin"])
    acting = ("admin", "second-acting-admin")
    people = [leaving_person(pg, "admin", username=name) for name in ("first-leaving-admin", "second-leaving-admin")]
    for name in acting:
        make_acting_admin_temporary(pg, name)
        pg.client(name)  # two signed-in sessions before either removal starts
    holder, checked, resume = [], Event(), Event()
    lock_identity = leavers.lock_agent_identity

    def hold_the_first(db, identity_id):
        # The first removal has passed its checks and written nothing yet.
        if not holder:
            holder.append(db.scalar(text("SELECT pg_backend_pid()")))
            checked.set()
            assert resume.wait(timeout=10)
        return lock_identity(db, identity_id)

    monkeypatch.setattr(leavers, "lock_agent_identity", hold_the_first)

    def remove(name, person):
        item = {"target_id": person["id"], "expected_revision": person["revision"]}
        if bulk:
            return pg.command(name, "bulk.apply", {"item_kind": "person.anonymise", "items": [item],
                                                  "reason": "Synthetic leaver decision"}, status=(200, 409))
        return pg.command(name, "person.anonymise", {"reason": "Synthetic leaver decision"}, person["id"],
                          person["revision"], status=(200, 409))

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(remove, acting[0], people[0])
        try:
            assert checked.wait(timeout=10)
            second = pool.submit(remove, acting[1], people[1])
            waiting, deadline = False, monotonic() + 5
            # One transaction would keep the first list of sessions, without a connection opened after it.
            with pg.app.state.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
                while not waiting and not wait([second], timeout=0.02).done and monotonic() < deadline:
                    waiting = observer.scalar(text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                        "datname = current_database() AND :holder = ANY(pg_blocking_pids(pid)))"), {"holder": holder[0]})
            assert waiting, "the second removal did not wait for the first"
        finally:
            resume.set()
        assert "error" not in first.result(timeout=15)
        assert second.result(timeout=15)["error"]["code"] == "LAST_ADMIN"
    with transaction(pg.app.state.engine) as db:
        names = [db.get(m.Person, person["id"]).display_name for person in people]
        assert names == [f"Former staff member {people[0]['id'][:8]}", "Synthetic protected leaver"]
        assert access.other_role_holders(db, pg.seed["department_id"], set(), "admin")


def test_a_removal_that_stopped_partway_completes_when_it_is_run_again(h, tmp_path, monkeypatch):
    acc = with_users_file(h, tmp_path)
    accounts = {accepted(acc, name): name for name in ("first.leaver", "second.leaver")}
    person = leaving_person(acc)
    with transaction(acc.app.state.engine, write=True) as db:
        for account_id in accounts:
            db.get(m.Identity, account_id).person_id = person["id"]
            db.add(m.RoleBinding(identity_id=account_id, department_id=acc.seed["department_id"], role="admin",
                                 starts_on=date(2020, 1, 1)))
    next_admin = identity(acc, "next-admin", ["admin"])
    make_acting_admin_temporary(acc)
    store = type(leavers.store_for(acc.settings))
    remove, removed = store.remove, []

    def stop_at_the_second(self, username):
        if removed:
            raise IdentityStoreError("Synthetic sign-in store failure")
        removed.append(username)
        return remove(self, username)

    def run(key, revision, status=200):
        return acc.command("admin", "person.anonymise", {"reason": "Synthetic leaver decision"}, person["id"],
                           revision, status=status, key=key)

    before, key = stored_details(acc, person["id"]), "synthetic-removal-run-again"
    with monkeypatch.context() as patch:
        patch.setattr(store, "remove", stop_at_the_second)
        assert run(key, person["revision"], 503)["error"]["code"] == "SIGN_IN_SERVICE_UNAVAILABLE"
    assert stored_details(acc, person["id"]) == before
    assert set(accounts.values()) - set(users_file(acc)) == set(removed)

    done = run(key, person["revision"])
    assert not set(accounts.values()) & set(users_file(acc))
    after = stored_details(acc, person["id"])
    assert run(key, person["revision"])["record"] == done["record"]  # the same request answers from its receipt
    assert run(None, person["revision"], 409)["error"]["code"] == "STALE_REVISION"
    assert stored_details(acc, person["id"]) == after
    with transaction(acc.app.state.engine, write=True) as db:
        assert len(list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "person.anonymise")))) == 1
        # Nothing is left of the leaver's access, so a later run no longer depends on who else is an admin.
        db.get(m.Identity, next_admin).disabled = True
    assert run(None, done["record"]["revision"])["record"]["display_name"] == done["record"]["display_name"]


def test_an_admin_cannot_remove_their_own_details_as_the_last_admin(h):
    person = h.configure("people", {"display_name": "Synthetic last admin", "active": False})["record"]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Identity, h.seed["identities"]["admin"]).person_id = person["id"]
    remove_details(h, person, bulk=False, refused=LAST_ADMIN)
    assert h.get("admin", "/api/me")["person_id"] == person["id"]


def test_the_last_admins_managed_sign_in_still_works_after_a_refusal(h, tmp_path):
    acc = with_users_file(h, tmp_path)
    account_id = accepted(acc, "lasting.admin")
    person = leaving_person(acc)
    with transaction(acc.app.state.engine, write=True) as db:
        db.get(m.Identity, account_id).person_id = person["id"]
        db.add(m.RoleBinding(identity_id=account_id, department_id=acc.seed["department_id"], role="admin",
                             starts_on=date(2020, 1, 1)))
    make_acting_admin_temporary(acc)
    entries = users_file(acc)
    assert "lasting.admin" in entries
    remove_details(acc, person, bulk=False, refused=LAST_ADMIN)
    assert users_file(acc) == entries
    assert sign_in(acc, "lasting.admin", PASSWORD)[1] == 200


def test_one_bulk_change_cannot_remove_the_details_of_every_admin(h):
    first = leaving_person(h, "admin")
    second = leaving_person(h, "admin", username="second-leaving-sign-in")
    make_acting_admin_temporary(h)
    before = [stored_details(h, person["id"]) for person in (first, second)]
    refused = h.command("admin", "bulk.apply", {"item_kind": "person.anonymise", "reason": "Synthetic leaver decision",
        "items": [{"target_id": person["id"], "expected_revision": person["revision"]} for person in (first, second)]},
        status=409)
    assert refused["error"]["code"] == "LAST_ADMIN"
    assert [stored_details(h, person["id"]) for person in (first, second)] == before


def elsewhere(h, person_id, department, link, **dates):
    """Give the person a rank, a programme place or a role in the other department."""
    with transaction(h.app.state.engine, write=True) as db:
        if link == "rank":
            group = m.Category(department_id=department, name="Synthetic other rank", starts_on=date(2020, 1, 1))
            db.add(group); db.flush()
            row = m.Membership(department_id=department, person_id=person_id, category_id=group.id, **dates)
        elif link == "programme":
            group = m.Programme(department_id=department, name="Synthetic other programme", starts_on=date(2020, 1, 1),
                                ends_on=date(2040, 1, 1))
            db.add(group); db.flush()
            row = m.ProgrammeMembership(department_id=department, person_id=person_id, programme_id=group.id,
                                        **{"ends_on": date(2039, 1, 1), **dates})
        else:
            owner = db.scalars(select(m.Identity).where(m.Identity.person_id == person_id)).one()
            row = m.RoleBinding(department_id=department, identity_id=owner.id, role=link, **dates)
        db.add(row); db.flush()
        return type(row), row.id


@pytest.mark.parametrize("backend", ["h", pytest.param("pg", marks=pytest.mark.postgres)])
@pytest.mark.parametrize("bulk", [False, True], ids=["single", "bulk"])
@pytest.mark.parametrize("link", ["rank", "programme", "staff", "admin"])
def test_removing_a_leavers_details_waits_until_they_left_every_department(request, backend, link, bulk):
    h = request.getfixturevalue(backend)
    department = second_department(h)
    person = leaving_person(h, "staff")
    model, row_id = elsewhere(h, person["id"], department, link, starts_on=date(2020, 1, 1))
    remove_details(h, person, bulk=bulk, refused=WORKS_ELSEWHERE)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(model, row_id).ends_on = _local_today(db, department)  # the first day they are no longer there
    remove_details(h, person, bulk=bulk)


@pytest.mark.parametrize("link", ["rank", "programme", "staff"])
def test_a_later_start_in_another_department_also_keeps_the_details(h, link):
    department = second_department(h)
    person = leaving_person(h, "staff")
    with transaction(h.app.state.engine) as db:
        starts_on = _local_today(db, department) + timedelta(days=10)
    elsewhere(h, person["id"], department, link, starts_on=starts_on)
    remove_details(h, person, bulk=False, refused=WORKS_ELSEWHERE)


@pytest.mark.parametrize("link", ["rank", "staff"])
def test_a_withdrawn_place_in_another_department_does_not_keep_the_details(h, link):
    department = second_department(h)
    person = leaving_person(h, "staff")
    model, row_id = elsewhere(h, person["id"], department, link, starts_on=date(2020, 1, 1))
    with transaction(h.app.state.engine, write=True) as db:
        setattr(db.get(model, row_id), "withdrawn" if link == "rank" else "revoked", True)
    remove_details(h, person, bulk=False)


def test_anonymise_a_leaver(h, tmp_path):
    acc = with_users_file(h, tmp_path)
    person_id = acc.get("staff", "/api/me")["person_id"]
    waiting = {"person_id": person_id, "kind": "meeting", "start": "2026-10-07T08:00:00+02:00",
               "end": "2026-10-07T12:00:00+02:00", "private_reason": "Synthetic previous request note"}
    request = acc.command("staff", "request.create", waiting)["record"]
    acc.command("staff", "request.edit", {**waiting, "private_reason": "Synthetic current request note"},
                request["id"], request["revision"])
    with transaction(acc.app.state.engine) as db:
        assert db.get(m.RequestRecord, request["id"]).private_undo_note == waiting["private_reason"]
    acc.command("coordinator", "availability.record", {"person_id": person_id, "kind": "recorded_leave", "start": "2026-10-06T08:00:00+02:00",
                                                       "end": "2026-10-06T12:00:00+02:00", "private_reason": "Hospital appointment (test)"})
    feed = acc.command("staff", "calendar_feed.create", {})["path"]
    account = invite(acc, "leaving.person")
    with transaction(acc.app.state.engine, write=True) as db:
        db.get(m.Identity, account["record"]["id"]).person_id = person_id
    published = acc.publish(acc.shift(acc.workspace(), people=[person_id])["workspace"])
    person = next(p for p in acc.get("admin", "/api/catalogues")["people"] if p["id"] == person_id)
    for field, value in CONTACT_VALUES.items():
        set_contact(acc, person_id, field, value)
    person = next(p for p in acc.get("admin", "/api/catalogues")["people"] if p["id"] == person_id)

    refused = acc.command("admin", "person.anonymise", {"reason": "Left in 2026"}, person_id, person["revision"], status=409)
    assert refused["error"]["code"] == "PERSON_ACTIVE"
    person = acc.configure("people", {**{k: person[k] for k in FIELDS}, "active": False, "tags": ["Night"],
        "given_name": "Leaver", "family_name": "Example", "short_code": "LVR", "rota_name": "Private rota",
        "colour": "blue"}, person_id, person["revision"])["record"]
    acc.command("coordinator", "person.anonymise", {"reason": "Left in 2026"}, person_id, person["revision"], status=403)

    result = acc.command("admin", "person.anonymise", {"reason": "Left the department in 2026; details removed"}, person_id, person["revision"])
    assert result["scrubbed"]["availability"] == 1 and result["scrubbed"]["calendar_feeds"] == 1
    record = result["record"]
    assert record["display_name"] == f"Former staff member {person_id[:8]}"
    assert all(record[k] == "" for k in ("given_name", "family_name", "title", "work_email", "staff_number",
                                          "work_phone", "work_extension", "pager", "directory_section", "short_code",
                                          "rota_name", "colour"))
    assert "leaving.person" not in users_file(acc)  # sign-in entry (and its password hash) gone
    assert acc.client("staff").get("/api/me").status_code == 401  # sessions ended, sign-in disabled
    from fastapi.testclient import TestClient
    assert TestClient(acc.app, base_url=acc.settings.public_origin).get(feed).status_code != 200
    with transaction(acc.app.state.engine) as db:
        assert db.scalar(select(m.Availability.private_reason).where(m.Availability.person_id == person_id)) == ""
        request_row = db.get(m.RequestRecord, request["id"])
        assert request_row.private_reason == "" and request_row.private_undo_note is None
        identity = db.get(m.Identity, account["record"]["id"])
        assert identity.disabled and identity.display_name == record["display_name"]
        assert db.scalar(select(m.Account.email).where(m.Account.identity_id == identity.id)) == ""
        # Immutable by design: the publication still holds what was published; the audit records why, not old values.
        assert db.get(m.Publication, published["publication_id"]) is not None
        assert db.scalar(select(m.TagMember.id).where(m.TagMember.member_id == person_id)) is None  # out of their tags
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == "person.anonymise")).one()
        assert event.reason == "Left the department in 2026; details removed" and "Hospital appointment" not in json.dumps(event.detail)


def test_anonymisation_drops_derived_rows_of_its_organisation_only(h):
    from apps.api.auth import PASSWORDS
    from apps.api.services.read_projections import NAMELESS
    from tests.conftest import TEST_PASSWORD
    from tests.test_organisation_isolation import OTHER, second_organisation
    with transaction(h.app.state.engine, write=True) as db:
        h.seed['identities'].update(second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))['identities'])
    here = h.workspace()
    there = h.command(OTHER + 'coordinator', 'workspace.create', {
        'name': 'Synthetic other rota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']
    person = h.configure('people', {'display_name': 'Synthetic leaver', 'active': False})['record']
    C = m.WorkspaceReadProjection
    kinds = {*NAMELESS, 'summary_check', 'summary_check_v2', 'publication_coverage', 'requests', 'home', 'a_later_kind'}
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(C))
        db.execute(insert(C), [{'workspace_id': workspace['id'], 'audience': 'synthetic', 'kind': kind, 'stamp': 'kept', 'value': {}}
                               for workspace in (here, there) for kind in kinds])
    h.command('admin', 'person.anonymise', {'reason': 'Synthetic leaver decision'}, person['id'], person['revision'])
    with transaction(h.app.state.engine) as db:
        left = {row['id']: set(db.scalars(select(C.kind).where(C.workspace_id == row['id'], C.audience == 'synthetic')))
                for row in (here, there)}
    assert left == {here['id']: set(NAMELESS), there['id']: kinds}


def test_anonymisation_refreshes_cached_published_contacts_without_changing_publication(h):
    person = next(row for row in h.get('admin', '/api/catalogues')['people']
                  if row['id'] == h.seed['people'][0])
    contact_fields = {typ['legacy_field'] for typ in DEFAULT_CONTACT_TYPES}
    value = {key: person[key] for key in PersonInput.model_fields if key not in contact_fields}
    value.update({'display_name': 'Fictional leaving clinician', 'short_code': 'LVR'})
    person = h.configure('people', value, person['id'], person['revision'])['record']
    set_contact(h, person['id'], 'pager', '4321')
    person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == person['id'])
    published = h.publish(h.shift(h.workspace(), people=[person['id']])['workspace'])
    person = h.configure('people', {**value, 'active': False}, person['id'], person['revision'])['record']
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, published['publication_id'])
        issued_snapshot, issued_check = publication.snapshot, publication.validation

    client = h.client('coordinator')
    path = '/api/schedule/sessions?start=2026-10-01&end=2026-11-01'
    cached = client.get(path)
    assert cached.json()['people'][person['id']]['pager'] == '4321'
    reason = 'Remove fictional leaver contact details'
    result = h.command('admin', 'person.anonymise', {'reason': reason}, person['id'], person['revision'])

    fresh = client.get(path, headers={'if-none-match': cached.headers['etag']})
    assert fresh.status_code == 200 and fresh.headers['etag'] != cached.headers['etag']
    contact = fresh.json()['people'][person['id']]
    assert contact['display_name'] == result['record']['display_name'] == f"Former staff member {person['id'][:8]}"
    assert contact.get('pager', '') == contact.get('short_code', '') == ''
    assert client.get(path, headers={'if-none-match': fresh.headers['etag']}).status_code == 304
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, published['publication_id'])
        assert publication.snapshot == issued_snapshot and publication.validation == issued_check
        event = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'person.anonymise')).one()
        assert event.reason == reason


@pytest.mark.parametrize('backend', ['h', pytest.param('pg', marks=pytest.mark.postgres)])
@pytest.mark.parametrize('has_identity', [True, False])
def test_anonymisation_redacts_delivery_addresses_and_prevents_pending_sends(request, backend, has_identity, monkeypatch):
    from apps.api.serialization import record
    from apps.worker import email_delivery
    from .test_email_delivery import configuration, dispatch, no_account_person, queued, source

    h = request.getfixturevalue(backend)
    configuration(h)
    with transaction(h.app.state.engine) as db:
        person_id = db.get(m.Identity, h.seed['identities']['staff']).person_id
    if not has_identity:
        person_id = no_account_person(h)
    before = {}
    for state in ('queued', 'sent', 'failed', 'draft'):
        content_id, parent_id = source(h, audience={'person_ids': [person_id]})
        assert queued(h, parent_id) == 1
        with transaction(h.app.state.engine, write=True) as db:
            delivery = db.scalars(select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == parent_id)).one()
            delivery.state = state
            delivery.sent_at = m.now() if state == 'sent' else None
            delivery.error_code = None if state in {'queued', 'sent'} else 'SYNTHETIC_DELIVERY_FAILURE'
            if has_identity and state == 'sent':
                delivery.person_id = None  # Older evidence may link the recipient only through their identity.
            child = db.get(m.Outbox, delivery.outbox_id)
            child.state = 'failed' if state == 'draft' else state
            db.flush()
            before[delivery.id] = record(delivery)
    path = f'/api/content/{content_id}/email-preview'
    [draft] = h.get('coordinator', path)['email_deliveries']
    assert draft['id'] == delivery.id and draft['state'] == 'draft'
    assert draft['address'] == before[draft['id']]['address'] != ''
    other_person_id = no_account_person(h, email_address='unrelated@example.test')
    with transaction(h.app.state.engine, write=True) as db:
        other = m.EmailDelivery(department_id=h.seed['department_id'], source_outbox_id=parent_id,
            outbox_id=m.uid(), person_id=other_person_id, sender_mode='smtp', address='unrelated@example.test', state='sent')
        db.add(m.Outbox(id=other.outbox_id, department_id=h.seed['department_id'], event_key=m.uid(),
            kind='email', payload={'source_outbox_id': parent_id}, state='sent'))
        db.flush()
        db.add(other)
        person = db.get(m.Person, person_id)
        person.active = False
        revision = person.revision
    result = h.command('admin', 'person.anonymise', {'reason': 'Remove synthetic former recipient details'}, person_id, revision)
    assert result['scrubbed']['email_deliveries'] == 4
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Person, person_id).work_email == ''
        for delivery_id, previous in before.items():
            assert record(db.get(m.EmailDelivery, delivery_id)) == {**previous, 'address': '', 'revision': previous['revision'] + 1}
        assert db.get(m.EmailDelivery, other.id).address == 'unrelated@example.test'
    preview = h.get('coordinator', path)
    expected = {other.id: 'unrelated@example.test'}
    if has_identity:
        # Anonymisation ends sign-in access, including visibility of its delivery evidence.
        assert h.seed['identities']['staff'] not in json.dumps(preview)
    else:
        expected[draft['id']] = ''  # The person-only delivery retains its department link.
    assert preview['delivery_total'] == len(expected)
    assert {row['id']: row['address'] for row in preview['email_deliveries']} == expected
    assert draft['address'] not in json.dumps(preview)
    monkeypatch.setattr(email_delivery, 'send', lambda *args: pytest.fail('Anonymised recipients must never be emailed'))
    dispatch(h)
    with transaction(h.app.state.engine) as db:
        pending_id = next(delivery_id for delivery_id, previous in before.items() if previous['state'] == 'queued')
        pending = db.get(m.EmailDelivery, pending_id)
        assert pending.address == '' and pending.error_code == 'EMAIL_ACCESS_ENDED'
        assert db.get(m.Outbox, pending.outbox_id).state == 'available_in_app'

"""Who can work in a rota is answered from its own sessions, byte for byte as from the complete snapshot (#4832)."""
from datetime import date, timedelta
import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import transaction
from apps.api.serialization import record
from apps.api.services import timeline
from apps.api.snapshots import domain_snapshot
from packages.contracts.schemas import TypeDefinition
from packages.domain.quotas import METRIC_VERSION
from packages.domain.time import local_midnight
from tests.conftest import TEST_PASSWORD
from tests.governance_support import second_department
from tests.test_organisation_isolation import second_organisation
from tests.test_series_overlap_api import candidate, reviewed
from tests.test_series_reconciliation import materialise
from tests.test_timeline_data import rota_eligibility_fixture
from . import once_a_minute


pytestmark = pytest.mark.parametrize(
    "h", ["sqlite", pytest.param("postgresql", marks=pytest.mark.postgres)], indirect=True)

ZONE = "Etc/GMT-2"
START, END = date(2026, 10, 4), date(2026, 10, 11)
SINCE = date(2020, 1, 1)
NARROW = {"include_fairness": False, "include_objectives": False, "include_external": False, "include_manifest": False}
COMPLETE = {"include_external": True, "include_manifest": True}


def add_session(db, h, workspace_id, type_id, day=START, *, people=(), location_id=None, **fields):
    typ = db.get(m.AssignmentType, type_id)
    lo = local_midnight(day, ZONE) + timedelta(hours=8)
    hi = lo + timedelta(hours=4)
    shift = m.Shift(workspace_id=workspace_id, assignment_type_id=typ.id, type_revision=typ.revision,
                    type_snapshot=record(typ), location_id=location_id or h.seed["locations"][0], start=lo, end=hi, **fields)
    db.add(shift)
    db.flush()
    db.add_all(m.Assignment(shift_id=shift.id, person_id=pid, start=lo, end=hi) for pid in people)
    db.flush()
    return shift.id


def published_rota(h, department_id, type_id, *, people=(), author=None, starts=START, ends=END, **session):
    """A rota in force with one session on its first day, at the hours of the read rota's own session."""
    author = author or h.seed["identities"]["coordinator"]
    with transaction(h.app.state.engine, write=True) as db:
        workspace = m.Workspace(department_id=department_id, name="Synthetic neighbouring rota", starts_on=starts,
                                ends_on=ends, status="draft", created_by=author, last_edited_by=author)
        db.add(workspace)
        db.flush()
        shift_id = add_session(db, h, workspace.id, type_id, people=people, **session)
        workspace.status = "published"
        db.add(m.Publication(department_id=department_id, workspace_id=workspace.id, sequence=1, starts_on=starts,
            ends_on=ends, published_by=author, snapshot={"shifts": [], "services": {}, "locations": {}},
            validation={"contracts": {"block_quota": METRIC_VERSION, "programmes": "programmes-v1"}}, fingerprint="0" * 64))
        db.flush()
        return SimpleNamespace(id=workspace.id, shift_id=shift_id)


def address(workspace_id, query="", start=START, end=END):
    # The query of the rota's Who's available tab (apps/web/src/rota_availability.ts).
    return (f"/api/timeline?start={start}&end={end}&bucket=day&hide=work&layers=rank&group_by=rank"
            f"&eligible_workspace_id={workspace_id}{query}")


def read(h, monkeypatch, path, **forced):
    """One reply, with what its only snapshot was asked for, held and selected."""
    engine, statements, snapshots = h.app.state.engine, [], []

    def listener(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(" ".join(statement.split()))

    def recorded(db, workspace, **options):
        options, before = {**options, **forced}, len(statements)
        data = domain_snapshot(db, workspace, **options)
        snapshots.append(SimpleNamespace(options=options, data=data, statements=statements[before:]))
        return data

    client = h.client("coordinator")
    once_a_minute.listen(engine, listener)
    try:
        with monkeypatch.context() as patch:
            patch.setattr(timeline, "domain_snapshot", recorded)
            response = client.get(path)
    finally:
        once_a_minute.remove(engine, listener)
    assert response.status_code == 200, response.text
    snapshot, = snapshots
    return response.content, snapshot


def own_sessions(data):
    focus = set(data["focus_ids"])
    return [row for row in data["shifts"] if row["id"] in focus]


def neighbour_ids(data):
    return {row["id"] for row in data["shifts"]} - set(data["focus_ids"])


def publication_reads(snapshot):
    """The query that finds the neighbouring publications (schedule.current_publications)."""
    return [text for text in snapshot.statements if "FROM publications JOIN workspaces" in text]


def same_answer(h, monkeypatch, path, neighbours):
    """The endpoint's reply, proven equal to its reply from a snapshot that does hold `neighbours` and a manifest."""
    body, narrow = read(h, monkeypatch, path)
    complete_body, complete = read(h, monkeypatch, path, **COMPLETE)
    # Without these the comparison could pass on a rota that has no neighbours at all.
    assert neighbour_ids(complete.data) == set(neighbours)
    assert complete.data["input_manifest"] and publication_reads(complete)
    assert narrow.options == NARROW
    assert neighbour_ids(narrow.data) == set() and "input_manifest" not in narrow.data
    assert publication_reads(narrow) == []
    assert own_sessions(narrow.data) == own_sessions(complete.data)
    assert body == complete_body
    return json.loads(body), narrow, complete


def eligible(reply):
    return {person["id"] for person in reply["people"] if person["rota_eligible"]}


def test_overlapping_published_rotas_do_not_change_who_is_eligible(h, monkeypatch):
    workspace, first, second = rota_eligibility_fixture(h)
    # Both people already work elsewhere at the very hours of the rota's session: a clash is not a qualification.
    sibling = published_rota(h, second_department(h), h.seed["type"], people=[first])
    issued = published_rota(h, h.seed["department_id"], h.seed["type"], people=[first, second])
    reply, _, _ = same_answer(h, monkeypatch, address(workspace["id"]), [sibling.shift_id, issued.shift_id])
    assert reply["rota_eligibility"] == {"workspace_id": workspace["id"], "sessions": 1, "basis": "qualified"}
    assert eligible(reply) == {first}
    assert second in {person["id"] for person in reply["people"]}
    # A published rota is read the same way; its neighbour is the other department's rota.
    reply, _, _ = same_answer(h, monkeypatch, address(issued.id), [sibling.shift_id])
    assert reply["rota_eligibility"]["sessions"] == 1
    assert {first, second} <= eligible(reply)


def test_a_duty_type_of_another_department_comes_from_the_rotas_own_session(h, monkeypatch):
    """A complete snapshot adds the duty types its neighbours use. The rota's own session must not depend on that:
    the type is newer than the draft's captured inputs and a neighbouring rota uses it too."""
    first, second = h.seed["people"][:2]
    draft = h.workspace("Synthetic shared duty rota")
    department = second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        rank = m.Category(department_id=department, name="Synthetic neighbour rank", starts_on=SINCE)
        db.add(rank)
        db.flush()
        typ = m.AssignmentType(department_id=department, name="Synthetic neighbour duty", starts_on=SINCE,
            definition=TypeDefinition(allowed_category_ids=[rank.id]).model_dump(mode="json"))
        db.add_all([typ, m.Membership(department_id=department, person_id=first, category_id=rank.id, starts_on=SINCE)])
        db.flush()
        type_id = typ.id
        add_session(db, h, draft["id"], type_id)
    neighbour = published_rota(h, department, type_id, people=[first])
    reply, narrow, complete = same_answer(h, monkeypatch, address(draft["id"]), [neighbour.shift_id])
    assert narrow.data["types"][type_id] == complete.data["types"][type_id]
    assert narrow.data["types"][type_id]["department_id"] == department
    assert reply["rota_eligibility"]["sessions"] == 1
    # Only the person who holds the other department's rank; a rank in this department does not count for its duty.
    assert eligible(reply) == {first}
    assert second in {person["id"] for person in reply["people"]}


def test_recurring_sessions_keep_their_answer_beside_a_recurring_neighbour(h, monkeypatch):
    first, end = h.seed["people"][0], date(2026, 10, 25)
    series = reviewed(h, candidate(h))
    draft = materialise(h, series, h.workspace("Synthetic recurring rota", START.isoformat(), end.isoformat()))
    away = local_midnight(date(2026, 10, 12), ZONE)
    with transaction(h.app.state.engine, write=True) as db:
        rows = list(db.scalars(select(m.Shift).where(m.Shift.workspace_id == draft["id"]).order_by(m.Shift.start)))
        assert [row.occurrence_on for row in rows] == [date(2026, 10, day) for day in (5, 12, 19)]
        # One occurrence is cancelled, and the usual person is away on another.
        rows[2].cancelled, rows[2].cancellation_reason = True, "Synthetic cancellation"
        db.add(m.Availability(department_id=h.seed["department_id"], person_id=first, start=away,
            end=away + timedelta(days=1), kind="recorded_leave", private_reason="Synthetic reason",
            recorded_by=h.seed["identities"]["coordinator"]))
    neighbour = published_rota(h, second_department(h), h.seed["type"], people=[first], ends=end, day=date(2026, 10, 5),
        series_id=series["id"], series_revision=series["revision"], occurrence_on=date(2026, 10, 5),
        series_snapshot={"definition": series["definition"]})
    reply, narrow, _ = same_answer(h, monkeypatch, address(draft["id"], end=end), [neighbour.shift_id])
    assert reply["rota_eligibility"]["sessions"] == 2
    assert first in eligible(reply)
    absent = [row["occurrence_on"] for row in own_sessions(narrow.data) if row.get("usual_assignee_unavailability")]
    assert absent == ["2026-10-12"]


def test_every_page_answers_as_the_complete_snapshot_does(h, monkeypatch):
    workspace, first, _ = rota_eligibility_fixture(h)
    with transaction(h.app.state.engine, write=True) as db:
        rank = db.scalar(select(m.Category.id).where(m.Category.name == "Only this rota's rank"))
        added = [m.Person(organisation_id=h.seed["organisation_id"], display_name=f"Synthetic page person {n}")
                 for n in range(4)]
        db.add_all(added)
        db.flush()
        db.add_all(m.Membership(department_id=h.seed["department_id"], person_id=person.id,
                                category_id=rank if n % 2 else h.seed["category"], starts_on=SINCE)
                   for n, person in enumerate(added))
        db.flush()
        added_ids = [person.id for person in added]
        # The rota's session asks for a clinic too.
        db.add_all(m.Eligibility(department_id=h.seed["department_id"], person_id=pid, service_id=h.seed["services"][0],
                                 starts_on=SINCE) for pid in added_ids)
    neighbour = published_rota(h, second_department(h), h.seed["type"], people=[first, *added_ids])
    whole, _, _ = same_answer(h, monkeypatch, address(workspace["id"], "&limit=200"), [neighbour.shift_id])
    assert eligible(whole) == {first, added_ids[1], added_ids[3]}
    people, offset, pages = [], 0, 0
    while True:
        page, _, _ = same_answer(h, monkeypatch, address(workspace["id"], f"&limit=3&offset={offset}"),
                                 [neighbour.shift_id])
        assert page["total"] == whole["total"] and page["rota_eligibility"] == whole["rota_eligibility"]
        people += page["people"]
        offset, pages = offset + len(page["people"]), pages + 1
        if not page["has_more"]:
            break
        assert len(page["people"]) == 3
    assert pages >= 3 and people == whole["people"]
    assert list(whole["names"]["categories"]) == sorted(whole["names"]["categories"])


def test_names_map_order_stays_byte_identical_across_membership_plan_changes(h, monkeypatch):
    """A mid-read ANALYZE or scan-plan change on memberships must not reorder names.categories."""
    workspace, first, _ = rota_eligibility_fixture(h)
    with transaction(h.app.state.engine, write=True) as db:
        rank = db.scalar(select(m.Category.id).where(m.Category.name == "Only this rota's rank"))
        fixed = (
            "d0000000-0000-4000-8000-000000000000",
            "c91587b2-25b9-41f5-afd4-312ed6228e93",
            "c1cfc1ca-9d11-45aa-8e11-c4714de77aa2",
            "f9052840-6030-4f6b-8f79-f171dcc31baa",
        )
        added = [m.Person(id=ident, organisation_id=h.seed["organisation_id"], display_name=f"Synthetic page person {n}")
                 for n, ident in enumerate(fixed)]
        db.add_all(added)
        db.flush()
        db.add_all(m.Membership(department_id=h.seed["department_id"], person_id=person.id,
                                category_id=rank if n % 2 else h.seed["category"], starts_on=SINCE)
                   for n, person in enumerate(added))
        db.flush()
        added_ids = [person.id for person in added]
        db.add_all(m.Eligibility(department_id=h.seed["department_id"], person_id=pid, service_id=h.seed["services"][0],
                                 starts_on=SINCE) for pid in added_ids)
    published_rota(h, second_department(h), h.seed["type"], people=[first, *added_ids])
    path = address(workspace["id"], "&limit=3&offset=3")
    body, _ = read(h, monkeypatch, path)
    if h.app.state.engine.dialect.name == "postgresql":
        from sqlalchemy import text
        with h.app.state.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as db:
            db.execute(text("ANALYZE memberships"))
    complete_body, _ = read(h, monkeypatch, path, **COMPLETE)
    assert body == complete_body
    categories = json.loads(body)["names"]["categories"]
    assert len(categories) == 2 and list(categories) == sorted(categories)


def test_other_departments_and_organisations_stay_out_of_reach(h, monkeypatch):
    workspace, first, _ = rota_eligibility_fixture(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    foreign = published_rota(h, other["department_id"], other["type"], people=[other["people"][0]],
                             author=other["identities"]["b_coordinator"], location_id=other["location"])
    sibling = published_rota(h, second_department(h), h.seed["type"], people=[first])
    # Even the complete snapshot holds the sibling department's session only, never the other organisation's.
    reply, _, _ = same_answer(h, monkeypatch, address(workspace["id"]), [sibling.shift_id])
    assert eligible(reply) == {first}
    assert not {person["id"] for person in reply["people"]} & set(other["people"])
    monkeypatch.setattr(timeline, "domain_snapshot", lambda *_, **__: pytest.fail("a rota out of reach was read"))
    for rota in (sibling, foreign):
        refused = h.get("coordinator", address(rota.id), 404)
        assert refused["error"]["code"] == "NOT_FOUND"

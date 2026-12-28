"""Database ownership of published rotas: organisation context and row policies.

The PostgreSQL checks run under the production-shaped application and worker roles of a disposable database.
"""
from contextlib import closing, contextmanager
import json
from datetime import date, datetime, timedelta
import re
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.auth import PASSWORDS
from apps.api.db import OrganisationContextError, bind_organisation, make_engine, retry_write, transaction
from apps.api.errors import Problem
from apps.api.settings import Settings
from packages.contracts.schemas import CATALOGUE_SCHEMAS
from scripts import restore_drill
from scripts.group_rules import actor_for, baseline_refusals
from scripts.manage import rebuild_fairness
from scripts.system_command import apply, maintenance_identity
from . import once_a_minute
from .conftest import TEST_PASSWORD
from .test_agent_transport import call, install_grant
from .test_organisation_isolation import OTHER, second_organisation
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)

KEYS = {"workspaces": "id", "publications": "id", "shifts": "id", "assignments": "id",
        "publication_people": "publication_id", "shift_services": "shift_id"}
START, END = "2026-10-05T08:00:00+00:00", "2026-10-05T12:00:00+00:00"


def test_bind_organisation_accepts_one_stored_id_and_refuses_anything_else(h):
    organisation_id = h.seed["organisation_id"]
    with transaction(h.app.state.engine) as db:
        for value in (None, "", "organisation", organisation_id.upper(), "{" + organisation_id + "}", 7):
            with pytest.raises(OrganisationContextError):
                bind_organisation(db, value)
        bind_organisation(db, organisation_id)
        bind_organisation(db, organisation_id)
        with pytest.raises(OrganisationContextError):
            bind_organisation(db, str(uuid.uuid4()))
        # SQLite, the single-organisation local analogue, keeps reading without row security.
        assert db.get(m.Organisation, organisation_id) is not None


def _rota(h, prefix, service, location, typ, people, name):
    """A published rota with one shift for the staff member, and a draft holding the same duty."""
    def draft(label):
        w = h.command(prefix + "coordinator", "workspace.create", {"name": name + label, "starts_on": "2026-10-04",
                                                                    "ends_on": "2026-10-11"})["workspace"]
        return h.command(prefix + "coordinator", "shift.create", {
            "workspace_id": w["id"], "assignment_type_id": typ, "location_id": location, "service_ids": [service],
            "start": START, "end": END, "attributes": {},
            "participants": [{"person_id": people[0], "start": START, "end": END}],
            "override_reason": "Synthetic assignment"}, revision=w["revision"])["workspace"]
    published = draft(" published")
    for action, role in (("submit", "coordinator"), ("approve", "approver"), ("publish", "coordinator")):
        reply = h.command(prefix + role, "workspace." + action, {"reason": "Synthetic ownership review"},
                          published["id"], published["revision"])
        published = reply["workspace"]
    return {"published": published["id"], "publication": reply["publication_id"], "draft": draft(" draft")["id"],
            "people": people, "feed": h.command(prefix + "staff", "calendar_feed.create", {})["path"]}


def _rows(db, organisation):
    """Each slice table's row keys for the organisation's rotas, read by the owner before row security."""
    workspaces = [organisation["published"], organisation["draft"]]
    shifts = list(db.scalars(text("SELECT id FROM shifts WHERE workspace_id = ANY(:ids)"), {"ids": workspaces}))
    return {"workspaces": workspaces, "publications": [organisation["publication"]], "shifts": shifts,
            "assignments": list(db.scalars(text("SELECT id FROM assignments WHERE shift_id = ANY(:ids)"), {"ids": shifts})),
            "publication_people": [organisation["publication"]], "shift_services": shifts,
            "published_shift": db.scalar(text("SELECT id FROM shifts WHERE workspace_id = :id"), {"id": organisation["published"]}),
            "draft_shift": db.scalar(text("SELECT id FROM shifts WHERE workspace_id = :id"), {"id": organisation["draft"]})}


@pytest.fixture
def owned(pg, runtime):  # noqa: F811
    owner = runtime.owner = pg.app.state.engine
    with transaction(owner, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    runtime.seed["identities"].update(other["identities"])
    category = runtime.configure("categories", {"name": "Second organisation staff", "description": "Synthetic",
                                                "starts_on": "2020-01-01"}, role=OTHER + "admin")["record"]
    with transaction(owner, write=True) as db:
        for person in other["people"]:  # Eligible to publish, as the seeded organisation's people are.
            db.add(m.Membership(person_id=person, category_id=category["id"], department_id=other["department_id"],
                                starts_on=date(2020, 1, 1)))
            db.add(m.Eligibility(person_id=person, service_id=other["service"], department_id=other["department_id"],
                                 starts_on=date(2020, 1, 1)))
    seed = runtime.seed
    first = _rota(runtime, "", seed["services"][0], seed["locations"][0], seed["type"], seed["people"],
                  "First organisation")
    second = _rota(runtime, OTHER, other["service"], other["location"], other["type"], other["people"],
                   "Second organisation")
    first["id"], second["id"] = seed["organisation_id"], other["organisation_id"]
    # A draft of another department in the first organisation, for the publication's department match.
    first["sibling"] = runtime.command("coordinator", "workspace.create", {
        "name": "Sibling department draft", "starts_on": "2026-10-04", "ends_on": "2026-10-11"})["workspace"]["id"]
    with transaction(owner, write=True) as db:
        sibling = m.Department(organisation_id=first["id"], name="Sibling clinical department")
        db.add(sibling)
        db.flush()
        db.get(m.Workspace, first["sibling"]).department_id = sibling.id
    with owner.begin() as db:
        first.update(_rows(db, first))
        second.update(_rows(db, second))
    assert all(first[table] and second[table] for table in KEYS)
    return runtime, first, second


def visible(db, organisation):
    return {table: db.scalar(text(f"SELECT count(*) FROM {table} WHERE {key} = ANY(:ids)"),
                             {"ids": organisation[table]}) for table, key in KEYS.items()}


def denied(db, statement, values=None):
    """A write row security refuses outright: a new row outside the context's organisation."""
    with pytest.raises(DBAPIError) as error, db.begin_nested():
        db.execute(text(statement), values or {})
    assert error.value.orig.sqlstate == "42501", error.value


def changed(db, statement, values):
    """Rows an update or delete reached: row security hides other organisations' rows rather than refusing."""
    savepoint = db.begin_nested()
    try:
        return db.execute(text(statement), values).rowcount
    finally:
        savepoint.rollback()


def matrix(engine, first, second):
    """Reads and writes against the first organisation's rows with no, the wrong and the right context."""
    outcomes = {}
    for label, context in (("none", None), ("wrong", second["id"]), ("right", first["id"])):
        with transaction(engine) as db:
            if context:
                bind_organisation(db, context)
            seen = visible(db, first)
            assignment = dict(person=first["people"][1], shift=first["draft_shift"], now=START)
            insert = ("INSERT INTO assignments (id, revision, created_at, shift_id, person_id, start, \"end\", "
                      "participation, overtime, fixed, team_lead, segments) VALUES (:id, 1, :now, :shift, :person, "
                      ":start, :end, 'staff', false, false, false, '[]')")
            values = {**assignment, "id": str(uuid.uuid4()), "start": START, "end": END}
            if label == "right":
                changed(db, insert, values)
                inserted = True
            else:
                denied(db, insert, values)
                inserted = False
            outcomes[label] = {
                "read": seen,
                "insert": inserted,
                "update_workspace": changed(db, "UPDATE workspaces SET name = name WHERE id = :id", {"id": first["draft"]}),
                "update_publication": changed(db, "UPDATE publications SET current = current WHERE id = :id",
                                              {"id": first["publication"]}),
                "update_shift": changed(db, "UPDATE shifts SET locked = locked WHERE id = :id", {"id": first["draft_shift"]}),
                "delete_assignment": changed(db, "DELETE FROM assignments WHERE shift_id = :id", {"id": first["draft_shift"]}),
            }
    return outcomes


def denies_no_and_wrong_organisation_and_allows_the_right_one(engine, first, second):
    with engine.connect() as db:
        assert not db.scalar(text("SELECT rolbypassrls OR rolsuper FROM pg_roles WHERE rolname = current_user"))
    outcomes = matrix(engine, first, second)
    nothing = dict.fromkeys(KEYS, 0)
    # One person is on each publication, so its publication_people key list also counts its rows.
    everything = {table: len(set(first[table])) for table in KEYS}
    writes = ("update_workspace", "update_publication", "update_shift", "delete_assignment")
    for label in ("none", "wrong"):
        assert outcomes[label]["read"] == nothing, label
        assert outcomes[label]["insert"] is False
        assert [outcomes[label][write] for write in writes] == [0] * len(writes), label
    assert outcomes["right"]["read"] == everything
    assert outcomes["right"]["insert"] is True
    assert [outcomes["right"][write] for write in writes] == [1] * len(writes)
    # Symmetric: the second organisation's context reaches its own rows only.
    with transaction(engine) as db:
        bind_organisation(db, second["id"])
        assert visible(db, first) == nothing
        assert visible(db, second)["publications"] == 1


def services_of_a_published_duty_stay_as_they_are(engine, first, second):
    """The guard finds the rota through the shift, so a transaction that cannot see the shift must not reach its services."""
    for statement in ("DELETE FROM shift_services WHERE shift_id = :id",
                      "UPDATE shift_services SET service_id = service_id WHERE shift_id = :id"):
        for context in (None, second["id"]):
            with transaction(engine) as db:
                if context:
                    bind_organisation(db, context)
                assert changed(db, statement, {"id": first["published_shift"]}) == 0
        with transaction(engine) as db:
            bind_organisation(db, first["id"])
            with pytest.raises(DBAPIError, match="published duties are immutable"), db.begin_nested():
                db.execute(text(statement), {"id": first["published_shift"]})


def child_rows_cannot_point_at_another_organisations_parent(h, first, second):
    with transaction(h.app.state.engine) as db:
        bind_organisation(db, first["id"])
        # A person of the other organisation on this organisation's duty.
        denied(db, "INSERT INTO assignments (id, revision, created_at, shift_id, person_id, start, \"end\", participation, "
                   "overtime, fixed, team_lead, segments) VALUES (:id, 1, :start, :shift, :person, :start, :end, 'staff', "
                   "false, false, false, '[]')",
               {"id": str(uuid.uuid4()), "shift": first["draft_shift"], "person": second["people"][1],
                "start": START, "end": END})
        # A duty in the other organisation's rota, and a person of the other organisation on a publication.
        denied(db, "INSERT INTO shifts (id, revision, created_at, workspace_id, assignment_type_id, type_revision, "
                   "type_snapshot, location_id, start, \"end\", cancelled, locked, attributes, series_modified, "
                   "template_skipped) SELECT :id, 1, created_at, :workspace, assignment_type_id, type_revision, type_snapshot, "
                   "location_id, start, \"end\", false, false, '{}', false, '[]' FROM shifts WHERE id = :shift",
               {"id": str(uuid.uuid4()), "workspace": second["draft"], "shift": first["draft_shift"]})
        denied(db, "INSERT INTO publication_people (publication_id, person_id) VALUES (:publication, :person)",
               {"publication": first["publication"], "person": second["people"][1]})
        # A supervisor of the other organisation on this organisation's duty.
        denied(db, "INSERT INTO assignments (id, revision, created_at, shift_id, person_id, supervisor_person_id, start, "
                   "\"end\", participation, overtime, fixed, team_lead, segments) VALUES (:id, 1, :start, :shift, :person, "
                   ":supervisor, :start, :end, 'staff', false, false, false, '[]')",
               {"id": str(uuid.uuid4()), "shift": first["draft_shift"], "person": first["people"][1],
                "supervisor": second["people"][1], "start": START, "end": END})
        # A draft replacing the other organisation's publication.
        denied(db, "UPDATE workspaces SET replaces_publication_id = :publication WHERE id = :id",
               {"publication": second["publication"], "id": first["draft"]})
        # A publication naming a workspace of another department, in this organisation or the other one.
        for workspace in (first["sibling"], second["draft"]):
            denied(db, "INSERT INTO publications (id, revision, created_at, department_id, workspace_id, sequence, "
                       "starts_on, ends_on, current, supersedes_id, calendar_lineage, published_by, snapshot, validation, "
                       "fingerprint, effective_until) SELECT :id, revision, created_at, department_id, :workspace, "
                       "sequence + 1000, starts_on, ends_on, false, supersedes_id, calendar_lineage, published_by, "
                       "snapshot, validation, fingerprint, effective_until FROM publications WHERE id = :source",
                   {"id": str(uuid.uuid4()), "workspace": workspace, "source": first["publication"]})


def pooled_connections_never_carry_an_organisation_into_the_next_transaction(h, first, second):
    url = h.settings.database_url
    settings = Settings(environment="test", database_url=url, db_pool_size=1, db_max_overflow=0)
    engine = make_engine(url, settings=settings)

    def state(db):
        return (db.scalar(text("SELECT pg_backend_pid()")),
                db.scalar(text("SELECT current_setting('rota.organisation_id', true)")),
                visible(db, first)["publications"])
    try:
        with transaction(engine) as db:
            bind_organisation(db, first["id"])
            pid, setting, seen = state(db)
            assert (setting, seen) == (first["id"], 1)
            db.commit()  # The session's next transaction is bound again; the pooled connection is not.
            assert state(db)[1:] == (first["id"], 1)
        with transaction(engine) as db:
            assert state(db) == (pid, "", 0)
        with pytest.raises(LookupError), transaction(engine) as db:
            bind_organisation(db, first["id"])
            assert state(db)[1:] == (first["id"], 1)
            raise LookupError("roll back")
        with transaction(engine) as db:
            assert state(db) == (pid, "", 0)
        # A write unit of work commits under its context and leaves none behind.
        assert retry_write(engine, lambda db: (bind_organisation(db, first["id"]), state(db))[1])[1:] == (first["id"], 1)
        with transaction(engine) as db:
            assert state(db) == (pid, "", 0)
            bind_organisation(db, second["id"])
            assert state(db) == (pid, second["id"], 0)
        # A savepoint neither clears an outer context when it rolls back nor holds a first one it could lose.
        with transaction(engine) as db:
            bind_organisation(db, first["id"])
            savepoint = db.begin_nested()
            bind_organisation(db, first["id"])
            savepoint.rollback()
            assert state(db) == (pid, first["id"], 1)
        with transaction(engine) as db, db.begin_nested():
            with pytest.raises(OrganisationContextError):
                bind_organisation(db, first["id"])
            assert "rota_organisation_id" not in db.info and state(db) == (pid, "", 0)
        # A context left on the session by anything else fails closed instead of being trusted or overwritten,
        # and the refused unit of work stays unbound.
        with closing(engine.raw_connection()) as raw:
            with raw.cursor() as cursor:
                cursor.execute("SELECT set_config('rota.organisation_id', %s, false)", (second["id"],))
            raw.commit()
        with transaction(engine) as db:
            with pytest.raises(OrganisationContextError):
                bind_organisation(db, first["id"])
            assert "rota_organisation_id" not in db.info
    finally:
        engine.dispose()


def calendar_feed_reads_its_own_organisations_published_rota(h, first, second):
    feed = TestClient(h.app, base_url=h.settings.public_origin)
    bodies = {}
    for organisation in (first, second):
        response = feed.get(organisation["feed"])
        assert response.status_code == 200, response.text
        bodies[organisation["id"]] = response.text
    for mine, theirs in ((first, second), (second, first)):
        body = bodies[mine["id"]]
        assert body.count("BEGIN:VEVENT") == 1
        assert not any(value in body for value in (theirs["published"], theirs["publication"], *theirs["shifts"]))
    # The feed's committed transactions left nothing on the application's pooled connections.
    for _ in range(h.settings.db_pool_size + 1):
        with transaction(h.app.state.engine) as db:
            assert db.scalar(text("SELECT current_setting('rota.organisation_id', true)")) in (None, "")
            assert visible(db, first)["publications"] == 0


def agent_tool_reads_its_own_organisations_published_rota(h, first, second):
    """A tool read runs in its own transaction and must bind the grant holder's organisation as the screen does."""
    grant, audit = install_grant(h)
    dates = {"start": "2026-10-04", "end": "2026-10-11"}
    screen = h.client("staff").get("/api/calendar", params={**dates, "person_id": grant.actor.person_id})
    assert screen.status_code == 200, screen.text
    assert [event for event in screen.json()["events"] if event["kind"] == "duty"]
    result = call(h, "my_schedule", dates).json()["result"]
    assert "isError" not in result and result["structuredContent"] == screen.json()
    body = json.dumps(result)
    assert not any(value in body for value in (second["published"], second["publication"], *second["shifts"]))
    assert [row[1:3] for row in audit] == [("my_schedule", "OK")]


@contextmanager
def rota_reads_without_an_organisation(engine):
    """The statements that name a published rota table in a transaction that names no organisation. They find no row."""
    found, named = [], []

    def before(connection, _cursor, statement, _parameters, _context, _many):
        current = connection.get_transaction()
        if statement.startswith("SELECT set_config("):
            named.append(current)
        elif re.search(rf"\b({'|'.join(KEYS)})\b", statement) and not any(current is one for one in named):
            found.append(statement)
    once_a_minute.listen(engine, before)
    try:
        yield found
    finally:
        once_a_minute.remove(engine, before)


def worker_serves_each_organisation(h, first, second):
    """Each pass finds, claims and finishes the work of both organisations, and reads every rota under its own one."""
    from apps.worker.main import due_cover_checks, process_one, switched_off_jobs
    ids = {}
    for kind in ("validation", "generation"):
        for prefix, organisation in (("", first), (OTHER, second)):
            with h.app.state.engine.connect() as db:
                db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {"id": organisation["id"]})
                revision = db.scalar(text("SELECT revision FROM workspaces WHERE id = :id"), {"id": organisation["draft"]})
            reply = h.command(prefix + "coordinator", "job.create",
                              {"workspace_id": organisation["draft"], "kind": kind}, revision=revision)
            ids[kind, organisation["id"]] = reply["job"]["id"]
    with rota_reads_without_an_organisation(h.worker_engine) as unnamed:
        for _ in range(12):
            process_one(h.worker_engine, settings=h.settings)
    assert unnamed == []
    with transaction(h.worker_engine) as db:
        found = dict(db.execute(text("SELECT id, status || ' ' || COALESCE(error_code, '') FROM jobs WHERE id = ANY(:ids)"),
                                {"ids": list(ids.values())}).all())
        assert found == {job: "succeeded " for job in ids.values()}
        # The passes left without a job warmed the saved reads of both organisations.
        warmed = set(db.scalars(text("SELECT workspace_id FROM workspace_read_projections WHERE kind = 'warm'")))
        assert {first["draft"], second["draft"], first["published"], second["published"]} <= warmed
        assert db.scalar(text("SELECT current_setting('rota.organisation_id', true)")) in (None, "")

    # A cover check that is due is found in both, each with its own duty. Both rotas are taken as issued long before.
    with h.owner.begin() as db:
        db.execute(text("ALTER TABLE publications DISABLE TRIGGER USER"))
        db.execute(text("UPDATE publications SET created_at = :issued"), {"issued": "2026-09-01T00:00:00+00:00"})
        db.execute(text("ALTER TABLE publications ENABLE TRIGGER USER"))
    now = datetime.fromisoformat(START) - timedelta(minutes=30)
    due = due_cover_checks(h.worker_engine, now, 100)
    assert {organisation: {check["publication_id"] for check in checks} for organisation, checks in due.items()} == {
        first["id"]: {first["publication"]}, second["id"]: {second["publication"]}}

    # A benchmark waits while its department has score checks switched off, in each organisation.
    with h.owner.begin() as db:
        db.execute(text("UPDATE jobs SET status = 'queued' WHERE id = ANY(:ids)"), {"ids": list(ids.values())})
        db.execute(text("UPDATE departments SET score_check_enabled = false"))
        db.execute(text("UPDATE workspaces SET origin = 'auto' WHERE id = :id"), {"id": second["draft"]})
    assert set(switched_off_jobs(h.worker_engine)) == {ids[kind, second["id"]] for kind in ("validation", "generation")}


@pytest.mark.postgres
def test_every_table_of_a_published_rota_is_guarded_even_from_its_owner(pg):
    with transaction(pg.app.state.engine) as db:
        assert dict(db.execute(text("SELECT relname, relrowsecurity AND relforcerowsecurity FROM pg_class "
                                    "WHERE relnamespace = current_schema()::regnamespace AND relname = ANY(:tables)"),
                               {"tables": list(KEYS)}).all()) == dict.fromkeys(KEYS, True)


def test_host_commands_name_the_organisation_before_they_look_for_rotas(runtime):  # noqa: F811
    """Without the name they would find none, and the baseline mode would take a department in use for an empty one."""
    h = runtime
    draft = h.workspace()["id"]
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, draft) is None
        actor_for(db, h.seed["identities"]["coordinator"], h.seed["department_id"])
        assert db.get(m.Workspace, draft).id == draft
    with transaction(h.app.state.engine) as db:
        assert baseline_refusals(db)["rotas"] == 1


def test_maintenance_commands_and_the_fairness_rebuild_find_the_rotas_of_each_organisation(owned):
    h, first, second = owned
    engine = h.app.state.engine
    # A location cannot end before a published duty there: the check has to find that duty.
    location = next(row for row in h.get("admin", "/api/catalogues")["locations"] if row["id"] == h.seed["locations"][0])
    value = {key: location[key] for key in CATALOGUE_SCHEMAS["locations"].model_fields if key in location}
    update = {"kind": "catalogue.update", "target_id": location["id"], "expected_revision": location["revision"],
              "payload": {"catalogue": "locations", "value": {**value, "ends_on": "2026-10-01"},
                          "reason": "Synthetic end of use"}}
    with pytest.raises(Problem) as refused, transaction(engine, write=True) as db:
        apply(db, maintenance_identity(db, m, select), db.get(m.Department, h.seed["department_id"]), [update],
              "synthetic-maintenance", h.settings)
    assert refused.value.code == "CATALOGUE_DATES_EXCLUDE_USE"

    def ledger(db):
        return dict(db.execute(text("SELECT publication_id, count(*) FROM fairness_ledger GROUP BY publication_id")).all())
    with h.owner.begin() as db:
        written = ledger(db)
        assert set(written) == {first["publication"], second["publication"]}
        db.execute(text("DELETE FROM fairness_ledger"))
    one = rebuild_fairness(engine, h.seed["department_id"])
    assert one == {"publications": 1, "rows": written[first["publication"]]}
    assert rebuild_fairness(engine) == {"publications": 2, "rows": sum(written.values())}
    with h.owner.begin() as db:
        assert ledger(db) == written


def test_a_restore_drill_that_cannot_count_the_rotas_does_not_pass(pg, runtime, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setattr(restore_drill, "restore", lambda *_args, **_kwargs: {"sessions_revoked": True, "archive_sha256": "a" * 64})
    for harness, counted in ((pg, True), (runtime, False)):
        result = restore_drill.drill(tmp_path / "synthetic.dump", harness.settings.database_url)
        assert result["head_ok"] and result["tables_ok"]
        assert result["ok"] is result["counts_ok"] is counted
        assert (result["counts"]["publications"] is not None) is counted
        assert ("BYPASSRLS" in result.get("counts_note", "")) is not counted


def test_published_rotas_under_row_security_with_production_shaped_roles(owned):
    # One two-organisation setup serves every check; each check names what it proves.
    h, first, second = owned
    for engine in (h.app.state.engine, h.worker_engine):
        denies_no_and_wrong_organisation_and_allows_the_right_one(engine, first, second)
    services_of_a_published_duty_stay_as_they_are(h.app.state.engine, first, second)
    child_rows_cannot_point_at_another_organisations_parent(h, first, second)
    pooled_connections_never_carry_an_organisation_into_the_next_transaction(h, first, second)
    calendar_feed_reads_its_own_organisations_published_rota(h, first, second)
    agent_tool_reads_its_own_organisations_published_rota(h, first, second)
    worker_serves_each_organisation(h, first, second)

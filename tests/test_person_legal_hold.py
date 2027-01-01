"""Server-managed holds fence the shared leaver writer, even after bulk preview."""
from concurrent.futures import ThreadPoolExecutor, wait
from importlib import import_module
import json
from time import monotonic

import pytest
import sqlalchemy as sa
from alembic.migration import MigrationContext
from alembic.operations import Operations

from apps.api import models as m
from apps.api.db import transaction
from .test_bulk import preview
from .test_leavers import leaving_person, remove_details, stored_details


def test_migration_preserves_existing_and_new_people_without_a_hold():
    migration = import_module("migrations.versions.0215_person_legal_hold")
    engine = sa.create_engine("sqlite://")
    try:
        with engine.begin() as db:
            db.execute(sa.text("CREATE TABLE people (id TEXT PRIMARY KEY)"))
            db.execute(sa.text("INSERT INTO people VALUES ('existing')"))
            with Operations.context(MigrationContext.configure(db)):
                migration.upgrade()
            people = sa.Table("people", sa.MetaData(), autoload_with=db)
            db.execute(people.insert().values(id="new"))
            assert dict(db.execute(sa.select(people)).all()) == {"existing": False, "new": False}
    finally:
        engine.dispose()


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("hold, code, message", [
    (True, "LEGAL_HOLD", "A legal hold prevents removal of personal details"),
    (None, "LEGAL_HOLD_UNAVAILABLE", "Legal hold status is unknown"),
])
def test_held_or_unknown_leaver_cannot_be_scrubbed(h, bulk, hold, code, message):
    person = leaving_person(h, "staff")
    assert "legal_hold" not in person
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Person, person["id"])
        assert row.legal_hold is False
        row.legal_hold = hold
    remove_details(h, person, bulk=bulk, refused=(409, code, message))
    with transaction(h.app.state.engine, write=True) as db:
        assert not db.scalar(sa.select(m.AuditEvent.id).where(m.AuditEvent.action == "person.anonymise"))
        row = db.get(m.Person, person["id"])
        assert row.legal_hold is hold
        row.legal_hold = False
    remove_details(h, person, bulk=bulk)


def test_new_hold_blocks_an_already_previewed_bulk_removal_and_cannot_be_overridden(h):
    person = leaving_person(h)
    body = {"item_kind": "person.anonymise", "reason": "Synthetic removal",
            "items": [{"target_id": person["id"], "expected_revision": person["revision"]}]}
    checked = preview(h, "admin", body)
    assert checked["counts"]["problem"] == 0
    with transaction(h.app.state.engine, write=True) as db:
        org = db.get(m.Organisation, h.seed["organisation_id"])
        revision = org.input_revision
        db.get(m.Person, person["id"]).legal_hold = True
        db.flush()
        assert org.input_revision == revision
    before = stored_details(h, person["id"])
    refused = h.command("admin", "bulk.apply", body, expected_fingerprint=checked["source_fingerprint"], status=409)
    assert refused["error"]["code"] == "LEGAL_HOLD"
    h.command("admin", "person.anonymise", {"legal_hold": False, "reason": body["reason"]},
              person["id"], person["revision"], status=422)
    assert stored_details(h, person["id"]) == before


@pytest.mark.postgres
@pytest.mark.parametrize("bulk", [False, True])
def test_anonymisation_waits_for_a_concurrent_hold_and_reads_its_committed_value(pg, bulk):
    person = leaving_person(pg, "staff")
    before = stored_details(pg, person["id"])
    engine = pg.app.state.engine

    def remove():
        item = {"target_id": person["id"], "expected_revision": person["revision"]}
        reason = {"reason": "Synthetic decision"}
        if bulk:
            return pg.command("admin", "bulk.apply", {**reason, "item_kind": "person.anonymise", "items": [item]},
                              status=409)
        return pg.command("admin", "person.anonymise", reason, person["id"], person["revision"], status=409)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with engine.begin() as holder, engine.connect().execution_options(isolation_level="AUTOCOMMIT") as observer:
            holder.execute(sa.text("UPDATE people SET legal_hold = true WHERE id = :id"), {"id": person["id"]})
            backend = holder.scalar(sa.text("SELECT pg_backend_pid()"))
            removal = pool.submit(remove)
            deadline = monotonic() + 5
            while monotonic() < deadline and not wait([removal], timeout=0.02).done:
                if observer.scalar(sa.text("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE "
                                           "datname = current_database() AND :id = ANY(pg_blocking_pids(pid)))"),
                                   {"id": backend}):
                    break
            else:
                pytest.fail("The leaver writer did not wait for the hold transaction")
        assert removal.result(timeout=15)["error"]["code"] == "LEGAL_HOLD"
    assert stored_details(pg, person["id"]) == before


@pytest.mark.parametrize("dialect, literal", [("postgresql", "false"), ("sqlite", "0")])
def test_hold_ddl_uses_native_boolean_defaults(dialect, literal):
    from io import StringIO

    migration = import_module("migrations.versions.0215_person_legal_hold")
    output = StringIO()
    context = MigrationContext.configure(dialect_name=dialect, opts={"as_sql": True, "output_buffer": output})
    with Operations.context(context):
        migration.upgrade()
    assert f"legal_hold boolean default {literal}" in output.getvalue().lower()


def test_catalogue_and_command_cannot_set_or_expose_a_hold():
    from pydantic import ValidationError

    from apps.api.serialization import record
    from packages.contracts import schemas as s

    assert "legal_hold" not in record(m.Person(legal_hold=True))
    for schema, body in [(s.PersonInput, {"display_name": "Synthetic person"}), (s.Decision, {"reason": "Removal"})]:
        with pytest.raises(ValidationError) as refused:
            schema.model_validate({**body, "legal_hold": False})
        assert any(issue["loc"] == ("legal_hold",) and issue["type"] == "extra_forbidden"
                   for issue in refused.value.errors())


def test_bulk_people_never_select_hold_for_any_reader():
    from apps.api.auth import Actor
    from apps.api.services import bulk_selection as bulk

    for role in bulk.collection_readers("people"):
        actor = Actor("user", "dept", "org", "Reader", frozenset({role}), None, "session")
        private = bulk._private_columns(actor, "people")
        projected = {column.key for column in bulk._read_columns(None, m.Person, private, actor)}
        allowed = bulk._column_names("people", actor)
        assert "display_name" in projected & allowed
        assert "legal_hold" not in projected | allowed, role


@pytest.mark.parametrize("method, role", [("GET", "auditor"), ("POST", "admin")])
def test_bulk_people_hide_hold_values_and_reject_hold_queries(h, method, role):
    ids = h.seed["people"][:3]
    with transaction(h.app.state.engine, write=True) as db:
        for person_id, hold in zip(ids, (True, False, None), strict=True):
            db.get(m.Person, person_id).legal_hold = hold
    client = h.client(role)
    selection = {"collection": "people", "include_ids": ids}

    def read(**options):
        body = {"selection": selection, **options}
        if method == "GET":
            return client.get("/api/bulk/rows", params={"query": json.dumps(body)})
        return client.post("/api/bulk/rows", json=body)

    for response, key in [(read(), "rows"), (client.post("/api/bulk/resolve", json=selection), "sample")]:
        assert response.status_code == 200, response.text
        assert {row["id"] for row in response.json()[key]} == set(ids)
        assert "legal_hold" not in response.text
    filtered = {"collection": "people", "where": {"filters": {"id": ids}}}
    public = read(selection=filtered, columns=["display_name"], sort_by="id", sort_dir="desc")
    assert public.status_code == 200, public.text
    assert [row["id"] for row in public.json()["rows"]] == sorted(ids, reverse=True)
    assert all(row["display_name"] for row in public.json()["rows"])
    assert read(group="id").json()["groups"] == [{"value": key, "count": 1} for key in sorted(ids)]
    for options, code in [
        ({"columns": ["legal_hold"]}, "BULK_COLUMNS"),
        ({"selection": {"collection": "people", "where": {"filters": {"legal_hold": True}}}}, "INVALID_FILTER"),
        ({"selection": {"collection": "people", "where": {"conditions": {
            "conditions": [{"field": "legal_hold", "values": ["true"]}]}}}}, "SCHEMA_INVALID"),
        ({"sort_by": "legal_hold"}, "BULK_SORT"),
        ({"sort": [{"field": "legal_hold"}]}, "BULK_SORT"),
        ({"group": "legal_hold"}, "BULK_GROUP"),
    ]:
        refused = read(**options)
        assert refused.status_code == 422, refused.text
        assert refused.json()["error"]["code"] == code
        assert not {"rows", "groups", "count", "total", "token"}.intersection(refused.json())

"""Upgrade, period and published-person boundaries on SQLite and PostgreSQL."""
import os
import uuid
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from alembic import command
from sqlalchemy import MetaData, Table, create_engine, inspect, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, make_engine, transaction
from packages.domain.validation import check_contracts
from scripts.manage import alembic_config
from .migration_support import historical_seed
from .test_data_safety import session_limits_database
from .test_postgres_roles import runtime

FIRST, MID, LAST = date(2026, 1, 1), date(2026, 1, 15), date(2026, 2, 1)
START = datetime(2026, 1, 1, 8, tzinfo=UTC)
END = START + timedelta(hours=8)


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def period(seed, **changes):
    actor = seed["identities"]["admin"]
    return dict(id=m.uid(), name="Synthetic period", status="draft", revision=1, content_revision=1,
                department_id=seed["department_id"], starts_on=FIRST, ends_on=LAST, created_at=START,
                created_by=actor, last_edited_by=actor) | changes


def publication(workspace, **changes):
    return dict(id=m.uid(), workspace_id=workspace["id"], department_id=workspace["department_id"],
                sequence=1, starts_on=workspace["starts_on"], ends_on=workspace["ends_on"],
                published_by=workspace["created_by"], snapshot={}, fingerprint="0" * 64,
                validation={"contracts": check_contracts()}, current=True) | changes


def test_upgrade_preserves_draft_links_and_partly_replaced_publications(session_limits_database):
    config = alembic_config(session_limits_database)
    command.upgrade(config, "0197_accounting_calendars")
    engine = make_engine(session_limits_database)
    try:
        with engine.begin() as db:
            seed = historical_seed(db)
            old = Table("workspaces", MetaData(), autoload_with=db)
            early = period(seed, ends_on=MID)
            bridge = period(seed, created_at=END)
            latest = period(seed, starts_on=MID, created_at=END + timedelta(days=1), context_draft_id=early["id"])
            issued = period(seed, status="published", starts_on=LAST, ends_on=date(2026, 3, 1))
            split = date(2026, 2, 15)
            replacement = period(seed, status="published", starts_on=split, ends_on=issued["ends_on"])
            shadow = period(seed, starts_on=LAST, ends_on=split)
            submitted_overlap = period(seed, status="submitted", starts_on=MID, ends_on=LAST, created_at=START)
            approved_open = period(seed, status="approved", starts_on=date(2026, 3, 1), ends_on=date(2026, 4, 1))
            archived_draft = period(seed, starts_on=date(2026, 4, 1), ends_on=date(2026, 5, 1), archived_at=START)
            issued_pub = publication(issued, effective_until=split)
            replacement_pub = publication(replacement, sequence=2)
            submitted_amendment = period(seed, status="submitted", starts_on=LAST, ends_on=issued["ends_on"],
                                         base_publication_id=issued_pub["id"])
            approved_replacement = period(seed, status="approved", starts_on=date(2026, 2, 20), ends_on=date(2026, 3, 10),
                                          replaces_publication_id=replacement_pub["id"])
            seeded = (early, bridge, latest, issued, replacement, shadow, submitted_overlap,
                      approved_open, archived_draft, submitted_amendment, approved_replacement)
            for values in (early, bridge, latest, issued, replacement, shadow,
                           submitted_overlap, approved_open, archived_draft):
                db.execute(old.insert(), values)
            db.execute(m.Publication.__table__.insert(), issued_pub)
            db.execute(m.Publication.__table__.insert(), replacement_pub)
            for values in (submitted_amendment, approved_replacement):
                db.execute(old.insert(), values)
            before = db.execute(select(old).order_by(old.c.id)).all()
        command.upgrade(config, "0198_period_lanes")
        assert {c["name"] for c in inspect(engine).get_columns("published_assignments")} == set(
            m.PublishedAssignment.__table__.c.keys())
        with engine.begin() as db:
            assert db.execute(select(old).order_by(old.c.id)).all() == before
            demoted = {bridge["id"], shadow["id"], submitted_overlap["id"], archived_draft["id"],
                       submitted_amendment["id"], approved_replacement["id"]}
            assert dict(db.execute(select(m.Workspace.id, m.Workspace.lane)).all()) == {
                row["id"]: "what_if" if row["id"] in demoted else "primary" for row in seeded}
            # Returning upgraded submitted/approved amendments back to draft stays in what_if beside published rotas.
            for row in (submitted_amendment, approved_replacement):
                db.execute(update(m.Workspace).where(m.Workspace.id == row["id"]).values(status="draft"))
            assert db.scalar(select(m.Department.publish_order_policy)) == "strict_chronological"
            assert not db.scalar(select(m.Workspace.context_stale))
            assert db.scalar(select(m.Workspace.published_until).where(m.Workspace.id == issued["id"])) == split
            with pytest.raises(IntegrityError, match="invalid published end"), db.begin_nested():
                db.execute(update(m.Workspace).where(m.Workspace.id == issued["id"]).values(published_until=None))
            # Even when superseded (not subject to workspaces_period_overlap), published_until cannot be cleared.
            with pytest.raises(IntegrityError, match="invalid published end"), db.begin_nested():
                db.execute(update(m.Workspace).where(m.Workspace.id == issued["id"]).values(
                    status="superseded", published_until=None))
            assert db.scalar(text("SELECT count(*) FROM published_assignments")) == 0
    finally:
        engine.dispose()


def sibling(db, seed, *, foreign=False):
    org = seed["organisation_id"]
    if foreign:
        org = m.uid()
        db.execute(m.Organisation.__table__.insert(), dict(id=org, name="Synthetic organisation"))
    department = m.uid()
    db.execute(m.Department.__table__.insert(), dict(id=department, organisation_id=org, name="Synthetic unit"))
    return seed | dict(organisation_id=org, department_id=department)


def test_active_period_exclusion_and_reactivation(backend):
    seed = backend.seed
    with transaction(backend.app.state.engine, write=True) as db:
        insert = m.Workspace.__table__.insert()
        first = period(seed, ends_on=MID)
        db.execute(insert, first)
        db.execute(insert, period(seed, starts_on=MID, status="published"))
        submitted = period(seed, starts_on=LAST, ends_on=date(2026, 3, 1), status="submitted")
        approved = period(seed, starts_on=date(2026, 3, 1), ends_on=date(2026, 4, 1), status="approved")
        db.execute(insert, submitted)
        db.execute(insert, approved)
        db.execute(insert, period(sibling(db, seed)))
        db.execute(insert, period(sibling(db, seed, foreign=True)))
        for changes in ({}, dict(status="submitted"), dict(status="approved"),
                        dict(status="published"), dict(status="published", lane="what_if")):
            with pytest.raises(IntegrityError, match="workspaces_period_overlap"), db.begin_nested():
                db.execute(insert, period(seed, **changes))
        for active_row in (submitted, approved):
            for status in ("draft", "submitted", "approved"):
                with pytest.raises(IntegrityError, match="workspaces_period_overlap"), db.begin_nested():
                    db.execute(insert, period(seed, starts_on=active_row["starts_on"],
                                              ends_on=active_row["ends_on"], status=status))
        for changes, promote in ((dict(lane="what_if"), dict(lane="primary")),
                                 (dict(lane="what_if", status="submitted"), dict(lane="primary")),
                                 (dict(lane="what_if", status="approved"), dict(lane="primary")),
                                 (dict(lane="what_if"), dict(status="published")),
                                 (dict(archived_at=START), dict(archived_at=None))):
            row = period(seed, **changes)
            db.execute(insert, row)
            with pytest.raises(IntegrityError, match="workspaces_period_overlap"), db.begin_nested():
                db.execute(update(m.Workspace).where(m.Workspace.id == row["id"]).values(**promote))
        with pytest.raises(IntegrityError, match="ck_workspaces_lane"), db.begin_nested():
            db.execute(insert, period(seed, lane="other"))
        with pytest.raises(IntegrityError, match="ck_departments_publish_order_policy"), db.begin_nested():
            db.execute(update(m.Department).values(publish_order_policy="other"))
        db.execute(update(m.Department).values(publish_order_policy="allow_with_warning"))
        with pytest.raises(IntegrityError, match="invalid published end"), db.begin_nested():
            db.execute(update(m.Workspace).where(m.Workspace.id == first["id"]).values(published_until=FIRST))


def project(db, seed, **changes):
    workspace = period(seed, status="published")
    db.execute(m.Workspace.__table__.insert(), workspace)
    issued = publication(workspace)
    db.execute(m.Publication.__table__.insert(), issued)
    return dict(organisation_id=seed["organisation_id"], department_id=seed["department_id"],
                publication_id=issued["id"], workspace_id=workspace["id"], person_id=seed["people"][0],
                starts_at=START, ends_at=END) | changes


def save(db, values, **changes):
    row = m.PublishedAssignment(assignment_id=m.uid(), **(values | changes))
    db.add(row)
    db.flush()
    return row.id


def test_person_time_across_departments_and_tenant_keys(backend):
    seed = backend.seed
    with transaction(backend.app.state.engine, write=True) as db:
        first = project(db, seed)
        second = project(db, sibling(db, seed))
        foreign = sibling(db, seed, foreign=True)
        person = m.uid()
        db.execute(m.Person.__table__.insert(), dict(id=person, organisation_id=foreign["organisation_id"],
                                                     display_name="Synthetic member"))
        third = project(db, foreign, person_id=person)
        save(db, first)
        save(db, third)
        save(db, second, person_id=seed["people"][1])
        save(db, second, starts_at=END, ends_at=END + timedelta(hours=8))
        for start in (START, (END - timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=2)))):
            with pytest.raises(IntegrityError, match="published_assignments_overlap"), db.begin_nested():
                save(db, second, starts_at=start)
        for values, activate in ((dict(status="superseded"), dict(status="published")),
                                 (dict(blocks_person_time=False), dict(blocks_person_time=True))):
            key = save(db, second, **values)
            with pytest.raises(IntegrityError, match="published_assignments_overlap"), db.begin_nested():
                db.execute(update(m.PublishedAssignment).where(m.PublishedAssignment.id == key).values(**activate))
        for field in ("department_id", "publication_id", "workspace_id", "person_id", "organisation_id"):
            with pytest.raises(IntegrityError, match="foreign key|FOREIGN KEY"), db.begin_nested():
                save(db, first, blocks_person_time=False, **{field: third[field]})
        for values, check in ((dict(ends_at=START), "interval"), (dict(status="other"), "status")):
            with pytest.raises(IntegrityError, match="ck_published_assignments_" + check), db.begin_nested():
                save(db, first, blocks_person_time=False, **values)


@pytest.mark.postgres
@pytest.mark.parametrize("runtime", ["api", "worker"], indirect=True)
def test_projection_forces_tenant_security(pg, runtime):
    with transaction(pg.app.state.engine, write=True) as db:
        assert db.scalar(text("""SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
                                 WHERE oid = 'published_assignments'::regclass"""))
        values = project(db, pg.seed)
        foreign = sibling(db, pg.seed, foreign=True)
        person = m.uid()
        db.execute(m.Person.__table__.insert(), dict(id=person, organisation_id=foreign["organisation_id"],
                                                     display_name="Synthetic member"))
        hidden = project(db, foreign, person_id=person)
        save(db, hidden)
    ids = select(m.PublishedAssignment.id)
    with transaction(runtime.app.state.engine, write=True) as db:
        assert not db.scalars(ids).all()
        with pytest.raises(DBAPIError) as denied, db.begin_nested():
            save(db, values)
        assert denied.value.orig.sqlstate == "42501"
        bind_organisation(db, pg.seed["organisation_id"])
        own = save(db, values)
        assert db.scalars(ids).all() == [own]
        with pytest.raises(DBAPIError) as denied, db.begin_nested():
            save(db, hidden, blocks_person_time=False)
        assert denied.value.orig.sqlstate == "42501"


@pytest.mark.postgres
def test_upgrade_uses_preinstalled_btree_gist_outside_search_path():
    url = os.getenv("TEST_POSTGRES_URL", "")
    if (os.getenv("ROTA_ENV") == "production" or os.getenv("ROTA_ALLOW_DISPOSABLE_TEST_DB") != "yes"
            or not url.startswith("postgresql+psycopg://")):
        pytest.fail("PostgreSQL migration regression requires an authorised disposable database")
    schema = "rota_test_btreegist_" + uuid.uuid4().hex
    admin = create_engine(url, isolation_level="AUTOCOMMIT", hide_parameters=True)
    try:
        with admin.connect() as db:
            ext_schema = db.scalar(text("""
                SELECT n.nspname FROM pg_extension e
                JOIN pg_namespace n ON n.oid = e.extnamespace
                WHERE e.extname = 'btree_gist'
            """))
            if ext_schema is None:
                db.execute(text("CREATE EXTENSION IF NOT EXISTS btree_gist SCHEMA public"))
                ext_schema = "public"
            assert ext_schema != schema
            db.execute(text("CREATE SCHEMA " + schema))
        scoped_url = make_url(url).update_query_dict({"options": "-csearch_path=" + schema}).render_as_string(
            hide_password=False)
        command.upgrade(alembic_config(scoped_url), "0198_period_lanes")
        engine = make_engine(scoped_url)
        try:
            with engine.connect() as db:
                assert db.scalar(text("SELECT current_setting('search_path')")) == schema
                constraints = set(db.scalars(text("""
                    SELECT c.conname FROM pg_constraint c
                    JOIN pg_namespace n ON n.oid = c.connamespace
                    WHERE n.nspname = :schema AND c.conname IN (
                        'workspaces_period_overlap', 'published_assignments_overlap')
                """), {"schema": schema}))
                assert constraints == {"workspaces_period_overlap", "published_assignments_overlap"}
                configs = dict(db.execute(text("""
                    SELECT p.proname, p.proconfig FROM pg_proc p
                    JOIN pg_namespace n ON n.oid = p.pronamespace
                    WHERE n.nspname = :schema AND p.proname IN ('rota_period_end', 'rota_check_period_end')
                """), {"schema": schema}).all())
                assert configs == {
                    "rota_period_end": ["search_path=pg_catalog, pg_temp"],
                    "rota_check_period_end": ["search_path=pg_catalog, pg_temp"],
                }
        finally:
            engine.dispose()
    finally:
        with admin.connect() as db:
            db.execute(text("DROP SCHEMA IF EXISTS " + schema + " CASCADE"))
        admin.dispose()

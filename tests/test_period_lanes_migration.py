"""Upgrade, period and published-person boundaries on SQLite and PostgreSQL."""
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from alembic import command
from sqlalchemy import MetaData, Table, inspect, select, text, update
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
            for values in (early, bridge, latest, issued, replacement, shadow):
                db.execute(old.insert(), values)
            db.execute(m.Publication.__table__.insert(), publication(issued, effective_until=split))
            db.execute(m.Publication.__table__.insert(), publication(replacement, sequence=2))
            before = db.execute(select(old).order_by(old.c.id)).all()
        command.upgrade(config, "0198_period_lanes")
        assert {c["name"] for c in inspect(engine).get_columns("published_assignments")} == set(
            m.PublishedAssignment.__table__.c.keys())
        with engine.begin() as db:
            assert db.execute(select(old).order_by(old.c.id)).all() == before
            assert dict(db.execute(select(m.Workspace.id, m.Workspace.lane)).all()) == {
                row["id"]: "what_if" if row in (bridge, shadow) else "primary"
                for row in (early, bridge, latest, issued, replacement, shadow)}
            assert db.scalar(select(m.Department.publish_order_policy)) == "strict_chronological"
            assert not db.scalar(select(m.Workspace.context_stale))
            assert db.scalar(select(m.Workspace.published_until).where(m.Workspace.id == issued["id"])) == split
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
        db.execute(insert, period(sibling(db, seed)))
        db.execute(insert, period(sibling(db, seed, foreign=True)))
        for changes in ({}, dict(status="published"), dict(status="published", lane="what_if")):
            with pytest.raises(IntegrityError, match="workspaces_period_overlap"), db.begin_nested():
                db.execute(insert, period(seed, **changes))
        for changes, promote in ((dict(lane="what_if"), dict(lane="primary")),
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

"""Upgrade, calendar boundaries and tenant isolation on both supported databases."""
from datetime import date

import pytest
from alembic import command
from sqlalchemy import delete, inspect, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, make_engine, transaction
from scripts.manage import alembic_config
from .migration_support import historical_seed
from .test_data_safety import session_limits_database
from .test_postgres_roles import runtime

START = date(2026, 1, 1)
BOUNDARY = date(2026, 2, 1)
LATER = date(2026, 3, 1)


def calendar(seed, **changes):
    actor = seed["identities"]["admin"]
    values = dict(organisation_id=seed["organisation_id"], slug="payroll_monthly", label="Synthetic calendar",
                  kind="calendar_month", timezone="UTC", week_start=0, planning_cadence="calendar_month",
                  effective_from=START, created_by=actor, updated_by=actor)
    return m.AccountingCalendar(**(values | changes))


@pytest.fixture(params=["h", pytest.param("pg", marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def test_upgrade_keeps_existing_departments_and_creates_empty_calendar_table(session_limits_database):
    config = alembic_config(session_limits_database)
    command.upgrade(config, "0196_capacity_slot_closures")
    engine = make_engine(session_limits_database)
    try:
        with engine.begin() as db:
            seed = historical_seed(db)
            before = db.execute(text("SELECT * FROM departments")).all()
        assert not inspect(engine).has_table("accounting_calendars")
        command.upgrade(config, "0197_accounting_calendars")
        schema = inspect(engine)
        assert {c["name"] for c in schema.get_columns("accounting_calendars")} == set(m.AccountingCalendar.__table__.c.keys())
        assert ["organisation_id", "department_id", "slug", "effective_from"] in [
            i["column_names"] for i in schema.get_indexes("accounting_calendars")]
        assert ["organisation_id", "id"] in [
            u["column_names"] for u in schema.get_unique_constraints("accounting_calendars")]
        with engine.begin() as db:
            assert db.execute(text("SELECT * FROM departments")).all() == before
            assert db.scalar(text("SELECT count(*) FROM accounting_calendars")) == 0
            db.execute(text("""
                INSERT INTO accounting_calendars
                    (id, organisation_id, slug, label, kind, timezone, week_start, planning_cadence,
                     effective_from, created_at, created_by, updated_at, updated_by)
                VALUES (:id, :org, 'weekly', 'Synthetic weekly', 'weekly', 'UTC', 6, 'weekly',
                        :start, CURRENT_TIMESTAMP, :actor, CURRENT_TIMESTAMP, :actor)
            """), dict(id=m.uid(), org=seed["organisation_id"], actor=seed["identities"]["admin"], start=START.isoformat()))
            assert db.scalar(text("SELECT revision FROM accounting_calendars")) == 1
    finally:
        engine.dispose()


def test_calendar_checks_reject_invalid_values(backend):
    with pytest.raises(ValueError, match="Unknown IANA timezone"):
        calendar(backend.seed, timezone="Unknown/Synthetic")
    with transaction(backend.app.state.engine, write=True) as db:
        for values, check in (
            (dict(kind="annual"), "kind"),
            (dict(week_start=-1), "week_start"),
            (dict(week_start=7), "week_start"),
            (dict(planning_cadence="annual"), "cadence"),
            (dict(slug="  "), "slug"),
            (dict(kind="fixed_cycle", anchor_on=START), "cycle"),
            (dict(kind="fixed_cycle", cycle_days=0, anchor_on=START), "cycle"),
            (dict(kind="fixed_cycle", cycle_days=-1, anchor_on=START), "cycle"),
            (dict(kind="fixed_cycle", cycle_days=28), "cycle"),
            (dict(effective_to=START), "interval"),
            (dict(effective_from=LATER, effective_to=START), "interval"),
            (dict(revision=0), "revision"),
        ):
            with pytest.raises(IntegrityError, match="ck_accounting_calendars_" + check), db.begin_nested():
                db.add(calendar(backend.seed, **values))
                db.flush()


def test_half_open_ranges_allow_adjacent_versions_and_independent_overrides(backend):
    seed = backend.seed
    dept = seed["department_id"]
    with transaction(backend.app.state.engine, write=True) as db:
        first = calendar(seed, effective_to=BOUNDARY)
        current = calendar(seed, effective_from=BOUNDARY)
        db.add_all([first, current])
        db.flush()
        override = calendar(seed, department_id=dept, payroll_calendar_id=current.id, kind="fixed_cycle",
                            planning_cadence="28d_block", anchor_on=START, cycle_days=28)
        db.add_all([override, calendar(seed, slug="weekly", kind="weekly", planning_cadence="custom")])
        db.flush()
        for changes in (dict(effective_from=LATER), dict(effective_to=LATER), dict(department_id=dept)):
            with pytest.raises(IntegrityError, match="overlapping accounting calendars"), db.begin_nested():
                db.add(calendar(seed, **changes))
                db.flush()
        for row, changes in ((first, dict(effective_to=LATER)), (current, dict(effective_from=START)),
                             (override, dict(department_id=None))):
            with pytest.raises(IntegrityError, match="overlapping accounting calendars"), db.begin_nested():
                db.execute(update(m.AccountingCalendar).where(m.AccountingCalendar.id == row.id).values(**changes))
        current.effective_to = LATER
        db.flush()
        override_id = override.id
        current_id = current.id
    with transaction(backend.app.state.engine) as db:
        saved = db.get(m.AccountingCalendar, override_id)
        assert (saved.anchor_on, saved.cycle_days, saved.payroll_calendar_id) == (START, 28, current_id)
        assert saved.created_at and saved.updated_at and saved.revision == 1
        assert db.get(m.AccountingCalendar, current_id).effective_to == LATER


def test_foreign_department_and_payroll_calendar_rejected_even_for_owner(backend):
    seed = backend.seed
    with transaction(backend.app.state.engine, write=True) as db:
        other = m.Organisation(name="Synthetic second organisation")
        payroll = calendar(seed)
        db.add_all([other, payroll])
        db.flush()
        db.add(calendar(seed, organisation_id=other.id))
        db.flush()
        for link in (dict(department_id=seed["department_id"]), dict(payroll_calendar_id=payroll.id)):
            with pytest.raises(IntegrityError, match="foreign key|FOREIGN KEY"), db.begin_nested():
                db.add(calendar(seed, organisation_id=other.id, slug="other", **link))
                db.flush()


@pytest.mark.postgres
@pytest.mark.parametrize("runtime", ["api", "worker"], indirect=True)
def test_forced_row_security_requires_matching_organisation(pg, runtime):
    seed = pg.seed
    with transaction(pg.app.state.engine, write=True) as db:
        assert db.scalar(text("""SELECT relrowsecurity AND relforcerowsecurity FROM pg_class
                                 WHERE oid = 'accounting_calendars'::regclass"""))
        other = m.Organisation(name="Synthetic second organisation")
        db.add(other)
        db.flush()
        foreign = calendar(seed, organisation_id=other.id)
        db.add(foreign)
        db.flush()
    engine = runtime.app.state.engine
    ids = select(m.AccountingCalendar.id)
    with transaction(engine, write=True) as db:
        assert db.scalars(ids).all() == []
        with pytest.raises(DBAPIError) as denied, db.begin_nested():
            db.add(calendar(seed))
            db.flush()
        assert denied.value.orig.sqlstate == "42501"
        bind_organisation(db, seed["organisation_id"])
        own = calendar(seed)
        override = calendar(seed, department_id=seed["department_id"])
        db.add_all([own, override])
        db.flush()
        assert set(db.scalars(ids)) == {own.id, override.id}
        assert db.execute(update(m.AccountingCalendar).where(
            m.AccountingCalendar.id == foreign.id).values(label="Forbidden")).rowcount == 0
        assert db.execute(delete(m.AccountingCalendar).where(m.AccountingCalendar.id == foreign.id)).rowcount == 0
        with pytest.raises(IntegrityError) as invalid_link, db.begin_nested():
            db.add(calendar(seed, slug="invalid_link", payroll_calendar_id=foreign.id))
            db.flush()
        assert invalid_link.value.orig.sqlstate == "23503"
        with pytest.raises(DBAPIError) as denied, db.begin_nested():
            db.add(calendar(seed, organisation_id=other.id, slug="foreign"))
            db.flush()
        assert denied.value.orig.sqlstate == "42501"
        with pytest.raises(DBAPIError) as denied, db.begin_nested():
            db.execute(update(m.AccountingCalendar).where(
                m.AccountingCalendar.id == own.id).values(organisation_id=other.id))
        assert denied.value.orig.sqlstate == "42501"
    with transaction(engine) as db:
        assert db.scalars(ids).all() == []
        bind_organisation(db, other.id)
        assert db.scalars(ids).all() == [foreign.id]
        assert db.get(m.AccountingCalendar, foreign.id).label == "Synthetic calendar"


@pytest.mark.postgres
def test_concurrent_calendar_writes_serialize_only_for_the_same_scope(pg):
    engine = pg.app.state.engine
    # Hold only the migration's range lock. An ORM flush also locks the organisation's
    # shared snapshot revision, which would mask whether the trigger scopes its lock.
    with engine.begin() as first:
        row = calendar(pg.seed)
        first.execute(m.AccountingCalendar.__table__.insert().values(
            {column.key: getattr(row, column.key) for column in m.AccountingCalendar.__table__.columns
             if getattr(row, column.key) is not None}))
        revision = select(m.Organisation.input_revision).where(m.Organisation.id == pg.seed["organisation_id"])
        before = first.scalar(revision)
        with transaction(engine, write=True, serialize=False) as second:
            second.execute(text("SET LOCAL lock_timeout = '100ms'"))
            second.add(calendar(pg.seed, department_id=pg.seed["department_id"]))
            second.flush()
            with pytest.raises(DBAPIError) as blocked, second.begin_nested():
                second.add(calendar(pg.seed, effective_from=BOUNDARY))
                second.flush()
            assert blocked.value.orig.sqlstate == "55P03"
        assert first.scalar(revision) == before + 1
    with pytest.raises(IntegrityError, match="overlapping accounting calendars"), transaction(engine, write=True) as db:
        db.add(calendar(pg.seed, effective_from=BOUNDARY))
        db.flush()
    snapshot = engine.execution_options(isolation_level="REPEATABLE READ")
    with pytest.raises(DBAPIError) as stale, transaction(snapshot, write=True) as db:
        db.add(calendar(pg.seed, slug="snapshot"))
        db.flush()
    assert stale.value.orig.sqlstate == "0A000"

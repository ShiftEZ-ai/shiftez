"""Configuration hierarchy, compliance floors and installation timezone defaults."""
import pytest
from datetime import date
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem
from apps.api.services.hierarchical_settings import platform_upsert, resolve, upsert
from apps.api.settings import new_department_timezone


def test_hierarchy_inherits_and_keeps_provenance(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            organisation_id, department_id = seed["organisation_id"], seed["department_id"]
            actor_id = seed["identities"]["admin"]
            platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                            setting_key="timezone", value="UTC", state="override")
            upsert(db, organisation_id=organisation_id, scope_type="organisation", scope_id=organisation_id,
                   setting_key="timezone", value="Etc/GMT-2", state="override", updated_by=actor_id)
            inherited = resolve(db, organisation_id, "timezone", department_id=department_id)
            assert inherited.value == "Etc/GMT-2"
            assert inherited.scope_type == "organisation"
            assert inherited.inherited_from == "system:system"

            changed = upsert(db, organisation_id=organisation_id, scope_type="department", scope_id=department_id,
                             setting_key="timezone", value="Etc/GMT+11", state="override",
                             updated_by=actor_id, reason="Department needs its local wall clock")
            effective = resolve(db, organisation_id, "timezone", department_id=department_id)
            assert effective.value == "Etc/GMT+11"
            assert effective.inherited_from == f"organisation:{organisation_id}"
            assert effective.overridden_at is not None
            assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == changed.id,
                                                        m.AuditEvent.action == "settings.override")) is not None
    finally:
        engine.dispose()


def test_locked_compliance_floor_cannot_be_overridden(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            org, dept = seed["organisation_id"], seed["department_id"]
            floor = m.OrganisationComplianceFloor(
                organisation_id=org, name="Minimum rest", kind="min_rest", status="active",
                definition={"severity": "mandatory", "rule": {"kind": "min_rest", "hours": 11}},
                starts_on=date(2026, 1, 1), proposed_by=seed["identities"]["admin"],
                approved_by=seed["identities"]["admin"],
            )
            db.add(floor)
            db.flush()
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="timezone", value="UTC", state="locked",
                   compliance_floor_id=floor.id, updated_by=seed["identities"]["admin"])
            upsert(db, organisation_id=org, scope_type="department", scope_id=dept,
                   setting_key="timezone", value="Etc/GMT-12", state="override")
            result = resolve(db, org, "timezone", department_id=dept)
            assert result.value == "UTC"
            assert result.state == "locked"
            assert result.locked_by == f"organisation:{org}"
    finally:
        engine.dispose()


def test_locked_provenance_fits_every_hierarchy_scope(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            org = seed["organisation_id"]
            floor = m.OrganisationComplianceFloor(
                organisation_id=org, name="Minimum rest", kind="min_rest", status="active",
                definition={"severity": "mandatory", "rule": {"kind": "min_rest", "hours": 11}},
                starts_on=date(2026, 1, 1), proposed_by=seed["identities"]["admin"],
                approved_by=seed["identities"]["admin"],
            )
            db.add(floor)
            db.flush()
            scopes = [
                ("system", None), ("organisation", org), ("location", seed["locations"][0]),
                ("department", seed["department_id"]), ("user", seed["identities"]["admin"]),
            ]
            for scope_type, scope_id in scopes:
                writer = platform_upsert if scope_type == "system" else upsert
                row = writer(db, organisation_id=None if scope_type == "system" else org,
                             scope_type=scope_type, scope_id=scope_id, setting_key="timezone",
                             value="UTC", state="locked", compliance_floor_id=None if scope_type == "system" else floor.id)
                assert row.locked_by == f"{scope_type}:{scope_id or 'system'}"
                assert len(row.locked_by) <= 120
    finally:
        engine.dispose()


def test_resolver_rejects_foreign_department(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine) as db:
            foreign = m.Organisation(name="Other synthetic organisation", timezone="UTC", week_start=0)
            db.add(foreign)
            db.flush()
            foreign_department = m.Department(organisation_id=foreign.id, name="Other synthetic department")
            db.add(foreign_department)
            db.flush()
            with pytest.raises(Problem):
                resolve(db, seed["organisation_id"], "timezone", department_id=foreign_department.id)
    finally:
        engine.dispose()


def test_installation_timezone_is_validated_and_defaults_to_utc(monkeypatch):
    monkeypatch.delenv("ROTA_DEFAULT_TIMEZONE", raising=False)
    assert new_department_timezone() == "UTC"
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Etc/GMT-11")
    assert new_department_timezone() == "Etc/GMT-11"
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Not/AZone")
    with pytest.raises(RuntimeError, match="valid IANA timezone"):
        new_department_timezone()


def test_system_writes_and_aliases_are_fail_closed(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            with pytest.raises(Problem):
                upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                       setting_key="timezone", value="UTC", state="override")
            with pytest.raises(Problem):
                resolve(db, seed["organisation_id"], "timezone", site_id="a", location_id="b")
            with pytest.raises(Problem):
                resolve(db, seed["organisation_id"], "unregistered.setting", department_id=seed["department_id"])
    finally:
        engine.dispose()


@pytest.mark.postgres
def test_postgres_system_policy_and_tenant_isolation(pg):
    """System rows have an explicit platform write path and safe public reads only."""
    from sqlalchemy import text

    engine = pg.app.state.engine
    org = pg.seed["organisation_id"]
    unsafe_id = "platform-only-setting"
    with transaction(engine, write=True) as db:
        db.execute(text("SELECT set_config('rota.platform_write', '1', true)"))
        db.execute(text("""INSERT INTO hierarchical_settings
            (id, revision, created_at, scope_type, scope_id, setting_key, value, state, updated_at)
            VALUES (:id, 1, CURRENT_TIMESTAMP, 'system', 'system', 'platform-only', '""" +
                    '"secret"' + "', 'override', CURRENT_TIMESTAMP)"""), {"id": unsafe_id})
    with transaction(engine, write=True) as db:
        db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {"id": org})
        assert db.scalar(text("SELECT count(*) FROM hierarchical_settings WHERE setting_key = 'platform-only'")) == 0
        with pytest.raises(Exception):
            db.execute(text("""INSERT INTO hierarchical_settings
                (id, revision, created_at, scope_type, scope_id, setting_key, value, state, updated_at)
                VALUES ('tenant-system-write', 1, CURRENT_TIMESTAMP, 'system', 'system', 'platform-only', '"x"',
                        'override', CURRENT_TIMESTAMP)"""))
    with transaction(engine, write=True) as db:
        db.execute(text("SELECT set_config('rota.organisation_id', :id, true)"), {"id": org})
        db.execute(text("""INSERT INTO hierarchical_settings
            (id, revision, created_at, organisation_id, scope_type, scope_id, setting_key, value, state, updated_at)
            VALUES ('tenant-setting', 1, CURRENT_TIMESTAMP, :org, 'organisation', :org, 'timezone', '"UTC"',
                    'override', CURRENT_TIMESTAMP)"""), {"org": org})

"""Configuration hierarchy, compliance floors and installation timezone defaults."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import make_engine, transaction
from apps.api.errors import Problem
from apps.api.services.hierarchical_settings import resolve, upsert
from apps.api.settings import new_department_timezone


def test_hierarchy_inherits_and_keeps_provenance(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            organisation_id, department_id = seed["organisation_id"], seed["department_id"]
            actor_id = seed["identities"]["admin"]
            upsert(db, organisation_id=None, scope_type="system", scope_id=None,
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
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="timezone", value="UTC", state="locked")
            upsert(db, organisation_id=org, scope_type="department", scope_id=dept,
                   setting_key="timezone", value="Etc/GMT-12", state="override")
            result = resolve(db, org, "timezone", department_id=dept)
            assert result.value == "UTC"
            assert result.state == "locked"
            assert result.locked_by == f"organisation:{org}"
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

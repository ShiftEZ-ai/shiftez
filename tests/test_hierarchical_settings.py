"""Configuration hierarchy, compliance floors and installation timezone defaults."""
import pytest
from datetime import date
from sqlalchemy import delete, select, text
from sqlalchemy.exc import DBAPIError

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.db import bind_organisation, make_engine, transaction
from apps.api.errors import Problem
from apps.api.services.hierarchical_settings import Scope, platform_upsert, resolve, upsert
from apps.api.settings import new_department_timezone
from packages.contracts import schemas as s
from .test_postgres_roles import runtime  # noqa: F401 (runtime NOBYPASSRLS fixture)


def test_hierarchy_inherits_and_keeps_provenance(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            organisation_id, department_id = seed["organisation_id"], seed["department_id"]
            actor_id = _set_platform_actor(db, seed)
            platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                            setting_key="timezone", value="UTC", state="override", updated_by=actor_id)
            bind_organisation(db, organisation_id)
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
            bind_organisation(db, org)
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
            actor_id = _set_platform_actor(db, seed)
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
                             scope_type=scope_type, scope_id=scope_id, setting_key="default_timezone",
                             value="UTC", state="locked", updated_by=actor_id if scope_type == "system" else seed["identities"]["admin"],
                             compliance_floor_id=None if scope_type == "system" else floor.id)
                assert row.locked_by == f"{scope_type}:{scope_id or 'system'}"
                assert len(row.locked_by) <= 120
                if scope_type == "system":
                    bind_organisation(db, org)
            db.execute(delete(m.HierarchicalSetting).where(m.HierarchicalSetting.setting_key == "default_timezone"))
    finally:
        engine.dispose()


def test_compliance_floor_retirement_releases_and_restore_relocks(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        with transaction(engine, write=True) as db:
            org = seed["organisation_id"]
            bind_organisation(db, org)
            floor = m.OrganisationComplianceFloor(
                organisation_id=org, name="Minimum rest", kind="min_rest", status="active",
                definition={"severity": "mandatory", "rule": {"kind": "min_rest", "hours": 11}},
                starts_on=date(2026, 1, 1), proposed_by=seed["identities"]["admin"],
                approved_by=seed["identities"]["admin"],
            )
            db.add(floor)
            db.flush()
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="default_timezone", value="UTC", state="locked", compliance_floor_id=floor.id)
            assert resolve(db, org, "default_timezone").state == "locked"
            floor.status = "retired"
            assert resolve(db, org, "default_timezone").state == "override"
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="default_timezone", value="Etc/GMT-2", state="override")
            floor.status = "active"
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="default_timezone", value="UTC", state="locked", compliance_floor_id=floor.id)
            with pytest.raises(Problem):
                upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                       setting_key="default_timezone", value="Etc/GMT-2", state="override")
            with pytest.raises(Problem):
                upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                       setting_key="default_timezone", value=None, state="inherit")
            with pytest.raises(Problem):
                upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                       setting_key="default_timezone", value="Etc/GMT-2", state="locked",
                       compliance_floor_id=floor.id)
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
            bind_organisation(db, seed["organisation_id"])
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
            bind_organisation(db, seed["organisation_id"])
            with pytest.raises(Problem):
                upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                       setting_key="timezone", value="UTC", state="override")
            with pytest.raises(Problem):
                resolve(db, seed["organisation_id"], "timezone", site_id="a", location_id="b")
            with pytest.raises(Problem):
                resolve(db, seed["organisation_id"], "unregistered.setting", department_id=seed["department_id"])
    finally:
        engine.dispose()


def test_hierarchy_input_contract_matches_lock_authority():
    system = s.HierarchicalSettingInput.model_validate({
        "scope_type": "system", "scope_id": "system", "setting_key": "timezone",
        "value": "UTC", "state": "locked", "reason": "Platform default",
    })
    assert system.scope_id == "system"
    tenant = s.HierarchicalSettingInput.model_validate({
        "scope_type": "organisation", "scope_id": "00000000-0000-0000-0000-000000000001",
        "setting_key": "timezone", "value": "UTC", "state": "locked",
        "compliance_floor_id": "00000000-0000-0000-0000-000000000002", "reason": "Approved floor",
    })
    assert tenant.compliance_floor_id is not None
    with pytest.raises(ValueError, match="compliance floor"):
        s.HierarchicalSettingInput.model_validate({
            "scope_type": "organisation", "scope_id": "00000000-0000-0000-0000-000000000001",
            "setting_key": "timezone", "value": "UTC", "state": "locked", "reason": "Missing floor",
        })


def test_tenant_context_is_required_for_hierarchy_reads_and_writes(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        org = seed["organisation_id"]
        with transaction(engine, write=True) as db:
            db.execute(delete(m.HierarchicalSetting).where(
                m.HierarchicalSetting.setting_key == "default_timezone"))
            with pytest.raises(Problem, match="bound to this organisation"):
                resolve(db, org, "default_timezone")
            with pytest.raises(Problem, match="bound to this organisation"):
                upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                       setting_key="default_timezone", value="UTC", state="override")
            bind_organisation(db, org)
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="default_timezone", value="UTC", state="override")
        with transaction(engine, write=True) as db:
            foreign = m.Organisation(name="Context mismatch", timezone="Etc/GMT+3", week_start=0)
            db.add(foreign)
            db.flush()
            bind_organisation(db, org)
            with pytest.raises(Problem, match="bound to this organisation"):
                resolve(db, foreign.id, "default_timezone")
            with pytest.raises(Problem, match="bound to this organisation"):
                upsert(db, organisation_id=foreign.id, scope_type="organisation", scope_id=foreign.id,
                       setting_key="default_timezone", value="UTC", state="override")
    finally:
        engine.dispose()


def test_platform_write_requires_authenticated_platform_actor_and_can_manage_system_locks(database_template):
    path, seed = database_template
    engine = make_engine("sqlite:///" + str(path))
    try:
        actor = seed["identities"]["operator"]
        with transaction(engine, write=True) as db:
            with pytest.raises(Problem, match="authenticated platform actor"):
                platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                setting_key="timezone", value="UTC", state="override")
            db.info["authenticated_actor"] = Actor(
                seed["identities"]["admin"], seed["department_id"], seed["organisation_id"], "Synthetic admin",
                frozenset({"admin"}), None, "test-session")
            with pytest.raises(Problem, match="lacks platform setting permission"):
                platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                setting_key="timezone", value="UTC", state="override",
                                updated_by=seed["identities"]["admin"])
            _set_platform_actor(db, seed)
            with pytest.raises(Problem, match="must name the authenticated actor"):
                platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                setting_key="timezone", value="UTC", state="override",
                                updated_by=seed["identities"]["admin"])
            row = platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                  setting_key="timezone", value="UTC", state="locked", updated_by=actor)
            assert row.state == "locked"
            row = platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                  setting_key="timezone", value="Etc/GMT-2", state="override", updated_by=actor)
            assert row.state == "override" and row.value == "Etc/GMT-2"
            bind_organisation(db, seed["organisation_id"])
            with pytest.raises(Problem, match="tenant-bound"):
                platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                setting_key="timezone", value="UTC", state="override", updated_by=actor)
    finally:
        engine.dispose()


def _set_platform_actor(db, seed):
    actor_id = seed["identities"]["operator"]
    db.info["authenticated_actor"] = Actor(
        actor_id, seed["department_id"], seed["organisation_id"], "Synthetic operator",
        frozenset({"operator"}), None, "test-session")
    return actor_id


@pytest.mark.postgres
def test_postgres_system_policy_tenant_isolation_and_locked_scopes(runtime, pg):
    """Exercise the hierarchy through a NOBYPASSRLS role, including every lock scope."""
    from .test_organisation_isolation import second_organisation

    engine = runtime.app.state.engine
    org = pg.seed["organisation_id"]
    actor = pg.seed["identities"]["operator"]
    with transaction(pg.app.state.engine, write=True) as owner:
        other = second_organisation(owner, "synthetic-password-hash")
        owner.execute(text("""INSERT INTO hierarchical_settings
            (id, revision, created_at, scope_type, scope_id, setting_key, value, state, updated_at)
            VALUES (:id, 1, CURRENT_TIMESTAMP, 'system', 'system', 'platform-only', :value,
                    'override', CURRENT_TIMESTAMP)"""), {"id": "platform-only-setting", "value": '"secret"'})
    with transaction(engine, write=True) as db:
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
        _set_platform_actor(db, pg.seed)
        platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                        setting_key="default_timezone", value="UTC", state="override", updated_by=actor)
        system_row = platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                                     setting_key="timezone", value="UTC", state="locked", updated_by=actor)
        assert system_row.locked_by == "system:system"
        assert db.scalar(text("SELECT current_setting('rota.platform_write', true)")) == ""
    with transaction(engine, write=True) as db:
        bind_organisation(db, org)
        with pytest.raises(Problem) as error:
            platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                            setting_key="timezone", value="UTC", state="override")
        assert (error.value.status, error.value.code, error.value.message) == (
            403, "SETTING_AUTH_REQUIRED", "A tenant-bound transaction cannot use the platform write path")
        assert db.scalar(text("SELECT count(*) FROM hierarchical_settings WHERE setting_key = 'platform-only'")) == 0
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.execute(text("""INSERT INTO hierarchical_settings
                (id, revision, created_at, scope_type, scope_id, setting_key, value, state, updated_at)
                VALUES ('tenant-system-write', 1, CURRENT_TIMESTAMP, 'system', 'system', 'platform-only', '"x"',
                        'override', CURRENT_TIMESTAMP)"""))
        assert error.value.orig.sqlstate == "42501"
        floor = m.OrganisationComplianceFloor(
            organisation_id=org, name="Minimum rest", kind="min_rest", status="active",
            definition={"severity": "mandatory", "rule": {"kind": "min_rest", "hours": 11}},
            starts_on=date(2026, 1, 1), proposed_by=actor, approved_by=actor)
        db.add(floor)
        db.flush()
        scopes = [("organisation", org), ("location", pg.seed["locations"][0]),
                  ("department", pg.seed["department_id"]), ("user", actor)]
        bind_organisation(db, org)
        for scope_type, scope_id in scopes:
            row = upsert(db, organisation_id=org, scope_type=scope_type, scope_id=scope_id,
                         setting_key="timezone", value="UTC", state="locked",
                         compliance_floor_id=floor.id, updated_by=actor)
            assert row.locked_by == f"{scope_type}:{scope_id}" and len(row.locked_by) <= 120
        with pytest.raises(Problem) as error:
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="timezone", value="Etc/GMT-2", state="override")
        assert (error.value.status, error.value.code, error.value.message) == (
            409, "SETTING_LOCKED", "An active compliance-floor lock cannot be changed")
        with pytest.raises(Problem) as error:
            resolve(db, org, "timezone", scopes=[Scope("system", "system"), Scope("department", pg.seed["department_id"])])
        assert (error.value.status, error.value.code, error.value.message) == (
            422, "SETTING_SCOPE_INVALID", "A tenant hierarchy must include its organisation scope")
    with transaction(engine) as db:
        bind_organisation(db, other["organisation_id"])
        assert resolve(db, other["organisation_id"], "timezone").value == "UTC"

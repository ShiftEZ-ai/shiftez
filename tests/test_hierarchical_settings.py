"""Configuration hierarchy, compliance floors and installation timezone defaults."""
import pytest
from datetime import UTC, date, datetime
from functools import partial
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import session_actor
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services.hierarchical_settings import (
    Scope, _creation_timezone, new_organisation_timezone, platform_upsert, resolve, upsert,
)
from apps.api.settings import new_department_timezone
from packages.contracts import schemas as s
from . import test_postgres_roles as pg_roles

runtime = pg_roles.runtime


def _login(h, role="operator"):
    client = h.client(role)
    return partial(session_actor, token=client.cookies["rota_session"], csrf=client.cookies["rota_csrf"], settings=h.settings)


def set_installation_timezone(h, value, state="override"):
    authorise = _login(h)
    with transaction(h.app.state.engine, write=True) as db:
        platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                        setting_key="default_timezone", value=value, state=state, updated_by=authorise(db).identity_id)


def _active_floor(db, org, actor):
    floor = m.OrganisationComplianceFloor(
        organisation_id=org, name="Minimum rest", kind="min_rest", status="active",
        definition=s.PolicyDefinition(rule={"kind": "min_rest", "hours": 11}).model_dump(mode="json"),
        starts_on=date(2026, 1, 1), proposed_by=actor, approved_by=actor)
    db.add(floor)
    db.flush()
    return floor


def test_hierarchy_inherits_and_keeps_provenance(h):
    seed, authorise = h.seed, _login(h)
    with transaction(h.app.state.engine, write=True) as db:
        organisation_id, department_id = seed["organisation_id"], seed["department_id"]
        actor_id = authorise(db).identity_id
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
        event = db.scalars(select(m.AuditEvent).filter_by(target_id=changed.id, action="settings.override")).one()
        assert (event.organisation_id, event.department_id, event.actor_id) == (organisation_id, department_id, actor_id)
        assert (event.outcome, event.schema_version, event.target_type) == ("success", 1, "settings")
        assert event.before_summary == event.after_summary == {"fields": ["value", "state"]}
        assert event.detail["changes"][0] == {"field": "value", "before": None, "after": "Etc/GMT+11"}


def test_locked_compliance_floor_cannot_be_overridden(h):
    seed = h.seed
    with transaction(h.app.state.engine, write=True) as db:
        org, dept = seed["organisation_id"], seed["department_id"]
        bind_organisation(db, org)
        floor = _active_floor(db, org, seed["identities"]["admin"])
        upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
               setting_key="timezone", value="UTC", state="locked",
               compliance_floor_id=floor.id, updated_by=seed["identities"]["admin"])
        upsert(db, organisation_id=org, scope_type="department", scope_id=dept,
               setting_key="timezone", value="Etc/GMT-12", state="override")
        result = resolve(db, org, "timezone", department_id=dept)
        assert result.value == "UTC"
        assert result.state == "locked"
        assert result.locked_by == f"organisation:{org}"
    projected, = (p for p in h.snapshot(h.workspace())["policies"] if p.get("org_floor"))
    assert projected["definition"]["scope"] == s.Scope().model_dump(mode="json")
    assert projected["definition"]["severity"] == "mandatory"
    assert projected["definition"]["rule"]["hours"] == 11


def test_locked_provenance_fits_every_hierarchy_scope(h):
    seed, authorise = h.seed, _login(h)
    with transaction(h.app.state.engine, write=True) as db:
        org = seed["organisation_id"]
        actor_id = authorise(db).identity_id
        floor = _active_floor(db, org, seed["identities"]["admin"])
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


def test_compliance_floor_retirement_releases_and_restore_relocks(h):
    seed = h.seed
    with transaction(h.app.state.engine, write=True) as db:
        org = seed["organisation_id"]
        bind_organisation(db, org)
        floor = _active_floor(db, org, seed["identities"]["admin"])
        write = partial(upsert, db, organisation_id=org, scope_type="organisation", scope_id=org,
                        setting_key="default_timezone")
        write(value="UTC", state="locked", compliance_floor_id=floor.id)
        assert resolve(db, org, "default_timezone").state == "locked"
        floor.status = "retired"
        assert resolve(db, org, "default_timezone").state == "override"
        write(value="Etc/GMT-2", state="override")
        floor.status = "active"
        write(value="UTC", state="locked", compliance_floor_id=floor.id)
        with pytest.raises(Problem, match="cannot be changed"):
            write(value="Etc/GMT-2", state="override")
        with pytest.raises(Problem, match="cannot be changed"):
            write(value=None, state="inherit")
        with pytest.raises(Problem, match="cannot be changed"):
            write(value="Etc/GMT-2", state="locked", compliance_floor_id=floor.id)


@pytest.mark.parametrize("outside", [datetime(2026, 1, 1, 12, 59, 59, tzinfo=UTC), datetime(2026, 1, 2, 13, tzinfo=UTC)])
def test_floor_lock_uses_organisation_midnight(h, monkeypatch, outside):
    org = h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        db.get(m.Organisation, org).timezone = "Etc/GMT-11"
        floor = _active_floor(db, org, h.seed["identities"]["admin"])
        floor.starts_on, floor.ends_on = date(2026, 1, 2), date(2026, 1, 3)
        write = partial(upsert, db, organisation_id=org, scope_type="organisation", scope_id=org, setting_key="timezone")
        lock = partial(write, state="locked", value="UTC", compliance_floor_id=floor.id)
        clock = "apps.api.services.hierarchical_settings.now"
        monkeypatch.setattr(clock, lambda: datetime(2026, 1, 1, 13, tzinfo=UTC))
        lock()
        assert resolve(db, org, "timezone").locked_by == f"organisation:{org}"
        monkeypatch.setattr(clock, lambda: datetime(2026, 1, 2, 12, 59, 59, tzinfo=UTC))
        assert resolve(db, org, "timezone").state == "locked"
        with pytest.raises(Problem, match="cannot be changed"):
            write(state="inherit", value=None)
        monkeypatch.setattr(clock, lambda: outside)
        result = resolve(db, org, "timezone")
        assert (result.value, result.state, result.locked_by) == ("UTC", "override", None)
        with pytest.raises(Problem, match="must be active"):
            lock()
        assert write(state="inherit", value=None).state == "inherit"


def test_resolver_rejects_foreign_department(h):
    seed = h.seed
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name="Other synthetic organisation", timezone="UTC", week_start=0)
        db.add(foreign)
        db.flush()
        foreign_department = m.Department(organisation_id=foreign.id, name="Other synthetic department")
        db.add(foreign_department)
        db.flush()
        bind_organisation(db, seed["organisation_id"])
        with pytest.raises(Problem):
            resolve(db, seed["organisation_id"], "timezone", department_id=foreign_department.id)


def test_installation_timezone_is_validated_and_defaults_to_utc(monkeypatch):
    monkeypatch.delenv("ROTA_DEFAULT_TIMEZONE", raising=False)
    assert new_department_timezone() == "UTC"
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Etc/GMT-11")
    assert new_department_timezone() == "Etc/GMT-11"
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Not/AZone")
    with pytest.raises(RuntimeError, match="valid IANA timezone"):
        new_department_timezone()


def test_timezone_precedence_and_reset_for_new_organisations(monkeypatch):
    monkeypatch.delenv("ROTA_DEFAULT_TIMEZONE", raising=False)
    assert _creation_timezone(None, None).model_dump() == {"value": "UTC", "locked": False}
    monkeypatch.setenv("ROTA_DEFAULT_TIMEZONE", "Etc/GMT+11")
    row = m.InstallationSetting(setting_key="default_timezone", state="override", value="Pacific/Kiritimati")
    assert _creation_timezone(row, None).value == "Pacific/Kiritimati"
    assert _creation_timezone(row, "Europe/Dublin").value == "Europe/Dublin"
    row.state = "locked"
    assert _creation_timezone(row, row.value).model_dump() == {"value": row.value, "locked": True}
    with pytest.raises(Problem, match="locked"):
        _creation_timezone(row, "Europe/Dublin")
    row.state, row.value = "inherit", None
    assert _creation_timezone(row, None).model_dump() == {"value": "Etc/GMT+11", "locked": False}
    row.state, row.value = "override", "Not/AZone"
    with pytest.raises(Problem, match="IANA"):
        _creation_timezone(row, "UTC")


def test_system_writes_and_aliases_are_fail_closed(h):
    seed = h.seed
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, seed["organisation_id"])
        with pytest.raises(Problem):
            upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                   setting_key="timezone", value="UTC", state="override")
        with pytest.raises(Problem):
            resolve(db, seed["organisation_id"], "timezone", site_id="a", location_id="b")
        with pytest.raises(Problem):
            resolve(db, seed["organisation_id"], "unregistered.setting", department_id=seed["department_id"])


def test_hierarchy_input_contract_matches_lock_authority():
    setting = partial(s.HierarchicalSettingInput, setting_key="timezone", value="UTC", state="locked", reason="Lock setting")
    assert setting(scope_type="system", scope_id="system").scope_id == "system"
    tenant = partial(setting, scope_type="organisation", scope_id=m.uid())
    floor_id = m.uid()
    assert tenant(compliance_floor_id=floor_id).compliance_floor_id == floor_id
    with pytest.raises(ValueError, match="compliance floor"):
        tenant()


def test_tenant_context_is_required_for_hierarchy_reads_and_writes(h):
    org = h.seed["organisation_id"]
    with transaction(h.app.state.engine, write=True) as db:
        with pytest.raises(Problem, match="bound to this organisation"):
            resolve(db, org, "default_timezone")
        with pytest.raises(Problem, match="bound to this organisation"):
            upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
                   setting_key="default_timezone", value="UTC", state="override")
        bind_organisation(db, org)
        with pytest.raises(Problem, match="tenant-bound"):
            new_organisation_timezone(db)
        upsert(db, organisation_id=org, scope_type="organisation", scope_id=org,
               setting_key="default_timezone", value="UTC", state="override")
    with transaction(h.app.state.engine, write=True) as db:
        foreign = m.Organisation(name="Context mismatch", timezone="Etc/GMT+3", week_start=0)
        db.add(foreign)
        db.flush()
        bind_organisation(db, org)
        with pytest.raises(Problem, match="bound to this organisation"):
            resolve(db, foreign.id, "default_timezone")
        with pytest.raises(Problem, match="bound to this organisation"):
            upsert(db, organisation_id=foreign.id, scope_type="organisation", scope_id=foreign.id,
                   setting_key="default_timezone", value="UTC", state="override")


def test_platform_write_requires_authenticated_platform_actor_and_can_manage_system_locks(h):
    authorise, admin = _login(h), _login(h, "admin")
    operator = h.seed["identities"]["operator"]
    with Session(h.app.state.engine) as db:
        authorise(db)
        db.rollback()
        with pytest.raises(Problem, match="authenticated platform actor"):
            platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                            setting_key="timezone", value="UTC", state="override", updated_by=operator)
    with transaction(h.app.state.engine, write=True) as db:
        write = partial(platform_upsert, db, organisation_id=None, scope_type="system", scope_id=None,
                        setting_key="timezone", value="UTC", state="override", updated_by=operator)
        with pytest.raises(Problem, match="authenticated platform actor"):
            write()
        admin_id = admin(db).identity_id
        with pytest.raises(Problem, match="lacks platform setting permission"):
            write(updated_by=admin_id)
        assert authorise(db).identity_id == operator
        with pytest.raises(Problem, match="must name the authenticated actor"):
            write(updated_by=admin_id)
        assert write(state="locked").state == "locked"
        row = write(value="Etc/GMT-2")
        assert row.state == "override" and row.value == "Etc/GMT-2"
        with pytest.raises(Problem, match="Refresh your session"):
            authorise(db, csrf="invalid")
        with pytest.raises(Problem, match="authenticated platform actor"):
            write()
        authorise(db)
        bind_organisation(db, h.seed["organisation_id"])
        with pytest.raises(Problem, match="tenant-bound"):
            write()


@pytest.mark.postgres
def test_postgres_system_policy_tenant_isolation_and_locked_scopes(runtime, pg):
    """Exercise the hierarchy through a NOBYPASSRLS role, including every lock scope."""
    from .test_organisation_isolation import second_organisation

    engine = runtime.app.state.engine
    org = pg.seed["organisation_id"]
    actor, authorise = pg.seed["identities"]["operator"], _login(runtime)
    with transaction(engine) as db:
        db.execute(text("SELECT set_config('rota.organisation_id', :org, true)"), {"org": org})
        with pytest.raises(Problem, match="tenant-bound"):
            new_organisation_timezone(db)
    with transaction(pg.app.state.engine, write=True) as owner:
        other = second_organisation(owner, "synthetic-password-hash")
        owner.execute(text("""INSERT INTO installation_settings
            (id, revision, created_at, setting_key, value, state, updated_at)
            VALUES (:id, 1, CURRENT_TIMESTAMP, 'platform-only', :value,
                    'override', CURRENT_TIMESTAMP)"""), {"id": "platform-only-setting", "value": '"secret"'})
    with transaction(engine, write=True) as db:
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
        assert authorise(db).identity_id == actor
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
            403, "SETTING_AUTH_REQUIRED", "Platform writes require an authenticated platform actor")
        assert authorise(db).identity_id == actor
        with pytest.raises(Problem) as error:
            platform_upsert(db, organisation_id=None, scope_type="system", scope_id=None,
                            setting_key="timezone", value="UTC", state="override", updated_by=actor)
        assert (error.value.status, error.value.code, error.value.message) == (
            403, "SETTING_AUTH_REQUIRED", "A tenant-bound transaction cannot use the platform write path")
        assert db.scalar(text("SELECT count(*) FROM installation_settings WHERE setting_key = 'platform-only'")) == 0
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.execute(text("""INSERT INTO installation_settings
                (id, revision, created_at, setting_key, value, state, updated_at)
                VALUES ('tenant-system-write', 1, CURRENT_TIMESTAMP, 'platform-only', '"x"',
                        'override', CURRENT_TIMESTAMP)"""))
        assert error.value.orig.sqlstate == "42501"
        with pytest.raises(DBAPIError) as error, db.begin_nested():
            db.add(m.HierarchicalSetting(organisation_id=other["organisation_id"], scope_type="organisation",
                                         scope_id=other["organisation_id"], setting_key="timezone", value="UTC"))
            db.flush()
        assert error.value.orig.sqlstate == "42501"
        floor = _active_floor(db, org, actor)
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

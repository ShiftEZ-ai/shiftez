"""Team selection, current access, lock provenance and tenant storage boundaries."""
from functools import partial

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem
from apps.api.services.hierarchical_settings import HierarchicalSettingsResolver, Scope, effective_timezone, resolve, upsert
from apps.api.services.teams import set_membership
from . import test_postgres_roles as pg_roles
from .test_hierarchical_settings import _active_floor, _login

runtime = pg_roles.runtime


def test_team_chain_is_explicit_and_ordered():
    with Session() as db:
        chain = partial(HierarchicalSettingsResolver(db)._scopes, "org", location_id=None,
                        department_id=None, team_id=None, identity_id=None, scopes=None)
        base = [Scope("system", "system"), Scope("organisation", "org")]
        department, team, user = Scope("department", "dep"), Scope("team", "one"), Scope("user", "staff")
        assert chain(department_id="dep", identity_id="staff") == [*base, department, user]
        assert chain(department_id="dep", team_id="one", identity_id="staff") == [*base, department, team, user]
        assert team.canonical_type == "team"
        for invalid in (
            {"team_id": "one"}, {"team_id": "", "department_id": "dep"},
            {"scopes": [*base, team]}, {"scopes": [*base, team, department]},
            {"scopes": [*base, department, team, Scope("team", "two")]},
            {"scopes": [*base, department, user, team]}, {"scopes": [*base, department, team, Scope("user")]},
            {"scopes": [*base, department], "team_id": "one"},
            {"scopes": [*base, department, team], "identity_id": "other"},
        ):
            with pytest.raises(Problem) as error:
                chain(**invalid)
            assert (error.value.status, error.value.code) == (422, "SETTING_SCOPE_INVALID")


def _team(db, org, dep, name):
    team = m.Team(organisation_id=org, department_id=dep, name=name)
    db.add(team)
    db.flush()
    return team


def _membership(db, seed, team, active=True):
    return set_membership(db, organisation_id=seed["organisation_id"], team_id=team.id,
                          person_id=seed["people"][0], active=active, reason="Synthetic team change")


def test_selected_team_inherits_and_overrides_only_its_department(h):
    admin, staff = _login(h, "admin"), _login(h, "staff")
    org, dep = h.seed["organisation_id"], h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        editor = admin(db)
        bind_organisation(db, org)
        one, two = _team(db, org, dep, "First"), _team(db, org, dep, "Second")
        _membership(db, h.seed, one)
        write = partial(upsert, db, organisation_id=org, setting_key="timezone", state="override",
                        scope_type="team", updated_by=editor.identity_id)
        with pytest.raises(Problem, match="authenticated administrator"):
            write(scope_id=one.id, value="UTC", audit=False)
        with pytest.raises(Problem, match="authenticated administrator"):
            write(scope_id=one.id, value="UTC", updated_by=h.seed["identities"]["staff"])
        write(scope_type="department", scope_id=dep, value="Etc/GMT+1")
        changed = write(scope_id=one.id, value="Etc/GMT+2")
        write(scope_id=two.id, value="Etc/GMT+3")
        audit = db.scalars(select(m.AuditEvent).filter_by(target_id=changed.id, action="settings.override")).one()
        assert (audit.actor_id, audit.department_id, audit.detail["scope_type"]) == (editor.identity_id, dep, "team")
        actor = staff(db)
        read = partial(resolve, db, org, "timezone", department_id=dep, user_id=actor.identity_id)
        assert read().scope_type == "department"
        with pytest.raises(Problem, match="Team not found"):
            read(team_id=two.id)
        with pytest.raises(Problem, match="Team not found"):
            read(team_id=one.id, user_id=editor.identity_id)
        with pytest.raises(Problem, match="Team not found"):
            read(team_id=dep)
        with pytest.raises(Problem) as denied:
            write(scope_id=one.id, value="UTC", updated_by=actor.identity_id)
        assert denied.value.status == 403
        admin(db)
        _membership(db, h.seed, two)
        staff(db)
        assert read().value == "Etc/GMT+1"
        first = read(team_id=one.id)
        assert (first.scope_type, first.scope_id, first.value) == ("team", one.id, "Etc/GMT+2")
        assert effective_timezone(db, org, department_id=dep, team_id=one.id) == first.value
        assert first.inherited_from == f"department:{dep}" and first.overridden_at
        chain = [Scope("system"), Scope("organisation", org), Scope("department", dep),
                 Scope("team", two.id), Scope("user", actor.identity_id)]
        assert resolve(db, org, "timezone", scopes=chain).value == "Etc/GMT+3"
        admin(db)
        write(scope_id=one.id, value=None, state="inherit")
        staff(db)
        assert read(team_id=one.id).value == "Etc/GMT+1"
        assert read(team_id=two.id).value == "Etc/GMT+3"


def test_team_locks_and_parent_locks_use_the_same_resolver(h):
    admin, staff = _login(h, "admin"), _login(h, "staff")
    org, dep = h.seed["organisation_id"], h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        editor = admin(db)
        bind_organisation(db, org)
        team = _team(db, org, dep, "First")
        _membership(db, h.seed, team)
        floor = _active_floor(db, org, editor.identity_id)
        write = partial(upsert, db, organisation_id=org, setting_key="timezone", updated_by=editor.identity_id)
        write(scope_type="user", scope_id=h.seed["identities"]["staff"], value="Etc/GMT+5", state="override")
        lock = partial(write, state="locked", compliance_floor_id=floor.id)
        lock(scope_type="team", scope_id=team.id, value="Etc/GMT+3")
        with pytest.raises(Problem, match="cannot be changed"):
            write(scope_type="team", scope_id=team.id, state="inherit", value=None)
        actor = staff(db)
        read = partial(resolve, db, org, "timezone", department_id=dep, identity_id=actor.identity_id, team_id=team.id)
        result = read()
        assert (result.value, result.locked_by) == ("Etc/GMT+3", f"team:{team.id}")
        admin(db)
        lock(scope_type="organisation", scope_id=org, value="UTC")
        staff(db)
        result = read()
        assert (result.value, result.locked_by) == ("UTC", f"organisation:{org}")
        floor.status = "retired"
        assert read().value == "Etc/GMT+5"


def test_team_membership_revocation_regrant_and_loss_of_department_access(h):
    admin, staff = _login(h, "admin"), _login(h, "staff")
    org, dep = h.seed["organisation_id"], h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, org)
        team = _team(db, org, dep, "First")
        read = partial(resolve, db, org, "timezone", department_id=dep, team_id=team.id)
        with pytest.raises(Problem, match="authenticated department"):
            read()
        editor = admin(db)
        row = _membership(db, h.seed, team)
        assert _membership(db, h.seed, team).id == row.id
        staff(db)
        assert read().scope_type == "organisation"
        admin(db)
        _membership(db, h.seed, team, False)
        assert row.revoked_at and row.revision == 2
        staff(db)
        with pytest.raises(Problem, match="Team not found"):
            read()
        admin(db)
        _membership(db, h.seed, team)
        assert row.revoked_at is None and row.revision == 3
        actions = db.scalars(select(m.AuditEvent.action).filter_by(target_id=row.id, actor_id=editor.identity_id)
                             .order_by(m.AuditEvent.seq)).all()
        assert actions == ["team_membership.grant", "team_membership.revoke", "team_membership.grant"]
        actor = staff(db)
        assert read().scope_type == "organisation"
        role = db.scalars(select(m.RoleBinding).filter_by(identity_id=actor.identity_id, department_id=dep)).one()
        membership = db.scalars(select(m.Membership).filter_by(person_id=actor.person_id, department_id=dep)).one()
        person = db.get(m.Person, actor.person_id)
        for target, field, value in ((role, "revoked", True), (team, "archived_at", m.now()), (person, "active", False),
                                     (membership, "withdrawn", True)):
            before = getattr(target, field)
            setattr(target, field, value)
            with pytest.raises(Problem, match="Team not found"):
                read()
            setattr(target, field, before)
            assert read().scope_type == "organisation"


def test_team_scope_rejects_unrelated_departments_people_and_tenants(h):
    from .test_organisation_isolation import second_organisation

    admin, staff = _login(h, "admin"), _login(h, "staff")
    org, dep = h.seed["organisation_id"], h.seed["department_id"]
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, "synthetic")
        sibling = m.Department(organisation_id=org, name="Sibling")
        db.add(sibling)
        db.flush()
        foreign = _team(db, other["organisation_id"], other["department_id"], "First")
        outside = _team(db, org, sibling.id, "First")
        own = _team(db, org, dep, "First")
        bind_organisation(db, org)
        editor = admin(db)
        for team in (foreign, outside):
            with pytest.raises(Problem, match="Team not found"):
                _membership(db, h.seed, team)
            with pytest.raises(Problem, match="Team not found"):
                upsert(db, organisation_id=org, scope_type="team", scope_id=team.id, setting_key="timezone",
                       state="override", value="UTC", updated_by=editor.identity_id)
        with pytest.raises(Problem, match="Department member not found"):
            set_membership(db, organisation_id=org, team_id=own.id, person_id=other["people"][0],
                           active=True, reason="Synthetic mismatch")
        staff(db)
        for team, parent in ((foreign, dep), (outside, dep), (outside, sibling.id), (own, sibling.id)):
            with pytest.raises(Problem, match="Team not found"):
                resolve(db, org, "timezone", department_id=parent, team_id=team.id)
        for bad in (
            m.Team(organisation_id=org, department_id=other["department_id"], name="Mismatch"),
            m.TeamMembership(organisation_id=org, department_id=dep, team_id=own.id, person_id=other["people"][0]),
            m.TeamMembership(organisation_id=org, department_id=dep, team_id=outside.id, person_id=h.seed["people"][0]),
            m.TeamSetting(organisation_id=org, department_id=dep, scope_id=foreign.id, setting_key="timezone", value="UTC"),
        ):
            with pytest.raises(IntegrityError), db.begin_nested():
                db.add(bad)
                db.flush()


@pytest.mark.postgres
def test_runtime_team_rls_denies_unbound_and_foreign_access(runtime, pg):
    from .test_organisation_isolation import second_organisation

    engine = runtime.app.state.engine
    org, dep = pg.seed["organisation_id"], pg.seed["department_id"]
    with transaction(pg.app.state.engine, write=True) as db:
        other = second_organisation(db, "synthetic")
    tables = (m.Team, m.TeamMembership, m.TeamSetting)
    with transaction(engine, write=True) as db:
        assert not db.scalar(text("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"))
        bind_organisation(db, org)
        team = _team(db, org, dep, "First")
        db.add(m.TeamMembership(organisation_id=org, department_id=dep, team_id=team.id, person_id=pg.seed["people"][0]))
        db.add(m.TeamSetting(organisation_id=org, department_id=dep, scope_id=team.id, setting_key="timezone", value="UTC"))
        for model in tables:
            assert db.scalars(select(model.organisation_id)).all() == [org]
    with transaction(engine, write=True) as db:
        for model in tables:
            assert db.scalar(select(model.id)) is None
        bind_organisation(db, other["organisation_id"])
        for model in tables:
            assert db.scalar(select(model.id)) is None
            with pytest.raises(DBAPIError) as denied, db.begin_nested():
                db.execute(model.__table__.insert().values(organisation_id=org, department_id=dep, **{
                    m.Team: {"name": "Forbidden"},
                    m.TeamMembership: {"team_id": team.id, "person_id": pg.seed["people"][1]},
                    m.TeamSetting: {"scope_id": team.id, "setting_key": "default_timezone", "value": "UTC"},
                }[model]))
            assert denied.value.orig.sqlstate == "42501"

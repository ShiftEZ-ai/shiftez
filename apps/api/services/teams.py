"""Explicit team selection inside the authenticated department. Teams grant no roles."""
from pydantic import TypeAdapter
from sqlalchemy import and_, select

from apps.api import models as m
from apps.api.auth import authenticated_session_actor, require_role
from apps.api.errors import require
from packages.contracts.schemas import DEPARTMENT_MEMBER_ROLES, Reason
from .audit_log import record_event
from .independence import today
from .people import department_people_on


def _actor(db, organisation_id):
    actor = authenticated_session_actor(db)
    require(actor is not None and actor.organisation_id == organisation_id
            and db.info.get("rota_organisation_id") == organisation_id,
            "SETTING_AUTH_REQUIRED", "Team access requires an authenticated department session", 403)
    return actor


def _active_team(actor, team_id, day, roles):
    binding = m.RoleBinding
    live = select(binding.id).join(m.Identity, m.Identity.id == binding.identity_id).where(
        binding.department_id == actor.department_id, binding.identity_id == actor.identity_id,
        binding.role.in_(roles), binding.revoked.is_(False), binding.starts_on <= day,
        binding.ends_on.is_(None) | (binding.ends_on > day), m.Identity.disabled.is_(False),
        m.Identity.person_id == actor.person_id)
    return select(m.Team.id).where(
        m.Team.organisation_id == actor.organisation_id, m.Team.department_id == actor.department_id,
        m.Team.id == team_id, m.Team.archived_at.is_(None), live.exists())


def selected_setting(db, organisation_id, department_id, team_id, user_id, day, setting_key):
    """Check membership and load the optional override in the same snapshot."""
    actor = _actor(db, organisation_id)
    require(department_id == actor.department_id and user_id in (None, actor.identity_id) and actor.person_id,
            "SETTING_SCOPE_INVALID", "Team not found", 404)
    member, setting = m.TeamMembership, m.TeamSetting
    query = _active_team(actor, team_id, day, DEPARTMENT_MEMBER_ROLES).join(
        member, and_(member.organisation_id == m.Team.organisation_id,
                     member.department_id == m.Team.department_id, member.team_id == m.Team.id)
    ).join(m.Person, m.Person.id == member.person_id).where(
        member.person_id == actor.person_id, member.revoked_at.is_(None), *department_people_on(actor, day)
    ).outerjoin(setting, and_(
        setting.organisation_id == m.Team.organisation_id, setting.department_id == m.Team.department_id,
        setting.scope_id == m.Team.id, setting.setting_key == setting_key))
    result = db.execute(query.add_columns(setting).execution_options(populate_existing=True)).one_or_none()
    require(result is not None, "SETTING_SCOPE_INVALID", "Team not found", 404)
    return result[1]


def team_editor(db, organisation_id, team_id):
    actor = _actor(db, organisation_id)
    require_role(actor, "admin")
    day = today(db, actor.department_id)
    require(db.scalar(_active_team(actor, team_id, day, ("admin",)).with_for_update()) is not None,
            "SETTING_SCOPE_INVALID", "Team not found", 404)
    return actor, day


def set_membership(db, *, organisation_id: str, team_id: str, person_id: str, active: bool, reason: str):
    """Grant, revoke or restore one membership. Revocation also works after a person leaves."""
    reason = TypeAdapter(Reason).validate_python(reason)
    require(isinstance(active, bool),
            "TEAM_MEMBERSHIP_INVALID", "Choose a membership state and give a reason", 422)
    actor, day = team_editor(db, organisation_id, team_id)
    key = dict(organisation_id=organisation_id, department_id=actor.department_id, team_id=team_id, person_id=person_id)
    if active:
        person = select(m.Person.id).where(m.Person.id == person_id, *department_people_on(actor, day))
        require(db.scalar(person) is not None, "TEAM_MEMBERSHIP_INVALID", "Department member not found", 404)
    row = db.scalar(select(m.TeamMembership).filter_by(**key).with_for_update().execution_options(populate_existing=True))
    if row is None:
        require(active, "TEAM_MEMBERSHIP_INVALID", "Team membership not found", 404)
        row = m.TeamMembership(**key)
        db.add(row)
    elif (row.revoked_at is None) == active:
        return row
    else:
        row.revoked_at = None if active else m.now()
        row.revision += 1
    db.flush()
    record_event(db, actor, "team_membership.grant" if active else "team_membership.revoke",
                 target_id=row.id, reason=reason, changes={"active": (not active, active)},
                 detail={"team_id": team_id, "person_id": person_id})
    return row

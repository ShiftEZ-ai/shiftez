"""Explicit per-action delegation. No grant adds a built-in role or establishes a session."""
from sqlalchemy import or_, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from . import access, organisation_settings
from .common import expected, scoped
from .independence import today


def require_manager(db, actor):
    organisation_settings.require_editor(db, actor)
    require(actor.support_grant_id is None, "FORBIDDEN", "Use your own administrator session", 403)


def _scope(table, actor):
    return (table.organisation_id == actor.organisation_id, table.department_id == actor.department_id)


def page(db, actor, offset, limit):
    require_manager(db, actor)

    def rows(table):
        query = select(table).where(*_scope(table, actor)).order_by(table.created_at, table.id)
        return [record(row) for row in db.scalars(query.offset(offset).limit(limit))]

    return {"capabilities": s.CUSTOM_CAPABILITIES, "roles": rows(m.CustomRole), "grants": rows(m.CustomRoleGrant)}


def delegated(db, actor, capability):
    """Re-read on each protected action, including command replay. Dates use the organisation's local day."""
    if (capability not in s.CUSTOM_CAPABILITIES or actor.agent_grant_id is not None
            or actor.support_grant_id is not None or not actor.permits("staff")):
        return False
    day = today(db, actor.department_id)
    role, grant, binding = m.CustomRole, m.CustomRoleGrant, m.RoleBinding
    query = select(role.capabilities).select_from(grant).join(role, role.id == grant.role_id).join(
        binding, binding.id == grant.binding_id).where(
        *_scope(role, actor), *_scope(grant, actor), binding.department_id == actor.department_id,
        binding.identity_id == actor.identity_id, binding.role == "staff", binding.revoked.is_(False),
        binding.starts_on <= day, or_(binding.ends_on.is_(None), binding.ends_on > day),
        grant.revoked.is_(False), grant.starts_on <= day, grant.ends_on > day)
    return any(s.approved_capabilities(values) and capability in values for values in db.scalars(query))


def require_action(db, actor, capability: s.CustomCapability):
    if not actor.permits(*s.PERMISSIONS[capability]) and not delegated(db, actor, capability):
        require_permission(actor, capability)


def _grant(db, actor, command):
    value = s.CustomRoleAssignment.model_validate(command.payload)
    role = scoped(db, m.CustomRole, command.target_id, actor)
    expected(role, command.expected_revision)
    require(s.approved_capabilities(role.capabilities), "INVALID_ROLE", "Role capabilities are unavailable", 409)
    for capability in role.capabilities:
        require_permission(actor, capability)
    binding = scoped(db, m.RoleBinding, value.binding_id, actor)
    day = today(db, actor.department_id)
    require(binding.role == "staff" and binding.identity_id != actor.identity_id
            and access.live_role_holder(db, binding, day), "INVALID_RECIPIENT", "Choose a current staff sign-in", 409)
    require(day <= value.starts_on and (binding.ends_on is None or value.ends_on <= binding.ends_on),
            "INVALID_PERIOD", "Choose current or future dates within the staff binding")
    grant = m.CustomRoleGrant
    overlap = select(grant.id).where(
        *_scope(grant, actor), grant.binding_id == binding.id, grant.role_id == role.id, grant.revoked.is_(False),
        grant.starts_on < value.ends_on, grant.ends_on > value.starts_on)
    require(db.scalar(overlap.limit(1)) is None, "GRANT_OVERLAP", "The assignment overlaps an existing grant", 409)
    return grant(organisation_id=actor.organisation_id, department_id=actor.department_id,
                 role_id=role.id, binding_id=binding.id, starts_on=value.starts_on, ends_on=value.ends_on)


def change(db, actor, command):
    require_manager(db, actor)
    if command.kind == "custom_role.create":
        value = s.CustomRoleInput.model_validate(command.payload)
        require(command.target_id is None, "UNEXPECTED_TARGET", "New roles have no target")
        for capability in value.capabilities:
            require_permission(actor, capability)
        duplicate = select(m.CustomRole.id).where(*_scope(m.CustomRole, actor), m.CustomRole.name == value.name)
        require(db.scalar(duplicate) is None, "ROLE_EXISTS", "Choose a different role name", 409)
        row = m.CustomRole(organisation_id=actor.organisation_id, department_id=actor.department_id,
                           name=value.name, capabilities=value.capabilities)
    elif command.kind == "custom_role.grant":
        row = _grant(db, actor, command)
    else:
        require(command.kind == "custom_role.revoke", "UNKNOWN_COMMAND", "Unknown custom role action")
        s.Decision.model_validate(command.payload)
        row = scoped(db, m.CustomRoleGrant, command.target_id, actor)
        expected(row, command.expected_revision)
        require(not row.revoked, "ALREADY_REVOKED", "The assignment was already revoked", 409)
        row.revoked = True
        row.revision += 1
    db.add(row)
    db.flush()
    return {"record": record(row)}

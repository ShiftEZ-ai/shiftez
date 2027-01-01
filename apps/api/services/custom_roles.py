"""Explicit per-action delegation. No grant adds a built-in role or establishes a session."""
from sqlalchemy import or_, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from . import access
from .audit_log import note_changes
from .common import expected, scoped
from .independence import today


def can_manage(actor, editor):
    return editor and actor.support_grant_id is None and actor.agent_grant_id is None


def require_manager(db, actor):
    require_permission(actor, "custom_role.manage")
    require(can_manage(actor, access.can_edit_organisation_settings(db, actor)),
            "ORGANISATION_ADMIN_REQUIRED", "Use your own organisation administrator session", 403)


def _scope(table, actor):
    return (table.organisation_id == actor.organisation_id, table.department_id == actor.department_id)


def page(db, actor, offset, limit):
    require_manager(db, actor)

    def rows(table):
        query = select(table).where(*_scope(table, actor)).order_by(table.created_at, table.id)
        return [record(row) for row in db.scalars(query.offset(offset).limit(limit))]

    return {"capabilities": s.CUSTOM_CAPABILITIES, "roles": rows(m.CustomRole), "grants": rows(m.CustomRoleGrant)}


def delegated(db, actor):
    """Re-read on each protected action, including command replay. Dates use the organisation's local day."""
    if actor.agent_grant_id is not None or actor.support_grant_id is not None or not actor.permits("staff"):
        return set()
    day = today(db, actor.department_id)
    role, grant, binding = m.CustomRole, m.CustomRoleGrant, m.RoleBinding
    query = select(role.capabilities).select_from(grant).join(role, role.id == grant.role_id).join(
        binding, binding.id == grant.binding_id).where(
        *_scope(role, actor), *_scope(grant, actor), binding.department_id == actor.department_id,
        binding.identity_id == actor.identity_id, binding.role == "staff", binding.revoked.is_(False),
        binding.revision == grant.binding_revision, binding.starts_on <= day, or_(binding.ends_on.is_(None), binding.ends_on > day),
        grant.revoked.is_(False), grant.starts_on <= day, grant.ends_on > day)
    return {name for values in db.scalars(query) if s.approved_capabilities(values) for name in values}


def permissions(db, actor, editor):
    current = {name for name in s.PERMISSION_NAMES if actor.permits(*s.PERMISSIONS[name])}
    if not can_manage(actor, editor):
        current.discard("custom_role.manage")
    if not current.issuperset(s.CUSTOM_CAPABILITIES):
        current.update(delegated(db, actor))
    return sorted(current)


def require_action(db, actor, capability: s.CustomCapability):
    require(capability in s.CUSTOM_CAPABILITIES and capability in s.PERMISSIONS
            and (actor.permits(*s.PERMISSIONS[capability]) or capability in delegated(db, actor)),
            "FORBIDDEN", "Your current role does not permit this action", 403)


def _grant(db, actor, command):
    value = s.CustomRoleAssignment.model_validate(command.payload)
    role = scoped(db, m.CustomRole, command.target_id, actor)
    expected(role, command.expected_revision)
    require(s.approved_capabilities(role.capabilities), "INVALID_ROLE", "Role capabilities are unavailable", 409)
    for capability in role.capabilities:
        require_permission(actor, capability)
    binding = scoped(db, m.RoleBinding, value.binding_id, actor)
    expected(binding, value.binding_revision)
    day = today(db, actor.department_id)
    require(binding.role == "staff" and binding.identity_id != actor.identity_id
            and access.live_role_holder(db, binding, day), "INVALID_RECIPIENT", "Choose a current staff sign-in", 409)
    require(day <= value.starts_on and (binding.ends_on is None or value.ends_on <= binding.ends_on),
            "INVALID_PERIOD", "Choose current or future dates within the staff binding")
    grant = m.CustomRoleGrant
    overlap = select(grant.id).where(
        *_scope(grant, actor), grant.binding_id == binding.id, grant.role_id == role.id, grant.revoked.is_(False),
        grant.binding_revision == binding.revision, grant.starts_on < value.ends_on, grant.ends_on > value.starts_on)
    require(db.scalar(overlap.limit(1)) is None, "GRANT_OVERLAP", "The assignment overlaps an existing grant", 409)
    return grant(organisation_id=actor.organisation_id, department_id=actor.department_id,
                 role_id=role.id, binding_id=binding.id, binding_revision=binding.revision,
                 starts_on=value.starts_on, ends_on=value.ends_on)


def change(db, actor, command):
    require_manager(db, actor)
    if command.kind == "custom_role.create":
        value = s.CustomRoleInput.model_validate(command.payload)
        require(command.target_id is None, "UNEXPECTED_TARGET", "New roles have no target")
        for capability in value.capabilities:
            require_permission(actor, capability)
        duplicate = select(m.CustomRole.id).where(*_scope(m.CustomRole, actor), m.CustomRole.name == value.name)
        require(db.scalar(duplicate) is None, "ROLE_EXISTS", "Choose a different role name", 409)
        note_changes(db, {"capabilities": (None, value.capabilities)})
        row = m.CustomRole(organisation_id=actor.organisation_id, department_id=actor.department_id,
                           name=value.name, capabilities=value.capabilities)
    elif command.kind == "custom_role.grant":
        row = _grant(db, actor, command)
        note_changes(db, {key: (None, getattr(row, key))
                          for key in ("binding_id", "binding_revision", "role_id", "starts_on", "ends_on")})
    else:
        require(command.kind == "custom_role.revoke", "UNKNOWN_COMMAND", "Unknown custom role action")
        s.Decision.model_validate(command.payload)
        row = scoped(db, m.CustomRoleGrant, command.target_id, actor)
        expected(row, command.expected_revision)
        require(not row.revoked, "ALREADY_REVOKED", "The assignment was already revoked", 409)
        note_changes(db, {"revoked": (False, True)})
        row.revoked = True
        row.revision += 1
    db.add(row)
    db.flush()
    return {"record": record(row)}

"""Session-bound display preferences. Scheduling continues to use Organisation.timezone."""
from sqlalchemy import select, tuple_

from apps.api import models as m
from apps.api.auth import _local_today, require_catalogue_read, require_permission
from apps.api.errors import require
from packages.contracts import schemas as s
from packages.domain.time import aware
from . import hierarchical_settings as hierarchy
from .audit_log import note_changes
from .common import expected, scoped
from .organisation_settings import require_editor


def authorize(db, actor, scope_type, scope_id, *, write=False):
    """Derive the chain from this session. A supplied identifier is a precondition, never authority."""
    require(db.info.get("workspace_actor") == actor and actor.session_id
            and actor.agent_grant_id is None and actor.support_grant_id is None,
            "FORBIDDEN", "Use your own signed-in session", 403)
    require_permission(actor, "settings.override")
    if scope_type == "organisation":
        require_editor(db, actor)
        ident = actor.organisation_id
    elif scope_type == "user":
        ident = actor.identity_id
    else:
        require_catalogue_read(actor)
        if write:
            require(actor.permits("admin"), "FORBIDDEN", "Only a department administrator may change this setting", 403)
        if scope_type == "location":
            location = scoped(db, m.Location, scope_id, actor)
            today = _local_today(db, actor.department_id)
            require(location.active and location.starts_on <= today and (not location.ends_on or today < location.ends_on),
                    "NOT_FOUND", "Record not found", 404)
            ident = location.id
        else:
            ident = actor.department_id
    require(scope_id is None or scope_id == ident, "NOT_FOUND", "Record not found", 404)
    return ident


def _resolve(db, actor, scope_type, ident):
    # Locations are an optional level above a department in the resolver. A department
    # owns many locations. A session names no one location to use as its ancestor.
    result = hierarchy.resolve(
        db, actor.organisation_id, "timezone",
        location_id=ident if scope_type == "location" else None,
        department_id=actor.department_id if scope_type in ("department", "user") else None,
        identity_id=ident if scope_type == "user" else None,
    )
    if result.value is None:
        # Explicit organisation inherit bypasses the expansion-time synthetic row.
        # Until an installation value exists, retain the same live legacy fallback.
        org = db.get(m.Organisation, actor.organisation_id)
        return s.EffectiveHierarchicalSetting(setting_key="timezone", value=s.valid_timezone(org.timezone),
                                              scope_type="organisation", scope_id=org.id)
    return result


def session_fields(db, actor, org):
    # Bound the common unconfigured /me path to its existing account lookup.
    # A support operator need not belong to this tenant. Delegates get no private preference.
    personal = not (actor.support_grant_id or actor.agent_grant_id)
    keys = [("organisation", org.id), ("department", actor.department_id)]
    if personal:
        keys.append(("user", actor.identity_id))
    setting = m.HierarchicalSetting
    tenant = select(setting.id).where(
        setting.organisation_id == org.id, setting.setting_key == "timezone",
        tuple_(setting.scope_type, setting.scope_id).in_(keys))
    install = select(m.InstallationSetting.id).filter_by(setting_key="timezone")
    account = select(m.Account.username).filter_by(identity_id=actor.identity_id)
    username, configured = db.execute(select(account.scalar_subquery(), tenant.exists() | install.exists())).one()
    zone = s.valid_timezone(org.timezone)
    if configured:
        scope, ident = keys[-1]
        zone = _resolve(db, actor, scope, ident).value
    return {"account": {"username": username} if username is not None else None, "display_timezone": zone}


def _row(db, actor, scope_type, ident):
    return db.scalar(select(m.HierarchicalSetting).filter_by(
        organisation_id=actor.organisation_id, setting_key="timezone", scope_type=scope_type, scope_id=ident))


def _floor(db, actor, winner, active):
    if not winner or not winner.compliance_floor_id:
        return None
    floor = db.scalars(select(m.OrganisationComplianceFloor).filter_by(
        organisation_id=actor.organisation_id, id=winner.compliance_floor_id)).one()
    return s.SettingFloorValidity(id=floor.id, starts_on=floor.starts_on, ends_on=floor.ends_on, active=active)


def _view(db, actor, scope_type, ident, row):
    effective = _resolve(db, actor, scope_type, ident)
    source = f"{effective.scope_type}:{effective.scope_id}"
    local = (scope_type, ident) == (effective.scope_type, effective.scope_id)
    winner = row if local else None
    if not local and effective.scope_type != "system":
        winner = _row(db, actor, effective.scope_type, effective.scope_id)
    locked = effective.state == "locked"
    editable = scope_type in ("user", "organisation") or actor.permits("admin")
    return s.EffectiveDisplayTimezone(
        **effective.model_dump(exclude={"inherited_from", "overridden_at"}),
        overridden_at=aware(effective.overridden_at) if effective.overridden_at else None,
        requested_scope_type=scope_type, requested_scope_id=ident,
        requested_state=row.state if row else None, revision=row.revision if row else 1,
        source=source, inherited_from=None if local else source,
        legacy_fallback=effective.scope_type == "organisation" and (winner is None or winner.state == "inherit"),
        floor=_floor(db, actor, winner, locked),
        allowed_actions=["override", "inherit"] if editable and not locked else [],
    )


def read(db, actor, scope_type, scope_id):
    ident = authorize(db, actor, scope_type, scope_id)
    return _view(db, actor, scope_type, ident, _row(db, actor, scope_type, ident))


def change(db, actor, command):
    value = s.DisplayTimezoneInput.model_validate(command.payload)
    require(command.target_id == actor.department_id, "NOT_FOUND", "Record not found", 404)
    scope = value.scope_type
    ident = authorize(db, actor, scope, value.scope_id, write=True)
    row = _row(db, actor, scope, ident)
    before = _view(db, actor, scope, ident, row)
    require(value.state in before.allowed_actions, "SETTING_LOCKED", "A higher or local policy locks this setting", 409)
    expected(before, command.expected_revision)

    old_value, old_state = (row.value, row.state) if row else (None, None)
    # Undo the first organisation edit to its prior display value even when an
    # installation override exists. Other absent rows were already inheriting.
    previous_value = before.value if row is None and scope == "organisation" else old_value
    previous = s.DisplayTimezoneInput(scope_type=scope, scope_id=ident, reason="Undo display timezone change",
                                      state="override" if previous_value is not None else "inherit", value=previous_value)
    saved = hierarchy.upsert(db, organisation_id=actor.organisation_id, scope_type=scope, scope_id=ident,
                             setting_key=value.setting_key, state=value.state, value=value.value,
                             updated_by=actor.identity_id, audit=False)
    saved.revision = before.revision + 1
    db.flush()
    # The command bus owns the single event and receipt for all four scopes.
    changes = {"state": (old_state, saved.state), "revision": (before.revision, saved.revision)}
    if scope != "user":
        changes["value"] = (old_value, saved.value)
    note_changes(db, changes)
    return s.DisplayTimezoneChange(setting=_view(db, actor, scope, ident, saved), previous=previous,
                                   setting_id=saved.id).model_dump(mode="json")

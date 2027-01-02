"""Session-bound display preferences. Scheduling continues to use Organisation.timezone."""
from sqlalchemy import func, select, tuple_

from apps.api import models as m
from apps.api.auth import _local_today, require_catalogue_read, require_permission
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.domain.time import aware
from . import hierarchical_settings as hierarchy
from .audit_log import note_changes
from .common import expected, scoped
from .organisation_settings import require_editor


DEPARTMENT_SCOPES = ("department", "location")


def _require_reader(db, actor, scope_type):
    # Support access reads what the department shares, never a person's or the organisation's own setting.
    shared = scope_type in DEPARTMENT_SCOPES
    require(db.info.get("workspace_actor") == actor and actor.session_id and actor.agent_grant_id is None
            and (shared or actor.support_grant_id is None),
            "FORBIDDEN", "Use your own signed-in session", 403)
    require_permission(actor, "settings.override")
    if shared:
        require_catalogue_read(actor)


def read_scopes(db, actor, organisation_editor: bool) -> list[s.TenantSettingScope]:
    """Use /me's existing editor decision. No record lookups or lock checks here."""
    scopes: list[s.TenantSettingScope] = []
    for scope in ("user", *(("organisation",) if organisation_editor else ()), *DEPARTMENT_SCOPES):
        try:
            _require_reader(db, actor, scope)
        except Problem as error:
            if error.status != 403:
                raise
        else:
            scopes.append(scope)
    return scopes


def authorize(db, actor, scope_type, scope_id, *, write=False):
    """Derive the chain from this session. A supplied identifier is a precondition, never authority."""
    _require_reader(db, actor, scope_type)
    if scope_type == "organisation":
        require_editor(db, actor)
        ident = actor.organisation_id
    elif scope_type == "user":
        ident = actor.identity_id
    else:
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


def _absent_revision(db, actor, ident):
    # Undo of a first write removes the row to restore live inheritance. Its revision
    # survives across all departments of this tenant, including for a shared user.
    history = m.DefinitionHistory
    return db.scalar(select(func.max(history.object_revision)).join(
        m.Department, m.Department.id == history.department_id).where(
        m.Department.organisation_id == actor.organisation_id, history.kind == "timezone",
        history.object_id == ident)) or 1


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
        requested_state=row.state if row else None,
        revision=row.revision if row else _absent_revision(db, actor, ident),
        source=source, inherited_from=None if local else source,
        legacy_fallback=effective.scope_type == "organisation" and (winner is None or winner.state == "inherit"),
        floor=_floor(db, actor, winner, locked),
        allowed_actions=["override", "inherit"] if editable and not locked else [],
    )


def read(db, actor, scope_type, scope_id):
    # Without a scope, answer with the setting /me shows this session: support access has no preference of its own.
    scope_type = scope_type or ("department" if actor.support_grant_id else "user")
    ident = authorize(db, actor, scope_type, scope_id)
    return _view(db, actor, scope_type, ident, _row(db, actor, scope_type, ident))


def _snapshot(row):
    if row is None:
        return None
    return dict(state=row.state, value=row.value, compliance_floor_id=row.compliance_floor_id,
                locked_by=row.locked_by, overridden_at=aware(row.overridden_at).isoformat() if row.overridden_at else None)


def _restore(db, actor, value, row, revision):
    """Only the actor's exact, still-current receipt can restore a dormant floor association."""
    result = db.scalar(select(m.CommandReceipt.result).filter_by(
        id=value.undo_of, actor_id=actor.identity_id, department_id=actor.department_id, command_kind="settings.override"))
    source = (result or {}).get("_timezone_previous")
    require(source and source["organisation_id"] == actor.organisation_id
            and result["previous"] == value.model_dump(mode="json"), "NOT_FOUND", "Timezone change not found", 404)
    require(result["setting"]["revision"] == revision and source["after"] == _snapshot(row)
            and (row is None or result["setting_id"] == row.id),
            "STALE_REVISION", "This timezone change is no longer current", 409)
    prior = source["before"]
    if prior is None:
        db.add(m.DefinitionHistory(department_id=actor.department_id, actor_id=actor.identity_id, reason=value.reason,
                                   kind="timezone", object_id=value.scope_id, object_revision=revision + 1,
                                   snapshot={"removed_setting_id": row.id, "scope_type": value.scope_type}))
        db.delete(row)
        return None
    if row is None:
        row = m.HierarchicalSetting(id=result["setting_id"], organisation_id=actor.organisation_id,
                                    scope_type=value.scope_type, scope_id=value.scope_id, setting_key="timezone")
        db.add(row)
    row.state, row.value = prior["state"], prior["value"]
    row.compliance_floor_id, row.locked_by = prior["compliance_floor_id"], prior["locked_by"]
    row.overridden_at = aware(prior["overridden_at"]) if prior["overridden_at"] else None
    row.updated_by = actor.identity_id
    return row


def change(db, actor, command):
    undo = "undo_of" in command.payload
    value = (s.DisplayTimezoneUndo if undo else s.DisplayTimezoneInput).model_validate(command.payload)
    require(command.target_id == actor.department_id, "NOT_FOUND", "Record not found", 404)
    scope = value.scope_type
    ident = authorize(db, actor, scope, value.scope_id, write=True)
    row = _row(db, actor, scope, ident)
    before = _view(db, actor, scope, ident, row)
    require(bool(before.allowed_actions), "SETTING_LOCKED", "A higher or local policy locks this setting", 409)
    expected(before, command.expected_revision)

    prior = _snapshot(row)
    if undo:
        saved = _restore(db, actor, value, row, before.revision)
    else:
        saved = hierarchy.upsert(db, organisation_id=actor.organisation_id, scope_type=scope, scope_id=ident,
                                 setting_key=value.setting_key, state=value.state, value=value.value,
                                 updated_by=actor.identity_id, audit=False)
    if saved is not None:
        saved.revision = before.revision + 1
    db.flush()
    after = _snapshot(saved)
    db.info["_timezone_previous"] = dict(organisation_id=actor.organisation_id, before=prior, after=after)
    previous = s.DisplayTimezoneUndo(scope_type=scope, scope_id=ident, reason="Undo display timezone change",
                                     undo_of=db.info["receipt_id"])
    changes = {"state": (before.requested_state, saved.state if saved else None),
               "revision": (before.revision, before.revision + 1)}
    if scope != "user":
        changes["value"] = ((prior or {}).get("value"), (after or {}).get("value"))
    note_changes(db, changes)
    return s.DisplayTimezoneChange(setting=_view(db, actor, scope, ident, saved), previous=previous,
                                   setting_id=(saved or row).id).model_dump(mode="json")

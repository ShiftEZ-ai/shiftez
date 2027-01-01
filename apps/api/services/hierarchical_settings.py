"""Tenant-scoped settings with inheritance, compliance locks and provenance."""
from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, get_args

from sqlalchemy import select, text, tuple_
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import authenticated_session_actor
from apps.api.errors import require
from packages.contracts.schemas import EffectiveHierarchicalSetting, HierarchyScope, HierarchyState, PERMISSIONS, valid_timezone
from packages.domain.time import now, zone_info
from . import teams
from .audit_log import record_event
from .org_floors import projected_rows

SYSTEM_SCOPE_ID = "system"
_CANONICAL_SCOPE = {"site": "location"}
_ORDER = ("system", "organisation", "location", "department", "team", "user")
_SETTING_VALIDATORS = {"timezone": valid_timezone, "default_timezone": valid_timezone}
_PUBLIC_SYSTEM_SETTING_KEYS = frozenset({"timezone", "default_timezone"})
_SCOPE_TYPES = frozenset(get_args(HierarchyScope))


@dataclass(frozen=True)
class Scope:
    scope_type: HierarchyScope
    scope_id: str | None = None

    @property
    def canonical_type(self) -> str:
        return _CANONICAL_SCOPE.get(self.scope_type, self.scope_type)


def validate_setting_value(setting_key: str, value: Any) -> Any:
    validate_setting_key(setting_key)
    require(isinstance(value, str), "SETTING_VALUE_INVALID", "Timezone must be an IANA timezone", 422)
    try:
        return _SETTING_VALIDATORS[setting_key](value)
    except ValueError:
        require(False, "SETTING_VALUE_INVALID", "Timezone must be an IANA timezone", 422)


class HierarchicalSettingsResolver:
    """Resolve settings with one authoritative, tenant-scoped API."""

    def __init__(self, db: Session):
        self.db = db

    def resolve(
        self,
        organisation_id: str,
        setting_key: str,
        *,
        location_id: str | None = None,
        site_id: str | None = None,
        department_id: str | None = None,
        team_id: str | None = None,
        identity_id: str | None = None,
        user_id: str | None = None,
        scopes: list[Scope] | tuple[Scope, ...] | None = None,
    ) -> EffectiveHierarchicalSetting:
        require(bool(organisation_id), "SETTING_SCOPE_INVALID", "Organisation is required", 422)
        _require_tenant_context(self.db, organisation_id)
        validate_setting_key(setting_key)
        location = _coalesce_alias("site/location", location_id, site_id)
        identity = _coalesce_alias("identity/user", identity_id, user_id)
        chain = self._scopes(organisation_id, location_id=location,
                             department_id=department_id, team_id=team_id, identity_id=identity, scopes=scopes)
        zone, team_row = self._validate_scope_ownership(organisation_id, chain, setting_key)
        keys = [(item.canonical_type, item.scope_id or SYSTEM_SCOPE_ID) for item in chain]
        rows = self.db.scalars(select(m.HierarchicalSetting).where(
            m.HierarchicalSetting.setting_key == setting_key, m.HierarchicalSetting.organisation_id == organisation_id,
            tuple_(m.HierarchicalSetting.scope_type, m.HierarchicalSetting.scope_id).in_(keys)
        ).execution_options(populate_existing=True))
        by_scope = {(row.scope_type, row.scope_id): row for row in rows}
        if team_row is not None:
            by_scope[("team", team_row.scope_id)] = team_row
        effective = _effective_floors(self.db, organisation_id, zone,
                                      {row.compliance_floor_id for row in by_scope.values() if row.state == "locked"})
        if setting_key in _PUBLIC_SYSTEM_SETTING_KEYS:
            by_scope[("system", SYSTEM_SCOPE_ID)] = self.db.scalar(
                select(m.InstallationSetting).filter_by(setting_key=setting_key).execution_options(populate_existing=True))
        # Retain the pre-hierarchy organisation timezone during expansion.
        if setting_key == "timezone" and ("organisation", organisation_id) not in by_scope:
            by_scope[("organisation", organisation_id)] = SimpleNamespace(
                scope_type="organisation", scope_id=organisation_id, value=zone,
                state="override", locked_by=None, overridden_at=None)
        current: dict[str, Any] = {
            "setting_key": setting_key, "value": None, "state": "inherit",
            "scope_type": "system", "scope_id": SYSTEM_SCOPE_ID,
            "inherited_from": None, "locked_by": None, "overridden_at": None,
        }
        for key in keys:
            row = by_scope.get(key)
            if row is None or row.state == "inherit":
                continue
            row_state = row.state
            if (row_state == "locked" and isinstance(row, (m.HierarchicalSetting, m.TeamSetting))
                    and row.compliance_floor_id not in effective):
                row_state = "override"
            value = validate_setting_value(setting_key, row.value)
            source = f"{row.scope_type}:{row.scope_id}"
            previous_source = f"{current['scope_type']}:{current['scope_id']}"
            current.update(value=value, state=row_state, scope_type=row.scope_type,
                           scope_id=row.scope_id, overridden_at=row.overridden_at,
                           inherited_from=None if previous_source == source else previous_source)
            if row_state == "locked":
                current["locked_by"] = row.locked_by or source
                break
        return EffectiveHierarchicalSetting.model_validate(current)

    def _scopes(self, organisation_id: str, *, location_id: str | None, department_id: str | None,
                team_id: str | None, identity_id: str | None, scopes: list[Scope] | tuple[Scope, ...] | None) -> list[Scope]:
        if scopes is not None:
            chain = [Scope(item.scope_type, item.scope_id) for item in scopes]
            require(all(item.scope_type in _SCOPE_TYPES for item in chain), "SETTING_SCOPE_INVALID",
                    "Unknown hierarchy scope", 422)
            require(chain and chain[0].canonical_type == "system", "SETTING_SCOPE_INVALID",
                    "A hierarchy must start at the system scope", 422)
            require(any(item.canonical_type == "organisation" and item.scope_id == organisation_id for item in chain),
                    "SETTING_SCOPE_INVALID", "A tenant hierarchy must include its organisation scope", 422)
            canonical = [item.canonical_type for item in chain]
            require(len(canonical) == len(set(canonical)) and canonical == sorted(canonical, key=_ORDER.index),
                    "SETTING_SCOPE_INVALID", "Scopes must follow hierarchy order", 422)
            if "team" in canonical or team_id is not None:
                require(all(value is None for value in (location_id, department_id, team_id, identity_id)),
                        "SETTING_SCOPE_INVALID", "Use either a scope chain or individual team identifiers", 422)
        else:
            chain = [Scope("system", SYSTEM_SCOPE_ID), Scope("organisation", organisation_id),
                     *([Scope("location", location_id)] if location_id is not None else []),
                     *([Scope("department", department_id)] if department_id is not None else []),
                     *([Scope("team", team_id)] if team_id is not None else []),
                     *([Scope("user", identity_id)] if identity_id is not None else [])]
        ids = {item.canonical_type: item.scope_id for item in chain}
        if "team" in ids:
            require("department" in ids and all(isinstance(value, str) and value.strip()
                                                for key, value in ids.items() if key != "system"),
                    "SETTING_SCOPE_INVALID",
                    "Team selection requires a team and its department", 422)
        return chain

    def _validate_scope_ownership(
        self, organisation_id: str, chain: list[Scope], setting_key: str,
    ) -> tuple[str, m.TeamSetting | None]:
        """Validate parents first, then check team membership on the organisation's local day."""
        ids = {item.canonical_type: item.scope_id for item in chain}
        require(ids.keys() <= set(_ORDER), "SETTING_SCOPE_INVALID", "Unknown hierarchy scope")
        require(ids.get("system") in (None, SYSTEM_SCOPE_ID), "SETTING_SCOPE_INVALID", "Invalid system scope")
        require(ids.get("organisation", organisation_id) == organisation_id,
                "SETTING_SCOPE_INVALID", "Organisation not found", 404)
        checks = {}
        departments = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
        if "department" in ids:
            checks["Department not found", 404] = departments.where(m.Department.id == ids["department"]).exists()
        if "location" in ids:
            location = select(m.Location.department_id).where(
                m.Location.id == ids["location"], m.Location.department_id.in_(departments))
            checks["Location not found", 404] = location.exists()
            if "department" in ids:
                checks["Location is outside the department scope", 422] = location.where(
                    m.Location.department_id == ids["department"]).exists()
        # For a team chain, selected_setting checks the exact authenticated user and active grants.
        if "user" in ids and "team" not in ids:
            people = select(m.Person.id).where(m.Person.organisation_id == organisation_id)
            members = select(m.RoleBinding.identity_id).where(m.RoleBinding.department_id.in_(departments))
            checks["User not found", 404] = select(m.Identity.id).where(
                m.Identity.id == ids["user"], m.Identity.person_id.in_(people) | m.Identity.id.in_(members)).exists()
        result = self.db.execute(select(m.Organisation.timezone, *checks.values()).where(
            m.Organisation.id == organisation_id)).one_or_none()
        require(result is not None, "SETTING_SCOPE_INVALID", "Organisation not found", 404)
        for (message, status), valid in zip(checks, result[1:], strict=True):
            require(valid, "SETTING_SCOPE_INVALID", message, status)
        zone = result[0]
        if "team" not in ids:
            return zone, None
        day = now().astimezone(zone_info(zone)).date()
        return zone, teams.selected_setting(self.db, organisation_id, ids.get("department"), ids["team"],
                                            ids.get("user"), day, setting_key)


def upsert(
    db: Session,
    *,
    organisation_id: str | None,
    scope_type: HierarchyScope,
    scope_id: str | None,
    setting_key: str,
    value: Any | None,
    state: HierarchyState,
    updated_by: str | None = None,
    reason: str = "Configuration setting changed",
    correlation_id: str | None = None,
    compliance_floor_id: str | None = None,
    audit: bool = True,
) -> m.HierarchicalSetting | m.TeamSetting | m.InstallationSetting:
    """Write one setting, enforcing scope ownership and recording department and team overrides."""
    canonical = _CANONICAL_SCOPE.get(scope_type, scope_type)
    validate_setting_key(setting_key)
    ident = SYSTEM_SCOPE_ID if canonical == "system" else scope_id
    require(ident is not None, "SETTING_SCOPE_INVALID", "A tenant setting needs a scope id", 422)
    if canonical == "system":
        require(organisation_id is None and scope_id in (None, SYSTEM_SCOPE_ID), "SETTING_SCOPE_INVALID",
                "System settings require the system scope", 422)
        require(bool(db.info.get("rota_platform_write")), "SETTING_AUTH_REQUIRED",
                "System settings require the platform write path", 403)
    else:
        require(organisation_id is not None, "SETTING_SCOPE_INVALID", "Tenant settings need an organisation", 422)
        _require_tenant_context(db, organisation_id)
        if canonical == "team":
            editor, _ = teams.team_editor(db, organisation_id, ident)
            require(audit and updated_by == editor.identity_id, "SETTING_AUTH_REQUIRED",
                    "Team changes must record the authenticated administrator", 403)
            scope = Scope("department", editor.department_id)
        else:
            scope = Scope(canonical, ident)
        zone, _ = HierarchicalSettingsResolver(db)._validate_scope_ownership(organisation_id, [scope], setting_key)
    value = None if state == "inherit" else validate_setting_value(setting_key, value)
    if canonical == "system" or state != "locked":
        require(compliance_floor_id is None, "SETTING_LOCK_INVALID", "Only tenant locks can reference a compliance floor")
    model = m.InstallationSetting if canonical == "system" else m.HierarchicalSetting
    key = {"setting_key": setting_key}
    if canonical == "team":
        model = m.TeamSetting
        key.update(organisation_id=organisation_id, department_id=editor.department_id, scope_id=ident)
    elif canonical != "system":
        key.update(organisation_id=organisation_id, scope_type=canonical, scope_id=ident)
    row = db.scalar(select(model).filter_by(**key).with_for_update().execution_options(populate_existing=True))
    if canonical != "system":
        previous = row.compliance_floor_id if row and row.state == "locked" else None
        effective = _effective_floors(db, organisation_id, zone, {previous, compliance_floor_id})
        if state == "locked":
            require(compliance_floor_id in effective, "SETTING_LOCK_INVALID",
                    "The compliance floor must be active for this organisation")
        if previous in effective:
            require(state == "locked" and compliance_floor_id == previous and value == row.value,
                    "SETTING_LOCKED", "An active compliance-floor lock cannot be changed", 409)
    before_value, before_state = (row.value, row.state) if row else (None, None)
    if row is None:
        row = model(**key)
        db.add(row)
    row.value, row.state = value, state
    row.locked_by = f"{canonical}:{ident}" if state == "locked" else None
    if isinstance(row, (m.HierarchicalSetting, m.TeamSetting)):
        row.compliance_floor_id = compliance_floor_id
    row.overridden_at = None if state == "inherit" else now()
    row.updated_by = updated_by
    db.flush()
    if audit and updated_by and canonical in {"department", "location", "team"}:
        if canonical == "team":
            department_id = editor.department_id
        elif canonical == "location":
            department_id = db.scalar(select(m.Location.department_id).where(m.Location.id == ident))
        else:
            department_id = ident
        actor = SimpleNamespace(identity_id=updated_by, department_id=department_id, organisation_id=organisation_id)
        record_event(db, actor, "settings.override", target_id=row.id, reason=reason, correlation_id=correlation_id,
                     changes={"value": (before_value, value), "state": (before_state, state)},
                     detail={"setting_key": setting_key, "scope_type": canonical, "scope_id": ident})
    return row


def validate_setting_key(setting_key: str) -> None:
    require(isinstance(setting_key, str) and setting_key in _SETTING_VALIDATORS, "SETTING_KEY_INVALID", "Unknown setting key", 422)


def _coalesce_alias(label: str, primary: str | None, alias: str | None) -> str | None:
    if primary is not None and alias is not None:
        require(primary == alias, "SETTING_SCOPE_INVALID", f"Conflicting {label} identifiers", 422)
    return primary if primary is not None else alias


def platform_upsert(db: Session, **kwargs) -> m.InstallationSetting:
    """Allow installation writes only in the transaction that authenticated the operator."""
    require(kwargs.get("organisation_id") is None and kwargs.get("scope_type") == "system",
            "SETTING_SCOPE_INVALID", "Platform writes are only for system settings", 422)
    actor = authenticated_session_actor(db)
    actor_id = kwargs.get("updated_by")
    require(actor is not None, "SETTING_AUTH_REQUIRED",
            "Platform writes require an authenticated platform actor", 403)
    require(isinstance(actor_id, str) and actor.identity_id == actor_id,
            "SETTING_AUTH_REQUIRED", "Platform writes must name the authenticated actor", 403)
    require(actor.permits(*PERMISSIONS["platform.organisations"]), "SETTING_AUTH_REQUIRED",
            "The authenticated actor lacks platform setting permission", 403)
    require(db.info.get("rota_organisation_id") is None, "SETTING_AUTH_REQUIRED",
            "A tenant-bound transaction cannot use the platform write path", 403)
    if db.get_bind().dialect.name == "postgresql":
        require(db.scalar(text("SELECT COALESCE(NULLIF(current_setting('rota.organisation_id', true), ''), NULL)")) is None,
                "SETTING_AUTH_REQUIRED", "A tenant-bound transaction cannot use the platform write path", 403)
    db.info["rota_platform_write"] = True
    try:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT set_config('rota.platform_write', '1', true)"))
        with db.begin_nested():
            return upsert(db, **kwargs)
    finally:
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT set_config('rota.platform_write', '', true)"))
        db.info.pop("rota_platform_write", None)


def _effective_floors(db: Session, organisation_id: str, zone: str, ids: set[str | None]) -> set[str]:
    if not (requested := ids - {None}):
        return set()
    floors = db.scalars(select(m.OrganisationComplianceFloor).where(
        m.OrganisationComplianceFloor.organisation_id == organisation_id,
        m.OrganisationComplianceFloor.id.in_(requested)).execution_options(populate_existing=True))
    today = now().astimezone(zone_info(zone)).date()
    return {floor["id"] for floor in projected_rows(floors, as_of=today)}


def _require_tenant_context(db: Session, organisation_id: str) -> None:
    """Refuse tenant reads and writes unless the unit of work names that tenant."""
    require(db.info.get("rota_organisation_id") == organisation_id,
            "SETTING_AUTH_REQUIRED", "The database transaction is not bound to this organisation", 403)
    if db.get_bind().dialect.name == "postgresql":
        bound = db.scalar(text("SELECT COALESCE(NULLIF(current_setting('rota.organisation_id', true), ''), NULL)"))
        require(bound == organisation_id, "SETTING_AUTH_REQUIRED",
                "The database transaction is not bound to this organisation", 403)


def resolve(db: Session, organisation_id: str, setting_key: str, **scope_ids) -> EffectiveHierarchicalSetting:
    """Small functional entry point for consumers that do not need a resolver object."""
    return HierarchicalSettingsResolver(db).resolve(organisation_id, setting_key, **scope_ids)


def effective_timezone(db: Session, organisation_id: str, *, department_id: str | None = None,
                      team_id: str | None = None, identity_id: str | None = None) -> str:
    """Return the validated effective timezone, retaining UTC as the final safe fallback."""
    result = resolve(db, organisation_id, "timezone", department_id=department_id, team_id=team_id, identity_id=identity_id)
    return result.value if isinstance(result.value, str) else "UTC"

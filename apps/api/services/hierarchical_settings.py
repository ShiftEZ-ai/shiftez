"""Tenant-safe hierarchical configuration and its one effective-value resolver.

The resolver is intentionally independent of individual setting consumers. New settings
register their validator here and inherit the same system → organisation → site/location
→ department/team → user semantics, including compliance-floor locks and provenance.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import re
from types import SimpleNamespace
from typing import Any, Literal

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.errors import require
from packages.contracts.schemas import EffectiveHierarchicalSetting, PERMISSIONS, valid_timezone
from packages.domain.time import now

SYSTEM_SCOPE_ID = "system"
ScopeType = Literal["system", "organisation", "site", "location", "department", "team", "user"]
_CANONICAL_SCOPE = {"site": "location", "team": "department"}
_ORDER = ("system", "organisation", "location", "department", "user")
_SETTING_KEY_RE = re.compile(r"^[a-z][a-z0-9_.-]{0,119}$")
# Keep this registry as the single place where a setting becomes part of the
# shared hierarchy. Unknown keys must be registered before they can be stored.
_SETTING_VALIDATORS = {"timezone": valid_timezone, "default_timezone": valid_timezone}
_PUBLIC_SYSTEM_SETTING_KEYS = frozenset({"timezone", "default_timezone"})
_SCOPE_TYPES = frozenset(("system", "organisation", "site", "location", "department", "team", "user"))


@dataclass(frozen=True)
class Scope:
    """A node in the hierarchy. ``organisation_id`` is the tenant owner."""

    scope_type: ScopeType
    scope_id: str | None = None

    @property
    def canonical_type(self) -> str:
        return _CANONICAL_SCOPE.get(self.scope_type, self.scope_type)


def _canonical_scope(scope_type: str) -> str:
    return _CANONICAL_SCOPE.get(scope_type, scope_type)


def validate_setting_value(setting_key: str, value: Any) -> Any:
    """Validate values shared by every writer and resolver.

    Every key is registered before it can be stored. This prevents arbitrary JSON
    from becoming a tenant-visible installation setting by accident.
    """
    require(isinstance(setting_key, str) and _SETTING_KEY_RE.fullmatch(setting_key)
            and setting_key in _SETTING_VALIDATORS, "SETTING_KEY_INVALID", "Unknown setting key", 422)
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
        """Resolve one key for a tenant and optional leaf scopes.

        Explicit ``scopes`` is available for callers with a richer team/site model.
        Convenience IDs are checked against the tenant before any row is considered.
        """
        require(bool(organisation_id), "SETTING_SCOPE_INVALID", "Organisation is required", 422)
        _require_tenant_context(self.db, organisation_id)
        validate_setting_key(setting_key)
        location = _coalesce_alias("site/location", location_id, site_id)
        department = _coalesce_alias("team/department", department_id, team_id)
        identity = _coalesce_alias("identity/user", identity_id, user_id)
        chain = self._scopes(organisation_id, location_id=location,
                             department_id=department, identity_id=identity, scopes=scopes)
        self._validate_scope_ownership(organisation_id, chain)
        tenant_or_safe_system = (
            (m.HierarchicalSetting.organisation_id == organisation_id)
            | ((m.HierarchicalSetting.organisation_id.is_(None))
               & m.HierarchicalSetting.setting_key.in_(_PUBLIC_SYSTEM_SETTING_KEYS))
        )
        rows = list(self.db.scalars(select(m.HierarchicalSetting).where(
            m.HierarchicalSetting.setting_key == setting_key, tenant_or_safe_system)))
        by_scope = {(row.scope_type, row.scope_id): row for row in rows}
        # ``Organisation.timezone`` predates the hierarchy and remains the canonical
        # organisation-level value during the expand phase. Expose it through this
        # resolver so old rows and new hierarchy rows have one effective read path.
        if setting_key == "timezone" and ("organisation", organisation_id) not in by_scope:
            organisation = self.db.get(m.Organisation, organisation_id)
            require(organisation is not None, "SETTING_SCOPE_INVALID", "Organisation not found", 404)
            by_scope[("organisation", organisation_id)] = SimpleNamespace(
                scope_type="organisation", scope_id=organisation_id, value=organisation.timezone,
                state="override", locked_by=None, overridden_at=None)
        current: dict[str, Any] = {
            "setting_key": setting_key, "value": None, "state": "inherit",
            "scope_type": "system", "scope_id": SYSTEM_SCOPE_ID,
            "inherited_from": None, "locked_by": None, "overridden_at": None,
        }
        locked = False
        for scope in chain:
            key = (scope.canonical_type, scope.scope_id or SYSTEM_SCOPE_ID)
            row = by_scope.get(key)
            if row is None or locked:
                continue
            row_state = row.state
            if row_state == "locked" and row.organisation_id is not None and not _active_lock(self.db, row):
                # A retired or missing compliance floor releases the lock while
                # retaining the setting as an ordinary override for auditability.
                row_state = "override"
            if row_state == "inherit":
                continue
            value = validate_setting_value(setting_key, row.value)
            source = f"{row.scope_type}:{row.scope_id}"
            previous_source = f"{current['scope_type']}:{current['scope_id']}"
            current.update(value=value, state=row_state, scope_type=row.scope_type,
                           scope_id=row.scope_id, overridden_at=row.overridden_at,
                           inherited_from=None if previous_source == source else previous_source)
            if row_state == "locked":
                locked = True
                current["locked_by"] = row.locked_by or source
        return EffectiveHierarchicalSetting.model_validate(current)

    def resolve_many(self, organisation_id: str, setting_keys: list[str], **scope_ids) -> dict[str, EffectiveHierarchicalSetting]:
        """Resolve a bounded group of keys through the same tenant and scope checks."""
        return {key: self.resolve(organisation_id, key, **scope_ids) for key in setting_keys}

    def _scopes(self, organisation_id: str, *, location_id: str | None, department_id: str | None,
                identity_id: str | None, scopes: list[Scope] | tuple[Scope, ...] | None) -> list[Scope]:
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
            return chain
        return [Scope("system", SYSTEM_SCOPE_ID), Scope("organisation", organisation_id),
                *([Scope("location", location_id)] if location_id else []),
                *([Scope("department", department_id)] if department_id else []),
                *([Scope("user", identity_id)] if identity_id else [])]

    def _validate_scope_ownership(self, organisation_id: str, chain: list[Scope]) -> None:
        for scope in chain:
            kind, ident = scope.canonical_type, scope.scope_id
            if kind == "system":
                require(ident in (None, SYSTEM_SCOPE_ID), "SETTING_SCOPE_INVALID", "Invalid system scope", 422)
            elif kind == "organisation":
                require(ident == organisation_id and self.db.scalar(select(m.Organisation.id).where(
                    m.Organisation.id == ident)) is not None, "SETTING_SCOPE_INVALID", "Organisation not found", 404)
            elif kind == "department":
                require(self.db.scalar(select(m.Department.id).where(
                    m.Department.id == ident, m.Department.organisation_id == organisation_id)) is not None,
                        "SETTING_SCOPE_INVALID", "Department not found", 404)
            elif kind == "location":
                require(self.db.scalar(select(m.Location.id).join(
                    m.Department, m.Department.id == m.Location.department_id).where(
                        m.Location.id == ident, m.Department.organisation_id == organisation_id)) is not None,
                        "SETTING_SCOPE_INVALID", "Location not found", 404)
            elif kind == "user":
                require(self.db.scalar(select(m.Identity.id).where(
                    m.Identity.id == ident,
                    ((m.Identity.person_id.is_not(None)) & m.Identity.person_id.in_(
                        select(m.Person.id).where(m.Person.organisation_id == organisation_id)))
                    | m.Identity.id.in_(select(m.RoleBinding.identity_id).join(
                        m.Department, m.Department.id == m.RoleBinding.department_id).where(
                            m.Department.organisation_id == organisation_id)))) is not None,
                        "SETTING_SCOPE_INVALID", "User not found", 404)
            else:
                require(False, "SETTING_SCOPE_INVALID", "Unknown hierarchy scope", 422)

        department_ids = [item.scope_id for item in chain if item.canonical_type == "department"]
        location_ids = [item.scope_id for item in chain if item.canonical_type == "location"]
        if department_ids and location_ids:
            require(self.db.scalar(select(m.Location.id).where(
                m.Location.id == location_ids[0], m.Location.department_id == department_ids[0])) is not None,
                    "SETTING_SCOPE_INVALID", "Location is outside the department scope", 422)


def upsert(
    db: Session,
    *,
    organisation_id: str | None,
    scope_type: ScopeType,
    scope_id: str | None,
    setting_key: str,
    value: Any | None,
    state: Literal["inherit", "override", "locked"],
    updated_by: str | None = None,
    reason: str = "Configuration setting changed",
    correlation_id: str | None = None,
    compliance_floor_id: str | None = None,
    audit: bool = True,
) -> m.HierarchicalSetting:
    """Write one setting, enforcing scope ownership and recording department overrides."""
    canonical = _canonical_scope(scope_type)
    validate_setting_key(setting_key)
    ident = SYSTEM_SCOPE_ID if canonical == "system" else scope_id
    require(ident is not None, "SETTING_SCOPE_INVALID", "A tenant setting needs a scope id", 422)
    if canonical == "system":
        require(organisation_id is None, "SETTING_SCOPE_INVALID", "System settings have no organisation", 422)
        require(bool(db.info.get("rota_platform_write")), "SETTING_AUTH_REQUIRED",
                "System settings require the platform write path", 403)
    else:
        require(organisation_id is not None, "SETTING_SCOPE_INVALID", "Tenant settings need an organisation", 422)
        _require_tenant_context(db, organisation_id)
        HierarchicalSettingsResolver(db)._validate_scope_ownership(organisation_id, [Scope(canonical, ident)])
    if state == "inherit":
        value = None
    else:
        value = validate_setting_value(setting_key, value)
    if state == "locked":
        require(canonical == "system" or compliance_floor_id is not None, "SETTING_LOCK_INVALID",
                "Tenant locks require an active compliance floor", 422)
        if compliance_floor_id is not None:
            floor = db.scalar(select(m.OrganisationComplianceFloor).where(
                m.OrganisationComplianceFloor.id == compliance_floor_id,
                m.OrganisationComplianceFloor.organisation_id == organisation_id,
                m.OrganisationComplianceFloor.status == "active"))
            require(floor is not None, "SETTING_LOCK_INVALID",
                    "The compliance floor must be active for this organisation", 422)
    else:
        require(compliance_floor_id is None, "SETTING_LOCK_INVALID",
                "A compliance floor is only valid for a locked setting", 422)
    row = db.scalar(select(m.HierarchicalSetting).where(
        m.HierarchicalSetting.organisation_id == organisation_id,
        m.HierarchicalSetting.scope_type == canonical,
        m.HierarchicalSetting.scope_id == ident,
        m.HierarchicalSetting.setting_key == setting_key).with_for_update())
    platform_lock_change = canonical == "system" and bool(db.info.get("rota_platform_write"))
    if row is not None and row.state == "locked" and _active_lock(db, row) and not platform_lock_change:
        require(state == "locked" and compliance_floor_id == row.compliance_floor_id and value == row.value,
                "SETTING_LOCKED", "An active compliance-floor lock cannot be changed", 409)
    before = None if row is None else {"value": row.value, "state": row.state}
    if row is None:
        row = m.HierarchicalSetting(organisation_id=organisation_id, scope_type=canonical,
                                    scope_id=ident, setting_key=setting_key)
        db.add(row)
    row.value, row.state = value, state
    row.locked_by = f"{canonical}:{ident}" if state == "locked" else None
    row.compliance_floor_id = compliance_floor_id if state == "locked" else None
    row.overridden_at = None if state == "inherit" else now()
    row.updated_by = updated_by
    db.flush()
    if audit and canonical in {"department", "location"} and organisation_id is not None:
        department_id = ident if canonical == "department" else db.scalar(select(m.Location.department_id).where(m.Location.id == ident))
        if department_id and updated_by:
            db.add(m.AuditEvent(department_id=department_id, actor_id=updated_by,
                                action="settings.override", target_id=row.id, reason=reason,
                                correlation_id=correlation_id or m.uid(),
                                detail={"setting_key": setting_key, "scope_type": canonical,
                                        "scope_id": ident, "before": before,
                                        "after": {"value": value, "state": state}}))
    return row


def validate_setting_key(setting_key: str) -> None:
    require(isinstance(setting_key, str) and _SETTING_KEY_RE.fullmatch(setting_key)
            and setting_key in _SETTING_VALIDATORS, "SETTING_KEY_INVALID", "Unknown setting key", 422)


def _coalesce_alias(label: str, primary: str | None, alias: str | None) -> str | None:
    if primary is not None and alias is not None:
        require(primary == alias, "SETTING_SCOPE_INVALID", f"Conflicting {label} identifiers", 422)
    return primary if primary is not None else alias


def platform_upsert(db: Session, **kwargs) -> m.HierarchicalSetting:
    """Explicit platform-only path for installation-wide settings.

    The transaction-local marker is consumed by PostgreSQL RLS. Callers still
    need the platform permission before entering this path.
    """
    require(kwargs.get("organisation_id") is None and _canonical_scope(kwargs.get("scope_type", "")) == "system",
            "SETTING_SCOPE_INVALID", "Platform writes are only for system settings", 422)
    actor = db.info.get("authenticated_actor")
    actor_id = kwargs.get("updated_by")
    require(isinstance(actor, Actor), "SETTING_AUTH_REQUIRED",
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


def _active_lock(db: Session, row: m.HierarchicalSetting) -> bool:
    """Return whether a lock still has an active compliance-floor authority."""
    if row.state != "locked":
        return False
    if row.organisation_id is None:
        return True
    return db.scalar(select(m.OrganisationComplianceFloor.id).where(
        m.OrganisationComplianceFloor.id == row.compliance_floor_id,
        m.OrganisationComplianceFloor.organisation_id == row.organisation_id,
        m.OrganisationComplianceFloor.status == "active")) is not None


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
                      identity_id: str | None = None) -> str:
    """Return the validated effective timezone, retaining UTC as the final safe fallback."""
    result = resolve(db, organisation_id, "timezone", department_id=department_id, identity_id=identity_id)
    return result.value if isinstance(result.value, str) else "UTC"

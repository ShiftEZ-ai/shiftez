"""Tenant-safe hierarchical configuration and its one effective-value resolver.

The resolver is intentionally independent of individual setting consumers. New settings
register their validator here and inherit the same system → organisation → site/location
→ department/team → user semantics, including compliance-floor locks and provenance.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.errors import require
from packages.contracts.schemas import EffectiveHierarchicalSetting, valid_timezone
from packages.domain.time import now

SYSTEM_SCOPE_ID = "system"
ScopeType = Literal["system", "organisation", "site", "location", "department", "team", "user"]
_CANONICAL_SCOPE = {"site": "location", "team": "department"}
_ORDER = ("system", "organisation", "location", "department", "user")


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

    Unknown keys are still JSON values so the foundation can be adopted incrementally.
    Keys with cross-cutting runtime meaning register a strict validator here.
    """
    if setting_key in {"timezone", "default_timezone"}:
        require(isinstance(value, str), "SETTING_VALUE_INVALID", "Timezone must be an IANA timezone", 422)
        try:
            return valid_timezone(value)
        except ValueError:
            require(False, "SETTING_VALUE_INVALID", "Timezone must be an IANA timezone", 422)
    require(_json_value(value), "SETTING_VALUE_INVALID", "Setting value must be JSON", 422)
    return value


def _json_value(value: Any) -> bool:
    if value is None or isinstance(value, (str, int, float, bool)):
        return True
    if isinstance(value, list):
        return all(_json_value(item) for item in value)
    if isinstance(value, dict):
        return all(isinstance(key, str) and _json_value(item) for key, item in value.items())
    return False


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
        require(bool(setting_key), "SETTING_KEY_INVALID", "Setting key is required", 422)
        chain = self._scopes(organisation_id, location_id=location_id or site_id,
                             department_id=department_id or team_id,
                             identity_id=identity_id or user_id, scopes=scopes)
        self._validate_scope_ownership(organisation_id, chain)
        rows = list(self.db.scalars(select(m.HierarchicalSetting).where(
            m.HierarchicalSetting.setting_key == setting_key,
            ((m.HierarchicalSetting.organisation_id == organisation_id)
             | (m.HierarchicalSetting.organisation_id.is_(None))))))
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
            if row.state == "inherit":
                continue
            value = validate_setting_value(setting_key, row.value)
            source = f"{row.scope_type}:{row.scope_id}"
            previous_source = f"{current['scope_type']}:{current['scope_id']}"
            current.update(value=value, state=row.state, scope_type=row.scope_type,
                           scope_id=row.scope_id, overridden_at=row.overridden_at,
                           inherited_from=None if previous_source == source else previous_source)
            if row.state == "locked":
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
            require(chain and chain[0].canonical_type == "system", "SETTING_SCOPE_INVALID",
                    "A hierarchy must start at the system scope", 422)
            require([item.canonical_type for item in chain] == sorted(
                (item.canonical_type for item in chain), key=_ORDER.index),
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
    audit: bool = True,
) -> m.HierarchicalSetting:
    """Write one setting, enforcing scope ownership and recording department overrides."""
    canonical = _canonical_scope(scope_type)
    ident = SYSTEM_SCOPE_ID if canonical == "system" else scope_id
    require(ident is not None, "SETTING_SCOPE_INVALID", "A tenant setting needs a scope id", 422)
    if canonical == "system":
        require(organisation_id is None, "SETTING_SCOPE_INVALID", "System settings have no organisation", 422)
    else:
        require(organisation_id is not None, "SETTING_SCOPE_INVALID", "Tenant settings need an organisation", 422)
        HierarchicalSettingsResolver(db)._validate_scope_ownership(organisation_id, [Scope(canonical, ident)])
    if state == "inherit":
        value = None
    else:
        value = validate_setting_value(setting_key, value)
    row = db.scalar(select(m.HierarchicalSetting).where(
        m.HierarchicalSetting.organisation_id == organisation_id,
        m.HierarchicalSetting.scope_type == canonical,
        m.HierarchicalSetting.scope_id == ident,
        m.HierarchicalSetting.setting_key == setting_key).with_for_update())
    before = None if row is None else {"value": row.value, "state": row.state}
    if row is None:
        row = m.HierarchicalSetting(organisation_id=organisation_id, scope_type=canonical,
                                    scope_id=ident, setting_key=setting_key)
        db.add(row)
    row.value, row.state = value, state
    row.locked_by = f"{canonical}:{ident}" if state == "locked" else None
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


def resolve(db: Session, organisation_id: str, setting_key: str, **scope_ids) -> EffectiveHierarchicalSetting:
    """Small functional entry point for consumers that do not need a resolver object."""
    return HierarchicalSettingsResolver(db).resolve(organisation_id, setting_key, **scope_ids)


def effective_timezone(db: Session, organisation_id: str, *, department_id: str | None = None,
                      identity_id: str | None = None) -> str:
    """Return the validated effective timezone, retaining UTC as the final safe fallback."""
    result = resolve(db, organisation_id, "timezone", department_id=department_id, identity_id=identity_id)
    return result.value if isinstance(result.value, str) else "UTC"

"""Per-organisation feature flags: a missing, invalid or foreign flag is off.

Flags switch optional features only. Safety rules never read them, and a key that names one is refused
(schemas.check_feature_flag_key).
"""
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import has_installation_admin
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from .access import can_edit_organisation_settings
from .audit_log import record_event


def is_feature_enabled(db, organisation_id: str, flag_key: str) -> bool:
    """Read the stored flag now, uncached, so a committed switch-off applies to the next evaluation.

    The unit of work must be bound to this organisation (db.bind_organisation); anything else reads as off, on
    SQLite as under PostgreSQL row security.
    """
    if not organisation_id or db.info.get("rota_organisation_id") != organisation_id:
        return False
    try:
        s.check_feature_flag_key(flag_key)
    except ValueError:
        return False
    F = m.OrganisationFeatureFlag
    return db.scalar(select(F.enabled).where(F.organisation_id == organisation_id, F.flag_key == flag_key)) is True


def _entry(row):
    return record(row, exclude=("organisation_id", "revision"))


def _can_read(db, actor):
    # actor.roles may hold an installation grant from another organisation, so it is checked in this one.
    return actor.permits(*s.PERMISSIONS["feature_flags.read"]) or (
        actor.agent_grant_id is None
        and has_installation_admin(db, actor.identity_id, organisation_id=actor.organisation_id))


def listing(db, actor):
    require(_can_read(db, actor), "FORBIDDEN", "Your current role does not permit this action", 403)
    F = m.OrganisationFeatureFlag
    rows = db.scalars(select(F).where(F.organisation_id == actor.organisation_id).order_by(F.flag_key))
    return {"flags": [_entry(row) for row in rows]}


def change(db, actor, flag_key, value, correlation_id):
    """Set one flag. The last write wins, so a stale page can never block switching a feature off."""
    require(can_edit_organisation_settings(db, actor), "ORGANISATION_ADMIN_REQUIRED",
            f"Changing organisation-wide settings requires the {s.ROLE_LABELS[s.INSTALLATION_ADMIN_ROLE]} role", 403)
    s.check_feature_flag_key(flag_key)
    F = m.OrganisationFeatureFlag
    row = db.scalar(select(F).where(F.organisation_id == actor.organisation_id, F.flag_key == flag_key))
    previous = {"enabled": row.enabled, "note": row.note} if row else {"enabled": False, "note": None}
    moment = m.now()
    if row is None:
        row = F(organisation_id=actor.organisation_id, flag_key=flag_key, created_at=moment)
        db.add(row)
    else:
        row.revision += 1
    row.enabled, row.note, row.updated_by, row.updated_at = value.enabled, value.note, actor.identity_id, moment
    db.flush()
    record_event(db, actor, "feature_flag.update", target_id=row.id, target_label=flag_key,
                 reason=value.note or f"Turned {'on' if value.enabled else 'off'} {flag_key}",
                 changes={"enabled": (previous["enabled"], value.enabled), "note": (previous["note"], value.note)},
                 detail={"organisation_id": actor.organisation_id, "flag_key": flag_key,
                         "previous_enabled": previous["enabled"], "enabled": value.enabled,
                         "previous_note": previous["note"], "note": value.note},
                 correlation_id=correlation_id)
    return _entry(row)

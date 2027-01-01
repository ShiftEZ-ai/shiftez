"""Minimal source facts for a dedicated SIEM worker. No subscription or dispatch authority."""
import hmac
import json

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import purpose_key
from apps.api.db import OrganisationContextError
from apps.api.settings import Settings
from packages.contracts import schemas as s
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE
from packages.domain.time import aware

MAX_BATCH = 500
_IDS = TypeAdapter(tuple[s.ID, ...])


def project_events(db: Session, settings: Settings, *, organisation_id: str, department_id: str,
                   destination_id: str, event_ids: list[str] | tuple[str, ...]) -> dict[str, dict]:
    """Return eligible facts keyed by internal source ID. Only individual values are wire payloads.

    The caller must independently authorise the sources and destination under current export policy.
    The stable destination ID scopes references only. Never expose this as a generic subscription.
    Missing, foreign and ineligible sources are absent from the result.
    """
    if not organisation_id or db.info.get("rota_organisation_id") != organisation_id:
        raise OrganisationContextError("SIEM projection requires the bound organisation")
    if not isinstance(event_ids, (list, tuple)) or len(event_ids) > MAX_BATCH:
        raise ValueError("Invalid SIEM source batch")
    try:
        _IDS.validate_python((organisation_id, department_id, destination_id, *event_ids), strict=True)
    except ValidationError:
        raise ValueError("Invalid SIEM scope or source ID") from None
    if not event_ids:
        return {}

    # Department ownership predates the nullable envelope. Never expand organisation-wide
    # actions into sibling departments, even when an interactive reader could see them.
    e = m.AuditEvent
    query = select(e.id, e.created_at, e.action, e.outcome).join(
        m.Department, m.Department.id == e.department_id
    ).where(
        e.id.in_(event_ids), e.department_id == department_id, m.Department.organisation_id == organisation_id,
        or_(e.organisation_id.is_(None), e.organisation_id == organisation_id),
    )
    key = purpose_key(settings, b"siem-event-reference:v1")
    result = {}
    for row in db.execute(query.execution_options(autoflush=False)):
        # Catalogue membership alone must never make management or delivery receipts recursive.
        if row.action not in AUDIT_ACTION_CATALOGUE or row.action.startswith(
            ("webhook.", "siem.", "audit.siem.", "audit.delivery.", "outbox.")
        ):
            continue
        if row.outcome is not None and row.outcome not in s.AUDIT_OUTCOMES:
            continue
        scope = json.dumps([organisation_id, department_id, destination_id, row.id], separators=(",", ":"))
        result[row.id] = {
            "schema_version": 1,
            "event_reference": hmac.digest(key, scope.encode(), "sha256").hex(),
            "occurred_at": aware(row.created_at).isoformat(),
            "action": row.action,
            "outcome": row.outcome,
        }
    return result

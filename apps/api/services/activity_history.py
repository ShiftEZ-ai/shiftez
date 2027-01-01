"""Activity History queries shared by the desktop explorer and platform operator console.

The explorer is a projection of immutable ``AuditEvent`` rows.  This module keeps its
filters, cursor signing and forwarding settings in one place so the browser never
becomes an authorization boundary.
"""
from __future__ import annotations

import base64
import binascii
import hmac
import json
from datetime import UTC, datetime, time, timedelta
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.auth import department_person, require_permission
from apps.api.errors import require
from apps.api.serialization import json_value, record

from . import audit_log

_CURSOR_VERSION = "v1"
_CURSOR_PURPOSE = b"activity-history-cursor:v1"
_CURSOR_SCOPE = "platform"
_MAX_LIMIT = 100


def _key(settings) -> bytes:
    # Reuse the deployment data key used by the existing JSONL cursor.  Development
    # and test have a deterministic fallback, matching the existing audit contract.
    return hmac.digest(audit_log._export_cursor_key(settings), _CURSOR_PURPOSE, "sha256")


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    if not value or "=" in value:
        raise ValueError
    raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    if _b64(raw) != value:
        raise ValueError
    return raw


def encode_cursor(*, before_at: datetime, before_id: str, organisation_id: str, settings) -> str:
    payload = json.dumps({"a": json_value(before_at), "i": before_id}, separators=(",", ":"), sort_keys=True).encode()
    context = _CURSOR_PURPOSE + b"\0" + organisation_id.encode() + b"\0" + _CURSOR_SCOPE.encode() + b"\0" + payload
    return f"{_CURSOR_VERSION}.{_b64(payload)}.{_b64(hmac.digest(_key(settings), context, 'sha256'))}"


def decode_cursor(token: str, *, organisation_id: str, settings) -> tuple[datetime, str]:
    try:
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _CURSOR_VERSION:
            raise ValueError
        payload = _unb64(parts[1])
        signature = _unb64(parts[2])
        context = _CURSOR_PURPOSE + b"\0" + organisation_id.encode() + b"\0" + _CURSOR_SCOPE.encode() + b"\0" + payload
        if not hmac.compare_digest(signature, hmac.digest(_key(settings), context, "sha256")):
            raise ValueError
        data = json.loads(payload)
        if set(data) != {"a", "i"} or not isinstance(data["a"], str) or not isinstance(data["i"], str):
            raise ValueError
        at = datetime.fromisoformat(data["a"])
        if at.tzinfo is None or not 1 <= len(data["i"]) <= 36:
            raise ValueError
        return at.astimezone(UTC), data["i"]
    except (TypeError, ValueError, UnicodeError, binascii.Error, json.JSONDecodeError):
        require(False, "INVALID_CURSOR", "Invalid or expired activity cursor")
        raise AssertionError


def validate_dates(start, end):
    audit_log.validate_dates(start, end)


def _query(db, actor, *, start=None, end=None, actor_id=None, impersonator_id=None,
           support_grant_id=None, action=(), target_type=None, outcome=None,
           department_id=None, correlation_id=None, cursor=None, limit=_MAX_LIMIT):
    require_permission(actor, "audit.read")
    require(limit >= 1 and limit <= _MAX_LIMIT, "INVALID_LIMIT", "Choose between 1 and 100 rows")
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
    E, D, I = m.AuditEvent, m.Department, m.Identity
    P = aliased(m.Person)
    display = audit_log.actor_display_name(E, P).label("actor_display_name")
    shown_reason = audit_log.masked_reason(E, actor=actor).label("shown_reason")
    query = (select(E, display, shown_reason, D.name.label("department_name"))
             .join(D, D.id == E.department_id)
             .outerjoin(I, I.id == E.actor_id)
             .outerjoin(P, and_(P.id == I.person_id, department_person(actor.organisation_id, actor.department_id, person=P)))
             .where(D.organisation_id == actor.organisation_id, audit_log.read_scope(actor)))
    if department_id:
        query = query.where(E.department_id == department_id)
    if start:
        query = query.where(E.created_at >= datetime.combine(start, time(), zone).astimezone(UTC))
    if end:
        query = query.where(E.created_at < datetime.combine(end + timedelta(days=1), time(), zone).astimezone(UTC))
    if actor_id:
        query = query.where(E.actor_id == actor_id)
    if impersonator_id:
        query = query.where(E.detail["impersonator_id"].as_string() == impersonator_id)
    if support_grant_id:
        query = query.where(E.detail["support_grant_id"].as_string() == support_grant_id)
    if action:
        query = query.where(or_(*(E.action == item for item in action)))
    if target_type:
        query = query.where(or_(E.detail["target_type"].as_string() == target_type,
                                E.action.startswith(target_type + ".", autoescape=True)))
    if outcome:
        query = query.where(or_(E.detail["outcome"].as_string() == outcome,
                                E.action.endswith("." + outcome, autoescape=True)))
    if correlation_id:
        query = query.where(E.correlation_id == correlation_id)
    if cursor:
        at, ident = cursor
        query = query.where(or_(E.created_at < at, and_(E.created_at == at, E.id < ident)))
    return query.order_by(E.created_at.desc(), E.id.desc()).limit(limit + 1), zone


def _project(db, actor, rows):
    events = []
    for event, display, reason, department in rows:
        events.append({**record(event), "reason": reason, "kind": event.action.split(".", 1)[0],
                       "actor_display_name": display, "department": department,
                       "target_label": (event.detail or {}).get("target_label"),
                       "impersonator_id": (event.detail or {}).get("impersonator_id"),
                       "support_grant_id": (event.detail or {}).get("support_grant_id"),
                       "outcome": (event.detail or {}).get("outcome")})
    audit_log.mask_balance_details(db, actor, events)
    audit_log.mask_absence_category(db, actor, events)
    audit_log.bound_input_changes(events)
    # Activity History can span every department in the organisation. Resolve and
    # anonymise each department's subjects through the canonical audit projection
    # so former-staff labels and person fields never expose stored raw details.
    by_department = {}
    for event in events:
        by_department.setdefault(event["department_id"], []).append(event)
    for department_id, department_events in by_department.items():
        audit_log.subjects(db, department_id, department_events)
    return events


def page(db, actor, settings, *, start=None, end=None, actor_id=None, impersonator_id=None,
         support_grant_id=None, action=(), target_type=None, outcome=None, department_id=None,
         correlation_id=None, cursor=None, limit=_MAX_LIMIT):
    query, _zone = _query(db, actor, start=start, end=end, actor_id=actor_id,
                          impersonator_id=impersonator_id, support_grant_id=support_grant_id,
                          action=action, target_type=target_type, outcome=outcome,
                          department_id=department_id, correlation_id=correlation_id,
                          cursor=cursor, limit=limit)
    rows = list(db.execute(query).all())
    has_more = len(rows) > limit
    rows = rows[:limit]
    events = _project(db, actor, rows)
    next_cursor = encode_cursor(before_at=rows[-1][0].created_at, before_id=rows[-1][0].id,
                                organisation_id=actor.organisation_id, settings=settings) if has_more and rows else None
    return {"events": events, "has_more": has_more, "next_cursor": next_cursor, "limit": limit,
            "departments": [{"id": i, "name": n} for i, n in db.execute(
                select(m.Department.id, m.Department.name).where(m.Department.organisation_id == actor.organisation_id)
                .order_by(m.Department.name, m.Department.id)).all()]}


def forwarding(db, actor):
    require_permission(actor, "platform.organisations")
    row = db.scalar(select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == actor.organisation_id))
    value = (row.values or {}).get("audit_forwarding", {}) if row else {}
    return {"enabled": bool(value.get("enabled", False)), "endpoint": value.get("endpoint", ""),
            "format": value.get("format", "jsonl"), "last_test_at": value.get("last_test_at")}


def save_forwarding(db, actor, value):
    require_permission(actor, "platform.organisations")
    endpoint = str(value.get("endpoint", "")).strip()
    enabled = bool(value.get("enabled", False))
    if enabled:
        parsed = urlparse(endpoint)
        require(parsed.scheme == "https" and bool(parsed.netloc), "INVALID_ENDPOINT",
                "Use an HTTPS SIEM endpoint before enabling forwarding")
    require(len(endpoint) <= 2048, "INVALID_ENDPOINT", "The SIEM endpoint is too long")
    row = db.scalar(select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == actor.organisation_id).with_for_update())
    if row is None:
        row = m.OrganisationSettings(organisation_id=actor.organisation_id, values={})
        db.add(row)
    row.values = {**(row.values or {}), "audit_forwarding": {"enabled": enabled, "endpoint": endpoint, "format": "jsonl"}}
    audit_log.record_event(db, actor, "organisation.settings", reason="Updated Activity History forwarding",
                           target_id=actor.organisation_id, detail={"section": "audit_forwarding", "target_type": "organisation"})
    return forwarding(db, actor)

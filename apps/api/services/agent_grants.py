"""Agent grant audit and revocation shared by account and OAuth flows."""
import base64
import binascii
from datetime import datetime, timezone
import hmac
import json

from sqlalchemy import and_, or_, select, update

from apps.api import models as m
from apps.api.data_crypto import configured_data_key
from apps.api.errors import require
from packages.domain.time import aware


_CALL_CURSOR_VERSION = "v1"
_CALL_CURSOR_PURPOSE = b"agent-call-cursor:v1"


def _call_cursor_key(settings):
    key = configured_data_key(settings)
    if key is None:
        require(settings.environment in {"development", "test"}, "AGENT_CALL_CURSOR_UNCONFIGURED",
                "Agent call cursor signing is unavailable; contact the administrator", 503)
        key = b"agent-call-cursor:development:v1"
    return hmac.digest(key, _CALL_CURSOR_PURPOSE, "sha256")


def _b64u_encode(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _b64u_decode(value):
    if not value or "=" in value:
        raise ValueError
    raw = base64.b64decode(value + "=" * (-len(value) % 4), altchars=b"-_", validate=True)
    if _b64u_encode(raw) != value:
        raise ValueError
    return raw


def _call_cursor_mac(key, organisation_id, department_id, payload):
    return hmac.digest(key, _CALL_CURSOR_PURPOSE + b"\x00" + organisation_id.encode()
                      + b"\x00" + department_id.encode() + b"\x00" + payload, "sha256")


def encode_agent_call_cursor(state, organisation_id, department_id, settings):
    payload = json.dumps(state, separators=(",", ":"), sort_keys=True).encode("utf-8")
    signature = _call_cursor_mac(_call_cursor_key(settings), organisation_id, department_id, payload)
    return f"{_CALL_CURSOR_VERSION}.{_b64u_encode(payload)}.{_b64u_encode(signature)}"


def decode_agent_call_cursor(token, organisation_id, department_id, settings, filters):
    try:
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != _CALL_CURSOR_VERSION:
            raise ValueError
        payload_bytes = _b64u_decode(parts[1])
        signature = _b64u_decode(parts[2])
        expected = _call_cursor_mac(_call_cursor_key(settings), organisation_id, department_id, payload_bytes)
        if not hmac.compare_digest(signature, expected):
            raise ValueError
        payload = json.loads(payload_bytes.decode("utf-8"))
        if (not isinstance(payload, dict) or set(payload) != {"v", "filters", "created_at", "id"}
                or payload["v"] != 1 or payload["filters"] != filters
                or not isinstance(payload["created_at"], str) or not isinstance(payload["id"], str)
                or not 1 <= len(payload["id"]) <= 36):
            raise ValueError
        created_at = aware(datetime.fromisoformat(payload["created_at"])).astimezone(timezone.utc)
        return created_at, payload["id"]
    except (TypeError, ValueError, UnicodeError, binascii.Error, json.JSONDecodeError):
        require(False, "INVALID_CURSOR", "Invalid or expired agent call cursor")


def lock_agent_identity(db, identity_id):
    """Fence grant creation and identity-wide revocation before taking any session or person locks."""
    return db.scalar(select(m.Identity.person_id).where(m.Identity.id == identity_id).with_for_update(key_share=True))


def grant_audit(db, grant, action, *, acted_by=None, reason=None, correlation_id=None):
    db.add(m.AuditEvent(department_id=grant.department_id, actor_id=acted_by or grant.identity_id,
                       action="agent_grant." + action, target_id=grant.id, reason=reason or action,
                       detail={"client_id": grant.client_id, "scopes": list(grant.scopes)},
                       correlation_id=correlation_id or db.info.get("correlation_id") or "agent-grant"))


def revoke_grants(db, *filters, action="revoke", acted_by=None, reason=None, correlation_id=None):
    """Revoke current rows and keep one scoped audit event for each actual state change."""
    G = m.AgentGrant
    # Identity-wide and leaver revocations can overlap on grants for a formerly linked person.
    current = select(G.id).where(*filters, G.revoked_at.is_(None)).order_by(G.id).with_for_update(key_share=True)
    grants = list(db.scalars(update(G).where(G.id.in_(current), G.revoked_at.is_(None))
                             .values(revoked_at=m.now(), revision=G.revision + 1).returning(G)))
    for grant in grants:
        grant_audit(db, grant, action, acted_by=acted_by, reason=reason, correlation_id=correlation_id)
    return len(grants)


def revoke_identity_grants(db, identity_id, *, actor=None, correlation_id=None):
    """End all grants for the sign-in, with the caller holding its identity lock."""
    return revoke_grants(db, m.AgentGrant.identity_id == identity_id, acted_by=actor.identity_id if actor else identity_id,
                         reason="Sign-in sessions ended", correlation_id=correlation_id)


def connected(db, actor, settings, *, person_id=None):
    from datetime import timedelta
    from apps.api.auth import require_role
    from .agent_clients import client_host
    from .agent_tokens import grant_limits
    from .person_record import require_person

    if person_id is None:
        require_role(actor, "admin")
    else:
        require_person(db, actor, person_id, readers=("admin",))
    G, C, P = m.AgentGrant, m.AgentClient, m.Person
    department = db.get(m.Department, actor.department_id)
    idle, maximum = grant_limits(department, settings)
    moment = m.now()
    rows = db.execute(select(G, C.name, P.display_name).join(C, C.id == G.client_id)
                      .join(P, (P.id == G.person_id) & (P.organisation_id == G.organisation_id)).where(
        G.organisation_id == actor.organisation_id, G.department_id == actor.department_id,
        G.revoked_at.is_(None), G.last_refresh_at > moment - timedelta(days=idle),
        G.created_at > moment - timedelta(days=maximum), G.person_id == person_id if person_id is not None else True)
        .order_by(G.last_used_at.desc().nulls_last(), G.created_at.desc(), G.id)).all()
    return {"enabled": settings.agent_access_enabled and department.agent_access_enabled, "grants": [
        {"id": row.id, "revision": row.revision, "person_id": row.person_id, "display_name": display_name,
         "client_name": client_name, "client_host": client_host(row.client_id), "scopes": row.scopes,
         "connected_at": row.created_at, "last_used_at": row.last_used_at, "can_revoke": True}
        for row, client_name, display_name in rows]}


def revoke_command(db, actor, command):
    from apps.api.auth import require_role
    from apps.api.errors import require
    from packages.contracts import schemas as s
    from .common import expected

    value = s.Decision.model_validate(command.payload)
    G = m.AgentGrant
    grant = db.scalar(select(G).where(G.id == command.target_id, G.organisation_id == actor.organisation_id,
                                      G.department_id == actor.department_id).with_for_update())
    require(grant is not None, "NOT_FOUND", "Agent connection not found", 404)
    if grant.person_id != actor.person_id:
        require_role(actor, "admin")
    expected(grant, command.expected_revision)
    require(bool(revoke_grants(db, G.id == grant.id, acted_by=actor.identity_id, reason=value.reason)),
            "AGENT_GRANT_REVOKED", "This agent connection has already ended", 409)
    return {"id": grant.id, "revoked": True}


def agent_calls(db, actor, *, offset=0, limit=50, grant_id=None, tool=None, outcome=None, start=None, end=None,
                cursor=None, settings=None):
    """Department- and organisation-scoped read-only metadata for recorded agent tool calls."""
    from datetime import datetime, time as clock, timedelta, timezone
    from zoneinfo import ZoneInfo
    from sqlalchemy import func
    from apps.api.auth import require_permission
    from apps.api.serialization import json_value
    from .agent_clients import client_host
    from .audit_log import validate_dates

    require_permission(actor, "agent_calls.read")
    validate_dates(start, end)
    C, G, CL, I, P = m.AgentCall, m.AgentGrant, m.AgentClient, m.Identity, m.Person
    filters = [
        C.organisation_id == actor.organisation_id,
        G.organisation_id == actor.organisation_id,
        G.department_id == actor.department_id,
    ]
    if grant_id:
        filters.append(C.grant_id == grant_id)
    cleaned_tool = (tool or "").strip()
    if cleaned_tool:
        filters.append(C.tool == cleaned_tool)
    cleaned_outcome = (outcome or "").strip()
    if cleaned_outcome:
        filters.append(C.outcome == cleaned_outcome)
    cursor_filters = {
        "grant_id": grant_id,
        "tool": cleaned_tool or None,
        "outcome": cleaned_outcome or None,
        "from": start.isoformat() if start else None,
        "to": end.isoformat() if end else None,
    }
    if start or end:
        zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
        if start:
            filters.append(C.created_at >= datetime.combine(start, clock(), zone).astimezone(timezone.utc))
        if end:
            filters.append(C.created_at < datetime.combine(end + timedelta(days=1), clock(), zone).astimezone(timezone.utc))
    base = select(C).join(G, (C.grant_id == G.id) & (C.organisation_id == G.organisation_id)).where(*filters)
    total = int(db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    query = select(
            C.id,
            C.created_at,
            C.grant_id,
            C.client_id,
            CL.name.label("client_name"),
            C.tool,
            C.outcome,
            C.correlation_id,
            func.coalesce(P.display_name, I.display_name).label("identity_display_name"),
        ).join(G, (C.grant_id == G.id) & (C.organisation_id == G.organisation_id)) \
        .outerjoin(CL, CL.id == C.client_id) \
        .outerjoin(I, I.id == G.identity_id) \
        .outerjoin(P, (P.id == G.person_id) & (P.organisation_id == G.organisation_id)) \
        .where(*filters)
    if cursor:
        before_at, before_id = decode_agent_call_cursor(
            cursor, actor.organisation_id, actor.department_id, settings, cursor_filters)
        query = query.where(or_(C.created_at < before_at,
                                and_(C.created_at == before_at, C.id < before_id)))
    rows = db.execute(
        query.order_by(C.created_at.desc(), C.id.desc()).offset(offset).limit(limit + 1)
    ).all()
    has_more = len(rows) > limit
    page = rows[:limit]
    next_cursor = None
    if has_more:
        last = page[-1]
        next_cursor = encode_agent_call_cursor(
            {"v": 1, "filters": cursor_filters, "created_at": aware(last.created_at).astimezone(timezone.utc).isoformat(),
             "id": last.id}, actor.organisation_id, actor.department_id, settings)
    return {
        "calls": [
            {
                "id": row.id,
                "created_at": json_value(row.created_at),
                "grant_id": row.grant_id,
                "client_id": row.client_id,
                "client_name": row.client_name or client_host(row.client_id) or row.client_id,
                "client_host": client_host(row.client_id),
                "tool": row.tool,
                "outcome": row.outcome,
                "correlation_id": row.correlation_id,
                "identity_display_name": row.identity_display_name,
            }
            for row in page
        ],
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": has_more,
        "next_cursor": next_cursor,
    }

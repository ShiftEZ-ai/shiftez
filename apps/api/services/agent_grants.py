"""Agent grant audit and revocation shared by account and OAuth flows."""
from sqlalchemy import select, update

from apps.api import models as m


def lock_agent_identity(db, identity_id):
    """Fence grant creation and identity-wide revocation before taking any session or person locks."""
    return db.scalar(select(m.Identity.person_id).where(m.Identity.id == identity_id).with_for_update(key_share=True))


def grant_audit(db, grant, action, *, acted_by=None, reason=None, correlation_id=None, outcome="success"):
    db.add(m.AuditEvent(department_id=grant.department_id, actor_id=acted_by or grant.identity_id,
                       action="agent_grant." + action, target_id=grant.id, reason=reason or action,
                       detail={"client_id": grant.client_id, "scopes": list(grant.scopes),
                               **({"outcome": outcome} if outcome != "success" else {})},
                       correlation_id=correlation_id or db.info.get("correlation_id") or "agent-grant"))


def revoke_grants(db, *filters, action="revoke", acted_by=None, reason=None, correlation_id=None, outcome="success"):
    """Revoke current rows and keep one scoped audit event for each actual state change."""
    G = m.AgentGrant
    # Identity-wide and leaver revocations can overlap on grants for a formerly linked person.
    current = select(G.id).where(*filters, G.revoked_at.is_(None)).order_by(G.id).with_for_update(key_share=True)
    grants = list(db.scalars(update(G).where(G.id.in_(current), G.revoked_at.is_(None))
                             .values(revoked_at=m.now(), revision=G.revision + 1).returning(G)))
    for grant in grants:
        audit_args = dict(acted_by=acted_by, reason=reason, correlation_id=correlation_id)
        # The success outcome is the recorder default. Omitting it keeps compatibility with
        # established recorder replacements while non-success outcomes remain explicit.
        if outcome != "success":
            audit_args["outcome"] = outcome
        grant_audit(db, grant, action, **audit_args)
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


def agent_calls(db, actor, *, offset=0, limit=50, grant_id=None, tool=None, outcome=None, start=None, end=None):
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
    if start or end:
        zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
        if start:
            filters.append(C.created_at >= datetime.combine(start, clock(), zone).astimezone(timezone.utc))
        if end:
            filters.append(C.created_at < datetime.combine(end + timedelta(days=1), clock(), zone).astimezone(timezone.utc))
    base = select(C).join(G, (C.grant_id == G.id) & (C.organisation_id == G.organisation_id)).where(*filters)
    total = int(db.scalar(select(func.count()).select_from(base.subquery())) or 0)
    rows = db.execute(
        select(
            C.id,
            C.created_at,
            C.grant_id,
            C.client_id,
            CL.name.label("client_name"),
            C.tool,
            C.outcome,
            C.correlation_id,
            func.coalesce(P.display_name, I.display_name).label("identity_display_name"),
        )
        .join(G, (C.grant_id == G.id) & (C.organisation_id == G.organisation_id))
        .outerjoin(CL, CL.id == C.client_id)
        .outerjoin(I, I.id == G.identity_id)
        .outerjoin(P, (P.id == G.person_id) & (P.organisation_id == G.organisation_id))
        .where(*filters)
        .order_by(C.created_at.desc(), C.id.desc())
        .offset(offset)
        .limit(limit)
    ).all()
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
            for row in rows
        ],
        "offset": offset,
        "limit": limit,
        "total": total,
        "has_more": offset + len(rows) < total,
    }

"""Support access: a platform operator reads one department, read only, while its organisation's approval lasts.

The operator asks from the console. An administrator there approves, declines or ends it, and never someone about their
own request. Opening an approved request ends the operator's session and starts one in that department; apps/api/auth.py
checks the approval on every request, refuses every change, and gives that session the roles in SUPPORT_ROLES.
"""
from datetime import timedelta

from sqlalchemy import delete, func, or_, select
from sqlalchemy.orm import aliased

from apps.api import live, models as m
from apps.api.auth import SUPPORT_ENDED_MESSAGE, operator_home, replace_session, require_permission, revoke_session
from apps.api.db import bind_organisation
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.time import aware
from apps.api.settings import Settings
from .audit_log import record_event
from . import independence
from .platform_organisations import PERMISSION, _acting_in, _found, _write

G = m.SupportGrant


def state(grant, moment):
    if grant.ended_at is not None:
        return 'ended'
    if grant.expires_at is not None:
        return 'active' if aware(grant.expires_at) > moment else 'expired'
    if grant.decided_at is not None:
        return 'declined'
    return 'pending' if aware(grant.created_at) + timedelta(days=s.SUPPORT_LIMITS['pending_days']) > moment else 'lapsed'


def _views(db, actor, *where):
    asker, decider = aliased(m.Identity), aliased(m.Identity)
    own_identity_ids = {actor.identity_id}
    if actor.person_id:
        own_identity_ids.update(db.scalars(select(m.Identity.id).where(m.Identity.person_id == actor.person_id)))
    moment = m.now()
    rows = db.execute(select(G, m.Department.name, asker.display_name, decider.display_name)
        .join(m.Department, m.Department.id == G.department_id).join(asker, asker.id == G.requested_by)
        .outerjoin(decider, decider.id == G.decided_by).where(*where)
        .order_by(G.created_at.desc(), G.id).limit(s.SUPPORT_LIMITS['rows'])).all()
    return [json_value({'id': grant.id, 'department': department, 'requested_by': requested_by,
                        'mine': grant.requested_by in own_identity_ids, 'reason': grant.reason,
                        'justification': grant.reason, 'ticket': grant.ticket or '',
                        'duration_minutes': grant.duration_minutes or min(grant.hours * 60, s.SUPPORT_LIMITS['minutes']),
                        'scope': grant.scope or 'read_only', 'scoped_actions': grant.scoped_actions or [],
                        'write_enabled': bool(grant.write_enabled),
                        'state': state(grant, moment), 'decided_by': decided_by,
                        **{key: aware(value) if (value := getattr(grant, key)) else None
                           for key in ('created_at', 'decided_at', 'expires_at', 'ended_at')}})
            for grant, department, requested_by, decided_by in rows]


def _in_organisation(organisation_id):
    return G.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == organisation_id))


def platform_view(db, actor, organisation_id):
    """The operator's side. The caller has checked the operator; this transaction is bound to the organisation."""
    require_permission(actor, PERMISSION)
    bind_organisation(db, organisation_id)
    _found(db, organisation_id)
    departments = db.execute(select(m.Department.id, m.Department.name).where(
        m.Department.organisation_id == organisation_id).order_by(m.Department.name, m.Department.id))
    return {'departments': [dict(row._mapping) for row in departments],
            'grants': _views(db, actor, _in_organisation(organisation_id))}


def _reachable(actor):
    """An administrator decides for their department; an installation administrator for the whole organisation."""
    return (_in_organisation(actor.organisation_id) if actor.permits(s.INSTALLATION_ADMIN_ROLE)
            else G.department_id == actor.department_id)


def organisation_view(db, actor):
    require_permission(actor, 'support.decide')
    return {'grants': _views(db, actor, _reachable(actor))}


def waiting_count(actor):
    """How many requests this administrator can answer now, to select beside another count."""
    since = m.now() - timedelta(days=s.SUPPORT_LIMITS['pending_days'])
    own_request = (G.requested_by.not_in(select(m.Identity.id).where(m.Identity.person_id == actor.person_id))
                   if actor.person_id else G.requested_by != actor.identity_id)
    return select(func.count()).select_from(G).where(_reachable(actor), own_request,
        G.decided_at.is_(None), G.ended_at.is_(None), G.created_at > since).scalar_subquery()


def _locked(db, *where):
    grant = db.scalar(select(G).where(*where).with_for_update())
    require(grant is not None, 'NOT_FOUND', 'Support request not found', 404)
    return grant


def _require_state(grant, *allowed):
    now = state(grant, m.now())
    require(now in allowed, 'SUPPORT_STATE', f'This request is {now}. Refresh the page', 409)


def _record(db, actor, grant, verb, reason, correlation_id):
    """Audited in the department it is about, whoever does it."""
    inside = _acting_in(actor, db.get(m.Department, grant.department_id))
    record_event(db, inside, 'support.' + verb, reason=reason, target_id=grant.id, correlation_id=correlation_id,
                 detail={'hours': grant.hours, 'duration_minutes': grant.duration_minutes,
                         'requested_by': grant.requested_by, 'ticket': grant.ticket,
                         'scope': grant.scope, 'write_enabled': bool(grant.write_enabled)})


def _record_support_audit(db, actor, grant, action):
    department = db.get(m.Department, grant.department_id)
    db.add(m.SupportAuditEvent(
        department_id=grant.department_id, support_grant_id=grant.id, action=action,
        operator_id=actor.identity_id, target_org_id=department.organisation_id,
        requester=grant.requested_by, approver=grant.decided_by, opener=grant.opened_by,
        ticket=grant.ticket or '', scope=grant.scope or 'read_only', expiry=grant.expires_at,
        revoker=grant.ended_by, justification=grant.reason))


def _finish(db, actor, grant, reason, correlation_id):
    _require_state(grant, 'pending', 'active')
    grant.ended_at, grant.ended_by, grant.revision = m.now(), actor.identity_id, grant.revision + 1
    for session in db.scalars(select(m.Session).where(m.Session.support_grant_id == grant.id, m.Session.revoked.is_(False))
                              .with_for_update()):
        revoke_session(session)
    identities = select(m.Session.identity_id).where(m.Session.support_grant_id == grant.id)
    db.execute(delete(m.EventStreamLease).where(m.EventStreamLease.identity_id.in_(identities)))
    _record(db, actor, grant, 'end', reason, correlation_id)
    _record_support_audit(db, actor, grant, 'revoke')
    live.signal(db, grant.department_id, scope='access')  # an open page of that session checks itself at once


def request(engine, authorise, organisation_id, value, correlation_id, settings=None):
    settings = settings or Settings.from_env()
    def operation(db, actor):
        require(organisation_id != actor.organisation_id, 'OWN_ORGANISATION',
                'This is your own organisation. Ask an administrator there for a role instead', 409)
        department = db.scalar(select(m.Department).where(m.Department.id == value.department_id,
                                                          m.Department.organisation_id == organisation_id))
        require(department is not None, 'NOT_FOUND', 'Department not found', 404)
        moment = m.now()
        open_now = db.scalars(select(G).where(G.department_id == department.id, G.requested_by == actor.identity_id,
                                              G.ended_at.is_(None), or_(G.decided_at.is_(None), G.expires_at > moment)))
        require(all(state(grant, moment) not in ('pending', 'active') for grant in open_now), 'SUPPORT_OPEN',
                'You already have a request open for this department', 409)
        require(value.duration_minutes <= settings.support_max_minutes,
                'SUPPORT_DURATION', f'Support access can last at most {settings.support_max_minutes} minutes', 422)
        require(value.scope == 'read_only' and not value.scoped_actions and not value.write_enabled,
                'SUPPORT_SCOPE', 'Only read-only support access is enabled', 422)
        grant = G(department_id=department.id, requested_by=actor.identity_id, reason=value.justification,
                  hours=1, duration_minutes=value.duration_minutes, ticket=value.ticket, scope=value.scope,
                  scoped_actions=value.scoped_actions, write_enabled=False)
        db.add(grant)
        db.flush()
        _record(db, actor, grant, 'request', value.justification, correlation_id)
        _record_support_audit(db, actor, grant, 'request')
        live.signal(db, department.id, scope='access')  # an open Home there shows it is waiting
        return {'grants': _views(db, actor, G.id == grant.id)}
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def end_as_operator(engine, authorise, organisation_id, grant_id, reason, correlation_id):
    def operation(db, actor):
        grant = _locked(db, G.id == grant_id, _in_organisation(organisation_id))
        _finish(db, actor, grant, reason, correlation_id)
        return {'grants': _views(db, actor, G.id == grant.id)}
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def open_session(engine, authorise, organisation_id, grant_id, settings, correlation_id):
    """The operator's session ends here and goes on, read only, in the department that approved it."""
    def operation(db, actor):
        grant = _locked(db, G.id == grant_id, _in_organisation(organisation_id), G.requested_by == actor.identity_id)
        _require_state(grant, 'active')
        require(grant.scope == 'read_only' and not grant.write_enabled and not grant.scoped_actions,
                'SUPPORT_SCOPE', 'Support grant scope is invalid', 409)
        require(_found(db, organisation_id).paused_at is None, 'ORGANISATION_STATE',
                'This organisation is paused. Reactivate it first', 409)
        grant.opened_by = actor.identity_id
        values = replace_session(db, actor, grant.department_id, settings, support_grant_id=grant.id)
        _record(db, actor, grant, 'open', grant.reason, correlation_id)
        _record_support_audit(db, actor, grant, 'open')
        return values
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def leave(db, actor, settings, correlation_id):
    """Back to the operator's own department. The approval stays until it expires or someone ends it."""
    require(actor.support_grant_id is not None, 'NOT_IN_SUPPORT', 'You are not using support access', 409)
    home = operator_home(db, actor.identity_id, m.now())
    if home is None:
        session = db.scalar(select(m.Session).where(m.Session.id == actor.session_id).with_for_update())
        if session is not None:
            revoke_session(session, cleanup=False)
        require(False, 'SUPPORT_ENDED', SUPPORT_ENDED_MESSAGE, 401)
    grant = db.get(G, actor.support_grant_id)
    values = replace_session(db, actor, home, settings)
    _record(db, actor, grant, 'leave', grant.reason, correlation_id)
    _record_support_audit(db, actor, grant, 'leave')
    return values


def decide(db, actor, grant_id, decision, reason, correlation_id):
    """An administrator of the organisation approves, declines or ends a request."""
    require_permission(actor, 'support.decide')
    grant = _locked(db, G.id == grant_id, _reachable(actor))
    if decision == 'end':
        _finish(db, actor, grant, reason, correlation_id)
    else:
        require(independence.person_key(db, grant.requested_by) != independence.person_key(db, actor.identity_id),
                'OWN_REQUEST', 'Someone else must decide on your own request', 403)
        _require_state(grant, 'pending')
        moment = m.now()
        grant.decided_by, grant.decided_at, grant.revision = actor.identity_id, moment, grant.revision + 1
        if decision == 'approve':
            minutes = grant.duration_minutes
            require(minutes is not None and s.SUPPORT_LIMITS['minimum_minutes'] <= minutes <= s.SUPPORT_LIMITS['minutes'],
                    'SUPPORT_DURATION', 'Support grant duration is invalid', 409)
            grant.expires_at = moment + timedelta(minutes=minutes)
        _record(db, actor, grant, decision, reason, correlation_id)
        _record_support_audit(db, actor, grant, decision)
    db.flush()
    return {'grants': _views(db, actor, G.id == grant.id)}


def current(db, actor):
    """What the page of a support session says about itself."""
    if actor.support_grant_id is None:
        return None
    return {'expires_at': aware(db.get(G, actor.support_grant_id).expires_at).isoformat()}

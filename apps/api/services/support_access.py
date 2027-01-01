"""Support access: a platform operator reads one department, read only, while its organisation's approval lasts.

The operator asks from the console. An administrator there approves, declines or ends it, and never someone about their
own request. Opening an approved request ends the operator's session and starts one in that department; apps/api/auth.py
checks the approval on every request, refuses every change, and gives that session the roles in SUPPORT_ROLES.
"""
from dataclasses import replace
from datetime import datetime, timedelta

from sqlalchemy import and_, delete, func, literal, or_, select
from sqlalchemy.orm import aliased

from apps.api import live
from apps.api import models as m
from apps.api.auth import (
    SUPPORT_ENDED_MESSAGE,
    operator_home,
    replace_session,
    require_permission,
    revoke_session,
    support_duration,
    support_grant_error,
)
from apps.api.db import bind_organisation
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.time import aware

from . import independence
from .audit_log import record_event
from .platform_cursor import decode as decode_cursor
from .platform_cursor import encode as encode_cursor
from .platform_cursor import name_matches, name_page
from .platform_organisations import PERMISSION, _acting_in, _found, _write

G = m.SupportGrant


def state(grant, moment, settings):
    if grant.ended_at is not None:
        return 'ended'
    if grant.expires_at is not None:
        error = support_grant_error(grant, settings, moment)
        if error == 'SUPPORT_EXPIRED':
            return 'expired'
        return 'invalid' if error else 'active'
    if grant.decided_at is not None:
        return 'declined'
    return 'pending' if aware(grant.created_at) + timedelta(days=s.SUPPORT_LIMITS['pending_days']) > moment else 'lapsed'


def _views(db, actor, *where, redact=False, settings, cursor=None, search='', limit=None, return_page=False):
    asker, decider = aliased(m.Identity), aliased(m.Identity)
    own_identity_ids = {actor.identity_id}
    if actor.person_id:
        own_identity_ids.update(db.scalars(select(m.Identity.id).where(m.Identity.person_id == actor.person_id)))
    moment = m.now()
    limit = limit or s.SUPPORT_LIMITS['rows']
    query = select(G, m.Department.name, literal(None), literal(None)) if redact else select(
        G, m.Department.name, asker.display_name, decider.display_name)
    bound = decode_cursor(cursor, kind='support-grants', search=search, settings=settings)
    if bound:
        stamp, grant_id = bound
        stamp = aware(datetime.fromisoformat(stamp))
        query = query.where(or_(G.created_at < stamp, (G.created_at == stamp) & (G.id < grant_id)))
    query = query.join(m.Department, m.Department.id == G.department_id)
    if not redact:
        query = query.join(asker, asker.id == G.requested_by).outerjoin(decider, decider.id == G.decided_by)
    rows = db.execute(query.where(*where)
        .order_by(G.created_at.desc(), G.id.desc()).limit(limit + 1)).all()
    page, more = rows[:limit], len(rows) > limit
    next_cursor = (encode_cursor(kind='support-grants', search=search,
                                 key=(aware(page[-1][0].created_at).isoformat(), page[-1][0].id), settings=settings)
                   if more and return_page else None)
    views = [json_value({'id': grant.id, 'department': department,
                        'requested_by': None if redact else requested_by,
                        'mine': grant.requested_by in own_identity_ids,
                        'reason': None if redact else grant.reason,
                        'justification': None if redact else grant.reason, 'ticket': None if redact else grant.ticket,
                        'duration_minutes': grant.duration_minutes or min(grant.hours * 60, s.SUPPORT_LIMITS['minutes']),
                        'scope': grant.scope, 'scoped_actions': grant.scoped_actions, 'write_enabled': grant.write_enabled,
                        'state': state(grant, moment, settings), 'decided_by': decided_by,
                        **{key: aware(value) if (value := getattr(grant, key)) else None
                           for key in ('created_at', 'decided_at', 'expires_at', 'ended_at')}})
            for grant, department, requested_by, decided_by in page]
    return (views, next_cursor) if return_page else views


def _in_organisation(organisation_id):
    return G.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == organisation_id))


def _department_page(db, organisation_id, settings, *, search, cursor, limit):
    page, next_cursor = name_page(db, m.Department, kind='support-departments', search=search,
                                  cursor=cursor, limit=limit, settings=settings,
                                  where=(m.Department.organisation_id == organisation_id,))
    return [{'id': row.id, 'name': row.name} for row in page], next_cursor


def platform_view(db, actor, organisation_id, settings, *, search=None, cursor=None, department_cursor=None, limit=None):
    """The operator's side. The caller has checked the operator; this transaction is bound to the organisation."""
    require_permission(actor, PERMISSION)
    bind_organisation(db, organisation_id)
    _found(db, organisation_id)
    search = (search or '').strip()
    require(len(search) <= s.PLATFORM_ORGANISATION_LIMITS['max_search'], 'SEARCH_TOO_LONG', 'Search is too long', 422)
    departments, departments_next_cursor = _department_page(
        db, organisation_id, settings, search=search, cursor=department_cursor, limit=limit or s.SUPPORT_LIMITS['rows'])
    grant_scope = _in_organisation(organisation_id)
    if search:
        grant_scope = and_(grant_scope, G.department_id.in_(select(m.Department.id).where(
            m.Department.organisation_id == organisation_id,
            name_matches(m.Department.name, search))))
    grants, next_cursor = _views(db, actor, grant_scope, redact=True, settings=settings,
                                 cursor=cursor, search=search, limit=limit, return_page=True)
    return {'departments': departments, 'departments_next_cursor': departments_next_cursor,
            'grants': grants, 'next_cursor': next_cursor, 'max_minutes': settings.support_max_minutes}


def _reachable(actor):
    """An administrator decides for their department; an installation administrator for the whole organisation."""
    return (_in_organisation(actor.organisation_id) if actor.permits(s.INSTALLATION_ADMIN_ROLE)
            else G.department_id == actor.department_id)


def organisation_view(db, actor, settings):
    require_permission(actor, 'support.decide')
    return {'grants': _views(db, actor, _reachable(actor), settings=settings)}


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


def _require_state(grant, moment, settings, *allowed):
    now = state(grant, moment, settings)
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


def _finish(db, actor, grant, reason, correlation_id, settings):
    moment = m.now()
    _require_state(grant, moment, settings, 'pending', 'active', 'invalid')
    grant.ended_at, grant.ended_by, grant.revision = moment, actor.identity_id, grant.revision + 1
    for session in db.scalars(select(m.Session).where(m.Session.support_grant_id == grant.id, m.Session.revoked.is_(False))
                              .with_for_update()):
        revoke_session(session)
    identities = select(m.Session.identity_id).where(m.Session.support_grant_id == grant.id)
    db.execute(delete(m.EventStreamLease).where(m.EventStreamLease.identity_id.in_(identities)))
    _record(db, actor, grant, 'end', reason, correlation_id)
    _record_support_audit(db, actor, grant, 'revoke')
    live.signal(db, grant.department_id, scope='access')  # an open page of that session checks itself at once


def request(engine, authorise, organisation_id, value, correlation_id, settings):
    def operation(db, actor):
        require(organisation_id != actor.organisation_id, 'OWN_ORGANISATION',
                'This is your own organisation. Ask an administrator there for a role instead', 409)
        department = db.scalar(select(m.Department).where(m.Department.id == value.department_id,
                                                          m.Department.organisation_id == organisation_id))
        require(department is not None, 'NOT_FOUND', 'Department not found', 404)
        moment = m.now()
        open_now = db.scalars(select(G).where(G.department_id == department.id, G.requested_by == actor.identity_id,
                                              G.ended_at.is_(None), or_(G.decided_at.is_(None), G.expires_at > moment)))
        require(all(state(grant, moment, settings) not in ('pending', 'active', 'invalid') for grant in open_now), 'SUPPORT_OPEN',
                'You already have a request open for this department', 409)
        require(value.duration_minutes <= settings.support_max_minutes,
                'SUPPORT_DURATION', f'Support access can last at most {settings.support_max_minutes} minutes', 422)
        grant = G(department_id=department.id, requested_by=actor.identity_id, reason=value.justification,
                  hours=1, duration_minutes=value.duration_minutes, ticket=value.ticket,
                  scope='read_only', scoped_actions=[], write_enabled=False)
        db.add(grant)
        db.flush()
        _record(db, actor, grant, 'request', value.justification, correlation_id)
        _record_support_audit(db, actor, grant, 'request')
        live.signal(db, department.id, scope='access')  # an open Home there shows it is waiting
        return {'grants': _views(db, actor, G.id == grant.id, redact=True, settings=settings)}
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def end_as_operator(engine, authorise, organisation_id, grant_id, reason, correlation_id, settings):
    def operation(db, actor):
        grant = _locked(db, G.id == grant_id, _in_organisation(organisation_id), G.requested_by == actor.identity_id)
        _finish(db, actor, grant, reason, correlation_id, settings)
        return {'grants': _views(db, actor, G.id == grant.id, redact=True, settings=settings)}
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def _require_safe_grant(grant, settings, moment):
    if error := support_grant_error(grant, settings, moment):
        require(False, error, 'This support request is no longer valid. Ask for access again', 409)


def open_session(engine, authorise, organisation_id, grant_id, settings, correlation_id):
    """The operator's session ends here and goes on, read only, in the department that approved it."""
    def operation(db, actor):
        grant = _locked(db, G.id == grant_id, _in_organisation(organisation_id), G.requested_by == actor.identity_id)
        _require_safe_grant(grant, settings, m.now())
        require(_found(db, organisation_id).paused_at is None, 'ORGANISATION_STATE',
                'This organisation is paused. Reactivate it first', 409)
        grant.opened_by = actor.identity_id
        values = replace_session(db, actor, grant.department_id, settings, support_grant_id=grant.id)
        _record(db, replace(actor, support_grant_id=grant.id), grant, 'open', grant.reason, correlation_id)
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


def decide(db, actor, grant_id, decision, reason, correlation_id, settings):
    """An administrator of the organisation approves, declines or ends a request."""
    require_permission(actor, 'support.decide')
    grant = _locked(db, G.id == grant_id, _reachable(actor))
    if decision == 'end':
        _finish(db, actor, grant, reason, correlation_id, settings)
    else:
        require(independence.person_key(db, grant.requested_by) != independence.person_key(db, actor.identity_id),
                'OWN_REQUEST', 'Someone else must decide on your own request', 403)
        moment = m.now()
        _require_state(grant, moment, settings, 'pending')
        grant.decided_by, grant.decided_at, grant.revision = actor.identity_id, moment, grant.revision + 1
        if decision == 'approve':
            duration = support_duration(grant, settings)
            require(duration is not None, 'SUPPORT_DURATION', 'Request a valid support duration', 409)
            grant.expires_at = moment + duration
            _require_safe_grant(grant, settings, moment)
        _record(db, actor, grant, decision, reason, correlation_id)
        _record_support_audit(db, actor, grant, decision)
    db.flush()
    return {'grants': _views(db, actor, G.id == grant.id, settings=settings)}


def current(db, actor):
    """What the page of a support session says about itself."""
    if actor.support_grant_id is None:
        return None
    return {'expires_at': aware(db.get(G, actor.support_grant_id).expires_at).isoformat()}

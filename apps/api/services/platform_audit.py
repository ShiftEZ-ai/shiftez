"""Operator activity only. Never hydrate a tenant audit row or look up a person's identity."""
import json
from datetime import UTC, datetime, time, timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESSIV
from sqlalchemy import and_, func, or_, select, tuple_

from apps.api import models as m
from apps.api.auth import purpose_key, require_permission
from apps.api.db import bind_organisation, transaction
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.contracts.audit import PLATFORM_ORGANISATION_ACTIONS, PLATFORM_SUPPORT_DIRECT, PLATFORM_SUPPORT_SESSION
from packages.domain.time import aware

from . import platform_cursor
from .audit_log import validate_dates
from .platform_organisations import PERMISSION

E, G = m.AuditEvent, m.SupportGrant


def _organisation_change(db, organisation_id):
    # The checkout writer shares the payment action. Only the operator writer sets the
    # JSON boolean. Casting to boolean also accepts numbers/strings on some databases.
    if db.get_bind().dialect.name == 'sqlite':
        marker = func.json_type(E.detail, '$.platform') == 'true'
    else:
        marker = and_(func.json_typeof(E.detail['platform']) == 'boolean',
                      E.detail['platform'].as_string() == 'true')
    return and_(E.action.in_(PLATFORM_ORGANISATION_ACTIONS), marker,
                E.target_id == organisation_id, E.detail['maintenance'].as_string().is_(None),
                E.detail['provider'].as_string().is_(None),
                E.impersonator_id.is_(None), E.support_grant_id.is_(None))


def _operator_support():
    # An organisation administrator can also end a grant. Only its requester acts
    # for the platform, and only open/leave are attributed to a support session.
    session_action = and_(E.action.in_(PLATFORM_SUPPORT_SESSION),
                          E.impersonator_id == E.actor_id, E.support_grant_id == E.target_id)
    direct_action = and_(E.action.in_(PLATFORM_SUPPORT_DIRECT),
                         E.impersonator_id.is_(None), E.support_grant_id.is_(None))
    grant = select(G.id).where(
        G.id == E.target_id, G.department_id == E.department_id, G.requested_by == E.actor_id,
        or_(E.action != 'support.end', G.ended_by == E.actor_id),
    ).exists()
    return and_(or_(direct_action, session_action), E.detail['requested_by'].as_string() == E.actor_id, grant)


def _events(db, filters):
    org = filters.organisation_id
    # The department owns the event, including before the nullable envelope was added.
    query = select(E.id, E.created_at, E.action, E.actor_id, E.outcome).join(
        m.Department, m.Department.id == E.department_id).where(
        m.Department.organisation_id == org, or_(E.organisation_id.is_(None), E.organisation_id == org),
        E.action.in_(filters.action or s.PLATFORM_AUDIT_ACTIONS),
        or_(_organisation_change(db, org), _operator_support()),
        or_(E.outcome.is_(None), E.outcome.in_(s.AUDIT_OUTCOMES)))
    if filters.outcome:
        query = query.where(E.outcome == filters.outcome)
    if filters.start:
        query = query.where(E.created_at >= datetime.combine(filters.start, time.min, UTC))
    if filters.end:
        query = query.where(E.created_at < datetime.combine(filters.end + timedelta(days=1), time.min, UTC))
    return query


def _page(db, actor, settings, filters):
    # Deterministic authenticated encryption gives a stable per-reader, per-organisation
    # reference. Recovering an actor filter needs neither an identity scan nor a name lookup.
    scope = json.dumps([actor.identity_id, actor.organisation_id, actor.department_id, filters.organisation_id])
    cipher = AESSIV(purpose_key(settings, b'platform-audit-reference:v1'))

    def reference(kind, value):
        return platform_cursor._encode(cipher.encrypt(value.encode(), [scope.encode(), kind]))

    def resolve(kind, value):
        try:
            return cipher.decrypt(platform_cursor._decode(value), [scope.encode(), kind]).decode()
        except (ValueError, InvalidTag):
            raise Problem(422, 'INVALID_REFERENCE', 'Invalid or expired audit reference') from None

    query = _events(db, filters)
    if filters.actor_reference:
        query = query.where(E.actor_id == resolve(b'actor', filters.actor_reference))

    # Sign the same two public fields shown on the last row. Neither the context
    # nor a database identifier is in the cursor's readable payload.
    context = json.dumps([scope, filters.model_dump(mode='json', exclude={'cursor'})], sort_keys=True)
    options = {'kind': 'platform-audit', 'search': context, 'settings': settings}
    bound = platform_cursor.decode(filters.cursor, **options)
    if bound:
        event_ref, stamp = bound
        query = query.where(tuple_(E.created_at, E.id) < (aware(stamp), resolve(b'event', event_ref)))

    rows = db.execute(query.order_by(E.created_at.desc(), E.id.desc()).limit(filters.limit + 1)).all()
    events = [s.PlatformAuditEvent(
        reference=reference(b'event', row.id), created_at=aware(row.created_at), action=row.action,
        actor_reference=reference(b'actor', row.actor_id), outcome=row.outcome,
    ) for row in rows[:filters.limit]]
    cursor = None
    if len(rows) > filters.limit:
        last = events[-1]
        cursor = platform_cursor.encode(key=(last.reference, last.created_at.isoformat()), **options)
    return s.PlatformAuditPage(events=events, next_cursor=cursor)


def listing(engine, authorise, settings, filters: s.PlatformAuditQuery):
    with transaction(engine) as db:
        actor = authorise(db)
        require_permission(actor, PERMISSION)
        require(actor.agent_grant_id is None and actor.support_grant_id is None,
                'FORBIDDEN', 'A direct operator session is required', 403)
    validate_dates(filters.start, filters.end)
    # Authentication already bound its transaction to the operator's home organisation.
    with transaction(engine) as db:
        bind_organisation(db, filters.organisation_id)
        require(db.scalar(select(m.Organisation.id).where(m.Organisation.id == filters.organisation_id)),
                'NOT_FOUND', 'Organisation not found', 404)
        return _page(db, actor, settings, filters)

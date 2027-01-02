"""The platform operator's organisations: list, create, pause and reactivate, and their
invoices and payments. Never their content.

Each change checks the operator again under the writer lock (`authorise`), so two operators cannot pause each other,
then binds its transaction to the organisation it is about and is audited there, where that organisation's own
administrators can read it.
"""
from dataclasses import replace
from types import SimpleNamespace

from sqlalchemy import func, or_, select
from sqlalchemy.orm import defer

from apps.api import live
from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.db import bind_organisation, organisation_engine, retry_write, transaction
from apps.api.errors import require
from apps.api.schema import require_current_schema
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.domain.time import aware, zone_info

from . import billing, invoices
from .audit_log import command_event, record_event
from .departments import is_test_deployment, possible_first_admins
from .organisations import provision
from .platform_cursor import name_matches, name_page, opaque_reference

PERMISSION = 'platform.organisations'
CREATED, PAUSED, REACTIVATED = 'organisation.create', 'organisation.pause', 'organisation.reactivate'
PAYMENT = 'organisation.payment.record'
EVENTS = (CREATED, PAUSED, REACTIVATED, 'account.resend')
WITHOUT_PAUSE_REASON = defer(m.Organisation.paused_reason, raiseload=True)


def _first_admins(db, organisation_ids):
    """Who was invited with each organisation, by organisation id. One made on the host has no such record."""
    from .accounts import account_rows
    created = db.execute(select(m.Department.organisation_id, m.AuditEvent.detail).join(
        m.Department, m.Department.id == m.AuditEvent.department_id).where(
        # The target is the indexed column: the audit log is far larger than the list of organisations.
        m.AuditEvent.action == CREATED, m.AuditEvent.target_id.in_(organisation_ids),
        m.AuditEvent.target_id == m.Department.organisation_id)).all()
    invited = {organisation: detail['first_admin_identity_id'] for organisation, detail in created}
    accounts = account_rows(db, list(invited.values()))
    return {organisation: {'identity_id': ident, 'reference': opaque_reference(ident), **{
                key: accounts[ident][key] for key in ('username', 'accepted_at', 'invite_expires_at')}}
            for organisation, ident in invited.items() if ident in accounts}


def _sign_ins(db, organisations):
    """Count current people and find the last sign-in by an eligible identity in each organisation."""
    from scripts.system_command import MAINTENANCE_ISSUER
    from .access import SWAP_AUTOMATION_ISSUER

    moment = m.now()
    by_day = {}
    for row in organisations:
        if row.paused_at is None:
            day = moment.astimezone(zone_info(row.timezone)).date()
            by_day.setdefault(day, []).append(row.id)
    if not by_day:
        return {}

    # The same live holders as access.live_role_holder, batched by local date for this page.
    D, B = m.Department, m.RoleBinding
    current = or_(*(
        D.organisation_id.in_(ids) & (B.starts_on <= day) & or_(B.ends_on.is_(None), B.ends_on > day)
        for day, ids in by_day.items()))
    eligible = (select(D.organisation_id, B.identity_id, m.Identity.person_id)
                .join(B, B.department_id == D.id).join(m.Identity, m.Identity.id == B.identity_id)
                .outerjoin(m.Account, m.Account.identity_id == B.identity_id)
                .where(current, B.revoked.is_(False), m.Identity.disabled.is_(False),
                       m.Identity.issuer.not_in([SWAP_AUTOMATION_ISSUER, MAINTENANCE_ISSUER]),
                       or_(m.Account.id.is_(None), m.Account.accepted_at.is_not(None))).distinct().cte())
    # One row per identity above. Collapse aliases, keeping each unlinked identity separate.
    people = func.count(eligible.c.person_id.distinct()) + func.count().filter(eligible.c.person_id.is_(None))
    counts = select(eligible.c.organisation_id, people.label('people')).group_by(eligible.c.organisation_id).subquery()

    query = (select(D.organisation_id, counts.c.people, func.max(_latest_sign_in(eligible)).label('last'))
             .join(counts, counts.c.organisation_id == D.organisation_id)
             .group_by(D.organisation_id, counts.c.people))
    return {row.organisation_id: row for row in db.execute(query)}


def _latest_sign_in(eligible):
    """Use the department/action/time index newest first. Session pruning leaves this evidence intact."""
    D, E = m.Department, m.AuditEvent
    identity = E.detail['identity_id'].as_string()
    held = select(eligible.c.identity_id).where(
        eligible.c.organisation_id == D.organisation_id, eligible.c.identity_id == E.actor_id).correlate(D, E)
    # Legacy session events predate the audit envelope. A context switch is not a fresh authentication.
    return (select(E.created_at).where(
        E.department_id == D.id, E.action == 'auth.sign_in', held.exists(),
        E.support_grant_id.is_(None), E.impersonator_id.is_(None),
        or_(E.organisation_id.is_(None), E.organisation_id == D.organisation_id),
        or_(E.outcome.is_(None), E.outcome == 'success'),
        or_(E.target_type.is_(None), E.target_type == 'session'),
        or_(identity.is_(None), identity == E.actor_id),
        E.detail['context_switch'].as_boolean().is_not(True))
        .order_by(E.created_at.desc()).limit(1).correlate(D).scalar_subquery())


def _rows(db, actor, organisations):
    ids = [row.id for row in organisations]
    D = m.Department
    departments = dict(db.execute(select(D.organisation_id, func.count()).where(D.organisation_id.in_(ids))
                                  .group_by(D.organisation_id)).all())
    sign_ins = _sign_ins(db, organisations)
    admins = _first_admins(db, ids)
    return [s.PlatformOrganisation.model_validate(json_value({
        **{key: getattr(row, key) for key in ('id', 'name', 'timezone', 'week_start')},
        # A pause receipt can still have the raw reason in memory. Only the organisation's audit shows it.
        'paused_reason': None,
        **{key: aware(value) if (value := getattr(row, key)) else None for key in ('created_at', 'paused_at')},
        'departments': departments.get(row.id, 0),
        'sign_ins': sign_ins[row.id].people if row.id in sign_ins else 0,
        'last_sign_in_at': aware(sign_ins[row.id].last) if row.id in sign_ins and sign_ins[row.id].last else None,
        'own': row.id == actor.organisation_id,
        'first_admin': {key: value for key, value in admins[row.id].items()
                       if key not in {'identity_id', 'display_name', 'username'}}
                       if row.id in admins else None,
    })) for row in organisations]


def listing(db, actor, settings=None, *, search=None, cursor=None, limit=None):
    require_permission(actor, PERMISSION)
    search = (search or '').strip()
    require(len(search) <= s.PLATFORM_ORGANISATION_LIMITS['max_search'], 'SEARCH_TOO_LONG', 'Search is too long', 422)
    limit = limit or s.PLATFORM_ORGANISATION_LIMITS['page']
    require(1 <= limit <= s.PLATFORM_ORGANISATION_LIMITS['page'], 'INVALID_LIMIT', 'Page size is out of range', 422)
    page, next_cursor = name_page(db, m.Organisation, kind='organisations', search=search, cursor=cursor,
                                  limit=limit, settings=settings, row_loader=WITHOUT_PAUSE_REASON)
    count_query = select(func.count()).select_from(m.Organisation)
    if search:
        count_query = count_query.where(name_matches(m.Organisation.name, search))
    return {'organisations': _rows(db, actor, page), 'total': db.scalar(count_query), 'next_cursor': next_cursor}


def _found(db, organisation_id, *, lock=False):
    query = select(m.Organisation).options(WITHOUT_PAUSE_REASON).where(m.Organisation.id == organisation_id)
    row = db.scalar(query.with_for_update() if lock else query)
    require(row is not None, 'NOT_FOUND', 'Organisation not found', 404)
    return row


def detail(db, actor, organisation_id, settings):
    require_permission(actor, PERMISSION)
    organisation = _found(db, organisation_id)
    E = m.AuditEvent
    first = _first_admins(db, [organisation.id]).get(organisation.id, {}).get('identity_id')
    events = db.execute(select(E.id, E.action, E.created_at)
        .join(m.Department, m.Department.id == E.department_id)
        # Only what happened here: an administrator's own resend to a colleague is not the platform's to read.
        .where(m.Department.organisation_id == organisation.id, E.action.in_(EVENTS),
               or_(E.action != 'account.resend', E.detail['platform'].as_boolean().is_(True) & (E.target_id == first)))
        .order_by(E.created_at.desc(), E.id).limit(s.PLATFORM_ORGANISATION_LIMITS['events']))
    return {'organisation': _rows(db, actor, [organisation])[0], 'pause_billed': invoices.pause_billed(db, organisation),
            'events': [{'id': row.id, 'action': row.action, 'actor': None, 'reason': None,
                        'created_at': aware(row.created_at)} for row in events],
            'department_admins': possible_first_admins(db, actor, settings)
                                 if organisation.id == actor.organisation_id and is_test_deployment(settings) else None}


def _acting_in(actor, department):
    """The operator, for one change inside the organisation it is about. Its session stays with its own."""
    return replace(actor, organisation_id=department.organisation_id, department_id=department.id, person_id=None,
                   roles=frozenset({'admin', s.INSTALLATION_ADMIN_ROLE, *s.SYSTEM_ROLES}))


def _first_department(db, organisation_id):
    return db.scalar(select(m.Department).where(m.Department.organisation_id == organisation_id)
                     .order_by(m.Department.created_at, m.Department.id).limit(1))


def _audit(db, actor_id, department, action, reason, correlation_id, target_id=None, **detail):
    # The affected department owns the event even when the operator signs in elsewhere.
    actor = SimpleNamespace(identity_id=actor_id, department_id=department.id, organisation_id=department.organisation_id)
    record_event(db, actor, action, reason=reason, target_id=target_id or department.organisation_id,
                 detail={**detail, 'platform': True}, correlation_id=correlation_id)


def _write(engine, authorise, organisation_id, operation, correlation_id):
    def run(db):
        require_current_schema(db)
        actor = authorise(db)
        require_permission(actor, PERMISSION)
        if organisation_id is not None:
            bind_organisation(db, organisation_id)
        return operation(db, actor)
    return retry_write(engine, run, context={'correlation_id': correlation_id})


def _changed(db, actor, organisation):
    db.flush()
    return {'organisation': _rows(db, actor, [organisation])[0], 'one_time_link': db.info.pop('one_time_link', None)}


def create(engine, authorise, value, settings, correlation_id):
    def operation(db, actor):
        from .accounts import invite
        db.info.pop('one_time_link', None)  # a retried attempt starts without the last one's link
        made = db.get(m.Organisation, value.id, options=[WITHOUT_PAUSE_REASON])
        if made is not None:
            # The same request again: say what it made, and change nothing.
            bind_organisation(db, made.id)
            maker = db.scalar(select(m.AuditEvent.actor_id).join(
                m.Department, m.Department.id == m.AuditEvent.department_id).where(
                m.Department.organisation_id == made.id, m.AuditEvent.action == CREATED))
            require(maker == actor.identity_id and made.name == value.name, 'ORGANISATION_EXISTS',
                    'Another organisation already uses this id. Start again', 409)
            return _changed(db, actor, made)
        taken = db.scalar(select(m.Organisation.id).where(func.lower(m.Organisation.name) == value.name.lower()).limit(1))
        require(taken is None, 'ORGANISATION_NAME_TAKEN', 'Another organisation already has this name', 409)
        organisation, department = provision(db, organisation_id=value.id, name=value.name, timezone=value.timezone,
                                             week_start=value.week_start, department_name=value.department_name)
        inside = _acting_in(actor, department)
        invited = s.AccountInvite(**value.first_admin.model_dump(), roles=['admin', s.INSTALLATION_ADMIN_ROLE],
                                  reason=value.reason)
        # Last: it also writes the sign-in service, which a later refusal here could not take back.
        result = invite(db, inside, invited, settings)
        db.add(command_event(db, 'account.invite', result, department_id=department.id, actor_id=actor.identity_id,
                             target_id=result['record']['id'], reason=value.reason, correlation_id=correlation_id,
                             detail={'platform': True}))
        _audit(db, actor.identity_id, department, CREATED, value.reason, correlation_id, target_label=organisation.name,
               first_admin_identity_id=result['record']['id'])
        return _changed(db, actor, organisation)
    # Provisioning resolves installation defaults before binding. Replays bind only to the prior result.
    return _write(engine, authorise, None, operation, correlation_id)


def change_state(db, actor_id, organisation_id, paused, reason, correlation_id, *, billed=None, **detail):
    """Pausing refuses sign-ins, sessions, agents and calendar feeds, and holds background work. It deletes nothing.
    Reactivating extends a trial by the days of the pause, and takes those days off a paid plan unless they are `billed`.
    The audit log does not say which: support access reads this event, and no billing."""
    organisation = _found(db, organisation_id, lock=True)
    require((organisation.paused_at is None) == paused, 'ORGANISATION_STATE',
            'This organisation is already ' + ('paused' if paused else 'active'), 409)
    department = _first_department(db, organisation_id)
    if not paused:
        billing.resume(db, SimpleNamespace(identity_id=actor_id, department_id=department.id), organisation, reason)
    organisation.paused_at, organisation.paused_reason, organisation.pause_billed = (
        (m.now(), reason, billed) if paused else (None, None, None))
    _audit(db, actor_id, department, PAUSED if paused else REACTIVATED, reason,
           correlation_id, target_label=organisation.name, **detail)
    # Open pages check their session again at once instead of at the next ping.
    for department_id in db.scalars(select(m.Department.id).where(m.Department.organisation_id == organisation_id)):
        live.signal(db, department_id, scope='access')
    return organisation


def set_paused(engine, authorise, organisation_id, paused, reason, settings, correlation_id, billed=None):
    def operation(db, actor):
        from .auth_configuration import break_glass_to_protect, has_break_glass
        require(organisation_id != actor.organisation_id, 'OWN_ORGANISATION',
                'You are signed in to this organisation, so it cannot be paused here', 409)
        protected = paused and break_glass_to_protect(db, settings)
        organisation = change_state(db, actor.identity_id, organisation_id, paused, reason, correlation_id, billed=billed)
        if protected:
            db.flush()
            require(has_break_glass(db, settings), 'BREAK_GLASS_REQUIRED',
                    'This organisation holds the only administrator who can sign in with a password. '
                    'Give an administrator of another organisation a password account first, then pause it', 409)
        return _changed(db, actor, organisation)
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def entitlements(engine, authorise, organisation_id):
    """Authenticate in the operator's own organisation before opening the target's read snapshot."""
    from .organisation_usage import entitlement_snapshot
    with transaction(engine) as db:
        actor = authorise(db)
        require_permission(actor, PERMISSION)
        require(actor.support_grant_id is None and actor.agent_grant_id is None,
                'FORBIDDEN', 'An operator session is required', 403)
        _found(db, organisation_id)
    with transaction(organisation_engine(engine, organisation_id), snapshot=True) as db:
        return entitlement_snapshot(db, _found(db, organisation_id))


def billing_account(engine, authorise, organisation_id):
    """What one organisation owes and has paid. Read in a transaction of its own, bound to that organisation."""
    with transaction(engine) as db:
        require_permission(authorise(db), PERMISSION)
        _found(db, organisation_id)
    with transaction(organisation_engine(engine, organisation_id)) as db:
        return invoices.account_of(db, _found(db, organisation_id))


def record_payment(engine, authorise, organisation_id, value, correlation_id):
    """Record money the organisation paid outside the app."""
    def operation(db, actor):
        organisation, department = _found(db, organisation_id), _first_department(db, organisation_id)
        invoices.record_payment(db, _acting_in(actor, department), organisation, value)
        # Its own administrators read this event, so it names no amount and no bank reference.
        _audit(db, actor.identity_id, department, PAYMENT, value.reason, correlation_id, target_label=organisation.name)
        db.flush()
        return invoices.account_of(db, organisation)
    return _write(engine, authorise, organisation_id, operation, correlation_id)


def reissue_invitation(engine, authorise, organisation_id, reason, settings, correlation_id):
    """A new link for the first administrator. The earlier one stops working."""
    def operation(db, actor):
        from .accounts import issue_link
        db.info.pop('one_time_link', None)
        organisation = _found(db, organisation_id)
        invited = _first_admins(db, [organisation_id]).get(organisation_id)
        require(invited is not None, 'NO_PLATFORM_INVITATION',
                'This organisation was not set up here. Ask one of its administrators to send the invitation', 409)
        department = _first_department(db, organisation_id)
        identity = db.get(m.Identity, invited['identity_id'])
        require(not identity.disabled, 'IDENTITY_DISABLED', 'This sign-in was disabled by the organisation', 409)
        link = issue_link(db, _acting_in(actor, department), identity.id, 'invite', settings)
        _audit(db, actor.identity_id, department, 'account.resend', reason, correlation_id, target_id=identity.id,
               link_id=link['id'])
        return _changed(db, actor, organisation)
    return _write(engine, authorise, organisation_id, operation, correlation_id)

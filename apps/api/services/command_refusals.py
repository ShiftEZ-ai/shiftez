"""Payload-free refusal evidence, independent of the rolled-back command, settled within one deadline.

The refusal is always the reply. Its audit event is appended and settled within one deadline: the request's, or for
a command without one a single command write budget fixed before the first step. No database step starts after it,
and nothing is deferred past the reply. The append retries only failures that saved nothing (retry_write). An
append that is still not confirmed (a lost commit reply, an unexpected fault) is settled once by its stable event id
in the time left: a stored event is kept and never written again, an absent one is appended once, and the event id
keeps it one even if the first append's commit lands meanwhile (PostgreSQL makes the second insert wait for it).
An event still unconfirmed at the deadline is counted for service health as UNCONFIRMED and logged with its event id
and codes only; it is never reported as recorded.

ponytail: an event unconfirmed at the deadline is evidenced only by this process's fault count and log, and nothing
appends it later (a retry with the same idempotency key appends it once). Durable evidence for it needs either a
store independent of this database within the same budget (none is supported; the outbox shares the database and its
deadline) or a supported bounded path for database work after the deadline (none is identified). Upgrade path:
either one, read by a settlement that runs after the reply or a restart."""
import logging
from uuid import UUID, NAMESPACE_URL, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from apps.api import models as m
from apps.api.db import liveness_write, record_fault
from apps.api.request_context import get_request_context
from apps.api.services.audit_log import support_attribution
from packages.contracts.schemas import ROLE_NAMES

log = logging.getLogger(__name__)

UNCONFIRMED = 'command_refusal_audit_unconfirmed'


def _event(actor, command, error, key, correlation_id):
    from apps.api.commands import logged_command_kind
    kind = logged_command_kind(command.kind)
    # One immutable refusal per actor/key/command/error; duplicate HTTP attempts cannot grow history.
    ident = str(uuid5(NAMESPACE_URL, f'{actor.department_id}:{actor.identity_id}:{key}:{kind}:{error.code}'))
    payload = command.payload or {}
    target = command.target_id or payload.get('workspace_id') or payload.get('identity_id') or payload.get('person_id')
    try:
        target = str(UUID(target)) if isinstance(target, str) else None
    except ValueError:
        target = None
    # Authentication and permission checks can refuse a command before its payload is validated.
    attempted_roles = payload.get('roles')
    if not isinstance(attempted_roles, list):
        attempted_roles = [payload['role']] if payload.get('role') else []
    detail = {'error_code': error.code, 'command_kind': kind, 'status': error.status,
              'target_id': target, 'target_kind': kind.split('.', 1)[0],
              'roles': list(dict.fromkeys(role for role in attempted_roles if role in ROLE_NAMES))}
    if error.audit_target_label:
        detail['target_label'] = error.audit_target_label[:160]
    if isinstance(error.details, dict) and error.details.get('stale_approval'):
        detail['stale_approval'] = True
    special = command.kind == 'department.settings' and command.payload.get('score_check_enabled') is True and error.code == 'FORBIDDEN'
    context = get_request_context()
    event_action = 'department.score_check_refused' if special else 'command.refused'
    target_id = actor.department_id if special else target
    # Refusals are also written by a few legacy/test actors that only expose the pre-envelope identity and
    # department fields.  Keep those writers expand-compatible by omitting unknown optional envelope values.
    # Authenticated actors carry the organisation and support grant, which are required for the new boundary.
    values = dict(id=ident, organisation_id=getattr(actor, 'organisation_id', None), department_id=actor.department_id,
                  actor_id=actor.identity_id, action=event_action, target_type=event_action.split('.', 1)[0],
                  target_id=target_id, outcome='denied',
                  **support_attribution(actor),
                  ip_address=context.ip_address if context else None,
                  user_agent=context.user_agent if context else None,
                  request_id=context.request_id if context else correlation_id,
                  trace_id=context.trace_id if context else correlation_id, schema_version=1,
                  reason='Score-check enablement refused' if special else 'Command refused',
                  detail=({'error_code': error.code} if special else detail),
                  correlation_id=correlation_id)
    # Logged with every outcome: ids and codes only, never the payload, the label or driver text. Not named
    # command_kind: this write is not the refused command's own.
    context = {'audit_event_id': ident, 'refused_command_kind': kind, 'refusal_code': error.code,
               'correlation_id': correlation_id}
    return values, context


def _append(values, *, reconcile=False):
    """One append of the event in a write transaction; whether it stored the event. Reconciling, it first looks the
    event up by its id and writes nothing when it is stored."""
    def operation(db):
        if reconcile and db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.id == values['id'])) is not None:
            return False
        insert = pg_insert if db.get_bind().dialect.name == 'postgresql' else sqlite_insert
        return db.execute(insert(m.AuditEvent).values(**values).on_conflict_do_nothing(
            index_elements=['id']), execution_options={'preserve_rowcount': True}).rowcount == 1
    return operation


def _error_code(failure):
    return getattr(getattr(failure, 'orig', None), 'sqlstate', None) or type(failure).__name__


def record_refusal(engine, actor, command, error, key, correlation_id, *, deadline=None):
    """Append the refusal's audit event and settle it within ``deadline`` (or one command write budget from now);
    whether it is confirmed stored. It never raises for the audit and never works past the deadline (module
    docstring)."""
    if deadline is None:
        from apps.api.services.planning_preparation import write_deadline
        deadline = write_deadline(engine)  # fixed once, so the settlement shares the append's bound
    values, context = _event(actor, command, error, key, correlation_id)
    # This append needs no scheduling writer lock and touches no business/authority state.
    try:
        liveness_write(engine, _append(values), deadline=deadline, context=context)
        return True
    except Exception as failure:
        # Saved or not (DatabaseCommitUnconfirmed, an unexpected fault), or out of time: only a lookup by the event id
        # can tell, and only if time is left (retry_write starts nothing after the deadline).
        first = _error_code(failure)
    try:
        stored = liveness_write(engine, _append(values, reconcile=True), attempts=1, deadline=deadline,
                                context=context)
    except Exception as failure:
        record_fault(UNCONFIRMED, engine=engine)
        log.error(UNCONFIRMED, extra={**context, 'error_code': first, 'settle_error_code': _error_code(failure)})
        return False
    log.info('command_refusal_audit_settled', extra={**context, 'error_code': first,
                                                       'outcome': 'appended' if stored else 'confirmed'})
    return True

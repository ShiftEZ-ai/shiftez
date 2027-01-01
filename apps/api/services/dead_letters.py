"""Tenant-scoped, payload-free inspection and control of terminal worker failures."""
from sqlalchemy import select
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts import schemas as s
from packages.contracts.notification_audiences import TIMED_DUTY_UNCONFIRMED
from packages.domain.time import aware
from . import audit_log
from .common import expected, scoped
from .job_slots import CHECK_NOT_STARTED

DISCARDED = 'OPERATOR_DISCARDED'
OUTBOX_MARKERS = ('dead_letter_reason', 'first_failed_at', 'dead_lettered_at')
SAFE_CODES = {CHECK_NOT_STARTED, 'STALE_INPUTS', 'DATABASE_UNAVAILABLE', 'JOB_FAILED', DISCARDED,
              'SMTP_TIMEOUT', 'SMTP_UNCONFIGURED', 'GRAPH_THROTTLED', 'EMAIL_DELIVERY_ERROR',
              'EMAIL_ADDRESS_MISSING', 'EMAIL_DELIVERY_MISSING', 'PUSH_RATE_LIMITED',
              'PUSH_PROVIDER_UNAVAILABLE', *TIMED_DUTY_UNCONFIRMED.values()}


def visible_outbox():
    """Discard only resolves a failed row. Legacy failures may have no reason."""
    return (m.Outbox.state != 'failed') | m.Outbox.dead_letter_reason.is_distinct_from(DISCARDED)


def mark_job_dead_letter(job, code, *, failed_at):
    """Attach the durable terminal marker before the enclosing failure commit."""
    job.first_failed_at = job.first_failed_at or failed_at
    job.dead_lettered_at = job.dead_lettered_at or failed_at
    job.terminal_failure_code = code


def mark_outbox_failure(row, reason, *, failed_at=None):
    row.dead_lettered_at = failed_at or m.now()
    row.first_failed_at = row.first_failed_at or row.dead_lettered_at
    row.dead_letter_reason = reason


def clear_outbox_failure(row):
    row.first_failed_at = row.dead_lettered_at = row.dead_letter_reason = None


def _record(row):
    job = isinstance(row, m.Job)
    code = row.terminal_failure_code if job else row.dead_letter_reason
    return {
        "id": row.id, "kind": row.kind, **({"status": row.status} if job else {"state": row.state}),
        "error_code": code if code in SAFE_CODES or code is None else "WORKER_FAILURE",
        "attempts": row.attempts, "first_failed_at": json_value(row.first_failed_at),
        "dead_lettered_at": json_value(row.dead_lettered_at), "revision": row.revision,
    }


def _rows(actor, model):
    fields = (model.status, model.terminal_failure_code, model.workspace_id) if model is m.Job else (
        model.state, model.dead_letter_reason, model.last_error, model.next_attempt_at)
    return select(model).where(model.department_id == actor.department_id).options(load_only(
        model.id, model.kind, model.attempts, model.revision, model.first_failed_at, model.dead_lettered_at, *fields))


def list_rows(db, actor, limit):
    require_role(actor, 'operator')

    def failed(model, state, visible):
        query = _rows(actor, model).where(state == 'failed', model.dead_lettered_at.is_not(None),
            visible).order_by(model.dead_lettered_at.desc(), model.id).limit(limit)
        return [_record(row) for row in db.scalars(query)]

    return {"jobs": failed(m.Job, m.Job.status, m.Job.terminal_failure_code.is_distinct_from(DISCARDED)),
            "outbox": failed(m.Outbox, m.Outbox.state, visible_outbox())}


def locked(db, actor, model, item_id, revision):
    row = db.scalar(_rows(actor, model).where(model.id == item_id).with_for_update()
                    .execution_options(populate_existing=True))
    require(row is not None, 'NOT_FOUND', 'Record not found', 404)
    expected(row, revision)
    return row


def retry_outbox(db, actor, row):
    """Shared by the command bus and dead-letter replay, under the same row lock."""
    require(row.state == 'failed' and row.dead_letter_reason != DISCARDED, 'OUTBOX_STATE',
            'Only a failed, undiscarded event can be retried', 409)
    require(row.kind != 'push_test', 'OUTBOX_STATE', 'Legacy test pushes cannot be retried', 409)
    errors = {row.last_error, row.dead_letter_reason}
    require(errors.isdisjoint(TIMED_DUTY_UNCONFIRMED.values()), 'OUTBOX_STATE',
            'The provider may have accepted this alert. Retrying could send it twice', 409)
    if row.kind == 'email':
        if 'GRAPH_THROTTLED' in errors:
            require(aware(row.next_attempt_at) <= m.now(), 'EMAIL_THROTTLED',
                    'Wait for Microsoft Retry-After before retrying this email', 429)
        delivery = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.outbox_id == row.id,
            m.EmailDelivery.department_id == actor.department_id).with_for_update())
        require(delivery and delivery.state in ('failed', 'draft') and delivery.sent_at is None
                and delivery.error_code not in TIMED_DUTY_UNCONFIRMED.values(),
                'OUTBOX_STATE', 'This email cannot be safely retried', 409)
        delivery.state, delivery.error_code = 'queued', None
        delivery.revision += 1
    if row.kind == 'push':
        delivery = db.scalar(select(m.PushDelivery).where(m.PushDelivery.outbox_id == row.id,
            m.PushDelivery.department_id == actor.department_id).with_for_update())
        require(delivery and delivery.accepted_at is None and aware(delivery.expires_at) > m.now()
                and aware(row.next_attempt_at) <= m.now(), 'OUTBOX_STATE', 'This push cannot be safely retried', 409)
        # PushAttempt is unique by delivery and attempt. Preserve the sequence on manual retry.
    else:
        row.attempts = 0
    row.state, row.last_error, row.next_attempt_at = 'queued', None, m.now()
    clear_outbox_failure(row)
    row.revision += 1


def change(db, actor, kind, item_id, action, expected_revision, correlation_id, settings):
    require_role(actor, 'operator')
    require(kind in {'job', 'outbox'}, 'INVALID_KIND', 'Unknown dead-letter kind', 422)
    require(action in {'replay', 'discard'}, 'INVALID_ACTION', 'Unknown dead-letter action', 422)
    row = locked(db, actor, m.Job if kind == 'job' else m.Outbox, item_id, expected_revision)
    require(row.dead_lettered_at is not None and (row.status == 'failed' if kind == 'job' else
            row.state == 'failed' and row.dead_letter_reason != DISCARDED),
            'NOT_DEAD_LETTER', 'Item is not dead-lettered', 409)
    details = {'kind': kind, 'from_revision': row.revision}
    if action == 'discard':
        if kind == 'job':
            row.status, row.terminal_failure_code = 'cancelled', DISCARDED
        else:
            if row.kind == 'push':
                lease = db.get(m.PushTransportLease, row.id, with_for_update=True)
                if lease is not None:
                    require(aware(lease.until) <= m.now(), 'OUTBOX_STATE', 'This push is still in progress', 409)
                    # An expired worker must not send or record a late result over this decision.
                    lease.generation += 1
            row.dead_letter_reason = DISCARDED
        row.revision += 1
    elif kind == 'outbox':
        retry_outbox(db, actor, row)
    else:
        # Only a current validation can be reconstructed without replaying stale inputs or side effects.
        from .jobs import create_job
        require(row.kind == 'validation', 'JOB_REPLAY_UNSAFE', 'Restart this job through its original workflow', 409)
        workspace = scoped(db, m.Workspace, row.workspace_id, actor)
        command = s.Command(kind='job.create', expected_revision=workspace.revision,
                            payload={'kind': row.kind, 'workspace_id': workspace.id})
        details['replacement_id'] = create_job(db, actor, command, settings)['job']['id']
        row.dead_lettered_at = None
        row.revision += 1
    audit_log.record_event(db, actor, 'dead_letter.' + action, target_id=item_id, reason='Operator ' + action,
                           detail=details, correlation_id=correlation_id)
    return {**_record(row), **({'replacement_id': details['replacement_id']} if 'replacement_id' in details else {})}

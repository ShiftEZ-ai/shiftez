"""Tenant-scoped, payload-free inspection and control of terminal worker failures."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import json_value


def mark_job_dead_letter(job, code, *, failed_at):
    """Attach the durable terminal marker before the enclosing failure commit."""
    job.first_failed_at = job.first_failed_at or failed_at
    job.dead_lettered_at = job.dead_lettered_at or failed_at
    job.terminal_failure_code = code


def _job_row(job):
    return {
        "id": job.id, "kind": job.kind, "status": job.status,
        "error_code": job.terminal_failure_code or job.error_code,
        "attempts": job.attempts or 0, "first_failed_at": json_value(job.first_failed_at),
        "dead_lettered_at": json_value(job.dead_lettered_at), "revision": job.revision,
    }


def _outbox_row(event):
    return {
        "id": event.id, "kind": event.kind, "state": event.state,
        "error_code": event.dead_letter_reason or event.last_error,
        "attempts": event.attempts or 0, "first_failed_at": json_value(event.first_failed_at),
        "dead_lettered_at": json_value(event.dead_lettered_at), "revision": event.revision,
    }


def list_rows(db, actor, limit=100):
    """Return only stable IDs and failure metadata. Payloads, addresses, and content never cross this boundary."""
    require_role(actor, 'operator')
    department = actor.department_id
    jobs = list(db.scalars(select(m.Job).where(
        m.Job.department_id == department, m.Job.status == 'failed', m.Job.dead_lettered_at.is_not(None),
        m.Job.terminal_failure_code.is_distinct_from('OPERATOR_DISCARDED'))
        .order_by(m.Job.dead_lettered_at.desc(), m.Job.id).limit(limit)))
    outbox = list(db.scalars(select(m.Outbox).where(
        m.Outbox.department_id == department, m.Outbox.state == 'failed', m.Outbox.dead_lettered_at.is_not(None),
        m.Outbox.dead_letter_reason.is_distinct_from('OPERATOR_DISCARDED'))
        .order_by(m.Outbox.dead_lettered_at.desc(), m.Outbox.id).limit(limit)))
    return {"jobs": [_job_row(row) for row in jobs], "outbox": [_outbox_row(row) for row in outbox]}


def change(db, actor, kind, item_id, action, expected_revision=None):
    require_role(actor, 'operator')
    require(kind in {'job', 'outbox'}, 'INVALID_KIND', 'Unknown dead-letter kind', 422)
    require(action in {'replay', 'discard'}, 'INVALID_ACTION', 'Unknown dead-letter action', 422)
    model = m.Job if kind == 'job' else m.Outbox
    row = db.scalar(select(model).where(model.id == item_id, model.department_id == actor.department_id)
                    .with_for_update())
    require(row is not None, 'NOT_FOUND', 'Dead letter not found', 404)
    require((row.status if kind == 'job' else row.state) == 'failed', 'NOT_DEAD_LETTER',
            'Only a failed item can be changed', 409)
    require(row.dead_lettered_at is not None, 'NOT_DEAD_LETTER', 'Item is not dead-lettered', 409)
    marker = row.terminal_failure_code if kind == 'job' else row.dead_letter_reason
    require(marker != 'OPERATOR_DISCARDED', 'DISCARDED', 'Dead letter was already discarded', 409)
    if expected_revision is not None:
        require(row.revision == expected_revision, 'STALE_REVISION', 'Dead letter changed; refresh and try again', 409)
    if action == 'replay':
        if kind == 'job':
            require(row.kind != 'generation_sequence', 'JOB_REPLAY_UNSAFE',
                    'Sequence jobs must be restarted through their sequence controller', 409)
            require(not db.scalar(select(m.Job.id).where(
                m.Job.workspace_id == row.workspace_id, m.Job.kind == row.kind,
                m.Job.status.in_(['queued', 'running']), m.Job.id != row.id).limit(1)),
                    'JOB_ALREADY_RUNNING', 'This workspace already has a queued or running job of this kind', 409)
        else:
            from packages.contracts.notification_audiences import TIMED_DUTY_UNCONFIRMED
            require(row.last_error not in TIMED_DUTY_UNCONFIRMED.values(), 'OUTBOX_STATE',
                    'The provider may have accepted this alert. Retrying could send it twice', 409)
            if row.kind == 'email' and row.last_error == 'GRAPH_THROTTLED':
                from packages.domain.time import aware
                require(aware(row.next_attempt_at) <= m.now(), 'EMAIL_THROTTLED',
                        'Wait for Microsoft Retry-After before retrying this email', 429)
        row.dead_lettered_at = None
        row.first_failed_at = None
        row.attempts = 0
        if kind == 'job':
            row.status, row.error_code, row.terminal_failure_code = 'queued', None, None
            row.completed_at, row.started_at, row.worker_id = None, None, None
            row.heartbeat_at, row.result, row.progress = None, None, None
            row.resume_state, row.resume_checkpoint = None, None
        else:
            row.state, row.last_error, row.dead_letter_reason = 'queued', None, None
            row.next_attempt_at = m.now()
            if row.kind == 'email':
                delivery = db.scalar(select(m.EmailDelivery).where(m.EmailDelivery.outbox_id == row.id))
                if delivery is not None:
                    delivery.state, delivery.error_code = 'queued', None
                    delivery.revision += 1
    else:
        if kind == 'job':
            row.status, row.terminal_failure_code = 'cancelled', 'OPERATOR_DISCARDED'
            row.completed_at = row.completed_at or m.now()
        else:
            row.dead_letter_reason = 'OPERATOR_DISCARDED'
    row.revision += 1
    return _job_row(row) if kind == 'job' else _outbox_row(row)

"""Durable execution, progress projection, and cancellation for asynchronous bulk changes."""
from collections import deque
from datetime import timedelta
from math import ceil

from sqlalchemy import and_, bindparam, func, or_, select
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.auth import Actor, current_roles
from apps.api.db import DatabaseWriteDeferred, bind_organisation, organisation_engine, retry_write, transaction
from apps.api.errors import Problem, require
from apps.api.services.audit_log import record_event
from packages.contracts import schemas as s
from packages.domain.worker_contract import JOB_LEASE_SECONDS


TERMINAL = frozenset({'completed', 'partial', 'failed', 'cancelled'})
BULK_JOB_ROLES = ('staff', 'coordinator', 'approver', 'credentialer', 'auditor', 'programme_lead', 'operator', 'admin',
                  'installation_admin')


def _job_dict(job: m.BulkJob) -> dict:
    percent = round(job.processed_items * 100 / job.total_items, 1) if job.total_items else 100.0
    return {
        'id': job.id, 'department_id': job.department_id, 'requested_by': job.requested_by,
        'status': job.status, 'total_items': job.total_items, 'processed_items': job.processed_items,
        'changed_items': job.changed_items, 'unchanged_items': job.unchanged_items,
        'failed_items': job.failed_items, 'chunk_size': job.chunk_size,
        'current_chunk': job.current_chunk, 'total_chunks': job.total_chunks,
        'percent': percent, 'cancel_requested': job.cancel_requested,
        'result_summary': job.result_summary, 'error_code': job.error_code,
        'started_at': job.started_at, 'completed_at': job.completed_at,
    }


def _chunk_safe(value: dict, items: list[dict]) -> bool:
    """Only independent row writes can be split from the atomic bulk path."""
    if value.get('leave_import_retractions') is not None:
        return False
    from . import bulk
    try:
        commands = [command for item in items for command in bulk._intended_commands(item, value)]
    except Exception:
        return False
    if not commands:
        return False
    if bulk._impactful(value, items):
        return False
    allowed = ('catalogue.', 'tag.', 'membership.', 'eligibility.', 'grant.', 'availability_pattern.', 'wish.')
    blocked = ('rule.', 'policy.', 'exception.', 'person.workload.', 'person.overtime.', 'calendar.protection.',
               'shift.', 'availability.', 'issues.resolve')
    for item in items:
        if item.get('expected_revision') is not None or (item.get('payload') or {}).get('_bulk_workspace_source'):
            return False
    return all(kind not in s.ALWAYS_MANDATORY_KINDS and kind.startswith(allowed) and not kind.startswith(blocked)
               for kind, _ in commands)


def enqueue_if_needed(db, actor, value: dict, items: list[dict], settings):
    """Return a job reply for a large chunk-safe batch, otherwise ``None``."""
    if db.info.get('bulk_async_worker'):
        return None
    from .bulk_settings import limits
    threshold = limits(db, actor, settings)['bulk_async_threshold']
    if (threshold == 0 or len(items) <= threshold or not _chunk_safe(value, items)
            or value.get('only') is not None or value.get('resolutions')
            or value.get('staged_id') or value.get('undo_of') or value.get('apply_ready_only')):
        return None
    from . import bulk
    for item in items:
        bulk._authorize_item(actor, item, value)
    key = db.info.get('idempotency_key')
    require(isinstance(key, str) and key, 'IDEMPOTENCY_KEY_REQUIRED', 'Every async bulk change needs an Idempotency-Key', 428)
    existing = db.scalar(select(m.BulkJob).where(m.BulkJob.department_id == actor.department_id,
                                                 m.BulkJob.idempotency_key == key))
    if existing:
        require(existing.requested_by == actor.identity_id or actor.permits('admin'),
                'IDEMPOTENCY_CONFLICT', 'This operation key belongs to another requester', 409)
        return _reply(existing)
    chunk_size = limits(db, actor, settings)['bulk_chunk_size']
    payload = dict(value)
    payload.pop('selection', None)
    payload.pop('fingerprint', None)
    payload.pop('expected_fingerprint', None)
    payload['items'] = items
    total_chunks = ceil(len(items) / chunk_size)
    job = m.BulkJob(organisation_id=actor.organisation_id, department_id=actor.department_id,
                    requested_by=actor.identity_id,
                    idempotency_key=key, total_items=len(items), chunk_size=chunk_size,
                    total_chunks=total_chunks, request_payload=payload,
                    expires_at=m.now() + timedelta(days=7), result_summary={'chunks': []})
    db.add(job)
    db.flush()
    return _reply(job)


def _reply(job: m.BulkJob) -> dict:
    return {'async_job': True, 'job': _job_dict(job), 'batch_id': job.id,
            'count': job.total_items, 'item_kinds': [], 'items': [], 'rows': [],
            'counts': {'queued': job.total_items}, 'groups': [], 'warnings': [],
            'staged_count': 0, 'undoable': False}


def list_jobs(db, actor, *, offset=0, limit=100):
    query = select(m.BulkJob).where(m.BulkJob.department_id == actor.department_id)
    if not actor.permits('admin'):
        query = query.where(m.BulkJob.requested_by == actor.identity_id)
    rows = list(db.scalars(query.order_by(m.BulkJob.created_at.desc(), m.BulkJob.id.desc()).offset(offset).limit(limit)))
    return {'items': [_job_dict(row) for row in rows], 'count': len(rows), 'offset': offset, 'limit': limit}


def get_job(db, actor, job_id):
    job = db.scalar(select(m.BulkJob).where(m.BulkJob.id == job_id, m.BulkJob.department_id == actor.department_id))
    require(job is not None and (job.requested_by == actor.identity_id or actor.permits('admin')),
            'NOT_FOUND', 'Bulk job not found', 404)
    return _job_dict(job)


def cancel(db, actor, job_id):
    job = db.scalar(select(m.BulkJob).where(m.BulkJob.id == job_id, m.BulkJob.department_id == actor.department_id)
                    .with_for_update())
    require(job is not None and (job.requested_by == actor.identity_id or actor.permits('admin')),
            'NOT_FOUND', 'Bulk job not found', 404)
    if job.status not in TERMINAL and not job.cancel_requested:
        job.cancel_requested = True
        job.revision += 1
        if hasattr(db, 'add') and hasattr(db, 'info'):
            record_event(db, actor, 'bulk.job.cancel_requested', reason='Asynchronous bulk job cancellation requested',
                         target_id=job.id, detail={'bulk_job_id': job.id, 'status': job.status})
    return _job_dict(job)


def _actor(db, job) -> Actor:
    department = db.get(m.Department, job.department_id)
    identity = db.get(m.Identity, job.requested_by)
    organisation = db.get(m.Organisation, department.organisation_id) if department is not None else None
    require(department is not None and identity is not None and not getattr(identity, 'disabled', False)
            and organisation is not None and organisation.paused_at is None,
            'ACCESS_REVOKED', 'The requester no longer has access', 409)
    from .test_classification import is_test_identity
    is_test = is_test_identity(identity, db) if isinstance(identity, m.Identity) else False
    actor = Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                  current_roles(db, identity.id, department.id), identity.person_id, 'bulk-worker',
                  is_test=is_test)
    db.info['workspace_actor'] = actor
    return actor


def _finish(db, job, actor, status, *, error_code=None):
    job.status, job.error_code, job.completed_at = status, error_code, m.now()
    job.worker_id, job.heartbeat_at = None, None
    job.revision += 1
    if actor is not None:
        record_event(db, actor, f'bulk.job.{status}', reason='Asynchronous bulk job finished', target_id=job.id,
                     outcome='failure' if status in {'failed', 'partial'} else 'success',
                     detail={'bulk_job_id': job.id, 'status': status, 'processed_items': job.processed_items,
                             'changed_items': job.changed_items, 'unchanged_items': job.unchanged_items,
                             'failed_items': job.failed_items})


_ACTIVE_ORGANISATIONS = select(m.Organisation.id).where(m.Organisation.paused_at.is_(None))
_ELIGIBLE = select(m.BulkJob).where(
    m.BulkJob.organisation_id == bindparam('organisation'),
    or_(m.BulkJob.status == 'queued', and_(
        m.BulkJob.status == 'running',
        func.coalesce(m.BulkJob.heartbeat_at, m.BulkJob.started_at) < bindparam('stale_before'))),
    m.BulkJob.expires_at > bindparam('now')).limit(1)
_PROBE = _ELIGIBLE.with_only_columns(m.BulkJob.id)
_CLAIM = (_ELIGIBLE.where(_ACTIVE_ORGANISATIONS.where(m.Organisation.id == bindparam('organisation')).exists())
          .options(load_only(m.BulkJob.id, m.BulkJob.department_id, m.BulkJob.started_at, m.BulkJob.revision))
          .order_by(m.BulkJob.created_at, m.BulkJob.id).with_for_update(skip_locked=True))


def _claim_parameters(organisation_id, now):
    return {'organisation': organisation_id, 'now': now, 'stale_before': now - timedelta(seconds=JOB_LEASE_SECONDS)}


def process_one(engine, settings, worker_id: str, *, stop=None) -> bool:
    """Claim and execute one chunk of one durable bulk job, returning whether work was done."""
    organisation_ids = None
    while organisation_ids is None or organisation_ids:
        if stop is not None and stop.asked.is_set():
            return False
        # Use the discovery transaction for the first probe. Bind each read to exactly one organisation.
        with transaction(engine, write=False) as db:
            if organisation_ids is None:
                organisation_ids = deque(db.scalars(_ACTIVE_ORGANISATIONS))
                if not organisation_ids:
                    return False
            organisation_id = organisation_ids.popleft()
            bind_organisation(db, organisation_id)
            if db.scalar(_PROBE, _claim_parameters(organisation_id, m.now())) is None:
                continue
        if stop is not None and stop.asked.is_set():
            return False
        # Only a hint. Recheck the whole queue and the pause under the writer, with a fresh lease cutoff.
        scoped = organisation_engine(engine, organisation_id)
        with transaction(scoped, write=True, serialize=True) as db:
            now = m.now()
            job = db.scalar(_CLAIM, _claim_parameters(organisation_id, now))
            if stop is not None and stop.asked.is_set():
                return False
            if job is None:
                continue
            job.status, job.worker_id, job.heartbeat_at = 'running', worker_id, now
            job.started_at = job.started_at or now
            job.revision += 1
            job_id, department_id = job.id, job.department_id
        def execute_chunk(db, job_id=job_id, department_id=department_id, organisation_id=organisation_id):
            job = db.scalar(select(m.BulkJob).where(m.BulkJob.id == job_id, m.BulkJob.department_id == department_id)
                            .with_for_update())
            if job is None or job.status != 'running' or job.worker_id != worker_id:
                return True
            organisation = db.get(m.Organisation, organisation_id)
            if organisation is not None and organisation.paused_at is not None:
                job.status, job.worker_id, job.heartbeat_at = 'queued', None, None
                job.revision += 1
                return True
            try:
                actor = _actor(db, job)
            except Problem as error:
                if error.code != 'ACCESS_REVOKED':
                    raise
                job.error_code = 'ACCESS_REVOKED'
                _finish(db, job, None, 'failed', error_code='ACCESS_REVOKED')
                return True
            if not actor.permits('staff', 'coordinator', 'approver', 'credentialer', 'admin', 'programme_lead', 'operator'):
                _finish(db, job, actor, 'failed', error_code='ACCESS_REVOKED')
                return True
            if job.cancel_requested:
                _finish(db, job, actor, 'cancelled')
                return True
            items = list(job.request_payload.get('items', ()))
            start = job.current_chunk * job.chunk_size
            if start >= len(items):
                _finish(db, job, actor, 'completed' if job.failed_items == 0 else 'partial')
                return True
            chunk = items[start:start + job.chunk_size]
            payload = {**job.request_payload, 'items': chunk}
            payload.pop('selection', None)
            from . import bulk
            previous = bulk._copy_preview_metadata(db.info)
            bulk_state = db.info.get('bulk')
            savepoint = db.begin_nested() if hasattr(db, 'begin_nested') else None
            try:
                db.info['bulk_async_worker'] = True
                result = bulk.apply(db, actor, s.Command(kind='bulk.apply', payload=payload), settings)
                rows = result.get('items', ())
                changed = sum(row.get('result') == 'changed' for row in rows)
                failed = sum(row.get('result') in {'refused', 'problem'} for row in rows)
                unchanged = len(rows) - changed - failed
                if savepoint is not None:
                    savepoint.commit()
                job.changed_items += changed
                job.failed_items += failed
                job.unchanged_items += unchanged
            except Exception as error:
                if savepoint is not None:
                    bulk._roll_back_writes(db, savepoint, previous, bulk_state,
                                           None if isinstance(error, DatabaseWriteDeferred) else error)
                if isinstance(error, DatabaseWriteDeferred):
                    raise
                job.failed_items += len(chunk)
                job.error_code = getattr(error, 'code', type(error).__name__)[:80]
            job.processed_items += len(chunk)
            job.current_chunk += 1
            job.heartbeat_at = m.now()
            summary = list((job.result_summary or {}).get('chunks', ()))
            summary.append({'chunk': job.current_chunk, 'processed': len(chunk), 'changed': job.changed_items,
                            'unchanged': job.unchanged_items, 'failed': job.failed_items})
            job.result_summary = {'chunks': summary[-20:], 'undo_count': job.changed_items,
                                 'undo_instructions': 'Review the recorded bulk changes to undo them individually.'}
            if job.cancel_requested:
                _finish(db, job, actor, 'cancelled')
                return True
            if job.processed_items >= job.total_items:
                status = ('completed' if job.failed_items == 0 else
                          'failed' if job.changed_items == 0 and job.unchanged_items == 0 else 'partial')
                _finish(db, job, actor, status,
                        error_code=job.error_code)
                return True
            job.status, job.worker_id, job.heartbeat_at = 'queued', None, None
            job.revision += 1
            return True
        if hasattr(scoped, 'get_execution_options'):
            execute_engine = scoped.execution_options(rota_defer_busy_writer=False)
            retry_write(execute_engine, execute_chunk, context={'bulk_job_id': job_id}, serialize=True)
        else:
            with transaction(scoped, write=True, serialize=True) as db:
                execute_chunk(db)
        return True
    return False

"""Durable execution, progress projection, and cancellation for asynchronous bulk changes."""
from datetime import timedelta
from math import ceil

from sqlalchemy import and_, func, or_, select

from apps.api import models as m
from apps.api.auth import Actor, current_roles
from apps.api.db import bind_organisation, organisation_engine, transaction
from apps.api.errors import require
from apps.api.services.audit_log import record_event
from packages.contracts import schemas as s
from packages.domain.worker_contract import JOB_LEASE_SECONDS


TERMINAL = frozenset({'completed', 'partial', 'failed', 'cancelled'})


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
    """Whole-batch feasibility transitions stay on the established atomic path."""
    kinds = []
    for item in items:
        kinds.extend([item.get('item_kind') or item.get('kind')])
        kinds.extend(change.get('item_kind') or change.get('action') for change in item.get('changes', ()))
    kinds.extend(change.get('item_kind') or change.get('action') for change in value.get('changes', ()))
    return not any(kind and (kind in s.ALWAYS_MANDATORY_KINDS
                             or kind.startswith(('person.workload.', 'person.overtime.', 'calendar.protection.'))
                             or kind in {'policy.activate', 'policy.activate_many', 'policy.retire', 'policy.restore'})
                   for kind in kinds)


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
    return _job_dict(job)


def _actor(db, job) -> Actor:
    department = db.get(m.Department, job.department_id)
    identity = db.get(m.Identity, job.requested_by)
    require(department is not None and identity is not None, 'ACCESS_REVOKED', 'The requester no longer exists', 409)
    return Actor(identity.id, department.id, department.organisation_id, identity.display_name,
                 current_roles(db, identity.id, department.id), identity.person_id, 'bulk-worker')


def _finish(db, job, actor, status, *, error_code=None):
    job.status, job.error_code, job.completed_at = status, error_code, m.now()
    job.worker_id, job.heartbeat_at = None, None
    job.revision += 1
    record_event(db, actor, f'bulk.job.{status}', reason='Asynchronous bulk job finished', target_id=job.id,
                 detail={'bulk_job_id': job.id, 'status': status, 'processed_items': job.processed_items,
                         'changed_items': job.changed_items, 'unchanged_items': job.unchanged_items,
                         'failed_items': job.failed_items})


def process_one(engine, settings, worker_id: str) -> bool:
    """Claim and execute one durable bulk job, returning whether work was done."""
    now = m.now()
    stale = func.coalesce(m.BulkJob.heartbeat_at, m.BulkJob.started_at) < now - timedelta(seconds=JOB_LEASE_SECONDS)
    with transaction(engine, write=True, serialize=False) as db:
        job = db.scalar(select(m.BulkJob).where(
            or_(m.BulkJob.status == 'queued', and_(m.BulkJob.status == 'running', stale)),
            m.BulkJob.expires_at > now).order_by(m.BulkJob.created_at, m.BulkJob.id).with_for_update(skip_locked=True))
        if job is None:
            return False
        department = db.get(m.Department, job.department_id)
        bind_organisation(db, department.organisation_id)
        job.status, job.worker_id, job.heartbeat_at = 'running', worker_id, now
        job.started_at = job.started_at or now
        job.revision += 1
        job_id, department_id = job.id, job.department_id
    scoped = organisation_engine(engine, department.organisation_id)
    while True:
        with transaction(scoped, write=True, serialize=False) as db:
            job = db.scalar(select(m.BulkJob).where(m.BulkJob.id == job_id, m.BulkJob.department_id == department_id)
                            .with_for_update())
            if job is None or job.status != 'running' or job.worker_id != worker_id:
                return True
            actor = _actor(db, job)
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
            try:
                from . import bulk
                db.info['bulk_async_worker'] = True
                result = bulk.apply(db, actor, s.Command(kind='bulk.apply', payload=payload), settings)
                rows = result.get('items', ())
                changed = sum(row.get('result') == 'changed' for row in rows)
                failed = sum(row.get('result') in {'refused', 'problem'} for row in rows)
                unchanged = len(rows) - changed - failed
                job.changed_items += changed
                job.failed_items += failed
                job.unchanged_items += unchanged
            except Exception as error:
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
            if job.processed_items >= job.total_items:
                _finish(db, job, actor, 'completed' if job.failed_items == 0 else 'partial',
                        error_code=job.error_code)
                return True
        # The next transaction commits this chunk before checking cancellation or applying another chunk.

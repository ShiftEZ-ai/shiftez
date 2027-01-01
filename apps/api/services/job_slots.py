"""Shared classification and live-lease counts for worker admission and Operations."""
from datetime import timedelta

from sqlalchemy import and_, case, func, or_, select, update

from apps.api import models as m
from apps.api.models import Job
from packages.domain.worker_contract import JOB_LEASE_SECONDS


INTERACTIVE_KINDS = frozenset({'fill_options', 'planner_preview'})
CHECK_KINDS = frozenset({'validation', 'feasibility', 'swap_audience'})
SHORT_KINDS = INTERACTIVE_KINDS | CHECK_KINDS
# Short checks that still share the heavy-job slot with catalogue proofs.
PROOF_SLOT_KINDS = frozenset({'feasibility', 'swap_audience'})


CHECK_NOT_STARTED = 'CHECK_NOT_STARTED'


def expired_validation(db, now=None):
    """The first claim must precede the heartbeat bound. A recovered lease has already started."""
    from .operations import worker_heartbeat_cutoff
    cutoff = worker_heartbeat_cutoff(db, now or m.now())
    return and_(Job.kind == 'validation', Job.status == 'queued', Job.attempts == 0,
                Job.started_at.is_(None), Job.worker_id.is_(None), Job.heartbeat_at.is_(None),
                Job.created_at <= cutoff)


def reported_job_status(db, now=None):
    # Derive expiry on reads even when there is no worker or connected page to write it.
    return case((expired_validation(db, now), 'failed'), else_=Job.status)


def expire_validation(db, scope, now):
    """Materialise the read state under the writer, guarded against a concurrent first claim."""
    return db.scalar(update(Job).where(scope, expired_validation(db, now)).values(
        status='failed', error_code=CHECK_NOT_STARTED, completed_at=now, progress=None, revision=Job.revision + 1)
        .returning(Job.id).execution_options(synchronize_session='fetch'))


def expired_lease(now, *, seconds=JOB_LEASE_SECONDS):
    lease_started = func.coalesce(Job.heartbeat_at, Job.started_at)
    # A running row without either lease marker is an orphan from a partial
    # claim. It must be recoverable instead of occupying a slot forever.
    return or_(lease_started.is_(None), lease_started < now - timedelta(seconds=seconds))


def active_slot_counts(now, *, department_id=None):
    short = Job.kind.in_(SHORT_KINDS)
    query = select(func.count().filter(short).label('interactive'),
                   func.count().filter(~short).label('long_solve'),
                   func.count().filter(Job.kind.in_(CHECK_KINDS)).label('checks')).select_from(Job).where(
        Job.status == 'running', expired_lease(now).is_not(True))
    if department_id is not None:
        query = query.where(Job.department_id == department_id)
    return query


def check_slot_limit(settings):
    """Checks running at once. A single slot is shared. With two or more, checks leave capacity for a candidate job."""
    return max(1, settings.worker_interactive_slots - 1)


def queued_job_admission(now, settings):
    """The read-side poll and the serialized claim use the same admission limits."""
    short = Job.kind.in_(SHORT_KINDS)
    slots = active_slot_counts(now).cte('active_worker_slots')
    check_limit = check_slot_limit(settings)
    interactive_open = select(slots.c.interactive < settings.worker_interactive_slots).scalar_subquery()
    long_solve_open = select(slots.c.long_solve < settings.worker_long_solve_slots).scalar_subquery()
    check_open = select(slots.c.checks < check_limit).scalar_subquery()
    # Catalogue proofs retain exclusive use of the shared heavy-job slot.
    proof_slot = or_(~short, Job.kind.in_(PROOF_SLOT_KINDS))
    live_proof_slot = select(Job.id).where(proof_slot, Job.status == 'running',
                                          expired_lease(now).is_not(True)).correlate(None)
    return and_(Job.status == 'queued', or_(~short, interactive_open), or_(short, long_solve_open),
                or_(Job.kind.not_in(CHECK_KINDS), check_open),
                or_(~proof_slot, ~live_proof_slot.where(Job.kind == 'catalogue_proof').exists()),
                or_(Job.kind != 'catalogue_proof', ~live_proof_slot.exists()))

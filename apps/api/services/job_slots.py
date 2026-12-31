"""Shared classification and live-lease counts for worker admission and Operations."""
from collections.abc import Iterable, Mapping
from datetime import timedelta

from pydantic import ValidationError
from sqlalchemy import and_, case, func, or_, select, update

from apps.api import models as m
from apps.api.errors import require
from apps.api.models import Job
from packages.contracts.schemas import WorkerFairSharePolicy
from packages.domain.worker_contract import JOB_LEASE_SECONDS
from packages.domain.time import aware


INTERACTIVE_KINDS = frozenset({'fill_options', 'planner_preview'})
CHECK_KINDS = frozenset({'validation', 'feasibility', 'swap_audience'})
SHORT_KINDS = INTERACTIVE_KINDS | CHECK_KINDS
# A linked scheduling sequence is a durable coordinator for one child generation job. The child reserves the
# organisation's heavy slot, so counting the wrapper as a second heavy row would make a cap of one self-block.
SEQUENCE_KIND = 'generation_sequence'
COUNTED_HEAVY_EXCLUDED_KINDS = SHORT_KINDS | {SEQUENCE_KIND}
# Short checks that still share the heavy-job slot with catalogue proofs.
PROOF_SLOT_KINDS = frozenset({'feasibility', 'swap_audience'})
STARVATION_SECONDS = 30
WORKER_FAIR_SHARE_KEY = 'worker_fair_share'
DEFAULT_WORKER_FAIR_SHARE = WorkerFairSharePolicy()


CHECK_NOT_STARTED = 'CHECK_NOT_STARTED'


def is_heavy_kind(kind):
    """Long-running worker work is everything outside the explicitly short, responsive lane."""
    return kind not in SHORT_KINDS


def organisation_worker_policy(db, organisation_id):
    """Load one validated tenant policy from the existing sparse settings row.

    A stale row from an older release, or a hand-edited invalid row, falls back to the bounded safe defaults. This keeps
    admission fail-closed while the settings command remains the write-time validator and audit trail.
    """
    row = db.scalar(select(m.OrganisationSettings.values).where(
        m.OrganisationSettings.organisation_id == organisation_id))
    return worker_policy_from_values(row)


def worker_policy_from_values(values):
    """Validate a sparse settings payload without another database read."""
    raw = values.get(WORKER_FAIR_SHARE_KEY) if isinstance(values, Mapping) else None
    try:
        return WorkerFairSharePolicy.model_validate(raw or {})
    except ValidationError:
        return DEFAULT_WORKER_FAIR_SHARE


def heavy_job_counts(db, organisation_id, now=None):
    """Return queued and live heavy-job counts for one organisation in one grouped query."""
    grouped = _heavy_job_usage(db, organisation_id, now or m.now())
    return {status: grouped.get(status, (0, None))[0] for status in ('queued', 'running')}


def _heavy_job_usage(db, organisation_id, now):
    rows = db.execute(select(Job.status, func.count(), func.min(Job.created_at)).join(
        m.Department, m.Department.id == Job.department_id).where(
            m.Department.organisation_id == organisation_id,
            or_(and_(Job.status == 'queued', ~Job.kind.in_(COUNTED_HEAVY_EXCLUDED_KINDS)),
                and_(Job.status == 'running', ~Job.kind.in_(SHORT_KINDS), expired_lease(now).is_not(True)))).group_by(Job.status)).all()
    return {status: (count, oldest) for status, count, oldest in rows}


def require_heavy_queue_room(db, department_id):
    admission = heavy_queue_admission(db, department_id)
    require(admission['allowed'], 'HEAVY_QUEUE_CAP',
            'This organisation has reached its heavy-job queue limit. Wait for a run to finish or ask an operator to raise the limit.',
            429, {key: admission[key] for key in ('queued', 'queued_cap', 'running', 'running_cap')})


def heavy_queue_admission(db, department_id):
    """Describe whether a new heavy job may enter its organisation's queue."""
    organisation_id = db.scalar(select(m.Department.organisation_id).where(m.Department.id == department_id))
    if organisation_id is None:
        return {'allowed': False, 'organisation_id': None, 'queued': 0, 'running': 0,
                'queued_cap': DEFAULT_WORKER_FAIR_SHARE.heavy_queued_cap,
                'running_cap': DEFAULT_WORKER_FAIR_SHARE.heavy_running_cap}
    # The organisation row is the short, tenant-scoped admission lock. It closes the read-then-insert race when two
    # commands enqueue the last available heavy slot at the same time.
    db.execute(select(m.Organisation.id).where(m.Organisation.id == organisation_id).with_for_update()).scalar_one()
    policy = organisation_worker_policy(db, organisation_id)
    counts = heavy_job_counts(db, organisation_id)
    return {'allowed': heavy_queue_allowed(counts, policy),
            'organisation_id': organisation_id, **counts,
            'queued_cap': policy.heavy_queued_cap, 'running_cap': policy.heavy_running_cap}


def heavy_queue_allowed(counts: Mapping[str, int], policy: WorkerFairSharePolicy) -> bool:
    """Whether one more heavy row can be queued under a validated tenant policy."""
    return counts.get('queued', 0) < policy.heavy_queued_cap


def organisation_heavy_usage(db, organisation_id, now=None):
    """Return payload-free usage for the existing operator Operations aggregate."""
    now = now or m.now()
    grouped = _heavy_job_usage(db, organisation_id, now)
    policy = organisation_worker_policy(db, organisation_id)
    oldest = grouped.get('queued', (0, None))[1]
    age = None if oldest is None else round(max(0, (now - aware(oldest)).total_seconds()), 3)
    return {'queued': grouped.get('queued', (0, None))[0], 'running': grouped.get('running', (0, None))[0],
            'oldest_queued_age_seconds': age, 'queued_cap': policy.heavy_queued_cap,
            'running_cap': policy.heavy_running_cap, 'weight': policy.weight}


def fair_share_pick(candidates: Iterable[Mapping], policies: Mapping[str, WorkerFairSharePolicy], running: Mapping[str, int],
                    state: dict, now, *, starvation_seconds=STARVATION_SECONDS):
    """Pick one heavy candidate using weighted deficit round-robin with bounded aging.

    ``candidates`` contains only rows that passed global slot admission. The per-organisation running cap is applied
    here, and the mutable ``state`` is process-local like the existing edit-check alternation. Queue age contributes a
    bounded bonus so a quiet tenant cannot wait behind an endlessly busy tenant, including after a worker restart.
    """
    grouped = {}
    for candidate in candidates:
        organisation_id = candidate['organisation_id']
        policy = policies.get(organisation_id, DEFAULT_WORKER_FAIR_SHARE)
        if running.get(organisation_id, 0) >= policy.heavy_running_cap:
            continue
        grouped.setdefault(organisation_id, []).append(candidate)
    if not grouped:
        return None
    deficits = state.setdefault('deficits', {})
    total_weight = sum(policies.get(org, DEFAULT_WORKER_FAIR_SHARE).weight for org in grouped)
    for organisation_id in grouped:
        policy = policies.get(organisation_id, DEFAULT_WORKER_FAIR_SHARE)
        deficits[organisation_id] = deficits.get(organisation_id, 0) + policy.weight

    def oldest(rows):
        return min(rows, key=lambda row: (row['created_at'], row.get('job_id', '')))

    scored = []
    for organisation_id, rows in grouped.items():
        first = oldest(rows)
        age = max(0, (now - first['created_at']).total_seconds())
        age_bonus = min(1.0, age / starvation_seconds) if starvation_seconds else 1.0
        scored.append((deficits[organisation_id] + age_bonus, age, organisation_id, first))
    # Stable organisation-id tie breaking makes unequal synthetic workloads deterministic across databases.
    _score, _age, organisation_id, selected = max(scored, key=lambda item: (item[0], item[1], item[2]))
    deficits[organisation_id] -= total_weight
    state['last_organisation_id'] = organisation_id
    return selected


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
    return func.coalesce(Job.heartbeat_at, Job.started_at) < now - timedelta(seconds=seconds)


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

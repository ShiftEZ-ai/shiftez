"""Keep only the current generation's private, disposable preparation and hint."""
from datetime import timedelta
from math import isfinite

from sqlalchemy import Text, and_, case, cast, delete, exists, func, null, or_, select, update
from sqlalchemy.orm import aliased, load_only

from apps.api import models as m
from apps.api.auth import current_roles
from apps.api.services import hand_over
from apps.api.services.job_usage import retain_usage
from apps.api.serialization import CANDIDATE_EVIDENCE_REF, valid_diagnostic, valid_result_shape
from packages.contracts.schemas import AUTO_SCHEDULE_LIMITS
from packages.domain.generation_outcome import GENERATION_RUN_ERROR_RESULTS
from packages.domain.input_manifest import digest
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_MAX_ATTEMPTS


RESUMABLE_GENERATION_RESULTS = frozenset({'needs_more_time', 'unknown_time_limit'})
RESUMABLE_GENERATION_STOP_REASONS = frozenset({'time_limit', 'plateau', 'target_gap', 'target_score', 'stop_by', 'slice_limit', 'operator_stop'})
# The worker was lost: once, or on every attempt the job has.
WORKER_LOST_CODES = ('WORKER_LEASE_EXPIRED', 'WORKER_ATTEMPTS_USED')
RECOVERABLE_RUN_FAILURES = frozenset({*WORKER_LOST_CODES, 'STALE_INPUTS', 'ACCESS_REVOKED'})


def generation_resume_days(db):
    from apps.api.settings import Settings
    return (db.get_bind().get_execution_options().get('rota_write_settings') or Settings.from_env()).generation_resume_days


def damaged_generation_result(result):
    """Check saved evidence before recovery, including fields omitted from public projections."""
    if result is None:
        return False
    if not valid_result_shape(result) or not isinstance(result.get('status'), str):
        return True
    if CANDIDATE_EVIDENCE_REF in result and 'candidate_evidence' in result:
        return True
    if result.get('continuation') is not None and not valid_continuation(result['continuation']):
        return True
    stop = result.get('search_stop') or {}
    if not valid_search_seconds(stop.get('search_seconds', 0)) or not valid_search_seconds(
            result.get('search_elapsed_seconds', 0)):
        return True
    if 'warnings' in result and not isinstance(result['warnings'], list):
        return True
    return False


def damaged_checkpoint(checkpoint):
    """Check the overlay separately so saving a hint need not read the immutable model."""
    if checkpoint is None:
        return False
    if not isinstance(checkpoint, dict):
        return True
    for witness in (checkpoint, checkpoint.get('confirmed')):
        if witness is None:
            continue
        if not isinstance(witness, dict):
            return True
        conflict, result = witness.get('strict_conflict'), witness.get('result')
        if conflict is not None and not valid_diagnostic(conflict):
            return True
        if damaged_generation_result(result):
            return True
    return False


def damaged_generation_resume(job):
    if damaged_generation_result(job.result):
        return True
    result = job.result or {}
    if result and job.kind == 'generation':
        from .jobs import frozen_toolchain_stale
        from packages.domain.generation import scheduler_version_stale
        snapshot = job.input_snapshot
        if not isinstance(snapshot, dict):
            return True
        if snapshot.get('generation_engine') == 'cp_sat':
            staged = result.get('status') in RESUMABLE_GENERATION_RESULTS and result.get('stop_reason') == 'operator_stop'
            if (snapshot.get('fingerprint') != job.input_fingerprint
                    or result.get('input_fingerprint', None if staged else job.input_fingerprint) != job.input_fingerprint
                    or staged and result.get('algorithm_version') != snapshot.get('compiler_version')
                    or scheduler_version_stale(snapshot, result) or frozen_toolchain_stale(snapshot, result=result)):
                return True
            for source in (snapshot, result):
                if 'generation_manifest' not in source:
                    continue
                launch = source['generation_manifest']
                owner = launch.get('job') if isinstance(launch, dict) else None
                workspace = launch.get('workspace') if isinstance(launch, dict) else None
                generation = launch.get('generation') if isinstance(launch, dict) else None
                if (not isinstance(owner, dict) or owner.get('id') != job.id or owner.get('run_id') != job.id
                        or owner.get('requester') != job.requested_by
                        or not isinstance(workspace, dict) or workspace.get('id') != job.workspace_id
                        or not isinstance(generation, dict) or generation.get('compiler') != snapshot.get('compiler_version')
                        or generation.get('engine') != snapshot.get('generation_engine')
                        or launch.get('input_fingerprint') != job.input_fingerprint):
                    return True
                # A frozen request can predate the lease. A staged result naming
                # a start time must belong to the attempt being recovered.
                if source is result and owner.get('started_at') is not None:
                    started = owner['started_at']
                    try:
                        if not isinstance(started, str) or not job.started_at or aware(started) != aware(job.started_at):
                            return True
                    except (ValueError, OverflowError):
                        return True
    state = job.resume_state
    return (state is not None and (not isinstance(state, dict) or damaged_checkpoint(state.get('checkpoint')))
            or damaged_checkpoint(job.resume_checkpoint))


def has_generation_checkpoint(job):
    """A compact hint plus its prepared model is enough to continue any terminal run."""
    result = job.result or {}
    checkpoint = job.resume_checkpoint or {}
    return bool(job.kind == 'generation' and job.resume_state and checkpoint and not damaged_generation_resume(job)
                and (result.get('checkpointed') or checkpoint.get('checkpoint_assignments')
                     or checkpoint.get('has_solution') or checkpoint.get('hint')
                     or checkpoint.get('strict_conflict')))


def valid_search_seconds(value):
    try:
        return type(value) in (int, float) and value >= 0 and isfinite(value)
    except OverflowError:
        return False


def search_seconds(value):
    return value if valid_search_seconds(value) else 0


def attempts_left(job, *, handed=...):
    """Attempts this job still has after the current one: a manual continuation (job.continue) starts them anew, and one that
    was handed over in an orderly stop does not count. `handed`: its entry, where the job was read without its metadata."""
    prior = (job.search_control or {}).get('attempts_before_requeue', 0) if job.kind == 'generation' else 0
    handed = hand_over.entry_of(job) if handed is ... else handed
    return max(0, JOB_MAX_ATTEMPTS - (job.attempts - prior - hand_over.handed_over_since(handed, prior)))


def prior_clash_attempt(job):
    """A completed phase on the same row survives loss of either search-control marker."""
    metadata = job.read_metadata
    history = metadata.get('attempt_history') if isinstance(metadata, dict) else None
    if isinstance(history, list):
        for entry in reversed(history):
            if not isinstance(entry, dict) or entry.get('status') != 'succeeded':
                continue
            attempt = entry.get('attempt')
            if type(attempt) is int and (attempt < job.attempts or
                    attempt == job.attempts and job.status in {'queued', 'failed', 'cancelled'}):
                return attempt
    return None


def same_row_continuation(job, snapshot=None):
    if snapshot is None and isinstance(job.read_metadata, dict):
        snapshot = job.read_metadata.get('input_snapshot')
    link = snapshot.get('continuation') if isinstance(snapshot, dict) else None
    return isinstance(link, dict) and link.get('from_job_id') == job.id


def damaged_search_control(job, *, snapshot=None):
    """Validate retained controls before lease arithmetic, solver polling or an operator edit."""
    control = job.search_control
    if control is None:  # Older runs have no separate budget.
        control = {}
    if not isinstance(control, dict):
        return True
    marked = 'attempts_before_requeue' in control
    if marked != ('requeued_at' in control) or marked and control['requeued_at'] is None:
        return True
    prior = prior_clash_attempt(job)
    if prior is not None and control.get('attempts_before_requeue') != prior:
        return True
    if not marked and same_row_continuation(job, snapshot):
        return True
    if 'minutes' in control:
        minutes = control['minutes']
        if (type(minutes) is not int or not AUTO_SCHEDULE_LIMITS['minimum_minutes']
                <= minutes <= AUTO_SCHEDULE_LIMITS['maximum_minutes']):
            return True
    if marked:
        attempts = control['attempts_before_requeue']
        if type(attempts) is not int or not 0 < attempts <= job.attempts or (
                job.status == 'running' and attempts == job.attempts):
            return True
    for key in ('requeued_at', 'stop_requested_at'):
        if (stamp := control.get(key)) is not None:
            if not isinstance(stamp, str):
                return True
            try:
                aware(stamp)
            except (ValueError, OverflowError):
                return True
    return type(control.get('stop', False)) is not bool or not valid_search_seconds(control.get('spent_seconds', 0))


def valid_continuation(link):
    return (isinstance(link, dict) and isinstance(link.get('from_job_id'), str) and bool(link['from_job_id'])
            and all(valid_search_seconds(link[key]) for key in (
                'previous_search_seconds', 'search_seconds', 'total_search_seconds') if key in link))


def generation_search_receipt(snapshot, result, spent_seconds):
    """The frozen link carries earlier runs' time; the row carries this run's time across leases."""
    result = result or {}
    current = max(search_seconds(spent_seconds), search_seconds(result.get('search_elapsed_seconds')))
    link = snapshot.get('continuation')
    if not valid_continuation(link):
        return current, None
    predecessor = link['from_job_id']
    previous = search_seconds(link.get('previous_search_seconds', link.get('total_search_seconds')))
    saved = result.get('continuation')
    if isinstance(saved, dict) and saved.get('from_job_id') == predecessor:
        saved_current = search_seconds(saved.get('search_seconds'))
        saved_total = search_seconds(saved.get('total_search_seconds'))
        current = max(current, saved_current)
        # Subtracting a rounded sum can increase an already exact current time.
        if saved_total > previous + saved_current:
            current = max(current, saved_total - previous)
    return current, {'from_job_id': predecessor, 'previous_search_seconds': previous,
                     'search_seconds': current, 'total_search_seconds': previous + current}


def may_run(db, identity, job):
    """Current requester access: planners' checks/solves, or staff's open-offer audience work."""
    roles = current_roles(db, identity.id, job.department_id)
    if job.kind == "swap_audience":
        from apps.api.services.swaps import staff_identity
        return bool(roles & {"coordinator", "approver"} or
                    staff_identity(db, identity.id, identity.person_id, job.department_id))
    return "coordinator" in roles or (job.kind in {"feasibility", "catalogue_proof"} and "approver" in roles)


def requester_refused(db, identity, job):
    """Whether whoever asked for this job may no longer have it run.

    A disabled, removed or other-department sign-in never may. The one exception is the department's own swap automation:
    it is stored as disabled because nobody signs in with it, and it asks only for the colleagues of an open offer that
    goes on after a publication. Its issuer and subject name it. No sign-in can be registered or linked with that issuer
    (access.require_sign_in), and a display name says nothing."""
    if identity is not None and job.kind == "swap_audience":
        from .access import SWAP_AUTOMATION_ISSUER
        if (identity.issuer, identity.subject) == (SWAP_AUTOMATION_ISSUER, job.department_id):
            return False
    return identity is None or identity.disabled or not may_run(db, identity, job)


def proposal_digest(result):
    """Names the schedule a checkpoint belongs to."""
    return digest([result.get('additions') or [], result.get('removals') or []])


def checkpoint_belongs(checkpoint, result):
    return bool(checkpoint) and checkpoint.get('proposal') == proposal_digest(result)


def generation_resume_available(db, job, *, days, error=None, expired=None, completed_before_cancel=False):
    """Whether private preparation can survive worker recovery or an explicit Continue."""
    if job.kind != 'generation' or not (job.resume_state and job.resume_checkpoint) or damaged_generation_resume(job):
        return False
    from .generation_sequence import BINDING
    if not isinstance(job.input_snapshot, dict) or damaged_search_control(job):
        return False
    if job.status not in {'queued', 'running'} and job.input_snapshot.get(BINDING):
        return False
    identity = db.get(m.Identity, job.requested_by)
    if not identity or identity.disabled or not may_run(db, identity, job):
        return False
    if expired is None:
        expired = resume_expired(job, days)
    if expired or not resume_current(db, job):
        return False
    result = job.result or {}
    if error is not None and error not in RECOVERABLE_RUN_FAILURES:
        return False
    if result.get('status') in GENERATION_RUN_ERROR_RESULTS:
        return False
    completed_proposal = (not result.get('checkpointed')
                          and result.get('status') in {'candidate_feasible', 'candidate_with_gaps'}
                          and result.get('input_fingerprint') == job.input_fingerprint
                          # Without a finished score its search can go on, from its own checkpoint only.
                          and (result.get('score_completed') is not False
                               or not checkpoint_belongs(job.resume_checkpoint, result)))
    return not completed_proposal and not completed_before_cancel


def clear_generation_resume(db, *, workspace_id=None, organisation_id=None, job_id=None, keep_job_id=None):
    conditions = [m.Job.kind == 'generation', or_(m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None))]
    if workspace_id is not None:
        conditions.append(m.Job.workspace_id == workspace_id)
    if organisation_id is not None:
        conditions.append(m.Job.department_id.in_(select(m.Department.id).where(m.Department.organisation_id == organisation_id)))
    if job_id is not None:
        conditions.append(m.Job.id == job_id)
    if keep_job_id is not None:
        conditions.append(m.Job.id != keep_job_id)
    return db.execute(update(m.Job).where(*conditions).values(resume_state=null(), resume_checkpoint=null())
                      .execution_options(synchronize_session='fetch')).rowcount


def generation_created_at(db, workspace_id):
    # A fixed or coarse clock must not make the previous attempt look newer than its successor.
    previous = db.scalar(select(func.max(m.Job.created_at)).where(m.Job.workspace_id == workspace_id,
                                                                 m.Job.kind == 'generation'))
    now = m.now()
    return max(now, aware(previous) + timedelta(microseconds=1)) if previous else now


def requeue_conflicted_generation(job, snapshot, search_control, *, prepared, checkpoint):
    """Continue the same run with a fresh phase, keeping the worker lease sequence monotonic."""
    retain_usage(job, reset=True)
    job.status = 'queued'
    job.input_snapshot = snapshot
    job.resume_state, job.resume_checkpoint = prepared, checkpoint
    job.search_control = {**search_control, 'attempts_before_requeue': job.attempts,
                          'requeued_at': m.now().isoformat()}
    job.started_at = job.completed_at = job.heartbeat_at = job.worker_id = None
    job.result = job.progress = job.error_code = None
    job.revision += 1


EVIDENCE_DELETE = 10_000  # rows of one statement: a run may have many times more, and each statement has a time limit


def delete_candidate_evidence(connection, job_id, start=0):
    """Remove a run's candidate rows from `start` on."""
    evidence = m.JobCandidateEvidence.__table__
    last = connection.scalar(select(func.max(evidence.c.ordinal)).where(evidence.c.job_id == job_id))
    for first in range(start, -1 if last is None else last + 1, EVIDENCE_DELETE):
        connection.execute(delete(evidence).where(
            evidence.c.job_id == job_id, evidence.c.ordinal >= first, evidence.c.ordinal < first + EVIDENCE_DELETE))


def clear_candidate_evidence(db, job, *, replacing=False):
    """Clear rows no result refers to, under the lock on their run: an earlier phase's, or an attempt's that ended early."""
    if not replacing and (job.status not in {'failed', 'cancelled'}
                          or CANDIDATE_EVIDENCE_REF in (job.result or {})):
        return
    owner = select(m.Job.id).where(m.Job.id == job.id, m.Job.department_id == job.department_id,
                                   m.Job.kind == 'generation')
    delete_candidate_evidence(db.connection(), owner.scalar_subquery())


def resume_expired(job, days):
    if damaged_search_control(job):
        return True
    since = job.completed_at or (job.search_control or {}).get('requeued_at') or job.created_at
    return aware(since) < m.now() - timedelta(days=days)


def generation_admitted(db, job):
    # Older rows predate deferred authority and have no pending marker.
    return ~generation_flag(db, job.read_metadata, '_generation_authority_pending')


def resume_current(db, job):
    latest = db.scalar(select(m.Job.id).where(m.Job.workspace_id == job.workspace_id, m.Job.kind == 'generation',
        or_(m.Job.id == job.id, generation_admitted(db, m.Job)))
        .order_by(m.Job.created_at.desc(), m.Job.seq.desc()).limit(1))
    if latest != job.id:
        return False
    workspace = db.scalar(select(m.Workspace).where(m.Workspace.id == job.workspace_id).options(load_only(
        m.Workspace.status, m.Workspace.archived_at, m.Workspace.department_id,
        m.Workspace.content_revision, m.Workspace.base_publication_id)))
    # Frozen preparation remains useful after input/content edits; only run authority expires here.
    return bool(workspace and workspace.status == 'draft' and workspace.archived_at is None)


def generation_boolean(db, source, *path):
    """Return true/false as text, SQL NULL for absent keys, and the JSON type for other values."""
    if db.get_bind().dialect.name == 'sqlite':
        suffix = ''.join(f'[{key}]' if isinstance(key, int) else '.' + key for key in path)
        return func.json_type(source, '$' + suffix)
    value = source[path]
    kind = func.json_typeof(value)
    return case((kind == 'boolean', cast(value, Text)), else_=kind)


def generation_flag(db, source, *path):
    return (generation_boolean(db, source, *path) == 'true').is_(True)


def prune_generation_resume(db, *, days, limit=None, organisation_id=None):
    """Release what no run can use again. Reads the rotas, so the worker names one organisation at a time."""
    newer = aliased(m.Job)
    superseded = exists(select(newer.id).where(newer.workspace_id == m.Job.workspace_id, newer.kind == 'generation',
        generation_admitted(db, newer), or_(newer.created_at > m.Job.created_at,
            and_(newer.created_at == m.Job.created_at, newer.seq > m.Job.seq))))
    invalid_workspace = m.Job.workspace_id.in_(select(m.Workspace.id).where(or_(
        m.Workspace.status != 'draft', m.Workspace.archived_at.is_not(None))))
    checkpoint_candidate = and_(m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None), or_(
        generation_flag(db, m.Job.result, 'checkpointed'),
        func.coalesce(m.Job.result['status'].as_string(), '').in_(('candidate_feasible', 'candidate_with_gaps'))))
    checkpoint_candidate = or_(checkpoint_candidate,
        and_(or_(m.Job.status == 'cancelled', m.Job.error_code.in_(WORKER_LOST_CODES)),
             m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None),
             or_(generation_flag(db, m.Job.resume_checkpoint, 'has_solution'),
                 m.Job.resume_checkpoint['hint'].is_not(None))),
        and_(m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None),
             m.Job.resume_checkpoint['strict_conflict']['strict_status'].as_string() == 'INFEASIBLE'))
    terminal = and_(m.Job.status.not_in(['queued', 'running']), checkpoint_candidate.is_not(True),
        func.coalesce(m.Job.result['status'].as_string(), '').not_in(RESUMABLE_GENERATION_RESULTS))
    # The running attempt still needs its checkpoint to finish or recover an abandoned lease.
    deadline = m.now() - timedelta(days=days)
    requeued_at = m.Job.search_control['requeued_at'].as_string()
    expired = and_(m.Job.status != 'running',
                   func.coalesce(m.Job.completed_at, m.Job.created_at) < deadline,
                   or_(requeued_at.is_(None), requeued_at < deadline.isoformat()))
    eligible = m.Job.kind == 'generation'
    if organisation_id is not None:
        eligible = and_(eligible, m.Job.department_id.in_(select(m.Department.id).where(
            m.Department.organisation_id == organisation_id)))
    eligible = and_(eligible, or_(m.Job.resume_state.is_not(None), m.Job.resume_checkpoint.is_not(None)),
                    or_(expired, terminal, superseded, invalid_workspace))
    if limit is not None:
        selected = select(m.Job.id).where(eligible).order_by(m.Job.created_at, m.Job.id).limit(limit)
        eligible = and_(m.Job.id.in_(selected), eligible)
    return db.execute(update(m.Job).where(eligible).values(resume_state=null(), resume_checkpoint=null())
        .execution_options(synchronize_session='fetch')).rowcount

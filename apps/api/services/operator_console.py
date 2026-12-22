"""ShiftEZ Console: read-only operational metadata across organisations, for the platform operator alone.

This is the only request service that reads outside the signed-in organisation (packages/contracts/tenancy.py,
"Principals and roles"). Three rules keep it from becoming a way into customer content:

- Every entry point calls ``_require_operator`` first. No other role, nor any combination of them, is admitted.
- Every query names its columns. None selects a name, email, reason, detail, payload, snapshot, result, workspace,
  requester or credential hash, so no such value is even loaded.
- Every answer is built field by field into a ``Console*`` contract, which forbids extra keys.

The shared workspace boundary (workspace_access.py) still applies: a job on a private draft is neither listed nor counted,
because even its existence belongs to the draft's owner.

The tables read here carry no enforced row-level security today. If that lands on one of them, the console needs its
own reviewed read policy: under the request's organisation setting it would silently show one organisation only.
"""
from datetime import timedelta
import re

from sqlalchemy import and_, case, func, or_, select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.db import operational_faults
from apps.api.errors import require
from apps.api.version import build
from packages.contracts import schemas as s
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_STATES, OUTBOX_STATES
from . import operations
from .job_slots import reported_job_status

# Codes, releases and worker ids are written by this application. Anything else is not repeated here.
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+@/-]{0,119}")


def _require_operator(actor):
    require_role(actor, "operator")


def _token(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else operations.UNKNOWN


def _code(value):
    return None if value in (None, "", operations.UNKNOWN) else _token(value)


def _instant(value):
    if value is None:
        return None
    try:
        return aware(value)
    except (TypeError, ValueError):
        return None  # attempt history is stored JSON


def _milliseconds(start, end):
    return None if start is None or end is None else max(0, round((aware(end) - aware(start)).total_seconds() * 1000))


def _picked(value, known, code, message):
    picked = value.split(",") if value else []
    require(all(item in known for item in picked), code, message)
    return picked


def _scope(query, owner, organisation_id, department_id=None):
    """Join the row's department for its organisation, then narrow to the filters given."""
    query = query.join(m.Department, m.Department.id == owner.department_id)
    if organisation_id:
        query = query.where(m.Department.organisation_id == organisation_id)
    if department_id:
        query = query.where(owner.department_id == department_id)
    return query


def _page(db, query, offset, limit):
    rows = db.execute(query.offset(offset).limit(limit + 1)).all()
    return rows[:limit], {"offset": offset, "limit": limit, "has_more": len(rows) > limit}


def _states(db, owner, column, known):
    counts = dict.fromkeys(known, 0)
    # Naming the mapped class applies the private-draft boundary, which an expression alone does not carry.
    counts.update(dict(db.execute(select(column, func.count()).select_from(owner).group_by(column)).all()))
    return counts


def _workers(db, now):
    beat = m.WorkerHeartbeat
    cutoff = operations.worker_heartbeat_cutoff(db, now)
    rows = db.execute(select(beat.worker_id, beat.release, beat.started_at, beat.last_seen_at, beat.passes)
                      .order_by(beat.last_seen_at.desc(), beat.worker_id).limit(s.CONSOLE_LIMITS["workers"])).all()
    return [s.ConsoleWorker(worker_id=_token(row.worker_id), release=_token(row.release), started_at=aware(row.started_at),
                            last_seen_at=aware(row.last_seen_at), passes=row.passes, fresh=aware(row.last_seen_at) >= cutoff)
            for row in rows]


def _organisations(db, now, job_status, settings):
    """One grouped read per source, so the number of organisations never changes the number of queries."""
    since = now - timedelta(hours=s.CONSOLE_LIMITS["recent_hours"])
    organisation = m.Department.organisation_id

    def by_organisation(owner, *counts, where):
        query = select(organisation, *counts).select_from(owner).join(m.Department, m.Department.id == owner.department_id)
        return {row[0]: row[1:] for row in db.execute(query.where(where).group_by(organisation)).all()}

    active = job_status.in_(("queued", "running"))
    failed = and_(job_status == "failed", func.coalesce(m.Job.completed_at, m.Job.created_at) >= since)
    jobs = by_organisation(m.Job, func.count(case((active, 1))), func.count(case((failed, 1))), where=or_(active, failed))
    due = and_(m.Outbox.state.in_(("queued", "retry")), m.Outbox.next_attempt_at <= now)
    undelivered = m.Outbox.state == "failed"
    outbox = by_organisation(m.Outbox, func.count(case((due, 1))), func.count(case((undelivered, 1))),
                             where=or_(due, undelivered))
    departments = dict(db.execute(select(organisation, func.count()).group_by(organisation)).all())
    limits = s.ConsoleSlotLimits(interactive_limit=settings.worker_interactive_slots,
                                 long_solve_limit=settings.worker_long_solve_slots, cpu_cap=settings.worker_cpu_cap)
    rows = db.execute(select(m.Organisation.id, m.Organisation.timezone)
                      .order_by(m.Organisation.created_at, m.Organisation.id)).all()
    none = (0, 0)
    return [s.ConsoleOrganisation(
        id=row.id, timezone=row.timezone, department_count=departments.get(row.id, 0),
        active_jobs=jobs.get(row.id, none)[0], failed_jobs_24h=jobs.get(row.id, none)[1],
        outbox_due=outbox.get(row.id, none)[0], outbox_failed=outbox.get(row.id, none)[1],
        worker_slot_limits=limits) for row in rows]


def overview(db, actor, engine, settings):
    _require_operator(actor)
    now = m.now()
    job_status = reported_job_status(db, now)
    info = build()
    since = now - timedelta(hours=s.CONSOLE_LIMITS["recent_hours"])
    incidents = dict(db.execute(select(m.MonitorIncident.state, func.count())
                                .where(m.MonitorIncident.received_at >= since).group_by(m.MonitorIncident.state)).all())
    return s.ConsoleOverview(
        observed_at=now, build=s.ConsoleBuild(**{key: info[key] for key in s.ConsoleBuild.model_fields}),
        environment=settings.environment, database_backend=engine.dialect.name,
        operational_faults=operational_faults(engine),
        worker_state=s.ConsoleWorkerState(**operations.worker_state(db, now)), workers=_workers(db, now),
        organisations=_organisations(db, now, job_status, settings),
        job_states=_states(db, m.Job, job_status, JOB_STATES), outbox_states=_states(db, m.Outbox, m.Outbox.state, OUTBOX_STATES),
        incidents_24h=s.ConsoleIncidentCounts(up=incidents.get("up", 0), down=incidents.get("down", 0)))


def _job_query(job_status):
    job = m.Job
    return select(job.id, m.Department.organisation_id, job.department_id, job.kind, *operations._diagnostic_status(job_status),
                  job.attempts, job.worker_id, job.read_metadata["worker_release"].as_string().label("worker_release"),
                  job.read_metadata["attempt_history"].label("attempt_history"),
                  job.created_at, job.started_at, job.completed_at)


def _job_rows(db, rows):
    histories = [operations._parse_attempt_history(row.attempt_history) for row in rows]
    releases = operations._heartbeat_releases_for(db, rows, histories)
    return [s.ConsoleJob(
        id=row.id, organisation_id=row.organisation_id, department_id=row.department_id, kind=row.kind, status=row.status,
        error_code=_code(row.error_code), attempts=row.attempts or 0, worker_id=_token(row.worker_id),
        release=_token(row.worker_release or releases.get(row.worker_id)),
        created_at=aware(row.created_at), started_at=_instant(row.started_at), completed_at=_instant(row.completed_at),
        queue_delay_ms=_milliseconds(row.created_at, row.started_at),
        run_duration_ms=_milliseconds(row.started_at, row.completed_at),
        attempt_history=[s.ConsoleJobAttempt(
            attempt=item["attempt"], worker_id=_token(item["worker_id"]), release=_token(item["release"]),
            started_at=_instant(item["started_at"]), completed_at=_instant(item["completed_at"]),
            status=_token(item["status"]), error_code=_code(item["error_code"]))
            for item in operations._format_attempt_history(history, releases)])
        for row, history in zip(rows, histories)]


def jobs(db, actor, *, organisation_id=None, department_id=None, status=None, kind=None, offset=0, limit=50):
    _require_operator(actor)
    from packages.contracts.tenancy import JOB_PAYLOADS
    states = _picked(status, JOB_STATES, "INVALID_STATUS", "Unknown job status")
    kinds = _picked(kind, JOB_PAYLOADS, "INVALID_KIND", "Unknown job kind")
    job_status = reported_job_status(db)
    query = _scope(_job_query(job_status), m.Job, organisation_id, department_id)
    if states:
        query = query.where(job_status.in_(states))
    if kinds:
        query = query.where(m.Job.kind.in_(kinds))
    rows, page = _page(db, query.order_by(m.Job.created_at.desc(), m.Job.id.desc()), offset, limit)
    return s.ConsoleJobPage(jobs=_job_rows(db, rows), **page)


def _revision_query():
    event = m.AuditEvent
    # autoescape: "feature_flag." holds a LIKE wildcard.
    return select(event.id, m.Department.organisation_id, event.department_id, event.action, event.created_at,
                  event.correlation_id).where(
        or_(*(event.action.startswith(kind + ".", autoescape=True) for kind in s.CONSOLE_REVISION_KINDS))
    ).order_by(event.created_at.desc(), event.id.desc())


def _revision(row):
    return {"id": row.id, "action": row.action, "kind": row.action.partition(".")[0],
            "created_at": aware(row.created_at), "correlation_id": row.correlation_id}


def job_trace(db, actor, job_id):
    """One job's timing and release, with the configuration changes its department made shortly before it."""
    _require_operator(actor)
    row = db.execute(_scope(_job_query(reported_job_status(db)), m.Job, None).where(m.Job.id == job_id)).one_or_none()
    require(row is not None, "NOT_FOUND", "Record not found", 404)
    hours, most = s.CONSOLE_LIMITS["trace_hours"], s.CONSOLE_LIMITS["trace_revisions"]
    created, event = aware(row.created_at), m.AuditEvent
    revisions = db.execute(_scope(_revision_query(), event, None, row.department_id).where(
        event.created_at <= created, event.created_at >= created - timedelta(hours=hours)).limit(most + 1)).all()
    return s.ConsoleJobTrace(job=_job_rows(db, [row])[0], window_hours=hours, revisions_truncated=len(revisions) > most,
                             preceding_revisions=[s.ConsoleTraceRevision(**_revision(item)) for item in revisions[:most]])


def config_revisions(db, actor, *, organisation_id=None, department_id=None, offset=0, limit=50):
    _require_operator(actor)
    rows, page = _page(db, _scope(_revision_query(), m.AuditEvent, organisation_id, department_id), offset, limit)
    return s.ConsoleRevisionPage(revisions=[s.ConsoleRevision(
        organisation_id=row.organisation_id, department_id=row.department_id, **_revision(row)) for row in rows], **page)


def _sign_in_outcomes(db, now):
    event = m.AuthLoginEvent
    recent = event.created_at >= now - timedelta(hours=s.CONSOLE_LIMITS["recent_hours"])
    rows = db.execute(select(event.outcome, func.count(case((recent, 1))), func.count())
                      .where(event.created_at >= now - timedelta(days=s.CONSOLE_LIMITS["sign_in_days"]))
                      .group_by(event.outcome).order_by(event.outcome)).all()
    return s.ConsoleSignInOutcomes(last_24h={outcome: day for outcome, day, _ in rows if day},
                                   last_7d={outcome: week for outcome, _, week in rows})


def incidents(db, actor, *, organisation_id=None, state=None, offset=0, limit=50):
    _require_operator(actor)
    incident = m.MonitorIncident
    states = _picked(state, ("up", "down"), "INVALID_STATE", "Unknown monitor state")
    query = _scope(select(incident.id, m.Department.organisation_id, incident.department_id, incident.source,
                          incident.state, incident.received_at), incident, organisation_id)
    if states:
        query = query.where(incident.state.in_(states))
    rows, page = _page(db, query.order_by(incident.received_at.desc(), incident.id.desc()), offset, limit)
    return s.ConsoleIncidentPage(incidents=[s.ConsoleIncident(
        id=row.id, organisation_id=row.organisation_id, department_id=row.department_id, source=row.source,
        state=row.state, received_at=aware(row.received_at)) for row in rows],
        sign_in_outcomes=_sign_in_outcomes(db, m.now()), **page)

"""Operator health and scheduling job diagnostics. Never select tenant content, worker host names or rate-limit keys."""
from contextlib import contextmanager
from datetime import datetime, timedelta
import re
from typing import get_args
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, BigInteger, and_, case, cast, extract, func, or_, select, true, tuple_

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.db import CONNECTION_QUARANTINED, operational_faults, organisation_engine, transaction
from apps.api.errors import require
from apps.api.serialization import json_array_rows
from apps.api.version import build
from packages.contracts import schemas as s
from packages.contracts.release_version import is_valid_release_version
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_STATES
from . import billing, operations, platform_cursor, platform_organisations
from .command_refusals import UNCONFIRMED
from .generation_resume import WORKER_LOST_CODES, valid_search_seconds
from .job_reads import completed_feasibility_payload, json_fields
from .job_slots import expired_lease, reported_job_status
from .recovery_wait import waiting_for_recovery
from .workspace_access import shared_scope


def _build():
    info = build()
    # The legacy build arguments can contain arbitrary strings. Release IDs already use the release grammar.
    commit, digest = info["deployed_release_commit"], info["image_digest"]
    return s.ConsoleBuild(version=info["version"], deployed_release_id=info["deployed_release_id"],
                          commit=commit if re.fullmatch("[a-fA-F0-9]{7}", commit or "") else None,
                          image_digest=digest if re.fullmatch("sha256:[a-fA-F0-9]{12}", digest or "") else None)


def _faults(engine):
    counts = {}
    for code, count in operational_faults(engine).items():
        key = code if code in (CONNECTION_QUARANTINED, UNCONFIRMED) else operations.UNKNOWN
        counts[key] = counts.get(key, 0) + count
    return counts


def _jobs(db, organisation_id, now, since):
    job = m.Job
    status = reported_job_status(db, now)
    recorded_failure = and_(job.status == "failed", func.coalesce(job.completed_at, job.created_at).between(since, now))
    # An unclaimed validation fails one heartbeat window after it was queued.
    expired_in_window = and_(job.status == "queued", status == "failed",
                             job.created_at >= operations.worker_heartbeat_cutoff(db, since))
    # Keep the mapped entity in FROM so the shared workspace filter covers the aggregates too.
    row = db.execute(select(
        func.count().filter(status == "queued").label("queued"),
        func.min(job.created_at).filter(status == "queued").label("oldest"),
        func.count().filter(job.status == "running").label("running"),
        func.count().filter(job.status == "running", expired_lease(now)).label("expired_running_job_leases"),
        func.count().filter(job.status == "running", job.started_at.is_(None)).label("running_jobs_without_lease_start"),
        func.count().filter(waiting_for_recovery()).label("jobs_waiting_for_recovery"),
        func.count().filter(or_(recorded_failure, expired_in_window)).label("failed_jobs_24h"),
    ).select_from(job).join(m.Department, m.Department.id == job.department_id).where(
        m.Department.organisation_id == organisation_id,
        or_(job.status.in_(("queued", "running")), recorded_failure))).one()
    values = row._asdict()
    oldest = values.pop("oldest")
    return s.ConsoleJobs(**values, oldest_queued_job_age_seconds=_age(now, oldest))


def _age(now, start):
    return None if start is None else max(0, int((now - aware(start)).total_seconds()))


def _delivery(db, organisation_id, now, since):
    event = m.Outbox
    due = operations.outbox_due(now)
    row = db.execute(select(
        func.count().filter(due).label("due"),
        func.min(event.next_attempt_at).filter(due).label("oldest"),
        func.count().filter(event.state == "retry").label("retrying"),
        func.count().filter(event.state == "failed").label("failed_enqueued_24h"),
    ).select_from(event).join(m.Department, m.Department.id == event.department_id).where(
        m.Department.organisation_id == organisation_id,
        or_(event.state.in_(("queued", "retry")), and_(event.state == "failed", event.created_at.between(since, now))))).one()
    return s.ConsoleDelivery(due=row.due, lag_seconds=_age(now, row.oldest), retrying=row.retrying,
                             failed_enqueued_24h=row.failed_enqueued_24h)


def _plan(db, organisation_id, timezone, now):
    try:
        day = now.astimezone(ZoneInfo(timezone)).date()
    except (KeyError, OSError, TypeError, ValueError):
        return None  # No trustworthy local day for subscription status or active people.
    sub = m.OrganisationSubscription
    row = db.execute(select(sub.plan_id, sub.ends_on, sub.activated_on, sub.trial_ends_on,
                            sub.terms["limits"].label("limits")).where(sub.organisation_id == organisation_id)).one_or_none()
    return s.ConsolePlan(plan_id=row.plan_id if row else None, status=billing.status(row, day),
                         usage=billing.usage(db, organisation_id, day, row.limits if row else {}))


def _require_operator(actor):
    require_permission(actor, platform_organisations.PERMISSION)
    require(actor.support_grant_id is None and actor.agent_grant_id is None,
            "FORBIDDEN", "Sign in as an operator to read platform health", 403)


def overview(engine, authorise, settings, *, after_id, limit):
    now = m.now()
    since = now - timedelta(hours=24)
    with transaction(engine) as db:
        actor = authorise(db)
        _require_operator(actor)
        org = m.Organisation
        query = select(org.id, org.timezone, org.paused_at.is_not(None).label("paused"))
        if after_id is not None:
            query = query.where(org.id > after_id)
        page = db.execute(query.order_by(org.id).limit(limit + 1)).all()
        workers = operations.worker_state(db, now)
        # A counter does not identify its configured threshold. Report pressure, not a count of refusals.
        counters, peak = db.execute(select(func.count(), func.max(m.RateLimit.hits)).where(
            m.RateLimit.expires_at > now, m.RateLimit.hits > 0)).one()
    rows = []
    for org in page[:limit]:
        # A fresh transaction for each tenant. Never rebind the authenticated session or bypass RLS.
        with transaction(organisation_engine(engine, org.id)) as db, shared_scope(db, actor):
            rows.append(s.ConsoleOrganisation(
                id=org.id, paused=org.paused, jobs=_jobs(db, org.id, now, since),
                delivery=_delivery(db, org.id, now, since), plan=_plan(db, org.id, org.timezone, now)))
    return s.ConsoleOverview(
        observed_at=now, build=_build(), environment=settings.environment, database_backend=engine.dialect.name,
        operational_faults=_faults(engine), worker_state=workers,
        rate_limits=s.ConsoleRateLimits(active_counters=counters, peak_hits=peak or 0),
        organisations=rows, next_after_id=rows[-1].id if len(page) > limit else None)


@contextmanager
def _organisation(engine, authorise, organisation_id):
    with transaction(engine) as db:
        actor = authorise(db)
        _require_operator(actor)
        require(db.scalar(select(m.Organisation.id).where(m.Organisation.id == organisation_id)) is not None,
                "NOT_FOUND", "Record not found", 404)
    with transaction(organisation_engine(engine, organisation_id)) as db, shared_scope(db, actor):
        yield db


def _job_query(db, organisation_id):
    # A merge or sequence can reference additional private drafts outside the job's workspace.
    job = m.Job
    return select(job.id, job.department_id, job.kind, reported_job_status(db).label("status"),
                  job.created_at, job.started_at, job.completed_at, job.attempts).select_from(job).join(
        m.Department, m.Department.id == job.department_id).join(
        m.Workspace, and_(m.Workspace.id == job.workspace_id, m.Workspace.department_id == job.department_id)).where(
            m.Department.organisation_id == organisation_id, job.kind.in_(get_args(s.WorkspaceJobKind)))


def _seconds(start, end):
    if end is None or aware(end) < aware(start):
        return None
    return (aware(end) - aware(start)).total_seconds()


def _job(row):
    return s.ConsoleJob(id=row.id, kind=row.kind, status=row.status if row.status in JOB_STATES else operations.UNKNOWN,
                        created_at=aware(row.created_at), attempts=row.attempts,
                        elapsed_seconds=_seconds(row.created_at, row.completed_at))


def _elapsed_us(db):
    job = m.Job
    if db.get_bind().dialect.name == "sqlite":
        # SQLAlchemy stores UTC with six fractional digits. julianday rounds sub-millisecond ties.
        def micros(column):
            return func.unixepoch(func.substr(column, 1, 19)) * 1_000_000 + cast(func.substr(column, 21), BigInteger)

        return micros(job.completed_at) - micros(job.created_at)
    return cast(extract("epoch", job.completed_at - job.created_at) * 1_000_000, BigInteger)


def jobs(engine, authorise, settings, organisation_id, *, sort, cursor, limit):
    """Newest requests or longest recorded end-to-end durations. Keep solver evidence off the list path."""
    with _organisation(engine, authorise, organisation_id) as db:
        context = dict(kind=f"console-jobs:{sort}", search=organisation_id, settings=settings)
        bound = platform_cursor.decode(cursor, **context)
        job = m.Job
        query = _job_query(db, organisation_id)
        key = job.created_at
        if sort == "slowest":
            query = query.where(job.completed_at >= job.created_at)
            key = _elapsed_us(db)
        if bound:
            value = int(bound[0]) if sort == "slowest" else datetime.fromisoformat(bound[0])
            query = query.where(tuple_(key, job.id) < tuple_(value, bound[1]))
        rows = db.execute(query.add_columns(key.label("position")).order_by(key.desc(), job.id.desc()).limit(limit + 1)).all()
        page = rows[:limit]
        token = None
        if len(rows) > limit:
            last = page[-1]
            position = str(last.position) if sort == "slowest" else aware(last.position).isoformat()
            token = platform_cursor.encode(key=(position, last.id), **context)
        return s.ConsoleJobPage(jobs=[_job(row) for row in page], next_cursor=token)


_PHASES = ("request_preparation_seconds", "preparation_seconds", "search_seconds")


def _evidence(db, query):
    # Project only individual measurements and attempt fields. No history objects, input snapshots or errors.
    job = m.Job
    joins = []
    result = func.coalesce(completed_feasibility_payload(), job.result)
    for prefix, source in (("result", result), ("progress", job.progress)):
        fields = json_fields(db, source, _PHASES, joins, path=("phase_timings",))
        query = query.add_columns(*(value.label(f"{prefix}_{key}") for key, value in fields.items()))
    history = job.read_metadata["attempt_history"]
    for name, index, keys in (("first", 0, ("attempt", "started_at")),
                              ("last", -1, ("attempt", "started_at", "status", "release", "finished_by_claimant"))):
        entry = (history.op("->", return_type=JSON)("$[#-1]" if index == -1 else "$[0]")
                 if db.get_bind().dialect.name == "sqlite" else history[index])
        fields = json_fields(db, entry, keys, joins)
        query = query.add_columns(*(value.label(f"{name}_{key}") for key, value in fields.items()))
    for source in joins:
        query = query.join(source, true())
    return query.add_columns(job.error_code.in_(WORKER_LOST_CODES).label("worker_lost"))


def _start(value):
    if isinstance(value, str) and len(value) <= 40:
        try:
            instant = datetime.fromisoformat(value)
            if instant.tzinfo is not None:
                return aware(instant)
        except (ValueError, OverflowError):
            return None
    return None


def _recorded_release(row):
    # Legacy records cannot distinguish a claimant from a recovery heartbeat or a pre-claim refusal.
    status = "succeeded" if row.status == "applied" else row.status
    if (row.last_finished_by_claimant is not True or row.worker_lost
            or status not in ("succeeded", "failed", "cancelled") or row.started_at is None
            or type(row.last_attempt) is not int or row.last_attempt != row.attempts
            or _start(row.last_started_at) != aware(row.started_at) or row.last_status != status
            or not isinstance(row.last_release, str)):
        return None
    version, separator, commit = row.last_release.partition("+")
    if is_valid_release_version(version) and (not separator or re.fullmatch("[0-9a-fA-F]{7}", commit)):
        return row.last_release
    return None


def _timings(row):
    # A continuation clears started_at before the next claim, which overwrites it.
    start = row.started_at if row.attempts == 1 else None
    if start is None and row.attempts > 0 and type(row.first_attempt) is int and row.first_attempt == 1:
        start = _start(row.first_started_at)
    values = {"queue_delay_seconds": _seconds(row.created_at, start)}
    sources = {"running": ("progress",), "queued": ()}.get(row.status, ("result", "progress"))
    for name in _PHASES:
        recorded = (getattr(row, f"{source}_{name}") for source in sources)
        values[name] = next(filter(valid_search_seconds, recorded), None)
    return values


def _department_revision(db):
    # The audit row's own revision is not the department's. Only the command's input-change
    # reference can identify a department revision, and a planning save may have none.
    event = m.AuditEvent
    source = event.detail["input_changes"]
    sqlite = db.bind.dialect.name == "sqlite"
    if sqlite:
        source = case((func.json_type(source) == "array", source))
    changes = json_array_rows(db, source, "changed_inputs")
    ref = changes.c.value
    if sqlite:
        # json_each unquotes strings, including strings that look like objects.
        ref = case((changes.c.type == "object", ref))
    revision = ref.op("->", return_type=JSON)("$.revision") if sqlite else ref["revision"]
    return select(revision).select_from(changes).where(
        ref["id"].as_string() == event.department_id, ref["kind"].as_string() == "department",
    ).correlate(event).limit(1).scalar_subquery()


def _preceding(db, organisation_id, row, hours, limit):
    event = m.AuditEvent
    # The audit table has no workspace column. Require a department-wide policy for rule changes
    # even when the historical envelope predates private-operation redaction.
    policy = m.Policy
    department_rule = select(policy.id).where(
        policy.department_id == row.department_id, policy.definition["workspace_id"].as_string().is_(None))
    query = select(event.id, event.action, event.created_at, _department_revision(db).label("revision")).where(
        event.department_id == row.department_id, event.organisation_id == organisation_id,
        event.action.in_(s.CONSOLE_REVISION_ACTIONS), event.outcome == "success",
        event.detail["private"].as_string().is_(None),
        or_(event.action.not_in(s.CONSOLE_RULE_ACTIONS), event.target_id.in_(department_rule)),
        event.created_at >= aware(row.created_at) - timedelta(hours=hours), event.created_at < row.created_at,
    ).order_by(event.created_at.desc(), event.id.desc()).limit(limit + 1)
    return [s.ConsoleRevision(event_id=item.id, action=item.action, created_at=aware(item.created_at),
                              department_revision=item.revision if type(item.revision) is int and item.revision > 0 else None)
            for item in db.execute(query)]


def job_trace(engine, authorise, organisation_id, job_id):
    with _organisation(engine, authorise, organisation_id) as db:
        query = _job_query(db, organisation_id).where(m.Job.id == job_id)
        row = db.execute(_evidence(db, query)).one_or_none()
        require(row is not None, "NOT_FOUND", "Record not found", 404)
        hours, limit = s.CONSOLE_LIMITS["trace_hours"], s.CONSOLE_LIMITS["trace_revisions"]
        events = _preceding(db, organisation_id, row, hours, limit)
        return s.ConsoleJobTrace(
            job=_job(row), **_timings(row), worker_release=_recorded_release(row), window_hours=hours,
            preceding_revisions=events[:limit], revisions_truncated=len(events) > limit)

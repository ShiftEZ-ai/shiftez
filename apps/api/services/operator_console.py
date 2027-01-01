"""Operator health only. Never select tenant content, worker host names or rate-limit keys."""
from datetime import timedelta
import re
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.db import CONNECTION_QUARANTINED, operational_faults, organisation_engine, transaction
from apps.api.errors import require
from apps.api.version import build
from packages.contracts import schemas as s
from packages.domain.time import aware
from . import billing, operations, platform_organisations
from .command_refusals import UNCONFIRMED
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

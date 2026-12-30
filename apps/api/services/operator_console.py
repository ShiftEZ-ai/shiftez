"""ShiftEZ Console: read-only operational metadata across organisations, for the platform operator alone.

This is the only request service that reads outside the signed-in organisation (packages/contracts/tenancy.py,
"Principals and roles"). Four rules keep it from becoming a way into customer content:

- ``admit`` checks the role inside the authenticated transaction. No other role, nor any combination, is admitted.
- Each organisation is read in a short transaction of its own, bound to that organisation (``_organisation``), so row
  security applies to every read exactly as it does to that organisation's own requests. Nothing bypasses it.
- Every query names its columns. None selects a name, email, reason, detail, payload, snapshot, result, workspace,
  requester or credential hash, so no such value is even loaded.
- Every answer is built field by field into a ``Console*`` contract, and every stored string passes an allowlist or a
  code pattern first. A value that fails reads "unknown".

The shared workspace boundary (workspace_access.py) still applies: a job on a private draft is neither listed nor counted,
because even its existence belongs to the draft's owner. The organisation row itself is the tenancy root: its id and
timezone are read before any organisation is bound, as sign-in does.
"""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
import re
from zoneinfo import ZoneInfo

from sqlalchemy import case, func, or_, select

from apps.api import models as m
from apps.api.auth import Actor, require_role
from apps.api.db import bind_organisation, operational_faults, retry_write, transaction
from apps.api.errors import require
from apps.api.version import build
from packages.contracts import schemas as s
from packages.contracts.audit import AUDIT_ACTION_CATALOGUE
from packages.contracts.tenancy import JOB_PAYLOADS
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_STATES, OUTBOX_STATES
from . import billing
from . import operations
from .job_slots import reported_job_status
from .workspace_access import shared_scope

UNKNOWN = operations.UNKNOWN
ATTEMPT_STATES = (*JOB_STATES, "lease_expired")
MONITOR_STATES = ("up", "down")
# What sign-in records as an outcome (auth.login_event). Anything else is counted together as "other".
SIGN_IN_OUTCOMES = (
    "success", "ACCESS_REVOKED", "AUTH_CONFIG_CHANGED", "AUTH_KEY_UNAVAILABLE", "DATABASE_UNAVAILABLE", "DEPARTMENT_REQUIRED",
    "FORBIDDEN", "IDENTITY_PROVIDER_UNAVAILABLE", "INTERNAL_ERROR", "INVALID_LOGIN", "LOGIN_RATE_LIMIT", "LOGIN_REJECTED",
    "LOGIN_UNCONFIGURED", "NOT_FOUND", "OIDC_ALGORITHM", "OIDC_AUDIENCE", "OIDC_CALLBACK", "OIDC_CALLBACK_FAILED", "OIDC_CLAIMS",
    "OIDC_CLIENT_AUTH_METHOD", "OIDC_CODE_REQUIRED", "OIDC_CONFIGURATION_CHANGED", "OIDC_DISCOVERY_INVALID", "OIDC_EMAIL_DOMAIN",
    "OIDC_ENDPOINT_REJECTED", "OIDC_ISSUER_MISMATCH", "OIDC_LOGOUT_STATE", "OIDC_NONCE", "OIDC_PKCE_REQUIRED", "OIDC_PROVIDER_DENIED",
    "OIDC_PROVIDER_ERROR", "OIDC_REAUTHENTICATION", "OIDC_SIGNING_KEY", "OIDC_STATE", "OIDC_TOKEN", "OIDC_UNCONFIGURED",
    "ORIGIN_REJECTED", "SCHEMA_INVALID", "SIGN_IN_AGAIN", "SIGN_IN_BUSY", "UNPROVISIONED_IDENTITY",
)
# Worker ids ("host:pid"), releases ("0.1.2+1a2b3c4"), monitor sources and request references. No "@" and no spaces.
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:+-]{0,119}")
# Our own codes, or the exception class the worker records when a failure has no code.
_CODE = re.compile(r"FORBIDDEN|[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+|[A-Za-z]\w*(?:Error|Exception|Timeout)", re.ASCII)


@dataclass(frozen=True)
class Console:
    """An admitted operator and the organisations this request may read, oldest first."""
    engine: object
    actor: Actor
    organisations: tuple[tuple[str, str], ...]  # id, timezone
    truncated: bool


def admit(db, actor, engine, organisation_id=None, *, every=False):
    """Check the role, then name the organisations to read: one, the first of them, or (to find one record) every one."""
    require_role(actor, "operator")
    query = select(m.Organisation.id, m.Organisation.timezone).order_by(m.Organisation.created_at, m.Organisation.id)
    if organisation_id:
        query = query.where(m.Organisation.id == organisation_id)
    most = s.CONSOLE_LIMITS["organisations"]
    rows = [tuple(row) for row in db.execute(query if every else query.limit(most + 1))]
    kept = rows if every else rows[:most]
    # An explicit organisation scope is exact, even when the deployment-wide cap is lower.
    return Console(engine, actor, tuple(kept), False if organisation_id else len(rows) > len(kept))


@contextmanager
def _organisation(console, organisation_id):
    """One organisation's own read transaction, with the same private-draft boundary as its other readers."""
    with transaction(console.engine) as db:
        bind_organisation(db, organisation_id)
        with shared_scope(db, console.actor):
            yield db


def _known(value, allowed):
    return value if value in allowed else UNKNOWN


def _token(value):
    return value if isinstance(value, str) and _TOKEN.fullmatch(value) else UNKNOWN


def _code(value):
    """None only where nothing was recorded; a value that is not a code reads "unknown", never as no error."""
    if value is None or value == "":
        return None
    return value if isinstance(value, str) and len(value) <= 80 and _CODE.fullmatch(value) else UNKNOWN


def _timezone(value):
    try:
        return ZoneInfo(value).key
    except (KeyError, OSError, TypeError, ValueError):
        return UNKNOWN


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


def _bucket(column, known, other):
    """The column's known values, the rest as one: a free-text column can never widen the answer."""
    return case((column.in_(known), column), else_=other)


def _within(query, owner, organisation_id, department_id=None):
    query = query.join(m.Department, m.Department.id == owner.department_id).where(m.Department.organisation_id == organisation_id)
    return query.where(owner.department_id == department_id) if department_id else query


def _latest(console, query, owner, at, need, department_id=None):
    """The newest ``need`` rows of every organisation read, merged. Each later one is asked only for rows that can
    still count: none older than the oldest already kept."""
    kept = []
    for organisation_id, _ in console.organisations:
        rows = _within(query, owner, organisation_id, department_id)
        if len(kept) == need:
            rows = rows.where(at >= getattr(kept[-1], at.key))
        with _organisation(console, organisation_id) as db:
            kept += db.execute(rows.order_by(at.desc(), owner.id.desc()).limit(need)).all()
        kept.sort(key=lambda row: (getattr(row, at.key), row.id), reverse=True)
        del kept[need:]
    return kept


def _page(console, query, owner, at, offset, limit, department_id=None):
    rows = _latest(console, query, owner, at, offset + limit + 1, department_id)[offset:]
    return rows[:limit], {"offset": offset, "limit": limit, "has_more": len(rows) > limit,
                          "organisations_truncated": console.truncated}


def _since(now, hours):
    return now - timedelta(hours=hours)


def _workers(db, now):
    beat = m.WorkerHeartbeat
    cutoff = operations.worker_heartbeat_cutoff(db, now)
    rows = db.execute(select(beat.worker_id, beat.release, beat.started_at, beat.last_seen_at, beat.passes)
                      .order_by(beat.last_seen_at.desc(), beat.worker_id).limit(s.CONSOLE_LIMITS["workers"])).all()
    return [s.ConsoleWorker(worker_id=_token(row.worker_id), release=_token(row.release), started_at=aware(row.started_at),
                            last_seen_at=aware(row.last_seen_at), passes=row.passes, fresh=aware(row.last_seen_at) >= cutoff)
            for row in rows]


def _organisation_counts(db, organisation_id, now):
    """(departments, jobs, outbox, monitor states, redacted fault/delivery metrics)."""
    since = _since(now, s.CONSOLE_LIMITS["recent_hours"])

    def grouped(owner, state, *counts, where=None):
        # Naming the mapped class applies the private-draft boundary, which an expression alone does not carry.
        query = _within(select(state, func.count(), *counts).select_from(owner), owner, organisation_id)
        query = query if where is None else query.where(where)
        return {row[0]: tuple(row[1:]) for row in db.execute(query.group_by(state)).all()}

    recent = func.coalesce(m.Job.completed_at, m.Job.created_at) >= since
    jobs = grouped(m.Job, _bucket(reported_job_status(db, now), JOB_STATES, UNKNOWN), func.count(case((recent, 1))))
    outbox = grouped(m.Outbox, _bucket(m.Outbox.state, OUTBOX_STATES, UNKNOWN),
                     func.count(case((m.Outbox.next_attempt_at <= now, 1))), func.max(m.Outbox.next_attempt_at))
    monitors = grouped(m.MonitorIncident, _bucket(m.MonitorIncident.state, MONITOR_STATES, UNKNOWN),
                       where=m.MonitorIncident.received_at >= since)
    retries = db.scalar(select(func.coalesce(func.sum(m.Outbox.attempts), 0)).select_from(m.Outbox).join(
        m.Department, m.Department.id == m.Outbox.department_id).where(
            m.Department.organisation_id == organisation_id, m.Outbox.state == "retry")) or 0
    due = outbox.get("queued", (0, 0, None))[1] + outbox.get("retry", (0, 0, None))[1]
    lag = None
    if due:
        oldest = db.scalar(select(func.min(m.Outbox.next_attempt_at)).select_from(m.Outbox).join(
            m.Department, m.Department.id == m.Outbox.department_id).where(
                m.Department.organisation_id == organisation_id, m.Outbox.state.in_(("queued", "retry")),
                m.Outbox.next_attempt_at <= now))
        lag = max(0, round((aware(now) - aware(oldest)).total_seconds())) if oldest else None
    faults = {"failed_jobs_24h": jobs.get("failed", (0, 0))[1],
              "monitor_down_24h": monitors.get("down", (0,))[0]}
    delivery = {"due": due, "failed": outbox.get("failed", (0, 0))[0], "retries": int(retries), "lag_seconds": lag}
    return (db.scalar(select(func.count()).select_from(m.Department).where(m.Department.organisation_id == organisation_id)),
            jobs, outbox, monitors, faults, delivery)


def _entitlement(db, organisation_id, now):
    row = db.scalar(select(m.OrganisationSubscription).where(m.OrganisationSubscription.organisation_id == organisation_id))
    limits = row.terms.get("limits", {}) if row else {}
    people = db.scalar(select(func.count()).select_from(m.Person).where(m.Person.organisation_id == organisation_id)) or 0
    departments = db.scalar(select(func.count()).select_from(m.Department).where(m.Department.organisation_id == organisation_id)) or 0
    return {"plan_id": row.plan_id if row else None, "status": billing.status(row, now.date()),
            "usage": {"people": {"used": people, "limit": limits.get("people")},
                      "departments": {"used": departments, "limit": limits.get("departments")}}}


def _rate_limit_spikes(db, now):
    rows = db.execute(select(m.RateLimit.hits, m.RateLimit.expires_at).where(
        m.RateLimit.hits >= 5, m.RateLimit.expires_at > now)
        .order_by(m.RateLimit.hits.desc(), m.RateLimit.expires_at).limit(20)).all()
    return [{"hits": row.hits, "expires_in_seconds": max(0, round((aware(row.expires_at) - now).total_seconds()))}
            for row in rows]


def overview(console, settings):
    now, none = m.now(), (0, 0)
    with transaction(console.engine) as db:  # platform data only: no organisation is bound
        worker_state, workers = operations.worker_state(db, now), _workers(db, now)
        rate_limit_spikes = _rate_limit_spikes(db, now)
        branding = db.get(m.ApplicationBranding, "application")
        maintenance_notice = bool((branding.data if branding else {}).get("maintenance_notice", False))
    limits = s.ConsoleSlotLimits(interactive_limit=settings.worker_interactive_slots,
                                 long_solve_limit=settings.worker_long_solve_slots, cpu_cap=settings.worker_cpu_cap)
    job_states, outbox_states = dict.fromkeys(JOB_STATES, 0), dict.fromkeys(OUTBOX_STATES, 0)
    incidents_24h, rows = dict.fromkeys(MONITOR_STATES, 0), []
    for organisation_id, timezone in console.organisations:
        with _organisation(console, organisation_id) as db:
            departments, jobs, outbox, monitors, faults, delivery = _organisation_counts(db, organisation_id, now)
            entitlement = _entitlement(db, organisation_id, now)
        for totals, found in ((job_states, jobs), (outbox_states, outbox), (incidents_24h, monitors)):
            for state, counts in found.items():
                totals[state] = totals.get(state, 0) + counts[0]
        rows.append(s.ConsoleOrganisation(
            id=organisation_id, timezone=_timezone(timezone), department_count=departments,
            active_jobs=jobs.get("queued", none)[0] + jobs.get("running", none)[0], failed_jobs_24h=jobs.get("failed", none)[1],
            outbox_due=outbox.get("queued", none)[1] + outbox.get("retry", none)[1], outbox_failed=outbox.get("failed", none)[0],
            worker_slot_limits=limits, faults=faults, delivery=delivery, **entitlement))
    faults = {}
    for code, count in operational_faults(console.engine).items():
        faults[_code(code) or UNKNOWN] = faults.get(_code(code) or UNKNOWN, 0) + count
    info = build()
    return s.ConsoleOverview(
        observed_at=now, build=s.ConsoleBuild(**{key: info[key] for key in s.ConsoleBuild.model_fields}),
        environment=settings.environment, database_backend=console.engine.dialect.name, operational_faults=faults,
        worker_state=s.ConsoleWorkerState(**worker_state), workers=workers,
        organisations=rows, organisations_truncated=console.truncated, job_states=job_states, outbox_states=outbox_states,
        incidents_24h=s.ConsoleIncidentCounts(up=incidents_24h["up"], down=incidents_24h["down"]),
        rate_limit_spikes=rate_limit_spikes, maintenance_notice=maintenance_notice)


def set_maintenance(engine, authorise, enabled, correlation_id):
    """Toggle the existing installation branding row, with a fixed audit reason and no free text."""
    def change(db):
        actor = authorise(db)
        require_role(actor, "operator")
        row = db.get(m.ApplicationBranding, "application", with_for_update=True)
        if row is None:
            row = m.ApplicationBranding(id="application", data={}, previous=None)
            db.add(row)
            db.flush()
        previous = dict(row.data or {})
        if bool(previous.get("maintenance_notice", False)) == enabled:
            return {"enabled": enabled}
        updated = {**previous, "maintenance_notice": enabled}
        row.data, row.revision = updated, row.revision + 1
        db.add(m.AuditEvent(department_id=actor.department_id, actor_id=actor.identity_id, action="branding.update",
                            target_id="application", reason="Maintenance notice toggle",
                            detail={"platform": True, "maintenance_notice": enabled}, correlation_id=correlation_id))
        return {"enabled": enabled}
    return retry_write(engine, change, context={"correlation_id": correlation_id})


def _job_query(job_status):
    job = m.Job
    return select(job.id, m.Department.organisation_id, job.department_id, job.kind, *operations._diagnostic_status(job_status),
                  job.attempts, job.worker_id, job.read_metadata["worker_release"].as_string().label("worker_release"),
                  job.read_metadata["attempt_history"].label("attempt_history"),
                  job.created_at, job.started_at, job.completed_at).select_from(job)


def _job_rows(db, rows):
    """``db`` answers the releases of workers whose jobs recorded none: worker liveness is platform data."""
    histories = [operations._parse_attempt_history(row.attempt_history) for row in rows]
    releases = operations._heartbeat_releases_for(db, rows, histories)
    return [s.ConsoleJob(
        id=row.id, organisation_id=row.organisation_id, department_id=row.department_id,
        kind=_known(row.kind, JOB_PAYLOADS), status=_known(row.status, JOB_STATES),
        error_code=_code(row.error_code), attempts=row.attempts or 0, worker_id=_token(row.worker_id),
        release=_token(row.worker_release or releases.get(row.worker_id)),
        created_at=aware(row.created_at), started_at=_instant(row.started_at), completed_at=_instant(row.completed_at),
        queue_delay_ms=_milliseconds(row.created_at, row.started_at),
        run_duration_ms=_milliseconds(row.started_at, row.completed_at),
        # The error comes from the stored entry: the shared formatter words an absent one "unknown".
        attempt_history=[s.ConsoleJobAttempt(
            attempt=item["attempt"], worker_id=_token(item["worker_id"]), release=_token(item["release"]),
            started_at=_instant(item["started_at"]), completed_at=_instant(item["completed_at"]),
            status=_known(item["status"], ATTEMPT_STATES), error_code=_code(stored.get("error_code")))
            for stored, item in zip(history, operations._format_attempt_history(history, releases))])
        for row, history in zip(rows, histories)]


def jobs(console, *, department_id=None, status=None, kind=None, offset=0, limit=50):
    states = _picked(status, JOB_STATES, "INVALID_STATUS", "Unknown job status")
    kinds = _picked(kind, JOB_PAYLOADS, "INVALID_KIND", "Unknown job kind")
    with transaction(console.engine) as db:
        job_status = reported_job_status(db)
    query = _job_query(job_status)
    if states:
        query = query.where(job_status.in_(states))
    if kinds:
        query = query.where(m.Job.kind.in_(kinds))
    rows, page = _page(console, query, m.Job, m.Job.created_at, offset, limit, department_id)
    with transaction(console.engine) as db:
        return s.ConsoleJobPage(jobs=_job_rows(db, rows), **page)


def _revision_query(since):
    event = m.AuditEvent
    # autoescape: "feature_flag." holds a LIKE wildcard.
    return select(event.id, m.Department.organisation_id, event.department_id, event.action, event.created_at,
                  event.correlation_id).select_from(event).where(
        event.created_at >= since,
        or_(*(event.action.startswith(kind + ".", autoescape=True) for kind in s.CONSOLE_REVISION_KINDS)))


def _revision(row):
    return {"id": row.id, "action": _known(row.action, AUDIT_ACTION_CATALOGUE), "kind": row.action.partition(".")[0],
            "created_at": aware(row.created_at), "correlation_id": _token(row.correlation_id)}


def job_trace(console, job_id):
    """One job's timing and release, with the configuration changes its department made shortly before it."""
    hours, most, event = s.CONSOLE_LIMITS["trace_hours"], s.CONSOLE_LIMITS["trace_revisions"], m.AuditEvent
    for organisation_id, _ in console.organisations:
        with _organisation(console, organisation_id) as db:
            row = db.execute(_within(_job_query(reported_job_status(db)), m.Job, organisation_id)
                             .where(m.Job.id == job_id)).one_or_none()
            if row is None:
                continue
            created = aware(row.created_at)
            revisions = db.execute(_within(_revision_query(_since(created, hours)), event, organisation_id, row.department_id)
                                   .where(event.created_at <= created)
                                   .order_by(event.created_at.desc(), event.id.desc()).limit(most + 1)).all()
            return s.ConsoleJobTrace(
                job=_job_rows(db, [row])[0], window_hours=hours, revisions_truncated=len(revisions) > most,
                preceding_revisions=[s.ConsoleTraceRevision(**_revision(item)) for item in revisions[:most]])
    require(False, "NOT_FOUND", "Record not found", 404)


def config_revisions(console, *, department_id=None, days=30, offset=0, limit=50):
    """The window bounds the read: each organisation's departments are indexed by time, so no whole log is scanned."""
    rows, page = _page(console, _revision_query(m.now() - timedelta(days=days)), m.AuditEvent, m.AuditEvent.created_at,
                       offset, limit, department_id)
    return s.ConsoleRevisionPage(revisions=[s.ConsoleRevision(
        organisation_id=row.organisation_id, department_id=row.department_id, **_revision(row)) for row in rows],
        window_days=days, **page)


def _sign_in_outcomes(db, now):
    event = m.AuthLoginEvent
    outcome = _bucket(event.outcome, SIGN_IN_OUTCOMES, "other")
    recent = event.created_at >= _since(now, s.CONSOLE_LIMITS["recent_hours"])
    rows = db.execute(select(outcome, func.count(case((recent, 1))), func.count())
                      .where(event.created_at >= now - timedelta(days=s.CONSOLE_LIMITS["sign_in_days"]))
                      .group_by(outcome)).all()
    return s.ConsoleSignInOutcomes(last_24h={name: day for name, day, _ in sorted(rows) if day},
                                   last_7d={name: week for name, _, week in sorted(rows)})


def incidents(console, *, state=None, offset=0, limit=50):
    incident = m.MonitorIncident
    states = _picked(state, MONITOR_STATES, "INVALID_STATE", "Unknown monitor state")
    query = select(incident.id, m.Department.organisation_id, incident.department_id, incident.source,
                   incident.state, incident.received_at).select_from(incident)
    if states:
        query = query.where(incident.state.in_(states))
    rows, page = _page(console, query, incident, incident.received_at, offset, limit)
    with transaction(console.engine) as db:
        outcomes = _sign_in_outcomes(db, m.now())
    return s.ConsoleIncidentPage(incidents=[s.ConsoleIncident(
        id=row.id, organisation_id=row.organisation_id, department_id=row.department_id, source=_token(row.source),
        state=row.state, received_at=aware(row.received_at)) for row in rows], sign_in_outcomes=outcomes, **page)

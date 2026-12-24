"""Department-scoped, payload-free queue observations; never a liveness promise."""
from datetime import timedelta
import hashlib
import json
from sqlalchemy import and_, case, func, or_, select
from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from apps.api.serialization import record, json_value
from apps.api.tracing import parse_traceparent
from apps.api.services.job_slots import CHECK_NOT_STARTED, active_slot_counts, expired_lease, reported_job_status
from apps.api.settings import Settings
from apps.api.version import build
from packages.contracts.schemas import WorkerSlotUsage
from packages.domain.time import aware
from packages.domain.worker_contract import JOB_LEASE_SECONDS, OUTBOX_STATES, JOB_STATES
from . import collection_filters

UNKNOWN = "unknown"
MAX_ATTEMPT_HISTORY = 10


def _label(value):
    if isinstance(value, str):
        cleaned = value.strip()
        if cleaned:
            return cleaned
    return UNKNOWN


def _build_info():
    info = build()
    return {
        "version": _label(info.get("version")),
        "commit": _label(info.get("commit")),
        "build_date": _label(info.get("build_date")),
        "image_digest": _label(info.get("image_digest")),
        "release": _label(info.get("release")),
    }



def worker_heartbeat_max_age_seconds(db):
    settings = db.get_bind().get_execution_options().get("rota_write_settings") or Settings()
    return settings.worker_heartbeat_max_age_seconds


def worker_heartbeat_cutoff(db, now, max_age_seconds=None):
    if max_age_seconds is None:
        max_age_seconds = worker_heartbeat_max_age_seconds(db)
    return now - timedelta(seconds=max_age_seconds)


def worker_state(db, now):
    """Report job-worker liveness and explicit diagnostic health using the configured heartbeat freshness window."""
    cutoff = worker_heartbeat_cutoff(db, now)
    last = db.scalar(select(func.max(m.WorkerHeartbeat.last_seen_at)))
    if last is None:
        return {
            "worker_liveness": "never_seen",
            "worker_health": UNKNOWN,
            "worker_health_reason": "never_seen",
            "worker_last_seen_age_seconds": None,
            "workers_running": 0,
        }
    last = last if last.tzinfo else last.replace(tzinfo=now.tzinfo)
    running = db.scalar(select(func.count()).select_from(m.WorkerHeartbeat).where(m.WorkerHeartbeat.last_seen_at >= cutoff))
    age_seconds = max(0, int((now - last).total_seconds()))
    if not running:
        return {
            "worker_liveness": "not_responding",
            "worker_health": UNKNOWN,
            "worker_health_reason": "stale",
            "worker_last_seen_age_seconds": age_seconds,
            "workers_running": 0,
        }
    latest = latest_worker_heartbeat(db, now)
    if latest is None or _label(latest.release) == UNKNOWN:
        return {
            "worker_liveness": "running",
            "worker_health": UNKNOWN,
            "worker_health_reason": "unreported_version",
            "worker_last_seen_age_seconds": age_seconds,
            "workers_running": running,
        }
    return {
        "worker_liveness": "running",
        "worker_health": "healthy",
        "worker_health_reason": None,
        "worker_last_seen_age_seconds": age_seconds,
        "workers_running": running,
    }


def latest_worker_heartbeat(db, now):
    """Return the latest fresh job-worker report, or None when no job worker is currently live."""
    return db.execute(select(m.WorkerHeartbeat.worker_id, m.WorkerHeartbeat.release, m.WorkerHeartbeat.last_seen_at)
                      .where(m.WorkerHeartbeat.last_seen_at >= worker_heartbeat_cutoff(db, now))
                      .order_by(m.WorkerHeartbeat.last_seen_at.desc(), m.WorkerHeartbeat.worker_id.asc()).limit(1)).first()


def _parse_attempt_history(raw_history):
    if isinstance(raw_history, str):
        try:
            raw_history = json.loads(raw_history)
        except ValueError:
            return []
    if not isinstance(raw_history, list):
        return []
    return [item for item in raw_history if isinstance(item, dict)][-MAX_ATTEMPT_HISTORY:]


def _format_attempt_history(items, heartbeat_releases):
    return [
        {
            "attempt": int(item.get("attempt") or 0),
            "worker_id": _label(item.get("worker_id")),
            "release": _label(item.get("release") or heartbeat_releases.get(item.get("worker_id"))),
            "started_at": item.get("started_at") if isinstance(item.get("started_at"), str) else None,
            "completed_at": item.get("completed_at") if isinstance(item.get("completed_at"), str) else None,
            "status": _label(item.get("status")),
            "error_code": _label(item.get("error_code")),
        }
        for item in items
    ]


def _heartbeat_releases_for(db, rows, parsed_histories):
    missing_release_workers = {
        row.worker_id for row in rows
        if row.worker_id and not (isinstance(row.worker_release, str) and row.worker_release.strip())
    }
    for items in parsed_histories:
        for item in items:
            worker_id = item.get("worker_id")
            release = item.get("release")
            if isinstance(worker_id, str) and worker_id.strip() and not (isinstance(release, str) and release.strip()):
                missing_release_workers.add(worker_id)
    if not missing_release_workers:
        return {}
    return dict(db.execute(
        select(m.WorkerHeartbeat.worker_id, m.WorkerHeartbeat.release)
        .where(m.WorkerHeartbeat.worker_id.in_(missing_release_workers))
    ).all())


def _redacted_event_key(event):
    raw = event.event_key or ""
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return f"{_label(event.kind)}:{digest}"


def outbox_diagnostic(event):
    """Metadata-only outbox observation; never exposes payload or raw event_key."""
    row = record(event, exclude=("payload", "event_key"))
    row["event_key"] = _redacted_event_key(event)
    return row


def _diagnostic_status(job_status):
    # An unclaimed check can expire on read before a worker records its failure.
    error = case((job_status != m.Job.status, CHECK_NOT_STARTED), else_=m.Job.error_code)
    return job_status.label("status"), error.label("error_code")


def _parse_trace_metadata(raw):
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _format_phase_timings(raw_timings, created_at, started_at, completed_at):
    if isinstance(raw_timings, str):
        try:
            raw_timings = json.loads(raw_timings)
        except ValueError:
            raw_timings = None
    data = dict(raw_timings) if isinstance(raw_timings, dict) else {}
    out = {}
    for key in ("queue_wait_ms", "preparation_ms", "search_ms", "total_ms"):
        value = data.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
            out[key] = round(float(value), 2)
    if "queue_wait_ms" not in out and created_at is not None and started_at is not None:
        out["queue_wait_ms"] = round(max(0.0, (aware(started_at) - aware(created_at)).total_seconds()) * 1000, 2)
    if "total_ms" not in out and started_at is not None and completed_at is not None:
        out["total_ms"] = round(max(0.0, (aware(completed_at) - aware(started_at)).total_seconds()) * 1000, 2)
    return out


def _format_trace_refs(raw_trace):
    data = _parse_trace_metadata(raw_trace)
    if not data:
        return None, None
    corr = data.get("correlation_id")
    correlation_id = corr.strip() if isinstance(corr, str) and corr.strip() else None
    parsed = parse_traceparent(data.get("traceparent"))
    return correlation_id, (parsed["trace_id"] if parsed else None)


def _failed_job_diagnostics(db, dept, limit, job_status):
    """Payload-free failed-job diagnostics for one department; never loads snapshots, results, or credentials."""
    rows = db.execute(
        select(
            m.Job.id,
            m.Job.kind,
            *_diagnostic_status(job_status),
            m.Job.attempts,
            m.Job.worker_id,
            m.Job.read_metadata['worker_release'].as_string().label('worker_release'),
            m.Job.read_metadata['attempt_history'].label('attempt_history'),
            m.Job.trace_metadata.label('trace_metadata'),
            m.Job.created_at,
            m.Job.started_at,
            m.Job.completed_at,
        )
        .where(m.Job.department_id == dept, job_status == "failed")
        .order_by(func.coalesce(m.Job.completed_at, m.Job.started_at, m.Job.created_at).desc(), m.Job.seq.desc())
        .limit(limit)
    ).all()
    parsed_histories = [_parse_attempt_history(row.attempt_history) for row in rows]
    heartbeat_releases = _heartbeat_releases_for(db, rows, parsed_histories)
    results = []
    for row, history in zip(rows, parsed_histories):
        trace_meta = _parse_trace_metadata(row.trace_metadata)
        correlation_id, trace_id = _format_trace_refs(trace_meta)
        results.append({
            "id": row.id,
            "kind": row.kind,
            "status": row.status,
            "error_code": _label(row.error_code),
            "attempts": row.attempts or 0,
            "worker_id": _label(row.worker_id),
            "release": _label(row.worker_release or heartbeat_releases.get(row.worker_id)),
            "created_at": json_value(row.created_at),
            "started_at": json_value(row.started_at),
            "completed_at": json_value(row.completed_at),
            "phase_timings": _format_phase_timings(trace_meta.get("phase_timings"), row.created_at, row.started_at, row.completed_at),
            "correlation_id": correlation_id,
            "trace_id": trace_id,
            "attempt_history": _format_attempt_history(history, heartbeat_releases),
        })
    return results


def operator_job_history(db, actor, job_status, *, workspace_id=None, status=None, offset=0, limit=100):
    """Metadata-only job history for operators; never loads workspaces, requesters, snapshots, results, or payloads."""
    from .generation_sequence import KIND as SEQUENCE_KIND

    filters = [
        m.Job.department_id == actor.department_id,
        m.Job.kind != SEQUENCE_KIND,
        or_(m.Job.kind.not_in(['merge_preview', 'merge_apply']), m.Job.requested_by == actor.identity_id),
        *([m.Job.kind.not_in(['catalogue_proof', 'swap_audience']), m.Job.workspace_id == workspace_id] if workspace_id else []),
        *([job_status == status] if status else []),
    ]
    rows = db.execute(
        select(
            m.Job.id,
            m.Job.kind,
            *_diagnostic_status(job_status),
            m.Job.attempts,
            m.Job.worker_id,
            m.Job.read_metadata['worker_release'].as_string().label('worker_release'),
            m.Job.read_metadata['attempt_history'].label('attempt_history'),
            m.Job.trace_metadata.label('trace_metadata'),
            m.Job.created_at,
            m.Job.started_at,
            m.Job.completed_at,
            m.Job.revision,
        )
        .where(*filters)
        .order_by(m.Job.created_at.desc(), m.Job.seq.desc())
        .offset(offset)
        .limit(limit + 1)
    ).all()
    page = rows[:limit]
    parsed_histories = [_parse_attempt_history(row.attempt_history) for row in page]
    heartbeat_releases = _heartbeat_releases_for(db, page, parsed_histories)
    items = []
    for row, history in zip(page, parsed_histories):
        trace_meta = _parse_trace_metadata(row.trace_metadata)
        correlation_id, trace_id = _format_trace_refs(trace_meta)
        items.append({
            "id": row.id,
            "kind": row.kind,
            "status": row.status,
            "error_code": row.error_code,
            "attempts": row.attempts or 0,
            "worker_id": _label(row.worker_id),
            "release": _label(row.worker_release or heartbeat_releases.get(row.worker_id)),
            "created_at": json_value(row.created_at),
            "started_at": json_value(row.started_at),
            "completed_at": json_value(row.completed_at),
            "revision": row.revision,
            "phase_timings": _format_phase_timings(trace_meta.get("phase_timings"), row.created_at, row.started_at, row.completed_at),
            "correlation_id": correlation_id,
            "trace_id": trace_id,
            "attempt_history": _format_attempt_history(history, heartbeat_releases),
        })
    return items, len(rows) > limit


def observe(db, actor, backend, environment, offset=0, state=None, kind=None, q=None, *, collection_filter=None):
    require_permission(actor, "system.operations")
    require(0 <= offset <= 1_000_000, "INVALID_OFFSET", "Invalid outbox pagination offset")
    picked_states = state.split(",") if state is not None else []
    picked_kinds = kind.split(",") if kind is not None else []
    require(all(s in OUTBOX_STATES for s in picked_states), "INVALID_STATE", "Unknown outbox state")
    require(all(0 < len(k) <= 40 for k in picked_kinds), "INVALID_KIND", "Invalid outbox event kind")
    now, dept, limit = m.now(), actor.department_id, 100

    def scoped(cls):
        return cls.department_id == dept

    def count(cls, *conditions):
        return db.scalar(select(func.count()).select_from(cls).where(scoped(cls), *conditions))

    def age(value):
        return None if value is None else round(max(0, (now - aware(value)).total_seconds()), 3)

    def by_state(cls, column, *measures):
        return db.execute(select(column, func.count(), *measures).where(scoped(cls)).group_by(column)).all()

    def states(rows, known):
        return dict.fromkeys(known, 0) | {row[0]: row[1] for row in rows}

    # A queue's counts and its oldest age come from one statement, so they always describe the same moment.
    due = and_(m.Outbox.state.in_(("queued", "retry")), m.Outbox.next_attempt_at <= now)
    outbox_rows = by_state(m.Outbox, m.Outbox.state,
                           func.count(case((due, 1))), func.min(case((due, m.Outbox.next_attempt_at))))
    due_since = min((row[3] for row in outbox_rows if row[3] is not None), default=None)
    job_status = reported_job_status(db, now)
    job_rows = by_state(m.Job, job_status, func.min(m.Job.created_at))
    queued_since = next((row[2] for row in job_rows if row[0] == "queued"), None)
    last_import = db.scalar(select(func.max(m.ImportBatch.created_at)).where(scoped(m.ImportBatch)))
    from .condition_context import evaluation_context, required_tokens
    context = evaluation_context(db, actor, as_of=collection_filter.as_of, table_key="operations",
        tokens=required_tokens(collection_filter.conditions)) if collection_filter and collection_filter.conditions else None
    selected = [scoped(m.Outbox)]
    columns = {'id': m.Outbox.id, 'state': m.Outbox.state, 'kind': m.Outbox.kind, 'error': m.Outbox.last_error,
               'created_at': m.Outbox.created_at, 'date': m.Outbox.created_at}
    selected.append(collection_filters.predicate(collection_filter.conditions if collection_filter else None,
        columns, context, table_key='operations'))
    if picked_states:
        selected.append(m.Outbox.state.in_(picked_states))
    if picked_kinds:
        selected.append(m.Outbox.kind.in_(picked_kinds))
    term = (q or "").strip()
    if collection_filter and collection_filter.search_options is not None:
        from .search import predicate
        selected.append(predicate(db, actor, 'operations', term, collection_filter.search_options, as_of=collection_filter.as_of))
    elif term:
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        selected.append(or_(*(column.ilike(like, escape="\\") for column in (
            m.Outbox.kind, func.replace(m.Outbox.kind, "_", " "),
            m.Outbox.state, func.replace(m.Outbox.state, "_", " "), m.Outbox.last_error))))
    total = db.scalar(select(func.count()).select_from(m.Outbox).where(*selected))
    query = select(m.Outbox).where(*selected).order_by(m.Outbox.created_at.desc(), m.Outbox.seq.desc())
    query = collection_filters.order_by(query, collection_filter, columns,
                                       default=(m.Outbox.created_at.desc(), m.Outbox.seq.desc()))
    events = list(db.scalars(query.offset(offset).limit(limit)))
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings()
    slots = db.execute(active_slot_counts(now, department_id=dept)).one()
    worker_slots = WorkerSlotUsage(department_interactive_in_use=slots.interactive,
                                  department_long_solve_in_use=slots.long_solve,
                                  interactive_limit=settings.worker_interactive_slots,
                                  long_solve_limit=settings.worker_long_solve_slots, cpu_cap=settings.worker_cpu_cap)
    latest_worker = latest_worker_heartbeat(db, now)
    failed_jobs = _failed_job_diagnostics(db, dept, limit, job_status)
    return {"outbox": [outbox_diagnostic(event) for event in events],
            "failed_jobs": failed_jobs,
            "build": _build_info(),
            "offset": offset, "limit": limit, "total": total, "state": state,
            "kinds": list(db.scalars(select(m.Outbox.kind).where(scoped(m.Outbox)).distinct().order_by(m.Outbox.kind))),
            "has_more": offset + len(events) < total,
            "database_backend": backend, "environment": environment,
            "notification_channel": "in_app", "production_qualified": False,
            "metrics": {
                "metric_version": "department-operations-v1", "observed_at": json_value(now),
                "snapshot_consistency": "best_effort",
                "outbox_states": states(outbox_rows, OUTBOX_STATES),
                "outbox_due_count": sum(row[2] for row in outbox_rows),
                "outbox_oldest_due_age_seconds": age(due_since),
                "job_states": states(job_rows, JOB_STATES),
                "oldest_queued_job_age_seconds": age(queued_since),
                "expired_running_job_leases": count(m.Job, m.Job.status == "running", expired_lease(now)),
                "running_jobs_without_lease_start": count(m.Job, m.Job.status == "running", m.Job.started_at.is_(None)),
                "job_lease_seconds": JOB_LEASE_SECONDS,
                "worker_slots": worker_slots.model_dump(),
                "import_states": states(by_state(m.ImportBatch, m.ImportBatch.status), ("preview", "saved_draft")),
                "latest_import_received_at": json_value(last_import),
                "latest_import_received_age_seconds": age(last_import),
                **worker_state(db, now),
                "worker_id": _label(latest_worker.worker_id) if latest_worker else UNKNOWN,
                "worker_release": _label(latest_worker.release) if latest_worker else UNKNOWN,
                "source_completeness": "unqualified",
                "basis": "Best-effort multi-query observation; queues can change between reads and pages. Worker liveness comes from each job worker's heartbeat and the configured freshness window. Import receipt does not establish source completeness. No service-level threshold is assumed."
            }}


def auth_summary(db, actor):
    """Platform-wide aggregated sign-in outcomes for installation operators only; zero hashes or individual rows."""
    from datetime import datetime, timezone
    from sqlalchemy import Date, cast

    require_permission(actor, "system.auth_summary")
    moment = m.now()
    cutoff_24h = moment - timedelta(hours=24)
    cutoff_7d = moment - timedelta(days=7)
    e = m.AuthLoginEvent

    rows_24h = db.execute(
        select(e.outcome, func.count())
        .where(e.created_at >= cutoff_24h)
        .group_by(e.outcome)
    ).all()
    last_24h_outcomes = {outcome: int(count) for outcome, count in sorted(rows_24h, key=lambda r: r[0])}

    if db.bind.dialect.name == "sqlite":
        db.connection().connection.driver_connection.create_function(
            "auth_utc_day",
            1,
            lambda value: aware(datetime.fromisoformat(value)).astimezone(timezone.utc).date().isoformat(),
            deterministic=True,
        )
        day_expr = func.auth_utc_day(e.created_at)
    else:
        day_expr = cast(func.timezone("UTC", e.created_at), Date)

    rows_7d = db.execute(
        select(day_expr.label("day"), e.outcome, func.count())
        .where(e.created_at >= cutoff_7d)
        .group_by(day_expr, e.outcome)
        .order_by(day_expr.asc(), e.outcome.asc())
    ).all()

    last_7d_outcomes: dict[str, int] = {}
    buckets: dict[str, dict[str, int]] = {}
    for day, outcome, count in rows_7d:
        n = int(count)
        day_key = day.isoformat() if hasattr(day, "isoformat") else str(day)
        last_7d_outcomes[outcome] = last_7d_outcomes.get(outcome, 0) + n
        buckets.setdefault(day_key, {})[outcome] = n

    daily = [
        {"date": day_key, "total": sum(counts.values()), "outcomes": dict(sorted(counts.items()))}
        for day_key, counts in sorted(buckets.items())
    ]
    return {
        "observed_at": json_value(moment),
        "last_24h_total": sum(last_24h_outcomes.values()),
        "last_24h_outcomes": last_24h_outcomes,
        "last_7d_total": sum(last_7d_outcomes.values()),
        "last_7d_outcomes": dict(sorted(last_7d_outcomes.items())),
        "daily": daily,
    }

"""The browser's own errors and measured waits: logged, stored for 30 days and summarised for Developers.

The contract has already reduced every text to its closed vocabulary (packages/contracts/diagnostics.py), so nothing
here holds a name, a typed value or a credential, and no row says whose browser it was.
"""
from datetime import timedelta
import hashlib
import json
import logging

from sqlalchemy import case, func, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.db import bind_organisation
from packages.contracts import schemas as s

log = logging.getLogger("rota.web")
LIMITS = s.CLIENT_TELEMETRY_LIMITS


def fingerprint(event):
    """The same fault in the same place: its kind, words and top frame, whatever page it happened on."""
    content = json.dumps([event.kind, event.message, event.frames[:1]], separators=(",", ":"))
    return hashlib.sha256(content.encode()).hexdigest()


def log_events(actor, batch, correlation_id):
    for event in batch.events:
        # `release` is the server's own in every log line (logging_setup.py); an older tab may run another one.
        fields = {"correlation_id": correlation_id, "department_id": actor.department_id, "route": event.route,
                  "client_release": batch.release}
        if event.kind == "vital":
            log.info("client_telemetry_vital", extra={**fields, "metric_name": event.metric_name, "value_ms": event.value_ms})
        else:
            log.warning("client_telemetry_error", extra={
                **fields, "kind": event.kind, "fingerprint": fingerprint(event), "error": event.message,
                "frames": event.frames, "count": event.count, "client_correlation_ids": event.correlation_ids})


def log_shed(actor, batch, stored, correlation_id):
    if stored < len(batch.events):
        log.warning("client_telemetry_shed", extra={"correlation_id": correlation_id, "department_id": actor.department_id,
                                                    "shed": len(batch.events) - stored})


def store(db, actor, batch):
    """Keep what fits in the department's rows for the last 24 hours, errors first; returns how many were kept.
    Batches stored at the same moment each count without the others, so the cap can be passed by those few rows."""
    bind_organisation(db, actor.organisation_id)
    E, moment = m.ClientTelemetryEvent, m.now()
    recent = select(E.id).where(E.department_id == actor.department_id, E.created_at > moment - timedelta(hours=24)).limit(
        LIMITS["rows_per_day"])
    held = db.scalar(select(func.count()).select_from(recent.subquery()))
    kept = []
    for event in sorted(batch.events, key=lambda event: event.kind == "vital"):
        if held + len(kept) < LIMITS["vital_rows_per_day" if event.kind == "vital" else "rows_per_day"]:
            kept.append(event)
    db.add_all(E(
        organisation_id=actor.organisation_id, department_id=actor.department_id, created_at=moment,
        release=batch.release, fingerprint=None if event.kind == "vital" else fingerprint(event),
        **{**event.model_dump(mode="json"), "message": event.message or None}) for event in kept)
    return len(kept)


def _newest(actor, moment, vital, *columns):
    """The newest rows of one kind, before anything is ranked or grouped: a busy week costs no more to read than this."""
    E = m.ClientTelemetryEvent
    return select(E.id, E.created_at, E.route, *columns).where(
        E.organisation_id == actor.organisation_id, E.department_id == actor.department_id,
        E.created_at > moment - timedelta(days=LIMITS["window_days"]), E.kind == "vital" if vital else E.kind != "vital",
    ).order_by(E.created_at.desc(), E.id.desc()).limit(LIMITS["summary_rows"]).subquery()


def _metrics(db, waits, *by):
    """Nearest-rank percentiles, ranked in the database: the same query on PostgreSQL and SQLite."""
    group = (waits.c.metric_name, *by)
    ranked = select(*group, waits.c.value_ms, func.row_number().over(partition_by=group, order_by=waits.c.value_ms).label("place"),
                    func.count().over(partition_by=group).label("samples")).subquery()
    keys = [ranked.c[column.key] for column in group]
    percentile = [func.min(case((ranked.c.place * 100 >= ranked.c.samples * p, ranked.c.value_ms))).label(f"p{p}")
                  for p in (50, 75, 95)]
    samples = func.max(ranked.c.samples).label("samples")
    rows = db.execute(select(*keys, *percentile, samples).group_by(*keys)
                      .order_by(samples.desc(), *keys).limit(LIMITS["route_rows"])).mappings()
    return [{**row, "budget_ms": s.CLIENT_METRIC_BUDGETS_MS.get(row["metric_name"])} for row in rows]


def _error_groups(db, errors):
    E, c = m.ClientTelemetryEvent, errors.c
    groups = db.execute(select(c.fingerprint, func.sum(c.count).label("count"), func.max(c.created_at).label("last_seen_at"),
                               func.count(func.distinct(c.route)).label("routes_total")).group_by(c.fingerprint)
                        .order_by(func.max(c.created_at).desc(), c.fingerprint).limit(LIMITS["groups"])).mappings().all()
    ids = [group["fingerprint"] for group in groups]
    recent = select(c.id, func.row_number().over(partition_by=c.fingerprint, order_by=(c.created_at.desc(), c.id)).label("place")
                    ).where(c.fingerprint.in_(ids)).subquery()
    latest, references, routes = {}, {}, {}
    for row in db.scalars(select(E).join(recent, recent.c.id == E.id).where(recent.c.place <= 5).order_by(recent.c.place)):
        latest.setdefault(row.fingerprint, row)
        references.setdefault(row.fingerprint, {}).update(dict.fromkeys(row.correlation_ids))
    pages = select(c.fingerprint, c.route, func.row_number().over(
        partition_by=c.fingerprint, order_by=(func.sum(c.count).desc(), c.route)).label("place")).where(
        c.fingerprint.in_(ids)).group_by(c.fingerprint, c.route).subquery()
    for key, route in db.execute(select(pages.c.fingerprint, pages.c.route).where(
            pages.c.place <= LIMITS["group_routes"]).order_by(pages.c.place)):
        routes.setdefault(key, []).append(route)
    return [{**group, "kind": latest[key].kind, "release": latest[key].release, "message": latest[key].message,
             "frames": latest[key].frames, "breadcrumbs": latest[key].breadcrumbs, "routes": routes[key],
             "correlation_ids": list(references[key])[:LIMITS["correlation_ids"]]}
            for group in groups for key in (group["fingerprint"],)]


def summary(db, actor):
    require_permission(actor, "system.operations")
    E, moment = m.ClientTelemetryEvent, m.now()
    errors, waits = _newest(actor, moment, False, E.fingerprint, E.count), _newest(actor, moment, True, E.metric_name, E.value_ms)
    c = errors.c
    window, day, routes, groups, read = db.execute(select(
        func.coalesce(func.sum(c.count), 0),
        func.coalesce(func.sum(case((c.created_at > moment - timedelta(hours=24), c.count))), 0),
        func.count(func.distinct(c.route)), func.count(func.distinct(c.fingerprint)), func.count(),
    ).select_from(errors)).one()
    metrics = _metrics(db, waits)
    return {"observed_at": moment, "window_days": LIMITS["window_days"], "retention_days": LIMITS["retention_days"],
            "rows_limit": LIMITS["summary_rows"],
            "truncated": max(read, sum(row["samples"] for row in metrics)) >= LIMITS["summary_rows"],
            "errors_24h": day, "errors_window": window, "affected_routes": routes,
            "error_groups": _error_groups(db, errors) if groups else [], "error_groups_total": groups,
            "metrics": metrics, "route_metrics": _metrics(db, waits, waits.c.route)}

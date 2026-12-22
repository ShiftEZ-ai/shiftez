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
        fields = {"correlation_id": correlation_id, "department_id": actor.department_id, "route": event.route,
                  "release": batch.release}
        if event.kind == "vital":
            log.info("client_telemetry_vital", extra={**fields, "metric_name": event.metric_name, "value_ms": event.value_ms})
        else:
            log.warning("client_telemetry_error", extra={
                **fields, "kind": event.kind, "fingerprint": fingerprint(event), "error": event.message,
                "frames": event.frames, "count": event.count, "client_correlation_ids": event.correlation_ids})


def store(db, actor, batch):
    bind_organisation(db, actor.organisation_id)
    moment = m.now()
    db.add_all(m.ClientTelemetryEvent(
        organisation_id=actor.organisation_id, department_id=actor.department_id, created_at=moment,
        release=batch.release, fingerprint=None if event.kind == "vital" else fingerprint(event),
        **{**event.model_dump(mode="json"), "message": event.message or None}) for event in batch.events)


def _metrics(db, scope, *by):
    """Nearest-rank percentiles, ranked in the database: the same query on PostgreSQL and SQLite."""
    E = m.ClientTelemetryEvent
    group = (E.metric_name, *by)
    ranked = select(*group, E.value_ms, func.row_number().over(partition_by=group, order_by=E.value_ms).label("place"),
                    func.count().over(partition_by=group).label("samples")).where(*scope, E.kind == "vital").subquery()
    keys = [ranked.c[column.key] for column in group]
    percentile = [func.min(case((ranked.c.place * 100 >= ranked.c.samples * p, ranked.c.value_ms))).label(f"p{p}")
                  for p in (50, 75, 95)]
    samples = func.max(ranked.c.samples).label("samples")
    rows = db.execute(select(*keys, *percentile, samples).group_by(*keys)
                      .order_by(samples.desc(), *keys).limit(LIMITS["route_rows"])).mappings()
    return [{**row, "budget_ms": s.CLIENT_METRIC_BUDGETS_MS.get(row["metric_name"])} for row in rows]


def _error_groups(db, scope):
    E = m.ClientTelemetryEvent
    scope = (*scope, E.kind != "vital")
    groups = db.execute(select(E.fingerprint, func.sum(E.count).label("count"), func.max(E.created_at).label("last_seen_at"),
                               func.count(func.distinct(E.route)).label("routes_total"))
                        .where(*scope).group_by(E.fingerprint)
                        .order_by(func.max(E.created_at).desc(), E.fingerprint).limit(LIMITS["groups"])).mappings().all()
    ids = [group["fingerprint"] for group in groups]
    place = func.row_number().over(partition_by=E.fingerprint, order_by=(E.created_at.desc(), E.id)).label("place")
    recent = select(E.id, place).where(*scope, E.fingerprint.in_(ids)).subquery()
    latest, references, routes = {}, {}, {}
    for row in db.scalars(select(E).join(recent, recent.c.id == E.id).where(recent.c.place <= 5).order_by(recent.c.place)):
        latest.setdefault(row.fingerprint, row)
        references.setdefault(row.fingerprint, {}).update(dict.fromkeys(row.correlation_ids))
    pages = select(E.fingerprint, E.route, func.row_number().over(
        partition_by=E.fingerprint, order_by=(func.sum(E.count).desc(), E.route)).label("place")).where(
        *scope, E.fingerprint.in_(ids)).group_by(E.fingerprint, E.route).subquery()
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
    scope = (E.organisation_id == actor.organisation_id, E.department_id == actor.department_id,
             E.created_at > moment - timedelta(days=LIMITS["window_days"]))
    window, day, routes, groups = db.execute(select(
        func.coalesce(func.sum(E.count), 0),
        func.coalesce(func.sum(case((E.created_at > moment - timedelta(hours=24), E.count))), 0),
        func.count(func.distinct(E.route)), func.count(func.distinct(E.fingerprint)),
    ).where(*scope, E.kind != "vital")).one()
    return {"observed_at": moment, "window_days": LIMITS["window_days"], "retention_days": LIMITS["retention_days"],
            "errors_24h": day, "errors_window": window, "affected_routes": routes,
            "error_groups": _error_groups(db, scope) if groups else [], "error_groups_total": groups,
            "metrics": _metrics(db, scope), "route_metrics": _metrics(db, scope, E.route)}

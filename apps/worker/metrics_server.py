"""Optional loopback scrape target for the worker's own registry."""
from contextlib import contextmanager
import socket
from threading import Thread

from sqlalchemy import func, select

from apps.api import metrics, models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .provider_metrics import Provider

_CHANNELS = ("email", "push")
_STATES = ("failed", "retry")


def refresh_worker_gauges(engine, worker_id):
    # Count the whole durable backlog, including jobs waiting on a predecessor. Do this
    # only at scrape time, never on the lease path or once per organisation.
    with transaction(engine) as db:
        depth, oldest = db.execute(select(func.count(), func.min(m.Job.created_at))
                                   .where(m.Job.status == "queued")).one()
        last_seen = db.scalar(select(m.WorkerHeartbeat.last_seen_at).where(m.WorkerHeartbeat.worker_id == worker_id))
        deliveries = {(channel, state): count for channel, state, count in db.execute(
            select(m.Outbox.kind, m.Outbox.state, func.count())
            .where(m.Outbox.kind.in_(_CHANNELS), m.Outbox.state.in_(_STATES))
            .group_by(m.Outbox.kind, m.Outbox.state))}
    for channel in _CHANNELS:
        for state in _STATES:
            metrics.REGISTRY.set("worker_delivery_backlog", deliveries.get((channel, state), 0),
                                 {"channel": channel, "state": state})
    now = m.now()
    metrics.record_worker_queue(depth, (now - aware(oldest)).total_seconds() if oldest else None)
    age = max(0, (now - aware(last_seen)).total_seconds()) if last_seen else float("inf")
    metrics.REGISTRY.set("worker_heartbeat_age_seconds", age)


def _metrics_app(token, engine, worker_id):
    from starlette.applications import Starlette
    from starlette.routing import Route

    # A push-only process never writes a job heartbeat or owns the shared queue gauges.
    def refresh(db_engine):
        refresh_worker_gauges(db_engine, worker_id)

    def endpoint(request):
        return metrics.scrape(request, token, engine, refresh=refresh if worker_id is not None else None)

    return Starlette(routes=[Route("/metrics", endpoint, methods=["GET"])])


@contextmanager
def worker_metrics_server(token, engine, worker_id, *, port):
    for provider in Provider:
        provider.initialize()
    if port is None:
        yield
        return

    import uvicorn
    app = _metrics_app(token, engine, worker_id)
    config = uvicorn.Config(app, log_config=None, access_log=False, lifespan="off", ws="none",
                            proxy_headers=False, limit_concurrency=4, timeout_graceful_shutdown=2)
    server = uvicorn.Server(config)
    # Bind synchronously so an occupied port fails startup before claiming work.
    with socket.create_server(("127.0.0.1", port)) as listener:
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, name="worker-metrics", daemon=True)
        thread.start()
        try:
            yield listener.getsockname()[1]
        finally:
            server.should_exit = True
            thread.join(timeout=3)

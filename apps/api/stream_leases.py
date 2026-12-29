"""Short database leases for open event streams."""
from datetime import timedelta, timezone
import logging

from anyio import CancelScope
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from . import models as m
from .db import DatabaseWriteTimeout, DatabaseWriterBusy, liveness_write


PING_SECONDS = 20
LEASE_TTL = timedelta(seconds=3 * PING_SECONDS)
STREAMS_PER_IDENTITY = 12
log = logging.getLogger("rota.api")


def _now(db):
    # All API processes and the worker use the same clock on PostgreSQL.
    if db.get_bind().dialect.name == "postgresql":
        return db.scalar(select(func.clock_timestamp())).astimezone(timezone.utc)
    return m.now()


def _lock_identity(db, identity_id):
    # PostgreSQL serializes this identity's admission and renewal. SQLite
    # already holds its write lock before the operation (BEGIN IMMEDIATE).
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(hashtext('event-stream-lease'), hashtext(:identity_id))"),
                   {"identity_id": identity_id})


def acquire(engine, identity_id):
    lease_id = m.uid()

    def claim(db):
        _lock_identity(db, identity_id)
        moment = _now(db)
        lease = m.EventStreamLease
        active = db.scalar(select(func.count()).select_from(lease).where(
            lease.identity_id == identity_id, lease.expires_at > moment))
        if active >= STREAMS_PER_IDENTITY:
            return None
        db.add(lease(id=lease_id, identity_id=identity_id, expires_at=moment + LEASE_TTL))
        return lease_id

    return liveness_write(engine, claim, context={"route": "events", "phase": "lease_admission"})


def renew(engine, identity_id, lease_id):
    def extend(db):
        # Otherwise an admission could count the lease as expired while a
        # renewal that started before expiry is still waiting to commit.
        _lock_identity(db, identity_id)
        moment = _now(db)
        lease = m.EventStreamLease
        return db.execute(update(lease).where(lease.id == lease_id, lease.identity_id == identity_id,
            lease.expires_at > moment).values(expires_at=moment + LEASE_TTL)).rowcount == 1

    return liveness_write(engine, extend, context={"route": "events", "phase": "lease_renewal"})


def release(engine, lease_id):
    liveness_write(engine, lambda db: db.execute(delete(m.EventStreamLease).where(m.EventStreamLease.id == lease_id)),
                   context={"route": "events", "phase": "lease_release"})


def prune_expired(db, batch):
    lease = m.EventStreamLease
    expired = lease.expires_at <= _now(db)
    ids = select(lease.id).where(expired).order_by(lease.expires_at, lease.id).limit(batch)
    # Recheck the predicate on the target row if a concurrent renewal won.
    return db.execute(delete(lease).where(expired, lease.id.in_(ids.scalar_subquery()))).rowcount


class LeasedStream:
    """Owns a lease even if the response closes before its first body chunk."""

    def __init__(self, iterator, engine, lease_id):
        self.iterator, self.engine, self.lease_id = iterator, engine, lease_id

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await anext(self.iterator)

    async def aclose(self):
        with CancelScope(shield=True):
            try:
                await self.iterator.aclose()
            finally:
                try:
                    await run_in_threadpool(release, self.engine, self.lease_id)
                except (DatabaseWriteTimeout, DatabaseWriterBusy, SQLAlchemyError) as exc:
                    log.warning("event_stream_lease_release_failed", extra={"error_code": type(exc).__name__})

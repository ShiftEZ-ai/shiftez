"""Fixed-window request limits shared by every worker through the database.

Each subject costs one upsert in a short transaction: failed and rejected
requests still count, and no row lock is held while the request runs.
The first hit of a window also prunes expired counters through the expires_at index.
"""
from datetime import datetime, timedelta, timezone
from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from . import models as m
from .auth import digest
from .db import liveness_write, transaction
from .errors import Problem


def counter_key(scope: str, subject: str, window: int, moment):
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    elapsed = moment - epoch
    start = (elapsed.days * 86400 + elapsed.seconds) // window * window
    ends = epoch + min(timedelta(seconds=start + window), datetime.max.replace(tzinfo=timezone.utc) - epoch)
    return digest(f"{scope}:{subject}:{start}"), ends


def hit(conn, scope: str, subject: str, window: int, moment):
    """Increment one shared window counter inside the caller's transaction."""
    key, ends = counter_key(scope, subject, window, moment)
    insert = pg_insert if conn.dialect.name == "postgresql" else sqlite_insert
    row = insert(m.RateLimit).values(key_hash=key, hits=1, expires_at=ends)
    hits = conn.execute(row.on_conflict_do_update(index_elements=["key_hash"], set_={"hits": m.RateLimit.hits + 1})
                        .returning(m.RateLimit.hits)).scalar_one()
    if hits == 1:
        conn.execute(delete(m.RateLimit).where(m.RateLimit.expires_at < moment))
    return hits, ends


def enforce(engine, scope: str, subjects, limit: int, window: int, message: str, *, deadline=None):
    """Raise 429 once any subject exceeds `limit` hits in the current `window` seconds; limit <= 0 disables.
    With ``deadline`` (the request's), the count waits for its row no longer than the request has left."""
    subjects = [s for s in subjects if s]
    if limit <= 0 or not subjects:
        return
    def count(conn):
        moment = m.now()
        for subject in subjects:
            hits, ends = hit(conn, scope, subject, window, moment)
            if hits > limit:
                wait = max(1, int((ends - moment).total_seconds() + 0.999))
                return Problem(429, "RATE_LIMITED", message, {"retry_after": wait})

    # The upsert locks only this counter row; it never needs the rota advisory writer.
    problem = liveness_write(engine, lambda db: count(db.connection()),
                             context={"rate_limit_scope": scope}, deadline=deadline)
    if problem:
        raise problem  # Commit every counted subject before refusing the request.


def enforce_with_metadata(engine, scope: str, subjects, limit: int, window: int, message: str, *, deadline=None):
    """Count one quota subject and return the standard header values.

    This intentionally shares :func:`hit` with the existing limits.  Counters
    remain bounded fixed windows in the database and rejected requests are
    counted, so every API process observes the same boundary.
    """
    subjects = [subject for subject in subjects if subject]
    if limit <= 0 or not subjects:
        return {"remaining": limit, "reset": 0}

    def count(conn):
        moment = m.now()
        values = []
        for subject in subjects:
            hits, ends = hit(conn, scope, subject, window, moment)
            wait = max(1, int((ends - moment).total_seconds() + 0.999))
            values.append((hits, wait))
        exceeded = next(((hits, wait) for hits, wait in values if hits > limit), None)
        if exceeded:
            hits, wait = exceeded
            return Problem(429, "RATE_LIMITED", message, {"retry_after": wait, "limit": limit,
                                                            "remaining": 0, "reset": wait})
        hits, wait = values[0]
        return {"remaining": max(0, limit - hits), "reset": wait}

    result = liveness_write(engine, lambda db: count(db.connection()),
                            context={"rate_limit_scope": scope}, deadline=deadline)
    if isinstance(result, Problem):
        raise result
    return result


def session_identity(engine, token: str | None, *, deadline=None) -> str | None:
    """Identity behind a session cookie, so all of one person's sessions share a limit. Bad tokens fail later in authentication.
    With ``deadline`` (the request's), the lookup's checkout and statement end by it."""
    if not token:
        return None
    query = select(m.Session.identity_id).where(m.Session.token_hash == digest(token))
    if deadline is not None:
        with transaction(engine, deadline=deadline) as db:
            return db.scalar(query)
    with engine.connect() as conn:
        return conn.scalar(query)

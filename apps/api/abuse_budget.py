"""Atomic weighted admission shared by API processes and workers.

Unlike the legacy identity counters, these rows are organisation-scoped and retain
only aggregate usage.  A database failure refuses the operation so an unavailable
ledger cannot become an unbounded bypass.
"""
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from . import models as m
from .auth import digest
from .db import bind_organisation, liveness_write, transaction
from .errors import Problem

WINDOW_SECONDS = 3600
CATEGORIES = ("api", "export", "command", "background", "outbound")
_CATEGORY_COLUMNS = {name: f"{name}_units" for name in CATEGORIES}


def window(moment: datetime, seconds: int = WINDOW_SECONDS):
    moment = moment.astimezone(UTC)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    start = epoch + timedelta(seconds=int((moment - epoch).total_seconds()) // seconds * seconds)
    return start, start + timedelta(seconds=seconds)


def _problem(code, message, *, retry_after=None):
    return Problem(429, code, message, {"retry_after": retry_after} if retry_after is not None else None)


def _consume(db, organisation_id: str, category: str, weight: int, limit: int, moment: datetime):
    if category not in _CATEGORY_COLUMNS:
        raise ValueError(f"unknown organisation abuse budget category: {category}")
    if weight <= 0 or limit <= 0:
        return None
    start, end = window(moment)
    table = m.OrganisationAbuseBudget.__table__
    column = getattr(table.c, _CATEGORY_COLUMNS[category])
    insert = pg_insert if db.bind.dialect.name == "postgresql" else sqlite_insert
    stmt = insert(table).values(organisation_id=organisation_id, window_start=start, window_end=end,
                                consumed=weight, **{_CATEGORY_COLUMNS[category]: weight})
    row = db.execute(stmt.on_conflict_do_update(
        index_elements=[table.c.organisation_id, table.c.window_start],
        set_={"consumed": table.c.consumed + weight, _CATEGORY_COLUMNS[category]: column + weight,
              "window_end": end},
    ).returning(table.c.consumed, table.c.window_end, column)).one()
    if row.consumed > limit:
        window_end = row.window_end
        if window_end.tzinfo is None:
            window_end = window_end.replace(tzinfo=UTC)
        retry_after = max(1, int((window_end - moment).total_seconds() + 0.999))
        return _problem("ORGANISATION_BUDGET_EXCEEDED",
                        "This organisation has reached its shared usage budget; try again later",
                        retry_after=retry_after)
    return None


def consume(engine, organisation_id: str, category: str, weight: int, limit: int, *, moment=None, deadline=None):
    """Consume weighted units in a short tenant-bound transaction.

    The counter is committed even when the caller is refused for exceeding the
    ceiling, matching the existing rate-limit semantics.
    """
    if weight <= 0 or limit <= 0:
        return
    moment = moment or m.now()
    try:
        problem = liveness_write(
            engine.execution_options(rota_organisation_id=organisation_id),
            lambda db: _consume(db, organisation_id, category, weight, limit, moment),
            context={"organisation_budget_category": category}, deadline=deadline)
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise Problem(503, "ORGANISATION_BUDGET_UNAVAILABLE",
                      "Organisation usage admission is temporarily unavailable; try again later") from exc
    if problem:
        raise problem


def weight(settings, category: str) -> int:
    return getattr(settings, f"abuse_budget_{category}_weight")


def organisation_for_session(engine, token: str | None, *, deadline=None):
    if not token:
        return None
    query = select(m.Department.organisation_id).join(
        m.Session, m.Session.department_id == m.Department.id
    ).where(m.Session.token_hash == digest(token))
    if deadline is not None:
        with transaction(engine, deadline=deadline) as db:
            return db.scalar(query)
    with engine.connect() as conn:
        return conn.scalar(query)


def consume_in_transaction(db, organisation_id: str, category: str, weight: int, limit: int, *, moment=None):
    """Consume from an already tenant-bound transaction, for worker claim paths."""
    if weight <= 0 or limit <= 0:
        return
    bound = db.info.get("rota_organisation_id")
    if bound not in (None, organisation_id):
        raise RuntimeError("organisation abuse budget crossed tenant context")
    if bound is None:
        bind_organisation(db, organisation_id)
    problem = _consume(db, organisation_id, category, weight, limit, moment or m.now())
    if problem:
        raise problem


def usage(engine, organisation_id: str, limit: int, *, moment=None):
    moment = moment or m.now()
    start, end = window(moment)
    try:
        with transaction(engine.execution_options(rota_organisation_id=organisation_id)) as db:
            row = db.scalar(select(m.OrganisationAbuseBudget).where(
                m.OrganisationAbuseBudget.organisation_id == organisation_id,
                m.OrganisationAbuseBudget.window_start == start))
            values = {category: (getattr(row, _CATEGORY_COLUMNS[category]) if row else 0) for category in CATEGORIES}
            consumed = row.consumed if row else 0
            return {"limit": limit, "consumed": consumed, "remaining": max(0, limit - consumed),
                    "window_start": start.isoformat(), "window_end": end.isoformat(), "categories": values}
    except (SQLAlchemyError, OSError, TimeoutError) as exc:
        raise Problem(503, "ORGANISATION_BUDGET_UNAVAILABLE",
                      "Organisation usage is temporarily unavailable; try again later") from exc


def prune(db, moment=None, batch=1000):
    """Bound disposable ledger growth. Call from existing worker housekeeping."""
    moment = moment or m.now()
    return db.execute(delete(m.OrganisationAbuseBudget).where(
        m.OrganisationAbuseBudget.window_end < moment).execution_options(synchronize_session=False)).rowcount

"""Organisation-scoped usage reads and entitlement admission."""
from collections.abc import Mapping
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, null, select

from packages.domain.entitlements import JOB_RESOURCES, evaluate_admission, quota_value, resource_for_job
from packages.domain.time import aware, local_midnight
from packages.domain.usage import JobUsage, UsageTotals

from .. import models as m
from ..db import bind_organisation
from . import billing
from .job_reads import seconds_column


def _organisation(db, organisation_id: str, *, lock=False):
    bind_organisation(db, organisation_id)
    query = select(m.Organisation).where(m.Organisation.id == organisation_id)
    organisation = db.scalar(query.with_for_update() if lock else query)
    if organisation is None:
        raise ValueError('Organisation not found')
    return organisation


def _period(organisation, subscription, starts: date | None, ends: date | None, *, when: datetime | None = None):
    zone = ZoneInfo(organisation.timezone)
    today = aware(when or m.now()).astimezone(zone).date()
    if starts is None and ends is None and subscription and subscription.activated_on and billing.status(subscription, today) == 'active':
        starts, ends = billing.period(subscription.activated_on, subscription.terms['interval'], today)
    else:
        starts = starts or today.replace(day=1)
        if ends is None:
            ends = date(starts.year + (starts.month == 12), 1 if starts.month == 12 else starts.month + 1, 1)
    if starts >= ends:
        raise ValueError('Usage period must end after it starts')
    if (ends - starts).days > 366:
        raise ValueError('Usage period is limited to 366 days')
    return starts, ends


def _queue_seconds(row) -> float | None:
    started = row.started_at if row.attempts <= 1 else None
    if isinstance(row.history, list):
        for entry in row.history:
            if isinstance(entry, Mapping) and entry.get('attempt') == 1 and entry.get('started_at'):
                started = entry['started_at']
                break
    if not isinstance(started, (str, datetime)):
        return None
    try:
        return max(0.0, (aware(started) - aware(row.created_at)).total_seconds())
    except (TypeError, ValueError):
        return None


def _receipts(model, organisation, starts, ends, *columns):
    return select(*columns).select_from(model).join(m.Department, m.Department.id == model.department_id).where(
        m.Department.organisation_id == organisation.id,
        model.created_at >= local_midnight(starts, organisation.timezone),
        model.created_at < local_midnight(ends, organisation.timezone),
        model.error_code.is_(None) | ~model.error_code.startswith('ENTITLEMENT_', autoescape=True))


def organisation_usage(db, organisation_id: str, *, starts: date | None = None, ends: date | None = None,
                       limit: int = 100, offset: int = 0) -> dict:
    """Read only measurement columns for one tenant, with bounded deterministic paging."""
    if not 1 <= limit <= 100 or not 0 <= offset <= 1_000_000:
        raise ValueError('Usage pagination is outside its supported bounds')
    organisation = _organisation(db, organisation_id)
    subscription = billing._subscription(db, organisation_id)
    starts, ends = _period(organisation, subscription, starts, ends)
    job, ai = m.Job, m.ScoreCheckExtractionJob
    regular = _receipts(job, organisation, starts, ends,
        job.id, job.kind, job.status, job.attempts, job.created_at, job.started_at,
        job.read_metadata['attempt_history'].label('history'),
        seconds_column(db, job.result, ('phase_timings', 'request_preparation_seconds')).label('preparation'),
        seconds_column(db, job.result, ('search_elapsed_seconds',)).label('search'), literal(False).label('ai'),
        literal(0).label('ai_call_reservations'))
    # Each unique (job, attempt) row reserves a call. Count in place to keep one receipt per job.
    reservations = select(func.count()).select_from(m.AiCall).where(
        m.AiCall.job_id == ai.id, m.AiCall.department_id == ai.department_id).scalar_subquery()
    readings = _receipts(ai, organisation, starts, ends,
        ai.id, literal('score_check'), ai.state, literal(1), ai.created_at, ai.started_at,
        null(), null(), null(), literal(True), reservations)
    receipts = regular.union_all(readings).subquery()
    # Each source joins one department per primary key. Stream those unique jobs once
    # so even under READ COMMITTED the page and both totals see the same attempts.
    query = select(receipts).order_by(receipts.c.created_at, receipts.c.id, receipts.c.ai)
    period, page = UsageTotals(), UsageTotals()
    with db.execute(query.execution_options(yield_per=100)) as rows:
        for index, row in enumerate(rows):
            usage = JobUsage(job_id=f'{row.ai}:{row.id}', kind=row.kind, status=row.status, attempts=row.attempts,
                             queue_seconds=_queue_seconds(row), preparation_seconds=row.preparation,
                             search_seconds=row.search, ai_call_reservations=row.ai_call_reservations)
            period.add(usage)
            if offset <= index < offset + limit:
                page.add(usage)
    return {**page.summary(), 'period_totals': period.summary(),
            'period': {'starts_on': starts.isoformat(), 'ends_on': ends.isoformat()},
            'pagination': {'limit': limit, 'offset': offset, 'total': period.jobs,
                           'has_more': offset + limit < period.jobs}}


def _job_count(db, organisation, resource, starts, ends, *, exclude_job_id=None) -> int:
    kinds = [kind for kind, key in JOB_RESOURCES.items() if key == resource]
    query = _receipts(m.Job, organisation, starts, ends, func.count()).where(m.Job.kind.in_(kinds))
    if exclude_job_id is not None and resource != 'ai_jobs':
        query = query.where(m.Job.id != exclude_job_id)
    total = db.scalar(query)
    if resource == 'ai_jobs':
        ai = m.ScoreCheckExtractionJob
        readings = _receipts(ai, organisation, starts, ends, func.count())
        if exclude_job_id is not None:
            readings = readings.where(ai.id != exclude_job_id)
        total += db.scalar(readings)
    return total


def admit_job(db, organisation_id: str, kind: str, *, when: datetime | None = None, exclude_job_id=None):
    """Serialize quota checks with the durable insert, including in non-serialized worker transactions."""
    organisation = _organisation(db, organisation_id, lock=True)
    subscription = billing._subscription(db, organisation_id)
    starts, ends = _period(organisation, subscription, None, None, when=when)
    resource = resource_for_job(kind)
    limits = subscription.terms.get('limits') if subscription else {}
    try:
        limit = quota_value(limits, resource)
    except ValueError:
        return evaluate_admission(None, 0, None, period_start=starts, period_end=ends)
    used = (_job_count(db, organisation, resource, starts, ends, exclude_job_id=exclude_job_id)
            if resource and limit is not None else 0)
    return evaluate_admission(resource, used, limit, period_start=starts, period_end=ends)

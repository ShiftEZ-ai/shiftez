"""Organisation-scoped usage reads and entitlement admission."""
from collections.abc import Mapping
from itertools import chain
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from packages.domain.entitlements import evaluate_admission, quota_value, resource_for_job
from packages.domain.time import aware, local_midnight
from packages.domain.usage import JobUsage, summarise_usage

from .. import models as m
from ..db import bind_organisation
from . import billing


ENTITLEMENT_REJECTION_PREFIX = 'ENTITLEMENT_'


def _organisation(db, organisation_id: str, *, lock=False):
    query = select(m.Organisation).where(m.Organisation.id == organisation_id)
    return db.scalar(query.with_for_update() if lock else query)


def _period(db, organisation_id: str, starts: date | None, ends: date | None, *, when: datetime | None = None):
    organisation = _organisation(db, organisation_id)
    if organisation is None:
        raise ValueError('Organisation not found')
    zone = ZoneInfo(organisation.timezone)
    subscription = db.scalar(select(m.OrganisationSubscription).where(
        m.OrganisationSubscription.organisation_id == organisation_id))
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
    if started is None:
        return None
    try:
        return max(0.0, (aware(started) - aware(row.created_at)).total_seconds())
    except (TypeError, ValueError):
        return None


def organisation_usage(db, organisation_id: str, *, starts: date | None = None, ends: date | None = None,
                       limit: int = 100, offset: int = 0) -> dict:
    """Read only measurement columns for one tenant, with bounded deterministic paging."""
    if not 1 <= limit <= 100 or not 0 <= offset <= 1_000_000:
        raise ValueError('Usage pagination is outside its supported bounds')
    bind_organisation(db, organisation_id)
    starts, ends = _period(db, organisation_id, starts, ends)
    organisation = _organisation(db, organisation_id)
    zone = organisation.timezone
    begin = local_midnight(starts, zone)
    finish = local_midnight(ends, zone)
    counted_job = (m.Job.error_code.is_(None)
                   | ~m.Job.error_code.like(f'{ENTITLEMENT_REJECTION_PREFIX}%'))
    scope = (m.Department.organisation_id == organisation_id, m.Job.created_at >= begin,
             m.Job.created_at < finish, counted_job)
    total = db.scalar(select(func.count()).select_from(m.Job).join(m.Department, m.Department.id == m.Job.department_id)
                      .where(*scope)) or 0
    total += db.scalar(select(func.count()).select_from(m.ScoreCheckExtractionJob).join(
        m.Department, m.Department.id == m.ScoreCheckExtractionJob.department_id).where(
            m.Department.organisation_id == organisation_id,
            m.ScoreCheckExtractionJob.created_at >= begin, m.ScoreCheckExtractionJob.created_at < finish,
            (m.ScoreCheckExtractionJob.error_code.is_(None)
             | ~m.ScoreCheckExtractionJob.error_code.like(f'{ENTITLEMENT_REJECTION_PREFIX}%')))) or 0
    rows = db.execute(select(
        m.Job.id, m.Job.kind, m.Job.status, m.Job.attempts, m.Job.created_at, m.Job.started_at,
        m.Job.read_metadata['attempt_history'].label('history'),
        m.Job.result[('phase_timings', 'request_preparation_seconds')].label('preparation'),
        m.Job.result['search_elapsed_seconds'].label('search'),
    ).join(m.Department, m.Department.id == m.Job.department_id).where(*scope)
        .order_by(m.Job.created_at, m.Job.id).limit(offset + limit))
    ai_rows = db.execute(select(m.ScoreCheckExtractionJob.id, m.ScoreCheckExtractionJob.state,
                                m.ScoreCheckExtractionJob.created_at, m.ScoreCheckExtractionJob.started_at)
        .join(m.Department, m.Department.id == m.ScoreCheckExtractionJob.department_id)
        .where(m.Department.organisation_id == organisation_id,
               m.ScoreCheckExtractionJob.created_at >= begin, m.ScoreCheckExtractionJob.created_at < finish,
               (m.ScoreCheckExtractionJob.error_code.is_(None)
                | ~m.ScoreCheckExtractionJob.error_code.like(f'{ENTITLEMENT_REJECTION_PREFIX}%')))
        .order_by(m.ScoreCheckExtractionJob.created_at, m.ScoreCheckExtractionJob.id).limit(offset + limit))
    receipts = sorted(chain(
        (JobUsage(job_id=row.id, kind=row.kind, status=row.status, attempts=row.attempts,
                  queue_seconds=_queue_seconds(row), preparation_seconds=row.preparation, search_seconds=row.search,
                  recorded_at=row.created_at) for row in rows),
        (JobUsage(job_id=row.id, kind='score_check', status=row.state, attempts=1,
                  queue_seconds=((aware(row.started_at) - aware(row.created_at)).total_seconds()
                                 if row.started_at else None), recorded_at=row.created_at) for row in ai_rows),
    ), key=lambda item: (item.recorded_at, item.job_id))[offset:offset + limit]
    summary = summarise_usage(receipts)
    return {**summary, 'period': {'starts_on': starts.isoformat(), 'ends_on': ends.isoformat()},
            'pagination': {'limit': limit, 'offset': offset, 'total': total, 'has_more': offset + limit < total}}


def _job_count(db, organisation_id: str, kind: str, starts: date, ends: date, *, exclude_job_id=None) -> int:
    organisation = _organisation(db, organisation_id)
    if organisation is None:
        raise ValueError('Organisation not found')
    begin = local_midnight(starts, organisation.timezone)
    finish = local_midnight(ends, organisation.timezone)
    counted_job = (m.Job.error_code.is_(None)
                   | ~m.Job.error_code.like(f'{ENTITLEMENT_REJECTION_PREFIX}%'))
    query = select(func.count()).select_from(m.Job).join(m.Department, m.Department.id == m.Job.department_id).where(
        m.Department.organisation_id == organisation_id, m.Job.created_at >= begin, m.Job.created_at < finish,
        counted_job)
    resource = resource_for_job(kind)
    if resource == 'solver_jobs':
        query = query.where(m.Job.kind == 'generation')
    elif resource == 'ai_jobs':
        query = query.where(m.Job.kind.in_(['score_check', 'score_check_extraction']))
    if exclude_job_id is not None:
        query = query.where(m.Job.id != exclude_job_id)
    total = int(db.scalar(query) or 0)
    if resource == 'ai_jobs':
        ai_query = select(func.count()).select_from(m.ScoreCheckExtractionJob).join(
            m.Department, m.Department.id == m.ScoreCheckExtractionJob.department_id).where(
                m.Department.organisation_id == organisation_id,
                m.ScoreCheckExtractionJob.created_at >= begin, m.ScoreCheckExtractionJob.created_at < finish,
                (m.ScoreCheckExtractionJob.error_code.is_(None)
                 | ~m.ScoreCheckExtractionJob.error_code.like(f'{ENTITLEMENT_REJECTION_PREFIX}%')))
        if exclude_job_id is not None:
            ai_query = ai_query.where(m.ScoreCheckExtractionJob.id != exclude_job_id)
        total += int(db.scalar(ai_query) or 0)
    return total


def admit_job(db, organisation_id: str, kind: str, *, when: datetime | None = None, exclude_job_id=None):
    """Evaluate the same tenant and period quota for API creation and worker claims."""
    bind_organisation(db, organisation_id)
    # This row lock is the authoritative admission boundary. It serializes the
    # count and the following durable insert even for a caller using a
    # non-serialized worker write transaction.
    if _organisation(db, organisation_id, lock=True) is None:
        raise ValueError('Organisation not found')
    when = aware(when or m.now())
    subscription = db.scalar(select(m.OrganisationSubscription).where(
        m.OrganisationSubscription.organisation_id == organisation_id))
    starts, ends = _period(db, organisation_id, None, None, when=when)
    resource = resource_for_job(kind)
    if resource is None:
        return evaluate_admission(None, 0, None, period_start=starts, period_end=ends)
    if resource == 'people':
        used = int(db.scalar(select(func.count()).select_from(m.Person).where(
            m.Person.organisation_id == organisation_id)) or 0)
    elif resource == 'departments':
        used = int(db.scalar(select(func.count()).select_from(m.Department).where(
            m.Department.organisation_id == organisation_id)) or 0)
    else:
        used = _job_count(db, organisation_id, kind, starts, ends, exclude_job_id=exclude_job_id)
    limits = subscription.terms.get('limits', {}) if subscription else {}
    return evaluate_admission(resource, used, quota_value(limits, resource), period_start=starts, period_end=ends)

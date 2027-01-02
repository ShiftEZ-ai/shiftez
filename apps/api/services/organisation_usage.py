"""Organisation-scoped usage reads and entitlement admission."""
from collections.abc import Mapping
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, null, select

from packages.contracts import schemas as s
from packages.domain.entitlements import JOB_RESOURCES, evaluate_admission, quota_value, resource_for_job
from packages.domain.time import aware, local_midnight
from packages.domain.usage import JobUsage, summarise_usage

from .. import models as m
from ..db import bind_organisation
from ..errors import Problem
from . import billing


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
            if starts.year == date.max.year and starts.month == 12:
                raise ValueError('The next month is outside the date range. Specify an end date or start earlier.')
            ends = date(starts.year + (starts.month == 12), 1 if starts.month == 12 else starts.month + 1, 1)
    if starts >= ends:
        raise ValueError('Usage period must end after it starts')
    if (ends - starts).days > 366:
        raise ValueError('Usage period is limited to 366 days')
    return starts, ends


def _usage_midnight(day: date, zone: str) -> datetime:
    try:
        return local_midnight(day, zone)
    except OverflowError:
        raise ValueError('Local midnight falls outside the UTC date range. Choose a later usage start date.') from None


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


def _receipts(model, organisation, starts, ends, *columns):
    return select(*columns).select_from(model).join(m.Department, m.Department.id == model.department_id).where(
        m.Department.organisation_id == organisation.id,
        model.created_at >= _usage_midnight(starts, organisation.timezone),
        model.created_at < _usage_midnight(ends, organisation.timezone),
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
        job.result[('phase_timings', 'request_preparation_seconds')].label('preparation'),
        job.result['search_elapsed_seconds'].label('search'), literal(False).label('ai'))
    readings = _receipts(ai, organisation, starts, ends,
        ai.id, literal('score_check'), ai.state, literal(1), ai.created_at, ai.started_at,
        null(), null(), null(), literal(True))
    receipts = regular.union_all(readings).subquery()
    total = db.scalar(select(func.count()).select_from(receipts))
    rows = db.execute(select(receipts).order_by(
        receipts.c.created_at, receipts.c.id, receipts.c.ai).offset(offset).limit(limit))
    summary = summarise_usage(
        JobUsage(job_id=f'{row.ai}:{row.id}', kind=row.kind, status=row.status, attempts=row.attempts,
                 queue_seconds=_queue_seconds(row), preparation_seconds=row.preparation, search_seconds=row.search,
                 recorded_at=row.created_at) for row in rows)
    return {**summary, 'period': {'starts_on': starts.isoformat(), 'ends_on': ends.isoformat()},
            'pagination': {'limit': limit, 'offset': offset, 'total': total, 'has_more': offset + limit < total}}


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


def _job_totals(db, organisation, starts, ends):
    """All quota counters, including unlimited ones, in a single pass over each receipt table."""
    job = m.Job
    regular = _receipts(job, organisation, starts, ends, job.kind, func.count()).where(
        job.kind.in_(JOB_RESOURCES)).group_by(job.kind)
    readings = _receipts(m.ScoreCheckExtractionJob, organisation, starts, ends, literal('score_check'), func.count())
    totals = dict.fromkeys(JOB_RESOURCES.values(), 0)
    for kind, count in db.execute(regular.union_all(readings)):
        totals[JOB_RESOURCES[kind]] += count
    return totals


def _agreement(subscription):
    if subscription is None:
        return None, s.PlanLimitValues()
    # A missing limits object is invalid at admission. Only omitted individual limits are unbounded.
    try:
        limits = s.PlanLimitValues.model_validate(subscription.terms['limits'])
        agreement = s.PlatformSubscription(
            id=subscription.id, revision=subscription.revision, plan_id=subscription.plan_id,
            interval=subscription.terms['interval'], started_on=subscription.started_on,
            trial_ends_on=subscription.trial_ends_on, activated_on=subscription.activated_on,
            ends_on=subscription.ends_on)
    except (KeyError, TypeError, ValueError):
        raise Problem(409, 'ENTITLEMENT_INVALID', 'The saved subscription terms are invalid') from None
    return agreement, limits


def _quota(used, limit, *, expired=False):
    remaining = None if limit is None else max(0, limit - used)
    return s.PlatformQuota(used=used, limit=limit, remaining=0 if expired else remaining)


def entitlement_snapshot(db, organisation):
    """The target transaction supplies one consistent view. Expiry blocks growth only, not job quotas."""
    when = m.now()
    today = aware(when).astimezone(ZoneInfo(organisation.timezone)).date()
    row = billing._subscription(db, organisation.id)
    agreement, limits = _agreement(row)
    status = billing.status(row, today)
    starts, ends = _period(organisation, row, None, None, when=when)
    expired = row is not None and status not in billing.CURRENT
    usage = {key: _quota(billing._count(db, organisation.id, key, today), getattr(limits, key), expired=expired)
             for key in s.PLAN_LIMITS}
    for key, used in _job_totals(db, organisation, starts, ends).items():
        usage[key] = _quota(used, getattr(limits, key))
    return s.PlatformEntitlements(
        organisation_id=organisation.id, paused=organisation.paused_at is not None, today=today,
        status=status, subscription=agreement, job_period_starts_on=starts, job_period_ends_on=ends,
        usage=s.PlatformQuotaUsage(**usage))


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

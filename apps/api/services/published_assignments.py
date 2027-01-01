"""Reserve issued person-time in the same transaction as the change to the schedule."""
from sqlite3 import SQLITE_CONSTRAINT_TRIGGER

from sqlalchemy import case, func, insert, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.errors import Problem, constraint_name
from packages.domain.overlap import overlap_dates
from packages.domain.period_continuity import (PUBLISHED_PERSON_CONFLICT, PeriodConflictError,
                                               validate_cross_department_published_overlap)
from packages.domain.recurrence import inactive
from packages.domain.time import aware, local_midnight
from . import schedule
from .common import chunked_ids, query_in_chunks

A = m.PublishedAssignment


def _issued(organisation_id, publication, zone):
    """Reserve the participant's whole envelope (including breaks), on the session's start day."""
    snapshot = publication.snapshot
    if not isinstance(snapshot['shifts'], list):
        raise ValueError('Invalid issued sessions')
    shifts = schedule.in_force_shifts(publication, snapshot['shifts'], snapshot.get('timezone') or zone)
    for shift in shifts:
        if not isinstance(shift['participants'], list):
            raise ValueError('Invalid issued participants')
        for person in shift['participants']:
            start, end = aware(person['start']), aware(person['end'])
            if not person['id'] or not person['person_id'] or start >= end:
                raise ValueError('Invalid issued assignment')
            yield dict(organisation_id=organisation_id, department_id=publication.department_id,
                       publication_id=publication.id, workspace_id=publication.workspace_id,
                       assignment_id=person['id'], person_id=person['person_id'],
                       starts_at=start, ends_at=end,
                       blocks_person_time=not inactive(shift), status='published')


def _counted(publication, archived_at, zone, worked):
    if archived_at is None:
        return publication
    kept = schedule.kept_until(publication, archived_at, zone, worked)
    if kept > publication.starts_on:
        return schedule.as_worked(publication, kept)
    return None


def _existing(db, organisation_id, zone, candidates, changing):
    blocking = [row for row in candidates if row['blocks_person_time']]
    if not blocking:
        return
    people = {row['person_id'] for row in blocking}
    lo, hi = min(row['starts_at'] for row in blocking), max(row['ends_at'] for row in blocking)
    query = select(A.organisation_id, A.person_id, A.assignment_id, A.starts_at, A.ends_at,
                   A.status, A.blocks_person_time).where(
        A.organisation_id == organisation_id, A.status == 'published', A.blocks_person_time,
        A.starts_at < hi, A.ends_at > lo)
    for row in query_in_chunks(db, query, A.person_id, people):
        # SQLite returns naive UTC even for DateTime(timezone=True).
        yield dict(row._mapping, starts_at=aware(row.starts_at), ends_at=aware(row.ends_at))

    # Older writers issued no projection. Read just the unprojected current periods that could
    # intersect. A publication's rows are written together, including its nonblocking assignments.
    first, last = overlap_dates(lo, hi)
    P, W, D = m.Publication, m.Workspace, m.Department
    projected = select(A.id).where(A.organisation_id == organisation_id, A.department_id == P.department_id,
                                   A.publication_id == P.id).exists()
    legacy = (select(P, W.archived_at, W.archive_state['worked'].as_boolean())
              .join(W, W.id == P.workspace_id).join(D, D.id == P.department_id)
              .where(D.organisation_id == organisation_id, P.current.is_(True), P.id.not_in(changing),
                     P.starts_on < last, func.coalesce(P.effective_until, P.ends_on) > first, ~projected)
              .options(defer(P.validation)))
    for pub, archived_at, worked in db.execute(legacy).yield_per(1):
        if counted := _counted(pub, archived_at, zone, worked):
            for row in _issued(organisation_id, counted, zone):
                if row['person_id'] in people and row['starts_at'] < hi and row['ends_at'] > lo:
                    yield row


def _conflict():
    # Never expose another rota's people, assignment IDs or the driver's exclusion details.
    return Problem(409, PUBLISHED_PERSON_CONFLICT,
                   'A person already has a duty at this time. Check the assignments before trying again.')


def _overlap_error(error):
    return (constraint_name(error) == 'published_assignments_overlap' or
            (getattr(error.orig, 'sqlite_errorcode', None) == SQLITE_CONSTRAINT_TRIGGER
             and str(error.orig) == 'published_assignments_overlap'))


def _change_status(db, organisation_id, ids, status):
    for batch in chunked_ids(ids, db=db):
        db.execute(update(A).where(A.organisation_id == organisation_id, A.id.in_(batch)).values(status=status))


def _sync(db, actor, zone, current, retired, *, all_departments=False):
    """Reconcile only changed publications. Release outgoing reservations before admitting their successors."""
    org = actor.organisation_id
    changing = [pub.id for pub in current]
    affected = [*changing, *retired]
    scope = select(A.id, A.publication_id, A.assignment_id, A.status).where(A.organisation_id == org)
    if not all_departments:
        scope = scope.where(A.department_id == actor.department_id)
    stored = {(row.publication_id, row.assignment_id): row
              for row in query_in_chunks(db, scope, A.publication_id, affected)}
    candidates, resume, create = [], [], []
    try:
        for pub in current:
            for row in _issued(org, pub, zone):
                previous = stored.pop((pub.id, row['assignment_id']), None)
                if previous is None:
                    create.append(row)
                elif previous.status == 'superseded':
                    resume.append(previous.id)
                else:
                    continue
                candidates.append(row)
        _change_status(db, org, (row.id for row in stored.values() if row.status == 'published'), 'superseded')
        validate_cross_department_published_overlap(candidates, _existing(db, org, zone, candidates, changing))
    except PeriodConflictError:
        raise _conflict() from None
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        raise Problem(409, 'INVALID_PUBLISHED_PERSON_TIME',
                      'The issued duty times could not be verified. Check the published rota.') from None

    try:
        _change_status(db, org, resume, 'published')
        if create:
            db.execute(insert(A), create)
    except IntegrityError as error:
        # The exclusion (or SQLite trigger) has the last word if another writer won after the check.
        if _overlap_error(error):
            raise _conflict() from None
        raise


def publish(db, actor, publication, superseded, trimmed, freed):
    # An archived rota trimmed by free_archived_days still keeps exactly the days already worked.
    retired = [pub.id for pub in freed if not pub.current]
    if superseded:
        retired.append(superseded.id)
    current = [publication, trimmed] if trimmed else [publication]
    _sync(db, actor, db.get(m.Organisation, actor.organisation_id).timezone, current, retired)


def archive_changed(db, actor, workspace):
    """Archive, restore and corrections to worked days can each change which issued duties count."""
    pub = db.scalar(select(m.Publication).where(
        m.Publication.department_id == actor.department_id, m.Publication.workspace_id == workspace.id,
        m.Publication.current.is_(True)).options(defer(m.Publication.validation)))
    if pub is None:
        return
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    counted = _counted(pub, workspace.archived_at, zone, (workspace.archive_state or {}).get('worked'))
    _sync(db, actor, zone, [counted] if counted else [], [] if counted else [pub.id])


def _changed_cutoffs(periods, previous, zone):
    """Separate changed days, same-day shifts of local midnight and fully withdrawn periods."""
    changed, fallback, retired = {}, {}, []
    for pub in periods:
        before = _counted(pub, pub.archived_at, previous, pub.worked)
        after = _counted(pub, pub.archived_at, zone, pub.worked)
        if after is None:
            if before is not None:
                retired.append(pub.id)
        elif before is None or before.effective_until != after.effective_until:
            changed[pub.id] = schedule.until(after)
        elif (end := after.effective_until) and local_midnight(end, previous) != local_midnight(end, zone):
            # Same date, different instant only for snapshots using the organisation's zone.
            fallback[pub.id] = end
    return changed, fallback, retired


def timezone_changed(db, actor, previous, zone):
    """Reconcile archived days and trimmed publications before committing a new local calendar."""
    from apps.api.snapshots import holds_escaped_nul

    P, W, D = m.Publication, m.Workspace, m.Department
    scope = (P.current.is_(True), D.organisation_id == actor.organisation_id,
             or_(W.archived_at.is_not(None), P.effective_until.is_not(None)))
    # Read just the cutoffs first. A zone change can both withdraw and reinstate duties.
    periods = (select(P.id, P.starts_on, P.ends_on, P.effective_until, W.archived_at,
                      W.archive_state['worked'].as_boolean().label('worked'))
               .join(W, W.id == P.workspace_id).join(D, D.id == P.department_id).where(*scope))
    changed, fallback, retired = _changed_cutoffs(db.execute(periods), previous, zone)
    if not changed and not fallback and not retired:
        return
    # Release all lost days together, then check every newly counted reservation against
    # the final schedule. The settings write and these changes roll back on any conflict.
    issued = (select(P).join(W, W.id == P.workspace_id).join(D, D.id == P.department_id)
              .where(*scope).options(defer(P.validation)))
    current = [schedule.as_worked(pub, changed[pub.id]) for (pub,) in query_in_chunks(db, issued, P.id, changed)]
    if fallback:
        # Avoid loading fixed-zone snapshots. PostgreSQL cannot inspect JSON containing escaped NULs.
        issue_zone = case((~holds_escaped_nul(db, P.snapshot), P.snapshot['timezone'].as_string()))
        legacy = issued.where(func.coalesce(issue_zone, '') == '')
        current.extend(schedule.as_worked(pub, fallback[pub.id])
                       for (pub,) in query_in_chunks(db, legacy, P.id, fallback) if not pub.snapshot.get('timezone'))
    _sync(db, actor, zone, current, retired, all_departments=True)
    schedule.forget_archived(db)

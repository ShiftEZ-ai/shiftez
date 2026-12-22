"""Personal reminders follow the current published assignment, including a partial shift."""
import bisect
import hashlib
import weakref
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import and_, or_, select

from apps.api import models as m
from apps.api.auth import roles_of
from apps.api.snapshots import inactive_series_shift_ids
from packages.contracts import duty_reminder_settings as reminder_store
from packages.contracts.notification_audiences import DUTY_REMINDER_EVENT_ID as KIND, duty_reminders_active
from packages.domain.time import aware
from . import published_cover_alerts as duties, schedule
from .people import active_people_on


def event_key(department_id, recipient_id, lineage, start):
    """Opaque deduplication key: operators and older readers see no department, person, duty or time."""
    raw = '\x1f'.join((department_id, recipient_id, lineage, aware(start).astimezone(timezone.utc).isoformat()))
    return f'{KIND}:{hashlib.sha256(raw.encode()).hexdigest()}'


def _staff(db, department_id, day, identity_ids):
    """Current staff bindings for the named identities only, never a department-wide role scan."""
    roles = roles_of(db, department_id, identity_ids, day=day)
    staff = [iid for iid, held in roles.items() if 'staff' in held]
    if not staff:
        return {}
    I, P, D = m.Identity, m.Person, m.Department
    return dict(db.execute(select(I.id, P.id).join(P, P.id == I.person_id)
        .join(D, D.organisation_id == P.organisation_id)
        .where(D.id == department_id, I.id.in_(staff), I.disabled.is_(False), active_people_on(day))).all())


# No application path reads reminder minutes as consent, in any release, with the activation constant on or off: minutes
# alone pause (packages/contracts/duty_reminder_settings.py). Both readers below fail closed, before any query.
# ponytail: nothing is discovered or delivered, even behind the constant, so positive C tests stay red as acceptance
# evidence. Upgrade path: a separate C reads explicit consent records from an integrated per-setting store behind its
# own reader-first release and independent review.

def _leads(db, department_id, identity_ids):
    """Each identity's consented lead minutes. None until C: fail closed."""
    return {}


def _opted_in(db):
    """Each department's identities with consent on. None until C: fail closed, with no version scan."""
    return {}


def _settled(db, keys):
    """Keys whose work reached an Inbox, a channel or a pending state. Only never-delivered suppressed work may return."""
    O, N = m.Outbox, m.Notification
    noted = select(N.id).where(N.outbox_id == O.id).exists()
    return {key for key, state, delivered in db.execute(select(O.event_key, O.state, noted).where(O.event_key.in_(keys)))
            if state != 'superseded' or delivered}


# Per poll and process: at most ROW_FACTOR x limit assignment rows and DEPARTMENTS_PER_POLL departments are read.
# A poll resumes where the previous one stopped, so a large department or a quiet backlog of already-settled rows never
# holds back the rest: every candidate is read again within one full pass.
ROW_FACTOR, DEPARTMENTS_PER_POLL = 4, 16
_positions = weakref.WeakKeyDictionary()  # engine -> where the next poll resumes


def due_checks(db, now, limit):
    """Discover only due starts. Before then a move or opt-out needs no queue rewrite.

    ponytail: each poll reads at most ROW_FACTOR x limit opted-in assignments in their lead windows and
    DEPARTMENTS_PER_POLL departments, resuming in this process where the last poll stopped. A row that becomes due
    behind the resume point waits at most one full pass, so worst-case discovery delay grows with opted-in rows in lead
    windows divided by the per-poll budget. _opted_in reads nothing until C (fail closed).
    Upgrade path: a stored per-department discovery watermark (needs a migration) if measured passes grow too long.
    """
    if not duty_reminders_active():
        return []
    from . import pwa
    opted = _opted_in(db)
    if not opted:
        return []
    position = _positions.setdefault(db.get_bind().engine, {'department': None, 'after': {}})
    order = sorted(opted)
    first = bisect.bisect_left(order, position['department']) if position['department'] else 0
    order = order[first:] + order[:first]
    rows_left, checks = limit * ROW_FACTOR, []
    S, A, P, W, O, D = m.Shift, m.Assignment, m.Publication, m.Workspace, m.Organisation, m.Department
    for visited, department_id in enumerate(order):
        if visited >= DEPARTMENTS_PER_POLL or rows_left <= 0 or len(checks) >= limit:
            position['department'] = department_id
            return checks
        chosen = opted[department_id]
        zone = db.scalar(select(O.timezone).join(D, D.organisation_id == O.id).where(D.id == department_id))
        tz = ZoneInfo(zone)
        policy = pwa.policy(db, department_id)[0]
        leads = {iid: minutes for iid, minutes in chosen.items()
                 if reminder_store.in_range(minutes, policy['duty_reminder_range'])}
        staff = _staff(db, department_id, now.astimezone(tz).date(), leads)
        leads = {iid: lead for iid, lead in leads.items() if iid in staff}
        if not leads:
            position['after'].pop(department_id, None)
            continue
        by_person = defaultdict(list)
        for iid in leads:
            by_person[staff[iid]].append(iid)
        latest = now + timedelta(minutes=max(leads.values()))
        query = schedule.current_publications(db, [department_id], end=latest.astimezone(tz).date() + schedule.DAY,
            as_query=True).join(S, S.workspace_id == W.id).join(A, A.shift_id == S.id).where(
            W.department_id == department_id, W.status == 'published', S.cancelled.is_(False), S.end > now,
            A.person_id.in_(by_person), A.start > now, A.start <= latest).with_only_columns(
            P.id, P.starts_on, P.ends_on, P.effective_until, S.id, duties.duty_lineage(S), S.start,
            A.person_id, A.start.label('assignment_start'), A.id.label('assignment_id')).order_by(None).order_by(A.start, A.id)
        if after := position['after'].get(department_id):
            query = query.where(or_(A.start > after[0], and_(A.start == after[0], A.id > after[1])))
        requested = rows_left
        rows = db.execute(query.limit(requested)).all()
        rows_left -= len(rows)
        finished = len(rows) < requested
        for offset in range(0, len(rows), limit):
            batch = rows[offset:offset + limit]
            checks.extend(_due(db, department_id, tz, now, leads, by_person, batch))
            if len(checks) >= limit and offset + limit < len(rows):
                rows, finished = batch, False
                break
        if finished:
            position['after'].pop(department_id, None)
        else:
            # Resume inside this department: the rows after this point have not been read yet.
            position['after'][department_id] = (rows[-1].assignment_start, rows[-1].assignment_id)
            position['department'] = department_id
            return checks
    position['department'] = None
    return checks


def _due(db, department_id, tz, now, leads, by_person, batch):
    candidates = {}
    for pub, first, end, until, shift, lineage, shift_start, person, start, _ in batch:
        if not first <= aware(shift_start).astimezone(tz).date() < (until or end):
            continue
        start = aware(start)
        for iid in by_person[person]:
            if start > now + timedelta(minutes=leads[iid]):
                continue
            key = event_key(department_id, iid, lineage, start)
            candidates[key] = {'department_id': department_id, 'event_key': key, 'next_attempt_at': now,
                'publication_id': pub, 'shift_id': shift, 'person_id': person, 'recipient_id': iid,
                'lead_minutes': leads[iid], 'duty_start': start.isoformat()}
    if not candidates:
        return []
    settled = _settled(db, candidates)
    fresh = {key: row for key, row in candidates.items() if key not in settled}
    # Discovery and delivery share one predicate, so revived work cannot churn every poll.
    current = resolve(db, department_id, fresh) if fresh else {}
    return [row for key, row in fresh.items() if key in current]


def resolve(db, department_id, pending, *, viewer=None):
    """At delivery require the same start, lead and consent. A tap may follow a later amendment.

    Until activation no reminder is delivered: retained pending work is suppressed, and Inbox rows stay readable.
    """
    if not pending or (viewer is None and not duty_reminders_active()):
        return {}
    from .notification_audience import source_visibility
    visible = source_visibility(db, viewer, m.Publication) if viewer else True
    current = duties.current_duties(db, department_id, {duties.duty_reference(p) for p in pending.values()},
                                    publication_visible=visible, include_started=True)
    if not current:
        return {}
    now = m.now()
    zone = ZoneInfo(next(iter(current.values())).zone)
    recipients = {p['recipient_id'] for p in pending.values()}
    staff = _staff(db, department_id, now.astimezone(zone).date(), recipients)
    leads = _leads(db, department_id, recipients) if not viewer else {}
    series = {d.shift.id for d in current.values() if d.shift.series_id}
    closed = inactive_series_shift_ids(db, series) if series else set()
    A = m.Assignment
    starts = {(shift, person): aware(start) for shift, person, start in db.execute(
        select(A.shift_id, A.person_id, A.start).where(A.shift_id.in_([d.shift.id for d in current.values()]),
            A.person_id.in_({p['person_id'] for p in pending.values()}), A.end > now))}
    result = {}
    for key, payload in pending.items():
        iid, person = payload['recipient_id'], payload['person_id']
        duty = current.get(duties.duty_reference(payload))
        if not duty or duty.shift.id in closed or staff.get(iid) != person or (viewer and viewer.identity_id != iid):
            continue
        start = starts.get((duty.shift.id, person))
        if not start:
            continue
        if not viewer and (leads.get(iid) != payload['lead_minutes'] or start != aware(payload['duty_start'])
                           or not now < start <= now + timedelta(minutes=payload['lead_minutes'])):
            continue
        result[key] = ResolvedReminder(duty.publication_id, duty.workspace, duty.shift, duty.zone, start)
    return result


@dataclass(frozen=True)
class ResolvedReminder(duties.CurrentDuty):
    """The current duty plus this person's own current start, for the Inbox link."""
    start: datetime

    def link(self):
        return {**super().link(), 'duty_start': self.start.isoformat()}

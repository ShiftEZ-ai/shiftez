"""Durable lead-time checks in the existing notification outbox."""
from collections import defaultdict
from dataclasses import replace
from datetime import timedelta
from itertools import batched, groupby
import logging
from zoneinfo import ZoneInfo

from sqlalchemy import func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.services import published_cover_alerts as cover, schedule
from apps.api.services.common import sql_in_read_chunk_size
from packages.contracts.schemas import COVER_ALERT_LEAD_TIMES
from packages.domain.time import aware, local_midnight
from . import organisation_faults

log = logging.getLogger('rota.worker')

# Set in each check this version queues or has looked at again. An earlier version could drop one without every rule.
EVERY_RULE = 'every_rule'
CAUGHT_UP = 'caught_up'  # in the one event that stands for several such checks: their duties


def _first_issued(pub):
    """Find when the same duty and start first appeared in this amendment chain."""
    P, S = m.Publication, m.Shift
    columns = (P.workspace_id, P.supersedes_id, P.created_at)
    chain = select(*columns).where(P.id == pub.id).cte('cover_publications', recursive=True)
    chain = chain.union(select(*columns).join(chain, P.id == chain.c.supersedes_id)
                        .where(P.department_id == pub.department_id))
    issued = aliased(S)
    return select(func.min(chain.c.created_at)).select_from(chain).join(issued, issued.workspace_id == chain.c.workspace_id).where(
        cover.duty_lineage(issued) == cover.duty_lineage(S), issued.start == S.start, issued.cancelled.is_(False)
    ).correlate(S).scalar_subquery()


def _unchecked_shifts(pub, now, hours):
    """The same search for one publication or correlated against a batch of publications."""
    S = m.Shift
    # A cloned duty keeps its lineage across amendments. Keep the check even if no alert is sent.
    key = f'{cover.KIND}:' + pub.department_id + ':' + cover.duty_lineage(S) + f':{hours}'
    checked = select(m.Outbox.id).where(m.Outbox.event_key == key).correlate_except(m.Outbox).exists()
    return select(S.id, S.start, key).where(
        S.workspace_id == pub.workspace_id, S.cancelled.is_(False),
        S.start > now, S.start <= now + timedelta(hours=hours), ~checked)


def _possible_publications(db, departments, now, limit):
    P, W = m.Publication, m.Workspace
    # Only combine neighbours: the limit must still take the same prefix in department order.
    size = min(max(1, limit), sql_in_read_chunk_size(db))
    for (leads, zone), group in groupby(departments, key=lambda row: (row.cover_alert_lead_hours, row.timezone)):
        tz = ZoneInfo(zone)
        first = now.astimezone(tz).date()
        last = (now + timedelta(hours=max(leads))).astimezone(tz).date() + schedule.DAY
        for batch in batched(group, size):
            order = {row.id: i for i, row in enumerate(batch)}
            query = schedule.current_publications(db, order, first, last, light=True, as_query=True)
            query = query.where(W.department_id == P.department_id, W.status == 'published')
            if len(batch) == 1:
                # No round trips to share, including when only one check is wanted.
                publications = db.scalars(query)
            else:
                # A negative match rules out the whole publication. Local dates and first issue still decide below.
                query = query.where(or_(*(_unchecked_shifts(P, now, hours).exists() for hours in leads)))
                # Stable sort keeps current_publications' order within each department.
                publications = sorted(db.scalars(query), key=lambda pub: order[pub.department_id])
            for pub in publications:
                yield pub, leads, tz


def due_checks(db, organisation_id, now, limit):
    """One organisation's due checks. Its rotas are read, so the transaction names it."""
    checks = []
    D, O, S = m.Department, m.Organisation, m.Shift
    departments = db.execute(select(D.id, D.cover_alert_lead_hours, O.timezone)
        .join(O, O.id == D.organisation_id).where(O.id == organisation_id, O.paused_at.is_(None)).order_by(D.id)).all()
    for pub, lead_hours, tz in _possible_publications(db, departments, now, limit):
        pub_start = local_midnight(pub.starts_on, tz)
        pub_end = local_midnight(schedule.until(pub), tz)
        first_issued = _first_issued(pub) if pub.supersedes_id else literal(aware(pub.created_at))
        for hours in lead_hours:
            lead = timedelta(hours=hours)
            query = _unchecked_shifts(pub, now, hours).add_columns(first_issued).where(
                S.start >= pub_start, S.start < pub_end).order_by(S.start, S.id)
            with db.execute(query.execution_options(yield_per=limit)) as rows:
                for shift_id, start, event_key, issued_at in rows:
                    start = aware(start)
                    if start < aware(issued_at) + lead:
                        continue
                    checks.append({'department_id': pub.department_id, 'event_key': event_key, 'next_attempt_at': now,
                        'publication_id': pub.id, 'shift_id': shift_id, 'lead_hours': hours,
                        'duty_start': start.isoformat(), 'duty_date': start.astimezone(tz).date().isoformat()})
                    if len(checks) >= limit:
                        return checks
    return checks


def enqueue(db, checks, *, kind=cover.KIND):
    insert = postgres_insert if db.bind.dialect.name == 'postgresql' else sqlite_insert
    table = m.Outbox.__table__
    switches = {}
    for check in checks:
        department_id = check['department_id']
        if department_id not in switches:
            # This Core insert skips the ORM flush hook, so record the delivery switches here.
            switches[department_id] = m.delivery_switches(db, department_id)
        db.execute(insert(table).on_conflict_do_nothing(index_elements=[table.c.event_key]), [{
            'department_id': department_id, 'kind': kind, 'event_key': check['event_key'],
            'next_attempt_at': check['next_attempt_at'],
            # Every key is written out, here and in _collect, so each source of a message can be read from the code.
            'payload': {'publication_id': check['publication_id'], 'shift_id': check['shift_id'],
                        'duty_start': check['duty_start'], 'delivery_at_enqueue': switches[department_id],
                        'lead_hours': check['lead_hours'], 'duty_date': check['duty_date'], 'every_rule': True}
                       if kind == cover.KIND else
                       {'publication_id': check['publication_id'], 'shift_id': check['shift_id'],
                        'duty_start': check['duty_start'], 'delivery_at_enqueue': switches[department_id],
                        'lead_minutes': check['lead_minutes'], 'recipient_id': check['recipient_id'],
                        'person_id': check['person_id']},
        }])
        if kind != cover.KIND:
            # A reminder suppressed before any Inbox row (lead change, restored assignment) may run again. The
            # conditional update is atomic: a second worker finds it queued and changes nothing, and delivered or
            # uncertain work is never reopened.
            O = m.Outbox
            db.execute(update(O).where(O.event_key == check['event_key'], O.kind == kind, O.state == 'superseded',
                ~select(m.Notification.id).where(m.Notification.outbox_id == O.id).exists())
                .values(state='queued',
                        payload={'publication_id': check['publication_id'], 'shift_id': check['shift_id'],
                                 'duty_start': check['duty_start'], 'delivery_at_enqueue': switches[department_id],
                                 'lead_minutes': check['lead_minutes'], 'recipient_id': check['recipient_id'],
                                 'person_id': check['person_id']},
                        last_error=None, attempts=0,
                        next_attempt_at=check['next_attempt_at'], revision=O.revision + 1)
                .execution_options(synchronize_session=False))


def _listed(duty, hours):
    return {**duty.link(), 'lead_hours': hours, 'duty_start': aware(duty.shift.start).isoformat()}


def _dropped(now):
    # No duty of an older check still lies ahead. This can read the whole table, so main.catch_up_dropped_alerts asks rarely.
    O = m.Outbox
    return (O.state == 'superseded', O.next_attempt_at > now - timedelta(hours=COVER_ALERT_LEAD_TIMES['max_hours']),
            O.kind == cover.KIND, O.payload[EVERY_RULE].as_string().is_(None))


def organisations_with_dropped(db, now):
    return list(db.scalars(select(m.Department.organisation_id).join(m.Outbox, m.Outbox.department_id == m.Department.id)
                           .where(*_dropped(now)).distinct().order_by(m.Department.organisation_id)))


def _readable(payload):
    return (isinstance(payload, dict) and type(payload.get('lead_hours')) is int
            and all(isinstance(payload.get(key), str) for key in ('publication_id', 'shift_id')))


def catch_up(db, organisation_id, now):
    """Look once more at the checks of one organisation that an earlier version dropped, as one event for each department.
    The transaction names the organisation: otherwise no duty would be found, and every check still marked.
    Returns whether there is one, and the ids of the checks that cannot be read.

    Every check is marked in the transaction that adds its event, so neither another worker, a later pass nor a later
    update finds it again. A check that reached an Inbox was never dropped. One that cannot be read is marked alone."""
    O, by_department, found, unreadable = m.Outbox, defaultdict(list), False, []
    for event in db.scalars(select(O).where(*_dropped(now), O.department_id.in_(
            select(m.Department.id).where(m.Department.organisation_id == organisation_id))).order_by(O.department_id, O.id)
                            .with_for_update(skip_locked=True)):
        if _readable(event.payload):
            by_department[event.department_id].append(event)
        else:
            unreadable.append(event.id)
            event.payload = {**(event.payload if isinstance(event.payload, dict) else {'unreadable': event.payload}),
                             EVERY_RULE: True}
    for department_id, dropped in by_department.items():
        try:
            with db.begin_nested():
                found |= _collect(db, department_id, dropped, now)
        except Exception as exc:
            if organisation_faults.everyones(exc):
                raise  # it says nothing about these checks: none is marked, and all are looked at again
            log.warning('cover_alert_catch_up_failed', extra={'department_id': department_id,
                                                              'error_code': type(exc).__name__})
    return found, unreadable


def _collect(db, department_id, dropped, now):
    """Only duties still ahead, and only the latest lead time due for each: a shorter one has a check of its own."""
    leads = db.get(m.Department, department_id).cover_alert_lead_hours
    duties = cover.current_duties(db, department_id, {cover.duty_reference(event.payload) for event in dropped})
    ahead = {}
    for event in dropped:
        hours, duty = event.payload['lead_hours'], duties.get(cover.duty_reference(event.payload))
        event.payload = {**event.payload, EVERY_RULE: True}
        if duty is None or hours not in leads:
            continue
        left = aware(duty.shift.start) - now
        if timedelta(hours=max((other for other in leads if other < hours), default=0)) < left <= timedelta(hours=hours):
            ahead[duty.shift.id] = _listed(duty, hours)
    if ahead:
        listed = sorted(ahead.values(), key=lambda row: (row['duty_start'], row['shift_id']))
        first = listed[0]
        db.add(m.Outbox(department_id=department_id, kind=cover.KIND, next_attempt_at=now,
                        event_key=f'{cover.KIND}:{CAUGHT_UP}:{dropped[0].id}',
                        payload={'publication_id': first['publication_id'], 'shift_id': first['shift_id'],
                                 'duty_date': first['duty_date'], 'lead_hours': first['lead_hours'],
                                 'duty_start': first['duty_start'], 'every_rule': True, 'caught_up': listed}))
    return bool(ahead)


def _named_before(db, event, problem):
    """Whether another lead time of this duty names this problem of its room already. A duty without cover is named at each
    lead time, a room that is closed or no longer suits it once, also when the room changes again."""
    O, duty = m.Outbox, event.event_key.rpartition(':')[0]
    return db.scalar(select(O.id).where(O.event_key.startswith(duty + ':', autoescape=True), O.id != event.id, O.kind == cover.KIND,
                                        O.state.not_in(('failed', 'superseded')), O.payload['problem'].as_string() == problem).limit(1)) is not None


def retry_until(event):
    """Only valid timed checks have an extended retry window, even on a damaged queue."""
    payload = event.payload
    if not _readable(payload):
        return None
    checks = payload.get(CAUGHT_UP, [payload])
    if not isinstance(checks, list) or not checks or not all(_readable(row) for row in checks):
        return None
    try:
        last = max(aware(row['duty_start']) for row in checks)
    except (AttributeError, KeyError, ValueError, TypeError, OverflowError):
        return None
    if last - aware(event.created_at) <= timedelta(hours=COVER_ALERT_LEAD_TIMES['max_hours']):
        return last
    return None


def prepare(db, events):
    """Batch the live check by publication, including overlapping duties that share cover."""
    by_department = defaultdict(list)
    ready = {}
    for event in events:
        if event.kind != cover.KIND:
            continue
        deadline = retry_until(event)
        if deadline is None:
            ready[event.id] = ValueError('Invalid stored cover check')
        elif deadline <= m.now():
            continue
        elif CAUGHT_UP in event.payload:
            by_department[event.department_id] += [(event.id, cover.duty_reference(row)) for row in event.payload[CAUGHT_UP]]
        elif cover.enabled(db, event):
            by_department[event.department_id].append((event.id, cover.duty_reference(event.payload)))
    by_workspace = defaultdict(dict)
    sources = defaultdict(list)
    for department_id, pending in by_department.items():
        try:
            with db.begin_nested():
                duties = cover.current_duties(db, department_id, {ref for _, ref in pending})
        except Exception as exc:
            if organisation_faults.everyones(exc):
                raise
            ready.update(dict.fromkeys((event_id for event_id, _ in pending), exc))
            continue
        for event_id, ref in pending:
            if (duty := duties.get(ref)) is not None:
                by_workspace[duty.workspace.id][duty.shift.id] = duty.shift
                sources[event_id].append((duty, ref))
    results = {}
    for workspace_id, duties in by_workspace.items():
        try:
            with db.begin_nested():
                results[workspace_id] = cover.short_duties(db, db.get(m.Workspace, workspace_id), duties.values())
        except Exception as exc:
            # Let the existing per-event retry path record failures without holding other inbox work back.
            results[workspace_id] = exc
    for event in events:
        found = sources.get(event.id, ())
        failed = [results[duty.workspace.id] for duty, _ in found if isinstance(results[duty.workspace.id], Exception)]
        # A check from before rooms were looked at stands for cover only.
        named = [] if failed else [(replace(duty, problem=problem), ref) for duty, ref in found
                                   if (problem := results[duty.workspace.id].get(duty.shift.id))]
        short = [pair for pair in named if pair[0].problem == cover.COVER
                 or CAUGHT_UP not in event.payload and not _named_before(db, event, pair[0].problem)]
        if failed:
            ready[event.id] = failed[0]
        elif short:
            first, ref = min(short, key=lambda pair: (aware(pair[0].shift.start), pair[0].shift.id))
            ready[event.id] = first
            if first.problem != event.payload.get('problem', cover.COVER):  # also for a retry that finds another problem
                event.payload = {**event.payload, 'problem': first.problem}
            if CAUGHT_UP in event.payload:
                # The notice, its link and the last check before a push or an email follow the first duty still short.
                hours = next(row['lead_hours'] for row in event.payload[CAUGHT_UP] if cover.duty_reference(row) == ref)
                event.payload = {**event.payload, **_listed(first, hours), 'duties': len(short)}
    return ready

"""Dated event occurrences: shared audiences, catalogue history and durable M1 receipts."""
from datetime import date, datetime, time, timedelta
import logging
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from sqlalchemy import func, inspect, or_, select

from apps.api import models as m
from apps.api.auth import department_person, require_role
from apps.api.errors import require
from apps.api.serialization import json_value, record
from packages.contracts import schemas as s
from packages.domain.recurrence import MAX_PREVIEW_DAYS, expand
from packages.domain.time import aware, local_midnight
from . import audiences, event_delivery, tags
from .common import bump_inputs, expected, history, history_many, scoped
from .organisation_pause import not_paused

log = logging.getLogger(__name__)


def _default_repeat_timezone(db, actor, row):
    if row and row.repeat:
        recorded = row.repeat.get('timezone') if isinstance(row.repeat, dict) else None
        return recorded or (row.occurrence_data or {}).get('timezone') or zone(db, actor)
    return zone(db, actor)


def require_definition_access(actor):
    require_role(actor, 'admin', 'coordinator')


def zone(db, actor):
    return db.get(m.Organisation, actor.organisation_id).timezone


def import_defaults(db, actor, command):
    from .catalogue import write_catalogue
    require_role(actor, 'admin')
    value = s.Decision.model_validate(command.payload)
    require(command.target_id is None, 'EVENT_DEFAULTS_TARGET', 'Import defaults for the current department')
    existing = list(db.scalars(select(m.EventType).where(m.EventType.department_id == actor.department_id)))
    if existing:
        return {'event_types': [record(row) for row in existing], 'imported': 0}
    day = m.now().astimezone(ZoneInfo(zone(db, actor))).date()
    rows = []
    for definition in s.EVENT_TYPE_DEFAULTS:
        created = write_catalogue(db, actor, s.Command(kind='catalogue.create', payload={'catalogue': 'event_types',
            'value': s.EventTypeInput(starts_on=day, **definition).model_dump(mode='json'), 'reason': value.reason}))
        rows.append(created['record'])
    return {'event_types': rows, 'imported': len(rows)}


def event_tag_ids(db, department_id, event_ids):
    result = {event_id: [] for event_id in event_ids}
    query = select(m.TagMember).where(m.TagMember.department_id == department_id,
        m.TagMember.kind == 'events', m.TagMember.member_id.in_(result))
    for member in tags._pending_rows(db, m.TagMember, query, lambda row: row.department_id == department_id
            and row.kind == 'events' and row.member_id in result, department_id):
        result[member.member_id].append(member.tag_id)
    return result


def event_value(db, row):
    value = record(row, exclude=('occurrence_data',))
    value['tag_ids'] = event_tag_ids(db, row.department_id, [row.id])[row.id]
    return value


def check_audience(db, actor, audience):
    from packages.domain.conditions import TAG_FIELDS, absolute_values
    classes = {'person_ids': m.Person, 'category_ids': m.Category, 'service_ids': m.Service,
               'programme_ids': m.Programme, 'capability_ids': m.Capability}
    references = {key: set(getattr(audience, key)) for key in classes}
    lines = list(audience.where.conditions) if audience.where else []
    referenced_tags = {tag.id: tag for tag in tags.department_tags(db, actor.department_id)}
    for line in lines:
        if isinstance(line, s.Conditions):
            lines.extend(line.conditions)
        elif line.field in classes:
            for rid in absolute_values(line) or []:
                tag = referenced_tags.get(rid) if line.field in TAG_FIELDS else None
                if tag:
                    require(TAG_FIELDS[line.field] in tag.labels, 'TAG_KIND', 'The tag does not label this audience field')
                else:
                    references[line.field].add(rid)
    for key, cls in classes.items():
        ids = references[key]
        scope = cls.organisation_id == actor.organisation_id if cls is m.Person else cls.department_id == actor.department_id
        found = set(db.scalars(select(cls.id).where(scope, cls.id.in_(ids)))) if ids else set()
        found -= {row.id for row in db.deleted if isinstance(row, cls)}
        require(ids <= found, 'AUDIENCE_REFERENCE', 'An audience reference is outside this department')


def check_tags(db, actor, ids):
    rows = [row for row in db.scalars(select(m.Tag).where(m.Tag.department_id == actor.department_id,
        m.Tag.id.in_(ids))) if row not in db.deleted] if ids else []
    require({row.id for row in rows} == set(ids) and all(row.active and 'events' in row.labels for row in rows),
            'EVENT_TAG', 'Choose active department tags that label events')


def check_type(db, actor, value):
    check_audience(db, actor, value.default_audience)
    check_tags(db, actor, value.default_tag_ids)


def window_times(value, timezone, horizon, type_end=None, *, starts_on=None):
    if not value.repeat:
        return [{'start': value.start, 'end': value.end}]
    first_day = value.start.astimezone(ZoneInfo(timezone)).date()
    first = max(first_day, starts_on or m.now().astimezone(ZoneInfo(timezone)).date())
    last = min(day for day in (horizon, value.repeat_until, type_end) if day is not None)
    times = []
    while first < last:
        end = min(last, first + timedelta(days=MAX_PREVIEW_DAYS))
        times.extend(timing for timing in expand(value.repeat, first, end)
                     if type_end is None or timing['end'] <= local_midnight(type_end, timezone))
        first = end
    return times


def blocking_sources(department_ids, lo, hi):
    return {'event_occurrences': (m.EventOccurrence, m.EventOccurrence.department_id.in_(department_ids) &
        or_((m.EventOccurrence.start < hi) & (m.EventOccurrence.end > lo),
            (m.EventOccurrence.original_start >= lo - timedelta(days=2)) & (m.EventOccurrence.original_start < hi))),
        'events': (m.Event, m.Event.department_id.in_(department_ids) & m.Event.cancelled.is_(False) &
            (m.Event.start < hi) & m.Event.occurrence_data['type']['blocks_duties'].as_boolean().is_(True))}


def recurring_blockers(organisation_id):
    departments = select(m.Department.id).where(m.Department.organisation_id == organisation_id)
    E = m.Event
    return select(E).where(E.department_id.in_(departments), E.cancelled.is_(False),
        E.repeat['anchor'].as_string().is_not(None),
        E.occurrence_data['type']['blocks_duties'].as_boolean().is_(True))


def projection_expiry(db, organisation_id):
    """Bound clock-only changes once per organisation, including widened quota windows.

    Only projected ends can disappear. Bound reuse by every possible end clock,
    even on excluded or overridden dates. Never expand an unrelated scheduling
    window here: only the actual snapshot can validate its local wall times.
    """
    now = aware(m.now())
    memo = db.info.setdefault('read_projection_inputs', {})
    key = ('event_expiry', db.get_transaction(), organisation_id)
    if key in memo and (memo[key] is None or now.timestamp() < memo[key]):
        return memo[key]
    clocks = set()
    for repeat in db.scalars(recurring_blockers(organisation_id).with_only_columns(m.Event.repeat)):
        series = s.SeriesDefinition.model_validate(repeat)
        for day in series.days:
            overnight = day.end_time == '24:00' or day.end_time < day.start_time
            clock = '00:00' if day.end_time == '24:00' else day.end_time
            clocks.add((series.timezone, (day.weekday + overnight) % 7, clock))
    if not clocks:
        memo[key] = None
        return None
    deadline = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    dates = [now.date() + timedelta(days=offset) for offset in (-1, 0, 1)]
    by_weekday = {day.weekday(): day for day in dates}
    for zone, weekday, clock in clocks:
        # An end before UTC midnight falls on today's UTC date or an adjacent
        # local date. Both offsets bound cache reuse across a fold or gap.
        # Neither is used to schedule an occurrence.
        if weekday not in by_weekday:
            continue
        local = datetime.combine(by_weekday[weekday], time.fromisoformat(clock), ZoneInfo(zone))
        for fold in (0, 1):
            end = aware(local.replace(fold=fold))
            if now < end < deadline:
                deadline = end
    memo[key] = deadline.timestamp()
    return memo[key]


def blocking_occurrences(db, department_ids, lo, hi, *, acquired=None, now=None):
    """Project missing series occurrences for this window without changing delivery/history."""
    # Retain moved originals too; an overnight recurrence may exceed 24 hours across DST.
    sources = blocking_sources(department_ids, lo, hi)
    def acquired_rows(name):
        cls, where = sources[name]
        return acquired[name] if acquired is not None else db.scalars(select(cls).where(where))
    stored = list(acquired_rows('event_occurrences'))
    rows = [row for row in stored if not row.cancelled and aware(row.start) < hi and aware(row.end) > lo
            and row.data['type'].get('blocks_duties')]
    existing = {(row.event_id, aware(row.original_start)): row for row in stored}
    active_after = max(lo, now or m.now())
    for event in acquired_rows('events'):
        if not event.repeat:
            continue
        value = s.EventInput.model_validate({key: aware(getattr(event, key)) if key in {'start', 'end'} else getattr(event, key)
            for key in s.EventInput.model_fields if hasattr(event, key)})
        data = event.occurrence_data
        timezone = data['timezone']
        local_zone = ZoneInfo(timezone)
        # Only recorded occurrences can establish history after they end.
        first = active_after.astimezone(local_zone).date()
        overnight = any(day.weekday == (first.weekday() - 1) % 7 and day.end_time != '24:00'
                        and day.end_time < day.start_time for day in value.repeat.days)
        first -= timedelta(days=int(overnight))
        last = hi.astimezone(local_zone).date()
        if hi != local_midnight(last, timezone):
            last += timedelta(days=1)
        type_end = s.EffectiveInput.model_validate({key: data['type'][key] for key in s.EffectiveInput.model_fields
            if key in data['type']}).ends_on
        for timing in window_times(value, timezone, last, type_end, starts_on=first):
            start, end = aware(timing['start']), aware(timing['end'])
            occurrence = existing.get((event.id, start))
            if start >= hi or end <= active_after or occurrence and (not occurrence.cancelled or occurrence.overridden):
                continue
            # Older bounded edits may have cancelled matching unedited dates; they still block.
            rows.append(SimpleNamespace(id=occurrence.id if occurrence else str(uuid5(NAMESPACE_URL,
                f'fmuc:event-occurrence:{event.id}:{start.isoformat()}')), event_id=event.id,
                department_id=event.department_id, start=start, end=end, revision=event.revision,
                data={**data, 'start': start.isoformat(), 'end': end.isoformat()}))
    return rows


def prepare(db, actor, value, *, saved=None):
    from .email_messages import check_sender
    check_sender(db, actor, value, saved=saved)
    typ = scoped(db, m.EventType, value.event_type_id, actor)
    type_data = record(typ)
    timezone = zone(db, actor)
    if saved and value.cancelled and value.event_type_id == saved.get('event_type_id') and saved.get('type'):
        # Cancellation retains the recorded type and timing even after live configuration changes.
        type_data = saved['type']
        timezone = saved.get('timezone') or timezone
    effective = s.EffectiveInput.model_validate({key: type_data[key] for key in s.EffectiveInput.model_fields if key in type_data})
    start, end = value.start.astimezone(ZoneInfo(timezone)), value.end.astimezone(ZoneInfo(timezone))
    require(effective.active and effective.starts_on <= start.date() and
            (effective.ends_on is None or end <= local_midnight(effective.ends_on, timezone)),
            'EVENT_TYPE_WINDOW', 'The event must lie within its active event type dates')
    require(value.skip_date_set_id is None, 'EVENT_DATE_SET_UNAVAILABLE', 'Date-set exclusions will be available with date sets')
    if value.location_id:
        scoped(db, m.Location, value.location_id, actor)
    people = set(value.organiser_ids) | set(value.presenter_ids)
    if people:
        found = set(db.scalars(select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id),
            m.Person.id.in_(people))))
        found -= {row.id for row in db.deleted if isinstance(row, m.Person)}
        require(found == people, 'EVENT_PERSON', 'Choose people in this department')
    audience = value.audience or s.Audience.model_validate(type_data.get('default_audience', {'everyone': True}))
    check_audience(db, actor, audience)
    tag_ids = value.tag_ids if value.tag_ids is not None else list(type_data.get('default_tag_ids', []))
    check_tags(db, actor, tag_ids)
    value = value.model_copy(update={'audience': audience, 'tag_ids': tag_ids})
    if value.repeat:
        if 'timezone' not in value.repeat.model_fields_set:
            fallback = saved.get('timezone') if saved else None
            value = value.model_copy(update={'repeat': value.repeat.model_copy(update={'timezone': fallback or timezone})})
        require(value.repeat.timezone == timezone, 'EVENT_TIMEZONE', 'Use the department timezone for recurrence')
        require(value.repeat_until is None or value.repeat_until > start.date(),
                'EVENT_REPEAT_UNTIL', 'The exclusive end date must follow the first event')
        first = expand(value.repeat, start.date(), start.date() + timedelta(days=1))
        require(bool(first) and first[0]['start'] == value.start and first[0]['end'] == value.end,
                'EVENT_REPEAT_START', 'The first recurrence must match the event start and end')
        require(effective.ends_on is None or value.repeat_until is None or value.repeat_until <= effective.ends_on,
                'EVENT_TYPE_WINDOW', 'All occurrences must lie within the event type dates')
    department = db.get(m.Department, actor.department_id)
    horizon = m.now().astimezone(ZoneInfo(timezone)).date() + timedelta(days=department.event_horizon_days)
    times = window_times(value, timezone, horizon, effective.ends_on)
    if value.repeat:
        require(effective.ends_on is None or all(t['end'] <= local_midnight(effective.ends_on, timezone) for t in times),
                'EVENT_TYPE_WINDOW', 'All occurrences must lie within the event type dates')
    data = value.model_dump(mode='json')
    data.update(type=type_data, timezone=timezone, repeat=None, repeat_until=None)
    return value, times, data


def set_tags(db, actor, row, ids, reason):
    current = {r.tag_id: r for r in db.scalars(select(m.TagMember).where(
        m.TagMember.department_id == actor.department_id, m.TagMember.kind == 'events', m.TagMember.member_id == row.id))}
    for tag_id in set(ids) - set(current):
        tags.add_member(db, actor, db.get(m.Tag, tag_id), 'events', row.id, reason)
    for tag_id in set(current) - set(ids):
        tags.remove_member(db, actor, current[tag_id], reason)


def write(db, actor, command, payload, update=False):
    require_role(actor, 'admin', 'coordinator')
    row = scoped(db, m.Event, command.target_id, actor) if update else None
    previous = None
    if row:
        expected(row, command.expected_revision)
        previous = {k: v for k, v in event_value(db, row).items() if k in s.EventInput.model_fields}
    supplied = dict(payload.value)
    if row and 'tag_ids' not in supplied:
        supplied['tag_ids'] = previous['tag_ids']
    if row:
        supplied.update({key: previous[key] for key in ('also_email', 'email_sender', 'email_sender_identity_id')
                         if key not in supplied})
    if isinstance(supplied.get('repeat'), dict) and 'timezone' not in supplied['repeat']:
        supplied['repeat'] = {**supplied['repeat'], 'timezone': _default_repeat_timezone(db, actor, row)}
    value, times, data = prepare(db, actor, s.EventInput.model_validate(supplied),
        saved=row.occurrence_data if row else None)
    before_blocks = bool(row and db.scalar(select(m.EventOccurrence.id).where(m.EventOccurrence.event_id == row.id,
        m.EventOccurrence.start >= m.now(),
        m.EventOccurrence.data['type']['blocks_duties'].as_boolean().is_(True)).limit(1)))
    before_blocks = before_blocks or bool(row and row.occurrence_data.get('type', {}).get('blocks_duties'))
    values = value.model_dump(exclude={'tag_ids'})
    values = {k: json_value(v) if k in {'audience', 'repeat'} else v for k, v in values.items()}
    if row:
        for key, val in values.items():
            setattr(row, key, val)
        row.revision += 1
    else:
        row = m.Event(department_id=actor.department_id, **values)
        db.add(row)
    row.occurrence_data = data
    db.flush()
    set_tags(db, actor, row, value.tag_ids, payload.reason)
    changed = materialise(db, row, value, times, data, update=update)
    history_many(db, actor, [('events', row, payload.reason),
        *(('event_occurrence', occurrence, payload.reason) for occurrence in changed)])
    event_delivery.queue(db, actor, row, occurrence_ids=[r.id for r in changed])
    db.get(m.Department, actor.department_id).events_checked_on = None
    if before_blocks or data['type']['blocks_duties']:
        bump_inputs(db, actor, availability=True)
    return {'record': event_value(db, row), 'previous_value': previous, 'occurrence_ids': [r.id for r in changed]}


def materialise(db, row, value, times, data, *, update=False, extend_only=False):
    existing = {aware(r.original_start): r for r in db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.event_id == row.id))}
    if update and not extend_only and value.repeat:
        retained = {start for start, occurrence in existing.items()
            if not occurrence.overridden and aware(occurrence.start) >= m.now()}
        if retained:
            timezone = data['timezone']
            first = min(retained).astimezone(ZoneInfo(timezone)).date()
            last = max(retained).astimezone(ZoneInfo(timezone)).date() + timedelta(days=1)
            type_end = data['type'].get('ends_on')
            included_starts = {aware(timing['start']) for timing in times}
            # The horizon bounds new rows; retained dates still follow actual recurrence edits.
            times = [*times, *(timing for timing in window_times(value, timezone, last,
                date.fromisoformat(type_end) if type_end else None, starts_on=first)
                if aware(timing['start']) in retained and aware(timing['start']) not in included_starts)]
    changed, included = [], set()
    if not value.cancelled and not extend_only:
        for occurrence in existing.values():
            if occurrence.data.get('series_cancelled') and aware(occurrence.start) >= m.now():
                occurrence.cancelled = False
                occurrence.data = {key: val for key, val in occurrence.data.items() if key != 'series_cancelled'}
                occurrence.revision += 1
                changed.append(occurrence)
    for timing in times:
        start, end = aware(timing['start']), aware(timing['end'])
        included.add(start)
        occurrence = existing.get(start)
        if occurrence and ((extend_only and not occurrence.cancelled) or occurrence.overridden or aware(occurrence.start) < m.now()):
            continue
        snapshot = {**data, 'start': start.isoformat(), 'end': end.isoformat()}
        if occurrence:
            occurrence.start, occurrence.end, occurrence.data = start, end, snapshot
            occurrence.cancelled = value.cancelled
            occurrence.revision += 1
        else:
            # A future series revision may not insert newly invented historical occurrences.
            if update and start < m.now():
                continue
            occurrence = m.EventOccurrence(department_id=row.department_id, event_id=row.id, original_start=start,
                start=start, end=end, data=snapshot, cancelled=value.cancelled)
            db.add(occurrence)
        changed.append(occurrence)
    if extend_only:
        return changed
    for start, occurrence in existing.items():
        if start not in included and not occurrence.overridden and aware(occurrence.start) >= m.now() and not occurrence.cancelled:
            occurrence.cancelled = True
            occurrence.revision += 1
            changed.append(occurrence)
    # Cancelling a series also cancels explicitly edited future occurrences.
    if value.cancelled:
        for occurrence in existing.values():
            if not occurrence.cancelled and aware(occurrence.start) >= m.now():
                occurrence.cancelled = True
                if occurrence.overridden:
                    occurrence.data = {**occurrence.data, 'series_cancelled': True}
                occurrence.revision += 1
                changed.append(occurrence)
    return changed


def occurrence_update(db, actor, command):
    require_role(actor, 'admin', 'coordinator')
    payload = s.EventOccurrenceEdit.model_validate(command.payload)
    occurrence = scoped(db, m.EventOccurrence, command.target_id, actor)
    expected(occurrence, command.expected_revision)
    require(aware(occurrence.start) >= m.now(), 'EVENT_HISTORY', 'Past occurrences retain their recorded history', 409)
    require(payload.value.repeat is None, 'EVENT_OCCURRENCE_REPEAT', 'Edit recurrence on the event definition')
    row = scoped(db, m.Event, occurrence.event_id, actor)
    current_tags = event_value(db, row)['tag_ids']
    require(payload.value.tag_ids is None or set(payload.value.tag_ids) == set(current_tags),
            'EVENT_OCCURRENCE_TAGS', 'Edit event labels on the event definition')
    preserved = {key: occurrence.data.get(key) for key in ('also_email', 'email_sender', 'email_sender_identity_id')
                 if key not in payload.value.model_fields_set}
    value, _, data = prepare(db, actor, payload.value.model_copy(update={**preserved, 'tag_ids': current_tags}), saved=occurrence.data)
    require(value.start >= m.now(), 'EVENT_HISTORY', 'An occurrence edit cannot move into recorded history', 409)
    require(not row.cancelled or value.cancelled, 'EVENT_SERIES_CANCELLED', 'Restore the event before reopening an occurrence', 409)
    previous = {k: v for k, v in occurrence.data.items() if k in s.EventInput.model_fields}
    was_overridden, before_blocks = occurrence.overridden, occurrence.data['type']['blocks_duties']
    occurrence.start, occurrence.end = value.start, value.end
    occurrence.data = {**data, 'start': value.start.isoformat(), 'end': value.end.isoformat()}  # as materialise writes them
    occurrence.overridden, occurrence.cancelled = payload.overridden, value.cancelled
    occurrence.revision += 1
    row.revision += 1
    history(db, actor, 'event_occurrence', occurrence, payload.reason)
    history(db, actor, 'events', row, payload.reason)
    event_delivery.queue(db, actor, row, occurrence_ids=[occurrence.id])
    db.get(m.Department, actor.department_id).events_checked_on = None
    if before_blocks or data['type']['blocks_duties']:
        bump_inputs(db, actor, availability=True)
    return {'occurrence': record(occurrence), 'previous_value': previous, 'previous_overridden': was_overridden}


def rsvp(db, actor, command):
    value = s.EventRSVP.model_validate(command.payload)
    occurrence = scoped(db, m.EventOccurrence, command.target_id, actor)
    expected(occurrence, command.expected_revision)
    require(not occurrence.cancelled and aware(occurrence.end) > m.now() and occurrence.data['type']['rsvp'],
            'EVENT_RSVP_CLOSED', 'RSVP is closed for this occurrence', 409)
    targets = event_delivery.sync_receipts(db, occurrence, identity_id=actor.identity_id)
    require(actor.identity_id in targets, 'FORBIDDEN', 'This event is outside your audience', 403)
    R = m.AnnouncementReceipt
    receipt = db.scalar(select(R).where(R.event_occurrence_id == occurrence.id, R.identity_id == actor.identity_id))
    maximum = occurrence.data.get('max_attendees')
    if value.response == 'going' and receipt.response != 'going' and maximum is not None:
        going = db.scalar(select(func.count()).select_from(R).where(R.event_occurrence_id == occurrence.id,
            R.identity_id.in_(targets), R.response == 'going'))
        require(going < maximum, 'EVENT_FULL', 'This event has reached its attendee limit', 409)
    if receipt.response != value.response:
        receipt.response, receipt.responded_at = value.response, m.now() if value.response is not None else None
        receipt.revision += 1
        if occurrence.data['type']['blocks_duties']:
            bump_inputs(db, actor, availability=True)
    db.flush()
    return {'receipt': record(receipt)}


def _with_events(*where):
    return select(m.Department).where(not_paused(m.Department.id), select(m.Event.id).where(
        m.Event.department_id == m.Department.id).exists(), *where)


def _unchecked(db, department):
    day = m.now().astimezone(ZoneInfo(db.get(m.Organisation, department.organisation_id).timezone)).date()
    return department.events_checked_on is None or department.events_checked_on < day


def unreconciled(db):
    """The organisations whose events have not been checked today."""
    now = m.now()
    rows = db.execute(
        select(m.Department.organisation_id, m.Department.events_checked_on, m.Organisation.timezone)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(not_paused(m.Department.id),
               select(m.Event.id).where(m.Event.department_id == m.Department.id).exists())
    ).all()
    zones = {}
    out = set()
    for organisation_id, checked_on, tz_name in rows:
        day = zones.get(tz_name)
        if day is None:
            day = zones[tz_name] = now.astimezone(ZoneInfo(tz_name)).date()
        if checked_on is None or checked_on < day:
            out.add(organisation_id)
    return out


def reconcile(db, organisation_id):
    """Extend an organisation's event windows and reconcile near-term audiences once per department-local day."""
    changed = set()
    for department in list(db.scalars(_with_events(m.Department.organisation_id == organisation_id))):
        department_id = department.id
        try:
            with db.begin_nested():
                if _reconcile_department(db, department):
                    changed.add(department_id)
        except Exception as exc:
            log.warning('event_reconcile_failed', extra={'department_id': department_id,
                                                        'error_code': type(exc).__name__})
    return changed


def _reconcile_department(db, department):
    timezone = db.get(m.Organisation, department.organisation_id).timezone
    day = m.now().astimezone(ZoneInfo(timezone)).date()
    if department.events_checked_on is not None and department.events_checked_on >= day:
        return False
    horizon = day + timedelta(days=department.event_horizon_days)
    actor = None
    invalid = set()
    for row in db.scalars(select(m.Event).where(m.Event.department_id == department.id, m.Event.cancelled.is_(False))):
        try:
            value = s.EventInput.model_validate({key: aware(getattr(row, key)) if key in {'start', 'end'} else getattr(row, key)
                for key in s.EventInput.model_fields if hasattr(row, key)})
            data = row.occurrence_data or {**value.model_dump(mode='json'),
                'type': record(db.get(m.EventType, row.event_type_id)), 'timezone': timezone,
                'repeat': None, 'repeat_until': None}
            # Stored snapshots may predate input rules; only effective dates constrain extension.
            effective = s.EffectiveInput.model_validate({key: data['type'][key] for key in s.EffectiveInput.model_fields if key in data['type']})
            if not isinstance(data['type'].get('blocks_duties'), bool):
                raise ValueError('Invalid stored event type')
            times = window_times(value, data['timezone'], horizon, effective.ends_on)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError) as exc:
            # Only malformed inputs are skipped. A failed write must leave the daily pass pending.
            invalid.add(row.id)
            log.warning('event_reconcile_event_failed', extra={'department_id': department.id,
                                                               'event_id': row.id, 'error_code': type(exc).__name__})
            continue
        created = materialise(db, row, value, times, data, update=True, extend_only=True)
        if not created:
            continue
        if actor is None:
            from scripts.system_command import maintenance_identity
            identity = maintenance_identity(db, m, select)
            actor = SimpleNamespace(department_id=department.id, organisation_id=department.organisation_id,
                                    identity_id=identity.id)
        history_many(db, actor, [('event_occurrence', occurrence, 'Daily event window extension') for occurrence in created])
        event_delivery.queue(db, actor, row, [occurrence.id for occurrence in created], key_suffix=f':window:{day}:{horizon}')
        if data['type']['blocks_duties']:
            bump_inputs(db, actor, availability=True)
    near = list(db.scalars(select(m.EventOccurrence).where(m.EventOccurrence.department_id == department.id,
        m.EventOccurrence.cancelled.is_(False), m.EventOccurrence.end > local_midnight(day, timezone),
        m.EventOccurrence.start < local_midnight(day + timedelta(days=department.event_receipt_window_days), timezone))))
    facts = audiences.recipient_facts(db, department.id) if near else None
    contexts = {}
    for occurrence in near:
        if occurrence.event_id in invalid:
            continue
        at = event_delivery.local_day(db, occurrence)
        if at not in contexts:
            contexts[at] = audiences.recipient_context(db, department.id, at, facts=facts)
        event_delivery.sync_receipts(db, occurrence, context=contexts[at])
    department.events_checked_on = day
    return True


def counts(db, occurrences, targets):
    R = m.AnnouncementReceipt
    result = {row.id: {'audience': len(targets[row.id]), 'delivered': 0, 'read': 0, 'acknowledged': 0,
                      'going': 0, 'not_going': 0, 'responded': 0} for row in occurrences}
    groups = {}
    for row in occurrences:
        groups.setdefault(frozenset(targets[row.id]), []).append(row.id)
    scopes, size = [], 0

    def collect():
        for oid, delivered, read, acknowledged, going, not_going, responded in db.execute(select(R.event_occurrence_id,
            func.count(R.delivered_at), func.count(R.read_at), func.count(R.acknowledged_at),
            func.count().filter(R.response == 'going'), func.count().filter(R.response == 'not_going'), func.count(R.responded_at))
                .where(or_(*scopes)).group_by(R.event_occurrence_id)):
            for key, count in (('delivered', delivered), ('read', read), ('acknowledged', acknowledged),
                               ('going', going), ('not_going', not_going), ('responded', responded)):
                result[oid][key] += count

    for members, ids in groups.items():
        members = list(members)
        for member_start in range(0, len(members), 15000):
            selected = members[member_start:member_start + 15000]
            maximum = 30000 - len(selected)
            for start in range(0, len(ids), maximum):
                selected_ids = ids[start:start + maximum]
                parameters = len(selected) + len(selected_ids)
                if scopes and (len(scopes) >= 100 or size + parameters > 30000):
                    collect()
                    scopes, size = [], 0
                scopes.append((R.event_occurrence_id.in_(selected_ids)) & R.identity_id.in_(selected))
                size += parameters
    if scopes:
        collect()
    return result


_AUDIENCE_PROFILE_KEYS = ('category_ids', 'service_ids', 'programme_ids', 'capability_ids', 'tags')


def _audience_needs_tags(rows):
    return any((aud := row.data.get('audience') or {}).get('where') and not aud.get('everyone') for row in rows)


def _audience_is_everyone_only(rows):
    return all((row.data.get('audience') or {'everyone': True}).get('everyone') for row in rows)


def _audience_needs_profile(rows):
    for row in rows:
        aud = row.data.get('audience') or {'everyone': True}
        if aud.get('everyone'):
            continue
        if aud.get('where') or any(aud.get(key) for key in _AUDIENCE_PROFILE_KEYS):
            return True
    return False


def _viewer_organisation(db, viewer):
    organisation_id = getattr(viewer, 'organisation_id', None)
    if organisation_id is None:
        department = db.get(m.Department, viewer.department_id)
        organisation_id = department.organisation_id
    return audiences.organisation_row(db, organisation_id)


def _department_and_org(db, department_id):
    key = inspect(m.Department).identity_key_from_primary_key((department_id,))
    department = db.identity_map.get(key)
    if department is not None:
        return department, audiences.organisation_row(db, department.organisation_id)
    return db.execute(
        select(m.Department, m.Organisation)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Department.id == department_id)
    ).one()


def _department_occurrences(db, viewer, starts_on, ends_on):
    from .notification_audience import source_visibility
    organisation = _viewer_organisation(db, viewer)
    timezone = organisation.timezone
    rows = list(db.scalars(select(m.EventOccurrence).where(
        m.EventOccurrence.department_id == viewer.department_id,
        source_visibility(db, viewer, m.EventOccurrence),
        m.EventOccurrence.start < local_midnight(ends_on, timezone),
        m.EventOccurrence.end > local_midnight(starts_on, timezone),
    ).order_by(m.EventOccurrence.start, m.EventOccurrence.id)))
    return organisation, rows


def occurrence_targets(db, actor, rows, *, timezone_name=None):
    if not rows:
        return {}
    everyone_only = _audience_is_everyone_only(rows)
    organisation = None if everyone_only and timezone_name is not None else _viewer_organisation(db, actor)
    timezone = ZoneInfo(timezone_name or organisation.timezone)
    if everyone_only:
        bindings = audiences.role_bindings(db, actor.department_id)
        enabled_ids = set(db.scalars(select(m.Identity.id).where(
            m.Identity.id.in_({b.identity_id for b in bindings}), m.Identity.disabled.is_(False),
        ))) if bindings else set()
        by_day, targets = {}, {}
        for row in rows:
            day = aware(row.start).astimezone(timezone).date()
            if day not in by_day:
                active = audiences.department_roles(db, actor.department_id, effective=False, day=day, bindings=bindings)
                by_day[day] = {ident for ident in enabled_ids if ident in active}
            targets[row.id] = by_day[day]
        return targets
    bindings = audiences.role_bindings(db, actor.department_id)
    identities = list(db.scalars(select(m.Identity).where(
        m.Identity.id.in_({b.identity_id for b in bindings}), m.Identity.disabled.is_(False)))) if bindings else []
    needs_profile = _audience_needs_profile(rows)
    tags = audiences.tag_data(db, [actor.department_id]) if _audience_needs_tags(rows) else {}
    if needs_profile:
        people = {i.person_id for i in identities if i.person_id}
        context = audiences.profile_context(db, actor.department_id, organisation.id, people)
        facts = (bindings, identities, context, tags)
        contexts, targets = {}, {}
        for row in rows:
            day = aware(row.start).astimezone(timezone).date()
            if day not in contexts:
                contexts[day] = audiences.recipient_context(db, actor.department_id, day, facts=facts)
            targets[row.id] = audiences.recipients(db, actor.department_id, row.data['audience'], day, context=contexts[day])
        return targets
    org_meta = {'timezone': organisation.timezone, 'week_start': organisation.week_start}
    contexts, targets = {}, {}
    for row in rows:
        day = aware(row.start).astimezone(timezone).date()
        if day not in contexts:
            active = audiences.department_roles(db, actor.department_id, effective=False, day=day, bindings=bindings)
            day_identities = [i for i in identities if i.id in active]
            contexts[day] = (active, day_identities, {None: audiences._calendar(org_meta, day)}, tags)
        targets[row.id] = audiences.recipients(db, actor.department_id, row.data['audience'], day, context=contexts[day])
    return targets


def viewer_occurrence_audiences(db, viewer, starts_on, ends_on):
    """Department occurrences paired with viewer membership; never enumerate all recipients."""
    organisation, rows = _department_occurrences(db, viewer, starts_on, ends_on)
    if not rows:
        return []
    if _audience_is_everyone_only(rows):
        return [(row, True) for row in rows]
    timezone = organisation.timezone
    local_zone = ZoneInfo(timezone)
    labels = audiences.tag_data(db, [viewer.department_id]) if _audience_needs_tags(rows) else {}
    bindings = audiences.role_bindings(db, viewer.department_id, viewer.identity_id)
    people = {viewer.person_id} if viewer.person_id else set()
    context = audiences.profile_context(db, viewer.department_id, organisation.id, people)
    contexts, result = {}, []
    for row in rows:
        day = aware(row.start).astimezone(local_zone).date()
        if day not in contexts:
            contexts[day] = audiences.viewer(db, viewer, day, context=context, tags=labels, bindings=bindings)
        in_audience = audiences.reaches(db, viewer, row.data.get('audience'), day, seen=contexts[day])
        result.append((row, in_audience))
    return result


def viewer_occurrences(db, viewer, starts_on, ends_on):
    """Personal occurrences, including for planners' calendar feeds."""
    return [row for row, in_audience in viewer_occurrence_audiences(db, viewer, starts_on, ends_on) if in_audience]


def shown_data(actor, data):
    """An event's data as this reader sees it. Support access gets no link to join an online event, and of an event
    that is not for everyone only that it takes place: its words, its type and who leads it can say why somebody is away."""
    if actor.support_grant_id is None:
        return data
    data = {**data, 'url': ''}
    if (data.get('audience') or {'everyone': True}).get('everyone'):
        return data
    return {**data, 'heading': 'Private event', 'description': '', 'format': 'in_person', 'location_id': None, 'place': '',
            'organiser_ids': [], 'presenter_ids': [], 'tag_ids': [], 'max_attendees': None, 'event_type_id': '',
            'type': {'id': '', 'name': 'Private event', 'attendance': 'optional'}}


def schedule_occurrences(db, actor, starts_on, ends_on):
    """Planners see department events; staff see their audience, without duties or recipient evidence."""
    planner = actor.permits(*s.TEAM_READER_ROLES)
    return [s.ScheduleEventRow(id=row.id, revision=row.revision, event_id=row.event_id,
        start=aware(row.start), end=aware(row.end), cancelled=row.cancelled, in_audience=in_audience,
        attendance=data['type']['attendance'], **{key: data[key] for key in (
            'event_type_id', 'heading', 'description', 'format', 'location_id', 'place', 'url')}).model_dump(mode='json')
        for row, in_audience in viewer_occurrence_audiences(db, actor, starts_on, ends_on) if planner or in_audience
        for data in (shown_data(actor, row.data),)]


def has_blocking_audience_inputs(db, department_ids):
    occurrence = select(m.EventOccurrence.id).where(m.EventOccurrence.department_id.in_(department_ids),
        m.EventOccurrence.cancelled.is_(False),
        m.EventOccurrence.data['type']['blocks_duties'].as_boolean().is_(True)).exists()
    event = select(m.Event.id).where(m.Event.department_id.in_(department_ids), m.Event.cancelled.is_(False),
        m.Event.occurrence_data['type']['blocks_duties'].as_boolean().is_(True)).exists()
    return bool(db.scalar(select(occurrence | event)))


def occurrences(db, actor, starts_on, ends_on, *, mine=False):
    """`mine`: only events this person is in the audience of, without the editor's counts (Home)."""
    require(0 < (ends_on - starts_on).days <= s.EVENT_OCCURRENCE_RANGE_MAX_DAYS, 'EVENT_RANGE',
            f'Use a date range of 1 to {s.EVENT_OCCURRENCE_RANGE_MAX_DAYS} days')
    planner = not mine and actor.permits(*s.TEAM_READER_ROLES)
    organisation = None
    if planner:
        organisation, rows = _department_occurrences(db, actor, starts_on, ends_on)
    else:
        rows = [row for row, in_audience in viewer_occurrence_audiences(db, actor, starts_on, ends_on)
                if in_audience]
    if not rows:
        return {'occurrences': []}
    editor = actor.permits('admin', 'coordinator')
    receipts = {r.event_occurrence_id: record(r) for r in db.scalars(select(m.AnnouncementReceipt).where(
        m.AnnouncementReceipt.event_occurrence_id.in_([r.id for r in rows]), m.AnnouncementReceipt.identity_id == actor.identity_id))}
    labels = {}
    for event_id, tag_id in db.execute(select(m.TagMember.member_id, m.TagMember.tag_id).where(
            m.TagMember.department_id == actor.department_id, m.TagMember.kind == 'events',
            m.TagMember.member_id.in_({r.event_id for r in rows}))):
        labels.setdefault(event_id, []).append(tag_id)
    location_ids = {lid for r in rows if (lid := r.data.get('location_id'))}
    places = dict(db.execute(select(m.Location.id, m.Location.name).where(m.Location.department_id == actor.department_id,
        m.Location.id.in_(location_ids))).all()) if location_ids else {}
    totals = counts(db, rows, occurrence_targets(db, actor, rows,
        timezone_name=organisation.timezone if organisation else None)) if editor and not mine else {}
    result = []
    for row in rows:
        data = shown_data(actor, {**row.data, 'tag_ids': labels.get(row.event_id, [])})
        typ = data['type']
        if not editor:
            data = {key: data[key] for key in ('event_type_id', 'heading', 'description', 'start', 'end',
                'format', 'location_id', 'place', 'url', 'organiser_ids', 'presenter_ids', 'tag_ids',
                'cancelled', 'max_attendees', 'timezone') if key in data}
            typ = {key: typ[key] for key in ('id', 'name', 'colour', 'attendance', 'blocks_duties',
                'calendar', 'rsvp') if key in typ}
        result.append({**record(row), 'data': {**data, 'type': typ}, 'event_type': typ,
            'location_name': places.get(data.get('location_id')),
            'audience_summary': 'Everyone' if row.data['audience'].get('everyone') else 'Configured audience',
            'receipt': receipts.get(row.id), **({'counts': totals[row.id]} if row.id in totals else {})})
    return {'occurrences': result}


def receipt_list(db, actor, occurrence_id, page, page_size):
    require_role(actor, 'admin', 'coordinator')
    row = scoped(db, m.EventOccurrence, occurrence_id, actor)
    targets = occurrence_targets(db, actor, [row])
    R = m.AnnouncementReceipt
    total = db.scalar(select(func.count()).select_from(R).where(R.event_occurrence_id == row.id))
    query = db.execute(select(R, m.Person.display_name, m.Identity.display_name).join(m.Identity, m.Identity.id == R.identity_id)
        .outerjoin(m.Person, m.Person.id == R.person_id).where(R.event_occurrence_id == row.id)
        .order_by(R.created_at, R.seq).offset((page - 1) * page_size).limit(page_size)).all()
    from .email_messages import receipt_deliveries
    email_deliveries = receipt_deliveries(db, [receipt.id for receipt, _, _ in query])
    return {'receipts': [{**record(receipt), 'person': {'id': receipt.person_id, 'display_name': name} if receipt.person_id else None,
        'identity': {'id': receipt.identity_id, 'display_name': identity_name}, 'in_audience': receipt.identity_id in targets[row.id],
        'email_deliveries': email_deliveries.get(receipt.id, [])}
        for receipt, name, identity_name in query], 'counts': counts(db, [row], targets)[row.id],
        'page': page, 'page_size': page_size, 'total': total}


def protected_facts(db, department_ids, people, lo, hi, zone, *, acquired=None, occurrences=None):
    """Derive protected-time facts, resolved by the same catalogue path as approved academic time."""
    from . import audiences
    rows = (blocking_occurrences(db, department_ids, lo, hi, acquired=acquired)
            if occurrences is None else occurrences)
    if not rows or not people:
        return []
    going = {}
    optional_rsvp_ids = [r.id for r in rows if r.data["type"]["attendance"] == "optional" and r.data["type"].get("rsvp")]
    if optional_rsvp_ids:
        for occurrence_id, person_id in db.execute(select(m.AnnouncementReceipt.event_occurrence_id, m.AnnouncementReceipt.person_id).where(
                m.AnnouncementReceipt.event_occurrence_id.in_(optional_rsvp_ids), m.AnnouncementReceipt.response == "going")):
            if person_id:
                going.setdefault(occurrence_id, set()).add(person_id)
    rows_by_dept = {}
    for row in rows:
        rows_by_dept.setdefault(row.department_id, []).append(row)
    contexts, dates, result = {}, {}, []
    for row in rows:
        if row.department_id not in contexts:
            department, organisation = _department_and_org(db, row.department_id)
            dept_rows = rows_by_dept[row.department_id]
            contexts[row.department_id] = (department.organisation_id,
                audiences.tag_data(db, [row.department_id]) if _audience_needs_tags(dept_rows) else {},
                audiences.profile_context(db, row.department_id, department.organisation_id, people),
                audiences.person_role_context(db, row.department_id, people),
                ZoneInfo(organisation.timezone))
        organisation_id, tags, context, role_context, timezone = contexts[row.department_id]
        day = aware(row.start).astimezone(timezone).date()
        key = row.department_id, day
        if key not in dates:
            dates[key] = (audiences.person_roles(db, row.department_id, people, day, context=role_context),
                audiences.profiles(db, row.department_id, organisation_id, set(people), day, context=context))
        roles, profiles = dates[key]
        settings = row.data["type"]
        candidates = going.get(row.id, set()) if settings["attendance"] == "optional" and settings.get("rsvp") else people
        audience = row.data.get("audience") or {"everyone": True}
        if audience.get("everyone"):
            candidates = [pid for pid in candidates if roles.get(pid) or profiles.get(pid, {}).get("category_ids")]
        attendees = []
        for person_id in candidates:
            if person_id in profiles and audiences.matches(audience, roles.get(person_id, set()),
                    person_id, profiles[person_id], tags):
                attendees.append(person_id)
        attendees.sort()
        # Keep each condition within the shared person-list bound, without a fact/query per attendee.
        for offset in range(0, len(attendees), 500):
            fact = {"revision": row.revision, "kind": "protected_time", "status": "active", "on": True,
                "name": row.data["heading"], "event_occurrence_id": row.id,
                "data": {"catalogue_id": "protected_time", "catalogue_version": 1,
                    "interval": {"start": aware(row.start).isoformat(), "end": aware(row.end).isoformat()},
                    "line": {"id": row.id, "who": {"match": "all", "conditions": [
                        {"field": "person_ids", "op": "any", "values": attendees[offset:offset + 500]}]},
                        "numbers": {"apply": {"value": None, "level": "mandatory"}}}}}
            # Attendance protects a person's time across departments; ordinary rules remain department-scoped.
            result.extend({**fact, 'id': f'event:{row.id}:{department_id}:{offset}', 'department_id': department_id}
                          for department_id in department_ids)
    return result

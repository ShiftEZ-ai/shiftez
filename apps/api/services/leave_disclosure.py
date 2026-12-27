"""How leave shows on planning findings: the one place an absence's type, dates and note reach the browser.

The validator, solver and snapshots never carry the note (snapshots exclude it); they only say UNAVAILABLE. Responses
that list planning findings pass through `disclose_leave`, which adds `leave` to each UNAVAILABLE item as the
department's `leave_reason_display` allows:
    none    -> nothing is added (the reason stays private)
    type    -> {type, starts_on, ends_on}
    details -> {type, starts_on, ends_on, note}
and only for roles that read the department's planning findings. Staff published-duty labels use only their own
leave type. At none, answers say "on leave or away" for every absence, except to those who record
leave or decide on it (`general_leave_wording`). Other departments' absences still block duties, but this department's setting cannot disclose
their details. Findings, scores and fingerprints are unchanged."""
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from sqlalchemy import select
from apps.api import models as m
from apps.api.db import current_request_parent
from packages.contracts.schemas import ABSENCE_CATEGORIES, ABSENCE_CATEGORY_LABELS, ABSENCE_REPORT_LABEL, TEAM_READER_ROLES
from packages.domain.finding_causes import APPROVED_LEAVE_SENTENCE, DUTIES_DURING_APPROVED_LEAVE
from packages.domain.time import aware
from . import leave_types
from .common import NAMED_PER_READ
from .leave_types import KIND_LABELS

PLANNING_ROLES = TEAM_READER_ROLES
# They record leave or decide on it, so their answers keep the kind of absence in every setting.
LEAVE_DECIDERS = ('coordinator', 'approver')
LEAVE_CODES = {'UNAVAILABLE', 'EXTERNAL_ROTATION', 'TIME_OVERLAP'}
PROGRAMME_LEAD_WIDE_ROLES = ('admin', 'coordinator', 'approver', 'auditor')


@dataclass(frozen=True)
class DisclosureScope:
    """The programme dates in which a programme-only lead may read leave detail."""
    programme_only: bool
    person_id: str | None
    zone: ZoneInfo | None
    allowed: frozenset[tuple[str, date]] = frozenset()

    def allows(self, person_id, at, until=None):
        if not self.programme_only or person_id == self.person_id:
            return True
        if not person_id or at is None or self.zone is None:
            return False
        try:
            first_value = aware(at) if isinstance(at, str) else at
            last_value = aware(until) if isinstance(until, str) else until
            if last_value is not None and isinstance(last_value, datetime) and isinstance(first_value, datetime):
                if last_value > first_value:
                    last_value -= timedelta(microseconds=1)
            elif last_value is not None and isinstance(last_value, date) and not isinstance(last_value, datetime):
                if last_value > first_value:
                    last_value -= timedelta(days=1)
            first = _shown_day(first_value, self.zone)
            last = _shown_day(last_value, self.zone) if last_value is not None else first
        except (TypeError, ValueError, AttributeError):
            return False
        if first is None or last is None or last < first:
            return False
        return all((person_id, day) in self.allowed for day in _date_range(first, last))


def _shown_day(value, zone):
    """Convert an instant or local date to the date shown for the duty."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(zone).date()
    if isinstance(value, date):
        return value
    return aware(value).astimezone(zone).date()


def _point_span(point, zone):
    """Return the inclusive local dates touched by a duty or absence point."""
    if len(point) == 2:
        person, start = point
        end = start
    else:
        person, start, end = point
    # Availability/request intervals are half-open.  A date-only end carries the
    # same contract as a midnight instant and must not disclose the join date.
    if isinstance(start, str):
        start = aware(start)
    if isinstance(end, str):
        end = aware(end)
    if isinstance(end, datetime) and isinstance(start, datetime) and end > start:
        end = end - timedelta(microseconds=1)
    elif isinstance(end, date) and not isinstance(end, datetime) and end > start:
        end = end - timedelta(days=1)
    first, last = _shown_day(start, zone), _shown_day(end, zone)
    if first is None:
        return None
    if last is None or last < first:
        last = first
    return person, first, last


def programme_only_lead(actor):
    return bool(actor and actor.permits('programme_lead') and not actor.permits(*PROGRAMME_LEAD_WIDE_ROLES))


def disclosure_scope(db, actor, points=()):
    """Load programme authority once for all leave-bearing points in one response."""
    if not programme_only_lead(actor):
        return DisclosureScope(False, getattr(actor, 'person_id', None), None)
    if not getattr(actor, 'person_id', None):
        return DisclosureScope(False, None, None)
    if db is None:
        return DisclosureScope(False, getattr(actor, 'person_id', None), None)
    actor_person_id = getattr(actor, 'person_id', None)
    organisation = db.get(m.Organisation, actor.organisation_id)
    zone = ZoneInfo(organisation.timezone)
    points = [span for point in points if len(point) >= 2 and point[0] and point[1]
              if (span := _point_span(point, zone)) is not None]
    days = {day for _, first, last in points for day in (first, last)}
    people = {person for person, _, _ in points if person != actor_person_id}
    if not days or not people:
        return DisclosureScope(True, actor_person_id, zone)
    from .training import led_programmes
    programme_ids = set(db.scalars(led_programmes(db, actor)))
    if not programme_ids:
        # A programme-lead permission without a led programme has no scoped
        # authority to apply.  Preserve the ordinary department policy.
        return DisclosureScope(False, actor_person_id, zone)
    memberships = db.execute(select(m.ProgrammeMembership.person_id, m.ProgrammeMembership.starts_on,
                                    m.ProgrammeMembership.ends_on).where(
        m.ProgrammeMembership.department_id == actor.department_id,
        m.ProgrammeMembership.person_id.in_(people),
        m.ProgrammeMembership.programme_id.in_(programme_ids),
        m.ProgrammeMembership.withdrawn.is_(False),
        m.ProgrammeMembership.starts_on <= max(days),
        m.ProgrammeMembership.ends_on > min(days))).all()
    by_person = {}
    for member, starts, ends in memberships:
        by_person.setdefault(member, []).append((starts, ends))
    allowed = frozenset((person, day) for person, first, last in points
                        for day in _date_range(first, last)
                        if any(starts <= day < ends for starts, ends in by_person.get(person, ())))
    return DisclosureScope(True, actor_person_id, zone, allowed)


def _date_range(first, last):
    day = first
    while day <= last:
        yield day
        day += timedelta(days=1)


def _body_points(body, *, opaque_fields=()):
    points = []

    def walk(node, person=None, start=None, end=None):
        if isinstance(node, list):
            for child in node:
                walk(child, person, start, end)
        elif isinstance(node, dict):
            person = node.get('person_id') or person
            start = node.get('start') or node.get('date') or node.get('starts_on') or start
            end = node.get('end') or node.get('ends_on') or end
            leave_fact = (node.get('classification') == DUTIES_DURING_APPROVED_LEAVE
                          or node.get('leave_shift_ids')
                          or _has_leave_text(node.get('message'))
                          or _cause_has_leave_wording(node.get('cause')))
            if (node.get('code') == 'UNAVAILABLE' or leave_fact) and person and start:
                points.append((person, start, end) if end else (person, start))
            person_ids = [pid for pid in (node.get('person_ids') or ()) if pid]
            action = node.get('action') if isinstance(node.get('action'), dict) else {}
            action_scope = action.get('scope') if isinstance(action.get('scope'), dict) else {}
            person_ids += [pid for pid in action_scope.get('person_ids', ()) if pid]
            if person_ids and start:
                points.extend((pid, start, end) if end else (pid, start) for pid in person_ids)
            for key, child in node.items():
                if key not in opaque_fields and isinstance(child, (dict, list)):
                    walk(child, person, start, end)

    walk(body)
    return points


def canonical_absence_category(value):
    """Return the contract spelling for a stored category, or None for legacy free text."""
    if not isinstance(value, str):
        return None
    folded = value.casefold()
    return next((category for category in ABSENCE_CATEGORIES if category.casefold() == folded), None)


def display(mode, name, start, end, note, zone):
    if mode == 'none':
        return None
    return {'type': name, 'starts_on': start.astimezone(zone).date().isoformat(),
            'ends_on': (end - timedelta(microseconds=1)).astimezone(zone).date().isoformat(),
            **({'note': note} if mode == 'details' and note else {})}


def with_leave(item, value):
    """Set a disclosed leave value, omitting the key when disclosure is disabled."""
    if value is None:
        item.pop('leave', None)
    else:
        item['leave'] = value
    return item


def sanitize_leave_details(body, mode, can_disclose, *, opaque_fields=()):
    """Apply the leave disclosure shape to leave-bearing nodes and their details."""
    fields = {'type', 'starts_on', 'ends_on'} | ({'note'} if mode == 'details' else set())

    def walk(node, detail=False):
        if isinstance(node, list):
            for child in node:
                walk(child, detail)
        elif isinstance(node, dict):
            leave_node = detail or node.get('code') in LEAVE_CODES or 'availability_id' in node
            if leave_node and 'leave' in node:
                shown = node['leave']
                if not can_disclose or not isinstance(shown, dict):
                    with_leave(node, None)
                else:
                    with_leave(node, {key: shown[key] for key in fields if key in shown} or None)
            for key, child in node.items():
                if key not in opaque_fields:
                    walk(child, leave_node and key == 'detail')

    walk(body)
    return body


def general_leave_wording(department, actor):
    """Whether answers to this reader use the general words "on leave or away" for every absence."""
    return (not actor.permits(*LEAVE_DECIDERS)
            and (not actor.permits(*PLANNING_ROLES)
                 or department is None or department.leave_reason_display == 'none'))


def availability_kind(department, actor, person_id, kind, *, on=None, until=None, scope=None):
    """The kind of an absence in this reader's wording. Protected time is no leave and has its own label."""
    actor_person_id = getattr(actor, 'person_id', None)
    own = actor_person_id is not None and person_id == actor_person_id
    hidden = scope is not None and not scope.allows(person_id, on, until)
    return 'away' if kind != 'protected_time' and not own and (general_leave_wording(department, actor) or hidden) else kind


def _neutral(node):
    """A copy in the general words, at any depth. The source may be a stored check or a cache, so it stays as it is."""
    if isinstance(node, list):
        return [_neutral(child) for child in node]
    if isinstance(node, str) and APPROVED_LEAVE_SENTENCE in node:
        return node.replace(APPROVED_LEAVE_SENTENCE, 'Duties while on leave or away')
    if not isinstance(node, dict):
        return node
    # Other parts of an answer use `classification` for something else.
    result = {key: _neutral(child) for key, child in node.items() if key != 'leave_shift_ids'
              and not (key == 'classification' and child == DUTIES_DURING_APPROVED_LEAVE)}
    if (node.get('classification') == DUTIES_DURING_APPROVED_LEAVE or node.get('leave_shift_ids')
            or _has_leave_text(node.get('message'))):
        if isinstance(result.get('message'), str) and ('leave' in result['message'].casefold()):
            result['message'] = 'Duties while on leave or away'
    return _same_away_cause(result)


def _neutral_scoped(node, scope, person=None, start=None, end=None):
    """Use the neutral finding form for points outside the reader's dated authority."""
    if not scope.programme_only:
        return node
    if isinstance(node, list):
        return [_neutral_scoped(child, scope, person, start, end) for child in node]
    if not isinstance(node, dict):
        return node
    person = node.get('person_id') or person
    start = node.get('start') or node.get('date') or node.get('starts_on') or start
    end = node.get('end') or node.get('ends_on') or end
    person_ids = [pid for pid in (node.get('person_ids') or ()) if pid]
    action = node.get('action') if isinstance(node.get('action'), dict) else {}
    action_scope = action.get('scope') if isinstance(action.get('scope'), dict) else {}
    scoped_people = person_ids or [pid for pid in action_scope.get('person_ids', ()) if pid]
    evidence_points = _body_points(node.get('evidence') or node.get('shifts') or (), opaque_fields=())
    evidence_by_person = {}
    for evidence_person, evidence_start, evidence_end in evidence_points:
        evidence_by_person.setdefault(evidence_person, (evidence_start, evidence_end))
    if not start and evidence_by_person:
        candidates = [evidence_by_person[pid] for pid in scoped_people if pid in evidence_by_person]
        if person in evidence_by_person:
            candidates.append(evidence_by_person[person])
        if candidates:
            start, end = candidates[0]
    leave_fact = (node.get('classification') == DUTIES_DURING_APPROVED_LEAVE
                  or node.get('leave_shift_ids')
                  or APPROVED_LEAVE_SENTENCE in str(node.get('message', ''))
                  or _cause_has_leave_wording(node.get('cause')))
    named = bool(person or scoped_people)
    if leave_fact and (not named or not start
                       or (person and not scope.allows(person, start, end))
                       or scoped_people and any(not scope.allows(pid, start, end) for pid in scoped_people)):
        return _scoped_neutral(node)
    # A dated person row is the only safe form.  Evidence and shift ids are
    # opaque references, so an undated named row fails closed here.
    if named and not start:
        return _scoped_neutral(node)
    if node.get('code') == 'UNAVAILABLE' and person and not scope.allows(person, start, end):
        return _scoped_neutral(node)
    if scoped_people and any(not scope.allows(pid, start, end) for pid in scoped_people):
        return _scoped_neutral(node)
    return {key: _neutral_scoped(child, scope, person, start, end)
            if isinstance(child, (dict, list)) else child
            for key, child in node.items()}


def _strip_leave(node):
    if isinstance(node, list):
        return [_strip_leave(child) for child in node]
    if isinstance(node, dict):
        return {key: _strip_leave(value) for key, value in node.items() if key != 'leave'}
    return node


def _scoped_neutral(node):
    return _strip_leave(_neutral(node))


def _cause_has_leave_wording(cause):
    if isinstance(cause, dict):
        return (APPROVED_LEAVE_SENTENCE in str(cause.get('sentence', ''))
                or any(_cause_has_leave_wording(value) for value in cause.values()))
    if isinstance(cause, list):
        return any(_cause_has_leave_wording(value) for value in cause)
    return False


def _has_leave_text(value):
    return isinstance(value, str) and 'leave' in value.casefold()


def _worded_neutral(body, scope):
    result = _neutral(body)
    return _neutral_scoped(result, scope) if scope.programme_only else result


def _same_away_cause(cause):
    """In the general words, a Fix list cause about people who are away has one sentence and one action."""
    sentence, keys = cause.get('sentence'), cause.get('finding_keys') or ()
    if not isinstance(sentence, str) or not (APPROVED_LEAVE_SENTENCE in sentence
                                             or keys and all(key.startswith('UNAVAILABLE|') for key in keys)):
        return cause
    cause['sentence'] = 'Duties while on leave or away'
    if action := cause.get('action'):
        cover = {**action, 'kind': 'choose_cover', 'available': True, 'unavailable_reason': None}
        scope = {key: value for key, value in action['scope'].items() if key not in ('shift_id', 'finding_key')}
        cause.update(action={**cover, 'scope': scope}, fixes=[{**cover, 'scope': dict(scope)}])
    return cause


def with_leave_wording(db, actor, body, *, scope=None):
    """`body` in this reader's leave wording; the caller's own value is never changed."""
    if not body or actor.permits(*LEAVE_DECIDERS):
        return body  # Nothing to word, or the same words in every setting: the setting is not read.
    department = current_request_parent(db, m.Department, actor.department_id)
    scope = scope or disclosure_scope(db, actor, _body_points(body))
    if general_leave_wording(department, actor):
        return _worded_neutral(body, scope)
    return _neutral_scoped(body, scope)


def disclose_leave(db, actor, body, *, category_only=False, own_only=False, opaque_fields=()):
    """`body` in this reader's leave wording, with `leave` on every UNAVAILABLE item. Use the returned value."""
    department = current_request_parent(db, m.Department, actor.department_id)  # Held here, so it is read once.
    scope = disclosure_scope(db, actor, _body_points(body, opaque_fields=opaque_fields))
    if general_leave_wording(department, actor):
        body = _worded_neutral(body, scope)
    else:
        body = _neutral_scoped(body, scope)
    return _add_leave(db, actor, body, category_only=category_only, own_only=own_only,
                      opaque_fields=opaque_fields, scope=scope)


def _add_leave(db, actor, body, *, category_only=False, own_only=False, opaque_fields=(), scope=None):
    """Adds `leave` to every UNAVAILABLE item in `body` (in place; returns it). An item's person and time come from
    itself or the nearest enclosing object (a Why row's person, an open place's session).
    Category-only reads use the item's covering records and disclose a label only if they all agree.
    Own-only mode supplies the linked person's leave type for published-duty labels."""
    department = current_request_parent(db, m.Department, actor.department_id)
    mode = 'type' if own_only else department.leave_reason_display if department else 'none'
    if category_only and not own_only:
        mode = 'none' if mode == 'none' else 'type'
    team = not own_only and actor.permits(*PLANNING_ROLES)
    own_person = getattr(actor, 'person_id', None) if own_only else None
    scope = scope or disclosure_scope(db, actor, _body_points(body, opaque_fields=opaque_fields))
    sanitize_leave_details(body, mode, bool(team and mode != 'none'), opaque_fields=opaque_fields)
    if not category_only and not team and not own_person:
        return body
    items = []

    def walk(node, person, start, end):
        if isinstance(node, list):
            for child in node:
                walk(child, person, start, end)
            return
        if not isinstance(node, dict):
            return
        person, start, end = node.get('person_id') or person, node.get('start') or start, node.get('end') or end
        evidence = node.pop('_availability_ids', ()) if category_only else None
        if (node.get('code') == 'UNAVAILABLE' and person and start and end
                and (team or person == own_person) and (not category_only or evidence)):
            items.append((node, person, aware(start), aware(end), evidence, scope.allows(person, start, end)))
            if 'other_shift_id' in node:
                return  # Clash metadata and cancel commands contain no nested findings.
        for key, child in node.items():
            if key not in opaque_fields and isinstance(child, (dict, list)):
                walk(child, person, start, end)
    walk(body, None, None, None)
    if not items or category_only and (mode == 'none' or not team):
        return body
    from .planning import chunks
    people = chunks(sorted({person for _, person, _, _, _, _ in items}), NAMED_PER_READ)
    lo, hi = min(a for _, _, a, _, _, _ in items), max(b for _, _, _, b, _, _ in items)
    availability_query = select(m.Availability).where(
        m.Availability.department_id == actor.department_id,
        m.Availability.start < hi, m.Availability.end > lo, m.Availability.retracted.is_(False),
        m.Availability.counts_as_unavailable.is_(True))
    if own_only:
        availability_query = availability_query.where(m.Availability.kind.in_(leave_types.LEAVE_KINDS))
    availability = [row for ids in people for row in db.scalars(availability_query.where(m.Availability.person_id.in_(ids)))]
    report_ids = sorted({row.request_id for row in availability if row.request_id})
    reports = {row.id: row for ids in chunks(report_ids, NAMED_PER_READ) for row in db.scalars(select(m.RequestRecord).where(
        m.RequestRecord.department_id == actor.department_id, m.RequestRecord.id.in_(ids),
        m.RequestRecord.kind == 'absence_report'))}
    records = [dict(id=r.id, person_id=r.person_id, start=aware(r.start), end=aware(r.end), leave_type_id=r.leave_type_id,
                    leave_type=r.leave_type, kind=r.kind, note=r.private_reason, request_id=r.request_id)
            for r in availability]
    rows = []
    for r in leave_types.names(db, actor.department_id, records, catalogue_only=category_only):
        source = reports.get(r.get('request_id')) or SimpleNamespace(**r)
        rows.append((r['person_id'], r['start'], r['end'], r['leave_type_name'], r['note'], r['id'], source))
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
    if not own_only:
        patterns = [row for ids in people for row in db.scalars(select(m.AvailabilityPattern).where(
            m.AvailabilityPattern.department_id == actor.department_id,
            m.AvailabilityPattern.status == 'active', m.AvailabilityPattern.person_id.in_(ids)))]
        from .availability_patterns import occurrences
        first, last = (lo.astimezone(zone) - timedelta(days=1)).date(), hi.astimezone(zone).date()
        rows += [(p.person_id, a, b, KIND_LABELS['weekly_unavailable'], p.note, f'pattern:{p.id}:{day.isoformat()}', p)
                 for p in patterns for a, b, day in occurrences(p, first, last, zone, bounds=(lo, hi)) if a < hi and b > lo]
    if category_only:
        labels = {}
        for person, _, _, kind, _, ident, source in rows:
            if getattr(source, 'kind', None) == 'absence_report':
                category = canonical_absence_category((source.details or {}).get('reporter_category'))
                kind = ABSENCE_CATEGORY_LABELS.get(category)
            labels[person, ident] = kind
        for node, person, _, _, evidence, allowed in items:
            if not allowed:
                with_leave(node, None)
                continue
            names = {labels.get((person, ident)) for ident in evidence}
            if len(names) == 1 and None not in names:
                with_leave(node, {'type': names.pop()})
        return body
    by_person = {}
    for row in sorted(rows, key=lambda r: r[1]):
        by_person.setdefault(row[0], []).append(row)
    for node, person, a, b, _, allowed in items:
        if not allowed:
            with_leave(node, None)
            continue
        match = next((r for r in by_person.get(person, ()) if r[1] < b and a < r[2]
                      and (not node.get('availability_id') or node['availability_id'] == r[5])), None)
        if match:
            _, start, end, kind, note, _, source = match
            if getattr(source, 'kind', None) == 'absence_report':
                if own_only:
                    continue
                wording = leave_wording(department, actor, source, scope=scope, on=a, until=b)
                shown = (display('details' if wording.get('note') else 'type',
                                 wording.get('label') or ABSENCE_CATEGORY_LABELS.get(wording['absence_reason'], wording['absence_reason']),
                                 start, end, wording.get('note'), zone)
                         if wording.get('absence_reason') else None)
                with_leave(node, shown)
            else:
                with_leave(node, display(mode, kind, start, end, note, zone))
    return body


def staff_overlap_labels(body):
    """Derive staff conflict labels only from public clinic metadata, never template provenance."""
    if isinstance(body, list):
        return [staff_overlap_labels(child) for child in body]
    if not isinstance(body, dict):
        return body
    result = {key: [] if key == 'matching_series' else staff_overlap_labels(value) for key, value in body.items()}
    for prefix in ('', 'other_'):
        if prefix + 'session_name' in result and result[prefix + 'session_name'] is not None:
            result[prefix + 'session_name'] = ', '.join(result.get(prefix + 'clinic_names', [])) or 'Session'
    if (result.get('detail') or {}).get('overlap') and 'message' in result:
        result['message'] = 'Scheduled sessions overlap; cancel one occurrence'
    return result


def overlap_labels(db, actor, body, *, disclose=True, own_only=False, opaque_fields=()):
    """Label every time-away clash without mutating stored evidence or a narrower reader's source."""
    department = current_request_parent(db, m.Department, actor.department_id)
    mode = department.leave_reason_display if department else 'none'
    can_disclose = bool(not own_only and actor.permits(*PLANNING_ROLES) and mode != 'none')
    flags = []

    def project(node):
        if isinstance(node, list):
            return [project(child) for child in node]
        if not isinstance(node, dict):
            return node
        if 'availability_id' in node and node.get('code') in {'TIME_OVERLAP', 'UNAVAILABLE', 'EXTERNAL_ROTATION'}:
            if node['code'] == 'TIME_OVERLAP':
                return {key: project(value) if key not in opaque_fields and isinstance(value, (dict, list)) else value
                        for key, value in node.items()}
            result = {key: project(value) if key not in opaque_fields and isinstance(value, (dict, list)) else value
                      for key, value in node.items() if key != 'leave'}
            result['label'] = 'Unavailable'
            flags.append(result)
            return result
        return {key: project(value) if key not in opaque_fields and isinstance(value, (dict, list)) else value
                for key, value in node.items()}

    scope = disclosure_scope(db, actor, _body_points(body, opaque_fields=opaque_fields))
    result = project(with_leave_wording(db, actor, body, scope=scope))
    sanitize_leave_details(result, mode, can_disclose, opaque_fields=opaque_fields)
    if flags and disclose:
        _add_leave(db, actor, flags, own_only=own_only, opaque_fields=opaque_fields, scope=scope)
    for flag in flags:
        leave = flag.pop('leave', None) if own_only else flag.get('leave')
        if leave:
            flag['label'] = leave['type'] + (f": {leave['note']}" if leave.get('note') else '')
    return result


def leave_display_mode(department, actor, person_id, *, own=None, absence_report=False, on=None, until=None, scope=None):
    if own is None:
        own = actor is not None and person_id == getattr(actor, 'person_id', None)
    if own:
        return 'details' if absence_report else 'type'
    if department and actor and actor.permits(*PLANNING_ROLES):
        if programme_only_lead(actor) and (scope is None or not scope.allows(person_id, on, until)):
            return 'none'
        return department.leave_reason_display
    return 'none'


def bulk_overlap_labels(db, actor, body):
    """Only these output positions can supply findings to the live leave lookup."""
    fields = ('warnings', 'impacts', 'conflicts', 'overlap_conflicts', 'validation',
              'health', 'fix_list', 'fix_list_delta', 'double_booking_conflicts')
    if programme_only_lead(actor):
        fields = ('findings', *fields)
    slots = []

    def add(record, *keys):
        if isinstance(record, dict):
            slots.extend((record, key) for key in keys if key in record)

    def collect_shifts(output):
        for shift in output.get('shifts') or ():
            add(shift, 'double_booking_conflicts')

    def collect(output):
        add(output, *fields)
        add(output.get('workspace'), 'validation', 'health')
        add(output.get('issues'), 'added')
        collect_shifts(output)
        if isinstance(delta := output.get('delta'), dict):
            add(delta.get('findings'), 'items')
            collect_shifts(delta)

    collect(body)
    for row in [*body.get('items', ()), *body.get('rows', ())]:
        add(row, 'issues')
        for reply in row.get('results', ()):
            collect(reply)
    if slots:
        labelled = overlap_labels(db, actor, [output[key] for output, key in slots],
            opaque_fields={'payload', 'undo', 'resolutions', 'operations', 'changes', 'staged', 'reviews'})
        for (output, key), value in zip(slots, labelled, strict=True):
            output[key] = value
    return body


def leave_wording(department, actor, row, name=None, *, own=None, scope=None, on=None, until=None):
    """Serialize one leave or absence reason for this reader.

    ``leave_reason_display`` is the one disclosure policy.  A person's own leave keeps its historical type-only
    wording; an own absence report exposes its explicit category and note.  Legacy absence reasons without a valid
    category stay generic at type level and are only retained at details level for the reader who may see details.
    """
    is_report = row.kind == 'absence_report' or getattr(row, 'absence_report', False)
    on = on or getattr(row, 'start', None)
    until = until or getattr(row, 'end', None)
    mode = leave_display_mode(department, actor, row.person_id, own=own, absence_report=is_report,
                              on=on, until=until, scope=scope)
    if is_report:
        if mode == 'none':
            return {'label': ABSENCE_REPORT_LABEL} if getattr(row, 'absence_report', False) else {}
        details = (row.details or {}) if row.kind == 'absence_report' else {
            'reporter_category': getattr(row, 'absence_report_category', None),
            'note': getattr(row, 'absence_report_note', None)}
        valid_category = canonical_absence_category(details.get('reporter_category'))
        reason = valid_category or 'other'
        private_reason = row.private_reason if row.kind == 'absence_report' else getattr(
            row, 'absence_report_reason', row.private_reason)
        if mode == 'details' and valid_category is None and private_reason:
            reason = private_reason
        result = {'absence_reason': reason}
        if getattr(row, 'absence_report', False):
            result['label'] = ABSENCE_CATEGORY_LABELS.get(reason, reason)
        if mode == 'details':
            if details.get('note'):
                result['note'] = details['note']
            if details.get('document_reference'):
                result['document_reference'] = details['document_reference']
        return result
    kind = name or row.leave_type or KIND_LABELS.get(row.kind, 'Leave')
    return {'label': kind if mode != 'none' else 'On leave or away',
            **({'leave_type_id': getattr(row, 'leave_type_id', None) if mode != 'none' else None,
                'leave_type_name': kind if mode != 'none' else None} if name is not None else {}),
            **({'note': row.private_reason} if mode == 'details' and row.private_reason else {})}

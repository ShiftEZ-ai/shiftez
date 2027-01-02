"""Read spreadsheets and check leave additions and corrections without changing availability."""
from collections import defaultdict
from datetime import timedelta
from functools import cache
from pathlib import PurePath
from zoneinfo import ZoneInfo

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import department_person, require_permission
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.domain.leave_types import matching_type
from packages.domain.time import aware, is_midnight, local_midnight, overlaps

from . import availability, leave_types
from .common import chunked_ids
from .leave_disclosure import display
from .score_check_parser import (
    EmptySpreadsheet, ScoreCheckParseError, SPREADSHEET_EXTENSIONS,
    day_grid_ranges, prepare_score_check_file, spreadsheet_days, spreadsheet_table,
)


def read_file(data, filename, sheet=None, person_column=None, *, corrections=False):
    suffix = PurePath(filename).suffix.casefold()
    require(suffix in SPREADSHEET_EXTENSIONS, 'LEAVE_FILE_FORMAT', 'Choose a .csv, .tsv or .xlsx file.', 400)
    try:
        prepared = prepare_score_check_file(data, filename, times=False, text_and_days=corrections)
    except EmptySpreadsheet as error:
        raise Problem(400, 'LEAVE_FILE_HEADER', 'This file has no header row.') from error
    except ScoreCheckParseError as error:
        message = 'This workbook could not be read.' if suffix == '.xlsx' else str(error)
        if corrections and suffix == '.xlsx':
            message += ' Use a workbook with unmerged cells.'
        raise Problem(400, 'LEAVE_FILE_INVALID', message) from error
    sheets = list(prepared.sheets)
    selected = sheet if sheet is not None else sheets[0]
    require(selected in prepared.sheets, 'LEAVE_FILE_SHEET', 'Choose a worksheet from this file.')
    header, rows = spreadsheet_table(prepared, selected)
    days = spreadsheet_days(header)
    reply = {'sheets': sheets, 'sheet': selected, 'header': header, 'rows': rows, 'date_columns': sorted(days)}
    if not header:
        reply['findings'] = ['This file has no header row.']
    elif person_column is not None:
        require(0 <= person_column < len(header), 'LEAVE_FILE_PERSON', 'Choose the column that names the person.')
        require(days.keys() - {person_column}, 'LEAVE_FILE_DATES',
                'No column header reads as a date. Put a date over each day column.')
        ranges, codes, findings = day_grid_ranges(header, rows, person_column)
        reply.update(rows=ranges, codes=codes, findings=findings)
    return reply


def _match_types(types):
    @cache
    def lookup(text):
        return matching_type(text, types) or {}
    return lookup


def _usable_type(kind, recorded_id=None):
    # Like availability.update, a date edit keeps the original type and its captured availability decision.
    return kind and (kind['active'] or kind['id'] == recorded_id)


def findings(db, actor, items, *, list_overlaps=True, originals=None):
    """Find exact duplicates and prior retractions using batched department-scoped reads."""
    require_permission(actor, 'availability.import')
    if not items:
        return []
    person_ids = {item.person_id for item in items}
    people = set()
    for batch in chunked_ids(person_ids, db=db):
        people.update(db.scalars(select(m.Person.id).where(m.Person.id.in_(batch),
            department_person(actor.organisation_id, actor.department_id))))
    types = leave_types.catalogue(db, actor.department_id)
    type_by_id = {row['id']: row for row in types}
    starts, ends = min(item.start for item in items), max(item.end for item in items)
    A, R = m.Availability, m.RequestRecord
    exact, previous, active = set(), {}, defaultdict(list)
    rows = []
    for batch in chunked_ids(people, db=db):
        rows.extend(db.execute(select(A.id, A.revision, A.person_id, A.start, A.end, A.leave_type_id, A.leave_type,
            A.retracted, availability._decision_time('availability').label('retracted_at')).where(
            A.department_id == actor.department_id, A.person_id.in_(batch), A.kind.in_(leave_types.LEAVE_KINDS),
            A.start < ends, A.end > starts, availability.visible_record_clause()).order_by(A.start, A.id)))
        pending = db.execute(select(R.person_id, R.leave_type_id, R.start, R.end).where(
            R.department_id == actor.department_id, R.person_id.in_(batch),
            R.kind == 'leave', R.status == 'submitted', R.start < ends, R.end > starts))
        exact.update((row.person_id, row.leave_type_id, aware(row.start), aware(row.end)) for row in pending)
    lookup = _match_types(types)
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)
    show_type = db.get(m.Department, actor.department_id).leave_reason_display != 'none'
    for row in rows:
        type_id = row.leave_type_id or lookup(row.leave_type).get('id')
        start, end = aware(row.start), aware(row.end)
        key = (row.person_id, type_id, start, end)
        if row.retracted:
            when = aware(row.retracted_at) if row.retracted_at is not None else None
            old = previous.get(key)
            if old is None or when is not None and (old[0] is None or when > old[0]):
                previous[key] = (when, f'{row.id}:{row.revision}')
        else:
            exact.add(key)
            if list_overlaps:
                active[row.person_id].append((start, end, type_id))

    result = []
    for index, item in enumerate(items):
        key = (item.person_id, item.leave_type_id, item.start, item.end)
        kind = type_by_id.get(item.leave_type_id)
        if item.person_id not in people:
            result.append({'problem': 'No person with this name or number.'})
        elif not _usable_type(kind, originals[index].leave_type_id if originals is not None else None):
            result.append({'problem': 'No leave type named like this.'})
        elif key in exact:
            result.append({'duplicate': True})
        else:
            item_result = {}
            if key in previous:
                when, token = previous[key]
                item_result['retraction'] = {'token': token, 'date': when.astimezone(zone).date().isoformat() if when else None}
            if list_overlaps:
                item_result['overlaps'] = [display('type',
                    type_by_id.get(type_id, {}).get('name', 'Leave') if show_type else 'Leave', start, end, '', zone)
                    for start, end, type_id in active[item.person_id]
                    if overlaps(start, end, item.start, item.end)]
            result.append(item_result)
            exact.add(key)
    return result


def _records(actor):
    a = m.Availability
    return select(a.id, a.revision, a.person_id, a.kind, a.request_id, a.leave_type_id, a.leave_type, a.start, a.end,
                  a.status, a.effective_from, a.effective_until).where(
        a.department_id == actor.department_id, a.kind.in_(leave_types.LEAVE_KINDS),
        a.retracted.is_(False), availability.visible_record_clause())


def _independent(row):
    return (row.kind == 'recorded_leave' and row.request_id is None and row.status == 'approved'
            and row.effective_from is None and row.effective_until is None)


def changes(db, actor, lines):
    """Match the original whole-day interval, never a name, row position or the proposed dates."""
    require_permission(actor, 'availability.import')
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    lookup = _match_types(leave_types.catalogue(db, actor.department_id))
    people = defaultdict(list)
    for batch in chunked_ids({line.staff_number for line in lines}, db=db):
        p = m.Person
        for person in db.execute(select(p.id, p.staff_number, p.display_name).where(
                department_person(actor.organisation_id, actor.department_id), p.staff_number.in_(batch))):
            people[person.staff_number].append(person)

    def span(first, last, number):
        require(first <= last, 'LEAVE_DATES', f'Row {number}: the last day precedes the first day.')
        try:
            return local_midnight(first, zone), local_midnight(last + timedelta(days=1), zone)
        except (ValueError, OverflowError) as exc:
            raise Problem(422, 'LEAVE_DATES', f'Row {number}: choose dates in the supported range.') from exc

    originals = {}
    for line in lines:
        require(len(people[line.staff_number]) == 1, 'LEAVE_PERSON',
                f'Row {line.row}: use one exact staff number. Format as Text and re-enter any leading zeros.')
        person = people[line.staff_number][0]
        kind = lookup(line.leave_type)
        require(kind, 'LEAVE_TYPE', f'Row {line.row}: use a unique leave type name or code.')
        key = (person.id, kind['id'], *span(line.first, line.last, line.row))
        require(key not in originals, 'LEAVE_REPEATED', f'Row {line.row}: list each leave only once.')
        originals[key] = (line, person)

    found = defaultdict(list)
    a = m.Availability
    start = min(key[2] for key in originals)
    end = max(key[3] for key in originals)
    for batch in chunked_ids({key[0] for key in originals}, db=db):
        for row in db.execute(_records(actor).where(a.person_id.in_(batch), a.start >= start, a.end <= end)):
            type_id = row.leave_type_id or lookup(row.leave_type).get('id')
            key = row.person_id, type_id, aware(row.start), aware(row.end)
            if key in originals:
                found[key].append(row)

    result = []
    for key, (line, person) in originals.items():
        require(len(found[key]) == 1, 'LEAVE_MATCH',
                f'Row {line.row}: check the original type and dates. They must match one current whole-day record.')
        row = found[key][0]
        require(_independent(row), 'LEAVE_PROTECTED',
                f'Row {line.row}: review approved or linked leave in Requests.')
        payload = {}
        if line.action == 'amend':
            start, end = span(line.new_first or line.first, line.new_last or line.last, line.row)
            kind = lookup(line.new_type or line.leave_type)
            if not _usable_type(kind, row.leave_type_id):
                guidance = ('this archived type is stored as text. Choose an active New type '
                            'or remove this row and review it in Leave & availability.'
                            if not row.leave_type_id and not lookup(line.leave_type)['active'] else
                            'choose an active New type or leave it blank to keep the recorded type.')
                raise Problem(422, 'LEAVE_TYPE', f'Row {line.row}: {guidance}')
            require((person.id, kind['id'], start, end) != key, 'LEAVE_UNCHANGED',
                    f'Row {line.row}: enter a new type or date, or leave Action blank.')
            payload = {'start': start, 'end': end, 'leave_type_id': kind['id']}
        else:
            require(not (line.new_first or line.new_last or line.new_type), 'LEAVE_WITHDRAW',
                    f'Row {line.row}: clear the new values before withdrawing leave.')
        result.append({'person': person.display_name, 'row': line.row, 'item': {
            'item_kind': 'availability.update' if payload else 'availability.retract',
            'target_id': row.id, 'expected_revision': row.revision, 'payload': payload}})
    return result


def validate_changes(db, actor, change):
    """Recheck the exact targets at preview and under the apply lock, including untrusted bulk input."""
    require_permission(actor, 'availability.import')
    require(not (change.selection or change.item_kind or change.common or change.changes or change.undo_of
                 or change.resolutions) and change.leave_import_retractions is None,
            'LEAVE_RETURN', 'Review leave changes separately from other edits.')
    ids = {item.target_id for item in change.items}
    require(None not in ids and len(ids) == len(change.items), 'LEAVE_REPEATED', 'Choose each leave record once.')
    records = {}
    for batch in chunked_ids(ids, db=db):
        records.update((r.id, r) for r in db.execute(_records(actor).where(m.Availability.id.in_(batch))))
    zone = db.get(m.Organisation, actor.organisation_id).timezone

    def whole_days(record):
        try:
            return is_midnight(record.start, zone) and is_midnight(record.end, zone)
        except OverflowError:
            return False

    updates, originals, indexes = [], [], []
    for index, item in enumerate(change.items):
        row = records.get(item.target_id)
        require(row and _independent(row) and whole_days(row) and row.revision == item.expected_revision,
                'STALE_PREVIEW', 'Leave has changed or cannot be edited here. Review the spreadsheet again.',
                409, {'failed_index': index})
        amend = item.item_kind == 'availability.update'
        require(not (item.kind or item.changes) and (
            amend and set(item.payload) == {'start', 'end', 'leave_type_id'}
            or item.item_kind == 'availability.retract' and not item.payload),
            'LEAVE_RETURN', 'Only amend dates or type, or explicitly withdraw recorded leave.')
        if amend:
            updated = s.LeaveImportLine(person_id=row.person_id, **item.payload)
            require(whole_days(updated), 'LEAVE_DATES', 'Use whole days for spreadsheet changes.')
            updates.append(updated)
            originals.append(row)
            indexes.append(index)
    checked = findings(db, actor, updates, list_overlaps=False, originals=originals)
    for index, finding in zip(indexes, checked, strict=True):
        if not finding:
            continue
        if finding.get('duplicate'):
            message = ('The same leave type and dates already appear in another row, record or request. '
                       'If another record is moving, move it first in a separate change.')
        elif finding.get('retraction'):
            message = 'This leave was previously withdrawn. Review it in Leave & availability before reusing these dates.'
        else:
            message = 'Check the staff number and leave type, then review the spreadsheet again.'
        raise Problem(409, 'LEAVE_CONFLICT', message, {'failed_index': index})

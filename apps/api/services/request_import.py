"""Turn a spreadsheet into typed additions. Only the command bus can submit them."""
from collections import Counter, defaultdict
from datetime import date, timedelta
import hmac
from typing import get_args

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import or_, select, true
from sqlalchemy.orm import load_only

from apps.api import models as m
from apps.api.auth import department_person, purpose_key, require_permission
from apps.api.errors import Problem, require
from apps.api.serialization import json_array_rows
from apps.api.snapshots import snapshot_hash
from packages.contracts import schemas as s
from packages.domain.serialization import json_value
from packages.domain.time import LocalTimeUnresolved, aware, local_stamp
from packages.domain.validation import person_active_on

from . import leave_types
from .common import chunked_ids
from .score_check_parser import ScoreCheckParseError, prepare_score_check_file, spreadsheet_table

_REPLAY_PURPOSE = b'request-file-replay:v1'
_CLOCK = TypeAdapter(s.Clock)
_COLUMNS = TypeAdapter(list[s.RequestFileColumn])
_SUBJECT = 'Use your own short code or ask a coordinator to check the person.'
_DUPLICATE = 'This entry already exists or was previously submitted. Check its history.'
_STALE = 'The sheet, person or current entries changed. Review the file again.'


def read_file(data, filename, columns=None):
    try:
        prepared = prepare_score_check_file(data, filename)
    except ScoreCheckParseError as error:
        raise Problem(400, 'REQUEST_FILE_INVALID', 'Choose a readable XLSX, CSV or TSV file.') from error
    require(len(prepared.sheets) == 1, 'REQUEST_FILE_SHEET', 'Use one visible worksheet.')
    header, rows = spreadsheet_table(prepared, next(iter(prepared.sheets)))
    details = {'columns': [name if name in s.REQUEST_FILE_COLUMNS else '' for name in header]}
    if columns is not None:
        try:
            mapped = _COLUMNS.validate_json(columns)
        except ValidationError as error:
            raise Problem(422, 'REQUEST_FILE_COLUMNS', 'Choose one field per column.', details) from error
        require(len(mapped) == len(header) and all(header), 'REQUEST_FILE_COLUMNS', 'Check the column layout.', details=details)
        header = mapped
    require(len(header) == len(s.REQUEST_FILE_COLUMNS) and set(header) == set(s.REQUEST_FILE_COLUMNS),
            'REQUEST_FILE_COLUMNS', 'Use each request column once. Leave private notes and decisions out.', details=details)
    require(rows, 'REQUEST_FILE_EMPTY', 'Add at least one row.')
    return [(r['number'], None if r['problems'] or any(c >= len(header) for c in r['cells'])
             else {field: r['cells'].get(i, '') for i, field in enumerate(header)}) for r in rows]


def _people(db, actor, *, codes=(), ids=()):
    p = m.Person
    query = select(p.id, p.revision, p.display_name, p.short_code, p.active, p.inactive_from).where(
        department_person(actor.organisation_id, actor.department_id))
    if not actor.permits('coordinator'):
        query = query.where(p.id == actor.person_id)
    people = {}
    for batch in chunked_ids(set(codes or ids), db=db):
        where = p.id.in_(batch) if ids else or_(p.short_code.in_(batch), p.id == actor.person_id)
        people.update((person.id, person) for person in db.execute(query.where(where)))
    return people


def require_subjects(db, actor, ids):
    require(ids == _people(db, actor, ids=ids).keys(),
            'FORBIDDEN', 'These submissions are outside your current authority.', 403)


def _day(text):
    day = date.fromisoformat(text)
    if day.isoformat() != text or day.year in (1, 9999):
        raise ValueError
    return day


def _item(row, cells, person, types, zone):
    first, last = _day(cells['First day']), _day(cells['Last day'])
    kind, points, code = cells['Kind'], cells['Points'], cells['Leave type']
    start, end = cells['Start'], cells['End']
    if last < first or not person_active_on(person.active, person.inactive_from, last):
        raise ValueError
    if kind in get_args(s.RequestFileWishKind):
        if start or end or code or not (points.isascii() and points.isdigit()):
            raise ValueError
        value = s.StaffWishInput(person_id=person.id, kind=kind, first_day=first, last_day=last, points=int(points))
        payload = s.RequestFileWish(import_row_no=row, **value.model_dump(exclude_unset=True))
        return s.RequestFileItem(item_kind='wish.create', payload=payload)
    if points or bool(code) != (kind == 'leave') or start == '24:00':
        raise ValueError
    if kind == 'weekly_unavailable':
        pattern = s.AvailabilityPatternInput(person_id=person.id, weekdays=[first.weekday()], starts_on=first,
            ends_on=last + timedelta(days=1), start_time=start, end_time=end)
        payload = s.RequestFilePattern(import_row_no=row, **pattern.model_dump(exclude_unset=True))
        return s.RequestFileItem(item_kind='availability_pattern.propose', payload=payload)
    request = s.RequestFileRequest(person_id=person.id, import_row_no=row, kind=kind,
        leave_type_id=types[code]['id'] if code else None,
        start=local_stamp(first, _CLOCK.validate_python(start), zone),
        end=local_stamp(last, _CLOCK.validate_python(end), zone))
    return s.RequestFileItem(item_kind='request.create', payload=request)


def _key(value):
    if isinstance(value, (s.RequestFileRequest, s.LeaveInput, m.RequestRecord)):
        return value.person_id, value.kind, value.leave_type_id, aware(value.start), aware(value.end)
    if isinstance(value, (s.RequestFileWish, m.StaffWish)):
        return value.person_id, value.kind, value.first_day, value.last_day
    return (value.person_id, tuple(sorted(value.weekdays)), value.starts_on, value.ends_on,
            value.start_time, value.end_time)


def _entry_ref(key, department_id, entry):
    binding = snapshot_hash({'department': department_id, 'entry': json_value(_key(entry))})
    return hmac.digest(key, binding.encode(), 'sha256')


def _originals(db, actor, schema, model, batch):
    """Read the original subject from the immutable creation receipt, even after reassignment."""
    event, receipt = m.AuditEvent, m.CommandReceipt
    action = 'request.create' if model is m.RequestRecord else 'wish.create'
    edited = select(event.detail['receipt_id'].as_string()).select_from(model).join(
        event, (event.target_id == model.id) & (event.department_id == model.department_id)
    ).where(model.department_id == actor.department_id, model.revision > 1, event.action == action,
            event.detail['source_kind'].as_string() == 'import')
    # Expand each matching receipt once, projecting only the fields used for the comparison.
    rows = json_array_rows(db, receipt.result['rows'], 'submitted')
    saved = rows.c.value['record']
    fields = [k for k in schema.model_fields if k not in ('import_row_no', 'points')]
    query = select(*(saved[k].as_string().label(k) for k in fields)).select_from(receipt).join(rows, true()).where(
        receipt.department_id == actor.department_id, receipt.command_kind == 'bulk.apply', receipt.id.in_(edited),
        rows.c.value['results'][0]['authorization_command']['kind'].as_string() == action,
        saved['person_id'].as_string().in_(batch))
    for row in db.execute(query).mappings():
        if model is m.StaffWish:
            yield model(**{**row, 'first_day': _day(row['first_day']), 'last_day': _day(row['last_day'])})
        else:
            yield model(**row)


def _existing(db, actor, items, settings):
    """Check all statuses, including declined/withdrawn rows. A re-upload cannot undo a decision."""
    keys = set()
    key = purpose_key(settings, _REPLAY_PURPOSE)
    for schema, model, field in ((s.RequestFileRequest, m.RequestRecord, 'start'),
                                 (s.RequestFileWish, m.StaffWish, 'first_day'),
                                 (s.RequestFilePattern, m.AvailabilityPattern, 'starts_on')):
        entries = [item.payload for item in items if isinstance(item.payload, schema)]
        if not entries:
            continue
        dates = [getattr(entry, field) for entry in entries]
        fields = [getattr(model, key) for key in schema.model_fields if key != 'import_row_no']
        query = select(model).options(load_only(*fields)).where(model.department_id == actor.department_id,
            getattr(model, field).between(min(dates), max(dates)))
        if model is m.StaffWish:
            query = query.where(model.repeat.is_(None))
        originals = {_entry_ref(key, actor.department_id, entry): _key(entry) for entry in entries
                     if model is not m.AvailabilityPattern}
        for batch in chunked_ids({entry.person_id for entry in entries}, db=db):
            keys.update(_key(row) for row in db.scalars(query.where(model.person_id.in_(batch))))
            if model is not m.AvailabilityPattern:  # Weekly proposals have no edit command.
                # Both sides use the current key. No comparison token is persisted or exported.
                for row in _originals(db, actor, schema, model, batch):
                    ref = _entry_ref(key, actor.department_id, row)
                    if ref in originals:
                        keys.add(originals[ref])
    return keys


def _proof(key, actor, zone, person, item, leave_type):
    binding = snapshot_hash({'actor': actor.identity_id, 'subject': actor.person_id, 'department': actor.department_id,
        'zone': zone, 'revision': person.revision, 'code': person.short_code, 'person': person.display_name,
        'active': person.active, 'inactive_from': str(person.inactive_from),
        'leave_type': leave_type, 'item': item.model_dump(mode='json')})
    return hmac.digest(key, binding.encode(), 'sha256').hex()


def review(db, actor, rows, settings):
    from .bulk_settings import limits
    require_permission(actor, 'request.create')
    maximum = limits(db, actor, settings)['bulk_max_items']
    require(len(rows) <= maximum, 'BULK_ITEM_LIMIT', f'Choose at most {maximum} rows.')
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    people = _people(db, actor, codes={c['Person'] for _, c in rows if c and len(c['Person']) <= m.Person.short_code.type.length})
    index = defaultdict(list)
    for person in people.values():
        if person.short_code:
            index[person.short_code].append(person)
    types = {t['short_code']: t for t in leave_types.catalogue(db, actor.department_id, active_only=True)}
    key = purpose_key(settings, b'request-file-v1')
    result = []
    for number, cells in rows:
        row = s.RequestFileRow(row=number)
        result.append(row)
        if cells is None:
            row.problem = 'Remove formulas, errors and extra cells.'
            continue
        code = cells['Person']
        matches = index.get(code, [])
        person = people.get(actor.person_id) if code == 'me' else matches[0] if len(matches) == 1 else None
        if not person:
            row.problem = _SUBJECT
            continue
        try:
            item = _item(number, cells, person, types, zone)
        except LocalTimeUnresolved:
            row.problem = 'The clock changes at this time. Choose the exact time in the portal.'
        except KeyError:
            row.problem = 'Choose an active leave type by short code.'
        except (ValueError, OverflowError):
            row.problem = 'Check the kind, active dates, times and points for this row.'
        else:
            typ = types.get(cells['Leave type'])
            row.person, row.item, row.leave_type = person.display_name, item, typ['name'] if typ else None
            row.fingerprint = _proof(key, actor, zone, person, item, typ)
    items = [row.item for row in result if row.item]
    existing = _existing(db, actor, items, settings)
    counts = Counter(_key(item.payload) for item in items)
    for row in result:
        if row.item:
            entry = _key(row.item.payload)
            if entry in existing or counts[entry] > 1:
                row.problem = _DUPLICATE if entry in existing else 'Repeated row in this file.'
                row.item = row.fingerprint = None
    return s.RequestFileReview(timezone=zone, rows=result)


def prepare(db, actor, value, settings):
    """Re-authorize and bind selected additions before the bulk trial and again under the writer lock."""
    require_permission(actor, 'request.create')
    # The shared audit and Undo reason is public to reviewers. It must never copy a portal note.
    value.reason = 'Submitted reviewed spreadsheet entries'
    sources = value.request_import
    require(len(sources) == len(value.items) == len({source.row for source in sources})
            and not (value.item_kind or value.common or value.changes or value.selection or value.source_selection
                     or value.resolutions or value.apply_ready_only or value.staged_id or value.undo_of)
            and value.only is None and value.leave_import_retractions is None
            and all(i.item_kind in get_args(s.RequestFileCommand)
                    and not (i.kind or i.target_id or i.expected_revision or i.changes) for i in value.items),
            'REQUEST_FILE_ADD_ONLY', 'Select only the new entries you reviewed.')
    items = []
    for raw in value.items:
        fields = dict(raw.payload)
        if raw.item_kind == 'request.create':
            fields.pop('private_reason', None)
        items.append(s.RequestFileItem(item_kind=raw.item_kind, payload=fields))
    people = _people(db, actor, ids={item.payload.person_id for item in items})
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    types = {t['id']: t for t in leave_types.catalogue(db, actor.department_id, active_only=True)}
    key = purpose_key(settings, b'request-file-v1')
    seen = set()
    for item, source in zip(items, sources, strict=True):
        person = people.get(item.payload.person_id)
        typ = types.get(getattr(item.payload, 'leave_type_id', None))
        require(person and source.row == item.payload.import_row_no
                and hmac.compare_digest(source.fingerprint, _proof(key, actor, zone, person, item, typ))
                and _key(item.payload) not in seen, 'STALE_PREVIEW', _STALE, 409)
        seen.add(_key(item.payload))
    require(not seen.intersection(_existing(db, actor, items, settings)), 'STALE_PREVIEW', _STALE, 409)
    # The set check above includes all statuses and all selected rows. Dispatch can reuse
    # this exact result in the same transaction, even before the new rows are flushed.
    db.info['reviewed_request_keys'] = seen
    for raw, item, source in zip(value.items, items, sources, strict=True):
        payload = item.payload.model_dump(mode='json')
        if item.item_kind == 'request.create':
            payload.update(private_reason=raw.payload.get('private_reason'), source_kind='import',
                           source_ref=f'request-file:{source.fingerprint}')
            s.LeaveInput.model_validate(payload)
        raw.payload = payload


def require_checked_request(db, value):
    batch = db.info['bulk']
    if 'remaining_requests' not in batch:
        batch['remaining_requests'] = db.info['reviewed_request_keys'].copy()
    entry = _key(value)
    require(entry in batch['remaining_requests'], 'STALE_PREVIEW', _STALE, 409)
    batch['remaining_requests'].remove(entry)

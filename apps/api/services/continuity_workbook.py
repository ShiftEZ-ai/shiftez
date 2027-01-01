"""A published rota with two editable columns. The workbook only proposes changes.

Resolve the upload's publication hint under the actor's scope, then reconstruct the
issued rows independently. Permission, eligibility and reconciliation with the live
rota remain with the caller. Never apply a review with unresolved problems.
"""
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import TypeAdapter

from apps.api.snapshots import snapshot_hash
from packages.contracts.schemas import Name, ScheduleExportPublished
from packages.domain.schedule_export import COLUMNS, SHEET, presence_rows, tabular_xlsx
from packages.domain.schedule_facts import shift_state
from packages.domain.time import aware

from . import score_check_parser as parser
from .staff_import import candidate_ids, distinct_person_labels, match_key

_FORMAT = 'Reference v1'
_FIXED = ('Start', 'End', 'Duty', 'Location', 'Services', 'Status', 'Assigned')
_INPUTS = {'Covering': (), 'Action': ('Replace', 'Absent', 'Extra')}
_ACTIONS = {choice.casefold() for choice in _INPUTS['Action']}
_NAME_LENGTH = TypeAdapter(Name).json_schema()['maxLength']
_HEADERS = (*_FIXED, *_INPUTS)
_REFERENCE = len(_HEADERS)
_SIZE = 'Choose a smaller rota so the edited workbook can be read back.'


@dataclass(frozen=True, slots=True)
class _Row:
    reference: str
    shift_id: str
    assignment_id: str | None
    person_id: str | None
    start: datetime
    end: datetime
    fixed: tuple[str, ...] = field(repr=False)
    locked: bool


@dataclass(frozen=True, slots=True)
class RotaSource:
    publication_id: str
    sequence: int
    rows: tuple[_Row, ...] = field(repr=False)


@dataclass(frozen=True, slots=True)
class PreparedWorkbook:
    publication_id: str
    sequence: int
    rows: list[dict] = field(repr=False)


@dataclass(frozen=True, slots=True)
class Edit:
    row: int
    reference: str
    action: Literal['replace', 'absent', 'extra']
    shift_id: str
    assignment_id: str | None
    person_id: str | None
    covering_id: str | None
    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class Problem:
    row: int | None
    code: str
    message: str


@dataclass(frozen=True, slots=True)
class WorkbookReview:
    edits: tuple[Edit, ...]
    problems: tuple[Problem, ...]


def _local(stamp):
    # Keep the offset visible across repeated hours. Never convert this display back to an instant.
    return datetime.fromisoformat(stamp).isoformat(' ', timespec='minutes')


def _label(value):
    value = value.strip()
    return "'" + value if value.startswith('=') else value


def rota_source(source: ScheduleExportPublished, shifts, people, locations, services, timezone: str, *,
                short_codes: dict[str, str | None] | None = None) -> RotaSource:
    """Supply names and permitted short codes across the authorised roster, not just one session."""
    labels = distinct_person_labels(people, short_codes)
    rows = []
    seen = set()
    # current and in_force_until may change after issue, even though this publication did not.
    version = (_FORMAT, source.id, source.sequence, timezone)
    for shift in shifts:
        sid = shift['id']
        if shift['publication_id'] != source.id or sid in seen:
            raise ValueError('Expected unique sessions from one publication.')
        seen.add(sid)
        participants = {p['person_id']: p for p in shift['participants']}
        if len(participants) != len(shift['participants']):
            raise ValueError('The session has duplicate participants.')
        # Live absence and overlap flags are not facts about the issued assignment.
        shift = {**shift, 'absence_reports': (), 'double_booking_conflicts': ()}
        closed = shift_state(shift) in ('closed', 'cancelled')
        session = (aware(shift['start']), aware(shift['end']))
        for projected in presence_rows([shift], people, locations, services, timezone, include_coverage=False):
            cells = dict(zip(COLUMNS, projected.cells, strict=False))
            # The schedule projection has one line per presence interval. An edit is for a whole assignment.
            if cells['Presence interval'] not in ('', 1):
                continue
            pid = projected.person_key[1] or None
            part = participants.get(pid)
            aid = part['id'] if part else None
            first = cells['Reserved start'] or cells['Session start']
            last = cells['Reserved end'] or cells['Session end']
            start, end = aware(first), aware(last)
            status = cells['Status']
            partial = (start, end) != session or bool(part and part.get('segments'))
            if pid in people and pid not in labels:
                status = 'Ambiguous name'
            elif partial:
                status = 'Partial duty'
            locked = closed or partial or bool(shift.get('locked')) or bool(pid and pid not in labels)
            if locked:
                status += ' · Read only'
            fixed = (_local(first), _local(last), cells['Duty'], cells['Location'],
                     cells['Services'], status, labels.get(pid, cells['Person']))
            identity = [version, sid, aid, pid, *(dt.isoformat() for dt in (*session, start, end))]
            ref = 'R-' + snapshot_hash(identity)[:24]
            rows.append(_Row(ref, sid, aid, pid, start, end, tuple(map(_label, fixed)), locked))
    if len({row.reference for row in rows}) != len(rows):
        raise ValueError('The published rota contains duplicate references.')
    rows.sort(key=lambda r: (r.start, r.shift_id, r.reference))
    return RotaSource(source.id, source.sequence, tuple(rows))


def build_workbook(expected: RotaSource) -> bytes:
    """Reserve both input cells in every row, even when the download has no edits yet."""
    if not expected.rows:
        raise ValueError('There are no sessions to download.')
    count = len(expected.rows) + 1
    if count > parser.MAX_ROWS or count * (_REFERENCE + 1) > parser.MAX_CELLS:
        raise ValueError(_SIZE)
    header = (*_HEADERS, f'{_FORMAT} / {expected.sequence} / {expected.publication_id}')
    table = [header]
    locked = set()
    for number, row in enumerate(expected.rows, 2):
        if row.locked:
            locked.add(number)
        table.append((*row.fixed, '', '', row.reference))
    data = tabular_xlsx([(SHEET, table)], editable=_INPUTS, locked_rows=locked)
    # Reserve a full name or any pasted Assigned label (even '&' expands to five bytes)
    # and the longest action on every editable row at the same time.
    unlocked = len(expected.rows) - len(locked)
    action_size = max(map(len, _ACTIONS))
    covering_size = max(_NAME_LENGTH, max(len(row.fixed[-1]) for row in expected.rows))
    room = unlocked * (5 * covering_size + action_size)
    chars = sum(len(value) for row in table for value in row) + unlocked * (covering_size + action_size)
    # Size depends on escaping, UTF-8 and compression, not just row counts. Use the actual
    # extractor so that even unusual labels cannot produce a file that fails its first read.
    try:
        parser.check_workbook_room(data, extra_bytes=room, total_chars=chars)
        check = prepare_workbook(data)
    except ValueError as exc:
        raise ValueError(_SIZE) from exc
    for original, parsed in zip(expected.rows, check.rows, strict=True):
        if parsed['problems'] or _fixed(parsed['cells']) != original.fixed:
            raise ValueError('A published label cannot be represented in the workbook.')
    return data


def prepare_workbook(data: bytes) -> PreparedWorkbook:
    """Bounded extraction. The returned ID and sequence are untrusted lookup hints only."""
    prepared = parser.prepare_score_check_file(data, 'rota.xlsx', flat_table=True)
    if set(prepared.sheets) != {SHEET}:
        raise ValueError('Keep just the original Schedule sheet.')
    header, rows = parser.spreadsheet_table(prepared, SHEET)
    if tuple(header[:-1]) != _HEADERS or not rows or (1, 1) not in prepared.sheets[SHEET]:
        raise ValueError('Keep the original header and at least one published row.')
    try:
        version, sequence, publication_id = header[-1].split(' / ')
        if (version != _FORMAT or str(UUID(publication_id)) != publication_id
                or not sequence.isascii() or not sequence.isdecimal() or sequence.startswith('0')
                or len(sequence) > 10):
            raise ValueError
    except ValueError as exc:
        raise ValueError('Keep the original publication reference and version.') from exc
    return PreparedWorkbook(publication_id, int(sequence), rows)


def _fixed(cells):
    return tuple(cells.get(index, '') for index in range(len(_FIXED)))


def _proposal(line, original, duplicates, index):
    number = line['number']
    cells = line['cells']

    def problem(code, message):
        return Problem(number, code, message)

    if line['problems']:
        return problem('invalid_cell', 'Replace formulas and cell errors with values.')
    if max(cells) > _REFERENCE:
        return problem('unsupported_column', 'Only Covering and Action can be edited.')
    if original is None:
        return problem('unknown_reference', 'Restore the original reference for this published row.')
    if original.reference in duplicates:
        return problem('duplicate_reference', 'Keep only one row for this reference.')
    if _fixed(cells) != original.fixed:
        return problem('changed_source', 'Restore the published cells. Only Covering and Action can be edited.')
    covering = cells.get(len(_FIXED), '')
    action = cells.get(len(_FIXED) + 1, '').casefold()
    if not covering and not action:
        return None
    if original.locked:
        return problem('read_only', 'This row is read only. Review the duty in ShiftEZ.')
    if action not in _ACTIONS:
        return problem('unsupported_action', 'Choose Replace, Absent or Extra.')
    if action != 'extra' and not original.assignment_id:
        return problem('unassigned', 'Choose Extra to cover an unassigned session.')
    covering_id = None
    if action == 'absent':
        if covering:
            return problem('unexpected_cover', 'Leave Covering empty for Absent or choose Replace.')
    else:
        if not covering:
            return problem('missing_cover', 'Enter a covering name or short code.')
        matches = index.get(match_key(covering))
        if not matches:
            return problem('unknown_person', 'Check the covering name or short code.')
        if len(matches) != 1:
            return problem('ambiguous_person', 'More than one match. Use a unique short code.')
        covering_id, = matches
        if covering_id == original.person_id:
            return problem('same_person', 'Choose a different person for cover.')
    # Extra adds cover to the session. It never replaces the person on the selected row.
    return Edit(number, original.reference, action, original.shift_id,
                None if action == 'extra' else original.assignment_id,
                None if action == 'extra' else original.person_id, covering_id, original.start, original.end)


def read_workbook(data: bytes | PreparedWorkbook, expected: RotaSource, *,
                  candidates: dict[str, tuple[str, str | None]]) -> WorkbookReview:
    """Return proposed edits and row problems, without treating blank or omitted rows as deletions."""
    try:
        upload = prepare_workbook(data) if isinstance(data, bytes) else data
    except ValueError as exc:
        return WorkbookReview((), (Problem(None, 'invalid_workbook', str(exc)),))
    if (upload.publication_id, upload.sequence) != (expected.publication_id, expected.sequence):
        return WorkbookReview((), (Problem(None, 'wrong_publication', 'Check the original publication and version.'),))
    by_ref = {row.reference: row for row in expected.rows}
    counts = Counter(row['cells'].get(_REFERENCE) for row in upload.rows)
    duplicates = {ref for ref, count in counts.items() if count > 1}
    assigned = {row.person_id: row.fixed[-1] for row in expected.rows if row.person_id}
    index = candidate_ids(candidates, labels=assigned)
    edits, problems = [], []
    for line in upload.rows:
        proposal = _proposal(line, by_ref.get(line['cells'].get(_REFERENCE)), duplicates, index)
        if isinstance(proposal, Problem):
            problems.append(proposal)
        elif proposal:
            edits.append(proposal)
    return WorkbookReview(tuple(edits), tuple(problems))

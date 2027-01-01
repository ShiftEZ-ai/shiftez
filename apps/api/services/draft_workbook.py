"""A draft month grid. Only the caller's current, scoped snapshot can identify a slot.

The file is a proposed diff, never a source of permissions, roles or duty times.
Rebuild the source under the same access and revision checks at review and apply.
"""
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
import re
from typing import Literal
from zoneinfo import ZoneInfo

from apps.api.snapshots import snapshot_hash
from packages.contracts.draft_grid import DRAFT_GRID_MAX_DAYS, DRAFT_GRID_REMOVE as REMOVE
from packages.contracts.schemas import (
    MAX_DB_INT, MAX_SHIFT_PARTICIPANTS, SCHEDULE_EXPORT_MAX_SHIFTS, ScheduleExportDraft, valid_timezone,
)
from packages.domain.capacity_absence import has_capacity_evidence
from packages.domain.recurrence import usual_assignee_fixed
from packages.domain.schedule_export import tabular_xlsx
from packages.domain.schedule_facts import shift_state
from packages.domain.serialization import json_value
from packages.domain.supervision_teams import shown_role
from packages.domain.time import aware
from packages.domain.xlsx import xlsx_column

from .score_check_parser import (
    MAX_CELLS, MAX_ROWS, PreparedScoreCheckFile, ScoreCheckParseError, check_workbook_room, prepare_score_check_file,
)
from .staff_import import candidate_ids, distinct_person_labels, match_key
from .staffing import fill_slot

GRID = 'Assignments'
STAFF = 'Staff'
INFO = 'Draft'
SHEETS = frozenset((GRID, STAFF, INFO))
WRONG_SHEETS = 'Keep only the original draft workbook sheets.'
OPEN = '[OPEN]'
HEAD = ('Duty', 'Location', 'Services', 'Local hours', 'Session', 'Place', 'Details', 'Reference')
INFO_FIELDS = ('Draft ID', 'Revision', 'Time zone', 'First date', 'Last date', 'Staff reference')


@dataclass(frozen=True)
class Slot:
    shift_id: str
    assignment_id: str | None
    person_id: str | None
    start: datetime
    end: datetime
    segments: tuple[tuple[datetime, datetime], ...]
    overtime: bool


@dataclass(frozen=True)
class GridRow:
    fields: tuple[str, ...]
    locked: bool
    slots: dict[str, Slot]


@dataclass(frozen=True)
class DraftSource:
    source: ScheduleExportDraft
    dates: tuple[str, ...]
    rows: dict[str, GridRow] = field(repr=False)
    labels: dict[str, str] = field(repr=False)
    matches: dict[str, set[str]] = field(repr=False)
    info: tuple[tuple[str, str], ...]
    staff: tuple[tuple[str, ...], ...] = field(repr=False)


@dataclass(frozen=True)
class PreparedWorkbook:
    source: ScheduleExportDraft
    starts_on: date
    ends_on: date
    upload: PreparedScoreCheckFile = field(repr=False)


@dataclass(frozen=True)
class AssignmentEdit(Slot):
    row: int
    cell_ref: str
    reference: str
    action: Literal['add', 'replace', 'remove']
    covering_id: str | None


@dataclass(frozen=True)
class Problem:
    code: str
    message: str
    cell_ref: str | None = None


@dataclass(frozen=True)
class WorkbookReview:
    edits: tuple[AssignmentEdit, ...]
    problems: tuple[Problem, ...]


def _directory(candidates):
    labels = distinct_person_labels(
        {pid: name for pid, (name, _) in candidates.items()},
        {pid: code for pid, (_, code) in candidates.items()},
    )
    matches = candidate_ids(candidates, labels=labels)
    if any(match_key(token) in matches for token in (OPEN, REMOVE)):
        raise ValueError('A staff label conflicts with a reserved workbook instruction')
    # Every Staff label must resolve on paste. Even a unique name can be someone else's short code.
    if labels.keys() != candidates.keys() or any(len(matches[match_key(label)]) != 1 for label in labels.values()):
        raise ValueError('Resolve conflicting staff names and short codes before exporting')
    staff = [('Assignment label', 'Name', 'Short code')]
    for pid in sorted(labels, key=labels.get):
        name, code = candidates[pid]
        staff.append((labels[pid], name, code or ''))
    return labels, matches, tuple(staff)


def _hours(slot, day, zone):
    def clock(value):
        local = value.astimezone(zone)
        offset = (local.date() - day).days
        # Distinguish both occurrences of a repeated wall time without widening ordinary rows.
        repeated = local.utcoffset() != local.replace(fold=1 - local.fold).utcoffset()
        time = local.strftime('%H:%M %z' if repeated else '%H:%M')
        return time + (f' (+{offset})' if offset else '')

    return ', '.join(f'{clock(a)}–{clock(b)}' for a, b in slot.segments or ((slot.start, slot.end),))


def _restrictions(shift, person, supervisors, labels):
    reasons = []
    pid = person['person_id']
    if person.get('fixed') or usual_assignee_fixed(shift, pid):
        reasons.append('Fixed')
    if person.get('team_lead'):
        reasons.append('Team lead')
    roles = {shown_role(person), person.get('participation')}
    if pid in supervisors or 'supervisor' in roles:
        reasons.append('Supervisor')
    if supervisor := person.get('supervisor_person_id'):
        reasons.append(f'Supervised by {labels[supervisor]}')
    elif 'trainee' in roles:
        reasons.append('Trainee')
    return reasons


def _slot(shift, person):
    place = fill_slot(shift, person)
    segments = tuple((aware(s['start']), aware(s['end'])) for s in place['segments'])
    return Slot(shift['id'], person.get('id'), person.get('person_id'), aware(place['start']),
                aware(place['end']), segments, place['overtime'])


def _grid(source, shifts, labels, locations, services, zone, dates, scope_ref):
    groups = defaultdict(dict)
    occurrences = Counter()
    seen_shifts, seen_assignments = set(), set()
    for shift in sorted(shifts, key=lambda s: (aware(s['start']), s['id'])):
        sid = shift['id']
        day = aware(shift['start']).astimezone(zone).date()
        if shift.get('workspace_id') != source.id or sid in seen_shifts or not sid or day.isoformat() not in dates:
            raise ValueError('Expected unique sessions starting inside this draft period')
        seen_shifts.add(sid)
        service_ids = tuple(sorted(shift['service_ids']))
        if shift['location_id'] not in locations or not set(service_ids) <= services.keys():
            raise ValueError('Expected scoped location and service labels for every duty')
        duty = (shift['type_snapshot']['name'], locations[shift['location_id']],
                ' · '.join(sorted(services[k] for k in service_ids)))
        session = _slot(shift, {})
        key = (shift['assignment_type_id'], shift['location_id'], service_ids, _hours(session, day, zone))
        visible = (*duty, key[-1])
        occurrences[day, visible] += 1
        number = str(occurrences[day, visible])
        people = sorted(shift['participants'], key=lambda p: p['id'])
        assigned = {p['person_id'] for p in people}
        supervisors = {p['supervisor_person_id'] for p in people if p.get('supervisor_person_id')}
        if len(assigned) != len(people) or not assigned <= labels.keys() or not supervisors <= assigned:
            raise ValueError('Expected unique assignments with known staff and supervisors')
        restrictions = []
        state = shift_state(shift)
        if state in ('closed', 'cancelled'):
            restrictions.append(state.capitalize())
        if shift['locked']:
            restrictions.append('Locked')
        if has_capacity_evidence(shift):
            restrictions.append('Capacity controls')
        # A single addition per editable session. Keep empty, closed sessions as context.
        if not people or (not restrictions and len(people) < MAX_SHIFT_PARTICIPANTS):
            people.append({})
        for index, person in enumerate(people, 1):
            if person:
                aid = person['id']
                if not aid or aid in seen_assignments or person.get('shift_id') != sid:
                    raise ValueError('Expected unique assignments attached to their own session')
                seen_assignments.add(aid)
            slot = _slot(shift, person) if person else session
            reasons = restrictions + (_restrictions(shift, person, supervisors, labels) if person else [])
            details = ['Read only', *reasons] if reasons else []
            if person.get('overtime'):
                details.append('Overtime')
            place = str(index) if person else ('—' if reasons else 'Add')
            fields = (*duty, _hours(slot, day, zone), number, place, ' · '.join(details))
            groups[fields, key, bool(reasons)][day.isoformat()] = slot
        if len(groups) >= MAX_ROWS or len(seen_assignments) > MAX_CELLS:
            raise ValueError('Choose a smaller draft period')

    def order(group):
        fields, key, _ = group
        *_, number, place, _ = fields
        return fields[:3], key[-1], int(number), int(place) if place.isdigit() else MAX_SHIFT_PARTICIPANTS + 1

    rows = {}
    for fields, key, locked in sorted(groups, key=order):
        slots = groups[fields, key, locked]
        # Bind every row to the full export scope, including empty days, and exact assignment instants.
        ids = json_value({day: vars(slot) for day, slot in slots.items()})
        ref = 'D-' + snapshot_hash([scope_ref, key, fields, ids])[:24]
        if ref in rows:
            raise ValueError('Draft row references are ambiguous')
        rows[ref] = GridRow(fields, locked, slots)
    return rows


def _dates(starts_on, ends_on):
    span = (ends_on - starts_on).days
    if not 1 <= span <= DRAFT_GRID_MAX_DAYS:
        raise ValueError(f'Choose a draft and up to {DRAFT_GRID_MAX_DAYS} days')
    return tuple((starts_on + timedelta(days=i)).isoformat() for i in range(span))


def _info(source, dates, timezone, staff_ref):
    values = (source.id, str(source.revision), timezone, dates[0], dates[-1], staff_ref)
    return (
        ('Draft grid', 'Version 1'),
        *zip(INFO_FIELDS, values, strict=True),
        ('Assign', f'Use a Staff label or unique name or short code. Replace {OPEN} to add.'),
        ('Remove', f'Type {REMOVE} to remove. Clearing a name never removes it.'),
        ('Review', 'Leave read-only cells as they are. Review changes in the draft before applying.'),
    )


def draft_source(source: ScheduleExportDraft, shifts, candidates: dict[str, tuple[str, str | None]],
                 locations, services, timezone: str, *, starts_on: date, ends_on: date) -> DraftSource:
    """Use projected workspace_shifts and scoped labels. Select by local session start, end exclusive."""
    if not isinstance(source, ScheduleExportDraft):
        raise ValueError('Choose a draft')
    dates = _dates(starts_on, ends_on)
    if not 1 <= len(shifts) <= SCHEDULE_EXPORT_MAX_SHIFTS or len(candidates) >= MAX_ROWS:
        raise ValueError('Select a nonempty draft within the schedule and staff export limits')
    labels, matches, staff = _directory(candidates)
    info = _info(source, dates, timezone, snapshot_hash(candidates))
    rows = _grid(source, shifts, labels, locations, services, ZoneInfo(timezone), dates, snapshot_hash(info))
    return DraftSource(source, dates, rows, labels, matches, info, staff)


def build_workbook(expected: DraftSource) -> bytes:
    grid = [(*HEAD, *expected.dates)]
    locked = set()
    for ref, row in expected.rows.items():
        if row.locked:
            locked.add(len(grid) + 1)
        values = {day: expected.labels[s.person_id] if s.person_id else OPEN for day, s in row.slots.items()}
        grid.append((*row.fields, ref, *(values.get(day) for day in expected.dates)))
    tables = [(GRID, grid), (STAFF, expected.staff), (INFO, expected.info)]
    data = tabular_xlsx(tables, editable=dict.fromkeys(expected.dates, ()), locked_rows=locked,
                        freeze_columns=2, hidden_columns=(HEAD[-1],))
    # Allow every editable place to hold any Staff label, name or code, even if every character is '&'.
    longest = max(len(REMOVE), max((len(value) for row in expected.staff[1:] for value in row), default=0))
    reserve = sum(len(row.slots) for row in expected.rows.values() if not row.locked) * longest
    chars = sum(len(value) for _, table in tables for line in table for value in line if value)
    check_workbook_room(data, extra_bytes=5 * reserve, total_chars=chars + reserve)
    # Enforce actual ZIP, text and sheet limits, including escaped labels, on the download too.
    check = read_workbook(prepare_workbook(data), expected)
    if check.problems or check.edits:
        raise ValueError(check.problems[0].message if check.problems else 'Could not preserve draft labels')
    return data


def _cells(rows):
    return {(r, c): value for r, row in enumerate(rows, 1) for c, value in enumerate(row, 1) if value}


def _parse(data):
    return prepare_score_check_file(data, 'draft.xlsx', flat_table=True)


def _has_header(grid, dates):
    return {c: value for (r, c), value in grid.items() if r == 1} == dict(enumerate((*HEAD, *dates), 1))


def prepare_workbook(data: bytes) -> PreparedWorkbook:
    """Extract untrusted lookup hints. Rebuild the authorised draft for read_workbook, end exclusive."""
    upload = _parse(data)
    if upload.sheets.keys() != SHEETS:
        raise ValueError(WRONG_SHEETS)
    info = upload.sheets[INFO]
    try:
        if any(p['cell_ref'].startswith(f'{INFO}!') for p in upload.unparsed):
            raise ValueError
        draft_id, revision, timezone, first, last, staff_ref = (
            info[row, 2] for row, _ in enumerate(INFO_FIELDS, 2)
        )
        if not revision.isascii() or not revision.isdecimal() or len(revision) > len(str(MAX_DB_INT)):
            raise ValueError
        source = ScheduleExportDraft(kind='draft', id=draft_id, revision=int(revision))
        if source.revision > MAX_DB_INT or not re.fullmatch('[0-9a-f]{64}', staff_ref):
            raise ValueError
        starts_on = date.fromisoformat(first)
        ends_on = date.fromisoformat(last) + timedelta(days=1)
        dates = _dates(starts_on, ends_on)
        if info != _cells(_info(source, dates, valid_timezone(timezone), staff_ref)):
            raise ValueError
        if not _has_header(upload.sheets[GRID], dates):
            raise ValueError
    except (KeyError, ValueError, OverflowError) as exc:
        raise ValueError('Keep the original draft details, revision and dates.') from exc
    return PreparedWorkbook(source, starts_on, ends_on, upload)


def _proposal(slot, value, expected, *, number, cell, reference, locked):
    pid = slot.person_id
    if value == (expected.labels[pid] if pid else OPEN) or (not pid and not value):
        return None
    if locked:
        return Problem('read_only', 'Restore this read-only assignment. Review it in the draft.', cell)
    if not value:
        return Problem('blank_assignment', f'Restore the assignment or type {REMOVE} to remove it.', cell)
    if value == REMOVE:
        if not pid:
            return Problem('already_open', 'There is no assignment to remove.', cell)
        covering = None
        action = 'remove'
    else:
        matches = expected.matches.get(match_key(value))
        if not matches:
            return Problem('unknown_person', 'Use a name or short code from Staff.', cell)
        if len(matches) != 1:
            return Problem('ambiguous_person', 'Use a unique short code or the full assignment label.', cell)
        covering, = matches
        if covering == pid:
            return None
        action = 'replace' if pid else 'add'
    return AssignmentEdit(**vars(slot), row=number, cell_ref=cell, reference=reference, action=action,
                          covering_id=covering)


def read_workbook(data: bytes | PreparedWorkbook, expected: DraftSource) -> WorkbookReview:
    """Compare with the authoritative grid. Never release a partial batch from an invalid file."""
    def reject(code, message, cell=None):
        return WorkbookReview((), (Problem(code, message, cell),))

    try:
        upload = _parse(data) if isinstance(data, bytes) else data.upload
    except ScoreCheckParseError as exc:
        return reject('invalid_workbook', str(exc))
    if upload.unparsed:
        return WorkbookReview((), tuple(Problem('invalid_cell', p['reason'], p['cell_ref']) for p in upload.unparsed))
    if upload.sheets.keys() != SHEETS:
        return reject('wrong_sheets', WRONG_SHEETS)
    if upload.sheets[INFO] != _cells(expected.info):
        return reject('wrong_draft', 'Check the original draft, revision, staff and dates.')
    if upload.sheets[STAFF] != _cells(expected.staff):
        return reject('changed_staff', 'Restore the Staff sheet. Edit only the assignment grid.')
    grid = upload.sheets[GRID]
    if not _has_header(grid, expected.dates):
        return reject('changed_header', 'Restore the original columns and dates.')
    refs = [grid.get((r, len(HEAD))) for r in range(2, len(expected.rows) + 2)]
    if set(refs) != expected.rows.keys():
        return reject('wrong_slots', 'Keep every original duty row and reference exactly once.')

    width = len(HEAD) + len(expected.dates)
    if any(r > len(expected.rows) + 1 or c > width for r, c in grid):
        return reject('outside_grid', 'Remove extra rows or columns.')

    edits, problems = [], []
    assigned = {(slot.shift_id, slot.person_id) for row in expected.rows.values()
                for slot in row.slots.values() if slot.person_id}
    for number, ref in enumerate(refs, 2):
        row = expected.rows[ref]
        if any(grid.get((number, c), '') != text for c, text in enumerate(row.fields, 1)):
            return reject('changed_duty', 'Restore the original duty and place details.', f'{GRID}!A{number}')
        for col, day in enumerate(expected.dates, len(HEAD) + 1):
            value = grid.get((number, col), '')
            slot = row.slots.get(day)
            if not slot and not value:
                continue
            cell = f'{GRID}!{xlsx_column(col)}{number}'
            if not slot:
                problems.append(Problem('no_session', 'Choose a date with an existing duty.', cell))
                continue
            proposal = _proposal(slot, value, expected, number=number, cell=cell, reference=f'{ref}/{day}',
                                 locked=row.locked)
            if isinstance(proposal, Problem):
                problems.append(proposal)
            elif proposal:
                key = (proposal.shift_id, proposal.covering_id)
                if proposal.covering_id and key in assigned:
                    problems.append(Problem('duplicate_person', 'This person already has a place on the duty.', cell))
                else:
                    assigned.add(key)
                    edits.append(proposal)
    return WorkbookReview(() if problems else tuple(edits), tuple(problems))

"""A reviewed draft workbook becomes one revision-bound, atomic planning batch."""
from collections import defaultdict
from dataclasses import dataclass, field, replace
from types import SimpleNamespace

from fastapi import Response
from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import refuse_support_change, require_permission
from apps.api.change_snapshots import materialize_before_snapshot
from apps.api.errors import Problem, require
from apps.api.snapshots import project_draft_type_labels, snapshot_hash, workspace_shifts
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA
from packages.domain.time import aware

from . import bulk, continuity, draft_workbook as book, planning, planning_groups, schedule, schedule_export as export
from .common import neutral_rota_name
from .workspace_access import access_record

RECOVER = ('The draft or its staff changed. Keep your edited file, download the current draft and '
           'copy across only the edits you still want. Review the new file before applying.')
REVIEW_AGAIN = 'The draft changed. Keep your edited file and preview it again against the current draft.'


@dataclass(frozen=True)
class Grid:
    workspace: m.Workspace
    zone: str
    expected: book.DraftSource
    shifts: dict[str, dict] = field(repr=False)
    parsed: book.WorkbookReview | None = field(default=None, repr=False)
    unchanged: int = 0

    def stamp(self):
        # The directory includes exact staff IDs and codes. Row references bind the original places and hours.
        return snapshot_hash([self.expected.info, sorted(self.expected.rows)])


def _load(db, actor, value: s.DraftGridInput, *, prepared: book.PreparedWorkbook | None = None):
    from apps.api.commands import require_workspace_command
    refuse_support_change(actor)
    require_permission(actor, 'planning.draft')
    department = db.get(m.Department, actor.department_id)
    require(department and department.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    source = value.source
    workspace = export._workspace(db, actor, source.id)
    require(planning_groups.may_edit(db, actor, workspace), 'FORBIDDEN', 'You cannot edit this draft.', 403)
    require_workspace_command(db, actor, s.Command(kind='shift.update', target_id=source.id))
    planning.require_open_draft(workspace)
    stale = source.revision != workspace.revision
    if stale:
        require(prepared is not None, 'STALE_REVISION',
                REVIEW_AGAIN if isinstance(value, s.DraftGridMerge) else 'Reload the draft before downloading.', 409)
        require(source.revision < workspace.revision, 'STALE_REVISION', RECOVER, 409)
        source = source.model_copy(update={'revision': workspace.revision})
    zone = schedule.zone_of(db, actor.department_id)
    first, last, window = export._scope(workspace.starts_on, workspace.ends_on, value.range, zone)
    # Other schedule exports include duties continuing from the previous day. Each draft duty belongs to one grid.
    projected = export._draft_shifts(db, workspace, window, None, include_coverage=True)
    shifts = [row for row in projected if aware(row['start']) >= window[0]]
    candidates = continuity._candidates(db, actor, SimpleNamespace(starts_on=first, ends_on=last))

    def build(version, rows, labels):
        _, locations, services = labels
        return book.draft_source(version, rows, candidates, locations, services, zone, starts_on=first, ends_on=last)

    labels = export._labels(db, actor, shifts, None)
    try:
        expected = build(source, shifts, labels)
        parsed = None
        unchanged = 0
        if prepared is not None:
            original = build(value.source, shifts, labels) if stale else expected
            parsed = book.read_workbook(prepared, original)
            touched = {}
            if stale and parsed.problems and parsed.problems[0].code == 'wrong_slots':
                rows, touched = _baseline(db, workspace, window, value.source)
                original = build(value.source, rows, export._labels(db, actor, rows, None))
                parsed = book.read_workbook(prepared, original)
                require(not parsed.problems or parsed.problems[0].code != 'wrong_slots',
                        'STALE_REVISION', RECOVER, 409)
            if stale and parsed.edits:
                parsed = _reconcile(parsed.edits, original, expected, touched)
            if not parsed.problems:
                unchanged = sum(len(row.slots) for row in original.rows.values()) - len(parsed.edits)
    except ValueError as exc:
        if stale:
            raise Problem(409, 'STALE_REVISION', RECOVER) from exc
        raise Problem(422, 'DRAFT_GRID_SCOPE', str(exc)) from exc
    return Grid(workspace, zone, expected, {row['id']: row for row in shifts}, parsed, unchanged)


def _baseline(db, workspace, window, source):
    """At most one Undo boundary. A bulk edit may span several workspace revisions."""
    stored = db.scalar(planning.latest_change(workspace, m.ChangeSet.before_snapshot, skip_single_sort=True))
    meta = stored.get('workspace') if isinstance(stored, dict) else None
    require(isinstance(meta, dict) and meta.get('id') == workspace.id and meta.get('status') == 'draft'
            and meta.get('revision') == source.revision, 'STALE_REVISION', RECOVER, 409)
    count = db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id))
    require(count <= s.SCHEDULE_EXPORT_MAX_SHIFTS, 'STALE_REVISION', RECOVER, 409)
    current = workspace_shifts(db, workspace.id)
    try:
        before = materialize_before_snapshot(stored, {'shifts': current})['shifts']
        rows = [row for row in before if window[0] <= aware(row['start']) < window[1]]
    except (Problem, KeyError, TypeError, ValueError, OverflowError) as exc:
        raise Problem(409, 'STALE_REVISION', RECOVER) from exc
    live = {row['id']: row for row in current}
    touched = {row['id']: (row, live.get(row['id'])) for row in rows if row != live.get(row['id'])}
    return project_draft_type_labels(db, workspace, rows), touched


def _reconcile(edits, original, expected, touched):
    # Only the current grid supplies command references. A row may now span different days.
    places = {(slot.shift_id, slot.assignment_id): (ref, row, day, slot)
              for ref, row in expected.rows.items() for day, slot in row.slots.items()}
    by_shift = defaultdict(dict)
    for edit in edits:
        if edit.shift_id in touched:
            by_shift[edit.shift_id][edit.assignment_id] = (edit, edit.covering_id)
    applied = set()
    for sid, changes in by_shift.items():
        before, current = touched[sid]
        if current and s.ShiftInput.model_validate(_payload(before, changes)) == s.ShiftInput.model_validate(
                _payload(current, {})):
            applied.add(sid)

    ready, problems = [], []
    for edit in edits:
        if edit.shift_id in applied:
            continue
        original_ref, day = edit.reference.split('/')
        previous = original.rows[original_ref]
        place = places.get((edit.shift_id, edit.assignment_id))
        if place and edit.shift_id not in touched:
            ref, row, now, slot = place
            if not row.locked and day == now and previous.fields == row.fields and previous.slots[day] == slot:
                ready.append(replace(edit, reference=f'{ref}/{day}'))
                continue
        problems.append(book.Problem('draft_conflict',
            'This duty changed. Keep your edited file and compare this cell with a fresh download.', edit.cell_ref))
    return book.WorkbookReview(tuple(ready), tuple(problems))


def download(db, actor, value: s.DraftGridInput, correlation_id):
    grid = _load(db, actor, value)
    try:
        data = book.build_workbook(grid.expected)
    except ValueError as exc:
        raise Problem(422, 'DRAFT_GRID_EXPORT', str(exc)) from exc
    name = neutral_rota_name(db, grid.workspace)
    first, last = value.range.start, value.range.end
    response = Response(data, media_type=XLSX_MEDIA, headers={
        'Content-Disposition': export._attachment(name, 'draft', first, last, 'xlsx'),
        'Cache-Control': 'private, no-store',
    })
    export._record_export_audit(db, actor, target_id=grid.workspace.id,
        private=access_record(db, grid.workspace)['visibility'] == 'private', reason='Draft assignment workbook',
        detail={'source': value.source.kind, 'revision': value.source.revision, 'format': 'xlsx',
                **value.range.model_dump(mode='json'), 'row_count': len(grid.expected.rows)},
        correlation_id=correlation_id)
    return response


def prepare(data: bytes) -> book.PreparedWorkbook:
    try:
        return book.prepare_workbook(data)
    except ValueError as exc:
        raise Problem(422, 'INVALID_WORKBOOK', 'Choose a draft workbook with its original draft and dates.') from exc


def _payload(shift, edits):
    assigned = {p['person_id'] for p in shift['participants']}
    people = [{key: p[key] for key in s.ParticipantInput.model_fields if key in p}
              for p in shift['participants'] if p['id'] not in edits]
    for slot, pid in edits.values():
        if pid:
            require(pid not in assigned, 'STALE_PREVIEW', RECOVER, 409)
            assigned.add(pid)
            people.append({'person_id': pid, 'start': slot.start, 'end': slot.end, 'overtime': slot.overtime,
                           'segments': [{'start': a, 'end': b} for a, b in slot.segments]})
    payload = {key: shift[key] for key in s.ShiftInput.model_fields}
    payload['participants'] = sorted(people, key=lambda p: p['person_id'])
    return payload


def rebuild(db, actor, value: s.BulkApply, *, grid: Grid | None = None) -> s.BulkApply:
    """Only place references and choices return from the browser. All shift data comes from this transaction."""
    merge = value.draft_grid
    grid = grid or _load(db, actor, merge)
    require(grid.stamp() == merge.snapshot, 'STALE_PREVIEW', RECOVER, 409)
    changes = defaultdict(dict)
    for choice in merge.edits:
        ref, _, day = choice.reference.partition('/')
        row = grid.expected.rows.get(ref)
        slot = row and row.slots.get(day)
        require(slot and not row.locked and slot.assignment_id not in changes[slot.shift_id],
                'STALE_PREVIEW', RECOVER, 409)
        pid = choice.covering_id
        require(pid in grid.expected.labels if pid else slot.person_id, 'STALE_PREVIEW', RECOVER, 409)
        changes[slot.shift_id][slot.assignment_id] = (slot, pid)

    items = []
    for sid, edits in changes.items():
        shift = grid.shifts[sid]
        payload = _payload(shift, edits)
        payload.update(shift_id=sid, workspace_id=grid.workspace.id)
        items.append(s.BulkItem(target_id=grid.workspace.id, expected_revision=grid.workspace.revision, payload=payload))
    return s.BulkApply(item_kind='shift.update', reason=value.reason, items=items)


def review(db, actor, prepared: book.PreparedWorkbook, settings) -> s.DraftGridPreview:
    scope = s.DraftGridInput(source=prepared.source,
                             range=s.ScheduleExportRange(start=prepared.starts_on, end=prepared.ends_on))
    grid = _load(db, actor, scope, prepared=prepared)
    parsed = grid.parsed
    issues = [s.DraftGridIssue(code=p.code, cell_ref=p.cell_ref,
                               message=RECOVER if p.code == 'wrong_draft' else p.message) for p in parsed.problems]
    changed, indexes, choices = [], {}, []
    for edit in parsed.edits:
        ref, day = edit.reference.split('/')
        duty, location, services, hours, *_ = grid.expected.rows[ref].fields
        changed.append(s.DraftGridChange(cell_ref=edit.cell_ref, reference=edit.reference, action=edit.action,
            date=day, duty=duty, location=location, services=services, hours=hours,
            before=grid.expected.labels.get(edit.person_id), after=grid.expected.labels.get(edit.covering_id),
            item_index=indexes.setdefault(edit.shift_id, len(indexes))))
        choices.append(s.DraftGridChoice(reference=edit.reference, covering_id=edit.covering_id))
    preview = s.DraftGridPreview(source=grid.expected.source, range=scope.range, timezone=grid.zone,
        source_name=neutral_rota_name(db, grid.workspace), unchanged=grid.unchanged,
        changed=changed, issues=issues, warnings=[], command=None)
    if not choices or issues:
        return preview
    merge = s.DraftGridMerge(source=grid.expected.source, range=scope.range, snapshot=grid.stamp(), edits=choices)
    command = s.Command(kind='bulk.apply', payload={'reason': 'Reviewed draft assignment workbook',
                                                     'draft_grid': merge.model_dump(mode='json')})
    trial = bulk.preview(db, actor, command, settings, grid=grid)
    cells = defaultdict(list)
    for change in changed:
        cells[change.item_index].append(change.cell_ref)
    for item in trial['items']:
        # The planner admits some findings into a draft but still requires them to be fixed before submission.
        destination = preview.warnings if item['result'] == 'ready' else preview.issues
        refs = cells[item['index']]
        for issue in item['issues']:
            destination.append(s.DraftGridIssue(code=issue['code'], message=issue['message'],
                                                 cell_ref=refs[0] if len(refs) == 1 else None))
    if not preview.issues and trial['counts']['ready'] == len(indexes) and trial['undoable']:
        preview.command = command.model_copy(update={'expected_fingerprint': trial['fingerprint']})
    elif not preview.issues:
        preview.issues.append(s.DraftGridIssue(code='DRAFT_GRID_BLOCKED', cell_ref=None,
                              message='Review these assignments in the planner before applying.'))
    return preview

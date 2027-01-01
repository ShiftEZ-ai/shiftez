"""A reviewed draft workbook becomes one revision-bound, atomic planning batch."""
from collections import defaultdict
from dataclasses import dataclass, field
from types import SimpleNamespace

from fastapi import Response

from apps.api import models as m
from apps.api.auth import refuse_support_change, require_permission
from apps.api.errors import Problem, require
from apps.api.snapshots import snapshot_hash
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA
from packages.domain.time import aware

from . import bulk, continuity, draft_workbook as book, planning, planning_groups, schedule, schedule_export as export
from .common import neutral_rota_name
from .workspace_access import access_record

RECOVER = ('The draft or its staff changed. Keep your edited file, download the current draft and '
           'copy across only the edits you still want. Review the new file before applying.')


@dataclass(frozen=True)
class Grid:
    workspace: m.Workspace
    zone: str
    expected: book.DraftSource
    shifts: dict[str, dict] = field(repr=False)

    def stamp(self):
        # The directory includes exact staff IDs and codes. Row references bind the original places and hours.
        return snapshot_hash([self.expected.info, sorted(self.expected.rows)])


def _load(db, actor, value: s.DraftGridInput):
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
    require(workspace.revision == source.revision, 'STALE_REVISION', RECOVER, 409)
    zone = schedule.zone_of(db, actor.department_id)
    first, last, window = export._scope(workspace.starts_on, workspace.ends_on, value.range, zone)
    # Other schedule exports include duties continuing from the previous day. Each draft duty belongs to one grid.
    projected = export._draft_shifts(db, workspace, window, None, include_coverage=True)
    shifts = [row for row in projected if aware(row['start']) >= window[0]]
    _, locations, services = export._labels(db, actor, shifts, None)
    candidates = continuity._candidates(db, actor, SimpleNamespace(starts_on=first, ends_on=last))
    try:
        expected = book.draft_source(source, shifts, candidates, locations, services, zone, starts_on=first, ends_on=last)
    except ValueError as exc:
        raise Problem(422, 'DRAFT_GRID_SCOPE', str(exc)) from exc
    return Grid(workspace, zone, expected, {row['id']: row for row in shifts})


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
        payload.update(shift_id=sid, workspace_id=grid.workspace.id, participants=people)
        items.append(s.BulkItem(target_id=grid.workspace.id, expected_revision=grid.workspace.revision, payload=payload))
    return s.BulkApply(item_kind='shift.update', reason=value.reason, items=items)


def review(db, actor, prepared: book.PreparedWorkbook, settings) -> s.DraftGridPreview:
    scope = s.DraftGridInput(source=prepared.source,
                             range=s.ScheduleExportRange(start=prepared.starts_on, end=prepared.ends_on))
    grid = _load(db, actor, scope)
    parsed = book.read_workbook(prepared, grid.expected)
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
    count = sum(len(row.slots) for row in grid.expected.rows.values())
    preview = s.DraftGridPreview(source=scope.source, range=scope.range, timezone=grid.zone,
        source_name=neutral_rota_name(db, grid.workspace), unchanged=0 if issues else count - len(changed),
        changed=changed, issues=issues, warnings=[], command=None)
    if not choices or issues:
        return preview
    merge = s.DraftGridMerge(source=scope.source, range=scope.range, snapshot=grid.stamp(), edits=choices)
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

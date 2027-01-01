"""Apply a reviewed selection to the published change list under the command writer."""
from hashlib import sha256

from pydantic import Field, InstanceOf

from apps.api import models as m
from apps.api.errors import Problem, require
from packages.contracts import schemas as s
from packages.domain.serialization import strict_json_loads

from . import continuity, published_changes
from .continuity_workbook import PreparedWorkbook


class StageCommand(s.Command):
    # The command bus hashes the selection and the exact file, never serialising cells.
    selection: s.ContinuitySelection
    file_sha256: s.Sha256
    prepared: InstanceOf[PreparedWorkbook] = Field(exclude=True, repr=False)


def prepare(data: bytes, selection: str) -> StageCommand:
    try:
        choices = s.ContinuitySelection.model_validate(strict_json_loads(selection))
    except (ValueError, RecursionError) as exc:
        raise Problem(422, 'CONTINUITY_SELECTION', 'Choose the reviewed rows and confirm each decision.') from exc
    return StageCommand(kind='publication.changes.stage', selection=choices,
                        file_sha256=sha256(data).hexdigest(), prepared=continuity.prepare(data))


def _selected(review, choices):
    by_row = {choice.row: choice.decision for choice in choices}
    selected = [p for p in review.proposals if p.row in by_row]
    require(len(selected) == len(by_row) == len(choices) and all(
        p.status == 'ready' for p in selected),
        'CONTINUITY_SELECTION', 'Choose only rows marked ready, each once.')
    changes = []
    for proposal in selected:
        require(all(row in by_row for row in proposal.related_rows),
                'CONTINUITY_RELATED', 'Choose all the linked rows together.')
        decision = by_row[proposal.row]
        if correction := review.corrections.get(proposal.row):
            require(decision == correction.kind, 'WORKED_DUTY_REQUIRED',
                    'Confirm the named person worked the entire duty.')
            changes.append(correction)
            continue
        require(proposal.timing == 'future' and decision != 'worked_duty', 'CONTINUITY_SELECTION',
                'Confirm worked duties only for completed whole-duty corrections.')
        require((proposal.action == 'extra') == (decision is None)
                and (decision != 'not_absent' or proposal.action == 'replace'),
                'ABSENCE_DECISION_REQUIRED', 'Confirm each replacement and choose a category for each absence.')
        changes.append(s.PublicationChangeInput(
            kind=proposal.change_kind, shift_id=proposal.shift_id, assignment_id=proposal.assignment_id,
            person_id=proposal.covering_id, reason='Reviewed cover',
            absence_reason='' if decision in (None, 'not_absent') else decision))
    return [p.row for p in selected], changes


def stage(db, actor, command: StageCommand):
    require(isinstance(command, StageCommand), 'UPLOAD_MULTIPART', 'Upload the reviewed workbook.')
    review = continuity.review(db, actor, command.prepared, now=m.now())
    preview, target = review.preview, review.target
    require(preview.fingerprint == command.selection.fingerprint, 'CONTINUITY_STALE',
            'The workbook or rota changed. Review the workbook again.', 409)
    require(target is not None and preview.stage_blocker is None, 'CONTINUITY_BLOCKED',
            'Resolve the published changes before staging cover.', 409)
    rows, changes = _selected(review, command.selection.rows)
    listing = published_changes.change_list(db, target.id)
    revision = db.get(m.Workspace, listing.workspace_id).revision if listing else None
    result = published_changes.stage_cover_batch(db, actor, target.id, changes, expected_revision=revision)
    staged = set(rows)
    return s.ContinuityStaged(
        publication_id=target.id, staged_rows=rows,
        unselected_rows=[p.row for p in preview.changed if p.row not in staged],
        held_rows=[p.row for p in preview.held], issue_rows=[p.row for p in preview.issues],
        workspace=result['workspace'], changes=result['changes'], urgent_route=result['urgent_route'],
        stopping=result['stopping'], absence_open_points=result['absence_open_points'],
        absence_can_publish_uncovered=result['absence_can_publish_uncovered'],
    ).model_dump(exclude_unset=True)

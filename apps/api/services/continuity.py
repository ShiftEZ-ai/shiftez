"""An authorised published workbook and a read-only review against its live successor."""
from collections import defaultdict
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi import Response
from python_multipart.exceptions import MultipartParseError
from sqlalchemy import select
from sqlalchemy.orm import defer
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException

from apps.api import models as m
from apps.api.auth import refuse_support_change, require_permission
from apps.api.errors import Problem, require
from apps.api.snapshots import domain_snapshot, frozen_series_states, snapshot_hash, workspace_shifts
from packages.contracts import schemas as s
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.continuity import WAITING, Proposal, reconcile
from packages.domain.overlap import evaluate_overlaps
from packages.domain.schedule_export import XLSX_MEDIA

from . import continuity_workbook as book, schedule, schedule_export as export, schedule_view, swaps
from .common import chunked_ids, neutral_rota_name, scoped, sql_in_read_chunk_size
from .staff_import import distinct_person_labels


@dataclass(frozen=True, slots=True)
class Review:
    preview: s.ContinuityPreview
    proposals: tuple[Proposal, ...]
    target: m.Publication | None


def version(publication):
    return s.ScheduleExportPublished(kind='published', id=publication.id, sequence=publication.sequence,
                                     current=publication.current, in_force_until=schedule.until(publication))


def _authorised(db, actor, publication_id):
    refuse_support_change(actor)
    require_permission(actor, 'planning.draft')
    department = db.get(m.Department, actor.department_id)
    require(department and department.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    publication = scoped(db, m.Publication, publication_id, actor, options=(
        defer(m.Publication.snapshot), defer(m.Publication.validation)))
    return publication, export._workspace(db, actor, publication.workspace_id)


def _sessions(db, publication, zone, *, original=False):
    # A later replacement can move the effective end earlier. Rebuild the original rows even
    # then, but never count a session beyond that cut as a possible destination.
    last = publication.ends_on if original else schedule.until(publication)
    _, _, window = export._scope(publication.starts_on, last, None, zone)
    clause = m.Shift.workspace_id == publication.workspace_id if original else schedule.in_force_clause(publication, zone)
    ids = export._bounded_selection(db, clause, window, None)
    rows = workspace_shifts(db, publication.workspace_id, shift_ids=ids)
    return [{**schedule_view.with_closure_state(row), 'publication_id': publication.id}
            for row in frozen_series_states(rows, publication)]


def _source(db, actor, publication, shifts, zone):
    assigned, locations, services = export._labels(db, actor, shifts, None)
    candidates = _candidates(db, actor, publication)
    people = {**assigned, **{pid: name for pid, (name, _) in candidates.items()}}
    codes = {pid: code for pid, (_, code) in candidates.items()}
    source = book.rota_source(version(publication), shifts, people, locations, services, zone, short_codes=codes)
    return source, candidates, distinct_person_labels(people, codes)


def _build(db, actor, source):
    publication, workspace = _authorised(db, actor, source.id)
    export._check_version(publication.current and version(publication) == source)
    zone = schedule.zone_of(db, actor.department_id)
    rows, _, _ = _source(db, actor, publication, _sessions(db, publication, zone), zone)
    return book.build_workbook(rows), workspace, len(rows.rows)


def build_published_workbook(db, actor, source: s.ScheduleExportPublished) -> bytes:
    """For delivery under a reauthorised coordinator. The delivery service audits its own handoff."""
    return _build(db, actor, source)[0]


def download(db, actor, source: s.ScheduleExportPublished, correlation_id):
    content, workspace, count = _build(db, actor, source)
    first, last = workspace.starts_on, source.in_force_until
    response = Response(content, media_type=XLSX_MEDIA, headers={
        'Content-Disposition': export._attachment(neutral_rota_name(db, workspace), 'continuity', first, last, 'xlsx'),
        'Cache-Control': 'private, no-store',
    })
    export._record_export_audit(db, actor, target_id=source.id, private=False, reason='Published continuity workbook',
        detail={'source': source.kind, 'sequence': source.sequence, 'current': source.current,
                'start': first.isoformat(), 'in_force_until': last.isoformat(), 'row_count': count, 'format': 'xlsx'},
        correlation_id=correlation_id)
    return response


async def upload(request, *, selection=False) -> bytes | tuple[bytes, str]:
    """Only after authentication. The same file limit also bounds the multipart envelope in the middleware."""
    require(request.headers.get('content-type', '').partition(';')[0].strip().lower() == 'multipart/form-data',
            'UPLOAD_MULTIPART', 'Choose a workbook file.', 415)
    limit = s.SCORE_CHECK_LIMITS['file_bytes']
    try:
        async with request.form(max_files=1, max_fields=int(selection), max_part_size=64 * 1024) as form:
            part = form.get('file')
            require(isinstance(part, UploadFile), 'UPLOAD_FIELD', 'Choose one workbook file.')
            choices = form.get('selection')
            if selection:
                require(isinstance(choices, str), 'UPLOAD_FIELD', 'Select the reviewed rows.')
            data = await part.read(limit + 1)
    except (HTTPException, MultipartParseError) as exc:
        raise Problem(422, 'UPLOAD_FIELD', 'Choose one workbook file.') from exc
    require(len(data) <= limit, 'UPLOAD_LIMIT', 'Choose a smaller workbook.', 413)
    return (data, choices) if selection else data


def prepare(data: bytes) -> book.PreparedWorkbook:
    try:
        return book.prepare_workbook(data)
    except ValueError as exc:
        raise Problem(422, 'INVALID_WORKBOOK', 'Choose the original Excel workbook with its publication reference.') from exc


def _history(db, actor, source):
    """Follow only issued amendments. Never infer a successor from dates or similar duties."""
    pub, listing = m.Publication, m.PublicationChangeList
    chain = select(pub.id, pub.sequence).where(
        pub.department_id == actor.department_id, pub.id == source.id).cte(recursive=True)
    chain = chain.union_all(select(pub.id, pub.sequence).join(chain, pub.supersedes_id == chain.c.id).where(
        pub.department_id == actor.department_id, pub.sequence > chain.c.sequence))
    ids = select(chain.c.id)
    targets = list(db.scalars(schedule.current_publications(db, [actor.department_id], light=True, as_query=True)
                              .where(pub.id.in_(ids))))
    target = targets[0] if len(targets) == 1 else None
    changes, revisions, waiting = [], [], set()
    query = select(listing).join(chain, listing.publication_id == chain.c.id).where(
        listing.department_id == actor.department_id).order_by(chain.c.sequence)
    for row in db.scalars(query):
        revisions.append((row.id, row.revision))
        changes.extend(row.changes)
        if target and row.publication_id == target.id:
            waiting.update(change['status'] for change in row.changes if change['status'] in WAITING)
    if not target:
        blocker = 'no_current_publication'
    elif waiting - {'draft'}:
        blocker = 'pending_review'
    else:
        blocker = 'unsent_changes' if waiting else None
    return target, changes, revisions, blocker


def _candidates(db, actor, publication):
    person, membership = m.Person, m.Membership
    members = select(membership.person_id).where(
        membership.department_id == actor.department_id, membership.starts_on < publication.ends_on,
        membership.ends_on.is_(None) | (membership.ends_on > publication.starts_on))
    query = select(person.id, person.display_name, person.short_code).where(
        person.organisation_id == actor.organisation_id, person.id.in_(members))
    return {pid: (name, code) for pid, name, code in db.execute(query)}


def _safety(db, actor, target, workspace, current, proposals, now):
    """Screen proposed cover together. The published-change command still checks the full resulting rota."""
    ready = [p for p in proposals if p.status == 'ready']
    if not ready:
        return proposals
    swap = m.SwapRequest
    pending = {aid for pair in db.execute(select(swap.first_assignment_id, swap.second_assignment_id).where(
        swap.department_id == actor.department_id, swap.publication_id == target.id,
        swap.status.in_(swaps.OPEN_STATES), swaps.live_until_clause() > now)) for aid in pair if aid}
    reserved = {shift['id'] for shift in current if any(p['id'] in pending for p in shift['participants'])}
    problems = {p.row: 'swap_pending' for p in ready if p.shift_id in reserved}
    joins = defaultdict(list)
    for p in ready:
        if p.covering_id and p.row not in problems:
            joins[p.shift_id].append(p)
    if joins:
        data = domain_snapshot(db, workspace, operational=True, current_safety=True, live_memberships=True,
                               include_fairness=False, include_objectives=False, include_manifest=False, _event_now=now)
        trial, checked = [], set()
        for shift in data['shifts']:
            places = []
            for p in joins.get(shift['id'], ()):
                checked.add(p.row)
                if not candidate_evidence(data, p.covering_id, shift)['eligible_and_available']:
                    problems[p.row] = 'cover_ineligible'
                else:
                    places.append({'person_id': p.covering_id, 'start': shift['start'], 'end': shift['end']})
            trial.append({**shift, 'participants': shift['participants'] + places} if places else shift)
        overlaps = set(evaluate_overlaps({**data, 'shifts': trial}, focus_ids=joins, include_fixed=True,
                                         include_unavailability=False, pairs_only=True))
        for p in ready:
            if p.covering_id and p.row not in checked:
                problems.setdefault(p.row, 'session_missing')
            elif (p.shift_id, p.covering_id) in overlaps:
                problems[p.row] = 'cover_overlap'
    return tuple(replace(p, status='blocked', code=problems[p.row]) if p.row in problems else p for p in proposals)


# Only this fixed text can be copied out of the review. Never include workbook cells or swap notes.
_SWAP_STEPS = (
    'Check Requests first. If you both want to swap and there is no offer, one person starts a new swap '
    'and offers their duty to the other by name. The other person offers a duty in return. '
    'The first person checks both duties and confirms. Follow the current rota until the change is published.'
)


def _exchanges(db, actor, target, proposals, now):
    """Link only a unique live return offer for both current places, in either direction."""
    exchanges = [p for p in proposals if p.code == 'swap_unconfirmed']
    if not exchanges or not swaps.can_read_private_time(actor):
        return proposals, {}, None
    future = {p.assignment_id: p for p in exchanges if p.assignment_id and p.timing == 'future'}
    directions = {(p.person_id, p.covering_id) for p in future.values()}
    pairs = {aid: p for aid, p in future.items() if (p.covering_id, p.person_id) in directions}
    swap = m.SwapRequest
    matches = defaultdict(list)
    for batch in chunked_ids(pairs, sql_in_read_chunk_size(db)):
        query = select(swap).options(defer(swap.reason)).where(
            swap.department_id == actor.department_id, swap.publication_id == target.id, swap.kind == 'exchange',
            swap.first_assignment_id.in_(batch), swap.second_assignment_id.is_not(None), swap.recipient_id.is_not(None),
            swap.status.in_(swaps.OPEN_STATES - {'offered'}), swaps.live_until_clause() > now)
        candidates = []
        for row in db.scalars(query):
            first, second = pairs[row.first_assignment_id], pairs.get(row.second_assignment_id)
            if (second and first.shift_id != second.shift_id
                    and first.person_id == row.proposer_person_id == second.covering_id
                    and second.person_id == row.recipient_person_id == first.covering_id):
                candidates.append(row)
        cache = swaps.list_cache(db, actor, candidates, summaries=False)
        for row in candidates:
            if swaps.effective_status(db, row, cache) in swaps.OPEN_STATES:
                matches[row.first_assignment_id].append(row)
                matches[row.second_assignment_id].append(row)
    # Opposing offers can be live at the same time. Never choose one or link just one side.
    links = {}
    for aid, rows in matches.items():
        row = rows[0]
        if len(matches[row.first_assignment_id]) == len(matches[row.second_assignment_id]) == 1:
            links[pairs[aid].row] = row
    # An unmatched duty needs a free return duty too. Another exact pair between the same
    # people, or an agreement with someone else, cannot supply that return.
    promised = swaps.promised_duties(db, actor.department_id, [target.id]) if pairs else set()
    available = {aid: p for aid, p in pairs.items() if aid not in matches and aid not in promised}
    returns = {(p.covering_id, p.person_id) for p in available.values()}
    enabled = 'exchange' in db.get(m.Department, actor.department_id).swap_kinds_allowed

    def resolve(p):
        if p.code != 'swap_unconfirmed':
            return p
        if p.row in links:
            agreed = links[p.row].status in swaps.AGREED_STATES
            return replace(p, status='pending', code='swap_agreed' if agreed else 'swap_confirmation')
        if p.timing != 'future':
            return replace(p, code='swap_started')
        if p.assignment_id not in available or (p.person_id, p.covering_id) not in returns:
            return replace(p, code='swap_check')
        return p if enabled else replace(p, code='swap_disabled')

    proposals = tuple(map(resolve, proposals))
    steps = _SWAP_STEPS if any(p.code == 'swap_unconfirmed' for p in proposals) else None
    return proposals, links, steps


_MESSAGES = {
    'in_progress': 'This duty has started. Confirm any partial handover in the schedule.',
    'historical_correction': 'This duty has ended. Review it as a historical correction.',
    'already_pending': 'This change is already waiting. Open the published changes to review it.',
    'duplicate_row': 'Keep only one copy of this change.',
    'contradictory_rows': 'Review the linked rows and choose one change for each place.',
    'pending_change': 'Review the pending change to this duty first.',
    'swap_unconfirmed': 'Ask both people to check the swap in Requests.',
    'swap_check': 'Check Requests for existing swaps involving the linked duties.',
    'swap_started': 'This duty has started. Check the hours worked in Schedule.',
    'swap_disabled': 'This department does not allow new exchanges.',
    'swap_confirmation': 'Waiting for the person who made the first offer to confirm.',
    'swap_agreed': 'Both people agreed. Check the rota change in Requests.',
    'swap_pending': 'Review the open swap for this assignment first.',
    'handover_required': 'Arrange a handover in the published changes first.',
    'cover_ineligible': 'Choose someone eligible and available for this duty.',
    'cover_overlap': 'Choose someone without an overlapping duty.',
    'covering_already_assigned': 'Choose someone who is not already on this duty.',
    'partial_duty': 'Review the exact handover hours in the schedule.',
    'session_missing': 'This duty is no longer in force. Check the current schedule.',
    'session_cancelled': 'This duty is closed or cancelled. Check the current schedule.',
    'session_locked': 'This duty is locked. Check the current schedule.',
    'session_ambiguous': 'More than one duty matches. Check the current schedule.',
    'session_changed': 'The duty details changed. Check the current schedule.',
    'assignment_changed': 'The assignment changed. Check its hours and role in the current schedule.',
    'covering_joined': 'The proposed cover has joined the duty. Check their hours in the current schedule.',
    'person_left': 'The original person is no longer assigned. Check the current schedule.',
    'people_joined': 'Someone else has joined. Check whether cover is still needed.',
}


def _display(proposal, original, labels, zone, swap):
    start, end = original.start.astimezone(zone), original.end.astimezone(zone)
    _, _, duty, location, services, _, _ = original.fixed
    message = None if proposal.status in ('ready', 'recorded') else _MESSAGES.get(
        proposal.code, 'Check this row against the current schedule.')
    decision = {'replace': 'absence_or_not_absent', 'absent': 'absence_category'}.get(proposal.action)
    return s.ContinuityRow(row=proposal.row, reference=proposal.reference, action=proposal.action,
        status=proposal.status, code=proposal.code, message=message, timing=proposal.timing,
        date=start.date(), start=start, end=end, duty=duty, location=location, services=services,
        before=labels.get(proposal.person_id), after=labels.get(proposal.covering_id),
        required_decision=decision if proposal.status == 'ready' else None,
        changed=list(proposal.changed), related_rows=list(proposal.related_rows), swap_id=swap.id if swap else None)


def review(db, actor, prepared: book.PreparedWorkbook, *, now: datetime) -> Review:
    """Call again under the command's own transaction before staging. Only proposals carry assignment IDs."""
    publication, workspace = _authorised(db, actor, prepared.publication_id)
    export._check_version(publication.sequence == prepared.sequence)
    zone = schedule.zone_of(db, actor.department_id)
    issued = _sessions(db, publication, zone, original=True)
    source, candidates, labels = _source(db, actor, publication, issued, zone)
    parsed = book.read_workbook(prepared, source, candidates=candidates)
    issues = [s.ContinuityIssue(**asdict(problem)) for problem in parsed.problems]
    edits = []
    for edit in parsed.edits:
        if edit.covering_id and edit.covering_id not in labels:
            issues.append(s.ContinuityIssue(row=edit.row, code='ambiguous_person',
                          message='Choose someone with a distinct name or short code.'))
        else:
            edits.append(edit)
    target, changes, revisions, blocker = _history(db, actor, publication)
    current = []
    stamp = export._live_tag(db, actor, publication, workspace)
    if target:
        current = (schedule.in_force_shifts(target, issued, zone) if target.id == publication.id
                   else _sessions(db, target, zone))
        live = export._workspace(db, actor, target.workspace_id)
        stamp = export._live_tag(db, actor, target, live)
    proposals = reconcile(issued, current, edits, changes, now=now)
    # A linked group can contain the entire file. Bound its expanded JSON before materialising it.
    require(sum(len(p.related_rows) for p in proposals) <= s.SCORE_CHECK_LIMITS['cells'],
            'UPLOAD_LIMIT', 'Review fewer linked changes at a time.', 413)
    links, steps = {}, None
    if target:
        proposals = _safety(db, actor, target, live, current, proposals, now)
        proposals, links, steps = _exchanges(db, actor, target, proposals, now)
    rows = {r.reference: r for r in source.rows}
    groups = {'changed': [], 'recorded': [], 'held': []}
    local = ZoneInfo(zone)
    for p in proposals:
        group = {'ready': 'changed', 'recorded': 'recorded'}.get(p.status, 'held')
        groups[group].append(_display(p, rows[p.reference], labels, local, links.get(p.row)))
    # Include resolved IDs, effective timing, authority and safety revisions. Neither wall-clock
    # ticks nor private cell text should become a receipt or a reason to invalidate a review.
    fingerprint = snapshot_hash([actor.organisation_id, actor.department_id, stamp, publication.fingerprint,
        target.fingerprint if target else None, snapshot_hash(prepared.rows), revisions, blocker, [asdict(p) for p in proposals],
        sorted((number, row.id, row.revision) for number, row in links.items()),
        [issue.model_dump() for issue in issues], [(labels.get(p.person_id), labels.get(p.covering_id)) for p in proposals]])
    preview = s.ContinuityPreview(source=version(publication), source_name=neutral_rota_name(db, workspace),
        starts_on=publication.starts_on, ends_on=publication.ends_on, target=version(target) if target else None, timezone=zone,
        unchanged=len(prepared.rows) - len(issues) - len(proposals), fingerprint=fingerprint,
        stage_blocker=blocker, issues=issues, swap_steps=steps, **groups)
    return Review(preview, proposals, target)

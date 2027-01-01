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
from packages.domain.time import overlaps

from . import (
    continuity_workbook as book, people as roster, published_changes, schedule, schedule_export as export,
    schedule_view, swaps,
)
from .common import chunked_ids, neutral_rota_name, scoped
from .staff_import import distinct_person_labels


@dataclass(frozen=True, slots=True)
class Review:
    preview: s.ContinuityPreview
    proposals: tuple[Proposal, ...]
    target: m.Publication | None
    corrections: dict[int, published_changes.WorkedDutyCorrection]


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


def _change_evidence(db, actor, changes):
    """Published absence evidence follows the materialised record, even after a retraction.

    A pending change has only staged evidence. Neither needs the private reason.
    """
    absence = m.Availability
    ids = {a['id'] for c in changes if c['status'] == 'published' for a in c.get('absences', ())}
    active = {}
    for batch in chunked_ids(ids, db=db):
        query = select(absence.id, absence.person_id, absence.start, absence.end).where(
            absence.department_id == actor.department_id, absence.id.in_(batch),
            absence.kind == 'actual_absence', absence.retracted.is_(False))
        active.update((key, {'person_id': pid, 'start': start, 'end': end})
                      for key, pid, start, end in db.execute(query))
    for change in changes:
        evidence = []
        for entry in change.get('absences', ()):
            staged = {key: entry[key] for key in ('person_id', 'start', 'end')}
            evidence.append(active.get(entry['id'], {**staged, 'retracted': True})
                            if change['status'] == 'published' else staged)
        yield {key: change[key] for key in ('id', 'kind', 'status', 'before', 'after')} | {'absences': evidence}


def _history(db, actor, source):
    """Follow only issued amendments. Never infer a successor from dates or similar duties."""
    pub, listing = m.Publication, m.PublicationChangeList
    chain = select(pub.id, pub.sequence).where(
        pub.department_id == actor.department_id, pub.id == source.id).cte(recursive=True)
    # Taking over an archived period also sets supersedes_id, but is not an amendment.
    chain = chain.union_all(select(pub.id, pub.sequence).join(chain, published_changes._changed_by(pub, chain.c.id)).where(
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
        changes.extend(c for c in row.changes if c['status'] == 'published'
                       or target and row.publication_id == target.id and c['status'] in WAITING)
        if target and row.publication_id == target.id:
            waiting.update(change['status'] for change in row.changes if change['status'] in WAITING)
    if not target:
        blocker = 'no_current_publication'
    elif waiting - {'draft'}:
        blocker = 'pending_review'
    else:
        blocker = 'unsent_changes' if waiting else None
    worked = {c['id']: c['person_id'] for c in changes if c.get('correction_kind') == 'worked_duty'}
    return target, _change_evidence(db, actor, changes), revisions, blocker, worked


def _candidates(db, actor, publication):
    person = m.Person
    membership, in_period = roster.period_sources(actor.department_id, publication.starts_on, publication.ends_on)['memberships']
    members = select(membership.person_id).where(in_period)
    query = select(person.id, person.display_name, person.short_code).where(
        person.organisation_id == actor.organisation_id, person.id.in_(members))
    return {pid: (name, code) for pid, name, code in db.execute(query)}


def _worked_duties(proposals, current, rows, now):
    """Only the reconciler's unambiguous ended replacements may ask for confirmation."""
    sessions = {shift['id']: shift for shift in current}
    corrections = {}

    def screen(p):
        if p.status != 'correction' or p.timing != 'ended' or p.action != 'replace':
            return p
        if p.changed:
            return replace(p, status='blocked', code='session_changed')
        original = rows[p.reference]
        correction = published_changes.WorkedDutyCorrection(
            kind='worked_duty', shift_id=p.shift_id, assignment_id=p.assignment_id, person_id=p.person_id,
            covering_id=p.covering_id, start=original.start, end=original.end)
        try:
            published_changes._require_worked_duty(correction, sessions.get(p.shift_id), now)
        except Problem as exc:
            code = {'ASSIGNMENT_LOCKED': 'session_locked', 'CHANGE_ASSIGNMENT_CHANGED': 'assignment_changed',
                    'PARTIAL_DUTY': 'partial_duty', 'HANDOVER_REQUIRED': 'handover_required',
                    'NOT_FOUND': 'session_missing', 'INVALID_CHANGE': 'session_changed'}.get(exc.code)
            if not code:
                raise
            return replace(p, status='blocked', code=code)
        corrections[p.row] = correction
        return replace(p, status='ready', code=correction.kind)

    return tuple(map(screen, proposals)), corrections


def _link_transfers(proposals, current):
    """A replacement can free someone for an overlapping duty only if both rows go together."""
    parent = {p.row: p.related_rows[0] for p in proposals}

    def root(row):
        while row != parent[row]:
            parent[row] = parent[parent[row]]
            row = parent[row]
        return row

    hours = {s['id']: (s['start'], s['end']) for s in current}
    releases = defaultdict(list)
    for p in proposals:
        if p.status == 'ready' and p.action == 'replace':
            releases[p.person_id].append(p)
    for p in proposals:
        if p.status == 'ready' and p.covering_id:
            for release in releases.get(p.covering_id, ()):
                if overlaps(*hours[p.shift_id], *hours[release.shift_id]):
                    parent[root(p.row)] = root(release.row)
    groups = defaultdict(list)
    for p in proposals:
        groups[root(p.row)].append(p.row)
    require(sum(len(rows) ** 2 for rows in groups.values()) <= s.SCORE_CHECK_LIMITS['cells'],
            'UPLOAD_LIMIT', 'Review fewer linked changes at a time.', 413)
    linked = {key: tuple(rows) for key, rows in groups.items()}
    return tuple(replace(p, related_rows=linked[root(p.row)]) for p in proposals)


def _cover_problem(data, shift, proposal, leads):
    if not candidate_evidence(data, proposal.covering_id, shift)['eligible_and_available']:
        return 'cover_ineligible'
    if proposal.assignment_id in leads:
        try:
            published_changes.replaced_by(data, shift, leads[proposal.assignment_id], proposal.covering_id, None)
        except Problem as exc:
            if exc.code != 'HANDOVER_REQUIRED':
                raise
            return 'handover_required'
    return None


def _worked_safety(db, target, workspace, data, ready, problems):
    """Check completed duties together, including the worker's other issued duties, without writing a draft."""
    from packages.domain.published_problems import compare_with_published, duties_of
    from packages.domain.validation import evaluate, joined_participants, supervision_commitments

    worked = [p for p in ready if p.timing == 'ended' and problems.keys().isdisjoint(p.related_rows)]
    if not worked:
        return
    replacements = defaultdict(dict)
    for p in worked:
        replacements[p.shift_id][p.assignment_id] = p.covering_id
    shifts = [{**sh, 'participants': joined_participants(data, sh, replacements[sh['id']])}
              if sh['id'] in replacements else sh for sh in data['shifts']]
    trial = {**data, 'shifts': shifts}
    own = [sh for sh in shifts if sh.get('workspace_id') == workspace.id]
    published_changes.scope_to_issued(db, workspace, trial, own, {
        'publication': target, 'issued': schedule.in_force_snapshot(db, target)})
    trial['_supervision_commitments'] = supervision_commitments(trial)
    check = compare_with_published(trial, evaluate(trial, explain_findings=False))
    check['older_problems_stop'] = published_changes.department_older_problems_stop(db, target.department_id)
    blocked, people = set(), set()
    for finding in published_changes.stopping_problems(workspace, check):
        named = duties_of(finding)
        blocked.update(named)
        if finding.get('person_id'):
            people.add(finding['person_id'])
        elif not named:
            blocked.update(replacements)
    for p in worked:
        if p.shift_id in blocked or p.person_id in people or p.covering_id in people:
            problems[p.row] = 'worked_duty_unsafe'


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
            places, released = [], set()
            leads = {p['id']: p for p in shift['participants'] if p.get('team_lead')}
            for p in joins.get(shift['id'], ()):
                checked.add(p.row)
                if problem := _cover_problem(data, shift, p, leads):
                    problems[p.row] = problem
                else:
                    places.append({'person_id': p.covering_id, 'start': shift['start'], 'end': shift['end']})
                    if p.action == 'replace':
                        released.add(p.person_id)
            if places:
                stay = [p for p in shift['participants'] if p['person_id'] not in released]
                shift = {**shift, 'participants': stay + places}
            trial.append(shift)
        conflicts = set(evaluate_overlaps({**data, 'shifts': trial}, focus_ids=joins, include_fixed=True,
                                          include_unavailability=False, pairs_only=True))
        for p in ready:
            if p.covering_id and p.row not in checked:
                problems.setdefault(p.row, 'session_missing')
            elif (p.shift_id, p.covering_id) in conflicts:
                problems[p.row] = 'cover_overlap'
        _worked_safety(db, target, workspace, data, ready, problems)
    held = {p.row for p in proposals if p.status != 'ready'} | problems.keys()
    for p in ready:
        if not held.isdisjoint(p.related_rows):
            problems.setdefault(p.row, 'linked_hold')
    return tuple(replace(p, status='blocked', code=problems[p.row]) if p.row in problems else p for p in proposals)


_MESSAGES = {
    'in_progress': 'This duty has started. Confirm any partial handover in the schedule.',
    'historical_correction': 'This duty has ended. Review it as a historical correction.',
    'worked_duty_unsafe': 'Review the safety checks for this person and duty in the schedule.',
    'already_pending': 'This change is already waiting. Open the published changes to review it.',
    'duplicate_row': 'Keep only one copy of this change.',
    'contradictory_rows': 'Review the linked rows and choose one change for each place.',
    'pending_change': 'Review the pending change to this duty first.',
    'published_change': 'A previous change no longer fully matches this row. Review the published history.',
    'swap_unconfirmed': 'Use the swap workflow to obtain both confirmations.',
    'swap_pending': 'Review the open swap for this assignment first.',
    'handover_required': 'Arrange a handover in the published changes first.',
    'cover_ineligible': 'Choose someone eligible and available for this duty.',
    'cover_overlap': 'Choose someone without an overlapping duty.',
    'linked_hold': 'Resolve the other rows in this group first.',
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


def _display(proposal, original, labels, zone, correction_kind):
    start, end = original.start.astimezone(zone), original.end.astimezone(zone)
    _, _, duty, location, services, _, _ = original.fixed
    message = None if proposal.status in ('ready', 'recorded') else _MESSAGES.get(
        proposal.code, 'Check this row against the current schedule.')
    decision = correction_kind or {'replace': 'absence_or_not_absent', 'absent': 'absence_category'}.get(proposal.action)
    return s.ContinuityRow(row=proposal.row, reference=proposal.reference, action=proposal.action,
        status=proposal.status, code=proposal.code, message=message, timing=proposal.timing,
        date=start.date(), start=start, end=end, duty=duty, location=location, services=services,
        before=labels.get(proposal.person_id), after=labels.get(proposal.covering_id),
        required_decision=decision if proposal.status == 'ready' else None, correction_kind=correction_kind,
        changed=list(proposal.changed), related_rows=list(proposal.related_rows))


def review(db, actor, prepared: book.PreparedWorkbook, *, now: datetime) -> Review:
    """Call again under the command's own transaction before staging. Only proposals carry operational IDs."""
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
    target, changes, revisions, blocker, worked = _history(db, actor, publication)
    current = []
    stamps = [export._live_tag(db, actor, publication, workspace)]
    if target:
        current = (schedule.in_force_shifts(target, issued, zone) if target.id == publication.id
                   else _sessions(db, target, zone))
        live = export._workspace(db, actor, target.workspace_id)
        if target.id != publication.id:
            stamps.append(export._live_tag(db, actor, target, live))
    proposals = reconcile(issued, current, edits, changes, now=now)
    rows = {r.reference: r for r in source.rows}
    proposals, corrections = _worked_duties(proposals, current, rows, now)
    # A linked group can contain the entire file. Bound its expanded JSON before materialising it.
    proposals = _link_transfers(proposals, current)
    if target:
        proposals = _safety(db, actor, target, live, current, proposals, now)
    groups = {'changed': [], 'recorded': [], 'held': []}
    local = ZoneInfo(zone)
    for p in proposals:
        group = {'ready': 'changed', 'recorded': 'recorded'}.get(p.status, 'held')
        correction = corrections.get(p.row)
        kind = correction.kind if correction and p.status == 'ready' else None
        if p.status in ('pending', 'recorded') and p.covering_id and any(
                worked.get(key) == p.covering_id for key in p.change_ids):
            kind = 'worked_duty'
        groups[group].append(_display(p, rows[p.reference], labels, local, kind))
    # Include resolved IDs, effective timing, authority and safety revisions. Neither wall-clock
    # ticks nor private cell text should become a receipt or a reason to invalidate a review.
    fingerprint = snapshot_hash([actor.organisation_id, actor.department_id, stamps, publication.fingerprint,
        target.fingerprint if target else None, snapshot_hash(prepared.rows), revisions, blocker, [asdict(p) for p in proposals],
        [issue.model_dump() for issue in issues], [(labels.get(p.person_id), labels.get(p.covering_id)) for p in proposals]])
    preview = s.ContinuityPreview(source=version(publication), source_name=neutral_rota_name(db, workspace),
        starts_on=publication.starts_on, ends_on=publication.ends_on, target=version(target) if target else None, timezone=zone,
        unchanged=len(prepared.rows) - len(issues) - len(proposals), fingerprint=fingerprint,
        stage_blocker=blocker, issues=issues, **groups)
    return Review(preview, proposals, target, corrections)

"""Live mandatory cover for duties in the rota currently in force."""
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import aliased, defer

from apps.api import models as m
from apps.api.snapshots import domain_snapshot
from packages.contracts.notification_audiences import COVER_ALERT_EVENT_ID as KIND
from packages.domain.time import aware, local_midnight
from packages.domain.validation import evaluate, finding_observations
from . import schedule


MINIMUM_FINDINGS = frozenset({'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP'})
# The room moved or got another kind after publishing, or the duty's resource pool is limited to another area.
ROOM_FINDINGS = frozenset({'LOCATION_TYPE', 'RESOURCE_LOCATION'})
CLOSED_FINDINGS = frozenset({'LOCATION_CLOSED', 'LOCATION_INACTIVE'})  # the room, or an area around it
COVER, CLOSED, ROOM = 'cover', 'closed', 'room'  # the first of these is the one named
PROBLEMS = {**dict.fromkeys(MINIMUM_FINDINGS, COVER), **dict.fromkeys(CLOSED_FINDINGS, CLOSED), **dict.fromkeys(ROOM_FINDINGS, ROOM)}
ROOM_WORDS = {ROOM: ' no longer fits its room.', CLOSED: ': its room is closed.'}


@dataclass(frozen=True)
class CurrentDuty:
    publication_id: str
    workspace: m.Workspace
    shift: m.Shift
    zone: str
    problem: str = field(default=COVER, kw_only=True)

    def link(self):
        day = aware(self.shift.start).astimezone(ZoneInfo(self.zone)).date()
        return {'publication_id': self.publication_id, 'shift_id': self.shift.id, 'duty_date': day.isoformat()}


def duty_reference(payload):
    return payload['publication_id'], payload['shift_id']


def duty_lineage(shift):
    return func.coalesce(shift.lineage_id, shift.id)


def current_duties(db, department_id, references, *, publication_visible=True, include_started=False):
    """Resolve issued duty references by lineage within the department's in-force rota."""
    if not references:
        return {}
    P, W, S, D, O = m.Publication, m.Workspace, m.Shift, m.Department, m.Organisation
    issued, source = aliased(S), aliased(P)
    rows = db.execute(select(source.id, issued.id, P, W, S, O.timezone).select_from(P)
        .join(W, W.id == P.workspace_id).join(S, S.workspace_id == W.id)
        .join(D, D.id == P.department_id).join(O, O.id == D.organisation_id)
        .join(issued, duty_lineage(issued) == duty_lineage(S))
        .join(source, source.workspace_id == issued.workspace_id)
        .options(defer(P.snapshot), defer(P.validation), defer(W.review_snapshot), defer(W.validation))
        .where(issued.id.in_({shift_id for _, shift_id in references}),
        source.department_id == department_id, P.department_id == department_id, W.department_id == department_id,
        P.current.is_(True), W.status == 'published', W.archived_at.is_(None), S.cancelled.is_(False),
        (S.end if include_started else S.start) > m.now(), publication_visible))
    duties, ambiguous = {}, set()
    for source_id, issued_id, pub, workspace, shift, zone in rows:
        ref = (source_id, issued_id)
        day = aware(shift.start).astimezone(ZoneInfo(zone)).date()
        if ref in references and pub.starts_on <= day < schedule.until(pub):
            if ref in duties:
                ambiguous.add(ref)
            duties[ref] = CurrentDuty(pub.id, workspace, shift, zone)
    return {ref: duty for ref, duty in duties.items() if ref not in ambiguous}


def current_duty(db, event):
    ref = duty_reference(event.payload)
    return current_duties(db, event.department_id, {ref}).get(ref)


def _hours_closed_since(workspace, finding):
    """Whether the opening hours of the room, or of an area around it, no longer cover a duty that they covered when it was
    published. Closed hours that its own check had named are known."""
    if finding['code'] != 'CALENDAR_CLOSED' or not (finding.get('detail') or {}).get('location_id'):
        return False
    a, b = aware(finding['start']), aware(finding['end'])
    return not any(known['code'] == 'CALENDAR_CLOSED' and known['shift_id'] == finding['shift_id'] and (known.get('detail') or {}).get('location_id')
                   and aware(known['start']) <= a and b <= aware(known['end']) for known in finding_observations(workspace.validation or {}))


def short_duties(db, workspace, duties):
    """The duties somebody has to look at, each with its problem: short of cover, or in a room that is closed or no longer
    suits it. Uses the published coverage check with live availability and places and the issued rules."""
    lo = min(aware(shift.start) for shift in duties)
    hi = max(aware(shift.end) for shift in duties)
    data = domain_snapshot(db, workspace, operational=True, coverage_window=(lo, hi),
                           include_objectives=False, include_fairness=False, include_manifest=False)
    result = evaluate({**data, '_skip_staffing_quota': True}, explain_findings=False, _skip_rounds=True)
    found = {problem: set() for problem in (COVER, CLOSED, ROOM)}
    for finding in finding_observations(result):
        if finding['severity'] == 'error' and (problem := PROBLEMS.get(finding['code']) or _hours_closed_since(workspace, finding) and CLOSED):
            found[problem].add(finding['shift_id'])
            if problem == COVER:
                found[problem].update((finding.get('detail') or {}).get('affected_shift_ids', ()))
    return {shift.id: named for shift in duties
            if (named := next((problem for problem, ids in found.items() if shift.id in ids), None))}


def enabled(db, event):
    department = db.get(m.Department, event.department_id)
    return department is not None and event.payload['lead_hours'] in department.cover_alert_lead_hours


def still_short(db, event):
    """Asked again just before a push or an email: the duty still has the problem that the alert is about."""
    if not enabled(db, event) or (duty := current_duty(db, event)) is None:
        return False
    found = short_duties(db, duty.workspace, [duty.shift]).get(duty.shift.id)
    return found == event.payload.get('problem', COVER) and aware(duty.shift.start) > m.now()


def describe(duty, duties=1):
    start = aware(duty.shift.start).astimezone(ZoneInfo(duty.zone))
    if duties > 1:
        return f'{duties} duties need cover', (
            f'{duties} published duties are below their mandatory minimum cover. The first starts '
            f'{start:%a %d %b %Y at %H:%M}. Open Schedule to arrange cover.')
    if duty.problem != COVER:
        return duty.shift.type_snapshot['name'] + ROOM_WORDS[duty.problem], (
            f'The duty starting {start:%a %d %b %Y at %H:%M}. Open Schedule to choose another room.')
    return f'{duty.shift.type_snapshot["name"]} needs cover', (
        f'The duty starting {start:%a %d %b %Y at %H:%M} is below its mandatory minimum cover. '
        'Open Schedule to arrange cover.')

"""What comes into conflict when an archived published rota is restored, by the rule that Publish follows.

While a rota is archived no check counts its duties, so rotas published or changed meanwhile were checked without it.
Restoring puts it back in force at once. A mandatory finding therefore stops Restore as it stops Publish: what a reason
may excuse needs one, everything else is solved first, in the other rota or in a draft that takes this one's place
(`schedule.takes_over`). Nothing here writes, except the audit of the reasons."""
import json
from datetime import timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.errors import Problem
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, domain_snapshot, snapshot_hash
from packages.contracts.schemas import NEVER_OVERRIDDEN
from packages.domain.assignment_override import assignment_reason_allowed
from packages.domain.proposal_reconciliation import comparison
from packages.domain.rota_summary import COVERAGE_CODES, fix_list_context, normalized_check
from packages.domain.time import aware
from . import archive_effect, schedule
from .common import neutral_rota_name
from .planning_preparation import command_compute

QUICK_UNDO = timedelta(minutes=10)  # An archive undone this soon, with nothing changed, never reached anybody.
REASONED = 'Restored with a reason'  # Stands in for the reasons while the rest of the rota is judged as excused.


def input_revisions(db, department_id):
    """The counters that every change a check can read moves, as this transaction leaves them."""
    O, D = m.Organisation, m.Department
    return list(db.execute(select(O.input_revision, O.availability_revision).join(D, D.organisation_id == O.id)
                           .where(D.id == department_id)).one())


def unchanged(db, workspace):
    """Whether nothing that any check reads has changed since this rota was archived."""
    return (workspace.archive_state or {}).get('inputs') == input_revisions(db, workspace.department_id)


def split(data, findings):
    """(what must be solved, what a typed reason may admit), as for a placement or an acknowledged cause at Submit.
    An unknown source fails closed."""
    sources = fix_list_context(data)['sources'] if findings else {}

    def excusable(finding):
        if assignment_reason_allowed(data, finding):
            return True
        detail = finding.get('detail') or {}
        kind = sources.get(json.dumps([finding.get('rule_id'), detail.get('line'), detail.get('slot')]), {}).get('kind')
        return bool(kind) and kind not in NEVER_OVERRIDDEN and finding['code'] not in COVERAGE_CODES
    return [f for f in findings if not excusable(f)], [f for f in findings if excusable(f)]


def sessions_of(finding):
    detail = finding.get('detail') or {}
    overlap = detail.get('overlap') or {}
    return {sid for sid in (finding.get('shift_id'), overlap.get('shift_id'), overlap.get('other_shift_id'),
                            detail.get('previous_shift_id'), detail.get('next_shift_id')) if sid}


def words(finding):
    """The conflict in a few words. A leave keeps its kind to itself, and another department its session's name."""
    detail = finding.get('detail') or {}
    if finding['code'] == 'MIN_REST' and 'actual_hours' in detail:
        return f"{detail['actual_hours']:g} h of rest, {detail['required_hours']:g} h needed"
    return {'TIME_OVERLAP': 'Double booking', 'UNAVAILABLE': 'On approved leave or away',
            'PERSON_INACTIVE': 'No longer active here', 'EXTERNAL_ROTATION': 'Away on a rotation'}.get(
                finding['code'], finding['message'])


def own_findings(db, workspace, publication):
    """The rota with today's people, leave and safety rules: (what must be solved, what a reason may excuse, its data)."""
    from packages.domain.validation import evaluate
    data = domain_snapshot(db, workspace, operational=True)
    issued = normalized_check(publication.validation) or {}
    issued = {**issued, 'valid': issued.get('valid', True), 'findings': issued.get('findings', [])}
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def new(value):
        # A gap that was accepted when it was published is no news.
        return comparison(issued, evaluate({**value, **budget}, _skip_rounds=True))['new_or_worse_findings']

    def compute():
        solve, reasoned = split(data, new(data))
        if not reasoned:
            return solve, []
        # Excused people count as cover again, so judge what is left with their reasons in place.
        placed = {(f.get('shift_id'), f.get('person_id')) for f in reasoned}
        excused = {**data, 'shifts': [{**row, 'participants': [
            {**p, 'override_reason': REASONED} if (row['id'], p['person_id']) in placed else p for p in row['participants']]}
            for row in data['shifts']]}
        return split(data, new(excused))[0], reasoned
    solve, reasoned = command_compute(db, 'restore_check', data, compute, options={'issued': publication.fingerprint})
    return solve, reasoned, data


def neighbour_findings(db, workspace, neighbour):
    """What a published rota nearby gains when this one counts again: (what must be solved, what a reason excuses, data)."""
    from packages.domain.validation import evaluate
    without = domain_snapshot(db, neighbour, operational=True)
    with schedule.counting(db, workspace):
        data = domain_snapshot(db, neighbour, operational=True)
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def compute():
        before, after = (evaluate({**value, **budget}, _skip_rounds=True) for value in (without, data))
        return split(data, comparison(before, after)['new_or_worse_findings'])
    solve, reasoned = command_compute(db, 'restore_check', data, compute, options={'without': without['fingerprint']})
    return solve, reasoned, data


def effect(db, actor, workspace, publication):
    """The conflicts of restoring `workspace`, one row per person and duties, and the drafts that will be checked again.

    `kind`: `solve` (Restore waits), `reason` (it needs one), `over` (every duty concerned has ended: shown only)."""
    now = m.now()
    today = now.astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
    drafts = [row for row in archive_effect.readers(db, actor, workspace, archived=True)['rotas'] if row['status'] != 'published']
    known = {'publication_id': publication.id, 'starts_on': publication.starts_on.isoformat(),
             'ends_on': schedule.until(publication).isoformat(), 'drafts': drafts}
    if unchanged(db, workspace):
        return {**known, 'unchanged': True, 'conflicts': []}
    checks = [own_findings(db, workspace, publication)]
    first, last = publication.starts_on - SNAPSHOT_WINDOW_PADDING, schedule.until(publication) + SNAPSHOT_WINDOW_PADDING
    for other in schedule.current_publications(db, [workspace.department_id], max(first, today), last, light=True):
        if other.workspace_id != workspace.id:
            row = db.get(m.Workspace, other.workspace_id, options=(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
            checks.append(neighbour_findings(db, workspace, row))
    names, rows = {}, {}
    for solve, reasoned, data in checks:
        sessions = {row['id']: row for row in data['shifts']}
        for finding, kind in [*((f, 'solve') for f in solve), *((f, 'reason') for f in reasoned)]:
            ids = sorted(sessions_of(finding) & sessions.keys(), key=lambda sid: (sessions[sid]['start'], sid))
            key = snapshot_hash([finding['code'], finding.get('person_id'), ids, str(finding.get('start')) if not ids else None])
            ends = [aware(sessions[sid]['end']) for sid in ids] or [aware(finding['end'])] * bool(finding.get('end'))
            if ends and max(ends) <= now:
                kind = 'over'
            # Both rotas report one double booking; where either says it must be solved, it must.
            if key in rows and (rows[key]['kind'], kind) != ('reason', 'solve'):
                continue
            duties = []
            for sid in ids:
                row = sessions[sid]
                wid = row['workspace_id']
                if wid not in names:
                    owner = db.get(m.Workspace, wid)
                    names[wid] = neutral_rota_name(owner.name) if owner.department_id == workspace.department_id else None
                if names[wid] is None:
                    duties.append({'outside': True})  # Another department's: no name, time or rota.
                    continue
                duties.append({'shift_id': sid, 'name': row['type_snapshot']['name'], 'start': row['start'], 'end': row['end'],
                               'workspace_id': wid, 'rota': names[wid], 'restored': wid == workspace.id})
            person = data['people'].get(finding.get('person_id')) or {}
            rows[key] = {'key': key, 'kind': kind, 'code': finding['code'], 'what': words(finding),
                         'person_id': finding.get('person_id'), 'person': person.get('display_name'), 'duties': duties,
                         'rule_id': finding.get('rule_id')}
    order = {'solve': 0, 'reason': 1, 'over': 2}
    return {**known, 'unchanged': False, 'conflicts': sorted(rows.values(), key=lambda row: (
        order[row['kind']], next((d['start'] for d in row['duties'] if 'start' in d), ''), row['key']))}


def require_solved(db, actor, workspace, publication, reasons):
    """Refuse a Restore that would pass a mandatory finding silently; record each reason with its person and duties."""
    found = effect(db, actor, workspace, publication)
    solve = [row for row in found['conflicts'] if row['kind'] == 'solve']
    asked = [row for row in found['conflicts'] if row['kind'] == 'reason']
    missing = [row for row in asked if not reasons.get(row['key'])]
    if solve or missing:
        count = len(solve) or len(missing)
        said = '; '.join(' · '.join(filter(None, (row['person'], row['what']))) for row in (solve or missing)[:3])
        raise Problem(409, 'RESTORE_CONFLICTS', f"{said}{f' and {count - 3} more' if count > 3 else ''}. " + (
            'Solve this first: change the later rota, or change this one before it comes back.' if solve
            else 'Give a reason for each in Archived rotas › Restore.'), found)
    for row in asked:
        db.add(m.AuditEvent(department_id=workspace.department_id, actor_id=actor.identity_id, target_id=workspace.id,
            action='workspace.restore', reason=reasons[row['key']], correlation_id=db.info.get('correlation_id', 'restore'),
            detail={'excused': row['code'], 'person_id': row['person_id'], 'rule_id': row['rule_id'],
                    'shift_ids': [d['shift_id'] for d in row['duties'] if 'shift_id' in d]}))
    return found


def tell(db, actor, workspace, publication, *, quietly):
    """The notice of a publication, once: not for a rota that is over, nor while the first one still waits to be sent."""
    from .common import outbox
    today = m.now().astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
    waiting = db.scalar(select(m.Outbox.id).where(m.Outbox.department_id == workspace.department_id, m.Outbox.state == 'queued',
        m.Outbox.event_key == 'publication:' + publication.id).limit(1))
    if quietly or waiting or schedule.until(publication) <= today:
        return False
    outbox(db, actor, f'publication:{publication.id}:restored:{workspace.revision}', 'publication', {
        'publication_id': publication.id, 'sequence': publication.sequence, 'workspace_name': neutral_rota_name(workspace.name),
        'supersedes_id': None, 'person_changes': {}})
    return True

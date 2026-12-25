"""What comes into conflict when an archived published rota is restored, by the rule that Publish follows.

While a rota is archived no check counts its duties, so rotas published or changed meanwhile were checked without it.
Restoring puts it back in force at once. A mandatory finding therefore stops Restore as it stops Publish. What a reason
may excuse needs one, and a second person: only somebody who could approve their own rota alone gives it here. Everything
else is solved first, in the other rota or in a draft that takes this one's place (`schedule.takes_over`) and is checked,
approved and published like any other. Nothing here writes, except the audit of the reasons."""
import json
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.errors import Problem
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, domain_snapshot, snapshot_hash
from packages.contracts.schemas import NEVER_OVERRIDDEN
from packages.domain.assignment_override import assignment_reason_allowed
from packages.domain.finding_causes import COVERAGE_CODES
from packages.domain.proposal_reconciliation import comparison
from packages.domain.rota_summary import fix_list_context, normalized_check
from packages.domain.time import aware, local_midnight
from . import archive_effect, independence, reviews, schedule
from .common import neutral_rota_name
from .planning_preparation import command_compute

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


def advice(before, after):
    """New advisory findings. Compared with every old one, so a gap that only became milder is no news."""
    return [f for f in comparison(before, after, severities=('error', 'warning'))['new_or_worse_findings']
            if f['severity'] == 'warning']


def own_findings(db, workspace, publication):
    """The rota with today's people, leave and safety rules: (what must be solved, what a reason may excuse, what is only
    advice, its data)."""
    from packages.domain.validation import evaluate
    data = domain_snapshot(db, workspace, operational=True)
    issued = normalized_check(publication.validation) or {}
    issued = {**issued, 'valid': issued.get('valid', True), 'findings': issued.get('findings', [])}
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def check(value):
        return evaluate({**value, **budget}, _skip_rounds=True)

    def new(result):
        # A gap that was accepted when it was published is no news.
        return comparison(issued, result)['new_or_worse_findings']

    def compute():
        now = check(data)
        solve, reasoned = split(data, new(now))
        if not reasoned:
            return solve, [], advice(issued, now)
        # Excused people count as cover again, so judge what is left with their reasons in place.
        placed = {(f.get('shift_id'), f.get('person_id')) for f in reasoned}
        excused = {**data, 'shifts': [{**row, 'participants': [
            {**p, 'override_reason': REASONED} if (row['id'], p['person_id']) in placed else p for p in row['participants']]}
            for row in data['shifts']]}
        return split(data, new(check(excused)))[0], reasoned, advice(issued, now)
    return *command_compute(db, 'restore_check', data, compute, options={'issued': publication.fingerprint}), data


def neighbour_findings(db, workspace, neighbour):
    """What a published rota nearby gains when this one counts again, as `own_findings` gives it."""
    from packages.domain.validation import evaluate
    without = domain_snapshot(db, neighbour, operational=True)
    with schedule.counting(db, workspace):
        data = domain_snapshot(db, neighbour, operational=True)
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def compute():
        before, after = (evaluate({**value, **budget}, _skip_rounds=True) for value in (without, data))
        return *split(data, comparison(before, after)['new_or_worse_findings']), advice(before, after)
    return *command_compute(db, 'restore_check', data, compute, options={'without': without['fingerprint']}), data


def effect(db, actor, workspace, publication):
    """The conflicts of restoring `workspace`, one row per person and duties, and the drafts that will be checked again.

    `kind`: `solve` (Restore waits), `reason` (it needs one), `over` (every duty concerned has ended: shown only).
    `alone`: whether this person's reason is enough (`reviews.approves_alone`). `advice`: advisory, shown only."""
    now = m.now()
    today = now.astimezone(ZoneInfo(schedule.zone_of(db, workspace.department_id))).date()
    drafts = [row for row in archive_effect.readers(db, actor, workspace, archived=True)['rotas'] if row['status'] != 'published']
    known = {'publication_id': publication.id, 'starts_on': publication.starts_on.isoformat(),
             'ends_on': schedule.until(publication).isoformat(), 'drafts': drafts,
             'alone': reviews.approves_alone(db, actor, workspace),
             # A newer rota was published for its later days: it comes back without them.
             'taken': (workspace.archive_state or {}).get('taken')}
    if unchanged(db, workspace):
        return {**known, 'unchanged': True, 'conflicts': [], 'advice': []}
    checks = [own_findings(db, workspace, publication)]
    first, last = publication.starts_on - SNAPSHOT_WINDOW_PADDING, schedule.until(publication) + SNAPSHOT_WINDOW_PADDING
    for other in schedule.current_publications(db, [workspace.department_id], max(first, today), last, light=True):
        if other.workspace_id != workspace.id:
            row = db.get(m.Workspace, other.workspace_id, options=(defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
            checks.append(neighbour_findings(db, workspace, row))
    names, rows = {}, {}
    order = {'solve': 0, 'reason': 1, 'advice': 2, 'over': 3}
    for solve, reasoned, advised, data in checks:
        sessions = {row['id']: row for row in data['shifts']}
        for finding, kind in [*((f, 'solve') for f in solve), *((f, 'reason') for f in reasoned),
                              *((f, 'advice') for f in advised)]:
            ids = sorted(sessions_of(finding) & sessions.keys(), key=lambda sid: (sessions[sid]['start'], sid))
            key = snapshot_hash([finding['code'], finding.get('person_id'), ids, str(finding.get('start')) if not ids else None])
            ends = [aware(sessions[sid]['end']) for sid in ids] or [aware(finding['end'])] * bool(finding.get('end'))
            if ends and max(ends) <= now:
                if kind == 'advice':
                    continue
                kind = 'over'
            # Both rotas report one double booking; the stricter answer holds.
            if key in rows and order[rows[key]['kind']] <= order[kind]:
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
    found = sorted(rows.values(), key=lambda row: (
        order[row['kind']], next((d['start'] for d in row['duties'] if 'start' in d), ''), row['key']))
    return {**known, 'unchanged': False, 'conflicts': [row for row in found if row['kind'] != 'advice'],
            'advice': [row for row in found if row['kind'] == 'advice']}


def require_solved(db, actor, workspace, publication, reasons):
    """Refuse a Restore that would pass a mandatory finding silently or without a second person; record each reason with
    its person and duties."""
    found = effect(db, actor, workspace, publication)
    solve = [row for row in found['conflicts'] if row['kind'] == 'solve']
    asked = [row for row in found['conflicts'] if row['kind'] == 'reason']
    missing = [row for row in asked if not reasons.get(row['key'])]
    second = asked if not found['alone'] else []
    if stopped := solve or second or missing:
        count = len(stopped)
        said = '; '.join(' · '.join(filter(None, (row['person'], row['what']))) for row in stopped[:3])
        raise Problem(409, 'RESTORE_CONFLICTS', f"{said}{f' and {count - 3} more' if count > 3 else ''}. " + (
            'Solve this first: change the later rota, or change this one before it comes back.' if solve
            else 'A second person has to approve this: change this rota before it comes back.' if second
            else 'Give a reason for each in Archived rotas › Restore.'), found)
    for n, row in enumerate(asked):
        # Their own decision, as at Approve: a real reason, one mark in the audit and one notice to approvers and auditors.
        independence.ensure(db, actor, 'rota.approve', False, 'A second person has to approve this', reasons[row['key']],
                            workspace.id, record_decision=n == 0)
        db.add(m.AuditEvent(department_id=workspace.department_id, actor_id=actor.identity_id, target_id=workspace.id,
            action='workspace.restore', reason=reasons[row['key']], correlation_id=db.info.get('correlation_id', 'restore'),
            detail={'excused': row['code'], 'person_id': row['person_id'], 'rule_id': row['rule_id'],
                    'shift_ids': [d['shift_id'] for d in row['duties'] if 'shift_id' in d]}))
    return found


def tell(db, actor, workspace, publication):
    """Who hears that a restored rota is back: exactly the people who were sent that their duties are withdrawn, however
    soon it came back. It depends on that notice alone, never on a time: whoever was not sent it hears nothing.

    One more case: the first notice of this publication still waited when the rota was archived, and the worker dropped it.
    Then nobody knows of the rota yet, and it goes out now."""
    from .archive_effect import withdrawn_key
    from .common import outbox
    known = 'publication:' + publication.id
    back_key, O = known + ':restored:', m.Outbox
    # Every word about this archive, newest first. Locked: a delivery under way ends first, so its people count as told.
    said = list(db.scalars(select(O).where(O.department_id == workspace.department_id,
        or_(O.event_key.startswith(withdrawn_key(publication.id)), O.event_key.startswith(back_key)))
        .order_by(O.created_at.desc(), O.seq.desc()).with_for_update().execution_options(populate_existing=True)))
    for event in said:
        if event.state in ('queued', 'retry', 'failed'):  # A failed one could still be sent by hand.
            event.state = 'superseded'
    # What counts is the last thing they were sent, not what was written: a "back" the worker dropped told nobody.
    last = next((event for event in said if event.state == 'available_in_app'), None)
    sent = last is not None and not last.event_key.startswith(back_key)
    now, end = m.now(), local_midnight(schedule.until(publication), schedule.zone_of(db, workspace.department_id))
    announced = db.scalar(select(m.Outbox.state).where(m.Outbox.department_id == workspace.department_id,
        or_(m.Outbox.event_key == known, m.Outbox.event_key.startswith(known + ':announced:')))
        .order_by(m.Outbox.created_at.desc(), m.Outbox.seq.desc()).limit(1))
    payload = {'publication_id': publication.id, 'sequence': publication.sequence, 'workspace_name': neutral_rota_name(workspace.name)}
    if announced == 'superseded' and now < end:
        outbox(db, actor, f'{known}:announced:{workspace.revision}', 'publication', {**payload, 'supersedes_id': None, 'person_changes': {}})
        return True
    if not sent:
        return False
    # The duties each of them was told are gone, as far as they are back and still to come.
    back = {pid: {'removed': [], 'added': duties} for pid, change in last.payload['person_changes'].items()
            if (duties := [duty for duty in change['removed'] if now < aware(duty['start']) < end])}
    if not back:
        return False
    # Only the people named here are told, not everybody on the rota.
    outbox(db, actor, f'{back_key}{workspace.revision}', 'publication', {**payload, 'supersedes_id': publication.id,
        'person_changes': back, 'back': True})
    return True

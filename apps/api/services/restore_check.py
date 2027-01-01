"""What comes into conflict when an archived published rota is restored, by the rule that Publish follows.

While a rota is archived no check counts its duties, so rotas published or changed meanwhile were checked without it.
Restoring puts it back in force at once. A mandatory finding therefore stops Restore as it stops Publish. What a reason
may excuse needs one, and a second person: only somebody who could approve their own rota alone gives it here. Everything
else is solved first, in the other rota or in a draft that takes this one's place (`schedule.takes_over`) and is checked,
approved and published like any other. Nothing here writes, except the audit of the reasons."""
import json
from functools import cache, partial
from zoneinfo import ZoneInfo

from sqlalchemy import or_, select
from sqlalchemy.orm import defer

from apps.api import models as m
from apps.api.errors import Problem
from apps.api.snapshots import SNAPSHOT_WINDOW_PADDING, domain_snapshot, snapshot_hash
from packages.contracts.schemas import NEVER_OVERRIDDEN
from packages.domain.assignment_override import assignment_reason_allowed
from packages.domain.conditions import active_rules, counting_views, reported_rule_id
from packages.domain.finding_causes import COVERAGE_CODES
from packages.domain.finding_identity import finding_key
from packages.domain.proposal_reconciliation import comparison
from packages.domain.rota_summary import fix_list_context, normalized_check
from packages.domain.time import aware, local_midnight, overlaps
from packages.domain.validation import workload_selected
from . import archive_effect, independence, reviews, schedule
from .audit_log import record_event
from .common import neutral_rota_name
from .planning_preparation import command_compute

# Limits that count duties in a window: the check hangs them on the person's first duty in the rota, whichever breaks them.
COUNTED = frozenset({'MAX_HOURS', 'MAX_DUTIES', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS'})
HEADCOUNT = frozenset({'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP'})
ABSENT = frozenset({'NOT_ELIGIBLE', 'UNAVAILABLE', 'EXTERNAL_ROTATION', 'RESTRICTION'})  # Booked, but no cover.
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
    more = [(part.get('detail') or {}).get('overlap') or {} for part in detail.get('derived_findings') or []]
    return {sid for sid in (finding.get('shift_id'), detail.get('previous_shift_id'), detail.get('next_shift_id'),
                            detail.get('from_shift_id'), detail.get('to_shift_id'),
                            *(row.get(key) for row in (overlap, *more) for key in ('shift_id', 'other_shift_id'))) if sid}


def in_window(data, finding, sessions, rules):
    """The person's duties that a limit counts in its window, or None for a finding about the very duties it names.

    Which duties a scoped limit counts is the check's own answer (`workload_selected`); for any other rule over a window
    every duty of the person in it counts, so nothing passes as over that could still be changed."""
    pid, named = finding.get('person_id'), sessions_of(finding) & sessions.keys()
    if not (pid and finding.get('start') and finding.get('end')):
        return None
    start, end = aware(finding['start']), aware(finding['end'])
    if finding['code'] not in COUNTED and (len(named) > 1 or any(
            aware(sessions[sid]['start']) <= start and end <= aware(sessions[sid]['end']) for sid in named)):
        return None
    entries = sorted(((s, p, aware(p['start']), aware(p['end'])) for s in sessions.values() for p in s['participants']
                      if p['person_id'] == pid), key=lambda row: (row[2], row[3], row[0]['id']))
    if finding['code'] in COUNTED:
        detail = finding.get('detail') or {}
        rules = [p for p in rules() if reported_rule_id(p) == finding.get('rule_id')
                 and all((p.get('template_line') or {}).get(k) == detail.get(k) for k in ('line', 'slot'))]
        if views := counting_views({**data, 'policies': rules}, rules):
            entries = [row for view in views for row in workload_selected(data, view, pid, entries)[0]]
    return {s['id'] for s, _, a, b in entries if s['id'] in sessions and overlaps(start, end, a, b)}


def words(finding):
    """The conflict in a few words. A leave keeps its kind to itself, and another department its session's name."""
    detail = finding.get('detail') or {}
    if finding['code'] == 'MIN_REST' and 'actual_hours' in detail:
        return f"{detail['actual_hours']:g} h of rest, {detail['required_hours']:g} h needed"
    if finding['code'] == 'NOT_ELIGIBLE':
        why = detail.get('qualification_failures') or ()
        return ('No longer active here' if 'PERSON_INACTIVE' in why else
                'No longer in this department' if 'MEMBERSHIP_MISSING' in why else 'Not cleared for this duty')
    return {'TIME_OVERLAP': 'Double booking', 'UNAVAILABLE': 'On approved leave or away',
            'EXTERNAL_ROTATION': 'Away on a rotation'}.get(
                finding['code'], finding['message'])


def said_once(solve, reasoned):
    """`solve` without the cover gaps that only follow from somebody named for the same session, who does not count there."""
    absent = {}
    for finding in (*solve, *reasoned):
        if finding['code'] in ABSENT and finding.get('person_id'):
            absent.setdefault(finding.get('shift_id'), []).append(finding)

    def explained(gap):
        detail = gap.get('detail') or {}
        if not {'required', 'available'} <= detail.keys() or detail.get('derived_findings') or not (gap.get('start') and gap.get('end')):
            return False
        people = {f['person_id'] for f in absent.get(gap.get('shift_id'), ())
                  if overlaps(aware(f['start']), aware(f['end']), aware(gap['start']), aware(gap['end']))}
        return len(people) >= detail['required'] - detail['available']
    return [f for f in solve if f['code'] not in HEADCOUNT or not explained(f)]


def advice(before, after):
    """New advisory findings. Compared with every old one, so a gap that only became milder is no news."""
    return [f for f in comparison(before, after, severities=('error', 'warning'))['new_or_worse_findings']
            if f['severity'] == 'warning']


def own_findings(db, workspace, publication):
    """The rota with today's people, leave and safety rules, and its other limits as published: (what must be solved, what a
    reason may excuse, what is only advice, its data)."""
    from packages.domain.validation import evaluate
    data = domain_snapshot(db, workspace, operational=True, current_safety=True)
    issued = normalized_check(publication.validation) or {}
    issued = {**issued, 'valid': issued.get('valid', True), 'findings': issued.get('findings', [])}
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def check(value):
        return evaluate({**value, **budget}, _skip_rounds=True)

    def key(finding):
        return finding_key({name: value for name, value in finding.items() if name != 'change'})

    def new(result):
        # A gap that was accepted when it was published is no news, nor when its rule was edited since: that is a new record
        # with the same content, so the second comparison leaves out which rule says it.
        same = {key(f) for f in comparison(issued, result, protect_intervals=False)['new_or_worse_findings']}
        return [f for f in comparison(issued, result)['new_or_worse_findings'] if key(f) in same]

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
    without = domain_snapshot(db, neighbour, operational=True, current_safety=True)
    with schedule.counting(db, workspace):
        data = domain_snapshot(db, neighbour, operational=True, current_safety=True)
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}

    def compute():
        before, after = (evaluate({**value, **budget}, _skip_rounds=True) for value in (without, data))
        return *split(data, comparison(before, after)['new_or_worse_findings']), advice(before, after)
    return *command_compute(db, 'restore_check', data, compute, options={'without': without['fingerprint']}), data


def effect(db, actor, workspace, publication):
    """The conflicts of restoring `workspace`, one row per person and duties, and the drafts that will be checked again.

    `kind`: `solve` (Restore waits), `reason` (it needs one), `over` (nothing in it can be changed any more: shown only).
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
    names, found, known_sessions = {}, {}, {}
    order = {'solve': 0, 'reason': 1, 'advice': 2, 'over': 3}
    for solve, reasoned, advised, data in checks:
        solve = said_once(solve, reasoned)
        sessions = {row['id']: row for row in data['shifts']}
        known_sessions.update(sessions)
        rules = cache(partial(active_rules, data['policies'], context=data))
        for finding, kind in [*((f, 'solve') for f in solve), *((f, 'reason') for f in reasoned),
                              *((f, 'advice') for f in advised)]:
            ids = sessions_of(finding) & sessions.keys()
            counted = in_window(data, finding, sessions, rules)
            closed = bool(finding.get('end')) and aware(finding['end']) <= now
            if counted is None:
                # A finding about a whole group names no session, only which ones it adds up.
                about_all = ids or set((finding.get('detail') or {}).get('affected_shift_ids') or ()) & sessions.keys()
                over = all(aware(sessions[sid]['end']) <= now for sid in about_all) if about_all else closed
            else:
                # Over with its window, or when nothing that counts in it can be changed any more. What can is named.
                left = {sid for sid in counted if aware(sessions[sid]['end']) > now}
                over = closed or bool(counted) and not left
                ids = (counted if over else left) or ids
            if over and kind == 'advice':
                continue
            kind = 'over' if over else kind
            about = (finding['code'], finding.get('person_id'), finding.get('rule_id') if counted is not None else None,
                     None if counted is not None else tuple(sorted(ids)) or str(finding.get('start')))
            # Both rotas report one double booking, and one limit is broken in several windows: the stricter answer holds.
            seen = found.get(about)
            if seen and order[seen['kind']] < order[kind]:
                continue
            if seen and seen['kind'] == kind:
                seen['ids'] |= ids
                continue
            person = data['people'].get(finding.get('person_id')) or {}
            from .finding_privacy import generic_message, is_other_department_rest_finding
            policies_by_id = data.get('_policies_by_id')
            if policies_by_id is None:
                policies_by_id = data['_policies_by_id'] = {
                    p['id']: p for p in data.get('policies') or () if isinstance(p, dict) and p.get('id')
                }
            hidden_other = is_other_department_rest_finding(finding, policies_by_id, workspace.department_id)
            found[about] = {'kind': kind, 'ids': set(ids), 'since': str(finding.get('start')), 'code': finding['code'],
                            'what': generic_message(finding['code']) if hidden_other else words(finding),
                            'person_id': finding.get('person_id'),
                            'person': person.get('display_name'),
                            'rule_id': None if hidden_other else finding.get('rule_id'),
                            # In a draft its reason is only taken while the person is put on the duty.
                            'put_on_again': kind == 'reason' and assignment_reason_allowed(data, finding)}

    def duty(sid):
        row = known_sessions[sid]
        wid = row['workspace_id']
        if wid not in names:
            owner = db.get(m.Workspace, wid)
            names[wid] = neutral_rota_name(db, owner) if owner.department_id == workspace.department_id else None
        if names[wid] is None:
            return {'outside': True}  # Another department's: no name, time or rota.
        return {'shift_id': sid, 'name': row['type_snapshot']['name'], 'start': row['start'], 'end': row['end'],
                'workspace_id': wid, 'rota': names[wid], 'restored': wid == workspace.id}
    rows = []
    for about, row in found.items():
        ids, since = sorted(row.pop('ids'), key=lambda sid: (known_sessions[sid]['start'], sid)), row.pop('since')
        # A reason belongs to these duties: with another one the row is a new one and asks again.
        rows.append({'key': snapshot_hash([*about[:3], ids, None if ids else since]), **row, 'duties': [duty(sid) for sid in ids]})
    rows.sort(key=lambda row: (order[row['kind']], next((d['start'] for d in row['duties'] if 'start' in d), ''), row['key']))
    return {**known, 'unchanged': False, 'conflicts': [row for row in rows if row['kind'] != 'advice'],
            'advice': [row for row in rows if row['kind'] == 'advice']}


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
            else 'A second person has to approve this: change this rota before it comes back.' + (
                ' Take the person off the duty and put them on again with the reason, or give it to somebody else.'
                if any(row['put_on_again'] for row in second) else '') if second
            else 'Give a reason for each in Archived rotas › Restore.'), found)
    if not asked:
        return found
    approval_context = {'permissions': independence.active_permissions(db, workspace.department_id)}
    for n, row in enumerate(asked):
        # Their own decision, as at Approve: a real reason, one mark in the audit and one notice to approvers and auditors.
        reason = reasons[row['key']]
        independence.ensure(db, actor, 'rota.approve', False, 'A second person has to approve this', reason,
                            workspace.id, context=approval_context, record_decision=n == 0)
        record_event(db, actor, 'workspace.restore', reason=reason, target_id=workspace.id,
                     detail={'excused': row['code'], 'person_id': row['person_id'], 'rule_id': row['rule_id'],
                             'shift_ids': [d['shift_id'] for d in row['duties'] if 'shift_id' in d]})
    return found


def tell(db, actor, workspace, publication):
    """Tell whoever's last word no longer holds now that the rota is back (`last_word`); at an Undo that is nobody.

    Asked here and once more when it is sent. One more case: the rota was archived before the notice of this version went
    out, and the worker dropped it. It goes out now, to the people whom it still concerns."""
    from . import last_word
    from .archive_effect import withdrawn_key
    from .common import outbox
    known, O = 'publication:' + publication.id, m.Outbox
    back = known + ':restored:'
    # Every word about this version, newest first. Locked: a delivery under way ends first, so its people count as told.
    words = list(db.scalars(select(O).where(O.department_id == workspace.department_id,
        or_(O.event_key == known, O.event_key.startswith(known + ':')))
        .order_by(O.created_at.desc(), O.seq.desc()).with_for_update().execution_options(populate_existing=True)))
    sent = next((event for event in words if event.state == last_word.SENT), None)
    withdrawn = sent is not None and sent.event_key.startswith(withdrawn_key(publication.id))
    for event in words:
        # A failed one could still be sent by hand. The version's own notice is right as long as nobody read of the archive.
        if event.state in ('queued', 'retry', 'failed') and (withdrawn or event.event_key.startswith((back, withdrawn_key(publication.id)))):
            event.state = 'superseded'
    db.flush()
    own = next((event for event in words if not event.event_key.startswith((back, withdrawn_key(publication.id)))), None)
    if own is not None and own.state in ('queued', 'retry', 'failed'):
        return False
    if m.now() >= local_midnight(schedule.until(publication), schedule.zone_of(db, workspace.department_id)):
        return False
    dropped = own is not None and own.state == 'superseded'
    changes, _ = last_word.differences(db, publication, first=m.now())
    if not (dropped or changes):
        return False
    payload = {'publication_id': publication.id, 'sequence': publication.sequence, 'workspace_name': neutral_rota_name(db, workspace),
               'person_changes': {}, 'from_told': True, 'upcoming': True}
    if dropped:
        outbox(db, actor, f'{known}:announced:{workspace.revision}', 'publication', {**payload, 'supersedes_id': publication.supersedes_id})
    else:  # Only the people named are told, not everybody on the rota.
        outbox(db, actor, f'{back}{workspace.revision}', 'publication', {**payload, 'supersedes_id': publication.id, 'back': True})
    return True

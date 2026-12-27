"""Recorded session teams and dated ranks, shared by duty readers and exports.

Ordering follows Planner's planner_teams.teamOrder; neither rank nor team leadership
implies a supervision relationship.
"""
from collections import defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from .time import aware, local_midnight
from .validation import categories_for, index_person_rows, role_on_duty


def team_order(participants, roster=None):
    """Keep each attendance row, head each person once, and terminate recorded cycles."""
    here = {p['person_id'] for p in participants}
    on_session = {p['person_id'] for p in (participants if roster is None else roster)}
    children = defaultdict(list)
    roots = []
    for index, p in enumerate(participants):
        supervisor = p.get('supervisor_person_id')
        if supervisor and supervisor != p['person_id'] and supervisor in here:
            children[supervisor].append(index)
        else:
            roots.append(index)
    seen, headed, result = set(), set(), []
    for root in [*roots, *range(len(participants))]:
        stack = [(root, 0)]
        while stack:
            index, depth = stack.pop()
            if index in seen:
                continue
            seen.add(index)
            p = participants[index]
            supervisor = p.get('supervisor_person_id')
            kids = [] if p['person_id'] in headed else children[p['person_id']]
            headed.add(p['person_id'])
            result.append({'p': p, 'depth': depth,
                'missing': bool(supervisor and supervisor != p['person_id'] and supervisor not in on_session),
                'trainees': len({participants[i]['person_id'] for i in kids})})
            stack.extend((i, depth + 1) for i in reversed(kids))
    return result


def team_facts(participants):
    """One bounded session index for Home's own duty and its named pairs."""
    children = defaultdict(dict)
    ranks = {p['person_id']: p.get('rank', '') for p in participants}
    ordered = team_order(participants)
    for entry in ordered:
        p = entry['p']
        supervisor = p.get('supervisor_person_id')
        if supervisor and supervisor != p['person_id']:
            children[supervisor][p['person_id']] = None
    result = {}
    for entry in ordered:
        p = entry['p']
        pid, supervisor = p['person_id'], p.get('supervisor_person_id')
        paired = [pid, supervisor, *children[pid]]
        result[p['id']] = {'rank': p.get('rank', ''), 'trainee_ids': list(children[pid]),
            'supervisor_not_on_session': entry['missing'],
            'pair_ranks': {person: ranks[person] for person in paired if person in ranks}}
    return result


def shown_role(participant):
    """The role that screens, exports and messages name: the label, or the stored role in a rota issued before there was one."""
    return participant.get('role_on_duty') or participant.get('participation') or 'staff'


def with_duty_ranks(data, shifts, *, issued=None):
    """Resolve only missing labels: the rank on the session's local day, and the role on the duty.
    Labels of an issued rota stay as they were frozen. `issued`: {workspace id: {assignment id: role}} of the duties here that
    are issued; none of them gets a role from today's ranks."""
    context = {**data, '_person_rows': index_person_rows(data)}
    zone = data.get('timezone') or data['organisation']['timezone']
    context['organisation'] = {**data.get('organisation', {}), 'timezone': zone}
    labels, issued = {}, issued or {}
    result = []
    for shift in shifts:
        day = aware(shift['start']).astimezone(ZoneInfo(zone)).date()
        start, end = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
        frozen = issued.get(shift.get('workspace_id'))
        participants = []
        for p in shift['participants']:
            key = p['person_id'], day
            if 'rank' in p:
                participants.append(p)
                continue
            if key not in labels:
                ranks = [context['categories'][rid] for rid in categories_for(context, p['person_id'], start, end)]
                labels[key] = ' / '.join(sorted({r.get('short_code') or r['name'] for r in ranks}))
            role = role_on_duty(context, shift, p) if frozen is None else frozen.get(p['id'])
            participants.append({**p, 'rank': labels[key], 'role_on_duty': role})
        result.append({**shift, 'participants': participants})
    return result


def own_and_paired(participants, person_id):
    """Project the selected person's own participation and their supervision pairs, without override reasons."""
    if person_id is None:
        return []
    mine = next((p for p in participants if p["person_id"] == person_id), None)
    supervisor = (mine or {}).get("supervisor_person_id")
    return [{key: value for key, value in p.items() if key != 'override_reason'} for p in participants
            if p["person_id"] in (person_id, supervisor) or p.get("supervisor_person_id") == person_id]


def session_supervision_summary(participants, *, supervisors=None, trainees=None):
    """Pure per-session supervision counts and per-supervisor named pairing breakdown.

    When callers supply validated ``supervisors`` and ``trainees`` (e.g. from ``validation.evaluate``),
    those authoritative sets are used directly. Otherwise, participants are classified from the role
    they are shown with (``shown_role``) and explicit ``supervisor_person_id`` links.
    """
    rows = [p for p in (participants or ()) if isinstance(p, dict) and p.get('person_id')]
    if trainees is None:
        trainee_rows = [
            p for p in rows
            if shown_role(p) == 'trainee'
            or (p.get('supervisor_person_id') and p['supervisor_person_id'] != p['person_id'])
        ]
    else:
        trainee_rows = [p for p in trainees if isinstance(p, dict) and p.get('person_id')]
    trainee_ids = sorted({p['person_id'] for p in trainee_rows})
    trainee_set = set(trainee_ids)
    if supervisors is None:
        paired_targets = {
            p['supervisor_person_id'] for p in trainee_rows
            if p.get('supervisor_person_id') and p['supervisor_person_id'] != p['person_id']
        }
        supervisor_ids = sorted({
            p['person_id'] for p in rows
            if p['person_id'] not in trainee_set
            and (shown_role(p) == 'supervisor' or p['person_id'] in paired_targets)
        })
    else:
        supervisor_ids = sorted({
            (p['person_id'] if isinstance(p, dict) else p)
            for p in supervisors
            if (p['person_id'] if isinstance(p, dict) else p)
        })
    supervisor_set = set(supervisor_ids)
    paired_by_supervisor = defaultdict(set)
    for p in trainee_rows:
        sup_id = p.get('supervisor_person_id')
        if sup_id and sup_id != p['person_id'] and sup_id in supervisor_set:
            paired_by_supervisor[sup_id].add(p['person_id'])
    breakdown = [
        {
            'supervisor_person_id': sup_id,
            'trainee_ids': sorted(paired_by_supervisor[sup_id]),
            'pairing_credit': len(paired_by_supervisor[sup_id]),
        }
        for sup_id in supervisor_ids
    ]
    return {
        'supervisor_count': len(supervisor_ids),
        'trainee_count': len(trainee_ids),
        'pairing_credit': sum(entry['pairing_credit'] for entry in breakdown),
        'supervisors': breakdown,
    }

"""Recorded session teams and dated ranks, shared by duty readers and exports.

Ordering follows Planner's planner_teams.teamOrder; neither rank nor team leadership
implies a supervision relationship.
"""
from bisect import bisect_right
from collections import defaultdict
from datetime import timedelta
from typing import get_args
from zoneinfo import ZoneInfo

from packages.contracts.schemas import ParticipationKind

from .time import aware, local_midnight
from .validation import categories_for, chosen_role, draft_type_safety_key, index_person_rows, role_on_duty

ROLES = frozenset(get_args(ParticipationKind))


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
    """The role that screens, exports and messages name: the label, or the stored role where there is none.
    An issued rota is never rewritten: a place without a role, or with one this version does not know, is staff."""
    return next((role for role in (participant.get('role_on_duty'), participant.get('participation')) if role in ROLES), 'staff')


def staff_place(participant):
    """The place as those read it who do not plan the rota: with the label only where it says "trainee" and the rank stands
    beside it. A role by skill is more than they are told of a colleague, so no other label is sent or hinted at."""
    if 'role_on_duty' not in participant or participant['role_on_duty'] == 'trainee' and 'rank' in participant:
        return participant
    return {key: value for key, value in participant.items() if key != 'role_on_duty'}


def staff_places(shifts):
    return [{**shift, 'participants': [staff_place(p) for p in shift['participants']]}
            if any('role_on_duty' in p for p in shift['participants']) else shift for shift in shifts]


def with_duty_ranks(data, shifts, *, issued=None):
    """Resolve only missing labels: the rank on the session's local day, and the role on the duty where it is not the stored
    one.
    Labels of an issued rota stay as they were frozen. `issued`: {publication id, or workspace id of a duty that
    names no publication: {assignment id: role}} of the duties here that are issued; none of them gets a role from today's ranks."""
    context = {**data, '_person_rows': index_person_rows(data)}
    zone = data.get('timezone') or data['organisation']['timezone']
    context['organisation'] = {**data.get('organisation', {}), 'timezone': zone}
    local, issued = ZoneInfo(zone), issued or {}
    # Ranks and skills change at local midnight, on few dates: between two of them each person's labels stay the same.
    dated = [*data.get('memberships', ()), *data.get('grants', ()), *(row for key in (
        'categories', 'capabilities', '_duty_categories', '_duty_capabilities') for row in data.get(key, {}).values())]
    changes = sorted({str(day) for row in dated for day in (row.get('starts_on'), row.get('ends_on')) if day})
    ranks, worked_out, days = {}, {}, {}

    def stretch(moment):
        day = moment.astimezone(local).date()
        if day not in days:
            days[day] = bisect_right(changes, day.isoformat())
        return day, days[day]
    result = []
    for shift in shifts:
        if all('rank' in p for p in shift['participants']):
            result.append(shift)
            continue
        day, since = stretch(aware(shift['start']))
        # A duty given without its type's definition has a rank and no role.
        frozen = issued.get(shift.get('publication_id') or shift.get('workspace_id'),
                            {} if (shift.get('type_snapshot') or {}).get('definition') is None else None)
        if frozen is None:
            rule = shift['type_snapshot']['definition'].get('supervision') or {}
            # What the role depends on beside the person and the days.
            duty = (draft_type_safety_key(shift) if data.get('_draft_type_safety') else shift.get('assignment_type_id'),
                    tuple(shift['service_ids']), rule.get('capability_id'), tuple(rule.get('trainee_category_ids', ())))
        participants = []
        for p in shift['participants']:
            if 'rank' in p:
                participants.append(p)
                continue
            pid = p['person_id']
            if (pid, since) not in ranks:
                held = [context['categories'][rid] for rid in categories_for(
                    context, pid, local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone))]
                ranks[pid, since] = ' / '.join(sorted({r.get('short_code') or r['name'] for r in held}))
            if frozen is not None:
                role = frozen.get(p.get('id'))
            elif (role := chosen_role(p)) is None:
                key = pid, duty, stretch(aware(p['start']))[1], stretch(aware(p['end']) - timedelta.resolution)[1]
                if key not in worked_out:
                    worked_out[key] = role_on_duty(context, shift, p)
                role = worked_out[key]
            participants.append({**p, 'rank': ranks[pid, since], **(
                {'role_on_duty': role} if role and role != (p.get('participation') or 'staff') else {})})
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

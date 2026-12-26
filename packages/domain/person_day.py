"""Which rule lines hold for one person on one day: the rota check's own answer for the sessions that day could have.

Quotas ask a different question (conditions.scope_has_duty_witness): whether a person belongs to a line at all. That
answer leaves a line's days and hours out on purpose, so it cannot say what holds on a Monday.
"""
from datetime import datetime, time, timedelta
import json
from itertools import combinations

from .conditions import (SESSION_FIELDS, ScopeContextLimit, SubjectContextBudgetExhausted, _requirements, absolute_values,
                         scope_applies, selector_scopes)
from .time import LocalTimeUnresolved, aware, zone_info
from .validation import (ancestor_ids, applicable_restriction_intervals, person_rows, policy_applies, scope_intervals,
                         session_scope, within_dates)

CLOCK_FIELDS = ('weekdays', 'start_time', 'end_time')
# What a commitment's count reads from the duty type, by what it counts.
COUNTED_FIELDS = {'session_units': ('session_units', 'session_unit_basis'), 'workload_credit': ('workload_credit_per_hour',),
                  'training_credit': ('training_credit_per_hour',)}
SETUP_FIELDS = ('service_ids', 'location_ids', 'assignment_type_ids')
MAX_CLINICS = 12  # ShiftInput.service_ids
MAX_SESSIONS = 4096


def _condition_lines(scopes):
    nodes = [line for scope in scopes for line in _requirements(scope)]
    while nodes:
        node = nodes.pop()
        if 'conditions' in node:
            nodes.extend(node['conditions'] or ())
        else:
            yield node


def _possible_sessions(data, scope, person_id, department_id, a, b, kind=None, commitment=None):
    """One session for every combination of duty type (or only `kind`), place and clinics this scope can tell apart,
    fewest clinics first; for a duty commitment's rule also those that its count can tell apart."""
    commitment = commitment or {}
    named, reads_skills = {field: [] for field in SETUP_FIELDS}, bool(commitment.get('participation'))
    counted = COUNTED_FIELDS.get(commitment.get('metric'), ()) + ('supervision',) * reads_skills
    if commitment.get('assignment_type_ids'):
        named['assignment_type_ids'].append(set(commitment['assignment_type_ids']))
    for line in _condition_lines(selector_scopes(data.get('policies', []), [scope], data.get('_line_index_cache'))):
        if line['field'] in named:
            values = absolute_values(line) or ()
            # "All of" needs each value; every other operator only asks whether one of them is there.
            named[line['field']] += [{v} for v in values] if line.get('op') == 'all' else [set(values)]
        reads_skills |= line['field'] == 'capability_ids'
    skills = {}
    for grant in person_rows(data, 'grants', person_id) if reads_skills else ():
        if grant.get('service_id') and not grant.get('revoked'):
            skills.setdefault(grant['service_id'], set()).add(
                (grant['capability_id'], str(grant.get('starts_on')), str(grant.get('ends_on'))))

    def distinct(rows, field, more, held=lambda rid: {rid}):
        found = {}
        for rid, row in sorted(data.get(rows, {}).items()):
            if row.get('department_id') == department_id:
                found.setdefault((tuple(bool(held(rid) & names) for names in named[field]), more(rid, row)), rid)
        return list(found.values())

    def setup(row):
        definition = row.get('definition') or {}
        return (definition.get('purpose', 'staffed'), bool(definition.get('allow_shared_services')),
                tuple(sorted(definition.get('allowed_location_type_ids') or ())), str([definition.get(field) for field in counted]))
    types = [(tid, *setup(data['types'][tid])) for tid in [kind] * bool(kind) or distinct('types', 'assignment_type_ids', lambda _, row: setup(row))]
    places = distinct('locations', 'location_ids', lambda _, row: row.get('location_type_id'), lambda lid: set(ancestor_ids(data, lid)))
    clinics = distinct('services', 'service_ids', lambda sid, _: frozenset(skills.get(sid, ())))
    for size in range(min(MAX_CLINICS, len(clinics)) + 1):
        for tid, purpose, shared, permitted, _ in types:
            if size == 0 and purpose == 'staffed' or size > 1 and not shared:
                continue
            for lid in places:
                if permitted and data['locations'][lid].get('location_type_id') not in permitted:
                    continue
                for service_ids in combinations(clinics, size):
                    # Nobody is known yet as the usual person of a session that does not exist.
                    yield {'id': 'possible-session', '_quota_subject_context': True, 'assignment_type_id': tid,
                           'location_id': lid, 'service_ids': service_ids, 'start': a, 'end': b}


def _sessions_to_try(data, *of):
    """The possible sessions, each paid from the budget that all lines of one request share with the quota reader."""
    budget = data.get('_quota_subject_context_budget')
    for tried, session in enumerate(_possible_sessions(data, *of)):
        spent = budget is not None and budget[0] <= 0
        if tried >= MAX_SESSIONS or spent:
            raise (SubjectContextBudgetExhausted if spent else ScopeContextLimit)(
                'These clinic-scoped quota conditions need a narrower scope or separate reconciliation')
        if budget is not None:
            budget[0] -= 1
        yield session


def _in_period(rule, a, b, zone):
    return rule['kind'] not in ('block_quota', 'balance_goal') or within_dates(
        {field: rule.get(field) for field in ('starts_on', 'ends_on')}, a, b, zone)


def _without_leave(copy):
    definition = copy['definition']
    return {**copy, 'definition': {**definition, 'rule': {**definition['rule'], 'leave_buffer_days': None}}}


def _commitment(copy):
    rule = copy['definition']['rule']
    return rule if rule['kind'] == 'block_quota' else None


def holds_on_day(data, copy, person_id, a, b):
    """Whether a rule copy (conditions.active_rules) applies to this person in some session within the local day [a, b).
    A session that runs past midnight is asked about on its own (`night_duty`).

    A line that depends on the person's leave is included without reading their leave, which not every reader may see.
    Raises ScopeContextLimit when too many kinds of session would have to be tried: then neither answer is known."""
    from .quotas import counted_periods, session_contributes
    zone, rule, scope = data['organisation']['timezone'], copy['definition']['rule'], copy['definition']['scope']
    if not within_dates(copy, a, b, zone) or not _in_period(rule, a, b, zone):
        return False
    # What depends on the session counts as met here, so "no" is final whatever the session is.
    if not scope_applies({**data, '_project_clinic_skills': {person_id}}, scope, person_id, None, a, b):
        return False
    clocks = [{field: scope[field] for field in CLOCK_FIELDS if field in scope}]
    if rule['kind'] == 'restriction':  # "no duties" can have days and hours of its own
        clocks.append({field: rule[field] for field in CLOCK_FIELDS})
    try:
        windows = [(a, b)]
        for clock in clocks:
            windows = [found for lo, hi in windows for found in scope_intervals(data, clock, None, lo, hi)]
        if not windows:
            return False
        commitment = _commitment(copy)
        periods = counted_periods(data, copy, person_id, a, b) if commitment else ()
        if commitment and not periods:
            return False
        return any(scope_applies(data, scope, person_id, shift, *windows[0]) and (
                       not commitment or any(session_contributes(data, periods, person_id, shift, *window) for window in windows))
                   for shift in _sessions_to_try(data, scope, person_id, copy['department_id'], a, b, None, commitment))
    except LocalTimeUnresolved:  # its hours begin or end at a time that the clocks skip or repeat
        day = a.astimezone(zone_info(zone)).weekday()
        return all(day in clock.get('weekdays', range(7)) for clock in clocks)


def night_duties(data, sessions, day, a, b):
    """The duties the department really has that begin on this local day [a, b) and run past its end, the earliest end
    first: these sessions, and duty types whose usual times cross midnight.

    A duty belongs to the day it begins on, as in the check. One that began the evening before is therefore part of the
    day before, also for the lines that it only meets after midnight."""
    zone = zone_info(data['organisation']['timezone'])
    found = [{**row, 'start': aware(row['start']), 'end': aware(row['end'])} for row in sessions]
    for tid, row in sorted(data['types'].items()):
        timing = (row.get('definition') or {}).get('default_timing') if row.get('active', True) else None
        if timing and timing['end_time'] <= timing['start_time']:
            start, end = (aware(datetime.combine(at, time.fromisoformat(timing[field]), zone)) for at, field in (
                (day, 'start_time'), (day + timedelta(days=1), 'end_time')))
            found.append({'assignment_type_id': tid, 'start': start, 'end': end})
    return sorted((duty for duty in found if a <= duty['start'] < b < duty['end']),
                  key=lambda duty: (duty['end'], duty['start'], duty['assignment_type_id']))


def night_duty(data, copy, person_id, duties):
    """The first of these `night_duties` that the rota check applies this copy to, or counts for it, else None. Raises
    ScopeContextLimit as `holds_on_day` does."""
    from .quotas import counted_periods, session_contributes
    zone = data['organisation']['timezone']
    commitment = _commitment(copy)
    restriction = _without_leave(copy) if copy['definition']['rule']['kind'] == 'restriction' else None
    counted = {}  # the periods by the days that a duty touches: many duties of one night touch the same
    for duty in duties:
        start, end = duty['start'], duty['end']
        if not _in_period(copy['definition']['rule'], start, end, zone) or commitment and not within_dates(copy, start, end, zone):
            continue
        sessions = [duty] if 'service_ids' in duty else _sessions_to_try(
            data, copy['definition']['scope'], person_id, copy['department_id'], start, end,
            duty['assignment_type_id'], commitment)
        try:
            days = tuple(at.astimezone(zone_info(zone)).date() for at in (start, end - timedelta(microseconds=1)))
            if commitment and days not in counted:
                counted[days] = counted_periods(data, copy, person_id, start, end)
            periods = counted.get(days, ())
            for session in sessions if periods or not commitment else ():
                # Whom a commitment counts a duty for is the count's own question: a maximum also takes what they are when it starts.
                if session_contributes(data, periods, person_id, session, start, end) if commitment else (
                        policy_applies(data, copy, person_id, session, start, end) and (restriction is None or next(
                            applicable_restriction_intervals(data, restriction, person_id, session, start, end), None))):
                    return duty
        except LocalTimeUnresolved:
            return duty  # rather one line too many than one left out
    return None
SESSION_KINDS = frozenset({'minimum_cover', 'maximum_participants', 'team_lead_requirement', 'handover_overlap', 'spread_evenly',
                           'supervision_continuity', 'absence_closure', 'staffing_combinations'})
_NUMBERS = frozenset({'comparison', 'amount', 'target_amount', 'target_strength', 'maximum_amount', 'starts_on', 'ends_on'})


def limited(rule):
    """What a rule's number is about: numbers that count the same thing share it, whichever rule sets them."""
    from .rule_map import rule_number
    field = (rule_number(rule) or {}).get('field')
    return json.dumps({key: value for key, value in rule.items() if key not in _NUMBERS and key != field}, sort_keys=True, default=str)


def _numbers(copy):
    line = copy.get('template_line') or {}
    return {(copy['id'], line.get('id'), key) for key in str(line.get('slot') or '').split('+')}


def day_lines(data, policies, copies, person_id, applies, unsettled):
    """Every line about this person on this day, as the check reads it: `holds`; `replaced`, by the more specific lines in
    `behind`; or `no_effect`: it applies, but is covered, as the lines in `behind` are always reached first (rule_no_effect.py).

    `copies`: the rule copies that hold (conditions.active_rules); `applies(data, copy)` asks the same of any copy, None
    when that is not known. `unsettled`: the ids of the rules with such a line, added to here. Of these only what surely
    holds is given: a line that is not known could be the one that replaces or covers another. What
    a session needs is not about one person: `session_needs` answers that."""
    from .conditions import catalogue_source_policy, multiple_versions
    from .rule_lines import bound_policies, expand, outranking_by_number
    from .rule_no_effect import without_effect
    parents = {ident: place.get('parent_id') for ident, place in (data.get('locations') or {}).items()}
    live = bound_policies(policies, data)
    versioned, holding = multiple_versions(live), set().union(*map(_numbers, copies)) if copies else set()
    rows = [(copy, 'holds', []) for copy in copies if not about_session(copy)]
    for policy in live:
        rule = policy['definition']['rule']
        if rule['kind'] != 'catalogue':
            continue
        lines = rule.get('lines') or []
        # Without precedence every line answers for itself; the ones that hold but lost a number were replaced.
        alone = [copy for copy in expand(catalogue_source_policy(policy, versioned), outrank=False) if not about_session(copy)]
        if not alone:
            continue
        if policy['id'] in unsettled:
            continue
        asked = {**data, 'policies': alone, '_line_index_cache': {}}
        answers = [applies(asked, copy) for copy in alone]
        if None in answers:
            unsettled.add(policy['id'])
            continue
        alone = [copy for copy, answer in zip(alone, answers) if answer]
        reached = {(copy.get('template_line') or {}).get('id') for copy in alone}
        winners = outranking_by_number(policy)
        index = {line.get('_source_identity', line['id']): n for n, line in enumerate(lines)}
        for copy in alone:
            lost = [key for _, _, key in _numbers(copy) - holding]
            if lost:
                behind = [lines[w]['id'] for key in lost for w in winners.get((index.get(copy['template_line']['id']), key), ()) if lines[w]['id'] in reached]
                rows.append((copy, 'replaced', behind))
        idle = {lines[n]['id']: [lines[k]['id'] for ks in found.values() for k in ks] for n, found in without_effect(
            policy, {line['id']: {person_id} if line['id'] in reached else set() for line in lines}, parents).items() if lines[n]['id'] in reached}
        rows = [(copy, 'no_effect', idle[copy['template_line']['id']]) if state == 'holds' and copy['id'] == policy['id']
                and (copy.get('template_line') or {}).get('id') in idle else (copy, state, behind) for copy, state, behind in rows]
    return [{'copy': copy, 'state': state, 'behind': sorted(set(behind)), 'group': limited(copy['definition']['rule'])}
            for copy, state, behind in rows]


def about_session(copy):
    """Whether a copy says what a session needs or gets, whoever is asked about."""
    rule = copy['definition']['rule']
    return rule['kind'] in SESSION_KINDS or rule['kind'] == 'allocation_preference' and bool(rule.get('session_priority'))


def session_needs(data, policies, sessions, day):
    """How many people each kind of session of this day needs and holds, by the rota check's own answer: one row for each
    duty type, clinic and place, with the needs of a rank or group beside those of everyone. `impossible`: two of its
    lines can never be met together (rule_conflicts.py)."""
    from .rule_conflicts import cannot_be_met
    from .rule_map import rule_number
    staffing = [copy for copy in data['policies'] if copy['definition']['rule']['kind'] in ('minimum_cover', 'maximum_participants')
                and not any(key.startswith('when_') and value for key, value in copy['definition']['rule'].items())
                and copy['definition']['severity'] == 'mandatory']
    # A rank's need holds in the session whoever works it, so its people are left out of the question.
    asked = {id(copy): {**copy, 'definition': {**copy['definition'], 'scope': session_scope(copy['definition']['scope'])}} for copy in staffing}
    against = {}
    for policy in policies:
        if policy['definition']['rule']['kind'] == 'catalogue' and any(copy['id'] == policy['id'] for copy in staffing):
            lines = policy['definition']['rule']['lines']
            for found in cannot_be_met(policy, data, day):
                against.setdefault(lines[found['line']]['id'], set()).update(lines[other['line']]['id'] for other in found['others'])
    seen = {}
    for row in sorted(sessions, key=lambda row: (aware(row['start']), row['assignment_type_id'])):
        key = row['assignment_type_id'], tuple(sorted(row['service_ids'])), row['location_id']
        if key in seen:
            continue
        cell = seen[key] = {'assignment_type_id': key[0], 'service_ids': list(key[1]), 'location_id': key[2], 'start': aware(row['start']).isoformat(),
                            'min': None, 'max': None, 'groups': [], 'lines': []}
        for copy in staffing:
            if not policy_applies(data, asked[id(copy)], None, row, aware(row['start']), aware(row['end'])):
                continue
            scope, line = copy['definition']['scope'], (copy.get('template_line') or {}).get('id')
            side, pick = ('min', max) if copy['definition']['rule']['kind'] == 'minimum_cover' else ('max', min)
            who = person_conditions(scope)
            holder = cell if not who else next((group for group in cell['groups'] if group['who'] == who), None)
            if holder is None:
                cell['groups'].append(holder := {'who': who, 'min': None, 'max': None})
            value = rule_number(copy['definition']['rule'])['value']
            holder[side] = value if holder[side] is None else pick(holder[side], value)
            cell['lines'].append({'policy_id': copy['id'], 'line_id': line, 'side': side, 'value': value, 'who': who})
        own = {row['line_id'] for row in cell['lines']}
        cell['impossible'] = any(others & own for line, others in against.items() if line in own)
    return list(seen.values())


def person_conditions(scope):
    """The conditions of a scope that pick people."""
    return [line for line in _requirements(scope) if any(one['field'] not in SESSION_FIELDS for one in _leaves(line))]


def _leaves(line):
    return [one for child in line['conditions'] or () for one in _leaves(child)] if 'conditions' in line else [line]

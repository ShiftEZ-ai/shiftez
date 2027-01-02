"""Which rule lines hold for one person on one day: the rota check's own answer for the sessions that day could have.

Quotas ask a different question (conditions.scope_has_duty_witness): whether a person belongs to a line at all. That
answer leaves a line's days and hours out on purpose, so it cannot say what holds on a Monday.
"""
from bisect import bisect_left, bisect_right
from datetime import datetime, time, timedelta
from itertools import combinations

from .conditions import (INHERITED_LEVEL, OUTRANKED, OVERRIDDEN, OWN_LINE, ScopeContextLimit, SubjectContextBudgetExhausted,
                         _change_points, _requirements, absolute_values, bound_fact_cache, freeze_key,
                         has_session_lines, scope_applies, scope_tree, selector_scopes)
from .time import LocalTimeUnresolved, aware, local_midnight, zone_info
from .validation import (ancestor_ids, applicable_restriction_intervals, duty_room, person_rows, policy_applies, scope_intervals,
                         within_dates)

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
            if department_id is None or row.get('department_id') == department_id:
                found.setdefault((tuple(bool(held(rid) & names) for names in named[field]), more(rid, row)), rid)
        return list(found.values())

    def setup(row):
        definition = row.get('definition') or {}
        return (definition.get('purpose', 'staffed'), bool(definition.get('allow_shared_services')),
                tuple(sorted(definition.get('allowed_location_type_ids') or ())), str([definition.get(field) for field in counted]))
    types = [(tid, *setup(data['types'][tid])) for tid in [kind] * bool(kind) or distinct('types', 'assignment_type_ids', lambda _, row: setup(row))]
    places = distinct('locations', 'location_ids', lambda lid, _: duty_room(data, lid)[0], lambda lid: set(ancestor_ids(data, lid)))
    clinics = distinct('services', 'service_ids', lambda sid, _: frozenset(skills.get(sid, ())))
    for size in range(min(MAX_CLINICS, len(clinics)) + 1):
        for tid, purpose, shared, permitted, _ in types:
            if size == 0 and purpose == 'staffed' or size > 1 and not shared:
                continue
            for lid in places:
                if permitted and duty_room(data, lid)[0] not in permitted:
                    continue
                for service_ids in combinations(clinics, size):
                    # Nobody is known yet as the usual person of a session that does not exist.
                    session = {'id': 'possible-session', '_quota_subject_context': True, 'assignment_type_id': tid,
                               'location_id': lid, 'service_ids': service_ids, 'start': a, 'end': b}
                    wanted = data.get('_applies_context') or {}
                    if wanted.get('assignment_type_id') and tid != wanted['assignment_type_id']:
                        continue
                    if wanted.get('service_id') and wanted['service_id'] not in service_ids:
                        continue
                    if wanted.get('location_id') and wanted['location_id'] not in ancestor_ids(data, lid):
                        continue
                    if wanted.get('time'):
                        hour, minute = (int(value) for value in wanted['time'].split(':')[:2])
                        local = a.astimezone(zone_info(data['organisation']['timezone']))
                        start = datetime.combine(local.date(), time(hour, minute), zone_info(data['organisation']['timezone']))
                        if not a <= start < b:
                            continue
                        session['start'], session['end'] = start, start + timedelta(hours=1)
                    yield session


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


_LINE_REF_FIELDS = frozenset({OWN_LINE, OUTRANKED, OVERRIDDEN, INHERITED_LEVEL})


def _answer_cache(data, copy):
    # Adjacent limits can credit work under another scope. Their own scope alone cannot identify the answer.
    if '_counted_scope' in copy or '_read_as' in copy or 'count_bucket' in copy:
        return None
    return bound_fact_cache(data.get('_person_day_cache'), data)


def _commitment_base_key(copy, cache):
    """Canonical key for commitment evaluation inputs excluding amount, template_line, id, and comparison."""
    rule, scope = copy['definition']['rule'], copy['definition']['scope']
    skey = ('scope_key', id(scope))
    cached_scope = cache.get(skey)
    if cached_scope is None or cached_scope[0] is not scope:
        tline = copy.get('template_line')
        lkey = ('line_scope', copy['id'], tline['id']) if tline and tline.get('id') else None
        prev = cache.get(lkey) if lkey is not None else None
        if prev is not None and prev[0] == scope:
            cached_scope = (scope, prev[1], prev[2])
        else:
            scope_id = ('line', copy['id'], tline['id']) if lkey is not None and prev is None else freeze_key(scope)
            has_refs = has_session_lines(scope_tree(scope), _LINE_REF_FIELDS)
            cached_scope = (scope, scope_id, has_refs)
            if lkey is not None and prev is None:
                cache[lkey] = cached_scope
        cache[skey] = cached_scope
    _, frozen_scope, has_line_refs = cached_scope
    return (
        copy['department_id'],
        copy.get('starts_on'),
        copy.get('ends_on'),
        copy.get('active', True),
        copy.get('status'),
        bool(copy.get('_throughout')),
        bool(copy.get('_outrank_whole_window')),
        bool(copy.get('_live_zero')),
        copy.get('_quota_full_window'),
        frozen_scope,
        rule['metric'],
        tuple(rule.get('participation') or ()),
        rule.get('overtime'),
        tuple(rule.get('assignment_type_ids') or ()),
        rule.get('starts_on'),
        rule.get('ends_on'),
        bool(rule.get('repeat', False)),
        rule.get('window_alignment', 'rolling'),
        rule.get('window_days'),
        rule.get('window_anchor_on'),
        freeze_key(rule.get('paired_windows')),
        bool(rule.get('prorate_partial_windows')),
        bool(rule.get('prorate_department_days')),
        rule.get('proration_basis'),
        rule.get('proration_bounds'),
        rule.get('weekend_start') if rule['metric'] == 'weekends' else None,
        rule.get('weekend_days') if rule['metric'] == 'weekends' else None,
    ), has_line_refs


def _person_change_points(data, person_id, cache):
    key = ('person_points', person_id)
    points = cache.get(key)
    if points is None:
        points = _change_points(data, person_id)
        role_rows = data.get('generation_role_bindings', {}).get(person_id, ())
        if role_rows:
            zone = data['organisation']['timezone']
            role_pts = {local_midnight(str(r[f]), zone) for r in role_rows for f in ('starts_on', 'ends_on') if r.get(f)}
            if role_pts:
                points = tuple(sorted(set(points) | role_pts))
        cache[key] = points
    return points


def _applies_context_key(data):
    ctx = data.get('_applies_context')
    return freeze_key(ctx) if ctx else None


def holds_on_day(data, copy, person_id, a, b):
    """Whether a rule copy (conditions.active_rules) applies to this person in some session within the local day [a, b).
    A session that runs past midnight is asked about on its own (`night_duty`).

    A line that depends on the person's leave is included without reading their leave, which not every reader may see.
    Raises ScopeContextLimit when too many kinds of session would have to be tried: then neither answer is known."""
    from .quotas import counted_periods, session_contributes
    zone, rule, scope = data['organisation']['timezone'], copy['definition']['rule'], copy['definition']['scope']
    commitment = _commitment(copy)
    cache = _answer_cache(data, copy) if commitment is not None else None
    exact_key = None
    if cache is not None:
        base_key, has_line_refs = _commitment_base_key(copy, cache)
        is_max = commitment.get('comparison') == 'maximum'
        ctx_key = _applies_context_key(data)
        exact_key = ('holds', base_key, is_max, person_id, a, b, ctx_key)
        if exact_key in cache:
            return cache[exact_key][0]
        other_key = ('holds', base_key, not is_max, person_id, a, b, ctx_key)
        if other_key in cache:
            other_ans, other_early = cache[other_key]
            # Within one local day [a, b), dated person facts never change, so PERSON == LINES and min <= max.
            if other_early:
                cache[exact_key] = (False, True)
                return False
            if (is_max and other_ans) or (not is_max and not other_ans) or not has_line_refs:
                cache[exact_key] = (other_ans, False)
                return other_ans
    if not within_dates(copy, a, b, zone) or not _in_period(rule, a, b, zone):
        if exact_key is not None:
            cache[exact_key] = (False, True)
        return False
    # What depends on the session counts as met here, so "no" is final whatever the session is.
    if not scope_applies({**data, '_project_clinic_skills': {person_id}}, scope, person_id, None, a, b):
        if exact_key is not None:
            cache[exact_key] = (False, True)
        return False
    clocks = [{field: scope[field] for field in CLOCK_FIELDS if field in scope}]
    if rule['kind'] == 'restriction':  # "no duties" can have days and hours of its own
        clocks.append({field: rule[field] for field in CLOCK_FIELDS})
    try:
        windows = [(a, b)]
        for clock in clocks:
            windows = [found for lo, hi in windows for found in scope_intervals(data, clock, None, lo, hi)]
        if not windows:
            if exact_key is not None:
                cache[exact_key] = (False, True)
            return False
        periods = counted_periods(data, copy, person_id, a, b) if commitment else ()
        if commitment and not periods:
            if exact_key is not None:
                cache[exact_key] = (False, True)
            return False
        result = any(scope_applies(data, scope, person_id, shift, *windows[0]) and (
                         not commitment or any(session_contributes(data, periods, person_id, shift, *window) for window in windows))
                     for shift in _sessions_to_try(data, scope, person_id, copy.get('department_id'), a, b, None, commitment))
        if exact_key is not None:
            cache[exact_key] = (result, False)
        return result
    except LocalTimeUnresolved:  # its hours begin or end at a time that the clocks skip or repeat
        day = a.astimezone(zone_info(zone)).weekday()
        result = all(day in clock.get('weekdays', range(7)) for clock in clocks)
        if exact_key is not None:
            cache[exact_key] = (result, False)
        return result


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
    if not duties:
        return None
    zone = data['organisation']['timezone']
    commitment = _commitment(copy)
    cache = _answer_cache(data, copy) if commitment is not None else None
    exact_key = None
    if cache is not None:
        base_key, has_line_refs = _commitment_base_key(copy, cache)
        is_max = commitment.get('comparison') == 'maximum'
        ctx_key = _applies_context_key(data)
        exact_key = ('night', base_key, is_max, person_id, id(duties), ctx_key)
        if exact_key in cache and cache[exact_key][0] is duties:
            return cache[exact_key][1]
        other_key = ('night', base_key, not is_max, person_id, id(duties), ctx_key)
        if other_key in cache and cache[other_key][0] is duties:
            _, other_ans, other_early = cache[other_key]
            if other_early:
                cache[exact_key] = (duties, None, True)
                return None
            # Only share min/max across overnight duties when the person has no dated change (#5064)
            # and the policy's own dates do not cut across any duty's span.
            span_key = ('duties_span', id(duties), zone)
            span = cache.get(span_key)
            if span is None or span[0] is not duties:
                zinfo = zone_info(zone)
                span_start = min(d['start'] for d in duties)
                span_end = max(d['end'] for d in duties)
                span = (duties, span_start, span_end,
                        span_start.astimezone(zinfo).date().isoformat(),
                        ((span_end - timedelta(microseconds=1)).astimezone(zinfo).date() + timedelta(days=1)).isoformat())
                cache[span_key] = span
            _, span_start, span_end, span_start_day, span_end_day = span
            points = _person_change_points(data, person_id, cache)
            no_person_change = bisect_right(points, span_start) == bisect_left(points, span_end)
            no_policy_cut = ((not copy.get('starts_on') or str(copy['starts_on']) <= span_start_day)
                             and (not copy.get('ends_on') or str(copy['ends_on']) >= span_end_day))
            if no_person_change and no_policy_cut:
                if not has_line_refs or (not is_max and other_ans is None) or (is_max and other_ans is duties[0]):
                    cache[exact_key] = (duties, other_ans, False)
                    return other_ans
    restriction = _without_leave(copy) if copy['definition']['rule']['kind'] == 'restriction' else None
    counted = {}  # the periods by the days that a duty touches: many duties of one night touch the same
    reached_session = False
    for duty in duties:
        start, end = duty['start'], duty['end']
        if not _in_period(copy['definition']['rule'], start, end, zone) or commitment and not within_dates(copy, start, end, zone):
            continue
        sessions = [duty] if 'service_ids' in duty else _sessions_to_try(
            data, copy['definition']['scope'], person_id, copy.get('department_id'), start, end,
            duty['assignment_type_id'], commitment)
        try:
            days = tuple(at.astimezone(zone_info(zone)).date() for at in (start, end - timedelta(microseconds=1)))
            if commitment and days not in counted:
                counted[days] = counted_periods(data, copy, person_id, start, end)
            periods = counted.get(days, ())
            for session in sessions if periods or not commitment else ():
                reached_session = True
                # Whom a commitment counts a duty for is the count's own question: a maximum also takes what they are when it starts.
                if session_contributes(data, periods, person_id, session, start, end) if commitment else (
                        policy_applies(data, copy, person_id, session, start, end) and (restriction is None or next(
                            applicable_restriction_intervals(data, restriction, person_id, session, start, end), None))):
                    if exact_key is not None:
                        cache[exact_key] = (duties, duty, False)
                    return duty
        except LocalTimeUnresolved:
            if exact_key is not None:
                cache[exact_key] = (duties, duty, False)
            return duty  # rather one line too many than one left out
    if exact_key is not None:
        cache[exact_key] = (duties, None, not reached_session)
    return None

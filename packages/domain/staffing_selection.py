"""Operator-ordered staffing populations, selected from immutable structural availability."""
from datetime import timedelta
from zoneinfo import ZoneInfo

from .conditions import change_points, cover_trigger_ids, safety_scope_inputs, scope_matches_throughout
from .recurrence import inactive, series_candidate_allowed
from .time import aware, dated_span, local_midnight, overlaps, week_start_of


def _opportunities(data, policy, shift, a, b):
    from .validation import scope_intervals, session_scope
    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    if rule.get('selection_period', 'duty') == 'duty':
        return [(shift, a, b)]
    zone = data['organisation']['timezone']
    day = a.astimezone(ZoneInfo(zone)).date()
    first = day - timedelta(days=(day.weekday() - week_start_of(data)) % 7)
    lo, hi = local_midnight(first, zone), local_midnight(first + timedelta(days=7), zone)
    lo, hi = dated_span(policy, lo, hi, zone)
    department = policy['department_id']
    found = []
    for peer in data['shifts']:
        start, end = max(lo, aware(peer['start'])), min(hi, aware(peer['end']))
        if (inactive(peer) or start >= end
                or data['types'][peer['assignment_type_id']]['department_id'] != department):
            continue
        found.extend((peer, c, d) for c, d in scope_intervals(data, session_scope(scope), None, start, end))
    return found


def first_tier(groups, matches):
    return next((index for index, group in enumerate(groups) if matches(group)), -1)


def selected_tier(data, policy, shift, a, b):
    """First nonempty configured tier, or -1."""
    return selected_tier_and_scope(data, policy, shift, a, b)[0]


def selected_tier_and_scope(data, policy, shift, a, b):
    """Return the winning index and its exact resolved scope. Assignments, rest and quotas never change this pool.

    Availability must cover a complete matching counting interval. Dated person facts can split that interval;
    a short free portion inside an absence or restriction cannot make a person available for the whole duty.
    """
    from .rule_evaluator.catalogue import resolve_tier_scopes
    from .validation import (person_rows, qualified, restriction_blocks, rotation_blocks, valid_dates,
                             effective_type_definition, is_trainee, participation_for)
    # Assignment trials may narrow the checked duties and person rows. Tier selection still
    # uses the entire structural population and all opportunities in the configured period.
    data = data.get('_staffing_selection_source', data)
    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    cache = data.get('_staffing_selection_cache')
    zone = data['organisation']['timezone']
    if rule.get('selection_period', 'duty') == 'week':
        day = a.astimezone(ZoneInfo(zone)).date()
        period = day - timedelta(days=(day.weekday() - week_start_of(data)) % 7)
    else:
        period = shift['id'], a, b
    key = id(policy), period
    hit = cache.get(key) if cache is not None else None
    if hit is not None and hit[0] is policy:
        return hit[1]
    scope_data = safety_scope_inputs(data, rule)
    order = resolve_tier_scopes(scope_data, rule.get('selection_order'))
    paired = rule.get('companion_count') == 'supervisor'
    opportunities = _opportunities(data, policy, shift, a, b)
    triggers = {} if paired else {peer['id']: cover_trigger_ids(data, rule, peer, data['people'])
                                  for peer, _, _ in opportunities}
    def has_candidate(conditions):
        for peer, start, end in opportunities:
            typ = data['types'][peer['assignment_type_id']]
            definition = effective_type_definition(data, peer)
            supervision = definition.get('supervision')
            if paired and not supervision:
                continue
            for pid in data['people']:
                if pid in triggers.get(peer['id'], ()) or not series_candidate_allowed(data, peer, pid):
                    continue
                points = change_points(scope_data, pid, start, end)
                for lo, hi in zip(points, points[1:] + [end]):
                    if (valid_dates(typ, lo, hi, zone)
                            and scope_matches_throughout(data, scope, pid, peer, lo, hi)
                            and scope_matches_throughout(scope_data, conditions, pid, peer, lo, hi)
                            and qualified(data, pid, peer, definition, lo, hi)
                            and (not paired or is_trainee(data, supervision, {
                                'person_id': pid, 'participation': participation_for(data, pid, peer, lo, hi),
                                '_shift': peer}, lo, hi, peer))
                            and not rotation_blocks(data, pid, lo, hi)
                            and not any(overlaps(lo, hi, aware(row['start']), aware(row['end']))
                                        for row in person_rows(data, 'availability', pid))
                            and not restriction_blocks(data, pid, peer, lo, hi)):
                        return True
        return False

    selected = first_tier(order, has_candidate)
    result = selected, order[selected] if selected >= 0 else None
    if cache is not None:
        cache[key] = policy, result
    return result

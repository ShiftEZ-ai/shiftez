"""One dated interpretation of the named leader role, including frozen legacy inputs."""
from dataclasses import dataclass
from datetime import date
from functools import partial
import json

from .conditions import (FLAT_ONE, TAG_FIELDS, EvaluationSnapshot, _condition_points, _session_answer, absolute_values, active_rules,
                         change_points, flat_scope_values, reported_rule_id, safety_scope_inputs,
                         scope_matches_throughout, scope_segments, setup_excludes, tag_scope)
from .staffing_selection import first_tier
from .time import aware, dated_span, local_midnight
from packages.contracts.schemas import LEAD_FIELDS, SESSION_SCOPE_FIELDS
from .participation import presence_intervals
from .generation_scope import pooled_anchor
from .recurrence import inactive


LEAD_QUALIFICATION_MESSAGE = 'This team lead does not meet who may lead this duty'
LEAD_CONTINUITY_MESSAGE = 'This team lead must cover every required interval of the duty'
LEAD_ORDER_MESSAGE = 'This team lead is outside the first eligible group on this duty'


def _double_booked(data):
    """Return the two-sided typed-reason booking set used by minimum-cover paths."""
    overlap_pairs = data.get('_kept_double_booked')
    if overlap_pairs is not None:
        return overlap_pairs
    from .validation import DoubleBooked
    return DoubleBooked([shift for shift in data.get('shifts', ()) if not inactive(shift)])


def department_id(data, shift):
    return (shift.get('department_id') or data.get('types', {}).get(shift['assignment_type_id'], {}).get('department_id')
            or data.get('department', {}).get('id'))


def source(requirement):
    """The rule line behind a requirement, by the id that people can look up."""
    policy = requirement.get('policy')
    if policy:
        line = policy.get('template_line') or {}
        return {'policy_id': reported_rule_id(policy), 'revision': policy.get('revision', 1),
                'line_id': line.get('id'), 'line_index': line.get('line'), 'slot': line.get('slot'),
                **requirement.get('origin', {})}
    return requirement['origin']


def reading(requirement):
    """`source`, but apart for each reading of a rule: on the draft's lists and on today's it can count different people."""
    policy = requirement.get('policy')
    return {**source(requirement), **({'policy_id': policy['id']} if policy else {})}


def requirement_key(requirement):
    """Stable source identity for one catalogue line across matching duties."""
    policy = requirement.get('policy')
    if policy:
        line = policy.get('template_line') or {}
        return ('policy', policy.get('id'), policy.get('revision', 1), line.get('id'),
                line.get('line'), line.get('slot'))
    legacy = requirement.get('origin') or {}
    return ('legacy', legacy.get('legacy_type_id'), legacy.get('legacy_type_revision'))


def _concurrent(requirement):
    return requirement.get('count_scope', 'duty') == 'concurrent_duties'


def concurrent_groups(data, shift, a=None, b=None):
    """Return shared line obligations as ``{start, end, requirement, duties}`` rows.

    A group is formed only from the same policy line and matching duty scope. Its
    bounds are swept from all duty and requirement boundaries, so staggered and
    partial overlaps are evaluated independently. The current duty is always in
    its own group; callers deduplicate rows by ``key/start/end``.
    A cancelled or closed duty does not take place: it has no group and joins none.
    A line's obligation comes in one part per local day and clock window. Every part is swept, or an overnight duty
    would not be cut where another begins or ends after midnight.
    """
    if inactive(shift) or data.get('_has_concurrent_lead') is False:
        return []
    a, b = aware(a or shift['start']), aware(b or shift['end'])
    base = {}
    for r in requirements(data, shift, a, b):
        if _concurrent(r):
            base.setdefault(requirement_key(r), r)
    if not base:
        return []
    all_shifts = [s for s in data.get('shifts', ()) if s.get('id') and not inactive(s)]
    from .validation import coverage_boundaries, coverage_boundary_inputs
    boundary_inputs = coverage_boundary_inputs(data)
    rows = []
    for key, requirement in base.items():
        matches = []
        for other in all_shifts:
            oa, ob = aware(other['start']), aware(other['end'])
            lo, hi = max(a, oa), min(b, ob)
            if lo >= hi:
                continue
            matches.extend((other, r, r['start'], r['end']) for r in requirements(data, other, lo, hi)
                           if _concurrent(r) and requirement_key(r) == key)
        if not matches:
            continue
        points = {a, b}
        for other, req, lo, hi in matches:
            points.update((lo, hi, aware(other['start']), aware(other['end'])))
            points.update(coverage_boundaries(data, other, a, b, inputs=boundary_inputs))
            for participant in other.get('participants', ()):
                points.update(t for t in (aware(participant['start']), aware(participant['end'])) if a < t < b)
        points = sorted(t for t in points if a <= t <= b)
        for lo, hi in zip(points, points[1:]):
            duties = [(other, req) for other, req, x, y in matches if x <= lo and hi <= y]
            if not duties:
                continue
            rows.append({'start': lo, 'end': hi, 'key': key, 'requirement': requirement, 'duties': duties})
    return rows


def group_anchor(group, selected_ids, focus_ids):
    """The one duty that reports a shared finding: always one being checked, so the finding is never lost.

    The validator, the solver and the rule map share this choice."""
    return pooled_anchor((duty['id'] for duty, _ in group['duties']), selected_ids, focus_ids)


def concurrent_peer_participants(data, shift):
    """Other duties' attendees that this duty's shared lead counts read, as a comparable reuse signature.

    Mirrors ``concurrent_groups``: every duty overlapping this one with the same concurrent line.
    """
    if inactive(shift):
        return ()
    # Legacy duty-type leads always count one duty; only rule lines can count concurrent duties.
    if not any(_concurrent(policy['definition']['rule']) for policy in _policies(data)):
        return ()
    start, end = aware(shift['start']), aware(shift['end'])
    keys = {requirement_key(r) for r in requirements(data, shift, start, end) if _concurrent(r)}
    if not keys:
        return ()
    peers = []
    for other in data.get('shifts', ()):
        if not other.get('id') or other['id'] == shift['id'] or inactive(other):
            continue
        lo, hi = max(start, aware(other['start'])), min(end, aware(other['end']))
        if lo < hi and any(_concurrent(r) and requirement_key(r) in keys for r in requirements(data, other, lo, hi)):
            peers.append((other['id'], repr(other.get('participants', ()))))
    return tuple(peers)


def lead_turn_pairs(data, shifts=None):
    """Return flagged assignments counted as one lead turn per shared line/person.

    `shifts`: the duties whose turns count, by default those that take place. A closed duty the caller still counts
    (an absence closure kept in workload targets) is credited as planned."""
    if shifts is None:
        shifts = [s for s in data.get('shifts', ()) if not inactive(s)]
    else:
        shifts = [{**s, 'cancelled': False, 'closed': False} if inactive(s) else s for s in shifts]
    counted = {(shift['id'], p['person_id']) for shift in shifts for p in shift.get('participants', ())
               if p.get('team_lead')}
    if not counted:
        return counted
    # Resolve the same immutable rule set once for the whole ledger, not once per duty.
    data = {**data, 'shifts': shifts}
    prepare(data)
    seen = set()
    for shift in shifts:
        for group in concurrent_groups(data, shift):
            marker = (group['key'], group['start'], group['end'])
            if marker in seen:
                continue
            seen.add(marker)
            counted.difference_update((duty['id'], p['person_id']) for duty, p in duplicate_lead_turns(group))
    return counted


def duplicate_lead_turns(group):
    """Yield flags already credited to a person on an earlier duty in this shared group."""
    leaders = set()
    for duty, _ in group['duties']:
        for p in duty.get('participants', ()):
            if not p.get('team_lead'):
                continue
            if p['person_id'] in leaders:
                yield duty, p
            leaders.add(p['person_id'])


def _windows(data, policy, shift, a, b):
    from .validation import every_day_all_day, policy_session_scope, scope_intervals, within_dates
    scope = policy_session_scope(data, policy)
    if (policy.get('department_id') and department_id(data, shift) != policy['department_id']
            or setup_excludes(data, policy, shift)):
        return []
    zone = data['organisation']['timezone']
    if type(data) is EvaluationSnapshot and a < b:
        if not within_dates(policy, a, b, zone):
            return []
        if every_day_all_day(scope):
            ans = _session_answer(data, scope, shift, a, b)
            if ans is False:
                return []
            if ans is True:
                p_start = local_midnight(date.fromisoformat(str(policy['starts_on'])), zone) if policy.get('starts_on') else None
                p_end = local_midnight(date.fromisoformat(str(policy['ends_on'])), zone) if policy.get('ends_on') else None
                lo = max(a, p_start) if p_start is not None else a
                hi = min(b, p_end) if p_end is not None else b
                return [(lo, hi)] if lo < hi else []
    out = []
    for lo, hi in scope_intervals(data, scope, None, a, b):
        # Local dates and nested clock predicates can change within the window.
        points = {lo, hi}
        for field in ('starts_on', 'ends_on'):
            if policy.get(field):
                point = local_midnight(date.fromisoformat(str(policy[field])), zone)
                if lo < point < hi:
                    points.add(point)
        for x, y in zip(sorted(points), sorted(points)[1:]):
            if within_dates(policy, x, y, zone):
                out.extend((u, v) for u, v, matched in scope_segments(data, scope, None, shift, x, y) if matched)
    return out


def _policies(data):
    if '_leadership_policies' in data:
        return data['_leadership_policies']
    return [p for p in data.get('_active_policies', data.get('policies', []))
            if p['definition']['rule']['kind'] == 'team_lead_requirement'] if '_active_policies' in data else [
        p for p in active_rules(data) if p['definition']['rule']['kind'] == 'team_lead_requirement']


def prepare(data):
    """Opt in only on an immutable request/run snapshot; participant-only trials may share this preparation."""
    if '_person_rows' not in data:
        from .validation import index_person_rows
        data['_person_rows'] = index_person_rows(data)
    data.setdefault('_person_dates_cache', {})
    data.setdefault('_scope_interval_cache', {})
    data.pop('_leadership_policies', None)
    policies = _policies(data)
    data['_leadership_policies'] = policies
    data['_has_concurrent_lead'] = any(_concurrent(p['definition']['rule']) for p in policies)
    data['_leadership_cache'] = {}


def requirements(data, shift, a, b):
    a, b = aware(a), aware(b)
    cache = data.get('_leadership_cache')
    if cache is None:
        return _requirements(data, shift, a, b)
    sid = shift['id']
    raw_start, raw_end, snap = shift['start'], shift['end'], shift['type_snapshot']
    entry = cache.get(sid)
    if entry is not None and entry[0] is snap and entry[1] == raw_start and entry[2] == raw_end:
        _, _, _, start, end, rows = entry
    else:
        start, end = aware(raw_start), aware(raw_end)
        rows = _requirements(data, shift, start, end)
        # The snapshot stays alive with its address.
        cache[sid] = (snap, raw_start, raw_end, start, end, rows)
    if not rows:
        return []
    if a <= start and end <= b:
        return list(rows)
    return [r if a <= r['start'] and r['end'] <= b else {**r, 'start': max(a, r['start']), 'end': min(b, r['end'])}
            for r in rows if a < r['end'] and r['start'] < b]


def _requirements(data, shift, a, b):
    """Duty-side obligations, never filtered by whether any person qualifies."""
    from .validation import SetupPolicies, _effective_type_definition_view
    a, b = aware(a), aware(b)
    definition = _effective_type_definition_view(data, shift)
    policies = _policies(data)
    if definition.get('purpose', 'staffed') != 'staffed' or not (definition.get('lead') or policies):
        return []
    ownership = data.get('type_lead_ownership')
    receipt = (next((row for row in ownership
                     if row['assignment_type_id'] == shift['assignment_type_id']
                     and row['department_id'] == department_id(data, shift)), None)
               if ownership else None)
    # Ownership splits a duty that spans the cutover. Per-duty findings keep each owner's interval and citation.
    # A count conflict requires simultaneous bounds on the same interval.
    cutover = local_midnight(date.fromisoformat(str(receipt['effective_on'])), data['organisation']['timezone']) if receipt else b
    result = []
    lead = definition.get('lead')
    if lead is not None and not {'minimum', 'maximum', 'capability_ids', 'category_ids'} <= lead.keys():
        from packages.contracts.schemas import TeamLead
        lead = TeamLead.model_validate(lead).model_dump(mode='json')
    if lead and a < min(b, cutover):
        result.append({'start': a, 'end': min(b, cutover), 'minimum': lead['minimum'], 'maximum': lead['maximum'],
                       'continuity': 'continuous', 'legacy': lead,
                       'origin': {'legacy_type_id': shift['assignment_type_id'],
                                  'legacy_type_revision': shift.get('type_revision', shift['type_snapshot'].get('revision', 1))}})
    if policies and (receipt or not lead):
        lcache = data.get('_leadership_cache')
        if lcache is not None:
            skey = ('_setup_policies', id(policies))
            setup_entry = lcache.get(skey)
            if setup_entry is None or setup_entry[0] is not policies:
                setup_entry = lcache[skey] = (policies, SetupPolicies(None, policies, department_of=department_id))
            shift_policies = setup_entry[1](shift, data)
        else:
            shift_policies = policies
        for policy in shift_policies:
            rule = policy['definition']['rule']
            for lo, hi in _windows(data, policy, shift, a, b):
                origin = {}
                if receipt:
                    # Until the explicit transfer date, the legacy type remains the sole owner.
                    lo = max(lo, cutover)
                    origin = {'legacy_type_id': receipt['assignment_type_id'],
                              'legacy_type_revision': receipt['source_type_revision'], 'ownership_id': receipt['id']}
                if lo < hi:
                    result.append({'start': lo, 'end': hi, **rule, 'policy': policy, 'origin': origin})
    return result


def segments(data, shift, a, b, *, people=()):
    a, b = aware(a), aware(b)
    rules = requirements(data, shift, a, b)
    if not rules:
        return [(a, b, [])]
    points = {a, b, *(t for r in rules for t in (r['start'], r['end']))}
    for pid in people:
        points.update(change_points(data, pid, a, b))
    points = sorted(points)
    return [(lo, hi, [r for r in rules if r['start'] <= lo and hi <= r['end']])
            for lo, hi in zip(points, points[1:])]


LEAD_COUNT_CONFLICT = 'LEAD_COUNT_CONFLICT'


def _count_group(requirement):
    policy = requirement['policy']
    # A captured line kept beside the department's current lines limits the same count under its own policy id.
    rule_id = reported_rule_id(policy)
    if not _concurrent(requirement):
        return rule_id, 'duty'
    from .validation import session_scope
    # Concurrent bounds can be compared only when they count the same duties.
    where = session_scope(policy['definition']['scope'])
    return (rule_id, 'concurrent_duties', json.dumps(where, sort_keys=True),
            policy.get('starts_on'), policy.get('ends_on'), requirement['continuity'])


def _count_source(requirement, slot):
    policy = requirement['policy']
    citation = {**source(requirement), 'policy_id': reported_rule_id(policy), 'slot': slot}
    projected = policy.get('_lead_count_sources', {}).get(citation['line_id'], {}).get(slot)
    if projected:
        return projected['bound'], projected['target']
    return citation, {k: citation[k] for k in ('policy_id', 'line_id', 'line_index', 'slot')}


def count_conflicts(data, shifts):
    """Prove empty safety ranges from the applicable lines, independently of assignments."""
    by_rule, blocked = {}, {}
    floors, ceilings = {}, {}
    for policy in _policies(data):
        rule_id, rule = reported_rule_id(policy), policy['definition']['rule']
        floors[rule_id] = max(floors.get(rule_id, 0), rule['minimum'])
        if rule['maximum'] is not None:
            ceilings[rule_id] = min(ceilings.get(rule_id, rule['maximum']), rule['maximum'])
    possible = {rule_id for rule_id, ceiling in ceilings.items() if floors[rule_id] > ceiling}
    if not possible:
        return [], blocked
    for shift in shifts:
        data.get('_check_budget', lambda: None)()
        for a, b, requirements in segments(data, shift, shift['start'], shift['end']):
            groups = {}
            for requirement in requirements:
                if requirement.get('policy') and reported_rule_id(requirement['policy']) in possible:
                    groups.setdefault(_count_group(requirement), []).append(requirement)
            for group, rows in groups.items():
                if len(rows) < 2:
                    continue
                lower = max(rows, key=lambda r: r['minimum'])
                upper = min((r for r in rows if r['maximum'] is not None),
                            key=lambda r: r['maximum'], default=None)
                if upper is None or lower['minimum'] <= upper['maximum']:
                    continue
                minimum, min_target = _count_source(lower, 'min')
                maximum, max_target = _count_source(upper, 'max')
                rule_id = min_target['policy_id']
                evidence = by_rule.setdefault(rule_id, {'pairs': {}, 'shift_ids': set(), 'targets': {}})
                pair = {'minimum': {**minimum, 'value': lower['minimum']},
                        'maximum': {**maximum, 'value': upper['maximum']}}
                evidence['pairs'][json.dumps(pair, sort_keys=True)] = pair
                evidence['shift_ids'].add(shift['id'])
                for target in (min_target, max_target):
                    evidence['targets'].setdefault(target['line_id'], target)
                blocked.setdefault(shift['id'], []).append((a, b, group))

    def label(citation, refresh):
        prefix = 'Captured line' if citation.get('captured') else 'Department line' if refresh else 'Line'
        return f"{prefix} {citation['line_index'] + 1}" if citation.get('line_index') is not None else 'The rule'

    findings = []
    for rule_id, evidence in sorted(by_rule.items()):
        pairs = [evidence['pairs'][key] for key in sorted(evidence['pairs'])]
        refresh = any(source.get('captured') for pair in pairs for source in pair.values())
        bounds = ' '.join(f"{label(pair['minimum'], refresh)} requires at least {pair['minimum']['value']} team leads. "
                          f"{label(pair['maximum'], refresh)} allows at most {pair['maximum']['value']}."
                          for pair in pairs)
        # A captured line the department removed has no line to open. Cite the rule alone only when nothing else remains.
        targets = list(evidence['targets'].values())
        targets = [target for target in targets if target['line_id'] is not None] or targets
        fix = 'Refresh the draft baseline or change the department rule line.' if refresh else 'Change the rule lines.'
        findings.append({'code': LEAD_COUNT_CONFLICT, 'severity': 'error', 'rule_id': rule_id,
                         'shift_id': None, 'person_id': None, 'start': None, 'end': None, 'outside_rota': False,
                         'message': f'Team lead counts conflict. {bounds} {fix}',
                         'detail': {'bounds': pairs, 'affected_shift_ids': sorted(evidence['shift_ids']),
                                    'rule_lines': targets, 'refresh_baseline': refresh}})
    return findings, blocked


def count_conflict_at(blocked, shift_id, requirement, a, b):
    return 'policy' in requirement and any(lo <= a and b <= hi and group == _count_group(requirement)
                                          for lo, hi, group in blocked.get(shift_id, ()))


def matches(data, pid, shift, requirement, a, b):
    from .validation import lead_qualified
    if 'legacy' in requirement:
        return lead_qualified(data, pid, shift, requirement['legacy'], a, b)
    return scope_matches_throughout(data, requirement['policy']['definition']['scope'], pid, shift, a, b)


def qualified(data, pid, shift, a, b):
    rules = requirements(data, shift, a, b)
    if not rules:
        return False
    if any('legacy' in r for r in rules):
        rows = segments(data, shift, a, b, people=[pid])
        return any(rs for _, _, rs in rows) and all(
            matches(data, pid, shift, r, lo, hi) for lo, hi, rs in rows for r in rs)
    return all(scope_matches_throughout(data, r['policy']['definition']['scope'], pid, shift, r['start'], r['end'])
               for r in rules)


def coverage_qualified(data, pid, shift, a, b):
    """Whole-duty cover requires Who across the duty, even for one observed interval."""
    lead = summary(data, shift, a, b)
    if not lead or not qualified(data, pid, shift, a, b):
        return False
    if lead['continuity'] != 'whole_duty':
        return True
    start, end = aware(shift['start']), aware(shift['end'])
    return (aware(a) == start and aware(b) == end) or qualified(data, pid, shift, start, end)


def coverage_qualified_people(data, candidates, shift, a, b):
    """Batch equivalent of {pid: 1 for pid in candidates if coverage_qualified(data, pid, shift, a, b)}."""
    if not candidates:
        return {}
    a, b = aware(a), aware(b)
    rules = requirements(data, shift, a, b)
    if not rules:
        return {}
    whole_duty = any(r['continuity'] == 'whole_duty' for r in rules)
    start, end = aware(shift['start']), aware(shift['end'])
    need_whole = whole_duty and (a != start or b != end)
    whole_rules = requirements(data, shift, start, end) if need_whole else None
    if need_whole and not whole_rules:
        return {}
    has_legacy = any('legacy' in r for r in rules) or (need_whole and any('legacy' in r for r in whole_rules))
    if has_legacy:
        return {pid: 1 for pid in candidates if coverage_qualified(data, pid, shift, a, b)}
    from .validation import scope_people
    checks = [(r['policy']['definition']['scope'], r['start'], r['end']) for r in rules]
    if need_whole:
        checks.extend((r['policy']['definition']['scope'], r['start'], r['end']) for r in whole_rules)
    remaining = candidates
    for scope, lo, hi in checks:
        remaining = scope_people(data, scope, remaining, shift, lo, hi)
        if not remaining:
            return {}
    return {pid: 1 for pid in candidates if pid in remaining}


def summary(data, shift, a=None, b=None):
    """Compatibility-shaped aggregate; numeric consumers request one constant segment."""
    a, b = aware(a or shift['start']), aware(b or shift['end'])
    rules = requirements(data, shift, a, b)
    if not rules:
        return None
    maximum = [r['maximum'] for r in rules if r['maximum'] is not None]
    return {'minimum': max(r['minimum'] for r in rules), 'maximum': min(maximum) if maximum else None,
            'continuity': 'whole_duty' if any(r['continuity'] == 'whole_duty' for r in rules) else 'continuous',
            'capability_ids': [], 'category_ids': [], '_requirements': rules,
            'sources': [source(r) for r in rules]}


def covers_required(data, participant, shift):
    """Whole-duty leaders are the same flagged people over every required interval."""
    intervals = presence_intervals(participant)
    return all(any(a <= r['start'] and r['end'] <= b for a, b in intervals)
               for r in requirements(data, shift, aware(shift['start']), aware(shift['end']))
               if r['continuity'] == 'whole_duty')


def fills_lead_place(data, shift, participant, *, overlap_pairs=None):
    a, b = aware(participant['start']), aware(participant['end'])
    overlap_pairs = _double_booked(data) if overlap_pairs is None else overlap_pairs
    return (available_lead(data, shift, participant, a, b, overlap_pairs=overlap_pairs)
            and coverage_qualified(data, participant['person_id'], shift, a, b)
            and covers_required(data, participant, shift))


def available_lead(data, duty, participant, a, b, *, overlap_pairs=None):
    """Apply the canonical available-coverage population to one named attendee."""
    from .validation import booked_duty, coverage_eligible, effective_type_definition
    reason = participant.get('override_reason')
    if overlap_pairs is not None and (duty.get('id'), participant.get('person_id')) in overlap_pairs:
        reason = None
    booked = booked_duty(duty, participant)
    return coverage_eligible(data, booked, effective_type_definition(data, duty), participant['person_id'], a, b,
                             override_reason=reason)


def _present_throughout(participant, a, b):
    try:
        return any(lo <= a and b <= hi for lo, hi in presence_intervals(participant))
    except ValueError:
        return False


def shared_lead_countable(data, duty, participant, requirement, a, b, *, overlap_pairs=None):
    """Whether a flagged attendee can satisfy a shared line's minimum on an interval.

    Availability follows ``rule_coverage_people`` so approved leave is excluded unless the
    kept assignment carries a valid typed override. This predicate is deliberately pure and
    leaves factual named-lead counting for maximum limits to its callers.
    """
    a, b = aware(a), aware(b)
    if not _present_throughout(participant, a, b):
        return False
    if not available_lead(data, duty, participant, a, b, overlap_pairs=overlap_pairs):
        return False
    if not matches(data, participant['person_id'], duty, requirement, a, b):
        return False
    return requirement.get('continuity') != 'whole_duty' or covers_required(data, participant, duty)


def tier_windows(data, shift, requirement, a, b):
    """A whole-duty tier must hold across every active interval of this line."""
    if requirement['continuity'] != 'whole_duty':
        return [(a, b)]
    key = requirement_key(requirement)
    return [(r['start'], r['end']) for r in requirements(data, shift, shift['start'], shift['end'])
            if requirement_key(r) == key]


def available_throughout(data, shift, participant, windows, *, overlap_pairs):
    """Check one booking against every window of the same lead requirement."""
    return all(available_lead(data, shift, participant, lo, hi, overlap_pairs=overlap_pairs)
               for lo, hi in windows)


def _candidate_groups(data, shift, requirement, candidates, a, b, *, overlap_pairs=None, tiers_only=False):
    """Partition qualified candidates by their first matching group, in rule order."""
    order = requirement.get('selection_order', ())
    if not order:
        return []
    windows = tier_windows(data, shift, requirement, a, b)
    if not windows:
        return [set() for _ in order]
    if requirement['continuity'] == 'whole_duty' and not tiers_only:
        overlap_pairs = _double_booked(data) if overlap_pairs is None else overlap_pairs
        bookings = {p['person_id']: p for p in shift.get('participants', ())}
        candidates = [pid for pid in candidates if available_throughout(
            data, shift, bookings.get(pid) or {'person_id': pid, 'overtime': shift.get('overtime')},
            windows, overlap_pairs=overlap_pairs)]
    scope_data = safety_scope_inputs(data, requirement)
    # ``selection_order`` is authored with canonical tag IDs.  Person facts keep
    # display names for catalogue compatibility, so resolve each tier through the
    # shared tag map before evaluating it.
    scopes = [tag_scope(safety_scope_inputs(data, requirement), {'conditions': conditions}) for conditions in order]
    groups = [set() for _ in scopes]
    for pid in candidates:
        index = first_tier(scopes, lambda scope: all(
            scope_matches_throughout(scope_data, scope, pid, shift, lo, hi) for lo, hi in windows))
        if index >= 0:
            groups[index].add(pid)
    return groups


def ordered_candidate_pool(data, shift, requirements_, candidates, a, b, *, overlap_pairs=None):
    """Return the people admitted by every ordered lead requirement's tier union.

    CP-SAT and the rota validator both use ``_candidate_groups``.  Each ordered
    requirement admits the union of its own tiers, and simultaneous ordered
    requirements intersect so a candidate must belong to at least one tier of
    every applicable requirement.
    """
    ordered = [requirement for requirement in requirements_ if requirement.get('selection_order')]
    pool = set(candidates)
    if not ordered or not pool:
        return pool
    for requirement in ordered:
        groups = _candidate_groups(data, shift, requirement, pool, a, b, overlap_pairs=overlap_pairs)
        req_pool = set().union(*groups) if groups else set()
        pool &= req_pool
        if not pool:
            break
    return pool


_STAFFING_KINDS = ('team_lead_requirement', 'minimum_cover', 'handover_overlap')
_STAFFING_SCALARS = {**FLAT_ONE, 'service_ids': 'service_id', 'person_ids': 'person_id'}
_SETUP_FIELDS = ('service_ids', 'assignment_type_ids', 'location_ids')
_MAX_DNF_BRANCHES = 64


@dataclass(frozen=True, slots=True)
class _SetupBranch:
    svc_any: tuple[frozenset[str], ...] = ()
    svc_all: frozenset[str] = frozenset()
    svc_none: frozenset[str] = frozenset()
    type_allowed: frozenset[str] | None = None
    type_none: frozenset[str] = frozenset()
    loc_any: tuple[frozenset[str], ...] = ()
    loc_all: frozenset[str] = frozenset()
    loc_none: frozenset[str] = frozenset()

    @property
    def constrained(self) -> bool:
        return bool(self.svc_any or self.svc_all or self.svc_none
                    or self.type_allowed is not None or self.type_none
                    or self.loc_any or self.loc_all or self.loc_none)


def _normalize_scope_tree(scope):
    if not scope:
        return None
    leaves = []
    for many in _SETUP_FIELDS:
        vals = flat_scope_values(scope, many, _STAFFING_SCALARS[many])
        if vals:
            leaves.append({'field': many, 'op': 'any', 'values': list(vals)})
    cond = scope.get('conditions')
    if isinstance(cond, list):
        if cond:
            leaves.append({'match': 'all', 'conditions': cond})
    elif isinstance(cond, dict) and cond.get('conditions'):
        leaves.append(cond)
    if not leaves:
        return None
    return leaves[0] if len(leaves) == 1 else {'match': 'all', 'conditions': leaves}


def _leaf_setup_values(node):
    vals = absolute_values(node)
    if vals is not None:
        return tuple(vals)
    if node.get('value') is not None and not isinstance(node['value'], dict):
        raw = node['value']
        return tuple(raw) if isinstance(raw, (list, tuple, set)) else (raw,)
    return None


def _setup_dnf(node):
    """Project a scope tree onto duty-setup fields in DNF, preserving match:'any' disjunctions."""
    if not node:
        return [[]]
    if 'conditions' not in node:
        field = node.get('field')
        if field not in _SETUP_FIELDS:
            return [[]]
        op = {'is': 'any', 'is_not': 'none'}.get(node.get('op', 'any'), node.get('op', 'any'))
        if op not in {'any', 'all', 'none'}:
            return [[]]
        values = _leaf_setup_values(node)
        if values == () and op != 'none':
            # An empty tag expanded by all/each cannot witness a duty.
            return []
        if not values:
            return [[]]
        return [[(field, op, frozenset(values))]]
    children = node.get('conditions') or ()
    if not children:
        return [[]]
    if node.get('match', 'all') == 'any':
        out = []
        for child in children:
            sub = _setup_dnf(child)
            if sub == [[]]:
                return [[]]
            out.extend(sub)
            if len(out) > _MAX_DNF_BRANCHES:
                return [[]]
        return out
    out = [[]]
    for child in children:
        sub = _setup_dnf(child)
        if not sub:
            return []
        if sub == [[]]:
            continue
        combined = [left + right for left in out for right in sub]
        if len(combined) > _MAX_DNF_BRANCHES:
            return [[]]
        out = combined
    return out


def _compile_setup_branches(scope):
    tree = _normalize_scope_tree(scope)
    if tree is None:
        return (_SetupBranch(),)
    compiled = []
    for leaves in _setup_dnf(tree):
        svc_any, svc_all, svc_none = [], set(), set()
        type_allowed, type_none = None, set()
        loc_any, loc_all, loc_none = [], set(), set()
        impossible = False
        for field, op, values in leaves:
            if field == 'service_ids':
                if op == 'any':
                    svc_any.append(values)
                elif op == 'all':
                    svc_all.update(values)
                else:
                    svc_none.update(values)
            elif field == 'assignment_type_ids':
                if op == 'any':
                    type_allowed = values if type_allowed is None else (type_allowed & values)
                elif op == 'all':
                    if len(values) > 1:
                        impossible = True
                        break
                    type_allowed = values if type_allowed is None else (type_allowed & values)
                else:
                    type_none.update(values)
            else:
                if op == 'any':
                    loc_any.append(values)
                elif op == 'all':
                    loc_all.update(values)
                else:
                    loc_none.update(values)
        if impossible:
            continue
        if svc_all & svc_none or any(not (group - svc_none) for group in svc_any):
            continue
        if type_allowed is not None:
            type_allowed = type_allowed - type_none
            if not type_allowed:
                continue
        compiled.append(_SetupBranch(
            svc_any=tuple(dict.fromkeys(svc_any)),
            svc_all=frozenset(svc_all),
            svc_none=frozenset(svc_none),
            type_allowed=type_allowed,
            type_none=frozenset(type_none),
            loc_any=tuple(dict.fromkeys(loc_any)),
            loc_all=frozenset(loc_all),
            loc_none=frozenset(loc_none),
        ))
    return tuple(dict.fromkeys(compiled))


def _selection_order_for(*, rule=None, line=None, selection_order=None):
    if selection_order is not None:
        return tuple(selection_order)
    if isinstance(rule, dict) and rule.get('selection_order') is not None:
        return tuple(rule.get('selection_order') or ())
    if rule is None and line is None:
        return ()
    from .rule_lines import _settings
    settings = _settings(rule or {}, line or {})
    for kind in _STAFFING_KINDS:
        configured = settings.get(kind)
        if configured is not None and configured.get('selection_order'):
            return tuple(configured['selection_order'])
    return ()


def _tagged_staffing_scope(data, scope):
    """Undo scalar shortcuts for tags flattened by scope_of before the warning projection."""
    if not scope or not data.get('tags'):
        return scope
    scope = dict(scope)
    for many, single in _STAFFING_SCALARS.items():
        if many in TAG_FIELDS and not scope.get(many) and scope.get(single) in data['tags']:
            scope[many] = [scope.pop(single)]
    if isinstance(scope.get('conditions'), list):
        scope['conditions'] = {'match': 'all', 'conditions': scope['conditions']}
    return tag_scope(data, scope)


def _setup_change_points(data, branches, a, b, zone):
    points = set()
    def add_dates(rows):
        for row in rows:
            if not row:
                continue
            for field in ('starts_on', 'ends_on'):
                if row.get(field):
                    point = local_midnight(str(row[field]), zone)
                    if a < point < b:
                        points.add(point)
    types_map = data.get('types') or {}
    services_map = data.get('services') or {}
    locations_map = data.get('locations') or {}
    # A line that names no duty type is still answered by the department's duty types on each day.
    if any(br.constrained for br in branches):
        add_dates(types_map.values())
    if any(br.svc_any or br.svc_all for br in branches):
        add_dates(services_map.values())
    if any(br.loc_any or br.loc_all or br.loc_none for br in branches):
        add_dates(locations_map.values())
    return points


def _branch_environment(data, branch, lo, hi, zone):
    """The duties a branch can mean in [lo, hi): (duty type, definition, location) choices, or None when there are none.

    A branch without a duty type means every valid duty type. A snapshot without duty types has one untyped choice,
    which can prove clinic permission only."""
    from .validation import _programme_key, ancestor_ids, eligibility_mode, valid_dates

    if not branch.constrained:
        return ()

    matching_lids = None
    if branch.loc_any or branch.loc_all or branch.loc_none:
        if 'locations' in data:
            locations = data.get('locations') or {}
            matching_lids = []
            for lid, loc in locations.items():
                if not valid_dates(loc, lo, hi, zone):
                    continue
                anc = set(ancestor_ids(data, lid))
                if (branch.loc_all <= anc
                        and all(bool(anc & group) for group in branch.loc_any)
                        and not (anc & branch.loc_none)):
                    matching_lids.append(lid)
            if not matching_lids:
                return None
        elif branch.loc_all & branch.loc_none or any(not (group - branch.loc_none) for group in branch.loc_any):
            return None

    types_map = data.get('types') or {}
    if not types_map and branch.type_allowed is None:
        return ((None, {}, matching_lids[0] if matching_lids else None),)
    type_ids = branch.type_allowed if branch.type_allowed is not None else frozenset(types_map) - branch.type_none
    # Duty types that `qualified` cannot tell apart give everyone the same answer, so one of them is enough.
    candidate_types = {}
    grants = data.get('rotation_type_service_grants') or ()
    locations = data.get('locations') or {}
    for tid in sorted(type_ids):
        type_row = types_map.get(tid)
        if not type_row or not valid_dates(type_row, lo, hi, zone):
            continue
        definition = type_row.get('definition') or {}
        witness_lid = None
        if matching_lids is not None:
            allowed_loc_types = definition.get('allowed_location_type_ids') or ()
            if allowed_loc_types:
                compat = [lid for lid in matching_lids
                          if (locations.get(lid) or {}).get('location_type_id') in allowed_loc_types]
                if not compat:
                    continue
                witness_lid = compat[0]
            else:
                witness_lid = matching_lids[0]
        alike = (type_row.get('department_id'), tuple(definition.get('allowed_category_ids') or ()),
                 *_programme_key(definition, {}), eligibility_mode({}, definition),
                 frozenset(n for n, grant in enumerate(grants) if tid in (grant.get('duty_type_ids') or ())))
        candidate_types.setdefault(alike, (tid, definition, witness_lid))
    return tuple(candidate_types.values()) or None


def _permitted_clinics(data, pid, branch, lo, hi, zone):
    """The clinics of a branch this person may hold one by one, and their shared-duty clinic sets inside the branch.

    Both are generous: duty mode, duty type, programme and rotation scope are left to the canonical check."""
    from .validation import person_rows, valid_dates

    services = data.get('services') or {}

    def open_clinic(sid):
        return sid not in services or valid_dates(services[sid], lo, hi, zone)

    singles, shared = set(), set()
    for row in person_rows(data, 'eligibilities', pid):
        if not valid_dates(row, lo, hi, zone):
            continue
        if row.get('scope_service_ids'):
            shared.add(frozenset(row['scope_service_ids']))
        elif row.get('service_id') is not None:
            singles.add(row['service_id'])
    grants = data.get('rotation_type_service_grants') or ()
    if grants:
        held = {row.get('rotation_type_id') for row in person_rows(data, 'rotations', pid)}
        singles.update(grant['service_id'] for grant in grants
                       if grant.get('service_id') and grant.get('rotation_type_id') in held)
    wanted = branch.svc_all.union(*branch.svc_any) - branch.svc_none
    return ({sid for sid in singles & wanted if open_clinic(sid)},
            sorted((clinics for clinics in shared
                    if branch.svc_all <= clinics and not clinics & branch.svc_none
                    and all(clinics & group for group in branch.svc_any)
                    and all(map(open_clinic, clinics))), key=sorted))


def _holds_a_clinic_set(passes, branch, singles, shared):
    """Whether `passes` accepts some clinic set of the branch.

    A set passes the canonical check when a shared permission names exactly that set, or when every clinic in it
    passes alone. So the person's own shared sets, and one passing clinic for each clinic condition, are all the
    sets worth asking about: no combination of clinics is searched."""
    alone = {}

    def passes_alone(sid):
        if sid not in alone:
            alone[sid] = sid in singles and passes((sid,))
        return alone[sid]

    chosen = set(branch.svc_all) if all(passes_alone(sid) for sid in sorted(branch.svc_all)) else None
    for group in branch.svc_any if chosen is not None else ():
        if chosen & group:
            continue
        found = next((sid for sid in sorted(group & singles) if passes_alone(sid)), None)
        if found is None:
            chosen = None
            break
        chosen.add(found)
    if chosen is not None and (len(chosen) == 1 or passes(chosen)):
        return True
    return any(passes(clinics) for clinics in shared)


def _person_matches_branch(data, pid, branch, env, lo, hi, zone, *, check_types=True):
    """Whether some duty inside the branch is one this person qualifies for (`check_types=False`: has the clinics for)."""
    from .validation import has_eligibility_for_shift, qualified

    if env is None:
        return False
    if not branch.constrained:
        return True
    names_clinics = bool(branch.svc_all or branch.svc_any)
    singles, shared = _permitted_clinics(data, pid, branch, lo, hi, zone) if names_clinics else ((), ())
    if names_clinics and not singles and not shared:
        return False

    def passes(choice, clinics):
        tid, definition, witness_lid = choice
        check = qualified if check_types and tid is not None else has_eligibility_for_shift
        return check(data, pid, {'assignment_type_id': tid, 'service_ids': sorted(clinics),
                                 'location_id': witness_lid, 'start': lo, 'end': hi}, definition, lo, hi)

    # Rank, membership and programme do not depend on the clinic: one question settles them for each duty type.
    return any(passes(choice, ()) and (not names_clinics or _holds_a_clinic_set(
        partial(passes, choice), branch, singles, shared)) for choice in env)


def catalogue_staffing_pool(data, candidates, scope, a, b, *, line=None, rule=None, selection_order=None):
    """Bound a catalogue line's person reach by facts the duty-side solver reads.

    The result is a new set.  Evaluates over change-point segments of ``[a, b)``
    (clipped to ``line`` dates when given), preserving ``match: 'any'``
    disjunctions, ``op: 'any'`` vs ``op: 'all'`` service semantics, location
    descendants, duty-type qualification, and rule/line ``selection_order``.
    """
    candidates = set(candidates)
    if not candidates:
        return set()
    from .validation import index_person_rows

    zone = data['organisation']['timezone']
    a, b = aware(a), aware(b)
    if line is not None and (line.get('starts_on') or line.get('ends_on')):
        a, b = dated_span(line, a, b, zone)
    if a >= b:
        return set()
    scope = _tagged_staffing_scope(data, scope)
    order = _selection_order_for(rule=rule, line=line, selection_order=selection_order)
    branches = _compile_setup_branches(scope)
    if not branches:
        return set()
    if not order and not any(br.constrained for br in branches):
        return candidates
    setup_points = _setup_change_points(data, branches, a, b, zone)
    tier_scopes = tuple(tag_scope(data, {'conditions': tier}) for tier in order)
    env_cache = {}
    # Each candidate is asked about several duties: index the dated person rows once, beside the caller's snapshot.
    indexed = data if data.get('_person_rows') is not None else {**data, '_person_rows': index_person_rows(data)}

    def env_for(idx, branch, lo, hi):
        key = (idx, lo, hi)
        if key not in env_cache:
            env_cache[key] = _branch_environment(data, branch, lo, hi, zone)
        return env_cache[key]

    admitted = set()
    people_map = data.get('people') or {}
    for pid in candidates:
        if order:
            pts = set()
            for tier in order:
                pts.update(_condition_points(data, tier, pid, a, b))
        else:
            pts = set(change_points(indexed, pid, a, b))
        pts.update(setup_points)
        person = people_map.get(pid)
        if person and person.get('inactive_from'):
            point = local_midnight(str(person['inactive_from']), zone)
            if a < point < b:
                pts.add(point)
        sorted_pts = sorted(pts)
        for lo, hi in zip(sorted_pts, sorted_pts[1:] + [b], strict=True):
            if not any(_person_matches_branch(indexed, pid, branch, env_for(idx, branch, lo, hi), lo, hi, zone)
                       for idx, branch in enumerate(branches)):
                continue
            if tier_scopes and not any(scope_matches_throughout(data, tier_scope, pid, None, lo, hi)
                                       for tier_scope in tier_scopes):
                continue
            admitted.add(pid)
            break
    return admitted


def staffing_pool_funnel(data, candidates, scope, a, b, *, available=(), tier_people=None,
                         shift=None, qualified_people=None, category_scopes=None):
    """Return the per-stage candidate sets for a lead pool explanation."""
    from .rule_map import person_side_scope
    from .validation import effective_type_definition, has_eligibility_for_shift, person_rows, qualified, valid_dates

    zone = data['organisation']['timezone']
    a, b = aware(a), aware(b)
    candidates = set(candidates)

    def _person_scope(raw):
        raw = raw or {}
        if isinstance(raw.get('conditions'), list):
            raw = {**raw, 'conditions': {'match': 'all', 'conditions': raw['conditions']}}
        return person_side_scope(raw)

    raw_scopes = list(category_scopes) if category_scopes else [scope or {}]
    person_scopes = [ps for ps in (_person_scope(sc) for sc in raw_scopes) if ps]
    if person_scopes:
        category_people = {
            pid for pid in candidates
            if all(scope_matches_throughout(data, p_scope, pid, shift, a, b) for p_scope in person_scopes)
        }
    else:
        category_people = set(candidates)

    if shift is not None:
        shift_services = tuple(shift.get('service_ids') or ())
        if shift_services:
            service_people = {
                pid for pid in category_people
                if has_eligibility_for_shift(data, pid, shift, effective_type_definition(data, shift), a, b)
            }
        else:
            service_people = set(category_people)
        if qualified_people is not None:
            duty_people = service_people & set(qualified_people)
        elif shift.get('assignment_type_id'):
            type_row = (data.get('types') or {}).get(shift['assignment_type_id'])
            if type_row:
                definition = type_row.get('definition') or effective_type_definition(data, shift)
                duty_people = {pid for pid in service_people if qualified(data, pid, shift, definition, a, b)}
            else:
                duty_people = set()
        else:
            duty_people = set(service_people)
    else:
        branches = _compile_setup_branches(scope)
        if not branches:
            service_people, duty_people = set(), set()
        else:
            envs = [_branch_environment(data, br, a, b, zone) for br in branches]
            service_people = {
                pid for pid in category_people
                if any(_person_matches_branch(data, pid, br, env, a, b, zone, check_types=False)
                       for br, env in zip(branches, envs, strict=True))
            }
            duty_people = {
                pid for pid in service_people
                if any(_person_matches_branch(data, pid, br, env, a, b, zone, check_types=True)
                       for br, env in zip(branches, envs, strict=True))
            }

    tier_set = (set(tier_people) & duty_people) if tier_people is not None else set(duty_people)
    return {
        'category': category_people,
        'service_eligibility': service_people,
        'duty_type': duty_people,
        'tier': tier_set,
        'availability': set(available),
    }


def staffing_pool_breakdown(data, candidates, scope, a, b, *, available=(), tier_people=None,
                            shift=None, qualified_people=None, category_scopes=None):
    """Privacy-safe aggregate funnel counts for a lead pool explanation."""
    funnel = staffing_pool_funnel(
        data, candidates, scope, a, b, available=available, tier_people=tier_people,
        shift=shift, qualified_people=qualified_people, category_scopes=category_scopes)
    return {stage: len(people) for stage, people in funnel.items()}


def first_eligible_group(groups):
    """Named and unnamed attendees both determine the first eligible group."""
    return next(filter(None, groups), set())


def _eligible_leads(data, shift, available, a, b, *, whole):
    return {p['person_id'] for p in available
            if coverage_qualified(data, p['person_id'], shift, a, b)
            and (not whole or covers_required(data, p, shift))}


def lead_order(data, shift, a, b, available, lead, *, overlap_pairs=None, tiers_only=False):
    """Use the duty's combined continuity to group eligible attendees for every ordered line."""
    ordered = [r for r in (lead or {}).get('_requirements', ()) if r.get('selection_order')]
    if not ordered:
        return set(), []
    pool = _eligible_leads(data, shift, available, a, b, whole=lead['continuity'] == 'whole_duty')
    return pool, [(r, _candidate_groups(data, shift, r, pool, a, b, overlap_pairs=overlap_pairs,
                                        tiers_only=tiers_only)) for r in ordered]


def lead_order_boundaries(data, shift, *, boundary_inputs=None):
    """Prepare shared duty cuts before trialling different attendees."""
    if not any(r.get('selection_order') for r in requirements(data, shift, shift['start'], shift['end'])):
        return ()
    from .validation import coverage_boundaries
    return tuple(sorted(coverage_boundaries(data, shift, shift['start'], shift['end'], inputs=boundary_inputs)))


def _ordered_nominees(data, shift, a, b, pool, participants):
    """Check expired bookings against the order without admitting them to any tier.

    Absence alone removes coverage, but does not invalidate a qualified lead mark.
    """
    from .validation import booked_duty, effective_type_definition, qualified as duty_qualified
    nominees = set()
    definition = None
    for person in participants:
        pid = person['person_id']
        if pid in pool:
            nominees.add(pid)
        elif _present_throughout(person, a, b):
            if definition is None:
                definition = effective_type_definition(data, shift)
            if not duty_qualified(data, pid, booked_duty(shift, person), definition, a, b):
                nominees.add(pid)
    return nominees


def _duty_lead_order(data, shift, boundaries, *, check_nominations=False):
    from .validation import rule_coverage_people
    for a, b in zip(boundaries, boundaries[1:]):
        lead = summary(data, shift, a, b)
        overlap_pairs = _double_booked(data)
        pool, orders = lead_order(data, shift, a, b,
                                  rule_coverage_people(data, shift, a, b, overlap_pairs=overlap_pairs), lead,
                                  overlap_pairs=overlap_pairs)
        # Candidate comparisons can contain placeholders whose booking mode is undecided.
        if orders and check_nominations:
            pool = _ordered_nominees(data, shift, a, b, pool, shift['participants'])
        for requirement, groups in orders:
            yield a, b, requirement, pool, groups


def ordered_group_memberships(data, shift):
    """First eligible group spans by line and attendee in a cover comparison context."""
    memberships = {}
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=data.get('_cover_role_boundaries'))
    for start, end, requirement, _, groups in _duty_lead_order(data, shift, boundaries):
        _, policy_id, _, line_id, line_index, slot = requirement_key(requirement)
        line = (policy_id, line_id if line_id is not None else line_index, slot)
        for index, group in enumerate(groups):
            for pid in group:
                spans = memberships.setdefault((line, pid, index), [])
                # A boundary where the group stays the same does not change the comparison.
                if spans and spans[-1][1] >= start:
                    spans[-1] = (spans[-1][0], max(spans[-1][1], end))
                else:
                    spans.append((start, end))
    return memberships


def outside_selected_group(data, shift, *, boundary_inputs):
    """People whose lead flag would violate an ordered line on at least one interval."""
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=boundary_inputs)
    return {pid for _, _, _, pool, groups in _duty_lead_order(data, shift, boundaries, check_nominations=True)
            for pid in pool - first_eligible_group(groups)}


def mark_qualified(data, shift, participant, *, outside=None):
    """Whether a team-lead mark still holds under the same rule the rota check reads.

    A duty with no team-lead requirement only warns in the check, so its mark is governed
    by duty qualification alone. Where a team-lead requirement applies, the person must
    qualify for both the duty and the leadership rule (including whole-duty continuity and
    selection order). Leave or absence does not end a qualification and keeps the mark.
    """
    if not participant.get('team_lead'):
        return False
    from .validation import booked_duty, coverage_boundary_inputs, effective_type_definition, qualified as duty_qualified
    pid = participant['person_id']
    a, b = aware(participant['start']), aware(participant['end'])
    definition = effective_type_definition(data, shift)
    if not duty_qualified(data, pid, booked_duty(shift, participant), definition, a, b):
        return False
    rules = requirements(data, shift, a, b)
    if not rules:
        return True
    if not coverage_qualified(data, pid, shift, a, b) or not covers_required(data, participant, shift):
        return False
    if outside is None and any(r.get('selection_order') for r in rules):
        outside = outside_selected_group(data, shift, boundary_inputs=coverage_boundary_inputs(data))
    return not outside or pid not in outside


def with_qualified_lead_marks(data, shifts):
    """Return shifts with `team_lead` cleared wherever the rota check rule no longer qualifies the person.

    Never mutates `data` or `shifts`.
    """
    if not any(not inactive(shift) and any(p.get('team_lead') for p in shift.get('participants', ()))
               for shift in shifts):
        return shifts
    from .validation import coverage_boundary_inputs, prepare_assignment_trials
    work = prepare_assignment_trials({**data})
    prepare(work)
    boundary_inputs = None
    result = []
    for shift in shifts:
        participants = shift.get('participants', ())
        if inactive(shift) or not any(p.get('team_lead') for p in participants):
            result.append(shift)
            continue
        outside = None
        if any(r.get('selection_order') for r in requirements(work, shift, shift['start'], shift['end'])):
            if boundary_inputs is None:
                boundary_inputs = coverage_boundary_inputs(work)
            outside = outside_selected_group(work, shift, boundary_inputs=boundary_inputs)
        changed = False
        updated = []
        for p in participants:
            if p.get('team_lead') and not mark_qualified(work, shift, p, outside=outside):
                updated.append({**p, 'team_lead': False})
                changed = True
            else:
                updated.append(p)
        result.append({**shift, 'participants': updated} if changed else shift)
    return result


def lead_candidate_blockers(data, shift, candidates, *, boundary_inputs=None):
    """Map each possible lead to the higher-group attendees who must be absent.

    The duty includes every potential attendee, including people whose lead flag
    cannot be edited. A candidate outside an ordered line's groups is omitted.
    """
    blockers = dict.fromkeys(candidates, frozenset())
    if not blockers:
        return blockers
    boundaries = lead_order_boundaries(data, shift, boundary_inputs=boundary_inputs)
    for _, _, _, pool, groups in _duty_lead_order(data, shift, boundaries):
        higher = frozenset()
        for group in groups:
            if higher:
                for pid in group.intersection(blockers):
                    blockers[pid] |= higher
            higher |= group
        for pid in pool - higher:
            blockers.pop(pid, None)
    return blockers


def _failure(code, message, a, b, rules=(), extra=None):
    row = {'start': a.isoformat(), 'end': b.isoformat(), 'code': code, 'message': message,
           'sources': [source(rule) for rule in rules]}
    if extra:
        row.update({k: v for k, v in extra.items() if v is not None and v != []})
    return row


def selection_tier_label(data, conditions):
    """Data-driven label for one selection_order / priority_groups condition tree."""
    if not isinstance(conditions, dict):
        return None
    lookups = {
        'category_ids': ('categories', 'name'),
        'tags': ('tags', 'name'),
        'capability_ids': ('capabilities', 'name'),
        'programme_ids': ('programmes', 'name'),
        'rotation_type_ids': ('rotation_types', 'name'),
        'cohort_ids': ('cohorts', 'name'),
        'person_ids': ('people', 'display_name'),
        'eligible_service_ids': ('services', 'name'),
    }
    tags = data.get('tags') or {}  # A person, clinic or programme condition may list a tag's id.
    parts = []

    def walk(node):
        if not isinstance(node, dict):
            return
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                walk(child)
            return
        field = node.get('field')
        values = absolute_values(node)
        if not field or not values:
            return
        names = [str(v) for v in values]
        if field in lookups:
            table_name, label_key = lookups[field]
            table = data.get(table_name) or {}
            names = [table[v].get(label_key, str(v)) if v in table else tags.get(v, {}).get('name', str(v)) for v in values]
        excluded = node.get('op') in {'none', 'is_not'}
        words = f"not {' or '.join(names)}" if excluded else ', '.join(names)
        parts.append(words if field in lookups or field == 'roles' else f'{field}: {words}')

    walk(conditions)
    return ' · '.join(parts) if parts else None


def selected_tier_reason(tier, label, higher):
    """(reason code, words) for someone chosen from a priority tier. `higher`: (tier, label, why nobody in it was
    chosen) for each tier above, so a lower tier is never described as the highest eligible one."""
    def name(number, words):
        return f"tier {number}" + (f" ({words})" if words else '')
    if not higher:
        return 'highest_eligible_seniority_tier', f"Selected from the top priority {name(tier, label)}"
    passed = '; '.join(f"{name(number, words)}: {why}" for number, words, why in higher)
    return 'lower_seniority_tier', f"Selected from priority {name(tier, label)}. Not selected from {passed}"


def order_exclusion_detail(data, requirement, groups, pid):
    """Return matched seniority tier/tag and higher-tier blocker person(s) for an excluded lead."""
    order = requirement.get('selection_order') or ()
    winning_idx = next((idx for idx, group in enumerate(groups) if group), None)
    matched_idx = next((idx for idx, group in enumerate(groups) if pid in group), None)
    higher = set()
    for idx, group in enumerate(groups):
        if matched_idx is not None and idx >= matched_idx:
            break
        higher |= set(group)
    higher.discard(pid)
    blocker_ids = sorted(higher)
    people = data.get('people') or {}
    blocker_names = [people.get(b, {}).get('display_name', b) for b in blocker_ids]
    winning_label = (selection_tier_label(data, order[winning_idx])
                     if winning_idx is not None and winning_idx < len(order) else None)
    matched_label = (selection_tier_label(data, order[matched_idx])
                     if matched_idx is not None and matched_idx < len(order) else None)
    return {
        'matched_tier': matched_idx + 1 if matched_idx is not None else None,
        'matched_tier_label': matched_label,
        'winning_tier': winning_idx + 1 if winning_idx is not None else None,
        'winning_tier_label': winning_label,
        'higher_tier_blocker_ids': blocker_ids,
        'higher_tier_blocker_names': blocker_names,
    }


def lead_order_message(detail):
    """Build enriched LEAD_ORDER_MESSAGE preserving the canonical prefix."""
    if not detail:
        return LEAD_ORDER_MESSAGE
    bits = []
    if detail.get('winning_tier') is not None:
        tier_text = f"tier {detail['winning_tier']}"
        if detail.get('winning_tier_label'):
            tier_text += f" ({detail['winning_tier_label']})"
        bits.append(tier_text)
    if detail.get('higher_tier_blocker_names'):
        names = ', '.join(detail['higher_tier_blocker_names'][:4])
        if len(detail['higher_tier_blocker_names']) > 4:
            names += f" (+{len(detail['higher_tier_blocker_names']) - 4} more)"
        bits.append(f"higher-tier eligible: {names}")
    if detail.get('matched_tier') is not None:
        own_text = f"candidate is tier {detail['matched_tier']}"
        if detail.get('matched_tier_label'):
            own_text += f" ({detail['matched_tier_label']})"
        bits.append(own_text)
    return f"{LEAD_ORDER_MESSAGE} ({'; '.join(bits)})" if bits else LEAD_ORDER_MESSAGE


def proposed_order_failures(data, shift, boundaries):
    """Group-order refusals for proposed nominations on each interval."""
    failures = {}
    for a, b, requirement, pool, groups in _duty_lead_order(data, shift, boundaries, check_nominations=True):
        for pid in pool - first_eligible_group(groups):
            detail = order_exclusion_detail(data, requirement, groups, pid)
            failures.setdefault(pid, []).append(
                _failure('LEAD_NOT_QUALIFIED', lead_order_message(detail), a, b, [requirement],  # noqa: E501
                         extra={**detail, 'reason_code': 'LEAD_ORDER'}))
    return failures


def nomination_failures(data, shift, participant, *, boundaries, existing_order=None, member=True,  # noqa: E501
                        interval=None, requirement=None, overlap_pairs=None):
    """Explain whether an attendee can lead. A new attendee contributes only their own cuts."""
    from .validation import (INELIGIBLE_DUTY_MESSAGE, applicable_restriction_intervals, attendance_blockers,
                             blocking_restrictions, booked_duty, effective_type_definition, exception_for,
                             participation_coverage_boundaries, available_for_coverage)
    pid = participant['person_id']
    a, b = (aware(interval[0]), aware(interval[1])) if interval else (
        aware(participant['start']), aware(participant['end']))
    if not member:
        return [_failure('NOT_ELIGIBLE', INELIGIBLE_DUTY_MESSAGE, a, b)]
    rows = segments(data, shift, a, b, people=[pid])
    if not any(rules for _, _, rules in rows):
        return [_failure('LEAD_NOT_ENABLED', 'This duty has no team lead at that time', a, b)]
    definition = effective_type_definition(data, shift)
    failures = []
    # An unbooked nominee may have only a proposed duty mode. Carry it into the order trial too.
    if 'overtime' not in participant and shift.get('overtime') and not any(
            p['person_id'] == pid for p in shift['participants']):
        participant = {**participant, 'overtime': True}
    blockers = attendance_blockers(data, booked_duty(shift, participant), definition, pid, a, b)
    override_reason = participant.get('override_reason')
    if overlap_pairs is not None and (shift.get('id'), pid) in overlap_pairs:
        override_reason = None
    if override_reason and available_for_coverage(data, pid, a, b, override_reason=override_reason):  # noqa: E501
        blockers = [(code, message, lo, hi) for code, message, lo, hi in blockers
                    if code not in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}]
    for code, message, lo, hi in blockers:
        failures.append(_failure(code, message, lo, hi))
        if code == 'NOT_ELIGIBLE':
            return failures
    for policy in blocking_restrictions(data, pid, shift, a, b):
        failures.extend(_failure('RESTRICTION', policy['name'], lo, hi)
                        for lo, hi in applicable_restriction_intervals(data, policy, pid, shift, a, b)
                        if not exception_for(data, policy, pid, lo, hi))
    for lo, hi, rules in rows:
        failed = [r for r in rules
                  if (requirement is None or requirement_key(r) == requirement_key(requirement))  # noqa: E501
                  and not matches(data, pid, shift, r, lo, hi)]
        if failed:
            failures.append(_failure('LEAD_NOT_QUALIFIED', LEAD_QUALIFICATION_MESSAGE, lo, hi, failed))
    if (requirement is None or requirement.get('continuity') == 'whole_duty') and not covers_required(data, participant, shift):  # noqa: E501
        whole = [r for r in requirements(data, shift, shift['start'], shift['end'])
                 if r['continuity'] == 'whole_duty'
                 and (requirement is None or requirement_key(r) == requirement_key(requirement))]  # noqa: E501
        failures.append(_failure('LEAD_NOT_QUALIFIED', LEAD_CONTINUITY_MESSAGE, a, b, whole,  # noqa: E501
                                 extra={'reason_code': 'LEAD_CONTINUITY'}))
    if failures or not boundaries:
        return failures
    if existing_order is None:
        extra = participation_coverage_boundaries(data, shift, participant, aware(shift['start']), aware(shift['end']))
        proposed = {**shift, 'participants': [*shift['participants'], participant]}
        points = sorted(set(boundaries) | extra) if extra else boundaries
        existing_order = proposed_order_failures(data, proposed, points)
    order_failures = existing_order.get(pid, [])
    if interval is not None:
        order_failures = [row for row in order_failures
                          if aware(row['start']) < b and a < aware(row['end'])]
    if requirement is None:
        return order_failures
    return [row for row in order_failures if row.get('sources') == [source(requirement)]]


_REJECTION_DIMENSIONS = {
    # These are deliberately stable, privacy-safe categories.  Finding details carry
    # counts only, never the person or record identifiers from the evidence rows.
    'UNAVAILABLE': 'availability',
    'EXTERNAL_ROTATION': 'rotation',
    'RESTRICTION': 'restriction',
    'RANK_NOT_ALLOWED': 'rank',
    'MEMBERSHIP_MISSING': 'membership',
    'ELIGIBILITY_MISSING': 'service_eligibility',
    'PROGRAMME_MISSING': 'programme',
    'CAPABILITY_NOT_GRANTED': 'capability',
    'NOT_ELIGIBLE': 'eligibility',
    'PERSON_INACTIVE': 'inactive',
    'LEAD_NOT_QUALIFIED': 'lead_qualification',
    'LEAD_CONTINUITY': 'continuity',
    'LEAD_ORDER': 'priority_tier',
    'MIN_REST': 'rest',
    'TRAVEL_BUFFER': 'rest',
    'TIME_OVERLAP': 'conflicting_duty',
}


def _lead_requirement_dimensions(requirement):
    """Return configured, non-identifying dimensions behind a failed lead match."""
    found = set()
    source = requirement.get('legacy') or (requirement.get('policy') or {}).get('definition', {}).get('scope') or {}

    def walk(node):
        if not isinstance(node, dict):
            return
        field = node.get('field')
        if field in {'capability_ids', 'capabilities'}:
            found.add('capability')
        elif field in {'category_ids', 'rank_ids', 'ranks'}:
            found.add('rank')
        elif field in {'eligible_service_ids'}:
            found.add('service_eligibility')
        elif field in {'programme_ids', 'programmes'}:
            found.add('programme')
        elif field == 'rotation_type_ids':
            found.add('rotation')
        for value in node.values():
            if isinstance(value, dict):
                walk(value)
            elif isinstance(value, list):
                for child in value:
                    walk(child)

    for key, dimension in (('capability_ids', 'capability'), ('category_ids', 'rank'),
                           ('eligible_service_ids', 'service_eligibility'), ('programme_ids', 'programme'),
                           ('rotation_type_ids', 'rotation')):
        if source.get(key):
            found.add(dimension)
    walk(source)
    return found


_LEAD_DIMENSION_FIELDS = {
    'capability_ids': 'capability', 'capabilities': 'capability',
    'category_ids': 'rank', 'rank_ids': 'rank', 'ranks': 'rank',
    'eligible_service_ids': 'service_eligibility',
    'programme_ids': 'programme', 'programmes': 'programme',
    'rotation_type_ids': 'rotation', 'cohort_ids': 'rotation', 'tags': 'membership',
}


def _failed_lead_dimensions_visit(data, shift, pid, a, b, node):
    """Visit a lead condition tree without retaining a recursive closure."""
    from .conditions import scope_matches_throughout

    if not isinstance(node, dict):
        return True, set()
    if 'field' in node:
        field = node.get('field')
        dimension = _LEAD_DIMENSION_FIELDS.get(field)
        if field in SESSION_SCOPE_FIELDS or field not in LEAD_FIELDS or not dimension:
            return True, set()
        matched = scope_matches_throughout(
            data, {'conditions': {'match': 'all', 'conditions': [node]}}, pid, shift, a, b)
        return matched, set() if matched else {dimension}
    children = [_failed_lead_dimensions_visit(data, shift, pid, a, b, child)
                for child in node.get('conditions', ())]
    if not children:
        return True, set()
    if node.get('match') == 'any':
        if any(matched for matched, _ in children):
            return True, set()
        return False, set().union(*(dims for _, dims in children))
    return all(matched for matched, _ in children), set().union(
        *(dims for matched, dims in children if not matched))


def _failed_lead_dimensions(data, shift, pid, requirement, a, b):
    """Return only person-level lead conditions that fail for this candidate."""
    source_data = requirement.get('legacy') or (requirement.get('policy') or {}).get('definition', {}).get('scope') or {}
    conditions = source_data.get('conditions')
    found = set()
    if isinstance(conditions, dict):
        _, found = _failed_lead_dimensions_visit(data, shift, pid, a, b, conditions)
    # Legacy lead lists use the same person fields but are stored beside the tree.
    for field, dimension in _LEAD_DIMENSION_FIELDS.items():
        values = source_data.get(field)
        if values:
            line = {'field': field, 'op': 'any', 'values': values}
            if not scope_matches_throughout(data, {'conditions': {'match': 'all', 'conditions': [line]}},  # noqa: E501
                                            pid, shift, a, b):
                found.add(dimension)
    return found


def lead_rejection_diagnostics(data, shift, a, b, *, requirement=None, candidates=None,
                              overlap_pairs=None, candidate_shifts=None):
    """Aggregate the canonical session candidate failures without exposing identities.

    The candidate rows are the same present attendees passed through ``rule_coverage_people``
    by the checker and through ``lead_order`` by the solver.  ``nomination_failures`` and
    interval-scoped qualification checks are consulted so a finding explains the eligibility
    dimension that rejected a person while retaining no names, record IDs, or private notes.
    """
    if data.get('_skip_lead_diagnostics'):
        return {}
    from .validation import booked_duty, effective_type_definition, _cached_qualification_failures, rule_coverage_people

    a, b = aware(a), aware(b)
    rows = tuple(candidates if candidates is not None else shift.get('participants', ()))
    if not rows:
        return {'lead_candidate_count': 0, 'lead_rejected_candidate_count': 0,
                'lead_rejection_dimensions': [], 'lead_tier_summary': []}

    dimension_people = {}
    rejected = set()
    for participant in rows:
        pid = participant.get('person_id')
        if not pid:
            continue
        candidate_shift = (candidate_shifts or {}).get(pid, shift)
        boundaries = lead_order_boundaries(data, candidate_shift)
        order_failures = proposed_order_failures(data, candidate_shift, boundaries) if boundaries else {}  # noqa: E501
        failures = nomination_failures(data, candidate_shift, participant, boundaries=boundaries,  # noqa: E501
                                       existing_order=order_failures, interval=(a, b),
                                       requirement=requirement, overlap_pairs=overlap_pairs)  # noqa: E501
        failure_codes = {row.get('code') for row in failures if isinstance(row, dict)}
        evidence_codes = ()
        if 'NOT_ELIGIBLE' in failure_codes:
            evidence_codes = tuple(row.get('code') for row in _cached_qualification_failures(
                data, pid, booked_duty(candidate_shift, participant),
                effective_type_definition(data, candidate_shift), a, b)
                if isinstance(row, dict))
        codes = failure_codes | set(evidence_codes)
        dimensions = {_REJECTION_DIMENSIONS[code] for code in codes if code in _REJECTION_DIMENSIONS}
        messages = {row.get('message', '') for row in failures if isinstance(row, dict)}
        reason_codes = {row.get('reason_code') for row in failures if isinstance(row, dict)}  # noqa: E501
        if LEAD_CONTINUITY_MESSAGE in messages or 'LEAD_CONTINUITY' in reason_codes:
            dimensions.discard('lead_qualification')
            dimensions.add('continuity')
        if any(message.startswith(LEAD_ORDER_MESSAGE) for message in messages) or 'LEAD_ORDER' in reason_codes:  # noqa: E501
            dimensions.discard('lead_qualification')
            dimensions.add('priority_tier')
        if LEAD_QUALIFICATION_MESSAGE in messages:
            configured = _failed_lead_dimensions(data, candidate_shift, pid, requirement or {}, a, b)  # noqa: E501
            if not configured:
                configured = _lead_requirement_dimensions(requirement or {})
            if configured:
                dimensions.discard('lead_qualification')
                dimensions.update(configured)
        if 'NOT_ELIGIBLE' in failure_codes and set(evidence_codes) - {'NOT_ELIGIBLE'}:
            dimensions.discard('eligibility')
        if dimensions:
            rejected.add(pid)
            for dimension in dimensions:
                dimension_people.setdefault(dimension, set()).add(pid)

    dimensions = [{'code': code, 'count': len(people)}
                  for code, people in sorted(dimension_people.items())]

    # Tier counts use the exact eligible pool used for ordered lead assignment.  Labels are
    # intentionally omitted because a configured tier may name a private person.
    lead = summary(data, shift, a, b)
    eligible = rule_coverage_people(data, shift, a, b, overlap_pairs=overlap_pairs)
    _pool, orders = lead_order(data, shift, a, b, eligible, lead, overlap_pairs=overlap_pairs) if lead else (set(), [])
    target_key = requirement_key(requirement) if requirement else None
    tier_summary = []
    for req, groups in orders:
        if target_key is not None and requirement_key(req) != target_key:
            continue
        for index, group in enumerate(groups):
            tier_summary.append({'tier': index + 1, 'candidate_count': len(group),
                                 'selected': bool(group and group == first_eligible_group(groups))})
        if tier_summary:
            break
    return {'lead_candidate_count': len(rows),
            'lead_rejected_candidate_count': len(rejected),
            'lead_rejection_dimensions': dimensions,
            'lead_tier_summary': tier_summary}


def has_rule(data, shift):
    """Whether any rule or the duty's type needs a team lead at some time of this duty. One that only says who may lead, or
    how many at most, needs none."""
    return any(rule['minimum'] for rule in requirements(data, shift, aware(shift['start']), aware(shift['end'])))


def still_led(data, shift):
    """Whether this duty has a team lead as it stands: somebody marked as one may lead it, and at every time they are as
    many as the rules ask for. Without such a rule whoever is marked leads."""
    leads = [p for p in shift['participants'] if p.get('team_lead')]
    start, end = aware(shift['start']), aware(shift['end'])
    if not leads or not has_rule(data, shift):
        return bool(leads)
    def may(seat):
        others = {**shift, 'participants': [p for p in shift['participants'] if p is not seat]}
        return not nomination_failures(data, others, seat, boundaries=lead_order_boundaries(data, others))
    return any(may(seat) for seat in leads) and enough_leads(data, shift)


def enough_leads(data, shift, before=None):
    """Whether this duty has as many team leads at every time as the rules ask for. With `before`, the same duty before a
    change, a time that was short already may stay as it was: the check blames a change only for what it makes worse."""
    from .validation import coverage_boundaries
    start, end = aware(shift['start']), aware(shift['end'])
    # A rule for simultaneous duties counts them together, so the duty is counted as it stands here.
    views = [({**data, 'shifts': [duty if row['id'] == duty['id'] else row for row in data.get('shifts', ())]}, duty)
             for duty in (shift, before) if duty]
    points = sorted(set().union(*(coverage_boundaries(view, duty, start, end) for view, duty in views)))
    def lead(row, rule):
        # Another duty can begin or end within this interval: its group says how many lead in each part.
        return min((group['available'] for group in row.get('_groups', ()) if group['key'] == requirement_key(rule)),
                   default=rule['minimum']) if _concurrent(rule) else row['available']
    for a, b in zip(points, points[1:]):
        rows = [counts(view, duty, a, b) for view, duty in views]
        if rows[0] and any(lead(rows[0], rule) < min([rule['minimum'], *(lead(row, rule) for row in rows[1:] if row)])
                           for rule in rows[0]['_requirements']):
            return False
    return True


def counts(data, shift, a, b, *, available=None, scheduled=None, overlap_pairs=None):
    """The shared numeric population: qualified available minima, all factual flags for maxima."""
    from .validation import rule_coverage_people
    a, b = aware(a), aware(b)
    lead = summary(data, shift, a, b)
    if not lead:
        return None
    overlap_pairs = _double_booked(data) if overlap_pairs is None else overlap_pairs
    available = (rule_coverage_people(data, shift, a, b, overlap_pairs=overlap_pairs)
                if available is None else available)
    scheduled = [p for p in shift['participants'] if any(lo <= a and b <= hi for lo, hi in presence_intervals(p))] if scheduled is None else scheduled
    whole = lead['continuity'] == 'whole_duty'
    if any(r.get('selection_order') for r in lead['_requirements']):
        pool, orders = lead_order(data, shift, a, b, available, lead, overlap_pairs=overlap_pairs)
        named = _ordered_nominees(data, shift, a, b, pool, (p for p in scheduled if p.get('team_lead')))
        outside = [(r, groups, named - first_eligible_group(groups)) for r, groups in orders]
        count = len((named & pool).difference(*(people for _, _, people in outside)))
        lead['_outside_selected_group'] = [(r, people) for r, _, people in outside]
        lead['_outside_selected_group_details'] = outside
    else:
        flagged_available = [p for p in available if p.get('team_lead')]
        count = len(_eligible_leads(data, shift, flagged_available, a, b, whole=whole))
    if whole:
        raw_flagged = [p for p in shift['participants'] if p.get('team_lead')]
        if raw_flagged:
            start, end = aware(shift['start']), aware(shift['end'])
            all_reqs = requirements(data, shift, start, end)
            flagged = [p for p in raw_flagged if any(
                lo < r['end'] and r['start'] < hi for lo, hi in presence_intervals(p)
                for r in all_reqs)]
        else:
            flagged = []
    else:
        flagged = [p for p in scheduled if p.get('team_lead')]
    lead['available'], lead['scheduled'] = count, len(flagged)
    concurrent = ([] if data.get('_has_concurrent_lead') is False
                  else [r for r in lead['_requirements'] if _concurrent(r)])
    if concurrent:
        # Shared obligations count distinct people over the matching duty set.
        groups = concurrent_groups(data, shift, a, b)
        for group in groups:
            req = group['requirement']
            qualified_named, named_people = set(), set()
            lo, hi = group['start'], group['end']
            for duty, duty_req in group['duties']:
                eligible = None
                if duty_req.get('selection_order'):
                    duty_lead = summary(data, duty, lo, hi)
                    _, orders = lead_order(data, duty, lo, hi,
                                           rule_coverage_people(data, duty, lo, hi, overlap_pairs=overlap_pairs), duty_lead,
                                           overlap_pairs=overlap_pairs)
                    eligible = next((first_eligible_group(tiers) for r, tiers in orders
                                     if requirement_key(r) == group['key']), set())
                for person in duty.get('participants', ()):
                    pid = person['person_id']
                    present = any(x <= group['start'] and group['end'] <= y for x, y in presence_intervals(person))
                    if not present or not person.get('team_lead'):
                        continue
                    named_people.add(pid)
                    if eligible is not None and pid not in eligible:
                        continue
                    if shared_lead_countable(data, duty, person, duty_req, group['start'], group['end'],
                                             overlap_pairs=overlap_pairs):
                        qualified_named.add(pid)
            group['available'] = len(qualified_named)
            group['scheduled'] = len(named_people)
        if groups:
            lead['_groups'] = groups
            # Preserve the old scalar shape for callers that only need one duty;
            # validation reads each group's values below.
            if all(_concurrent(r) for r in lead['_requirements']):
                lead['available'] = groups[0]['available']
                lead['scheduled'] = groups[0]['scheduled']
    return lead


def tier_skip_words(rows):
    """Why nobody in a higher tier was chosen: each first reason with how many people it covers."""
    from collections import Counter
    if not rows:
        return 'no qualified candidate'
    counts = Counter(row['reasons'][0]['message'] for row in rows)
    return ', '.join(f"{message} ({n})" for message, n in sorted(counts.items(), key=lambda item: (-item[1], item[0])))


def lead_decision_rationale(data, shifts=None, focus=None):
    """Structured rationale per team-lead-governed session: why selected leads won and why others were skipped."""
    from .candidate_evidence import candidate_evidence
    from .generation import allocation_strengths, lead_preference_rules, lead_priority, least_used_lead_goals
    from .recurrence import inactive
    from .validation import rule_coverage_people

    raw_policies = data.get('policies', ())
    expanded = (active_rules(raw_policies, context=dict(data))
                if any(p.get('definition', {}).get('rule', {}).get('kind') == 'catalogue' for p in raw_policies)
                else raw_policies)
    # Index restrictions once for all candidates. Only this explanation owns the
    # dated answers and row indexes, even when the caller prepared earlier facts.
    facts = {key: value for key, value in data.items()
             if not key.endswith('_cache') and key not in ('_person_rows', '_scope_membership_index')}
    if facts.get('_active_policies') is not expanded:
        facts.pop('_active_policies', None)
    facts.update(policies=expanded, _restriction_index_cache={})
    work = EvaluationSnapshot(facts)
    prepare(work)
    live_shifts = [s for s in (shifts if shifts is not None else work.get('shifts', ())) if not inactive(s)]
    focus_set = set(focus) if focus is not None else set(work.get('focus_ids') or [s['id'] for s in live_shifts])
    lead_pref_rules = lead_preference_rules(work)
    strengths = allocation_strengths(work)
    lead_goals = least_used_lead_goals(work)
    from .allocation_score import prior_lead_turns
    from .fairness import goal_applies
    prior_turns_by_shift = prior_lead_turns({**work, 'shifts': live_shifts}, lead_goals)

    people_map = work.get('people') or {}
    policy_names = {p['id']: p['name'] for p in expanded}
    for p in expanded:
        policy_names.setdefault(reported_rule_id(p), p.get('name'))

    decisions = []
    check = work.get('_check_budget', lambda: None)
    for shift in sorted(live_shifts, key=lambda s: (aware(s['start']), s['id'])):
        check()
        sid = shift['id']
        if sid not in focus_set:
            continue
        start, end = aware(shift['start']), aware(shift['end'])
        lead = summary(work, shift, start, end)
        if not lead:
            continue
        overlap_pairs = _double_booked(work)
        available = rule_coverage_people(work, shift, start, end, overlap_pairs=overlap_pairs)
        pool, orders = lead_order(work, shift, start, end, available, lead, overlap_pairs=overlap_pairs)
        attendees = {p['person_id']: p for p in shift.get('participants', ())}
        selected_leads = [p for p in shift.get('participants', ()) if p.get('team_lead')]
        selected_ids = {p['person_id'] for p in selected_leads}
        rule_ids = sorted({reported_rule_id(req['policy']) for req in lead['_requirements'] if req.get('policy')})
        goal_turns = prior_turns_by_shift.get(sid, ())

        def turn_counts(pid):
            """This person's prior turns under each fewest-turns goal that governs them here."""
            return {id(policy): {'rule_id': reported_rule_id(policy), 'rule_name': policy.get('name'),
                                 'turns': counts.get(pid, 0)}
                    for policy, counts in goal_turns if goal_applies(work, policy, pid, shift, start, end)}

        def tiers_above(pid, tier):
            order = next((req.get('selection_order') or () for req, groups in orders
                          if any(pid in group for group in groups)), orders[0][0].get('selection_order') or ())
            return [(number, selection_tier_label(work, order[number - 1])) for number in range(1, min(tier, len(order) + 1))]

        def tier_info_for(pid):
            for req, groups in orders:
                order = req.get('selection_order') or ()
                for idx, group in enumerate(groups):
                    if pid in group:
                        label = selection_tier_label(work, order[idx]) if idx < len(order) else None
                        return idx + 1, label
            # Also check static tier membership for non-attendees so skipped people report their configured tier.
            for req in lead.get('_requirements', ()):
                order = req.get('selection_order') or ()
                if not order:
                    continue
                scope_data = safety_scope_inputs(work, req)
                for idx, conds in enumerate(order):
                    if scope_matches_throughout(scope_data, {'conditions': conds}, pid, shift, start, end):
                        return idx + 1, selection_tier_label(work, conds)
            return None, None

        # Only attendees who could hold the lead place are comparable: a trainee's zero turns decide nothing.
        attendee_turns = {pid: turn_counts(pid) for pid in attendees
                          if pid in selected_ids or fills_lead_place(work, shift, attendees[pid])}
        selected_rows = []
        for p in sorted(selected_leads, key=lambda row: row['person_id']):
            pid = p['person_id']
            tier_num, tier_label = tier_info_for(pid)
            prio = float(lead_priority(work, lead_pref_rules, shift, pid, strengths=strengths)) if lead_pref_rules else 0.0
            turns = attendee_turns[pid]
            # The goal that separated this lead from another attendee, with that goal's own count.
            deciding = next((row for goal, row in turns.items()
                             if (others := [mine[goal]['turns'] for other, mine in attendee_turns.items()
                                            if other != pid and goal in mine])
                             and row['turns'] <= min(others) and row['turns'] < max(others)), None)
            counted = deciding or next(iter(turns.values()), None)
            if orders and tier_num is not None:
                reason = msg = None  # Named below, once everyone in the tiers above has a reason.
            elif deciding is not None:
                reason = 'fewest_rotation_turns'
                msg = f"Fewest prior lead turns under {deciding['rule_name'] or 'rule'} ({deciding['turns']})"
            elif prio > 0:
                reason = 'higher_lead_priority'
                msg = f"Higher lead priority ({prio:g})"
            elif len(attendees) <= 1:
                reason = 'only_eligible_candidate'
                msg = 'Only eligible lead candidate on this session'
            else:
                reason = 'eligible_lead'
                msg = 'Qualified and available team lead'
            selected_rows.append({
                'person_id': pid,
                'display_name': people_map.get(pid, {}).get('display_name', pid),
                'matched_tier': tier_num,
                'matched_tier_label': tier_label,
                'lead_priority': prio,
                'prior_turns': counted['turns'] if counted else None,
                'turn_counts': list(turns.values()),
                'reason': reason,
                'message': msg,
            })

        skipped_rows = []
        # Include both non-lead attendees and off-shift people who match a lead requirement/tier.
        candidate_ids = set(attendees) - selected_ids
        for pid in sorted(people_map):
            if pid in selected_ids or pid in candidate_ids:
                continue
            if any(matches(work, pid, shift, req, start, end) for req in lead.get('_requirements', ())):
                candidate_ids.add(pid)

        for pid in sorted(candidate_ids):
            tier_num, tier_label = tier_info_for(pid)
            turns = turn_counts(pid)
            counted = next(iter(turns.values()), None)
            reasons = []
            if pid in attendees:
                participant = attendees[pid]
                if not covers_required(work, participant, shift):
                    reasons.append({'code': 'LEAD_CONTINUITY', 'category': 'continuity_break',
                                    'message': LEAD_CONTINUITY_MESSAGE})
                if not qualified(work, pid, shift, start, end):
                    reasons.append({'code': 'LEAD_NOT_QUALIFIED', 'category': 'not_qualified',
                                    'message': LEAD_QUALIFICATION_MESSAGE})
                for req, groups in orders:
                    if pid in pool - first_eligible_group(groups):
                        detail = order_exclusion_detail(work, req, groups, pid)
                        reasons.append({'code': 'LEAD_ORDER', 'category': 'higher_seniority_tier_present',
                                        'message': lead_order_message(detail),
                                        'winning_tier': detail['winning_tier'],
                                        'winning_tier_label': detail['winning_tier_label'],
                                        'higher_tier_blocker_ids': detail['higher_tier_blocker_ids'],
                                        'higher_tier_blocker_names': detail['higher_tier_blocker_names']})
                if not reasons and selected_rows:
                    sel_prios = [row['lead_priority'] for row in selected_rows]
                    own_prio = float(lead_priority(work, lead_pref_rules, shift, pid, strengths=strengths)) if lead_pref_rules else 0.0
                    if sel_prios and own_prio < max(sel_prios):
                        reasons.append({'code': 'LEAD_PRIORITY', 'category': 'higher_lead_priority_present',
                                        'message': 'Selected lead had higher configured lead priority'})
                    elif (behind := next(((row, chosen) for goal, row in turns.items()
                                          for chosen in (attendee_turns[sel['person_id']].get(goal) for sel in selected_rows)
                                          if chosen and row['turns'] > chosen['turns']), None)):
                        counted, chosen = behind
                        reasons.append({'code': 'ROTATION_TURNS', 'category': 'more_rotation_turns',
                                        'rule_id': counted['rule_id'],
                                        'message': f"Had more prior lead turns ({counted['turns']}) than the selected lead "
                                                   f"({chosen['turns']}) under {counted['rule_name'] or 'rule'}"})
                    elif orders and tier_num is not None and any((row['matched_tier'] or tier_num) > tier_num
                                                                 for row in selected_rows):
                        reasons.append({'code': 'HIGHER_TIER_NOT_SELECTED', 'category': 'other_candidate_selected',
                                        'message': 'eligible in a higher tier than the selected lead, but not selected'})
                    else:
                        reasons.append({'code': 'LEAD_SLOT_FILLED', 'category': 'other_candidate_selected',
                                        'message': 'Another equally eligible candidate was selected'})
            else:
                ev = candidate_evidence(work, pid, shift)
                for exc in ev.get('exclusions', ()):
                    code = exc['code']
                    if code == 'UNAVAILABLE':
                        reasons.append({'code': code, 'category': 'leave', 'message': 'unavailable (leave or absence)'})
                    elif code == 'EXTERNAL_ROTATION':
                        reasons.append({'code': code, 'category': 'away_rotation', 'message': 'away on external rotation'})
                    elif code == 'RESTRICTION':
                        rid = exc.get('rule_id')
                        reasons.append({'code': code, 'category': 'restriction', 'rule_id': rid,
                                        'message': f"restricted by {policy_names.get(rid) or 'rule'}"})
                    else:
                        reasons.append({'code': code, 'category': 'not_qualified',
                                        'message': code.lower().replace('_', ' ')})
                if not reasons:
                    reasons.append({'code': 'NOT_ASSIGNED', 'category': 'not_assigned_to_session',
                                    'message': 'not assigned to this session'})
            skipped_rows.append({
                'person_id': pid,
                'display_name': people_map.get(pid, {}).get('display_name', pid),
                'matched_tier': tier_num,
                'matched_tier_label': tier_label,
                'prior_turns': counted['turns'] if counted else None,
                'turn_counts': list(turns.values()),
                'reasons': reasons,
            })

        for row in selected_rows:
            if row['reason'] is not None:
                continue
            tiers = tiers_above(row['person_id'], row['matched_tier'])
            row['reason'], row['message'] = selected_tier_reason(row['matched_tier'], row['matched_tier_label'], [
                (number, label, tier_skip_words(
                    [r for r in skipped_rows if r['matched_tier'] == number]
                    + [{'reasons': [{'message': 'also leading this session'}]}
                       for r in selected_rows if r is not row and r['matched_tier'] == number]))
                for number, label in tiers])

        decisions.append({
            'shift_id': sid,
            'start': shift['start'],
            'end': shift['end'],
            'service_ids': list(shift.get('service_ids', ())),
            'assignment_type_id': shift['assignment_type_id'],
            'assignment_type_name': shift.get('type_snapshot', {}).get('name'),
            'rule_ids': rule_ids,
            'selected': selected_rows,
            'skipped': skipped_rows,
        })
    return decisions

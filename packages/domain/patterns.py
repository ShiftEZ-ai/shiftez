"""Shape rules and staff wishes over working days, the validator's side (the solver mirrors it in cp_sat_patterns.py).

A day is the local calendar day a duty starts on (a night belongs to the evening it starts). A rule's scope picks the
duties that count; days with no counted duty are off, including days outside what the snapshot knows. A breach is
reported when it touches a day of the rota being checked. All shape rules are advisory: findings are warnings.
"""

from bisect import bisect_right
from collections import defaultdict
from datetime import date, timedelta
from fractions import Fraction
import hashlib
import json
from math import floor
from zoneinfo import ZoneInfo

from packages.contracts.schemas import (PATTERN_WISH_KINDS, SHAPE_KINDS, WEEKEND_START_DEFAULT,
                                         WEEKEND_DAYS_DEFAULT)

from . import leadership
from .recurrence import inactive
from .time import aware, local_midnight, week_start_of
from .weekends import weekend_of

ONE = timedelta(days=1)
# Rules about whose turn it is count the published turns before this rota too (`alternation_history_goal`).
TURN_KINDS = frozenset({'duty_alternation', 'slot_fairness'})


def day_of(t, zone):
    return aware(t).astimezone(ZoneInfo(zone)).date()


def week_index(day, week_start):
    """Consecutive numbers for calendar weeks that begin on `week_start` (Monday 0)."""
    return (day.toordinal() - 1 - week_start) // 7


def shape_focus_days(data, focus):
    zone = data['organisation']['timezone']
    return {day_of(s['start'], zone) for s in data['shifts']
            if (focus is None or s['id'] in focus) and not inactive(s)}


def effective_gap_focus(policy, focus_days):
    first, end = (date.fromisoformat(str(policy[field])) if policy.get(field) else None
                  for field in ('starts_on', 'ends_on'))
    return sorted(day for day in focus_days if (first is None or first <= day) and (end is None or day < end))


def gap_touches_focus(first, last, focus_days):
    """An interior day off can be in focus even when both bounding duties are in history."""
    index = bisect_right(focus_days, first)
    return index < len(focus_days) and focus_days[index] < last


def runs(days, step=ONE):
    """Maximal runs of consecutive days, as (first, last)."""
    out = []
    for d in sorted(days):
        if out and d - out[-1][1] == step:
            out[-1][1] = d
        else:
            out.append([d, d])
    return [tuple(r) for r in out]


def shape_duties(data, policy, pid, entries):
    """The dated duties a shape rule counts, shared by findings and reach observations."""
    from .validation import counting_policy, policy_applies
    zone = data['organisation']['timezone']
    counted = counting_policy(policy)
    return [(day_of(a, zone), shift) for shift, _, a, b, *choice in entries
            if policy_applies(data, counted, pid, shift, a, b)]


def shape_pair_rows(data, policy, pid, entries):
    """All dated duties needed by directional succession rules, including an unrestricted target side."""
    rule = policy['definition']['rule']
    if rule['kind'] != 'shift_succession' or not ('from_where' in rule or 'to_where' in rule):
        return None
    zone = data['organisation']['timezone']
    return [(day_of(a, zone), shift, participant, a, b) for shift, participant, a, b, *choice in entries]


def shape_types(rows):
    types = defaultdict(set)
    for day, shift in rows:
        types[day].add(shift['assignment_type_id'])
    return types


def shape_counts(rule, types):
    """Observed run lengths and gaps: (first, last, comparison, actual, limit), including compliant runs."""
    if rule['kind'] == 'run_length':
        return [(a, b, comparison, (b - a).days + 1, rule[field])
                for a, b in runs(types) for comparison, field in (('minimum', 'minimum'), ('maximum', 'maximum'))
                if rule.get(field)]
    if rule['kind'] == 'days_off_run':
        days = sorted(types)
        return [(a, b, 'minimum', (b - a).days - 1, rule['minimum'])
                for a, b in zip(days, days[1:]) if (b - a).days > 1]
    return []


def breaches(rule, types, *, pair_rows=None, data=None, policy=None, pid=None):
    """Every breach of one shape rule for one person: (first day, last day, code, words); the days span the work involved.
    `types`: day -> duty type ids worked (counted duties only). Together/apart is handled by the caller."""
    kind, days, out = rule['kind'], set(types), []
    if kind == 'run_length':
        for a, b, comparison, n, limit in shape_counts(rule, types):
            if comparison == 'minimum' and n < limit:
                out.append((a, b, 'RUN_TOO_SHORT', f'{n} day{"s" if n > 1 else ""} in a row (at least {rule["minimum"]} preferred)'))
            if comparison == 'maximum' and n > limit:
                out.append((a, b, 'RUN_TOO_LONG', f'{n} days in a row (at most {rule["maximum"]} preferred)'))
    elif kind == 'days_off_run':
        for a, b, _, gap, limit in shape_counts(rule, types):
            if gap < limit:
                out.append((a, b, 'DAYS_OFF_SHORT', f'{gap} day{"s" if gap > 1 else ""} off between duties ({rule["minimum"]} together preferred)'))
    elif kind == 'weekday_rotation':
        out.extend((d, d + 7 * ONE, 'WEEKDAY_REPEATED', f'{d:%A} again the week after') for d in sorted(days) if d + 7 * ONE in days)
    elif kind == 'weekend_shape':
        weekends = defaultdict(set)
        for d in days:
            first = weekend_of(d, rule)
            if first is not None:
                weekends[first].add(d)
        if rule['shape'] == 'max_consecutive':
            for a, b in runs(weekends, 7 * ONE):
                n = (b - a).days // 7 + 1
                if n > rule['maximum']:
                    out.append((a, b + (rule['weekend_days'] - 1) * ONE, 'WEEKENDS_TOO_LONG',
                                f'{n} weekends in a row (at most {rule["maximum"]} preferred)'))
        for first, worked in weekends.items():
            span = [first + i * ONE for i in range(rule['weekend_days'])]
            if rule['shape'] == 'complete' and len(worked) < len(span):
                out.append((span[0], span[-1], 'WEEKEND_SPLIT', f'works {len(worked)} of {len(span)} weekend days'))
            if rule['shape'] == 'identical_types' and len({frozenset(types[d]) for d in worked}) > 1:
                out.append((span[0], span[-1], 'WEEKEND_TYPES_DIFFER', 'different duties across the weekend'))
    elif kind == 'shift_succession':
        if pair_rows is not None:
            from .validation import pair_matches
            if rule['mode'] == 'forward':
                rank = {t: i for i, t in enumerate(rule['type_order'])}
                for d in days:
                    now = [rank[t] for t in types[d] if t in rank]
                    later = [rank[t] for t in types.get(d + ONE, ()) if t in rank]
                    if now and later and min(later) < max(now):
                        out.append((d, d + ONE, 'SHIFT_ORDER', 'an earlier duty the day after a later one'))
            elif rule['mode'] == 'avoid':
                for day, shift, participant, a, b in pair_rows:
                    if shift.get('assignment_type_id') not in rule['from_type_ids']:
                        continue
                    for other_day, other, other_participant, c, d in pair_rows:
                        distance = (other_day - day).days
                        if (other.get('assignment_type_id') in rule['to_type_ids'] and 1 <= distance <= rule['within_days']
                                and pair_matches(data, policy, pid, (shift, participant, a, b), (other, other_participant, c, d))):
                            out.append((day, day + rule['within_days'] * ONE, 'SHIFT_SUCCESSION', 'a duty that should not follow so soon'))
                            break
            elif rule['mode'] == 'rest_after_series':
                n, r = rule['series_length'], rule['rest_days']
                by_day = defaultdict(list)
                for row in pair_rows:
                    by_day[row[0]].append(row)
                for day in sorted(by_day):
                    series = [by_day.get(day - i * ONE) for i in range(n)]
                    if not all(rows for rows in series):
                        continue
                    from_row = next((row for row in by_day[day]
                                     if row[1].get('assignment_type_id') in rule['from_type_ids']), None)
                    if from_row is None or any(row[1].get('assignment_type_id') in rule['from_type_ids'] for row in by_day.get(day + ONE, ())):
                        continue
                    for offset in range(1, r + 1):
                        for target in by_day.get(day + offset * ONE, ()):
                            if pair_matches(data, policy, pid, from_row, target):
                                out.append((day - (n - 1) * ONE, day + r * ONE, 'REST_AFTER_SERIES',
                                            f'work within {r} day{"s" if r > 1 else ""} after a series'))
                                break
                        else:
                            continue
                        break
            return out
        mode, first = rule['mode'], set(rule['from_type_ids'])
        if mode == 'forward':
            rank = {t: i for i, t in enumerate(rule['type_order'])}
            for d in days:
                now = [rank[t] for t in types[d] if t in rank]
                later = [rank[t] for t in types.get(d + ONE, ()) if t in rank]
                if now and later and min(later) < max(now):
                    out.append((d, d + ONE, 'SHIFT_ORDER', 'an earlier duty the day after a later one'))
        elif mode == 'avoid':
            to = set(rule['to_type_ids'])
            for d in days:
                if first & types[d] and any(to & types.get(d + k * ONE, set()) for k in range(1, rule['within_days'] + 1)):
                    out.append((d, d + rule['within_days'] * ONE, 'SHIFT_SUCCESSION', 'a duty that should not follow so soon'))
        else:
            n, r = rule['series_length'], rule['rest_days']
            for d in days:
                series = all(first & types.get(d - i * ONE, set()) for i in range(n))
                if series and not first & types.get(d + ONE, set()) and any(d + k * ONE in days for k in range(1, r + 1)):
                    out.append((d - (n - 1) * ONE, d + r * ONE, 'REST_AFTER_SERIES', f'work within {r} day{"s" if r > 1 else ""} after a series'))
    return out


def _configured_person_order(policy):
    """Preserve explicit person_ids order from rule scope/priority_groups as deterministic cadence order."""
    order = []
    seen = set()

    def collect(node):
        if not isinstance(node, dict):
            return
        if 'conditions' in node:
            for child in node.get('conditions') or ():
                collect(child)
        elif node.get('field') == 'person_ids' and node.get('op', 'any') in {'any', 'is', 'all'}:
            for pid in node.get('values') or ():
                if isinstance(pid, str) and pid not in seen:
                    seen.add(pid)
                    order.append(pid)

    rule = policy['definition']['rule']
    for group in rule.get('priority_groups') or ():
        collect(group)
    scope = policy['definition'].get('scope') or {}
    if scope.get('person_id') and scope['person_id'] not in seen:
        seen.add(scope['person_id'])
        order.append(scope['person_id'])
    collect(scope.get('conditions'))
    return {pid: idx for idx, pid in enumerate(order)}


def duty_alternation_leeway(rule, minimum):
    """Numeric fair-rotation leeway for a duty_alternation rule."""
    units = rule.get('tolerance_units')
    tol_units = floor(units) if units is not None else 0
    pct = Fraction(str(rule.get('tolerance_percent', 0))) / 100
    pct_val = (minimum * pct.numerator) // pct.denominator if pct > 0 else 0
    return max(tol_units, pct_val)


def duty_alternation_policies(data):
    """The advisory rules about turns in force in this rota (alternation and slot fairness), exactly as the checks and
    solvers read them."""
    from .conditions import active_rules, counting_views
    from .fairness import rota_dates
    first, last = rota_dates(data)
    if not any((rule := p['definition']['rule'])['kind'] in TURN_KINDS
               or rule['kind'] == 'catalogue' and rule.get('id') in TURN_KINDS for p in data.get('policies', ())):
        return []
    # The whole rule set: another rule may override one of these.
    rules = [p for p in active_rules(data['policies'], context=data)
             if p['definition']['rule']['kind'] in TURN_KINDS and p['definition']['severity'] == 'advisory'
             and p['department_id'] == data['workspace']['department_id']
             and (not p.get('starts_on') or str(p['starts_on']) < str(last))
             and (not p.get('ends_on') or str(first) < str(p['ends_on']))]
    return counting_views(data, rules)


def alternation_history_key(policy):
    """One alternation line's key in `fairness_history`; stable between the ledger read and every evaluator."""
    from .conditions import counting_key
    line = policy.get('template_line') or {}
    identity = json.dumps([policy.get('revision'), line.get('id'), line.get('slot'), counting_key(policy)],
                          separators=(',', ':'), default=str)
    return f"{policy['id']}:turns:{hashlib.sha256(identity.encode()).hexdigest()[:24]}"


def alternation_history_goal(data, policy, until):
    """The Fair share measurement of an alternation line's turns before `until` (None when nothing is that old).

    Turns start at the configured sequence date. Without one they follow the default Fair share period, but never
    start before the rule itself does."""
    from packages.contracts.schemas import DEFAULT_FAIR_SHARE_WINDOW
    from .fairness import period_bounds, rota_dates
    rule = policy['definition']['rule']
    if rule.get('sequence_starts_on'):
        start = date.fromisoformat(str(rule['sequence_starts_on']))
    else:
        start, _ = period_bounds(data.get('fairness_default_window') or DEFAULT_FAIR_SHARE_WINDOW, *rota_dates(data))
        if policy.get('starts_on'):
            start = max(start, date.fromisoformat(str(policy['starts_on'])))
    if start >= until:
        return None
    return {**policy, 'definition': {**policy['definition'], 'rule': {
        'kind': 'balance_goal', 'metric': 'lead_turns' if rule.get('lead_only') else 'duties',
        'period': 'custom', 'starts_on': start.isoformat(), 'ends_on': until.isoformat()}}}


class _PlacementTurns:
    """One placement batch, bounded across expanded lines and their selected positions."""

    def __init__(self):
        from .conditions import _SCOPE_CACHE_LIMIT
        self.remaining = _SCOPE_CACHE_LIMIT
        self.by_policy = {}


def _governed_duties(data, policy, counted, earlier, rota_first, seq_start, until):
    from .conditions import _reads_only_setup, scope_tree
    from .validation import session_matches, within_dates

    shifts = data.get('shifts', ())
    placement = data.get('_placement_turns')
    scope = counted['definition']['scope']
    if placement is not None:
        # Expanded lines can share a public ID. Keep their identity, never a previous trial's seats.
        entry = placement.by_policy.get(id(policy))
        if entry is not None and entry[0] is policy:
            return [(day, shifts[i]) for day, i in entry[1]]
        if not _reads_only_setup(scope_tree(scope)):
            placement = None

    zone = data['organisation']['timezone']
    dept_id = policy.get('department_id')
    governed, positions = [], []
    for i, shift in sorted(enumerate(shifts), key=lambda row: (aware(row[1]['start']), row[1]['id'])):
        if inactive(shift):
            continue
        if dept_id and data['types'][shift['assignment_type_id']]['department_id'] != dept_id:
            continue
        start, end = aware(shift['start']), aware(shift['end'])
        d = day_of(start, zone)
        if seq_start is not None and d < seq_start or until is not None and d < until:
            continue
        if not within_dates(earlier if d < rota_first else counted, start, end, zone):
            continue
        if not session_matches(data, scope, shift):
            continue
        governed.append((d, shift))
        if placement is not None:
            positions.append((d, i))
    if placement is not None and len(positions) + 1 <= placement.remaining:
        placement.by_policy[id(policy)] = policy, tuple(positions)
        placement.remaining -= len(positions) + 1
    return governed


def duty_alternation_context(data, policy):
    """Canonical governed units, eligible pools and active priority tiers for a duty_alternation rule."""
    from .validation import (counting_policy, coverage_eligible, effective_type_definition,
                             named_people, policy_applies, scope_matches_throughout)

    rule = policy['definition']['rule']
    unit = rule.get('alternation_unit', 'day')
    lead_only = bool(rule.get('lead_only', False))
    seq_raw = rule.get('sequence_starts_on')
    seq_start = (seq_raw if isinstance(seq_raw, date) else date.fromisoformat(str(seq_raw))) if seq_raw else None
    priority_groups = rule.get('priority_groups') or []
    priority_scopes = [{'conditions': group} for group in priority_groups]
    person_order = _configured_person_order(policy)
    counted = counting_policy(policy)
    # The ledger holds the turns before `until`; the sessions in this snapshot supply every later one.
    recorded = (data.get('fairness_history') or {}).get(alternation_history_key(policy)) or {}
    until = date.fromisoformat(recorded['until']) if recorded.get('until') else None
    prior_turns = {pid: int(row['value']) for pid, row in recorded.get('people', {}).items() if row['value']}
    # An explicit sequence date also counts the published turns it covers from before the rule took effect.
    rota_first = date.fromisoformat(str(data['workspace']['starts_on']))
    dated = counted.get('starts_on') or counted.get('ends_on')
    earlier = {**counted, 'starts_on': None, 'ends_on': None} if seq_start is not None and dated else counted

    if lead_only and '_leadership_cache' not in data:
        data = dict(data)
        leadership.prepare(data)

    governed = _governed_duties(data, policy, counted, earlier, rota_first, seq_start, until)
    if not governed:
        return {'unit': unit, 'lead_only': lead_only, 'sequence_starts_on': seq_start, 'prior_turns': prior_turns,
                'units': [], 'eligible': {}, 'active_tier': {}, 'tier_index': {}, 'person_order': person_order}

    def sort_people(pids):
        return sorted(pids, key=lambda pid: (person_order.get(pid, len(person_order)), pid))

    eligible, active_tier, tier_index = {}, {}, {}
    named = named_people(policy['definition']['scope'])
    all_people = sorted(pid for pid in data.get('people', ()) if named is None or pid in named)
    for d, shift in governed:
        sid = shift['id']
        start, end = aware(shift['start']), aware(shift['end'])
        applied = earlier if d < rota_first else counted
        definition = effective_type_definition(data, shift)
        pool = []
        for pid in all_people:
            if not policy_applies(data, applied, pid, shift, start, end):
                continue
            if not coverage_eligible(data, shift, definition, pid, start, end):
                continue
            if lead_only and not leadership.coverage_qualified(data, pid, shift, start, end):
                continue
            pool.append(pid)
        pool = sort_people(pool)
        eligible[sid] = pool
        if priority_scopes:
            buckets = [[] for _ in priority_scopes]
            for pid in pool:
                idx = next((i for i, sc in enumerate(priority_scopes)
                            if scope_matches_throughout(data, sc, pid, shift, start, end)), -1)
                if idx >= 0:
                    buckets[idx].append(pid)
                    tier_index[sid, pid] = idx + 1
                else:
                    tier_index[sid, pid] = None
            active_tier[sid] = next((group for group in buckets if group), [])
        else:
            active_tier[sid] = list(pool)

    units = []
    if unit == 'day':
        by_day = defaultdict(list)
        for d, shift in governed:
            by_day[d].append(shift)
        for d in sorted(by_day):
            units.append((d, by_day[d]))
    else:
        for d, shift in governed:
            units.append((d, [shift]))
    return {
        'unit': unit,
        'lead_only': lead_only,
        'sequence_starts_on': seq_start,
        'prior_turns': prior_turns,
        'units': units,
        'eligible': eligible,
        'active_tier': active_tier,
        'tier_index': tier_index,
        'person_order': person_order,
    }


def _evaluate_duty_alternation(data, policy, focus, add):
    zone = data['organisation']['timezone']
    rule = policy['definition']['rule']
    ctx = duty_alternation_context(data, policy)
    units = ctx['units']
    if not units:
        return
    unit_kind = ctx['unit']
    lead_only = ctx['lead_only']
    seq_start = ctx['sequence_starts_on']
    strict_zero_tol = (rule.get('tolerance_units') in (None, 0)
                       and Fraction(str(rule.get('tolerance_percent', 0))) == 0)
    turns = defaultdict(int, ctx['prior_turns'])
    prev_worked = {}

    def assigned_on(shift, pid):
        for p in shift.get('participants', ()):
            if p['person_id'] == pid:
                return bool(p.get('team_lead')) if lead_only else True
        return False

    def person_name(pid):
        return data.get('people', {}).get(pid, {}).get('display_name', pid)

    for day, unit_shifts in units:
        in_focus = focus is None or any(s['id'] in focus for s in unit_shifts)
        worked_today = defaultdict(int)
        earlier_today = defaultdict(int)
        for shift_idx, shift in enumerate(unit_shifts):
            sid = shift['id']
            pool = ctx['eligible'].get(sid, [])
            active = ctx['active_tier'].get(sid, [])
            active_set = set(active)
            # 1. Priority-tier check
            if in_focus and active and len(active) < len(pool):
                unassigned_higher = [p for p in active if not assigned_on(shift, p)]
                if unassigned_higher:
                    for pid in pool:
                        if pid not in active_set and assigned_on(shift, pid):
                            add('DUTY_ALTERNATION_PRIORITY',
                                f"{policy['name']}: a higher-priority eligible candidate was available",
                                sid, pid, aware(shift['start']), aware(shift['end']), 'warning', policy,
                                {'kind': 'duty_alternation', 'alternation_unit': unit_kind,
                                 'higher_tier_candidates': [{'person_id': p, 'display_name': person_name(p)}
                                                            for p in unassigned_higher]})
            # 2. Same-day continuity check for whole-day alternation
            if in_focus and unit_kind == 'day' and shift_idx > 0 and active:
                displaced = [p for p in active if earlier_today.get(p) and not assigned_on(shift, p)]
                if displaced:
                    for pid in active:
                        if assigned_on(shift, pid) and not earlier_today.get(pid):
                            add('DUTY_ALTERNATION_SPLIT',
                                f"{policy['name']}: split same-day sessions across different people",
                                sid, pid, aware(shift['start']), aware(shift['end']), 'warning', policy,
                                {'kind': 'duty_alternation', 'alternation_unit': unit_kind,
                                 'earlier_same_day_candidates': [{'person_id': p, 'display_name': person_name(p)}
                                                                 for p in displaced]})
            for pid in pool:
                if assigned_on(shift, pid):
                    worked_today[pid] = 1
                    earlier_today[pid] = 1

        # 3. Turn-count & consecutive-repeat alternation check across units
        unit_tier = []
        seen_tier = set()
        for shift in unit_shifts:
            for pid in ctx['active_tier'].get(shift['id'], []):
                if pid not in seen_tier:
                    seen_tier.add(pid)
                    unit_tier.append(pid)
        if in_focus and len(unit_tier) >= 2:
            min_turns = min(turns[pid] for pid in unit_tier)
            leeway = duty_alternation_leeway(rule, min_turns)
            anchor_shift = next((s for s in unit_shifts if focus is None or s['id'] in focus), unit_shifts[0])
            for pid in unit_tier:
                if not worked_today.get(pid):
                    continue
                excess = turns[pid] - min_turns - leeway
                repeat = False
                skipped = []
                if excess > 0:
                    skipped = [{'person_id': other, 'display_name': person_name(other), 'turns': turns[other]}
                               for other in unit_tier if other != pid and turns[other] < turns[pid] - leeway]
                elif strict_zero_tol and prev_worked.get(pid):
                    rested_tied = [other for other in unit_tier if other != pid
                                   and turns[other] <= min_turns and not prev_worked.get(other)
                                   and not worked_today.get(other)]
                    if rested_tied:
                        repeat = True
                        skipped = [{'person_id': other, 'display_name': person_name(other), 'turns': turns[other]}
                                   for other in rested_tied]
                if excess > 0 or repeat:
                    words = ('repeated consecutive turn while a rested candidate was available' if repeat
                             else f'has {turns[pid]} prior turns vs fewest {min_turns} (leeway {leeway})')
                    add('DUTY_ALTERNATION_ORDER', f"{policy['name']}: {words}",
                        anchor_shift['id'], pid, local_midnight(day, zone), local_midnight(day + ONE, zone),
                        'warning', policy,
                        {'kind': 'duty_alternation', 'alternation_unit': unit_kind,
                         'sequence_starts_on': seq_start.isoformat() if seq_start else None,
                         'turns': turns[pid], 'fewest_turns': min_turns, 'leeway': leeway,
                         'consecutive_repeat': repeat, 'skipped_candidates': skipped})
        for pid, flag in worked_today.items():
            if flag:
                turns[pid] += 1
        prev_worked = dict(worked_today)


def slot_turns(data, policy):
    """One slot (a rule line): its days, who could take it in this rota, and the turns each had before.

    Every day with a session of the line is one turn, for the people the line and the session take at that time. Only days
    of this rota make a finding; the days around it count. A day is (day, person -> sessions, person -> sessions here)."""
    context = duty_alternation_context(data, policy)
    focus = set(data['focus_ids']) if 'focus_ids' in data else None
    days, people = [], set()
    for day, sessions in context['units']:
        everywhere, here = defaultdict(list), defaultdict(list)
        for session in sessions:
            for pid in context['eligible'].get(session['id'], ()):
                everywhere[pid].append(session)
                if focus is None or session['id'] in focus:
                    here[pid].append(session)
        if everywhere:
            days.append((day, everywhere, here))
            people.update(here)
    return days, sorted(people), context['prior_turns']


def slot_breaches(rule, week_start, days, people, prior, worked):
    """Who broke a slot's rotation: (person, code, first day, last day, their last session here, facts).

    `worked(person, sessions)`: the first of the sessions the person works, or None."""
    turns = {}
    for pid in people:
        rows = [(day, worked(pid, sessions.get(pid, ())), worked(pid, inside.get(pid, ()))) for day, sessions, inside in days]
        turns[pid] = [(day, here is not None, here) for day, taken, here in rows if taken is not None]
    totals = {pid: prior.get(pid, 0) + len(rows) for pid, rows in turns.items()}
    lowest, out = min(totals.values(), default=0), []
    for pid in people:
        here = [(day, session) for day, inside, session in turns[pid] if inside]
        if not here:
            continue
        if rule.get('avoid_consecutive_weeks', True):
            by_week = defaultdict(list)
            for day, inside, session in turns[pid]:
                by_week[week_index(day, week_start)].append((day, inside, session))
            for number in sorted(by_week):
                pair = by_week[number] + by_week.get(number + 1, [])
                if number + 1 in by_week and any(inside for _, inside, _ in pair):
                    session = next(session for _, inside, session in reversed(pair) if inside)
                    out.append((pid, 'SLOT_REPEATED', pair[0][0], pair[-1][0], session, {}))
        if totals[pid] > lowest + floor(rule.get('tolerance_units', 1)):
            out.append((pid, 'SLOT_UNEVEN', here[0][0], here[-1][0], here[-1][1],
                        {'turns': totals[pid], 'fewest_turns': lowest}))
    return out


def _evaluate_slot_fairness(data, policy, add):
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    days, people, prior = slot_turns(data, policy)
    words = {'SLOT_REPEATED': 'the same slot two weeks in a row', 'SLOT_UNEVEN': 'more turns at this slot than others'}
    for pid, code, first, last, session, facts in slot_breaches(
            rule, week_start_of(data), days, people, prior,
            lambda pid, sessions: next((s for s in sessions if any(
                p['person_id'] == pid for p in s['participants'])), None)):
        add(code, f"{policy['name']}: {words[code]}", session['id'], pid, local_midnight(first, zone),
            local_midnight(last + ONE, zone), 'warning', policy, {'kind': rule['kind'], **facts})


def evaluate_shapes(data, commitments, focus, add, *, policies=None, wishes=None):
    """Findings for every active advisory shape rule. `commitments`: person -> [(shift, participant, start, end)]."""
    zone = data['organisation']['timezone']
    focus_days = shape_focus_days(data, focus)
    from .validation import named_people, policy_applies
    shape_policies = data['policies'] if policies is None else policies
    for policy in shape_policies:
        data.get('_check_budget', lambda: None)()
        rule = policy['definition']['rule']
        if rule['kind'] not in SHAPE_KINDS:
            continue
        if rule['kind'] == 'duty_alternation':
            _evaluate_duty_alternation(data, policy, focus, add)
            continue
        if rule['kind'] == 'slot_fairness':
            _evaluate_slot_fairness(data, policy, add)
            continue
        gap_focus = effective_gap_focus(policy, focus_days) if rule['kind'] == 'days_off_run' else ()
        named = named_people(policy['definition']['scope'])
        counted, focal = {}, {}
        for pid, entries in commitments.items():
            data.get('_check_budget', lambda: None)()
            if named is not None and pid not in named:
                continue
            if rule['kind'] == 'together_apart' and pid not in rule['person_ids']:
                continue
            rows = shape_duties(data, policy, pid, entries)
            pair_rows = shape_pair_rows(data, policy, pid, entries)
            if rows or pair_rows:
                counted[pid] = rows
                focal[pid] = [(day_of(a, zone), s) for s, _, a, b in entries if s['id'] in focus
                              and policy_applies(data, policy, pid, s, a, b)]

        def report(pid, a, b, code, words, shift=None):
            applicable = [(d, s) for d, s in focal.get(pid, []) if a <= d <= b]
            if not applicable and not gap_touches_focus(a, b, gap_focus):
                return
            shift = shift or (applicable[0][1] if applicable else None)
            add(code, f"{policy['name']}: {words}", shift['id'] if shift else None, pid,
                local_midnight(a, zone), local_midnight(b + ONE, zone), 'warning', policy, {'kind': rule['kind']})

        if rule['kind'] == 'together_apart':
            level = rule.get('level', 'day')
            keys = defaultdict(dict)  # day or session -> person -> shift
            for pid, rows in counted.items():
                for d, s in rows:
                    keys[d if level == 'day' else s['id']][pid] = (d, s)
            for key, who in keys.items():
                d = next(iter(who.values()))[0]
                if rule['mode'] == 'apart' and len(who) > 1:
                    for pid, (_, s) in who.items():
                        report(pid, d, d, 'WORK_APART', f'works with {len(who) - 1} of the people to keep apart', s)
                elif rule['mode'] == 'together' and len(who) < len(rule['person_ids']):
                    for pid, (_, s) in who.items():
                        report(pid, d, d, 'WORK_TOGETHER', f'works without {len(rule["person_ids"]) - len(who)} of the people to keep together', s)
            continue
        for pid, rows in counted.items():
            types = shape_types(rows)
            for a, b, code, words in breaches(rule, types, pair_rows=shape_pair_rows(data, policy, pid, commitments[pid]), data=data, policy=policy, pid=pid):
                report(pid, a, b, code, words)

    shape_wishes = data.get('wishes') if wishes is None else wishes
    outcomes = wish_outcomes(data) if shape_wishes else {}
    for wish in shape_wishes or []:
        if data.get('person_rule_subjects') is not None and wish['person_id'] not in data['person_rule_subjects']:
            continue
        if wish_shape(wish) is None or wish['id'] not in outcomes or outcomes[wish['id']][0] == 1:
            continue
        days = wish_days(wish, data)
        add('WISH_UNMET', f"Pattern wish '{wish['kind'].replace('_', ' ')}' not met", None, wish['person_id'],
            local_midnight(days[0], zone), local_midnight(days[-1] + ONE, zone), 'warning',
            extra={'wish_id': wish['id'], 'kind': wish['kind']})


def wish_days(wish, data):
    """The wish's days inside the rota being checked."""
    w = data['workspace']
    lo, hi = max(date.fromisoformat(str(wish['first_day'])), date.fromisoformat(str(w['starts_on']))), \
        min(date.fromisoformat(str(wish['last_day'])), date.fromisoformat(str(w['ends_on'])) - ONE)
    return [lo + i * ONE for i in range((hi - lo).days + 1)]


def wish_shape(wish):
    """A personal pattern uses the same shape definition and evaluator as department patterns, without a rule copy."""
    kind = wish['kind']
    if kind == 'max_days_in_row':
        return {'kind': 'run_length', 'maximum': wish['limit']}
    if kind == 'min_days_off_together':
        return {'kind': 'days_off_run', 'minimum': wish['limit']}
    if kind in {'max_weekends_in_row', 'whole_weekends'}:
        return {'kind': 'weekend_shape', 'shape': 'complete' if kind == 'whole_weekends' else 'max_consecutive',
                'maximum': wish.get('limit'),
                'weekend_start': wish.get('weekend_start') if wish.get('weekend_start') is not None else WEEKEND_START_DEFAULT,
                'weekend_days': wish.get('weekend_days') if wish.get('weekend_days') is not None else WEEKEND_DAYS_DEFAULT}
    return None


def wish_day_effect(wish, types):
    """Directional alignment with a day's duty types; None is neutral (and honoured)."""
    if wish['kind'] in PATTERN_WISH_KINDS:
        return None
    if wish['kind'] == 'prefer_off':
        return 'against' if types else 'grants'
    if wish['kind'] == 'prefer_on':
        return 'grants' if types else 'against'
    matching = wish['assignment_type_id'] in types
    if wish['kind'] == 'prefer_shift_type':
        return 'grants' if matching else 'against' if types else None
    if wish['kind'] == 'avoid_shift_type':
        return 'against' if matching else None
    raise ValueError(f"Unknown wish kind: {wish['kind']}")


def wish_worked(data):
    """Official duty types by person and local start day, for outcomes and frozen publication evidence."""
    zone = data['organisation']['timezone']
    worked = defaultdict(lambda: defaultdict(set))  # person -> day -> duty types
    for s in data['shifts']:
        if not inactive(s):
            for p in s['participants']:
                worked[p['person_id']][day_of(p['start'], zone)].add(s['assignment_type_id'])
    return worked


def wish_evaluations(data, worked=None):
    """Wish id -> (honoured share, days counted, declined days); patterns are granted or declined as a whole.
    `worked` supplies the caller's person/day index so greedy trials never rescan the whole rota.
    """
    if worked is None:
        worked = wish_worked(data)
    out = {}
    for wish in data.get('wishes') or []:
        days = wish_days(wish, data)
        if not days:
            continue
        mine = worked.get(wish['person_id'], {})
        shape = wish_shape(wish)
        if shape is not None:
            broken = bool(breaches(shape, {day: mine[day] for day in days if mine.get(day)}))
            out[wish['id']] = (float(not broken), len(days), days if broken else [])
        else:
            missed = [day for day in days if wish_day_effect(wish, mine.get(day, ())) == 'against']
            out[wish['id']] = (1 - len(missed) / len(days), len(days), missed)
    return out


def wish_outcomes(data, worked=None):
    """Wish id -> (honoured share, days counted), shared by validation, scoring and greedy trials."""
    return {wid: (share, days) for wid, (share, days, _) in wish_evaluations(data, worked).items()}


def rotation_decision_rationale(data, shifts=None, focus=None):
    """Structured per-session rationale for duty_alternation and least_used_lead rotation rules."""
    from .allocation_score import _Numbers, _sequence_start_date, prior_lead_turns, rotation_leeway
    from .candidate_evidence import candidate_evidence
    from .conditions import active_rules, counting_views, reported_rule_id
    from .fairness import goal_applies
    from .generation import least_used_lead_goals
    from .recurrence import assigned_overlaps
    from .validation import named_people, policy_applies, scope_matches_throughout, session_matches, within_dates

    raw_policies = data.get('policies', ())
    expanded = (active_rules(raw_policies, context=dict(data))
                if any(p.get('definition', {}).get('rule', {}).get('kind') == 'catalogue' for p in raw_policies)
                else raw_policies)
    work = {**data, 'policies': expanded}
    live_shifts = [s for s in (shifts if shifts is not None else work.get('shifts', ())) if not inactive(s)]
    focus_set = set(focus) if focus is not None else set(work.get('focus_ids') or [s['id'] for s in live_shifts])
    zone = work['organisation']['timezone']
    people_map = work.get('people') or {}
    policy_names = {p['id']: p['name'] for p in expanded}
    for p in expanded:
        policy_names.setdefault(reported_rule_id(p), p.get('name'))

    def person_name(pid):
        return people_map.get(pid, {}).get('display_name', pid)

    def exclusion_reasons(pid, shift):
        ev = candidate_evidence(work, pid, shift)
        out = []
        for exc in ev.get('exclusions', ()):
            code = exc['code']
            if code == 'UNAVAILABLE':
                out.append({'code': code, 'category': 'leave', 'message': 'unavailable (leave or absence)'})
            elif code == 'EXTERNAL_ROTATION':
                out.append({'code': code, 'category': 'away_rotation', 'message': 'away on external rotation'})
            elif code == 'RESTRICTION':
                rid = exc.get('rule_id')
                out.append({'code': code, 'category': 'restriction', 'rule_id': rid,
                            'message': f"restricted by {policy_names.get(rid) or 'rule'}"})
            else:
                out.append({'code': code, 'category': 'not_qualified',
                            'message': code.lower().replace('_', ' ')})
        return out

    check = work.get('_check_budget', lambda: None)
    duties = None

    def has_overlap(pid, shift):
        nonlocal duties
        if duties is None:
            duties = assigned_overlaps(live_shifts)
        return next((other for other, _ in duties(pid, shift)), None)

    decisions = []
    counted = counting_views(work, expanded)

    # 1. duty_alternation policies
    for policy in counted:
        rule = policy['definition']['rule']
        if rule['kind'] != 'duty_alternation' or policy['definition']['severity'] != 'advisory':
            continue
        ctx = duty_alternation_context(work, policy)
        if not ctx['units']:
            continue
        # Ineligible people still need explanations. Only rule out people the scope can never match.
        named = named_people(policy['definition']['scope'])
        candidates = people_map if named is None else [pid for pid in people_map if pid in named]
        unit_kind = ctx['unit']
        lead_only = ctx['lead_only']
        seq_start = ctx['sequence_starts_on']
        priority_groups = rule.get('priority_groups') or []
        turns = defaultdict(int, ctx['prior_turns'])
        prev_worked = {}

        def assigned_on(shift, pid):
            for p in shift.get('participants', ()):
                if p['person_id'] == pid:
                    return bool(p.get('team_lead')) if lead_only else True
            return False

        for day, unit_shifts in ctx['units']:
            worked_today = defaultdict(int)
            earlier_today = set()
            unit_tier = []
            seen_t = set()
            for s in unit_shifts:
                for p in ctx['active_tier'].get(s['id'], []):
                    if p not in seen_t:
                        seen_t.add(p)
                        unit_tier.append(p)
            min_turns = min((turns[p] for p in unit_tier), default=0)
            leeway = duty_alternation_leeway(rule, min_turns)

            for shift_idx, shift in enumerate(unit_shifts):
                check()
                sid = shift['id']
                start, end = aware(shift['start']), aware(shift['end'])
                pool = ctx['eligible'].get(sid, [])
                active = ctx['active_tier'].get(sid, [])
                active_set = set(active)
                selected_pids = [p['person_id'] for p in shift.get('participants', ())
                                 if (p.get('team_lead') if lead_only else True)]
                if sid in focus_set:
                    selected_rows = []
                    for pid in sorted(selected_pids):
                        t_idx = ctx['tier_index'].get((sid, pid))
                        t_label = (leadership.selection_tier_label(work, priority_groups[t_idx - 1])
                                   if t_idx is not None and t_idx - 1 < len(priority_groups) else None)
                        prior = turns[pid]
                        same_day_cont = bool(unit_kind == 'day' and shift_idx > 0 and pid in earlier_today)
                        within_tol = prior <= min_turns + leeway
                        if same_day_cont:
                            reason = 'same_day_continuity'
                            msg = f'Continued same-day whole-day alternation ({prior} prior day turns)'
                        elif priority_groups and pid in active_set and len(active_set) < len(pool):
                            reason, msg = leadership.selected_tier_reason(t_idx, t_label, [
                                (n, leadership.selection_tier_label(work, priority_groups[n - 1]), 'no eligible candidate')
                                for n in range(1, t_idx)])
                        elif prior == min_turns and not prev_worked.get(pid):
                            reason = 'fewest_rotation_turns'
                            msg = f'Next in fair alternating cadence ({prior} prior turns)'
                        elif within_tol:
                            reason = 'within_fair_rotation_tolerance'
                            msg = f'Within fair rotation tolerance ({prior} prior turns, min {min_turns}, leeway {leeway})'
                        else:
                            reason = 'assigned_outside_tolerance'
                            msg = f'Assigned with {prior} prior turns (min {min_turns}, leeway {leeway})'
                        selected_rows.append({
                            'person_id': pid,
                            'display_name': person_name(pid),
                            'matched_tier': t_idx,
                            'matched_tier_label': t_label,
                            'prior_turns': prior,
                            'within_tolerance': within_tol,
                            'same_day_continuation': same_day_cont,
                            'reason': reason,
                            'message': msg,
                        })

                    # Scoped candidates not selected on this shift
                    scoped_candidates = {
                        pid for pid in candidates
                        if pid not in selected_pids
                        and policy_applies(work, policy, pid, shift, start, end)
                    }
                    skipped_rows = []
                    for pid in sorted(scoped_candidates):
                        t_idx = ctx['tier_index'].get((sid, pid))
                        if t_idx is None and priority_groups:
                            for idx, conds in enumerate(priority_groups):
                                if scope_matches_throughout(work, {'conditions': conds}, pid, shift, start, end):
                                    t_idx = idx + 1
                                    break
                        t_label = (leadership.selection_tier_label(work, priority_groups[t_idx - 1])
                                   if t_idx is not None and t_idx - 1 < len(priority_groups) else None)
                        reasons = []
                        if pid not in pool:
                            reasons.extend(exclusion_reasons(pid, shift))
                            if lead_only and not reasons and not leadership.coverage_qualified(work, pid, shift, start, end):
                                reasons.append({'code': 'LEAD_NOT_QUALIFIED', 'category': 'not_qualified',
                                                'message': leadership.LEAD_QUALIFICATION_MESSAGE})
                        elif active and pid not in active_set:
                            reasons.append({'code': 'PRIORITY_TIER', 'category': 'higher_seniority_tier_present',
                                            'message': 'Higher priority tier had eligible candidates'})
                        else:
                            other_shift = has_overlap(pid, shift)
                            if other_shift is not None:
                                other_name = other_shift.get('type_snapshot', {}).get('name') or other_shift['assignment_type_id']
                                reasons.append({'code': 'TIME_OVERLAP', 'category': 'overlap',
                                                'other_shift_id': other_shift['id'],
                                                'message': f'overlapping assignment ({other_name})'})
                            if unit_kind == 'day' and shift_idx > 0 and earlier_today and pid not in earlier_today:
                                reasons.append({'code': 'SAME_DAY_CONTINUITY', 'category': 'same_day_continuity',
                                                'message': 'Selected person already worked an earlier session today'})
                            if turns[pid] > min_turns:
                                reasons.append({'code': 'ROTATION_TURNS', 'category': 'more_rotation_turns',
                                                'message': f'Had more prior turns ({turns[pid]}) than minimum ({min_turns})'})
                            elif prev_worked.get(pid) and any(not prev_worked.get(s) for s in selected_pids):
                                reasons.append({'code': 'CONSECUTIVE_REPEAT', 'category': 'consecutive_repeat',
                                                'message': 'Worked immediately preceding turn; alternated to rested candidate'})
                        if not reasons:
                            reasons.append({'code': 'ALTERNATION_SELECTED_OTHER', 'category': 'other_candidate_selected',
                                            'message': 'Another eligible alternating candidate was selected'})
                        skipped_rows.append({
                            'person_id': pid,
                            'display_name': person_name(pid),
                            'matched_tier': t_idx,
                            'matched_tier_label': t_label,
                            'prior_turns': turns[pid],
                            'reasons': reasons,
                        })

                    decisions.append({
                        'shift_id': sid,
                        'day': day.isoformat(),
                        'start': shift['start'],
                        'end': shift['end'],
                        'service_ids': list(shift.get('service_ids', ())),
                        'assignment_type_id': shift['assignment_type_id'],
                        'assignment_type_name': shift.get('type_snapshot', {}).get('name'),
                        'rule_id': reported_rule_id(policy),
                        'rule_version': policy.get('revision'),
                        'rule_name': policy.get('name'),
                        'rule_kind': 'duty_alternation',
                        'alternation_unit': unit_kind,
                        'sequence_starts_on': seq_start.isoformat() if seq_start else None,
                        'tolerance_percent': rule.get('tolerance_percent', 0),
                        'tolerance_units': rule.get('tolerance_units'),
                        'selected': selected_rows,
                        'skipped': skipped_rows,
                    })

                for pid in pool:
                    if assigned_on(shift, pid):
                        worked_today[pid] = 1
                        earlier_today.add(pid)
            for pid, flag in worked_today.items():
                if flag:
                    turns[pid] += 1
            prev_worked = dict(worked_today)

    # 2. least_used_lead BalanceGoal policies
    lead_goals = least_used_lead_goals(work)
    if lead_goals:
        if '_leadership_cache' not in work:
            leadership.prepare(work)
        q = _Numbers()
        prior_turns = {(sid, id(policy)): counts
                       for sid, rows in prior_lead_turns({**work, 'shifts': live_shifts}, lead_goals).items()
                       for policy, counts in rows}
        for policy, _ in lead_goals:
            rule = policy['definition']['rule']
            unit_kind = rule.get('alternation_unit', 'session')
            seq_start = _sequence_start_date(rule)
            ordered_shifts = sorted(live_shifts, key=lambda s: (aware(s['start']), s['id']))
            from itertools import groupby
            for day, day_group in groupby(ordered_shifts, key=lambda s: day_of(s['start'], zone)):
                day_group = list(day_group)
                if seq_start is not None and day < seq_start:
                    continue
                earlier_today = set()
                for shift_idx, shift in enumerate(day_group):
                    check()
                    sid = shift['id']
                    turns = prior_turns.get((sid, id(policy)), {})
                    start, end = aware(shift['start']), aware(shift['end'])
                    if not within_dates(policy, start, end, zone):
                        continue
                    if not session_matches(work, policy['definition']['scope'], shift):
                        continue
                    lead_req = leadership.summary(work, shift, start, end)
                    if not lead_req:
                        continue
                    attendees = {p['person_id']: p for p in shift.get('participants', ())}
                    selected_pids = [p['person_id'] for p in shift.get('participants', ()) if p.get('team_lead')]
                    eligible_present = [
                        pid for pid, p in attendees.items()
                        if goal_applies(work, policy, pid, shift, aware(p['start']), aware(p['end']))
                        and leadership.fills_lead_place(work, shift, p)
                    ]
                    if sid in focus_set and (selected_pids or eligible_present):
                        min_turns = min((turns.get(pid, 0) for pid in eligible_present), default=0)
                        leeway = rotation_leeway(rule, min_turns, max((turns.get(pid, 0) for pid in eligible_present), default=0), q)
                        selected_rows = []
                        for pid in sorted(selected_pids):
                            prior = turns.get(pid, 0)
                            same_day_cont = bool(unit_kind == 'day' and shift_idx > 0 and pid in earlier_today)
                            within_tol = prior <= min_turns + leeway
                            reason = ('same_day_continuity' if same_day_cont else
                                      'fewest_rotation_turns' if prior == min_turns else
                                      'within_fair_rotation_tolerance' if within_tol else 'assigned_outside_tolerance')
                            msg = (f'Continued same-day whole-day lead ({prior} prior day turns)' if same_day_cont else
                                   f'Fewest prior lead turns ({prior})' if prior == min_turns else
                                   f'Within fair rotation tolerance ({prior} vs min {min_turns}, leeway {leeway})'
                                   if within_tol else f'Assigned with {prior} prior lead turns (min {min_turns}, leeway {leeway})')
                            selected_rows.append({
                                'person_id': pid,
                                'display_name': person_name(pid),
                                'matched_tier': None,
                                'matched_tier_label': None,
                                'prior_turns': prior,
                                'within_tolerance': within_tol,
                                'same_day_continuation': same_day_cont,
                                'reason': reason,
                                'message': msg,
                            })
                        skipped_rows = []
                        for pid in sorted(set(eligible_present) - set(selected_pids)):
                            reasons = []
                            if unit_kind == 'day' and shift_idx > 0 and earlier_today and pid not in earlier_today:
                                reasons.append({'code': 'SAME_DAY_CONTINUITY', 'category': 'same_day_continuity',
                                                'message': 'Selected lead already led an earlier session today'})
                            if turns.get(pid, 0) > min_turns:
                                reasons.append({'code': 'ROTATION_TURNS', 'category': 'more_rotation_turns',
                                                'message': f'Had more prior lead turns ({turns.get(pid, 0)}) than minimum ({min_turns})'})
                            if not reasons:
                                reasons.append({'code': 'LEAD_SLOT_FILLED', 'category': 'other_candidate_selected',
                                                'message': 'Another equally eligible candidate was selected'})
                            skipped_rows.append({
                                'person_id': pid,
                                'display_name': person_name(pid),
                                'matched_tier': None,
                                'matched_tier_label': None,
                                'prior_turns': turns.get(pid, 0),
                                'reasons': reasons,
                            })
                        decisions.append({
                            'shift_id': sid,
                            'day': day.isoformat(),
                            'start': shift['start'],
                            'end': shift['end'],
                            'service_ids': list(shift.get('service_ids', ())),
                            'assignment_type_id': shift['assignment_type_id'],
                            'assignment_type_name': shift.get('type_snapshot', {}).get('name'),
                            'rule_id': reported_rule_id(policy),
                            'rule_version': policy.get('revision'),
                            'rule_name': policy.get('name'),
                            'rule_kind': 'balance_goal',
                            'alternation_unit': unit_kind,
                            'sequence_starts_on': seq_start.isoformat() if seq_start else None,
                            'tolerance_percent': rule.get('tolerance_percent', 10),
                            'tolerance_units': rule.get('tolerance_units'),
                            'selected': selected_rows,
                            'skipped': skipped_rows,
                        })
                    earlier_today.update(selected_pids)

    decisions.sort(key=lambda r: (r['start'], r['shift_id'], r['rule_id']))
    return decisions

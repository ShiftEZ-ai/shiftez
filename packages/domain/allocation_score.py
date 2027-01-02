"""Allocation preference items shared by the schedule score and its symbolic objective."""
from .recurrence import inactive
from collections import defaultdict
from datetime import date
from fractions import Fraction
from functools import cache
from itertools import groupby
from math import floor, lcm

from . import leadership
from .conditions import _SCOPE_CACHE_LIMIT, eligible_supervisors, scope_tree
from .generation import (allocation_policy_matches, allocation_overtime_allowed, allocation_supervisor_present,
                         has_supervisor_preference, lead_preference_rules, lead_priority_weight, preference_window,
                         preferred_supervisors, assignment_fixed, can_promote_usual_assignee, least_used_lead_goals,
                         least_used_lead_groups)
from .generation_scope import protects_existing
from .time import aware, local_midnight, zone_info
from .validation import (_effective_type_definition_view, _pure_static_session_tree, attached_to, coverage_boundary_inputs, named_people,
                         person_free, policy_applies, role_on_duty, session_matches, supervision_commitments, type_department)

from .score_normalization import SCORE_SCALE as SCALE


class _Numbers:
    def maximum(self, values, bound=SCALE):
        return max(list(values) or [0])

    def minimum(self, values, bound=SCALE):
        return min(values)

    def any(self, values):
        return int(any(values))

    def positive(self, value):
        return int(value > 0)

    def ratio(self, numerator, denominator, bound=SCALE):
        return min(bound, SCALE * numerator // max(1, denominator))

    def divide(self, numerator, denominator, bound=SCALE):
        return min(bound, numerator // max(1, denominator))

    def var(self, expression):
        return expression


def rotation_leeway(rule, minimum, bound, q):
    """Honor tolerance_units and tolerance_percent for turn-based rotation and alternation rules."""
    units = rule.get('tolerance_units')
    tol_units = floor(units) if units is not None else 0
    default_pct = 10 if rule.get('kind') == 'balance_goal' else 0
    pct = Fraction(str(rule.get('tolerance_percent', default_pct))) / 100
    if pct <= 0:
        return tol_units
    pct_bound = (bound * pct.numerator) // pct.denominator
    minimum_leeway = max(tol_units, pct_bound)
    if isinstance(minimum, int):
        pct_val = (minimum * pct.numerator) // pct.denominator
        return max(minimum_leeway, pct_val)
    pct_val = q.divide(minimum * pct.numerator, pct.denominator, minimum_leeway)
    return q.maximum([tol_units, pct_val, pct_bound], minimum_leeway)


def _sequence_start_date(rule):
    value = rule.get('sequence_starts_on')
    if not value:
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value))


def prior_lead_turns(data, goals):
    """Duty id -> [(goal, person -> lead turns before that duty)], one entry per goal whose sequence has started.

    Every goal keeps its own total: its ledger history, then this rota's earlier credited turns. Duties around the
    rota are already in that history, so only the rota's own duties add to it."""
    from .fairness import goal_applies
    if not goals:
        return {}
    focus = set(data.get('focus_ids') or [s['id'] for s in data['shifts']])
    zone = zone_info(data['organisation']['timezone'])
    shifts = sorted((s for s in data['shifts'] if s['id'] in focus and not inactive(s)),
                    key=lambda s: (aware(s['start']), s['id']))
    credited = leadership.lead_turn_pairs(data, shifts)
    totals = [{pid: int(row.get('value', 0)) for pid, row in history.items()} for _, history in goals]
    result = {}
    for day, day_shifts in groupby(shifts, key=lambda s: aware(s['start']).astimezone(zone).date()):
        started = [(policy, counts, set()) for (policy, _), counts in zip(goals, totals)
                   if (first := _sequence_start_date(policy['definition']['rule'])) is None or day >= first]
        for _, simultaneous in groupby(day_shifts, key=lambda s: aware(s['start'])):
            earned = []
            for shift in simultaneous:
                result[shift['id']] = [(policy, dict(counts)) for policy, counts, _ in started]
                for p in shift['participants']:
                    if (shift['id'], p['person_id']) in credited:
                        earned.extend((policy, counts, led, p['person_id']) for policy, counts, led in started
                                      if goal_applies(data, policy, p['person_id'], shift, aware(p['start']), aware(p['end'])))
            for policy, counts, led, pid in earned:
                if policy['definition']['rule'].get('alternation_unit', 'session') == 'day':
                    led.add(pid)
                else:
                    counts[pid] = counts.get(pid, 0) + 1
        for _, counts, led in started:
            for pid in led:
                counts[pid] = counts.get(pid, 0) + 1
    return result


def least_used_lead_items(data, goals, *, choices=None, participants=None, leads=None, math=None, strengths=None,
                          objectives=None, details=None):
    """Evaluate or compile the same windowed turn counts and present-group minimum."""
    from .fairness import goal_applies
    from packages.contracts.schemas import StrengthMultipliers

    if not goals:
        return
    q = math or _Numbers()
    strengths = strengths or StrengthMultipliers().model_dump()
    check = data.get('_check_budget', lambda: None)
    data = dict(data)
    if '_leadership_cache' not in data:
        leadership.prepare(data)
    ordered_leads = any(p['definition']['rule'].get('selection_order') for p in data['_leadership_policies'])
    boundary_inputs = coverage_boundary_inputs(data) if ordered_leads else None
    focus = set(data['focus_ids'])
    shifts = {s['id']: s for s in data['shifts'] if s['id'] in focus and not inactive(s)}
    zone = zone_info(data['organisation']['timezone'])
    if leads is None:
        participants = {(sid, p['person_id']): p for sid, shift in shifts.items() for p in shift['participants']}
        choices = dict.fromkeys(participants, 1)
        leads = {key: int(p.get('team_lead', False)) for key, p in participants.items()}
        counted = dict.fromkeys(leadership.lead_turn_pairs(data, shifts.values()), 1)
    else:
        from .cp_sat_goals import _shared_lead_terms
        counted = _shared_lead_terms(q.model, data, shifts, leads, math=q)
    from .score import saved_booking
    # Search rows copy the scored rota's freezes; a saved view of that rota has none to keep.
    frozen = {(sid, p['person_id']) for sid, shift in shifts.items() for p in shift['participants'] if p.get('_witness_fixed')}
    by_duty = defaultdict(list)
    for (sid, pid), flag in leads.items():
        if sid in shifts:
            by_duty[sid].append((pid, flag))
    rules = lead_preference_rules(data)
    bound = len(shifts) + max((int(row.get('value', 0)) for _, history in goals for row in history.values()), default=0)
    totals = defaultdict(int)
    goal_units = {id(policy): policy['definition']['rule'].get('alternation_unit', 'session') for policy, _ in goals}
    goal_seq_starts = {id(policy): _sequence_start_date(policy['definition']['rule']) for policy, _ in goals}
    ordered = sorted(shifts.values(), key=lambda s: (aware(s['start']), s['id']))

    @cache
    def higher_group_present(sid, higher):
        return q.any(choices[sid, pid] for pid in sorted(higher))

    def local_start_day(shift):
        return aware(shift['start']).astimezone(zone).date()

    for day, day_shifts in groupby(ordered, key=local_start_day):
        day_shifts = list(day_shifts)
        day_pending = defaultdict(list)
        day_earlier_leads = defaultdict(list)
        for _, simultaneous in groupby(day_shifts, key=lambda s: aware(s['start'])):
            pending = defaultdict(list)
            slot_leads = defaultdict(list)
            for shift in simultaneous:
                check()
                sid = shift['id']
                candidates = {}
                for pid, flag in by_duty[sid]:
                    check()
                    p = participants[sid, pid]
                    a, b = aware(p['start']), aware(p['end'])
                    term = counted.get((sid, pid), 0)
                    if not isinstance(term, int) or term:
                        for policy, _ in goals:
                            seq_start = goal_seq_starts[id(policy)]
                            if seq_start is not None and day < seq_start:
                                continue
                            if goal_applies(data, policy, pid, shift, a, b):
                                if goal_units[id(policy)] == 'day':
                                    day_pending[id(policy), pid].append(term)
                                    slot_leads[id(policy), pid].append(flag)
                                else:
                                    pending[id(policy), pid].append(term)
                    seat = p if (sid, pid) in frozen else saved_booking(p)
                    if (isinstance(flag, int) and not flag and (shift['locked'] or
                            (assignment_fixed(shift, seat) or protects_existing(data, shift, seat))
                            and not can_promote_usual_assignee(data, shift, seat))):
                        continue
                    if leadership.fills_lead_place(data, shift, p):
                        candidates[pid] = p
                eligible_presence = {pid: choices[sid, pid] for pid in candidates}
                if ordered_leads and candidates:
                    duty = {**shift, 'participants': [participants[sid, pid] for pid, _ in by_duty[sid]]}
                    blockers = leadership.lead_candidate_blockers(data, duty, candidates, boundary_inputs=boundary_inputs)
                    eligible_presence = {}
                    for pid, higher in blockers.items():
                        choice = choices[sid, pid]
                        if higher:
                            # Solving can leave every higher-group attendee off the duty.
                            choice = q.minimum([choice, 1 - higher_group_present(sid, higher)], 1)
                        if not isinstance(choice, int) or choice:
                            eligible_presence[pid] = choice
                    candidates = {pid: candidates[pid] for pid in eligible_presence}
                active_goals = [
                    (policy, history) for policy, history in goals
                    if goal_seq_starts[id(policy)] is None or day >= goal_seq_starts[id(policy)]
                ]
                priorities, groups = least_used_lead_groups(
                    data, shift, candidates, active_goals, rules, strengths, lambda policy, pid: totals[id(policy), pid])
                optimize = objectives is not None and sid in objectives[2]
                preferred = {}
                if groups and len(set(priorities.values())) > 1:
                    credits = {pid: int(priority * strengths['medium']) for pid, priority in priorities.items()}
                    maximum = max(credits.values())
                    best = q.maximum([credit * eligible_presence[pid] for pid, credit in credits.items()], maximum)
                    for pid, credit in credits.items():
                        flag = leads[sid, pid]
                        if isinstance(flag, int) and not flag:
                            continue
                        miss = q.maximum([0, best - credit], maximum)
                        preferred[pid] = 1 - q.positive(miss)
                        if optimize:
                            objectives[0].append(q.minimum([miss, maximum * flag], maximum))
                for policy, counts in groups:
                    if len(counts) < 2:
                        continue
                    rule = policy['definition']['rule']
                    unit = goal_units[id(policy)]
                    # Absent candidates receive a sentinel above every possible present count.
                    minimum = q.minimum([q.var(count + (bound + 1) * (1 - eligible_presence[pid]))
                                         for pid, count in counts.items()], 2 * bound + 1)
                    leeway = rotation_leeway(rule, minimum, bound, q)
                    comparable = q.positive(sum(eligible_presence[pid] for pid in counts) - 1)
                    earlier_led = {}
                    any_earlier_eligible = 0
                    if unit == 'day':
                        earlier_led = {
                            p: q.any(day_earlier_leads.get((id(policy), p), ()))
                            for p in counts
                        }
                        any_earlier_eligible = q.any(
                            q.minimum([earlier_led[p], eligible_presence[p]], 1) for p in counts
                        )
                    for pid, count in counts.items():
                        flag = leads[sid, pid]
                        if isinstance(flag, int) and not flag:
                            continue
                        active = q.minimum([flag, comparable, preferred.get(pid, 1)], 1)
                        turn_gap = q.minimum([q.maximum([0, q.var(count - minimum - leeway)], bound), bound * active], bound)
                        same_day_switch = 0
                        if unit == 'day':
                            same_day_switch = q.minimum([active, any_earlier_eligible, 1 - earlier_led[pid]], 1)
                        gap = q.maximum([turn_gap, same_day_switch], bound) if unit == 'day' else turn_gap
                        if optimize and not isinstance(gap, int):
                            objectives[1].append(gap)
                        if details is not None and isinstance(gap, int) and gap > 0:
                            skipped_candidates = []
                            for other_pid, other_count in sorted(counts.items()):
                                if other_pid == pid or not eligible_presence.get(other_pid):
                                    continue
                                if (isinstance(other_count, int) and isinstance(count, int)
                                        and (other_count < count - (leeway if isinstance(leeway, int) else 0)
                                             or (unit == 'day' and earlier_led.get(other_pid)))):
                                    skipped_candidates.append({
                                        'person_id': other_pid,
                                        'display_name': data.get('people', {}).get(other_pid, {}).get('display_name', other_pid),
                                        'turns': other_count,
                                        'led_earlier_same_day': bool(unit == 'day' and earlier_led.get(other_pid)),
                                    })
                            details[id(policy), sid, pid] = {
                                'alternation_unit': unit,
                                'sequence_starts_on': (goal_seq_starts[id(policy)].isoformat()
                                                       if goal_seq_starts[id(policy)] else None),
                                'tolerance_percent': rule.get('tolerance_percent', 10),
                                'tolerance_units': rule.get('tolerance_units'),
                                'leeway': leeway if isinstance(leeway, int) else 0,
                                'same_day_switch': bool(same_day_switch),
                                'skipped_candidates': skipped_candidates,
                            }
                        yield policy, shift, pid, count, minimum, gap, active
            for key, terms in pending.items():
                totals[key] = q.var(totals[key] + sum(terms))
            for key, flags in slot_leads.items():
                day_earlier_leads[key].extend(flags)
        for key, terms in day_pending.items():
            # Whole-day alternation counts at most one turn per local day even across AM + PM sessions.
            totals[key] = q.var(totals[key] + q.any(terms))


class _PlacementSessions:
    """One placement batch keeps its expanded rule objects alive and its focused duty setup fixed."""

    def __init__(self):
        self.by_policy = {}
        self.remaining = _SCOPE_CACHE_LIMIT

    def remember(self, policy, matches):
        # Charge for each expanded line (even an empty selection) and every retained session ID.
        cost = 1 + len(matches)
        if cost <= self.remaining:
            self.by_policy[id(policy)] = tuple(matches)
            self.remaining -= cost


def allocation_score_items(data, choices=None, participants=None, pairings=None, overtime_choices=None, *, leads=None,
                           math=None, strengths=None, lead_objectives=None):
    """Return {person_id, policy, label, weight, loss ticks, active}; no choices evaluates the observed rota."""
    from packages.contracts.schemas import StrengthMultipliers
    check = data.get('_check_budget', lambda: None)
    placement = data.get('_placement_sessions') if choices is None and math is None and '_check_budget' not in data else None
    q = math or _Numbers()
    strengths = strengths or StrengthMultipliers().model_dump()
    data = {**data, '_allocation_match_cache': data.get('_allocation_match_cache', {})}
    policies = [
        p for p in data['policies'] if (rule := p['definition']['rule'])['kind'] == 'allocation_preference'
        and (not (rule.get('session_priority') or rule.get('lead_priority')) or rule.get('priority') or rule.get('overtime_priority')
             or rule.get('balance_by', 'none') != 'none')
    ]
    lead_preferences = lead_preference_rules(data)
    overtime_rules = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'allocation_overtime']
    attached_people = {row['person_id'] for row in data.get('mentorships', [])}
    historical_lead_goals = least_used_lead_goals(data)
    if not policies and not lead_preferences and not overtime_rules and not attached_people and not historical_lead_goals:
        return []
    shifts = {s['id']: s for s in data['shifts'] if not inactive(s)}
    focus = set(data['focus_ids'])
    focused_shifts = [(sid, shift) for sid, shift in shifts.items() if sid in focus]
    actual = {(s['id'], p['person_id']): p for s in shifts.values() for p in s['participants']}
    choices = dict.fromkeys(actual, 1) if choices is None else choices
    participants = actual if participants is None else participants
    pairings, overtime_choices = pairings or {}, overtime_choices or {}
    people = sorted(set(data['people']) | {pid for _, pid in actual})
    assigned_sessions = defaultdict(set)
    if math is None:
        for sid, pid in choices:
            check()
            if sid in focus and choices[sid, pid]:
                assigned_sessions[pid].add(sid)
    paired = defaultdict(dict)
    for (sid, pid, supervisor), pair in pairings.items():
        check()
        paired[sid, pid][supervisor] = pair
    supervisors = {}
    needs_supervisors = any(has_supervisor_preference(p['definition']['rule'])
                            or p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'} for p in policies)

    def participant(sid, pid):
        shift = shifts[sid]
        return participants.get((sid, pid), actual.get((sid, pid), {
            'person_id': pid, 'start': shift['start'], 'end': shift['end'], 'overtime': False, 'participation': 'staff'}))

    all_supervisors = False
    by_session = defaultdict(set)
    supervisor_role_by_session = defaultdict(set)
    grant_holders = None
    known_people = set(people)
    if needs_supervisors:
        # Exposure denominators include unselected opportunities; named pairs may reference an absent supervisor.
        all_supervisors = any(p['definition']['rule'].get('balance_by') in {'supervisor', 'supervisor_group'} for p in policies)
        for source in (actual, participants):
            for (sid, pid), person in source.items():
                check()
                if role_on_duty(data, shifts[sid], person) == 'supervisor':
                    supervisor_role_by_session[sid].add(pid)
                if not all_supervisors:
                    if person.get('supervisor_person_id'):
                        by_session[sid].add(person['supervisor_person_id'])
        if not all_supervisors:
            for sid, pid in choices:
                check()
                by_session[sid].add(pid)
            for sid, _, supervisor in pairings:
                check()
                by_session[sid].add(supervisor)
        grant_holders = defaultdict(set)
        for grant in data.get('grants', ()):
            if not grant.get('revoked'):
                grant_holders[grant['department_id'], grant['capability_id']].add(grant['person_id'])
        if '_supervision_commitments' not in data:
            data = {**data, '_supervision_commitments': supervision_commitments(data)}

    def supervisors_for(sid):
        cached = supervisors.get(sid)
        if cached is not None:
            return cached
        shift = shifts[sid]
        a, b = aware(shift['start']), aware(shift['end'])
        definition = _effective_type_definition_view(data, shift)
        sup_rule = definition.get('supervision')
        if not sup_rule:
            # Unsupervised duties only qualify participants explicitly marked as supervisor.
            pool = supervisor_role_by_session.get(sid, set())
            if not pool:
                supervisors[sid] = set()
                return supervisors[sid]
            candidates = pool if all_supervisors else (by_session[sid] & pool)
            candidates = sorted(candidates & known_people)
        else:
            dept = type_department(data, shift)
            holders = grant_holders.get((dept, sup_rule['capability_id']), set()) if dept is not None else set()
            if not holders:
                supervisors[sid] = set()
                return supervisors[sid]
            candidates = sorted((known_people if all_supervisors else (by_session[sid] & known_people)) & holders)
        supervisors[sid] = {pid for pid in candidates if allocation_supervisor_present(
            data, shift, participant(sid, pid), a, b)}
        return supervisors[sid]

    def supervisor_terms(sid, pid):
        if paired[sid, pid]:
            return paired[sid, pid]
        named = participant(sid, pid).get('supervisor_person_id')
        return {named: choices.get((sid, pid), 0)} if named else {}

    def applies(policy, sid, pid):
        return allocation_policy_matches(data, policy, shifts[sid], pid)

    def active_preference(policy, sid, pid):
        choice = choices.get((sid, pid), 0)
        rule = policy['definition']['rule']
        if not has_supervisor_preference(rule):
            return choice
        if math is None and not choice:
            return 0
        options = supervisor_terms(sid, pid)
        possible = supervisors_for(sid)
        eligible = preferred_supervisors(data, rule, shifts[sid], pid, possible)
        preferred = q.any(choices.get((sid, supervisor), 0) for supervisor in eligible)
        if options:
            # Optional pair variables may all be zero; only a selected pair overrides co-presence.
            fallback = q.minimum([1 - q.any(options.values()), preferred], 1)
            preferred = q.any([q.any(options.get(supervisor, 0) for supervisor in eligible), fallback])
        return q.minimum([choice, preferred], 1)

    items = []

    def add(pid, policy, label, weight, loss, active):
        items.append({'person_id': pid, 'policy': policy, 'label': label, 'weight': weight, 'loss': loss, 'active': active})

    positive = defaultdict(list)
    # All ceilings share the positive medium strength as denominator. Sum and compare numerators only.
    base_ceilings = defaultdict(int)
    person_ceilings = defaultdict(int)
    zone_name = data['organisation']['timezone']
    tz = zone_info(zone_name)
    shift_time_sigs = {}
    static_groups = defaultdict(list)
    for sid, shift in focused_shifts:
        static_groups[(shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'))].append((sid, shift))

    def _shift_sig(sid, shift):
        sig = shift_time_sigs.get(sid)
        if sig is None:
            a, b = aware(shift['start']), aware(shift['end'])
            la, lb = a.astimezone(tz), b.astimezone(tz)
            sig = shift_time_sigs[sid] = (
                a, b,
                (shift['assignment_type_id'], tuple(shift['service_ids']), shift.get('location_id'),
                 la.weekday(), la.hour, la.minute, la.second, la.utcoffset(),
                 lb.weekday(), lb.hour, lb.minute, lb.second, lb.utcoffset(), b - a))
        return sig

    sig_ceilings = defaultdict(int)

    for policy in policies:
        check()
        rule = policy['definition']['rule']
        scope = policy['definition']['scope']
        weight = strengths[policy['definition'].get('strength', 'medium')]
        base = rule.get('priority', 0)
        extra = rule.get('overtime_priority', 0)
        multiplier = Fraction(weight, strengths['medium'])
        positive_priority = max(0, base, base + extra)
        positive_coefficients = multiplier * max(0, base), multiplier * max(0, base + extra)
        ceiling = weight * positive_priority
        named = named_people(scope)
        policy_people = people if named is None else sorted(set(people) & named)
        if not policy_people:
            continue
        tree = scope_tree(scope)
        can_static_session = _pure_static_session_tree(tree)
        matching_shifts = {}
        # Copies of a rule share its public ID. Keep their group order, but read this trial's seats.
        selected = placement.by_policy.get(id(policy)) if placement is not None and can_static_session else None
        if selected is not None:
            matching_shifts = {sid: shifts[sid] for sid in selected}
        elif can_static_session:
            for group_rows in static_groups.values():
                check()
                matched = session_matches(data, scope, group_rows[0][1])
                for _ in range(len(group_rows) - 1):
                    check()
                if matched:
                    for sid, shift in group_rows:
                        matching_shifts[sid] = shift
            if placement is not None:
                placement.remember(policy, matching_shifts)
        else:
            for sid, shift in focused_shifts:
                check()
                if session_matches(data, scope, shift):
                    matching_shifts[sid] = shift
        if not matching_shifts:
            continue
        if math is None and rule.get('balance_by', 'none') == 'none' and not overtime_choices:
            # Observed scoring with no exposure balancing: unassigned shifts always have choice == active == 0.
            is_pf = named is None and person_free(scope)
            if is_pf:
                probe_pid = policy_people[0]
                can_sig = can_static_session
                p_start = local_midnight(str(policy['starts_on']), zone_name) if policy.get('starts_on') else None
                p_end = local_midnight(str(policy['ends_on']), zone_name) if policy.get('ends_on') else None
                sig_applied = {}

                def pf_applies(sid, shift):
                    if can_sig:
                        a, b, sig = _shift_sig(sid, shift)
                        if (p_start is None or p_start <= a) and (p_end is None or b <= p_end):
                            hit = sig_applied.get(sig)
                            if hit is not None:
                                return hit
                            res = applies(policy, sid, probe_pid)
                            sig_applied[sig] = res
                            return res
                    return applies(policy, sid, probe_pid)

                if positive_priority:
                    applied_shifts = {}
                    seen_sigs_here = set()
                    unbounded_dates = p_start is None and p_end is None
                    for sid, shift in matching_shifts.items():
                        if can_sig:
                            a, b, sig = _shift_sig(sid, shift)
                            if (p_start is None or p_start <= a) and (p_end is None or b <= p_end):
                                ok = sig_applied.get(sig)
                                if ok is None:
                                    ok = sig_applied[sig] = applies(policy, sid, probe_pid)
                                if ok:
                                    applied_shifts[sid] = shift
                                    if unbounded_dates:
                                        if sig not in seen_sigs_here:
                                            seen_sigs_here.add(sig)
                                            sig_ceilings[sig] += ceiling
                                    else:
                                        base_ceilings[sid] += ceiling
                                continue
                        if applies(policy, sid, probe_pid):
                            applied_shifts[sid] = shift
                            base_ceilings[sid] += ceiling
                    if not applied_shifts:
                        continue
                    for pid in policy_people:
                        check()
                        matched, against = [], []
                        for sid in sorted(assigned_sessions[pid]):
                            if sid not in applied_shifts:
                                continue
                            check()
                            active = active_preference(policy, sid, pid)
                            overtime = active if participant(sid, pid).get('overtime') else 0
                            matched.append(active)
                            against.append(int(base < 0) * (active - overtime) + int(base + extra < 0) * overtime)
                            if active:
                                positive[sid, pid].append((positive_coefficients[0], active - overtime))
                                positive[sid, pid].append((positive_coefficients[1], overtime))
                        if matched:
                            add(pid, policy, 'allocation preference', weight, q.ratio(sum(against), sum(matched)), q.any(matched))
                        else:
                            add(pid, policy, 'allocation preference', weight, 0, 0)
                else:
                    pf_applied = {}
                    for pid in policy_people:
                        check()
                        matched, against = [], []
                        for sid in sorted(assigned_sessions[pid]):
                            shift = matching_shifts.get(sid)
                            if shift is None:
                                continue
                            check()
                            ok = pf_applied.get(sid)
                            if ok is None:
                                ok = pf_applied[sid] = pf_applies(sid, shift)
                            if not ok:
                                continue
                            active = active_preference(policy, sid, pid)
                            overtime = active if participant(sid, pid).get('overtime') else 0
                            matched.append(active)
                            against.append(int(base < 0) * (active - overtime) + int(base + extra < 0) * overtime)
                        if matched:
                            add(pid, policy, 'allocation preference', weight, q.ratio(sum(against), sum(matched)), q.any(matched))
                continue
            if positive_priority:
                for pid in policy_people:
                    check()
                    pid_assigned = assigned_sessions[pid]
                    matched, against = [], []
                    any_matched = False
                    for sid, shift in matching_shifts.items():
                        check()
                        if not applies(policy, sid, pid):
                            continue
                        any_matched = True
                        person_ceilings[sid, pid] += ceiling
                        if sid not in pid_assigned:
                            continue
                        active = active_preference(policy, sid, pid)
                        overtime = active if participant(sid, pid).get('overtime') else 0
                        matched.append(active)
                        against.append(int(base < 0) * (active - overtime) + int(base + extra < 0) * overtime)
                        if active:
                            positive[sid, pid].append((positive_coefficients[0], active - overtime))
                            positive[sid, pid].append((positive_coefficients[1], overtime))
                    if matched:
                        add(pid, policy, 'allocation preference', weight, q.ratio(sum(against), sum(matched)), q.any(matched))
                    elif any_matched:
                        add(pid, policy, 'allocation preference', weight, 0, 0)
                continue
        for pid in policy_people:
            check()
            matched, against, windows = [], [], set()
            considered = (matching_shifts if math is not None or positive_priority or rule.get('balance_by', 'none') != 'none'
                          else {sid: matching_shifts[sid] for sid in sorted(assigned_sessions[pid]) if sid in matching_shifts})
            for sid, shift in considered.items():
                check()
                if not applies(policy, sid, pid):
                    continue
                choice = choices.get((sid, pid), 0)
                active = active_preference(policy, sid, pid)
                overtime = overtime_choices.get((sid, pid))
                overtime = q.minimum([active, overtime], 1) if overtime is not None else active if participant(sid, pid).get('overtime') else 0
                matched.append(active)
                against.append(int(base < 0) * (active - overtime) + int(base + extra < 0) * overtime)
                if positive_priority:
                    if math is not None or active:
                        positive[sid, pid].append((positive_coefficients[0], active - overtime))
                        positive[sid, pid].append((positive_coefficients[1], overtime))
                    person_ceilings[sid, pid] += ceiling
                if rule.get('balance_by', 'none') != 'none':
                    windows.add(preference_window(data, policy, shift))
            if matched:
                add(pid, policy, 'allocation preference', weight, q.ratio(sum(against), sum(matched)), q.any(matched))
            for lo, hi in sorted(windows):
                check()
                groups, modes, mode_count = defaultdict(list), [], []
                for sid, shift in shifts.items():
                    check()
                    a, b = aware(shift['start']), aware(shift['end'])
                    if not lo <= a < hi or not policy_applies(data, policy, pid, shift, a, b):
                        continue
                    choice = choices.get((sid, pid), 0)
                    basis = rule['balance_by']
                    if basis in {'supervisor', 'supervisor_group'}:
                        sup_pool = supervisors_for(sid)
                        available = (eligible_supervisors(data, rule, shift, sup_pool)
                                     if basis == 'supervisor_group' else sup_pool)
                        terms = supervisor_terms(sid, pid)
                        for supervisor in sorted(available):
                            groups[supervisor if basis == 'supervisor' else None].append(terms.get(supervisor, 0))
                    elif basis == 'service_mode':
                        known = {data['services'][s].get('mode') for s in shift['service_ids']}
                        if known and known <= {'physical', 'virtual'}:
                            fraction = Fraction(int(rule.get('balance_target_mode', 'virtual') in known), len(known))
                            target = Fraction(str(rule.get('balance_target_share', 0.5))).limit_denominator(SCALE)
                            modes.append((fraction - target, choice))
                            mode_count.append(choice)
                    else:
                        groups[None].append(choice)
                exposure, maximum = [], 0
                for xs in groups.values():
                    count = sum(xs)
                    for k, slope in ((1, 1), (2, 1), (3, 2)):
                        if len(xs) > k:
                            exposure.append(slope * q.maximum([0, count - k], len(xs)))
                            maximum += slope * (len(xs) - k)
                balance_weight = weight * Fraction(str(rule.get('balance_weight', 1)))
                if maximum:
                    add(pid, policy, 'allocation exposure', balance_weight, q.ratio(sum(exposure), maximum), q.any(x for xs in groups.values() for x in xs))
                if modes:
                    unit = lcm(*(coefficient.denominator for coefficient, _ in modes))
                    deviation = sum(int(coefficient * unit) * x for coefficient, x in modes)
                    absolute = q.maximum([deviation, -deviation], len(modes) * unit)
                    add(pid, policy, 'service mode share', balance_weight, q.ratio(absolute, unit * sum(mode_count)), q.any(mode_count))

    if base_ceilings or person_ceilings or sig_ceilings:
        # One fixed opportunity ceiling preserves priority differences between sessions.
        def _base_at(sid):
            total_c = base_ceilings.get(sid, 0)
            if sig_ceilings:
                s_sig = _shift_sig(sid, shifts[sid])[2]
                if s_sig in sig_ceilings:
                    total_c = total_c + sig_ceilings[s_sig]
            return total_c

        best_numerator = max(sig_ceilings.values(), default=0)
        if base_ceilings:
            best_numerator = max(best_numerator, max(_base_at(sid) for sid in base_ceilings))
        if person_ceilings:
            best_numerator = max(best_numerator, max(_base_at(sid) + extra for (sid, _), extra in person_ceilings.items()))
        positive_people = {pid for _, pid in positive}
        best = Fraction(best_numerator, strengths['medium'])
        best_num, best_den = best.numerator, best.denominator
        for pid in people if math is not None else sorted(assigned_sessions):
            check()
            sessions = sorted(focus & set(shifts) if math is not None else assigned_sessions[pid])
            if pid not in positive_people:
                assigned = [choices.get((sid, pid), 0) for sid in sessions]
                if assigned:
                    active = q.any(assigned)
                    add(pid, None, 'missed positive allocation priority', strengths['medium'], SCALE * active, active)
                continue
            losses, assigned = [], []
            for sid in sessions:
                check()
                coefficients = positive.get((sid, pid), [])
                choice = choices.get((sid, pid), 0)
                if not coefficients:
                    losses.append(q.ratio(best_num * choice, best_num))
                else:
                    unit = lcm(best_den, *(c.denominator for c, _ in coefficients))
                    best_scaled = best_num * (unit // best_den)
                    achieved = sum((c.numerator * (unit // c.denominator)) * active for c, active in coefficients)
                    losses.append(q.ratio(best_scaled * choice - achieved, best_scaled))
                assigned.append(choice)
            if assigned:
                loss = q.ratio(sum(losses), SCALE * sum(assigned))
                add(pid, None, 'missed positive allocation priority', strengths['medium'], loss, q.any(assigned))
    if lead_preferences:
        if '_leadership_cache' not in data:
            leadership.prepare(data)
        credits = defaultdict(Fraction)
        qualified = {}
        for policy in lead_preferences:
            named = named_people(policy['definition']['scope'])
            subjects = people if named is None else sorted(set(people) & named)
            weight = lead_priority_weight(policy, strengths)
            for sid, shift in focused_shifts:
                check()
                if session_matches(data, policy['definition']['scope'], shift):
                    for pid in subjects:
                        check()
                        if applies(policy, sid, pid):
                            key = sid, pid
                            if key not in qualified:
                                qualified[key] = leadership.fills_lead_place(data, shift, participant(sid, pid))
                            if qualified[key]:
                                credits[key] += weight
        if credits:
            lead_ceilings = defaultdict(Fraction)
            for (sid, _), credit in credits.items():
                lead_ceilings[sid] = max(lead_ceilings[sid], credit)
            lead_duties = {sid: {sid} for sid in lead_ceilings}
            # A different duty in the same group can supply the same required leader.
            for sid, ceiling in list(lead_ceilings.items()):
                check()
                for group in leadership.concurrent_groups(data, shifts[sid]):
                    for duty, _ in group['duties']:
                        other = duty['id']
                        if other in focus and other in shifts:
                            lead_ceilings[other] = max(lead_ceilings[other], ceiling)
                            lead_duties[sid].add(other)
            unit = lcm(*(value.denominator for value in credits.values()))
            best_ceiling = max(lead_ceilings.values())
            credit_limit = int(best_ceiling * unit)
            lead_flags = ({key: int(p.get('team_lead', False)) for key, p in actual.items()}
                          if leads is None else leads)
            selected, missed, available = defaultdict(list), defaultdict(list), defaultdict(list)
            leaders_by_duty, earned_by_duty = defaultdict(list), defaultdict(list)
            for (sid, pid), flag in lead_flags.items():
                check()
                if sid in lead_ceilings and (not isinstance(flag, int) or flag):
                    ceiling = int(lead_ceilings[sid] * unit)
                    earned = int(credits.get((sid, pid), 0) * unit) * flag
                    leaders_by_duty[sid].append(flag)
                    earned_by_duty[sid].append(earned)
                    selected[pid].append(flag)
                    missed[pid].append(ceiling * flag - earned)
                    available[pid].append(ceiling * flag)
            duty_led = {sid: q.any(flags) for sid, flags in leaders_by_duty.items()}
            duty_credit = {sid: q.maximum(earned, credit_limit) for sid, earned in earned_by_duty.items()}
            target_led = {sid: q.any(duty_led.get(duty, 0) for duty in sorted(duties))
                          for sid, duties in lead_duties.items()}
            target_credit = {sid: q.maximum([duty_credit.get(duty, 0) for duty in sorted(duties)], credit_limit)
                             for sid, duties in lead_duties.items()}
            # A leader already at full preference loss cannot express a missed opportunity on their own.
            for (sid, pid), credit in credits.items():
                check()
                choice = choices.get((sid, pid), 0)
                if isinstance(choice, int) and not choice:
                    continue
                own_credit = int(credit * unit)
                shortfall = q.maximum([0, own_credit - target_credit[sid]], own_credit)
                miss = q.minimum([shortfall, own_credit * choice, own_credit * target_led[sid]], own_credit)
                active = q.positive(miss)
                if not isinstance(active, int) or active:
                    selected[pid].append(active)
                    missed[pid].append(miss)
                    available[pid].append(int(lead_ceilings[sid] * unit) * active)
            weight = best_ceiling * strengths['medium']
            for pid, flags in selected.items():
                add(pid, None, 'lead priority', weight, q.ratio(sum(missed[pid]), sum(available[pid])), q.any(flags))
    for policy, _, pid, _, _, gap, active in least_used_lead_items(
            data, historical_lead_goals, choices=choices, participants=participants, leads=leads,
            math=math, strengths=strengths, objectives=lead_objectives):
        weight = strengths[policy['definition'].get('strength', 'medium')]
        add(pid, policy, 'lead with fewer turns', weight, SCALE * q.positive(gap), active)
    for pid in sorted(attached_people & set(people)):
        check()
        for level, strength in (('required', 'medium'), ('preferred', 'low')):
            matched, missed = [], []
            for sid, shift in focused_shifts:
                check()
                mentors = {mentor for mentor, attachment in attached_to(
                    data, pid, shift, aware(shift['start']), aware(shift['end'])).items() if attachment == level}
                if not mentors:
                    continue
                choice = choices.get((sid, pid), 0)
                paired_with = q.any(supervisor_terms(sid, pid).get(mentor, 0) for mentor in mentors)
                matched.append(choice)
                missed.append(choice - paired_with)
            if matched:
                add(pid, None, f'{level} consultant attachment', strengths[strength], q.ratio(sum(missed), sum(matched)), q.any(matched))
    if overtime_rules:
        options = data.get('_score_options') or data.get('generation_options') or {}
        weight = strengths['medium'] * options.get('overtime_penalty', 1)
        if weight:
            named = [named_people(p['definition']['scope']) for p in overtime_rules]
            overtime_people = people if any(ids is None for ids in named) else sorted(set(people) & set().union(*named))
            for pid in overtime_people:
                check()
                if math is None and leads is None and not overtime_choices:
                    pid_assigned = assigned_sessions[pid]
                    matched, extra = [], []
                    for sid in sorted(pid_assigned):
                        check()
                        shift = shifts[sid]
                        booked = participant(sid, pid)
                        if not allocation_overtime_allowed(data, shift, pid, participant=booked):
                            continue
                        matched.append(1)
                        extra.append(1 if booked.get('overtime') else 0)
                    if matched:
                        add(pid, None, 'overtime allocation', weight, q.ratio(sum(extra), sum(matched)), 1)
                        continue
                    for sid, shift in focused_shifts:
                        if sid in pid_assigned:
                            continue
                        check()
                        if allocation_overtime_allowed(data, shift, pid, participant=participant(sid, pid)):
                            add(pid, None, 'overtime allocation', weight, 0, 0)
                            break
                    continue
                matched, extra = [], []
                for sid, shift in focused_shifts:
                    check()
                    choice = choices.get((sid, pid), 0)
                    booked = participant(sid, pid)
                    if leads is not None:
                        # A symbolic candidate has no booked role until the solver chooses it.
                        booked = {**booked, 'team_lead': False}
                    if not allocation_overtime_allowed(data, shift, pid, participant=booked):
                        if leads is None or not allocation_overtime_allowed(
                                data, shift, pid, participant={**booked, 'team_lead': True}):
                            continue
                        choice = leads.get((sid, pid), 0)
                    matched.append(choice)
                    extra.append(overtime_choices.get((sid, pid), choice if participant(sid, pid).get('overtime') else 0))
                if matched:
                    add(pid, None, 'overtime allocation', weight, q.ratio(sum(extra), sum(matched)), q.any(matched))
    return items

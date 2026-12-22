"""Translate canonical quota rows and assignment contributions to integer bounds."""
from bisect import bisect_left
from datetime import date, timedelta
import math
from collections import defaultdict
from fractions import Fraction

from ortools.sat.python import cp_model

from .quota_capacity import DutyCapacity
from .conditions import reported_rule_id, scope_matches_throughout
from .quotas import (QUOTA_DEVIATION_CODES, evaluate_quotas, explicit_proration, membership_overlaps, period_bounds,
                     quota_contribution, quota_loss_terms, quota_window_amount)
from .fairness import quota_target_key
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, inactive
from .time import aware, local_midnight, overlaps
from .validation import ancestor_ids, category_scope_ids, exception_for, person_free
from .solver_provenance import policy_name
from .generation_scope import selected_session_ids

# Measured deviations, including an approved exception, never leave the quota report unresolved.
QUOTA_REPORT_DEVIATIONS = frozenset({*QUOTA_DEVIATION_CODES.values(), 'RULE_EXCEPTION'})


def _merge_intervals(intervals):
    if not intervals:
        return [], []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for lo, hi in ordered[1:]:
        if lo <= merged[-1][1]:
            if hi > merged[-1][1]:
                merged[-1] = (merged[-1][0], hi)
        else:
            merged.append((lo, hi))
    return merged, [lo for lo, _ in merged]


def _overlaps_merged(a, b, merged, starts):
    if not merged or a >= b:
        return False
    idx = bisect_left(starts, b) - 1
    return idx >= 0 and merged[idx][1] > a


def _weighted_sum(pairs):
    const = 0
    exprs, coeffs = [], []
    all_ones = True
    for coeff, var in pairs:
        if not coeff:
            continue
        if isinstance(var, int):
            const += coeff * var
        else:
            exprs.append(var)
            coeffs.append(coeff)
            if coeff != 1:
                all_ones = False
    if not exprs:
        return const
    if all_ones:
        total = exprs[0] if len(exprs) == 1 else cp_model.LinearExpr.sum(exprs)
    else:
        total = cp_model.LinearExpr.weighted_sum(exprs, coeffs)
    return total + const if const else total


def blocking_unresolved(findings, selected_intervals):
    """Return the unresolved quota findings that stop the search; an empty list lets it continue.

    Any blocker other than QUOTA_PRORATION_UNRESOLVED (e.g., QUOTA_SCOPE_LIMIT early abort,
    QUOTA_CONTEXT_MISSING, QUOTA_TIME_AMBIGUOUS) invalidates the whole report and always blocks.
    An unresolved proration blocks only when it can overlap the selected sessions, whatever the rule.
    """
    unresolved = [f for f in findings if f['code'] not in QUOTA_REPORT_DEVIATIONS]
    if not selected_intervals or any(f['code'] != 'QUOTA_PRORATION_UNRESOLVED' for f in unresolved):
        return unresolved
    merged, starts = _merge_intervals(selected_intervals)
    return [f for f in unresolved if not f.get('start') or not f.get('end')
            or _overlaps_merged(aware(f['start']), aware(f['end']), merged, starts)]


def add_quotas(model, data, by_person, penalise, *, diagnostic_proposal=False, leads=None, score_items=None, score_strengths=None, target_group=None,
               strict_minima=None, diagnostic_domains=None, staffing_targets=None, staffing_demand=None,
               structural_shortfalls=None, candidates=None):
    # Targets, rotation proration, overrides, subjects and context checks stay in
    # the reporting evaluator, including the canonical planning-population audience.
    # Empty work reveals targets without trial schedules.
    empty = {**data, '_quota_evaluation_ids': True, 'shifts': [{**s, 'participants': []} for s in data['shifts']]}
    findings = []

    def record(code, message, **kwargs):
        rule_arg = kwargs.get('rule')
        rule_id = reported_rule_id(rule_arg) if isinstance(rule_arg, dict) else rule_arg
        person_id = kwargs.get('person')
        a, b = kwargs.get('a'), kwargs.get('b')
        start = a.isoformat() if hasattr(a, 'isoformat') else a
        end = b.isoformat() if hasattr(b, 'isoformat') else b
        extra = kwargs.get('extra')
        if isinstance(rule_arg, dict):
            line = rule_arg.get('template_line') or {}
            extra = {**(extra or {}),
                     'rule_severity': rule_arg['definition']['severity'],
                     'rule_strength': rule_arg['definition'].get('strength', 'medium'),
                     **{k: line[k] for k in ('line', 'slot') if k in line},
                     **({'count_bucket': rule_arg['count_bucket']} if 'count_bucket' in rule_arg else {})}
        entry = {'code': code, 'message': message, 'rule_id': rule_id, 'person_id': person_id,
                 'start': start, 'end': end, 'detail': extra}
        if rule_id is not None:
            entry['rule'] = rule_id
        if person_id is not None:
            entry['person'] = person_id
        findings.append(entry)

    report = evaluate_quotas(empty, record, ancestor_ids, exception_for, include_evaluation_policy=True)
    if report is None:
        return []
    selected = set(selected_session_ids(data))
    editable = set(data.get('_generation_editable', selected))
    selected_intervals = [(aware(s['start']), aware(s['end'])) for s in data['shifts'] if s['id'] in selected]
    merged_selected, selected_starts = _merge_intervals(selected_intervals)
    if not report['complete']:
        in_scope_unresolved = blocking_unresolved(findings, merged_selected)
        if in_scope_unresolved:
            if staffing_demand is not None:
                staffing_demand.update(data.get('_generation_editable', selected_session_ids(data)))
            return in_scope_unresolved
    issues, targets = [], defaultdict(list)
    capacity, proofs = None, []
    if score_items is not None:
        from packages.contracts.schemas import StrengthMultipliers
        from .cp_sat_score import ScoreModel
        scoring = ScoreModel(model)
        strengths = data.get('_allocation_strengths') or StrengthMultipliers().model_dump()
    check = data.get('_check_budget', lambda: None)
    zone = data['organisation']['timezone']
    workspace = data['workspace']
    workspace_id = workspace['id']
    department_id = workspace['department_id']
    types = data['types']
    dept_memberships = [m for m in data['memberships'] if m['department_id'] == department_id]
    members_cache = {}
    context_draft_id = (data.get('context_draft') or {}).get('id')
    pub_workspace_ids = frozenset(
        source['workspace_id'] for source in data.get('quota_context', {}).get('publications', [])
    )
    policy_meta_cache = {}
    shift_match_cache = {}
    midnight_cache = {}

    def _midnight(day_str):
        cached = midnight_cache.get(day_str)
        if cached is None:
            cached = midnight_cache[day_str] = local_midnight(date.fromisoformat(day_str), zone)
        return cached

    closure_policies = active_absence_closure_policies(data)
    closed_by_person = defaultdict(list)
    closed_const = None
    for shift in data['shifts']:
        if inactive(shift) and counts_in_workload_targets(data, shift, policies=closure_policies):
            for participant in shift['participants']:
                if closed_const is None:
                    closed_const = model.new_constant(1)
                closed_by_person[participant['person_id']].append(
                    (shift, participant, aware(participant['start']), aware(participant['end']), closed_const))
    for row in report['rows']:
        check()
        if row.get('status') == 'unresolved' or row.get('amount') is None or '_evaluation_policy' not in row:
            continue
        policy = row.pop('_evaluation_policy')
        rule, scope = policy['definition']['rule'], policy['definition']['scope']
        pid = row['person_id']
        scored = score_items is not None and (row['severity'] == 'advisory' or row['comparison'] == 'target')
        if scored:
            score_strength = row.get('strength', policy['definition'].get('strength', 'medium'))
            score_weight = strengths[score_strength]
        policy_id_key = id(policy)
        meta = policy_meta_cache.get(policy_id_key)
        if meta is None:
            a_p, b_p = period_bounds(policy, zone)
            explicit = explicit_proration(rule)
            cmp_mode = rule.get('comparison')
            clip_window = cmp_mode in {'minimum', 'target'} or explicit
            own_a, own_b = a_p, b_p
            ext_a, ext_b = a_p, b_p
            if clip_window:
                first_own, last_own = str(workspace['starts_on']), str(workspace['ends_on'])
                p_start, p_end = (str(policy['starts_on']) if policy.get('starts_on') else first_own,
                                  str(policy['ends_on']) if policy.get('ends_on') else last_own)
                own_a = max(a_p, _midnight(max(first_own, p_start)))
                own_b = min(b_p, _midnight(min(last_own, p_end)))
                if rule.get('starts_on') and rule.get('ends_on'):
                    first_ext, last_ext = str(rule['starts_on']), str(rule['ends_on'])
                    pe_start = str(policy['starts_on']) if policy.get('starts_on') else first_ext
                    pe_end = str(policy['ends_on']) if policy.get('ends_on') else last_ext
                    ext_a = max(a_p, _midnight(max(first_ext, pe_start)))
                    ext_b = min(b_p, _midnight(min(last_ext, pe_end)))
            meta = policy_meta_cache[policy_id_key] = (
                a_p, b_p, explicit, clip_window, own_a, own_b, ext_a, ext_b,
                frozenset(rule['assignment_type_ids']) if rule['assignment_type_ids'] else None,
                frozenset(rule['participation']) if rule['participation'] else None,
                rule['overtime'],
                scope.get('service_id'),
                scope.get('location_id'),
                person_free(scope),
                bool(policy.get('_live_zero')),
                frozenset(category_scope_ids(scope)),
                _overlaps_merged(a_p, b_p, merged_selected, selected_starts),
                {},  # per-shift eligibility + person_free scope cache
            )
        (a, b, explicit, clip_window, own_a, own_b, ext_a, ext_b,
         type_ids, part_filter, ot_mode, scope_service, scope_location,
         is_person_free, is_live_zero, cat_ids, window_overlaps_selected,
         shift_cache) = meta
        if exception_for(data, policy, pid, a, b):
            if scored:
                score_items.append((score_weight, 0, 1))
                if score_strengths is not None:
                    score_strengths.append(score_strength)
            continue
        members_key = (row['starts_on'], row['ends_on'], cat_ids)
        members = members_cache.get(members_key)
        if members is None:
            members = [m for m in dept_memberships
                       if membership_overlaps(m, row['starts_on'], row['ends_on'])
                       and (not cat_ids or m['category_id'] in cat_ids)]
            members_cache[members_key] = members
        terms, intervals, priority_terms, session_ids = [], [], [], set()
        context_terms = []
        weekends = defaultdict(list)
        context_hours = []
        # A restricted repair or round comparison cannot establish capacity for the full run.
        check_shortfall = (structural_shortfalls is not None and data.get('_minimum_repair_people') is None
                           and '_round_breaches' not in data and row['comparison'] == 'minimum'
                           and row['severity'] == 'mandatory'
                           and row['amount'] > 0
                           and window_overlaps_selected)
        potential_by_session = {}
        potential_hours = Fraction(0)
        potential_weekends = 0
        target = quota_window_amount(policy, row['amount'])
        needs_staff = staffing_demand is not None and row['comparison'] in {'minimum', 'target'} and target > 0
        metric = row['metric']
        fast_duty_metric = metric in {'duties', 'lead_turns'} and not is_live_zero
        all_unit_weights = True
        for shift, participant, s_start, s_end, x in (*by_person.get(pid, ()), *closed_by_person.get(pid, ())):
            check()
            sid = shift['id']
            shift_info = shift_cache.get(sid)
            if shift_info is None:
                if types[shift['assignment_type_id']]['department_id'] != department_id:
                    shift_info = False
                elif type_ids is not None and shift['assignment_type_id'] not in type_ids:
                    shift_info = False
                elif scope_service and scope_service not in shift['service_ids']:
                    shift_info = False
                elif scope_location and scope_location not in ancestor_ids(data, shift['location_id']):
                    shift_info = False
                elif clip_window:
                    shift_ws = shift.get('workspace_id', workspace_id)
                    if (rule['comparison'] == 'minimum' or explicit) and shift_ws != workspace_id:
                        if shift_ws != context_draft_id and shift_ws not in pub_workspace_ids:
                            shift_info = False
                        elif ext_a >= ext_b:
                            shift_info = False
                        else:
                            shift_info = (ext_a, ext_b)
                    elif own_a >= own_b:
                        shift_info = False
                    else:
                        shift_info = (own_a, own_b)
                else:
                    shift_info = (a, b)
                shift_cache[sid] = shift_info
            if shift_info is False:
                continue
            if rule['metric'] == 'lead_turns':
                # Leading is its own choice: count this form of the duty only when the person also leads it.
                lead = (leads or {}).get((sid, pid), int(bool(participant.get('team_lead'))))
                if isinstance(lead, int):
                    x = x if lead else 0
                elif lead is not x:
                    both = model.new_bool_var('lead_turn')
                    model.add_min_equality(both, [x, lead])
                    x = both
                participant = {**participant, 'team_lead': True}
            if fast_duty_metric and not participant.get('segments'):
                if (part_filter is not None and participant.get('participation', 'staff') not in part_filter
                        or ot_mode == 'exclude' and participant.get('overtime', False)
                        or ot_mode == 'only' and not participant.get('overtime', False)
                        or rule['metric'] == 'lead_turns' and not participant.get('team_lead')):
                    continue
                eff_a, eff_b = shift_info
                start_t = s_start if participant['start'] == shift['start'] else aware(participant['start'])
                end_t = s_end if participant['end'] == shift['end'] else aware(participant['end'])
                if not overlaps(eff_a, eff_b, start_t, end_t):
                    continue
                if is_person_free:
                    sm_key = (policy_id_key, sid, start_t, end_t)
                    sm_ok = shift_match_cache.get(sm_key)
                    if sm_ok is None:
                        sm_ok = shift_match_cache[sm_key] = scope_matches_throughout(
                            data, scope, None, shift, start_t, end_t, rotation_at=start_t)
                    if not sm_ok:
                        continue
                elif not scope_matches_throughout(data, scope, pid, shift, start_t, end_t, rotation_at=start_t):
                    continue
                if start_t >= end_t:
                    issues.append({'code': 'QUOTA_PRESENCE_INVALID', 'rule_id': reported_rule_id(policy), 'person_id': pid})
                    continue
                session_ids.add(sid)
                if eff_a <= start_t < eff_b:
                    terms.append((1, x))
                    if check_shortfall and (x > 0 if isinstance(x, int) else x.domain.max() > 0):
                        prev_pot = potential_by_session.get(sid, 0)
                        if 1 > prev_pot:
                            potential_by_session[sid] = 1
                    if needs_staff and not isinstance(x, int) and x.domain.max() > x.domain.min():
                        staffing_demand.add(sid)
                    if sid not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1:
                        context_terms.append(1)
                    if target_group:
                        priority_terms.append((1, x, [((sid, pid), x)]))
                continue
            try:
                contribution = quota_contribution(data, policy, pid, shift, participant, members, a, b)
            except ValueError:
                issues.append({'code': 'QUOTA_PRESENCE_INVALID', 'rule_id': reported_rule_id(policy), 'person_id': pid})
                continue
            if contribution is None:
                continue
            definition = shift['type_snapshot']['definition']
            can_add_credit = needs_staff and not isinstance(x, int) and x.domain.max() > x.domain.min()
            if metric != 'weekends' or contribution['weekends']:
                session_ids.add(sid)
            if metric == 'weekends':
                for weekend in contribution['weekends']:
                    weekends[weekend].append(((sid, pid), x))
                if can_add_credit and contribution['weekends']:
                    staffing_demand.add(sid)
                continue
            if metric in {'reserved_hours', 'scheduled_hours'}:
                intervals.extend((lo, hi, x, (sid, pid)) for lo, hi in contribution['intervals'])
                if can_add_credit and contribution['intervals']:
                    staffing_demand.add(sid)
                if sid not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1:
                    context_hours.extend((lo, hi) for lo, hi in contribution['intervals'])
                continue
            if metric in {'duties', 'lead_turns'}:
                weight = int(contribution['duty'])
            elif metric == 'session_units':
                all_unit_weights = False
                weight = Fraction(str(definition.get('session_units', 1))) * int(contribution['duty'])
                if definition.get('session_unit_basis', 'fixed') == 'proportional':
                    presence = sum((hi - lo) // timedelta(microseconds=1) for lo, hi in contribution['presence'])
                    span = (aware(shift['end']) - aware(shift['start'])) // timedelta(microseconds=1)
                    weight = Fraction(str(definition.get('session_units', 1))) * Fraction(presence, span)
            else:
                all_unit_weights = False
                presence = sum((hi - lo) // timedelta(microseconds=1) for lo, hi in contribution['presence'])
                weight = Fraction(presence, 3_600_000_000) * Fraction(str(definition[metric + '_per_hour']))
            if weight:
                terms.append((weight, x))
                if check_shortfall and (x > 0 if isinstance(x, int) else x.domain.max() > 0):
                    potential_by_session[sid] = max(potential_by_session.get(sid, 0), weight)
                if can_add_credit:
                    staffing_demand.add(sid)
                if sid not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1:
                    context_terms.append(weight)
                if target_group:
                    priority_terms.append((weight, x, [((sid, pid), x)]))
        for covered in weekends.values():
            worked = model.new_bool_var('quota_weekend_worked')
            model.add_max_equality(worked, [x for _, x in covered])
            terms.append((1, worked))
            if check_shortfall and any(x > 0 if isinstance(x, int) else x.domain.max() > 0 for _, x in covered):
                potential_weekends += 1
            if any(sid not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1
                   for (sid, _), x in covered):
                context_terms.append(1)
            if target_group:
                priority_terms.append((1, worked, covered))
        # Hours are a union, including overlapping protected historical duties.
        if intervals:
            all_unit_weights = False
            add_at, rem_at = defaultdict(list), defaultdict(list)
            boundary_set = set()
            for idx, (c, d, x, key) in enumerate(intervals):
                if c < d:
                    add_at[c].append((idx, x, key))
                    rem_at[d].append(idx)
                    boundary_set.add(c)
                    boundary_set.add(d)
            boundaries = sorted(boundary_set)
            active = {}
            for lo, hi in zip(boundaries, boundaries[1:]):
                for idx in rem_at.get(lo, ()):
                    active.pop(idx, None)
                for idx, x, key in add_at.get(lo, ()):
                    active[idx] = (x, key)
                if active:
                    covering = list(active.values())
                    if len(covering) == 1:
                        x0 = covering[0][0]
                        if isinstance(x0, int):
                            present = x0
                        elif x0.domain.min() == x0.domain.max():
                            present = x0.domain.min()
                        else:
                            present = x0
                    elif any((x == 1 if isinstance(x, int) else x.domain.min() == x.domain.max() == 1)
                             for x, _ in covering):
                        present = 1
                    else:
                        present = model.new_bool_var('quota_time_present')
                        model.add_max_equality(present, [x for x, _ in covering])
                    weight = Fraction((hi - lo) // timedelta(microseconds=1), 3_600_000_000)
                    terms.append((weight, present))
                    if check_shortfall and any(x > 0 if isinstance(x, int) else x.domain.max() > 0 for x, _ in covering):
                        potential_hours += weight
                    if any(key[0] not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1
                           for x, key in covering):
                        context_hours.append((lo, hi))
                    if target_group:
                        priority_terms.append((weight, present, [(key, x) for x, key in covering]))
        if all_unit_weights and target.denominator == 1:
            scale = 1
            maximum = len(terms)
            target_scaled = int(target)
        else:
            scale = math.lcm(target.denominator, *(weight.denominator for weight, _ in terms if isinstance(weight, Fraction)))
            maximum = sum(int(weight * scale) for weight, _ in terms)
            target_scaled = int(target * scale)
        # Explicit numerical bounds, never silently round unsupported precision.
        if scale > 1_000_000_000 or max(maximum, target_scaled) > 2**60:
            issues.append({'code': 'QUOTA_PRECISION_UNSUPPORTED', 'rule_id': reported_rule_id(policy),
                'field': 'definition.rule.amount', 'message': 'Use simpler quota units or credit precision.'})
            continue
        if all_unit_weights and scale == 1:
            actual = _weighted_sum(terms)
            context_actual = len(context_terms)
        else:
            actual = _weighted_sum((int(weight * scale), x) for weight, x in terms)
            context_actual = sum(int(weight * scale) for weight in context_terms)
        if context_hours:
            context_actual += sum(
                ((hi - lo) // timedelta(microseconds=1)) * scale // 3_600_000_000
                for lo, hi in context_hours)
        if row['comparison'] == 'target' and score_items is None:
            targets[quota_target_key(row)].append((row, policy, actual, scale, maximum, target_scaled))
        if all_unit_weights and scale == 1:
            lower = upper = target_scaled
        else:
            tolerance = Fraction(1, 1_000_000_000)
            lower, upper = math.ceil((target - tolerance) * scale), math.floor((target + tolerance) * scale)
        if check_shortfall and not issues:
            potential = sum(potential_by_session.values(), potential_hours + potential_weekends)
            dates = []
            if row['metric'] in {'duties', 'lead_turns'}:
                if capacity is None:
                    capacity = DutyCapacity(data, candidates=candidates)
                potential, blocked = capacity.bound(pid, rule, potential_by_session)
                if potential * scale < lower:
                    dates = capacity.evidence(policy, pid, a, b, potential_by_session, blocked)
            if potential * scale < lower:
                name = 'Workload minimum' if policy.get('_fact_source') else policy['name']
                proofs.append({'code': 'QUOTA_STRUCTURAL_SHORTFALL', 'rule_id': reported_rule_id(policy), 'person_id': pid,
                    'source_kind': 'fact' if policy.get('_fact_source') else 'policy',
                    'policy_revision': policy.get('revision'),
                    'line_id': row.get('line_id'), 'starts_on': row['starts_on'], 'ends_on': row['ends_on'],
                    # A Count each view shares the source and counting scope with its siblings.
                    'quota_bound': row['quota_bound'],
                    **{k: row[k] for k in ('line', 'slot', 'count_bucket') if row.get(k) is not None},
                    **({'blocked_dates': dates} if dates else {}),
                    'message': f"{name} needs {float(target):g}; known assignments can supply at most {float(potential):g}.",
                    'required': float(target), 'available_upper_bound': float(potential),
                    'proven': True, 'proof_kind': 'necessary_condition'})
        if target_group and row['comparison'] in {'minimum', 'target'}:
            target_group([(int(weight * scale), x, sources) for weight, x, sources in priority_terms], lower,
                         stage='mandatory_quota' if row['severity'] == 'mandatory' and row['comparison'] == 'minimum' else 'desired')
        diagnostic_minimum = row['severity'] == 'mandatory' and row['comparison'] == 'minimum' and diagnostic_domains is not None
        hard = row['severity'] == 'mandatory' and row['comparison'] != 'target' and not (
            (diagnostic_proposal or diagnostic_minimum) and row['comparison'] == 'minimum')
        if hard:
            # Existing fixed context may already exceed a maximum.  Preserve
            # that fact for reporting, while keeping the maximum binding for
            # any new contribution from the editable sessions.
            bound = max(upper, context_actual) if row['comparison'] == 'maximum' else upper
            constraint = model.add(actual >= lower if row['comparison'] == 'minimum' else actual <= bound).with_name(
                policy_name(policy, data=data, row=row, person_ids=[pid], session_ids=session_ids))
            # An unrelated kept conflict must not turn an impossible selected-window minimum into a proposal.
            if strict_minima is not None and row['comparison'] == 'minimum' and window_overlaps_selected:
                strict_minima.add(constraint.index)
        elif not scored:
            deviation_bound = max(0, lower) if diagnostic_minimum else max(maximum, target_scaled) + 1
            deviation = model.new_int_var(0, deviation_bound, 'quota_preference')
            if diagnostic_minimum:
                diagnostic_domains[deviation.index] = deviation_bound
            if row['comparison'] in {'minimum', 'target'}:
                constraint = model.add(actual + deviation >= lower).with_name(
                    policy_name(policy, data=data, row=row, person_ids=[pid], session_ids=session_ids))
                if diagnostic_minimum and strict_minima is not None and window_overlaps_selected:
                    strict_minima.add(constraint.index)
            if row['comparison'] in {'maximum', 'target'}:
                model.add(actual - deviation <= upper)
            units = {'unit': scale} if diagnostic_minimum else {}
            penalise(deviation, policy, max(target_scaled, scale), deviation_bound, **units)
        if scored:
            # Cancel exact units before fixed-point scoring, keeping the original hard quota bounds untouched.
            denominator = max(target_scaled, scale)
            divisor = (1 if all_unit_weights and scale == 1 else
                       math.gcd(denominator, target_scaled, *(int(weight * scale) for weight, _ in terms)))
            quantity = (actual if all_unit_weights and scale == 1 else
                        _weighted_sum((int(weight * scale) // divisor, x) for weight, x in terms))
            desired, bound = target_scaled // divisor, max(maximum, target_scaled) // divisor
            deviation = model.new_int_var(0, bound, 'quota_score_deviation')
            differences = quota_loss_terms(row['comparison'], quantity - desired)
            if len(differences) == 2:
                model.add_abs_equality(deviation, differences[1])
            else:
                model.add_max_equality(deviation, [0, *differences])
            denominator //= divisor
            clipped = scoring.minimum([deviation, denominator], denominator)
            loss = scoring.ratio(clipped, denominator)
            score_items.append((score_weight, loss, 1))
            if staffing_targets is not None and row['comparison'] in {'minimum', 'target'}:
                staffing_targets.append(score_weight * loss)
            if score_strengths is not None:
                score_strengths.append(score_strength)
    for rows in targets.values():
        if len(rows) < 2:
            continue
        scale = math.lcm(*(row[3] for row in rows))
        from packages.contracts.schemas import StrengthMultipliers
        strengths = data.get('_allocation_strengths') or StrengthMultipliers().model_dump()
        weights = defaultdict(int)
        for row, *_ in rows:
            weights[row['person_id']] += strengths[row.get('strength', 'medium')]
        maximum = sum(bound * (scale // unit) * weights[row['person_id']]
                      for row, _, _, unit, bound, _ in rows)
        # Share preferences have the same 1/1000 resolution as other soft rules. Usually the exact quota integers
        # can be used directly. Extreme, individually supported denominators use bounded measurement ticks for this
        # added preference only; the original quota bounds and deviations above remain exact.
        exact = maximum <= 2**50
        if not exact:
            precision = min(1000, max(1, min(2**60 // max(1, row[4]) for row in rows)))
            span = sum(Fraction(bound, unit) * weights[row['person_id']]
                       for row, _, _, unit, bound, _ in rows)
            divisor = max(1, math.ceil(span * precision / 2**50))
        people = {}
        for row, policy, actual, unit, bound, target in rows:
            person = people.setdefault(row['person_id'], {'actual': 0, 'target': 0, 'bound': 0, 'weight': 0, 'policy': policy})
            # Each probability normalizes its own total, so target amounts stay exact even if actual quantities
            # require bounded measurement ticks. Tiny supported targets must never disappear from the audience.
            person['target'] += Fraction(target, unit)
            if exact:
                actual, bound = actual * (scale // unit), bound * (scale // unit)
            else:
                ratio = Fraction(precision, unit * divisor)
                bound = bound * ratio.numerator // ratio.denominator
                rounded = model.new_int_var(0, bound, 'quota_share_quantity') if bound else 0
                if bound:
                    model.add_division_equality(rounded, actual * ratio.numerator, ratio.denominator)
                actual = rounded
            person['actual'] += actual
            person['bound'] += bound
            person['weight'] += strengths[row.get('strength', 'medium')]
        expected = sum(person['target'] * person['weight'] for person in people.values())
        maximum = sum(person['bound'] * person['weight'] for person in people.values())
        if not expected:
            continue
        total = sum(person['actual'] * person['weight'] for person in people.values())
        nonzero_total = model.new_int_var(1, max(1, maximum), 'quota_share_total')
        model.add_max_equality(nonzero_total, [1, total])
        for person in people.values():
            amount, value = person['target'], person['actual']
            # Put strength inside the probability before rounding:150 people with critical lines still have
            # meaningful shares. The two divisions introduce less than .002 error per weighted probability.
            actual_share = model.new_int_var(0, 1000, 'quota_actual_share')
            model.add_division_equality(actual_share, 1000 * person['weight'] * value, nonzero_total)
            share = model.new_int_var(0, 1000, 'quota_share')
            model.add_abs_equality(share, actual_share - 1000 * person['weight'] * amount // expected)
            penalise(share, {**person['policy'], '_fairness_weight': 1}, 1000, 1000)
    # A later malformed contribution or unsupported precision invalidates the preparation.
    if not issues and structural_shortfalls is not None:
        structural_shortfalls.extend(proofs)
    return issues

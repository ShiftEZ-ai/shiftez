"""Translate canonical quota rows and assignment contributions to integer bounds."""
import math
from collections import defaultdict
from datetime import timedelta
from fractions import Fraction

from .assignment_override import limit_excuse
from .quota_capacity import DutyCapacity
from .conditions import both_readings, numbers_beside, reported_rule_id
from .quotas import (QUOTA_DEVIATION_CODES, evaluate_quotas, membership_overlaps, period_bounds, quota_contribution, adds_to_count,
                     quota_loss_terms, quota_window_amount, adjusted_amount, adjustment_selector, adjusts_quota,
                     required_quota_amount)
from .fairness import quota_target_key
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, inactive
from .time import aware, overlaps
from .validation import ancestor_ids, category_scope_ids, exception_for
from .solver_provenance import policy_name
from .generation_scope import selected_session_ids

# Measured deviations, including an approved exception, never leave the quota report unresolved.
QUOTA_REPORT_DEVIATIONS = frozenset({*QUOTA_DEVIATION_CODES.values(), 'RULE_EXCEPTION'})


def blocking_unresolved(findings, selected_intervals):
    """Return the unresolved quota findings that stop the search; an empty list lets it continue.

    Any blocker other than QUOTA_PRORATION_UNRESOLVED (e.g., QUOTA_SCOPE_LIMIT early abort,
    QUOTA_CONTEXT_MISSING, QUOTA_TIME_AMBIGUOUS) invalidates the whole report and always blocks.
    An unresolved proration blocks only when it can overlap the selected sessions, whatever the rule.
    """
    unresolved = [f for f in findings if f['code'] not in QUOTA_REPORT_DEVIATIONS]
    if not selected_intervals or any(f['code'] != 'QUOTA_PRORATION_UNRESOLVED' for f in unresolved):
        return unresolved
    return [f for f in unresolved if not f.get('start') or not f.get('end')
            or any(overlaps(aware(f['start']), aware(f['end']), lo, hi) for lo, hi in selected_intervals)]


def _loss_against(model, scoring, wanted, comparison, terms, scale, maximum, holds):
    """The share of `wanted` a person misses, exactly as the report scores the row (`holds`: only while this limit does)."""
    # Cancel exact units before fixed-point scoring, keeping the original hard quota bounds untouched.
    denominator = max(int(wanted * scale), scale)
    divisor = math.gcd(denominator, int(wanted * scale), *(int(weight * scale) for weight, _ in terms))
    quantity = sum((int(weight * scale) // divisor) * x for weight, x in terms)
    desired, bound = int(wanted * scale) // divisor, max(maximum, int(wanted * scale)) // divisor
    deviation = model.new_int_var(0, bound, 'quota_score_deviation')
    if holds is not None:
        counted = model.new_int_var(0, bound, 'quota_counted')
        model.add(counted == quantity).only_enforce_if(holds)
        model.add(counted == 0).only_enforce_if(holds.Not())
        quantity = counted
    differences = quota_loss_terms(comparison, quantity - desired)
    if len(differences) == 2:
        model.add_abs_equality(deviation, differences[1])
    else:
        model.add_max_equality(deviation, [0, *differences])
    denominator //= divisor
    return scoring.ratio(scoring.minimum([deviation, denominator], denominator), denominator)


def add_quotas(model, data, by_person, penalise, *, diagnostic_proposal=False, leads=None, score_items=None, score_strengths=None, target_group=None,
               strict_minima=None, diagnostic_domains=None, staffing_targets=None, staffing_demand=None,
               structural_shortfalls=None, candidates=None):
    from .cp_sat import kept, kept_last, last_worked
    from .cp_sat_score import SCORE_SCALE, ScoreModel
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
    if not report['complete']:
        in_scope_unresolved = blocking_unresolved(findings, selected_intervals)
        if in_scope_unresolved:
            if staffing_demand is not None:
                staffing_demand.update(data.get('_generation_editable', selected_session_ids(data)))
            return in_scope_unresolved
    issues, targets = [], defaultdict(list)
    capacity, proofs = None, []
    if score_items is not None:
        from packages.contracts.schemas import StrengthMultipliers
        scoring = ScoreModel(model)
        strengths = data.get('_allocation_strengths') or StrengthMultipliers().model_dump()
    check = data.get('_check_budget', lambda: None)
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
    readings, limits, answers, beside_loss = {}, [], {}, None
    for row in report['rows']:
        if row.get('amount') is not None and (policy := row.pop('_evaluation_policy', None)) is not None:
            # One for everybody a limit takes: what is worked out for it is kept by it.
            read = readings.get(id(policy)) or readings.setdefault(id(policy), list(both_readings([policy])))
            limits.extend((row, policy) for policy in read)
    for row, policy in limits:
        check()
        if row.get('status') == 'unresolved':
            continue
        rule, scope = policy['definition']['rule'], policy['definition']['scope']
        pid = row['person_id']
        scored = score_items is not None and (row['severity'] == 'advisory' or row['comparison'] == 'target')
        if '_beside' in policy and not numbers_beside(data, policy, pid):
            continue  # no other number can hold for this person: the limit for all of the work says it already
        if scored:
            score_strength = row.get('strength', policy['definition'].get('strength', 'medium'))
            score_weight = strengths[score_strength]
        a, b = period_bounds(policy, data['organisation']['timezone'])
        if exception_for(data, policy, pid, a, b):
            if scored and '_beside' not in policy:
                score_items.append((score_weight, 0, 1))
                if score_strengths is not None:
                    score_strengths.append(score_strength)
            continue
        members = [m for m in data['memberships'] if m['department_id'] == data['workspace']['department_id']
            and membership_overlaps(m, row['starts_on'], row['ends_on'])
            and (not category_scope_ids(scope) or m['category_id'] in category_scope_ids(scope))]
        terms, intervals, priority_terms, session_ids = [], [], [], set()
        turns = '_others' in policy or '_beside' in policy
        # What a duty adds is the same for both limits of `both_readings`: the second takes the answers of the first.
        if answers.get('row') is not row:
            answers = {'row': row}
        context_terms = []
        weekends, kept_weekends = defaultdict(list), []
        tail, occupied = row['_tail'], []
        tail_hours = tail.get('intervals', ())
        context_hours, kept_terms = [], []  # `kept_terms`: of all work that stays, also in a session the run may fill
        # A restricted repair or round comparison cannot establish capacity for the full run.
        required = required_quota_amount(row)
        check_shortfall = (structural_shortfalls is not None and data.get('_minimum_repair_people') is None
                           and '_round_breaches' not in data and row['comparison'] == 'minimum'
                           and row['severity'] == 'mandatory'
                           and required > 0 and not rule.get('adjust_mode')  # another duty could lower it: no proof
                           and any(overlaps(a, b, lo, hi) for lo, hi in selected_intervals))
        # Its own duties and those of the others, where this maximum and another replace or follow each other, and when they
        # end. `decides`: those of its own by which it holds: not the ones a looser number for a clinic would speak for alone.
        own, elsewhere, decides = [] if '_counted_scope' in policy else None, [], []
        potential_by_session = {}
        potential_hours = Fraction(0)
        potential_weekends = 0
        target = quota_window_amount(policy, required)
        full = changed_full = quota_window_amount(policy, row['amount']) if tail else target
        # `adjusted`: 1 once the person has a duty that changes this number, then `changed` holds (None: no number).
        adjusted, changed = 0, target
        selector = adjustment_selector(data, rule) if 'override_amount' not in row.get('target_calculation', {}) else None
        if selector is not None:
            matching = [x for shift, participant, _, _, x in (*by_person.get(pid, ()), *closed_by_person.get(pid, ()))
                        if data['types'][shift['assignment_type_id']]['department_id'] == data['workspace']['department_id']
                        and adjusts_quota(selector, shift, participant, a, b)]
            if matching:
                amount = adjusted_amount(rule, row['amount'])
                changed_full = Fraction(str(amount or 0))
                changed = None if amount is None else Fraction(str(
                    required_quota_amount(row, adjusted=amount, data=data, policy=policy)))
                if any(x == 1 if isinstance(x, int) else x.domain.min() == 1 for x in matching):
                    if changed is None:  # fixed work already takes the number away
                        if scored:
                            score_items.append((score_weight, 0, 1))
                            if score_strengths is not None:
                                score_strengths.append(score_strength)
                        continue
                    target, full = changed, changed_full
                else:
                    adjusted = ScoreModel(model).any(matching)
        excused = (limit_excuse(data, policy, QUOTA_DEVIATION_CODES['above_maximum'], data.get('_kept_overlap_pairs', ()))
                   if row['comparison'] == 'maximum' else None)
        needs_staff = staffing_demand is not None and row['comparison'] in {'minimum', 'target'} and max(target, changed or 0) > 0
        for n, (shift, participant, _, _, x) in enumerate((*by_person.get(pid, ()), *closed_by_person.get(pid, ()))):
            check()
            if data['types'][shift['assignment_type_id']]['department_id'] != data['workspace']['department_id']:
                continue
            if excused is not None and excused(shift['id'], participant, kept=(
                    hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1
                    or bool(participant.get('_stays_as_booked')))):
                continue  # As in the check: a booking kept as booked with a reason is left out of this maximum.
            if rule['metric'] == 'lead_turns':
                # Leading is its own choice: count this form of the duty only when the person also leads it.
                lead = (leads or {}).get((shift['id'], pid), int(bool(participant.get('team_lead'))))
                if isinstance(lead, int):
                    x = x if lead else 0
                elif lead is not x:
                    both = model.new_bool_var('lead_turn')
                    model.add_min_equality(both, [x, lead])
                    x = both
                participant = {**participant, 'team_lead': True}
            try:
                contribution = answers[n] if n in answers else quota_contribution(data, policy, pid, shift, participant, members, a, b)
            except ValueError:
                issues.append({'code': 'QUOTA_PRESENCE_INVALID', 'rule_id': reported_rule_id(policy), 'person_id': pid})
                continue
            if '_beside' in policy:
                answers[n] = contribution
            if contribution is None:
                continue
            definition, metric = shift['type_snapshot']['definition'], row['metric']
            if own is not None:
                mine = contribution['decides']()
                if not turns:
                    (own if mine else elsewhere).append((x, None))
                elif adds_to_count(metric, contribution):  # a night can be work of both, each until its own end
                    for rows, end in zip((own, elsewhere), contribution['last'], strict=True):
                        if end:
                            rows.append((x, end))
                if mine and (not turns or adds_to_count(metric, contribution)):
                    decides.append(x)
                if '_beside' in policy:
                    if not contribution['alone']:
                        continue  # it does not count this, though it can be the last work of all
                    contribution = {**contribution, **contribution['alone']}
            can_add_credit = needs_staff and not isinstance(x, int) and x.domain.max() > x.domain.min()
            if metric != 'weekends' or contribution['weekends']:
                session_ids.add(shift['id'])
            if metric == 'weekends':
                for weekend in contribution['weekends']:
                    weekends[weekend].append(((shift['id'], pid), x))
                if can_add_credit and contribution['weekends']:
                    staffing_demand.add(shift['id'])
                continue
            if metric in {'reserved_hours', 'scheduled_hours'}:
                intervals.extend((lo, hi, x, (shift['id'], pid)) for lo, hi in contribution['intervals'])
                if can_add_credit and contribution['intervals']:
                    staffing_demand.add(shift['id'])
                continue
            if metric in {'duties', 'lead_turns'}:
                weight = Fraction(int(contribution['duty']))
            elif metric == 'session_units':
                weight = contribution['exact_units']
            else:
                presence = sum((hi - lo) // timedelta(microseconds=1) for lo, hi in contribution['presence'])
                weight = Fraction(presence, 3_600_000_000) * Fraction(str(definition[metric + '_per_hour']))
            if weight:
                terms.append((weight, x))
                if kept([x]):
                    kept_terms.append(weight)
                if check_shortfall and (x > 0 if isinstance(x, int) else x.domain.max() > 0):
                    potential_by_session[shift['id']] = max(potential_by_session.get(shift['id'], 0), weight)
                if can_add_credit:
                    staffing_demand.add(shift['id'])
                if shift['id'] not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1:
                    context_terms.append(weight)
                if target_group:
                    priority_terms.append((weight, x, [((shift['id'], pid), x)]))
        if '_beside' in policy and own and len(own) >= len(decides) and not any(end > min(end for _, end in own) for _, end in elsewhere):
            continue  # its last work is always the last one: the limit for all of the work says it already
        for weekend, covered in weekends.items():
            worked = model.new_bool_var('quota_weekend_worked')
            model.add_max_equality(worked, [x for _, x in covered])
            terms.append((Fraction(1), worked))
            if weekend in tail.get('weekends', ()):
                occupied.append(terms[-1])
            if check_shortfall and any(x > 0 if isinstance(x, int) else x.domain.max() > 0 for _, x in covered):
                potential_weekends += 1
            if any(sid not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1
                   for (sid, _), x in covered):
                context_terms.append(Fraction(1))
            if any(hasattr(x, 'domain') and x.domain.min() == 1
                   for (sid, _), x in covered):
                kept_weekends.append(covered)
                kept_terms.append(Fraction(1))
            if target_group:
                priority_terms.append((Fraction(1), worked, covered))
        # Hours are a union, including overlapping protected historical duties.
        boundaries = sorted({t for lo, hi, _, _ in intervals for t in (lo, hi)}
                            | {t for span in tail_hours for t in span})
        for lo, hi in zip(boundaries, boundaries[1:]):
            covering = [(x, key) for c, d, x, key in intervals if c <= lo and hi <= d]
            if covering:
                present = model.new_bool_var('quota_time_present')
                model.add_max_equality(present, [x for x, _ in covering])
                weight = Fraction((hi - lo) // timedelta(microseconds=1), 3_600_000_000)
                terms.append((weight, present))
                if any(a <= lo and hi <= b for a, b in tail_hours):
                    occupied.append(terms[-1])
                if kept([x for x, _ in covering]):
                    kept_terms.append(weight)
                if check_shortfall and any(x > 0 if isinstance(x, int) else x.domain.max() > 0 for x, _ in covering):
                    potential_hours += weight
                if any(key[0] not in editable and hasattr(x, 'domain') and x.domain.min() == x.domain.max() == 1
                       for x, key in covering):
                    context_hours.append((lo, hi))
                if target_group:
                    priority_terms.append((weight, present, [(key, x) for x, key in covering]))
        if own is not None and not decides:
            if scored and '_beside' not in policy:
                score_items.append((score_weight, 0, 1))
                if score_strengths is not None:
                    score_strengths.append(score_strength)
            continue
        if decides and not elsewhere and len(decides) == len(own):
            own = None  # nothing here is another maximum's: it holds whatever is worked
        holds = None
        # Kept work that is over this number as it stands is no reason to refuse the rest.
        stands = own is not None and kept(decides) and ('_others' not in policy or kept_last(own, elsewhere))
        if own is not None:
            holds = model.new_bool_var('quota_has_own_duty')
            last = last_worked(model, own, elsewhere) if turns else []
            if '_others' not in policy:
                model.add_max_equality(holds, decides)
            elif len(decides) == len(own):
                model.add_max_equality(holds, last or [0])
            else:
                its_last, some = model.new_bool_var('quota_last_duty'), model.new_bool_var('quota_deciding_duty')
                model.add_max_equality(its_last, last or [0])
                model.add_max_equality(some, decides)
                model.add_min_equality(holds, [its_last, some])
            if '_beside' in policy and row['severity'] != 'mandatory' and last:
                # An advice over in all of the work is not over a second time in its own.
                alone, whole = model.new_bool_var('own_work_only'), model.new_bool_var('all_work')
                model.add_max_equality(whole, last)
                model.add_min_equality(alone, [holds, whole.Not()])
                holds = alone
        scale = math.lcm(target.denominator, (changed or Fraction(0)).denominator, *(weight.denominator for weight, _ in terms))
        if occupied:
            capacity_left = Fraction(str(row['proration']['window']['remaining_tail_capacity']))
            scale = math.lcm(scale, full.denominator, changed_full.denominator, capacity_left.denominator)
        maximum = sum(int(weight * scale) for weight, _ in terms)
        # Explicit numerical bounds, never silently round unsupported precision.
        if scale > 1_000_000_000 or max(maximum, int(target * scale), int((changed or 0) * scale)) > 2**60:
            issues.append({'code': 'QUOTA_PRECISION_UNSUPPORTED', 'rule_id': reported_rule_id(policy),
                'field': 'definition.rule.amount', 'message': 'Use simpler quota units or credit precision.'})
            continue
        actual = sum(int(weight * scale) * x for weight, x in terms)
        context_actual = sum(int(weight * scale) for weight in context_terms)
        if context_hours:
            context_actual += sum(
                ((hi - lo) // timedelta(microseconds=1)) * scale // 3_600_000_000
                for lo, hi in context_hours)
        if row['comparison'] == 'target' and score_items is None and isinstance(adjusted, int):
            targets[quota_target_key(row)].append((row, policy, actual, scale, maximum, int(target * scale)))
        tolerance = Fraction(1, 1_000_000_000)
        lower, upper = math.ceil((target - tolerance) * scale), math.floor((target + tolerance) * scale)
        # How far each bound moves when a duty changes the number; a number that no longer applies binds nothing.
        lower_step = upper_step = 0
        if not isinstance(adjusted, int):
            lower_step = (math.ceil((changed - tolerance) * scale) if changed is not None else 0) - lower
            upper_step = (math.floor((changed + tolerance) * scale) if changed is not None else max(maximum, upper)) - upper
        needed = lower + lower_step * adjusted
        high_lower = max(lower, lower + lower_step)
        if occupied:
            # A choice that consumes tail capacity still counts for pacing. Enforce both lower bounds.
            used = sum(int(weight * scale) * x for weight, x in occupied)
            headroom = int((full - capacity_left) * scale) + int((changed_full - full) * scale) * adjusted + used
            high_lower = int(max(full, changed_full) * scale)
            needed = ScoreModel(model).maximum([needed, headroom], high_lower)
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
            quantities = [(int(weight * scale), x, sources) for weight, x, sources in priority_terms]
            stage = 'mandatory_quota' if row['severity'] == 'mandatory' and row['comparison'] == 'minimum' else 'desired'
            target_group(quantities, lower, 1 - adjusted, stage=stage)
            if not isinstance(adjusted, int):
                target_group(quantities, lower + lower_step, adjusted, stage=stage)
        diagnostic_minimum = row['severity'] == 'mandatory' and row['comparison'] == 'minimum' and diagnostic_domains is not None
        hard = row['severity'] == 'mandatory' and row['comparison'] != 'target' and not (
            (diagnostic_proposal or diagnostic_minimum) and row['comparison'] == 'minimum')
        if hard:
            # Existing fixed context may already exceed a maximum.  Preserve
            # that fact for reporting, while keeping the maximum binding for
            # any new contribution from the editable sessions, also where only
            # a new duty makes this limit hold.
            bound = max(upper, context_actual) if row['comparison'] == 'maximum' and (own is None or stands) else upper
            if stands:  # `keep_no_worse` cannot tell that this number holds as long as no later work is another's
                bound = max(bound, sum(int(weight * scale) for weight in kept_terms))
            name = policy_name(policy, data=data, row=row, person_ids=[pid], session_ids=session_ids)
            if row['comparison'] == 'minimum':
                constraint = model.add(actual >= needed).with_name(name)
            else:
                # Work that stays has room under the number it met, also where a new duty raises it by less than that work
                # is over. A new duty that lowers the number gets none.
                moved = upper + upper_step if upper_step < 0 else max(bound, upper + upper_step)
                constraint = model.add(actual <= bound + (moved - bound) * adjusted).with_name(name)
            if holds is not None:
                constraint.only_enforce_if(holds)
            if row['comparison'] == 'maximum' and (own is None or stands) and len(kept_weekends) * scale > upper:
                # Kept work alone is over this limit, which stays as it is (cp_sat.keep_no_worse). A second duty on a
                # weekend worked already adds no weekend, so no bound stops it, but it would join that breach.
                for covered in kept_weekends:
                    for x in {id(x): x for _, x in covered
                              if hasattr(x, 'domain') and x.domain.min() < x.domain.max()}.values():
                        model.add(x <= (adjusted if len(kept_weekends) * scale <= upper + upper_step else 0)).with_name(name)
            # An unrelated kept conflict must not turn an impossible selected-window minimum into a proposal.
            if strict_minima is not None and row['comparison'] == 'minimum' and any(
                    overlaps(a, b, lo, hi) for lo, hi in selected_intervals):
                strict_minima.add(constraint.index)
        elif not scored:
            # The larger of the usual number and the one another duty brings: a shortfall can be all of it.
            deviation_bound = high_lower if diagnostic_minimum else max(maximum, high_lower) + 1
            deviation = model.new_int_var(0, deviation_bound, 'quota_preference')
            if diagnostic_minimum:
                diagnostic_domains[deviation.index] = deviation_bound
            if row['comparison'] in {'minimum', 'target'}:
                constraint = model.add(actual + deviation >= needed).with_name(
                    policy_name(policy, data=data, row=row, person_ids=[pid], session_ids=session_ids))
                if diagnostic_minimum and strict_minima is not None and any(
                        overlaps(a, b, lo, hi) for lo, hi in selected_intervals):
                    strict_minima.add(constraint.index)
            if row['comparison'] in {'maximum', 'target'}:
                limit = model.add(actual - deviation <= upper + upper_step * adjusted)
                if holds is not None:
                    limit.only_enforce_if(holds)
            units = {'unit': scale} if diagnostic_minimum else {}
            penalise(deviation, policy, max(int(target * scale), scale), deviation_bound, **units)
        if scored:
            if occupied:
                counted = actual if holds is None else scoring.minimum([actual, maximum * holds], maximum)
                loss = scoring.ratio(scoring.maximum([0, needed - counted], high_lower),
                                     scoring.maximum([scale, needed], max(scale, high_lower)))
            else:
                loss = _loss_against(model, scoring, target, row['comparison'], terms, scale, maximum, holds)
            if not occupied and not isinstance(adjusted, int):
                after = 0 if changed is None else _loss_against(
                    model, scoring, changed, row['comparison'], terms, scale, maximum, holds)
                loss = scoring.maximum([scoring.minimum([loss, SCORE_SCALE * (1 - adjusted)]),
                                        scoring.minimum([after, SCORE_SCALE * adjusted])])
            # A shared quota emits two internal readings for one report row.
            # Keep the score on the report row so the advisory is counted once.
            if '_beside' in policy:
                beside_loss = (row, loss)
            else:
                if beside_loss is not None and beside_loss[0] is row:
                    loss = loss + beside_loss[1]
                    beside_loss = None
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

"""Catalogue evaluation on indexed people-period records, without copying a department per line."""
from .models import StaffingFunnelResult, dropoff_counts
from .resolver import rule_effective_severity
from ..conditions import (_condition_points, change_points, cover_trigger_ids, safety_scope_inputs,
                          scope_matches_throughout, tag_scope)
from ..staffing_selection import first_tier, selected_tier_and_scope
from ..time import aware, dated_span, local_midnight

STAFFING_KINDS = ('team_lead_requirement', 'minimum_cover', 'handover_overlap')


def resolve_tier_scopes(data, order):
    """Resolve `selection_order` condition trees through the snapshot's canonical tag map."""
    return tuple(tag_scope(data, {'conditions': tier}) for tier in (order or ()))


def match_tier_index(data, scopes, pid, shift, windows):
    """First tier that matches throughout every required interval, or -1."""
    if not windows:
        return -1
    return first_tier(scopes, lambda scope: all(
        scope_matches_throughout(data, scope, pid, shift, lo, hi) for lo, hi in windows))


def partition_priority_tiers(data, order, candidates, *, shift, windows):
    scopes = resolve_tier_scopes(data, order)
    groups = [set() for _ in scopes]
    for pid in candidates:
        index = match_tier_index(data, scopes, pid, shift, windows)
        if index >= 0:
            groups[index].add(pid)
    return groups


def lead_order(data, shift, a, b, available, lead, *, overlap_pairs=None, tiers_only=False):
    """Use the duty's combined continuity to group eligible attendees for every ordered line."""
    from ..leadership import _candidate_groups, _eligible_leads

    ordered = [r for r in (lead or {}).get('_requirements', ()) if r.get('selection_order')]
    if not ordered:
        return set(), []
    pool = _eligible_leads(data, shift, available, a, b, whole=lead['continuity'] == 'whole_duty')
    return pool, [(r, _candidate_groups(data, shift, r, pool, a, b, overlap_pairs=overlap_pairs,
                                        tiers_only=tiers_only)) for r in ordered]


def staffing_credit(data, policy, shift, a, b, choices, *, conditional_credit=None):
    """Qualified contributions on one duty; conditional people need independently qualifying companions.

    The compiler supplies only the Boolean translation of conditional credit; population selection and the
    same-duty, non-circular counting semantics stay here for validation, greedy and CP-SAT.
    """
    from ..validation import scope_people

    rule, scope = policy['definition']['rule'], policy['definition']['scope']
    triggers = cover_trigger_ids(data, rule, shift, choices) if rule.get('companion_count') != 'supervisor' else set()
    scope_data = safety_scope_inputs(data, rule)
    matched = scope_people(data, scope, (pid for pid in choices if pid not in triggers), shift, a, b)
    eligible = {pid: choice for pid, choice in choices.items() if pid in matched}
    if rule.get('selection_order'):
        _, tier_scope = selected_tier_and_scope(data, policy, shift, a, b)
        if tier_scope is None:
            return {}
        eligible = {pid: choice for pid, choice in eligible.items()
                    if scope_matches_throughout(scope_data, tier_scope, pid, shift, a, b)}
    conditions, minimum = rule.get('credit_conditions'), rule.get('credit_minimum_others', 0)
    if not conditions or not minimum:
        return eligible
    conditional = {pid: choice for pid, choice in eligible.items()
                   if scope_matches_throughout(scope_data, {'conditions': conditions}, pid, shift, a, b)}
    independent = {pid: choice for pid, choice in eligible.items() if pid not in conditional}
    if not conditional or len(independent) < minimum:
        return independent
    others = sum(independent.values())
    if conditional_credit is not None:
        return independent | conditional_credit(conditional, others, minimum)
    return eligible if others >= minimum else independent


def needs_duty_witness(scope):
    """Whether a scope can change with a synthetic duty context.

    Ordinary people/rank/programme/tag and clinic/location selectors are
    person-side reach. Capability and dated duty predicates need the existing
    coherent witness check because a person may hold a capability only at one
    clinic or on part of the window.
    """
    if scope.get('capability_ids'):
        return True
    pending = [scope.get('conditions')]
    while pending:
        node = pending.pop()
        if not node:
            continue
        if 'conditions' in node:
            pending.extend(node.get('conditions') or ())
            continue
        if node.get('field') in {'capability_ids', 'date', 'date_set_ids'}:
            return True
    return False


def catalogue_population(data, scope, candidates, a, b, *, department_id=None, witness=None, budget=None,
                         applies=None):
    """Use one coherent duty for dated and clinic-scoped facts, otherwise use the shared person side."""
    from ..conditions import scope_applies, scope_has_duty_witness
    if witness is None:
        from ..rule_map import person_side_scope, scope_and_sources
        witness = any(needs_duty_witness(item) for item in scope_and_sources(data, scope, data.get('policies', ())))
        if not witness:
            scope = person_side_scope(scope)
    if witness:
        return {pid for pid in candidates
                if scope_has_duty_witness(data, scope, pid, a, b, department_id, budget=budget)}
    match = applies or scope_applies
    return {pid for pid in candidates if match(data, scope, pid, None, a, b)}


def funnel_result(initial, category, tiers, service, duty, available, minimum, rule, fingerprint="", *, tagged=None):
    if tagged is None:
        tagged = frozenset().union(*tiers) if tiers else frozenset(category)
    stages = (("matched_reach", frozenset(initial)), ("after_category", frozenset(category)),
              ("after_tag_tiers", tagged), ("after_service_eligibility", frozenset(service)),
              ("after_duty_type", frozenset(duty)), ("after_availability", frozenset(available)))
    return StaffingFunnelResult(
        matched_person_ids=stages[0][1], eligible_person_ids=stages[-1][1], priority_tiers=tiers,
        input_fingerprint=fingerprint, shortfall=max(0, minimum - len(available)),
        mandatory_severity=rule_effective_severity(rule), _stage_sets=stages,
        **{name: len(value) for name, value in stages})


def evaluate_catalogue_pool(data, candidates, scope, a, b, *, line=None, rule=None, selection_order=None,
                            available_ids=None, fingerprint=""):
    """Candidates already match the line's people side, including rank. Keep all later tests on the same span."""
    from .. import leadership as lead
    from ..validation import index_person_rows

    bound = ((line or {}).get('numbers') or {}).get('min') or {}
    minimum = (bound.get('value') or 0) if bound.get('level') != 'off' else 0
    zone = data['organisation']['timezone']
    a, b = aware(a), aware(b)
    if line is not None:
        a, b = dated_span(line, a, b, zone)
    initial = frozenset(candidates) if a < b else frozenset()
    scope = lead._tagged_staffing_scope(data, scope)
    order = lead._selection_order_for(rule=rule, line=line, selection_order=selection_order)
    branches = lead._compile_setup_branches(scope)
    if not initial or (not order and branches and not any(br.constrained for br in branches)):
        available = initial if available_ids is None else initial.intersection(available_ids)
        return funnel_result(initial, initial, (), initial, initial, available, minimum, rule, fingerprint)

    setup_points = lead._setup_change_points(data, branches, a, b, zone)
    tier_scopes = resolve_tier_scopes(data, order)
    env_cache = {}
    indexed = data if data.get('_person_rows') is not None else {**data, '_person_rows': index_person_rows(data)}

    def qualifies(pid, lo, hi, *, check_types):
        for idx, branch in enumerate(branches):
            key = idx, lo, hi
            if key not in env_cache:
                env_cache[key] = lead._branch_environment(data, branch, lo, hi, zone)
            if lead._person_matches_branch(indexed, pid, branch, env_cache[key], lo, hi, zone,
                                           check_types=check_types):
                return True
        return False

    def tier_at(pid, lo, hi):
        return match_tier_index(indexed, tier_scopes, pid, None, ((lo, hi),))

    tiers = [set() for _ in order]
    service, duty = set(), set()
    for pid in initial:
        points = set(change_points(indexed, pid, a, b)) if not order else set()
        for tier in order:
            points.update(_condition_points(indexed, tier, pid, a, b))
        points.update(setup_points)
        person = data['people'].get(pid)
        if person and person.get('inactive_from'):
            point = local_midnight(str(person['inactive_from']), zone)
            if a < point < b:
                points.add(point)
        points = sorted(points)
        best = len(order)
        for lo, hi in zip(points, points[1:] + [b], strict=True):
            if order:
                rank = tier_at(pid, lo, hi)
                if rank < 0:
                    continue
                best = min(best, rank)
            if qualifies(pid, lo, hi, check_types=True):
                service.add(pid)
                duty.add(pid)
                if best == 0:
                    break
            elif pid not in service and qualifies(pid, lo, hi, check_types=False):
                service.add(pid)
        if best < len(order):
            tiers[best].add(pid)
    available = duty if available_ids is None else duty.intersection(available_ids)
    return funnel_result(initial, initial, tuple(map(frozenset, tiers)), service, duty, available,
                         minimum, rule, fingerprint)


def evaluate_shift_staffing_pool(data, shift, a, b, *, policy, requirements, qualified, available, required):
    """Count the same pool in catalogue order and in the historical duty-first breakdown.

    A whole-duty tier checks tag membership across every required interval. Its
    availability checks belong only in the final stage, already computed by the
    coverage reader. Keep overlapping copies of a line distinct until aggregation.
    """
    from .. import leadership as lead

    scopes = [r['policy']['definition']['scope'] for r in requirements if r.get('policy')]
    scope = policy['definition']['scope'] if policy else {}
    facts = lead.staffing_pool_funnel(
        data, data['people'], scope, a, b, shift=shift, qualified_people=qualified,
        category_scopes=scopes if not policy else None, available=available, tier_people=available)
    matched = facts['category']
    tagged = matched
    rule = policy['definition']['rule'] if policy else {}
    if requirements:
        tagged = lead.ordered_candidate_pool(data, shift, requirements, matched, a, b, tiers_only=True)
    elif rule.get('selection_order'):
        groups = partition_priority_tiers(safety_scope_inputs(data, rule), rule['selection_order'],
                                          matched, shift=shift, windows=((a, b),))
        tagged = set().union(*groups)
    service = facts['service_eligibility'] & tagged
    duty = facts['duty_type'] & service
    # Simultaneous requirements can have incompatible tier orders. Only their
    # intersected membership is meaningful in a single aggregate.
    result = funnel_result(matched, matched, (), service, duty, duty.intersection(available),
                           required, rule, tagged=frozenset(tagged))
    return result, facts


def pool_counts(results):
    """A split line can count the same person in several copies. Count them once at each stage."""
    if len(results) == 1:
        return {'stage_counts': results[0].stage_counts, 'dropoff_counts': results[0].dropoff_counts}
    counts = {key: len(frozenset().union(*(result.people_at(key) for result in results)))
              for key in results[0].stage_counts}
    return {'stage_counts': counts, 'dropoff_counts': dropoff_counts(counts)}

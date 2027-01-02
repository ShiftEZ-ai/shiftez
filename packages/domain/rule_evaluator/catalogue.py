"""Catalogue evaluation on indexed people-period records, without copying a department per line."""
from .models import StaffingFunnelResult, dropoff_counts
from .resolver import rule_effective_severity
from ..conditions import _condition_points, change_points, scope_matches_throughout, tag_scope
from ..staffing_selection import first_tier
from ..time import aware, dated_span, local_midnight

STAFFING_KINDS = ('team_lead_requirement', 'minimum_cover', 'handover_overlap')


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


def funnel_result(initial, category, tiers, service, duty, available, minimum, rule, fingerprint=""):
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
    tier_scopes = tuple(tag_scope(data, {'conditions': tier}) for tier in order)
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
        return first_tier(tier_scopes, lambda tier: scope_matches_throughout(indexed, tier, pid, None, lo, hi))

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


def pool_counts(results):
    """A split line can count the same person in several copies. Count them once at each stage."""
    if len(results) == 1:
        return {'stage_counts': results[0].stage_counts, 'dropoff_counts': results[0].dropoff_counts}
    counts = {key: len(frozenset().union(*(result.people_at(key) for result in results)))
              for key in results[0].stage_counts}
    return {'stage_counts': counts, 'dropoff_counts': dropoff_counts(counts)}

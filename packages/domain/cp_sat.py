"""CP-SAT assignment translation.

Unsupported rules fail closed. Every proposal is checked by the canonical validator;
scoped proposals may retain unchanged outside-scope findings. New unexpected errors
are solver/validator disagreement, never a usable proposal.
"""
import copy
import time
import uuid
import zlib
from math import gcd, lcm
from fractions import Fraction
from collections import defaultdict, deque
from functools import cache
from datetime import date, timedelta
from itertools import chain
from zoneinfo import ZoneInfo

from ortools import __version__ as solver_version
from ortools.sat.python import cp_model

from .candidate_evidence import candidate_evidence, direct_coverage_shortages, focused_candidate_people
from . import leadership
from .handover import handover_issue, handovers
from .validation import (effective_type_definition, forbidden_transition_pairs, is_open_extra_cover,
                         staffing_peers, staffing_policy_key)
from .participation import presence_intervals
from .generation import (allocation_index, allocation_overtime_allowed, duty_labels, assignment_fixed, keep_assignment,
                         replacement_summary, citation_finding_key, coverage_findings, can_promote_usual_assignee,
                         companion_pairing_required, companion_selectors, recorded_pair_fixed,
                         lead_options, generation_protection, has_supervisor_preference, repair_minima)
from .time import DEFAULT_TIME_ZONE, aware, duration_hours, overlaps
from .conditions import (active_rules, counting_views, cover_trigger_ids, policy_rule_ids, reported_rule_id,
                         safety_scope_inputs, scope_matches_throughout)
from .validation import attached_to, evaluate, finding_observations, capabilities_for, categories_for, exception_for, named_people, policy_applies, applicable_restriction_intervals, scope_intervals, session_scope, within_dates, coverage_eligible, qualified_supervisor, lead_qualified
from .validation import validate_session_setup, capabilities_during, index_person_rows, person_rows, workload_gap_blockers, staffing_credit, companion_population
from .validation import coverage_boundaries, coverage_boundary_inputs
from .validation import participation_for, trainee_intervals, is_trainee, supervision_commitments, trainee_cap, weekly_spread, supervision_opportunity, qualified
from .supervision_levelling import session_spread_groups, spread_gap
from .weekly_rounds import compile_rounds, matching_groups, rank_for, strict_rules
from .fairness import goal_applies
from packages.contracts.schemas import safety_rule

from .solver_rules import COMPILER_VERSION, SUPPORTED_RULES, compatibility_issues, PLANNING_LIMITS, session_span_days
from .solver_control import SolverControl, Cancelled, TimeLimit, StopGraceExpired
from .solver_progress import precheck_issues
from .solver_provenance import policy_name
from .generation_scope import pooled_anchor, population_allows, protects_existing, scope_receipt, selected_session_ids
from .generation_outcome import DIAGNOSTIC_PROPOSAL_MESSAGE, safety_count_conflict
from .cp_sat_score import ScorePrecisionError
from .cp_sat_weekly_spread import add_weekly_spread
from .recurrence import inactive, with_series_state, series_placement_allowed, series_definition
from .rota_summary import issue_key
from .fill_priority import (FIRST_TRAINEE_STAGE_PREFIX, STAGE_ORDER, allocation_order_rules, allocation_week,
                            ranked_place_comparison, stage_label, trainee_place_ordinal)
from .rule_lines import protected_transition_conflicts, protected_transition_sides
from .staffing_combinations import union_requirements, membership_classes

CHECKPOINT_INTERVAL_SECONDS = 60
_PERMITTED_DIAGNOSTIC_DEFICITS = frozenset({
    'COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP', 'SCOPED_COVERAGE_GAP', 'QUOTA_BELOW_MINIMUM', 'LEAD_GAP',
})
OBJECTIVE_BOUNDARY = 'Coverage first, then the score-weighted'
DIAGNOSTIC_BOUNDARY = 'Coverage first, then the number and total depth of mandatory minimum shortfalls, then the score-weighted'


def _coverage_floor_key(row):
    start, end = row.get('start'), row.get('end')
    if isinstance(start, str):
        start = aware(start)
    if isinstance(end, str):
        end = aware(end)
    return (*_coverage_base_key(row), start, end)


def _coverage_base_key(row):
    # Captured and current lead obligations can cite the same public rule and still have separate floors.
    sources = (row.get('detail') or {}).get('lead_sources', ())
    lead_source = row.get('_lead_source') or (sources[0] if sources else {})
    lead_key = tuple(lead_source.get(field) for field in ('policy_id', 'revision', 'line_id', 'line_index', 'slot',
                                                          'legacy_type_id', 'legacy_type_revision'))
    return row.get('shift_id'), row.get('code'), row.get('rule_id'), row.get('_scoped_cover_key'), lead_key


def _required_coverage_deficit(validation):
    """Measure only recorded coverage floors in the same seat-minutes as the objective."""
    floor_rows = {_coverage_floor_key(row): row for row in validation.get('_coverage_floor_rows', ())}
    rows_by_base = defaultdict(list)
    for row in floor_rows.values():
        rows_by_base[_coverage_base_key(row)].append(row)
    total = 0
    for finding in chain(finding_observations(validation), validation.get('_scoped_cover_gaps', ())):
        if finding['code'] == 'SCOPED_COVERAGE_GAP' and finding.get('severity') == 'warning':
            continue
        if not finding.get('start') or not finding.get('end'):
            continue
        detail = finding.get('detail') or {}
        if 'required' not in detail or 'available' not in detail:
            continue
        deficit = max(0, detail['required'] - detail['available'])
        if not deficit:
            continue
        finding_start, finding_end = aware(finding['start']), aware(finding['end'])
        for row in rows_by_base[_coverage_base_key(finding)]:
            row_start, row_end = row.get('start'), row.get('end')
            if row_start is None or row_end is None:
                minutes = (finding_end - finding_start) // timedelta(minutes=1)
            else:
                minutes = (min(finding_end, aware(row_end)) - max(finding_start, aware(row_start))) // timedelta(minutes=1)
            if minutes > 0:
                total += minutes * deficit * row.get('weight', 1)
    return total


def generate(snapshot, time_budget_seconds=None, workers=1, *, progress=None, cancelled=None, feasibility_only=False, diagnostic_proposal=False,
             deterministic=False, _on_model=None, _on_objectives=None,
             resume_state=None, checkpoint=None, search_control=None, close_search=None,
             _diagnostic_continuation=False, _candidate_evidence=None, _control=None, _recovering_checkpoint=False,
             _prepared_cache=None):
    """`deterministic`: the budget is CP-SAT deterministic time (work units, about seconds on a reference machine) instead
    of wall-clock seconds, and the plateau stop is off, so a run gives the same schedule whatever else the machine is
    doing. For reproducible checks (tests, benchmarks); department runs keep the wall clock people wait on.
    `_on_model` is an internal structural-proof handoff: after validation, return without searching. It is not a
    generation option, and `model_ready` does not claim a feasible schedule.
    `_diagnostic_continuation`: live generation jobs reuse this preparation for a diagnostic proposal after a proof
    of infeasibility; direct solver and rule-proof callers retain strict results by default.
    `_prepared_cache`: a caller-owned dict that lets a later feasibility-only call with identical inputs reuse this
    call's prepared model. The caller scopes and clears it; it is never shared between tenants or rule sets."""
    control = _control or SolverControl(progress, cancelled, search_control=search_control, close_search=close_search)
    control.context['diagnostic_proposal'] = diagnostic_proposal
    from packages.contracts.schemas import GenerationOptions, AUTO_SCHEDULE_LIMITS
    options = GenerationOptions.model_validate(snapshot.get('generation_options', {}))
    # The frozen run option is the policy owner.  The private flag remains an
    # escape hatch for existing proof callers and for a resumed "continue" run.
    _diagnostic_continuation = _diagnostic_continuation or options.on_conflict == 'continue_flagged'
    control.configure_stop_conditions(options, (snapshot.get('organisation') or {}).get('timezone', DEFAULT_TIME_ZONE))
    if time_budget_seconds is None:
        time_budget_seconds = options.search_minutes * 60
    if not 0 < time_budget_seconds <= AUTO_SCHEDULE_LIMITS['maximum_minutes'] * 60 or not 1 <= workers <= 8:
        raise ValueError('Search budget is outside the supported range or workers are outside 1-8')
    if diagnostic_proposal and feasibility_only:
        raise ValueError("A diagnostic proposal cannot certify feasibility")
    if _on_model is not None and not feasibility_only:
        raise ValueError('Model capture requires feasibility-only compilation')
    if _on_objectives is not None and feasibility_only:
        raise ValueError('Objective capture requires full compilation')
    from .generation_outcome import GENERATION_RUN_ERROR_RESULTS
    coupled = snapshot.get('planning_group_id') and snapshot.get('lookahead') == 'coupled' and not feasibility_only
    stop_message = result = final_checkpoint = None
    try:
        if coupled:
            from .group_generation import generate as group_generate, witness_progress
            def solve_joint(joint):
                report = control.progress
                control.progress = witness_progress(progress) or report
                try:
                    joint_result = generate(joint, time_budget_seconds, workers, cancelled=cancelled,
                        deterministic=deterministic, diagnostic_proposal=diagnostic_proposal,
                        _diagnostic_continuation=_diagnostic_continuation, _control=control)
                    return joint_result, control.validated_result
                finally:
                    control.progress = report
                    # A joint witness is not an applyable actual-only proposal.
                    control.validated_result = None
                    control.full_model_witness = False
                    control.flush_checkpoint_solution = None
            result = group_generate(snapshot, solve_joint, control=control)
        else:
            result, final_checkpoint = _generate(
                snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
                deterministic, _on_model, _on_objectives, resume_state, checkpoint, _diagnostic_continuation,
                _candidate_evidence, _recovering_checkpoint, _prepared_cache)
        if (not feasibility_only and '_minimum_repair_people' not in snapshot
                and '_group_witness_population' not in snapshot and snapshot.get('lookahead') != 'coupled'
                and result['status'] == 'candidate_with_gaps' and control.stop_reason in {'slice_limit', 'time_limit'}):
            def repair_cancelled():
                control.poll()
                return control.cancelled() or control.stopped or control.clock_stop_due()
            result = repair_minima(snapshot, result, time_budget_seconds, cancelled=repair_cancelled, deterministic=deterministic)
            if result.get('minimum_repair'):
                control.validated_result = result
        if result['status'] == 'requirements_conflict' and not feasibility_only and 'summary' not in result and not coupled:
            control.phase('summary')
            control.stage('summarizing')
            from .solver_summary import summarise
            current = canonical_order(copy.deepcopy(snapshot))
            current['_check_budget'] = control.check
            current['generation_options'] = options.model_dump(mode='json')
            selected = set(selected_session_ids(snapshot))
            editable = {s['id'] for s in current['shifts'] if s['id'] in selected and not s['locked']
                        and not snapshot['workspace'].get('base_publication_id')}
            result['summary'] = summarise(current, evaluate(current, _skip_rounds=True), result.get('candidate_evidence', []), editable,
                                           diagnostics=result.get('diagnostics', []))
        if not (result['status'] in GENERATION_RUN_ERROR_RESULTS
                or coupled and result['status'] == 'requirements_conflict'):
            control.check()
        elif control.cancelled():
            raise Cancelled()
    except ScorePrecisionError as error:
        result = {'algorithm_version': COMPILER_VERSION, 'solver_version': solver_version,
                'input_fingerprint': snapshot['fingerprint'], 'status': 'invalid_inputs',
                'additions': [], 'removals': [], 'optimality_proven': False, 'weighted_status': 'UNKNOWN',
                'issues': [{'code': 'SCORE_PRECISION_UNSUPPORTED', 'message': str(error)}]}
    except (Cancelled, TimeLimit) as exc:
        completed = result
        result = {'algorithm_version': COMPILER_VERSION, 'solver_version': solver_version,
                'input_fingerprint': snapshot['fingerprint'],
                'status': 'cancelled' if isinstance(exc, Cancelled) else 'unknown_time_limit' if feasibility_only else 'needs_more_time',
                'additions': [], 'removals': [], 'optimality_proven': False,
                'solver_status': 'UNKNOWN', 'weighted_status': 'UNKNOWN'}
        if control.preparation_reused:
            # Timing receipts still say an interrupted attempt started from a reused preparation.
            result['preparation_reused'] = True
        if coupled:
            from .group_generation import completion_receipt
            result.update(completion_receipt(snapshot))
        if isinstance(exc, StopGraceExpired):
            validated = control.validated_result
            if completed is not None:
                result = completed
            elif validated is not None:
                result = validated
            else:
                if control.full_model_witness:
                    result['solver_status'] = 'FEASIBLE'
                if control.flush_checkpoint_solution is not None:
                    control.flush_checkpoint_solution()
            if validated is not None and not result.get('score_completed'):
                stop_message = 'Stopped; final score not completed.'
                control.progress({**control.context, 'stage': 'ready', 'best_score': None,
                                  'shared_validation_passed': result['validation']['valid'],
                                  'elapsed_seconds': time.monotonic() - control.started,
                                  'search_elapsed_seconds': control.search_spent,
                                  'phase_timings': control.timings()})
            elif completed is None and validated is None:
                stop_message = 'Stopped; canonical validation not completed. The incumbent remains available to resume.'
    result.setdefault('score_completed', False)
    from .generation_outcome import SCORE_OPTIMISATION_UNFINISHED, generation_outcome, score_value, solver_status
    if control.stopped and result['status'] == 'candidate_feasible' and not result['score_completed']:
        if not result.get('optimality_proven'):
            stop_message = SCORE_OPTIMISATION_UNFINISHED
        if (saved := (result.get('summary') or {}).get('score_saved')) is not None:
            saved['score_completed'] = False
    if stop_message and stop_message not in (result.get('message') or ''):
        result['message'] = ' '.join(filter(None, (result.get('message'), stop_message)))
    control.phase(None)
    result['solver_status'] = solver_status(result)
    result['score'] = score_value(result)
    outcome = generation_outcome(result)
    final_stop_reason = 'optimal' if result.get('optimality_proven') else control.stop_reason
    if result.get('status') == 'requirements_conflict':
        search_stop_reason = 'conflict'
        search_stop_detail = (result.get('conflict') or {}).get('message', 'The strict requirements conflict.')
    elif result.get('status') == 'cancelled':
        search_stop_reason, search_stop_detail = 'cancelled', 'The run was cancelled.'
    elif result.get('status') in {'translation_error', 'model_invalid', 'invalid_inputs'}:
        search_stop_reason, search_stop_detail = 'failed', result.get('message', 'The run stopped with an error.')
    else:
        search_stop_reason = {'target_gap': 'gap', 'target_score': 'score', 'stop_by': 'clock',
                              'slice_limit': 'time_limit'}.get(final_stop_reason, final_stop_reason)
        if search_stop_reason == 'optimal' and outcome['status'] != 'OPTIMAL':
            search_stop_reason = 'model_proven'
        if search_stop_reason not in {'optimal', 'model_proven', 'time_limit', 'plateau', 'gap', 'score', 'clock', 'operator_stop', 'failed'}:
            search_stop_reason = 'no_search' if not control.search_spent and not control.improvements_found else 'time_limit'
        search_stop_detail = result.get('message', '')
    search_seconds = result.get('search_elapsed_seconds', control.search_spent)
    if not isinstance(search_seconds, (int, float)) or search_seconds < 0:
        search_seconds = 0
    result = {**result, 'on_conflict': options.on_conflict, 'stop_reason': final_stop_reason, 'search_stop': {
                'reason': search_stop_reason, 'search_seconds': search_seconds, 'detail': search_stop_detail},
            'generation_outcome': outcome, **scope_receipt(snapshot), 'phase_timings': control.timings(),
            'score_completion_seconds': control.completion_spent,
            'live_score_metrics': control.score_metrics,
            'improvements_found': control.improvements_found,
            'search_elapsed_seconds': control.search_spent,
            'time_limit_seconds': control.search_budget if control.search_budget is not None else time_budget_seconds,
            'elapsed_seconds': time.monotonic() - control.started}
    if final_checkpoint is not None and result['status'] in {'candidate_feasible', 'candidate_with_gaps'}:
        checkpoint({**final_checkpoint, 'search_elapsed_seconds': control.search_spent, 'result': result})
    return result


def validation_reserve(data, measured_seconds):
    """Three final-check passes, scaled from measured input validation to the projected assignment count.

    Final validation, score-context validation and summaries share this allowance; expiry still fails closed.
    """
    shifts = data['shifts']
    existing = sum(len(s['participants']) for s in shifts)
    projected = sum(max(len(s['participants']), sum(r.get('maximum') or r.get('target') or r['minimum']
                    for r in s['type_snapshot']['definition']['requirements'])) for s in shifts)
    return 3 * measured_seconds * (len(shifts) + projected) / max(1, len(shifts) + existing)


def keep_no_worse(model, exempt, exempt_indexes=()):
    """A scoped run cannot change work outside its sessions. A hard constraint that kept work already breaks whatever
    the run decides (two kept duties too close, a kept week over its hours, an understaffed session outside the
    scope) would make every proposal impossible, so it is loosened to "no worse than now": the bound moves to the
    best value the run can still reach. Variable bounds come from the domains plus the max/min flags the builders use
    ("some duty in this window"), so a breach behind such a condition is found too. Linear, at-most-one and
    folded-constant constraints are loosened, never the ones named in `exempt` or listed in `exempt_indexes`.
    Returns how many were.
    shortcut: bound propagation through lin_max only; a breach implied through other derived constraints still blocks
    the run (the final validation reports nothing new either way). Extend `tighten` if one shows up."""
    known = [(list(v.domain)[0], list(v.domain)[-1]) for v in model.proto.variables]

    def bounds(ref):
        lo, hi = known[ref if ref >= 0 else -ref - 1]
        return (lo, hi) if ref >= 0 else (-hi, -lo)

    def span(expr):
        low = high = expr.offset
        for ref, coeff in zip(expr.vars, expr.coeffs):
            lo, hi = bounds(ref)
            low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
        return low, high

    def tighten():
        """target = max(exprs): the target lies between the largest lower and the largest upper bound."""
        changed = False
        for constraint in model.proto.constraints:
            if not constraint.has_lin_max() or constraint.enforcement_literal or len(constraint.lin_max.target.vars) != 1:
                continue
            spans = [span(e) for e in constraint.lin_max.exprs]
            if not spans:
                continue
            target = constraint.lin_max.target
            ref, coeff, offset = target.vars[0], target.coeffs[0], target.offset
            lo, hi = max(x for x, _ in spans), max(y for _, y in spans)
            index = ref if ref >= 0 else -ref - 1
            sign = coeff if ref >= 0 else -coeff
            if abs(sign) != 1:
                continue
            new = (lo - offset, hi - offset) if sign == 1 else (offset - hi, offset - lo)
            old = known[index]
            merged = (max(old[0], new[0]), min(old[1], new[1]))
            if merged != old and merged[0] <= merged[1]:
                known[index], changed = merged, True
        return changed
    for _ in range(4):  # the builders nest these flags at most a couple of levels deep
        if not tighten():
            break

    def fixed_true(literal):
        lo, hi = bounds(literal) if literal >= 0 else (1 - bounds(-literal - 1)[1], 1 - bounds(-literal - 1)[0])
        return lo == hi == 1
    loosened = 0
    for index, constraint in enumerate(model.proto.constraints):
        strict_floor = constraint.name in exempt and not (
            constraint.has_linear() and constraint.linear.domain[0] < 0)
        if index in exempt_indexes or strict_floor or not all(fixed_true(literal) for literal in constraint.enforcement_literal):
            continue
        if constraint.has_linear() and len(constraint.linear.domain) == 2:
            low = high = 0
            for ref, coeff in zip(constraint.linear.vars, constraint.linear.coeffs):
                lo, hi = bounds(ref)
                low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
            floor, ceiling = list(constraint.linear.domain)
            if high < floor or low > ceiling:
                constraint.linear.domain.clear()
                constraint.linear.domain.extend([min(floor, high), max(ceiling, low)])
                loosened += 1
        elif constraint.has_at_most_one() and sum(fixed_true(literal) for literal in constraint.at_most_one.literals) > 1:
            # Two kept duties already overlap: nothing else in the group may be chosen.
            free = [-literal - 1 for literal in constraint.at_most_one.literals if not fixed_true(literal)]
            constraint.clear_at_most_one()
            constraint.bool_and.literals.extend(free)
            loosened += 1
        elif constraint.has_bool_or() and all(fixed_true(-literal - 1) for literal in constraint.bool_or.literals):
            constraint.clear_bool_or()  # a constant shortfall in kept work (Python folded it to False)
            loosened += 1
    return loosened


def runs(rows, key):
    """Merge equivalent rows in each time slot into a choice equal to their sum.

    Rows are sorted by start/end; sharing a non-None key must mean the same
    rule-relevant facts and mutually exclusive choices. Regular/overtime forms
    can interleave those keys across parallel clinics, so adjacency is not enough.
    """
    merged, groups, last_times = [], {}, None
    for row in rows:
        times = row[2], row[3]
        if times != last_times:
            groups = {}
            last_times = times
        # Kept focus duties may already overlap: their choices are both one,
        # so they must stay separate in the latest-end sweep and advisory bounds.
        domain = row[4].domain
        k = None if domain.min() == domain.max() == 1 else key(row)
        if k is not None and k in groups:
            groups[k].append(row)
        else:
            group = [row]
            merged.append(group)
            if k is not None:
                groups[k] = group
    return [group[0] if len(group) == 1 else (*group[0][:4], sum(row[4] for row in group)) for group in merged]


def supervised_goal(policy):
    rule = policy['definition']['rule']
    return rule['kind'] == 'balance_goal' and (rule['metric'] == 'supervision' or
            rule['metric'] == 'pair_exposure' and rule.get('pairing') == 'supervised')


def mix(parts):
    """Soft parts with integer multipliers up to a million; apply them only after the objective bound check."""
    ratios = [(weight / max(1, worst) if weight else 0, terms) for weight, worst, terms in parts if terms]
    top = max((r for r, _ in ratios), default=0) or 1
    return [(max(1, round(1_000_000 * r / top)), terms) for r, terms in ratios if r]


def objective_bound(best, tolerance):
    """The runtime and structural proof share the exact tier-tolerance rounding."""
    return best + int(best * Fraction(str(tolerance)) / 100)


def canonical_order(data):
    """Same meaning, same schedule: the model is built walking people, sessions and rules in order and CP-SAT breaks ties
    by it, so that order is by id, never the order rows happened to come back from the database (an update moves a
    Postgres row, so editing an unrelated field such as a pager number used to change the rota)."""
    data['people'] = dict(sorted(data['people'].items()))
    data['shifts'] = sorted(data['shifts'], key=lambda s: s['id'])
    data['policies'] = sorted(data['policies'], key=lambda p: p['id'])
    return data


def _proposal_checks(data, selected, tolerated, gap_before, *, editable=None):
    shifts = [shift for shift in data['shifts'] if not inactive(shift)]
    by_id, local = {s['id']: s for s in shifts}, ZoneInfo(data['organisation']['timezone'])
    editable = set(selected if editable is None else editable)
    workspace_id = (data.get('workspace') or {}).get('id')
    context_ids = {s['id'] for s in shifts if s['id'] not in editable and s.get('workspace_id') and workspace_id
                   and s['workspace_id'] != workspace_id}

    def where(f):
        shift = by_id.get(f['shift_id'])
        person = data['people'].get(f['person_id'] or '', {}).get('display_name')
        label = shift and f"{shift['type_snapshot']['name']} {aware(shift['start']).astimezone(local):%a %d %b %H:%M}"
        return ' · '.join(x for x in (label, person) if x)
    # Only problems inside the chosen sessions block a run. A problem elsewhere in a large rota (a rest breach on a
    # kept duty last week) is reported with the proposal, not a dead end: the run cannot change it, and the final
    # validation below still refuses any proposal that adds or worsens a problem (unchanged ones are tolerated).
    scope_shifts = [s for s in shifts if s['id'] in selected]
    scope_from = min((aware(s['start']) for s in scope_shifts), default=None)
    scope_to = max((aware(s['end']) for s in scope_shifts), default=None)

    def in_scope(f):
        detail = f.get('detail') or {}
        if f['code'] == leadership.LEAD_COUNT_CONFLICT:
            return not selected.isdisjoint(detail['affected_shift_ids'])
        if f['code'] == 'SUPERVISION_LEVEL' and detail.get('within') == 'calendar_week':
            return not selected.isdisjoint(detail['affected_shift_ids'])
        if f.get('shift_id') in by_id:
            return f['shift_id'] in selected
        return not f.get('start') or not f.get('end') or scope_from is None or overlaps(
            aware(f['start']), aware(f['end']), scope_from, scope_to)
    def issue(f):
        row = {**{k: f[k] for k in ('code', 'shift_id', 'person_id', 'start', 'end', 'rule_id')},
               'message': (where(f) + ': ' if where(f) else '') + f['message'], 'detail': f['detail'], 'protected': True}
        if f['code'] == 'HANDOVER_OVERLAP' and in_scope(f) and editable.isdisjoint(f['detail']['affected_shift_ids']):
            row = handover_issue(data, by_id, editable, f)
        if f.get('shift_id') in context_ids:
            shift = by_id[f['shift_id']]
            month = aware(shift['start']).astimezone(local).strftime('%B')
            row['context'] = True
            row['message'] = f'{month} (context, fixed): {row["message"]}'
        return row

    def issues_where(check, applies):
        return [issue(f) for f in (check or {}).get('findings', [])
                if any(applies(observation) for observation in finding_observations({'findings': [f]}))]

    def kept_finding(f):
        shift = by_id.get(f.get('shift_id'))
        if (shift and shift.get('locked') and f.get('code') == 'SUPERVISOR_SCOPED_CAPACITY'
                and _mandatory_supervision_finding(data, f)):
            return False
        if citation_finding_key(f) in tolerated:
            return True
        detail = f.get('detail') or {}
        previous = gap_before.get(citation_finding_key({**f, 'detail': {**detail, 'available': None}}))
        return previous is not None and detail.get('available', -1) >= previous

    return in_scope, issues_where, kept_finding


def _locked_supervision_keys(locked_staffing):
    return {citation_finding_key(f) for f in locked_staffing if f['code'] == 'SUPERVISOR_SCOPED_CAPACITY'}


def _mandatory_supervision_finding(data, finding):
    return any(finding.get('rule_id') in policy_rule_ids(policy)
               and policy['definition']['severity'] == 'mandatory'
               and policy['definition']['rule']['kind'] == 'supervision_limit'
               for policy in data.get('policies', ()))


def _proposal_has_unexpected_errors(data, observations, kept_finding, locked_supervision_keys, diagnostic_proposal):
    policies_by_id = defaultdict(list)
    for policy in data.get('policies', ()):
        for rule_id in policy_rule_ids(policy):
            policies_by_id[rule_id].append(policy)
    safety_codes = {'TIME_OVERLAP', 'MIN_REST', 'TRAVEL_BUFFER', 'FORBIDDEN_TRANSITION',
                    'RESTRICTION', 'SCOPED_PARTICIPANT_LIMIT', 'MAXIMUM_PARTICIPANTS',
                    'SUPERVISION_GAP', 'SUPERVISION_PAIRING', 'SUPERVISION_RANK', 'SUPERVISOR_CAPACITY',
                    'WEEKLY_TRAINEE_ROUNDS',
                    'SUPERVISOR_SCOPED_CAPACITY', 'LEAD_GAP', 'LEAD_NOT_QUALIFIED', 'HANDOVER_OVERLAP'}

    def safety_finding(finding):
        code = finding['code']
        if code in _PERMITTED_DIAGNOSTIC_DEFICITS and not (
                code == 'LEAD_GAP' and 'maximum' in (finding.get('detail') or {})):
            return False
        try:
            return code in safety_codes or any(safety_rule(policy.get('definition') or {})
                                               for policy in policies_by_id.get(finding.get('rule_id'), ()))
        except (KeyError, TypeError, ValueError):
            return True

    return any(f['severity'] == 'error' and not kept_finding(f)
               and citation_finding_key(f) not in locked_supervision_keys
               and (not diagnostic_proposal or safety_finding(f))
               for f in observations)


def checkpoint_has_unexpected_errors(snapshot, validation, prepared, diagnostic_proposal):
    """Check canonical errors against the translator's frozen baseline."""
    data = {**snapshot, 'policies': prepared['data']['policies']}
    _, _, kept_finding = _proposal_checks(data, set(), prepared['tolerated'], prepared['gap_before'])
    return _proposal_has_unexpected_errors(data, finding_observations(validation), kept_finding,
                                           _locked_supervision_keys(prepared['locked_staffing']), diagnostic_proposal)


                    if keep_pair or (original and (assignment_fixed(shift, original) or protects_existing(data, shift, original) or keep_recorded_pair)):

                        model.add(pair == int(original.get('supervisor_person_id') == supervisor))
                    if any(rank_for(data, policies, shift, pid, supervisor) is None
                           for policies in round_members.get(pid, {}).values()):
                        model.add(pair == 0)
                    pairings[sid, pid, supervisor] = pair
                    pairs_by_trainee[sid, pid][supervisor] = pair
                    model.add(pair <= choices[sid, supervisor])
                    pairs.append(pair)
                for q, strength in sorted(attachments_on(shift).get(pid, {}).items()):
                    pair = pairings.get((sid, pid, q))
                    if pair is None:
                        continue
                    if strength == 'required':  # both on: the trainee is the consultant's
                        model.add(pair >= choices[sid, pid] + choices[sid, q] - 1).with_name('attachment:' + sid)
                if supervision.get('require_pairing') or pid in round_members:
                    constraint = model.add(sum(pairs) == choices[sid, pid]).with_name('duty:' + sid)
                    strict_constraints.add(constraint.index)
                else:
                    model.add(sum(pairs) <= choices[sid, pid])
        for a, b in duty_intervals:
            minutes = max(1, (b - a) // timedelta(minutes=1))
            present = present_at(shift, a, b)
            available = present_at(shift, a, b, True)
            total = sum(choices[sid, pid] for pid in present)
            # Availability filters the ordered present list, so equal length means the same terms.
            cover = total if len(available) == len(present) else sum(choices[sid, pid] for pid in available)
            capability_by_person = None
            for policy in staffing:
                rule, scope = policy['definition']['rule'], policy['definition']['scope']
                selector = session_scope(scope)
                if (policy['department_id'] != data['types'][shift['assignment_type_id']]['department_id']
                    or not within_dates(policy, a, b, zone) or not scope_matches_throughout(data, selector, None, shift, a, b)):
                    continue
                if rule['kind'] == 'minimum_cover':
                    # Scoped seats may need different people from the seats counted by the duty type.
                    can_cap = False
                if rule.get('companion_count') == 'supervisor':
                    supervisors, trainees = companion_population(data, rule, shift, a, b,
                        {pid: participants[sid, pid] for pid in available}, supervision)
                    if not supervisors:
                        continue
                    minimum = rule['minimum']
                    credits = []
                    for supervisor in sorted(supervisors):
                        active = choices[sid, supervisor]
                        counted = staffing_credit(data, policy, shift, a, b, {
                            pid: pairings[sid, pid, supervisor] for pid in sorted(trainees)
                            if (sid, pid, supervisor) in pairings}, conditional_credit=conditional_credit)
                        credit = sum(counted.values())
                        # Excess trainees under one supervisor cannot fill another supervisor's minimum.
                        if len(counted) > minimum:
                            paired_credit = model.new_int_var(0, minimum, 'paired_cover_credit')
                            model.add_min_equality(paired_credit, [minimum, credit])
                            credit = paired_credit
                        credits.append(minimum * active - credit)
                        fill_priority.target([(1, chosen, [((sid, pid), chosen)]) for pid, chosen in counted.items()],
                            minimum, active, stage='mandatory_cover' if policy['definition']['severity'] == 'mandatory' else 'desired')
                    limit(sum(credits), 0, policy, minimum * len(supervisors), minutes,
                          kept_gap=sid in retained_gap_sessions, editable_cover=True, subject=sid,
                          people=supervisors | trainees, sessions=[sid], start=a, end=b, record_objective=sid in selected)
                    continue
                if rule['kind'] == 'minimum_cover' and rule.get('aggregation') == 'service_group':
                    cell_key = (staffing_keys[id(policy)], a, b)
                    if cell_key in pooled_cover_cells:
                        limit_receipt, fill_receipt = pooled_cover_cells[cell_key]
                        # Keep every anchor's objective weight without rebuilding the pooled cell.
                        if limit_receipt is not None and sid in selected:
                            append_objective(*limit_receipt)
                        for costs, terms in fill_receipt:
                            costs.extend(terms)
                        continue
                peers = (staffing_peers(data, policy, a, b, shifts=shifts)
                         if rule.get('aggregation') in {'service', 'service_group'} else [shift])
                if rule['kind'] == 'minimum_cover':
                    cover_terms = [(s['id'], pid, chosen) for s in peers for pid, chosen in staffing_credit(
                        data, policy, s, a, b, {pid: choices[s['id'], pid] for pid in present_at(s, a, b, True)},
                        conditional_credit=conditional_credit).items()]
                    counted = distinct((pid, chosen) for _, pid, chosen in cover_terms)
                    active = 1
                    if rule.get('when_person_ids') or rule.get('when_conditions'):
                        trigger_terms = [choices[s['id'], pid] for s in peers
                                         for pid in sorted(cover_trigger_ids(data, rule, s, present_at(s, a, b)))]
                        key = frozenset(term.index for term in trigger_terms)
                        if key not in cover_triggers:
                            cover_triggers[key] = model.new_bool_var('cover_trigger')
                            model.add_max_equality(cover_triggers[key], trigger_terms or [0])
                        active = cover_triggers[key]
                    # The solver and validator share the same selected pooled subject.
                    subject = (pooled_anchor([s['id'] for s in peers], selected, focus)
                               if rule.get('aggregation') == 'service_group' else sid)
                    limit_receipt = limit(rule['minimum'] * active - sum(counted.values()), 0, policy, rule['minimum'], minutes,
                          kept_gap=all(s['id'] in retained_gap_sessions for s in peers),
                          editable_cover=any(s['id'] in editable for s in peers), subject=subject,
                          people=counted, sessions=[s['id'] for s in peers], start=a, end=b,
                          record_objective=sid in selected)
                    fill_receipt = ()
                    if fill_priority.enabled:
                        cover_sources = defaultdict(list)
                        for peer, pid, chosen in cover_terms:
                            cover_sources[pid].append(((peer, pid), chosen))
                        before = {stage: len(costs) for stage, costs in fill_priority.costs.items()}
                        fill_priority.target([(1, counted[pid], cover_sources[pid]) for pid in sorted(counted)],
                            rule['minimum'], active,
                            stage='mandatory_cover' if policy['definition']['severity'] == 'mandatory' else 'desired')
                        fill_receipt = tuple((costs, tuple(costs[before.get(stage, 0):]))
                                             for stage, costs in fill_priority.costs.items()
                                             if len(costs) > before.get(stage, 0))
                    if rule.get('aggregation') == 'service_group':
                        pooled_cover_cells[cell_key] = limit_receipt, fill_receipt
                else:
                    services = set(shift['service_ids']) & set(scope.get('service_ids') or
                        ([scope['service_id']] if scope.get('service_id') else shift['service_ids']))
                    groups = [[s for s in peers if service in s['service_ids']] for service in sorted(services)] if rule.get('aggregation') == 'service' else [peers]
                    for group in groups:
                        counted = distinct((pid, choices[s['id'], pid]) for s in group for pid in present_at(s, a, b)
                            if scope_matches_throughout(data, scope, pid, s, a, b))
                        extra = 0  # no overflow configured: no variable (most rules)
                        if rule.get('overflow_maximum', 0):
                            scope_data = safety_scope_inputs(data, rule)
                            extra = model.new_int_var(0, rule['overflow_maximum'], 'permitted_overflow')
                            model.add(extra <= sum(x for pid, x in counted.items()
                                if set(rule.get('overflow_category_ids', [])) & categories_for(scope_data, pid, a, b)))
                        limit(sum(counted.values()), rule['maximum'] + extra, policy, len(counted), minutes, subject=sid,
                              people=counted, sessions=[s['id'] for s in group], start=a, end=b)
            interval_requirements = []
            for i, r in enumerate(definition['requirements']):
                if not (start + timedelta(minutes=r['from_minute']) <= a and b <= (
                        start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else end)):
                    continue
                interval_requirements.append(r)
                coverage_floor(cover, r['minimum'], sid, minutes, is_open_extra_cover(definition),
                               code='OPEN_EXTRA_COVER' if is_open_extra_cover(definition) else 'COVERAGE_GAP',
                               start=a, end=b)
                fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                    for pid in available], r['minimum'], stage='mandatory_cover')
                if r['target'] is not None and r['target'] > r['minimum']:
                    fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                        for pid in available], r['target'])
                if r['maximum'] is not None:
                    model.add(total <= r['maximum']).with_name('duty:' + sid)
                    if whole_duty:
                        kept = sum((sid, pid) not in decisions for pid in present)
                        maximum_places = min(maximum_places, r['maximum'] - kept)
                if r['target'] is not None and r['target'] > r['minimum']:
                    if greedy_repair:
                        kept_target = min(r['target'], sum((sid, pid) in greedy_placements for pid in available))
                        if kept_target > r['minimum']:
                            if i not in repair_targets:
                                # Count the worst loss once across splits of this configured target.
                                repair_targets[i] = model.new_int_var(0, r['target'], 'dropped_desired_cover')
                                desired_coverage.append(repair_targets[i])
                            model.add(cover + repair_targets[i] >= kept_target)
                            repair_shortfalls[repair_targets[i].index].append(kept_target - cover)
                    else:
                        deficit = model.new_int_var(0, r['target'], 'desired_cover')
                        model.add(cover + deficit >= r['target'])
                        repair_shortfalls[deficit.index].append(r['target'] - cover)
                        desired_coverage.append(minutes * deficit)
                        if round_rules:
                            requested_cover.append(minutes * deficit)
                seats = defaultdict(list)
                if r['capabilities'] and capability_by_person is None:
                    capability_by_person = {pid: capabilities_for(data, pid, shift, a, b) for pid in available}
                for clause in r['capabilities']:
                    eligible = [pid for pid in available if clause['capability_id'] in capability_by_person[pid]]
                    coverage_floor(sum(choices[sid, pid] for pid in eligible), clause['minimum'], sid, minutes,
                                   staffed=staffed, code='CAPABILITY_GAP', start=a, end=b)
                    if r['distinct_capability_seats']:
                        allocated = []
                        for pid in eligible:
                            seat = model.new_bool_var('capability_seat')
                            model.add(seat <= choices[sid, pid])
                            seats[pid].append(seat)
                            allocated.append(seat)
                        coverage_floor(sum(allocated), clause['minimum'], sid, minutes,
                                       staffed=staffed, code='DISTINCT_PERSON_GAP', start=a, end=b)
                        fill_priority.target([(1, seat, [((sid, pid), choices[sid, pid])])
                            for pid, seat in zip(eligible, allocated)], clause['minimum'], stage='mandatory_cover')
                    else:
                        fill_priority.target([(1, choices[sid, pid], [((sid, pid), choices[sid, pid])])
                            for pid in eligible], clause['minimum'], stage='mandatory_cover')
                for same_person in seats.values():
                    model.add(sum(same_person) <= 1)
            if whole_duty:
                requested = max((max(r['minimum'], r['target'] or 0) for r in interval_requirements), default=0)
                kept = sum((sid, pid) not in decisions for pid in available)
                places_to_fill = max(places_to_fill, requested - kept)
                requested_places = max(requested_places, requested)
            append_coverage_score_row(cover, interval_requirements, (b - a) // timedelta(microseconds=1))
            if sid in selected:
                live_coverage.append((sid, cover, max((r['minimum'] for r in interval_requirements), default=0)))
            if supervision:
                trainees = [pid for pid in available if is_trainee(data, supervision, participants[sid, pid], a, b)]
                supervisors = [pid for pid in available if pid not in trainees
                    and is_supervisor(sid, pid, a, b)]
                if round_members and not _round_check:
                    # Scoped trainees have a weekly floor across services in compile_rounds.
                    booked = {p['person_id'] for p in shift['participants']
                              if any(lo <= a and b <= hi for lo, hi in presence_intervals(p))}
                    for cohort in (set(available) - round_members.keys(), supervisors):
                        minimum = len(booked.intersection(cohort))
                        if minimum:
                            strict_constraints.add(model.add(sum(choices[sid, pid] for pid in cohort) >= minimum).index)
                for trainee in trainees:
                    for supervisor in by_shift[sid]:
                        pair = pairings.get((sid, trainee, supervisor))
                        if pair is not None and supervisor not in supervisors:
                            model.add(pair == 0).with_name('duty:' + sid)
                cap = trainee_cap(supervision['trainees_per_supervisor'], len(trainees))
                constraint = model.add(sum(choices[sid, pid] for pid in trainees) <=
                          cap * sum(choices[sid, pid] for pid in supervisors)
                          + (allowance(len(trainees)) if 'SUPERVISION_GAP' in breaches else 0)).with_name('duty:' + sid)
                if sid in selected:
                    strict_constraints.add(constraint.index)
                limited = []  # supervisors with a supervision limit: their trainees need a named pairing
                limits_by_supervisor = defaultdict(list)
                for supervisor in supervisors:
                    paired = {pid: pairings.get((sid, pid, supervisor), int(
                        participants[sid, pid].get('supervisor_person_id') == supervisor)) for pid in trainees}
                    used = sum(paired.values())
                    if not isinstance(used, int) or used > cap:
                        model.add(used <= cap + (allowance(len(trainees)) if 'SUPERVISOR_CAPACITY' in breaches else 0))
                    for policy in supervision_limits:
                        rule = policy['definition']['rule']
                        if rule['kind'] != 'supervision_limit' or not policy_applies(data, policy, supervisor, shift, a, b):
                            continue
                        limited.append(choices[sid, supervisor])
                        limits_by_supervisor[supervisor].append(policy)
                        ranks = set(rule['trainee_category_ids'])
                        scope_data = safety_scope_inputs(data, rule)
                        if rule['mode'] == 'allowed_ranks':
                            for pid, pair in sorted(paired.items()):
                                if not ranks & categories_for(scope_data, pid, a, b) and (
                                        not isinstance(pair, int) or pair):  # a kept pairing of 0 forbids nothing
                                    model.add(pair == 0).with_name(policy_name(policy, data=data, person_ids=[supervisor, pid], session_ids=[sid], start=a, end=b))
                        else:
                            counted = {pid: pair for pid, pair in sorted(paired.items())
                                if not ranks or ranks & categories_for(scope_data, pid, a, b)}
                            extra = 0
                            if rule.get('overflow_maximum', 0):
                                extra = model.new_int_var(0, rule['overflow_maximum'], 'supervision_overflow')
                                model.add(extra <= sum(pair for pid, pair in sorted(counted.items())
                                    if set(rule.get('overflow_category_ids', [])) & categories_for(scope_data, pid, a, b)))
                            used = sum(counted.values())
                            if not isinstance(used, int) or used > rule['maximum']:  # kept pairings within the limit: nothing to add
                                if 'SUPERVISOR_SCOPED_CAPACITY' in breaches:
                                    extra += allowance(len(counted))
                                model.add(used <= rule['maximum'] + extra).with_name(policy_name(
                                    policy, data=data, person_ids=[supervisor, *counted], session_ids=[sid], start=a, end=b))
                for spread, members in session_spread_groups(
                        mandatory_spreads, lambda policy, member, duty, lo, hi:
                        policy_applies(data, policy, member, duty, lo, hi), trainees, shift, a, b):
                    gap = spread_gap(spread)
                    name = policy_name(spread, data=data, person_ids=members, session_ids=[sid], start=a, end=b)
                    pairs_by_supervisor = {supervisor: [] for supervisor in supervisors}
                    for member in members:
                        for supervisor, pair in pairs_by_trainee[sid, member].items():
                            if supervisor in pairs_by_supervisor:
                                pairs_by_supervisor[supervisor].append(pair)
                    loads = {supervisor: cp_model.LinearExpr.sum(pairs)
                             for supervisor, pairs in pairs_by_supervisor.items()}
                    # Each trainee has at most one pair; these loads must account for every selected member.
                    constraint = model.add(sum(loads.values()) == sum(choices[sid, pid] for pid in members))
                    strict_constraints.add(constraint.with_name(name).index)
                    if len(loads) > 1:
                        # One common window over attending supervisors, including those with zero pairs.
                        floor = model.new_int_var(0, len(members) if _round_check else min(cap, len(members)), 'session_spread_floor')
                        for supervisor, load in loads.items():
                            limits = limits_by_supervisor[supervisor]
                            eligible = [choices[sid, pid] for pid in members
                                        if supervision_opportunity(data, limits, pid, a, b) is not None]
                            if not eligible:
                                continue
                            guards = [choices[sid, supervisor]]
                            if len(eligible) != len(members):
                                # Only selected trainees can bring a restricted peer into the band.
                                active = model.new_bool_var('eligible_trainee_present')
                                model.add_max_equality(active, eligible)
                                guards.append(active)
                            if 'SUPERVISION_LEVEL' in breaches:
                                model.add(load >= floor).only_enforce_if(guards)
                                constraint = model.add(load - floor <= gap + allowance(len(members)))
                            else:
                                constraint = model.add_linear_constraint(load - floor, 0, gap)
                            constraint.only_enforce_if(guards)
                            constraint.with_name(name)
                            strict_constraints.add(constraint.index)
                if limited and sid in editable and sid not in counted_shifts:
                    # Any limited supervisor present means every trainee present needs a named pairing.
                    # One shared flag, not one copy of each trainee's pairing sum per supervisor.
                    flag = model.new_bool_var('limited_supervisor_present')
                    model.add_max_equality(flag, limited)
                    for trainee in trainees:
                        model.add(sum(pairs_by_trainee[sid, trainee].values()) == choices[sid, trainee]).only_enforce_if(flag)
            lead = leadership.summary(data, shift, a, b)
            if sid in ordered_lead_duties:
                enforce_lead_order(sid, a, b)
            local_requirements = [r for r in (lead or {}).get('_requirements', ())
                                  if r.get('count_scope', 'duty') == 'duty']
            if lead and local_requirements:
                for pid in present:
                    if not lead_qualified(data, pid, shift, lead, a, b):
                        model.add(lead_terms[sid, pid] == 0).with_name('duty:' + sid)
                local_minimum = max(r['minimum'] for r in local_requirements)
                # One floor binds the maximum minimum; key it to that requirement so other findings do not double-count.
                binding_requirement = max(local_requirements,
                                          key=lambda r: (r['minimum'], str((r.get('policy') or {}).get('id'))))
                local_maximums = [r['maximum'] for r in local_requirements if r['maximum'] is not None]
                coverage_floor(sum(lead_terms[sid, pid] for pid in available
                                   if lead_qualified(data, pid, shift, lead, a, b)), local_minimum, sid, minutes,
                               staffed=staffed, code='LEAD_GAP', start=a, end=b,
                               lead_requirement=binding_requirement)
                fill_priority.target([(1, lead_terms[sid, pid], [((sid, pid), lead_terms[sid, pid])])
                    for pid in available if lead_qualified(data, pid, shift, lead, a, b)], local_minimum,
                    stage='mandatory_cover')
                if local_maximums:
                    model.add(sum(lead_terms[sid, pid] for pid in present) <= min(local_maximums)).with_name('duty:' + sid)
        # Any advisory score (fair share, mode balance, wishes) can improve by adding work
        # to a filled duty, so every run caps ordinary duties at their requested staffing.
        # A duty that requests nobody is optional work bounded only by its maximum; balancing
        # goals would add work to it just to even out loads, so they still keep it unstaffed.
        if can_cap and maximum_places > places_to_fill and (requested_places or relative_fair_share or any(
                policy_applies(data, policy, pid, shift, start, end) for policy in mode_balance for pid in mutable_people)):
            # A mutable whole duty fills all its staffed intervals. Cover needed in
            # any interval may require a place even if another is already staffed.
            staffing_limits[sid] = ([choices[sid, pid] for pid in mutable_people], places_to_fill)
        elif relative_fair_share and not can_cap and (not whole_duty or maximum_places > places_to_fill):
            staffing_choices.extend(choices[sid, pid] for pid in mutable_people)

    weekly_policies = [p for p in data['policies'] if p['definition']['rule']['kind'] == 'spread_evenly'
                       and p['definition']['rule'].get('within') == 'calendar_week'
                       and p['definition']['severity'] == 'mandatory']
    if weekly_policies:
        def spread_people(shift, definition, a, b):
            sid = shift['id']
            return [participants[sid, pid] for pid in present_at(shift, a, b, True)]

        def spread_pair(sid, tid, pid):
            if sid in editable:
                return pairings.get((sid, tid, pid))
            return int(participants[sid, tid].get('supervisor_person_id') == pid)

        weekly_views = counting_views(data, weekly_policies)
        buckets = weekly_spread(data, shifts, focus, [*weekly_views, *supervision_limits], spread_people,
                                lambda sid, pid: choices[sid, pid] if (sid, pid) in decisions else 1,
                                spread_pair, control.check)
        for policy, sessions, opportunities, loads, start, end in buckets:
            if not editable.isdisjoint(sessions):
                first_constraint = len(model.proto.constraints)
                add_weekly_spread(model, data, policy, sessions, opportunities, loads, start, end, control.check,
                                  **({'allowance': allowance} if allowance is not None and 'SUPERVISION_LEVEL' in breaches else {}))
                strict_constraints.update(range(first_constraint, len(model.proto.constraints)))

    control.check()
    from .cp_sat_workload import add_workload_limits
    # Workload and quota translators need to distinguish mutable sessions from
    # fixed draft/publication context.  Keep the full focus set for scoring and
    # live previews, but expose the actual write scope for context baselines.
    data['_generation_editable'] = editable
    add_workload_limits(model, data, by_person, pairings, penalise,
                        **({'allowance': allowance} if allowance is not None and ('MAX_DUTIES' in breaches or 'MAX_HOURS' in breaches) else {}))
    # Sessions where a mandatory rule may need an extra place keep no staffing cap.
    # A handover may need a qualified person beyond the requested staffing on either side.
    place_demand = set(handover_sessions)
    from .duty_runs import add_duty_run_constraints
    add_duty_run_constraints(model, data, choices, participants, decisions,
                             staffing_demand=place_demand if staffing_limits else None)
    control.check()
    from .cp_sat_quotas import add_quotas
    quota_shortfalls = []
    issues = add_quotas(model, data, by_person, penalise, diagnostic_proposal=diagnostic_proposal, leads=lead_terms,
                        score_items=None if feasibility_only else quota_items,
                        score_strengths=quota_strengths, target_group=fill_priority.target if fill_priority.enabled else None, strict_minima=strict_constraints,
                        diagnostic_domains=diagnostic_domains if variable_minima else None,
                        staffing_targets=staffing_targets if options.scoring.weights.rules else None,
                        staffing_demand=place_demand if staffing_limits else None,
                        structural_shortfalls=quota_shortfalls, candidates=evidence)
    if quota_shortfalls:
        shortages.extend(quota_shortfalls)
        publish_issues(quota_shortfalls, 'unresolved', 'preparing')
        result.update(diagnostics=shortages, diagnostics_complete=False)
    if issues:
        return {**result, 'status': 'invalid_inputs', 'issues': issues}
    # Handovers, quota contributions and duty-run continuations decide where a rule can need an extra place.
    for sid, (mutable_choices, limit) in staffing_limits.items():
        if sid not in place_demand:
            model.add(sum(mutable_choices) <= limit).with_name('duty:' + sid)
            capped = True
        elif relative_fair_share:
            staffing_choices.extend(mutable_choices)
    control.check()
    components = {}
    score_baseline = {}
    score_program = None
    from .fill_priority import (RoundBookings, eligible_trainee_pair, trainee_place_pairs,
                                trainee_place_rows, weighted_trainee_place_rows)
    place_shifts, place_pairs = {}, {}
    place_rows = []
    if not feasibility_only and any(trainee_place_ordinal(p['definition']['rule']) for p in order_rules):
        place_shifts = {sid: shift_lookup[sid] for sid in focus if sid in shift_lookup}
        place_pairs = {key: pair for key, pair in pairings.items() if key[0] in place_shifts}
        # A retained breach can survive generation. Keep the pairing constraints
        # intact, but do not count ineligible links in the weekly matching.
        credit_pairs = trainee_place_pairs(data, place_shifts, place_pairs, editable)
        for sid, pid, supervisor in list(credit_pairs):
            control.check()
            if (sid, pid) in decisions and (sid, supervisor) in decisions:
                continue
            duty = place_shifts[sid]
            if not eligible_trainee_pair(data, duty, effective_type_definition(data, duty), pid,
                    trainee_intervals(data, duty, participants[sid, pid]), participants[sid, supervisor],
                    presence(sid, supervisor)):
                del credit_pairs[sid, pid, supervisor]
        place_rows = trainee_place_rows(data, place_shifts, credit_pairs, order_rules, model)
    for (sid, pid), flag in tiered_trainee_flags.items():
        if flag is None:
            continue
        shift = shifts_by_id[sid]
        matching_pairs = [
            pair for supervisor, pair in sorted(pairs_by_trainee[sid, pid].items())
            if any(trainee_place_placement(policy, options.allocation_order) == 'tier'
                   for policy in trainee_place_policies(data, shift, pid, {supervisor}, order_rules).values())]
        if matching_pairs:
            model.add_max_equality(flag, matching_pairs)
        else:
            model.add(flag == 0)
    round_cell_counts = {}
    # A ranked recheck holds every earlier weekly priority at its observed value, so it compiles their scores too.
    rounds = compile_rounds(model, data, shifts_by_id, editable, round_rules, pairings,
                            choices, participants, control.check, strict_constraints, verifying=_round_check, cell_counts=round_cell_counts, round_pools=round_pools,
                            optimise=not (feasibility_only or _for_reconciliation) or _round_check or _ranked_check)
    from .ranked_turns import compile_ranked
    ranked_stages, ranked_constants, ranked_pools, ranked_eligible = compile_ranked(
        model, data, shifts_by_id, editable, ranked_lines, choices, pairings, participants, control.check)
    score_variable_start = len(model.proto.variables)
    score_constraint_start = len(model.proto.constraints)
    lead_group_losses, lead_turn_losses = [], []

    def compile_components(target_model, target_data, target_options, *, stability, staffing_targets=None,
                           lead_objectives=None, saved_source=None):
        from .cp_sat_score_preferences import add_score_preferences
        from .cp_sat_goals import add_score_goals
        q = ScoreModel(target_model, target_options.scoring.model_dump())
        levels = target_options.scoring.strengths.model_dump()
        saved = saved_source is not None and bool(place_shifts)
        scored_places = weighted_trainee_place_rows(
            target_data, place_shifts, order_rules, target_options.allocation_order,
            compiled_rows=place_rows, choices=choices, participants=participants,
            math=q, bookings=RoundBookings(target_data, saved_source,
                fixed_choices=choices.keys() - decisions) if saved else None,
            saved_pairs=place_pairs if saved else None)
        place_items = []
        for policy, available, filled in scored_places:
            loss = q.ratio(q.maximum([0, available - filled]), available)
            place_items.append((levels[policy['definition'].get('strength', 'medium')], loss, q.positive(available)))
        parts = {'coverage': coverage_component(target_model, coverage_score_rows,
                    target_options.scoring.desired_cover_factor, check=control.check),
                 'rules': rule_component(target_model, target_data, choices, participants, score_breaches,
                     [(levels[level], loss, present) for (_, loss, present), level in zip(quota_items, quota_strengths)],
                     levels, combination_losses=combination_losses)}
        goal_presence, fixed_goals = [], []
        goals = add_score_goals(target_model, target_data, choices, participants, overtime_choices, pairings,
                               focus, levels, leads=lead_terms, presence=goal_presence,
                               fixed_goals=fixed_goals if staffing_targets is not None else None)
        if fixed_goals:
            staffing_targets.append(q.mean(fixed_goals))
        # Normalize exact goal weights; the complete component is inactive until focused work exists.
        fairness_numerator = fairness_denominator = 0
        from fractions import Fraction
        from math import gcd, lcm
        from functools import reduce
        fractions = [Fraction(str(w)) for w, _ in goals]
        weight_unit = lcm(*(weight.denominator for weight in fractions))
        weights = [int(weight * weight_unit) for weight in fractions]
        divisor = reduce(gcd, weights, 0) or 1
        numerator_bound = sum(weight // divisor * q.bounds(loss)[1] for weight, (_, loss) in zip(weights, goals))
        if numerator_bound >= 2**62:
            raise ScorePrecisionError('Fair-share weights exceed supported integer precision; simplify their ratios.')
        for weight, (_, loss), present in zip(weights, goals, goal_presence):
            weight //= divisor
            fairness_numerator += weight * loss
            fairness_denominator += weight * present
        parts['fairness'] = q.divide(fairness_numerator, fairness_denominator), q.positive(fairness_denominator)
        parts['preferences'] = add_score_preferences(target_model, target_data, choices, participants, pairings,
                                                     overtime_choices, by_person, levels, leads=lead_terms,
                                                     lead_objectives=lead_objectives, place_items=place_items)
        baseline = {}
        if stability:
            loss, present, baseline = stability_component(target_model, {**snapshot, '_check_budget': control.check},
                                                         choices, overtime_choices, lead_terms, participants=participants)
            parts['stability'] = loss, present
        assigned = q.any([choice for (sid, _), choice in choices.items() if sid in focus])
        for name in ('fairness', 'preferences'):
            loss, present = parts[name]
            parts[name] = loss, q.minimum([present, assigned], 1)
        return parts, baseline, assigned

    if not feasibility_only:
        from .cp_sat_score import begin_score_program, finish_score_program
        from .fairness_distribution import PairLimitBudgetExceeded
        begin_score_program(model, score_variable_start)
        try:
            components, score_baseline, any_assignment = compile_components(
                model, data, options, stability=True, staffing_targets=staffing_targets,
                lead_objectives=(lead_group_losses, lead_turn_losses, editable))
        except PairLimitBudgetExceeded as error:
            return {**result, 'status': 'invalid_inputs', 'issues': [error.issue]}
    weighted = []
    weighted_prefix = []
    if components:
        # Exact weighted ties prefer fewer assignments; one loss tick always outweighs every possible addition.
        focused_choices = [choice for (sid, _), choice in choices.items() if sid in focus]
        losses, loss_scale = weighted_component(model, components, options.scoring.weights.model_dump(), len(focused_choices) + 1)
        weighted_prefix = [('weighted_prefix', [losses[0]], 0)] if len(losses) > 1 else []
        weighted = [(len(focused_choices) + 1) * losses[-1] + sum(focused_choices)]
        result['weighted_loss_scale'] = loss_scale
        result['weighted_tie_multiplier'] = len(focused_choices) + 1
        if weighted_prefix:
            from math import isqrt
            result['weighted_loss_radix'] = isqrt(loss_scale // SCORE_SCALE)
    score_constraint_end = len(model.proto.constraints)
    diagnostic_objectives = {'diagnostic_minima': diagnostic_minima, 'diagnostic_minimum_depth': diagnostic_minimum_depth} if diagnostic_minima else {}
    # Coverage is immutable first priority. Neither legacy order nor tolerance can move or relax it.
    stage_tiers = {
        STAGE_ORDER[0]: [('coverage', coverage, 0)],
        STAGE_ORDER[1]: ([(name, terms, 0) for name, terms in diagnostic_objectives.items()]
                         if diagnostic_proposal else []),
        STAGE_ORDER[2]: [('desired_coverage', desired_coverage, 0)] if desired_coverage else [],
    }
    if rounds and round_pools:
        # Measure the smallest joint roster that supplies the explicit requests.
        # These two temporary source scores measure quantity only. The search
        # releases their destinations before distributing that work by turn.
        work = stage_tiers[STAGE_ORDER[1]]
        if requested_cover:
            work.append(('requested_cover_at_source', requested_cover, 0))
        if staffing_targets:
            work.append(('requested_work_at_source', staffing_targets, 0))
        # Minimise strict attendance once per assignment. The proof and
        # search share every (local week, group) count, including overlaps.
        attendance = {term.index: term for pool in round_pools.values() for term in pool}
        work.append(('weekly_staffing', list(attendance.values()), 0))
    stage_tiers[STAGE_ORDER[1]].extend((key, [-score], 0) for key, score in rounds)
    tier_list = [tier for stage in STAGE_ORDER for tier in stage_tiers[stage]]
    # Fix demand before choosing who fills it, so minimum-seat credits cannot block requested extra seats.
    for stage in STAGE_ORDER:
        tier_list.extend(fill_priority.fixed_objectives(stage))
        tier_list.extend(fill_priority.objectives(stage))
    if (staffing_choices or rounds) and staffing_targets:
        tier_list.append(('staffing_targets', staffing_targets, 0))
    tier_list.extend(first_trainee_place_objectives(place_rows, options.allocation_order, model, editable))
    if staffing_choices:
        # Independent requests may require extra places. Find the smallest roster
        # that meets those requests before sharing the work by weighted score.
        tier_list.append(('staffing', staffing_choices, 0))
    # Ranked fair turns choose who takes the places that cover, first places and requests fixed.
    tier_list.extend((name, terms, 0) for name, terms in ranked_stages)
    # Cost each movable placement once, even if it conflicts with more than one protected duty.
    protection = list(transition_costs.values())
    if protection:
        tier_list.append(('transition_protection', protection, 0))
    if lead_group_losses:
        tier_list.append(('lead_priority_groups', lead_group_losses, 0))
    if lead_turn_losses:
        tier_list.append(('least_used_leads', lead_turn_losses, 0))
    tier_list.extend(weighted_prefix)
    tier_list.append(('weighted', weighted, 0))
    boundary = DIAGNOSTIC_BOUNDARY if diagnostic_objectives and diagnostic_proposal else OBJECTIVE_BOUNDARY
    result['optimality_boundary'] = boundary + ' objective at one-millionth component resolution; full-candidate proof only.'
    if fill_priority.enabled:
        result['optimality_boundary'] += ' Configured fill-priority stages precede weighted quality.'
    if staffing_choices or capped:
        result['optimality_boundary'] += ' Requested work and minimum staffing precede weighted quality.'
    if desired_coverage:
        result['optimality_boundary'] += ' Required cover and mandatory minima precede desired cover; no coverage weight ratio applies.'
    if protection:
        result['optimality_boundary'] += ' Protected duties take precedence after coverage and staffing.'
    if lead_group_losses or lead_turn_losses:
        result['optimality_boundary'] += ' Lead priority and earlier turn counts precede weighted quality.'
    if ranked_stages:
        result['optimality_boundary'] += (' Ranked fair turns fill each tier, then the fewest turns, after cover,'
                                          ' first places and requested work.')
    objective_order = [name for name, _, _ in tier_list]
    objectives = [penalties for _, penalties, _ in tier_list]
    if diagnostic_proposal:
        result['diagnostic_objective_order'] = objective_order
    if feasibility_only:
        if greedy_repair:
            moves = [1 - choices[pair] for pair in sorted(greedy_placements & decisions)]
            additions = [choices[pair] for pair in sorted(decisions - greedy_placements)]
            repair_rows = []
            # Trainee places are a separate, optional search after a validated repair (generation.py), which bounds
            # the first stage by that repair's value and hints its placements.
            place_bound = snapshot.get('_repair_first_stage_bound')
            if any(trainee_place_ordinal(p['definition']['rule']) for p in order_rules):
                repair_shifts = {sid: shift_lookup[sid] for sid in focus if sid in shift_lookup}
                repair_pairs = trainee_place_pairs(data, repair_shifts, {
                    key: pair if place_bound is not None else 0
                    for key, pair in pairings.items() if key[0] in repair_shifts}, editable)
                if place_bound is not None:
                    repair_rows = trainee_place_rows(data, repair_shifts, repair_pairs, order_rules, model)
                else:
                    # Candidate keys determine which ordinals exist. Zero credits keep the first model unchanged.
                    # A rank with zero filled places still has a key, unlike an undersized group.
                    from .fill_priority import first_trainee_place_counts
                    rows = trainee_place_rows(data, repair_shifts, repair_pairs, order_rules)
                    control.repair_has_places = bool(first_trainee_place_counts(
                        _repair_place_rows(rows, options), 'tiered', editable))
            elif place_bound is None:
                control.repair_has_places = False
            stages = required_cover_repair_stages(model, desired_coverage, moves, additions, repair_rows, options,
                                                  editable)
            objective_order = [name for name, _, _ in stages]
            objectives = [terms for _, terms, _ in stages]
            # Validation below checks the first stage; each later one is a sum of place credits.
            model.minimize(cp_model.LinearExpr.sum(objectives[0]))
            if place_bound is not None:
                if len(stages) == 1:
                    return {**result, 'status': 'model_ready', 'optimality_proven': False, 'ranked_trainee_places': []}
                model.add(cp_model.LinearExpr.sum(objectives[0]) <= place_bound)
        else:
            objectives = [[]]
            # The structural proof captures the same zero objective as the feasibility search.
            model.minimize(0)
    # Compile score bounds with the full domains; only search mode fixes the dormant deficits.
    if not diagnostic_proposal and not (_round_check or _ranked_check):
        for index in diagnostic_domains:
            model.proto.variables[index].domain.clear()
            model.proto.variables[index].domain.extend([0, 0])
    if not round_rules and (selected != focus or protected_conflicts) and not feasibility_only:
        # The chosen sessions' own staffing stays strict: a shortfall there is a requirements conflict.
        result['loosened_constraints'] = keep_no_worse(model, {'duty:' + sid for sid in selected & editable}, strict_constraints)
    invalid = model.validate()
    if invalid:
        return {**result, 'status': 'model_invalid', 'message': invalid}
    if _on_objectives is not None:
        control.check()
        _on_objectives(model, tier_list)
        return {**result, 'status': 'model_ready', 'optimality_proven': False}
    if _on_model is not None:
        control.check()
        _on_model(model)
        return {**result, 'status': 'model_ready', 'optimality_proven': False}
    placement_model = dict(model=model, choices=choices, pairings=pairings, overtime_choices=overtime_choices,
                           lead_vars=lead_vars, participants=participants, diagnostic_domains=diagnostic_domains)
    if _for_reconciliation:
        # Reconciliation uses these constraints and does its own validation and reporting.
        if _round_check:
            placement_model['comparison_excess'] = comparison_excess
            placement_model['round_scores'] = rounds
            placement_model['round_cell_counts'] = round_cell_counts
        if _ranked_check:
            placement_model.update(objective_tiers=[(name, terms) for name, terms, _ in tier_list],
                                   ranked_pools=ranked_pools, ranked_constants=ranked_constants,
                                   ranked_eligible=ranked_eligible, coverage_deficits=sorted(coverage_deficits))
        return placement_model
    from .score import run_protection, saved_draft, saved_rota_score, saved_round_source, selected_audience
    # Public scores use the saved rota's context; measure once and reuse the unchanged before score.
    before_data = canonical_order({**snapshot, **snapshot.get('score_context', {}), '_check_budget': control.check})
    context_changed = any(before_data.get(key) != data.get(key) for key in ('wishes', 'lead_balance', 'fairness_history'))
    # The current draft's quota/fairness audience excludes this run's selection until Apply records it.
    run_audience = selected_audience(before_data)
    before_validation = (protected_validation if keep_all and protected_validation is not None and not context_changed
                         and not run_audience else evaluate(saved_draft(before_data, applied=False) if run_audience
                                                            else before_data, explain_findings=False, _skip_rounds=True))
    scoring = snapshot.get('generation_defaults') or options.model_dump(mode='json')
    scoring_started = time.monotonic()
    before_score = saved_rota_score(before_data, before_validation, scoring, applied=False)
    # Two proposal scores remain, in addition to the validation/summary allowance measured above.
    control.reserve_seconds += 2 * validation_reserve(data, time.monotonic() - scoring_started) / 3
    if not feasibility_only:
        from packages.contracts.schemas import GenerationOptions
        from .solver_resume import SEMANTIC_PREPARATION_KEYS
        from .score import publication_baseline
        publication_stability = publication_baseline(before_data) is not None
        footer_options = GenerationOptions.model_validate(scoring)
        score_model, footer_components, footer_assigned = model, components, any_assignment
        # A new seat can reserve other duties on the saved rota even with identical settings.
        saved_places = place_shifts and any(trainee_place_ordinal(p['definition']['rule'])
            and trainee_place_placement(p, footer_options.allocation_order) == 'weighted' for p in order_rules)
        if (saved_places or context_changed or run_protection(data) or footer_options.scoring != options.scoring
                or footer_options.allocation_order != options.allocation_order
                or footer_options.balance_measure != options.balance_measure):
            # Footer settings/history can differ from the search objective; record them without changing its model.
            # Run selection and search freezes constrain the search only; the footer scores the saved draft.
            score_model = model.clone()
            begin_score_program(score_model, score_variable_start)
            footer_data = {key: value for key, value in saved_draft(data).items()
                           if not key.startswith('_') or key in SEMANTIC_PREPARATION_KEYS}
            footer_data.update(snapshot.get('score_context', {}))
            footer_data.update(generation_options=footer_options.model_dump(mode='json'),
                _score_options=footer_options.model_dump(mode='json'),
                _allocation_strengths=footer_options.scoring.strengths.model_dump(), _check_budget=control.check,
                _supervision_commitments=data['_supervision_commitments'])
            try:
                footer_components, _, footer_assigned = compile_components(
                    score_model, footer_data, footer_options, stability=publication_stability,
                    saved_source=saved_round_source(before_data, scoring))
            except (ScorePrecisionError, PairLimitBudgetExceeded):
                footer_components = None
        if run_audience and footer_components is not None:
            def proposal_changes():
                # An empty edit must keep every attendee. With those people fixed, translate
                # the original flags and links once to check times, segments and counted pairs.
                differences = []
                for shift in shifts:
                    sid = shift['id']
                    if sid not in editable:
                        continue
                    control.check()
                    old = {p['person_id']: p for p in shift['participants']}
                    if any((sid, pid) not in choices for pid in old):
                        return 1
                    differences.extend(1 - choices[sid, pid] if pid in old else choices[sid, pid]
                                       for pid in by_shift[sid])
                    counted = counted_shifts.get(sid)
                    if counted:
                        trainees, caps, _ = counted
                        if sum(pid in old for pid in trainees) > sum(cap for pid, cap in caps.items() if pid in old):
                            return 1
                    pairs, overtime, leads = {}, {}, {}
                    for pid, seat in old.items():
                        if protects_existing(data, shift, seat):
                            continue
                        key = (sid, pid)
                        for field, variables, flags in (('overtime', overtime_choices, overtime),
                                                        ('team_lead', lead_vars, leads)):
                            if key in variables:
                                flags[key] = bool(seat.get(field))
                                differences.append(1 - variables[key] if flags[key] else variables[key])
                        supervisor = seat.get('supervisor_person_id')
                        for other, pair in pairs_by_trainee.get(key, {}).items():
                            if other != supervisor:
                                differences.append(pair)
                            elif participants[key].get('supervisor_person_id') != supervisor:
                                # Without this explicit pair the translated booking loses its link.
                                pairs[key] = supervisor
                                differences.append(1 - pair)
                    _, added, removed = _translate_participants(data, shift, old, participants,
                                                               pairs, overtime, leads, counted)
                    if added or removed:
                        return 1
                return footer_math.temporary('positive', [sum(differences)])

            # Only the reporting program selects between the draft and the applied audience.
            # Record current + changed * (proposed - current) without adding search variables.
            footer_math = ScoreModel(score_model)
            changed = proposal_changes()

            def saved_value(proposed, current):
                return {**footer_math.temporary('mul', [changed, proposed - current]), 'offset': current}

            for name, (loss, present) in footer_components.items():
                current = before_score['components'][name]['value']
                current_loss = round((1 - current) * SCORE_SCALE) if current is not None else 0
                footer_components[name] = saved_value(loss, current_loss), saved_value(present, int(current is not None))
        if footer_components is not None:
            score_program = finish_score_program(score_model,
                {name: pair for name, pair in footer_components.items()
                 if name != 'stability' or publication_stability}, footer_assigned)
            if score_program is not None:
                score_program['has_sessions'] = any(s['id'] in focus for s in shifts)
                score_program['publication_stability'] = publication_stability
                if run_audience:
                    score_program['scoped_edits'] = True
    return {
        'result': result,
        'data': data,
        'selected': selected,
        'editable': editable,
        'tolerated': tolerated,
        'gap_before': gap_before,
        'live_coverage': live_coverage,
        'score_program': score_program,
        'by_shift': by_shift,
        'decisions': decisions,
        'counted_shifts': counted_shifts,
        'objectives': objectives,
        'objective_order': objective_order,
        'components': components,
        'score_variable_start': score_variable_start,
        'score_constraint_start': score_constraint_start,
        'score_constraint_end': score_constraint_end,
        'evidence': evidence,
        'shortages': shortages,
        'original_validation': original_validation,
        'protected_conflicts': protected_conflicts,
        'locked_staffing': locked_staffing,
        'score_baseline': score_baseline,
        'before_data': before_data,
        'context_changed': context_changed,
        'before_score': before_score,
        'scoring': scoring,
        **placement_model,
        'diagnostic_objectives': diagnostic_objectives,
        'round_pools': list(round_pools.values()),
        'ranked_pools': list(ranked_pools.values()),
        'ranked_constants': ranked_constants,
        'ranked_eligible': [[tier, list(pool), people] for (tier, pool), people in sorted(
            ranked_eligible.items(), key=repr)],
        'coverage_deficits': sorted(coverage_deficits),
        'coverage_floor_rows': coverage_floor_rows,
        'repair_shortfalls': repair_shortfalls,
    }


def set_diagnostic_mode(prepared, enabled):
    """Switch only the permitted shortfalls; assignments and safety ceilings keep the same model."""
    for index, maximum in prepared['diagnostic_domains'].items():
        domain = prepared['model'].proto.variables[index].domain
        domain.clear()
        domain.extend([0, maximum if enabled else 0])
    order, objectives = prepared['objective_order'], prepared['objectives']
    diagnostic_objectives = prepared['diagnostic_objectives']
    if diagnostic_objectives:
        index = order.index('coverage') + 1
        end = index + len(diagnostic_objectives) if order[index] in diagnostic_objectives else index
        order[index:end] = list(diagnostic_objectives) if enabled else []
        objectives[index:end] = list(diagnostic_objectives.values()) if enabled else []
        previous, current = (OBJECTIVE_BOUNDARY, DIAGNOSTIC_BOUNDARY) if enabled else (DIAGNOSTIC_BOUNDARY, OBJECTIVE_BOUNDARY)
        prepared['result']['optimality_boundary'] = prepared['result']['optimality_boundary'].replace(previous, current)
    prepared['result']['diagnostic_proposal'] = enabled
    if enabled:
        prepared['result']['diagnostic_objective_order'] = list(order)
    else:
        prepared['result'].pop('diagnostic_objective_order', None)


def _translate_participants(data, shift, people, participants, pairs, overtime, leads, counted):
    """Materialize attendance and its assignment details for both checkpoint and final edits."""
    sid = shift['id']
    old = {p['person_id']: p for p in shift['participants']}
    named = {}
    if counted:
        trainees, caps, _ = counted
        selected = set(people)
        room = {pid: cap for pid, cap in sorted(caps.items()) if pid in selected}
        waiting = []
        for pid in trainees:
            if pid not in selected:
                continue
            current = old.get(pid, {}).get('supervisor_person_id')
            if room.get(current, 0) > 0:
                named[pid] = current
                room[current] -= 1
            else:
                waiting.append(pid)
        for pid in waiting:
            supervisor = max(room, key=lambda pid: (room[pid], pid))
            named[pid] = supervisor
            room[supervisor] -= 1

    proposed, additions = [], []
    for pid in people:
        original = old.get(pid)
        if original is not None and protects_existing(data, shift, original):
            proposed.append(old.pop(pid))
            continue
        key = (sid, pid)
        participant = dict(participants[key])
        if key in overtime:
            participant['overtime'] = bool(overtime[key])
        if pair := named.get(pid) or pairs.get(key):
            participant['supervisor_person_id'] = pair
        if key in leads:
            participant['team_lead'] = bool(leads[key])
        same = original and all(original.get(k) == participant.get(k) for k in
            ('start', 'end', 'participation', 'overtime', 'supervisor_person_id')) and (
            bool(original.get('team_lead')) == bool(participant.get('team_lead')))
        same = same and (original.get('segments') or []) == (participant.get('segments') or [])
        if same:
            proposed.append(old.pop(pid))
        else:
            proposed.append(participant)
            additions.append(participant)
    return proposed, additions, old


def checkpoint_assignments(prepared, values):
    return [[sid, pid] for (sid, pid), variable in sorted(prepared['choices'].items())
            if sid in prepared['selected'] and values[variable.index]]


def checkpoint_candidate(snapshot, prepared, values, assignments):
    pairs = {(sid, pid): supervisor for (sid, pid, supervisor), variable in sorted(prepared['pairings'].items())
             if values[variable.index]}
    overtime, leads = ({key: values[variable.index] for key, variable in prepared[field].items()}
                       for field in ('overtime_choices', 'lead_vars'))
    people = defaultdict(list)
    for sid, pid in assignments:
        people[sid].append(pid)
    additions, removals = [], []
    for shift in prepared['data']['shifts']:
        sid = shift['id']
        if sid not in prepared['editable']:
            continue
        _, added, removed = _translate_participants(prepared['data'], shift, people[sid],
            prepared['participants'], pairs, overtime, leads, prepared['counted_shifts'].get(sid))
        additions.extend({'shift_id': sid, 'participant': participant} for participant in added)
        removals.extend({'shift_id': sid, 'assignment_id': participant['id'], 'person_id': pid}
                        for pid, participant in removed.items())
    return {'status': 'candidate_with_gaps', 'checkpointed': True,
            'input_fingerprint': snapshot['fingerprint'], 'algorithm_version': COMPILER_VERSION,
            'additions': additions, 'removals': removals,
            'checkpoint_assignments': assignments, **scope_receipt(snapshot)}


def domain_contains(domain, value):
    return type(value) is int and any(domain[i] <= value <= domain[i + 1] for i in range(0, len(domain), 2))


def valid_decision_prefix(model, hint, size, *, check=None):
    if not isinstance(hint, (list, tuple)) or len(hint) != size:
        return False
    for index, value in enumerate(hint):
        if check is not None and index % 1000 == 0:
            check()
        if not domain_contains(model.proto.variables[index].domain, value):
            return False
    return True


def _generate(snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
              deterministic=False, _on_model=None, _on_objectives=None, resume_state=None, checkpoint=None,
              _diagnostic_continuation=False, _candidate_evidence=None, recovering_checkpoint=False,
              _prepared_cache=None):
    from .solver_resume import (checkpoint_strict_conflict, in_memory_preparation_key, _checked_resume_key, prepared_state,
                                restore, decompress_state, has_active_personal_scope)
    def check_resume():
        # Stop must restore an incumbent for score completion; cancellation must avoid decoding it.
        if control.cancelled():
            raise Cancelled()
        control.poll()
        control.check_stop_grace()
    check_resume()
    # Frozen rules must be compatible before advice expansion or any checkpoint can be trusted.
    from .input_manifest import duty_authority_changes, live_safety_scope_inputs, quota_advice_inputs
    checked = {'policies': [], **snapshot, '_check_budget': check_resume if resume_state else control.check}
    issues = compatibility_issues(checked)

    def prepare():
        return _prepare(snapshot, time_budget_seconds, workers, control, options, feasibility_only,
                        diagnostic_proposal, deterministic, _on_model, _on_objectives, _diagnostic_continuation,
                        _candidate_evidence, issues)

    if issues:
        return prepare(), None
    advice = quota_advice_inputs(checked)
    prepared_key = (resume_state or {}).get('key')
    overlay = (resume_state or {}).get('checkpoint') or {}
    resume_state = decompress_state(resume_state, check=check_resume)
    check_resume()
    key = _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal, advice=advice)
    check_resume()
    prepared = None
    restore_key = key
    personal_scope = bool(resume_state) and has_active_personal_scope(snapshot)
    # A separate personal checkpoint must supply its own identity. Flat states have only one key.
    checkpoint_key = overlay.get('key', None if personal_scope and overlay else prepared_key)
    if prepared_key == checkpoint_key and _on_model is None and _on_objectives is None:
        if prepared_key and prepared_key != key and (personal_scope or resume_state.get('model')):
            restore_key = _checked_resume_key(snapshot, options, feasibility_only, diagnostic_proposal,
                                              legacy=True, advice=advice)
        prepared = restore(resume_state, restore_key, check=check_resume)
        # An older key can still match after a live selector overlay disappears.
        if prepared is not None and live_safety_scope_inputs(prepared['data']) != live_safety_scope_inputs(snapshot):
            prepared = None
        # Recheck only the relevant part of older private inputs, including a reverted
        # type change or qualification that the saved precheck saw but its key omitted.
        if prepared is not None:
            saved = prepared['data']
            if any(saved.get(k) != snapshot.get(k) for k in ('_series_write_types', '_duty_capabilities', '_duty_categories')):
                prior = {**checked, '_series_write_types': saved.get('_series_write_types'),
                         '_duty_categories': saved.get('_duty_categories', snapshot.get('categories', {})),
                         '_duty_capabilities': saved.get('_duty_capabilities', snapshot.get('capabilities', {}))}
                if quota_advice_inputs(prior) != advice or duty_authority_changes(prior) != duty_authority_changes(checked):
                    prepared = None
    # A rejected model invalidates its entire checkpoint, even when an old key omitted
    # the changed authority. A model-less checkpoint can still identify its placements.
    if personal_scope and prepared is None:
        matching_keys = prepared_key and prepared_key == checkpoint_key == restore_key
        if resume_state.get('model') or not matching_keys:
            resume_state = None
    check_resume()
    memory_key = None
    if (_prepared_cache is not None and prepared is None and checkpoint is None and feasibility_only
            and not diagnostic_proposal and not _diagnostic_continuation and _on_model is None and _on_objectives is None):
        memory_key = in_memory_preparation_key(snapshot, options, feasibility_only, diagnostic_proposal, key=key)
        if memory_key is None:
            _prepared_cache.clear()
        elif (kept := _prepared_cache.get(memory_key)) is not None:
            prepared = _reuse_preparation(kept, control, check_resume)
        else:
            # A different input, setting, compiler, solver or tenant never reuses an older preparation.
            _prepared_cache.clear()
    reused = prepared is not None
    if prepared is None:
        prepared = prepare()
        if 'status' in prepared:
            return prepared, None
        if memory_key is not None:
            _keep_preparation(_prepared_cache, memory_key, prepared, control)
        if checkpoint is not None:
            control.phase('checkpoint_preparation')
        state = prepared_state(key, prepared) if checkpoint is not None else {'key': key, 'hint': []}
        if resume_state and resume_state.get('checkpoint_assignments'):
            state['checkpoint_assignments'] = resume_state['checkpoint_assignments']
        state['search_elapsed_seconds'] = control.search_spent
        if checkpoint is not None:
            checkpoint(state)
            control.phase('preparation')
    else:
        state = dict(resume_state) if resume_state is not None else {'key': key, 'hint': []}
        issues = prepared['result'].get('precheck_issues', [])
        for findings, classification in ((prepared['result'].get('issues', []), 'protected'),
                (prepared['result'].get('outside_scope_issues', []), 'outside_scope'),
                (prepared['shortages'], 'unresolved')):
            issues = precheck_issues(findings, classification, previous=issues)
        control.context['precheck_issues'] = issues
    diagnostic_proposal = diagnostic_proposal or bool(state.get('diagnostic_proposal'))
    set_diagnostic_mode(prepared, diagnostic_proposal)
    control.context['diagnostic_proposal'] = diagnostic_proposal
    state['diagnostic_proposal'] = diagnostic_proposal
    # The durable copy is already stored; callbacks only need changing hints and the final validated result.
    state.pop('model', None)
    state.pop('prepared', None)
    resume_state = None
    check_resume()
    prepared['result'] = copy.deepcopy(prepared['result'])
    conflict = checkpoint_strict_conflict(state, key, snapshot['fingerprint'])
    if conflict is None:
        state.pop('strict_conflict', None)
    else:
        prepared['result']['conflict'] = conflict
        prepared['result']['diagnostics'] = [*prepared['shortages'], conflict]
    check_resume()
    prepared['result']['preparation_reused'] = reused
    prepared['result']['effective_options'] = options.model_dump(mode='json')
    prepared['result']['solver_workers'] = workers
    prepared['data']['generation_options'] = options.model_dump(mode='json')
    prepared['data']['_check_budget'] = control.check
    prepared['before_data']['_check_budget'] = control.check

    def saved_assignment_pairs():
        return {tuple(pair) for pair in (state.get('checkpoint_assignments') or ())
                if isinstance(pair, (list, tuple)) and len(pair) == 2
                and all(isinstance(value, str) for value in pair)}

    def saved_assignment_choices(pairs):
        # Fixed bookings can share a constant index. Leave those and all derived choices to the model.
        return {prepared['choices'][pair].index: int(pair in pairs)
                for pair in sorted(prepared['decisions']) if pair[0] in prepared['selected']}

    def hint_saved_assignments(pairs):
        if not pairs:
            return
        model = prepared['model']
        solution_hint = model.proto.solution_hint
        hints = dict(zip(solution_hint.vars, solution_hint.values))
        hints.update(saved_assignment_choices(pairs))
        model.clear_hints()
        solution_hint = model.proto.solution_hint
        solution_hint.vars.extend(hints.keys())
        solution_hint.values.extend(hints.values())

    hint = state.get('hint', [])
    has_solution = state.get('has_solution', bool(hint))
    saved_pairs = saved_assignment_pairs() if not has_solution else set()
    saved_staffing = saved_pairs if not (feasibility_only or diagnostic_proposal) else set()
    needs_repair = bool(saved_staffing) and (
        not saved_staffing.isdisjoint(prepared['decisions'])
        or bool(prepared['repair_shortfalls']) and not saved_staffing.isdisjoint(prepared['choices'])
    )
    # A lease retry first tries to complete the exact saved placement, even if a previous attempt rebuilt its model.
    checkpoint_fixations = (saved_assignment_choices(saved_pairs)
                            if saved_pairs and (recovering_checkpoint or not needs_repair) else None)
    if needs_repair:
        hint_saved_assignments(saved_staffing)

    last_checkpoint = last_values = saved_hint = None
    confirmed = state.get('confirmed')
    if confirmed is None and state.get('provisional') is False and state.get('result'):
        confirmed = {name: state.get(name) for name in ('hint', 'has_solution', 'provisional', 'checkpoint_assignments', 'result')}
    confirmed_values = None

    def flush_incumbent():
        nonlocal last_checkpoint, saved_hint
        current = (state.get('hint'), state.get('provisional'), confirmed)
        if last_values is not None and current != saved_hint:
            state['search_elapsed_seconds'] = control.timings()['search_seconds']
            state['result'] = checkpoint_candidate(snapshot, prepared, last_values, state['checkpoint_assignments'])
            if confirmed is not None:
                if 'result' not in confirmed:
                    confirmed['result'] = (state['result'] if not state['provisional'] else
                                           checkpoint_candidate(snapshot, prepared, confirmed_values,
                                                                confirmed['checkpoint_assignments']))
                if state['provisional']:
                    state['confirmed'] = confirmed
                else:
                    state.pop('confirmed', None)
            checkpoint(state)
            last_checkpoint = time.monotonic()
            saved_hint = current

    def keep_hint(values):
        nonlocal last_values, confirmed, confirmed_values
        # Score arithmetic is completed outside the search budget before a proposal is validated.
        hint = values[:prepared['score_variable_start']]
        previously_provisional = state.get('provisional') is not False
        provisional = control.checkpoint_provisional and (previously_provisional or state.get('hint') != hint)
        state['hint'] = hint
        state['has_solution'] = True
        state['provisional'] = provisional
        state['checkpoint_assignments'] = checkpoint_assignments(prepared, values)
        last_values = values
        if not provisional and (confirmed is None or confirmed['hint'] != hint):
            confirmed = {'hint': hint, 'has_solution': True, 'provisional': False,
                         'checkpoint_assignments': state['checkpoint_assignments']}
            confirmed_values = values
        if (last_checkpoint is None or (previously_provisional and not provisional)
                or time.monotonic() - last_checkpoint >= CHECKPOINT_INTERVAL_SECONDS):
            flush_incumbent()

    if checkpoint is not None:
        control.checkpoint_solution = keep_hint
        control.flush_checkpoint_solution = flush_incumbent
    try:
        result = _search(snapshot, time_budget_seconds, workers, control, options, feasibility_only,
                         diagnostic_proposal, deterministic, hint=hint, has_solution=has_solution,
                         checkpoint_fixations=checkpoint_fixations,
                         hint_verified=state.get('provisional') is False,
                         confirmed_hint=(confirmed or {}).get('hint'),
                         saved_staffing=saved_staffing,
                         record_strict_attempts=(options.on_conflict == 'report' and not feasibility_only
                                                 and not diagnostic_proposal and not _diagnostic_continuation), **prepared)
    finally:
        if memory_key is not None and control.full_model_witness:
            # A found schedule is written into the prepared rota. Only an unsolved preparation is reused.
            _prepared_cache.clear()
    if result['status'] == 'requirements_conflict' and checkpoint is not None and not _diagnostic_continuation:
        # A stopped strict proof keeps its prepared model and explanation so
        # "Continue anyway" can switch to diagnostic mode without rebuilding.
        checkpoint({**state, 'strict_conflict': result.get('conflict'),
                    'search_elapsed_seconds': control.search_spent})
    if (result['status'] == 'requirements_conflict' and _diagnostic_continuation and not feasibility_only and not diagnostic_proposal
            and prepared['diagnostic_domains']):
        diagnostic_budget = max(0, time_budget_seconds - result.get('_deterministic_search_seconds', 0))
        set_diagnostic_mode(prepared, True)
        control.context['diagnostic_proposal'] = True
        prepared['result']['preparation_reused'] = True
        prepared['result']['diagnostic_continued'] = True
        if result.get('conflict'):
            prepared['result']['conflict'] = result['conflict']
            prepared['result']['diagnostics'] = result['diagnostics']
            state['strict_conflict'] = result['conflict']
        prepared['model'].clear_hints()
        state.update(diagnostic_proposal=True, hint=[], has_solution=False)
        state.pop('provisional', None)
        state.pop('result', None)
        state.pop('confirmed', None)
        control.full_model_witness = False
        confirmed = confirmed_values = None
        last_checkpoint = last_values = saved_hint = None
        hint_saved_assignments(saved_assignment_pairs())
        if checkpoint is not None:
            checkpoint(state)
        result = _search(snapshot, diagnostic_budget, workers, control, options, feasibility_only,
                         True, deterministic, hint=[], has_solution=False, **prepared)
    if checkpoint is not None and (control.stopped or result['status'] in {'translation_error', 'model_invalid'}):
        flush_incumbent()
    result.pop('_deterministic_search_seconds', None)
    return result, state if checkpoint is not None else None


def _keep_preparation(cache, key, prepared, control):
    """Keep one clean preparation: the search narrows, bounds and hints the live model in place."""
    cache.clear()
    cache[key] = {'prepared': dict(prepared), 'model': prepared['model'].clone(),
                  'result': copy.deepcopy(prepared['result']), 'reserve_seconds': control.reserve_seconds}


def _reuse_preparation(kept, control, check):
    """The kept preparation with its model restored in place, so every prepared variable still refers to it."""
    check()
    prepared = dict(kept['prepared'])
    model = prepared['model']
    model.proto.copy_from(kept['model'].proto)
    model.rebuild_constant_map()
    prepared['result'] = copy.deepcopy(kept['result'])
    control.reserve_seconds = kept['reserve_seconds']
    control.preparation_reused = True
    check()
    return prepared


def _search(snapshot, time_budget_seconds, workers, control, options, feasibility_only, diagnostic_proposal,
            deterministic, *, hint, has_solution, result, data, selected, editable, tolerated, gap_before, choices, pairings,
            overtime_choices, lead_vars, participants, by_shift, decisions, counted_shifts, objectives, objective_order,
            components, score_variable_start, score_constraint_start, score_constraint_end, evidence, shortages,
            original_validation, protected_conflicts, locked_staffing, score_baseline, before_data, context_changed,
            before_score, scoring, model, live_coverage, diagnostic_domains, diagnostic_objectives,
            coverage_floor_rows, repair_shortfalls, round_pools, coverage_deficits, ranked_pools=(), ranked_constants=None,
            ranked_eligible=(), record_strict_attempts=False, score_program=None,
            hint_verified=False, confirmed_hint=None, checkpoint_fixations=None, saved_staffing=()):
    from .cp_sat_score import SCORE_SCALE
    from .score import publication_baseline, saved_rota_score, selected_audience
    if not deterministic:
        # Install the bounded search budget before proposal validation can poll a stopped continuation.
        control.search_budget = time_budget_seconds
        control.poll()
    in_scope, issues_where, kept_finding = _proposal_checks(data, selected, tolerated, gap_before, editable=editable)
    shifts = [shift for shift in data['shifts'] if not inactive(shift)]
    from packages.contracts.schemas import AutoscheduleAnimationSettings
    animation = AutoscheduleAnimationSettings.model_validate(snapshot.get('autoschedule_animation', {}))
    # Published context stays in the constraint model, never in the draft's live preview.
    focus = set(snapshot['focus_ids'])
    control.live_solutions({pair: variable for pair, variable in choices.items() if pair[0] in focus},
        {(s['id'], p['person_id']) for s in shifts if s['id'] in focus for p in s['participants']},
        live_coverage, animation.max_updates_per_second)
    if ((publication_baseline(before_data) is not None) != ((score_program or {}).get('publication_stability') is True)
            or selected_audience(before_data) and (score_program or {}).get('scoped_edits') is not True):
        score_program = None
    control.score_program, control.score_options = (score_program
        if control.has_progress or control.target_score is not None else None), scoring
    from .fairness import goal_groups, goal_people
    fair_share_active = any(goal_people(data, p)['who'] for group in goal_groups(data) for p in group)
    started = control.started
    prepared = time.monotonic()
    control.phase('search')
    # A stopped continuation may still finish checking the decisions already saved.
    control.context.update(prepared_sessions=len(shifts), total_sessions=len(shifts))
    control.stage('preparing', **({'best_score': None} if control.has_progress
        and not isinstance((score_program or {}).get('goal_cost_checks'), list) else {}))
    result['model_size'] = {'variables': len(model.proto.variables), 'constraints': len(model.proto.constraints)}
    # A feasibility search has one stage; only the required-cover repair orders more.
    names = ['feasibility'] if feasibility_only and len(objectives) == 1 else objective_order
    control.context.update(time_limit_seconds=time_budget_seconds if deterministic else control.search_budget, search_started_seconds=prepared - control.started,
                           objective_names=names)
    # The search clock: wall seconds, or (deterministic) the work CP-SAT reports, summed over the solves so far.
    spent = [0.0]
    clock = (lambda: spent[0]) if deterministic else time.monotonic
    def new_solver(deficits=False):
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = workers
        if deterministic:
            solver.parameters.random_seed = 1
        # Keep default probing: OR-Tools 9.15 can falsely reject feasible fairness arithmetic at level 0.
        # Retain the other measured presolve limits.
        solver.parameters.symmetry_level = 0
        solver.parameters.max_presolve_iterations = 1
        solver.parameters.find_big_linear_overlap = False
        if deficits:
            # Coverage and rule breaches are deficits whose best is usually 0: the core-based worker reaches it
            # 5-10x sooner than the LP worker (it rarely proves a best above 0; the plateau stop ends those).
            solver.parameters.subsolvers.append('core')
        return solver

    def set_solve_budget(solver, budget):
        if deterministic:
            # Work units decide; the wall-clock limit only guards against a runaway.
            solver.parameters.max_deterministic_time = budget
            budget = 60 + 20 * budget
        solver.parameters.max_time_in_seconds = budget

    solver = new_solver()
    deadline = clock() + time_budget_seconds if deterministic else None
    remaining_search = (lambda: deadline - clock()) if deterministic else control.remaining
    values, outcome, status, incumbent = None, {}, cp_model.UNKNOWN, []
    managed_search = not (deterministic or feasibility_only)
    managed_strict_search = managed_search and not diagnostic_proposal
    if record_strict_attempts:
        control.phase_timings['strict_probe_attempts'] = []

    def available_search():
        if control.stopped:
            return 0
        return remaining_search()

    def search_extended(extension_after):
        control.check()
        open_search = control.search_open()
        if open_search and control.search_budget > extension_after:
            return True
        if control.close_search is None:
            return False
        control.close_search(extension_after if open_search else float('inf'), control.search_spent)
        control.check()
        return control.search_open() and control.search_budget > extension_after
    strict_constraint_count = len(model.proto.constraints)
    strict_rounds = not feasibility_only and any(name.startswith('weekly_round:') for name in objective_order)
    quantity_tier = names.index('weekly_staffing') if 'weekly_staffing' in names else None
    source_tiers = {t for t, name in enumerate(names)
                    if name in ('requested_cover_at_source', 'requested_work_at_source')}
    quantity_fixed = False
    ranked_start = next((t for t, name in enumerate(names) if name.startswith('ranked_')), None)
    # Each shortfall is held where the proven earlier priorities left it before work is shared out: weekly requests
    # first, otherwise the first ranked turn stage (ranked_turns._prove holds the same deficits one by one).
    request_start = min(source_tiers, default=quantity_tier if quantity_tier is not None else ranked_start)
    ranked_fixed = False
    warning_keys = set()

    def solver_warning(tier, kind, message):
        key = (names[tier], tier, kind)
        if key in warning_keys:
            return
        warning_keys.add(key)
        result.setdefault('warnings', []).append(message)

    def block_later_tiers():
        nonlocal coverage_gate_blocked
        coverage_gate_blocked = True
        coverage_tier = next((index for index, name in enumerate(names) if name == 'coverage'), None)
        if coverage_tier is None:
            return
        skipped = []
        for blocked in range(coverage_tier + 1, len(names)):
            if blocked in outcome and outcome[blocked].get('search_status') != 'NOT_RUN':
                continue
            skipped.append(names[blocked])
            flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[blocked]))
            value = (flat.offset + sum(coefficient * incumbent[variable.index]
                                      for variable, coefficient in zip(flat.vars, flat.coeffs))
                     if incumbent else None)
            outcome[blocked] = {'tier': blocked, 'name': names[blocked],
                               'value': value, 'proven_optimal': False,
                               'stopped_without_improvement': False, 'search_status': 'NOT_RUN'}
        if skipped and not any(warning.startswith('Skipped later stages after')
                               for warning in result.get('warnings', ())):
            result.setdefault('warnings', []).append(
                f"Skipped later stages after {stage_label(names[coverage_tier])}: "
                f"{', '.join(skipped)} were not run because coverage was not proven.")

    def constrain_shortfalls(candidate_model):
        # The seed must carry actual coverage shortfalls even if the next search times out.
        # Fill credits share each target across tiers, and fill costs are bounds until optimized.
        # Leave both free so the fill objectives can choose the credits and minimize their costs.
        for index, gaps in repair_shortfalls.items():
            control.check()
            candidate_model.add_max_equality(candidate_model.get_int_var_from_proto_index(index), [0, *gaps])

    def complete_score(fixations, *, measure_shortfalls=False):
        """Evaluate derived score variables at fixed coverage decisions, keeping a valid full-model hint."""
        control.check()
        completed = model.clone()
        completed.clear_objective()
        completed.clear_hints()
        if measure_shortfalls:
            constrain_shortfalls(completed)
        for offset, (index, value) in enumerate(fixations):
            if offset % 1000 == 0:
                control.check()
            domain = completed.proto.variables[index].domain
            if not domain_contains(domain, value):
                return None, cp_model.INFEASIBLE
            if len(domain) != 2 or domain[0] != domain[1]:
                domain.clear()
                domain.extend([value, value])
        # control.solve enforces diagnostic_seconds across completions, separately from search minutes.
        budget = options.diagnostic_seconds
        evaluator = new_solver()
        evaluator.parameters.num_workers = 1
        set_solve_budget(evaluator, budget)
        # Completion has its own finite allowance; every accepted candidate still passes canonical validation.
        control.phase('validation')
        try:
            completion_status = control.solve(evaluator, completed, None)
        finally:
            control.phase('search')
        if deterministic:
            spent[0] += control.last_solve_deterministic_time
        if completion_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            control.full_model_witness = True
        return evaluator, completion_status

    def keep_incumbent(solution=None):
        """Read the solution and hint all of it, so the next objective starts from a complete, valid schedule.
        A partial or stale hint (one that breaks the previous objective's bound) left each objective searching
        for any solution for minutes, so the plateau stop never started."""
        solution = solver.response_proto.solution if solution is None else solution
        found = [{key: solution[x.index] for key, x in sorted(variables.items())}
                 for variables in (choices, pairings, overtime_choices, lead_vars)]
        incumbent[:] = solution
        model.clear_hints()
        hint = model.proto.solution_hint
        hint.vars.extend(range(len(incumbent)))
        hint.values.extend(incumbent)
        if control.checkpoint_solution is not None:
            control.checkpoint_solution(incumbent.copy())
        return found

    compiled_score_complete = True
    split_coverage = True
    if has_solution or (checkpoint_fixations is not None and not control.stopped):
        if has_solution and (not isinstance(hint, (list, tuple)) or len(hint) != score_variable_start):
            return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN',
                    'message': 'The saved solution no longer satisfies its prepared model.'}
        if available_search() <= 0:
            control.stage('scoring')
        evaluator, completion_status = complete_score(
            enumerate(hint) if has_solution else sorted(checkpoint_fixations.items()),
            measure_shortfalls=not has_solution and bool(saved_staffing))
        if completion_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            solver = evaluator
            values, pairs, overtime_values, lead_values = keep_incumbent()
        elif (completion_status == cp_model.UNKNOWN and control.stopped and has_solution and
              (hint_verified or valid_decision_prefix(model, confirmed_hint, score_variable_start, check=control.check))):
            values, pairs, overtime_values, lead_values = keep_incumbent(hint if hint_verified else confirmed_hint)
            compiled_score_complete = False
        elif completion_status == cp_model.INFEASIBLE:
            if has_solution:
                return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN',
                        'message': 'The saved solution no longer satisfies its prepared model.'}
            # Rebuilt assignment pairs can still seed repair or broader search after their fixations are released.
        elif completion_status == cp_model.UNKNOWN and control.search_open():
            # Use the remaining search budget on the full model. A coverage-only solve would
            # need another completion after the bounded attempt to finish the saved assignments.
            split_coverage = False
        else:
            return {**result, 'status': 'model_invalid' if completion_status == cp_model.MODEL_INVALID else
                    'unknown_time_limit' if feasibility_only else 'needs_more_time', 'weighted_status': 'UNKNOWN',
                    'candidate_evidence': evidence}

    if (values is None and saved_staffing and not saved_staffing.isdisjoint(choices)
            and available_search() > 0 and not control.clock_stop_due()):
        repair = model.clone()
        repair.clear_objective()
        repair.clear_hints()
        constrain_shortfalls(repair)
        variables = repair.proto.variables
        saved_duties = {sid for sid, _ in saved_staffing}
        for shift in shifts:
            control.check()
            sid = shift['id']
            if sid not in saved_duties:
                continue
            for pid in by_shift[sid]:
                pair = sid, pid
                if pair in decisions and not trainee_intervals(data, shift, participants[pair]):
                    domain = variables[choices[pair].index].domain
                    assigned = int(pair in saved_staffing)
                    domain.clear()
                    domain.extend([assigned, assigned])
        # Keep a share of the existing allowance for unrestricted search even if repair times out.
        budget = min(options.diagnostic_seconds, available_search() / 2)
        if budget > 0:
            repair_solver = new_solver()
            set_solve_budget(repair_solver, budget)
            control.stage('finding')
            repair_status = control.solve(repair_solver, repair, 'repair')
            if deterministic:
                spent[0] += control.last_solve_deterministic_time
            if repair_status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                # The restricted solve gives a full-model incumbent, never a global objective proof.
                solver, status = repair_solver, cp_model.FEASIBLE
                control.full_model_witness = True
                if control.first_solution_seconds is None:
                    control.first_solution_seconds = time.monotonic() - control.started
                values, pairs, overtime_values, lead_values = keep_incumbent()
        del repair, variables

    # Two passes over the priorities. The first searches a shortlist of candidates per duty (a few times its places,
    # spread so everyone gets a similar number of chances, always with whoever is there now and enough people with
    # each required skill or lead permission): the other choices are fixed to "not assigned", so presolve drops them
    # and the search works on a model the size of the rota rather than of people x duties. The second pass lets
    # every candidate back in and improves each priority from that schedule, never making an earlier one worse.
    # Every rule is in the model in both passes; the shortlist only narrows who the first pass may choose.
    shortlist_started = time.monotonic()
    # A completed incumbent goes straight to the full model or, after Stop, to validation.
    width = options.shortlist_width if values is None and not control.stopped and not strict_rounds else 0
    if width:
        control.phase('preparation')
    shortlist_shifts = sorted(shifts, key=lambda s: (aware(s['start']), s['id'])) if width else ()
    chances, shortlisted = defaultdict(int), {*snapshot.get('_greedy_placements', ()), *snapshot.get('_repair_hint', ())}
    for shift in shortlist_shifts:
        control.check()
        sid = shift['id']
        people = [pid for pid in by_shift[sid] if (sid, pid) in decisions]
        if not people:
            continue
        definition, start, end = effective_type_definition(data, shift), aware(shift['start']), aware(shift['end'])
        lead = leadership.summary(data, shift) or {}
        places = max([1] + [max(r['minimum'], r['target'] or 0) for r in definition['requirements']]) + lead.get('minimum', 0)
        present = {p['person_id'] for p in shift['participants']}
        people.sort(key=lambda pid: (pid not in present, chances[pid], zlib.crc32(f'{sid}:{pid}'.encode())))
        chosen = people[:width * places + 2]
        needs = [(clause['minimum'], lambda pid, c=clause['capability_id']: c in capabilities_for(data, pid, shift, start, end))
                 for r in definition['requirements'] for clause in r['capabilities']]
        if lead.get('minimum'):
            needs.append((lead['minimum'], lambda pid: lead_qualified(data, pid, shift, lead, start, end)))
        for minimum, able in needs:
            short = width * minimum - sum(map(able, chosen))
            chosen += [pid for pid in people if pid not in chosen and able(pid)][:max(0, short)]
        for pid in chosen:
            chances[pid] += 1
            shortlisted.add((sid, pid))
    left_out = {}
    if width:
        for index, key in enumerate(sorted(decisions - shortlisted)):
            if index % 1000 == 0:
                control.check()
            left_out[choices[key].index] = choices[key].domain.flattened_intervals()
    shortlisted_at = time.monotonic()
    control.phase_timings['shortlist_preparation_seconds'] = (
        control.phase_timings.get('shortlist_preparation_seconds', 0) + (shortlisted_at - shortlist_started))
    control.phase('search')
    control.context['search_started_seconds'] = shortlisted_at - control.started

    def narrow(on):
        variables = model.proto.variables
        for offset, (index, domain) in enumerate(sorted(left_out.items())):
            if offset % 1000 == 0:
                control.check()
            target = variables[index].domain
            target.clear()
            target.extend([0, 0] if on else domain)

    def floor():
        """The objective's least possible value from the variables' full domains (0 for a sum of penalties)."""
        objective, variables = model.proto.objective, model.proto.variables
        low = int(objective.offset)
        for ref, coefficient in zip(objective.vars, objective.coeffs):
            index = ref if ref >= 0 else -ref - 1
            domain = left_out.get(index) or list(variables[index].domain)  # the proto field has no negative indexing
            lo, hi = (domain[0], domain[-1]) if ref >= 0 else (-domain[-1], -domain[0])
            low += min(coefficient * lo, coefficient * hi)
        return low

    def current():
        """The objective's value for the schedule in hand."""
        objective = model.proto.objective
        return int(objective.offset) + sum(c * (incumbent[r] if r >= 0 else -incumbent[-r - 1])
                                      for r, c in zip(objective.vars, objective.coeffs))

    def fix(flag, value):
        model.proto.variables[flag.index].domain.clear()
        model.proto.variables[flag.index].domain.extend([value, value])
        # Bound switches are bookkeeping, not assignment decisions. Keep the
        # complete incumbent hint consistent when a bound is added or retired.
        if incumbent:
            hint = model.proto.solution_hint
            if flag.index == len(incumbent):
                incumbent.append(value)
                hint.vars.append(flag.index)
                hint.values.append(value)
            else:
                incumbent[flag.index] = value
                hint.values[flag.index] = value
    bounds = defaultdict(list)  # tier -> the switches of the bounds that keep it at its best so far

    def bound(tier, objective, value):
        """Keep this priority at `value` or better from now on (replacing its earlier bound)."""
        for flag in bounds.pop(tier, []):
            fix(flag, 0)
        flag = model.new_bool_var(f'priority_bound:{tier}')
        fix(flag, 1)
        model.add(objective <= value).only_enforce_if(flag)
        bounds[tier].append(flag)

    # A constant objective still needs a hard-feasibility solve before any
    # incumbent or optimality receipt exists (for example an empty locked rota).
    searched = [tier for tier, penalties in enumerate(objectives) if penalties or feasibility_only] or [0]
    if names[searched[0]].startswith('fill:'):
        searched.insert(0, 0)  # Establish a feasible incumbent before spending optional fill time.
    if control.stopped and values is not None:
        searched = []
    fill_budget = None
    fill_budget_total = control.search_budget
    fill_spent = 0
    first_round_share = options.first_round_fill_time_share
    coverage_gate_blocked = False
    fill_tiers_present = any(name.startswith('fill:') for name in names)
    if fill_tiers_present:
        fill_budget = available_search() * options.fill_tier_time_share

    def extend_fill_budget(allocated_budget):
        nonlocal fill_budget, pass_fill_start, fill_budget_total
        if fill_budget is not None and managed_search and allocated_budget > fill_budget_total:
            fill_extension = (allocated_budget - fill_budget_total) * options.fill_tier_time_share
            fill_budget += fill_extension
            if pass_fill_start is not None:
                pass_fill_start += fill_extension * (0.5 if shortlist else 1)
            fill_budget_total = allocated_budget

    for shortlist in [True, False] if left_out and values is None else [False]:
        if control.stopped or coverage_gate_blocked:
            break
        narrow(shortlist)
        if values is None:
            status = cp_model.UNKNOWN
        pending_tiers = deque(searched)
        exhausted = None
        pass_fill_start = None
        pass_fill_spent = 0
        while pending_tiers or exhausted is not None:
            control.check()
            if not control.search_open():
                break
            if exhausted is not None:
                first_deferred, extension_after = exhausted
                extension_after = max(extension_after, control.search_spent)
                if not pending_tiers or control.search_budget > extension_after:
                    if not search_extended(extension_after):
                        break
                    exhausted = None
                    coverage_gate_blocked = False
                    pending_tiers = deque(t for t in searched if t >= first_deferred)
            tier = pending_tiers.popleft()
            coverage_tier = next((index for index, name in enumerate(names) if name == 'coverage'), None)
            if (values is not None and coverage_tier is not None and tier > coverage_tier and coverage_tier in searched
                    and not outcome.get(coverage_tier, {}).get('proven_optimal')):
                if shortlist:
                    break
                block_later_tiers()
                break
            if (tier == request_start or quantity_tier is not None and tier > quantity_tier and not quantity_fixed
                    or ranked_start is not None and tier >= ranked_start and not ranked_fixed):
                if not all(outcome.get(t, {}).get('proven_optimal') for t in searched if t < tier):
                    if managed_search and exhausted is not None:
                        pending_tiers.clear()
                        continue  # Wait for Add time at the earliest unfinished tier.
                    break
            if tier == request_start:
                # Match independent validation. A tied seat-minute or quota
                # total cannot move a shortfall to another interval or person.
                if incumbent:
                    for index in sorted(set(coverage_deficits).union(diagnostic_domains)):
                        control.check()
                        model.add(model.get_int_var_from_proto_index(index) <= incumbent[index])
            if quantity_tier is not None and tier > quantity_tier and not quantity_fixed:
                # The source schedule is a witness of requested volume, never a
                # hard destination. Keep actual work in each pool, releasing the
                # temporary bounds before choosing first, second and later places.
                for pool in round_pools:
                    model.add(sum(pool) == sum(incumbent[x.index] for x in pool))
                for t in source_tiers:
                    for flag in bounds.pop(t, []):
                        fix(flag, 0)
                quantity_fixed = True
            if ranked_start is not None and tier >= ranked_start and not ranked_fixed:
                # Earlier priorities, all proven, chose how many counted places each pool has.
                # Hold each pool's total so a tier or turn changes who takes a place, never how many.
                for pool in ranked_pools:
                    model.add(sum(pool) == sum(incumbent[x.index] for x in pool))
                ranked_fixed = True
            if outcome.get(tier, {}).get('proven_optimal'):
                if tier not in bounds:  # dropped while an earlier priority improved, which it survived unchanged
                    bound(tier, sum(objectives[tier]), outcome[tier]['value'])
                continue  # proven for every candidate already
            if not shortlist and values is not None:
                # Widening improves each priority in order as the priorities say: a later one may give way (its
                # bound is dropped and set again when its turn comes), an earlier one never does.
                for later in [t for t in bounds if t > tier]:
                    for flag in bounds.pop(later):
                        fix(flag, 0)
            objective = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[tier]))
            model.minimize(objective)
            allocated_budget = control.search_budget
            extend_fill_budget(allocated_budget)
            is_fill = names[tier].startswith('fill:')
            if is_fill and values is not None and (options.fill_tier_time_share == 0
                    or fill_budget is not None and fill_budget - fill_spent <= 0):
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                 'proven_optimal': False, 'stopped_without_improvement': False,
                                 'search_status': 'NOT_RUN'}
                if not shortlist and managed_search and options.fill_tier_time_share:
                    exhausted = exhausted or (tier, allocated_budget)
                continue
            if values is not None:
                bound(tier, objective, current())
            if values is not None and current() <= floor():
                best = round(current())
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best, 'proven_optimal': True,
                                 'stopped_without_improvement': False}
                bound(tier, objective, best)
                continue
            control.check()
            remaining = available_search()
            if exhausted is not None and control.search_budget > max(exhausted[1], control.search_spent):
                continue  # A control poll during setup found more time for an earlier tier.
            if remaining <= 0:
                if not control.search_open():
                    break
                control.mark_stop('time_limit')
                if shortlist or not managed_search:
                    break
                exhausted = exhausted or (tier, control.search_budget)
                pending_tiers.clear()
                continue
            allocated_budget = control.search_budget
            extend_fill_budget(allocated_budget)
            # Every priority left in this pass gets a fair share of the time, so the last ones are always reached;
            # time a priority does not need (a proven optimum, no better schedule for a while) goes to the rest.
            open_tiers = [t for t in searched if not outcome.get(t, {}).get('proven_optimal')]
            share = remaining / (sum(1 for t in open_tiers if t >= tier) + (len(open_tiers) if shortlist else 0))
            # Coverage and rule breaches are deficits whose best is usually 0: the core-based worker reaches it
            # 5-10x sooner. The wall-clock shortlist pays one cold start; deterministic work budgets
            # and the full-candidate pass retain the core/portfolio fallback.
            deficit = names[tier] in {'coverage', 'desired_coverage', 'rules'}
            diagnostic_desired = diagnostic_proposal and names[tier] == 'desired_coverage'
            limit = (remaining * (.5 if shortlist else 1)
                     if names[tier] in {'coverage', 'desired_coverage'} or values is None else share)
            if names[tier] == 'desired_coverage' and fill_budget is not None:
                limit = min(limit, max(0, remaining - max(0, fill_budget - fill_spent)))
            if is_fill:
                if fill_budget is None:
                    fill_budget = remaining * options.fill_tier_time_share
                fill_remaining = max(0, fill_budget - fill_spent)
                fill_ahead = [names[t] for t in open_tiers if t >= tier and names[t].startswith('fill:')]
                fill_count = len(fill_ahead)
                open_fill = fill_count
                if shortlist:
                    open_fill += sum(names[t].startswith('fill:') for t in open_tiers)
                even_limit = min(limit, fill_remaining / open_fill)
                if first_round_share:
                    # Leave non-fill stages their share of the time still available in this pass.
                    fair_fill_allowance = share * fill_count
                    if pass_fill_start is None:
                        pass_fill_start = min(fair_fill_allowance, fill_budget * 0.5 if shortlist else fill_remaining)
                    pass_fill_remaining = max(0, pass_fill_start - pass_fill_spent)
                    pass_cap = min(pass_fill_remaining, fill_remaining, fair_fill_allowance)
                    first_ahead = sum(name.startswith(FIRST_TRAINEE_STAGE_PREFIX) for name in fill_ahead)
                    if names[tier].startswith(FIRST_TRAINEE_STAGE_PREFIX):
                        limit = min(pass_cap, max(even_limit, pass_cap / fill_count, pass_cap * first_round_share))
                    elif first_ahead:
                        # Anchor the reserve so earlier stages cannot erode the time set aside for first places.
                        reserve = min(pass_fill_remaining, pass_fill_start * (1 - (1 - first_round_share) ** first_ahead))
                        limit = min(even_limit, (pass_fill_remaining - reserve) / (fill_count - first_ahead))
                    else:
                        limit = min(even_limit, pass_cap)
                else:
                    limit = even_limit
                if limit <= 0 and values is not None:
                    outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                     'proven_optimal': False, 'stopped_without_improvement': False,
                                     'search_status': 'NOT_RUN'}
                    if not shortlist and managed_search and options.fill_tier_time_share:
                        exhausted = exhausted or (tier, allocated_budget)
                    continue  # The incumbent bound above preserves this tier while quality uses the reserve.
            # Reallocate extensions in tier order and preserve the configured fill share.
            extend_slice = exhausted is None and not is_fill and not (
                names[tier] == 'desired_coverage' and fill_budget is not None and options.fill_tier_time_share)
            strict_attempt = record_strict_attempts and values is None
            first_candidate_wall = managed_strict_search and values is None
            protected = remaining - limit
            until = clock() + limit
            attempted = False
            short_slice = False
            trials = ([True] if shortlist and not deterministic else [True, False]) if deficit and values is None else [deficit]
            while trials:
                core = trials.pop(0)
                trial_solver = new_solver(core)
                split_core = core and values is None and (not shortlist or deterministic)
                budget = max(0, limit / 2 if split_core else until - clock())
                # A diagnostic required-cover hint can leave all desired seats empty. Presolve the
                # desired search under the required-cover bound even when the hint is complete.
                trial_solver.parameters.cp_model_presolve = shortlist or values is None or diagnostic_desired
                control.context.update(tier=tier, candidates='shortlist' if shortlist else 'all')
                control.stage("finding" if values is None else "improving", tier=tier)
                # Give diagnostic desired cover its allocated slice so the inherited hint cannot trigger a plateau.
                control.stall_seconds = (None if feasibility_only or deterministic or names[tier] == 'coverage' or diagnostic_desired
                                         else options.stop_without_improvement_seconds or None)
                # Widen the provisional shortlist on its ordinary plateau. Spend the fairness extension
                # comparing every eligible candidate, not polishing an artificially restricted audience.
                control.fairness_plateau = fair_share_active and names[tier] == 'weighted' and not shortlist and not feasibility_only and not deterministic
                control.fairness_stall_seconds = options.fairness_plateau_seconds
                control.fairness_loss = components['fairness'][0] if control.fairness_plateau and 'fairness' in components else None
                search_model = model
                # The joint witness must already satisfy the full model when projection starts its Stop grace.
                if (split_coverage and components and names[tier] in {'coverage', 'desired_coverage'}
                        and '_group_witness_population' not in snapshot):
                    # Only total, derived score arithmetic is omitted; every hard constraint remains in this clone.
                    control.check()
                    search_model = model.clone()
                    for index in range(score_constraint_start, score_constraint_end):
                        if index % 1000 == 0:
                            control.check()
                        constraint = search_model.proto.constraints[index]
                        constraint.copy_from(type(constraint)())
                if first_candidate_wall:
                    # Recheck at admission so setup and operator extensions do not change the reserved remainder.
                    budget = available_search() - protected - (limit / 2 if split_core else 0)
                    if budget <= 0:
                        break
                set_solve_budget(trial_solver, budget)
                # Native initialization/termination can exceed its requested time limit. Once a full-model
                # incumbent exists, do not spend the final-check reserve on an improvement slice shorter than
                # the largest observed time to a first incumbent. This estimate includes initial search.
                if (values is not None and not deterministic
                        and min(budget, control.remaining(control.reserve_seconds)) < control.incumbent_latency_seconds):
                    if control.search_open():
                        control.mark_stop('time_limit')
                        short_slice = True
                    status = cp_model.UNKNOWN
                    break
                solver = trial_solver
                attempted = True
                solve_started = clock()
                if strict_attempt:
                    attempt_started = time.monotonic() if deterministic else control.search_spent
                control.checkpoint_provisional = search_model is not model
                control.extend_search_slice = extend_slice
                try:
                    status = control.solve(solver, search_model, tier)
                finally:
                    control.extend_search_slice = True
                    control.checkpoint_provisional = False
                if strict_attempt:
                    attempt_ended = time.monotonic() if deterministic else control.search_spent
                    control.phase_timings['strict_probe_attempts'] = [
                        *control.phase_timings['strict_probe_attempts'],
                        {'candidates': control.context['candidates'], 'core': core,
                         'seconds': attempt_ended - attempt_started, 'status': solver.status_name(status),
                         **({'stop_reason': control.last_search_stop_reason} if control.last_search_stop_reason else {})}]
                if deterministic:
                    spent[0] += control.last_solve_deterministic_time
                if names[tier] == 'coverage' and values is not None and status in (cp_model.UNKNOWN, cp_model.INFEASIBLE):
                    break
                if is_fill:
                    fill_elapsed = max(0, clock() - solve_started)
                    fill_spent += fill_elapsed
                    pass_fill_spent += fill_elapsed
                if status == cp_model.MODEL_INVALID:
                    return {**result, 'status': 'model_invalid', 'weighted_status': 'UNKNOWN', 'optimality_proven': False}
                if search_model is not model and status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    solution = solver.response_proto.solution
                    evaluator, completion_status = complete_score(
                        (index, solution[index]) for index in range(score_variable_start))
                    if completion_status == cp_model.INFEASIBLE:
                        return {**result, 'status': 'translation_error', 'weighted_status': 'UNKNOWN', 'optimality_proven': False,
                                'message': 'A coverage candidate could not be evaluated by the compiled score.'}
                    if completion_status == cp_model.MODEL_INVALID:
                        return {**result, 'status': 'model_invalid', 'weighted_status': 'UNKNOWN', 'optimality_proven': False}
                    if completion_status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                        status = completion_status
                        if values is None:
                            # A saved decision hint can resume; more search cannot replenish completion time.
                            return {**result, 'status': 'unknown_time_limit' if feasibility_only else 'needs_more_time',
                                    'candidate_evidence': evidence}
                    else:
                        solver = evaluator
                    del evaluator  # Do not retain a second solver reference across later trials.
                if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                    control.full_model_witness = True
                if status != cp_model.UNKNOWN or values is not None:
                    break
                if (managed_search and not shortlist and not trials and control.last_search_budget is not None
                        and search_extended(max(control.last_search_budget, control.search_spent + protected))):
                    # A bounded confirmation cannot use a later extension. Offer that time to unrestricted search.
                    until = clock() + available_search() - protected
                    trials.append(False)
            feasible = status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
            if not feasible:
                if values is None:
                    break
                best = round(current())
                proven = names[tier] == 'coverage' and status != cp_model.INFEASIBLE and best <= floor()
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best,
                                 'proven_optimal': proven, 'stopped_without_improvement': False,
                                 'search_status': solver.status_name(status) if attempted else 'NOT_RUN'}
                if status == cp_model.INFEASIBLE:
                    # The incumbent satisfies this tier's bound; infeasibility cannot be a proof.
                    outcome[tier]['solver_inconsistency'] = True
                    if names[tier] == 'weighted' and fair_share_active and not shortlist:
                        control.mark_stop('failed')
                    solver_warning(tier, 'infeasible_incumbent',
                        f'Solver inconsistency in {stage_label(names[tier])}: search reported INFEASIBLE despite a '
                        'feasible incumbent. The attempt kept the incumbent and provided no optimality proof.')
            elif not compiled_score_complete:
                # The kept coverage incumbent has a deficit value even without compiled score values.
                outcome = {t: row for t, row in outcome.items() if t < tier}
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': round(current()),
                                 'proven_optimal': False, 'stopped_without_improvement': control.stalled,
                                 'search_status': solver.status_name(status)}
                break
            else:
                values, pairs, overtime_values, lead_values = keep_incumbent()
                best = round(current())
                for t, row in outcome.items():
                    if quantity_fixed and t in source_tiers:
                        continue  # This row describes the source witness, not the final desired coverage.
                    now = solver.value(sum(objectives[t]))
                    if now != row['value']:
                        row.update(value=now, proven_optimal=False)
                # Coverage at its floor stays proven even when the operator stopped the search.
                proven = status == cp_model.OPTIMAL and not shortlist or best <= floor() and (
                    not control.stopped or names[tier] == 'coverage')
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': best, 'proven_optimal': proven,
                                 'stopped_without_improvement': control.stalled, 'search_status': solver.status_name(status)}
            if attempted and control.fairness_plateau:
                outcome[tier]['search'] = control.last_search
                if outcome[tier].get('solver_inconsistency'):
                    outcome[tier]['search'] = {**control.last_search, 'stop_reason': 'failed'}
            if feasibility_only and not pending_tiers:
                break
            remaining = available_search()
            stop_reason = control.last_search_stop_reason if attempted else None
            used_budget = allocated_budget
            if attempted and extend_slice and control.last_search_budget is not None:
                used_budget = max(used_budget, control.last_search_budget)
            inconsistent_exhaustion = status == cp_model.INFEASIBLE and managed_search and (
                control.search_spent >= used_budget)
            if inconsistent_exhaustion:
                control.mark_stop('time_limit')
            timed_out = short_slice or inconsistent_exhaustion or (
                status in (cp_model.UNKNOWN, cp_model.FEASIBLE)
                and (stop_reason in {'time_limit', 'slice_limit'} or stop_reason is None and remaining <= 0))
            if not shortlist and managed_search and timed_out and not proven:
                # Keep the earliest unfinished priority while later tiers use this allocation.
                exhausted = exhausted or (tier, used_budget)
            if names[tier] == 'coverage' and not proven and (not feasible or pending_tiers):
                if not shortlist or not feasible and not timed_out:
                    coverage_gate_blocked = True
                pending_tiers.clear()
            elif feasible or (status in (cp_model.UNKNOWN, cp_model.INFEASIBLE)
                             and compiled_score_complete and remaining > 0):
                bound(tier, objective, objective_bound(best, 0))
            else:
                pending_tiers.clear()
        if shortlist and values is None and status == cp_model.INFEASIBLE:
            # Only the full candidate model can establish a conflict, even if Stop prevents widening.
            status = cp_model.UNKNOWN
    if (values is None and status in (cp_model.UNKNOWN, cp_model.INFEASIBLE)
            and any(name == 'coverage' for name in names)):
        block_later_tiers()
        coverage_gate_blocked = False
    if coverage_gate_blocked:
        block_later_tiers()
    if feasibility_only and len(objectives) > 1 and values is not None:
        # The required-cover repair's trainee places: every stage has a receipt, and an unfinished one is no optimum.
        for tier in searched:
            if tier not in outcome:
                flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum(objectives[tier]))
                outcome[tier] = {'tier': tier, 'name': names[tier], 'proven_optimal': False,
                                 'stopped_without_improvement': False, 'search_status': 'NOT_RUN',
                                 'value': flat.offset + sum(coefficient * incumbent[variable.index]
                                                            for variable, coefficient in zip(flat.vars, flat.coeffs))}
        if not all(outcome[tier]['proven_optimal'] for tier in searched) and control.stop_reason == 'optimal':
            control.stop_reason = 'time_limit'
    if values is not None and compiled_score_complete:  # only complete score values can prove objective bounds
        for tier, penalties in enumerate(objectives):
            if (not penalties and not feasibility_only and outcome.get(tier, {}).get('search_status') != 'NOT_RUN'
                    and all(t in outcome for t in searched if t < tier)):
                outcome[tier] = {'tier': tier, 'name': names[tier], 'value': 0, 'proven_optimal': True}
    # Source tiers prove the amount of requested work before redistribution.
    # They are not bounds on, or measures of, the final selected destinations.
    tiers = [outcome[tier] for tier in sorted(outcome)]
    desired_row = next((row for row in tiers if row['name'] == 'desired_coverage'), None)
    if values is not None and desired_row and desired_row['value']:
        reason = ('This shortfall is proven unavoidable at the preceding priorities under the hard constraints.'
                  if desired_row['proven_optimal'] else
                  'Search stopped without further improvement; this shortfall was not proved unavoidable.'
                  if desired_row['stopped_without_improvement'] else
                  'Search ended without proving this shortfall unavoidable.')
        result.setdefault('warnings', []).append(
            f"Desired cover remains short by {desired_row['value']} seat-minutes. {reason}")
    result['_deterministic_search_seconds'] = spent[0] if deterministic else 0
    solved = time.monotonic()
    control.phase('validation')
    control.stall_seconds = None  # a conflict explanation runs to its own budget
    weighted_row = next((row for row in tiers if row['name'] == 'weighted'), None)
    result['weighted_status'] = ('UNKNOWN' if coverage_gate_blocked else
                                 'OPTIMAL' if weighted_row and weighted_row['proven_optimal']
                                 and all(row['proven_optimal'] for row in tiers) else
                                 'FEASIBLE' if values is not None else
                                 'INFEASIBLE' if status == cp_model.INFEASIBLE else 'UNKNOWN')
    if control.stopped and values is not None and result['weighted_status'] == 'UNKNOWN':
        result['solver_status'] = 'FEASIBLE'
    result.update(objectives=tiers, phase_timings={'preparation_seconds': prepared - started,
                  'search_seconds': solved - prepared}, candidate_evidence=evidence)
    if fair_share_active and not feasibility_only and values is not None:
        from .solver_diagnostics import fair_share_search_notice
        result['fair_share_search'], notice = fair_share_search_notice(
            weighted_row, options.fairness_plateau_seconds, result['weighted_status'])
        if notice:
            result.setdefault('warnings', []).append(notice)
    if values is None and status == cp_model.INFEASIBLE and not result.get('conflict'):
        control.phase('diagnostic')
        from .solver_diagnostics import explain_conflict
        # Restore the full candidate domains and exclude search-only objective fixations from the proof.
        narrow(False)
        strict_model = model.clone()
        for constraint in list(strict_model.proto.constraints)[strict_constraint_count:]:
            constraint.copy_from(type(constraint)())
        explanation = explain_conflict(strict_model, data, control, options.diagnostic_seconds)
        control.phase('validation')
        result.update(conflict=explanation, diagnostics=[*shortages, explanation], diagnostics_complete=False)
        result['phase_timings']['diagnostic_seconds'] = explanation['elapsed_seconds']
        if explanation['implementation_error']:
            return {**result, 'status': 'translation_error', 'message': explanation['message'], 'optimality_proven': False}
    if values is None:
        return {**result, 'status': 'requirements_conflict' if status == cp_model.INFEASIBLE else
                'model_invalid' if status == cp_model.MODEL_INVALID else 'unknown_time_limit' if feasibility_only else 'needs_more_time'}
    chosen_pairs = {(s, person): supervisor for (s, person, supervisor), chosen in sorted(pairs.items()) if chosen}

    original_findings = None
    for shift in shifts:
        control.check()
        sid = shift['id']
        if sid not in editable:
            continue
        people = [pid for pid in by_shift[sid] if values[sid, pid]]
        proposed, additions, old = _translate_participants(data, shift, people, participants, chosen_pairs,
            overtime_values, lead_values, counted_shifts.get(sid))
        result['additions'].extend({'shift_id': sid, 'participant': p, **duty_labels(data, shift)} for p in additions)
        if old and original_findings is None:
            original_findings = defaultdict(list)
            for f in finding_observations(original_validation or evaluate({**snapshot, '_check_budget': control.check}, explain_findings=False, _skip_rounds=True)):
                if f['severity'] == 'error' and f.get('person_id'):
                    original_findings[f['person_id']].append(f)
        result['removals'].extend({'shift_id': sid, 'assignment_id': p['id'], 'person_id': pid,
            'start': p['start'], 'end': p['end'], 'reason': '; '.join(dict.fromkeys(
                f['message'] for f in original_findings[pid]
                if f.get('shift_id') == sid or f.get('start') and f.get('end') and overlaps(
                    aware(p['start']), aware(p['end']), aware(f['start']), aware(f['end'])))) or 'Rebalanced automatic proposal',
            **duty_labels(data, shift)} for pid, p in old.items())
        shift['participants'] = proposed
    control.stage("validating")
    data.pop('_policy_applies_cache', None)
    data.pop('_line_index_cache', None)
    if hasattr(data, '_fair_share_measurement_cache'):
        del data._fair_share_measurement_cache
    data.pop('_workload_matches_cache', None)
    data.pop('_supervision_commitments', None)
    for key in ('_candidate_evidence_cache', '_candidate_evidence_policy_source', '_policy_name_static',
                '_qualification_cache', '_qualification_evidence_cache', '_qualification_failures_cache',
                '_participation_cache', '_series_candidate_cache', '_candidate_absence_cache'):
        data.pop(key, None)
    scoped_cover_gaps = []

    def record_cover_gap(finding, _, key):
        scoped_cover_gaps.append({**finding, '_scoped_cover_key': key})

    round_proof = None
    if strict_rounds:
        last_round = max(t for t, name in enumerate(names) if name.startswith('weekly_round:'))
        rounds_proven = all(outcome.get(t, {}).get('proven_optimal') for t in range(last_round + 1))
        if not rounds_proven:
            return {**result, 'status': 'unknown_time_limit' if feasibility_only else 'needs_more_time',
                    'additions': [], 'removals': [], 'optimality_proven': False,
                    'message': 'Strict weekly trainee rounds remain unverified. More search time is needed.'}
        round_proof = {row['name']: -row['value'] for row in tiers if row['name'].startswith('weekly_round:')}
<<<<<<< HEAD
    launch = {**snapshot, 'generation_options': data['generation_options']}
    original = snapshot.get('_allocation_round_source') or launch
    validation = evaluate({**data, '_on_scoped_cover_gap': record_cover_gap, '_round_baseline': snapshot},
                          _round_proof=round_proof, _skip_rounds=feasibility_only, allocation_round_source=original)
=======
    ranked_proof = None
    if ranked_start is not None:
        last_ranked = max(t for t, name in enumerate(names) if name.startswith('ranked_'))
        if not all(outcome.get(t, {}).get('proven_optimal') for t in range(last_ranked + 1)):
            return {**result, 'status': 'needs_more_time', 'additions': [], 'removals': [], 'optimality_proven': False,
                    'message': 'Ranked fair turns remain unverified. More search time is needed.'}
        ranked_proof = {'values': {**(ranked_constants or {}), **{row['name']: row['value'] for row in tiers
                                                                  if row['name'].startswith('ranked_')}},
                        'eligible': {(tier, tuple(pool)): people for tier, pool, people in ranked_eligible}}
    validation = evaluate({**data, '_on_scoped_cover_gap': record_cover_gap, '_round_baseline': snapshot},
                          _round_proof=round_proof, _ranked_proof=ranked_proof, _skip_rounds=feasibility_only)
>>>>>>> f9dbd4f79 (Schedule, prove and review ranked fair turns behind the writes switch)
    control.check()
    result['phase_timings']['validation_seconds'] = time.monotonic() - solved
    workspace_id = (data.get('workspace') or {}).get('id')
    context_ids = {s['id'] for s in shifts if s['id'] not in editable and s.get('workspace_id') and workspace_id
                   and s['workspace_id'] != workspace_id}
    for finding in validation.get('findings', []):
        if finding.get('shift_id') in context_ids:
            finding['context'] = True
            month = aware(next(s for s in shifts if s['id'] == finding['shift_id'])['start']).astimezone(
                ZoneInfo(data['organisation']['timezone'])).strftime('%B')
            finding['message'] = f'{month} (context, fixed): {finding["message"]}'
    result['validation'] = validation
    if strict_rounds:
        from .weekly_rounds import blocking_breach
        if blocking_breach(validation):
            return {**result, 'status': 'invalid_inputs', 'additions': [], 'removals': [],
                    'optimality_proven': False, 'message': 'Resolve the mandatory safety findings before scheduling.'}
    coverage_row = next((row for row in tiers if row['name'] == 'coverage'), None)
    if coverage_row is not None:
        validator_deficit = _required_coverage_deficit({**validation, '_coverage_floor_rows': coverage_floor_rows,
                                                        '_scoped_cover_gaps': scoped_cover_gaps})
        if validator_deficit != coverage_row['value']:
            coverage_tier = next(index for index, row in enumerate(tiers) if row is coverage_row)
            coverage_row['solver_inconsistency'] = True
            coverage_row['proven_optimal'] = False
            solver_warning(coverage_tier, 'required_cover_mismatch',
                           f'Solver inconsistency in {stage_label(coverage_row["name"])}: validator required-cover '
                           f'deficit was {validator_deficit} seat-minutes, but the CP-SAT coverage stage reported '
                           f'{coverage_row["value"]}. The incumbent was kept; this stage has no optimality proof.')
    if strict_rounds and (coverage_row and coverage_row.get('solver_inconsistency')
                          or (validation.get('weekly_rounds') or {}).get('decision') not in ('proven', 'not_applicable')):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'The saved weekly allocation could not be verified.'}
    # The ranked proof was built on every earlier stage being optimal: a revoked cover stage, or a translated roster
    # whose order differs from the solved vector, leaves nothing proved. Unknown history stays a reviewable unknown.
    if ranked_proof is not None and (coverage_row and coverage_row.get('solver_inconsistency')
                                     or (validation.get('ranked_turns') or {}).get('reason') == 'changed_links'):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'The ranked fair turn order could not be verified.'}
    validation_observations = list(finding_observations(validation))
    if diagnostic_proposal:
        # A continuation is deliberately reviewable even when it breaks a
        # non-safety mandatory rule. Keep the canonical validation findings
        # (severity=error) and expose a compact, deduplicated break receipt.
        breaks = {}
        for finding in validation_observations:
            if finding.get('severity') != 'error' or kept_finding(finding):
                continue
            key = (finding.get('rule_id'), finding.get('shift_id'), finding.get('person_id'))
            breaks[key] = {'rule_id': finding.get('rule_id'), 'session_id': finding.get('shift_id'),
                           **({'person_id': finding['person_id']} if finding.get('person_id') else {})}
        result['breaks'] = list(breaks.values())

    locked_staffing_keys = {citation_finding_key(f) for f in locked_staffing}
    locked_supervision_keys = _locked_supervision_keys(locked_staffing)
    fixed_breaches = [
        {key: finding.get(key) for key in ('code', 'rule_id', 'person_id', 'shift_id', 'start', 'end', 'message')}
        for finding in validation_observations
        if finding['severity'] == 'error' and (
            citation_finding_key(finding) in locked_supervision_keys
            or (feasibility_only and kept_finding(finding)
                and citation_finding_key(finding) not in locked_staffing_keys))
    ]
    if fixed_breaches:
        result['fixed_breaches'] = fixed_breaches
        result['fixed_breach_count'] = len(fixed_breaches)
        result['message'] = (f'Feasible except {len(fixed_breaches)} fixed breaches outside auto-schedule control.')
    if protected_conflicts:
        result['issues'] = issues_where(validation, lambda f: f['severity'] == 'error' and in_scope(f) and kept_finding(f))
    if feasibility_only:
        # A strict probe reports unchanged fixed workload breaches but must still reject a locked coverage gap.
        blocking_validation = [f for f in validation_observations
                               if f['severity'] == 'error' and f.get('shift_id') not in context_ids
                               and (citation_finding_key(f) in locked_staffing_keys or not kept_finding(f))]
    else:
        blocking_validation = [f for f in validation_observations
                               if f['severity'] == 'error' and f.get('shift_id') not in context_ids]
    validation_ok = validation['valid'] or not blocking_validation
    result['optimality_proven'] = (not diagnostic_proposal and not feasibility_only and not locked_staffing
                                   and compiled_score_complete and validation_ok and len(tiers) == len(objectives) and all(t['proven_optimal'] for t in tiers))
    if _proposal_has_unexpected_errors(data, validation_observations, kept_finding, locked_supervision_keys,
                                       diagnostic_proposal):
        return {**result, 'status': 'translation_error', 'additions': [], 'removals': [],
                'optimality_proven': False, 'message': 'Solver and validation disagree; no changes can be applied.'}
    if (baseline := snapshot.get('_repair_baseline')) is not None:
        # Count both proposals' trainee places from their recorded links, so the caller compares like with like.
        place_rules = allocation_order_rules(data['policies'])
        focus_shifts = {s['id']: s for s in shifts if s['id'] in focus}
        before = {**data, 'shifts': [{**s, 'participants': baseline[s['id']]} if s['id'] in baseline else s
                                     for s in data['shifts']]}
        result['ranked_trainee_places'], result['ranked_trainee_places_improved'] = ranked_place_comparison(
            repair_place_counts(data, focus_shifts, place_rules, options, editable),
            repair_place_counts(before, {sid: s for s in before['shifts'] if (sid := s['id']) in focus_shifts},
                                place_rules, options, editable))
    control.validated_result = {**result,
        **({'warnings': result['warnings'].copy()} if 'warnings' in result else {}),
        'status': 'candidate_with_gaps' if diagnostic_proposal or not validation_ok else 'candidate_feasible',
        'first_solution_seconds': control.first_solution_seconds}
    if not feasibility_only:
        from .solver_diagnostics import explain_unmet_requirements
        result['allocation_diagnostics'] = explain_unmet_requirements(data, validation, tiers)
        control.validated_result['allocation_diagnostics'] = result['allocation_diagnostics']
        if result['allocation_diagnostics']:
            result.setdefault('warnings', []).extend(dict.fromkeys(row['message'] for row in result['allocation_diagnostics']))
            control.validated_result['warnings'] = result['warnings'].copy()
    if not feasibility_only:
        from .score import schedule_score
        result['objective_components'] = schedule_score(data, validation, options.model_dump(mode='json'),
            baseline=score_baseline, allocation_round_source=launch)['components']
        control.validated_result['objective_components'] = result['objective_components']
        def incumbent_value(expression):
            if isinstance(expression, int):
                return expression
            flat = cp_model.FlatIntExpr(expression)
            return flat.offset + sum(coefficient * incumbent[variable.index]
                                     for variable, coefficient in zip(flat.vars, flat.coeffs))
        result['compiled_component_values'] = {name: (round(1 - incumbent_value(loss) / SCORE_SCALE, 6)
                                                     if incumbent_value(present) else None)
                                                 for name, (loss, present) in components.items()} if compiled_score_complete else {}

    control.check()
    from .wish_reasons import declined_wishes
    result['declined_wishes'] = declined_wishes(data, validation, evidence, preferences_applied=not feasibility_only)
    control.validated_result['declined_wishes'] = result['declined_wishes']
    control.check()
    if not any(f['severity'] == 'error' and f['code'] not in _PERMITTED_DIAGNOSTIC_DEFICITS and not kept_finding(f)
               and citation_finding_key(f) not in locked_supervision_keys
               for f in validation_observations):
        control.phase('summary')
        control.stage('summarizing')
        from .solver_summary import summarise
        result['summary'] = summarise(data, validation, evidence, editable, diagnostics=result.get('diagnostics', []))
        result['summary'].update(replacement_summary(data, result['removals']))
        result['summary']['score_before'] = before_score
        if selected_audience(before_data) and not (result['additions'] or result['removals']):
            # Apply refuses an empty proposal, so the saved rota stays the current draft and its own audience.
            saved = {**before_score}
        else:
            after_data = {**before_data, 'shifts': data['shifts']}
            after_validation = evaluate(after_data, explain_findings=False, _skip_rounds=True) if context_changed else validation
            saved = saved_rota_score(after_data, after_validation, scoring)
        result['score_completed'] = compiled_score_complete
        result['summary']['score_saved'] = saved
        result['summary']['score'] = saved  # Compatibility alias for existing clients and stored-result readers.
        before_score = result['summary']['score_before']
        result['summary']['score_delta'] = (round(saved['uncapped_score'] - before_score['uncapped_score'], 1)
                                           if saved['uncapped_score'] is not None and before_score['uncapped_score'] is not None else None)
        existing = [p for s in before_data['shifts'] if s['id'] in before_data['focus_ids'] and not inactive(s)
                    for p in s['participants']]
        removed = {r['assignment_id'] for r in result['removals']}
        result['summary']['existing_assignments'] = len(existing)
        result['summary']['changes_kept'] = sum(p['id'] not in removed for p in existing)
    if fixed_breaches and result.get('summary'):
        result['summary']['fixed_breaches'] = fixed_breaches
        result['summary']['fixed_breach_count'] = len(fixed_breaches)
        result['summary']['message'] = result['message']
    ready_score = {} if compiled_score_complete else {'best_score': None}
    ready_validation = {'shared_validation_passed': validation_ok}
    result = {**result, 'status': 'candidate_feasible' if validation_ok else 'candidate_with_gaps',
              'first_solution_seconds': control.first_solution_seconds,
              'elapsed_seconds': time.monotonic() - control.started}
    if diagnostic_proposal or (locked_staffing and not validation_ok):
        result.update(status='candidate_with_gaps', optimality_proven=False,
                      message=(DIAGNOSTIC_PROPOSAL_MESSAGE if diagnostic_proposal else
                               'Locked sessions still have open places. The editable sessions have been scheduled; no locked assignments were changed.'))
    else:
        ready_validation['selected_scope_validation_passed'] = not any(
            f['severity'] == 'error' and in_scope(f) for f in validation_observations)
    control.validated_result = result
    if result.get('score_completed') and control.has_progress:
        from .score import progress_score
        if (live_score := progress_score(result['summary']['score_saved'])) is not None:
            control.publish_score(control.improvements_found, live_score, final=True)
    control.stage('ready', **ready_validation, **ready_score)
    return result

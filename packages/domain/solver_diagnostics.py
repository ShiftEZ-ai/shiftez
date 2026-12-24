"""Bounded assumption diagnosis on a copy of the already-built solver model."""
from .time import now as clock_now
import time

from ortools.sat.python import cp_model
from packages.contracts.schemas import (
    MAX_SUPERVISION_SPREAD_BLOCKERS,
    MAX_SUPERVISION_SPREAD_EXPLANATIONS,
)
from .solver_provenance import requirement, source_key
from .solver_capacity import capacity_core, arithmetic


def fair_share_search_notice(objective, seconds, status):
    """The result warning is rendered visibly by the existing auto-schedule result panel, including workload."""
    search = (objective or {}).get('search', {})
    receipt = {**search, 'plateau_seconds': seconds, 'status': status}
    if status == 'OPTIMAL':
        return {**receipt, 'stop_reason': 'optimal', 'fairness_improving': False}, None
    if objective is None:
        return {**receipt, 'stop_reason': 'not_reached'}, 'Fair share optimization was not reached within the search allowance.'
    if objective.get('solver_inconsistency'):
        return {**receipt, 'stop_reason': 'failed', 'fairness_improving': False}, None  # The stage already warns.
    if objective.get('stopped_without_improvement') and search.get('stop_reason', 'plateau') == 'plateau':
        return {**receipt, 'stop_reason': 'plateau', 'fairness_improving': False}, (
            'Search stopped on the ordinary plateau; '
            + ('A better distribution may still exist.' if search.get('fairness_penalty') is None else
               'fairness was fully satisfied.' if search['fairness_penalty'] == 0 else
               f'fairness made no further progress within its {seconds}-second window. A better distribution may still exist.'))
    if search.get('fairness_improving'):
        reason = 'an operator stopped the run' if search.get('stop_reason') == 'operator_stop' else 'the search time allowance ended'
        return receipt, f'Search stopped while fairness was still improving; {reason}.'
    if search.get('stop_reason') == 'operator_stop':
        return receipt, 'An operator stopped Fair share search; a better distribution may still exist.'
    if search.get('stop_reason') in {'time_limit', 'slice_limit'}:
        return receipt, 'Fair share search exhausted its time allowance; a better distribution may still exist.'
    return receipt, 'Fair share search ended before proving optimality; a better distribution may still exist.'


_SUPERVISION_OBSERVATION_CATEGORIES = {
    'SUPERVISOR_SCOPED_CAPACITY': 'capacity',
    'SUPERVISOR_CAPACITY': 'capacity',
    'SUPERVISION_RANK': 'eligibility',
    'SUPERVISION_GAP': 'supervision_rule',
    'UNAVAILABLE': 'unavailable',
    'EXTERNAL_ROTATION': 'unavailable',
    'CAPABILITY_GAP': 'eligibility',
    'MIN_REST': 'rest_or_overlap',
    'TIME_OVERLAP': 'rest_or_overlap',
}

_STRUCTURAL_BLOCKER_CATEGORIES = frozenset({
    'single_supervisor', 'fixed_assignment', 'eligibility', 'capacity', 'unavailable',
})

_ALLOWED_DETAIL_WITHIN = frozenset({'session', 'calendar_week'})
_ALLOWED_DETAIL_REASONS = frozenset({
    'imbalance', 'unpaired', 'unavoidable_gap', 'eligibility', 'capacity', 'no_eligible_supervisor',
})
_ALLOWED_DETAIL_INTS = (
    'trainees', 'supervisors', 'assigned', 'missing',
    'maximum', 'minimum', 'maximum_gap', 'expected_maximum', 'expected_minimum',
)


def _isolated_diagnostic_context(data):
    """Build an isolated read-only context with fresh local caches so caller snapshots are never mutated."""
    ctx = {k: v for k, v in data.items() if not k.startswith('_')}
    safety_inputs = data.get('_current_safety_scope_inputs')
    if isinstance(safety_inputs, dict):
        ctx['_current_safety_scope_inputs'] = {
            k: v for k, v in safety_inputs.items() if not k.startswith('_')
        }
    for cache_key in (
        '_categories_cache', '_capabilities_cache', '_policy_applies_cache',
        '_scope_interval_cache', '_scope_matches_cache', '_person_dates_cache',
        '_bucket_keys_cache', '_cover_trigger_cache', '_resolver_clock_cache',
        '_line_index_cache',
    ):
        ctx[cache_key] = {}
    return ctx


def _sanitize_spread_detail(detail):
    """Allowlist only safe numeric and structural fields; never forward free text or private notes."""
    if not isinstance(detail, dict):
        return {}
    safe = {}
    if detail.get('within') in _ALLOWED_DETAIL_WITHIN:
        safe['within'] = detail['within']
    if detail.get('reason') in _ALLOWED_DETAIL_REASONS:
        safe['reason'] = detail['reason']
    for key in _ALLOWED_DETAIL_INTS:
        val = detail.get(key)
        if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
            safe[key] = val
    for key in ('actual', 'expected'):
        mapping = detail.get(key)
        if isinstance(mapping, dict):
            safe[key] = {
                str(pid): int(count) for pid, count in mapping.items()
                if isinstance(count, int) and not isinstance(count, bool) and count >= 0
            }
    affected = detail.get('affected_shift_ids')
    if isinstance(affected, (list, tuple)):
        safe['affected_shift_ids'] = [str(sid) for sid in affected[:200] if isinstance(sid, str)]
    return safe


def _spread_tier_status(data, objectives, *, rule_id=None, severity=None, has_structural_blocker=False):
    """Determine truthful proof/configuration status for uneven supervision pairings without overclaiming."""
    objectives = list(objectives or ())
    policies_by_id = {p['id']: p for p in data.get('policies', ()) if isinstance(p, dict) and p.get('id')}
    policy = policies_by_id.get(rule_id) if rule_id else None
    is_spread_policy = bool(policy and ((policy.get('definition') or {}).get('rule') or {}).get('kind') == 'spread_evenly')
    tiebreak_option = (data.get('generation_options') or {}).get('supervision_spread_tiebreak')
    tiebreak_index = next((i for i, row in enumerate(objectives)
                           if row.get('name') == 'supervision_spread_tiebreak'), None)
    if tiebreak_index is not None:
        target_index = tiebreak_index
    elif is_spread_policy:
        policy_tier = 'coverage' if severity == 'error' else 'weighted'
        target_index = next((i for i, row in enumerate(objectives) if row.get('name') == policy_tier), None)
    elif objectives and tiebreak_option is not False and has_structural_blocker:
        target_index = len(objectives) - 1
    else:
        target_index = None
    if target_index is None:
        return 'not_configured', False, 'tiebreak_not_configured'
    pending = objectives[:target_index + 1]
    proven = all(
        row.get('proven_optimal') is True and row.get('search_status', 'OPTIMAL') == 'OPTIMAL'
        for row in pending
    )
    if proven:
        return 'unavailable', True, None
    incomplete = [row for row in pending
                  if not (row.get('proven_optimal') is True and row.get('search_status', 'OPTIMAL') == 'OPTIMAL')]
    stop_reasons = {
        reason
        for row in incomplete
        for reason in ((row.get('search') or {}).get('stop_reason'), row.get('stop_reason'))
        if reason
    }
    if 'operator_stop' in stop_reasons:
        return 'search_ended_early', False, 'search_operator_stop'
    if any(row.get('stopped_without_improvement') for row in incomplete) or 'plateau' in stop_reasons:
        return 'search_ended_early', False, 'search_plateau'
    if (stop_reasons & {'time_limit', 'slice_limit'}
            or any(row.get('search_status') in {'FEASIBLE', 'UNKNOWN'} for row in incomplete)):
        return 'search_ended_early', False, 'search_time_limit'
    return 'search_ended_early', False, 'search_ended_early'


def _shift_type_name(data, shift):
    if not shift:
        return None
    snap = shift.get('type_snapshot') or {}
    if snap.get('name'):
        return snap['name']
    typ = (data.get('types') or {}).get(shift.get('assignment_type_id')) or {}
    return typ.get('name')


def _shift_supervision_definition(data, shift):
    snap = (shift.get('type_snapshot') or {}).get('definition') or {}
    if snap.get('supervision'):
        return snap['supervision']
    typ = (data.get('types') or {}).get(shift.get('assignment_type_id')) or {}
    return (typ.get('definition') or {}).get('supervision')


def _coverage_supervisors_by_shift(validation):
    """Aggregate canonical per-shift supervisor pairing counts from validation coverage rows."""
    by_shift = {}
    for row in (validation or {}).get('coverage') or ():
        sid = row.get('shift_id')
        if not sid or not row.get('supervisors'):
            continue
        entry = by_shift.setdefault(sid, {})
        for sup in row['supervisors']:
            sup_id = sup.get('supervisor_person_id')
            if not sup_id:
                continue
            entry.setdefault(sup_id, set()).update(sup.get('trainee_ids') or ())
    return {sid: {sup_id: len(trainees) for sup_id, trainees in sorted(sups.items())}
            for sid, sups in by_shift.items()}


def _on_duty_supervisors(shift_id, shift, coverage_sups):
    """Return mapping of on-duty supervisor_id -> paired trainee count for a shift, or None if unavailable."""
    from .supervision_teams import session_supervision_summary

    if shift_id and shift_id in coverage_sups:
        return coverage_sups[shift_id]
    if shift is not None:
        summary = session_supervision_summary(shift.get('participants') or ())
        return {row['supervisor_person_id']: row['pairing_credit'] for row in summary['supervisors']}
    return None


def _supervision_spread_explanation(data, observations, objectives, *, shift_id, actual, detail,
                                    rule_id=None, start=None, end=None, severity=None,
                                    finding_code='SUPERVISION_LEVEL', shifts_by_id=None,
                                    coverage_sups=None, ctx=None):
    """Build one truthful, data-driven explanation for an uneven supervision pairing."""
    from .time import aware
    from .validation import (
        inactive, policy_applies, rotation_blocks, supervision_capacity,
        supervision_opportunity, unavailability_overlaps,
    )

    shifts_by_id = shifts_by_id or {}
    coverage_sups = coverage_sups or {}
    safe_detail = _sanitize_spread_detail(detail)
    scope = 'calendar_week' if safe_detail.get('within') == 'calendar_week' else 'session'
    shift = shifts_by_id.get(shift_id) if scope == 'session' and shift_id else None
    affected_ids = list(safe_detail.get('affected_shift_ids') or ()) if scope == 'calendar_week' else ([shift_id] if shift_id else [])
    affected_shifts = [shifts_by_id[sid] for sid in affected_ids if sid in shifts_by_id and not inactive(shifts_by_id[sid])]
    shifts_to_check = [shift] if shift is not None else affected_shifts

    blockers = []
    seen_blockers = set()

    def add_blocker(code, category, message, *, person_id=None, blocker_rule_id=None, leave=None):
        key = (code, person_id, blocker_rule_id)
        if key in seen_blockers:
            return
        seen_blockers.add(key)
        entry = {
            'code': code,
            'category': category,
            'message': message,
            'person_id': person_id,
            'rule_id': blocker_rule_id,
        }
        if leave is not None:
            entry['leave'] = leave
        blockers.append(entry)

    # 1. Session mode: count on-duty supervisors separately from eligible supervisors so multi-supervisor
    #    sessions with only one eligible supervisor are classified as eligibility_mismatch, never single_supervisor.
    few_eligible_of_many = None
    on_duty_ids = set(actual.keys())
    if scope == 'calendar_week' and affected_shifts:
        single_sessions = 0
        multi_sessions = 0
        for s in affected_shifts:
            sid = s.get('id')
            sups = _on_duty_supervisors(sid, s, coverage_sups) or {}
            on_duty_ids.update(sups.keys())
            sup_count = len(sups)
            if sup_count == 1:
                single_sessions += 1
            elif sup_count >= 2:
                multi_sessions += 1
        if single_sessions > 0 and multi_sessions == 0:
            session_mode = 'single_supervisor'
        elif single_sessions > 0 and multi_sessions > 0:
            session_mode = 'mixed'
        elif multi_sessions > 0:
            session_mode = 'multi_supervisor'
        else:
            session_mode = 'single_supervisor' if len(on_duty_ids) <= 1 else 'multi_supervisor'
        if single_sessions > 0:
            total_sessions = single_sessions + multi_sessions
            add_blocker(
                'SINGLE_SUPERVISOR_SESSION', 'single_supervisor',
                f"{single_sessions} of {total_sessions} supervised "
                f"{'session' if total_sessions == 1 else 'sessions'} in this week had only one supervisor on duty.",
            )
        elif session_mode == 'multi_supervisor':
            eligible_count = len(actual) if actual else int(safe_detail.get('supervisors') or 0)
            on_duty_count = len(on_duty_ids)
            if on_duty_count >= 2 and eligible_count <= 1:
                few_eligible_of_many = (on_duty_count, eligible_count)
                elig_words = 'only 1 is eligible' if eligible_count == 1 else 'none are eligible'
                add_blocker(
                    'SUPERVISION_ELIGIBILITY_MISMATCH', 'eligibility',
                    f'{on_duty_count} supervisors are on duty, but {elig_words} for the trainees.',
                )
    else:
        eligible_count = len(actual) if actual else int(safe_detail.get('supervisors') or 0)
        on_duty_map = _on_duty_supervisors(shift_id, shift, coverage_sups)
        if on_duty_map is not None:
            on_duty_ids.update(on_duty_map.keys())
            on_duty_count = len(on_duty_ids)
        else:
            on_duty_count = eligible_count
        session_mode = 'single_supervisor' if on_duty_count <= 1 else 'multi_supervisor'
        if on_duty_count <= 1:
            add_blocker(
                'SINGLE_SUPERVISOR_SESSION', 'single_supervisor',
                'Only one supervisor is on duty for this session, so trainees cannot be split across multiple supervisors.',
            )
        elif eligible_count <= 1:
            few_eligible_of_many = (on_duty_count, eligible_count)
            elig_words = 'only 1 is eligible' if eligible_count == 1 else 'none are eligible'
            add_blocker(
                'SUPERVISION_ELIGIBILITY_MISMATCH', 'eligibility',
                f'{on_duty_count} supervisors are on duty, but {elig_words} for the trainees on this session.',
            )

    # 2. Canonical levelled_finding reason (eligibility / capacity / no eligible supervisor).
    detail_reason = safe_detail.get('reason')
    if detail_reason == 'no_eligible_supervisor':
        add_blocker('NO_ELIGIBLE_SUPERVISOR', 'eligibility',
                    'No eligible supervisor was available to cover the trainees on this session.')
    elif detail_reason == 'eligibility':
        add_blocker('SUPERVISION_ELIGIBILITY_MISMATCH', 'eligibility',
                    'Eligible supervisor and trainee pools did not allow an even split.')

    # 3. Direct input-level structural constraints (fixed/locked, supervision limits, partial overlap, unavailability).
    effective_counts = {**{pid: 0 for pid in on_duty_ids}, **actual}
    counts = list(actual.values())
    eff_values = list(effective_counts.values())
    max_count = max(eff_values, default=0)
    min_count = min(eff_values, default=0)
    heavier_sups = {pid for pid, count in effective_counts.items() if count == max_count and count > min_count}
    lighter_sups = {pid for pid, count in effective_counts.items() if count < max_count}

    ctx = _isolated_diagnostic_context(data) if ctx is None else ctx
    has_full_context = bool(ctx.get('organisation') and ctx.get('types'))
    active_sup_limits = [
        p for p in ctx.get('policies', ())
        if isinstance(p, dict)
        and p.get('status', 'active') == 'active'
        and p.get('active', True)
        and ((p.get('definition') or {}).get('rule') or {}).get('kind') == 'supervision_limit'
    ]

    for s in shifts_to_check:
        if s.get('locked'):
            add_blocker('LOCKED_SESSION', 'fixed_assignment',
                        'This session is locked, so existing supervision pairings could not be changed.')
        participants = s.get('participants') or ()
        for p in participants:
            if p.get('fixed') and p.get('supervisor_person_id') in heavier_sups:
                add_blocker('FIXED_ASSIGNMENT', 'fixed_assignment',
                            'Fixed assignment kept this trainee paired with their current supervisor.',
                            person_id=p.get('person_id'))
        if not (s.get('start') and s.get('end')):
            continue
        a, b = aware(s['start']), aware(s['end'])
        movable_trainees = [p for p in participants if p.get('supervisor_person_id') in heavier_sups]
        by_pid = {p['person_id']: p for p in participants if p.get('person_id')}
        for sup_id in sorted(lighter_sups):
            if sup_id in by_pid and movable_trainees:
                sup_p = by_pid[sup_id]
                sa = aware(sup_p.get('start') or s['start'])
                sb = aware(sup_p.get('end') or s['end'])
                if any(aware(tp.get('start') or s['start']) < sa or aware(tp.get('end') or s['end']) > sb
                       for tp in movable_trainees):
                    add_blocker('PARTIAL_SUPERVISOR_OVERLAP', 'unavailable',
                                'Supervisor is only present for part of this session and cannot cover the full trainee interval.',
                                person_id=sup_id)
            if has_full_context and active_sup_limits and movable_trainees:
                limits = [pol for pol in active_sup_limits if policy_applies(ctx, pol, sup_id, s, a, b)]
                sup_paired = [p for p in participants if p.get('supervisor_person_id') == sup_id]
                for pol in limits:
                    rule = (pol.get('definition') or {}).get('rule') or {}
                    if rule.get('mode') == 'allowed_ranks':
                        if any(supervision_opportunity(ctx, [pol], tp['person_id'], a, b) is None
                               for tp in movable_trainees):
                            add_blocker('SUPERVISION_RANK_LIMIT', 'eligibility',
                                        'Supervisor eligibility rules restrict which trainees this supervisor may take.',
                                        person_id=sup_id, blocker_rule_id=pol.get('id'))
                    elif rule.get('mode') == 'capacity':
                        for tp in movable_trainees:
                            cap_detail, _ = supervision_capacity(ctx, rule, [*sup_paired, tp], a, b,
                                                                 supervisor_id=sup_id)
                            if cap_detail['scheduled'] > cap_detail.get('permitted_maximum', cap_detail['maximum']):
                                add_blocker('SUPERVISOR_SCOPED_CAPACITY_LIMIT', 'capacity',
                                            'Supervisor capacity rule limits how many trainees this supervisor may take.',
                                            person_id=sup_id, blocker_rule_id=pol.get('id'))
                                break
            if ctx.get('availability'):
                matching_unavail = [
                    (lo, hi) for row, lo, hi in unavailability_overlaps(ctx, sup_id, a, b)
                    if row.get('status', 'approved') == 'approved' and row.get('kind', 'unavailable') == 'unavailable'
                ]
                if matching_unavail:
                    lo, hi = matching_unavail[0]
                    add_blocker('UNAVAILABLE', 'unavailable',
                                'Supervisor was unavailable during this session.',
                                person_id=sup_id,
                                leave={'kind': 'unavailable', 'starts_at': lo.isoformat(),
                                       'ends_at': hi.isoformat(), 'partial': lo > a or hi < b})
            if ctx.get('rotations') and ctx.get('organisation') and rotation_blocks(ctx, sup_id, a, b):
                add_blocker('EXTERNAL_ROTATION', 'unavailable',
                            'Supervisor was away on an external rotation during this session.',
                            person_id=sup_id,
                            leave={'kind': 'external_rotation', 'starts_at': a.isoformat(),
                                   'ends_at': b.isoformat(), 'partial': False})

    has_structural_blocker = any(b['category'] in _STRUCTURAL_BLOCKER_CATEGORIES for b in blockers)
    status, spread_proven, stop_reason_code = _spread_tier_status(
        data, objectives, rule_id=rule_id, severity=severity, has_structural_blocker=has_structural_blocker,
    )

    # 4. Related validation observation findings are only attributed when optimality was proven,
    #    so unfinished search artifacts are never misreported as proven causes.
    if spread_proven:
        pairing_people = set(on_duty_ids)
        pairing_people.update((detail.get('assignment') or {}).keys())
        pairing_people.update((detail.get('assignment') or {}).values())
        for s in shifts_to_check:
            for p in s.get('participants') or ():
                if p.get('person_id'):
                    pairing_people.add(p['person_id'])
        target_shift_ids = set(affected_ids)
        for row in observations:
            row_code = row.get('code')
            if row.get('shift_id') not in target_shift_ids or row_code not in _SUPERVISION_OBSERVATION_CATEGORIES:
                continue
            row_detail = row.get('detail') or {}
            row_people = {row.get('person_id'), row_detail.get('supervisor_person_id')}
            row_people.update(row_detail.get('person_ids') or ())
            row_people.discard(None)
            if not row_people.intersection(pairing_people):
                continue
            if row_code == 'UNAVAILABLE':
                row_message = 'Known unavailability overlaps the scheduled participation; no private reason is disclosed.'
            elif row_code == 'EXTERNAL_ROTATION':
                row_message = 'An away rotation makes this person unavailable to the department.'
            else:
                row_message = row.get('message', '') or row_code
            add_blocker(
                row_code, _SUPERVISION_OBSERVATION_CATEGORIES[row_code],
                row_message,
                person_id=row.get('person_id'), blocker_rule_id=row.get('rule_id'),
            )
        if detail_reason == 'capacity' and not any(b['category'] == 'capacity' for b in blockers):
            add_blocker('SUPERVISOR_CAPACITY', 'capacity',
                        'Supervisor capacity limits prevented a more even pairing on this session.')

    # 5. Select truthful reason_code and plain-English message (never claim proven optimal unless spread_proven).
    blocker_categories = {b['category'] for b in blockers}
    if status == 'not_configured':
        reason_code = 'tiebreak_not_configured'
        message = 'The supervision spread tie-break was not run.'
    elif status == 'search_ended_early':
        reason_code = stop_reason_code or 'search_ended_early'
        if reason_code == 'search_plateau':
            message = 'Search stopped on a plateau before proving whether a more even supervision pairing was available.'
        elif reason_code == 'search_operator_stop':
            message = 'Search was stopped before proving whether a more even supervision pairing was available.'
        elif reason_code == 'search_time_limit':
            message = 'Search reached its time limit before proving whether a more even supervision pairing was available.'
        else:
            message = 'Search ended early before proving whether a more even supervision pairing was available.'
    else:
        if session_mode == 'single_supervisor':
            reason_code = 'single_supervisor_session'
            message = ('A more even supervision pairing was unavailable because only one supervisor is on duty for this session.'
                       if scope == 'session' else
                       'A more even supervision pairing was unavailable across the week because the supervised sessions had only one supervisor on duty.')
        elif 'fixed_assignment' in blocker_categories:
            reason_code = 'fixed_or_locked'
            message = 'A more even supervision pairing was unavailable under the proven priorities because fixed assignments or a locked session held the current pairings.'
        elif 'eligibility' in blocker_categories:
            reason_code = 'eligibility_mismatch'
            if few_eligible_of_many is not None:
                duty_n, elig_n = few_eligible_of_many
                elig_words = 'only 1 is eligible' if elig_n == 1 else 'none are eligible'
                message = (f'A more even supervision pairing was unavailable under the proven priorities because '
                           f'{duty_n} supervisors are on duty, but {elig_words} for these trainees.')
            else:
                message = 'A more even supervision pairing was unavailable under the proven priorities because supervisor eligibility limits restricted which trainees could be paired.'
        elif 'capacity' in blocker_categories:
            reason_code = 'capacity_limit'
            message = 'A more even supervision pairing was unavailable under the proven priorities because supervisor capacity limits restricted additional pairings.'
        elif 'unavailable' in blocker_categories:
            reason_code = 'unavailability'
            message = 'A more even supervision pairing was unavailable under the proven priorities because supervisor unavailability limited pairing coverage.'
        elif session_mode == 'mixed':
            reason_code = 'single_supervisor_session'
            message = 'A more even supervision pairing was unavailable under the proven priorities because some supervised sessions in the week had only one supervisor on duty.'
        else:
            reason_code = 'higher_priority_constraints'
            message = 'A more even supervision pairing was unavailable under the proven priorities.'

    actual_max = max(counts, default=None)
    actual_min = min(counts, default=None)
    return {
        'rule_id': rule_id,
        'shift_id': shift_id,
        'assignment_type_name': _shift_type_name(data, shift),
        'start': start or (shift.get('start') if shift else None),
        'end': end or (shift.get('end') if shift else None),
        'severity': severity or 'warning',
        'code': 'SUPERVISION_SPREAD_EXPLANATION',
        'finding_code': finding_code,
        'scope': scope,
        'session_mode': session_mode,
        'status': status,
        'reason_code': reason_code,
        'proven': spread_proven,
        'actual': dict(actual),
        'maximum': safe_detail.get('maximum', actual_max),
        'minimum': safe_detail.get('minimum', actual_min),
        'blockers': blockers[:MAX_SUPERVISION_SPREAD_BLOCKERS],
        'detail': safe_detail,
        'message': message,
    }


def _spread_sort_key(row):
    """Order uneven supervision explanations most-uneven-first with deterministic tie-breaking."""
    vals = list((row.get('actual') or {}).values())
    if len(vals) >= 2:
        gap = max(vals) - min(vals)
        max_load = max(vals)
    elif len(vals) == 1:
        gap = vals[0]
        max_load = vals[0]
    else:
        mx = row.get('maximum')
        mn = row.get('minimum')
        gap = max(0, mx - mn) if isinstance(mx, int) and isinstance(mn, int) else 0
        max_load = mx if isinstance(mx, int) else 0
    return (
        -gap,
        -max_load,
        str(row.get('start') or ''),
        str(row.get('shift_id') or ''),
        str(row.get('rule_id') or ''),
        str(row.get('finding_code') or ''),
    )


def explain_supervision_spread(data, validation, objectives):
    """Explain uneven supervision pairings separately from allocation_diagnostics/warnings.

    Returns ``(explanations, omitted_count)`` sorted most-uneven-first and bounded to
    ``MAX_SUPERVISION_SPREAD_EXPLANATIONS``. Never mutates caller snapshots and tolerates
    nameless policies safely.
    """
    from .supervision_teams import session_supervision_summary
    from .validation import finding_observations, inactive

    observations = list(finding_observations(validation))
    spread_rows = []
    shifts_by_id = {s['id']: s for s in data.get('shifts', ()) if isinstance(s, dict) and s.get('id')}
    coverage_sups = _coverage_supervisors_by_shift(validation)
    explained_session_shifts = set()
    isolated_ctx = _isolated_diagnostic_context(data)

    for finding in observations:
        if finding.get('code') != 'SUPERVISION_LEVEL':
            continue
        detail = finding.get('detail') or {}
        actual = detail.get('actual') or {}
        counts = list(actual.values())
        raw_gap = detail.get('maximum_gap')
        gap = raw_gap if isinstance(raw_gap, int) and raw_gap >= 0 else 1
        sid = finding.get('shift_id')
        on_duty_map = _on_duty_supervisors(sid, shifts_by_id.get(sid) if sid else None, coverage_sups)
        on_duty_count = len(set(on_duty_map.keys()) | set(actual.keys())) if on_duty_map is not None else len(actual)
        if len(counts) >= 2:
            uneven = max(counts) - min(counts) > gap
        elif len(counts) == 1:
            uneven = (detail.get('reason') in {'no_eligible_supervisor', 'eligibility', 'capacity',
                                               'unpaired', 'unavoidable_gap'}
                      or (on_duty_count >= 2 and counts[0] > gap))
        else:
            uneven = detail.get('reason') in {'no_eligible_supervisor', 'eligibility', 'unpaired'}
        if not uneven:
            continue
        explanation = _supervision_spread_explanation(
            data, observations, objectives,
            shift_id=sid, actual=actual, detail=detail,
            rule_id=finding.get('rule_id'), start=finding.get('start'), end=finding.get('end'),
            severity=finding.get('severity'), finding_code='SUPERVISION_LEVEL',
            shifts_by_id=shifts_by_id, coverage_sups=coverage_sups, ctx=isolated_ctx,
        )
        spread_rows.append(explanation)
        if explanation['scope'] == 'session' and sid:
            explained_session_shifts.add(sid)

    # Also explain uneven multi-supervisor pairings on supervised sessions without an active spread_evenly policy.
    focus_ids = set(data.get('focus_ids') or ())
    for shift in data.get('shifts', ()):
        if not isinstance(shift, dict) or not shift.get('id'):
            continue
        sid = shift['id']
        if sid in explained_session_shifts or inactive(shift):
            continue
        if focus_ids and sid not in focus_ids:
            continue
        sup_cfg = _shift_supervision_definition(data, shift)
        participants = shift.get('participants') or ()
        has_named_pair = any(p.get('supervisor_person_id') for p in participants)
        if not (sup_cfg and sup_cfg.get('require_pairing')) and not has_named_pair:
            continue
        actual = coverage_sups.get(sid)
        if actual is None:
            actual = {row['supervisor_person_id']: row['pairing_credit']
                      for row in session_supervision_summary(participants)['supervisors']}
        if len(actual) < 2:
            continue
        maximum, minimum = max(actual.values()), min(actual.values())
        if maximum - minimum <= 1:
            continue
        detail = {'actual': actual, 'maximum': maximum, 'minimum': minimum,
                  'supervisors': len(actual), 'trainees': sum(actual.values())}
        spread_rows.append(_supervision_spread_explanation(
            data, observations, objectives,
            shift_id=sid, actual=actual, detail=detail,
            start=shift.get('start'), end=shift.get('end'), severity='warning',
            finding_code='UNEVEN_SUPERVISION_PAIRING',
            shifts_by_id=shifts_by_id, coverage_sups=coverage_sups, ctx=isolated_ctx,
        ))

    spread_rows.sort(key=_spread_sort_key)
    total = len(spread_rows)
    if total > MAX_SUPERVISION_SPREAD_EXPLANATIONS:
        omitted = total - MAX_SUPERVISION_SPREAD_EXPLANATIONS
        spread_rows = spread_rows[:MAX_SUPERVISION_SPREAD_EXPLANATIONS]
    else:
        omitted = 0
    return spread_rows, omitted


def explain_unmet_requirements(data, validation, objectives):
    """Describe canonical shortfalls without treating incomplete optimization as infeasibility."""
    from .validation import finding_observations
    policies = {p['id']: p['name'] for p in data['policies']}
    rows, goals = [], {}
    for finding in finding_observations(validation):
        if finding['code'] not in {'QUOTA_BELOW_MINIMUM', 'SCOPED_COVERAGE_GAP', 'BALANCE_GOAL', 'BALANCE_PAIR', 'ALLOCATION_ORDER'}:
            continue
        detail = finding.get('detail') or {}
        if finding['code'] == 'ALLOCATION_ORDER':
            rows.append({
                **{k: finding.get(k) for k in ('rule_id', 'shift_id', 'person_id', 'start', 'end', 'severity')},
                'code': 'ALLOCATION_ORDER_SKIPPED',
                'finding_code': 'ALLOCATION_ORDER',
                'tier': 'coverage',
                'proven': False,
                'detail': detail,
                'cause': finding.get('cause'),
                'message': finding.get('message') or 'A higher-priority allocation place was skipped before a lower-priority place.',
            })
            continue
        if detail.get('applies_to_nobody'):
            continue  # Empty configuration scope is not a search shortfall.
        actual = detail.get('actual', detail.get('available'))
        required = detail.get('amount', detail.get('required'))
        if finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'}:
            tier = 'weighted'
        else:
            tier = ('diagnostic_minima' if finding['code'] == 'QUOTA_BELOW_MINIMUM' else 'coverage') if finding['severity'] == 'error' else 'weighted'
        index = next((i for i, row in enumerate(objectives) if row['name'] == tier), None)
        pending = objectives[:index + 1] if index is not None else objectives
        incomplete = index is None or any(not row['proven_optimal'] for row in pending)
        stalled = incomplete and any(row.get('stopped_without_improvement') for row in pending)
        code = ('SEARCH_STOPPED_WITHOUT_IMPROVEMENT' if stalled else 'SEARCH_INCOMPLETE') if incomplete else 'OBJECTIVE_TRADEOFF'
        reason = ('Search stopped without further improvement; this shortfall was not proved unavoidable.' if stalled else
                  'Search ended before proving this shortfall unavoidable.' if incomplete else
                  'The optimized priorities retain this shortfall; this does not prove the individual requirement impossible.')
        if finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and detail.get('goal_id'):
            # Goal identities already distinguish comparison groups, count buckets and calendar windows.
            key = detail['goal_id']
            if key not in goals:
                goals[key] = {'rule_id': finding.get('rule_id'), 'goal_id': key, 'person_id': None,
                    'shift_id': None, 'start': finding.get('start'), 'end': finding.get('end'),
                    'severity': 'warning', 'code': code, 'finding_code': finding['code'],
                    'tier': tier, 'proven': False, 'person_ids': set(), 'detail': {'goal_id': key}}
                rows.append(goals[key])
            row = goals[key]
            if finding.get('person_id'):
                row['person_ids'].add(finding['person_id'])
            row['affected_people'] = len(row['person_ids'])
            row['message'] = (f"{policies.get(finding.get('rule_id'), 'Fair share')}: "
                              f"{row['affected_people']} {'person' if row['affected_people'] == 1 else 'people'} outside their band. {reason}")
            continue
        rows.append({**{k: finding.get(k) for k in ('rule_id', 'shift_id', 'person_id', 'start', 'end', 'severity')},
                     'code': code, 'finding_code': finding['code'], 'actual': actual, 'required': required,
                     'detail': detail, 'tier': tier, 'proven': False,
                     'message': (f"{finding.get('message', policies.get(finding.get('rule_id'), 'Fair share'))}: {reason}"
                                 if finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'}
                                 else f"{policies.get(finding['rule_id'], finding['message'])}: {actual} of {required}. {reason}")})
    for row in goals.values():
        row['person_ids'] = sorted(row['person_ids'])
    return rows


def explain_skipped_priority_services(data, *, evidence=None):
    """Structured skip-reason diagnostics for skipped higher-priority allocation_order services."""
    from collections import defaultdict
    from .fill_priority import skipped_priority_services
    by_shift = defaultdict(list)
    for row in evidence or ():
        by_shift[row['shift_id']].append(row)
    return skipped_priority_services(data, evidence_by_shift=by_shift or None)


def explain_seniority_and_rotation_decisions(data, *, shifts=None, focus=None):
    """Structured seniority and rotation decision rationale for governed sessions."""
    from . import leadership
    from .patterns import rotation_decision_rationale
    return {
        'lead_decisions': leadership.lead_decision_rationale(data, shifts, focus),
        'rotation_decisions': rotation_decision_rationale(data, shifts, focus),
    }


def explain_conflict(model, data, control, seconds):
    started = time.monotonic()
    previous = control.diagnostic_deadline
    control.diagnostic_deadline = started + seconds
    try:
        return _explain_conflict(model, data, control, seconds, started)
    finally:
        control.diagnostic_deadline = previous


def _explain_conflict(model, data, control, seconds, started):
    deadline = started + seconds
    control.check()
    control.stage('explaining')
    groups, references = {}, {}
    for index, constraint in enumerate(model.proto.constraints):
        control.check()
        if time.monotonic() >= deadline:
            break
        if constraint.name.startswith(('policy:', 'duty:')) and (constraint.has_linear() or constraint.has_bool_or()):
            ref = requirement(constraint.name, data)
            if ref is None:
                continue
            key = source_key(ref)
            references[index] = {**ref, 'key': key}
            groups.setdefault(key, []).append(index)
    constant_conflicts = [references[i]['key'] for i in references if model.proto.constraints[i].has_bool_or()
        and not model.proto.constraints[i].bool_or.literals and not model.proto.constraints[i].enforcement_literal]
    capacity = None if constant_conflicts else capacity_core(model, groups, references, control, deadline)
    status, keys, basis = cp_model.INFEASIBLE, list(dict.fromkeys(constant_conflicts)), 'full_model'
    selected_groups = groups
    if capacity:
        keys, selected_groups = capacity
        basis = 'capacity_relaxation'
    elif not constant_conflicts and time.monotonic() < deadline:
        diagnostic = model.clone()
        diagnostic.clear_objective()
        diagnostic.clear_hints()
        diagnostic.clear_assumptions()
        guards = {key: diagnostic.new_bool_var('diagnostic:' + key) for key in groups}
        for index, ref in references.items():
            diagnostic.proto.constraints[index].enforcement_literal.append(guards[ref['key']].index)
        diagnostic.add_assumptions(list(guards.values()))
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.max_time_in_seconds = max(0, deadline - time.monotonic())
        status = control.solve(solver, diagnostic, 'diagnostics')
        by_index = {flag.index: key for key, flag in guards.items()}
        keys = [by_index[i] for i in solver.sufficient_assumptions_for_infeasibility()] if status == cp_model.INFEASIBLE else []
    elif not constant_conflicts:
        status = cp_model.UNKNOWN
    implementation_error = status in (cp_model.MODEL_INVALID, cp_model.FEASIBLE, cp_model.OPTIMAL)
    requirements = list({model.proto.constraints[i].name: {k: v for k, v in references[i].items() if k != 'key'}
                         for key in keys for i in selected_groups[key]}.values())
    evidence = arithmetic(model, {key: selected_groups[key] for key in keys}, references, data, control, deadline) if keys else None
    message = ('The conflict check disagreed with the scheduling model or could not validate it. No proposal can be applied.' if implementation_error else
               ('These requirements cannot all be met together with eligibility, availability and the other mandatory rules: ' +
                ', '.join(dict.fromkeys(r['name'] + (f" (line {r['line'] + 1}, {r['slot']})" if r.get('line') is not None and r['line'] >= 0 else '')
                                      for r in requirements))) if keys else
               'The strict requirements cannot all be met, but the proof did not identify a named rule line.' if status == cp_model.INFEASIBLE else
               'The strict requirements cannot all be met. The cause is unknown: the check ran out of time before it could name the rules involved.')
    from .conditions import reported_rule_id
    policies = {}
    for p in data.get('policies', []):
        policies[p['id']] = p
        policies.setdefault(reported_rule_id(p), p)
    sessions_by_id = {s['id']: s for s in data.get('shifts', [])}

    def session_context(ids):
        session_ids = sorted(set(ids))
        service_ids = sorted({service_id for sid in session_ids
                              for service_id in sessions_by_id.get(sid, {}).get('service_ids', [])})
        return session_ids, service_ids

    decisions = []
    for ref in requirements:
        if ref['kind'] != 'policy':
            continue
        session_ids, service_ids = session_context(ref.get('session_ids', []))
        target = {k: ref.get(k) for k in ('rule_id', 'line_id', 'line', 'slot', 'starts_on', 'ends_on', 'source_kind')}
        if ref.get('revision') is not None:
            target['policy_revision'] = ref['revision']
        is_fact = ref.get('source_kind') == 'fact'
        decisions.append({'kind': 'open_rule', **target, 'service_ids': service_ids,
                          'person_ids': list(ref.get('person_ids') or []) if is_fact else [], 'session_ids': session_ids,
                          'requires_approval': False, 'effect_status': 'not_checked'})
        if (not is_fact and not ref['safety'] and ref.get('comparison') == 'maximum' and ref.get('rule_kind') == 'block_quota'
                and len(ref['person_ids']) == 1 and ref.get('starts_on') and ref.get('ends_on')):
            decisions.append({'kind': 'propose_cap_change', **target, 'service_ids': service_ids,
                              'person_ids': ref['person_ids'], 'session_ids': session_ids,
                              'requires_approval': True, 'effect_status': 'not_checked'})
        policy = policies.get(ref.get('rule_id')) or {}
        definition = policy.get('definition') or {}
        if not is_fact and not ref['safety'] and definition.get('exception_allowed'):
            for person_id in ref.get('person_ids', []):
                decisions.append({'kind': 'person_exception', **target, 'person_id': person_id,
                                  'service_ids': service_ids, 'person_ids': [person_id],
                                  'session_ids': session_ids, 'requires_approval': True,
                                  'effect_status': 'not_checked'})
    if keys:
        session_ids, service_ids = session_context(evidence['session_ids'] or
                                                   [sid for r in requirements for sid in r['session_ids']])
        decisions.append({'kind': 'review_eligibility', 'service_ids': service_ids,
                          'person_ids': sorted({pid for r in requirements for pid in r['person_ids']}),
                          'session_ids': session_ids,
                          **{k: evidence[k] for k in ('starts_on', 'ends_on') if k in evidence},
                          'requires_approval': False, 'effect_status': 'not_checked'})
        # This is only a diagnostic choice. Safety requirements remain hard and
        # never receive a leave-open decision.
        if (evidence and evidence.get('complete')
                and (evidence.get('required_places') or 0) > (evidence.get('maximum_possible') or 0)
                and not any(ref.get('safety') for ref in requirements)):
            places = (evidence.get('required_places') or 0) - (evidence.get('maximum_possible') or 0)
            decisions.append({'kind': 'leave_open', 'service_ids': service_ids,
                              'person_ids': [], 'session_ids': session_ids, 'places': places,
                              'requires_approval': False, 'effect_status': 'not_checked'})
    import hashlib
    import json
    merged = {}
    for row in decisions:
        key = json.dumps({k: v for k, v in row.items() if k not in ('person_ids', 'session_ids')}, sort_keys=True)
        target = merged.setdefault(key, {**row, 'person_ids': set(), 'session_ids': set()})
        for field in ('person_ids', 'session_ids'):
            target[field].update(row[field])
    decisions = [{**row, 'person_ids': sorted(row['person_ids']), 'session_ids': sorted(row['session_ids'])}
                 for row in merged.values()]
    people_ids = sorted({pid for r in requirements for pid in r['person_ids']})
    session_ids = {sid for r in requirements for sid in r['session_ids']}
    cause_session_ids, cause_service_ids = session_context(
        (evidence or {}).get('session_ids') or session_ids)
    cause_starts = ((evidence or {}).get('starts_on') or
                    next((r.get('starts_on') for r in requirements if r.get('starts_on')), None))
    cause_ends = ((evidence or {}).get('ends_on') or
                  next((r.get('ends_on') for r in reversed(requirements) if r.get('ends_on')), None))
    elapsed = time.monotonic() - started
    result = {'code': 'DIAGNOSTIC_MODEL_ERROR' if implementation_error else 'CONFLICTING_REQUIREMENTS' if keys else 'CONFLICT_EXPLANATION_UNRESOLVED',
        'failure_class': 'code' if implementation_error else 'configuration',
        'strict_status': 'INFEASIBLE', 'explanation_status': 'INFEASIBLE' if keys else 'MODEL_INVALID' if implementation_error else 'UNKNOWN',
        'implementation_error': implementation_error,
        'proof_kind': 'sufficient_set_with_background' if keys else 'unresolved', 'basis': basis,
        'proven': bool(keys), 'minimal': False, 'exhaustive': False,
        'requirements': requirements, 'input_fingerprint': data['fingerprint'],
        'people': [{'id': pid, 'name': data.get('people', {}).get(pid, {}).get('display_name', pid)}
                   for pid in people_ids],
        'sessions': [{'id': s['id'], 'name': s['type_snapshot']['name'], 'start': s['start'], 'end': s['end']}
                     for s in data.get('shifts', []) if s['id'] in session_ids],
        'checked_at': clock_now().isoformat(),
        'elapsed_seconds': elapsed, 'solver_status': cp_model.CpSolver().status_name(status), 'message': message,
        'causes': [{'key': hashlib.sha256('|'.join(sorted(keys)).encode()).hexdigest(),
                    'message': evidence['message'] if evidence['complete'] else message, 'requirements': requirements,
                    'evidence': evidence, 'decisions': decisions,
                    'session_ids': cause_session_ids, 'starts_on': cause_starts,
                    'ends_on': cause_ends, 'service_ids': cause_service_ids}] if keys else [],
        'timing': {'budget_seconds': seconds, 'elapsed_seconds': elapsed,
                   'stop_reason': 'model_error' if implementation_error else 'completed' if keys else
                                  'no_named_set' if status == cp_model.INFEASIBLE else 'allowance_exhausted'},
        'boundary': 'The listed requirements are enough to conflict, given clinical permissions, availability and protected work. They may not be the only cause: fixing them may still leave another conflict.'}
    result['elapsed_seconds'] = result['timing']['elapsed_seconds'] = time.monotonic() - started
    return result

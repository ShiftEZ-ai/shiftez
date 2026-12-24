"""Bounded assumption diagnosis on a copy of the already-built solver model."""
from .time import now as clock_now
import time

from ortools.sat.python import cp_model
from packages.contracts.schemas import (
    MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS,
    MAX_SUPERVISION_SPREAD_BLOCKERS,
    MAX_SUPERVISION_SPREAD_EXPLANATIONS,
    MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH,
    MAX_SUPERVISION_SPREAD_NAME_LENGTH,
    MAX_SUPERVISION_SPREAD_PEOPLE,
)
from .coverage import session_supervision_counts
from .solver_provenance import requirement, source_key
from .solver_capacity import capacity_core, arithmetic
from .supervision_teams import session_supervision_summary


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
_UNAVAILABLE_MESSAGE = 'Unavailable during this session'
_EARLY_STOP_MESSAGES = {
    'search_plateau': 'Search stopped on a plateau before proving whether a more even supervision pairing was available.',
    'search_operator_stop': 'Search was stopped before proving whether a more even supervision pairing was available.',
    'search_time_limit': 'Search reached its time limit before proving whether a more even supervision pairing was available.',
    'search_ended_early': 'Search ended early before proving whether a more even supervision pairing was available.',
}
_STRUCTURAL_MESSAGES = {
    'fixed_or_locked': 'A more even supervision pairing was unavailable under the proven priorities because fixed assignments or a locked session held the current pairings.',
    'eligibility_mismatch': 'A more even supervision pairing was unavailable under the proven priorities because supervisor eligibility limits restricted which trainees could be paired.',
    'capacity_limit': 'A more even supervision pairing was unavailable under the proven priorities because supervisor capacity limits restricted additional pairings.',
    'unavailability': 'A more even supervision pairing was unavailable under the proven priorities because supervisor unavailability limited pairing coverage.',
    'higher_priority_constraints': 'A more even supervision pairing was unavailable under the proven priorities.',
}


def _bound_text(value, limit):
    if value is None:
        return None
    text = str(value)
    if len(text) <= limit:
        return text
    return text[:max(0, limit - 1)].rstrip() + '…' if limit > 1 else text[:limit]


def _bound_people_counts(mapping):
    if not isinstance(mapping, dict):
        return {}
    items = [
        (str(pid), int(count)) for pid, count in mapping.items()
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0
    ]
    if len(items) > MAX_SUPERVISION_SPREAD_PEOPLE:
        items.sort(key=lambda pair: (-pair[1], pair[0]))
        items = items[:MAX_SUPERVISION_SPREAD_PEOPLE]
    return dict(items)


def _isolated_diagnostic_context(data):
    """Build an isolated read-only context with fresh local caches so caller snapshots are never mutated."""
    ctx = {k: v for k, v in data.items() if not k.startswith('_')}
    if isinstance(data.get('_current_safety_scope_inputs'), dict):
        ctx['_current_safety_scope_inputs'] = {
            k: v for k, v in data['_current_safety_scope_inputs'].items() if not k.startswith('_')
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
        if isinstance(detail.get(key), dict):
            safe[key] = _bound_people_counts(detail[key])
    affected = detail.get('affected_shift_ids')
    if isinstance(affected, (list, tuple)):
        safe['affected_shift_ids'] = [str(sid) for sid in affected if isinstance(sid, str)][:MAX_SUPERVISION_SPREAD_AFFECTED_SHIFTS]
    return safe


def _spread_tier_status(data, objectives, *, rule_id=None, severity=None, has_structural_blocker=False):
    """Determine truthful proof/configuration status for uneven supervision pairings without overclaiming."""
    objectives = list(objectives or ())
    policy = next((p for p in data.get('policies', ()) if isinstance(p, dict) and p.get('id') == rule_id), None) if rule_id else None
    is_spread_policy = bool(policy and ((policy.get('definition') or {}).get('rule') or {}).get('kind') == 'spread_evenly')
    tiebreak_option = (data.get('generation_options') or {}).get('supervision_spread_tiebreak')
    tiebreak_index = next((i for i, row in enumerate(objectives) if row.get('name') == 'supervision_spread_tiebreak'), None)
    if tiebreak_index is not None:
        target_index = tiebreak_index
    elif is_spread_policy:
        policy_tier = 'coverage' if severity == 'error' else 'weighted'
        target_index = next((i for i, row in enumerate(objectives) if row.get('name') == policy_tier), None)
    elif objectives and tiebreak_option is not False and has_structural_blocker:
        target_index = len(objectives) - 1
    else:
        return 'not_configured', False, 'tiebreak_not_configured'
    if target_index is None:
        return 'not_configured', False, 'tiebreak_not_configured'
    pending = objectives[:target_index + 1]
    incomplete = [row for row in pending
                  if not (row.get('proven_optimal') is True and row.get('search_status', 'OPTIMAL') == 'OPTIMAL')]
    if not incomplete:
        return 'unavailable', True, None
    stop_reasons = {
        reason for row in incomplete
        for reason in ((row.get('search') or {}).get('stop_reason'), row.get('stop_reason')) if reason
    }
    if 'operator_stop' in stop_reasons:
        return 'search_ended_early', False, 'search_operator_stop'
    if any(row.get('stopped_without_improvement') for row in incomplete) or 'plateau' in stop_reasons:
        return 'search_ended_early', False, 'search_plateau'
    if stop_reasons & {'time_limit', 'slice_limit'} or any(row.get('search_status') in {'FEASIBLE', 'UNKNOWN'} for row in incomplete):
        return 'search_ended_early', False, 'search_time_limit'
    return 'search_ended_early', False, 'search_ended_early'


def _shift_supervisors(shift, coverage_rows):
    """Canonical per-shift supervisor pairing counts via session_supervision_summary and session_supervision_counts."""
    if shift is None and not coverage_rows:
        return None
    counts = {}
    if shift is not None:
        for row in session_supervision_summary(shift.get('participants') or ())['supervisors']:
            counts[row['supervisor_person_id']] = row['pairing_credit']
    if coverage_rows:
        for row in session_supervision_counts(coverage_rows).get('supervisors', ()):
            counts[row['supervisor_person_id']] = max(counts.get(row['supervisor_person_id'], 0), row['pairing_credit'])
    return counts


def _supervision_spread_explanation(data, observations, objectives, *, shift_id, actual, detail,
                                    rule_id=None, start=None, end=None, severity=None,
                                    finding_code='SUPERVISION_LEVEL', shifts_by_id=None,
                                    coverage_by_shift=None, ctx=None, active_sup_limits=()):
    """Build one truthful, data-driven explanation for an uneven supervision pairing."""
    from .time import aware
    from .validation import (
        inactive, rotation_blocks, supervision_capacity, supervision_limit_policies,
        supervision_opportunity, unavailability_overlaps,
    )

    shifts_by_id = shifts_by_id or {}
    coverage_by_shift = coverage_by_shift or {}
    safe_detail = _sanitize_spread_detail(detail)
    scope = 'calendar_week' if safe_detail.get('within') == 'calendar_week' else 'session'
    shift = shifts_by_id.get(shift_id) if scope == 'session' and shift_id else None
    affected_ids = list(safe_detail.get('affected_shift_ids') or ()) if scope == 'calendar_week' else ([shift_id] if shift_id else [])
    shifts_to_check = [shift] if shift is not None else [
        shifts_by_id[sid] for sid in affected_ids if sid in shifts_by_id and not inactive(shifts_by_id[sid])
    ]

    blockers, seen_blockers = [], set()

    def add_blocker(code, category, message, *, person_id=None, blocker_rule_id=None):
        code = _bound_text(code, MAX_SUPERVISION_SPREAD_NAME_LENGTH)
        key = (code, person_id, blocker_rule_id)
        if key in seen_blockers:
            return
        seen_blockers.add(key)
        blockers.append({
            'code': code,
            'category': category,
            'message': _bound_text(message, MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH),
            'person_id': person_id,
            'rule_id': blocker_rule_id,
        })

    # 1. Session mode: separate on-duty supervisors from eligible supervisors.
    few_eligible_of_many = None
    on_duty_ids = set(actual.keys())
    eligible_count = len(actual) if actual else int(safe_detail.get('supervisors') or 0)
    if scope == 'calendar_week' and shifts_to_check:
        single_sessions = multi_sessions = 0
        for s in shifts_to_check:
            sups = _shift_supervisors(s, coverage_by_shift.get(s.get('id'))) or {}
            on_duty_ids.update(sups.keys())
            if len(sups) == 1:
                single_sessions += 1
            elif len(sups) >= 2:
                multi_sessions += 1
        session_mode = ('single_supervisor' if single_sessions and not multi_sessions else
                        'mixed' if single_sessions and multi_sessions else
                        'multi_supervisor' if multi_sessions else
                        'single_supervisor' if len(on_duty_ids) <= 1 else 'multi_supervisor')
        if single_sessions:
            total_s = single_sessions + multi_sessions
            add_blocker('SINGLE_SUPERVISOR_SESSION', 'single_supervisor',
                        f"{single_sessions} of {total_s} supervised {'session' if total_s == 1 else 'sessions'} in this week had only one supervisor on duty.")
    else:
        on_duty_map = _shift_supervisors(shift, coverage_by_shift.get(shift_id))
        if on_duty_map is not None:
            on_duty_ids.update(on_duty_map.keys())
            on_duty_count = len(on_duty_ids)
        else:
            on_duty_count = eligible_count
        session_mode = 'single_supervisor' if on_duty_count <= 1 else 'multi_supervisor'
        if on_duty_count <= 1:
            add_blocker('SINGLE_SUPERVISOR_SESSION', 'single_supervisor',
                        'Only one supervisor is on duty for this session, so trainees cannot be split across multiple supervisors.')

    if session_mode == 'multi_supervisor' and len(on_duty_ids) >= 2 and eligible_count <= 1:
        few_eligible_of_many = (len(on_duty_ids), eligible_count)
        elig_words = 'only 1 is eligible' if eligible_count == 1 else 'none are eligible'
        suffix = ' for the trainees on this session.' if scope == 'session' else ' for the trainees.'
        add_blocker('SUPERVISION_ELIGIBILITY_MISMATCH', 'eligibility',
                    f'{len(on_duty_ids)} supervisors are on duty, but {elig_words}{suffix}')

    # 2. Canonical levelled_finding reason.
    detail_reason = safe_detail.get('reason')
    if detail_reason == 'no_eligible_supervisor':
        add_blocker('NO_ELIGIBLE_SUPERVISOR', 'eligibility',
                    'No eligible supervisor was available to cover the trainees on this session.')
    elif detail_reason == 'eligibility':
        add_blocker('SUPERVISION_ELIGIBILITY_MISMATCH', 'eligibility',
                    'Eligible supervisor and trainee pools did not allow an even split.')

    # 3. Direct input-level structural constraints.
    effective_counts = {**{pid: 0 for pid in on_duty_ids}, **actual}
    eff_values = list(effective_counts.values())
    max_count, min_count = max(eff_values, default=0), min(eff_values, default=0)
    heavier_sups = {pid for pid, count in effective_counts.items() if count == max_count and count > min_count}
    lighter_sups = {pid for pid, count in effective_counts.items() if count < max_count}
    ctx = _isolated_diagnostic_context(data) if ctx is None else ctx
    has_full_context = bool(ctx.get('organisation') and ctx.get('types'))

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
                sa, sb = aware(sup_p.get('start') or s['start']), aware(sup_p.get('end') or s['end'])
                if any(aware(tp.get('start') or s['start']) < sa or aware(tp.get('end') or s['end']) > sb
                       for tp in movable_trainees):
                    add_blocker('PARTIAL_SUPERVISOR_OVERLAP', 'unavailable',
                                'Supervisor is only present for part of this session and cannot cover the full trainee interval.',
                                person_id=sup_id)
            if has_full_context and active_sup_limits and movable_trainees:
                sup_paired = [p for p in participants if p.get('supervisor_person_id') == sup_id]
                for pol in supervision_limit_policies(ctx, s, sup_id, a, b, policies=active_sup_limits):
                    rule = (pol.get('definition') or {}).get('rule') or {}
                    if rule.get('mode') == 'allowed_ranks':
                        if any(supervision_opportunity(ctx, [pol], tp['person_id'], a, b) is None for tp in movable_trainees):
                            add_blocker('SUPERVISION_RANK_LIMIT', 'eligibility',
                                        'Supervisor eligibility rules restrict which trainees this supervisor may take.',
                                        person_id=sup_id, blocker_rule_id=pol.get('id'))
                    elif rule.get('mode') == 'capacity':
                        if any((cap := supervision_capacity(ctx, rule, [*sup_paired, tp], a, b, supervisor_id=sup_id)[0])['scheduled']
                               > cap.get('permitted_maximum', cap['maximum']) for tp in movable_trainees):
                            add_blocker('SUPERVISOR_SCOPED_CAPACITY_LIMIT', 'capacity',
                                        'Supervisor capacity rule limits how many trainees this supervisor may take.',
                                        person_id=sup_id, blocker_rule_id=pol.get('id'))
            is_unavailable = (
                bool(ctx.get('availability')) and any(
                    row.get('status', 'approved') == 'approved' and row.get('kind', 'unavailable') == 'unavailable'
                    for row, _, _ in unavailability_overlaps(ctx, sup_id, a, b)
                )
            ) or bool(ctx.get('rotations') and ctx.get('organisation') and rotation_blocks(ctx, sup_id, a, b))
            if is_unavailable:
                add_blocker('UNAVAILABLE', 'unavailable', _UNAVAILABLE_MESSAGE, person_id=sup_id)

    has_structural_blocker = any(b['category'] in _STRUCTURAL_BLOCKER_CATEGORIES for b in blockers)
    status, spread_proven, stop_reason_code = _spread_tier_status(
        data, objectives, rule_id=rule_id, severity=severity, has_structural_blocker=has_structural_blocker,
    )

    # 4. Attribute related validation observation findings only when optimality was proven.
    if spread_proven:
        pairing_people = set(on_duty_ids)
        pairing_people.update((detail.get('assignment') or {}).keys())
        pairing_people.update((detail.get('assignment') or {}).values())
        for s in shifts_to_check:
            pairing_people.update(p['person_id'] for p in (s.get('participants') or ()) if p.get('person_id'))
        target_shift_ids = set(affected_ids)
        for row in observations:
            row_code = row.get('code')
            if row.get('shift_id') not in target_shift_ids or row_code not in _SUPERVISION_OBSERVATION_CATEGORIES:
                continue
            row_detail = row.get('detail') or {}
            row_people = {row.get('person_id'), row_detail.get('supervisor_person_id'), *(row_detail.get('person_ids') or ())} - {None}
            if not row_people.intersection(pairing_people):
                continue
            if row_code in {'UNAVAILABLE', 'EXTERNAL_ROTATION'}:
                add_blocker('UNAVAILABLE', 'unavailable', _UNAVAILABLE_MESSAGE,
                            person_id=row.get('person_id'), blocker_rule_id=row.get('rule_id'))
            else:
                add_blocker(row_code, _SUPERVISION_OBSERVATION_CATEGORIES[row_code],
                            row.get('message', '') or row_code,
                            person_id=row.get('person_id'), blocker_rule_id=row.get('rule_id'))
        if detail_reason == 'capacity' and not any(b['category'] == 'capacity' for b in blockers):
            add_blocker('SUPERVISOR_CAPACITY', 'capacity',
                        'Supervisor capacity limits prevented a more even pairing on this session.')

    # 5. Select truthful reason_code and plain-English message.
    blocker_categories = {b['category'] for b in blockers}
    if status == 'not_configured':
        reason_code, message = 'tiebreak_not_configured', 'The supervision spread tie-break was not run.'
    elif status == 'search_ended_early':
        reason_code = stop_reason_code or 'search_ended_early'
        message = _EARLY_STOP_MESSAGES.get(reason_code, _EARLY_STOP_MESSAGES['search_ended_early'])
    elif session_mode == 'single_supervisor':
        reason_code = 'single_supervisor_session'
        message = ('A more even supervision pairing was unavailable because only one supervisor is on duty for this session.'
                   if scope == 'session' else
                   'A more even supervision pairing was unavailable across the week because the supervised sessions had only one supervisor on duty.')
    elif 'fixed_assignment' in blocker_categories:
        reason_code, message = 'fixed_or_locked', _STRUCTURAL_MESSAGES['fixed_or_locked']
    elif 'eligibility' in blocker_categories:
        reason_code = 'eligibility_mismatch'
        if few_eligible_of_many is not None:
            duty_n, elig_n = few_eligible_of_many
            elig_words = 'only 1 is eligible' if elig_n == 1 else 'none are eligible'
            message = (f'A more even supervision pairing was unavailable under the proven priorities because '
                       f'{duty_n} supervisors are on duty, but {elig_words} for these trainees.')
        else:
            message = _STRUCTURAL_MESSAGES['eligibility_mismatch']
    elif 'capacity' in blocker_categories:
        reason_code, message = 'capacity_limit', _STRUCTURAL_MESSAGES['capacity_limit']
    elif 'unavailable' in blocker_categories:
        reason_code, message = 'unavailability', _STRUCTURAL_MESSAGES['unavailability']
    elif session_mode == 'mixed':
        reason_code = 'single_supervisor_session'
        message = 'A more even supervision pairing was unavailable under the proven priorities because some supervised sessions in the week had only one supervisor on duty.'
    else:
        reason_code, message = 'higher_priority_constraints', _STRUCTURAL_MESSAGES['higher_priority_constraints']

    counts = list(actual.values())
    type_name = ((shift.get('type_snapshot') or {}).get('name')
                 or ((data.get('types') or {}).get(shift.get('assignment_type_id')) or {}).get('name')) if shift else None
    return {
        'rule_id': rule_id,
        'shift_id': shift_id,
        'assignment_type_name': _bound_text(type_name, MAX_SUPERVISION_SPREAD_NAME_LENGTH),
        'start': _bound_text(start or (shift.get('start') if shift else None), MAX_SUPERVISION_SPREAD_NAME_LENGTH),
        'end': _bound_text(end or (shift.get('end') if shift else None), MAX_SUPERVISION_SPREAD_NAME_LENGTH),
        'severity': _bound_text(severity or 'warning', MAX_SUPERVISION_SPREAD_NAME_LENGTH),
        'code': 'SUPERVISION_SPREAD_EXPLANATION',
        'finding_code': finding_code,
        'scope': scope,
        'session_mode': session_mode,
        'status': status,
        'reason_code': reason_code,
        'proven': spread_proven,
        'actual': _bound_people_counts(actual),
        'maximum': safe_detail.get('maximum', max(counts, default=None)),
        'minimum': safe_detail.get('minimum', min(counts, default=None)),
        'blockers': blockers[:MAX_SUPERVISION_SPREAD_BLOCKERS],
        'detail': safe_detail,
        'message': _bound_text(message, MAX_SUPERVISION_SPREAD_MESSAGE_LENGTH),
    }


def _spread_sort_key(row):
    """Order uneven supervision explanations most-uneven-first with deterministic tie-breaking."""
    vals = list((row.get('actual') or {}).values())
    if len(vals) >= 2:
        gap, max_load = max(vals) - min(vals), max(vals)
    elif len(vals) == 1:
        gap = max_load = vals[0]
    else:
        mx, mn = row.get('maximum'), row.get('minimum')
        gap = max(0, mx - mn) if isinstance(mx, int) and isinstance(mn, int) else 0
        max_load = mx if isinstance(mx, int) else 0
    return (-gap, -max_load, str(row.get('start') or ''), str(row.get('shift_id') or ''),
            str(row.get('rule_id') or ''), str(row.get('finding_code') or ''))


def explain_supervision_spread(data, validation, objectives, *, deadline_seconds=1.5, check_stop=None):
    """Explain uneven supervision pairings separately from allocation_diagnostics/warnings.

    Returns ``(explanations, omitted_count)`` sorted most-uneven-first and bounded to
    ``MAX_SUPERVISION_SPREAD_EXPLANATIONS``. Respects ``check_stop`` between sessions and a
    bounded local ``deadline_seconds`` allowance without mutating caller snapshots.
    """
    from .validation import effective_type_definition, finding_observations, inactive

    started = time.monotonic()
    deadline = started + deadline_seconds if deadline_seconds is not None else None
    observations = list(finding_observations(validation))
    shifts_by_id = {s['id']: s for s in data.get('shifts', ()) if isinstance(s, dict) and s.get('id')}
    coverage_by_shift = {}
    for row in (validation or {}).get('coverage') or ():
        if row.get('shift_id'):
            coverage_by_shift.setdefault(row['shift_id'], []).append(row)
    isolated_ctx = _isolated_diagnostic_context(data)
    active_sup_limits = [
        p for p in isolated_ctx.get('policies', ())
        if isinstance(p, dict) and p.get('status', 'active') == 'active' and p.get('active', True)
        and ((p.get('definition') or {}).get('rule') or {}).get('kind') == 'supervision_limit'
    ]

    candidates = []
    explained_session_shifts = set()
    for finding in observations:
        if finding.get('code') != 'SUPERVISION_LEVEL':
            continue
        detail = finding.get('detail') or {}
        actual = detail.get('actual') or {}
        counts = list(actual.values())
        raw_gap = detail.get('maximum_gap')
        gap = raw_gap if isinstance(raw_gap, int) and raw_gap >= 0 else 1
        sid = finding.get('shift_id')
        on_duty_map = _shift_supervisors(shifts_by_id.get(sid) if sid else None, coverage_by_shift.get(sid))
        on_duty_count = len(set(on_duty_map.keys()) | set(actual.keys())) if on_duty_map is not None else len(actual)
        if len(counts) >= 2:
            uneven = max(counts) - min(counts) > gap
        elif len(counts) == 1:
            uneven = (detail.get('reason') in {'no_eligible_supervisor', 'eligibility', 'capacity', 'unpaired', 'unavoidable_gap'}
                      or (on_duty_count >= 2 and counts[0] > gap))
        else:
            uneven = detail.get('reason') in {'no_eligible_supervisor', 'eligibility', 'unpaired'}
        if not uneven:
            continue
        shift = shifts_by_id.get(sid) if sid else None
        candidates.append({
            'shift_id': sid, 'actual': actual, 'detail': detail,
            'rule_id': finding.get('rule_id'), 'start': finding.get('start') or (shift.get('start') if shift else None),
            'end': finding.get('end') or (shift.get('end') if shift else None),
            'severity': finding.get('severity'), 'finding_code': 'SUPERVISION_LEVEL',
            'maximum': detail.get('maximum'), 'minimum': detail.get('minimum'),
        })
        if detail.get('within') != 'calendar_week' and sid:
            explained_session_shifts.add(sid)

    focus_ids = set(data.get('focus_ids') or ())
    for shift in data.get('shifts', ()):
        if not isinstance(shift, dict) or not shift.get('id'):
            continue
        sid = shift['id']
        if sid in explained_session_shifts or inactive(shift) or (focus_ids and sid not in focus_ids):
            continue
        if (shift.get('type_snapshot') or {}).get('definition') is not None:
            sup_cfg = effective_type_definition(isolated_ctx, shift).get('supervision')
        else:
            sup_cfg = ((isolated_ctx.get('types') or {}).get(shift.get('assignment_type_id')) or {}).get('definition', {}).get('supervision')
        participants = shift.get('participants') or ()
        if not (sup_cfg and sup_cfg.get('require_pairing')) and not any(p.get('supervisor_person_id') for p in participants):
            continue
        actual = _shift_supervisors(shift, coverage_by_shift.get(sid)) or {}
        if len(actual) < 2:
            continue
        maximum, minimum = max(actual.values()), min(actual.values())
        if maximum - minimum <= 1:
            continue
        detail = {'actual': actual, 'maximum': maximum, 'minimum': minimum,
                  'supervisors': len(actual), 'trainees': sum(actual.values())}
        candidates.append({
            'shift_id': sid, 'actual': actual, 'detail': detail, 'rule_id': None,
            'start': shift.get('start'), 'end': shift.get('end'),
            'severity': 'warning', 'finding_code': 'UNEVEN_SUPERVISION_PAIRING',
            'maximum': maximum, 'minimum': minimum,
        })

    candidates.sort(key=_spread_sort_key)
    if not candidates:
        if check_stop is not None:
            check_stop()
        return [], 0

    spread_rows = []
    for cand in candidates[:MAX_SUPERVISION_SPREAD_EXPLANATIONS]:
        if check_stop is not None:
            check_stop()
        if deadline is not None and time.monotonic() >= deadline:
            break
        spread_rows.append(_supervision_spread_explanation(
            data, observations, objectives,
            shift_id=cand['shift_id'], actual=cand['actual'], detail=cand['detail'],
            rule_id=cand['rule_id'], start=cand['start'], end=cand['end'],
            severity=cand['severity'], finding_code=cand['finding_code'],
            shifts_by_id=shifts_by_id, coverage_by_shift=coverage_by_shift,
            ctx=isolated_ctx, active_sup_limits=active_sup_limits,
        ))
    return spread_rows, len(candidates) - len(spread_rows)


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

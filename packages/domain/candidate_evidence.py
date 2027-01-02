"""Source-linked candidate exclusions; never an overall feasibility proof."""

from bisect import bisect_left, bisect_right
from copy import deepcopy
from collections import Counter, defaultdict
from datetime import timedelta
import math
from .recurrence import inactive, series_definition, series_placement_allowed
from .time import now as clock_now
from .time import aware, overlaps, local_midnight
from .validation import (_effective_type_definition_view, _midnight, _qualification_key, _qualification_points,
                         _qualification_setup, qualification_failures, qualified, within_dates, blocking_restrictions,
                         capabilities_for, is_trainee, named_people, participation_for, person_rows, is_open_extra_cover,
                         coverage_boundaries, coverage_boundary_inputs, effective_type_definition, finding_observations,
                         rule_coverage_people, every_day_all_day, policy_session_scope, restricted_intervals,
                         scope_intervals, session_matches, type_department)

_DEFAULT_BLOCKING_RESTRICTIONS = blocking_restrictions


def _copy_failure(row):
    """Return a detached copy of a qualification failure dict without deepcopy overhead on flat values."""
    copied = {}
    for key, value in row.items():
        value_type = type(value)
        if value_type is list:
            copied[key] = list(value)
        elif value_type is dict or value_type is set:
            copied[key] = deepcopy(value)
        else:
            copied[key] = value
    return copied


def _qualification_failures_cached(data, person_id, shift, definition, a, b, *, setup=None):
    """Return cached tuple of qualification failure dicts using interval-indexed keys when safe, else None."""
    failures_cache = data.get('_qualification_failures_cache')
    if failures_cache is None:
        return None
    dates_cache = data.get('_person_dates_cache')
    person = data.get('people', {}).get(person_id) if dates_cache is not None else None
    if person is not None and person.get('active', True) and a < b:
        points = _qualification_points(data, person_id, dates_cache)
        idx_a = bisect_right(points, a)
        if idx_a == bisect_left(points, b):
            duty_cats, duty_progs = data.get('_duty_categories'), data.get('_duty_programmes')
            try:
                ikey = ('q_interval', person_id, *(setup if setup is not None else _qualification_setup(data, shift, definition)), idx_a)
                entry = failures_cache.get(ikey)
            except (KeyError, TypeError):
                entry = None
                ikey = None
            if ikey is not None:
                if entry is None or entry[0] is not duty_cats or entry[1] is not duty_progs:
                    entry = failures_cache[ikey] = (
                        duty_cats, duty_progs,
                        tuple(qualification_failures(data, person_id, shift, definition, a, b)),
                    )
                return entry[2]
    qkey = _qualification_key(data, person_id, shift, definition, a, b)
    cached = failures_cache.get(qkey)
    if cached is None:
        cached = tuple(qualification_failures(data, person_id, shift, definition, a, b))
        failures_cache[qkey] = cached
    return cached


def focused_candidate_people(data, shift):
    """Rule checks cover every person in each active focused session, including fixed work."""
    return data.get('people', {}) if not inactive(shift) and shift['id'] in data.get('focus_ids', ()) else ()


def placement_exclusions(evidence, *, retained):
    """Overtime permission gates a new extra-cover placement. A kept booking already supplies cover."""
    return [reason for reason in evidence['exclusions'] if not retained or reason['code'] != 'OVERTIME_NOT_ALLOWED']


def _booked_cover(data, shift, people, inputs):
    """The parts of the duty between the check's own cuts, each with those of these booked people who cover it."""
    points = sorted(coverage_boundaries(data, shift, shift['start'], shift['end'], inputs=inputs))
    return [(a, b, people & {p['person_id'] for p in rule_coverage_people(
        data, shift, a, b, overlap_pairs=data.get('_kept_double_booked'))}) for a, b in zip(points, points[1:])]


def direct_coverage_shortages(data, evidence, editable, *, definitions=None, population_filter=None,
                              capabilities_reader=None, trainee_checker=None):
    """Prove distinct headcount/capability upper bounds, never full feasibility.

    A booked person covers as the check counts them, part by part: during leave with a stored reason, or on one side of a
    break. That holds for a booking the run may move too: the rota as it stands is a plan. A new placement needs the whole duty."""
    from .generation_scope import population_allows
    check = data.get('_check_budget')
    evidence_by_shift = defaultdict(dict)
    for row in evidence:
        evidence_by_shift[row['shift_id']][row['person_id']] = row
    findings = []
    checked_at = clock_now().isoformat()
    rule_names = {p['id']: p['name'] for p in data['policies']}
    capabilities = data.get('_duty_capabilities') or data.get('capabilities', {})
    zone = data['organisation']['timezone']
    people_ids = tuple(data['people'])
    focus_ids = data['focus_ids'] if isinstance(data['focus_ids'], (set, frozenset)) else set(data['focus_ids'])
    # Precompute sorted authority cutpoints once across all grants and capabilities.
    cutpoint_dates = set()
    for row in data['grants']:
        if row.get('starts_on'):
            cutpoint_dates.add(row['starts_on'])
        if row.get('ends_on'):
            cutpoint_dates.add(row['ends_on'])
    for row in capabilities.values():
        if row.get('starts_on'):
            cutpoint_dates.add(row['starts_on'])
        if row.get('ends_on'):
            cutpoint_dates.add(row['ends_on'])
    authority_cutpoints = sorted({_midnight(day_text, zone) for day_text in cutpoint_dates})
    if population_filter is None:
        pop_cache = {}

        def allowed_pop(shift, pid):
            key = (shift['id'], pid)
            ans = pop_cache.get(key)
            if ans is None:
                ans = pop_cache[key] = population_allows(data, shift, pid)
            return ans
    else:
        allowed_pop = population_filter
    cap_for = capabilities_reader or (lambda pid, shift, a, b: capabilities_for(data, pid, shift, a, b))
    trainee_fn = trainee_checker or (lambda supervision, pid, a, b, shift: is_trainee(
        data, supervision,
        {'person_id': pid, 'participation': 'staff', '_shift': shift}, a, b, shift))
    boundary_inputs = None
    for shift in data['shifts']:
        if check is not None:
            check()
        if inactive(shift) or shift['id'] not in focus_ids:
            continue
        sid = shift['id']
        start, end = aware(shift['start']), aware(shift['end'])
        existing = {p['person_id'] for p in shift['participants']}
        is_editable = sid in editable
        evidence_by_person = evidence_by_shift.get(sid, {})
        candidates = []
        available = []
        partial = set()
        for pid in people_ids:
            if check is not None:
                check()
            row = evidence_by_person.get(pid)
            if row is None:
                row = candidate_evidence(data, pid, shift)
            in_existing = pid in existing
            raw_exclusions = row['exclusions']
            if not raw_exclusions:
                reasons = []
            elif in_existing:
                reasons = [r for r in raw_exclusions if r['code'] != 'OVERTIME_NOT_ALLOWED']
            else:
                reasons = list(raw_exclusions)
            if not in_existing:
                if not allowed_pop(shift, pid):
                    reasons.append({'code': 'OUTSIDE_GENERATION_POPULATION', 'shift_id': sid})
                if not is_editable:
                    reasons.append({'code': 'DUTY_NOT_EDITABLE', 'shift_id': sid})
            cand = {'person_id': pid, 'exclusions': reasons}
            candidates.append(cand)
            if not reasons:
                available.append(cand)
            elif in_existing:
                partial.add(pid)
        definition = definitions[sid] if definitions is not None and sid in definitions else _effective_type_definition_view(data, shift)
        supervision = definition.get('supervision')
        parts = [(start, end, frozenset())]
        if partial:
            boundary_inputs = boundary_inputs or coverage_boundary_inputs(data)
            parts = _booked_cover(data, shift, partial, boundary_inputs)
            covering = frozenset().union(*(people for _, _, people in parts))
            if covering:
                available = [c for c in candidates if not c['exclusions'] or c['person_id'] in covering]
        # A pool containing only whole-duty trainees cannot supervise itself.
        # Keep this necessary condition conservative when ranks change mid-duty.
        if supervision and available and all(
                trainee_fn(supervision, c['person_id'], start, end, shift)
                for c in available):
            sup_reason = {'code': 'SUPERVISION_UNAVAILABLE',
                          'capability_id': supervision['capability_id'],
                          'assignment_type_id': shift['assignment_type_id'], 'type_revision': shift['type_revision']}
            for candidate in available:
                candidate['exclusions'].append(dict(sup_reason))
            if not partial:
                available = []
        # Optional type floors cannot prove infeasibility: the model may leave this session empty.
        if is_open_extra_cover(definition):
            continue
        unexcluded_ids = None if partial else [c['person_id'] for c in candidates if not c['exclusions']]
        for position, requirement in enumerate(definition['requirements']):
            a = start + timedelta(minutes=requirement['from_minute'])
            b = start + timedelta(minutes=requirement['to_minute']) if requirement.get('to_minute') is not None else end
            if not start <= a < b <= end:
                continue
            checks = [(a, b, requirement['minimum'], None, f'definition.requirements.{position}.minimum')]
            req_caps = requirement['capabilities']
            if req_caps:
                # Grants and capabilities can change at local midnight during overnight
                # duties. Check each authority interval instead of intersecting people
                # across the whole duty and falsely declaring a shortage.
                lo_idx = bisect_right(authority_cutpoints, a)
                hi_idx = bisect_left(authority_cutpoints, b)
                points = [a, *authority_cutpoints[lo_idx:hi_idx], b]
                for clause_index, clause in enumerate(req_caps):
                    checks.extend((lo, hi, clause['minimum'], clause['capability_id'],
                        f'definition.requirements.{position}.capabilities.{clause_index}.minimum')
                        for lo, hi in zip(points, points[1:]))
            for lo, hi, minimum, capability, path in checks:
                if check is not None:
                    check()
                # Fast path: prove count >= minimum without allocating per-candidate explanation dicts.
                if not partial:
                    if capability is None:
                        if len(unexcluded_ids) >= minimum:
                            continue
                    else:
                        matched = 0
                        for pid in unexcluded_ids:
                            if check is not None:
                                check()
                            if capability in cap_for(pid, shift, lo, hi):
                                matched += 1
                                if matched >= minimum:
                                    if check is not None:
                                        check()
                                    break
                        if matched >= minimum:
                            continue
                else:
                    all_met = True
                    for part_a, part_b, covers in parts:
                        seg_a, seg_b = max(part_a, lo), min(part_b, hi)
                        if seg_a >= seg_b:
                            continue
                        matched = 0
                        for candidate in candidates:
                            if check is not None:
                                check()
                            pid = candidate['person_id']
                            ex = candidate['exclusions']
                            if ex and (pid not in covers or any(r['code'] == 'SUPERVISION_UNAVAILABLE' for r in ex)):
                                continue
                            if capability and capability not in cap_for(pid, shift, seg_a, seg_b):
                                continue
                            matched += 1
                            if matched >= minimum:
                                if check is not None:
                                    check()
                                break
                        if matched < minimum:
                            all_met = False
                            break
                    if all_met:
                        continue
                # Slow path: a real shortage exists; build full per-candidate diagnostics verbatim.
                considered = eligible = None
                for part_a, part_b, covers in parts:
                    part_a, part_b = max(part_a, lo), min(part_b, hi)
                    if part_a >= part_b:
                        continue
                    judged = []
                    for candidate in candidates:
                        if check is not None:
                            check()
                        pid = candidate['person_id']
                        reasons = [r for r in candidate['exclusions']
                                   if pid not in covers or r['code'] == 'SUPERVISION_UNAVAILABLE']
                        if capability and capability not in cap_for(pid, shift, part_a, part_b):
                            reasons.append({'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': capability,
                                'existing_record_ids': [g['id'] for g in person_rows(data, 'grants', pid)
                                    if g['capability_id'] == capability]})
                        judged.append({'person_id': pid, 'exclusions': reasons})
                    here = [p['person_id'] for p in judged if not p['exclusions']]
                    if eligible is None or len(here) < len(eligible):
                        considered, eligible = judged, here
                if len(eligible) >= minimum:
                    continue
                label = capabilities.get(capability, {}).get('name') if capability else None
                missing = minimum - len(eligible)
                message = f"Needs {'at least ' if eligible else ''}{missing} more {'person' if missing == 1 else 'people'}"
                message += (f" with {label}" if label else '') + ' for this interval — '
                message += (f"at most {len(eligible)} eligible {'person' if len(eligible) == 1 else 'people'} could work it"
                            if eligible else 'nobody eligible is free')
                blocker_labels = {'PERSON_INACTIVE': 'inactive staff', 'MEMBERSHIP_MISSING': 'department membership',
                    'RANK_NOT_ALLOWED': 'rank eligibility', 'ELIGIBILITY_MISSING': 'clinic eligibility',
                    'PROGRAMME_MISSING': 'programme membership',
                    'UNAVAILABLE': 'unavailability', 'EXTERNAL_ROTATION': 'rotation away from the department',
                    'DUTY_NOT_EDITABLE': 'session outside this run', 'OUTSIDE_GENERATION_POPULATION': 'outside the selected group', 'SUPERVISION_UNAVAILABLE': 'no eligible supervisor',
                    'CAPABILITY_NOT_GRANTED': f'missing {label}' if label else 'missing required skills',
                    'OVERTIME_NOT_ALLOWED': 'not eligible for overtime on this duty'}
                blockers = Counter(blocker for candidate in considered for blocker in {
                    rule_names.get(reason.get('rule_id'), 'a scheduling restriction') if reason['code'] == 'RESTRICTION'
                    else blocker_labels.get(reason['code']) for reason in candidate['exclusions']} if blocker)
                if blockers:
                    main = min(blockers, key=lambda blocker: (-blockers[blocker], blocker))
                    message += f" (main blocker: {main})"
                findings.append({'code': 'INSUFFICIENT_CAPABILITY_CANDIDATES' if capability else 'INSUFFICIENT_WHOLE_DUTY_CANDIDATES',
                    'proof_kind': 'necessary_condition', 'proven': True,
                    'workspace_id': data['workspace']['id'], 'shift_id': sid,
                    'start': lo.isoformat(), 'end': hi.isoformat(), 'service_ids': list(shift['service_ids']),
                    'assignment_type_id': shift['assignment_type_id'], 'type_revision': shift['type_revision'],
                    'requirement_name': shift['type_snapshot']['name'], 'capability_id': capability,
                    'capability_name': label, 'requirement_path': path,
                    'required': minimum, 'available_upper_bound': len(eligible),
                    'unit': 'distinct_people', 'available_person_ids': eligible, 'candidates': considered,
                    'input_fingerprint': data['fingerprint'], 'checked_at': checked_at,
                    'message': (f"This session is locked with {len(eligible)} of {minimum} {'person' if minimum == 1 else 'people'}"
                                + (f" with {label}" if label else '') + '. Unlock it or add someone by hand.')
                               if shift['locked'] else message,
                    'boundary': 'Rest, competing duties, supervision and workload can reduce this upper bound further. Other conflicts have not been ruled out.'})
    return findings


def potential_candidate_people(data, shifts):
    """A necessary audience bound; ordinary or supervised sessions still need every person checked."""
    people = set()
    for shift in shifts:
        definition = series_definition(shift)
        if not definition.get('usual_assignees_fixed') or effective_type_definition(data, shift).get('supervision'):
            return None
        people.update(definition.get('default_person_ids', []))
        people.update(p['person_id'] for p in shift.get('participants', []))
    return people


_CANDIDATE_EVIDENCE_BOUNDARY = (
    'Other assignments, rest, workload and supervision are not checked here.'
)
_FROZEN_LIST = object()
_FROZEN_DICT = object()


def _freeze_value(value):
    t = type(value)
    if t is str or t is int or t is bool or value is None or t is float:
        return value
    if t is list:
        return (_FROZEN_LIST, *(_freeze_value(item) for item in value))
    if t is dict:
        items = [_FROZEN_DICT]
        for k, v in value.items():
            items.append(k)
            items.append(_freeze_value(v))
        return tuple(items)
    if t is tuple:
        return tuple(_freeze_value(item) for item in value)
    return deepcopy(value)


def _thaw_value(value):
    t = type(value)
    if t is str or t is int or t is bool or value is None or t is float:
        return value
    if t is tuple:
        if value:
            tag = value[0]
            if tag is _FROZEN_LIST:
                return [_thaw_value(item) for item in value[1:]]
            if tag is _FROZEN_DICT:
                return {
                    value[i]: _thaw_value(value[i + 1])
                    for i in range(1, len(value), 2)
                }
        return tuple(_thaw_value(item) for item in value)
    return deepcopy(value)


def _freeze_reasons(reasons):
    if not reasons:
        return ()
    frozen = []
    for reason in reasons:
        items = []
        for k, v in reason.items():
            items.append(k)
            items.append(_freeze_value(v))
        frozen.append(tuple(items))
    return tuple(frozen)


def _thaw_reasons(frozen):
    if not frozen:
        return []
    return [{reason[i]: _thaw_value(reason[i + 1]) for i in range(0, len(reason), 2)}
            for reason in frozen]


def candidate_eligible(data, person_id, shift):
    """Boolean audience checks need no detailed evidence for a disallowed fixed outsider."""
    if not series_placement_allowed(data, shift, person_id):
        return False
    a, b = aware(shift['start']), aware(shift['end'])
    if candidate_evidence is not _CANDIDATE_EVIDENCE_IMPL:
        definition = _effective_type_definition_view(data, shift)
        return (qualified(data, person_id, shift, definition, a, b)
                and candidate_evidence(data, person_id, shift)['eligible_and_available'])
    evidence_cache = (data.get('_candidate_evidence_cache')
                      if '_candidate_evidence_policy_source' in data else None)
    if evidence_cache is not None:
        policy_source = data.get('_candidate_evidence_policy_source', data.get('policies'))
        bucket = evidence_cache.get(id(policy_source))
        if bucket is not None and bucket[0] is policy_source:
            frozen = bucket[1].get((shift['id'], person_id, a, b))
            if frozen is not None:
                return not frozen
    definition = _effective_type_definition_view(data, shift)
    if not qualified(data, person_id, shift, definition, a, b):
        return False
    if definition.get('extra_cover', False):
        from .generation import allocation_overtime_allowed
        if not allocation_overtime_allowed(data, shift, person_id):
            return False
    if _absence_exclusions(data, person_id, a, b):
        return False
    return next(blocking_restrictions(data, person_id, shift, a, b), None) is None


def _absence_exclusions(data, person_id, a, b):
    """Complete absence reasons, shared only inside one immutable evaluation."""
    cache = data.get('_candidate_absence_cache')
    key = person_id, a, b
    if cache is not None and key in cache:
        return [dict(row) for row in cache[key]]
    reasons = []
    zone = data['organisation']['timezone']
    for row in person_rows(data, 'rotations', person_id):
        if (row['person_id'] == person_id and not row.get('department_available', True)
                and within_dates(row, a, b, zone)):
            reasons.append({'code': 'EXTERNAL_ROTATION', 'record_id': row['id'],
                            'starts_on': row['starts_on'], 'ends_on': row.get('ends_on')})
    for row in person_rows(data, 'availability', person_id):
        if row['person_id'] == person_id and overlaps(a, b, aware(row['start']), aware(row['end'])):
            reasons.append({'code': 'UNAVAILABLE', 'record_id': row['id'],
                            'start': row['start'], 'end': row['end']})
    if cache is not None:
        cache[key] = tuple(tuple(row.items()) for row in reasons)
    return reasons


def admission_exclusions(data, person_id, shift, definition, *, existing_people=None):
    """The recurring pool and overtime authority a new placement needs, as in candidate admission."""
    reasons = []
    if not series_placement_allowed(data, shift, person_id, existing_people=existing_people):
        reasons.append({'code': 'USUAL_ASSIGNEES_FIXED', 'series_id': shift.get('series_id')})
    if definition.get('extra_cover', False):
        from .generation import allocation_overtime_allowed
        if not allocation_overtime_allowed(data, shift, person_id):
            reasons.append({'code': 'OVERTIME_NOT_ALLOWED', 'assignment_type_id': shift['assignment_type_id']})
    return reasons


def candidate_evidence(data, person_id, shift, *, definition=None):
    """`definition`: the duty's effective settings, when the caller already read them for other people."""
    a, b = aware(shift['start']), aware(shift['end'])
    if definition is None:
        definition = _effective_type_definition_view(data, shift)
    evidence_cache = (data.get('_candidate_evidence_cache')
                      if '_candidate_evidence_policy_source' in data else None)
    policy_source = data.get('_candidate_evidence_policy_source', data.get('policies'))
    entry_key = (shift['id'], person_id, a, b)
    if evidence_cache is not None:
        bucket = evidence_cache.get(id(policy_source))
        if bucket is not None and bucket[0] is policy_source:
            frozen = bucket[1].get(entry_key)
            if frozen is not None:
                return {'person_id': person_id, 'shift_id': shift['id'],
                        'start': shift['start'], 'end': shift['end'],
                        'eligible_and_available': not frozen,
                        'exclusions': _thaw_reasons(frozen),
                        'boundary': _CANDIDATE_EVIDENCE_BOUNDARY}
    qualification_cache = data.get('_qualification_evidence_cache')
    known = False
    if qualification_cache:
        try:
            qualification_key = _qualification_key(data, person_id, shift, definition, a, b)
            known = qualification_cache.get(qualification_key) is True
        except (KeyError, TypeError):
            pass  # Canonical evidence below retains malformed-input validation and errors.
    if known:
        reasons = []
    else:
        cached = _qualification_failures_cached(data, person_id, shift, definition, a, b)
        if cached is not None:
            reasons = [_copy_failure(row) for row in cached]
        else:
            reasons = qualification_failures(data, person_id, shift, definition, a, b)
    reasons.extend(admission_exclusions(data, person_id, shift, definition))
    reasons.extend(_absence_exclusions(data, person_id, a, b))
    for policy in blocking_restrictions(data, person_id, shift, a, b):
        reasons.append({'code': 'RESTRICTION', 'rule_id': policy['id'],
                        'rule_revision': policy['revision']})
    result = {'person_id': person_id, 'shift_id': shift['id'],
              'start': shift['start'], 'end': shift['end'],
              'eligible_and_available': not reasons, 'exclusions': reasons,
              'boundary': _CANDIDATE_EVIDENCE_BOUNDARY}
    if evidence_cache is not None:
        source_id = id(policy_source)
        bucket = evidence_cache.get(source_id)
        if bucket is None or bucket[0] is not policy_source:
            # Keep policy_source beside its id to prevent stale address reuse.
            bucket = (policy_source, {})
            evidence_cache[source_id] = bucket
        bucket[1][entry_key] = _freeze_reasons(reasons)
    return result


_CANDIDATE_EVIDENCE_IMPL = candidate_evidence


_MEASURE_DETAIL_KEYS = frozenset({
    'amount', 'actual', 'expected', 'low', 'high', 'required', 'available',
    'available_upper_bound', 'required_hours', 'actual_hours', 'maximum',
    'scheduled', 'capacity', 'scheduled_sessions', 'trainees', 'qualified_supervisors',
})


def _freeze_identity(value):
    """Fast hashable normalization equivalent to snapshot_hash for finding detail keys."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, dict):
        return tuple((k, _freeze_identity(v)) for k, v in sorted(value.items()))
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_identity(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze_identity(item) for item in value), key=repr))
    return repr(value)


def _has_missing_measure(finding):
    if finding.get('proven') is False or finding.get('implementation_error'):
        return True
    detail = finding.get('detail')
    if not isinstance(detail, dict):
        return False
    if any(detail[k] is None or (type(detail[k]) is float and not math.isfinite(detail[k]))
           for k in _MEASURE_DETAIL_KEYS if k in detail):
        return True
    if finding.get('code') == 'BALANCE_PAIR' and 'partners' in detail:
        return any(p.get(k) is None or (type(p.get(k)) is float and not math.isfinite(p.get(k)))
                   for p in detail['partners'] for k in ('expected', 'actual'))
    return False


def quota_balance_finding(finding):
    from .fairness import parse_quota_goal_id
    return (finding['code'] == 'BALANCE_GOAL'
            and parse_quota_goal_id((finding.get('detail') or {}).get('goal_id')) is not None)


def quota_finding(finding):
    from .quotas import quota_deviation_direction
    return (finding['code'].startswith('QUOTA_') or finding['code'] == 'TARGET_OVERRIDE_STALE'
            or quota_deviation_direction(finding) is not None or quota_balance_finding(finding))


def standalone_balance_finding(finding):
    return finding['code'] in {'BALANCE_GOAL', 'BALANCE_PAIR'} and not quota_balance_finding(finding)


def unresolved_quota_finding(finding):
    from .quotas import quota_deviation_direction
    return (finding['severity'] == 'error' and quota_finding(finding)
            and quota_deviation_direction(finding) is None)


def quotas_complete(check):
    return (check.get('quota_report') or {}).get('complete', True)


def with_unresolved_quotas(findings, *checks):
    """An incomplete report cannot certify a fill, even when it repeats a baseline error."""
    unresolved = {candidate_finding_key(row): row for check in checks
                  if not quotas_complete(check)
                  for row in finding_observations(check) if unresolved_quota_finding(row)}
    return ([*unresolved.values(), *(row for row in findings if candidate_finding_key(row) not in unresolved)]
            if unresolved else findings)


def candidate_finding_key(finding):
    """Keep the complete checked constraint identity, including session-only findings."""
    from .conditions import counting_key
    from .quotas import quota_deviation_direction
    if finding.get('code') == 'HANDOVER_OVERLAP':
        from .feasibility import _comparison_parts
        return (finding['code'], finding.get('rule_id'), finding.get('shift_id'), _comparison_parts(finding)[0])
    detail = finding.get('detail') or {}
    # Keep the rule, line/slot, interval and bucket while the measured attendance can change.
    ignored_detail = {
        'actual', 'amount', 'difference', 'required', 'available', 'maximum', 'scheduled',
        'required_hours', 'actual_hours', 'capacity', 'scheduled_sessions', 'trainees',
        'qualified_supervisors', 'available_upper_bound', 'available_eligible', 'display',  # noqa: E501
        'rule_tier', 'stood_on', 'lead_rejection_dimensions', 'lead_tier_summary',
        'lead_candidate_count', 'lead_rejected_candidate_count'}
    detail_identity = {key: value for key, value in detail.items() if key not in ignored_detail}  # noqa: E501
    if (direction := quota_deviation_direction(finding)) is not None:
        # Staffing changes assignments in a fixed rota: the effective threshold and direction identify the bound;
        # per-assignment attribution varies as duties are added or removed.
        for field in ('affected_shift_ids', 'contributing_assignments'):
            detail_identity.pop(field, None)
        detail_identity.update(amount=detail.get('amount'), direction=direction)
    if quota_balance_finding(finding):
        detail_identity.pop('planned', None)
    # Window and duty-pair findings cite a focused duty; their window or explicit pair identifies the obligation.
    cited = (direction is not None
             or finding.get('code') in {'MAX_DUTIES', 'MAX_HOURS', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS'}
             or {'previous_shift_id', 'next_shift_id'} <= detail.keys()
             or {'from_shift_id', 'to_shift_id'} <= detail.keys())
    shift_id = None if cited else finding.get('shift_id')
    return (finding.get('code'), finding.get('rule_id'), shift_id, finding.get('person_id'),
            finding.get('start'), finding.get('end'), detail.get('line'), detail.get('slot'),
            counting_key(detail), _freeze_identity(detail_identity))


def new_candidate_findings(before, after):
    """Return new/worsened observations; existing baseline errors do not block a candidate."""
    from .feasibility import compare_findings
    from .generation import COVERAGE_CODES
    before_rows = list(finding_observations(before))
    after_rows = list(finding_observations(after))
    if not after_rows:
        return []
    key_memo = {}

    def fkey(row):
        rid = id(row)
        cached = key_memo.get(rid)
        if cached is None:
            cached = candidate_finding_key(row)
            key_memo[rid] = cached
        return cached

    def coverage(row):
        return row.get('code') in COVERAGE_CODES and row.get('severity') == 'error'

    def compared_together(row):
        return coverage(row) or standalone_balance_finding(row)

    def compare_rows(old, new):
        return compare_findings(
            {'findings': old, '_plain_findings': True},
            {'findings': new, '_plain_findings': True},
            severities=('error', 'warning'), protect_intervals=True)['new_or_worse_findings']

    def shared_rows(rows):
        for row in rows:
            if not compared_together(row):
                continue
            detail = row.get('detail') or {}
            if row['code'] == 'SUPERVISION_GAP' and {'required', 'available'} <= detail.keys():
                # Raw supervision counts duplicate the canonical measures, not the constraint identity.
                row = {**row, 'detail': {key: value for key, value in detail.items()
                                        if key not in {'trainees', 'qualified_supervisors'}}}
            yield row

    originals = {fkey(row): row for row in after_rows if coverage(row)}
    shared_after = list(shared_rows(after_rows))
    if shared_after:
        # These comparisons keep the session ID even when attendance splits an interval.
        shared_sessions = {row.get('shift_id') for row in shared_after}
        shared_before = list(shared_rows(row for row in before_rows if row.get('shift_id') in shared_sessions))
        _GAP_CODES_IGNORE_SCHEDULED = frozenset({
            'COVERAGE_GAP', 'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP',
            'DISTINCT_PERSON_GAP', 'SUPERVISION_GAP',
        })

        def _shared_same(a, b):
            if a == b:
                return True
            code = a.get('code')
            if (code not in _GAP_CODES_IGNORE_SCHEDULED
                    or code != b.get('code')
                    or a.get('severity') != b.get('severity')
                    or a.get('rule_id') != b.get('rule_id')
                    or a.get('shift_id') != b.get('shift_id')
                    or a.get('person_id') != b.get('person_id')
                    or a.get('start') != b.get('start')
                    or a.get('end') != b.get('end')):
                return False
            da, db = a.get('detail'), b.get('detail')
            if not isinstance(da, dict) or not isinstance(db, dict):
                return da == db
            if 'maximum' in da or 'maximum' in db:
                return da == db
            if da.keys() != db.keys():
                return False
            return all(k == 'scheduled' or da[k] == db[k] for k in da)

        if (len(shared_after) == len(shared_before)
                and all(not _has_missing_measure(a) and _shared_same(a, b)
                        for a, b in zip(shared_after, shared_before, strict=True))):
            shared = []
        elif (len(shared_after) <= len(shared_before)
                and all(not _has_missing_measure(a) and any(_shared_same(a, b) for b in shared_before)
                        for a in shared_after)):
            shared = []
        else:
            # Coverage intervals may split or merge when a leave boundary disappears. Compare their measures over the
            # complete constraint span so a partial improvement is not mistaken for a new safety problem.
            shared = compare_rows(shared_before, shared_after)
    else:
        shared = []
    remaining = {}
    prior_transfers, transfers = [], []
    measured_remaining = defaultdict(list)
    subjects = {(row['code'], row.get('person_id')) for row in after_rows}
    for row in before_rows:
        severity = row.get('severity')
        if ((row['code'], row.get('person_id')) not in subjects or compared_together(row)
                or severity not in {'error', 'warning'}):
            continue
        if row['code'] == 'HANDOVER_OVERLAP':
            prior_transfers.append(row)
            continue
        key = fkey(row), severity
        if quota_finding(row):
            measured_remaining[key].append(row)
        else:
            remaining[key] = row

    def deficit(row):
        detail = row.get('detail') or {}
        if isinstance(difference := detail.get('difference'), (int, float)):
            return abs(difference)
        if quota_balance_finding(row):
            expected, actual = detail.get('expected'), detail.get('actual')
            if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
                return abs(expected - actual)
        return 0

    # Match the closest sufficient baseline observation first, even when the observations arrive out of order.
    for observations in measured_remaining.values():
        if len(observations) > 1:
            observations.sort(key=deficit)

    def worsens(old, finding, key):
        if (old is finding or (
                old.get('code') == finding.get('code')
                and old.get('severity') == finding.get('severity')
                and old.get('rule_id') == finding.get('rule_id')
                and old.get('start') == finding.get('start')
                and old.get('end') == finding.get('end')
                and old.get('detail') == finding.get('detail'))) and not _has_missing_measure(finding):
            return False
        return compare_findings(
            {'findings': [{**old, 'shift_id': key[0][2]}]},
            {'findings': [{**finding, 'shift_id': key[0][2]}]},
            severities=(finding['severity'],))['new_or_worse_findings']

    new = []
    for finding in after_rows:
        if finding.get('severity') not in {'error', 'warning'}:
            continue
        if compared_together(finding):
            continue
        if finding['code'] == 'HANDOVER_OVERLAP':
            transfers.append(finding)
            continue
        key = (fkey(finding), finding.get('severity'))
        if quota_finding(finding):
            matches = measured_remaining.get(key, [])
            match = next((i for i, previous in enumerate(matches) if not worsens(previous, finding, key)), None)
            if match is None:
                new.append(finding)
            else:
                matches.pop(match)
        elif (old := remaining.pop(key, None)) is None or worsens(old, finding, key):
            new.append(finding)
    if transfers:
        # Even identical rows need valid proof. Compare them apart from coverage's headcount shortcuts.
        new.extend(compare_rows(prior_transfers, transfers))
    return [*new, *({**originals[candidate_finding_key(row)], 'change': row['change']}
                   if coverage(row) else row for row in shared)]


def candidate_status(findings):
    """Use one status vocabulary for every candidate trial consumer."""
    return 'blocked' if any(finding['severity'] == 'error' for finding in findings) else 'warn' if findings else 'ok'


class PrepareCandidateEvidence:
    """Internal read-only candidate evidence index for one immutable `cp_sat._prepare` build.

    Reuses pre-resolved duty definitions, pre-indexed per-person absences, and interval-indexed
    qualification failure tuples without deepcopying cached exclusion dicts. Public callers keep
    `candidate_evidence()` with detached mutable copies."""

    def __init__(self, data):
        self.data = data
        zone = data['organisation']['timezone']
        self.zone = zone
        self.evidence_cache = (data.get('_candidate_evidence_cache')
                               if '_candidate_evidence_policy_source' in data else None)
        self.policy_source = data.get('_candidate_evidence_policy_source', data.get('policies'))
        self.policy_source_id = id(self.policy_source)
        self.qualification_cache = data.get('_qualification_evidence_cache')
        self.failures_cache = data.get('_qualification_failures_cache')
        self.dates_cache = data.get('_person_dates_cache')
        self.people = data.get('people', {})
        self.duty_cats = data.get('_duty_categories')
        self.duty_progs = data.get('_duty_programmes')
        # Pre-index external rotations and availability once per immutable preparation snapshot.
        ext_rotations = {}
        for row in data.get('rotations') or ():
            if row.get('department_available', True):
                continue
            if 'active' in row and not row['active']:
                continue
            pid = row['person_id']
            start_dt = _midnight(row['starts_on'], zone) if row.get('starts_on') else None
            end_dt = _midnight(row['ends_on'], zone) if row.get('ends_on') else None
            rec = {'code': 'EXTERNAL_ROTATION', 'record_id': row['id'],
                   'starts_on': row['starts_on'], 'ends_on': row.get('ends_on')}
            ext_rotations.setdefault(pid, []).append((start_dt, end_dt, rec))
        self.ext_rotations = {pid: tuple(rows) for pid, rows in ext_rotations.items()}
        availability = {}
        for row in data.get('availability') or ():
            pid = row['person_id']
            rec = {'code': 'UNAVAILABLE', 'record_id': row['id'],
                   'start': row['start'], 'end': row['end']}
            availability.setdefault(pid, []).append((aware(row['start']), aware(row['end']), rec))
        self.availability = {pid: tuple(rows) for pid, rows in availability.items()}
        # Pre-fetch per-person qualification change points once for all active people.
        self.points_by_person = {}
        if self.dates_cache is not None:
            for pid, person in self.people.items():
                if person.get('active', True):
                    self.points_by_person[pid] = _qualification_points(data, pid, self.dates_cache)
        # Intern identical mandatory restriction policy lists across shifts so blocking_restrictions reuses its index.
        self._restriction_lists = {}
        self._frozen_prefixes = {}

    def intern_restrictions(self, policies):
        key = tuple(id(p) for p in policies)
        entry = self._restriction_lists.get(key)
        if entry is None:
            entry = self._restriction_lists[key] = list(policies)
        return entry

    def shift_reader(self, shift, definition, a, b, *, existing_people=None, qualifications=None, proven_modes=None):
        """Return a per-shift read-only evidence evaluator sharing shift-invariant setup facts."""
        sid = shift['id']
        start_str, end_str = shift['start'], shift['end']
        q_setup = _qualification_setup(self.data, shift, definition)
        extra_cover = bool(definition.get('extra_cover', False))
        series_def = series_definition(shift)
        usual_fixed = bool(series_def.get('usual_assignees_fixed'))
        has_supervision = bool(definition.get('supervision'))
        if usual_fixed:
            allowed_series = set(series_def.get('default_person_ids') or ())
            if existing_people is not None:
                allowed_series.update(existing_people)
            else:
                allowed_series.update(p['person_id'] for p in shift.get('participants', ()))
            fixed_reason = {'code': 'USUAL_ASSIGNEES_FIXED', 'series_id': shift.get('series_id')}
        else:
            allowed_series = None
            fixed_reason = None
        ot_reason = {'code': 'OVERTIME_NOT_ALLOWED', 'assignment_type_id': shift['assignment_type_id']} if extra_cover else None
        overtime_fn = None
        if extra_cover:
            from .generation import allocation_overtime_allowed
            overtime_fn = allocation_overtime_allowed
        boundary = _CANDIDATE_EVIDENCE_BOUNDARY
        evidence_cache = self.evidence_cache
        policy_source = self.policy_source
        policy_source_id = self.policy_source_id
        qualification_cache = self.qualification_cache
        failures_cache = self.failures_cache
        frozen_prefixes = self._frozen_prefixes
        dates_cache = self.dates_cache
        people = self.people
        duty_cats = self.duty_cats
        duty_progs = self.duty_progs
        ext_rotations = self.ext_rotations
        availability = self.availability
        base_data = self.data
        points_by_person = self.points_by_person
        use_fast_restrictions = blocking_restrictions is _DEFAULT_BLOCKING_RESTRICTIONS
        has_span = a < b
        zone = self.zone
        intern_restrictions = self.intern_restrictions
        shift_restriction_cache = {}

        def _filtered_restrictions(restriction_filter):
            wildcard, named_set, interned_policies = restriction_filter
            fkey = id(interned_policies)
            cached_filter = shift_restriction_cache.get(fkey)
            if cached_filter is not None and cached_filter[0] is interned_policies:
                return cached_filter[1]
            if not interned_policies or shift.get('_date_projection'):
                result_filter = (wildcard, named_set, interned_policies)
                shift_restriction_cache[fkey] = (interned_policies, result_filter)
                return result_filter
            dept = type_department(base_data, shift)
            active_here = []
            has_wild = False
            active_named = set()
            for policy in interned_policies:
                if (policy['status'] != 'active' or not policy.get('active', True)
                        or policy['definition']['rule']['kind'] != 'restriction'
                        or policy['definition']['severity'] != 'mandatory'):
                    continue
                if dept is None or policy['department_id'] != dept:
                    continue
                if not within_dates(policy, a, b, zone):
                    continue
                if not session_matches(base_data, policy['definition']['scope'], shift):
                    continue
                if not (policy['definition']['rule'].get('leave_buffer_days')
                        or restricted_intervals(base_data, policy, a, b)):
                    continue
                sel = policy_session_scope(base_data, policy)
                if not (every_day_all_day(sel) or scope_intervals(base_data, sel, None, a, b)):
                    continue
                active_here.append(policy)
                named = named_people(policy['definition']['scope'])
                if named is None:
                    has_wild = True
                else:
                    active_named.update(named)
            filtered_policies = intern_restrictions(active_here) if active_here else ()
            result_filter = (has_wild, active_named if active_named else None, filtered_policies)
            shift_restriction_cache[fkey] = (interned_policies, result_filter)
            return result_filter

        def evaluate(evidence_data, person_id, restriction_filter=None):
            prefix = ()
            entry_key = (sid, person_id, a, b)
            if evidence_cache is not None:
                bucket = evidence_cache.get(policy_source_id)
                if bucket is not None and bucket[0] is policy_source:
                    frozen = bucket[1].get(entry_key)
                    if frozen is not None:
                        return {'person_id': person_id, 'shift_id': sid,
                                'start': start_str, 'end': end_str,
                                'eligible_and_available': not frozen,
                                'exclusions': _thaw_reasons(frozen),
                                'boundary': boundary}
            reasons = None
            cached = None
            # Reconciliation already tested this person on this duty before admission.
            proven = proven_modes.get(person_id) if proven_modes is not None else None
            if proven and proven[False] and proven[True]:
                reasons = []
            elif failures_cache is not None:
                points = points_by_person.get(person_id)
                if points is not None and has_span:
                    if not points:
                        idx_a = 0
                        same_interval = True
                    else:
                        idx_a = bisect_right(points, a)
                        same_interval = idx_a == bisect_left(points, b)
                    if same_interval:
                        ikey = ('q_interval', person_id, *q_setup, idx_a)
                        entry = failures_cache.get(ikey)
                        if entry is None or entry[0] is not duty_cats or entry[1] is not duty_progs:
                            entry = failures_cache[ikey] = (
                                duty_cats, duty_progs,
                                tuple(qualification_failures(evidence_data, person_id, shift, definition, a, b)),
                            )
                        else:
                            # Only retain frozen prefixes for intervals that actually recur.
                            prefix = entry[2]
                        cached = entry[2]
                        reasons = list(cached) if cached else []
                if reasons is None:
                    qkey = _qualification_key(base_data, person_id, shift, definition, a, b)
                    if qualification_cache and qualification_cache.get(qkey) is True:
                        reasons = []
                    else:
                        cached = failures_cache.get(qkey)
                        if cached is None:
                            cached = tuple(qualification_failures(evidence_data, person_id, shift, definition, a, b))
                            failures_cache[qkey] = cached
                        reasons = list(cached) if cached else []
            else:
                reasons = qualification_failures(evidence_data, person_id, shift, definition, a, b)
            # Only the canonical failure tuple proves qualification. A cached report or
            # boolean shortcut supplies no such tuple, and subsequent exclusions are separate.
            if qualifications is not None and cached is not None:
                qualifications[person_id] = not cached
            if usual_fixed and person_id not in allowed_series:
                if not (has_supervision and participation_for(evidence_data, person_id, shift, a, b) == 'trainee'):
                    reasons.append(fixed_reason)
            if extra_cover and not overtime_fn(evidence_data, shift, person_id):
                reasons.append(ot_reason)
            rots = ext_rotations.get(person_id)
            if rots:
                for r_start, r_end, rec in rots:
                    if (r_start is None or r_start < b) and (r_end is None or a < r_end):
                        reasons.append(rec)
            avails = availability.get(person_id)
            if avails:
                for av_start, av_end, rec in avails:
                    if a < av_end and av_start < b:
                        reasons.append(rec)
            if not use_fast_restrictions or restriction_filter is None:
                if evidence_data.get('policies'):
                    for policy in blocking_restrictions(evidence_data, person_id, shift, a, b):
                        reasons.append({'code': 'RESTRICTION', 'rule_id': policy['id'],
                                        'rule_revision': policy['revision']})
            else:
                wildcard, named_set, filtered_policies = _filtered_restrictions(restriction_filter)
                if filtered_policies and (wildcard or (named_set is not None and person_id in named_set)):
                    for policy in blocking_restrictions(base_data, person_id, shift, a, b, policies=filtered_policies):
                        reasons.append({'code': 'RESTRICTION', 'rule_id': policy['id'],
                                        'rule_revision': policy['revision']})
            result = {'person_id': person_id, 'shift_id': sid,
                      'start': start_str, 'end': end_str,
                      'eligible_and_available': not reasons, 'exclusions': reasons,
                      'boundary': boundary}
            if evidence_cache is not None:
                bucket = evidence_cache.get(policy_source_id)
                if bucket is None or bucket[0] is not policy_source:
                    # Keep policy_source beside its id to prevent stale address reuse.
                    bucket = (policy_source, {})
                    evidence_cache[policy_source_id] = bucket
                if not reasons:
                    frozen = ()
                elif prefix:
                    key = id(prefix)
                    pair = frozen_prefixes.get(key)
                    if pair is None or pair[0] is not prefix:
                        pair = frozen_prefixes[key] = (prefix, _freeze_reasons(prefix))
                    frozen = pair[1]
                    if len(reasons) > len(prefix):
                        frozen += _freeze_reasons(reasons[len(prefix):])
                else:
                    frozen = _freeze_reasons(reasons)
                bucket[1][entry_key] = frozen
            return result

        return evaluate

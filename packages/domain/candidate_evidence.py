"""Source-linked candidate exclusions; never an overall feasibility proof."""

from copy import deepcopy
from collections import Counter, defaultdict
from datetime import date, timedelta
import math
from .recurrence import inactive, series_definition, series_placement_allowed
from .time import now as clock_now
from .time import aware, overlaps, local_midnight
from .validation import (_effective_type_definition_view, _qualification_key,
                          qualification_failures, qualified, within_dates, blocking_restrictions,
                          capabilities_for, is_trainee, person_rows, is_open_extra_cover,
                          coverage_boundaries, coverage_boundary_inputs, effective_type_definition,
                          finding_observations, rule_coverage_people)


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


def direct_coverage_shortages(data, evidence, editable):
    """Prove distinct headcount/capability upper bounds, never full feasibility.

    A booked person covers as the check counts them, part by part: during leave with a stored reason, or on one side of a
    break. That holds for a booking the run may move too: the rota as it stands is a plan. A new placement needs the whole duty."""
    from .generation_scope import population_allows
    check = data.get('_check_budget')
    indexed = {(row['shift_id'], row['person_id']): row for row in evidence}
    findings = []
    checked_at = clock_now().isoformat()
    rule_names = {p['id']: p['name'] for p in data['policies']}
    capabilities = data.get('_duty_capabilities') or data.get('capabilities', {})
    boundary_inputs = None
    for shift in data['shifts']:
        if check is not None:
            check()
        if inactive(shift) or shift['id'] not in data['focus_ids']:
            continue
        sid = shift['id']
        start, end = aware(shift['start']), aware(shift['end'])
        existing = {p['person_id'] for p in shift['participants']}
        candidates = []
        for pid in data['people']:
            if check is not None:
                check()
            row = indexed.get((sid, pid))
            if row is None:
                row = candidate_evidence(data, pid, shift)
            reasons = placement_exclusions(row, retained=pid in existing)
            if pid not in existing and not population_allows(data, shift, pid):
                reasons.append({'code': 'OUTSIDE_GENERATION_POPULATION', 'shift_id': sid})
            if sid not in editable and pid not in existing:
                reasons.append({'code': 'DUTY_NOT_EDITABLE', 'shift_id': sid})
            candidates.append({'person_id': pid, 'exclusions': reasons})
        definition = effective_type_definition(data, shift)
        supervision = definition.get('supervision')
        parts = [(start, end, frozenset())]
        partial = {c['person_id'] for c in candidates if c['exclusions'] and c['person_id'] in existing}
        if partial:
            boundary_inputs = boundary_inputs or coverage_boundary_inputs(data)
            parts = _booked_cover(data, shift, partial, boundary_inputs)
        covering = frozenset().union(*(people for _, _, people in parts))
        available = [c for c in candidates if not c['exclusions'] or c['person_id'] in covering]
        # A pool containing only whole-duty trainees cannot supervise itself.
        # Keep this necessary condition conservative when ranks change mid-duty.
        if supervision and available and all(
                is_trainee(data, supervision, {'person_id': c['person_id'], 'participation': 'staff'}, start, end)
                for c in available):
            for candidate in available:
                candidate['exclusions'].append({'code': 'SUPERVISION_UNAVAILABLE',
                    'capability_id': supervision['capability_id'],
                    'assignment_type_id': shift['assignment_type_id'], 'type_revision': shift['type_revision']})
        # Optional type floors cannot prove infeasibility: the model may leave this session empty.
        if is_open_extra_cover(definition):
            continue
        for position, requirement in enumerate(definition['requirements']):
            a = start + timedelta(minutes=requirement['from_minute'])
            b = start + timedelta(minutes=requirement['to_minute']) if requirement.get('to_minute') is not None else end
            if not start <= a < b <= end:
                continue
            checks = [(a, b, requirement['minimum'], None, f'definition.requirements.{position}.minimum')]
            # Grants and capabilities can change at local midnight during overnight
            # duties. Check each authority interval instead of intersecting people
            # across the whole duty and falsely declaring a shortage.
            boundaries = {a, b}
            for row in [*data['grants'], *capabilities.values()]:
                for field in ('starts_on', 'ends_on'):
                    if row.get(field):
                        point = local_midnight(date.fromisoformat(row[field]), data['organisation']['timezone'])
                        if a < point < b:
                            boundaries.add(point)
            points = sorted(boundaries)
            for clause_index, clause in enumerate(requirement['capabilities']):
                checks.extend((lo, hi, clause['minimum'], clause['capability_id'],
                    f'definition.requirements.{position}.capabilities.{clause_index}.minimum')
                    for lo, hi in zip(points, points[1:]))
            for lo, hi, minimum, capability, path in checks:
                # The part with the fewest people bounds the whole interval. Different people may cover different parts.
                considered = eligible = None
                for a, b, covers in parts:
                    a, b = max(a, lo), min(b, hi)
                    if a >= b:
                        continue
                    judged = []
                    for candidate in candidates:
                        if check is not None:
                            check()
                        pid = candidate['person_id']
                        reasons = [r for r in candidate['exclusions']
                                   if pid not in covers or r['code'] == 'SUPERVISION_UNAVAILABLE']
                        if capability and capability not in capabilities_for(data, pid, shift, a, b):
                            reasons.append({'code': 'CAPABILITY_NOT_GRANTED', 'capability_id': capability,
                                'existing_record_ids': [g['id'] for g in data['grants']
                                    if g['person_id'] == pid and g['capability_id'] == capability]})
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
        cache_key = (id(policy_source), shift['id'], person_id, a, b)
        known = evidence_cache.get(cache_key)
        if known is not None and known[0] is policy_source:
            return bool(known[1]['eligible_and_available'])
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
    cache_key = (id(policy_source), shift['id'], person_id, a, b)
    if evidence_cache is not None:
        known = evidence_cache.get(cache_key)
        if known is not None and known[0] is policy_source:
            return {**known[1], 'exclusions': list(known[1]['exclusions'])}
    qualification_cache = data.get('_qualification_evidence_cache')
    known = False
    qualification_key = _qualification_key(data, person_id, shift, definition, a, b)
    if qualification_cache:
        try:
            known = qualification_cache.get(qualification_key) is True
        except (KeyError, TypeError):
            pass  # Canonical evidence below retains malformed-input validation and errors.
    failures_cache = data.get('_qualification_failures_cache')
    if known:
        reasons = []
    elif failures_cache is not None:
        cached = failures_cache.get(qualification_key)
        if cached is None:
            cached = tuple(qualification_failures(data, person_id, shift, definition, a, b))
            failures_cache[qualification_key] = cached
        reasons = [deepcopy(row) for row in cached]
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
              'boundary': 'Other assignments, rest, workload and supervision are not checked here.'}
    if evidence_cache is not None:
        # Retain the policy list beside its address so a later list cannot reuse a dead address.
        evidence_cache[cache_key] = (policy_source, {**result, 'exclusions': tuple(reasons)})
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
    detail = finding.get('detail') or {}
    # Keep the rule, line/slot, interval and bucket while the measured attendance can change.
    detail_identity = {key: value for key, value in detail.items() if key not in {
        'actual', 'amount', 'difference', 'required', 'available', 'maximum', 'scheduled',
        'required_hours', 'actual_hours', 'capacity', 'scheduled_sessions', 'trainees',
        'qualified_supervisors', 'available_upper_bound', 'available_eligible', 'display', 'rule_tier', 'stood_on'}}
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

    coverage = lambda row: row.get('code') in COVERAGE_CODES and row.get('severity') == 'error'

    def compared_together(row):
        return coverage(row) or standalone_balance_finding(row)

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
        if (len(shared_after) == len(shared_before)
                and all(a == b and not _has_missing_measure(a) for a, b in zip(shared_after, shared_before))):
            shared = []
        else:
            # Coverage intervals may split or merge when a leave boundary disappears. Compare their measures over the
            # complete constraint span so a partial improvement is not mistaken for a new safety problem.
            shared = compare_findings(
                {'findings': shared_before, '_plain_findings': True},
                {'findings': shared_after, '_plain_findings': True},
                severities=('error', 'warning'), protect_intervals=True)['new_or_worse_findings']
    else:
        shared = []
    remaining = {}
    measured_remaining = defaultdict(list)
    subjects = {(row['code'], row.get('person_id')) for row in after_rows}
    for row in before_rows:
        severity = row.get('severity')
        if ((row['code'], row.get('person_id')) not in subjects or compared_together(row)
                or severity not in {'error', 'warning'}):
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
    return [*new, *({**originals[candidate_finding_key(row)], 'change': row['change']}
                   if coverage(row) else row for row in shared)]


def candidate_status(findings):
    """Use one status vocabulary for every candidate trial consumer."""
    return 'blocked' if any(finding['severity'] == 'error' for finding in findings) else 'warn' if findings else 'ok'

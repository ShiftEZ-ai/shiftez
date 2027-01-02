"""Why one named supervisor can or cannot take one trainee, interval by interval (read-only).

Eligibility is never decided here: the caller passes the shared validator's verdict. This module only names
the cause the same validation helpers already observe, and says NOT_QUALIFIED or PAIRING_REFUSED when no
specific cause can be shown from the recorded inputs. It never mutates `data`.
"""
from .participation import presence_intervals
from .time import aware, overlaps
from .validation import (_effective_type_definition_view, attached_to, authority_intervals, available_for_coverage,
                         can_supervise_rank, capabilities_for, is_trainee, person_rows, qualification_failures,
                         qualified_supervisor, restriction_blocks, rotation_blocks, rule_coverage_people, trainee_cap,
                         type_department, unavailability_overlaps, valid_dates, within_dates, pair_scope,
                         workload_gaps, workload_selected)
from .duty_runs import evaluate_duty_run
from .conditions import active_rules
from .recurrence import inactive
from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS

# Grant gaps a local credentialer can fix. Every other code is not credential-remediable.
GRANT_CODES = frozenset({'GRANT_MISSING', 'GRANT_OTHER_DEPARTMENT', 'GRANT_WRONG_CLINIC', 'GRANT_EXPIRED',
                         'GRANT_NOT_YET_VALID', 'GRANT_PARTIAL'})
# Availability and protected restrictions: recited only as safe generic text.
ATTENDANCE_CODES = frozenset({'EXTERNAL_ROTATION', 'UNAVAILABLE', 'RESTRICTION'})
REST_CODES = frozenset({'MIN_REST', 'REST_AFTER_DUTY_RUN', 'CONSECUTIVE_DUTY_DAYS'})


def _present(participant, a, b):
    try:
        return any(lo <= a and b <= hi for lo, hi in presence_intervals(participant))
    except ValueError:
        return False


def pool_ids(context, target, a, b, definition=None, *, pool_cache=None):
    """The validator's qualified supervisors present throughout [a, b) (the `supervision_plan` pool)."""
    if pool_cache is not None:
        cache_key = (id(target), a, b)
        cached = pool_cache.get(cache_key)
        if cached is not None and cached[0] is target:
            return cached[1]
    definition = _effective_type_definition_view(context, target) if definition is None else definition
    result = frozenset(p['person_id'] for p in rule_coverage_people(context, target, a, b, definition=definition)
                       if qualified_supervisor(context, target, p, a, b, definition=definition))
    if pool_cache is not None:
        pool_cache[cache_key] = (target, result)
    return result


def grant_gap(data, shift, person_id, capability_id, a, b):
    """The recorded reason `person_id` does not hold `capability_id` for this duty in [a, b)."""
    zone = data['organisation']['timezone']
    department = type_department(data, shift)
    definitions = data['_duty_capabilities'] if '_duty_capabilities' in data else data['capabilities']
    definition = definitions.get(capability_id)
    if department is None or definition is None:
        return 'NOT_QUALIFIED'
    if not valid_dates(definition, a, b, zone):
        return 'SKILL_NOT_CURRENT'
    rows = [r for r in person_rows(data, 'grants', person_id)
            if r['capability_id'] == capability_id and not r.get('revoked') and r.get('active', True)]
    local = [r for r in rows if r['department_id'] == department]
    if not local:
        return 'GRANT_OTHER_DEPARTMENT' if rows else 'GRANT_MISSING'
    for service in shift['service_ids'] or [None]:
        matching = [r for r in local if r['service_id'] is None or r['service_id'] == service]
        if not matching:
            return 'GRANT_WRONG_CLINIC'
        if any(valid_dates(r, a, b, zone) for r in matching):
            continue
        if any(within_dates(r, a, b, zone) for r in matching):
            return 'GRANT_PARTIAL'
        # No grant overlaps [a, b): each one either starts after it or ended before it.
        started = [within_dates({**r, 'ends_on': None}, a, b, zone) for r in matching]
        if not any(started):
            return 'GRANT_NOT_YET_VALID'
        if all(started):
            return 'GRANT_EXPIRED'
        return 'GRANT_MISSING'
    return 'NOT_QUALIFIED'


def _candidate_entries(context, target, person_id, *, cache=None):
    """The candidate's duties plus the proposed target, without private facts."""
    if cache is not None and 'duties' in cache:
        # Duties are chronological. Even a warm proposal can reorder otherwise unchanged sessions.
        if 'positions' not in cache:
            cache['positions'] = {row['id']: i for i, row in enumerate(context['shifts'])}
        positions = cache['positions']
        entries = [entry for entry in cache['duties'].get(person_id, ()) if entry[0]['id'] != target['id']]
        entries.sort(key=lambda entry: positions[entry[0]['id']])
    else:
        entries = []
        for shift in context.get('shifts', ()):
            if shift.get('id') == target['id'] or inactive(shift):
                continue
            for participant in shift.get('participants', ()):
                if participant.get('person_id') == person_id:
                    entries.append((shift, participant, aware(participant['start']), aware(participant['end'])))
    for participant in target.get('participants', ()):
        if participant.get('person_id') == person_id:
            entries.append((target, participant, aware(participant['start']), aware(participant['end'])))
    return entries


def _rest_reasons(context, target, person_id, *, cache=None):
    """Return safe mandatory rest and duty-run codes caused by adding this candidate."""
    key = (person_id, target['id'])
    if cache is not None and key in cache:
        return cache[key]
    entries = _candidate_entries(context, target, person_id, cache=cache)
    codes = []
    policies = context.get('_active_policies')
    if policies is None:
        policies = active_rules(context.get('policies', ()), context=context)
    for policy in policies:
        rule = policy['definition']['rule']
        kind = rule.get('kind')
        if policy['definition'].get('severity', 'mandatory') != 'mandatory' and kind not in ALWAYS_MANDATORY_KINDS:
            continue
        if kind == 'min_rest':
            selected, _ = workload_selected(context, policy, person_id, entries)
            names = pair_scope(context, policy, person_id)
            if any(gap['actual_hours'] < gap['required_hours']
                   for gap in workload_gaps(context, rule, selected, {target['id']}, names)):
                codes.append('MIN_REST')
        elif kind in {'rest_after_duty_run', 'max_consecutive_duty_days'}:
            found = []
            def collect(code, _name, session_id, *_args, bucket=found, target_id=target['id']):
                if session_id == target_id:
                    bucket.append(code)
            evaluate_duty_run(context, policy, person_id, entries, {target['id']},
                              collect)
            codes.extend(found)
    result = tuple(dict.fromkeys(codes))
    if cache is not None:
        cache[key] = result
    return result


def pool_reasons(context, target, supervisor, a, b, definition=None, *, pool_cache=None):
    """Codes explaining why `supervisor` is outside the pool for [a, b); [] when inside it."""
    definition = _effective_type_definition_view(context, target) if definition is None else definition
    pid = supervisor['person_id']
    if pid in pool_ids(context, target, a, b, definition, pool_cache=pool_cache):
        return []
    codes = []
    if not _present(supervisor, a, b):
        codes.append('NOT_PRESENT')
    codes += [f['code'] for f in qualification_failures(context, pid, target, definition, a, b)]
    if not available_for_coverage(context, pid, a, b):
        if rotation_blocks(context, pid, a, b):
            codes.append('EXTERNAL_ROTATION')
        if next(iter(unavailability_overlaps(context, pid, a, b)), None) is not None:
            codes.append('UNAVAILABLE')
    if restriction_blocks(context, pid, target, a, b):
        codes.append('RESTRICTION')
    commitments = context.get('_supervision_commitments') or {}
    if any(sid != target['id'] and overlaps(a, b, lo, hi) for sid, lo, hi in commitments.get(pid, ())):
        codes.append('OVERLAPPING_DUTY')
    rule = definition.get('supervision') or {}
    if rule and is_trainee(context, rule, supervisor, a, b, target):
        codes.append('SUPERVISOR_IS_TRAINEE')
    elif rule:
        codes += [grant_gap(context, target, pid, rule['capability_id'], lo, hi)
                  for lo, hi in authority_intervals(context, a, b)
                  if rule['capability_id'] not in capabilities_for(context, pid, target, lo, hi)]
    codes.extend(_rest_reasons(context, target, pid, cache=pool_cache))
    # The validator refused; never certify a supervisor because no specific cause was found.
    return list(dict.fromkeys(codes)) or ['NOT_QUALIFIED']


def pairing_reasons(context, target, trainee, supervisor_id, a, b, definition=None, *, pool_cache=None):
    """Codes for a pool member the whole-rota pairing trial refused; PAIRING_REFUSED when none is specific."""
    definition = _effective_type_definition_view(context, target) if definition is None else definition
    rule = definition.get('supervision') or {}
    codes = []
    if not can_supervise_rank(context, target, supervisor_id, trainee['person_id'], a, b):
        codes.append('RANK_NOT_SUPERVISED')
    pool = pool_ids(context, target, a, b, definition, pool_cache=pool_cache)
    required = [q for q, strength in attached_to(context, trainee['person_id'], target, a, b).items()
                if strength == 'required' and q in pool]
    if required and supervisor_id not in required:
        codes.append('ATTACHMENT_ELSEWHERE')
    if rule:
        present = [p for p in target['participants'] if _present(p, a, b)
                   and is_trainee(context, rule, p, a, b, target)]
        cap = trainee_cap(rule['trainees_per_supervisor'], len(present) + 1)
        if sum(p.get('supervisor_person_id') == supervisor_id for p in present) + 1 > cap:
            codes.append('CAPACITY_FULL')
    codes.extend(_rest_reasons(context, target, supervisor_id, cache=pool_cache))
    return list(dict.fromkeys(codes)) or ['PAIRING_REFUSED']

from bisect import bisect_left, bisect_right
from collections import defaultdict
from datetime import date, timedelta
from zoneinfo import ZoneInfo
from packages.contracts.schemas import COMBINING_OPERATOR_BY_KIND, DutySeriesDefinition, ParticipantInput, SeriesDefinition
from packages.domain.capacity_absence import has_capacity_evidence, project_recorded_closures
from packages.domain.time import (LocalTimeChoiceMismatch, LocalTimeUnresolved, aware, local_clock, local_stamp, local_midnight,
                                  merge_intervals, overlaps, timezone_of, week_start_of)

SERIES_STATE_FIELDS = ('closed', 'closure_reason', 'usual_assignee_unavailability')
# Present only on sessions with capacity-slot evidence, so every other session keeps its issued and stored bytes.
CAPACITY_STATE_FIELD = 'capacity_absence'


SERIES_DATE_FIELDS = ('excluded_date_set_ids', 'suspend_default_date_set_ids')


def series_date_sets(definition):
    return {sid for key in SERIES_DATE_FIELDS for sid in definition.get(key, ())}


def series_date_effect(data, definition, day, *, excluded_by=None):
    """A session belongs to its logical start day, including when it crosses midnight."""
    from .date_sets import DateSetRangeError, matching_date_sets
    ids = series_date_sets(definition)
    if not ids:
        return None
    if not ids <= data.get('date_sets', {}).keys():
        raise DateSetRangeError('A referenced date set is missing from the series calendar')
    matched = matching_date_sets(dict(data), day, ids)
    if exclusions := matched.intersection(definition.get('excluded_date_set_ids', ())):
        if excluded_by is not None:
            excluded_by.update(exclusions)
        return 'omit'
    return 'suspend' if matched else None


def occurrence_snapshot(series, occurrence):
    """Freeze the effective pool alongside series identity, including for published readers."""
    if not occurrence.get('defaults_suspended'):
        return series
    return {**series, 'defaults_suspended': True, 'definition': {
        **series['definition'], 'default_person_ids': [], 'usual_assignees_fixed': False,
        'close_when_all_usual_unavailable': False}}


def series_edit_defaults(definition):
    # Older clients omit these fields. An explicitly supplied empty override map clears it.
    return {'usual_assignees_fixed': definition.get('usual_assignees_fixed', False),
            'time_overrides': definition.get('time_overrides', {}),
            **{key: definition[key] for key in SERIES_DATE_FIELDS if key in definition}}


def stored_series_definition(definition):
    return DutySeriesDefinition.model_validate({**series_edit_defaults(definition), **definition})


def series_definition(shift):
    return (shift.get('series_snapshot') or {}).get('definition') or {}


def usual_assignee_ids(shift):
    return frozenset(series_definition(shift).get('default_person_ids', []))


def inactive(shift):
    return shift.get('cancelled', False) or shift.get('closed', False)


def usual_assignee_fixed(shift, person_id):
    return series_definition(shift).get('usual_assignees_fixed', False) and person_id in usual_assignee_ids(shift)


def fixed_schedule_people(data, shifts=None):
    """People assigned to fixed recurring sessions (`usual_assignees_fixed`)."""
    if shifts is None:
        cached = data.get('_fixed_schedule_people')
        if cached is not None:
            return cached
        focus = set(data.get('focus_ids') or ())
        if data.get('_partial') or not focus:
            shifts = [s for s in data.get('shifts', ()) if not inactive(s)]
        else:
            shifts = [s for s in data.get('shifts', ()) if s['id'] in focus and not inactive(s)]
    fixed = set()
    for shift in shifts:
        if inactive(shift):
            continue
        if series_definition(shift).get('usual_assignees_fixed', False):
            fixed.update(usual_assignee_ids(shift))
    return frozenset(fixed)


def series_candidate_allowed(data, shift, person_id):
    cache = data.get('_series_candidate_cache')
    if cache is not None:
        fixed_key = ('fixed', shift['id'])
        if fixed_key not in cache:
            cache[fixed_key] = (frozenset(usual_assignee_ids(shift))
                                if series_definition(shift).get('usual_assignees_fixed', False) else None)
        fixed_usual = cache[fixed_key]
        if fixed_usual is None or person_id in fixed_usual:
            return True
    key = (shift['id'], person_id)
    if cache is not None and key in cache:
        return cache[key]
    if cache is None and (not series_definition(shift).get('usual_assignees_fixed', False)
                          or person_id in usual_assignee_ids(shift)):
        result = True
    else:
        from .validation import participation_for
        result = participation_for(data, person_id, shift, aware(shift['start']), aware(shift['end'])) == 'trainee'
    if cache is not None:
        cache[key] = result
    return result


def _recorded_absence_records(data, pid):
    from .validation import person_rows
    zone = data['organisation']['timezone']
    for row in person_rows(data, 'availability', pid):
        yield aware(row['start']), aware(row['end']), ('UNAVAILABLE', 'availability', row.get('id'))
    for row in person_rows(data, 'rotations', pid):
        if not row.get('department_available', True):
            lo = local_midnight(date.fromisoformat(row['starts_on']), zone)
            hi = local_midnight(date.fromisoformat(row['ends_on']), zone) if row.get('ends_on') else None
            yield lo, hi, ('EXTERNAL_ROTATION', 'rotation', row.get('id'))


def _recorded_absences(data, pid):
    for lo, hi, (code, source_kind, source_id) in _recorded_absence_records(data, pid):
        yield lo, hi, (code, source_id if source_kind == 'availability' else None)


def series_placement_allowed(data, shift, person_id, *, existing_people=None):
    """Apply the recurring pool to new placements on this duty."""
    if existing_people is not None and person_id in existing_people:
        return True
    return series_candidate_allowed(data, shift, person_id) or (
        existing_people is None and any(p['person_id'] == person_id for p in shift.get('participants', ())))


def usual_assignee_unavailability(data, shift):
    """Recorded absence of configured usual people, independent of closure and assignment choices."""
    a, b = aware(shift['start']), aware(shift['end'])
    absent = []
    for pid in sorted(usual_assignee_ids(shift)):
        intervals, codes = [], set()
        for lo, hi, (code, _) in _recorded_absences(data, pid):
            hi = hi or b
            if overlaps(a, b, lo, hi):
                intervals.append((max(a, lo), min(b, hi)))
                codes.add(code)
        if intervals:
            absent.append({'person_id': pid, 'codes': sorted(codes),
                           'fully_unavailable': merge_intervals(intervals) == [(a, b)]})
    return absent


def series_state(data, shift):
    definition = series_definition(shift)
    usual = usual_assignee_ids(shift)
    usual_enabled = bool(usual and (definition.get('usual_assignees_fixed')
                                    or definition.get('close_when_all_usual_unavailable')))
    absent = usual_assignee_unavailability(data, shift) if usual_enabled else []
    # shortcut: `close_when_all_usual_unavailable` remains in versioned definitions for
    # compatibility, but an absence never removes a required place. Closing is an
    # explicit coordinator action (`shift.action`/`publication.change`), so this
    # derived state is informational only and must stay open.
    state = {'closed': False, 'closure_reason': None, 'usual_assignee_unavailability': absent}
    if has_capacity_evidence(shift):
        # An earlier derived `closed` is never evidence; only recorded closures and absences are.
        # Someone away for part of the duty still works the rest of it, so their place stays open.
        projection = project_recorded_closures({**shift, 'closed': False},
                                               {row['person_id'] for row in absent if row['fully_unavailable']})
        if projection['closed_session']:
            state.update(closed=True, closure_reason='all_capacity_slots_unavailable')
        state[CAPACITY_STATE_FIELD] = projection
    return state


def with_state(shift, state):
    """The session with its derived state, dropping a capacity projection its evidence no longer supports."""
    stale = CAPACITY_STATE_FIELD in shift and CAPACITY_STATE_FIELD not in state
    if not stale and all(shift.get(field) == value for field, value in state.items()):
        return shift
    row = {**shift, **state}
    if stale:
        del row[CAPACITY_STATE_FIELD]
    return row


def issued_state(row):
    """The derived state a publication keeps for one session."""
    state = {key: row.get(key) for key in SERIES_STATE_FIELDS}
    if (projection := row.get(CAPACITY_STATE_FIELD)) is not None:
        state[CAPACITY_STATE_FIELD] = projection
    return state


def overlap_lookup(rows):
    rows = sorted(rows, key=lambda row: row[0])
    starts, latest_ends = [], []
    for lo, hi, _ in rows:
        starts.append(lo)
        latest_ends.append(max(hi, latest_ends[-1]) if latest_ends else hi)

    def lookup(a, b):
        return [row for row in rows[bisect_right(latest_ends, a):bisect_left(starts, b)] if a < row[1]]

    return lookup


def assigned_overlaps(shifts):
    """Index participant intervals on demand, keeping the draft's order for explanations."""
    by_person = defaultdict(list)
    for shift in shifts:
        for participant in shift.get('participants', ()):
            by_person[participant['person_id']].append((shift, participant))
    indexes = {}

    def lookup(pid, shift):
        duties = by_person.get(pid, ())
        if pid not in indexes:
            indexes[pid] = overlap_lookup((aware(p['start']), aware(p['end']), i) for i, (_, p) in enumerate(duties))
        rows = indexes[pid](aware(shift['start']), aware(shift['end']))
        return (duties[i] for i in sorted(i for _, _, i in rows) if duties[i][0]['id'] != shift['id'])

    return lookup


def _proposal_absences(data, people, start, end):
    from .rule_lines import named_people

    events = defaultdict(set)
    for fact in data.get('scheduling_facts', ()):
        if fact.get('event_occurrence_id') and fact['kind'] == 'protected_time' and fact['status'] == 'active' and fact['on']:
            detail = fact['data']
            lo, hi = (aware(detail['interval'][key]) for key in ('start', 'end'))
            for pid in named_people(detail['line']):
                events[pid].add((lo, hi, ('TRAINING', 'event', fact.get('event_occurrence_id'))))
    return {pid: overlap_lookup((a, b or end, reason)
            for a, b, reason in [*_recorded_absence_records(data, pid), *events[pid]]
            if a < end and start < (b or end)) for pid in people}


def _proposal_away(shift, absences, a, b):
    rows, sources = [], []
    for pid in sorted(usual_assignee_ids(shift)):
        evidence = absences[pid](a, b)
        if merge_intervals((max(a, lo), min(b, hi)) for lo, hi, _ in evidence) != [(a, b)]:
            return [], []
        codes = {code for _, _, (code, _, _) in evidence}
        reason_ids = sorted({ident for _, _, (_, kind, ident) in evidence}) if (
            codes == {'UNAVAILABLE'} and all(kind == 'availability' and ident for _, _, (_, kind, ident) in evidence)) else []
        rows.append({'person_id': pid, 'code': 'EXTERNAL_ROTATION' if codes == {'EXTERNAL_ROTATION'} else 'UNAVAILABLE',
                     'start': shift['start'], 'end': shift['end'], '_availability_ids': reason_ids})
        grouped = {}
        for lo, hi, (code, kind, ident) in evidence:
            key = (kind, ident, lo.isoformat(), hi.isoformat())
            grouped.setdefault(key, set()).add(code)
        for (kind, ident, starts_at, ends_at), entry_codes in sorted(grouped.items(),
                                                                     key=lambda item: (item[0][0], item[0][1] or '', item[0][2], item[0][3])):
            sources.append({'person_id': pid, 'source_kind': kind, 'source_id': ident,
                            'codes': sorted(entry_codes), 'starts_at': starts_at, 'ends_at': ends_at})
    return rows, sources


def _has_absence_closure_policies(data):
    if not isinstance(data, dict):
        return False
    for policy in data.get('policies') or ():
        rule = (policy.get('definition') or {}).get('rule') or {}
        kind = rule.get('kind')
        if kind == 'absence_closure' or (kind == 'catalogue' and rule.get('id') == 'absence_closure'):
            return True
    return False


def _with_organisation(data):
    """Ensure a snapshot mapping carries `organisation.timezone` without mutating caller data."""
    zone = timezone_of(data)
    org = data.get('organisation')
    if isinstance(org, dict) and org.get('timezone') == zone:
        return data, zone
    merged_org = {**(org if isinstance(org, dict) else {}), 'timezone': zone, 'week_start': week_start_of(data)}
    return {**data, 'organisation': merged_org}, zone


def active_absence_closure_policies(data):
    """Return active expanded absence_closure policies without mutating caller data."""
    if not _has_absence_closure_policies(data):
        return ()
    from .conditions import active_rules
    resolved = data.get('_active_policies')
    if resolved is None:
        context, _ = _with_organisation(data)
        # Only this catalogue rule makes these copies; every other one would be expanded and dropped again.
        resolved = active_rules(data.get('policies') or (), context=context, catalogue_ids=('absence_closure',))
    return tuple(p for p in resolved
                 if p.get('status', 'active') == 'active'
                 and (p.get('definition') or {}).get('rule', {}).get('kind') == 'absence_closure')


def _where_constraint_values(scope):
    """Return simple positive where selectors, or None for an unsupported tree."""
    values = {}
    for field in ('service_ids', 'assignment_type_ids', 'location_ids'):
        raw = scope.get(field)
        if raw is None:
            singular = field.removesuffix('_ids') + '_id'
            raw = [scope[singular]] if scope.get(singular) else None
        if raw is not None:
            values[field] = frozenset(raw if isinstance(raw, (list, tuple, set, frozenset)) else (raw,))
    tree = scope.get('conditions')
    if tree:
        def visit(node):
            if not isinstance(node, dict):
                return False
            children = node.get('conditions')
            if children is not None:
                return node.get('match', 'all') == 'all' and all(visit(child) for child in children)
            field, op = node.get('field'), node.get('op', 'any')
            if field not in values and field in {'service_ids', 'assignment_type_ids', 'location_ids'} and op in {'any', 'is'}:
                vals = node.get('values') or node.get('value')
                if vals is None:
                    return False
                values[field] = frozenset(vals if isinstance(vals, (list, tuple, set, frozenset)) else (vals,))
                return True
            return False
        if not visit(tree):
            return None
    return values


def _where_scope_contains(data, narrow, broad):
    """Whether a matching ``narrow`` where scope strictly contains ``broad``."""
    narrow_values, broad_values = _where_constraint_values(narrow), _where_constraint_values(broad)
    if narrow_values is None or broad_values is None:
        return False
    strict = False
    for field in ('service_ids', 'assignment_type_ids', 'location_ids'):
        n_values, b_values = narrow_values.get(field), broad_values.get(field)
        if b_values is None:
            if n_values is not None:
                strict = True
            continue
        if n_values is None:
            return False
        if field == 'location_ids':
            from .validation import ancestor_ids
            if not all(any(parent in ancestor_ids(data, child) for parent in b_values) for child in n_values):
                return False
            strict = strict or n_values != b_values
        elif not n_values.issubset(b_values):
            return False
        else:
            strict = strict or n_values != b_values
    return strict


def _maximal_absence_closure_policies(data, matched):
    maximal = []
    for candidate in matched:
        if any(_where_scope_contains(data, other['_scope'], candidate['_scope']) for other in matched if other is not candidate):
            continue
        maximal.append(candidate)
    return maximal


def absence_closure_policy_for(data, shift, *, policies=None):
    """Resolve the nearest matching absence-closure setting without mutating ``data``."""
    if not isinstance(data, dict):
        return None
    active = active_absence_closure_policies(data) if policies is None else policies
    if not active:
        return None
    from .conditions import reported_rule_id, scope_applies
    from .validation import session_scope, within_dates

    a, b = aware(shift['start']), aware(shift['end'])
    eval_base, zone = _with_organisation(data)
    types = data.get('types') or {}
    dept_id = (types.get(shift['assignment_type_id']) or {}).get('department_id') or (data.get('workspace') or {}).get('department_id')
    eval_data = eval_base if policies is not None else {
        **eval_base, '_scope_interval_cache': {}, '_line_index_cache': {}, '_bucket_keys_cache': {},
    }
    matched = []
    for policy in active:
        if policy.get('status', 'active') != 'active':
            continue
        if dept_id and policy.get('department_id') and policy['department_id'] != dept_id:
            continue
        if not within_dates(policy, a, b, zone):
            continue
        scope = session_scope(policy['definition']['scope'])
        if scope_applies(eval_data, scope, None, shift, a, b):
            matched.append({**policy, '_scope': scope})
    if not matched:
        return None
    maximal = (_maximal_absence_closure_policies(data, matched)
               if COMBINING_OPERATOR_BY_KIND['absence_closure'] == 'nearest_scope_setting' else matched)
    disallowed = [p for p in maximal if not p['definition']['rule'].get('allow_closure', True)]
    allow_closure = not disallowed
    auto_enabled = [p for p in maximal if p['definition']['rule'].get('auto_close', False)]
    exclude_from_workload_targets = all(
        p['definition']['rule'].get('exclude_from_workload_targets', True) for p in maximal
    )
    cover_source = auto_enabled or maximal
    block_when_mandatory_cover_affected = any(
        p['definition']['rule'].get('block_when_mandatory_cover_affected', True) for p in cover_source
    )
    mandatory_cover_block_scope = ('all_mandatory' if any(
        p['definition']['rule'].get('mandatory_cover_block_scope', 'external_only') == 'all_mandatory'
        for p in cover_source) else 'external_only')
    ordered = sorted(maximal, key=lambda p: (reported_rule_id(p) or '', p.get('id', '')))
    governing = disallowed[0] if disallowed else (auto_enabled[0] if auto_enabled else ordered[0])
    return {
        'policy_id': reported_rule_id(governing) or governing.get('id'),
        'policy_name': governing.get('name') or 'Absence closure policy',
        'allow_closure': allow_closure,
        'auto_close': bool(allow_closure and auto_enabled),
        'exclude_from_workload_targets': exclude_from_workload_targets,
        'block_when_mandatory_cover_affected': block_when_mandatory_cover_affected,
        'mandatory_cover_block_scope': mandatory_cover_block_scope,
        'policy_ids': sorted({reported_rule_id(p) or p.get('id') for p in matched if reported_rule_id(p) or p.get('id')}),
        'governing_policy_ids': sorted({reported_rule_id(p) or p.get('id') for p in maximal if reported_rule_id(p) or p.get('id')}),
    }


def counts_in_workload_targets(data, shift, *, policies=None):
    """Whether `shift` counts in workload targets and fairness denominators.

    Active shifts always count. Closed/cancelled shifts are excluded by default
    (`exclude_from_workload_targets=True`) unless an active `absence_closure` policy
    governing the shift explicitly sets `exclude_from_workload_targets=False`.
    """
    if not inactive(shift):
        return True
    policy = absence_closure_policy_for(data, shift, policies=policies)
    return policy is not None and not policy['exclude_from_workload_targets']


def source_absences_for_shift(data, shift):
    """Structured source absences when all usual assignees of `shift` are unavailable."""
    usual = usual_assignee_ids(shift)
    if not usual:
        return []
    from .validation import index_person_rows
    a, b = aware(shift['start']), aware(shift['end'])
    context = {**data, '_person_rows': index_person_rows(data)}
    absences = _proposal_absences(context, usual, a, b)
    _, sources = _proposal_away(shift, absences, a, b)
    return sources


def _cover_index(data, policies, start, end):
    from .conditions import counting_views
    from .validation import ancestor_ids, session_scope, within_dates

    zone = data['organisation']['timezone']
    groups = defaultdict(list)
    for policy in counting_views(data, policies):
        scope = session_scope(policy['definition']['scope'])
        department = policy['department_id']
        if not within_dates(policy, start, end, zone):
            continue
        if scope.get('assignment_type_id'):
            keys = [('type', scope['assignment_type_id'])]
        elif services := scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else []):
            keys = [('service', service) for service in services]
        elif scope.get('location_id'):
            keys = [('location', scope['location_id'])]
        else:
            keys = [('all', None)]
        lo = local_midnight(date.fromisoformat(policy['starts_on']), zone) if policy.get('starts_on') else start
        hi = local_midnight(date.fromisoformat(policy['ends_on']), zone) if policy.get('ends_on') else end
        for key in keys:
            groups[department, key].append((lo, hi, (policy, scope)))
    groups = {key: overlap_lookup(rows) for key, rows in groups.items()}
    live_locations = (data.get('_current_safety_scope_inputs') or {}).get('locations')

    def rules_for(shift, a, b):
        typ = shift['assignment_type_id']
        department = data['types'][typ]['department_id']
        location = shift['location_id']
        ancestors = ancestor_ids(data, location)
        if live_locations:
            ancestors.extend(ancestor_ids({'locations': live_locations}, location))
        keys = [('all', None), ('type', typ), *[('service', sid) for sid in shift['service_ids']],
                *[('location', lid) for lid in dict.fromkeys(ancestors)]]
        return {id(policy): (policy, scope) for key in keys if (lookup := groups.get((department, key)))
                for _, _, (policy, scope) in lookup(a, b)}.values()

    return rules_for


def _proposal_requirements(data, shift, start, end, rules, overlapping_shifts, cuts_for, presence, away=(),
                           all_mandatory=False):
    from . import leadership
    from .conditions import implies, reported_rule_id
    from .validation import (chosen_role, duty_requirements, effective_type_definition, is_open_extra_cover, is_trainee,
                             required_supervisors, rule_coverage_people, staffing_applies, staffing_counts,
                             staffing_peers, trainee_cap)

    lines = {}
    blocks = False

    def add(kind, name, minimum, policy=None, pooled=False, key=None, affected_shift_ids=(), *, local=False):
        nonlocal blocks
        if minimum <= 0:
            return
        # Check every binding before collapsing duplicate display lines. A surviving
        # obligation on either the live or the captured scope is enough to block.
        blocks |= all_mandatory or not local
        rule_id = reported_rule_id(policy) if policy else None
        line = (policy.get('template_line') or {}).get('line') if policy else None
        key = kind, rule_id, line, key
        if key not in lines or lines[key]['minimum'] < minimum:
            lines[key] = {'kind': kind, 'rule_id': rule_id, 'name': name, 'line': line,
                          'minimum': minimum, 'pooled': pooled}
        if affected_shift_ids:
            lines[key]['affected_shift_ids'] = sorted(set(lines[key].get('affected_shift_ids', ()))
                                                       | set(affected_shift_ids))

    definition = effective_type_definition(data, shift)
    capabilities = data.get('_duty_capabilities') or data['capabilities']
    empty_extra = is_open_extra_cover(definition) and not shift['participants']
    away_ids = {person['person_id'] for person in away}
    post_shift = ({**shift, 'participants': [person for person in shift['participants']
                                               if person['person_id'] not in away_ids]}
                  if away_ids else shift)
    source_shifts = {row['id']: row for row in overlapping_shifts}
    source_shifts[shift['id']] = shift
    post_shifts = dict(source_shifts)
    post_shifts[shift['id']] = post_shift
    post_presence = type(presence)(post_shifts) if hasattr(presence, 'shifts') else presence
    own_bounds = sorted({start, end, *(t for t in cuts_for(shift) if start < t < end)})
    for a, b in zip(own_bounds, own_bounds[1:]):
        for req in duty_requirements(definition, start, end, a, b):
            if not is_open_extra_cover(definition):
                add('staffing', 'Session staffing', req['minimum'], local=True)
            if not empty_extra:
                for clause in req['capabilities']:
                    ident = clause['capability_id']
                    add('capability', capabilities.get(ident, {}).get('name') or 'Required skill',
                        clause['minimum'], key=ident)
                if req['distinct_capability_seats']:
                    add('capability', 'Distinct qualified people', sum(c['minimum'] for c in req['capabilities']))
        if supervision := definition.get('supervision'):
            trainees = sum(is_trainee(data, supervision, p, a, b, post_shift) for p in
                           rule_coverage_people(data, post_shift, a, b, presence=post_presence, definition=definition))
            capacity = trainee_cap(supervision['trainees_per_supervisor'], trainees)
            add('supervision', 'Qualified supervision', required_supervisors(trainees, capacity))
        elif any((chosen_role(p) == 'trainee' or p.get('supervisor_person_id'))
                 and any(lo <= a and b <= hi for lo, hi in post_presence[shift['id'], p['person_id']])
                 for p in post_shift['participants']):
            add('supervision', 'Qualified supervision', 1)
    if not empty_extra:
        for req in leadership.requirements(data, shift, start, end):
            if req.get('minimum'):
                policy = req.get('policy')
                add('leadership', policy['name'] if policy else 'Team leadership', req['minimum'], policy)

    for policy, scope in rules(shift, start, end):
        rule = policy['definition']['rule']
        pooled = rule.get('aggregation') == 'service_group'
        # An assignment floor for this duty's trainee ranks expires with the session.
        # Require positive scope proof: even an unpooled minimum can protect independent
        # service cover. Each other duty keeps its own assignment floor.
        supervision = definition.get('supervision')
        local = bool(not pooled and supervision and supervision['trainee_category_ids']
                     and implies(policy['definition']['scope'], {'category_ids': supervision['trainee_category_ids']}))
        # Pooled rules already resolve every overlapping peer here. Closing this shift must not
        # rewrite a peer's participants, because peer duties remain open and unchanged.
        peers = staffing_peers(data, policy, start, end, shifts=overlapping_shifts) if pooled else [shift]
        bounds = sorted({*own_bounds, *(t for peer in peers if peer is not shift
                                        for t in cuts_for(peer) if start < t < end)})
        for a, b in zip(bounds, bounds[1:]):
            if not staffing_applies(data, policy, shift, a, b, scope=scope):
                continue
            active_peers = ([peer for peer in staffing_peers(
                data, policy, a, b, shifts=peers) if peer['id'] != shift['id']]
                            if pooled else [post_shift])
            for detail in staffing_counts(data, policy, post_shift, a, b, peers=active_peers,
                                          presence=post_presence, include_credit=False):
                add('cover', policy.get('name') or 'Cover rule', detail['required'], policy, pooled,
                    affected_shift_ids=tuple(peer['id'] for peer in active_peers) if pooled else (), local=local)
    return list(lines.values()), blocks


def _absence_needs_review(data, pid, a, b):
    from .request_leave_provenance import row_is_operational, row_is_unresolved
    from .validation import person_rows

    return any(overlaps(a, b, aware(row['start']), aware(row['end']))
               and (not row_is_operational(row, a) or row_is_unresolved(row, a))
               for row in person_rows(data, 'availability', pid))


def _automatic_blocker(data, shift, policy, away, blocks):
    from .assignment_override import has_override_reason
    from .generation_scope import protects_existing

    workspace = data.get('workspace') or {}
    if not policy or not policy['auto_close']:
        return 'policy'
    if (workspace.get('status') != 'draft' or workspace.get('archived_at') is not None
            or workspace.get('base_publication_id') or shift.get('workspace_id') != workspace.get('id')
            or shift.get('series_state_frozen') or shift.get('series_modified')):
        return 'protected_session'
    absent = {person['person_id'] for person in away}
    # A template's fixed usual seats are restored on reopen. A planner's
    # protected seat, even for somebody away, must never be hidden by automation.
    if any(p['person_id'] not in absent or (p.get('fixed') and p.get('source') != 'recurring')
           or has_override_reason(p)
           or protects_existing(data, shift, p) for p in shift['participants']):
        return 'protected_participants'
    if blocks and policy['block_when_mandatory_cover_affected']:
        return 'mandatory_cover'
    a, b = aware(shift['start']), aware(shift['end'])
    if any(_absence_needs_review(data, pid, a, b) for pid in absent):
        return 'absence_unproven'
    return None


def _supervisor_pools(data, shifts):
    """Only an empty, fully checked pool proves no alternate. A joint trial is
    evidence for staying open, never authority to write an assignment or to
    close a session that lost a competition for the same person.
    """
    from . import leadership
    from .candidate_evidence import candidate_evidence
    from .generation import allocation_overtime_allowed, lead_options
    from .generation_scope import population_allows
    from .validation import (authority_intervals, can_supervise_rank, draft_type_safety_key, effective_type_definition,
                             is_trainee, qualification_evidence_state, qualified, qualified_supervisor)

    pools, holds = {}, {}
    for sid, shift in shifts.items():
        definition = effective_type_definition(data, shift)
        rule = definition.get('supervision')
        if not rule:
            continue
        safety = (data.get('_draft_type_safety') or {}).get(draft_type_safety_key(shift))
        if ((safety and safety[1])
                or rule['capability_id'] not in data.get('_duty_capabilities', data['capabilities'])):
            holds[sid] = 'supervision_unproven'
            continue
        a, b = aware(shift['start']), aware(shift['end'])
        intervals = authority_intervals(data, a, b)
        usual = usual_assignee_ids(shift)
        pool, trainees = {}, None
        for pid in data['people']:
            if pid in usual or not population_allows(data, shift, pid):
                continue
            if not all(qualified_supervisor(data, shift, {'person_id': pid}, lo, hi, definition=definition)
                       for lo, hi in intervals):
                continue
            exclusions = candidate_evidence(data, pid, shift, definition=definition)['exclusions']
            # On an ordinary duty, a service grant can authorize only the overtime
            # placement. Neither mode may bypass absence, restriction or recurring pool checks.
            overtime = bool(definition.get('extra_cover'))
            if (not overtime and exclusions and all(r['code'] == 'ELIGIBILITY_MISSING' for r in exclusions)
                    and qualified(data, pid, {**shift, 'overtime': True}, definition, a, b)):
                overtime = True
                exclusions = []
            if exclusions:
                if (_absence_needs_review(data, pid, a, b)
                        or any(qualification_evidence_state(data, pid, shift, r) == 'unknown' for r in exclusions)):
                    holds[sid] = 'supervision_unproven'
                continue
            seat = {'id': f'{sid}-{pid}', 'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                    'participation': 'supervisor', 'source': 'auto_schedule', 'fixed': False,
                    'overtime': overtime, 'team_lead': False}
            if overtime and not allocation_overtime_allowed(data, shift, pid, participant=seat):
                # A lead-only offer must consume a lead turn in the joint trial too.
                may_lead, _ = lead_options(data, shift, seat, leadership.summary(data, shift), editable=True)
                if not may_lead:
                    continue
                seat['team_lead'] = True
                if not allocation_overtime_allowed(data, shift, pid, participant=seat):
                    continue
            # A solo trial does not exercise supervisor-specific capacity or rank limits.
            if trainees is None:
                trainees = [tid for tid in data['people'] if population_allows(data, shift, tid)
                            and all(is_trainee(data, rule, {'person_id': tid}, lo, hi, shift) for lo, hi in intervals)]
            if not any(all(can_supervise_rank(data, shift, pid, tid, lo, hi) for lo, hi in intervals)
                       for tid in trainees):
                holds[sid] = 'supervision_unproven'
                continue
            pool[pid] = seat
        if pool:
            pools[sid] = pool
    return pools, holds


def _supervision_trial(shifts, pools):
    from .validation import distinct_matches

    # Match simultaneous starts together, reserving each person through the
    # end of their duty. A failed matching need not imply infeasibility.
    starts = defaultdict(list)
    for sid in pools:
        starts[aware(shifts[sid]['start'])].append(sid)
    reserved, trial = {}, {}
    for start, ids in sorted(starts.items()):
        matches = distinct_matches({sid: [pid for pid in sorted(pools[sid]) if reserved.get(pid, start) <= start]
                                    for sid in ids})
        if len(matches) != len(ids):
            return None
        for pid, sid in matches.items():
            shift = shifts[sid]
            reserved[pid] = aware(shift['end'])
            trial[sid] = {**shift, 'participants': [pools[sid][pid]]}

    return trial


def _closure_batch_blockers(data, candidates):
    """Test the actual closure batch before trying any hypothetical replacements."""
    if not candidates:
        return {}
    from .proposal_reconciliation import comparison
    from .validation import evaluate

    pools, holds = _supervisor_pools(data, candidates)
    closing = candidates.keys() - pools.keys() - holds.keys()
    if not closing and not pools:
        return holds

    # Never credit an unassigned substitute to meet a surviving obligation.
    # Compare once per batch, keeping unrelated pre-existing gaps out of the decision.
    original = evaluate(data, explain_findings=False)
    remaining, checked = data, original
    if closing:
        projected = [{**row, 'cancelled': True, 'auto_closed': True} if row['id'] in closing else row
                     for row in data['shifts']]
        projected_data = {**data, 'shifts': projected}
        result = evaluate(projected_data, explain_findings=False)
        if comparison(original, result, aggregate_coverage=False)['no_new_problems']:
            remaining, checked = projected_data, result
        else:
            holds.update(dict.fromkeys(closing, 'cover_unproven'))

    if pools:
        trial = _supervision_trial(candidates, pools)
        # Rest, hours and other shared limits can bind even across disjoint duties.
        proven = False
        if trial:
            roster = [trial.get(row['id'], row) for row in remaining['shifts']]
            result = evaluate({**remaining, 'shifts': roster}, explain_findings=False)
            proven = comparison(checked, result, aggregate_coverage=False)['no_new_problems']
        holds.update(dict.fromkeys(pools, 'alternate_supervisor' if proven else 'supervision_unproven'))
    return holds


_CLOSURE_REVIEW = {
    'alternate_supervisor': 'Check the available alternate supervisor before closing.',
    'supervision_unproven': 'Check supervision across these sessions before closing.',
    'cover_unproven': 'Check remaining cover before closing these sessions.',
    'absence_unproven': 'Verify the recorded absence before closing.',
}


def closure_proposal(data, start, end, *, shift_ids=None):
    """Offer editable sessions whose usual people are away for the entire duty."""
    from . import leadership
    from .conditions import DRAFT_PROOF_AUTHORITY_KEYS, active_rules, counting_views
    from .date_sets import prepare_date_sets
    from .validation import (TrialPresence, coverage_boundaries, coverage_boundary_inputs, effective_type_definition,
                             index_person_rows, supervision_commitments)

    # Limit edits, never the validation horizon or the remaining duties.
    focus = set(data['focus_ids'])
    if shift_ids is not None:
        focus.intersection_update(shift_ids)
    candidates = [row for row in data['shifts'] if row['id'] in focus
                  and not inactive(row) and not row.get('locked') and start <= aware(row['start']) < end
                  and usual_assignee_ids(row)]
    if not candidates:
        return []
    # Prepared callers may carry mutable evaluation caches. This read owns its own.
    context = {key: value for key, value in data.items() if not key.startswith('_')
               or key in (*DRAFT_PROOF_AUTHORITY_KEYS, '_catalogue_v2_materialized', '_group_witness_population',
                          '_overtime_authority', '_overtime_current_offers', '_overtime_originals')}
    # A partial read can still explain the recorded absence, but an omitted
    # qualification list is not evidence that nobody can supervise.
    evidence = ('grants', 'memberships', 'eligibilities', 'availability', 'rotations')
    complete = (bool(context.get('people')) and not data.get('_partial')
                and all(key in context for key in evidence))
    for key in evidence:
        context.setdefault(key, ())
    finish = max(aware(row['end']) for row in candidates)
    zone = ZoneInfo(context['organisation']['timezone'])
    days = start.astimezone(zone).date(), (finish - timedelta(microseconds=1)).astimezone(zone).date()
    context.update(_person_rows=index_person_rows(context), _line_index_cache={}, _scope_interval_cache={},
                   _restriction_interval_cache={}, _date_set_cache=prepare_date_sets({**context, 'workspace': None}, *days))
    context.setdefault('_overtime_originals', {p['id']: p for p in data['policies']})
    context['policies'] = context['_active_policies'] = active_rules(data['policies'], context=context)
    context['_counted_policies'] = counting_views(context, context['policies'])
    context['_supervision_commitments'] = supervision_commitments(context)
    leadership.prepare(context)
    absences = _proposal_absences(context, set().union(*(usual_assignee_ids(row) for row in candidates)), start, finish)
    cover = [p for p in context['policies'] if p['definition']['rule']['kind'] == 'minimum_cover'
             and p['definition']['severity'] == 'mandatory']
    rules = _cover_index(context, cover, start, finish)
    lookup = overlap_lookup((aware(row['start']), aware(row['end']), row) for row in context['shifts'] if not inactive(row))
    inputs, bounds = coverage_boundary_inputs(context), {}
    presence = TrialPresence({row['id']: row for row in context['shifts']})

    def boundaries(row):
        if row['id'] not in bounds:
            a, b = aware(row['start']), aware(row['end'])
            points = coverage_boundaries(context, row, a, b, inputs=inputs, presence=presence)
            if effective_type_definition(context, row).get('supervision'):
                for person in row['participants']:
                    for other, lo, hi in context['_supervision_commitments'].get(person['person_id'], ()):
                        if other != row['id'] and overlaps(a, b, lo, hi):
                            points.update(t for t in (lo, hi) if a < t < b)
            bounds[row['id']] = points
        return bounds[row['id']]

    closure_policies = active_absence_closure_policies(context)
    proposal, eligible = [], {}
    for shift in sorted(candidates, key=lambda row: (aware(row['start']), row['id'])):
        a, b = aware(shift['start']), aware(shift['end'])
        away, source_absences = _proposal_away(shift, absences, a, b)
        if away:
            policy = absence_closure_policy_for(context, shift, policies=closure_policies)
            lines, blocks = _proposal_requirements(
                context, shift, a, b, rules, [row for _, _, row in lookup(a, b)], boundaries, presence, away,
                all_mandatory=policy is not None and policy['mandatory_cover_block_scope'] == 'all_mandatory')
            closure_allowed = True if policy is None else policy['allow_closure']
            blocker = _automatic_blocker(context, shift, policy, away, blocks)
            if blocker is None:
                eligible[shift['id']] = shift
            proposal.append({'shift_id': shift['id'], 'start': shift['start'], 'end': shift['end'],
                             'service_ids': list(shift['service_ids']), 'location_id': shift['location_id'],
                             'assignment_type_id': shift['assignment_type_id'], 'away': away,
                             'source_absences': source_absences,
                             'required_by': lines, 'selected': not lines and closure_allowed,
                             'closure_allowed': closure_allowed,
                             'auto_close_blocker': blocker,
                             'closure_policy_id': policy['policy_id'] if policy is not None else None,
                             'closure_policy_name': policy['policy_name'] if policy is not None else None})
    blockers = (_closure_batch_blockers(context, eligible) if complete
                else dict.fromkeys(eligible, 'supervision_unproven'))
    for row in proposal:
        if row['shift_id'] in blockers:
            row['auto_close_blocker'] = blockers[row['shift_id']]
        if review := _CLOSURE_REVIEW.get(row['auto_close_blocker']):
            row['auto_close_review'] = review
            row['selected'] = False
        row['auto_close_eligible'] = row['auto_close_blocker'] is None
    return proposal


def automatic_closure_candidates(data, start=None, end=None, *, shift_ids=None):
    """Identify unlocked draft sessions eligible for policy-gated automatic closure."""
    workspace = data.get('workspace') or {}
    if workspace.get('status') and workspace['status'] != 'draft':
        return []
    if workspace.get('archived_at') is not None:
        return []
    if not _has_absence_closure_policies(data):
        return []
    zone = data['organisation']['timezone']
    if start is None and workspace.get('starts_on'):
        start = local_midnight(date.fromisoformat(str(workspace['starts_on'])), zone)
    if end is None and workspace.get('ends_on'):
        end = local_midnight(date.fromisoformat(str(workspace['ends_on'])), zone)
    if start is None or end is None:
        shifts = data.get('shifts') or ()
        if not shifts:
            return []
        start = start or min(aware(row['start']) for row in shifts)
        end = end or max(aware(row['end']) for row in shifts)
    candidates = []
    for session in closure_proposal(data, start, end, shift_ids=shift_ids):
        if not session['auto_close_eligible']:
            continue
        policy_name = session.get('closure_policy_name') or 'Absence closure policy'
        candidates.append({
            **session,
            'reason': f'Auto-closed by {policy_name}: all usual assignees unavailable',
        })
    return candidates


def with_series_state(data, *, cache=False):
    from .validation import PERSON_ROWS, index_person_rows
    def dynamic(shift):
        definition = series_definition(shift)
        return not shift.get('series_state_frozen') and (definition.get('usual_assignees_fixed')
                or definition.get('close_when_all_usual_unavailable')
                or has_capacity_evidence(shift) or CAPACITY_STATE_FIELD in shift
                or shift.get('usual_assignee_unavailability') or shift.get('closure_reason') == 'usual_assignees_unavailable')
    previous = data.get('_series_state_cache')
    reuse = cache or previous is not None
    if previous is None and not any(dynamic(shift) for shift in data['shifts']):
        return data
    # Index rows retain their dictionaries; only membership/rekeying needs a new index, while absence edits need new states.
    row_key = tuple(tuple((id(row), row['person_id']) for row in data.get(name, ())) for name in PERSON_ROWS) if reuse else None
    absence_key = (data['organisation']['timezone'],
                   tuple((row['person_id'], row['start'], row['end']) for row in data.get('availability', ())),
                   tuple((row['person_id'], row.get('department_available', True), row['starts_on'], row.get('ends_on'))
                         for row in data.get('rotations', ()))) if reuse else None
    indexed = (previous['person_rows'] if previous is not None and previous['row_key'] == row_key
               else index_person_rows(data))
    states = (previous['states'] if previous is not None and previous['absence_key'] == absence_key else {})
    context = {**data, '_person_rows': indexed}
    additions, shifts = {}, []
    has_capacity = False
    for shift in data['shifts']:
        if not dynamic(shift):
            shifts.append(shift)
            continue
        capacity = has_capacity_evidence(shift)
        if capacity or CAPACITY_STATE_FIELD in shift:
            has_capacity = True
        definition = series_definition(shift)
        key = (shift['start'], shift['end'], shift.get('cancelled', False), tuple(definition.get('default_person_ids', ())),
               bool(definition.get('usual_assignees_fixed')), bool(definition.get('close_when_all_usual_unavailable')),
               # What the capacity projection reads of this one session, its people included.
               repr([shift.get(name) for name in ('capacity_slots', 'capacity_slot_closures', 'required_capacity')]
                    + sorted({row['person_id'] for row in shift['participants'] if row.get('person_id')}))
               if capacity else None)
        state = states.get(key)
        if state is None:
            if key not in additions:
                additions[key] = series_state(context, shift)
            state = additions[key]
        shifts.append(with_state(shift, state))
    result = {**data, 'shifts': shifts}
    if not reuse:
        return result
    return {**result, '_person_rows': indexed, '_series_state_cache': {
        'row_key': row_key, 'absence_key': absence_key, 'person_rows': indexed,
        'has_capacity_evidence': has_capacity,
        'states': {**states, **additions} if additions else states}}


def series_participants(definition, occurrence):
    if occurrence.get('defaults_suspended'):
        return []
    return [ParticipantInput(person_id=pid, start=occurrence["start"], end=occurrence["end"],
                             fixed=definition.usual_assignees_fixed)
            for pid in definition.default_person_ids]


def fixed_series_participants(definition, occurrence, snapshot, existing_person_ids=()):
    """Keep existing placements; only force available usual people into an active occurrence."""
    # The state reader only looks up validated fields. It never needs a serialized copy of every
    # weekday, exclusion and clock correction for each date.
    state = series_state(snapshot, {**occurrence, 'series_snapshot': {'definition': vars(definition)}})
    # Closed occurrences retain their assignments as evidence and never enter allocation.
    absent = {} if state['closed'] else {row['person_id']: row for row in state['usual_assignee_unavailability']}
    participants, skipped = [], []
    for participant in series_participants(definition, occurrence):
        pid = participant.person_id
        if pid in existing_person_ids:
            continue
        if pid not in absent:
            participants.append(participant)
            continue
        code = 'EXTERNAL_ROTATION' if 'EXTERNAL_ROTATION' in absent[pid]['codes'] else 'UNAVAILABLE'
        message = 'Away on rotation' if code == 'EXTERNAL_ROTATION' else 'Approved or recorded unavailability'
        skipped.append({'person_id': pid, 'code': code, 'message': message,
                        'start': occurrence['start'].isoformat(), 'end': occurrence['end'].isoformat()})
    return participants, skipped


def template_bookings(snapshot, *, until=None):
    """Who is booked while this draft's sessions run. A last night belongs to the draft and ends after its last day:
    `until`, its end, adds the bookings that begin between the two."""
    bookings = {}
    zone = snapshot['organisation']['timezone']
    lo, hi = (local_midnight(date.fromisoformat(str(snapshot['workspace'][key])), zone)
              for key in ('starts_on', 'ends_on'))
    if until is not None:
        hi = max(hi, until)
    for shift in snapshot['shifts']:
        if not inactive(shift):
            for p in shift['participants']:
                start, end = aware(p['start']), aware(p['end'])
                # Neighbouring history that no session of this draft can meet is left out.
                # Keep overnight bookings crossing either boundary. The full validator still reads all history.
                if start < hi and lo < end:
                    bookings.setdefault(p['person_id'], []).append((shift['id'], start, end))
    return bookings


def occurrence_participants(definition, occurrence, snapshot, bookings):
    """Usual bookings and skipped people for a new occurrence, before any auto-schedule edits."""
    from .validation import person_rows, rotation_blocks

    if definition.usual_assignees_fixed:
        return fixed_series_participants(definition, occurrence, snapshot)
    a, b = occurrence['start'], occurrence['end']
    participants = []
    usual, skipped = series_participants(definition, occurrence), []
    busy = set()
    if usual:
        # ``bookings`` already contains every active assignment in the snapshot and
        # the occurrences materialised earlier in this batch.  Rebuilding the full
        # overlap sweep for each occurrence made expansion quadratic in the number
        # of sessions.  A candidate only needs to know whether its usual person has
        # one intersecting booking, so use the indexed per-person intervals directly.
        busy = {
            participant.person_id
            for participant in usual
            if any(lo < b and a < hi for _, lo, hi in bookings.get(participant.person_id, ()))
        }
    for participant in usual:
        pid = participant.person_id
        if rotation_blocks(snapshot, pid, a, b):
            code, message = 'EXTERNAL_ROTATION', 'Away on rotation'
        elif any(r['person_id'] == pid and overlaps(a, b, aware(r['start']), aware(r['end']))
                 for r in person_rows(snapshot, 'availability', pid)):
            code, message = 'UNAVAILABLE', 'Approved or recorded unavailability'
        elif pid in busy:
            code, message = 'TIME_OVERLAP', 'Already booked at this time'
        else:
            participants.append(participant)
            continue
        skipped.append({'person_id': pid, 'code': code, 'message': message,
                        'start': a.isoformat(), 'end': b.isoformat()})
    return participants, skipped


class SeriesResourceUnknown(ValueError):
    def __init__(self, pool_id):
        super().__init__('A required resource pool is unavailable in this rota. Review its baseline and the template.')
        self.pool_id = pool_id


def opening_calendar_ids(snapshot, location_id, service_ids):
    """The department, services and place hierarchy jointly govern each session."""
    from .validation import ancestor_ids

    owners = [snapshot['services'][sid] for sid in service_ids]
    owners += [snapshot['locations'][lid] for lid in ancestor_ids(snapshot, location_id)]
    department_calendar_id = (snapshot.get('department') or {}).get('operating_calendar_id')
    if department_calendar_id:
        owners.append({'calendar_id': department_calendar_id})
    return {owner['calendar_id'] for owner in owners if owner.get('calendar_id')}


def opening_intervals(snapshot, occurrence, type_definition, calendars):
    from .resources import resource_intervals

    for calendar in calendars:
        yield calendar, aware(occurrence['start']), aware(occurrence['end'])
    for demand, a, _, b in resource_intervals(occurrence, type_definition, snapshot['organisation']['timezone']):
        pool = snapshot['resource_pools'].get(demand['resource_pool_id'])
        if pool is None:
            raise SeriesResourceUnknown(demand['resource_pool_id'])
        if a < b and (calendar := snapshot.get('operating_calendars', {}).get(pool.get('calendar_id'))):
            yield calendar, a, b


def usable_occurrences(snapshot, location_id, assignment_type_id, definition, occurrences, issues, invalid_dates,
                       *, omissions=None):
    """Filter resolved dates before materialisation and apply explicit opening overrides."""
    from .date_sets import prepare_date_sets
    from .resources import closed_intervals, closed_opening_days, explicit_override_intervals
    from .time import configured_duration_matches, within_duty_duration_limit
    from .validation import maximum_duration_minutes

    calendar_ids = opening_calendar_ids(snapshot, location_id, definition.service_ids)
    opening_calendars = snapshot.get('operating_calendars', {})
    calendars = [opening_calendars[cid] for cid in calendar_ids
                 if cid in opening_calendars and (
                     omissions is not None or opening_calendars[cid]['definition'].get('date_set_rules')
                     or opening_calendars[cid]['definition'].get('overrides'))]
    type_definition = snapshot['types'][assignment_type_id]['definition']

    def closed(occurrence):
        intervals = list(opening_intervals(snapshot, occurrence, type_definition, calendars))
        source = [occurrence['excluded_by'], None] if 'excluded_by' in occurrence else None
        for calendar, a, b in intervals:
            for _, rule in closed_opening_days(calendar, a, b, data=snapshot):
                if omissions is None or not rule.get('date_set_id') or not calendar.get('id'):
                    return True
                candidate = [rule['date_set_id'], calendar['id']]
                if source is not None and source != candidate:
                    return True
                source = candidate
        # Only credit a date set if the session would fit every dated override without it.
        start, end = occurrence['start'], occurrence['end']
        for calendar in calendars:
            windows = explicit_override_intervals(calendar, start, end)
            if windows is not None and not any(a <= start and end <= b for a, b in windows):
                return True
        if source is None:
            return False
        # Re-evaluate every required interval without the proposed cause. This includes
        # the source calendar's next winning rule or weekday and each resource's own hours.
        for calendar, a, b in intervals:
            if calendar.get('id') == source[1] and source[1] is not None:
                rules = [r for r in calendar['definition']['date_set_rules'] if r['date_set_id'] != source[0]]
                calendar = {**calendar, 'definition': {**calendar['definition'], 'date_set_rules': rules}}
            if closed_intervals(calendar, a, b, data=snapshot):
                return True
        if (configured_duration_matches(type_definition, start, end, zone)
                and within_duty_duration_limit(start, end, maximum, snapshot['organisation']['timezone'])):
            omissions[occurrence['occurrence_on'].isoformat()] = source
        return True

    zone = snapshot['organisation']['timezone'] if type_definition.get('default_timing') else definition.timezone
    maximum = maximum_duration_minutes(type_definition)
    series_zone = ZoneInfo(definition.timezone)
    snapshot = {**snapshot, '_date_set_cache': prepare_date_sets(snapshot)}
    usable = []
    for occurrence in occurrences:
        if closed(occurrence):
            continue
        a, b = occurrence['start'], occurrence['end']
        day = occurrence['occurrence_on']
        corrected = isinstance(definition, DutySeriesDefinition) and day.isoformat() in definition.time_overrides
        clock_change = a.astimezone(series_zone).utcoffset() != b.astimezone(series_zone).utcoffset()
        fits = (configured_duration_matches(type_definition, a, b, zone)
                and within_duty_duration_limit(a, b, maximum, snapshot['organisation']['timezone']))
        # Only a clock change or a dated correction makes a date invalid here. An ordinary occurrence keeps
        # the duty-type checks it always had when the duty is written (DURATION_LIMIT and validation findings).
        if fits or not (corrected or clock_change):
            usable.append(occurrence)
            continue
        prior_issues = len(issues)
        if corrected:
            # Keep endpoint choices available when a correction does not fit the duty.
            original = definition.model_copy(update={'time_overrides': {}})
            expand_dated(original, day, day + timedelta(days=1), issues)
        if len(issues) == prior_issues:
            invalid_dates.append(day.isoformat())
    return usable


MAX_PREVIEW_DAYS = 366

def expand(definition: SeriesDefinition, starts_on: date, ends_on: date | None) -> list[dict]:
    """Occurrences for readers that cannot ask anybody (events, where everyone is): a time at a clock change is read as
    local_clock reads it, an end that comes twice as the second. A coordinator settles the times of duties through
    `expand_dated` and its `time_issues`."""
    return [{'start': row['start'], 'end': row['end']} for row in expand_dated(definition, starts_on, ends_on)]


def occurrence_timing(definition, day, by_day=None, excluded=None):
    if by_day is None:
        by_day = {timing.weekday: timing for timing in definition.days}
    if excluded is None:
        excluded = definition.excluded_dates
    timing = by_day.get(day.weekday())
    # Anchor is explicit, independent of today and the requested viewport.
    week = (day - definition.anchor).days // 7
    if timing is None or day in excluded or week % definition.interval_weeks:
        return None
    occurrence = definition.month_occurrence
    if occurrence == -1 and (day + timedelta(days=7)).month == day.month:
        return None
    if occurrence is not None and occurrence != -1 and (day.day - 1) // 7 + 1 != occurrence:
        return None
    return timing


def occurrence_endpoints(day, timing):
    overnight = timing.end_time != '24:00' and timing.end_time < timing.start_time
    return (('start', day, timing.start_time),
            ('end', day + timedelta(days=overnight), timing.end_time))


def expand_dated(definition: SeriesDefinition, starts_on: date, ends_on: date | None, time_issues=None,
                 *, invalid_choice_dates=None, data=None, omitted=None) -> list[dict]:
    # An ongoing template has a bounded one-year preview; drafts pass their own end.
    ends_on = ends_on or starts_on + timedelta(days=MAX_PREVIEW_DAYS)
    if not 0 < (ends_on - starts_on).days <= MAX_PREVIEW_DAYS:
        raise ValueError(f"Recurrence preview is bounded to {MAX_PREVIEW_DAYS} days")
    by_day = {d.weekday: d for d in definition.days}
    excluded = set(definition.excluded_dates)
    overrides = definition.time_overrides if isinstance(definition, DutySeriesDefinition) else {}
    selectors = {key: getattr(definition, key, ()) for key in SERIES_DATE_FIELDS}
    calendar = None
    if data is not None and (ids := series_date_sets(selectors)):
        from .date_sets import prepare_date_sets
        calendar = {'date_sets': {key: data['date_sets'][key] for key in ids if key in data.get('date_sets', {})}}
        calendar['_date_set_cache'] = prepare_date_sets(calendar, starts_on, ends_on - timedelta(days=1))
    results = []
    for offset in range((ends_on - starts_on).days):
        day = starts_on + timedelta(days=offset)
        timing = occurrence_timing(definition, day, by_day, excluded)
        if timing is None:
            continue
        excluded_by = set() if omitted is not None else None
        effect = series_date_effect(calendar, selectors, day, excluded_by=excluded_by) if calendar else None
        if effect == 'omit':
            # Resolve a potential omission privately. An excluded date never prompts for a clock choice.
            if excluded_by and len(excluded_by) == 1:
                try:
                    stamps = _occurrence_times(day, timing, definition.timezone, overrides.get(day.isoformat()), [])
                except ValueError:
                    continue  # No unambiguous interval to attribute to this rule.
                if stamps:
                    omitted.append({**stamps, 'occurrence_on': day, 'excluded_by': excluded_by.pop()})
            continue
        prior_issues = len(time_issues) if invalid_choice_dates is not None and time_issues is not None else None
        try:
            stamps = _occurrence_times(day, timing, definition.timezone, overrides.get(day.isoformat()), time_issues)
        except LocalTimeChoiceMismatch:
            if invalid_choice_dates is None:
                raise
            if prior_issues is not None:
                del time_issues[prior_issues:]
            invalid_choice_dates.add(day.isoformat())
            continue
        if stamps is not None:
            results.append({**stamps, 'occurrence_on': day, **({'defaults_suspended': True} if effect else {})})
    return results


def _occurrence_times(day, timing, zone, override, time_issues):
    stamps, unresolved, adjusted = {}, [], False
    for field, local_day, clock in occurrence_endpoints(day, timing):
        choice = getattr(override, field, None)
        try:
            stamps[field] = local_stamp(local_day, clock, zone)
        except LocalTimeUnresolved as error:
            unresolved.append((field, error))
            if choice is not None:
                stamps[field] = local_stamp(local_day, clock, zone, choice)
            elif time_issues is None:
                stamps[field] = local_clock(local_day, clock, zone, end=field == 'end')
            else:
                time_issues.append({'occurrence_on': day.isoformat(), 'field': field, 'time': error.details()})
        else:
            if choice is not None and choice != stamps[field]:
                # The other endpoint can move on the same local date to keep the configured duty duration.
                local = choice.astimezone(ZoneInfo(zone))
                expected_day = local_day + timedelta(days=clock == '24:00')
                if local.date() != expected_day or local.second or local.microsecond:
                    raise LocalTimeChoiceMismatch()
                stamps[field], adjusted = choice, True
    if adjusted and not unresolved:
        raise LocalTimeChoiceMismatch()
    if len(stamps) != 2:
        return None
    if stamps['end'] <= stamps['start']:
        if unresolved and time_issues is None:
            return None  # only skipped hours: nothing takes place on this day
        if unresolved:
            time_issues.extend({'occurrence_on': day.isoformat(), 'field': field, 'time': error.details()}
                               for field, error in unresolved)
            return None
        raise ValueError('End must follow start; intervals are start-inclusive/end-exclusive')
    return stamps

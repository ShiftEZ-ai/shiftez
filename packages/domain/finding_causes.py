"""Explain existing lower-bound findings using canonical scope, credit and eligibility facts.

Opportunities are upper bounds: these hints never certify a feasible schedule or relax a rule.
All caches belong to one evaluation, including its current assignments and definitions.
"""
from bisect import bisect_left
from collections import defaultdict
from datetime import date, timedelta
from functools import cache, cached_property
import json
import math
from zoneinfo import ZoneInfo
from pydantic import ValidationError

from .conditions import EvaluationSnapshot, _session_answer, cover_trigger_ids
from .time import aware, duration_hours, local_midnight, overlaps, union_hours, zone_info
from .participation import presence_intervals
from .date_sets import DateSetRangeError
from .recurrence import (SeriesResourceUnknown, expand_dated, inactive, occurrence_participants,
                         stored_series_definition, template_bookings, usable_occurrences, usual_assignee_ids)
from . import leadership


# One reader per quota metric (QuotaMetric): a metric without its own reader fails loudly instead of counting zero.
METRIC_CREDIT = {
    'duties': lambda got: int(got['duty']),
    'lead_turns': lambda got: int(got['duty']),
    'session_units': lambda got: got['session_units'],
    'scheduled_hours': lambda got: union_hours(got['intervals']),
    'reserved_hours': lambda got: union_hours(got['intervals']),
    'workload_credit': lambda got: got['credits'],
    'training_credit': lambda got: got['credits'],
    'weekends': lambda got: got['weekends'],
}


def metric_credit(metric, got):
    """The credit one quota contribution gives its metric; weekends stay anchor sets so each counts once."""
    reader = METRIC_CREDIT[metric]
    if got is None:
        return set() if metric == 'weekends' else 0
    return reader(got)


class SessionWindows:
    """Sessions by duty type, sorted by start, so a window reads only the sessions that can overlap it."""

    def __init__(self, shifts):
        groups = defaultdict(list)
        for position, (sid, shift) in enumerate(shifts.items()):
            row = aware(shift['start']), aware(shift['end']), position, sid
            groups[shift['assignment_type_id']].append(row)
            groups[None].append(row)
        self._index = {}
        for key, rows in groups.items():
            rows.sort()
            longest = max([end - start for start, end, *_ in rows] + [timedelta(0)])
            self._index[key] = [start for start, *_ in rows], longest, rows

    def overlapping(self, type_ids, a, b):
        """Session ids of these duty types (any type when empty) overlapping [a, b), in snapshot order."""
        found = []
        for key in (set(type_ids) if type_ids else (None,)):
            if key not in self._index:
                continue
            starts, longest, rows = self._index[key]
            for start, end, position, sid in rows[bisect_left(starts, a - longest):bisect_left(starts, b)]:
                if overlaps(a, b, start, end):
                    found.append((position, sid))
        return [sid for _, sid in sorted(found)]


def quota_shortfalls(data):
    """Check mandatory minima against optimistic credit and supervised-place bounds."""
    from .candidate_evidence import candidate_evidence
    from .conditions import with_tags
    from .cp_sat_quotas import blocking_unresolved
    from .generation_scope import population_allows, selected_session_ids
    from .quota_capacity import quota_lookup_context
    from .quotas import InvalidQuotaPresence, applicable_policies, evaluate_quotas, mandatory_minimum
    from .validation import (ancestor_ids, authority_intervals, effective_type_definition, exception_for,
                             is_trainee, participation_for, prepare_assignment_trials, qualified_supervisor, supervision_capacity,
                             supervision_limit_policies, trainee_cap)

    # Direct readiness callers can supply an unresolved snapshot. Offers and their caps need
    # the same expanded policies as the generation candidate checks.
    data = quota_lookup_context(data)
    if '_overtime_originals' not in data:
        data = prepare_assignment_trials(with_tags(dict(data)))
    selected = set(selected_session_ids(data))
    editable = {s['id'] for s in data['shifts'] if s['id'] in selected and not s['locked']
                and not data['workspace'].get('base_publication_id')}
    shifts = {s['id']: s for s in data['shifts'] if not inactive(s)
              and data['types'][s['assignment_type_id']]['department_id'] == data['workspace']['department_id']}
    catalogue = applicable_policies(data)

    if not any(mandatory_minimum(p) for p in catalogue):
        return []

    check = data.get('_check_budget', lambda: None)
    causes = FindingCauses(data)
    windows = SessionWindows(shifts)
    rows, trainees = [], defaultdict(dict)
    originals = {sid: {p['person_id']: p for p in s['participants']} for sid, s in shifts.items()}

    @cache
    def assignable(sid, pid):
        shift = shifts[sid]
        return (sid in editable and population_allows(data, shift, pid)
                and candidate_evidence(data, pid, shift)['eligible_and_available'])

    def prospective(shift, pid, overtime):
        a, b = aware(shift['start']), aware(shift['end'])
        return {'person_id': pid, 'start': shift['start'], 'end': shift['end'], 'overtime': overtime,
                'team_lead': True, 'participation': participation_for(data, pid, shift, a, b)}

    @cache
    def supervision_bound(sid):
        """Per authority interval: the trainees who need a supervised place throughout it, and its places.

        Each interval alone is a necessary condition, as the solver and the check test every interval.
        A trainee counts only when every option keeps them present throughout the interval, while a
        supervisor counts when any option is present at all, so split work can only loosen the bound.
        """
        shift = shifts[sid]
        definition = effective_type_definition(data, shift)
        supervision = definition.get('supervision')
        if not supervision or sid not in editable:
            return None
        try:
            # Existing work keeps its recorded presence; a full-duty prospect is present throughout.
            recorded = {pid: [(aware(x), aware(y)) for x, y in presence_intervals(p)]
                        for pid, p in originals[sid].items()}
        except ValidationError:
            # Invalid recorded presence is diagnosed by the canonical check.
            return None
        whole = [(aware(shift['start']), aware(shift['end']))]
        options = {}
        for pid in data['people']:
            check()
            choices = [(originals[sid][pid], recorded[pid])] if pid in originals[sid] else []
            if choices or assignable(sid, pid):
                choices.append((prospective(shift, pid, False), whole))
            if choices:
                options[pid] = choices

        def present(spans, a, b, throughout):
            parts = [(max(x, a), min(y, b)) for x, y in spans if overlaps(a, b, x, y)]
            return union_hours(parts) + 1e-9 >= duration_hours(a, b) if throughout else bool(parts)

        no_competing_duties = {**data, '_supervision_commitments': {}}
        intervals = []
        for a, b in authority_intervals(data, *whole[0]):
            trainee_ids, supervisors = set(), []
            for pid, choices in options.items():
                check()
                if all(present(spans, a, b, True) and is_trainee(data, supervision, p, a, b, shift)
                       for p, spans in choices):
                    trainee_ids.add(pid)
                elif any(present(spans, a, b, False) and qualified_supervisor(
                        no_competing_duties, shift, p, a, b, definition=definition) for p, spans in choices):
                    supervisors.append(pid)
            paired = [{'person_id': pid} for pid in trainee_ids]
            places = 0
            for pid in supervisors:
                cap = trainee_cap(supervision['trainees_per_supervisor'], len(trainee_ids))
                for policy in supervision_limit_policies(data, shift, pid, a, b):
                    rule = policy['definition']['rule']
                    if rule['mode'] == 'capacity':
                        bound, _ = supervision_capacity(data, rule, paired, a, b, supervisor_id=pid)
                        if bound['scheduled'] == len(paired):
                            cap = min(cap, bound.get('permitted_maximum', bound['maximum']))
                places += cap
            intervals.append((frozenset(trainee_ids), places))
        return intervals

    def assess(policy, pid, a, b, amount, *, catalogue=None, **_):
        check()
        if not mandatory_minimum(policy):
            return
        rule = policy['definition']['rule']
        opportunities, types = {}, set()
        whole = rule['metric'] in {'duties', 'lead_turns'}
        if whole:
            try:
                opportunities.update(dict.fromkeys(causes.duty_capacity.recorded(policy, pid, a, b), 1))
            except InvalidQuotaPresence:
                return  # Malformed recorded presence cannot prove a shortage.
            types.update(shifts[sid]['assignment_type_id'] for sid in opportunities)
        weekend_metric = rule['metric'] == 'weekends'
        weekend_anchors = set()
        for sid in windows.overlapping(rule['assignment_type_ids'], a, b):
            check()
            shift = shifts[sid]
            if whole and pid in originals[sid]:
                continue  # Already assessed in recorded(), including any change of form.
            kept = (sid, pid) in causes.duty_capacity.kept
            if not kept and sid not in editable:
                continue
            try:
                best = metric_credit(rule['metric'], causes.duty_capacity.opportunity(policy, pid, shift, a, b))
            except InvalidQuotaPresence:
                return  # Invalid recorded presence is diagnosed by the canonical quota check.
            if best:
                types.add(shift['assignment_type_id'])
                if not kept and (not assignable(sid, pid) or (
                        rule['metric'] == 'lead_turns' and not causes.duty_capacity.can_lead(pid, shift))):
                    continue
                if weekend_metric:
                    weekend_anchors.update(best)
                # Weekend anchors stay sets so the supervised grouping can count each weekend once.
                opportunities[sid] = best
        possible = len(weekend_anchors) if weekend_metric else sum(opportunities.values())
        if whole:
            possible, _ = causes.duty_capacity.bound(pid, rule, opportunities)
        against = causes.opposing_maximum.find(policy, pid, a, b, amount, possible, opportunities, catalogue)
        if against:
            possible = against[0]
        prefill = causes.prefill(policy, a, b, pid, (shifts[sid] for sid in opportunities))
        result = {'rule_ids': [policy.get('_source_policy_id', policy['id'])], 'person_ids': [pid],
                  'assignment_type_ids': sorted(set(prefill['assignment_type_ids']) or types),
                  'starts_on': prefill['starts_on'], 'ends_on': prefill['ends_on'], 'metric': rule['metric'],
                  'required': amount, 'possible': possible, 'series_ids': []}
        if against:
            rows.append({**result, 'code': 'MINIMUM_ABOVE_MAXIMUM', 'failure_class': 'configuration', 'maximum': against[1]})
        elif possible + 1e-9 < amount:
            first = max(prefill['starts_on'], data['workspace']['starts_on'])
            last = min(prefill['ends_on'], data['workspace']['ends_on'])
            if first < last:
                def earns_credit(shift):
                    got = causes.duty_capacity.extension_opportunity(policy, pid, shift, a, b)
                    return bool(metric_credit(rule['metric'], got))

                ended = causes.ended_series(policy, pid, a, b, {**prefill, 'starts_on': first, 'ends_on': last}, earns_credit)
                result['series_ids'] = sorted(s['id'] for s in ended)
                result['assignment_type_ids'] = sorted(set(result['assignment_type_ids']) | {
                    s['assignment_type_id'] for s in data.get('recurring_series', ()) if s['id'] in result['series_ids']})
            rows.append({**result, 'code': 'RECURRING_SESSIONS_ENDED' if result['series_ids']
                         else 'PERSON_MINIMUM_SHORTFALL', 'failure_class': 'configuration'})
        elif any(pid in trainee_ids for sid in opportunities for trainee_ids, _ in supervision_bound(sid) or ()):
            # A person with two matching minima can meet both with the same work.
            key = a, b, rule['metric']
            existing = trainees[key].get(pid)
            if existing is None or amount > existing[0]['required']:
                trainees[key][pid] = result, opportunities

    # Use the canonical audience, line, proration and exception logic even when the draft is already partly staffed.
    # The empty copy exposes all obligations, while every actual placement remains in the opportunity calculation.
    # The whole catalogue goes in, as the solver's quota report reads it, so its scope limit and unresolved
    # rules bind the precheck too; only minima are assessed.
    empty = {**data, '_quota_policies': catalogue, 'shifts': [{**s, 'participants': []} for s in data['shifts']]}
    findings = []

    def note(code, _message, a=None, b=None, **_):
        findings.append({'code': code, 'start': a, 'end': b})

    report = evaluate_quotas(empty, note, ancestor_ids, exception_for, explain=assess)
    # Stop exactly where the search stops: on the same unresolved findings over the same selected sessions.
    if not report or not report['complete'] and blocking_unresolved(findings, [
            (aware(s['start']), aware(s['end'])) for s in data['shifts'] if s['id'] in selected]):
        return []
    for (_, _, metric), group in trainees.items():
        size = len if metric == 'weekends' else (lambda value: value)
        credits = defaultdict(dict)
        findings = []
        for pid, (finding, opportunities) in group.items():
            findings.append(finding)
            for sid, value in opportunities.items():
                credits[sid][pid] = value
        possible, chosen = 0, {}
        for sid, candidates in credits.items():
            def bound(interval):
                trainee_ids, places = interval
                return (sum(size(value) for pid, value in candidates.items() if pid not in trainee_ids)
                        + sum(sorted((size(value) for pid, value in candidates.items() if pid in trainee_ids),
                                     reverse=True)[:places]))
            # Any one authority interval bounds the session; the tightest one binds.
            chosen[sid] = min(supervision_bound(sid) or [(frozenset(), 0)], key=bound)
            possible += bound(chosen[sid])
        if metric == 'weekends':
            # A weekend counts once per person, however many of its sessions they could work.
            free, held = defaultdict(set), defaultdict(lambda: defaultdict(set))
            for sid, candidates in credits.items():
                trainee_ids, _ = chosen[sid]
                for pid, anchors in candidates.items():
                    for anchor in anchors:
                        (held[anchor][sid] if pid in trainee_ids else free[anchor]).add(pid)
            possible = 0
            for anchor in free.keys() | held.keys():
                waiting = {sid: pids - free[anchor] for sid, pids in held[anchor].items()}
                possible += len(free[anchor]) + min(len(set().union(*waiting.values())), sum(
                    min(chosen[sid][1], len(pids)) for sid, pids in waiting.items()))
        required = sum(f['required'] for f in findings)
        if possible + 1e-9 < required:
            rows.append({**findings[0], 'code': 'SUPERVISED_MINIMUM_SHORTFALL', 'failure_class': 'configuration',
                         'person_ids': sorted(group),
                         'rule_ids': sorted({rid for f in findings for rid in f['rule_ids']}),
                         'assignment_type_ids': sorted({typ for f in findings for typ in f['assignment_type_ids']}),
                         'required': required, 'possible': possible})
    return rows

DIAGNOSTIC_VERSION = 'finding-causes-v7'

COVERAGE_CODES = frozenset({'COVERAGE_GAP', 'OPEN_EXTRA_COVER', 'COVERAGE_TARGET',
                           'SCOPED_COVERAGE_GAP', 'CAPABILITY_GAP', 'DISTINCT_PERSON_GAP',
                           'SUPERVISION_GAP', 'LEAD_GAP'})

# Open-place coverage and person minima may worsen while a draft is rearranged.
# A new or worsened lead or supervision gap is a safety failure and refuses the edit.
MINIMUM_SHORTFALL_CODES = frozenset({'QUOTA_BELOW_MINIMUM'})
DRAFT_STAFFING_GAP_CODES = frozenset({'LEAD_GAP', 'SUPERVISION_GAP'})
EDIT_NON_REFUSING_CODES = (COVERAGE_CODES - DRAFT_STAFFING_GAP_CODES) | MINIMUM_SHORTFALL_CODES

# One server-owned classification for an approved leave that still has a duty.
# Home and the draft Fix list use the same value; the user-facing wording belongs
# to the projections, while this value identifies the underlying clinical fact.
DUTIES_DURING_APPROVED_LEAVE = 'duties_during_approved_leave'
APPROVED_LEAVE_SENTENCE = 'Duties during approved leave'


def approved_leave_duty_ids(data, person_id):
    """Return assigned shifts for *person_id* that overlap approved leave.

    The snapshot contains only effective availability rows, so this helper is
    deliberately pure and does not infer leave from a quota or from a generic
    unavailable code.  A duty is included once, even when several leave rows
    overlap it.
    """
    leave = [row for row in data.get('availability', [])
             if row.get('person_id') == person_id and row.get('kind') == 'approved_leave']
    if not leave:
        return set()
    result = set()
    for shift in data.get('shifts', []):
        if shift.get('cancelled') or shift.get('closed'):
            continue
        if any(participant.get('person_id') == person_id and
               any(overlaps(aware(participant['start']), aware(participant['end']),
                             aware(row['start']), aware(row['end'])) for row in leave)
               for participant in shift.get('participants', [])):
            result.add(shift['id'])
    return result


def session_prefill_scope(scope):
    """Project people out of form defaults, retaining exact session condition alternatives."""
    from .conditions import SESSION_FIELDS, COUNT_BUCKET, has_session_lines
    from .validation import session_scope
    def tree(group):
        children = [tree(c) if 'conditions' in c else c
                    if c['field'] in SESSION_FIELDS or c['field'] == COUNT_BUCKET and has_session_lines({'conditions': [c]}) else None
                    for c in group.get('conditions', [])]
        if group.get('match', 'all') == 'any' and None in children:
            return None
        return {**group, 'conditions': [c for c in children if c is not None]} if any(children) else None
    result = session_scope(scope)
    if result.get('conditions'):
        projected = tree(result['conditions'])
        result = {k: v for k, v in result.items() if k != 'conditions'}
        if projected:
            result['conditions'] = projected
    return result


def _without_internal_keys(value):
    """Copy a fix-hint value without server-only underscore-prefixed fields."""
    if isinstance(value, dict):
        return {key: _without_internal_keys(item) for key, item in value.items()
                if not (isinstance(key, str) and key.startswith('_'))}
    if isinstance(value, list):
        return [_without_internal_keys(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_without_internal_keys(item) for item in value)
    if isinstance(value, set):
        return {_without_internal_keys(item) for item in value}
    return value


class PotentialRoles(dict):
    """Each person's part in one duty, worked out for the people a check asks about."""

    def __init__(self, data, shift, a, b):
        super().__init__()
        self.data, self.duty = data, (shift, a, b)

    def __missing__(self, person_id):
        from .validation import participation_for
        self[person_id] = participation_for(self.data, person_id, *self.duty)
        return self[person_id]


class FindingCauses:
    def __init__(self, data, *, coverage_availability=None):
        # Cause explanations are one evaluation. Keep their availability answers
        # off the caller's snapshot while sharing one map within this call.
        if coverage_availability is None and data.get('_coverage_availability_owned'):
            coverage_availability = data.get('_coverage_availability_cache')
        else:
            # A caller-supplied map has no safe lifetime proof; never share it across calls.
            coverage_availability = None
        if coverage_availability is None:
            coverage_availability = {}
        self.coverage_availability = coverage_availability
        private = {'_coverage_availability_cache': self.coverage_availability}
        self.data = data.view(**private) if isinstance(data, EvaluationSnapshot) else {**data, **private}
        self.candidates = {}
        self.sessions = {}
        self.series, self.selectors = {}, {}
        self.patterns = {}
        self.capacities = {}
        self.definitions = {}
        self.present = {}
        self.coverage_pools = {}
        self.coverage_roles = {}
        self._coverage_roles_by_pool = {}
        self.qualified_pools = {}
        self.quota_facts = {}
        self._leave_duty_ids = {}
        self._series_defaults_cache = {}
        self._policy_pf = {}
        self.shifts = {s['id']: s for s in data['shifts']}

    @cached_property
    def session_windows(self):
        return SessionWindows({sid: shift for sid, shift in self.shifts.items() if not inactive(shift)})

    @cached_property
    def ceilings(self):
        """The mandatory headcount maxima on one duty. A person-specific ceiling cannot bound everybody's capacity."""
        from .validation import SetupPolicies, person_free
        return SetupPolicies(self.data, [
            policy for policy in self.data['policies'] if policy['definition']['rule']['kind'] == 'maximum_participants'
            and policy['definition']['severity'] == 'mandatory'
            and policy['definition']['rule'].get('aggregation', 'assignment') == 'assignment'
            and person_free(policy['definition']['scope'])])

    @cached_property
    def restrictions(self):
        from .validation import SetupPolicies
        return SetupPolicies(self.data, [policy for policy in self.data['policies']
                                         if policy['definition']['rule']['kind'] == 'restriction'])

    @cached_property
    def qualified_people(self):
        from .validation import QualifiedPeople
        return QualifiedPeople(self.data)

    @cached_property
    def _always_present(self):
        """People with neither availability rows nor away rotations: always present for coverage."""
        from .validation import person_rows
        return frozenset(
            pid for pid in self.data['people']
            if not person_rows(self.data, 'availability', pid)
            and not any(not r.get('department_available', True) for r in person_rows(self.data, 'rotations', pid))
        )

    def present_people(self, a, b):
        """Everyone without a known absence, one scan per interval; `coverage_availability` keeps each absence."""
        from .validation import available_for_coverage
        if (a, b) not in self.present:
            always = self._always_present
            self.present[a, b] = [pid for pid in self.data['people']
                                  if pid in always or available_for_coverage(self.data, pid, a, b)]
        return self.present[a, b]

    @cached_property
    def duty_capacity(self):
        from .quota_capacity import DutyCapacity
        return DutyCapacity(self.data)

    @cached_property
    def opposing_maximum(self):
        from .opposing_maximum import OpposingMaximum
        return OpposingMaximum(self.data, self.duty_capacity)

    def leave_classification(self, person_id, shift_id=None):
        shift_ids = self._leave_duty_ids.get(person_id)
        if shift_ids is None:
            shift_ids = self._leave_duty_ids[person_id] = approved_leave_duty_ids(self.data, person_id)
        if shift_id is not None and shift_id not in shift_ids:
            return {}
        return ({'classification': DUTIES_DURING_APPROVED_LEAVE,
                 'leave_shift_ids': sorted(shift_ids)} if shift_ids else {})

    def exclusions(self, pid, shift):
        key = pid, shift['id']
        if key not in self.candidates:
            from .candidate_evidence import candidate_evidence, placement_exclusions
            from .validation import _effective_type_definition_view
            sid = shift['id']
            if sid not in self.definitions:
                self.definitions[sid] = _effective_type_definition_view(self.data, shift)
            evidence = candidate_evidence(self.data, pid, shift, definition=self.definitions[sid])
            reasons = placement_exclusions(evidence, retained=(shift['id'], pid) in self.duty_capacity.kept)
            self.candidates[key] = frozenset(r['code'] for r in reasons)
        return self.candidates[key]

    def prefill(self, policy, a, b, pid=None, shifts=()):
        zone = zone_info(self.data['organisation']['timezone'])
        pkey = id(policy) if policy is not None else None
        cached = self._series_defaults_cache.get(pkey)
        if cached is None or cached[0] is not policy:
            base = self.series_defaults(policy)
            locations = base.pop('location_ids')
            base['location_id'] = next(iter(locations)) if len(locations) == 1 else None
            cached = self._series_defaults_cache[pkey] = (policy, base)
        base = cached[1]
        return {**base, 'assignment_type_ids': list(base['assignment_type_ids']),
                'service_ids': list(base['service_ids']), 'scope': dict(base['scope']),
                'starts_on': a.astimezone(zone).date().isoformat(),
                'ends_on': ((b - timedelta(microseconds=1)).astimezone(zone).date() + timedelta(days=1)).isoformat(),
                'person_id': pid, 'shift_ids': [s['id'] for s in shifts]}

    @staticmethod
    def series_defaults(policy):
        from .conditions import absolute_values, reported_rule_id
        scope = _without_internal_keys(session_prefill_scope(policy['definition']['scope'])) if policy else {}
        rule = policy['definition']['rule'] if policy else {}
        result = {'assignment_type_ids': list(rule.get('assignment_type_ids') or
                    ([scope['assignment_type_id']] if scope.get('assignment_type_id') else [])),
                'service_ids': list(scope.get('service_ids') or ([scope['service_id']] if scope.get('service_id') else [])),
                'location_ids': {scope['location_id']} if scope.get('location_id') else set(), 'weekdays': scope.get('weekdays'),
                'start_time': scope.get('start_time'), 'end_time': scope.get('end_time'),
                'rule_id': reported_rule_id(policy) if policy else None,
                'scope': scope}
        def required(group):
            if group.get('match', 'all') == 'any' and len(group.get('conditions', [])) > 1:
                return
            for line in group.get('conditions', []):
                if 'conditions' in line:
                    yield from required(line)
                elif line.get('op', 'any') in {'any', 'is', 'all'}:
                    yield line['field'], absolute_values(line)
        for field, values in required(scope.get('conditions') or {}):
            if values and field in {'assignment_type_ids', 'service_ids'} and not result[field]:
                result[field] = sorted(values)
            if values and field == 'location_ids' and (not result['location_ids']
                    or len(values) == 1 and len(result['location_ids']) > 1):
                result['location_ids'] = set(values)
        if policy and policy.get('count_bucket'):
            from .conditions import bucket_atoms
            for field in ('assignment_type_ids', 'service_ids', 'location_ids'):
                values = bucket_atoms(policy['count_bucket'], field)
                if values and field == 'location_ids':
                    if len(values) == 1 or not result['location_ids']:
                        result['location_ids'] = set(values)
                elif values and field in result:
                    result[field] = list(values)
        return result

    @cached_property
    def existing_occurrences(self):
        # Cancelled and edited sessions still own their logical date. Unknown
        # lineage prevents expansion of that series, as it does in the writer.
        workspace = self.data['workspace']['id']
        return {(s['series_id'], s.get('occurrence_on')) for s in self.data['shifts']
                if s.get('series_id') and s.get('workspace_id') == workspace}

    @cached_property
    def bookings(self):
        from .overlap import MAX_DUTY_DURATION
        workspace, zone = self.data['workspace'], self.data['organisation']['timezone']
        # The last night of the draft may run on by the longest duty.
        return template_bookings(self.data, until=local_midnight(date.fromisoformat(str(workspace['ends_on'])), zone) + MAX_DUTY_DURATION)

    def pattern(self, series, first, last, extension):
        data, workspace = self.data, self.data['workspace']
        type_id = series['assignment_type_id']
        typ = data['types'].get(type_id)
        if not typ:
            return
        definition = stored_series_definition(series['definition'])
        # Hints use only resolved dates. A real expansion must still report every unresolved choice.
        issues = []
        rows = expand_dated(definition, date.fromisoformat(first), date.fromisoformat(last), issues,
                            invalid_choice_dates=set())
        if not rows:
            return
        if extension:
            from .time import configured_duration_matches, within_duty_duration_limit
            from .validation import ancestor_ids, attribute_finding, maximum_duration_minutes, service_shape_finding
            update = data.get('_series_write_types', {}).get(type_id, {})
            if update is None or typ['department_id'] != workspace['department_id']:
                return
            # Only a proposed occurrence takes the definition and revision write_shift would capture.
            # Saved duties and the separate nominal series selector retain their own type snapshots.
            if update:
                typ = {**typ, **update}
            writer = typ['definition']
            if ((series['id'], None) in self.existing_occurrences
                    or writer.get('session_unit_basis', 'fixed') != 'fixed'
                    or attribute_finding(writer, definition.attributes)
                    or service_shape_finding(writer, definition.service_ids)
                    or len(set(definition.service_ids)) != len(definition.service_ids)
                    or any(sid not in data['services'] for sid in definition.service_ids)
                    or any(lid not in data['locations'] for lid in ancestor_ids(data, series['location_id']))):
                return
            try:
                # As in series_occurrences, captured resources, dates and clock changes filter first.
                rows = usable_occurrences(data, series['location_id'], type_id, definition, rows, issues, [])
            except (DateSetRangeError, SeriesResourceUnknown):
                # An unresolved calendar or missing pool cannot establish a personal opportunity.
                return
            zone = data['organisation']['timezone']
            lo, hi = (local_midnight(date.fromisoformat(workspace[k]), zone) for k in ('starts_on', 'ends_on'))
            bookings = {pid: list(self.bookings.get(pid, ())) for pid in definition.default_person_ids}
        for row in rows:
            data.get('_check_budget', lambda: None)()
            day = row['occurrence_on'].isoformat()
            sid = f"{series['id']}:{day}"
            participants = []
            if extension:
                if (series['id'], day) in self.existing_occurrences or not lo <= row['start'] < hi:
                    continue
                if not (configured_duration_matches(writer, row['start'], row['end'], zone)
                        and within_duty_duration_limit(row['start'], row['end'], maximum_duration_minutes(writer), zone)):
                    continue
                usual, _ = occurrence_participants(definition, row, data, bookings)
                for p in usual:
                    bookings[p.person_id].append((sid, p.start, p.end))
                    participants.append(p.model_dump(mode='json'))
            yield {'id': sid, 'workspace_id': workspace['id'], 'assignment_type_id': type_id,
                   'service_ids': definition.service_ids, 'location_id': series['location_id'],
                   'series_id': series['id'], 'series_snapshot': series, 'occurrence_on': day,
                   'type_snapshot': typ, 'type_revision': typ['revision'], 'participants': participants,
                   'start': row['start'].isoformat(), 'end': row['end'].isoformat(), 'locked': False,
                   'attributes': definition.attributes}

    def ended_series(self, policy, pid, a, b, prefill, matches):
        """Ended recurring sessions that would count for one person's minimum in one window."""
        self.selectors[id(policy)] = policy  # kept, so another rule cannot get this address and its answer
        return self.matching_series(prefill, matches, (id(policy), pid, a, b), extension=True)

    def matching_series(self, prefill, matches, selector_key, *, extension=False):
        # Identical form defaults can represent different credit selectors, including overtime.
        key = selector_key, prefill['starts_on'], prefill['ends_on'], extension
        if key not in self.series:
            found = []
            workspace = self.data['workspace']
            type_ids = prefill['assignment_type_ids']
            for series in self.data.get('recurring_series', []):
                self.data.get('_check_budget', lambda: None)()
                if (series['department_id'] != workspace['department_id']
                        or type_ids and series['assignment_type_id'] not in type_ids):
                    continue
                first, last = prefill['starts_on'], prefill['ends_on']
                if extension:
                    if not series['active'] or not series.get('ends_on') or workspace.get('base_publication_id'):
                        continue
                    first = max(first, series['ends_on'])
                if first >= last:
                    continue
                pattern_key = series['id'], first, last, extension
                if pattern_key not in self.patterns:
                    self.patterns[pattern_key] = list(self.pattern(series, first, last, extension))
                if not any(matches(shift) for shift in self.patterns[pattern_key]):
                    continue
                found.append({**{k: series.get(k) for k in ('id', 'revision', 'name', 'active', 'starts_on', 'ends_on')},
                    'action': 'reactivate' if not series['active'] else 'extend'
                    if series['starts_on'] > prefill['starts_on'] or series.get('ends_on') and series['ends_on'] < prefill['ends_on'] else 'expand'})
            self.series[key] = found
        return self.series[key]

    def explain(self, code, prefill, *, sessions, eligible, places, required, possible, days_available=None,
                unavailable=frozenset(), matching_series=None, actions=None):
        days = (date.fromisoformat(prefill['ends_on']) - date.fromisoformat(prefill['starts_on'])).days
        cause = {'code': code, 'sessions_found': len(sessions), 'eligible_people': len(eligible),
                 'places_available': places, 'days_in_window': days, 'days_available': days_available,
                 'required': required, 'possible': round(possible, 4), 'basis': 'known_records_not_solver_proof'}
        actions = actions or {'no_candidate_sessions': ['add_sessions'], 'no_eligible_people': ['open_eligibility'],
                   'empty_population': ['open_rotation'],
                   'capacity_short': ['raise_capacity', 'add_sessions'], 'person_unavailable': ['open_leave'],
                   'partial_window': ['add_sessions'], 'unfilled': ['run_auto_schedule'],  # Sessions, not rota dates.
                   'above_limit': ['review_assignments'],
                   'maximum_below_minimum': ['open_rule']}[code]
        if code == 'person_unavailable' and 'EXTERNAL_ROTATION' in unavailable:
            actions = (['open_leave'] if 'UNAVAILABLE' in unavailable else []) + ['open_rotation']
        hints = [_without_internal_keys({'action': action, 'prefill': prefill, 'matching_series':
                  matching_series() if action == 'add_sessions' and matching_series else []})
                 for action in actions]
        return {'cause': cause, 'fix_hints': hints}

    @cached_property
    def _val(self):
        from . import validation
        return validation

    def capacity(self, shift, a, b):
        """Configured upper headcount, never a minimum masquerading as a maximum."""
        v = self._val
        sid = shift['id']
        key = sid, a, b
        if key in self.capacities:
            return self.capacities[key]
        definition = self.definitions.get(sid)
        if definition is None:
            definition = self.definitions[sid] = v._effective_type_definition_view(self.data, shift)
        start = aware(shift['start'])
        maxima = [r['maximum'] for r in definition['requirements'] if r.get('maximum') is not None
                  and overlaps(a, b, start + timedelta(minutes=r['from_minute']),
                               start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else aware(shift['end']))]
        zone = self.data['organisation']['timezone']
        is_snap = type(self.data) is EvaluationSnapshot
        for policy in self.ceilings(shift):
            if v.within_dates(policy, a, b, zone):
                sel = v.policy_session_scope(self.data, policy)
                if is_snap:
                    ans = _session_answer(self.data, sel, shift, a, b)
                    ok = ans if ans is not None else v.scope_matches_throughout(self.data, sel, None, shift, a, b)
                else:
                    ok = v.scope_matches_throughout(self.data, sel, None, shift, a, b)
                if ok:
                    rule = policy['definition']['rule']
                    maxima.append(rule['maximum'] + rule.get('overflow_maximum', 0))
        self.capacities[key] = min(maxima) if maxima else None
        return self.capacities[key]

    def quota(self, policy, pid, a, b, amount, *, state=None, actual=None, proration=None, catalogue=None):
        from .generation_scope import population_allows
        from .quotas import quota_opportunity
        from .validation import person_rows
        data, rule = self.data, policy['definition']['rule']
        selector = {**policy, 'definition': {**policy['definition'], 'scope': session_prefill_scope(policy['definition']['scope'])}}

        def matches(shift):
            if inactive(shift) or data['types'][shift['assignment_type_id']]['department_id'] != policy['department_id']:
                return False
            result = quota_opportunity(data, selector, None, shift, a, b, subject=pid)
            metric = rule['metric']
            return result is not None and (result['duty'] if metric in {'duties', 'lead_turns', 'session_units'}
                else bool(result['weekends'] if metric == 'weekends' else result['intervals']))

        weekend_shape = [rule.get('weekend_start'), rule.get('weekend_days')] if rule['metric'] == 'weekends' else None
        selector_key = json.dumps([policy['department_id'], selector['definition']['scope'], weekend_shape,
            {k: rule[k] for k in ('comparison', 'metric', 'assignment_type_ids', 'participation', 'overtime', 'starts_on', 'ends_on')},
            a.isoformat(), b.isoformat(), policy.get('starts_on'), policy.get('ends_on')], sort_keys=True)
        if selector_key not in self.sessions:
            window = self.session_windows.overlapping(rule['assignment_type_ids'], a, b)
            self.sessions[selector_key] = {sid: self.shifts[sid] for sid in window if matches(self.shifts[sid])}
        shared = self.sessions[selector_key]
        sessions = list(shared.values())
        # A kept booking can earn regular credit where a new placement requires overtime.
        # Keep that form local to its holder and out of the recurring pattern selector.
        for shift in self.duty_capacity.booked_sessions(policy, pid, a, b):
            sid = shift['id']
            if (sid not in shared and (sid, pid) in self.duty_capacity.kept
                    and metric_credit(rule['metric'], self.duty_capacity.opportunity(policy, pid, shift, a, b))):
                sessions.append(shift)
        prefill = self.prefill(policy, a, b, pid, sessions)
        first, last = date.fromisoformat(prefill['starts_on']), date.fromisoformat(prefill['ends_on'])
        if rule['comparison'] != 'maximum':
            prefill['starts_on'] = max(prefill['starts_on'], data['workspace']['starts_on'], policy.get('starts_on') or prefill['starts_on'])
            prefill['ends_on'] = min(prefill['ends_on'], data['workspace']['ends_on'], policy.get('ends_on') or prefill['ends_on'])
        whole = (rule['metric'] in {'duties', 'lead_turns'} and rule['comparison'] == 'minimum'
                 and policy['definition']['severity'] == 'mandatory')
        key = json.dumps([pid, policy['definition']['scope'], weekend_shape, a.isoformat(), b.isoformat(),
            {k: rule[k] for k in ('metric', 'assignment_type_ids', 'participation', 'overtime')},
            rule['comparison'], whole, policy.get('starts_on'), policy.get('ends_on')], sort_keys=True)
        if key not in self.quota_facts:
            eligible, unavailable, intervals, possible, absence_only = set(), set(), [], 0, False
            places, blocked_capacity = 0, False
            opportunities = set(self.duty_capacity.recorded(policy, pid, a, b)) if whole else set()
            weekends, credits = set(), {}
            for shift in sessions:
                data.get('_check_budget', lambda: None)()
                credit = self.duty_capacity.opportunity(policy, pid, shift, a, b)
                if credit is None or rule['metric'] == 'weekends' and not credit['weekends']:
                    continue
                exclusions = self.exclusions(pid, shift)
                if rule['metric'] == 'lead_turns' and not self.duty_capacity.can_lead(pid, shift):
                    exclusions |= {'LEAD_NOT_QUALIFIED'}
                unavailable.update(exclusions & {'UNAVAILABLE', 'EXTERNAL_ROTATION'})
                absence_only |= bool(exclusions) and exclusions <= {'UNAVAILABLE', 'EXTERNAL_ROTATION'}
                if exclusions:
                    continue
                eligible.add(pid)
                capacity = self.capacity(shift, aware(shift['start']), aware(shift['end']))
                # Existing occupants may be moved by auto-schedule; count the installed capacity, not vacancy.
                if capacity == 0:
                    blocked_capacity = True
                    continue
                places += 1  # One person can earn at most one duty on one session, irrespective of its seats.
                metric = rule['metric']
                if (whole and credit['duty'] and shift['id'] in self.duty_capacity.editable
                        and population_allows(data, shift, pid)):
                    opportunities.add(shift['id'])
                possible += (int(credit['duty']) if metric in {'duties', 'lead_turns'} else credit['session_units']
                             if metric == 'session_units' else credit['credits'] if metric.endswith('credit') else 0)
                intervals.extend(credit['intervals'])
                weekends.update(credit['weekends'])
                credits[shift['id']] = metric_credit(metric, credit)
            if rule['metric'] in {'scheduled_hours', 'reserved_hours'}:
                possible = union_hours(intervals)
            elif rule['metric'] == 'weekends':
                possible = len(weekends)
            zone = data['organisation']['timezone']
            workspace = data['workspace']
            days = 0
            for offset in range((last - first).days):
                day = first + timedelta(days=offset)
                lo, hi = local_midnight(day, zone), local_midnight(day + timedelta(days=1), zone)
                if (workspace['starts_on'] <= day.isoformat() < workspace['ends_on']
                        and any(m['department_id'] == policy['department_id'] and m['starts_on'] <= day.isoformat()
                                and (not m.get('ends_on') or day.isoformat() < m['ends_on']) for m in person_rows(data, 'memberships', pid))
                        and not any(not r.get('department_available', True) and r['starts_on'] <= day.isoformat()
                                    and (not r.get('ends_on') or day.isoformat() < r['ends_on']) for r in person_rows(data, 'rotations', pid))):
                    from .conditions import scope_applies
                    if scope_applies(data, policy['definition']['scope'], pid, None, lo, hi):
                        days += 1
            if whole:
                possible, _ = self.duty_capacity.bound(pid, rule, opportunities)
                credits = dict.fromkeys(sorted(opportunities), 1)
            self.quota_facts[key] = (eligible, unavailable, possible, absence_only, places, blocked_capacity, days, credits)
        eligible, unavailable, possible, absence_only, places, blocked_capacity, days, credits = self.quota_facts[key]
        against = (self.opposing_maximum.find(policy, pid, a, b, amount, possible, credits, catalogue)
                   if state == 'below_minimum' else None)
        if against:
            possible = against[0]
        # Precedence: upper bounds first; then a maximum no session or person can help against; an empty rota whose lower bound proration actually reduced keeps the
        # partial-window cause reviewed; otherwise proration is metadata and the real blocker wins.
        scaled = bool(proration) and proration['amount'] < proration['configured_amount']
        code = ('above_limit' if state in {'above_maximum', 'above_target'} else
                'maximum_below_minimum' if against else
                'partial_window' if not sessions and scaled else
                'no_candidate_sessions' if not sessions else 'person_unavailable' if not eligible and absence_only
                else 'no_eligible_people' if not eligible
                else 'capacity_short' if possible + 1e-9 < amount else 'unfilled')
        actions = (['raise_capacity', 'add_sessions'] if blocked_capacity else ['add_sessions']) if code == 'capacity_short' else None
        result = self.explain(code, prefill, sessions=sessions, eligible=eligible, places=places,
                              required=amount, possible=possible, days_available=days, unavailable=unavailable,
                              matching_series=lambda: self.matching_series(prefill, matches, selector_key), actions=actions)
        result['cause']['days_in_window'] = (last-first).days
        result['cause'].update(self.leave_classification(pid))
        if against:
            from .conditions import reported_rule_id
            maximum, line = against[1], policy.get('template_line') or {}
            result['cause']['maximum'] = maximum
            # The way to each side: only a change to one of the two lines helps.
            sides = [(reported_rule_id(policy), line.get('line'), line.get('id'))]
            if maximum['rule_id'] is not None:
                sides.append((maximum['rule_id'], maximum['line'], maximum['line_id']))
            [hint] = result['fix_hints']
            result['fix_hints'] = [{**hint, 'prefill': {**_without_internal_keys(prefill), 'rule_id': rid, 'line': number, 'line_id': line_id}}
                                   for rid, number, line_id in dict.fromkeys(sides)]
        if actual is not None:
            result['cause']['actual'] = actual
        if proration:
            result['cause']['proration'] = proration
        return result

    def coverage(self, code, sid, a, b, detail, policy=None):
        v = self._val
        _effective_type_definition_view = v._effective_type_definition_view
        _prepared_draft_type = v._prepared_draft_type
        applicable_restriction_intervals = v.applicable_restriction_intervals
        capabilities_for = v.capabilities_for
        every_day_all_day = v.every_day_all_day
        exception_for = v.exception_for
        is_trainee = v.is_trainee
        named_people = v.named_people
        policy_session_scope = v.policy_session_scope
        restricted_intervals = v.restricted_intervals
        scope_intervals = v.scope_intervals
        scope_people = v.scope_people
        staffing_credit = v.staffing_credit
        staffing_peers = v.staffing_peers
        matching_size = v.matching_size
        qualified_supervisor = v.qualified_supervisor
        trainee_cap = v.trainee_cap
        within_dates = v.within_dates
        data, shift = self.data, self.shifts[sid]
        peers = staffing_peers(data, policy, a, b) if policy and policy['definition']['rule'].get('aggregation') == 'service_group' else [shift]
        if code == 'LEAD_GAP' and detail.get('affected_shift_ids'):
            peers = [self.shifts[peer_id] for peer_id in detail['affected_shift_ids'] if peer_id in self.shifts] or [shift]
        eligible, population, qualified_population, places = set(), set(), set(), 0
        lead_pool_sets = None
        unbounded = False
        definition = self.definitions.get(sid)
        if definition is None:
            definition = self.definitions[sid] = _effective_type_definition_view(data, shift)
        for peer in peers:
            if peer is shift:
                peer_definition = definition
            else:
                psid = peer['id']
                peer_definition = self.definitions.get(psid)
                if peer_definition is None:
                    peer_definition = self.definitions[psid] = _effective_type_definition_view(data, peer)
            # The coverage evaluator checks each authority/absence segment, not whole-duty eligibility.
            # Shifts sharing type, services, location, window, programme requirements and usual assignees
            # share the same hypothetical pool; keep coverage_roles keyed by canonical (shift_id, a, b).
            prepared = _prepared_draft_type(data, peer)
            role_key = peer['id'], a, b
            key = (peer['assignment_type_id'], peer.get('type_revision'), tuple(peer['service_ids']),
                   peer.get('location_id'), peer.get('workspace_id'), peer.get('start'), peer.get('end'),
                   bool(peer.get('programme_required')), tuple(peer.get('required_programme_ids') or ()),
                   peer.get('series_id'), usual_assignee_ids(peer),
                   peer['id'] if prepared is not None else None, a, b)
            if key not in self.coverage_pools:
                present = self.present_people(a, b)
                if not present:
                    self.coverage_pools[key] = {}
                else:
                    roles = PotentialRoles(data, peer, a, b)
                    self._coverage_roles_by_pool[key] = roles
                    self.coverage_roles[role_key] = roles
                    able = self.qualified_people(peer, peer_definition, a, b)
                    pool = {pid: 1 for pid in present if pid in able}
                    # A restriction reads the person, the duty's setup and the time, never who else is on it.
                    zone = data['organisation']['timezone']
                    is_snap = type(data) is EvaluationSnapshot
                    active_restrictions = [
                        r_policy for r_policy in self.restrictions(peer)
                        if r_policy['definition']['severity'] == 'mandatory'
                        and within_dates(r_policy, a, b, zone)
                        and (r_policy['definition']['rule'].get('leave_buffer_days')
                             or restricted_intervals(data, r_policy, a, b))
                        and (every_day_all_day(r_sel := policy_session_scope(data, r_policy))
                             or (_session_answer(data, r_sel, peer, a, b) is not False if is_snap
                                 else scope_intervals(data, r_sel, None, a, b)))
                    ] if pool else []
                    if not active_restrictions:
                        self.coverage_pools[key] = pool
                    else:
                        blocked_pids = set()
                        _clock_all_day = v._clock_all_day
                        _CLOCK_KEYS = v._CLOCK_KEYS
                        _snapshot_scope_answer = v._snapshot_scope_answer
                        for r_policy in active_restrictions:
                            r_scope = r_policy['definition']['scope']
                            r_named = named_people(r_scope)
                            targets = (pool.keys() & r_named) if r_named is not None else pool.keys()
                            if not targets:
                                continue
                            r_any_scope = None
                            if is_snap and not r_policy['definition']['rule'].get('leave_buffer_days'):
                                if _clock_all_day(r_scope):
                                    r_any_scope = r_scope
                                else:
                                    pmeta = data.policy_meta.get(('rclock', id(r_scope)))
                                    if pmeta is None or pmeta[0] is not r_scope:
                                        r_clock = {k: r_scope[k] for k in _CLOCK_KEYS if k in r_scope}
                                        wds = r_clock.get('weekdays', v._ALL_WEEKDAYS)
                                        if wds is not None:
                                            ckey = (tuple(wds), r_clock.get('start_time', '00:00'), r_clock.get('end_time', '24:00'))
                                            clock_dict = data.clock_matches.setdefault(ckey, {})
                                        else:
                                            clock_dict = None
                                        any_s = {k: val for k, val in r_scope.items() if k not in _CLOCK_KEYS}
                                        pmeta = (r_scope, r_clock, clock_dict, any_s)
                                        if len(data.policy_meta) < v._EVAL_CACHE_LIMIT:
                                            data.policy_meta[('rclock', id(r_scope))] = pmeta
                                    _, r_clock, clock_dict, r_any_scope = pmeta
                                    if clock_dict is not None:
                                        c_ans = clock_dict.get((a, b))
                                        if c_ans is None:
                                            c_ans = bool(scope_intervals(data, r_clock, None, a, b))
                                            if len(clock_dict) < v._SCOPE_CACHE_LIMIT:
                                                clock_dict[(a, b)] = c_ans
                                        if not c_ans:
                                            continue
                            for pid in targets:
                                if pid in blocked_pids:
                                    continue
                                if (r_any_scope is not None
                                        and _snapshot_scope_answer(data, r_any_scope, pid, peer, a, b) is False):
                                    continue
                                if any(not exception_for(data, r_policy, pid, x, y)
                                       for x, y in applicable_restriction_intervals(data, r_policy, pid, peer, a, b)):
                                    blocked_pids.add(pid)
                        self.coverage_pools[key] = ({pid: 1 for pid in pool if pid not in blocked_pids}
                                                    if blocked_pids else pool)
            elif key in self._coverage_roles_by_pool and role_key not in self.coverage_roles:
                self.coverage_roles[role_key] = self._coverage_roles_by_pool[key]
            candidates = self.coverage_pools[key]
            if detail.get('capability_id'):
                candidates = {pid: 1 for pid in candidates if detail['capability_id'] in capabilities_for(data, pid, peer, a, b)}
            if policy and code != 'LEAD_GAP':
                if detail.get('supervisor_shortfalls'):
                    supervision = peer_definition.get('supervision')
                    candidates = {pid: 1 for pid in candidates if is_trainee(
                        data, supervision,
                        {'person_id': pid, 'participation': self.coverage_roles[role_key][pid]},
                        a, b, peer)} if supervision else {}
                p_rule = policy['definition']['rule']
                pf_entry = self._policy_pf.get(id(policy))
                if pf_entry is None or pf_entry[0] is not policy:
                    pf_ok = (v.person_free(policy['definition']['scope'])
                             and p_rule.get('companion_count') != 'supervisor'
                             and not p_rule.get('when_person_ids') and not p_rule.get('when_conditions')
                             and not p_rule.get('selection_order')
                             and not (p_rule.get('credit_conditions') and p_rule.get('credit_minimum_others', 0)))
                    pf_entry = self._policy_pf[id(policy)] = (policy, pf_ok)
                if pf_entry[1] and candidates:
                    if type(data) is EvaluationSnapshot:
                        ans = _session_answer(data, policy_session_scope(data, policy), peer, a, b)
                        if ans is True:
                            pass
                        elif ans is False:
                            candidates = {}
                        else:
                            candidates = staffing_credit(data, policy, peer, a, b, candidates)
                    else:
                        candidates = staffing_credit(data, policy, peer, a, b, candidates)
                else:
                    candidates = staffing_credit(data, policy, peer, a, b, candidates)
            if code == 'LEAD_GAP':
                candidates = leadership.coverage_qualified_people(data, candidates, peer, a, b)
                ordered = [requirement for requirement in leadership.requirements(data, peer, a, b)
                           if requirement.get('selection_order')]
                if ordered:
                    tier_people = leadership.ordered_candidate_pool(
                        data, peer, ordered, candidates, a, b)
                    candidates = {pid: 1 for pid in candidates if pid in tier_people}
                    if key not in self.qualified_pools:
                        self.qualified_pools[key] = self.qualified_people(peer, peer_definition, a, b)
                    if policy is not None:
                        breakdown_scope = policy['definition']['scope']
                        category_scopes = None
                    else:
                        breakdown_scope = {}
                        category_scopes = [
                            requirement['policy']['definition']['scope']
                            for requirement in ordered
                            if requirement.get('policy')
                        ] or None
                    peer_funnel = leadership.staffing_pool_funnel(
                        data, data.get('people', {}).keys(), breakdown_scope, a, b,
                        available=candidates, tier_people=tier_people,
                        shift=peer, qualified_people=self.qualified_pools[key],
                        category_scopes=category_scopes)
                    if lead_pool_sets is None:
                        lead_pool_sets = {stage: set(pids) for stage, pids in peer_funnel.items()}
                    else:
                        for stage, pids in peer_funnel.items():
                            lead_pool_sets[stage].update(pids)
            if code == 'SUPERVISION_GAP':
                candidates = {pid: 1 for pid in candidates if qualified_supervisor(data, peer,
                    {'person_id': pid, 'participation': self.coverage_roles[role_key][pid]}, a, b)}
            eligible.update(candidates)
            if not candidates:
                # Separate dated population, clinical authority and absence. These are necessary bounds only.
                population_choices = {pid: 1 for pid in data['people']}
                if policy:
                    # Conditional credit is not population membership: a missing companion does not
                    # mean that a programme has no people enrolled during this session.
                    rule = policy['definition']['rule']
                    triggers = cover_trigger_ids(data, rule, peer, population_choices) if not detail.get('supervisor_shortfalls') else set()
                    population_choices = scope_people(
                        data, policy['definition']['scope'], (pid for pid in data['people'] if pid not in triggers), peer, a, b)
                population.update(population_choices)
                if key not in self.qualified_pools:
                    self.qualified_pools[key] = self.qualified_people(peer, peer_definition, a, b)
                qualified_population.update(set(population_choices) & self.qualified_pools[key])
            capacity = self.capacity(peer, a, b)
            unbounded |= capacity is None
            places += capacity or 0
        required = detail.get('required', detail.get('target', 1))
        if code == 'SUPERVISION_GAP':
            required = math.ceil(detail['trainees'] / trainee_cap(definition['supervision']['trainees_per_supervisor'],
                                                                 detail['trainees']))
        possible = len(eligible)
        if code == 'DISTINCT_PERSON_GAP':
            start = aware(shift['start'])
            requirements = [r for r in definition['requirements'] if start + timedelta(minutes=r['from_minute']) <= a
                and b <= (start + timedelta(minutes=r['to_minute']) if r.get('to_minute') is not None else aware(shift['end']))]
            seats = [c['capability_id'] for r in requirements for c in r['capabilities'] for _ in range(c['minimum'])]
            possible = matching_size(seats, {pid: capabilities_for(data, pid, shift, a, b) for pid in eligible})
        prefill = self.prefill(policy, a, b, shifts=peers)
        if not policy:
            prefill.update(assignment_type_ids=[shift['assignment_type_id']], service_ids=shift['service_ids'], location_id=shift['location_id'])
        absent = qualified_population and all(self.coverage_availability.get((pid, a, b)) for pid in qualified_population)
        cause = (('empty_population' if not population else 'person_unavailable' if absent else 'no_eligible_people')
                 if not eligible else 'capacity_short' if possible < required or not unbounded and places < required else 'unfilled')
        actions = ['open_eligibility'] if cause == 'capacity_short' and possible < required else None
        unavailable = {dict(row).get('code') for pid in qualified_population if absent
                       for row in self.coverage_availability.get((pid, a, b), ())}
        result = self.explain(cause, prefill, sessions=peers, eligible=eligible,
                              places=None if unbounded else places, required=required, possible=possible,
                              unavailable=unavailable, actions=actions)
        if not eligible:
            result['cause'].update(population_people=len(population), qualified_people=len(qualified_population))
        result['cause'].update(actual=detail.get('available', detail.get('qualified_supervisors', 0)),
                               eligible_people_basis='potential_cover_known_records')
        if lead_pool_sets is not None:
            result['cause']['eligible_people_breakdown'] = {
                stage: len(pids) for stage, pids in lead_pool_sets.items()
            }
        return result

    def allocation_order(self, detail, place, filled):
        """Explain an ALLOCATION_ORDER breach by its open earlier place, so every later place used before it shares one card."""
        prefill = _without_internal_keys(self.prefill(place.policy, place.start, place.end,
                                                      shifts=[self.shifts[place.shift_id]]))
        return {
            'cause': {
                'code': 'allocation_order_skipped',
                'sessions_found': 1,
                'eligible_people': len(place.eligible),
                'places_available': place.required - filled,
                'days_in_window': (date.fromisoformat(prefill['ends_on']) - date.fromisoformat(prefill['starts_on'])).days,
                'required': place.required,
                'actual': filled,
                'earlier_shift_id': place.shift_id,
                'later_shift_id': detail['later_shift_id'],
                'earlier_priority_tier': detail['earlier_priority_tier'],
                'priority_tier': detail['priority_tier'],
                'order_scope': detail['order_scope'],
                'basis': 'known_records_not_solver_proof',
            },
            'fix_hints': [{'action': 'review_assignments', 'prefill': prefill, 'matching_series': []}],
        }

"""Explain existing lower-bound findings using canonical scope, credit and eligibility facts.

Opportunities are upper bounds: these hints never certify a feasible schedule or relax a rule.
All caches belong to one evaluation, including its current assignments and definitions.
"""
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import date, timedelta
from functools import cache, cached_property
import json
import math
from zoneinfo import ZoneInfo
from pydantic import ValidationError

from .conditions import EvaluationSnapshot, _session_answer, cover_trigger_ids, snapshot_with_token
from .time import aware, duration_hours, local_midnight, overlaps, union_hours, week_start_of, zone_info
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


def _apply_open_place_limits(row, shifts, evaluate_place):
    """Attach or clear `limit_blocks` on one finding and any nested derived findings without closure cycles."""
    changed = False
    out = row
    cause = row.get('cause')
    if (row.get('code') in COVERAGE_CODES and isinstance(cause, dict)
            and cause.get('code') == 'unfilled' and cause.get('eligible_people', 0) > 0
            and row.get('shift_id') in shifts):
        blocks = evaluate_place(row)
        if blocks is not None:
            if cause.get('limit_blocks') != blocks:
                out = {**out, 'cause': {**cause, 'limit_blocks': blocks}}
                changed = True
        elif 'limit_blocks' in cause:
            out = {**out, 'cause': {k: v for k, v in cause.items() if k != 'limit_blocks'}}
            changed = True
    detail = out.get('detail')
    if isinstance(detail, dict) and detail.get('derived_findings'):
        updated_derived = []
        derived_changed = False
        for child in detail['derived_findings']:
            child_row = child if {'shift_id', 'person_id', 'rule_id'} <= child.keys() else {**row, **child}
            updated_child_full = _apply_open_place_limits(child_row, shifts, evaluate_place)
            if updated_child_full is not child_row:
                updated_derived.append({**child, 'cause': updated_child_full['cause']})
                derived_changed = True
            else:
                updated_derived.append(child)
        if derived_changed:
            out = {**out, 'detail': {**detail, 'derived_findings': updated_derived}}
            changed = True
    return out if changed else row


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
        self._unfilled_coverage = {}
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
        if cause == 'unfilled' and eligible:
            self._unfilled_coverage[id(result['cause'])] = (tuple(peers), frozenset(eligible))
        if lead_pool_sets is not None:
            result['cause']['eligible_people_breakdown'] = {
                stage: len(pids) for stage, pids in lead_pool_sets.items()
            }
        return result

    def annotate_open_place_limits(self, findings, *, raw_policies, active_policies, quota_report,
                                   data_focus_set, has_amendment_scope=False,
                                   counted_policies=None, ordered_groups=None):
        """For open places marked `unfilled`, record mandatory limits when they stop every eligible person.

        Reads limits for open places only, short-circuits on the first free eligible person,
        reuses the canonical validator and candidate-finding comparison, never mutates caller
        snapshots or retained findings, and never exposes personal-record or cross-department content.
        """
        stack = list(findings)
        has_unfilled = False
        while stack:
            row = stack.pop()
            cause = row.get('cause')
            if (row.get('code') in COVERAGE_CODES and isinstance(cause, dict)
                    and cause.get('code') == 'unfilled' and cause.get('eligible_people', 0) > 0
                    and row.get('shift_id') in self.shifts):
                has_unfilled = True
                break
            derived = (row.get('detail') or {}).get('derived_findings')
            if derived:
                stack.extend(derived)
        if not has_unfilled:
            return findings

        from .candidate_evidence import (
            candidate_evidence,
            new_candidate_findings,
            unresolved_quota_finding,
            with_unresolved_quotas,
        )
        from .conditions import counting_views, has_session_lines, reported_rule_id
        from .date_sets import prepare_date_sets
        from .duty_runs import rest_tail_days
        from .handover import handover_groups
        from .quotas import applicable_policies
        from packages.contracts.schemas import WEEKEND_DAYS_DEFAULT, WEEKEND_START_DEFAULT
        from .validation import (
            SetupPolicies,
            _effective_type_definition_view,
            _workload_windows,
            chosen_role,
            coverage_boundary_inputs,
            evaluate,
            finding_observations,
            index_person_rows,
            is_open_extra_cover,
            joining_overtime,
            person_rows,
            policy_group_tiers,
            qualified_supervisor,
            requirement_window,
            rest_required_hours,
            rotation_excluded_service_ids,
            rotation_leave_findings,
            rotation_service_ids,
            shortest_rest_hours,
            supervision_commitments,
            within_dates,
        )

        check = self.data.get('_check_budget', lambda: None)
        check()
        data = self.data
        org = data.get('organisation') or {}
        zone_name = org.get('timezone') or 'UTC'
        zone = zone_info(zone_name)
        week_start = week_start_of(data)
        workspace_dept_id = (data.get('workspace') or {}).get('department_id')

        policy_by_id = {}
        active_by_full_key = {}
        active_by_line_key = {}
        active_by_id = {}
        raw_fact_ids = {
            row['id'] for row in (data.get('scheduling_facts') or ())
            if isinstance(row, dict) and row.get('id')
        }
        fact_policy_ids = set(raw_fact_ids)
        fact_policy_person_pairs = set()
        for pol in (*raw_policies, *active_policies):
            rid = reported_rule_id(pol)
            is_fact = bool(pol.get('_fact_source') or pol.get('_overtime_cap_fact_id'))
            if is_fact:
                fact_pid = pol.get('_fact_person_id')
                if fact_pid:
                    if pol.get('id'):
                        fact_policy_person_pairs.add((pol['id'], fact_pid))
                    if rid:
                        fact_policy_person_pairs.add((rid, fact_pid))
                else:
                    if pol.get('id'):
                        fact_policy_ids.add(pol['id'])
                    if rid:
                        fact_policy_ids.add(rid)
                # Standalone fact IDs stay in fact_policy_ids; personal overrides sharing a department
                # policy id must not hide that department rule's name for other people.
                if pol.get('id') in raw_fact_ids and rid:
                    fact_policy_ids.add(rid)
                continue
            if pol.get('id') and pol['id'] not in policy_by_id:
                policy_by_id[pol['id']] = pol
            if rid and (rid not in policy_by_id
                        or (pol.get('revision') or 0) > (policy_by_id[rid].get('revision') or 0)):
                policy_by_id[rid] = pol
        for pol in active_policies:
            if (pol.get('definition') or {}).get('rule', {}).get('kind') == 'catalogue':
                continue
            rid = reported_rule_id(pol)
            line = pol.get('template_line') or {}
            line_no = line.get('line')
            slot = line.get('slot')
            bucket = json.dumps(pol['count_bucket'], sort_keys=True) if 'count_bucket' in pol else None
            older = bool(pol.get('_older_version'))
            live_zero = bool(pol.get('_live_zero'))
            active_by_full_key.setdefault((rid, line_no, slot, bucket, older, live_zero), pol)
            active_by_line_key.setdefault((rid, line_no, slot), pol)
            if pol.get('id'):
                active_by_id.setdefault(pol['id'], pol)
            if rid:
                active_by_id.setdefault(rid, pol)

        def _active_policy_for(obs):
            rid = obs.get('rule_id')
            if not rid:
                return None
            detail = obs.get('detail') or {}
            line_no = detail.get('line')
            slot = detail.get('slot')
            bucket = json.dumps(detail['count_bucket'], sort_keys=True) if 'count_bucket' in detail else None
            older = bool(detail.get('older_version'))
            live_zero = bool(detail.get('live_zero'))
            return (
                active_by_full_key.get((rid, line_no, slot, bucket, older, live_zero))
                or active_by_line_key.get((rid, line_no, slot))
                or active_by_id.get(rid)
            )

        # Prepare a lightweight local snapshot without mutating caller data or re-running series state
        # (evaluate() already resolved series state, active policies and person rows for this snapshot).
        partial = data.get('_partial')
        complete_partial = (
            isinstance(partial, dict)
            and partial.get('complete') is True
            and isinstance(partial.get('previous'), dict)
        )
        partial_assignment_only = bool(partial.get('assignment_only')) if complete_partial else False
        retained_cause_ids = set()
        if complete_partial:
            prev_stack = list(partial['previous'].get('findings') or ())
            while prev_stack:
                prev_row = prev_stack.pop()
                prev_cause = prev_row.get('cause')
                if isinstance(prev_cause, dict):
                    retained_cause_ids.add(id(prev_cause))
                prev_derived = (prev_row.get('detail') or {}).get('derived_findings')
                if prev_derived:
                    prev_stack.extend(prev_derived)
        changed_shifts = partial.get('shifts') or frozenset() if complete_partial else frozenset()
        changed_people = partial.get('people') or frozenset() if complete_partial else frozenset()

        is_snap = isinstance(data, EvaluationSnapshot)
        fast_dict = dict(data)
        for transient_key in ('_partial', '_published_session_checks', '_on_scoped_cover_gap',
                              '_overlap_witness', '_round_launch', '_skip_staffing_quota',
                              'skip_coverage', 'quota_subjects', 'quota_dates',
                              'person_rule_subjects', '_assignment_presence_cache',
                              '_mandatory_order_groups'):
            fast_dict.pop(transient_key, None)
        if '_overtime_originals' not in fast_dict:
            fast_dict['_overtime_originals'] = {p['id']: p for p in raw_policies if p.get('id')}
        fast_dict['policies'] = active_policies
        fast_dict['_active_policies'] = active_policies
        if '_counted_policies' not in fast_dict:
            fast_dict['_counted_policies'] = (
                counted_policies if counted_policies is not None
                else counting_views(fast_dict, active_policies)
            )
        if '_policy_group_tiers' not in fast_dict:
            fast_dict['_policy_group_tiers'] = policy_group_tiers(active_policies)
        fast_dict['_policy_applies_people'] = True
        for base_cache_key in ('_scope_interval_cache', '_line_index_cache', '_bucket_keys_cache',
                               '_person_dates_cache', '_cover_trigger_cache', '_restriction_index_cache',
                               '_workload_matches_cache', '_workload_normalization_cache',
                               '_distribution_cache', '_allocation_match_cache', '_policy_applies_cache'):
            if base_cache_key not in fast_dict:
                fast_dict[base_cache_key] = {}
        if '_resolver_clock_cache' in fast_dict:
            fast_dict.pop('_scope_interval_cache', None)
        for cache_key in ('_restriction_interval_cache', '_scope_matches_cache', '_workload_matches_cache',
                          '_coverage_availability_cache', '_candidate_absence_cache',
                          '_qualification_failures_cache', '_participation_cache',
                          '_categories_cache', '_capabilities_cache', '_series_candidate_cache'):
            if is_snap and isinstance(data.get(cache_key), dict):
                fast_dict[cache_key] = data[cache_key]
            else:
                fast_dict[cache_key] = {}
        fast_dict['_staffing_selection_cache'] = {}
        if '_person_rows' not in fast_dict or fast_dict['_person_rows'] is None:
            fast_dict['_person_rows'] = index_person_rows(fast_dict)

        def _wrap_fast(payload):
            if not is_snap:
                return payload
            same_policies = payload.get('policies') is data.get('policies')
            wrapped = snapshot_with_token(
                type(data), payload, data.fact_token if same_policies else None,
            )
            if same_policies and isinstance(wrapped, EvaluationSnapshot):
                data.share_answers(wrapped)
            return wrapped

        fast = _wrap_fast(fast_dict)

        live = [row for row in (fast_dict.get('shifts') or ()) if not inactive(row)]
        live_order = {row['id']: i for i, row in enumerate(live)}
        live_times = {row['id']: (aware(row['start']), aware(row['end'])) for row in live}
        duties = defaultdict(list)
        for row in live:
            for part in row['participants']:
                duties[part['person_id']].append((row, part, aware(part['start']), aware(part['end'])))
        for mine in duties.values():
            mine.sort(key=lambda item: (item[2], live_order[item[0]['id']]))
        # External commitments in `availability` are counted as non-rota work by `validation.evaluate()`
        # (workload limits, rest/travel gaps, forbidden transitions, and duty runs). Never fast-free a
        # candidate who has any external commitment — fall through to canonical `evaluate()`.
        external_commitment_people = frozenset(
            row['person_id']
            for row in (fast_dict.get('availability') or ())
            if row.get('kind') == 'external_commitment'
        )

        baseline_observations = [
            row for row in finding_observations({'findings': findings})
            if row.get('severity') in {'error', 'warning'}
        ]
        baseline_by_person = defaultdict(list)
        baseline_by_shift = defaultdict(list)
        baseline_global = []
        for row in baseline_observations:
            pid = row.get('person_id')
            sid = row.get('shift_id')
            if pid is not None:
                baseline_by_person[pid].append(row)
            if sid is not None:
                baseline_by_shift[sid].append(row)
            for affected_sid in (row.get('detail') or {}).get('affected_shift_ids') or ():
                if affected_sid != sid:
                    baseline_by_shift[affected_sid].append(row)
            if pid is None and sid is None:
                baseline_global.append(row)

        has_complex_blocking = False
        has_mandatory_balance_goals = False
        has_allocation_order = False
        has_concurrent_lead = False
        has_concurrent_lead_with_order = False
        has_mandatory_spread_evenly = False
        has_mandatory_weekly_spread = False
        has_mandatory_sup_continuity = False
        max_rest_travel_hours = 0.0
        has_forbidden_transition = False
        max_hours_bounds = {}
        max_duties_bounds = {}
        min_max_consec_days = None
        min_max_consec_weekends = None
        weekend_policy_weekdays = set()
        min_max_consec_duty_days = None
        has_rest_after_duty_run = False
        max_run_window_days = 0
        has_day_pairing_limit = False
        max_day_pairing_weeks = 0
        mandatory_quota_max = []
        mandatory_max_participants = []
        service_max_participants = []
        service_group_cover_policies = []
        complex_session_policies = []
        trigger_cover_policies = []
        trigger_person_ids = set()
        mandatory_lead_policies = []
        mandatory_handover_policies = []
        order_groups_by_shift = defaultdict(list)
        later_order_shifts = set()
        if ordered_groups is not None:
            for tiers in ordered_groups:
                seen_in_group = set()
                for tier_index, rows in enumerate(tiers):
                    for row in rows:
                        if row.shift_id not in seen_in_group:
                            seen_in_group.add(row.shift_id)
                            order_groups_by_shift[row.shift_id].append(tiers)
                        if tier_index > 0:
                            later_order_shifts.add(row.shift_id)
        for pol in active_policies:
            if pol['definition'].get('severity', 'mandatory') != 'mandatory' or pol.get('_older_version'):
                continue
            rule = pol['definition']['rule']
            kind = rule['kind']
            if kind == 'balance_goal':
                has_mandatory_balance_goals = True
                has_complex_blocking = True
            elif kind in {'absence_closure', 'restriction', 'staffing_combinations'}:
                # Restrictions are checked by candidate_evidence(); staffing_combinations emits warnings only.
                continue
            elif kind == 'allocation_preference':
                if rule.get('session_priority') and not rule.get('strict_weekly_group'):
                    has_allocation_order = True
                    if ordered_groups is None:
                        has_complex_blocking = True
            elif kind == 'minimum_cover':
                if (rule.get('selection_order') or rule.get('when_conditions')
                        or rule.get('companion_count') == 'supervisor'):
                    complex_session_policies.append(pol)
                elif rule.get('when_person_ids'):
                    trigger_cover_policies.append(pol)
                    trigger_person_ids.update(rule['when_person_ids'])
                if rule.get('aggregation') == 'service_group':
                    service_group_cover_policies.append(pol)
            elif kind == 'maximum_participants':
                mandatory_max_participants.append(pol)
                if rule.get('aggregation', 'assignment') == 'service':
                    service_max_participants.append(pol)
            elif kind == 'team_lead_requirement':
                mandatory_lead_policies.append(pol)
                if rule.get('count_scope') == 'concurrent_duties':
                    has_concurrent_lead = True
                    if rule.get('selection_order'):
                        has_concurrent_lead_with_order = True
            elif kind == 'supervision_limit':
                # Enforced only on supervised shifts with trainees (checked per shift/person in _needs_session_check).
                continue
            elif kind == 'spread_evenly':
                has_mandatory_spread_evenly = True
                if rule.get('within') in {'calendar_week', 'week', 'rota'}:
                    has_mandatory_weekly_spread = True
            elif kind == 'supervision_continuity':
                has_mandatory_sup_continuity = True
            elif kind == 'handover_overlap':
                mandatory_handover_policies.append(pol)
            elif kind == 'block_quota':
                if rule.get('comparison') == 'maximum':
                    mandatory_quota_max.append(pol)
            elif kind in {'min_rest', 'travel_buffer'}:
                req = rest_required_hours(rule)
                if req > max_rest_travel_hours:
                    max_rest_travel_hours = req
            elif kind == 'forbidden_transition':
                has_forbidden_transition = True
            elif kind == 'max_hours':
                window = rule['window']
                wdays = rule.get('window_days')
                wkey = (window, 7 if window == 'rolling' and wdays is None else wdays)
                cap = float(rule['hours'])
                prev = max_hours_bounds.get(wkey)
                max_hours_bounds[wkey] = cap if prev is None else min(prev, cap)
            elif kind == 'max_duties':
                if rule.get('group_by') == 'supervisor':
                    has_complex_blocking = True
                else:
                    window = rule['window']
                    wdays = rule.get('window_days')
                    wkey = (window, 7 if window == 'rolling' and wdays is None else wdays)
                    cap = int(rule['maximum'])
                    prev = max_duties_bounds.get(wkey)
                    max_duties_bounds[wkey] = cap if prev is None else min(prev, cap)
            elif kind == 'max_consecutive_days':
                cap = int(rule['maximum'])
                min_max_consec_days = cap if min_max_consec_days is None else min(min_max_consec_days, cap)
            elif kind == 'max_consecutive_weekends':
                cap = int(rule['maximum'])
                min_max_consec_weekends = cap if min_max_consec_weekends is None else min(min_max_consec_weekends, cap)
                ws_day = rule.get('weekend_start', WEEKEND_START_DEFAULT)
                wd_len = rule.get('weekend_days', WEEKEND_DAYS_DEFAULT)
                weekend_policy_weekdays.update((int(ws_day) + off) % 7 for off in range(int(wd_len)))
            elif kind == 'max_consecutive_duty_days':
                cap = int(rule['maximum'])
                min_max_consec_duty_days = cap if min_max_consec_duty_days is None else min(min_max_consec_duty_days, cap)
            elif kind == 'rest_after_duty_run':
                has_rest_after_duty_run = True
                win_d = int(rule['run_days']) + rest_tail_days(float(rule['hours']))
                if win_d > max_run_window_days:
                    max_run_window_days = win_d
            elif kind == 'day_pairing_limit':
                has_day_pairing_limit = True
                win_w = int(rule.get('window_weeks', 1))
                if win_w > max_day_pairing_weeks:
                    max_day_pairing_weeks = win_w
            else:
                has_complex_blocking = True

        max_part_setup = SetupPolicies(fast, mandatory_max_participants) if mandatory_max_participants else None
        service_max_setup = SetupPolicies(fast, service_max_participants) if service_max_participants else None
        service_group_cover_setup = (
            SetupPolicies(fast, service_group_cover_policies) if service_group_cover_policies else None
        )
        complex_session_setup = SetupPolicies(fast, complex_session_policies) if complex_session_policies else None
        trigger_cover_setup = SetupPolicies(fast, trigger_cover_policies) if trigger_cover_policies else None
        lead_setup = SetupPolicies(fast, mandatory_lead_policies) if mandatory_lead_policies else None
        handover_shift_ids = set()
        handover_peers_by_shift = defaultdict(set)
        for h_pol in mandatory_handover_policies:
            for h_duties, _, _ in handover_groups(fast, live, h_pol):
                h_ids = tuple(d['id'] for d in h_duties)
                handover_shift_ids.update(h_ids)
                for h_sid in h_ids:
                    handover_peers_by_shift[h_sid].update(h_ids)

        quota_fast_eligible = (
            not has_complex_blocking
            and (
                not mandatory_quota_max
                or (
                    not has_amendment_scope
                    and data.get('quota_subjects') is None
                    and isinstance(quota_report, dict)
                    and quota_report.get('complete') is True
                    and not any(unresolved_quota_finding(row) for row in baseline_observations)
                    and not any(
                        pol['definition']['rule'].get('workload_mode') == 'exact'
                        # One duty more can lower this number itself, so its room before that duty proves nothing.
                        or pol['definition']['rule'].get('adjust_mode')
                        or has_session_lines(
                            pol.get('_count_scope', pol['definition']['scope']).get('conditions'),
                            {'person_ids'},
                        )
                        for pol in mandatory_quota_max
                    )
                )
            )
        )
        quota_max_by_person = defaultdict(list)
        if quota_fast_eligible and mandatory_quota_max:
            for row in quota_report.get('rows') or ():
                if row.get('severity') == 'mandatory' and row.get('comparison') == 'maximum':
                    quota_max_by_person[row['person_id']].append(row)

        trial_state = None
        trial_fast = None
        trial_fast_empty_zero = None

        def _wrap_trial_dict(payload):
            if is_snap:
                wrapped = snapshot_with_token(type(data), payload, None)
                if isinstance(wrapped, EvaluationSnapshot):
                    data.share_answers(wrapped)
                return wrapped
            return payload

        def _ensure_trial_state():
            nonlocal trial_state, fast, trial_fast, trial_fast_empty_zero
            if trial_state is not None:
                return trial_state
            fast_dict['_supervision_commitments'] = (
                fast_dict.get('_supervision_commitments') or supervision_commitments(fast_dict)
            )
            fast_dict['_trial_boundary_inputs'] = coverage_boundary_inputs(fast_dict)
            fast_dict['_date_set_cache'] = fast_dict.get('_date_set_cache') or prepare_date_sets(fast_dict)
            fast_dict['_rotation_leave_findings'] = rotation_leave_findings(fast_dict)
            if not (is_snap and '_leadership_policies' in fast_dict and '_leadership_cache' in fast_dict):
                leadership.prepare(fast_dict)
            if '_resolver_clock_cache' in fast_dict:
                fast_dict.pop('_scope_interval_cache', None)
            fast = _wrap_fast(fast_dict)

            # Candidate trials keep only severity == 'error' findings. Drop advisory-only policies
            # (e.g. advisory shape/allocation_preference/balance_goal rules) and unconditional
            # minimum_cover floors (adding a person can only raise available cover, unless a shift
            # is an empty open_extra_cover session whose activation turns optional gaps into errors).
            has_open_extra = any(
                is_open_extra_cover(_effective_type_definition_view(fast, row))
                for row in live
            )
            trial_policies = []
            for pol in active_policies:
                rule = pol['definition']['rule']
                kind = rule['kind']
                if kind in {'allocation_overtime', 'absence_closure', 'team_lead_requirement'}:
                    trial_policies.append(pol)
                    continue
                if pol['definition'].get('severity', 'mandatory') != 'mandatory':
                    continue
                if kind == 'staffing_combinations':
                    continue
                if (kind == 'minimum_cover' and not has_open_extra
                        and rule.get('aggregation') != 'service_group'
                        and not rule.get('selection_order') and not rule.get('when_person_ids')
                        and not rule.get('when_conditions') and rule.get('companion_count') != 'supervisor'):
                    continue
                trial_policies.append(pol)

            # For an empty shift with a candidate who has zero duties and no external commitments,
            # single-duty rules with cap >= 1 and multi-duty gap/pair rules cannot possibly breach.
            empty_zero_policies = []
            for pol in trial_policies:
                rule = pol['definition']['rule']
                kind = rule['kind']
                if (kind == 'maximum_participants'
                        and rule.get('aggregation', 'assignment') == 'assignment'
                        and int(rule['maximum']) >= 1):
                    continue
                if (kind == 'max_duties' and rule.get('group_by') != 'supervisor'
                        and int(rule['maximum']) >= 1):
                    continue
                if kind in {'min_rest', 'travel_buffer', 'forbidden_transition',
                            'day_pairing_limit', 'rest_after_duty_run'}:
                    continue
                if kind == 'max_consecutive_duty_days' and int(rule['maximum']) >= 1:
                    continue
                empty_zero_policies.append(pol)

            trial_dict = dict(fast_dict)
            trial_dict['policies'] = trial_policies
            trial_dict['_active_policies'] = trial_policies
            trial_dict['_counted_policies'] = counting_views(trial_dict, trial_policies)
            has_trial_quotas = any(
                pol['definition']['rule']['kind'] == 'block_quota' for pol in trial_policies
            )
            quotas = (applicable_policies(trial_dict) if has_trial_quotas and trial_dict.get('workspace') else [])
            trial_dict['_quota_policies'] = quotas
            trial_fast = _wrap_trial_dict(trial_dict)

            if len(empty_zero_policies) < len(trial_policies):
                ez_dict = dict(trial_dict)
                ez_dict['policies'] = empty_zero_policies
                ez_dict['_active_policies'] = empty_zero_policies
                ez_dict['_counted_policies'] = counting_views(ez_dict, empty_zero_policies)
                trial_fast_empty_zero = _wrap_trial_dict(ez_dict)
            else:
                trial_fast_empty_zero = trial_fast

            # Collect all person IDs referenced explicitly by any policy, fact, exception, or mentorship
            # so candidate equivalence caching only groups truly indistinguishable zero-duty candidates.
            person_specific_ids = {fpid for _, fpid in fact_policy_person_pairs if fpid}
            for row in fast_dict.get('scheduling_facts') or ():
                if isinstance(row, dict) and row.get('person_id'):
                    person_specific_ids.add(row['person_id'])
            for row in fast_dict.get('exceptions') or ():
                if isinstance(row, dict) and row.get('person_id'):
                    person_specific_ids.add(row['person_id'])
            for row in fast_dict.get('mentorships') or ():
                if isinstance(row, dict):
                    if row.get('person_id'):
                        person_specific_ids.add(row['person_id'])
                    if row.get('mentor_id'):
                        person_specific_ids.add(row['mentor_id'])
            for row in fast_dict.get('overtime_offers') or ():
                if isinstance(row, dict) and row.get('person_id'):
                    person_specific_ids.add(row['person_id'])

            def _collect_person_refs(obj):
                if isinstance(obj, dict):
                    field = obj.get('field')
                    if field in {'person_id', 'person_ids', 'supervisor_person_id'}:
                        vals = obj.get('values')
                        if isinstance(vals, (list, tuple, set, frozenset)):
                            person_specific_ids.update(v for v in vals if isinstance(v, str))
                        val = obj.get('value')
                        if isinstance(val, str):
                            person_specific_ids.add(val)
                    for k, v in obj.items():
                        if k in {'person_id', 'supervisor_person_id'} and isinstance(v, str):
                            person_specific_ids.add(v)
                        elif k in {'person_ids', 'when_person_ids'} and isinstance(v, (list, tuple, set, frozenset)):
                            person_specific_ids.update(x for x in v if isinstance(x, str))
                        elif isinstance(v, (dict, list, tuple)):
                            _collect_person_refs(v)
                elif isinstance(obj, (list, tuple)):
                    for item in obj:
                        if isinstance(item, (dict, list, tuple)):
                            _collect_person_refs(item)

            for pol in trial_policies:
                _collect_person_refs(pol.get('definition'))

            q_cache = {}
            q_facts = {
                name: trial_dict[name]
                for name in ('memberships', 'grants', 'eligibilities', 'availability',
                             'rotations', 'programme_memberships', 'mentorships')
                if name in trial_dict
            }
            q_facts.update(_person_rows=trial_dict['_person_rows'], _quota_cache=q_cache)
            if quotas:
                all_shifts = trial_dict.get('shifts') or ()
                q_facts.update(
                    shifts=all_shifts,
                    _date_set_cache=trial_dict['_date_set_cache'],
                    _quota_participant_count=sum(len(row['participants']) for row in all_shifts),
                )
            trial_cache = {}
            if (is_snap and isinstance(trial_fast, EvaluationSnapshot)
                    and isinstance(trial_dict.get('_qualification_failures_cache'), dict)):
                trial_cache['qualification_failures'] = (
                    trial_fast.fact_token, trial_dict['_qualification_failures_cache'],
                )
            ez_trial_cache = {}
            if (is_snap and isinstance(trial_fast_empty_zero, EvaluationSnapshot)
                    and isinstance(trial_dict.get('_qualification_failures_cache'), dict)):
                ez_trial_cache['qualification_failures'] = (
                    trial_fast_empty_zero.fact_token, trial_dict['_qualification_failures_cache'],
                )
            trial_state = {
                'quotas': quotas,
                'has_trial_quotas': has_trial_quotas,
                'trial_cache': trial_cache,
                'ez_trial_cache': ez_trial_cache,
                'session_cache': {},
                'ez_session_cache': {},
                'quota_cache': q_cache,
                'policy_applies_cache': trial_dict.get('_policy_applies_cache') if is_snap else {},
                'quota_facts': q_facts,
                'setup_cache': {sid: () for sid in live_order},
                'person_specific_ids': frozenset(person_specific_ids),
                'equiv_cache': {},
            }
            return trial_state

        builtin_labels = {
            'TIME_OVERLAP': 'Another duty at this time',
            'MIN_REST': 'Minimum rest',
            'TRAVEL_BUFFER': 'Travel time',
            'FORBIDDEN_TRANSITION': 'Next-day combination',
            'MAX_HOURS': 'Hours limit',
            'MAX_DUTIES': 'Duty limit',
            'CONSECUTIVE_DAYS': 'Consecutive days limit',
            'CONSECUTIVE_WEEKENDS': 'Consecutive weekends limit',
            'CONSECUTIVE_DUTY_DAYS': 'Consecutive duty days limit',
            'REST_AFTER_DUTY_RUN': 'Rest after a duty run',
            'QUOTA_ABOVE_MAXIMUM': 'Workload limit',
            'SUPERVISION_GAP': 'Supervision',
            'SUPERVISION_PAIRING': 'Supervision',
            'SUPERVISOR_CAPACITY': 'Supervision',
            'SUPERVISION_LEVEL': 'Supervision',
            'ATTACHMENT_PAIRING': 'Supervision',
            'MAXIMUM_PARTICIPANTS': 'Session capacity',
            'SCOPED_PARTICIPANT_LIMIT': 'Session capacity',
            'LEAD_GAP': 'Team lead',
            'LEAD_NOT_QUALIFIED': 'Team lead',
            'OVERTIME_NOT_ALLOWED': 'Overtime permission',
            'UNAVAILABLE': 'Unavailability',
            'EXTERNAL_ROTATION': 'Away on rotation',
        }

        def _limit_key(finding):
            rid = finding.get('rule_id')
            code = finding.get('code') or ''
            if rid:
                if rid in fact_policy_ids or (rid, finding.get('person_id')) in fact_policy_person_pairs:
                    return ('personal', None, None)
                pol = policy_by_id.get(rid)
                if pol is not None:
                    pol_dept = pol.get('department_id')
                    if workspace_dept_id and pol_dept and pol_dept != workspace_dept_id:
                        other_label = (
                            'Next-day rule of another department' if code == 'FORBIDDEN_TRANSITION'
                            else 'Rest rule of another department' if code in {'MIN_REST', 'TRAVEL_BUFFER'}
                            else 'Rule of another department'
                        )
                        return ('other_dept', other_label, None)
                    if pol.get('name'):
                        return ('policy', pol['name'], rid)
            return ('builtin', builtin_labels.get(code, 'Mandatory limit'), None)

        def _upper_bound_addition(definition, start, end, metric):
            if metric in {'duties', 'lead_turns', 'weekends'}:
                return 1.0
            if metric in {'scheduled_hours', 'reserved_hours'}:
                return duration_hours(start, end)
            if metric == 'session_units':
                return float(definition.get('session_units', 1))
            if metric == 'workload_credit':
                return duration_hours(start, end) * float(definition.get('workload_credit_per_hour', 1.0))
            if metric == 'training_credit':
                return duration_hours(start, end) * float(definition.get('training_credit_per_hour', 1.0))
            return None

        def _trial_commitments(shift, participants):
            base = fast_dict['_supervision_commitments']
            people = {row['person_id'] for row in shift['participants']} | {row['person_id'] for row in participants}
            updated = {
                pid: ([(sid, lo, hi) for sid, lo, hi in rows if sid != shift['id']] if pid in people else rows)
                for pid, rows in base.items()
            }
            for part in participants:
                updated.setdefault(part['person_id'], []).append(
                    (shift['id'], aware(part['start']), aware(part['end']))
                )
            return updated

        def _baseline_for(sid, pid):
            seen_ids = set()
            rows = []
            for group in (baseline_global, baseline_by_shift.get(sid, ()), baseline_by_person.get(pid, ())):
                for row in group:
                    marker = id(row)
                    if marker not in seen_ids:
                        seen_ids.add(marker)
                        rows.append(row)
            return {'findings': rows, '_plain_findings': True, 'quota_report': quota_report}

        checked_pair = {}

        categories_map = fast_dict.get('categories') or {}
        duty_categories_map = fast_dict.get('_duty_categories') if '_duty_categories' in fast_dict else None

        def _overlaps_trainee(person_id, ranks, start, end):
            if not ranks:
                return False
            for row in person_rows(fast, 'memberships', person_id):
                cid = row['category_id']
                if cid not in ranks or not within_dates(row, start, end, zone_name):
                    continue
                cat = categories_map.get(cid)
                if cat is not None and within_dates(cat, start, end, zone_name):
                    return True
                if duty_categories_map is not None:
                    dcat = duty_categories_map.get(cid)
                    if dcat is not None and within_dates(dcat, start, end, zone_name):
                        return True
            return False

        def _needs_session_check(shift, definition, pid=None):
            sid = shift['id']
            if sid in handover_shift_ids:
                return True
            participants = shift['participants']
            if is_open_extra_cover(definition) and not participants:
                return True
            next_count = len(participants) + 1
            if any(
                r.get('maximum') is not None and next_count > r['maximum']
                for r in definition.get('requirements') or ()
            ):
                return True
            if service_max_setup is not None and service_max_setup(shift):
                return True
            if max_part_setup is not None:
                for mpol in max_part_setup(shift):
                    if next_count > mpol['definition']['rule']['maximum']:
                        return True
            if complex_session_setup is not None and complex_session_setup(shift):
                return True
            if service_group_cover_setup is not None and service_group_cover_setup(shift):
                if pid is None or pid in external_commitment_people:
                    return True
                start, end = live_times[sid]
                if any(a < end and start < b for _, _, a, b in duties.get(pid, ())):
                    return True
            if trigger_cover_setup is not None and (pid is None or pid in trigger_person_ids):
                for tpol in trigger_cover_setup(shift):
                    if pid is None or pid in (tpol['definition']['rule'].get('when_person_ids') or ()):
                        return True
            has_lead = bool(definition.get('lead')) or bool(lead_setup is not None and lead_setup(shift))
            if has_lead and (has_concurrent_lead or any(p.get('team_lead') for p in participants)):
                return True
            supervision = definition.get('supervision')
            if supervision:
                if has_mandatory_weekly_spread or has_mandatory_sup_continuity or pid is None:
                    return True
                start, end = live_times[sid]
                ranks = set(supervision.get('trainee_category_ids') or ())
                if (_overlaps_trainee(pid, ranks, start, end)
                        or any(
                            chosen_role(part) == 'trainee'
                            or _overlaps_trainee(part['person_id'], ranks, start, end)
                            for part in participants
                        )):
                    return True
            return False

        def _is_fast_free(shift, pid):
            """Sound O(1) proof that placing `pid` on `shift` cannot create or worsen any mandatory error."""
            sid = shift['id']
            if sid not in live_times:
                return True
            if not quota_fast_eligible or sid in later_order_shifts or pid in external_commitment_people:
                return False
            definition = _effective_type_definition_view(fast, shift)
            if _needs_session_check(shift, definition, pid):
                return False
            mine = duties.get(pid, ())
            start, end = live_times[sid]
            if any(a < end and start < b for _, _, a, b in mine):
                return False
            if max_rest_travel_hours > 0 and mine:
                rest_gap = shortest_rest_hours(fast, pid, mine, start, end)
                if rest_gap is not None and rest_gap < max_rest_travel_hours:
                    return False
            s_day = e_day = None
            if (has_forbidden_transition or min_max_consec_days is not None
                    or min_max_consec_weekends is not None or min_max_consec_duty_days is not None
                    or has_rest_after_duty_run or has_day_pairing_limit):
                s_day = start.astimezone(zone).date()
                e_day = (end - timedelta(microseconds=1)).astimezone(zone).date()
            if has_forbidden_transition and mine:
                for _, _, a, b in mine:
                    a_day = a.astimezone(zone).date()
                    b_day = (b - timedelta(microseconds=1)).astimezone(zone).date()
                    if a_day <= e_day + timedelta(days=2) and b_day >= s_day - timedelta(days=2):
                        return False
            if max_duties_bounds:
                for (window, window_days), cap in max_duties_bounds.items():
                    if cap < 1:
                        return False
                    if not mine:
                        continue
                    if window == 'rolling':
                        width = timedelta(days=window_days)
                        lo, hi = start - width, end + width
                        if sum(1 for _, _, a, b in mine if a < hi and lo < b) + 1 > cap:
                            return False
                    else:
                        for wa, wb in _workload_windows(start, end, window, window_days, zone_name, week_start):
                            if sum(1 for _, _, a, b in mine if a < wb and wa < b) + 1 > cap:
                                return False
            if max_hours_bounds:
                shift_hrs = duration_hours(start, end)
                for (window, window_days), cap in max_hours_bounds.items():
                    if shift_hrs > cap - 1e-9:
                        return False
                    if not mine:
                        continue
                    if window == 'rolling':
                        width = timedelta(days=window_days)
                        lo, hi = start - width, end + width
                        if sum(duration_hours(a, b) for _, _, a, b in mine if a < hi and lo < b) + shift_hrs > cap - 1e-9:
                            return False
                    else:
                        for wa, wb in _workload_windows(start, end, window, window_days, zone_name, week_start):
                            if sum(duration_hours(a, b) for _, _, a, b in mine if a < wb and wa < b) + shift_hrs > cap - 1e-9:
                                return False
            if min_max_consec_days is not None:
                if (e_day - s_day).days + 1 > min_max_consec_days:
                    return False
                if mine:
                    lo_day, hi_day = s_day - timedelta(days=1), e_day + timedelta(days=1)
                    if any(
                        a.astimezone(zone).date() <= hi_day
                        and (b - timedelta(microseconds=1)).astimezone(zone).date() >= lo_day
                        for _, _, a, b in mine
                    ):
                        return False
            if min_max_consec_weekends is not None:
                if min_max_consec_weekends < 1 or (e_day - s_day).days >= 4:
                    return False
                if mine:
                    lo_day, hi_day = s_day - timedelta(days=10), e_day + timedelta(days=10)
                    if any(
                        a.astimezone(zone).date() <= hi_day
                        and (b - timedelta(microseconds=1)).astimezone(zone).date() >= lo_day
                        for _, _, a, b in mine
                    ):
                        return False
            if min_max_consec_duty_days is not None:
                if min_max_consec_duty_days < 1:
                    return False
                if mine:
                    lo_day, hi_day = s_day - timedelta(days=1), s_day + timedelta(days=1)
                    if any(lo_day <= a.astimezone(zone).date() <= hi_day for _, _, a, _ in mine):
                        return False
            if has_rest_after_duty_run and mine:
                lo_day = s_day - timedelta(days=max_run_window_days)
                hi_day = e_day + timedelta(days=max_run_window_days)
                if any(
                    a.astimezone(zone).date() <= hi_day
                    and (b - timedelta(microseconds=1)).astimezone(zone).date() >= lo_day
                    for _, _, a, b in mine
                ):
                    return False
            if has_day_pairing_limit and mine:
                if any(a.astimezone(zone).date() == s_day for _, _, a, _ in mine):
                    return False
            if mandatory_quota_max:
                lo_day = (start.astimezone(zone) - timedelta(days=1)).date().isoformat()
                hi_day = (end.astimezone(zone) + timedelta(days=1)).date().isoformat()
                for qrow in quota_max_by_person.get(pid, ()):
                    q_start = str(qrow.get('starts_on') or '')
                    q_end = str(qrow.get('ends_on') or '')
                    if q_start and q_end and (q_end <= lo_day or q_start > hi_day):
                        continue
                    if (qrow.get('status') == 'unresolved' or qrow.get('state') == 'unresolved'
                            or qrow.get('actual') is None or qrow.get('amount') is None):
                        return False
                    add_max = _upper_bound_addition(definition, start, end, qrow.get('metric'))
                    if add_max is None or float(qrow['actual']) + add_max > float(qrow['amount']) - 1e-9:
                        return False
            return candidate_evidence(fast, pid, shift, definition=definition)['eligible_and_available']

        def _shift_at_capacity(shift, definition):
            """True when adding any full-duty participant unconditionally breaches MAXIMUM_PARTICIPANTS."""
            sid = shift['id']
            if sid not in live_times:
                return False
            start, end = live_times[sid]
            participants = shift['participants']
            if not participants:
                return any(r.get('maximum') == 0 for r in definition.get('requirements') or ())
            for req in definition.get('requirements') or ():
                maximum = req.get('maximum')
                if maximum is None:
                    continue
                req_a, req_b = requirement_window(shift, req)
                if not (start <= req_a < req_b <= end):
                    continue
                full_present = sum(
                    1 for p in participants
                    if not p.get('segments') and aware(p['start']) <= req_a and req_b <= aware(p['end'])
                )
                if full_present >= maximum:
                    return True
            return False

        def _equiv_key(shift, definition, pid, start, end, state):
            """Exact symmetry key for zero-duty candidates indistinguishable to canonical evaluate()."""
            if (state['has_trial_quotas'] or has_mandatory_balance_goals
                    or has_mandatory_spread_evenly
                    or has_mandatory_sup_continuity or has_concurrent_lead_with_order
                    or pid in external_commitment_people or pid in state['person_specific_ids']
                    or baseline_by_person.get(pid) or person_rows(fast, 'availability', pid)
                    or pid in usual_assignee_ids(shift)):
                return None
            if not candidate_evidence(fast, pid, shift, definition=definition)['eligible_and_available']:
                return None
            s_iso = start.astimezone(zone).date().isoformat()
            e_iso = (end - timedelta(microseconds=1)).astimezone(zone).date().isoformat()

            def _clip(row):
                rs = str(row.get('starts_on') or '')
                re_ = str(row.get('ends_on') or '')
                return (s_iso if not rs or rs <= s_iso else rs,
                        '' if not re_ or re_ > e_iso else re_)

            person = fast_dict['people'].get(pid) or {}
            return (
                shift['id'],
                frozenset((r.get('department_id'), r['category_id'], bool(r.get('withdrawn', False)), _clip(r))
                          for r in person_rows(fast, 'memberships', pid)
                          if within_dates(r, start, end, zone_name)),
                frozenset((r['capability_id'], r.get('department_id'), r.get('service_id'), _clip(r))
                          for r in person_rows(fast, 'grants', pid)
                          if not r.get('revoked') and within_dates(r, start, end, zone_name)),
                frozenset((r.get('service_id'), frozenset(r.get('scope_service_ids') or ()),
                           r.get('duty_mode', 'any'), bool(r.get('withdrawn', False)), _clip(r))
                          for r in person_rows(fast, 'eligibilities', pid)
                          if within_dates(r, start, end, zone_name)),
                frozenset((r.get('department_id'), r.get('programme_id'), r.get('cohort_id'),
                           bool(r.get('withdrawn', False)), _clip(r))
                          for r in person_rows(fast, 'programme_memberships', pid)
                          if within_dates(r, start, end, zone_name)),
                frozenset((r.get('department_id'), r.get('rotation_type_id'), r.get('service_id'),
                           frozenset(rotation_service_ids(r)), frozenset(rotation_excluded_service_ids(r)),
                           r.get('cohort_id'), bool(r.get('department_available', True)), _clip(r))
                          for r in person_rows(fast, 'rotations', pid)
                          if within_dates(r, start, end, zone_name)),
                person.get('department_id'),
                frozenset(person.get('tags') or ()),
                bool(person.get('active', True)),
                person.get('inactive_from'),
            )

        def _check_candidate(shift, pid):
            sid = shift['id']
            key = (sid, pid)
            if key in checked_pair:
                return checked_pair[key]
            if sid not in live_times:
                checked_pair[key] = None
                return None
            check()
            if _is_fast_free(shift, pid):
                checked_pair[key] = None
                return None
            definition = _effective_type_definition_view(fast, shift)
            if _shift_at_capacity(shift, definition):
                keys = frozenset({('builtin', 'Session capacity', None)})
                checked_pair[key] = keys
                return keys
            mine = duties.get(pid, ())
            start, end = live_times[sid]
            needs_session_check = _needs_session_check(shift, definition, pid)

            state = _ensure_trial_state()
            equiv_key = None if mine else _equiv_key(shift, definition, pid, start, end, state)
            if equiv_key is not None and equiv_key in state['equiv_cache']:
                cached_keys = state['equiv_cache'][equiv_key]
                checked_pair[key] = cached_keys
                return cached_keys

            use_ez = (not shift['participants'] and not mine
                      and pid not in external_commitment_people and not state['has_trial_quotas'])
            active_fast = trial_fast_empty_zero if use_ez else trial_fast
            quotas = state['quotas']
            quota_facts = state['quota_facts']
            quota_cache = state['quota_cache']
            trial_cache = state['ez_trial_cache'] if use_ez else state['trial_cache']
            session_cache = state['ez_session_cache'] if use_ez else state['session_cache']
            policy_applies_cache = state['policy_applies_cache']
            setup_cache = state['setup_cache']

            candidate = {
                'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                'participation': 'staff', 'overtime': joining_overtime(shift, None),
                'segments': [], 'fixed': False, 'team_lead': False,
                'id': 'candidate-' + pid, 'shift_id': sid,
            }
            near = {row['id'] for row in live if live_times[row['id']][0] < end and start < live_times[row['id']][1]}
            before = [d[0]['id'] for d in mine if d[2] < start][-1:]
            after = [d[0]['id'] for d in mine if d[2] > start][:1]
            own = {d[0]['id'] for d in mine}
            rel_order_groups = tuple(order_groups_by_shift.get(sid, ())) if ordered_groups is not None else None
            order_sids = (
                {r.shift_id for tiers in rel_order_groups for rows in tiers for r in rows}
                if rel_order_groups else ()
            )
            keep = [row for row in live
                    if row['id'] in near or row['id'] in own or row['id'] == sid or row['id'] in order_sids]
            trial_focus = [sid, *before, *after]
            trial_keep_ids = {row['id'] for row in keep}
            cached_order_override = (
                {'_mandatory_order_groups': (set(trial_focus), trial_keep_ids, rel_order_groups)}
                if has_allocation_order and rel_order_groups is not None else {}
            )
            quota_lo = (start.astimezone(zone) - timedelta(days=1)).date().isoformat()
            quota_hi = (end.astimezone(zone) + timedelta(days=1)).date().isoformat()
            base_check = _baseline_for(sid, pid)

            def _run_trial(cand):
                participants = [*shift['participants'], cand]
                target = dict(shift, participants=participants)
                quota_source = None
                if quotas:
                    def quota_person_shifts(subject):
                        unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ()) if row['id'] != sid}
                        if subject == pid and sid in live_order:
                            unchanged[sid] = target
                        return (unchanged[shift_id] for shift_id in sorted(unchanged, key=live_order.__getitem__))
                    quota_source = {
                        **quota_facts,
                        '_quota_person_shifts': quota_person_shifts,
                        '_quota_participant_count': quota_facts['_quota_participant_count'] + 1,
                    }
                skip_cov = not needs_session_check
                trial_overrides = dict(
                    focus_ids=trial_focus,
                    person_rule_subjects={pid},
                    quota_subjects={pid},
                    quota_dates=(quota_lo, quota_hi),
                    _quota_cache=quota_cache,
                    skip_coverage=skip_cov,
                    _allow_session_cache_with_skip_coverage=skip_cov,
                    _setup_cache=setup_cache,
                    _policy_applies_cache=policy_applies_cache,
                    _staffing_selection_source=active_fast,
                    _supervision_commitments=_trial_commitments(shift, participants),
                    _reuse_supervision_commitments=True,
                    shifts=[target if row['id'] == sid else row for row in keep],
                    **cached_order_override,
                )
                trial_view = (active_fast.view(**trial_overrides) if hasattr(active_fast, 'view')
                              else {**active_fast, **trial_overrides})
                trial = evaluate(
                    trial_view,
                    quota_source=quota_source,
                    explain_findings=False,
                    session_cache=session_cache,
                    trial_cache=trial_cache,
                    include_fairness_goals=has_mandatory_balance_goals,
                    session_focus={sid},
                    _skip_rounds=True,
                )
                new = with_unresolved_quotas(new_candidate_findings(base_check, trial), trial, base_check)
                errors = [row for row in new if row.get('severity') == 'error']
                if errors and (
                    has_amendment_scope
                    or any(other_sid not in data_focus_set for other_sid in (*before, *after))
                    or any(row.get('person_id') != pid and row.get('shift_id') != sid for row in errors)
                ):
                    unchanged_quota_source = None
                    if quotas:
                        def base_person_shifts(subject):
                            unchanged = {row['id']: row for row, _, _, _ in duties.get(subject, ())}
                            return (unchanged[shift_id] for shift_id in sorted(unchanged, key=live_order.__getitem__))
                        unchanged_quota_source = {**quota_facts, '_quota_person_shifts': base_person_shifts}
                    unchanged_overrides = dict(
                        focus_ids=trial_focus,
                        person_rule_subjects={pid},
                        quota_subjects={pid},
                        quota_dates=(quota_lo, quota_hi),
                        _quota_cache=quota_cache,
                        skip_coverage=skip_cov,
                        _allow_session_cache_with_skip_coverage=skip_cov,
                        _setup_cache=setup_cache,
                        _policy_applies_cache=policy_applies_cache,
                        _staffing_selection_source=active_fast,
                        _supervision_commitments=fast_dict['_supervision_commitments'],
                        _reuse_supervision_commitments=True,
                        shifts=keep,
                        **cached_order_override,
                    )
                    unchanged_view = (active_fast.view(**unchanged_overrides) if hasattr(active_fast, 'view')
                                      else {**active_fast, **unchanged_overrides})
                    unchanged_check = evaluate(
                        unchanged_view,
                        quota_source=unchanged_quota_source,
                        explain_findings=False,
                        session_cache=session_cache,
                        trial_cache=trial_cache,
                        include_fairness_goals=has_mandatory_balance_goals,
                        session_focus={sid},
                        _skip_rounds=True,
                    )
                    errors = [
                        row for row in with_unresolved_quotas(
                            new_candidate_findings(unchanged_check, trial), trial, unchanged_check
                        )
                        if row.get('severity') == 'error'
                    ]
                return errors

            errors = _run_trial(candidate)
            if (errors and definition.get('supervision')
                    and all(row['code'] in {'SUPERVISION_PAIRING', 'ATTACHMENT_PAIRING'}
                            and row.get('person_id') == pid for row in errors)):
                for part in shift['participants']:
                    sup_id = part['person_id']
                    if sup_id == pid:
                        continue
                    if qualified_supervisor(fast, shift, part, start, end, definition=definition):
                        if not _run_trial({**candidate, 'supervisor_person_id': sup_id}):
                            errors = []
                            break
            if not errors:
                checked_pair[key] = None
                if equiv_key is not None:
                    state['equiv_cache'][equiv_key] = None
                return None
            keys = frozenset(_limit_key(row) for row in errors)
            checked_pair[key] = keys
            if equiv_key is not None:
                state['equiv_cache'][equiv_key] = keys
            return keys

        place_cache = {}
        can_reuse_retained = (
            complete_partial
            and not has_mandatory_balance_goals
            and not has_mandatory_weekly_spread
            and not has_mandatory_sup_continuity
            and not has_concurrent_lead_with_order
            and (not has_allocation_order or ordered_groups is not None)
            and not any(
                has_session_lines(
                    pol.get('_count_scope', pol['definition']['scope']).get('conditions'),
                    {'person_ids'},
                )
                for pol in mandatory_quota_max
            )
        )
        changed_shift_services = (
            {
                svc
                for sid in changed_shifts
                if sid in self.shifts
                for svc in (self.shifts[sid].get('service_ids') or ())
            }
            if can_reuse_retained and service_max_participants
            else frozenset()
        )
        rot_service_grants_by_type = defaultdict(set)
        if can_reuse_retained and changed_people:
            for grant in fast_dict.get('rotation_type_service_grants') or ():
                if grant.get('rotation_type_id') and grant.get('service_id'):
                    rot_service_grants_by_type[grant['rotation_type_id']].add(grant['service_id'])

        changed_person_legacy_services = {}
        changed_person_composite_services = {}
        if can_reuse_retained and changed_people:
            for pid in changed_people:
                legacy = set()
                composites = set()
                for row in person_rows(fast, 'eligibilities', pid):
                    if row.get('withdrawn'):
                        continue
                    scope_sids = row.get('scope_service_ids')
                    if scope_sids:
                        composites.add(frozenset(scope_sids))
                    elif row.get('service_id'):
                        legacy.add(row['service_id'])
                if rot_service_grants_by_type:
                    for rot in person_rows(fast, 'rotations', pid):
                        if rot.get('department_available', True):
                            legacy.update(rot_service_grants_by_type.get(rot.get('rotation_type_id'), ()))
                changed_person_legacy_services[pid] = legacy
                changed_person_composite_services[pid] = composites

        def _person_may_match_services(pid, s_services):
            if not s_services:
                return True
            if s_services in changed_person_composite_services[pid]:
                return True
            return s_services <= changed_person_legacy_services[pid]

        changed_handover_dates = set()
        edit_days = set()
        if can_reuse_retained:
            for d_raw in partial.get('dates') or ():
                edit_days.add(date.fromisoformat(str(d_raw)))
            for sid in changed_shifts:
                p_times = live_times.get(sid)
                if p_times:
                    d_lo = p_times[0].astimezone(zone).date()
                    d_hi = (p_times[1] - timedelta(microseconds=1)).astimezone(zone).date()
                    cur_d = d_lo
                    while cur_d <= d_hi:
                        edit_days.add(cur_d)
                        cur_d += timedelta(days=1)
            if not partial_assignment_only and mandatory_handover_policies:
                for d_val in edit_days:
                    for delta in (-1, 0, 1):
                        changed_handover_dates.add((d_val + timedelta(days=delta)).isoformat())

        edit_min_day = min(edit_days) if edit_days else None
        edit_max_day = max(edit_days) if edit_days else None
        changed_shift_count = len(changed_shifts)
        local_reach_days = 0
        if max_rest_travel_hours > 0:
            local_reach_days = max(local_reach_days, math.ceil(max_rest_travel_hours / 24.0) + 2)
        if has_forbidden_transition:
            local_reach_days = max(local_reach_days, 2)
        if has_rest_after_duty_run:
            local_reach_days = max(local_reach_days, max_run_window_days)
        if max_day_pairing_weeks > 0:
            local_reach_days = max(local_reach_days, max_day_pairing_weeks * 7 + 7)

        consec_day_reach_cache = {}
        consec_weekend_reach_cache = {}

        def _consec_day_affected_spans(pid):
            """Contiguous day chains of `pid`'s duties ∪ `edit_days` touching `edit_days`, expanded by ±1 day."""
            cached = consec_day_reach_cache.get(pid)
            if cached is not None:
                return cached
            occupied = set(edit_days)
            for _, _, a, b in duties.get(pid, ()):
                d_cur = a.astimezone(zone).date()
                d_end = (b - timedelta(microseconds=1)).astimezone(zone).date()
                while d_cur <= d_end:
                    occupied.add(d_cur)
                    d_cur += timedelta(days=1)
            ordered = sorted(occupied)
            spans = []
            idx = 0
            total = len(ordered)
            while idx < total:
                lo = hi = ordered[idx]
                touches_edit = lo in edit_days
                idx += 1
                while idx < total and ordered[idx] <= hi + timedelta(days=1):
                    hi = ordered[idx]
                    if hi in edit_days:
                        touches_edit = True
                    idx += 1
                if touches_edit:
                    spans.append((lo - timedelta(days=1), hi + timedelta(days=1)))
            result = tuple(spans)
            consec_day_reach_cache[pid] = result
            return result

        def _consec_weekend_affected_spans(pid):
            """Contiguous weekend chains of `pid`'s duties ∪ `edit_days` touching weekend `edit_days`."""
            cached = consec_weekend_reach_cache.get(pid)
            if cached is not None:
                return cached
            wk_edit_days = {d for d in edit_days if d.weekday() in weekend_policy_weekdays}
            if not wk_edit_days:
                consec_weekend_reach_cache[pid] = ()
                return ()
            occupied = set(wk_edit_days)
            for _, _, a, b in duties.get(pid, ()):
                d_cur = a.astimezone(zone).date()
                d_end = (b - timedelta(microseconds=1)).astimezone(zone).date()
                while d_cur <= d_end:
                    if d_cur.weekday() in weekend_policy_weekdays:
                        occupied.add(d_cur)
                    d_cur += timedelta(days=1)
            ordered = sorted(occupied)
            # Any two consecutive weekends are <= 14 days apart regardless of weekend_start/weekend_days.
            step = timedelta(days=14)
            spans = []
            idx = 0
            total = len(ordered)
            while idx < total:
                lo = hi = ordered[idx]
                touches_edit = lo in wk_edit_days
                idx += 1
                while idx < total and ordered[idx] <= hi + step:
                    hi = ordered[idx]
                    if hi in wk_edit_days:
                        touches_edit = True
                    idx += 1
                if touches_edit:
                    spans.append((lo - step, hi + step))
            result = tuple(spans)
            consec_weekend_reach_cache[pid] = result
            return result

        def _edit_cannot_affect_person_on_shift(pid, shift):
            """Sound proof that edits in `partial` cannot change `pid`'s blocking status on `shift`."""
            if (has_complex_blocking or mandatory_quota_max or not edit_days
                    or pid in external_commitment_people):
                return False
            sid = shift['id']
            p_times = live_times.get(sid)
            if p_times is None:
                return False
            start, end = p_times
            s_day = start.astimezone(zone).date()
            e_day = (end - timedelta(microseconds=1)).astimezone(zone).date()
            if s_day <= edit_max_day + timedelta(days=local_reach_days) and e_day >= edit_min_day - timedelta(days=local_reach_days):
                return False
            if min_max_consec_days is not None or min_max_consec_duty_days is not None:
                for span_lo, span_hi in _consec_day_affected_spans(pid):
                    if s_day <= span_hi and e_day >= span_lo:
                        return False
            if min_max_consec_weekends is not None:
                touches_weekend = any(
                    (s_day + timedelta(days=off)).weekday() in weekend_policy_weekdays
                    for off in range((e_day - s_day).days + 1)
                )
                if touches_weekend:
                    for span_lo, span_hi in _consec_weekend_affected_spans(pid):
                        if s_day <= span_hi and e_day >= span_lo:
                            return False
            mine = duties.get(pid, ())
            if max_duties_bounds:
                for (window, window_days), cap in max_duties_bounds.items():
                    if cap < 1:
                        return False
                    if window == 'rolling':
                        width = timedelta(days=window_days)
                        lo_d = (start - width).astimezone(zone).date()
                        hi_d = (end + width).astimezone(zone).date()
                        if lo_d <= edit_max_day and edit_min_day <= hi_d:
                            lo, hi = start - width, end + width
                            if sum(1 for _, _, a, b in mine if a < hi and lo < b) + changed_shift_count + 1 > cap:
                                return False
                    else:
                        for wa, wb in _workload_windows(start, end, window, window_days, zone_name, week_start):
                            wa_d = wa.astimezone(zone).date()
                            wb_d = (wb - timedelta(microseconds=1)).astimezone(zone).date()
                            if wa_d <= edit_max_day and edit_min_day <= wb_d:
                                if sum(1 for _, _, a, b in mine if a < wb and wa < b) + changed_shift_count + 1 > cap:
                                    return False
            if max_hours_bounds:
                for (window, window_days), _ in max_hours_bounds.items():
                    if window == 'rolling':
                        width = timedelta(days=window_days)
                        lo_d = (start - width).astimezone(zone).date()
                        hi_d = (end + width).astimezone(zone).date()
                        if lo_d <= edit_max_day and edit_min_day <= hi_d:
                            return False
                    else:
                        for wa, wb in _workload_windows(start, end, window, window_days, zone_name, week_start):
                            wa_d = wa.astimezone(zone).date()
                            wb_d = (wb - timedelta(microseconds=1)).astimezone(zone).date()
                            if wa_d <= edit_max_day and edit_min_day <= wb_d:
                                return False
            return True

        def _peers_clean_for_reuse(peer_id_list):
            for psid in peer_id_list:
                if psid in changed_shifts:
                    return False
                if not handover_peers_by_shift.get(psid, frozenset()).isdisjoint(changed_shifts):
                    return False
                if changed_handover_dates and psid in handover_shift_ids:
                    p_times = live_times.get(psid)
                    if p_times and p_times[0].astimezone(zone).date().isoformat() in changed_handover_dates:
                        return False
                if service_max_participants and any(
                    svc in changed_shift_services for svc in (self.shifts[psid].get('service_ids') or ())
                ):
                    return False
                if has_allocation_order and any(
                    r.shift_id in changed_shifts
                    for tiers in order_groups_by_shift.get(psid, ())
                    for rows in tiers for r in rows
                ):
                    return False
            return True

        def _evaluate_place(obs):
            cause = obs.get('cause')
            if (obs.get('code') not in COVERAGE_CODES or not isinstance(cause, dict)
                    or cause.get('code') != 'unfilled' or cause.get('eligible_people', 0) <= 0
                    or obs.get('shift_id') not in self.shifts):
                return None
            retained_obs = can_reuse_retained and id(cause) in retained_cause_ids
            entry = self._unfilled_coverage.get(id(cause))
            if entry is None:
                sid = obs['shift_id']
                pol = _active_policy_for(obs) if obs.get('rule_id') else None
                if obs.get('rule_id') and pol is None:
                    return None
                if (retained_obs
                        and obs.get('code') != 'LEAD_GAP'
                        and (pol is None or pol['definition']['rule'].get('aggregation') != 'service_group')
                        and _peers_clean_for_reuse((sid,))):
                    shift = self.shifts[sid]
                    s_services = frozenset(shift.get('service_ids') or ())
                    if not changed_people or (
                        s_services and not any(
                            _person_may_match_services(pid, s_services)
                            for pid in changed_people
                        )
                    ) or all(_edit_cannot_affect_person_on_shift(pid, shift) for pid in changed_people):
                        return cause.get('limit_blocks')
                a = aware(obs['start']) if obs.get('start') else aware(self.shifts[sid]['start'])
                b = aware(obs['end']) if obs.get('end') else aware(self.shifts[sid]['end'])
                recomputed = self.coverage(obs['code'], sid, a, b, obs.get('detail') or {}, pol)
                entry = self._unfilled_coverage.get(id(recomputed['cause']))
                if entry is None:
                    return None
            peers, eligible = entry
            peer_ids = tuple(peer['id'] for peer in peers)
            cache_key = (peer_ids, eligible)
            if cache_key in place_cache:
                return place_cache[cache_key]
            assigned_by_peer = {
                peer['id']: {part['person_id'] for part in peer['participants']}
                for peer in peers
            }
            unassigned = sorted(
                (pid for pid in eligible if any(pid not in assigned_by_peer[peer['id']] for peer in peers)),
                key=lambda pid: (pid in changed_people, len(duties.get(pid, ())), pid in external_commitment_people, pid),
            )
            if not unassigned:
                place_cache[cache_key] = None
                return None
            if retained_obs and _peers_clean_for_reuse(peer_ids):
                affected_in_pool = changed_people.intersection(unassigned)
                if not affected_in_pool or all(
                    _edit_cannot_affect_person_on_shift(pid, peer)
                    for pid in affected_in_pool for peer in peers
                ):
                    existing_blocks = cause.get('limit_blocks')
                    place_cache[cache_key] = existing_blocks
                    return existing_blocks
            # Pass 1: find any provably free eligible person in O(1) before running canonical trials.
            if quota_fast_eligible:
                for pid in unassigned:
                    for peer in peers:
                        if pid in assigned_by_peer[peer['id']]:
                            continue
                        pair_key = (peer['id'], pid)
                        if pair_key in checked_pair:
                            if checked_pair[pair_key] is None:
                                place_cache[cache_key] = None
                                return None
                            continue
                        if _is_fast_free(peer, pid):
                            checked_pair[pair_key] = None
                            place_cache[cache_key] = None
                            return None
            counts = Counter()
            rule_ids_by_name = defaultdict(set)
            for pid in unassigned:
                check()
                person_blocks = set()
                for peer in peers:
                    if pid in assigned_by_peer[peer['id']]:
                        continue
                    peer_blocks = _check_candidate(peer, pid)
                    if peer_blocks is None:
                        place_cache[cache_key] = None
                        return None
                    person_blocks.update(peer_blocks)
                per_person_labels = set()
                for kind, label, rid in person_blocks:
                    if kind == 'personal':
                        per_person_labels.add(('personal', None))
                    else:
                        per_person_labels.add((kind, label))
                        if kind == 'policy' and rid:
                            rule_ids_by_name[label].add(rid)
                counts.update(per_person_labels)
            if not counts:
                place_cache[cache_key] = None
                return None
            ordered = sorted(
                counts.items(),
                key=lambda item: (-item[1], item[0][0] == 'personal', (item[0][1] or '').casefold(), item[0][1] or ''),
            )
            limits = []
            for (kind, label), count in ordered:
                if kind == 'personal':
                    limits.append({'name': None, 'rule_id': None, 'personal': True, 'count': count})
                else:
                    rids = rule_ids_by_name.get(label) if kind == 'policy' else None
                    rid = next(iter(rids)) if rids and len(rids) == 1 else None
                    limits.append({'name': label, 'rule_id': rid, 'personal': False, 'count': count})
            result = {'eligible_people': len(unassigned), 'limits': limits}
            place_cache[cache_key] = result
            return result

        updated = [_apply_open_place_limits(row, self.shifts, _evaluate_place) for row in findings]
        return updated if any(a is not b for a, b in zip(updated, findings, strict=True)) else findings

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

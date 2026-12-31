"""Necessary conditions for whole-duty quota credit, independent of the search and its constraints."""
from bisect import bisect_right
from collections import defaultdict
from datetime import timedelta
from fractions import Fraction
from functools import cached_property
from zoneinfo import ZoneInfo

from .assignment_override import booking_stays_allowed, has_override_reason, limit_excuse
from .conditions import EvaluationSnapshot, active_rules, counting_views, reported_rule_id
from .draft_assignment_rules import LIMIT_CODES
from .generation_scope import population_allows, selected_session_ids
from .overlap import evaluate_overlaps, overlap_pair_keys
from .recurrence import inactive
from .time import aware, duration_hours, merge_intervals, week_start_of


_EXCLUSION_CODES = {'UNAVAILABLE', 'RESTRICTION', 'CAPABILITY_NOT_GRANTED', 'LEAD_NOT_QUALIFIED'}


def _fixed_by_touched_day(rows, zone):
    """Index fixed reservations on every local day their interval touches (for daily hour budgets)."""
    days = defaultdict(list)
    for row in rows:
        day = row[2].astimezone(zone).date()
        last = (row[3] - timedelta(microseconds=1)).astimezone(zone).date()
        while day <= last:
            days[day].append(row)
            day += timedelta(days=1)
    return days


def quota_lookup_context(data):
    """Share immutable records and indexes, but never populate another evaluation's lookup tables."""
    # A mapping without the caller's sidecar also gives rule resolution a private read-quality store.
    context = dict(data)
    for key, value in data.items():
        if key in {'_allocation_index', '_date_set_cache', '_series_state_cache'}:
            # Structured indexes are built on demand, not ordinary key/value memo tables.
            del context[key]
        elif key.startswith('_') and key.endswith('_cache') and isinstance(value, dict):
            context[key] = {}
    return EvaluationSnapshot(context)


class DutyCapacity:
    """One evaluation's immutable reservations and limits. Inputs are already creditable session IDs.

    Existing assignments may have their own envelope, breaks, or several permitted forms. Give them
    their full possible credit once. Only tighten new whole-session placements. A surplus says nothing
    about whether different people can use the same seats.
    """

    def __init__(self, data, *, candidates=None):
        from packages.contracts.schemas import GenerationOptions
        from .generation import generation_protection
        from .validation import named_people
        from .weekly_rounds import strict_rules

        data = self.data = quota_lookup_context(data)
        self.zone = ZoneInfo(data['organisation']['timezone'])
        self.check = data.get('_check_budget', lambda: None)
        self.shifts = {s['id']: s for s in data['shifts'] if not inactive(s)}
        selected = set(selected_session_ids(data)).intersection(data.get('focus_ids', ()))
        self.editable = {sid for sid in selected if sid in self.shifts and not self.shifts[sid]['locked']
                         and not data['workspace'].get('base_publication_id')}
        self.booked = defaultdict(dict)
        self.kept = set()
        self.booked_windows = {}
        self.candidates = candidates
        self.evidence_windows = {}
        policies = data.get('_active_policies')
        if policies is None:
            policies = active_rules(data)
        self.generating = generation_protection(data, data.get('_quota_feasibility_only', False), strict_rules(policies))
        options = data.get('generation_options') or {}
        if self.generating and 'mode' not in options:
            # A draft can store just the explicitly configured options. Resolve the same default as CP-SAT.
            data['generation_options'] = {**options, 'mode': GenerationOptions().mode}
        fixed = defaultdict(list)
        for sid, shift in self.shifts.items():
            self.check()
            for p in shift['participants']:
                pid = p['person_id']
                self.booked[pid][sid] = p
                if sid not in self.editable or self._preserve(shift, p):
                    self.kept.add((sid, pid))
                    fixed[pid].append((shift, p, aware(p['start']), aware(p['end'])))
        self.fixed = fixed
        self.reserved = {pid: merge_intervals((a, b) for _, _, a, b in rows) for pid, rows in fixed.items()}
        self.fixed_days = {pid: _fixed_by_touched_day(rows, self.zone) for pid, rows in fixed.items()}
        self.policies = policies
        self.limits = defaultdict(list)
        for policy in policies:
            self.check()
            definition = policy['definition']
            rule = definition['rule']
            if definition['severity'] != 'mandatory' or policy['department_id'] != data['workspace']['department_id']:
                continue
            if rule['kind'] == 'min_rest' and not definition.get('exception_allowed'):
                views = [policy]
            elif (rule['kind'] in {'max_duties', 'max_hours'} and rule['window'] == 'day'
                  and rule.get('group_by', 'all') == 'all'):
                views = counting_views(data, [policy])
            else:
                continue
            for view in views:
                people = named_people(view['definition']['scope'])
                for pid in people if people is not None else (None,):
                    self.limits[pid].append(view)
        self.budgets = {}
        self.lead_roles = {}
        self.lead_eligibility = {}
        self.last_bound = {}
        self.offers = {}

    @cached_property
    def overlap_pairs(self):
        """Kept bookings that a typed reason cannot excuse, because they overlap other kept work. Auto-schedule hands over its own.

        A clash with work that can still move proves nothing here, so the pairs of the check, which hold it, are not used."""
        known = self.data.get('_kept_overlap_pairs')
        if known is not None:
            return known
        typed = {pid: rows for pid, rows in self.fixed.items() if any(has_override_reason(p) for _, p, _, _ in rows)}
        return set().union(*(overlap_pair_keys(row)
                             for row in evaluate_overlaps(self.data, include_unavailability=False, commitments=typed)))

    @cached_property
    def excluded(self):
        if self.candidates is None:
            return None
        result = defaultdict(dict)
        for row in self.candidates:
            self.check()
            if row.get('exclusions') and row['shift_id'] in self.editable:
                codes = frozenset(r['code'] for r in row['exclusions']) & _EXCLUSION_CODES
                if codes:
                    result[row['person_id']][row['shift_id']] = codes
        return result

    def _preserve(self, shift, participant):
        from .generation import assignment_fixed, keep_assignment
        return (keep_assignment(self.data, shift, participant) if self.generating
                else assignment_fixed(shift, participant))

    def _booking(self, pid, shift):
        sid = shift['id']
        if sid in self.shifts:
            return self.booked[pid].get(sid), (sid, pid) in self.kept
        # A projected occurrence has the template's initial bookings, but must never
        # enter the saved reservation index or contribute to the numerical bound.
        original = next((p for p in shift['participants'] if p['person_id'] == pid), None)
        return original, original is not None and self._preserve(shift, original)

    def can_lead(self, pid, shift):
        from .generation import lead_options
        from .leadership import summary

        sid = shift['id']
        key = pid, sid
        if key not in self.lead_eligibility:
            original, kept = self._booking(pid, shift)
            if kept and original.get('team_lead'):
                self.lead_eligibility[key] = True
            else:
                if sid not in self.lead_roles:
                    self.lead_roles[sid] = summary(self.data, shift)
                lead = self.lead_roles[sid]
                # Rebalance rebuilds a full session except where it keeps booked breaks.
                participant = original if kept or (original and original.get('segments')) else {
                    'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                    'team_lead': bool(original and original.get('team_lead'))}
                editable = sid not in self.shifts or sid in self.editable
                eligible, promote = lead_options(self.data, shift, participant, lead, editable)
                # Without a configured role the compiler carries the existing flag with attendance.
                self.lead_eligibility[key] = (bool(participant.get('team_lead')) if not lead else
                                              bool(lead['maximum'] != 0 and (promote if kept else eligible)))
        return self.lead_eligibility[key]

    def opportunity(self, policy, pid, shift, a, b):
        """A preserved seat has only its booked form. A replacement needs a permitted form."""
        from .quotas import quota_contribution, quota_opportunity

        original, kept = self._booking(pid, shift)
        if kept:
            if policy['definition']['rule']['metric'] == 'lead_turns' and self.can_lead(pid, shift):
                original = {**original, 'team_lead': True}
            return quota_contribution(self.data, policy, pid, shift, original, (), a, b)
        return quota_opportunity(self.data, policy, pid, shift, a, b, subject=pid,
                                 original=original, can_lead=self.can_lead, offers=self.offers)

    def extension_opportunity(self, policy, pid, shift, a, b):
        """Check the projected booking or new placement against personal exclusions and immutable work."""
        from .candidate_evidence import candidate_evidence, placement_exclusions

        rule = policy['definition']['rule']
        _, kept = self._booking(pid, shift)
        if (not population_allows(self.data, shift, pid)
                or placement_exclusions(candidate_evidence(self.data, pid, shift), retained=kept)
                or rule['metric'] == 'lead_turns' and not self.can_lead(pid, shift)):
            return None
        credit = self.opportunity(policy, pid, shift, a, b)
        if credit and self._bound_new(pid, rule, (shift,))[0]:
            return credit
        return None

    def booked_sessions(self, policy, pid, a, b):
        """Find this person's bookings using the applicable booking or replacement interval."""
        from .finding_causes import SessionWindows

        if pid not in self.booked_windows:
            self.booked_windows[pid] = SessionWindows({
                sid: ({'assignment_type_id': self.shifts[sid]['assignment_type_id'], 'start': p['start'], 'end': p['end']}
                      if (sid, pid) in self.kept or p.get('segments') else self.shifts[sid])
                for sid, p in self.booked[pid].items()})
        rule = policy['definition']['rule']
        for sid in self.booked_windows[pid].overlapping(rule['assignment_type_ids'], a, b):
            self.check()
            shift = self.shifts[sid]
            if self.data['types'][shift['assignment_type_id']]['department_id'] == policy['department_id']:
                yield shift

    def recorded(self, policy, pid, a, b):
        """A kept partial duty can count even if this person cannot take a new full session."""
        from .candidate_evidence import candidate_evidence

        rule = policy['definition']['rule']
        for shift in self.booked_sessions(policy, pid, a, b):
            sid = shift['id']
            if (sid, pid) not in self.kept:
                if not population_allows(self.data, shift, pid):
                    continue
                report = candidate_evidence(self.data, pid, shift)
                if (not report['eligible_and_available']
                        and not booking_stays_allowed(self.data, shift, self.booked[pid][sid], report['exclusions'])):
                    continue
            if rule['metric'] == 'lead_turns' and not self.can_lead(pid, shift):
                continue
            credit = self.opportunity(policy, pid, shift, a, b)
            if credit and credit['duty']:
                yield sid

    def _budget(self, policy, pid, lo, hi):
        """One daily ceiling less immutable spend. Overlapping historical hours consume the union."""
        from .validation import workload_matches

        key = id(policy), pid, lo, hi
        if key not in self.budgets:
            rule = policy['definition']['rule']
            spend = []
            excused = limit_excuse(self.data, policy, LIMIT_CODES[rule['kind']], self.overlap_pairs)
            day = lo.astimezone(self.zone).date()
            for shift, p, a, b in self.fixed_days.get(pid, {}).get(day, ()):
                self.check()
                if ((rule.get('include_overtime', True) or not p.get('overtime'))
                        and workload_matches(self.data, policy, pid, shift, a, b)
                        and not excused(shift['id'], p)):
                    spend.append((a, b))
            if rule['kind'] == 'max_hours':
                used = sum((min(hi, b) - max(lo, a)) // timedelta(microseconds=1)
                           for a, b in merge_intervals(spend))
                # Match the workload compiler's integer microseconds and 1e-9 hour tolerance.
                ceiling = int(Fraction(str(rule['hours'])) * 3_600_000_000 + Fraction(18, 5))
            else:
                used = sum(lo <= a < hi for a, _ in spend)
                ceiling = rule['maximum']
            self.budgets[key] = policy, max(0, ceiling - used)  # the rule stays alive with its address
        return self.budgets[key][1]

    def bound(self, pid, rule, opportunities):
        candidates = self.editable.intersection(opportunities).difference(self.booked[pid])
        retained = len(opportunities) - len(candidates)
        # Only the new choices and overtime form affect the tightening. Keep one set per person.
        self.check()
        key = rule['overtime'] == 'exclude', candidates
        previous = self.last_bound.get(pid)
        if previous and previous[0] == key:
            return retained + previous[1], set(previous[2])
        upper, blocked = self._bound_new(pid, rule, (self.shifts[sid] for sid in sorted(candidates)))
        self.last_bound[pid] = key, upper, frozenset(blocked)
        return retained + upper, blocked

    def _bound_new(self, pid, rule, shifts):
        from .validation import exception_for, policy_applies, workload_matches, workload_windows

        data = self.data
        reserved = self.reserved.get(pid, ())
        blocked, choices = set(), {}
        daily = defaultdict(dict)
        limits = self.limits[None] + self.limits[pid]
        for shift in shifts:
            self.check()
            sid = shift['id']
            start, end = aware(shift['start']), aware(shift['end'])
            day = start.astimezone(self.zone).date().isoformat()
            pos = bisect_right(reserved, start, key=lambda pair: pair[1])
            if pos < len(reserved) and reserved[pos][0] < end:
                blocked.add((day, 'TIME_OVERLAP', ''))
                continue
            rest = 0
            for policy in limits:
                self.check()
                cap = policy['definition']['rule']
                if not policy_applies(data, policy, pid, shift, start, end):
                    continue
                ref = '' if policy.get('_fact_source') else reported_rule_id(policy)
                if cap['kind'] == 'min_rest':
                    rest = max(rest, cap['hours'])
                    if ((pos and duration_hours(reserved[pos - 1][1], start) < rest)
                            or (pos < len(reserved) and duration_hours(end, reserved[pos][0]) < rest)):
                        blocked.add((day, 'MIN_REST', ref))
                        break
                    continue
                # A regular-only ceiling need not bind an opportunity that could earn overtime credit.
                if not cap.get('include_overtime', True) and rule['overtime'] != 'exclude':
                    continue
                if not workload_matches(data, policy, pid, shift, start, end):
                    continue
                windows = workload_windows(
                    start, end, cap, self.zone.key, week_start_of(data),
                )
                if len(windows) != 1:
                    continue  # Leave cross-midnight daily attribution to the compiler.
                [(lo, hi)] = windows
                if exception_for(data, policy, pid, lo, hi):
                    continue
                budget = self._budget(policy, pid, lo, hi)
                cost = (end - start) // timedelta(microseconds=1) if cap['kind'] == 'max_hours' else 1
                if cost > budget:
                    blocked.add((day, cap['kind'].upper(), ref))
                    break
                daily[day].setdefault(id(policy), (budget, {}))[1][sid] = cost
            else:
                choices[sid] = end, start, rest

        # Earliest finish maximises disjoint intervals. Require rest only before a duty in scope:
        # an intervening duty can only move the latest occupied end closer to that duty.
        last, disjoint = None, 0
        for end, start, rest in sorted(choices.values()):
            if last is None or duration_hours(last, start) >= rest:
                last = end
                disjoint += 1
        # For each day take the strongest single proof. Never subtract two overlapping exclusions.
        lost = 0
        for limits in daily.values():
            most = 0
            for budget, costs in limits.values():
                self.check()
                spend = sorted(cost for sid, cost in costs.items() if sid in choices)
                for n, cost in enumerate(spend):
                    if cost > budget:
                        most = max(most, len(spend) - n)
                        break
                    budget -= cost
            lost += most
        return min(disjoint, len(choices) - lost), blocked

    def evidence(self, policy, pid, a, b, opportunities, blocked):
        """Solver diagnostics only. Never copy a personal record, reason, name or private rule reference."""
        from .candidate_evidence import candidate_evidence
        from .finding_causes import SessionWindows

        rule = policy['definition']['rule']
        # Lead qualification is separate from assignment eligibility. Other duties need only
        # the solver's already excluded candidates, indexed by person, type and interval.
        lead = rule['metric'] == 'lead_turns'
        key = None if lead or self.excluded is None else pid
        if key not in self.evidence_windows:
            ids = self.editable if key is None else self.excluded[pid]
            self.evidence_windows[key] = SessionWindows({sid: self.shifts[sid] for sid in ids})
        for sid in self.evidence_windows[key].overlapping(rule['assignment_type_ids'], a, b):
            self.check()
            if sid in opportunities or sid in self.booked[pid]:
                continue
            shift = self.shifts[sid]
            if (self.data['types'][shift['assignment_type_id']]['department_id'] != policy['department_id']
                    or not population_allows(self.data, shift, pid)):
                continue
            credit = self.opportunity(policy, pid, shift, a, b)
            if not credit or not credit['duty']:
                continue
            codes = (set(self.excluded[pid].get(sid, ())) if self.excluded is not None else
                     {r['code'] for r in candidate_evidence(self.data, pid, shift)['exclusions']})
            if lead and not self.can_lead(pid, shift):
                codes.add('LEAD_NOT_QUALIFIED')
            for code in codes & _EXCLUSION_CODES:
                blocked.add((aware(shift['start']).astimezone(self.zone).date().isoformat(), code, ''))
        return [{'date': day, 'code': code, **({'rule_id': ref} if ref else {})}
                for day, code, ref in sorted(blocked)]

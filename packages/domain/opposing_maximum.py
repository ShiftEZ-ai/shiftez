"""The mandatory maximum that by itself keeps a person below a minimum.

The answer names one line and never relaxes it. It is given only when it is certain: work that a maximum may not
count, or that an approved exception allows, stays free. Two maxima that are impossible only together are not named.
"""
from collections import defaultdict
from datetime import timedelta
from functools import cached_property
import json
from zoneinfo import ZoneInfo

from .assignment_override import has_override_reason
from .time import aware, overlaps, week_start_of

# The maxima that count a minimum's own unit: the block quota metrics, and the workload ceiling where one exists.
_QUOTA_METRICS = {'lead_turns': ('lead_turns', 'duties')}
_CEILINGS = {'duties': ('max_duties', 'maximum'), 'lead_turns': ('max_duties', 'maximum'),
             'scheduled_hours': ('max_hours', 'hours')}


def _value(credits):
    """Weekends are sets of the weekends worked, so a weekend counts once; every other credit adds up."""
    return len(set().union(*credits)) if any(isinstance(c, (set, frozenset)) for c in credits) else sum(credits)


def _within(credit, counted):
    return credit <= counted if isinstance(credit, (set, frozenset)) else credit <= counted + 1e-9


# What a person is on a day, whatever the session. A skill can hold at one clinic only, and a line that gives way to a
# narrower one depends on the session too.
_PERSON_ONLY = {'person_ids', 'category_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids', 'tags'}


def _names_people_only(scope):
    """Whether a scope chooses by the person alone: every day, all day, at every clinic and for every duty type."""
    from .validation import every_day_all_day

    def plain(tree):
        return all(plain(c) if 'conditions' in c else c['field'] in _PERSON_ONLY for c in tree.get('conditions') or ())
    return (every_day_all_day(scope) and plain(scope.get('conditions') or {}) and not any(
        value for key, value in scope.items() if key not in {'person_id', 'person_ids', 'category_id', 'category_ids', 'weekdays',
                                                             'start_time', 'end_time', 'conditions'}))


class OpposingMaximum:
    def __init__(self, data, capacity):
        self.data, self.capacity = data, capacity
        self.zone = ZoneInfo(data['organisation']['timezone'])
        self.maxima, self.quota_rows, self.ceilings, self.applies = {}, {}, {}, {}
        self.excuses = {}
        self.preparation = {}  # Who each maximum covers, worked out once for everybody.

    def find(self, policy, pid, a, b, amount, possible, credits, catalogue=None):
        """The tightest single maximum below `amount`, as (what is possible under it, its facts), or None.

        `credits` holds what each session the person can still have, or keeps, gives the minimum. Fixed work that the
        planner leaves out there still counts in the check, so it is added here."""
        from .quotas import InvalidQuotaPresence
        best, kept = None, None
        for limit in self._limits(policy, pid, a, b, amount, catalogue):
            self.data.get('_check_budget', lambda: None)()
            if all(cap + 1e-9 >= amount for _, _, _, cap in limit):
                continue
            if kept is None:
                try:
                    kept = {row[0]['id']: credit for row in self.fixed.get(pid, ())
                            if (credit := self._recorded(policy, pid, row, a, b))}
                    # Work with a typed reason that may move can also stay where nobody could place it anew, as in protected time.
                    stays = {sid: credit for sid, p in self.capacity.booked[pid].items()
                             if sid not in kept and sid not in credits and has_override_reason(p)
                             and (credit := self._recorded(policy, pid, (self.sessions[sid], p, True), a, b))}
                except InvalidQuotaPresence:
                    return None  # The check of that booking says so itself.
                before, credits = _value(credits.values()), {**stays, **kept, **credits}
                possible += _value(credits.values()) - before  # A weekend that another session already gives adds nothing.
            found = self._under(policy, pid, a, b, amount, possible, credits, kept, limit)
            if found and (best is None or found[0] + 1e-9 < best[0]):
                best = found
        return best

    def _limits(self, policy, pid, a, b, amount, catalogue):
        """Each maximum line for this person as its separate periods that meet [a, b): (policy, start, end, amount)."""
        rule = policy['definition']['rule']
        for rows in self._quotas(pid, rule['metric'], catalogue):
            if rule['overtime'] != rows[0][0]['definition']['rule']['overtime'] != 'include':
                continue  # Work booked the other way can still count for the minimum.
            chosen = []
            for row in rows:
                # Rolling periods overlap. Periods that do not share a day keep the sum a true upper bound.
                if overlaps(a, b, row[1], row[2]) and (not chosen or chosen[-1][2] <= row[1]):
                    chosen.append(row)
            if chosen:
                yield chosen
        kind, field = _CEILINGS.get(rule['metric'], (None, None))
        for ceiling in self._ceilings(kind, pid, policy['department_id']):
            cap = ceiling['definition']['rule']
            if cap[field] + 1e-9 >= amount:
                continue
            if cap['window'] == 'rolling' or not cap.get('include_overtime', True) and rule['overtime'] != 'exclude':
                continue
            from .validation import workload_windows
            yield [(ceiling, lo, hi, cap[field]) for lo, hi in sorted(
                workload_windows(a, b, cap, self.zone.key, week_start_of(self.data)))]

    def _quotas(self, pid, metric, catalogue):
        """The quota report decides whom a maximum covers and what it amounts to, as everywhere else."""
        from .quotas import evaluate_quotas, period_bounds
        key = pid, metric
        if key not in self.quota_rows:
            by_person = self._maxima(metric, catalogue)
            maxima = by_person.get(None, []) + by_person.get(pid, [])
            lines = defaultdict(list)
            if maxima:
                # No bookings: this asks for the obligations only, never for a second verdict on the rota.
                report = evaluate_quotas({**self.unbooked, '_quota_policies': maxima, 'quota_subjects': {pid}},
                                         lambda *_, **__: None, None, lambda *_: None, include_evaluation_policy=True)
                for row in (report or {}).get('rows', ()):
                    source = row['_evaluation_policy']
                    if row['status'] != 'unresolved':
                        lines[json.dumps([row['policy_id'], row['line_id'], row['line'], row['slot'], row.get('count_bucket')],
                                         sort_keys=True)].append((source, *period_bounds(source, self.zone.key), row['amount']))
            self.quota_rows[key] = [sorted(rows, key=lambda row: (row[1], row[2])) for _, rows in sorted(lines.items())]
        return self.quota_rows[key]

    @cached_property
    def unbooked(self):
        return {**self.data, 'quota_dates': None, '_quota_person_shifts': None, '_quota_cache': self.preparation,
                '_quota_participant_count': 0, 'shifts': [{**s, 'participants': []} for s in self.data['shifts']]}

    def _maxima(self, metric, catalogue):
        """The mandatory maxima of this unit by the person they name; None holds those that name nobody."""
        from .quotas import applicable_policies
        from .validation import named_people
        if metric not in self.maxima:
            metrics = _QUOTA_METRICS.get(metric, (metric,))
            found = self.maxima[metric] = defaultdict(list)
            for policy in applicable_policies(self.data) if catalogue is None else catalogue:
                definition = policy['definition']
                if (definition['severity'] == 'mandatory' and definition['rule']['comparison'] == 'maximum'
                        and not definition['rule'].get('adjust_mode')  # its number depends on the rota: no proof
                        and definition['rule']['metric'] in metrics):
                    named = named_people(definition['scope'])
                    for person in (None,) if named is None else named:
                        found[person].append(policy)
        return self.maxima[metric]

    def _ceilings(self, kind, pid, department_id):
        from .conditions import counting_views
        from .validation import named_people
        if kind not in self.ceilings:
            found = self.ceilings[kind] = defaultdict(list)
            for policy in counting_views(self.data, [
                    p for p in self.capacity.policies if p['definition']['rule']['kind'] == kind
                    and p['definition']['severity'] == 'mandatory' and p['definition']['rule'].get('group_by', 'all') == 'all']):
                named = named_people(policy['definition']['scope'])
                for person in (None,) if named is None else named:
                    found[person].append(policy)
        return [p for who in (None, pid) for p in self.ceilings[kind].get(who, ()) if p['department_id'] == department_id]

    @cached_property
    def fixed(self):
        """Each person's bookings that no planning moves, as (session, booking, closed). A closed session is one of
        them where the closure rule lets it count in workload."""
        from .recurrence import active_absence_closure_policies, counts_in_workload_targets
        closures = active_absence_closure_policies(self.data)
        rows = defaultdict(list)
        for shift in self.data['shifts']:
            closed = shift['id'] not in self.capacity.shifts
            if closed and not (shift['participants'] and counts_in_workload_targets(self.data, shift, policies=closures)):
                continue
            for p in shift['participants']:
                if closed or (shift['id'], p['person_id']) in self.capacity.kept:
                    rows[p['person_id']].append((shift, p, closed))
        return rows

    def _recorded(self, policy, pid, row, lo, hi):
        """What a booking gives this quota line in [lo, hi), as the check counts it."""
        from .finding_causes import metric_credit
        from .quotas import quota_contribution
        shift, p, as_booked = row
        metric = policy['definition']['rule']['metric']
        if self.data['types'][shift['assignment_type_id']]['department_id'] != policy['department_id']:
            return metric_credit(metric, None)
        return metric_credit(metric, quota_contribution(self.data, policy, pid, shift, p, (), lo, hi) if as_booked
                             else self.capacity.opportunity(policy, pid, shift, lo, hi))

    @cached_property
    def longest(self):
        """How far a duty that starts on a period's last day can reach beyond it, in days."""
        return max((aware(s['end']) - aware(s['start']) for s in self.capacity.shifts.values()),
                   default=timedelta()) // timedelta(days=1) + 1

    def _excused(self, maximum, row):
        """Whether this maximum leaves a booking that stays out of its count because of its typed reason, as the check does."""
        from .assignment_override import limit_excuse
        from .draft_assignment_rules import LIMIT_CODES
        from .quotas import QUOTA_DEVIATION_CODES
        if id(maximum) not in self.excuses:
            kind = maximum['definition']['rule']['kind']
            self.excuses[id(maximum)] = maximum, limit_excuse(
                self.data, maximum, QUOTA_DEVIATION_CODES['above_maximum'] if kind == 'block_quota' else LIMIT_CODES[kind],
                self.capacity.overlap_pairs)
        return self.excuses[id(maximum)][1](row[0]['id'], row[1])

    def _credit(self, maximum, pid, shift, lo, hi):
        """What the session uses of this maximum in its period [lo, hi), or None when it may use nothing."""
        from .finding_causes import metric_credit
        rule = maximum['definition']['rule']
        sid = shift['id']
        booked = next((row for row in self.fixed.get(pid, ()) if row[0]['id'] == sid), None)
        own = self.capacity.booked[pid].get(sid)
        stays = booked or own and (shift, own)
        if stays and self._excused(maximum, stays):
            return None  # Also for work that may move: it can stay, and then its reason holds.
        if rule['kind'] == 'block_quota':
            return (self._recorded(maximum, pid, booked, lo, hi) if booked else
                    metric_credit(rule['metric'], self.capacity.opportunity(maximum, pid, shift, lo, hi)))
        from .validation import policy_applies, workload_matches, workload_windows
        if booked and booked[2]:
            return None  # A workload ceiling reads no closed session.
        if own and not booked and own.get('segments'):
            return None  # It can stay in its booked form or be placed anew.
        form = booked[1] if booked else shift
        start, end = aware(form['start']), aware(form['end'])
        week_start = week_start_of(self.data)
        if (workload_windows(start, end, rule, self.zone.key, week_start) != {(lo, hi)}
                or not policy_applies(self.data, maximum, pid, shift, start, end)
                or not workload_matches(self.data, maximum, pid, shift, start, end)):
            return None
        return 1 if rule['kind'] == 'max_duties' else (end - start) / timedelta(hours=1)

    def _under(self, policy, pid, a, b, amount, possible, credits, kept, limit):
        from .quotas import InvalidQuotaPresence
        from .validation import exception_for
        binding = [row for row in limit if not exception_for(self.data, row[0], pid, row[1], row[2])]
        if not binding:
            return None
        weekends = policy['definition']['rule']['metric'] == 'weekends'
        everything = len(binding) == len(limit) and self._counts_everything(policy, pid, a, b, limit)
        if (everything and len(limit) == 1 and not kept and not (weekends and self.fixed.get(pid))
                and not any(has_override_reason(p) for p in self.capacity.booked[pid].values())):
            # The usual case, one period over the same work: the number answers, no session has to be read.
            return min(possible, limit[0][3]), self._facts(policy, a, b, amount, limit)
        inside, free, used = defaultdict(dict), [], []
        try:
            for sid, credit in credits.items():
                shift = self.sessions[sid]
                period = next((n for n, (maximum, lo, hi, _) in enumerate(binding)
                               if overlaps(lo, hi, aware(shift['start']), aware(shift['end']))
                               and (counted := self._credit(maximum, pid, shift, lo, hi)) is not None
                               and _within(credit, counted)), None)
                if period is None:
                    free.append(credit)
                else:
                    inside[period][sid] = credit
            if weekends:
                # A weekend that fixed work already uses costs the maximum nothing more, also where the minimum
                # does not count that work.
                used = [set().union(*(self._recorded(maximum, pid, row, lo, hi) for row in self.fixed.get(pid, ())
                                      if not self._excused(maximum, row)))
                        for maximum, lo, hi, _ in binding]
        except InvalidQuotaPresence:
            return None  # The check of that booking says so itself.
        # Work that stays as booked keeps its credit, also where it is already above the maximum.
        if weekends:
            caps = [max(cap, len(used[n])) for n, (*_, cap) in enumerate(binding)]
            most = [len(own & used[n]) + min(len(own - used[n]), caps[n] - len(used[n]))
                    for n in range(len(binding)) for own in [set().union(*inside[n].values())]]
        else:
            caps = [max(cap, sum(credit for sid, credit in inside[n].items() if sid in kept))
                    for n, (*_, cap) in enumerate(binding)]
            most = [min(cap, sum(inside[n].values())) for n, cap in enumerate(caps)]
        reach = _value(free) + sum(most)
        if possible + 1e-9 >= amount and reach + 1e-9 < amount:
            named = [row for n, row in enumerate(binding) if inside[n]]
        elif everything and not free and sum(caps) + 1e-9 < amount:
            named = limit  # More sessions or people would not help either.
        else:
            return None
        return (min(possible, reach), self._facts(policy, a, b, amount, named)) if named else None

    @cached_property
    def sessions(self):
        return {shift['id']: shift for shift in self.data['shifts']}

    def _counts_everything(self, policy, pid, a, b, limit):
        """Whether all work the minimum could ever count is counted by this maximum too."""
        from .conditions import safety_scope_inputs, scope_applies
        from .time import local_midnight
        maximum = limit[0][0]
        rule, cap = policy['definition']['rule'], maximum['definition']['rule']
        if limit[0][1] > a or limit[-1][2] < b or any(x[2] != y[1] for x, y in zip(limit, limit[1:])):
            return False
        if rule['metric'] == 'weekends' and any(rule.get(key) != cap.get(key) for key in ('weekend_start', 'weekend_days')):
            return False
        for field in ('assignment_type_ids', 'participation'):
            if cap.get(field) and not (rule[field] and set(rule[field]) <= set(cap[field])):
                return False
        if cap.get('participation') and (
                safety_scope_inputs(self.data, maximum['definition']['scope'])
                is not safety_scope_inputs(self.data, policy['definition']['scope'])):
            return False
        key = id(policy), id(maximum), pid, a, b
        if key not in self.applies:
            scope = maximum['definition']['scope']
            first = a.astimezone(self.zone).date()
            last = (b - timedelta(microseconds=1)).astimezone(self.zone).date()
            # A maximum counts a duty for what the person is when it starts. A period without a day of its own
            # counts only duties that are its own to their end (quotas.py, `_throughout`), so read on past the last day.
            whole = any(row[0].get('_throughout') for row in limit)
            # Hours, credits and weekends are cut to the period, so a night begun before it counts here too: whoever joined
            # at that midnight was not in the maximum's scope when the night started. Read from before the first day.
            before = 0 if rule['metric'] in {'duties', 'lead_turns'} else self.longest
            days = [first + timedelta(days=n) for n in range(-before, (last - first).days + 1 + (self.longest if whole else 0))]
            dated = ((not maximum.get('starts_on') or maximum['starts_on'] <= first.isoformat())
                     and (not maximum.get('ends_on') or last.isoformat() < maximum['ends_on']))
            counts = dated and maximum.get('count_bucket') is None and (
                scope == policy['definition']['scope'] and not whole or _names_people_only(scope) and all(
                    scope_applies(self.data, scope, pid, None, local_midnight(day, self.zone.key),
                                  local_midnight(day + timedelta(days=1), self.zone.key)) for day in days))
            self.applies[key] = policy, maximum, counts  # Both rules stay alive with their address.
        return self.applies[key][-1]

    def _facts(self, minimum, a, b, needed, used):
        from .conditions import reported_rule_id
        policy, start, _, amount = used[0]
        rule, line = policy['definition']['rule'], policy.get('template_line') or {}
        same = len({cap for *_, cap in used}) == 1
        def day(moment):
            return moment.astimezone(self.zone).date()
        facts = {'rule_id': None, 'rule_name': None, 'line': None, 'line_id': None, 'slot': None,
                 'metric': rule.get('metric') or ('duties' if rule['kind'] == 'max_duties' else 'scheduled_hours'),
                 'amount': amount if same else sum(cap for *_, cap in used),
                 'starts_on': day(start).isoformat(), 'ends_on': day(used[-1][2]).isoformat(),
                 'periods': len(used) if same else 1, 'period_days': (day(used[0][2]) - day(start)).days}
        if not policy.get('_fact_source'):  # A person's own record stays private: its number, never where it stands.
            facts.update(rule_id=reported_rule_id(policy), rule_name=policy['name'],
                         line=line.get('line'), line_id=line.get('id'), slot=line.get('slot'))
        same_dates = (day(a).isoformat(), day(b).isoformat()) == (facts['starts_on'], facts['ends_on'])
        return {**facts, 'text': self._text(minimum, needed, facts, same_dates)}

    @staticmethod
    def _text(minimum, needed, facts, same_dates):
        """Both sides in few words, the one sentence every screen shows: "At least 4 here, at most 3 from line 1"."""
        from .conditions import reported_rule_id
        from .rota_summary import human_date_range
        per = '' if facts['periods'] == 1 else {1: ' a day', 7: ' a week'}.get(
            facts['period_days'], f" in each of {facts['periods']} periods")
        line = '' if facts['line'] is None else f"line {facts['line'] + 1}"
        if facts['rule_id'] is None:
            where = 'a personal record'
        elif line and facts['rule_id'] == reported_rule_id(minimum):
            where = 'the same line' if facts['line'] == (minimum.get('template_line') or {}).get('line') else line
        else:
            where = ', '.join(filter(None, (facts['rule_name'], line)))
        dates = '' if same_dates or facts['periods'] > 1 else f" ({human_date_range(facts['starts_on'], facts['ends_on'])})"
        most = f"at most {facts['amount']:g}{per} from" if facts['amount'] else 'none allowed by'
        return f'At least {needed:g} here, {most} {where}{dates}'

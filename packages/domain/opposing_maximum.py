"""The mandatory maximum that by itself keeps a person below a minimum.

The answer names one line and never relaxes it. It is given only when it is certain: work that a maximum may not
count, or that an approved exception allows, stays free. Two maxima that are impossible only together are not named.
"""
from collections import defaultdict
from datetime import timedelta
from functools import cached_property
import json
from zoneinfo import ZoneInfo

from .time import aware, overlaps

# The maxima that count a minimum's own unit: the block quota metrics, and the workload ceiling where one exists.
_QUOTA_METRICS = {'lead_turns': ('lead_turns', 'duties')}
_CEILINGS = {'duties': ('max_duties', 'maximum'), 'lead_turns': ('max_duties', 'maximum'),
             'scheduled_hours': ('max_hours', 'hours')}


def _value(credits):
    """Weekends are sets of the weekends worked, so a weekend counts once; every other credit adds up."""
    return len(set().union(*credits)) if any(isinstance(c, (set, frozenset)) for c in credits) else sum(credits)


def _within(credit, counted):
    return credit <= counted if isinstance(credit, (set, frozenset)) else credit <= counted + 1e-9


class OpposingMaximum:
    def __init__(self, data, capacity):
        self.data, self.capacity = data, capacity
        self.zone = ZoneInfo(data['organisation']['timezone'])
        self.maxima, self.quota_rows, self.ceilings, self.applies = {}, {}, {}, {}
        self.preparation = {}  # Who each maximum covers, worked out once for everybody.

    def find(self, policy, pid, a, b, amount, possible, credits, catalogue=None):
        """The tightest single maximum below `amount`, as (what is possible under it, its facts), or None.

        `credits` holds what each session the person can still have, or keeps, gives the minimum."""
        best = None
        for limit in self._limits(policy, pid, a, b, amount, catalogue):
            self.data.get('_check_budget', lambda: None)()
            if all(cap + 1e-9 >= amount for _, _, _, cap in limit):
                continue
            found = self._under(policy, pid, a, b, amount, possible, credits, limit)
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
                workload_windows(a, b, cap, self.zone.key, self.data['organisation']['week_start']))]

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

    def _credit(self, maximum, pid, shift, lo, hi):
        """What the session uses of this maximum in its period [lo, hi), or None when it may use nothing."""
        from .finding_causes import metric_credit
        rule = maximum['definition']['rule']
        if rule['kind'] == 'block_quota':
            return metric_credit(rule['metric'], self.capacity.opportunity(maximum, pid, shift, lo, hi))
        from .validation import policy_applies, workload_matches, workload_windows
        start, end = aware(shift['start']), aware(shift['end'])
        if (workload_windows(start, end, rule, self.zone.key, self.data['organisation']['week_start']) != {(lo, hi)}
                or not policy_applies(self.data, maximum, pid, shift, start, end)
                or not workload_matches(self.data, maximum, pid, shift, start, end)):
            return None
        return 1 if rule['kind'] == 'max_duties' else (end - start) / timedelta(hours=1)

    def _under(self, policy, pid, a, b, amount, possible, credits, limit):
        from .quotas import InvalidQuotaPresence
        from .validation import exception_for
        binding = [row for row in limit if not exception_for(self.data, row[0], pid, row[1], row[2])]
        if not binding:
            return None
        everything = len(binding) == len(limit) and self._counts_everything(policy, pid, a, b, limit)
        if everything and len(limit) == 1 and not any((sid, pid) in self.capacity.kept for sid in credits):
            # The usual case, one period over the same work: the number answers, no session has to be read.
            return min(possible, limit[0][3]), self._facts(policy, a, b, amount, limit)
        inside, free = defaultdict(list), []
        for sid, credit in credits.items():
            shift = self.capacity.shifts[sid]
            try:
                period = next((n for n, (maximum, lo, hi, _) in enumerate(binding)
                               if overlaps(lo, hi, aware(shift['start']), aware(shift['end']))
                               and (used := self._credit(maximum, pid, shift, lo, hi)) is not None
                               and _within(credit, used)), None)
            except InvalidQuotaPresence:
                return None  # The check of that booking says so itself.
            if period is None:
                free.append(credit)
            else:
                inside[period].append((sid, credit))
        # Work that stays as booked keeps its credit, also where it is already above the maximum.
        caps = [max(cap, _value([credit for sid, credit in inside[n] if (sid, pid) in self.capacity.kept]))
                for n, (_, _, _, cap) in enumerate(binding)]
        reach = _value(free) + sum(min(cap, _value([c for _, c in inside[n]])) for n, cap in enumerate(caps))
        if possible + 1e-9 >= amount and reach + 1e-9 < amount:
            used = [row for n, row in enumerate(binding) if inside[n]]
        elif everything and not free and sum(caps) + 1e-9 < amount:
            used = limit  # More sessions or people would not help either.
        else:
            return None
        return min(possible, reach), self._facts(policy, a, b, amount, used)

    def _counts_everything(self, policy, pid, a, b, limit):
        """Whether all work the minimum could ever count is counted by this maximum too."""
        from .conditions import scope_applies
        from .finding_causes import session_prefill_scope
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
        key = id(policy), id(maximum), pid, a, b
        if key not in self.applies:
            scope = maximum['definition']['scope']
            first = a.astimezone(self.zone).date()
            last = (b - timedelta(microseconds=1)).astimezone(self.zone).date()
            days = [first + timedelta(days=n) for n in range((last - first).days + 1)]
            dated = ((not maximum.get('starts_on') or maximum['starts_on'] <= first.isoformat())
                     and (not maximum.get('ends_on') or last.isoformat() < maximum['ends_on']))
            self.applies[key] = dated and maximum.get('count_bucket') is None and (
                scope == policy['definition']['scope'] or not session_prefill_scope(scope) and all(
                    scope_applies(self.data, scope, pid, None, local_midnight(day, self.zone.key),
                                  local_midnight(day + timedelta(days=1), self.zone.key)) for day in days))
        return self.applies[key]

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

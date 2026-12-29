"""For whom, and on which days, a mandatory rest, hours or days-in-a-row limit holds.

One reading of the rules for all people, from the same copies and the same condition evaluator as the check. A person is
covered when every duty they can be given, of any duty type on any day, comes under a mandatory limit; several rules
together may do that (one for each rank). What only the duty itself can decide (its clinic, place, hours or date) is
never taken as cover: such a limit may miss some of the person's duties. Neither is a limit somebody never meets: one
their approved exception lifts, or several that each count some duty types only, where going from type to type stays
under all of them.
"""
from datetime import date, timedelta
import logging

from .conditions import (INHERITED_LEVEL, INTERNAL, OUTRANKED, OVERRIDDEN, SESSION_FIELDS, ScopeContextLimit, _line_values,
                         _source_points, absolute_values, active_rules, change_points, evaluate, has_session_lines, is_universal_scope,
                         outranking_source, rule_holds, safety_scope_inputs, scope_tree, selector_sources)
from .time import aware, local_midnight, zone_info
from packages.contracts.schemas import safety_rule

logger = logging.getLogger(__name__)

# What stands between a person and too much work: rest between duties, hours, and days in a row. Duty counts, weekends
# and fair shares steer a rota, but leave someone without a break.
WORK_LIMIT_KINDS = frozenset({'min_rest', 'rest_after_duty_run', 'max_hours', 'max_consecutive_days',
                              'max_consecutive_duty_days'})
ALWAYS = date(9999, 1, 1)  # An open end: "from today on".
LOOK_BACK = timedelta(days=31)
TYPES = 'assignment_type_ids'
_NEGATIVE = frozenset({'none', 'is_not', 'empty'})


def limits_work(rule):
    if rule['kind'] == 'block_quota':
        return rule['comparison'] == 'maximum' and rule['metric'].endswith('_hours')
    # Advice on days in a row is a run length with a longest run.
    return rule['kind'] in WORK_LIMIT_KINDS or rule['kind'] == 'run_length' and rule.get('maximum') is not None


RUNS = frozenset({'rest_after_duty_run', 'max_consecutive_days', 'max_consecutive_duty_days', 'run_length'})


def _share(rule):
    """The part of all time a limit lets somebody work: hours a day of 24. At 1 it stops nobody. A rest is asked for at
    every duty (0). Days in a row have no part of their own: two such limits side by side never end a run (1)."""
    if rule['kind'] == 'max_hours':
        return rule['hours'] / {'day': 24, 'week': 168}.get(rule['window'], 24 * rule.get('window_days', 7))
    if rule['kind'] == 'block_quota':
        days = {'calendar_week': 7, 'calendar_month': 28}.get(rule.get('window_alignment')) or rule.get('window_days')
        if not days:  # one block, with both its dates; a repeating quota has a window and may have no end
            days = (_day(rule['ends_on']) - _day(rule['starts_on'])).days
        return rule['amount'] / (24 * days)
    return 1 if rule['kind'] in RUNS else 0


def _day(value):
    return date.fromisoformat(str(value))


def _block(rule, first, week_start):
    """The week, month or fixed block a day lies in, as a function of the day; None where a limit has none."""
    alignment, days = rule.get('window_alignment', 'rolling'), rule.get('window_days')
    if rule['kind'] == 'max_hours':
        alignment = 'calendar_week' if rule['window'] == 'week' else 'rolling'
    if alignment == 'rolling':
        if rule['kind'] == 'max_hours' or days:
            return None
        whole = _day(rule['starts_on']), _day(rule['ends_on'])
        return lambda day: whole
    if alignment == 'calendar_month':
        return lambda day: (day.replace(day=1), date(day.year + day.month // 12, day.month % 12 + 1, 1))
    size = 7 if alignment == 'calendar_week' else days
    anchor = None if alignment == 'calendar_week' else _day(rule.get('window_anchor_on') or (first if rule.get('repeat') else rule['starts_on']))

    def block(day):
        start = day - timedelta(days=(day.weekday() - week_start if anchor is None else (day - anchor).days) % size)
        return start, start + timedelta(days=size)
    return block


def _within(rule, first, week_start):
    """Whether somebody can pass a limit that counts their work only on [begin, stop), each None for "all along": asked for
    the days [lo, hi). None for a rest or a day's hours, which every single day decides. It is asked where a person comes
    under a limit or leaves it while they go on working, as with a change of rank: the work before and after is not in it."""
    kind = rule['kind']
    if kind in RUNS - {'rest_after_duty_run'}:
        return lambda begin, stop, lo, hi: begin is None or stop is None or (stop - begin).days > rule['maximum']
    if kind not in ('max_hours', 'block_quota') or rule.get('window') == 'day':
        return None
    amount, block = rule['hours' if kind == 'max_hours' else 'amount'], _block(rule, first, week_start)

    def passes(begin, stop, lo, hi):
        if block is None:
            return begin is None or stop is None or amount < 24 * min(rule.get('window_days', 7), (stop - begin).days)
        for edge in (begin, stop and stop - timedelta(days=1)):
            if edge is not None:
                a, b = block(edge)
                a, b = max(a, begin or a), min(b, stop or b)
                if a < hi and lo < b and amount >= 24 * (b - a).days:
                    return False
        return True
    return passes


def _pieces(copy, first, last, week_start):
    """The days a limit is in force, [first, last), as (from, to, its share there; None where it may never be met). Hours,
    rest and days in a row count the work before and after those days too. A quota counts only what lies in force, so the
    part of a week, month or block that its dates cut off is measured by its own length."""
    rule = copy['definition']['rule']
    length = (last - first).days if first and last else None
    share = _share(rule)
    if length is not None and length <= 0:
        return []
    if rule['kind'] == 'max_consecutive_duty_days' and length is not None and length <= rule['maximum']:
        share = None
    if rule['kind'] != 'block_quota':
        return [(first, last, share)]
    if rule.get('window_alignment', 'rolling') == 'rolling':
        needed = rule.get('window_days') or (_day(rule['ends_on']) - _day(rule['starts_on'])).days
        return [(first, last, share if length is None or length >= needed else None)]
    block = _block(rule, first, week_start)

    def part(a, b):
        cut = rule['amount'] / (24 * (b - a).days)
        return a, b, cut if cut < 1 else None
    found, start, stop = [], *block(first)
    if start < first:
        end = min(stop, last) if last else stop
        found.append(part(first, end))
        first = end
    if last and first < last and (tail := block(last - timedelta(days=1)))[1] > last:
        found.append(part(tail[0], last))
        last = tail[0]
    return [*found, *([(first, last, share)] if last is None or first < last else [])]


def attempted(count):
    """What the count gives, or None where it failed: it stands beside a run or a page, and must never stop either."""
    try:
        return count()
    except Exception as error:
        from .solver_control import Cancelled, TimeLimit  # the solver's library, which the pages never load
        if isinstance(error, (Cancelled, TimeLimit)):
            raise
        logger.exception('work_limits_not_counted')
        return None


def _chooses_duties(scope):
    """The scope's own fields leave some clinics, places, days or hours out."""
    return (any(scope.get(key) for key in ('service_id', 'service_ids', 'location_id'))
            or scope.get('weekdays') is not None and len(set(scope['weekdays'])) != 7
            or (scope.get('start_time') or '00:00') != '00:00' or (scope.get('end_time') or '24:00') != '24:00')


def _looks_at_duty(scope):
    return (_chooses_duties(scope) or bool(scope.get('assignment_type_id'))
            or has_session_lines(scope_tree(scope), SESSION_FIELDS | INTERNAL | {'capability_ids'}))


class _Limit:
    """One copy of a rule, with what it leaves open read once."""

    def __init__(self, copy, first, last, share, week_start, zone, policies, cache, *, cross_department=False):
        from .validation import named_people
        rule, scope = copy['definition']['rule'], copy['definition']['scope']
        self.starts, self.ends = (local_midnight(str(day), zone) if day else None for day in (first, last))
        self.mandatory = copy['definition']['severity'] == 'mandatory'
        self.cross_department = cross_department
        self.department_id = copy['department_id']
        self.rule = rule
        self.scope, self.tree, self.named = scope, scope_tree(scope), named_people(scope)
        # Every duty in its scope counts: no overtime, participation or fixed schedule is left out.
        counts_all = not (rule.get('include_overtime') is False or rule.get('overtime', 'include') != 'include'
                          or rule.get('participation') or rule.get('exclude_fixed_schedule'))
        # "Hours off after a run" asks for nothing while the run goes on: no one is sure to meet it.
        self.whole = (counts_all and not _chooses_duties(scope) and rule['kind'] != 'rest_after_duty_run'
                      and share is not None)
        self.share = 1 if share is None else share
        self.within = _within(rule, first, week_start)
        types = [set(values) for values in (rule.get(TYPES), [scope.get('assignment_type_id')]) if values and values != [None]]
        self.types = set.intersection(*types) if types else None
        self.typed = self.types is not None or has_session_lines(self.tree, {TYPES})
        self.sources = selector_sources(policies, self.tree, cache)
        self.key = copy['id'], (copy.get('template_line') or {}).get('id')
        self.takes_over = (self.mandatory and counts_all and not rule.get(TYPES)
                           and not has_session_lines(self.tree, {INHERITED_LEVEL}))
        self.everyone = self.whole and not self.typed and is_universal_scope(scope)
        self.id, self.revision, self.waivable = copy['id'], copy['revision'], bool(
            copy['definition'].get('exception_allowed')) and not safety_rule(copy['definition'])
        self.waived = {}  # person: the dates their approved exceptions lift this limit
        self.each_day = rule['kind'] == 'max_hours' and rule['window'] == 'day'

    def on(self, lo, hi):
        return (self.starts is None or self.starts <= lo) and (self.ends is None or hi <= self.ends)

    def lifted(self, person_id, lo, hi):
        """Whether an approved exception reaches into [lo, hi). The check needs one to span the whole week or run, so the
        limit may still hold there; one for each day is gone."""
        return any(a < hi and lo < b for a, b in self.waived.get(person_id, ()))


def _in_force(copy):
    """The days on which a copy holds, by its own dates and, for a quota, those of its block."""
    own = copy['definition']['rule'] if copy['definition']['rule']['kind'] == 'block_quota' else {}
    first, last = ([_day(row[key]) for row in (copy, own) if row.get(key)] for key in ('starts_on', 'ends_on'))
    return max(first, default=None), min(last, default=None)


def _tiled(limits, a, b):
    """Whether the limits' own days together leave no day of [a, b) out."""
    for limit in sorted(limits, key=lambda x: (x.starts is not None, x.starts)):
        if limit.starts is not None and limit.starts > a:
            return False
        if limit.ends is None or limit.ends >= b:
            return True
        a = max(a, limit.ends)
    return a >= b


class WorkLimits:
    """The limits of one department in [first, last), before anybody's records are read. `data`: a rule context whose
    `policies` are the check's copies (`active_rules`), with the approved `exceptions`."""

    def __init__(self, data, department_id, first, last=ALWAYS):
        self.policies, self.department_id, self.zone = data['policies'], department_id, data['organisation']['timezone']
        self.a, self.b = (local_midnight(str(day), self.zone) for day in (first, last))
        cache, week_start = {}, data['organisation'].get('week_start', 0)
        self.week_start = week_start
        from .validation import cross_department_workload_policy

        def owning_work(copy):
            return copy['department_id'] != department_id and cross_department_workload_policy(data, copy)

        found = []
        for copy in self.policies:
            cross = owning_work(copy)
            if (copy['status'] != 'active' or not copy.get('active', True)
                    or (copy['department_id'] != department_id and not cross)
                    or not limits_work(copy['definition']['rule'])
                    or (copy['definition']['rule']['kind'] not in RUNS and _share(copy['definition']['rule']) >= 1)):
                continue
            found.extend(_Limit(copy, *piece, week_start, self.zone, self.policies, cache,
                                cross_department=cross) for piece in _pieces(copy, *_in_force(copy), week_start))
        found = [x for x in found if (x.starts is None or x.starts < self.b) and (x.ends is None or x.ends > self.a)]
        self.limits = [x for x in found if x.mandatory]
        self.advised = any(not x.mandatory for x in found)
        for row in data.get('exceptions') or ():
            for limit in self.limits if row['status'] == 'approved' else ():
                if limit.waivable and (limit.id, limit.revision) == (row['policy_id'], row['policy_revision']):
                    a, b = (local_midnight(str(row[field]), self.zone) for field in ('starts_on', 'ends_on'))
                    if a < self.b and self.a < b:
                        limit.waived.setdefault(row['person_id'], []).append((a, b))
        # A cross-department rule is conditional on the person's owning-department work. It can never answer coverage for
        # everybody in this department just because its scope is universal.
        self.everyone = _tiled([x for x in self.limits if x.everyone and not x.cross_department and not x.waived], self.a, self.b)
        found_by_key = {}
        for limit in found:
            found_by_key.setdefault(limit.key, []).append(limit)
        self.taking_over = {key: rows for key, rows in found_by_key.items() if all(row.takes_over for row in rows)}
        self.selectors = {}

    @property
    def needs_people(self):
        """Without a mandatory limit nobody has one; with one for everybody, every day, everybody does."""
        return bool(self.limits) and not self.everyone

    def result(self, people=0, without=0, partly=0):
        return {'mandatory': bool(self.limits), 'advised': self.advised, 'people': people, 'without': without,
                'partly': partly}

    def read(self, data, *, people=None, type_ids=None):
        """How many of these people have no mandatory limit (`without`), or one that may miss some of their days or
        duties (`partly`). `data`: the people's dated records; everybody in it unless `people` names them. `type_ids`:
        the duty types that count, else every one the department uses."""
        from .validation import index_person_rows, person_active_end
        if not self.needs_people:
            return self.result()
        # Private caches: the caller's own data never keeps what this reading found.
        self.data = data = {**data, 'policies': self.policies, '_line_index_cache': {}, '_person_dates_cache': {},
                            '_person_rows': index_person_rows(data)}
        if type_ids is None:
            type_ids = [row['id'] for row in data['types'].values()
                        if row['department_id'] == self.department_id and row.get('active', True)]
        points = {point for limit in self.limits for point in (limit.starts, limit.ends) if point}
        points |= _source_points([source for limit in self.limits for source in limit.sources], self.a, self.b, self.zone)
        counts = {'covered': 0, 'without': 0, 'partly': 0}
        for person_id in data['people'] if people is None else people:
            end = person_active_end(data['people'].get(person_id), self.b, self.zone)
            if end is not None and end > self.a and (state := self._person(person_id, end, points, type_ids)):
                counts[state] += 1
        return self.result(sum(counts.values()), counts['without'], counts['partly'])

    def _person(self, person_id, end, rule_points, type_ids):
        from .validation import department_memberships
        mine = [limit for limit in self.limits if limit.named is None or person_id in limit.named]
        cross = [limit for limit in mine if limit.cross_department]
        if cross and not any(self._cross_department_work(limit, person_id, self.a, self.b) for limit in cross):
            mine = [limit for limit in mine if not limit.cross_department]
            if not mine:
                return None
        before = self.a - LOOK_BACK  # a change shortly before these days leaves the first of them a shorter period
        points = {self.a, *change_points(self.data, person_id, before, end), *(p for p in rule_points if before < p < end)}
        if cross:
            # A cross-department anchor is evaluated against the applicable counting window. Existing duties provide
            # the finite set of possible dates and windows, including the weekly boundaries used by max-hours rules.
            from .validation import workload_windows
            for shift in self.data.get('shifts', ()):
                if shift.get('cancelled'):
                    continue
                start, stop = aware(shift['start']), aware(shift['end'])
                window_end = min(end, self.b)
                if stop <= self.a or start >= window_end:
                    continue
                points.update(local_midnight(str(moment.astimezone(zone_info(self.zone)).date()), self.zone)
                              for moment in (start, stop) if self.a < moment < end)
                for limit in cross:
                    if limit.rule.get('window') in {'day', 'week', 'rolling'}:
                        points.update(edge for window in workload_windows(start, stop, limit.rule, self.zone, self.week_start)
                                      for edge in window)
        if self.data.get('_current_safety_scope_inputs'):
            # A safety rule reads today's dates of a cohort, programme or rotation, not those the draft was made with.
            live = safety_scope_inputs(self.data, {'_current_safety_scope': True})
            points.update(change_points(live, person_id, before, end))
        points.update(p for limit in mine for span in limit.waived.get(person_id, ()) for p in span if self.a < p < end)
        points = sorted(points)
        # Without a current rank here every duty is already a must-fix.
        spans = [(lo, hi, bool(department_memberships(self.data, person_id, self.department_id, lo, hi)), {})
                 for lo, hi in zip(points, [*points[1:], end])]
        under, zone = {}, zone_info(self.zone)

        def is_under(limit, type_id, at):
            """Whether the limit counts this person's work there; None where they do not work here or it is not in force."""
            lo, hi, ranked, held = spans[at]
            if not ranked or not limit.on(lo, hi):
                return None
            key = id(limit), type_id, at
            if key not in under:
                under[key] = self._holds(limit, person_id, type_id, lo, hi, True, held)
            return under[key]

        def lasts(limit, type_id, at):
            """Whether the limit counts long enough around these days to be passed on them."""
            if limit.within is None:
                return True
            first, last = at, at
            while first and is_under(limit, type_id, first - 1):
                first -= 1
            while last + 1 < len(spans) and is_under(limit, type_id, last + 1):
                last += 1
            begin = spans[first][0] if first and is_under(limit, type_id, first - 1) is False else None
            stop = spans[last][1] if last + 1 < len(spans) and is_under(limit, type_id, last + 1) is False else None
            if begin is None and stop is None:
                return True
            return limit.within(*(moment and moment.astimezone(zone).date() for moment in (begin, stop, *spans[at][:2])))
        seen = some = missed = False
        for at, (lo, hi, ranked, held) in enumerate(spans):
            if lo < self.a or not ranked:
                continue
            seen = True
            now = [limit for limit in mine if limit.on(lo, hi)]
            plain, typed = ([limit for limit in now if limit.typed == by_type] for by_type in (False, True))

            def holding(limits, type_id, surely):
                return (limit for limit in limits if (limit.whole or not surely)
                        and not (limit.lifted(person_id, lo, hi) and (surely or limit.each_day))
                        and self._holds(limit, person_id, type_id, lo, hi, surely, held)
                        and (not surely or lasts(limit, type_id, at)))

            def holds(limits, type_id, surely):
                return next(holding(limits, type_id, surely), None) is not None
            covered = holds(plain, None, True) or bool(typed and type_ids) and _together(
                [list(holding(typed, t, True)) for t in type_ids])
            missed |= not covered
            some = some or covered or holds(plain, None, False) or any(holds(typed, t, False) for t in type_ids)
            if some and missed:
                return 'partly'
        return ('covered' if some else 'without') if seen else None

    def _cross_department_work(self, limit, person_id, lo, hi):
        """Whether this person has owning-department work in a window that can count against this duty window."""
        from .validation import type_department, workload_windows

        rule = limit.rule
        if rule.get('window') in {'day', 'week', 'rolling'}:
            # An open-ended WorkLimits read can extend to year 9999. Derive finite windows from the dated duties in
            # that case instead of materialising millions of empty calendar weeks.
            if hi - lo > timedelta(days=366):
                windows = {window for shift in self.data.get('shifts', ())
                           if not shift.get('cancelled')
                           for window in workload_windows(aware(shift['start']), aware(shift['end']),
                                                         rule, self.zone, self.week_start)
                           if window[1] > lo and window[0] < hi}
            else:
                windows = workload_windows(lo, hi, rule, self.zone, self.week_start)
        else:
            windows = ((lo, hi),)
        count_by_start = limit.rule.get('kind') == 'max_duties'
        return any(type_department(self.data, shift) == limit.department_id
                   and any(row['person_id'] == person_id for row in shift.get('participants', ()))
                   and any((a <= aware(shift['start']) < b if count_by_start else
                            aware(shift['end']) > a and aware(shift['start']) < b) for a, b in windows)
                   for shift in self.data.get('shifts', ()) if not shift.get('cancelled'))

    def _holds(self, limit, person_id, type_id, lo, hi, surely, held):
        """Whether the limit holds for the person throughout [lo, hi): `surely`, whatever the duty (of this type); else
        on some duty."""
        from .validation import categories_for, category_scope_ids, person_scope_ids, scope_intervals_exist
        if limit.cross_department:
            if not self._cross_department_work(limit, person_id, lo, hi):
                return False
        scope = limit.scope
        if limit.types is not None and type_id not in limit.types:
            return False
        data = safety_scope_inputs(self.data, scope)
        if (person_scope_ids(scope) and person_id not in person_scope_ids(scope)
                or category_scope_ids(scope) and not {*category_scope_ids(scope)} & categories_for(data, person_id, lo, hi)
                or not all(scope_intervals_exist(data, {key: scope[key]}, person_id, lo, hi)
                           for key in ('programme_id', 'rotation_type_id') if scope.get(key))):
            return False
        if limit.tree is None:
            return True
        if id(data) not in held:
            held[id(data)] = data, rule_holds(data, person_id, None, lo, hi)  # with its data, or the id could be another's

        def line_holds(line, value):
            return self._line(line, value, data, limit, person_id, type_id, lo, hi, surely)
        return evaluate(limit.tree, held[id(data)][1], match_line=line_holds)

    def _line(self, line, holds, data, limit, person_id, type_id, lo, hi, surely):
        field = line['field']
        if field == TYPES:
            return _line_values(line, lambda *_: {type_id})[0]
        if field in SESSION_FIELDS or field == 'roles' and 'generation_role_bindings' not in data:
            return not surely
        if field == 'capability_ids':
            # A skill granted for one clinic counts on that clinic's duties only.
            everywhere = surely != (line.get('op', 'any') in _NEGATIVE)
            held = self._skills(data, person_id, lo, hi, everywhere)
            return _line_values(line, lambda *_: held)[0]
        if field in {OUTRANKED, OVERRIDDEN}:
            line = self._without(line, limit, person_id, lo, hi, surely)
            if not line['values']:
                return True
        try:
            return _line_values(line, holds)[0]
        except ScopeContextLimit:
            return not surely

    def _skills(self, data, person_id, lo, hi, everywhere):
        from .validation import person_rows, valid_dates
        return {grant['capability_id'] for grant in person_rows(data, 'grants', person_id)
                if not grant.get('revoked') and grant['department_id'] == self.department_id
                and not (everywhere and grant.get('service_id')) and valid_dates(grant, lo, hi, self.zone)
                and valid_dates(data['capabilities'].get(grant['capability_id'], {'active': False}), lo, hi, self.zone)}

    def _without(self, line, limit, person_id, lo, hi, surely):
        """The line without the narrower rules that leave this limit in place: `surely`, those that take some duties over
        with a mandatory limit as good, and that together with this one still end; else all that look at the duty."""
        known = self.selectors.get(id(line))
        if known is None:
            sources = selector_sources(self.policies, {'match': 'all', 'conditions': [line]}, self.data['_line_index_cache'])
            overridden, by_duty = line['field'] == OVERRIDDEN, {}
            for value in absolute_values(line) or ():
                found = [x for x in sources if (x['id'] == value if overridden else x.get('key') == outranking_source(value)[0])]
                if any(_looks_at_duty(x['definition']['scope']) for x in found):
                    by_duty[value] = (value, None) if overridden else (found[0].get('policy_id'), found[0].get('id'))
            known = self.selectors[id(line)] = line, by_duty  # with its line, or the id could be another's
        dropped = set(known[1])
        if surely:
            over = {value: self.taking_over[key] for value, key in known[1].items() if key in self.taking_over
                    and not any(row.lifted(person_id, lo, hi) for row in self.taking_over[key])}
            shares = limit.share + sum(max(row.share for row in rows) for rows in over.values())
            dropped = set(over) if shares < 1 else set()
        return {**line, 'values': [value for value in absolute_values(line) or () if value not in dropped]} if dropped else line


def _together(by_type):
    """Whether these limits, those that hold for each duty type, end the work of somebody who goes from type to type: one
    of them counts every type, or the time they allow side by side leaves some."""
    if not all(by_type):
        return False
    if set.intersection(*({id(limit) for limit in limits} for limits in by_type)):
        return True
    chosen = {id(limit): limit.share for limit in (min(limits, key=lambda x: x.share) for limits in by_type)}
    return sum(chosen.values()) < 1


def rota_work_limits(data):
    """The limits over a rota as its duties are placed in `data`: its own people, its duty types and every day of it. None
    where they could not be counted."""
    return attempted(lambda: _rota_work_limits(data))


def _rota_work_limits(data):
    period, focus = data['workspace'], set(data['focus_ids'])
    shifts = [shift for shift in data['shifts'] if shift['id'] in focus and not shift.get('cancelled')]
    policies = data.get('_active_policies')
    if policies is None:
        policies = active_rules(data['policies'], context=data)
    data = {**data, 'policies': policies}
    return WorkLimits(data, period['department_id'], period['starts_on'], period['ends_on']).read(
        data, people={row['person_id'] for shift in shifts for row in shift['participants']},
        type_ids={shift['assignment_type_id'] for shift in shifts})

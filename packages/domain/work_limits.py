"""For whom, and on which days, a mandatory rest, hours or days-in-a-row limit holds.

One reading of the rules for all people, from the same copies and the same condition evaluator as the check. A person is
covered when every duty they can be given, of any duty type on any day, comes under a mandatory limit; several rules
together may do that (one for each rank). What only the duty itself can decide (its clinic, place, hours or date) is
never taken as cover: such a limit may miss some of the person's duties.
"""
from datetime import date

from .conditions import (INHERITED_LEVEL, INTERNAL, OUTRANKED, OVERRIDDEN, SESSION_FIELDS, ScopeContextLimit, _line_values,
                         _source_points, absolute_values, active_rules, change_points, evaluate, has_session_lines, is_universal_scope,
                         outranking_source, rule_holds, safety_scope_inputs, scope_tree, selector_sources)
from .time import local_midnight

# What stands between a person and too much work: rest between duties, hours, and days in a row. Duty counts, weekends
# and fair shares steer a rota, but leave someone without a break.
WORK_LIMIT_KINDS = frozenset({'min_rest', 'rest_after_duty_run', 'max_hours', 'max_consecutive_days',
                              'max_consecutive_duty_days'})
ALWAYS = date(9999, 1, 1)  # An open end: "from today on".
TYPES = 'assignment_type_ids'
_NEGATIVE = frozenset({'none', 'is_not', 'empty'})


def limits_work(rule):
    if rule['kind'] == 'block_quota':
        return rule['comparison'] == 'maximum' and rule['metric'].endswith('_hours')
    # Advice on days in a row is a run length with a longest run.
    return rule['kind'] in WORK_LIMIT_KINDS or rule['kind'] == 'run_length' and rule.get('maximum') is not None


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

    def __init__(self, copy, zone, policies, cache):
        from .validation import named_people
        rule, scope = copy['definition']['rule'], copy['definition']['scope']
        own = rule if rule['kind'] == 'block_quota' else {}
        first = max((str(day) for day in (copy.get('starts_on'), own.get('starts_on')) if day), default=None)
        last = min((str(day) for day in (copy.get('ends_on'), own.get('ends_on')) if day), default=None)
        self.starts, self.ends = (local_midnight(day, zone) if day else None for day in (first, last))
        self.mandatory = copy['definition']['severity'] == 'mandatory'
        self.scope, self.tree, self.named = scope, scope_tree(scope), named_people(scope)
        # Every duty in its scope counts: no overtime, participation or fixed schedule is left out.
        counts_all = not (rule.get('include_overtime') is False or rule.get('overtime', 'include') != 'include'
                          or rule.get('participation') or rule.get('exclude_fixed_schedule'))
        self.whole = counts_all and not _chooses_duties(scope)
        types = [set(values) for values in (rule.get(TYPES), [scope.get('assignment_type_id')]) if values and values != [None]]
        self.types = set.intersection(*types) if types else None
        self.typed = self.types is not None or has_session_lines(self.tree, {TYPES})
        self.sources = selector_sources(policies, self.tree, cache)
        self.key = copy['id'], (copy.get('template_line') or {}).get('id')
        self.takes_over = (self.mandatory and counts_all and not rule.get(TYPES)
                           and not has_session_lines(self.tree, {INHERITED_LEVEL}))
        self.everyone = self.whole and not self.typed and is_universal_scope(scope)

    def on(self, lo, hi):
        return (self.starts is None or self.starts <= lo) and (self.ends is None or hi <= self.ends)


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
    `policies` are the check's copies (`active_rules`)."""

    def __init__(self, data, department_id, first, last=ALWAYS):
        self.policies, self.department_id, self.zone = data['policies'], department_id, data['organisation']['timezone']
        self.a, self.b = (local_midnight(str(day), self.zone) for day in (first, last))
        cache = {}
        found = [_Limit(copy, self.zone, self.policies, cache) for copy in self.policies
                 if copy['department_id'] == department_id and copy['status'] == 'active' and copy.get('active', True)
                 and limits_work(copy['definition']['rule'])]
        found = [x for x in found if (x.starts is None or x.starts < self.b) and (x.ends is None or x.ends > self.a)]
        self.limits = [x for x in found if x.mandatory]
        self.advised = any(not x.mandatory for x in found)
        self.everyone = _tiled([x for x in self.limits if x.everyone], self.a, self.b)
        self.taking_over = {x.key for x in found if x.takes_over} - {x.key for x in found if not x.takes_over}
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
        points = sorted({*change_points(self.data, person_id, self.a, end), *(p for p in rule_points if self.a < p < end)})
        seen = some = missed = False
        for lo, hi in zip(points, [*points[1:], end]):
            # Without a current rank here every duty is already a must-fix.
            if not department_memberships(self.data, person_id, self.department_id, lo, hi):
                continue
            seen, held = True, {}
            now = [limit for limit in mine if limit.on(lo, hi)]
            plain, typed = ([limit for limit in now if limit.typed == by_type] for by_type in (False, True))

            def holds(limits, type_id, surely):
                return any((limit.whole or not surely) and self._holds(limit, person_id, type_id, lo, hi, surely, held)
                           for limit in limits)
            covered = holds(plain, None, True) or bool(typed and type_ids) and all(holds(typed, t, True) for t in type_ids)
            missed |= not covered
            some = some or covered or holds(plain, None, False) or any(holds(typed, t, False) for t in type_ids)
            if some and missed:
                return 'partly'
        return ('covered' if some else 'without') if seen else None

    def _holds(self, limit, person_id, type_id, lo, hi, surely, held):
        """Whether the limit holds for the person throughout [lo, hi): `surely`, whatever the duty (of this type); else
        on some duty."""
        from .validation import categories_for, category_scope_ids, person_scope_ids, scope_intervals_exist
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
            return self._line(line, value, data, person_id, type_id, lo, hi, surely)
        return evaluate(limit.tree, held[id(data)][1], match_line=line_holds)

    def _line(self, line, holds, data, person_id, type_id, lo, hi, surely):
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
        if field in INTERNAL:
            answer, line = self._selector(line)[0 if surely else 1]
            if answer is not None:
                return answer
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

    def _selector(self, line):
        """How a line that looks at other rules is read ((answer, line) `surely`, then on some duty): a source that
        takes the duty over with its own mandatory limit leaves nobody without one."""
        known = self.selectors.get(id(line))
        if known is not None:
            return known[1]
        field, values = line['field'], list(absolute_values(line) or [])
        sources = selector_sources(self.policies, {'match': 'all', 'conditions': [line]}, self.data['_line_index_cache'])
        by_duty = any(_looks_at_duty(source['definition']['scope']) for source in sources)
        if field == INHERITED_LEVEL:
            answer = ((False, line), (True, line)) if by_duty else ((None, line), (None, line))
        elif field in {OUTRANKED, OVERRIDDEN}:
            def found(value):
                if field == OVERRIDDEN:
                    return [source for source in sources if source['id'] == value]
                return [source for source in sources if source.get('key') == outranking_source(value)[0]]

            def key(value):
                return ((source := next(iter(found(value)), None)) and (source.get('policy_id'), source.get('id'))
                        if field == OUTRANKED else (value, None))
            left = ([value for value in values if key(value) not in self.taking_over],
                    [value for value in values if not any(_looks_at_duty(x['definition']['scope']) for x in found(value))])
            answer = tuple((None if some else True, {**line, 'values': some}) for some in left)
        else:
            answer = (None, line), (None, line)
        self.selectors[id(line)] = line, answer
        return answer


def rota_work_limits(data):
    """The limits over a rota as its duties are placed in `data`: its own people, its duty types and every day of it."""
    period, focus = data['workspace'], set(data['focus_ids'])
    shifts = [shift for shift in data['shifts'] if shift['id'] in focus and not shift.get('cancelled')]
    policies = data.get('_active_policies')
    if policies is None:
        policies = active_rules(data['policies'], context=data)
    data = {**data, 'policies': policies}
    return WorkLimits(data, period['department_id'], period['starts_on'], period['ends_on']).read(
        data, people={row['person_id'] for shift in shifts for row in shift['participants']},
        type_ids={shift['assignment_type_id'] for shift in shifts})

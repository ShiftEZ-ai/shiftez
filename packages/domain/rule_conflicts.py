"""Staffing lines no session can meet together: "at least 3" beside "at most 2".

A warning for the people who write rules: checks, precedence and schedules never read it. These lines never replace one
another, so all their numbers hold. Said once for each line that needs people, with every line that allows fewer, and only
when the lines themselves prove it: everyone the first line counts is counted by the second, every session of one is a
session of the other, and both apply at the same moment of a real day. What cannot be decided (pooled or conditional
counts, ordered groups, count each) is left unsaid.
"""
import json
from datetime import date, datetime, time, timedelta
from functools import lru_cache
from zoneinfo import ZoneInfo

from .conditions import absolute_values, conditions_match, effective_severity

DAY_FIELDS = frozenset({'date', 'date_set_ids'})
# How far ahead a day on which both lines apply is looked for: past every yearly date. Without dates in Where, one week.
HORIZON_DAYS = 731
NAMED_LINES = 6  # of one number in a sentence; the data names them all
MAXIMUM_OF = {'minimum_cover': 'maximum_participants', 'team_lead_requirement': 'team_lead_requirement'}


def _choice(line):
    """(field, any/none/all, values) of a line that lists choices; None: another comparison."""
    values, op = absolute_values(line), {'is': 'any', 'is_not': 'none'}.get(line.get('op', 'any'), line.get('op', 'any'))
    if op not in ('any', 'none', 'all') or not values or line['field'] in DAY_FIELDS or line.get('count') == 'each':
        return None
    values = values if isinstance(values, list) else [values]
    return line['field'], op, frozenset(str(v).lower() if line['field'] == 'tags' else v for v in values)


def _parts(tree):
    """(the conditions that select a session, its day conditions), both required; None: they cannot be separated."""
    if not tree or not tree.get('conditions'):
        return [], []
    if tree.get('match', 'all') != 'all' and len(tree['conditions']) > 1:
        return None if _names_day(tree) else ([tree], [])
    days = [c for c in tree['conditions'] if c.get('field') in DAY_FIELDS]
    rest = [c for c in tree['conditions'] if c.get('field') not in DAY_FIELDS]
    return None if any(_names_day(c) for c in rest) else (rest, days)


def _names_day(tree):
    return tree.get('field') in DAY_FIELDS or any(_names_day(c) for c in tree.get('conditions') or ())


def _counts_each(tree):
    return bool(tree) and (tree.get('count') == 'each' or any(_counts_each(c) for c in tree.get('conditions') or ()))


def _minutes(clock):
    return int(clock[:2]) * 60 + int(clock[3:])


def _hours(line, day):
    """Minutes of this local day in the line's days and hours; a window past midnight belongs to the day it starts."""
    start, end = _minutes(line.get('start_time') or '00:00'), _minutes(line.get('end_time') or '24:00')
    weekdays = line.get('weekdays') or range(7)
    spans = [(start, end if start < end else 1440)] if day.weekday() in weekdays else []
    if start >= end and (day - timedelta(days=1)).weekday() in weekdays:
        spans.append((0, end))
    return spans


def _day(value):
    return date.fromisoformat(str(value)) if value else None


class _Rule:
    """One rule's lines with what each comparison needs, read once."""

    def __init__(self, policy, data, today):
        from .rule_lines import _entry, _settings, _slot, when
        # Its own top level: the evaluator keeps its caches there, and the caller's snapshot is only read.
        self.data, self.today, self.rule = {**data}, today, policy['definition']['rule']
        self.lines, self.memo, self.trees, self.proven = self.rule.get('lines') or [], {}, {}, {}
        entry = _entry(self.rule)
        self.slots = [{key: _slot(entry, key, self.rule, line, list(line['numbers'])) for key in line.get('numbers') or {}
                       if key in entry['numbers']} for line in self.lines]
        self.settings = [_settings(self.rule, line) for line in self.lines]
        self.parts = [_parts(line.get('where')) for line in self.lines]
        self.who = [self.one(line.get('who')) for line in self.lines]
        self.where = [parts and self.one({'match': 'all', 'conditions': parts[0]}) for parts in self.parts]
        rows = [when(self.rule, line) for line in self.lines]
        self.starts = [max(filter(None, (_day(start), _day(policy.get('starts_on')))), default=None) for start, _ in rows]
        self.ends = [min(filter(None, (_day(end), _day(policy.get('ends_on')))), default=None) for _, end in rows]
        # Lines alike in all but their numbers: whether two lines meet is answered once for all of them.
        self.alike, self.met = [json.dumps([id(self.who[n]), self.parts[n] and id(self.where[n]), self.parts[n] and self.parts[n][1],
                                            sorted(line.get('weekdays') or ()), line.get('start_time'), line.get('end_time'),
                                            self.starts[n], self.ends[n]], sort_keys=True, default=str) for n, line in enumerate(self.lines)], {}

    def above(self, place):
        found, places = set(), self.data.get('locations') or {}
        while place and place not in found:
            found.add(place)
            place = (places.get(place) or {}).get('parent_id')
        return found

    def one(self, tree):
        """The same object for the same conditions, so in a rule of many lines each two are compared once. None: everything."""
        if not tree or not tree.get('conditions', True):
            return None
        if 'conditions' not in tree:
            return self.trees.setdefault(json.dumps(tree, sort_keys=True, default=str), tree)
        either, children = tree.get('match', 'all') == 'any', [self.one(child) for child in tree['conditions']]
        if either and None in children or not any(children):
            return None
        children = [child for child in children if child]
        return self.trees.setdefault((either, *map(id, children)), {'match': 'any' if either else 'all', 'conditions': children})

    def implies(self, left, right):
        """Whether whatever matches `left` surely matches `right` (False: not proven). Both come from `one`."""
        if left is right or right is None:
            return True
        if left is None:
            return False
        key = id(left), id(right)
        if key not in self.proven:
            self.proven[key] = self._implies(left, right)
        return self.proven[key]

    def _implies(self, left, right):
        if 'conditions' in right and right.get('match', 'all') == 'all':
            return all(self.implies(left, child) for child in right['conditions'])
        if 'conditions' in left and left.get('match', 'all') == 'any':
            return all(self.implies(child, right) for child in left['conditions'])
        if 'conditions' in right:
            return any(self.implies(left, child) for child in right['conditions']) or (
                'conditions' in left and any(self.implies(child, right) for child in left['conditions']))
        if 'conditions' in left:
            return any(self.implies(child, right) for child in left['conditions'])
        a, b = _choice(left), _choice(right)
        if a is None or b is None or a[0] != b[0]:
            return False
        (field, op, values), (_, other_op, others) = a, b
        if op == 'any' and other_op == 'any':
            return values <= others or field == 'location_ids' and all(self.above(place) & others for place in values)
        if op == 'any' and other_op == 'none':
            return field == 'assignment_type_ids' and not values & others  # a session has one duty type
        if op == 'any':
            return len(values) == 1 and others == values
        if op == 'none':
            return other_op == 'none' and others <= values
        return bool(values & others) if other_op == 'any' else other_op == 'all' and others <= values

    def on_day(self, n, day):
        """Whether a duty dated this day meets the line's day conditions, by the evaluator every check uses; None: not known."""
        lines = self.parts[n][1]
        if not lines:
            return True
        sets = self.data.get('date_sets') or {}
        if any(line['field'] == 'date_set_ids' and not {*(absolute_values(line) or ())} <= sets.keys() for line in lines):
            return None  # the days of a set are not known here
        key = n, day
        if key not in self.memo:
            try:
                noon = datetime.combine(day, time(12), ZoneInfo(self.data['organisation']['timezone']))
                duty = {'id': '', 'start': noon.isoformat(), 'end': (noon + timedelta(hours=1)).isoformat(), 'service_ids': [],
                        'location_id': None, 'assignment_type_id': None, 'participants': []}
                self.memo[key] = conditions_match(self.data, {'match': 'all', 'conditions': lines}, None, duty, None, None)
            except (KeyError, TypeError, ValueError, OverflowError):
                self.memo[key] = None
        return self.memo[key]

    def bound(self, n, key):
        """A plain head count of one session: (kind, people), or None. A minimum or maximum must hold; a target is wished for."""
        slot, number = self.slots[n].get(key), (self.lines[n].get('numbers') or {}).get(key) or {}
        if slot is None or slot['kind'] not in {*MAXIMUM_OF, *MAXIMUM_OF.values()} or number.get('value') is None:
            return None
        if key != 'target' and effective_severity(slot['kind'], number.get('level'), advisory_slot=slot['advisory']) != 'mandatory' or (
                _counts_each(self.lines[n].get('who')) or _counts_each(self.lines[n].get('where'))):
            return None
        own = self.settings[n].get(slot['kind']) or {}
        if own.get('aggregation', 'assignment') != 'assignment' or own.get('count_scope', 'duty') != 'duty' or any(
                own.get(name) for name in ('when_person_ids', 'when_conditions', 'credit_conditions', 'selection_order')):
            return None
        return slot['kind'], number['value'] + (own.get('overflow_maximum') or 0 if key == 'max' else 0)

    def chosen(self, *at):
        """{field: [(any/none/all, values)]} of the plain choices these lines make of a session, all of them required."""
        out = {}
        for line in (line for n in at for line in self.parts[n][0]):
            if 'conditions' not in line and (choice := _choice(line)):
                out.setdefault(choice[0], []).append(choice[1:])
        return out

    def somewhere(self, *at):
        """False when these lines together ask for two duty types or two separate places at once: no session is there to staff."""
        chosen = self.chosen(*at)
        meets = lambda held, field: all(bool(held & values) == (op != 'none') for op, values in chosen[field])
        types, places = chosen.get('assignment_type_ids', ()), self.data.get('locations') or {}
        return (not types or any(meets({kind}, 'assignment_type_ids') for kind in [*set().union(*(v for _, v in types)), None])) and (
            not any(op == 'any' for op, _ in chosen.get('location_ids', ())) or not places
            or any(meets(self.above(place), 'location_ids') for place in places))

    def day_together(self, k, n, unknown=False):
        """The first day from today on which a duty can be under both lines at the same moment; None: not proven. `unknown`: what
        a day counts as when a line's own days are not known here."""
        begins = max(filter(None, (self.starts[k], self.starts[n], self.today)))
        ahead = HORIZON_DAYS if self.parts[k][1] or self.parts[n][1] else 8  # a week, and the night into it
        until = min(filter(None, (self.ends[k], self.ends[n], begins + timedelta(days=ahead))))
        for offset in range((until - begins).days):
            day = begins + timedelta(days=offset)
            if any(max(a, c) < min(b, d) for a, b in _hours(self.lines[k], day) for c, d in _hours(self.lines[n], day)) and (
                    all(unknown if (held := self.on_day(at, day)) is None else held for at in (k, n))):
                return day
        return None

    def once(self, ask, k, n):
        key = ask.__name__, self.alike[k], self.alike[n]
        if key not in self.met:
            self.met[key] = ask(k, n)
        return self.met[key]

    def meet(self, k, n):
        """The first day on which a session of one line is a session of the other and everyone line k counts is counted by
        line n; None: not proven."""
        if None in (self.parts[k], self.parts[n]) or not self.implies(self.who[k], self.who[n]) or not (
                self.implies(self.where[k], self.where[n]) or self.implies(self.where[n], self.where[k])):
            return None
        return self.day_together(k, n) if self.somewhere(k) and self.somewhere(n) else None

    def may_meet(self, k, n):
        """Not proven to meet, yet a session could be under both lines (a clinic beside a duty type). Sessions of two
        clinics at once are not looked for."""
        if not self.implies(self.who[k], self.who[n]):
            return False
        if None in (self.parts[k], self.parts[n]):
            return True
        clinics = [values for op, values in self.chosen(k, n).get('service_ids', ()) if op == 'any']
        return (not clinics or bool(frozenset.intersection(*clinics))) and self.somewhere(k, n) and (
            self.day_together(k, n, unknown=True) is not None)


def _choices(rule, k, key, need, others, limits):
    """The numbers that settle it: raise every maximum in the way, or lower the one line that needs people. Each is offered
    only when nothing in the rule is left that may stand in the way of that number. Never "no maximum" or "no minimum":
    these lines all apply, so a number left out of one would hide the conflict and change nothing. A line cannot ask for
    nobody, so it is not lowered to 0."""
    named, lowest = {n for _, n in others}, others[0][0]
    left = [limit for limit, n, kind in limits if limit < need and n != k and n not in named
            and MAXIMUM_OF[rule.slots[k][key]['kind']] == kind and rule.once(rule.may_meet, k, n)]

    def changed(at, number, by):
        numbers = rule.lines[at]['numbers']
        was = numbers[number]['value']
        return {'line': at, 'number': number, 'from': was, 'to': was + by, 'numbers': {**numbers, number: {**numbers[number], 'value': was + by}}}
    out = []
    if not left:
        out.append({'kind': 'raise', 'lines': [changed(n, 'max', need - limit) for n, limit in sorted((n, limit) for limit, n in others)]})
    if lowest >= 1 and not any(limit < lowest for limit in left):
        out.append({'kind': 'lower', 'lines': [changed(k, key, lowest - need)]})
    return out


def _at_most(others, numbers):
    """"lines 12, 40 at most 2, line 41 at most 3": each number once, with its lines."""
    by = {}
    for limit, n in others:
        by.setdefault(limit, []).append(numbers[n])
    return ', '.join(f"line{'s' if len(at) > 1 else ''} {', '.join(map(str, at[:NAMED_LINES]))}"
                     + (f' and {len(at) - NAMED_LINES} more' if len(at) > NAMED_LINES else '') + f' at most {limit:g}'
                     for limit, at in by.items())


def cannot_be_met(policy, data, today, numbers=None):
    """[{line, number, need, others: [{line, limit}], first_day, later, message, choices}] in line order: each line that needs
    people (its `number`: min or target) once, with every line that allows fewer, the strictest first. A choice carries all
    the lines it changes: [{line, number, from, to, numbers}]. `later`: a line has yet to begin, so it is so only from
    `first_day` on, and the message says that day. `numbers`: how the message numbers the lines (None: 1, 2, 3 …). Reads only: `data` holds the time zone, places and date sets."""
    from .rule_lines import _entry
    rule, places = policy['definition']['rule'], data.get('locations') or {}
    kinds = {slot['kind'] for slots in (_entry(rule) or {'numbers': {}})['numbers'].values() for slot in slots}
    if not rule.get('on', True) or not kinds & {*MAXIMUM_OF.values()}:
        return []
    text = json.dumps(rule, sort_keys=True, default=str)
    known = {'organisation': data.get('organisation') or {}, 'locations': {ident: {'parent_id': place.get('parent_id')} for ident, place in places.items()},
             'date_sets': data.get('date_sets') if 'date_set_ids' in text else None}
    starts = _day(policy.get('starts_on'))  # one that is past is the same as none
    return json.loads(_answer(text, json.dumps([policy.get('department_id'), starts if starts and starts > today else None, policy.get('ends_on'), today, known, numbers],
                                               sort_keys=True, default=str)))


@lru_cache(maxsize=64)
def _answer(text, rest):
    """The answer to everything it depends on: the check, Needs attention and the explained view of one rule share it."""
    _, starts, ends, today, data, numbers = json.loads(rest)  # the department owns the answer (tenancy.py)
    rule, out = _Rule({'definition': {'rule': json.loads(text)}, 'starts_on': starts, 'ends_on': ends}, data, _day(today)), []
    numbers = numbers or [n + 1 for n in range(len(rule.lines))]
    on = [n for n in range(len(rule.lines)) if rule.ends[n] is None or rule.ends[n] > rule.today]
    limits = sorted((most[1], n, most[0]) for n in on if (most := rule.bound(n, 'max')))
    for k in on if limits else ():
        for key in ('min', 'target'):
            least = rule.bound(k, key)
            found = [(limit, n, day) for limit, n, kind in limits if limit < least[1] and n != k
                     and MAXIMUM_OF.get(least[0]) == kind and (day := rule.once(rule.meet, k, n))] if least else []
            if found:
                others, wants = [(limit, n) for limit, n, _ in found], 'at least' if key == 'min' else 'prefers'
                first = min(day for *_, day in found)
                later = all(any((rule.starts[x] or rule.today) > rule.today for x in (k, n)) for _, n, _ in found)
                since = f' from {first.day} {first:%b %Y}' if later else ''
                out.append({'line': k, 'number': key, 'need': least[1], 'others': [{'line': n, 'limit': limit} for limit, n in others],
                            'first_day': first.isoformat(), 'later': later,
                            'message': f'Cannot be met{since}: line {numbers[k]} {wants} {least[1]:g}; {_at_most(others, numbers)}',
                            'choices': _choices(rule, k, key, least[1], others, limits)})
                break
    return json.dumps(out)


def session_meets(policy, pair, data, shift):
    """Whether both lines hold for this session at the same moment, whoever works it."""
    from .rule_lines import scope_of, when
    from .time import aware, local_midnight
    from .validation import scope_intervals, session_matches, session_scope
    rule, zone, spans = policy['definition']['rule'], data['organisation']['timezone'], []
    for line in (rule['lines'][n] for n in pair):
        scope, dates = session_scope(scope_of(line)), when(rule, line)
        if not session_matches(data, scope, shift):
            return False
        a, b = aware(shift['start']), aware(shift['end'])
        for start in filter(None, (_day(dates[0]), _day(policy.get('starts_on')))):
            a = max(a, local_midnight(start, zone))
        for end in filter(None, (_day(dates[1]), _day(policy.get('ends_on')))):
            b = min(b, local_midnight(end, zone))
        spans.append(scope_intervals(data, scope, None, a, b) if a < b else [])
    return any(max(a, c) < min(b, d) for a, b in spans[0] for c, d in spans[1])

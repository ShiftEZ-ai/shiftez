"""Staffing lines no session can meet together, and lines no session can ever match.

A warning for the people who write rules: checks, precedence and schedules never read it. Only what the lines themselves
prove is said. Two staffing lines conflict when everyone the minimum counts is also counted by the maximum, every session
of one is a session of the other, both apply at the same moment of a real day, and the minimum is above the maximum.
Whatever cannot be decided (pooled or conditional counts, triggers, ordered groups, count each) is left unsaid.
"""
import json
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from packages.contracts.schemas import MAX_DUTY_DURATION_MINUTES

from .conditions import absolute_values, conditions_match

DAY_FIELDS = frozenset({'date', 'date_set_ids'})
# How far ahead a day on which both lines apply is looked for: past every weekday and yearly date.
HORIZON_DAYS = 731
# A duty dated on a day can still run this many days later.
DUTY_TAIL_DAYS = -(-MAX_DUTY_DURATION_MINUTES // 1440)
MAXIMUM_OF = {'minimum_cover': 'maximum_participants', 'team_lead_requirement': 'team_lead_requirement'}
BOUNDS = {'is': (0, 0), 'between': (0, 0), 'on_or_after': (0, None), 'after': (1, None), 'on_or_before': (None, 0), 'before': (None, -1)}


def _choice(line):
    """(field, any/none/all, values) of a line that lists choices; None: another comparison."""
    values, op = absolute_values(line), {'is': 'any', 'is_not': 'none'}.get(line.get('op', 'any'), line.get('op', 'any'))
    if op not in ('any', 'none', 'all') or not values or line['field'] in DAY_FIELDS or line.get('count') == 'each':
        return None
    values = values if isinstance(values, list) else [values]
    return line['field'], op, frozenset(str(v).lower() if line['field'] == 'tags' else v for v in values)


def _same(left, right):
    return json.dumps(left, sort_keys=True, default=str) == json.dumps(right, sort_keys=True, default=str)


def _implies(left, right, above):
    """Whether whatever matches `left` surely matches `right` (False: not proven). `above`: a place and those it is in."""
    if not right or not right.get('conditions', True):
        return True
    if not left or not left.get('conditions', True):
        return False
    if 'conditions' in right and right.get('match', 'all') == 'all':
        return all(_implies(left, child, above) for child in right['conditions'])
    if 'conditions' in left and left.get('match', 'all') == 'any':
        return all(_implies(child, right, above) for child in left['conditions'])
    if 'conditions' in right:
        return any(_implies(left, child, above) for child in right['conditions']) or (
            'conditions' in left and any(_implies(child, right, above) for child in left['conditions']))
    if 'conditions' in left:
        return any(_implies(child, right, above) for child in left['conditions'])
    if _same(left, right):
        return True
    a, b = _choice(left), _choice(right)
    if a is None or b is None or a[0] != b[0]:
        return False
    (field, op, values), (_, other_op, others) = a, b
    if op == 'any' and other_op == 'any':
        return values <= others or field == 'location_ids' and all(above(place) & others for place in values)
    if op == 'any' and other_op == 'none':
        return field == 'assignment_type_ids' and not values & others  # a session has one duty type
    if op == 'any':
        return len(values) == 1 and others == values
    if op == 'none':
        return other_op == 'none' and others <= values
    return bool(values & others) if other_op == 'any' else other_op == 'all' and others <= values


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


def _later(day, days):
    """The day so many days later, held at the first and last day there are."""
    return date.fromordinal(min(max(day.toordinal() + days, date.min.toordinal()), date.max.toordinal()))


class _Rule:
    """One rule's lines with what each comparison needs, read once."""

    def __init__(self, policy, data, today):
        from .rule_lines import _entry, _settings, _slot, when
        from .validation import VALIDITY_FOCAL_ONLY_KINDS
        # Its own top level: the evaluator keeps its caches there, and the caller's snapshot is only read.
        self.data, self.today, self.rule = {**data}, today, policy['definition']['rule']
        self.lines, self.memo = self.rule.get('lines') or [], {}
        entry = _entry(self.rule)
        self.slots = [{key: _slot(entry, key, self.rule, line, list(line['numbers']))['kind'] for key in line['numbers']
                       if key in entry['numbers']} for line in self.lines]
        self.settings = [_settings(self.rule, line) for line in self.lines]
        # These also count duties before the line starts, so its own dates never empty its date conditions.
        self.looks_back = [any(kind == 'balance_goal' or kind in VALIDITY_FOCAL_ONLY_KINDS for kind in (*slots.values(), *settings))
                           for slots, settings in zip(self.slots, self.settings)]
        self.parts = [_parts(line.get('where')) for line in self.lines]
        rows = [when(self.rule, line) for line in self.lines]
        self.starts = [max(filter(None, (_day(start), _day(policy.get('starts_on')))), default=None) for start, _ in rows]
        self.ends = [min(filter(None, (_day(end), _day(policy.get('ends_on')))), default=None) for _, end in rows]

    def above(self, place):
        found, places = set(), self.data.get('locations') or {}
        while place and place not in found:
            found.add(place)
            place = (places.get(place) or {}).get('parent_id')
        return found

    def on_day(self, n, day):
        """Whether a duty dated this day meets the line's day conditions, by the evaluator every check uses."""
        lines = self.parts[n][1]
        if not lines:
            return True
        sets = self.data.get('date_sets') or {}
        if any(line['field'] == 'date_set_ids' and not {*(absolute_values(line) or ())} <= sets.keys() for line in lines):
            return False  # not proven: the days of a set are not known here
        key = n, day
        if key not in self.memo:
            noon = datetime.combine(day, time(12), ZoneInfo(self.data['organisation']['timezone']))
            duty = {'id': '', 'start': noon.isoformat(), 'end': (noon + timedelta(hours=1)).isoformat(), 'service_ids': [],
                    'location_id': None, 'assignment_type_id': None, 'participants': []}
            try:
                self.memo[key] = conditions_match(self.data, {'match': 'all', 'conditions': lines}, None, duty, None, None)
            except (KeyError, TypeError, ValueError, OverflowError):
                self.memo[key] = False  # not proven
        return self.memo[key]

    def bound(self, n, key):
        """A plain mandatory head count of one session: (kind, people), or None."""
        kind, number, settings = self.slots[n].get(key), self.lines[n]['numbers'].get(key) or {}, self.settings[n]
        if number.get('value') is None or number.get('level') not in (None, 'mandatory') or _counts_each(
                self.lines[n].get('who')) or _counts_each(self.lines[n].get('where')) or self.parts[n] is None:
            return None
        own = settings.get(kind) or {}
        if own.get('aggregation', 'assignment') != 'assignment' or own.get('count_scope', 'duty') != 'duty' or any(
                own.get(name) for name in ('when_person_ids', 'when_conditions', 'credit_conditions', 'selection_order')):
            return None
        return kind, number['value'] + (own.get('overflow_maximum') or 0 if key == 'max' else 0)

    def first_day_together(self, k, n):
        """The first day from today on which a duty can be under both lines at the same moment; None: not proven."""
        begins = max(filter(None, (self.starts[k], self.starts[n], self.today)))
        until = min(filter(None, (self.ends[k], self.ends[n], _later(begins, HORIZON_DAYS))))
        for offset in range((until - begins).days):
            day = begins + timedelta(days=offset)
            if any(max(a, c) < min(b, d) for a, b in _hours(self.lines[k], day) for c, d in _hours(self.lines[n], day)) and (
                    self.on_day(k, day) and self.on_day(n, day)):
                return day
        return None

    def conflict(self, k, n):
        """Line k's minimum against line n's maximum: {need, limit, day}, or None when they can be met or it is not proven."""
        least, most = self.bound(k, 'min'), self.bound(n, 'max')
        if least is None or most is None or MAXIMUM_OF.get(least[0]) != most[0] or least[1] <= most[1]:
            return None
        if not _implies(self.lines[k].get('who'), self.lines[n].get('who'), self.above):
            return None
        first, second = ({'match': 'all', 'conditions': self.parts[at][0]} for at in (k, n))
        if self.never(k) or self.never(n) or not (_implies(first, second, self.above) or _implies(second, first, self.above)):
            return None
        day = self.first_day_together(k, n)
        return {'need': least[1], 'limit': most[1], 'day': day} if day else None

    def never(self, n):
        """Why no session can match the line's Where, days and dates; None: one could, or it is not proven."""
        if self.parts[n] is None or _counts_each(self.lines[n].get('where')):
            return None
        chosen = {}
        for line in self.parts[n][0]:
            if 'conditions' not in line and (choice := _choice(line)):
                chosen.setdefault(choice[0], []).append(choice[1:])
        meets = lambda held, field: all(bool(held & values) == (op != 'none') for op, values in chosen[field])
        if 'assignment_type_ids' in chosen:
            named = set().union(*(values for _, values in chosen['assignment_type_ids']))
            if not any(meets({kind}, 'assignment_type_ids') for kind in [*named, None]):
                return 'a session has one duty type, and no duty type meets all its duty type conditions'
        if 'location_ids' in chosen and any(op == 'any' for op, _ in chosen['location_ids']):
            places = self.data.get('locations') or {}
            if all(place in places for _, values in chosen['location_ids'] for place in values) and not any(
                    meets(self.above(place), 'location_ids') for place in places):
                return 'a session is at one place, and no place meets all its location conditions'
        clinics = chosen.get('service_ids', ())
        if any(op == 'any' and values <= others for op, values in clinics for other_op, others in clinics if other_op == 'none'):
            return 'it asks for clinics that it also leaves out'
        return self.never_on_a_day(n)

    def never_on_a_day(self, n):
        first, last = date.min, date.max
        for line in self.parts[n][1]:
            limits, values = BOUNDS.get(line.get('op')), absolute_values(line)
            if line['field'] != 'date' or limits is None or not values:
                continue
            values = sorted(_day(value) for value in (values if isinstance(values, (list, tuple)) else [values]))
            if limits[0] is not None:
                first = max(first, _later(values[0], limits[0]))
            if limits[1] is not None:
                last = min(last, _later(values[-1], limits[1]))
        if first > last:
            return 'no day meets all its date conditions'
        start, end = self.starts[n], self.ends[n]
        if not self.looks_back[n] and (start and _later(last, DUTY_TAIL_DAYS) < start or end and first >= end):
            return 'its date conditions are outside the dates the line is valid'
        weekdays = self.lines[n].get('weekdays') or range(7)
        if first != date.min and last != date.max and (last - first).days < 7:
            # A duty can run into later days, and the hours of one night belong to the day before.
            touched = {_later(first, offset).weekday() for offset in range(-1, (last - first).days + DUTY_TAIL_DAYS + 1)}
            if not touched & set(weekdays):
                return 'its dates do not fall on its days of the week'
        return None


def impossible_lines(policy, data, today):
    """[{kind, lines, message, ...}] in line order: `cannot_be_met` names the minimum's line, then the maximum's;
    `never_matches` one line. Reads only: `data` needs the organisation's time zone, and places to compare places."""
    if not policy['definition']['rule'].get('on', True):
        return []
    rule, found = _Rule(policy, data, today), []
    ended = [end is not None and end <= today for end in rule.ends]
    people = lambda count: '1 person' if count == 1 else f'{count:g} people'
    for n in range(len(rule.lines)):
        if ended[n]:
            continue
        if reason := rule.never(n):
            found.append({'kind': 'never_matches', 'lines': [n], 'reason': reason,
                          'message': f'Line {n + 1} can never apply: {reason}. Change its Where, days or dates.'})
        # One maximum is enough to say a minimum cannot be met: the strictest, then the first.
        least = rule.bound(n, 'min')
        against = [(at['limit'], other, at) for other in (range(len(rule.lines)) if least and least[0] in MAXIMUM_OF else ())
                   if other != n and not ended[other] and (at := rule.conflict(n, other))]
        if against:
            _, other, at = min(against, key=lambda x: x[:2])
            leads = rule.slots[n]['min'] == 'team_lead_requirement'
            need, limit = ((f"{at['need']:g} team lead" + ('' if at['need'] == 1 else 's'), f"{at['limit']:g}") if leads
                           else (people(at['need']), people(at['limit'])))
            found.append({'kind': 'cannot_be_met', 'lines': [n, other], 'need': at['need'], 'limit': at['limit'],
                          'first_day': at['day'].isoformat(),
                          'message': f'Lines {n + 1} and {other + 1} cannot both be met: line {n + 1} needs at least {need}, '
                                     f'and line {other + 1} allows at most {limit} in the same session. Change one of them.'})
    return found

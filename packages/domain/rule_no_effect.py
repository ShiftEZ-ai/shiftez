"""Lines that are covered: a tighter must of the same rule is always reached first, so without the line the rota check still
allows and forbids the same, as strictly. Only the covered line's own findings would go.

Said only where it is certain, on every day of the line: a looser limit of one person at one clinic beside the limit of
everyone, or a lower staffing minimum at one place. Whatever cannot be proven here is not said."""
from collections import defaultdict
from heapq import merge

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS

from .rule_lines import (_broader_levels, _by_number, _canonical_tree, _entry, _measure_settings, _settings, _slot, _spans, outranking_by_number,
                         resolved_settings)

# A maximum over fewer sessions counts at most as much, so the tighter maximum over all of them is always reached first.
_TOTALS = frozenset({'max_duties', 'max_hours', 'maximum_participants'})
# Counted over the people of a session together, not for each person.
_OF_A_SESSION = frozenset({'maximum_participants', 'minimum_cover'})
# Days in a row are counted between free days: provable only on the same days and hours.
_RUNS = frozenset({'max_consecutive_days', 'max_consecutive_weekends'})
# Groups a person is in from one dated row to the next. A skill or a role may also hang on the clinic or the hour.
_GROUPS = frozenset({'person_ids', 'category_ids', 'programme_ids', 'rotation_type_ids', 'cohort_ids', 'eligible_service_ids'})


def covered_words(lines, behind):
    """The one sentence for a covered line. `behind`: {number: the lines that come before it}, as without_effect gives it."""
    said = sorted({(k, key, lines[k]['numbers'][key]['value']) for key, ks in behind.items() for k in ks})
    numbers = ' and '.join(dict.fromkeys(f"{'at most' if key == 'max' else 'at least'} {value:g}" for _, key, value in said))
    ending = ('are always reached first' if ' and ' in numbers else 'is always reached first') if all(key == 'max' for _, key, _ in said) else (
        'always come first' if ' and ' in numbers else 'always asks for as much')
    return f"Covered by {' and '.join(f'line {k + 1}' for k in dict.fromkeys(k for k, _, _ in said))}: {numbers} {ending}"


def settled(data, first, last):
    """The people whose groups are the same on every day of [first, last): no dated row of theirs begins or ends inside."""
    from .validation import PERSON_ROWS
    first, last, moving = str(first)[:10], str(last)[:10], set()
    for name in (*PERSON_ROWS, 'tag_members'):
        for row in data.get(name) or ():
            if row.get('person_id') and any(first < str(row[edge])[:10] < last for edge in ('starts_on', 'ends_on') if row.get(edge)):
                moving.add(row['person_id'])
    return set(data['people']) - moving


def without_effect(policy, would, parents=None, same_groups=None):
    """{line: {number: the lines that always come before it}} for each covered line. `would`: the people each line reaches on
    some day of its dates (line id -> set); `same_groups`: those whose groups do not change in that time (`settled`; None:
    everybody, as on one single day); `parents`: each place's place above it, as a line at a site holds in its rooms. A number
    of one person may be behind another line than that of the next; a need or a limit of a whole session is behind one line.
    A line that holds a tighter one back, as an exception does, is not covered. Two lines that say the same of the same people
    are never both covered."""
    rule = policy['definition']['rule']
    lines, entry = rule.get('lines') or [], _entry(rule)
    setters = {key: [n for n, line in enumerate(lines) if (line.get('numbers') or {}).get(key, {}).get('value') is not None] for key in ('min', 'max')}
    if not any(len(found) > 1 for found in setters.values()):
        return {}
    winners, spans, out, parents = outranking_by_number(policy), _spans(rule, lines, policy), {}, parents or {}
    wheres, whos = ([_Selector(line.get(side)) for line in lines] for side in ('where', 'who'))
    measures, theirs = {}, {}
    # Only lines that count the same thing at a clinic they share are ever compared, the tightest first: many lines stay quick.
    alike = defaultdict(list)
    for key, found in setters.items():
        for n in found:
            kind = _slot(entry, key, rule, lines[n], list(lines[n]['numbers']))['kind']
            settings = resolved_settings(kind, _settings(rule, lines[n]).get(kind, {}))
            body = _measure_settings(entry, kind, settings, block=True, maximum=key == 'max')
            measures[n, key] = kind, settings, repr(sorted(body.items(), key=str) if isinstance(body, dict) else body)
            # A blank strength is a broader line's: a must for one person or day and advice for the next, so it covers nothing.
            if lines[n]['numbers'][key].get('level') == 'mandatory' or kind in ALWAYS_MANDATORY_KINDS:
                for place in wheres[n].clinics:
                    alike[key, kind, measures[n, key][2], place].append((lines[n]['numbers'][key]['value'] * (-1 if key == 'min' else 1), n))
    for found in alike.values():
        found.sort()
    reached = [would.get(line['id']) or set() for line in lines]

    def held(k, key):
        """The people line k surely decides this number for on each of its days: nobody a more specific line ever takes."""
        if (k, key) not in theirs:
            theirs[k, key] = reached[k].difference(*(reached[w] for w in winners.get((k, key), ())))
        return theirs[k, key]

    def decided(n, key):
        """The people line n may decide this number for on some day: only who is taken from it on all of them is aside."""
        taken = set().union(*(reached[w] for w in winners.get((n, key), ()) if whos[w].groups and spans[w][0] <= spans[n][0] and spans[w][1] >= spans[n][1] and dated(w, n)))
        return reached[n] - (taken if same_groups is None else taken & same_groups)

    def dated(k, n):
        """Whether line k is tied to no calendar entry, or to the same as line n: else it holds only on that entry's days."""
        return lines[k].get('calendar_entry_id') in (None, lines[n].get('calendar_entry_id'))

    def always(n, k, people):
        """Whether line k reaches these people of line n on every day line n does."""
        return whos[n].inside(whos[k]) or whos[k].groups and (same_groups is None or people <= same_groups)

    def around(n, k, key):
        """Whether line k holds wherever and whenever line n does (both count the same)."""
        kind, settings, _ = measures[n, key]
        return dated(k, n) and spans[k][0] <= spans[n][0] and spans[k][1] >= spans[n][1] and _provable(kind, settings, key, lines[n], lines[k], whos[n], whos[k]) and wheres[n].inside(wheres[k], parents)

    # A more specific line whose strength is blank takes it from a broader one: without that one it would be another strength.
    blank = any(number.get('level', 'mandatory') is None for line in lines for number in (line.get('numbers') or {}).values())
    lends = {(m, key) for (_, key), broader in (_broader_levels(lines, _by_number(rule)) if blank else {}).items() for m in broader}
    holds_back = defaultdict(list)
    for (other, key), wins in winners.items():
        for n in wins:
            if lines[other]['numbers'][key].get('value') is not None:
                holds_back[n, key].append(lines[other]['numbers'][key]['value'])

    def lifts(n, key, behind):
        """Whether line n takes this number from a broader line that is tighter than those n is behind: without n that one holds."""
        sign = -1 if key == 'min' else 1
        return any(sign * value < max(sign * lines[k]['numbers'][key]['value'] for k in behind) for value in holds_back[n, key])

    def before(n, key):
        kind, _, body = measures[n, key]
        own, everyone, usable = lines[n]['numbers'][key]['value'] * (-1 if key == 'min' else 1), decided(n, key), []
        # A wider line names all clinics of this one, or none.
        for amount, k in merge(*(alike.get((key, kind, body, place), ()) for place in dict.fromkeys((None, wheres[n].clinics[0])))):
            if amount > own:
                break
            if k == n or not (everyone & held(k, key)) or not around(n, k, key):
                continue
            both = everyone & held(k, key)
            mutual = amount == own and around(k, n, key)
            if both == everyone and always(n, k, everyone) and not (mutual and everyone == held(k, key)):
                return [k]  # one line is enough, the tightest of them
            if kind not in _OF_A_SESSION and not mutual and always(n, k, both):
                usable.append((k, both))
        used = []
        for k, both in usable:
            if everyone & both:
                everyone, used = everyone - both, [*used, k]
        return used if used and not everyone else None
    for n in sorted({*setters['min'], *setters['max']}):
        numbers = lines[n]['numbers']
        if set(numbers) <= {'min', 'max'} and all(number.get('value') is not None for number in numbers.values()):
            found = {}
            for key in sorted(numbers):
                if (n, key) in lends or (behind := before(n, key)) is None or lifts(n, key, behind):
                    break
                found[key] = behind
            else:
                out[n] = found
    return out


def _hours(line):
    return line.get('start_time') or '00:00', line.get('end_time') or '24:00'


def _days(line):
    return set(line.get('weekdays') or range(7))


def _provable(kind, settings, key, line, other, who, their_who):
    same_time = _days(line) == _days(other) and _hours(line) == _hours(other)
    if not same_time and not (_days(line) <= _days(other) and _hours(other) in (_hours(line), ('00:00', '24:00'))):
        return False
    if key == 'max':
        return (kind in _TOTALS or kind in _RUNS and same_time
                or kind == 'block_quota' and settings.get('metric') in ('duties', 'scheduled_hours') and settings.get('workload_mode') is None
                and not settings.get('prorate_partial_windows') and not settings.get('prorate_department_days'))
    # A minimum of another group is a need of its own; rest is asked of each person, so whom it reaches is enough.
    return kind == 'min_rest' or kind == 'minimum_cover' and settings.get('aggregation') == 'assignment' and who.tree == their_who.tree


class _Selector:
    """A line's who or where, read once: its canonical form, and its plain choices where it has no other."""
    __slots__ = ('tree', 'choices', 'groups', 'clinics')

    def __init__(self, conditions):
        self.tree, self.choices = _canonical_tree(conditions), _choices(conditions)
        self.groups = _fields(conditions) <= _GROUPS
        # Where to look for it: under each clinic it names, else under None.
        self.clinics = tuple(sorted((self.choices or {}).get('service_ids') or ())) or (None,)

    def inside(self, wide, parents=None):
        """Whether all this one selects is selected by `wide` too, whoever and wherever that is."""
        if self.tree == wide.tree or wide.choices == {}:
            return True
        if self.choices is None or wide.choices is None:
            return False

        def within(place, places):
            seen = set()
            while place and place not in seen:
                if place in places:
                    return True
                seen.add(place)
                place = (parents or {}).get(place)
            return False
        return all(field in self.choices and all(value in values or field == 'location_ids' and within(value, values) for value in self.choices[field])
                   for field, values in wide.choices.items())


def _fields(conditions):
    return {field for one in (conditions or {}).get('conditions') or () for field in (_fields(one) if 'conditions' in one else {one['field']})}


def _choices(where):
    """{field: the values one of which must be there} of a plain where, or None when it says anything else."""
    out = {}
    for one in (where or {}).get('conditions') or ():
        if ((where.get('match') or 'all') != 'all' or 'conditions' in one or (one.get('op') or 'any') != 'any' or one.get('value') is not None
                or (one.get('count') or 'together') != 'together' or one['field'] in out or not one.get('values')
                or any(str(value).startswith(('tag:', '#', '@')) for value in one['values'])):
            return None
        out[one['field']] = set(one['values'])
    return None if (where or {}).get('count') == 'each' else out

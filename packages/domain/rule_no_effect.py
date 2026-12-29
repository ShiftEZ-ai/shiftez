"""Lines that are covered: a tighter must of the same rule is always reached first, so without the line the rota check still
allows and forbids the same, as strictly. Only the covered line's own findings would go.

Said only where it is certain, on every day of the line: a looser limit of one person at one clinic beside the limit of
everyone, or a lower staffing minimum at one place. Whatever cannot be proven here is not said."""
from collections import defaultdict
from heapq import merge

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS

from .rule_lines import (_broader_levels, _by_number, _canonical_tree, _entry, _measure_settings, _settings, _slot, _spans, outranking_by_number,
                         resolved_settings, strength_of)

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
    by = f"Covered by {' and '.join(f'line {k + 1}' for k in dict.fromkeys(k for k, _, _ in said))}"
    if all(key == 'max' and value == 0 for _, key, value in said):
        return f'{by}: not allowed at all'
    numbers = ' and '.join(dict.fromkeys(f"{'at most' if key == 'max' else 'at least'} {value:g}" for _, key, value in said))
    ending = ('are always reached first' if ' and ' in numbers else 'is always reached first') if all(key == 'max' for _, key, _ in said) else (
        'always come first' if ' and ' in numbers else 'always asks for as much')
    return f'{by}: {numbers} {ending}'


def settled(data, a, b):
    """The people whose groups are the same at every moment of [a, b): nothing they hold begins or ends inside, and no rank,
    programme, rotation type or cohort they hold does either."""
    from .conditions import change_points
    from .validation import index_person_rows
    data = {**data, '_person_rows': index_person_rows(data)}
    return {person for person in data['people'] if len(change_points(data, person, a, b)) == 1}


def last_change(data, a, b):
    """The last moment in [a, b) at which anybody's groups change as planned today; `a` when nothing does."""
    from .conditions import change_points
    from .validation import index_person_rows
    data = {**data, '_person_rows': index_person_rows(data)}
    return max((change_points(data, person, a, b)[-1] for person in data['people']), default=a)


def without_effect(policy, would, parents=None, same_groups=None, only=None):
    """{line: {number: the lines that always come before it}} for each covered line. `would`: the people each line reaches on
    some day of its dates (line id -> set), or a function giving them and `same_groups`, asked only when two lines could cover;
    `same_groups`: those whose groups do not change in that time (`settled`; None: everybody, as on one single day); `parents`:
    each place's place above it, as a line at a site holds in its rooms. A number of one person may be behind another line than
    that of the next; a need or a limit of a whole session is behind one line. An exception, a line that takes a number from a
    broader one, is never covered. Two lines that say the same of the same people are never both covered.
    `only`: the lines asked about, when not all are."""
    rule = policy['definition']['rule']
    lines, entry = rule.get('lines') or [], _entry(rule)
    setters = {key: [n for n, line in enumerate(lines) if (line.get('numbers') or {}).get(key, {}).get('value') is not None] for key in ('min', 'max')}
    if not any(len(found) > 1 for found in setters.values()):
        return {}
    from .validation import named_people
    winners, spans, out, parents = outranking_by_number(policy), _spans(rule, lines, policy), {}, parents or {}
    wheres, whos = ([Selector(line.get(side)) for line in lines] for side in ('where', 'who'))
    measures, theirs, times = {}, {}, [(_days(line), _hours(line)) for line in lines]
    # Only lines that count the same thing at a clinic they share are ever compared, the tightest first: many lines stay quick.
    alike, holding, names = defaultdict(_Alike), _holding(spans), [named_people({'conditions': line.get('who')}) for line in lines]
    for key, found in setters.items():
        for n in found:
            kind = _slot(entry, key, rule, lines[n], list(lines[n]['numbers']))['kind']
            settings = resolved_settings(kind, _settings(rule, lines[n]).get(kind, {}))
            body = _measure_settings(entry, kind, settings, block=True, maximum=key == 'max')
            measures[n, key] = kind, settings, repr(sorted(body.items(), key=str) if isinstance(body, dict) else body)
            # A blank strength is a broader line's: a must for one person or day and advice for the next, so it covers nothing.
            if lines[n]['numbers'][key].get('level') == 'mandatory' or kind in ALWAYS_MANDATORY_KINDS:
                for place in wheres[n].clinics:
                    alike[key, kind, measures[n, key][2], place].add((lines[n]['numbers'][key]['value'] * (-1 if key == 'min' else 1), n), names[n], spans[n])
    for found in alike.values():
        found.sort()

    def reached(n):
        nonlocal would, same_groups
        if callable(would):
            would, same_groups = would()
        return would.get(lines[n]['id']) or set()

    def held(k, key):
        """The people line k surely decides this number for on each of its days: nobody a more specific line ever takes."""
        if (k, key) not in theirs:
            theirs[k, key] = reached(k).difference(*(reached(w) for w in winners.get((k, key), ())))
        return theirs[k, key]

    def decided(n, key):
        """The people line n may decide this number for on some day: only who is taken from it on all of them is aside. Beside a
        blank strength a more specific line may take the number on one day and not on the next."""
        mine = reached(n)  # first: it also asks who is settled
        taken = set().union(*(reached(w) for w in winners.get((n, key), ()) if None not in (strength_of(lines[n]['numbers'][key]), strength_of(lines[w]['numbers'][key])) and whos[w].groups and spans[w][0] <= spans[n][0] and spans[w][1] >= spans[n][1] and dated(w, n)))
        return mine - (taken if same_groups is None else taken & same_groups)

    def dated(k, n):
        """Whether line k is tied to no calendar entry, or to the same as line n: else it holds only on that entry's days."""
        return lines[k].get('calendar_entry_id') in (None, lines[n].get('calendar_entry_id'))

    def always(n, k, people):
        """Whether line k reaches these people of line n on every day line n does."""
        return whos[n].inside(whos[k]) or whos[k].groups and (same_groups is None or people <= same_groups)

    def around(n, k, key):
        """Whether line k holds wherever and whenever line n does (both count the same)."""
        kind, settings, _ = measures[n, key]
        return (dated(k, n) and spans[k][0] <= spans[n][0] and spans[k][1] >= spans[n][1] and wheres[n].inside(wheres[k], parents)
                and _provable(kind, settings, key, times[n], times[k], whos[n], whos[k]))

    # A more specific line whose strength is blank takes it from a broader one: without that one it would be another strength.
    blank = any(number.get('level', 'mandatory') is None for line in lines for number in (line.get('numbers') or {}).values())
    lends = {(m, key) for (_, key), broader in (_broader_levels(lines, _by_number(rule)) if blank else {}).items() for m in broader}
    # An exception keeps a broader line from these people. Without it that line holds for them again and lists its own findings.
    replaces = {(n, key) for (_, key), wins in winners.items() for n in wins}

    def before(n, key):
        kind, _, body = measures[n, key]
        own, everyone, usable = lines[n]['numbers'][key]['value'] * (-1 if key == 'min' else 1), None, []
        # A wider line names all clinics of this one, or none.
        places = [alike[at] for place in dict.fromkeys((None, wheres[n].clinics[0])) if (at := (key, kind, body, place)) in alike]
        for amount, k in merge(*(rows for found in places for rows in found.beside(names[n], holding[spans[n]]))):
            if amount > own:
                break
            if k == n or not around(n, k, key):
                continue
            everyone = decided(n, key) if everyone is None else everyone
            if not (both := everyone & held(k, key)):
                continue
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
    for n in sorted({*setters['min'], *setters['max']} if only is None else {*setters['min'], *setters['max']} & set(only)):
        numbers = lines[n]['numbers']
        if set(numbers) <= {'min', 'max'} and all(number.get('value') is not None for number in numbers.values()):
            found = {}
            for key in sorted(numbers):
                if (n, key) in lends or (n, key) in replaces or (behind := before(n, key)) is None:
                    break
                found[key] = behind
            else:
                out[n] = found
    return out


class _Alike:
    """Lines that count the same thing at one place, as (amount, line), found by whom they name or by their dates."""
    __slots__ = ('size', 'people', 'dates')

    def __init__(self):
        self.size, self.people, self.dates = 0, defaultdict(list), defaultdict(list)

    def add(self, row, named, span):
        self.size += 1
        self.dates[span].append(row)
        for person in (None,) if named is None else named:  # under None: a line that may reach anybody
            self.people[person].append(row)

    def sort(self):
        for rows in (*self.people.values(), *self.dates.values()):
            rows.sort()

    def beside(self, named, holding):
        """Sorted lists with every line that could cover one that names these people (None: anybody) and whose dates lie in
        `holding`. Lines that name only other people share nobody with it. A line may be in more than one list."""
        if named is not None:
            found = [self.people[person] for person in (None, *named) if person in self.people]
            if sum(map(len, found)) <= self.size:
                return found
        return [self.dates[span] for span in holding if span in self.dates]


def _holding(spans):
    """{dates: all the dates that hold on each of their days}, in one pass by first day: dates that are over are not looked at again."""
    out, running, every = {}, [], sorted(sorted(set(spans), key=lambda span: span[1], reverse=True), key=lambda span: span[0])
    for span in every:
        running = [*(other for other in running if other[1] > span[0]), span]
        # Dates without a day in them may lie in some that are over.
        out[span] = [other for other in (running if span[0] < span[1] else every) if other[0] <= span[0] and other[1] >= span[1]]
    return out


def _hours(line):
    return line.get('start_time') or '00:00', line.get('end_time') or '24:00'


def _days(line):
    return set(line.get('weekdays') or range(7))


def _provable(kind, settings, key, time, other, who, their_who):
    same_time = time == other
    if not same_time and not (time[0] <= other[0] and other[1] in (time[1], ('00:00', '24:00'))):
        return False
    if key == 'max':
        return (kind in _TOTALS or kind in _RUNS and same_time
                or kind == 'block_quota' and settings.get('metric') in ('duties', 'scheduled_hours') and settings.get('workload_mode') is None
                and not settings.get('prorate_partial_windows') and not settings.get('prorate_department_days'))
    # A minimum of another group is a need of its own; rest is asked of each person, so whom it reaches is enough.
    return kind == 'min_rest' or kind == 'minimum_cover' and settings.get('aggregation') == 'assignment' and who.tree == their_who.tree


class Selector:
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
        return all(field in self.choices and (self.choices[field] <= values or field == 'location_ids' and all(within(value, values) for value in self.choices[field]))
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

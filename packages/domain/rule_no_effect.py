"""Numbers of a rule's line that never decide anything, because a tighter must of the same rule holds wherever they do.

Said only where it is certain, for the people both lines reach today: a looser limit of one person at one clinic beside the
limit of everyone, or a lower staffing minimum at one place. Whatever cannot be proven here is not said."""
from .rule_lines import (NEVER_OVERRIDDEN, _canonical_tree, _entry, _measure_settings, _settings, _slot, _spans, outranking_by_number, resolved_settings)

# A maximum over fewer sessions counts at most as much, so the tighter maximum over all of them is always reached first.
_TOTALS = frozenset({'max_duties', 'max_hours', 'maximum_participants'})
# Counted over the people of a session together, not for each person.
_OF_A_SESSION = frozenset({'maximum_participants', 'minimum_cover'})
# Days in a row are counted between free days: provable only on the same days and hours.
_RUNS = frozenset({'max_consecutive_days', 'max_consecutive_weekends'})


def without_effect(policy, would, parents=None):
    """{line: {number: the lines that always come before it}} for each line none of whose numbers decides anything.
    `would`: the people each line reaches (line id -> set); `parents`: each place's place above it, as a line at a site holds
    in its rooms. A number of one person may be behind another line than that of the next; a need or a limit of a whole
    session is behind one line. Two lines that say the same of the same people are never both without effect."""
    rule = policy['definition']['rule']
    lines, entry = rule.get('lines') or [], _entry(rule)
    setters = {key: [n for n, line in enumerate(lines) if (line.get('numbers') or {}).get(key, {}).get('value') is not None] for key in ('min', 'max')}
    if not any(len(found) > 1 for found in setters.values()):
        return {}
    winners, spans, measures, out, parents = outranking_by_number(policy), _spans(rule, lines, policy), {}, {}, parents or {}

    def counts(n, key):
        if (n, key) not in measures:
            kind = _slot(entry, key, rule, lines[n], list(lines[n]['numbers']))['kind']
            settings = resolved_settings(kind, _settings(rule, lines[n]).get(kind, {}))
            measures[n, key] = kind, settings, _measure_settings(entry, kind, settings, block=True, maximum=key == 'max')
        return measures[n, key]

    def held(n, key):
        """The people line n decides this number for: those a more specific line takes it from aside."""
        return (would.get(lines[n]['id']) or set()).difference(*(would.get(lines[w]['id']) or set() for w in winners.get((n, key), ())))

    def around(n, k, key):
        """Whether line k holds wherever and whenever line n does, and counts the same."""
        kind, settings, body = counts(n, key)
        return (spans[k][0] <= spans[n][0] and spans[k][1] >= spans[n][1] and counts(k, key)[0] == kind and counts(k, key)[2] == body
                and _provable(kind, settings, key, lines[n], lines[k]) and _inside(lines[n].get('where'), lines[k].get('where'), parents))

    def before(n, key):
        value, everyone, usable = lines[n]['numbers'][key]['value'], held(n, key), []
        for k in sorted(setters[key], key=lambda k: (lines[k]['numbers'][key]['value'] * (-1 if key == 'min' else 1), k)):
            amount, kind = lines[k]['numbers'][key]['value'], counts(k, key)[0]
            if (k == n or (amount < value if key == 'min' else amount > value) or lines[k]['numbers'][key].get('level') != 'mandatory' and kind not in NEVER_OVERRIDDEN
                    or not around(n, k, key)):
                continue
            theirs = held(k, key)
            if everyone and everyone <= theirs and not (amount == value and everyone == theirs and around(k, n, key)):
                return [k]  # one line is enough, the tightest of them
            if kind not in _OF_A_SESSION and not (amount == value and around(k, n, key)):
                usable.append((k, theirs))
        used = []
        for k, theirs in usable:
            if everyone & theirs:
                everyone, used = everyone - theirs, [*used, k]
        return used if used and not everyone else None
    for n in sorted({*setters['min'], *setters['max']}):
        numbers = lines[n]['numbers']
        if set(numbers) <= {'min', 'max'} and all(number.get('value') is not None for number in numbers.values()):
            found = {}
            for key in sorted(numbers):
                if (behind := before(n, key)) is None:
                    break
                found[key] = behind
            else:
                out[n] = found
    return out


def _hours(line):
    return line.get('start_time') or '00:00', line.get('end_time') or '24:00'


def _days(line):
    return set(line.get('weekdays') or range(7))


def _provable(kind, settings, key, line, other):
    same_time = _days(line) == _days(other) and _hours(line) == _hours(other)
    if not same_time and not (_days(line) <= _days(other) and _hours(other) in (_hours(line), ('00:00', '24:00'))):
        return False
    if key == 'max':
        return (kind in _TOTALS or kind in _RUNS and same_time
                or kind == 'block_quota' and settings.get('metric') in ('duties', 'scheduled_hours') and settings.get('workload_mode') is None
                and not settings.get('prorate_partial_windows') and not settings.get('prorate_department_days'))
    # A minimum of another group is a need of its own; rest is asked of each person, so whom it reaches is enough.
    return kind == 'min_rest' or (kind == 'minimum_cover' and settings.get('aggregation') == 'assignment'
                                  and _canonical_tree(line.get('who')) == _canonical_tree(other.get('who')))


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


def _inside(where, around, parents):
    """Whether every session of `where` is one of `around`."""
    if _canonical_tree(where) == _canonical_tree(around):
        return True
    narrow, wide = _choices(where), _choices(around)
    if narrow is None or wide is None:
        return False

    def within(place, places):
        seen = set()
        while place and place not in seen:
            if place in places:
                return True
            seen.add(place)
            place = parents.get(place)
        return False
    return all(field in narrow and all(value in values or field == 'location_ids' and within(value, values) for value in narrow[field]) for field, values in wide.items())

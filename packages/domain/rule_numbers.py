"""A mandatory limit needs a number: when a rule has none, and what is said about one stored like that.

"No number" (a stored null) is an exception while another line has a number: it removes that number for the exception's
people. In every line it leaves a rule that limits nobody. The catalogue says which numbers are limits; preferences,
goals and rules that are only on or off need none."""
from packages.contracts.rule_catalogue import CATALOGUE_MAPPING, catalogue_entry, slot_for_number
from packages.contracts.schemas import (ADVICE_ONLY, ADVICE_ONLY_FIX, DATES_NEVER_MEET, DATES_NEVER_MEET_FIX,
                                        DUTY_RELATIVE_BLOCKED, NO_NUMBER, NO_NUMBER_FIX)

from .conditions import effective_severity
from .rule_lines import _earlier, _later, ends_after_block_year, fact_policy, has_value, tier, when


def _entry(rule):
    return catalogue_entry(rule['id'], rule.get('catalogue_version', 1)) if rule.get('kind') == 'catalogue' else None


def _limit(entry, rule, line, key):
    """Whether a line's number is a limit that must hold: a number field that is no preference, mandatory by its kind or
    by its level. A level left to a broader line counts as mandatory, its fallback. A preference's number is a rank."""
    if key not in entry['numbers'] or 'mandatory' not in entry['levels'] or entry['family'] == 'preferences':
        return False
    slot, level = slot_for_number(entry, key, rule, line, list(line['numbers'])), line['numbers'][key].get('level') or 'mandatory'
    return bool(slot['field']) and not slot['advisory'] and effective_severity(slot['kind'], level) == 'mandatory'


def _with_defaults(rule):
    return [row for line in rule.get('lines') or [] for row in (line, line.get('source_default')) if row]


def _span(rule, line):
    """(starts_on, ends_on) a line applies on, or None when its dates and quota block never meet."""
    start, end = when(rule, line)
    return None if start and end and str(start) >= str(end) else (start, end)


def has_disjoint_number(rule):
    """Whether any line has a number whose own dates and counting block never meet."""
    return any(any(has_value(line, key) for key in line.get('numbers') or {}) and _span(rule, line) is None
               for line in _with_defaults(rule))


def _last_number(rule, *, amount=False):
    """The first day on which no line has a number any more: '' when none ever has, None when one always has. `amount`: "No
    duties" is no number then."""
    last = ''
    for line in _with_defaults(rule):
        if any(has_value(line, key) and not (amount and key == 'apply') for key in line.get('numbers') or {}):
            if (span := _span(rule, line)) is None:
                continue
            if span[1] is None:
                return None
            last = max(last, str(span[1]))
    return last


def missing_from(rule):
    """The first day a mandatory limit has no number in any line ('': it never has one). None: it keeps a number, or it
    needs none. A rule without lines is what its first line would be."""
    entry = _entry(rule)
    if entry is None or not rule.get('on', True) or (missing := _last_number(rule)) is None:
        return None
    lines = rule.get('lines') or [entry['default_line']]
    return missing if any(_limit(entry, rule, line, key) for line in lines for key in line.get('numbers') or {}) else None


def has_number(rule, day):
    """Whether a line has a number on `day` or later. An older kind of rule always has the one it is about."""
    return _entry(rule) is None or (last := _last_number(rule)) is None or last > str(day)


def allows_exception(rule, day):
    """Whether "no number" can be an exception to this rule: it has a number to be an exception to, not only "No duties"."""
    return _entry(rule) is None or (last := _last_number(rule, amount=True)) is None or last > str(day)


def rule_in_force(row):
    """The rule of a stored version as far as it binds the whole department, its lines ending with it at the latest; None for
    one that binds nobody (inactive, switched off) or one rota only."""
    rule = row['definition']['rule']
    if row.get('status', 'active') != 'active' or not row.get('active', True) or not rule.get('on', True) or row['definition'].get('workspace_id'):
        return None
    if not row.get('ends_on') or not rule.get('lines'):
        return rule
    return {**rule, 'lines': [{**line, 'ends_on': _earlier(line.get('ends_on'), str(row['ends_on']))} for line in rule['lines']]}


def _must_hold(row, day):
    """Whether a version in force has a number that must hold, on `day` or later. Advice is none."""
    rule = rule_in_force(row)
    if rule is None:
        return False
    if (entry := _entry(rule)) is None:
        return effective_severity(rule['kind'], row['definition'].get('severity', 'mandatory')) == 'mandatory'
    ends = [span[1] for line in rule.get('lines') or []
            if any(has_value(line, key) and _limit(entry, rule, line, key) for key in line.get('numbers') or {})
            and (span := _span(rule, line)) is not None]
    return any(end is None or str(end) > str(day) for end in ends)


def _end(rule):
    ends = [span[1] for line in rule.get('lines') or [] if (span := _span(rule, line)) is not None]
    return None if not ends or None in ends else max(map(str, ends))


def over(rule, day):
    """Whether every line has ended: the rule limits nobody because its time has passed, not because a number is missing."""
    end = _end(rule)
    return end is not None and end <= str(day)


def lacks_number(rule, day):
    """Whether this mandatory limit has no number from `day` on. One that ended together with its number has one: its time
    is over, and so is that of one whose lines have all ended."""
    missing = missing_from(rule)
    return missing is not None and missing <= str(day) and not (missing and (over(rule, missing) or over(rule, day)))


def lines_limit_nothing(rule, day):
    """Whether a rule with lines is refused: a mandatory limit that has no number in any of them from `day` on."""
    return bool(rule.get('lines')) and lacks_number(rule, day)


def takes_limit_away(rule, day, replaced):
    """Whether a rule that is on, but has no number from `day` on, takes one that must hold away from a version in
    `replaced`: by leaving no line, or only ended ones. A new rule may start without a line."""
    entry = _entry(rule)
    if entry is None or not rule.get('on', True) or has_number(rule, day):
        return False
    limits = {slot['kind'] for slots in entry['numbers'].values() for slot in slots if slot['field'] and not slot['advisory']}
    return any((_entry(old['definition']['rule']) is not None or old['definition']['rule']['kind'] in limits) and _must_hold(old, day)
               for old in replaced)


def _binds(entry, rule, line, key):
    """Whether what a line sets under this key must hold, "No duties" and other rules without an amount included."""
    if not has_value(line, key) or key not in entry['numbers']:
        return False
    slot, level = slot_for_number(entry, key, rule, line, list(line['numbers'])), line['numbers'][key].get('level') or 'mandatory'
    return not slot['advisory'] and effective_severity(slot['kind'], level) == 'mandatory'


def only_recommends(rule):
    """(first day, day after the last, day from which no number that must hold is left) of the time in which a rule says a
    mandatory "No limit" and every number it still has is advice, or None. "No limit" for some people beside a broader line's
    advice is an exception to that advice, and says nothing about the rule."""
    entry, lines = _entry(rule), rule.get('lines') or []
    if entry is None or not rule.get('on', True):
        return None

    broadest = {}  # per number: the broadest line that has one
    for line in lines:
        if _span(rule, line) is None:
            continue
        for key in line.get('numbers') or {}:
            if has_value(line, key):
                broadest[key] = min(tier(line), broadest.get(key, tier(line)))

    none = [span for line in lines if (span := _span(rule, line)) is not None
            for key, number in (line.get('numbers') or {}).items()
            if not has_value(line, key) and number.get('level') and _limit(entry, rule, line, key)
            and broadest.get(key, tier(line)) >= tier(line)]
    if not none or (missing := _last_number(rule)) == '':
        return None
    binding = [span[1] for line in _with_defaults(rule)
               if any(_binds(entry, rule, line, key) for key in line.get('numbers') or {})
               and (span := _span(rule, line)) is not None]
    if None in binding:
        return None
    bound = max(map(str, binding), default='')
    first = _later(bound or None, None if any(start is None for start, _ in none) else min(str(start) for start, _ in none))
    last = _earlier(missing, None if any(end is None for _, end in none) else max(str(end) for _, end in none))
    return None if first and last and str(first) >= str(last) else (first, last, bound)


def number_ceases(rule, day):
    """(the day after `day` from which a rule has no number that must hold any more, whether advice is left then), or None: it
    keeps one, has none now, or is over then. An end that the app itself wrote has a notice of its own (`limits_running_out`)."""
    advice, missing = only_recommends(rule), missing_from(rule)
    if advice and advice[2]:
        end, advises = advice[2], True
    elif missing and not over(rule, missing):
        end, advises = missing, False
    else:
        return None
    own = any(str(line.get('ends_on')) == end and ends_after_block_year(rule, line) for line in rule['lines'])
    return None if end <= str(day) or own else (end, advises)


def same_idea(rule, other):
    """Whether two rules limit the same thing, so "no number" in one can be an exception to the other: one entry, or the
    older entries and kinds it took over."""
    entry, broader = _entry(rule), _entry(other)
    if broader is not None:
        return other['id'] == rule['id'] or CATALOGUE_MAPPING.get(other['id']) == rule['id']
    return other['kind'] in {slot['kind'] for slots in entry['numbers'].values() for slot in slots if slot['field']}


def source_ids(limit):
    """The rules a converted personal limit is one person's part of."""
    return {pin['policy_id'] for line in limit['definition']['rule']['lines'] for pin in (line.get('source_bindings') or {}).values()}


def judgeable(record):
    """Whether a stored rule or personal limit can be read well enough to say if it has a number. A damaged one is not
    judged here, and never stops the pages that list the others."""
    try:
        policy = record if 'definition' in record else fact_policy(record)
        rule = policy['definition']['rule']
        missing_from(rule), _end(rule)
        return bool(rule['kind']) and isinstance(rule.get('lines', []), list)
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return False


def notice(record):
    """What is said about one stored rule or personal limit without a number, or None. `missing_from` is the first day it
    is true of: until then a number is in force or still to come."""
    policy = record if 'definition' in record else fact_policy(record)
    rule = policy['definition']['rule']
    waiting = policy.get('status') == 'proposed'
    # A waiting rule without a line can be approved; its check tells the approver.
    if (not policy.get('active', True) or (missing := missing_from(rule)) is None or missing and over(rule, missing)
            or waiting and not rule.get('lines')):
        return None
    start, end = _later(policy.get('starts_on'), missing or None), _earlier(policy.get('ends_on'), _end(rule))
    words, fix = (DATES_NEVER_MEET, DATES_NEVER_MEET_FIX) if has_disjoint_number(rule) else (NO_NUMBER, NO_NUMBER_FIX)
    return _said(policy, start, end, missing, effect='no_number', mandatory=True, correction=fix,
                 message=f'{words} {DUTY_RELATIVE_BLOCKED}' if waiting else words)


def _said(policy, start, end, missing, **words):
    return {'rule_id': policy['id'], 'name': policy.get('name'), 'status': policy.get('status'),
            'source_kind': 'fact' if policy.get('_fact_source') else 'policy', 'person_id': policy.get('_fact_person_id'),
            'workspace_id': policy['definition'].get('workspace_id'), 'catalogue_id': policy['definition']['rule']['id'],
            'line': None, 'line_id': None, 'starts_on': start and str(start), 'ends_on': end and str(end),
            'missing_from': missing, **words}


def advice_notice(policy):
    """What is said about one stored rule in force that only recommends, or None. A waiting one can be approved: its check
    tells the approver. A damaged one is not judged. `missing_from`: until then a number that must hold is in force or still
    to come."""
    try:
        days = only_recommends(policy['definition']['rule']) if policy.get('status', 'active') == 'active' and policy.get('active', True) else None
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        days = None
    if days is None:
        return None
    return _said(policy, _later(policy.get('starts_on'), days[0]), _earlier(policy.get('ends_on'), days[1]), days[2],
                 effect='advice_only', mandatory=False, message=ADVICE_ONLY, correction=ADVICE_ONLY_FIX)

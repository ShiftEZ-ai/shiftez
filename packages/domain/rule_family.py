"""One rule family held by several sources: a catalogue rule beside rota-only or older rules. Pure: which family a rule
belongs to, a source as it applies, and the lines of the one catalogue version that takes its place. Conversion is the
catalogue migration's (`lines_of`): a source whose lines would check anything else is refused, never approximated."""
from copy import deepcopy

from packages.contracts.rule_catalogue import CATALOGUE_MAPPING, catalogue_entry
from packages.contracts.schemas import LineNumber
from .conditions import active_rules, effective_severity
from .rule_catalogue_migration import (Kept, _derived, _earlier, _later, _line_safety, _same, _source_line, entry_of,
                                       lines_of)
from .rule_groups import normal
from .rule_lines import _kinds, duplicates

ROW_ID = '00000000-0000-4000-9000-000000000000'
# A bound's stricter side: two lines that both apply hold a person to the higher minimum and the lower maximum.
STRICTER = {'min': max, 'max': min}


def family_of(policy, version=1):
    """The entry of catalogue `version` this rule belongs to, or None when that catalogue has no place for it."""
    rule = policy['definition']['rule']
    if rule['kind'] == 'catalogue':
        if rule.get('catalogue_version', 1) == version:
            return rule['id']
        return CATALOGUE_MAPPING.get(rule['id']) if version == 2 else None
    try:
        entry_id = entry_of({**policy, 'definition': normal(policy['definition'])})
    except (Kept, ValueError, KeyError):
        return None
    return CATALOGUE_MAPPING.get(entry_id) if version == 2 else entry_id


def readable(policy):
    """Whether this stored rule reads as a rule at all: damaged settings must not stop the reading of the others."""
    try:
        rule = policy['definition']['rule']
        if rule['kind'] == 'catalogue':
            return isinstance(rule['id'], str) and all(isinstance(line['id'], str) for line in rule.get('lines') or [])
        normal(policy['definition'])
    except (AttributeError, KeyError, TypeError, ValueError):
        return False
    return True


def unread(policy):
    """A stand-in for a rule that is not `readable`: its kind and its rota, as far as they are known."""
    definition = policy['definition'] if isinstance(policy['definition'], dict) else {}
    rota = definition.get('workspace_id')
    return {**policy, 'definition': {'rule': {'kind': policy['kind']}, 'listed_only': True,
                                     'workspace_id': rota if isinstance(rota, str) else None}}


def may_hold(entry_id, version, kind):
    """Whether a rule of this kind can belong to the entry; which one it is in can need settings that do not read."""
    return any(slot['kind'] == kind for slots in catalogue_entry(entry_id, version)['numbers'].values() for slot in slots)


def as_applied(policy, rota=None):
    """A source as a department rule on the dates it really applies: a rota-only rule ends with its rota."""
    dates = rota or {}
    return {**policy, 'starts_on': _later(policy.get('starts_on'), dates.get('starts_on')),
            'ends_on': _earlier(policy.get('ends_on'), dates.get('ends_on')),
            'definition': {**policy['definition'], 'workspace_id': None}}


def periods_overlap(a, b):
    """Whether two (from, to) periods share a day; the end is not included and None is open."""
    return ((a[1] is None or b[0] is None or str(b[0]) < str(a[1]))
            and (b[1] is None or a[0] is None or str(a[0]) < str(b[1])))


def source_lines(policy, entry_id, version=1, week_start=0):
    """The catalogue lines that check exactly what `policy` (see `as_applied`) checks; Kept says why there are none."""
    definition = policy['definition']
    kind, stored = definition['rule']['kind'], definition.get('severity', 'mandatory')
    if effective_severity(kind, stored) != stored:
        raise Kept('safety_review')
    # A line carries no exception permission of its own; rules with exceptions are held before this.
    policy = {**policy, 'definition': {**definition, 'exception_allowed': False}}
    source_entry, lines = lines_of(policy)
    if version == 2:
        allowed = catalogue_entry(entry_id, 2)['line_settings']
        lines = [_source_line({'id': source_entry}, line) for line in lines]
        lines = [{**line, 'settings': {name: {key: value for key, value in settings.items() if key in allowed[name]}
                                       for name, settings in line['settings'].items() if name in allowed}} for line in lines]
    row = {'id': ROW_ID, 'kind': 'catalogue', 'status': 'active', 'active': True, 'revision': 1,
           'department_id': policy.get('department_id'), 'name': policy.get('name'),
           'starts_on': policy['starts_on'], 'ends_on': None,
           'definition': normal({'rule': {'kind': 'catalogue', 'id': entry_id, 'catalogue_version': version,
                                          'on': True, 'settings': {}, 'lines': lines}})}
    if not _same(policy, lines, active_rules([row]), ROW_ID, week_start):
        raise Kept('different_checks')
    return lines


def _number(number):
    return {'level': LineNumber.model_fields['level'].default, **number}


def _strictest(line, other):
    """The numbers that hold where both lines apply, or None when they do not read as one number each."""
    numbers = {}
    for key, number in line['numbers'].items():
        mine, theirs = _number(number), _number(other['numbers'][key])
        if mine == theirs:
            numbers[key] = number
        elif key in STRICTER and mine['level'] == theirs['level'] and None not in (mine.get('value'), theirs.get('value')):
            numbers[key] = {**number, 'value': STRICTER[key](mine['value'], theirs['value'])}
        else:
            return None
    return numbers


def _covers(line, other):
    return ((line.get('starts_on') is None or other.get('starts_on') and str(line['starts_on']) <= str(other['starts_on']))
            and (line.get('ends_on') is None or other.get('ends_on') and str(other['ends_on']) <= str(line['ends_on'])))


def _split(line, other, numbers):
    """`line` on its own dates before and after `other`, and once with `numbers` on the dates both apply."""
    parts = []
    if other.get('starts_on') and (line.get('starts_on') is None or str(line['starts_on']) < str(other['starts_on'])):
        parts.append({**deepcopy(line), 'ends_on': other['starts_on']})
    parts.append({**deepcopy(other), 'numbers': numbers})
    if other.get('ends_on') and (line.get('ends_on') is None or str(other['ends_on']) < str(line['ends_on'])):
        after = {**deepcopy(line), 'starts_on': other['ends_on']}
        parts.append({**after, 'id': _derived('family-after', line['id'], other['id'])} if parts[0]['id'] == line['id'] else after)
    return parts


def in_its_place(rule, line):
    """The lines of `rule` that say the same thing for the same people, places and days as `line`, on dates they share."""
    return [new for new in rule.get('lines') or [] if duplicates({**rule, 'lines': [new, line]})]


def combine(rule, added):
    """(lines, notes): the rule's lines with the sources' `added`, so no two are the same line on the same date. Where
    both applied, the strictest number holds, as it does today. A note says what changed on a line: `covered` (nothing
    to add), `strictest` (a safety line takes the stricter number on all its dates, because a run or a rest that crosses
    a split date would escape both parts), `split` (only the shared dates change), `same_line` (someone must choose)."""
    lines, notes = deepcopy(rule.get('lines') or []), []
    for new in added:
        same = [k for k, n in duplicates({**rule, 'lines': [*lines, new]}) if n == len(lines)]
        if not same:
            lines.append(new)
            continue
        old = lines[same[0]]
        numbers = _strictest(old, new) if len(same) == 1 and _covers(old, new) else None
        safety = _line_safety(rule['id'], rule.get('catalogue_version', 1), rule, old)
        note = {'line_id': old['id'], 'source_line_id': new['id']}
        if numbers is not None and numbers == old['numbers']:
            notes.append({'kind': 'covered', **note})
        elif numbers is not None and safety:
            lines[same[0]] = {**old, 'numbers': numbers}
            notes.append({'kind': 'strictest', **note})
        elif numbers is not None and 'block_quota' not in _kinds(rule, old) and not any(
                old.get(key) for key in ('source_bindings', 'source_default', 'overtime_pins')):
            lines[same[0]:same[0] + 1] = _split(old, new, numbers)
            notes.append({'kind': 'split', **note})
        else:
            lines.append(new)
            notes.append({'kind': 'same_line', **note})
    return lines, notes

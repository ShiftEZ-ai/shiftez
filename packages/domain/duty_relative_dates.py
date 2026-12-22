"""What a stored rule with a date relative to the duty does now.

Such a date is compared with a range counted from the same duty, so each comparison holds for every duty or for none
(tests/test_duty_relative_dates.py). New ones are refused; a stored one is only described here, never changed."""
from packages.contracts.schemas import (DUTY_RELATIVE_BLOCKED, DUTY_RELATIVE_EFFECTS, DUTY_RELATIVE_FIX, DUTY_RELATIVE_TOKENS,
                                        DUTY_RELATIVE_UNPROTECTED, safety_rule)

from .conditions import effective_severity


def _relative(leaf):
    value = leaf.get('value')
    return any(isinstance(v, dict) and v.get('kind') == 'relative' and v.get('token') in DUTY_RELATIVE_TOKENS
               for v in (value if isinstance(value, (list, tuple)) else [value]))


def _reduced(tree):
    """The tree with each such date replaced by its constant answer: True, False, or None while other conditions still
    decide; and the constants that were left out on the way."""
    if 'conditions' not in tree:
        return (tree.get('op') not in ('before', 'after') if _relative(tree) else None), set()
    every = tree.get('match', 'all') == 'all'
    parts = [_reduced(child) for child in tree.get('conditions') or ()]
    known, dropped = {value for value, _ in parts}, set().union(*(found for _, found in parts))
    if (not every) in known:
        return not every, set()
    if None in known:
        return None, dropped | (known - {None})
    return (every if parts else None), set()


def date_effect(tree):
    """'never', 'every_date', 'no_effect' (its other conditions alone decide), or None without such a date."""
    value, dropped = _reduced(tree)
    if value is None and not dropped:
        return None
    return 'never' if value is False else 'every_date' if value or True in dropped else 'no_effect'


def _trees(node):
    if isinstance(node, dict):
        if 'conditions' in node and isinstance(node['conditions'], list):
            yield node
        else:
            for value in node.values():
                yield from _trees(value)
    elif isinstance(node, (list, tuple)):
        for value in node:
            yield from _trees(value)


def _effect(node):
    found = {effect for tree in _trees(node) if (effect := date_effect(tree))}
    return next((effect for effect in DUTY_RELATIVE_EFFECTS if effect in found), None)


def notices(policy):
    """One notice per line of this rule that holds such a date; a rule switched off does nothing and has none."""
    from .rule_lines import _earlier, _later, _settings
    definition = policy['definition']
    rule = definition['rule']
    if rule['kind'] != 'catalogue':
        parts = [(None, {}, _effect([definition.get('scope') or {}, rule]),
                  effective_severity(rule['kind'], definition.get('severity', 'mandatory')) == 'mandatory')]
    elif rule.get('on', True):
        safety = safety_rule(definition)
        parts = [(n, line, _effect([line.get('who'), line.get('where'), _settings(rule, line)]),
                  safety or any((number.get('level') or 'mandatory') == 'mandatory' for number in (line.get('numbers') or {}).values()))
                 for n, line in enumerate(rule.get('lines') or ())]
    else:
        parts = []
    waiting = policy.get('status') == 'proposed'
    result = []
    for n, line, effect, mandatory in parts:
        if effect is None:
            continue
        ends = _earlier(policy.get('ends_on'), line.get('ends_on'))
        result.append({'rule_id': policy['id'], 'name': policy.get('name'), 'status': policy.get('status'),
                       'source_kind': 'fact' if policy.get('_fact_source') else 'policy', 'person_id': policy.get('_fact_person_id'),
                       'catalogue_id': rule['id'] if rule['kind'] == 'catalogue' else None, 'line': n, 'line_id': line.get('id'), 'effect': effect, 'mandatory': mandatory,
                       'starts_on': _text(_later(policy.get('starts_on'), line.get('starts_on'))), 'ends_on': _text(ends),
                       'message': ' '.join(filter(None, (
                           DUTY_RELATIVE_UNPROTECTED if effect == 'never' and mandatory else None, DUTY_RELATIVE_EFFECTS[effect],
                           DUTY_RELATIVE_BLOCKED if waiting else None))),
                       'correction': DUTY_RELATIVE_FIX})
    return result


def _text(day):
    return None if day is None else str(day)


def within(notice, starts_on, ends_on=None):
    """Whether the line can apply on a day in [starts_on, ends_on); no end: on that day or later."""
    return ((notice['ends_on'] is None or notice['ends_on'] > str(starts_on))
            and (ends_on is None or notice['starts_on'] is None or notice['starts_on'] < str(ends_on)))

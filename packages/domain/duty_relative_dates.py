"""What a stored rule with a date relative to the duty does now.

Such a date is compared with a range counted from the same duty, so each comparison holds for every duty or for none
(tests/test_duty_relative_dates.py). New ones are refused; a stored one is only described here, never changed."""
from packages.contracts.schemas import (DUTY_RELATIVE_BLOCKED, DUTY_RELATIVE_EFFECTS, DUTY_RELATIVE_FIX, DUTY_RELATIVE_TOKENS,
                                        DUTY_RELATIVE_UNPROTECTED)

from .conditions import active_rules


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


def _strongest(effects):
    return next((effect for effect in DUTY_RELATIVE_EFFECTS if effect in effects), None)


def _copy_effect(copy):
    """What such a date does to one rule as the checks read it. Where a rule asks for an amount among the duties that
    match, a date no duty matches does not switch it off: it still asks, and nothing counts."""
    definition = copy['definition']
    rule, scope = definition['rule'], date_effect((definition.get('scope') or {}).get('conditions') or {'conditions': []})
    if rule['kind'] == 'supervision_continuity' and scope == 'never':
        return 'never_met'
    if rule['kind'] == 'balance_goal' and rule.get('distribution') == 'share' and scope != 'never':
        share = date_effect(rule['within'])
        if share == 'never' and rule.get('share_bound', 'target') == 'target' and rule.get('target_share', .5) > 0:
            share = 'never_met'
        return _strongest({scope, share})
    return scope


def _parts(policy):
    """(line number, line, effect, mandatory) of each such line, read from the same copies as the rota check and the
    solver, so its strength and what it does cannot differ from theirs."""
    rule = policy['definition']['rule']
    if policy.get('status') == 'proposed':  # as if it were in force
        policy = {**policy, 'status': 'active', 'active': True}
    copies = active_rules([{'revision': 1, **policy}])
    lines = [(None, {}, copies)] if rule['kind'] != 'catalogue' else [
        (n, line, [copy for copy in copies if (copy.get('template_line') or {}).get('line') == n])
        for n, line in enumerate(rule.get('lines') or ())]
    for n, line, own in lines:
        found = [(effect, mandatory) for copy in own
                 if (mandatory := copy['definition'].get('severity', 'mandatory') == 'mandatory') or copy['definition'].get('strength') != 'off'
                 if (effect := _copy_effect(copy))]
        if not own and n is not None:  # a line that sets no number: whom it leaves without a limit
            found = [(effect, False) for tree in _trees([line.get('who'), line.get('where')]) if (effect := date_effect(tree))]
        if found:
            effect = _strongest({effect for effect, _ in found})
            yield n, line, effect, any(mandatory for one, mandatory in found if one == effect)


def notices(policy):
    """One notice per line of this rule that holds such a date; a rule switched off does nothing and has none."""
    from .rule_lines import _earlier, _later
    rule = policy['definition']['rule']
    if not rule.get('on', True) or policy.get('status') != 'proposed' and not policy.get('active', True):
        return []
    waiting = policy.get('status') == 'proposed'
    result = []
    for n, line, effect, mandatory in _parts(policy):
        starts = _later(policy.get('starts_on'), line.get('starts_on'))
        ends = _earlier(policy.get('ends_on'), line.get('ends_on'))
        if starts and ends and str(starts) >= str(ends):
            continue  # its dates and the rule's do not meet: it applies on no day at all
        result.append({'rule_id': policy['id'], 'name': policy.get('name'), 'status': policy.get('status'),
                       'source_kind': 'fact' if policy.get('_fact_source') else 'policy', 'person_id': policy.get('_fact_person_id'),
                       'workspace_id': policy['definition'].get('workspace_id'),
                       'catalogue_id': rule['id'] if rule['kind'] == 'catalogue' else None, 'line': n, 'line_id': line.get('id'), 'effect': effect, 'mandatory': mandatory,
                       'starts_on': _text(starts), 'ends_on': _text(ends),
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

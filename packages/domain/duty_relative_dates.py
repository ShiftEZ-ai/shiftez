"""What a stored rule with a date relative to the duty does now.

Such a date is compared with a range counted from the same duty, so each comparison holds for every duty or for none
(tests/test_duty_relative_dates.py). New ones are refused; a stored one is only described here, never changed."""
from packages.contracts.schemas import (DUTY_RELATIVE_BLOCKED, DUTY_RELATIVE_EFFECTS, DUTY_RELATIVE_FIX, DUTY_RELATIVE_TOKENS,
                                        DUTY_RELATIVE_UNPROTECTED, duty_relative_dates)

from .conditions import active_rules

STRONGEST = tuple(DUTY_RELATIVE_EFFECTS)
LAST = '~'  # after every date, for a copy with no end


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


def binding_copies(record):
    """Every copy of one stored rule or personal limit that the checks and the solver read; a waiting one as if it were in
    force. The one list the notices are written from: a rule with no copy asks for nothing, so nothing is said about it."""
    from .rule_lines import RuleBindingError
    waiting = record.get('status') == 'proposed'
    record = {'revision': 1, **record, **({'status': 'active'} if waiting else {})}
    if 'definition' in record:
        return active_rules([{**record, 'active': True} if waiting else record])
    try:
        return active_rules([], context={'scheduling_facts': [record]})
    except RuleBindingError:
        return []  # a personal amount of a goal changes that goal, and its own conditions are not read


def _dates(copy):
    """The days one copy can apply on, as [first, end): a quota also has the dates of its block. None: no day at all."""
    from .rule_lines import _earlier, _later
    rule = copy['definition']['rule']
    starts = _later(copy.get('starts_on'), rule.get('starts_on'))
    ends = _earlier(copy.get('ends_on'), rule.get('ends_on'))
    return None if starts and ends and str(starts) >= str(ends) else (str(starts or ''), str(ends or LAST))


def _joined(spans):
    """Spans that overlap or touch as one."""
    joined = []
    for start, end in sorted(spans):
        if joined and start <= joined[-1][1]:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return joined


def _parts(record, catalogue):
    """(line number, effect, mandatory, first day, end) of each line with such a date. A line whose numbers differ in
    strength or in dates has more than one, unless a stronger one covers the same days."""
    found = {}
    for copy in binding_copies(record):
        definition = copy['definition']
        mandatory = definition.get('severity', 'mandatory') == 'mandatory'
        if (mandatory or definition.get('strength') != 'off') and (effect := _copy_effect(copy)) and (span := _dates(copy)):
            line = copy['template_line']['line'] if catalogue else None
            found.setdefault(line, {}).setdefault((STRONGEST.index(effect), not mandatory), []).append(span)
    for line, parts in sorted(found.items(), key=lambda item: item[0] or 0):
        said = []
        for (effect, advisory), spans in sorted(parts.items()):
            for start, end in _joined(spans):
                if not any(e <= effect and a <= advisory and s <= start and end <= u for e, a, s, u in said):
                    said.append((effect, advisory, start, end))
                    yield line, STRONGEST[effect], not advisory, start, end


def notices(record):
    """One notice per line of this rule or personal limit that holds such a date; one switched off does nothing and has none."""
    if not duty_relative_dates(record):
        return []
    from .rule_lines import fact_policy
    policy = record if 'definition' in record else fact_policy(record)
    rule, waiting = policy['definition']['rule'], policy.get('status') == 'proposed'
    catalogue = rule['kind'] == 'catalogue'
    return [{'rule_id': policy['id'], 'name': policy.get('name'), 'status': policy.get('status'),
             'source_kind': 'fact' if policy.get('_fact_source') else 'policy', 'person_id': policy.get('_fact_person_id'),
             'workspace_id': policy['definition'].get('workspace_id'), 'catalogue_id': rule['id'] if catalogue else None,
             'line': n, 'line_id': rule['lines'][n].get('id') if catalogue else None, 'effect': effect, 'mandatory': mandatory,
             'starts_on': start or None, 'ends_on': None if end == LAST else end,
             'message': ' '.join(filter(None, (
                 DUTY_RELATIVE_UNPROTECTED if effect == 'never' and mandatory else None, DUTY_RELATIVE_EFFECTS[effect],
                 DUTY_RELATIVE_BLOCKED if waiting else None))),
             'correction': DUTY_RELATIVE_FIX}
            for n, effect, mandatory, start, end in _parts(record, catalogue)]


def within(notice, starts_on, ends_on=None):
    """Whether the line can apply on a day in [starts_on, ends_on); no end: on that day or later."""
    return ((notice['ends_on'] is None or notice['ends_on'] > str(starts_on))
            and (ends_on is None or notice['starts_on'] is None or notice['starts_on'] < str(ends_on)))

"""A stored rule that holds the name of a people tag its department does not have. conditions.with_tags reads a name as the
tag of the rule's own department, so nobody is found by such a name: a limit may then hold for fewer people than it says."""
from packages.contracts.schemas import UNKNOWN_TAG, UNKNOWN_TAG_LINE, UNKNOWN_TAG_RULE

from .conditions import absolute_values, effective_severity
from .rule_lines import _earlier, _later, when
from .rule_numbers import binds, judgeable


def tag_names(definition):
    """What the tag conditions and the older flat lists anywhere in it hold, as written and each once: names, or ids."""
    found, todo = {}, [definition or {}]
    while todo:
        value = todo.pop()
        if isinstance(value, dict):
            for group in (value.get('tags'), absolute_values(value) if value.get('field') == 'tags' else None):
                for name in group if isinstance(group, list) else ():
                    if isinstance(name, str):
                        found.setdefault(name.lower(), name)
            todo.extend(value.values())
        elif isinstance(value, list):
            todo.extend(value)
    return list(found.values())


def notices(record, tags):
    """One notice for each line of a rule in force and each name in it that is none of `tags`, the department's tags as
    {id: name}. A waiting rule has none: its check says whom it reaches."""
    if record.get('status', 'active') != 'active' or not record.get('active', True) or not judgeable(record):
        return []
    definition, known = record['definition'], {word.lower() for pair in tags.items() for word in pair}
    rule = definition['rule']
    if not rule.get('on', True):
        return []
    catalogue, lines = rule['kind'] == 'catalogue', rule.get('lines') or []
    parts = [(None, {**definition, 'rule': {**rule, 'lines': []}}), *((n, line) for n, line in enumerate(lines) if catalogue)]
    found = []
    for n, part in parts:
        names = sorted((name for name in tag_names(part) if name.lower() not in known), key=str.lower)
        if not names:
            continue
        start, end = when(rule, part) if n is not None else (None, None)
        start, end = _later(record.get('starts_on'), start), _earlier(record.get('ends_on'), end)
        held = [part] if n is not None else lines
        mandatory = (any(binds(rule, line, key) for line in held for key in line.get('numbers') or {}) if catalogue
                     else effective_severity(rule['kind'], definition.get('severity', 'mandatory')) == 'mandatory')
        found += [{'rule_id': record['id'], 'name': record.get('name'), 'status': record.get('status'), 'source_kind': 'policy', 'person_id': None,
                   'workspace_id': definition.get('workspace_id'), 'catalogue_id': rule['id'] if catalogue else None, 'line': n,
                   'line_id': part.get('id') if n is not None else None, 'effect': 'unknown_tag', 'mandatory': mandatory,
                   'starts_on': start and str(start), 'ends_on': end and str(end), 'message': UNKNOWN_TAG.format(name=name),
                   'correction': UNKNOWN_TAG_RULE if n is None else UNKNOWN_TAG_LINE} for name in names]
    return found

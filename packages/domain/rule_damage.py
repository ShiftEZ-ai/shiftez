"""Whether a stored rule or personal limit still matches the contract: yes or no, for its notice alone.

It says nothing about what the rota check does with a damaged one, changes no list, check or decision, and never raises."""
from datetime import date
from functools import lru_cache
import json
from uuid import UUID

from pydantic import ValidationError

from packages.contracts.schemas import (ALWAYS_MANDATORY_KINDS, NEVER_OVERRIDDEN, PRIMITIVE_MODELS, RULE_DAMAGED, RULE_DAMAGED_FIX, PolicyDefinition,
                                        RuleLine, SchedulingFactInput)

from .rule_serialization import stored_definition

_MODELS = {model.model_fields['kind'].annotation.__args__[0]: model for model in PRIMITIVE_MODELS}
_ANY = '00000000-0000-4000-8000-000000000000'  # which rule it is does not matter to the answer
_UNREAD = (KeyError, IndexError, TypeError, AttributeError, ValueError, OverflowError, RecursionError)
_FACT_KEYS = frozenset({'catalogue_id', 'catalogue_version', 'line', 'overtime_duty_cap', 'goal_ref', 'kind', 'person_id', 'calendar_entry_id',
                        'programme_id', 'exception_allowed', 'offer_source', 'offer_dates', 'interval'})


def damaged(record):
    """What the app notes for itself (`_`) is no part of the rule. It goes before the judge looks, or it would hide a damage."""
    body = 'definition' if 'definition' in record else 'data'
    try:
        return _damaged(json.dumps([body, stored_definition(record.get(body)), {key: record.get(key) for key in (
            'kind', 'person_id', 'calendar_entry_id', 'event_occurrence_id', 'starts_on', 'ends_on')}], default=str))
    except _UNREAD:
        return True


@lru_cache(maxsize=8192)
def _damaged(text):
    key, body, record = json.loads(text)
    record = {**record, 'id': _ANY, 'department_id': _ANY, 'name': '', 'revision': 1, 'status': 'active', key: body}
    try:
        return _rule_differs(record) if key == 'definition' else _fact_differs(record)
    except _UNREAD:
        return True


def _rule_differs(record):
    from .conditions import active_rules
    from .rule_lines import _valid
    # A linked quota set is healthy; the contract refuses it only for new rules.
    stored = {key: value for key, value in record['definition'].items() if key not in ('authoring_set_id', 'authoring_replaces')}
    if _types(PolicyDefinition, stored) or _settings_differ(stored['rule'], *(stored['rule'].get('lines') or ())):
        return True
    if stored['rule']['kind'] == 'catalogue' and stored.get('workspace_id'):
        # The contract refuses a catalogue rule for one rota only; a stored one is checked in its rota like any other rule.
        UUID(stored['workspace_id'])
        stored = {**stored, 'workspace_id': None}
    if stored['rule'].get('id') == 'fair_share':
        # An exception takes the number away; the level beside "no number" says nothing.
        stored = json.loads(json.dumps(stored))
        for key, number in (pair for line in stored['rule'].get('lines') or () for pair in (line.get('numbers') or {}).items()):
            if key != 'apply' and number.get('value') is None:
                number['level'] = 'medium'
    if _values(lambda: _valid(json.dumps(stored), stored_goal=True, resolved_catalogue_line=False)):
        return True
    if stored['rule']['kind'] == 'catalogue':
        # Its numbers and conditions, through the entry they belong to; also of a rule that is switched off.
        active_rules([{**record, 'definition': {**stored, 'rule': {**stored['rule'], 'on': True}}}])
    return False


def _settings_differ(*parts):
    """The settings of a catalogue rule and its lines are parts of the older single rules: read by those, types and names.
    A weight stored as text counts as its number in all the app does, so its type alone is no damage; `_values` reads it."""
    return any(issue['loc'] != ('weight',) or not isinstance(block['weight'], str) for part in parts for kind, block in (part.get('settings') or {}).items() if kind in _MODELS
               for issue in _types(_MODELS[kind], {**block, 'kind': kind}))


def _fact_differs(record):
    from .conditions import active_rules
    from .solver_rules import _fact_problem
    data = record['data']
    outer = {key: value for key, value in data.items() if key in SchedulingFactInput.model_fields and key not in ('kind', 'line')}
    if (_fact_problem(record) or data.keys() - _FACT_KEYS or _types(RuleLine, data['line']) or _settings_differ(data['line'])
            or _types(SchedulingFactInput, outer) or type(data.get('exception_allowed', False)) is not bool
            or _values(lambda: RuleLine.model_validate(data['line'], context={'historical': True}))):
        return True
    if record['kind'] != 'target':  # an amount of a goal is read as part of that goal
        active_rules([], context={'scheduling_facts': [record]})
    return False


def _errors(read):
    try:
        read()
        return []
    except ValidationError as error:
        return error.errors(include_input=False, include_url=False, include_context=False)


def _types(model, stored):
    """Types and names as they are stored. A date is stored as text; `_values` reads what it says."""
    return [issue for issue in _errors(lambda: model.model_validate_json(json.dumps(stored), strict=True, context={'historical': True}))
            if issue['type'].endswith('_type') and issue['type'] != 'date_type' or issue['type'] in ('extra_forbidden', 'literal_error')]


def _values(read):
    """Values, as the app reads what older releases stored. Advice whose measure is left out has a warning of its own."""
    return [issue for issue in _errors(read) if not (issue['type'] == 'missing' and 'balance_goal' in issue['loc'])]


def _protects(record):
    """Whether it is, or may be, a rule that protects someone. For the order of the notices alone."""
    from packages.contracts.rule_catalogue import catalogue_entry
    if 'definition' not in record:
        return record.get('kind') == 'protected_time'
    try:
        rule = record['definition']['rule']
        if rule['kind'] == 'catalogue':
            return bool(catalogue_entry(rule['id'], rule.get('catalogue_version', 1))['safety'])
        advice = record['definition'].get('severity') == 'advisory'  # one kind protects only when it is mandatory
        return any(kind in ALWAYS_MANDATORY_KINDS or kind in NEVER_OVERRIDDEN and not advice for kind in (rule['kind'], record['kind']))
    except _UNREAD:
        return record.get('kind') in NEVER_OVERRIDDEN or record.get('kind') == 'catalogue'


def _opens(record):
    """Whether the app's own sheet, where it is retired, can be drawn of it (tests/test_browser_rule_damage.py)."""
    try:
        if 'definition' not in record:
            return isinstance(record['data']['line'], dict)
        rule = record['definition']['rule']
        [date.fromisoformat(line.get('starts_on') or '2000-01-01') for line in rule.get('lines') or ()]
        return rule['kind'] != 'block_quota' or bool(rule['starts_on'] and rule['ends_on'])
    except _UNREAD:
        return False


def notices(record):
    """The notice of one stored rule or personal limit that is damaged. One switched off applies to nothing and has none."""
    policy = 'definition' in record
    if record.get('active' if policy else 'on', True) is False or not damaged(record):
        return []
    body = record['definition'] if policy and isinstance(record['definition'], dict) else {}
    return [{'rule_id': str(record.get('id') or ''), 'name': record.get('name'), 'status': record.get('status'), 'source_kind': 'policy' if policy else 'fact',
            'person_id': record.get('person_id'), 'workspace_id': body.get('workspace_id') if isinstance(body.get('workspace_id'), str) else None,
            'catalogue_id': None, 'line': None, 'line_id': None, 'effect': 'damaged', 'mandatory': _protects(record), 'opens': _opens(record),
            'starts_on': record.get('starts_on') and str(record['starts_on']), 'ends_on': record.get('ends_on') and str(record['ends_on']),
            'message': RULE_DAMAGED, 'correction': RULE_DAMAGED_FIX}]

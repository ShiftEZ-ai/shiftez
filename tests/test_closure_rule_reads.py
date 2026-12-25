"""Reading the closure rules expands no other catalogue rule."""
import copy

from packages.domain import conditions, recurrence, rule_lines


def catalogue_rule(ident, catalogue_id, numbers, settings):
    return {'id': ident, 'name': ident, 'department_id': 'D', 'revision': 1, 'status': 'active', 'active': True,
            'starts_on': '2026-01-01', 'ends_on': None, 'kind': 'catalogue', 'definition': {
                'severity': 'mandatory', 'strength': 'medium', 'exception_allowed': False, 'scope': {},
                'rule': {'kind': 'catalogue', 'catalogue_version': 2, 'id': catalogue_id, 'on': True, 'settings': {}, 'lines': [{
                    'id': ident + '-line', 'where': {'match': 'all', 'conditions': []}, 'weekdays': [0, 1, 2, 3, 4, 5, 6],
                    'numbers': numbers, 'settings': settings}]}}}


def test_closure_rules_are_read_without_expanding_the_others(monkeypatch):
    closure = {'allow_closure': True, 'auto_close': False, 'exclude_from_workload_targets': False,
               'block_when_mandatory_cover_affected': True}
    data = {'policies': [
        catalogue_rule('rest', 'weekends_in_a_row', {'max': {'value': 2, 'level': 'mandatory'}}, {}),
        catalogue_rule('closure', 'absence_closure', {'apply': {'value': None, 'level': 'mandatory'}}, {'absence_closure': closure}),
    ]}
    before = copy.deepcopy(data)
    everything = [policy for policy in conditions.active_rules(data['policies'], context=data)
                  if policy['definition']['rule']['kind'] == 'absence_closure']
    expanded, expand = [], rule_lines.expand
    monkeypatch.setattr(rule_lines, 'expand', lambda policy, *args, **kwargs: (
        expanded.append(policy['id']), expand(policy, *args, **kwargs))[1])
    found = recurrence.active_absence_closure_policies(data)
    assert found == tuple(everything) and len(found) == 1
    assert expanded == ['closure']
    assert data == before

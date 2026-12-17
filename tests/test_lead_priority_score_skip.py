"""The lead-only copy of a preferences line is scored once, as a lead item, never as an allocation item."""
import pytest

from packages.domain.allocation_score import SCALE, allocation_score_items
from packages.domain.conditions import active_rules
from tests.test_weighted_preferences import PREFERRED_LEAD, _components, _lead_requirement, _lead_snapshot, _rule

LINE = '00000000-0000-4000-8000-0000000022a1'


def _preferences(numbers):
    return {'id': 'preferences', 'name': 'Preferences', 'kind': 'catalogue', 'status': 'active', 'active': True,
            'department_id': 'd', 'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1,
            'definition': {'rule': {'kind': 'catalogue', 'id': 'preferences', 'catalogue_version': 2, 'lines': [
                {'id': LINE, 'who': {'conditions': [{'field': 'person_ids', 'values': [PREFERRED_LEAD]}]},
                 'numbers': numbers}]}}}


def _led_by(snapshot, preferred, alternate):
    first, second = snapshot['shifts'][0]['participants']
    first['team_lead'], second['team_lead'] = preferred, alternate
    return snapshot


def _items(snapshot):
    items = allocation_score_items({**snapshot, 'policies': active_rules(snapshot)})
    return [(item['person_id'], item['label'], item['weight'], item['loss']) for item in items
            if item['person_id'] == PREFERRED_LEAD and item['label'] in {'allocation preference', 'lead priority'}]


@pytest.mark.parametrize('numbers, allocation_weight', [
    ({'priority': {'value': 2, 'level': 'low'}, 'lead_priority': {'value': 8, 'level': 'medium'}}, 1),
    ({'lead_priority': {'value': 8, 'level': 'medium'}}, None),
], ids=['mixed-line', 'lead-only-line'])
def test_lead_only_copy_adds_only_the_lead_item(numbers, allocation_weight):
    snapshot = _led_by(_lead_snapshot([_lead_requirement(), _preferences(numbers)]), True, False)
    copies = [p['definition'] for p in active_rules(snapshot) if p['definition']['rule']['kind'] == 'allocation_preference']
    [lead_copy] = [d for d in copies if d['rule'].get('lead_priority')]
    assert (lead_copy['rule']['priority'], lead_copy['strength']) == (0, 'medium')
    lead_weight = 8 * 3  # lead priority times the default medium strength
    expected = [(PREFERRED_LEAD, 'lead priority', lead_weight, 0)]
    if allocation_weight is not None:
        expected.insert(0, (PREFERRED_LEAD, 'allocation preference', allocation_weight, 0))
    assert _items(snapshot) == expected


@pytest.mark.parametrize('lead_priority, labels', [(8, ['lead priority']), (0, ['allocation preference'])],
                         ids=['lead-copy-skipped', 'zero-priority-control-scored'])
def test_skip_is_selected_by_the_lead_priority_alone(lead_priority, labels):
    snapshot = _led_by(_lead_snapshot([
        _lead_requirement(),
        _rule('copy', {'kind': 'allocation_preference', 'priority': 0, 'lead_priority': lead_priority},
              scope={'person_id': PREFERRED_LEAD}),
    ]), True, False)
    assert [label for _, label, _, _ in _items(snapshot)] == labels


@pytest.mark.parametrize('fixed', [(), ('duty',)], ids=['open-duty', 'fixed-duty'])
@pytest.mark.parametrize('minimum, preferred, alternate', [
    (1, True, False), (1, False, True), (0, True, False), (0, False, False), (0, False, True),
], ids=['required-preferred', 'required-alternate', 'optional-preferred', 'optional-unled', 'optional-alternate'])
def test_lead_score_matches_the_solver_with_another_preference(fixed, minimum, preferred, alternate):
    requirement = _lead_requirement()
    requirement['definition']['rule']['minimum'] = minimum
    snapshot = _led_by(_lead_snapshot([
        requirement,
        _rule('avoid', {'kind': 'allocation_preference', 'priority': -1}, scope={'person_id': PREFERRED_LEAD}),
        _rule('lead', {'kind': 'allocation_preference', 'priority': 0, 'lead_priority': 8},
              scope={'person_id': PREFERRED_LEAD}),
    ]), preferred, alternate)
    labels = {(person, label) for person, label, _, _ in _items(snapshot)}
    assert (PREFERRED_LEAD, 'allocation preference') in labels
    assert ((PREFERRED_LEAD, 'lead priority') in labels) == (preferred or alternate)
    loss, _ = _components(snapshot, fixed=fixed)  # asserts the CP-SAT loss equals the review score
    assert 0 < loss <= 1
    if alternate:
        # The qualified preferred person was passed over, so the lead item carries its full loss.
        assert loss == pytest.approx(1)
        assert {label: value for _, label, _, value in _items(snapshot)}['lead priority'] == SCALE

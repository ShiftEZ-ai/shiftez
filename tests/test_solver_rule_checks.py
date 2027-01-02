from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from apps.api.auth import Actor
from apps.api.services.policies import check_policy
from packages.contracts.schemas import PolicyInput
from packages.domain.rule_lines import expand
from packages.domain.solver_rules import definition_issues, capability_catalogue, SUPPORTED_RULES
from .governance_support import identity


def catalogue_policy(version, entry, numbers, **settings):
    line = {'id': '00000000-0000-0000-0000-000000000001', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'numbers': {key: {'value': value, 'level': 'mandatory'} for key, value in numbers.items()}}
    rule = {'kind': 'catalogue', 'id': entry, 'catalogue_version': version, 'settings': settings, 'lines': [line]}
    return {'name': 'Test rule', 'owner': 'Coordinator', 'source': 'Synthetic check', 'starts_on': '2026-10-01',
            'definition': {'rule': rule}}


@pytest.mark.parametrize('version, entry', [(1, 'rest_between_duties'), (2, 'duty_spacing')])
@pytest.mark.parametrize('numbers', [{'min': 20, 'moon': 5}, {'moon': 5, 'min': 20}, {'moon': 5}])
@pytest.mark.parametrize('historical', [False, True])
def test_unknown_catalogue_number_is_reported_in_either_order(version, entry, numbers, historical):
    policy = catalogue_policy(version, entry, numbers)
    message = 'Value error, Line 1: Rest between duties has no moon number'
    expected = [{'field': 'definition.rule.catalogue', 'code': 'INVALID_RULE_DEFINITION', 'message': message}]
    assert definition_issues(policy['definition'], historical=historical) == expected
    with pytest.raises(ValidationError) as error:
        PolicyInput.model_validate(policy, context={'historical': historical})
    assert error.value.errors(include_url=False, include_input=False, include_context=False) == [
        {'loc': ('definition', 'rule', 'catalogue'), 'type': 'value_error', 'msg': message}]
    if not historical:
        actor = Actor('user', 'department', 'organisation', 'Coordinator', frozenset({'coordinator'}), None, 'session')
        result = check_policy(SimpleNamespace(info={}), actor, policy['definition'])
        assert result['compatible'] is False
        assert result['issues'] == expected


@pytest.mark.parametrize('version, entry', [(1, 'rest_between_duties'), (2, 'duty_spacing')])
def test_known_catalogue_number_still_passes(version, entry):
    policy = catalogue_policy(version, entry, {'min': 20})
    assert PolicyInput.model_validate(policy).definition.rule.lines[0].numbers['min'].value == 20
    assert definition_issues(policy['definition']) == definition_issues(policy['definition'], historical=True) == []


@pytest.mark.parametrize('version, entry, settings', [
    (1, 'duties_per_week', {}), (2, 'workload_limit', {'block_quota': {'metric': 'duties'}})])
@pytest.mark.parametrize('numbers', [{'min': 2, 'max': 5}, {'max': 5, 'min': 2}])
def test_catalogue_minimum_selects_quota_for_maximum_in_either_order(version, entry, settings, numbers):
    policy = catalogue_policy(version, entry, numbers, **settings)
    definition = PolicyInput.model_validate(policy).definition.model_dump(mode='json')
    assert list(definition['rule']['lines'][0]['numbers'].items()) == list(
        policy['definition']['rule']['lines'][0]['numbers'].items())
    assert definition_issues(definition) == definition_issues(definition, historical=True) == []
    rules = [copy['definition']['rule'] for copy in expand({'id': '', 'definition': definition})]
    assert [(rule['kind'], rule['comparison'], rule['amount']) for rule in rules] == [
        ('block_quota', 'minimum', 2), ('block_quota', 'maximum', 5)]


def test_definition_checks_reject_precision_and_illegal_rule_combinations():
    assert not definition_issues({'rule': {'kind': 'min_rest', 'hours': 12}})
    issues = definition_issues({'severity': 'advisory', 'rule': {
        'kind': 'allocation_preference', 'priority': 1, 'balance_weight': 0.1234567}})
    assert issues[0]['field'] == 'definition.rule.balance_weight'
    assert definition_issues({'severity': 'advisory', 'rule': {
        'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 2}})
    assert definition_issues({'rule': {'kind': []}})
    catalogue = capability_catalogue()
    assert set(catalogue['rule_kinds']) == SUPPORTED_RULES
    assert 'team_lead_requirement' in catalogue['rule_kinds']
    assert definition_issues({'severity': 'advisory', 'rule': {'kind': 'team_lead_requirement', 'minimum': 1}})
    assert catalogue['definition_schema']['properties']['rule']['discriminator']


def test_unsaved_check_and_save_share_compatibility_and_permissions(h):
    client = h.client('coordinator')
    definition = {'severity': 'advisory', 'rule': {
        'kind': 'allocation_preference', 'priority': 1, 'balance_weight': 0.1234567}}
    response = client.post('/api/policies/check', json={'definition': definition})
    assert response.status_code == 200, response.text
    assert not response.json()['compatible']
    assert response.json()['feasibility'] == 'not_checked'
    result = h.command('coordinator', 'policy.create', {
        'name': 'Clinic preference', 'owner': 'FM coordinator',
        'source': 'Constructed rule check', 'starts_on': '2026-09-01',
        'definition': definition}, status=422)
    assert result['error']['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    definition['rule']['balance_weight'] = 0.25
    assert client.post('/api/policies/check', json={'definition': definition}).json()['compatible']
    assert h.client('staff').post('/api/policies/check', json={'definition': definition}).status_code == 403
    assert h.client('staff').get('/api/policies/capabilities').status_code == 403
    assert client.get('/api/policies/capabilities').status_code == 200

@pytest.mark.parametrize('role', ['admin', 'coordinator', 'approver', 'credentialer', 'programme_lead', 'auditor', 'staff', 'operator'])
def test_capability_metadata_readers_do_not_gain_unsaved_policy_check_permission(h, role):
    if role not in h.seed['identities']:
        identity(h, role, [role])
    client = h.client(role)
    readable = role in ('admin', 'coordinator', 'approver', 'programme_lead', 'auditor')
    response = client.get('/api/policies/capabilities')
    assert response.status_code == (200 if readable else 403), response.text
    if readable:
        expected = capability_catalogue()
        assert response.json()['rule_kinds'] == expected['rule_kinds']
        assert response.json()['definition_schema'] == expected['definition_schema']
    # Reading static schemas must not grant the separate unsaved-check operation.
    checked = client.post('/api/policies/check', json={'definition': {'rule': {'kind': 'min_rest', 'hours': 12}}})
    assert checked.status_code == (200 if role in ('admin', 'coordinator', 'approver') else 403), checked.text
    if checked.status_code == 200:
        assert checked.json()['compatible'] is True

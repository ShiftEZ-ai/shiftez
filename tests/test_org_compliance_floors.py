from datetime import date, datetime, timezone

import pytest
from pydantic import ValidationError

from apps.api.services.org_floors import projected
from apps.api import models as m
from packages.contracts import schemas as s
from packages.domain.conditions import active_rules
from packages.domain.rule_map import adjusted_rules


def floor_input(**definition):
    return s.OrganisationComplianceFloorInput.model_validate({
        'name': 'Minimum rest', 'kind': 'min_rest', 'starts_on': date(2026, 1, 1),
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}, **definition},
    })


def test_floor_contract_rejects_advisory_and_department_scope():
    with pytest.raises(ValidationError, match='always mandatory'):
        floor_input(severity='advisory')
    with pytest.raises(ValidationError, match='department-local'):
        floor_input(scope={'service_ids': ['service']})


def test_active_floor_is_mandatory_and_cannot_be_overridden():
    row = m.OrganisationComplianceFloor(
        id='floor', organisation_id='org', name='Minimum rest', kind='min_rest', status='active', revision=1,
        definition={'schema_version': 1, 'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 11}},
        starts_on=date(2026, 1, 1), ends_on=None, proposed_by='identity', approved_by='approver',
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc), updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        retired_at=None,
    )
    policy = projected(row, as_of=date(2026, 2, 1))
    policy['definition']['overrides'] = ['local-rule']
    local = {'id': 'local-rule', 'name': 'Local', 'kind': 'max_hours', 'status': 'active', 'active': True,
             'definition': {'scope': {}, 'severity': 'advisory', 'rule': {'kind': 'max_hours', 'hours': 20},
                            'overrides': []}}
    rules = active_rules([local, policy])
    floor = next(rule for rule in rules if rule['id'] == 'floor')
    assert floor['org_floor'] is True
    assert floor['definition']['severity'] == 'mandatory'
    assert floor['definition']['overrides'] == []


def test_rota_adjustment_rejects_organisation_floor():
    policy = {'id': 'floor', 'org_floor': True, 'definition': {'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 11}}}
    with pytest.raises(ValueError, match='cannot be adjusted'):
        adjusted_rules(policy, [{'policy_id': 'floor', 'mode': 'off'}])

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


def test_local_policy_cannot_override_restriction_organisation_floor():
    row = m.OrganisationComplianceFloor(
        id='restriction-floor', organisation_id='org', name='No Sunday cover', kind='restriction', status='active',
        revision=1,
        definition={'schema_version': 1, 'scope': {'weekdays': [6]}, 'severity': 'mandatory',
                    'rule': {'kind': 'restriction'}},
        starts_on=date(2026, 1, 1), ends_on=None, proposed_by='identity', approved_by='approver',
        created_at=datetime(2026, 1, 1, tzinfo=timezone.utc), updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        retired_at=None,
    )
    floor_policy = projected(row, as_of=date(2026, 2, 1))
    local_override = {
        'id': 'local-override', 'name': 'Local override attempt', 'kind': 'restriction', 'status': 'active',
        'active': True,
        'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'restriction'},
                       'overrides': ['restriction-floor']},
    }
    rules = active_rules([floor_policy, local_override])
    assert any(rule['id'] == 'restriction-floor' and rule.get('org_floor') for rule in rules)


def test_scheduling_rule_inputs_includes_active_org_floors_and_isolates_orgs(h):
    from apps.api.db import transaction
    from apps.api.snapshots import scheduling_rule_inputs
    from .governance_support import identity
    from .test_organisation_isolation import create_sibling_department

    sibling = create_sibling_department(h)
    proposer = identity(h, 'floor_proposer', [s.INSTALLATION_ADMIN_ROLE])
    approver = identity(h, 'floor_approver', [s.INSTALLATION_ADMIN_ROLE])
    origin = {'origin': h.settings.public_origin}

    proposer_client = h.client('floor_proposer')
    approver_client = h.client('floor_approver')
    proposer_headers = {**origin, 'x-csrf-token': proposer_client.cookies['rota_csrf']}
    approver_headers = {**origin, 'x-csrf-token': approver_client.cookies['rota_csrf']}

    with transaction(h.app.state.engine) as db:
        rev_before = db.get(m.Organisation, h.seed['organisation_id']).input_revision

    proposed = proposer_client.post('/api/organisation/compliance-floors', headers=proposer_headers, json={
        'name': 'Organisation 11h rest floor', 'kind': 'min_rest', 'starts_on': '2026-01-01',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}}, 'reason': 'Synthetic org safety floor',
    })
    assert proposed.status_code == 200, proposed.text
    floor_id = proposed.json()['id']

    # Proposed floors do not bind scheduling_rule_inputs yet.
    with transaction(h.app.state.engine) as db:
        assert not any(p['id'] == floor_id for p in scheduling_rule_inputs(db, [h.seed['department_id']])['policies'])

    # Self-approval is refused.
    self_approve = proposer_client.post(f'/api/organisation/compliance-floors/{floor_id}/activate',
                                        headers=proposer_headers)
    assert self_approve.status_code == 409 and self_approve.json()['error']['code'] == 'INDEPENDENT_APPROVAL'

    # Independent installation admin activates the floor.
    activated = approver_client.post(f'/api/organisation/compliance-floors/{floor_id}/activate',
                                     headers=approver_headers)
    assert activated.status_code == 200 and activated.json()['status'] == 'active'

    # Seed another organisation with its own active floor to prove strict tenant isolation.
    with transaction(h.app.state.engine, write=True) as db:
        other_org = m.Organisation(name='Synthetic Other Org', timezone='UTC')
        db.add(other_org)
        db.flush()
        other_dept = m.Department(organisation_id=other_org.id, name='Synthetic Other Dept')
        db.add(other_dept)
        db.flush()
        other_floor = m.OrganisationComplianceFloor(
            organisation_id=other_org.id, name='Foreign org floor', kind='min_rest', status='active',
            definition={'schema_version': 1, 'scope': {}, 'severity': 'mandatory', 'strength': 'medium',
                        'balance_between_people': True, 'exception_allowed': False,
                        'rule': {'kind': 'min_rest', 'hours': 14},
                        'overrides': [], 'per_person': [], 'listed_only': False},
            starts_on=date(2026, 1, 1), proposed_by=proposer, approved_by=approver,
        )
        db.add(other_floor)
        db.flush()
        other_floor_id = other_floor.id

    # Both the primary and sibling departments receive the active org floor via scheduling_rule_inputs();
    # the foreign organisation's floor never appears.
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Organisation, h.seed['organisation_id']).input_revision > rev_before
        for dept_id in (h.seed['department_id'], sibling['id']):
            inputs = scheduling_rule_inputs(db, [dept_id])
            by_id = {p['id']: p for p in inputs['policies']}
            assert floor_id in by_id, dept_id
            assert other_floor_id not in by_id, dept_id
            floor = by_id[floor_id]
            assert floor['org_floor'] is True
            assert floor['mandatory'] is True
            assert floor['definition']['severity'] == 'mandatory'
            assert floor['definition']['exception_allowed'] is False
            assert floor['definition']['overrides'] == []
            assert any(r['id'] == floor_id for r in active_rules(inputs, overrides=False))

    # Retiring removes it from scheduling_rule_inputs(); restoring brings it back.
    retired = approver_client.post(f'/api/organisation/compliance-floors/{floor_id}/retire', headers=approver_headers)
    assert retired.status_code == 200 and retired.json()['status'] == 'retired'
    with transaction(h.app.state.engine) as db:
        assert not any(p['id'] == floor_id for p in scheduling_rule_inputs(db, [h.seed['department_id']])['policies'])

    restored = approver_client.post(f'/api/organisation/compliance-floors/{floor_id}/restore', headers=approver_headers)
    assert restored.status_code == 200 and restored.json()['status'] == 'active'
    with transaction(h.app.state.engine) as db:
        assert any(p['id'] == floor_id for p in scheduling_rule_inputs(db, [h.seed['department_id']])['policies'])

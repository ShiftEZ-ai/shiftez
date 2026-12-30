from copy import deepcopy

from packages.domain.rule_lines import cross_policy_rule_findings


def policy(ident, kind='max_duties', value=4, *, scope=None, starts_on='2026-01-01', ends_on=None,
           status='active', organisation_id='org', department_id='dept', replaces_id=None):
    rule = {'kind': kind, 'maximum': value} if kind == 'max_duties' else {'kind': kind, 'hours': value}
    definition = {'scope': scope or {}, 'severity': 'mandatory', 'rule': rule}
    if replaces_id:
        definition['replaces_id'] = replaces_id
    return {'id': ident, 'revision': 1, 'organisation_id': organisation_id, 'department_id': department_id,
            'status': status, 'active': True, 'starts_on': starts_on, 'ends_on': ends_on,
            'definition': definition}


def test_cross_policy_finding_has_exact_lifecycle_and_interval_without_mutation():
    before = policy('before', value=4, ends_on='2026-04-01')
    successor = policy('successor', value=3, starts_on='2026-03-01')
    snapshot = deepcopy([before, successor])

    findings = cross_policy_rule_findings(snapshot, tenant_id='org', department_id='dept')

    assert snapshot == [before, successor]
    finding = findings[0]
    assert finding['category'] == 'precedence_conflict'
    assert (finding['predecessor_id'], finding['successor_id']) == ('before', 'successor')
    assert finding['overlapping_effective_interval'] == {'starts_on': '2026-03-01', 'ends_on': '2026-04-01'}
    assert finding['before_numeric_strictness']['value'] == 4
    assert finding['after_numeric_strictness']['value'] == 3


def test_duplicate_semantic_rules_are_deterministic():
    rows = [policy('a'), policy('b')]

    findings = cross_policy_rule_findings(rows, tenant_id='org', department_id='dept')

    assert len(findings) == 1
    assert findings[0]['category'] == 'duplicate'
    assert (findings[0]['predecessor_id'], findings[0]['successor_id']) == ('a', 'b')


def test_narrow_weaker_mandatory_rule_cannot_lower_broader_floor():
    floor = policy('floor', kind='min_rest', value=12)
    weaker = policy('clinic', kind='min_rest', value=10, scope={'service_ids': ['clinic']}, replaces_id='floor')
    finding = cross_policy_rule_findings([floor, weaker], tenant_id='org', department_id='dept')[0]

    assert finding['category'] == 'weakens_mandatory_floor'
    assert finding['precedence_tier'] == {'predecessor': 1, 'successor': 2}


def test_narrow_stricter_rule_is_allowed_and_other_tenant_is_isolated():
    floor = policy('floor', kind='min_rest', value=12)
    stricter = policy('clinic', kind='min_rest', value=14, scope={'service_ids': ['clinic']}, replaces_id='floor')
    foreign = policy('foreign', kind='min_rest', value=1, organisation_id='other', replaces_id='floor')

    findings = cross_policy_rule_findings([floor, stricter, foreign], tenant_id='org', department_id='dept')

    assert not [item for item in findings if item['category'] == 'weakens_mandatory_floor']
    assert all('foreign' not in (item['predecessor_id'], item['successor_id']) for item in findings)


def test_policy_check_api_rejects_a_weaker_successor_against_an_active_rule(h):
    h.policy({'kind': 'min_rest', 'hours': 12})

    response = h.client('coordinator').post('/api/policies/check', json={'definition': {
        'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 10},
    }})

    assert response.status_code == 200
    payload = response.json()
    assert not payload['compatible']
    assert any(item['category'] == 'weakens_mandatory_floor' for item in payload['issues'])
    assert payload['lifecycle_findings'][0]['predecessor_revision'] == 1

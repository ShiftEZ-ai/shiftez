from copy import deepcopy

from packages.contracts.schemas import PolicyDefinition
from packages.domain.rule_lines import binding_strictness, cross_policy_rule_findings


def policy(ident, kind='max_duties', value=4, *, scope=None, starts_on='2026-01-01', ends_on=None,
           status='active', organisation_id='org', department_id='dept', replaces_id=None,
           org_floor=False, workspace_id=None):
    rule = {'kind': kind, 'maximum': value} if kind == 'max_duties' else {'kind': kind, 'hours': value}
    definition = {'scope': scope or {}, 'severity': 'mandatory', 'rule': rule}
    if replaces_id:
        definition['replaces_id'] = replaces_id
    if org_floor:
        definition['org_floor'] = True
    if workspace_id is not None:
        definition['workspace_id'] = workspace_id
    row = {'id': ident, 'revision': 1, 'organisation_id': organisation_id, 'department_id': department_id,
           'status': status, 'active': True, 'starts_on': starts_on, 'ends_on': ends_on,
           'definition': definition}
    if org_floor:
        row['org_floor'] = True
    return row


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


def test_narrower_minimum_cover_is_additive_without_replacement():
    broad = policy('broad', kind='minimum_cover', value=2, scope={'assignment_type_ids': ['clinic']})
    qualified = policy('qualified', kind='minimum_cover', value=1,
                      scope={'assignment_type_ids': ['clinic'], 'capability_ids': ['advanced']})
    broad['definition']['rule'] = {'kind': 'minimum_cover', 'minimum': 2}
    qualified['definition']['rule'] = {'kind': 'minimum_cover', 'minimum': 1}

    findings = cross_policy_rule_findings([broad, qualified], candidate_id='qualified',
                                          tenant_id='org', department_id='dept')

    assert len(findings) == 1
    assert findings[0]['category'] == 'overlap'


def test_narrow_stricter_rule_is_allowed_and_other_tenant_is_isolated():
    floor = policy('floor', kind='min_rest', value=12)
    stricter = policy('clinic', kind='min_rest', value=14, scope={'service_ids': ['clinic']}, replaces_id='floor')
    foreign = policy('foreign', kind='min_rest', value=1, organisation_id='other', replaces_id='floor')

    findings = cross_policy_rule_findings([floor, stricter, foreign], tenant_id='org', department_id='dept')

    assert not [item for item in findings if item['category'] == 'weakens_mandatory_floor']
    assert all('foreign' not in (item['predecessor_id'], item['successor_id']) for item in findings)


def test_broader_weaker_successor_does_not_weaken_a_narrower_stricter_floor():
    tagged = policy('tagged', kind='min_rest', value=11,
                    scope={'tags': ['night-team']})
    baseline = policy('baseline', kind='min_rest', value=10)

    findings = cross_policy_rule_findings([tagged, baseline], candidate_id='baseline',
                                          tenant_id='org', department_id='dept')

    assert len(findings) == 1
    assert findings[0]['category'] != 'weakens_mandatory_floor'
    assert findings[0]['precedence_tier'] == {'predecessor': 2, 'successor': 1}
    assert findings[0]['predecessor_strictly_broader'] is False


def test_policy_check_api_rejects_a_weaker_successor_against_an_active_rule(h):
    active = h.policy({'kind': 'min_rest', 'hours': 12})

    response = h.client('coordinator').post('/api/policies/check', json={'definition': {
        'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 10},
    }})

    assert response.status_code == 200
    payload = response.json()
    assert not payload['compatible']
    assert any(item['category'] == 'weakens_mandatory_floor' for item in payload['issues'])
    assert payload['lifecycle_findings'][0]['predecessor_revision'] >= 1

    # Checking the existing policy by policy_id does not self-collide and supports compact reply.
    self_full = h.client('coordinator').post('/api/policies/check', json={
        'policy_id': active['id'], 'definition': active['definition'],
    })
    self_compact = h.client('coordinator').post('/api/policies/check', json={
        'policy_id': active['id'], 'definition': active['definition'], 'reply': 'compact',
    })
    assert self_full.status_code == self_compact.status_code == 200
    assert self_full.json()['compatible'] is True
    assert self_compact.json() == {k: v for k, v in self_full.json().items() if k != 'reach_details'}

    # Non-overlapping preview interval before active starts_on (2020-01-01) does not collide.
    before_window = h.client('coordinator').post('/api/policies/check', json={
        'starts_on': '2019-01-01', 'ends_on': '2019-12-31',
        'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 10}},
    })
    assert before_window.status_code == 200
    assert before_window.json()['compatible'] is True

    # Saving a narrower weaker rule against a broader active mandatory floor is rejected.
    refused = h.command('coordinator', 'policy.create', {
        'name': 'Narrow weaker rest', 'owner': 'Rule coordinator', 'source': 'Synthetic floor test',
        'starts_on': '2026-01-01',
        'definition': {'scope': {'service_ids': [h.seed['services'][0]]},
                       'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 10}},
    }, status=422)
    assert refused['error']['code'] == 'SOLVER_RULE_INCOMPATIBLE'
    assert any(item['category'] == 'weakens_mandatory_floor' for item in refused['error']['details'])


def test_validated_scope_defaults_conditions_tiers_and_schedule_dimensions():
    clinic_id = '00000000-0000-4000-8000-000000000001'
    ward_id = '00000000-0000-4000-8000-000000000002'
    broad_def = PolicyDefinition.model_validate({'rule': {'kind': 'min_rest', 'hours': 12}}).model_dump(mode='json')
    cond_def = PolicyDefinition.model_validate({
        'scope': {
            'service_id': clinic_id,
            'conditions': {'match': 'all', 'conditions': [
                {'field': 'service_ids', 'values': [clinic_id, ward_id], 'op': 'any'},
                {'field': 'service_ids', 'values': [clinic_id], 'op': 'any'},
            ]},
        },
        'rule': {'kind': 'min_rest', 'hours': 10},
    }).model_dump(mode='json')
    broad = policy('z-broad', kind='min_rest', value=12, scope=broad_def['scope'])
    scoped = policy('a-scoped', kind='min_rest', value=10, scope=cond_def['scope'])

    findings = cross_policy_rule_findings([broad, scoped], tenant_id='org', department_id='dept')
    assert len(findings) == 1
    assert findings[0]['category'] == 'weakens_mandatory_floor'
    assert findings[0]['precedence_tier'] == {'predecessor': 1, 'successor': 2}
    assert findings[0]['scope']['successor'][1] == [0, 1, 2, 3, 4, 5, 6]

    # Distinct weekdays are not falsely marked duplicate.
    monday = policy('mon', kind='max_duties', value=4, scope={'weekdays': [0]})
    weekdays = policy('wk', kind='max_duties', value=4, scope={'weekdays': [0, 1, 2, 3, 4]})
    schedule_findings = cross_policy_rule_findings([monday, weekdays], tenant_id='org', department_id='dept')
    assert len(schedule_findings) == 1
    assert schedule_findings[0]['category'] == 'overlap'


def test_all_safety_strictness_kinds_and_two_sided_rules_are_floor_checked():
    cases = (
        ('min_rest', {'hours': 12}, {'hours': 10}),
        ('max_consecutive_duty_days', {'assignment_type_ids': ['night'], 'maximum': 4},
         {'assignment_type_ids': ['night'], 'maximum': 5}),
        ('rest_after_duty_run', {'assignment_type_ids': ['night'], 'run_days': 2, 'hours': 48},
         {'assignment_type_ids': ['night'], 'run_days': 2, 'hours': 24}),
        ('handover_overlap', {'service_id': 's', 'from_type_id': 'a', 'from_start': '08:00',
                              'to_type_id': 'b', 'to_start': '09:00', 'minutes': 30},
                             {'service_id': 's', 'from_type_id': 'a', 'from_start': '08:00',
                              'to_type_id': 'b', 'to_start': '09:00', 'minutes': 15}),
        ('minimum_cover', {'minimum': 3}, {'minimum': 2}),
        ('maximum_participants', {'maximum': 2}, {'maximum': 4}),
        ('supervision_limit', {'mode': 'capacity', 'trainee_category_ids': ['jr'], 'maximum': 2},
                              {'mode': 'capacity', 'trainee_category_ids': ['jr'], 'maximum': 3}),
        ('team_lead_requirement', {'minimum': 2, 'maximum': 3}, {'minimum': 1, 'maximum': 3}),
    )
    for kind, before_rule, after_rule in cases:
        before = policy('z-before', kind=kind, starts_on='2026-02-01')
        after = policy('a-after', kind=kind, starts_on=None)
        before['definition']['rule'] = {'kind': kind, **before_rule}
        after['definition']['rule'] = {'kind': kind, **after_rule}
        finding = cross_policy_rule_findings([before, after], candidate_id='a-after',
                                             tenant_id='org', department_id='dept')[0]
        assert finding['category'] == 'weakens_mandatory_floor', kind
        assert (finding['predecessor_id'], finding['successor_id']) == ('z-before', 'a-after')

    # Distinct qualifiers (e.g. different run_days) do not falsely collide.
    run_two = policy('r2', kind='rest_after_duty_run')
    run_four = policy('r4', kind='rest_after_duty_run')
    run_two['definition']['rule'] = {'kind': 'rest_after_duty_run', 'assignment_type_ids': ['night'],
                                     'run_days': 2, 'hours': 48}
    run_four['definition']['rule'] = {'kind': 'rest_after_duty_run', 'assignment_type_ids': ['night'],
                                      'run_days': 4, 'hours': 24}
    assert cross_policy_rule_findings([run_two, run_four], tenant_id='org', department_id='dept') == []

    # binding_strictness remains scoped to single-scalar _BINDING_STRICTNESS kinds.
    assert binding_strictness({'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 2}}}) is None


def test_explicit_department_replacement_vs_immutable_org_floor():
    # Relaxing a non-safety numeric rule via explicit replaces_id is allowed.
    old_cap = policy('old-cap', kind='max_duties', value=4)
    relaxed_cap = policy('new-cap', kind='max_duties', value=6, replaces_id='old-cap')
    cap_findings = cross_policy_rule_findings([old_cap, relaxed_cap], candidate_id='new-cap',
                                              tenant_id='org', department_id='dept')
    assert len(cap_findings) == 1
    assert cap_findings[0]['category'] == 'overlap'
    assert cap_findings[0]['explicit_replacement'] is True

    # Same-scope department safety replacement via replaces_ids defers to two-person approval workflow.
    old_safety = policy('old-rest', kind='min_rest', value=12)
    new_safety = policy('new-rest', kind='min_rest', value=10)
    dept_findings = cross_policy_rule_findings([old_safety, new_safety], candidate_id='new-rest',
                                               tenant_id='org', department_id='dept', replaces_ids=['old-rest'])
    assert len(dept_findings) == 1
    assert dept_findings[0]['category'] == 'overlap'
    assert dept_findings[0]['explicit_replacement'] is True

    # Immutable org_floor cannot be weakened even when replaces_id names it or UUID sorts earlier.
    org_floor = policy('z-floor', kind='min_rest', value=12, department_id=None, org_floor=True)
    local_weaker = policy('a-local', kind='min_rest', value=10, replaces_id='z-floor')
    floor_findings = cross_policy_rule_findings([org_floor, local_weaker], tenant_id='org', department_id='dept')
    assert len(floor_findings) == 1
    assert floor_findings[0]['category'] == 'weakens_mandatory_floor'
    assert floor_findings[0]['predecessor_org_floor'] is True


def test_existing_policy_candidate_identity_does_not_self_collide():
    existing = policy('existing', kind='min_rest', value=12)
    assert cross_policy_rule_findings([existing], candidate_id='existing',
                                      tenant_id='org', department_id='dept') == []


def test_lifecycle_is_fail_closed_for_missing_tenant_and_private_or_other_workspace():
    floor = policy('floor', kind='min_rest', value=12, organisation_id=None)
    other = policy('other', kind='min_rest', value=12, scope={'weekdays': [1]})
    private = policy('private', kind='min_rest', value=12, workspace_id='private')
    candidate = policy('candidate', kind='min_rest', value=10, workspace_id='shared')

    findings = cross_policy_rule_findings([floor, other, private, candidate], candidate_id='candidate',
                                          tenant_id='org', department_id='dept', workspace_id='shared')
    assert len(findings) == 1
    assert findings[0]['predecessor_id'] == 'other'

    # Department-wide check ignores workspace-scoped policies.
    dept_candidate = policy('dept-candidate', kind='min_rest', value=10)
    dept_findings = cross_policy_rule_findings([private, dept_candidate], candidate_id='dept-candidate',
                                               tenant_id='org', department_id='dept')
    assert dept_findings == []


def test_candidate_comparisons_preserve_order_and_each_expanded_copy(monkeypatch):
    from packages.domain import rule_lines

    rows = [policy(ident, status='proposed') for ident in ('z', 'a', 'middle', 'b')]
    for row in rows:
        row['definition']['per_person'] = [
            {'person_id': 'one', 'amount': 5, 'ends_on': '2026-05-01'},
            {'person_id': 'one', 'amount': 6, 'starts_on': '2026-05-01'},
            {'person_id': 'two', 'amount': 7},
        ]
    rows.extend([policy('private', workspace_id='hidden'), policy('foreign', organisation_id='other'),
                 policy('elsewhere', department_id='different'), policy('rest', kind='min_rest', value=12)])
    snapshot = deepcopy(rows)
    options = dict(candidate_id='middle', tenant_id='org', department_id='dept', replaces_ids=('b',))
    all_findings = cross_policy_rule_findings(rows, **options)
    expected = [item for item in all_findings if 'middle' in (item['predecessor_id'], item['successor_id'])]
    assert len(all_findings) > len(expected) > 0
    assert {item['predecessor_id'] for item in expected} == {'a', 'b', 'z'}
    assert any(item['explicit_replacement'] for item in expected)
    assert sum(item['category'] == 'duplicate' for item in expected) == 6

    parsed, compared = [], []
    atoms, relation = rule_lines._lifecycle_scope_atoms, rule_lines._lifecycle_scope_relation

    def parse(scope):
        parsed.append(scope)
        return atoms(scope)

    def compare(left, right):
        compared.append((left, right))
        return relation(left, right)

    monkeypatch.setattr(rule_lines, '_lifecycle_scope_atoms', parse)
    monkeypatch.setattr(rule_lines, '_lifecycle_scope_relation', compare)
    actual = cross_policy_rule_findings(rows, candidate_only=True, **options)
    assert actual == expected
    actual[0]['scope']['successor'][0].clear()
    actual[0]['scope']['successor'][1].clear()
    assert actual[1:] == expected[1:]
    assert rows == snapshot
    # Four copies per rule. The two half-open periods for person one never overlap.
    assert len(parsed) == 4 * 4
    assert len(compared) == 3 * (4 * 4 - 2)


def test_candidate_pairs_keep_reverse_replacements_and_immutable_floors():
    floor = policy('floor', kind='min_rest', value=12, org_floor=True, department_id=None)
    candidate = policy('local', kind='min_rest', value=10, workspace_id='shared')
    successor = policy('next', kind='min_rest', value=9, workspace_id='shared', replaces_id='local')
    hidden = policy('private', kind='min_rest', value=14, workspace_id='private')
    rows = [successor, candidate, hidden, floor]
    options = dict(candidate_id='local', tenant_id='org', department_id='dept', replaces_ids=('floor',))
    full = cross_policy_rule_findings(rows, **options)
    actual = cross_policy_rule_findings(rows, candidate_only=True, **options)
    assert actual == [row for row in full if 'local' in (row['predecessor_id'], row['successor_id'])]
    assert [(row['predecessor_id'], row['successor_id'], row['category']) for row in actual] == [
        ('local', 'next', 'overlap'), ('floor', 'local', 'weakens_mandatory_floor')]
    assert actual[0]['explicit_replacement'] and actual[1]['predecessor_org_floor']


def test_admission_compares_only_the_candidate_and_rereads_changed_floors(monkeypatch):
    from types import SimpleNamespace

    from apps.api import models as m
    from apps.api.auth import Actor
    from apps.api.services import policies
    from packages.domain import rule_lines

    actor = Actor('actor', 'dept', 'org', 'Synthetic', frozenset({'approver'}), None, 'session')
    others = [policy(ident, kind='min_rest', value=10) for ident in ('a', 'b', 'z')]
    records = {m.Workspace: [], m.Policy: others, m.OrganisationComplianceFloor: []}
    db = SimpleNamespace(info={}, scalars=lambda query: records[query.column_descriptions[0]['entity']])
    monkeypatch.setattr(policies, 'record', dict)
    monkeypatch.setattr(policies, 'tag_data', lambda *_: {})
    candidate = policy('middle', kind='min_rest', value=11, scope={'weekdays': [0]}, status='proposed')
    definition = PolicyDefinition.model_validate(candidate['definition']).model_dump(mode='json')
    candidate['definition'] = definition
    compared = []
    relation = rule_lines._lifecycle_scope_relation

    def compare(left, right):
        compared.append((left, right))
        return relation(left, right)

    for hours, compatible in [(10, True), (12, False)]:
        others[0]['definition']['rule']['hours'] = hours
        others[0]['revision'] += 1
        full = cross_policy_rule_findings([*others, candidate], candidate_id='middle', tenant_id='org',
                                          department_id='dept')
        expected = [row for row in full if 'middle' in (row['predecessor_id'], row['successor_id'])]
        assert len(expected) == 3 and len(full) == 6
        with monkeypatch.context() as patch:
            patch.setattr(rule_lines, '_lifecycle_scope_relation', compare)
            actual = policies.check_policy(db, actor, definition, preview=False, lifecycle_candidate=candidate)
        assert len(compared) == 3
        compared.clear()
        assert actual['lifecycle_findings'] == expected
        assert actual['compatible'] is compatible
        if compatible:
            assert actual['issues'] == []
        else:
            failure, = [row for row in expected if row['category'] == 'weakens_mandatory_floor']
            assert failure['predecessor_id'] == 'a' and failure['predecessor_revision'] == 3
            assert actual['issues'] == [{
                'code': 'RULE_LIFECYCLE_WEAKENS_MANDATORY_FLOOR',
                'message': 'This rule conflicts with an effective predecessor or mandatory floor',
                **failure,
            }]

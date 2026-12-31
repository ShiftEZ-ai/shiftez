"""Regression coverage for HF-01 staffing-pool parity."""
import uuid
from datetime import UTC, datetime

import pytest
from pydantic import TypeAdapter

from apps.api.services import rule_catalogue
from packages.contracts.rule_catalogue import CATALOGUE_BY_ID
from packages.contracts.schemas import FindingCause, PublicFindingCause
from packages.domain import leadership
from packages.domain.finding_causes import FindingCauses
from tests.governance_support import identity


A = datetime(2026, 10, 5, 8, tzinfo=UTC)
B = datetime(2026, 10, 5, 12, tzinfo=UTC)
OCT_START = datetime(2026, 10, 1, 0, tzinfo=UTC)
OCT_END = datetime(2026, 10, 31, 0, tzinfo=UTC)


def _data():
    return {
        'organisation': {'timezone': 'UTC'},
        'people': {'p1': {'active': True}, 'p2': {'active': True}, 'p3': {'active': True}},
        'eligibilities': [
            {'person_id': 'p1', 'service_id': 'clinic', 'starts_on': '2020-01-01'},
            {'person_id': 'p2', 'service_id': 'clinic', 'starts_on': '2020-01-01'},
        ],
        'types': {},
    }


def _typed_data():
    return {
        'organisation': {'timezone': 'UTC'},
        'department': {'id': 'dept-1'},
        'categories': {
            'senior': {'id': 'senior', 'starts_on': '2020-01-01'},
            'junior': {'id': 'junior', 'starts_on': '2020-01-01'},
        },
        'people': {
            'p1': {'id': 'p1', 'active': True},
            'p2': {'id': 'p2', 'active': True},
            'p3': {'id': 'p3', 'active': True},
        },
        'memberships': [
            {'person_id': 'p1', 'department_id': 'dept-1', 'category_id': 'senior', 'starts_on': '2020-01-01'},
            {'person_id': 'p2', 'department_id': 'dept-1', 'category_id': 'senior', 'starts_on': '2020-01-01'},
            {'person_id': 'p3', 'department_id': 'dept-1', 'category_id': 'junior', 'starts_on': '2020-01-01'},
        ],
        'eligibilities': [
            {'person_id': 'p1', 'service_id': 'clinic_a', 'starts_on': '2020-01-01'},
            {'person_id': 'p2', 'service_id': 'clinic_b', 'starts_on': '2020-01-01'},
            {'person_id': 'p3', 'service_id': 'clinic_a', 'starts_on': '2020-01-01'},
        ],
        'services': {
            'clinic_a': {'id': 'clinic_a', 'department_id': 'dept-1', 'starts_on': '2020-01-01'},
            'clinic_b': {'id': 'clinic_b', 'department_id': 'dept-1', 'starts_on': '2020-01-01'},
            'clinic_x': {'id': 'clinic_x', 'department_id': 'dept-1', 'starts_on': '2020-01-01'},
        },
        'locations': {
            'building_a': {'id': 'building_a', 'department_id': 'dept-1', 'parent_id': None, 'location_type_id': 'lt_bldg'},
            'room_1': {'id': 'room_1', 'department_id': 'dept-1', 'parent_id': 'building_a', 'location_type_id': 'lt_room'},
            'building_b': {'id': 'building_b', 'department_id': 'dept-1', 'parent_id': None, 'location_type_id': 'lt_bldg'},
            'loc_y': {'id': 'loc_y', 'department_id': 'dept-1', 'parent_id': None, 'location_type_id': 'lt_room'},
        },
        'types': {
            'type_1': {
                'id': 'type_1',
                'department_id': 'dept-1',
                'definition': {
                    'purpose': 'staffed',
                    'allowed_category_ids': ['senior'],
                    'allowed_location_type_ids': ['lt_room'],
                    'requirements': [],
                },
            },
        },
        'availability': [],
        'rotations': [],
        'grants': [],
        'programme_memberships': [],
        'policies': [],
        'shifts': [],
        'recurring_series': [],
    }


def _lead_shift(shift_id, service_ids, *, location_id='room_1'):
    return {
        'id': shift_id,
        'department_id': 'dept-1',
        'assignment_type_id': 'type_1',
        'type_revision': 1,
        'type_snapshot': {
            'revision': 1,
            'definition': {
                'purpose': 'staffed',
                'allowed_category_ids': ['senior'],
                'allowed_location_type_ids': ['lt_room'],
                'requirements': [],
            },
        },
        'service_ids': list(service_ids),
        'location_id': location_id,
        'start': A.isoformat(),
        'end': B.isoformat(),
        'participants': [],
    }


def test_catalogue_pool_requires_dated_service_eligibility_and_tier_union():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['clinic']}]}
    line = {'settings': {'team_lead_requirement': {'selection_order': [
        {'conditions': [{'field': 'person_ids', 'values': ['p1']}]},
        {'conditions': [{'field': 'person_ids', 'values': ['p2']}]},
    ]}}}
    assert leadership.catalogue_staffing_pool(
        data, {'p1', 'p2', 'p3'}, scope, A, B, line=line) == {'p1', 'p2'}


def test_team_lead_tag_uuid_selection_order_matches_display_name_person_facts_and_ranks_tiers():
    data = _typed_data()
    data['tags'] = {
        'tag-primary': {'id': 'tag-primary', 'name': 'Lead Primary', 'members': {'people': ['p1']}},
        'tag-backup': {'id': 'tag-backup', 'name': 'Lead Backup', 'members': {'people': ['p2']}},
    }
    # Snapshots and /api/catalogues preserve this display-name field for older clients.
    data['people']['p1']['tags'] = ['Lead Primary']
    data['people']['p2']['tags'] = ['Lead Backup']
    order = [
        {'conditions': [{'field': 'tags', 'values': ['tag-primary']}]},
        {'conditions': [{'field': 'tags', 'values': ['tag-backup']}]},
    ]
    line = {'settings': {'team_lead_requirement': {'selection_order': order}}}
    scope = {'conditions': [{'field': 'assignment_type_ids', 'values': ['type_1']}]}
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2', 'p3'}, scope, A, B, line=line) == {'p1', 'p2'}

    shift = _lead_shift('tag-tier', ['clinic_a'])
    requirement = {'selection_order': tuple(order), 'continuity': 'continuous'}
    groups = leadership._candidate_groups(data, shift, requirement, {'p1', 'p2'}, A, B)
    assert groups == [{'p1'}, {'p2'}]


def test_catalogue_pool_rejects_people_without_service_eligibility():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['missing-clinic']}]}
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2'}, scope, A, B) == set()


def test_ordered_candidate_pool_unions_tiers_within_requirement_and_intersects_across(monkeypatch):
    groups = {
        'single': ({'p1'}, {'p2'}),
        'first': ({'p1', 'p2'}, set()),
        'second': (set(), {'p2', 'p3'}),
        'disjoint': ({'p3'}, set()),
    }

    def candidate_groups(_data, _shift, requirement, candidates, _a, _b,
                         *, overlap_pairs=None):
        pool = set(candidates)
        return [group & pool for group in groups[requirement['name']]]

    monkeypatch.setattr(leadership, '_candidate_groups', candidate_groups)

    # Single requirement with two tiers admits the union of its tiers.
    single = [{'name': 'single', 'selection_order': ({'conditions': []}, {'conditions': []})}]
    assert leadership.ordered_candidate_pool(
        {}, {}, single, {'p1', 'p2', 'p3'}, A, B) == {'p1', 'p2'}

    # Two simultaneous requirements intersect their per-requirement tier unions.
    overlapping = [
        {'name': 'first', 'selection_order': ({'conditions': []},)},
        {'name': 'second', 'selection_order': ({'conditions': []},)},
    ]
    assert leadership.ordered_candidate_pool(
        {}, {}, overlapping, {'p1', 'p2', 'p3'}, A, B) == {'p2'}

    disjoint = [
        {'name': 'first', 'selection_order': ({'conditions': []},)},
        {'name': 'disjoint', 'selection_order': ({'conditions': []},)},
    ]
    assert leadership.ordered_candidate_pool(
        {}, {}, disjoint, {'p1', 'p2', 'p3'}, A, B) == set()


def test_catalogue_pool_multi_service_op_any_vs_op_all_with_assignment_type():
    data = _typed_data()
    entry = CATALOGUE_BY_ID['team_leads']
    line_any = {
        'id': 'line-any',
        'where': {'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': ['clinic_a', 'clinic_b']},
            {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type_1']},
        ]},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
        'settings': {},
    }
    rule_any = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [line_any]}
    # p1 (clinic_a + senior) and p2 (clinic_b + senior) both qualify; p3 is junior (not allowed by type_1).
    assert rule_catalogue._pool_shortfall_warnings(
        entry, rule_any, [line_any], {'line-any': {'p1', 'p2', 'p3'}}, data=data, a=A, b=B) == []

    # op: 'all' requires simultaneous eligibility for BOTH clinic_a and clinic_b.
    line_all = {
        'id': 'line-all',
        'where': {'conditions': [
            {'field': 'service_ids', 'op': 'all', 'values': ['clinic_a', 'clinic_b']},
            {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type_1']},
        ]},
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
        'settings': {},
    }
    rule_all = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [line_all]}
    warnings = rule_catalogue._pool_shortfall_warnings(
        entry, rule_all, [line_all], {'line-all': {'p1', 'p2', 'p3'}}, data=data, a=A, b=B)
    assert len(warnings) == 1 and warnings[0]['eligible_people'] == 0

    data['eligibilities'].append({'person_id': 'p1', 'service_id': 'clinic_b', 'starts_on': '2020-01-01'})
    assert rule_catalogue._pool_shortfall_warnings(
        entry, rule_all, [line_all], {'line-all': {'p1', 'p2', 'p3'}}, data=data, a=A, b=B) == []


def test_catalogue_pool_uses_rotation_grants_and_composite_service_eligibility():
    data = _typed_data()
    data['eligibilities'] = []
    data['rotation_type_service_grants'] = [{
        'id': 'grant-a', 'department_id': 'dept-1', 'rotation_type_id': 'rotation-a',
        'service_id': 'clinic_a', 'duty_type_ids': ['type_1'], 'duty_mode': 'any',
    }]
    data['rotations'] = [{
        'id': f'rotation-{pid}', 'person_id': pid, 'department_id': 'dept-1',
        'rotation_type_id': 'rotation-a', 'starts_on': '2020-01-01', 'ends_on': '2030-01-01',
        'department_available': True,
    } for pid in ('p1', 'p2')]
    line = {
        'id': 'line-rotation-grant',
        'where': {'conditions': [
            {'field': 'service_ids', 'values': ['clinic_a']},
            {'field': 'assignment_type_ids', 'values': ['type_1']},
        ]},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
        'settings': {},
    }
    rule = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [line]}
    assert rule_catalogue._pool_shortfall_warnings(
        CATALOGUE_BY_ID['team_leads'], rule, [line],
        {'line-rotation-grant': {'p1', 'p2', 'p3'}}, data=data, a=A, b=B) == []

    data['rotation_type_service_grants'] = []
    data['rotations'] = []
    data['eligibilities'] = [{
        'id': 'composite-a-b', 'person_id': 'p1', 'service_id': 'clinic_a',
        'scope_service_ids': ['clinic_a', 'clinic_b'], 'starts_on': '2020-01-01',
    }]
    line['where'] = {'conditions': [
        {'field': 'service_ids', 'op': 'all', 'values': ['clinic_a', 'clinic_b']},
        {'field': 'assignment_type_ids', 'values': ['type_1']},
    ]}
    composite_warnings = rule_catalogue._pool_shortfall_warnings(
        CATALOGUE_BY_ID['team_leads'], rule, [line],
        {'line-rotation-grant': {'p1', 'p2', 'p3'}}, data=data, a=A, b=B)
    assert len(composite_warnings) == 1 and composite_warnings[0]['eligible_people'] == 1


def test_catalogue_pool_mid_window_eligibility_and_line_date_clipping():
    data = _typed_data()
    data['eligibilities'] = [
        {'person_id': 'p1', 'service_id': 'clinic_a', 'starts_on': '2026-10-05'},
        {'person_id': 'p2', 'service_id': 'clinic_a', 'starts_on': '2026-10-01', 'ends_on': '2026-10-04'},
    ]
    scope = {'service_ids': ['clinic_a'], 'assignment_type_id': 'type_1'}
    # Over the full Oct 1..Oct 31 window, both p1 (from Oct 5) and p2 (Oct 1..3) are eligible on part of the window.
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2', 'p3'}, scope, OCT_START, OCT_END) == {'p1', 'p2'}

    # Clipping to a line starting Oct 10 excludes p2 (ended Oct 4) while keeping p1 (from Oct 5).
    entry = CATALOGUE_BY_ID['team_leads']
    dated_line = {
        'id': 'line-dated',
        'starts_on': '2026-10-10',
        'where': {'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': ['clinic_a']},
            {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type_1']},
        ]},
        'numbers': {'min': {'value': 2, 'level': 'mandatory'}},
        'settings': {},
    }
    rule = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [dated_line]}
    warnings = rule_catalogue._pool_shortfall_warnings(
        entry, rule, [dated_line], {'line-dated': {'p1', 'p2', 'p3'}}, data=data, a=OCT_START, b=OCT_END)
    assert len(warnings) == 1 and warnings[0]['eligible_people'] == 1


def test_catalogue_pool_rule_level_selection_order_match_any_and_location_descendants():
    data = _typed_data()
    entry = CATALOGUE_BY_ID['team_leads']

    # Rule-level selection_order admitting 0 people triggers pool_shortfall.
    plain_line = {
        'id': 'line-order',
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
        'settings': {},
    }
    rule_with_order = {
        'id': 'team_leads',
        'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'person_ids', 'values': ['nobody']}]},
        ]}},
        'lines': [plain_line],
    }
    warnings = rule_catalogue._pool_shortfall_warnings(
        entry, rule_with_order, [plain_line], {'line-order': {'p1', 'p2'}}, data=data, a=A, b=B)
    assert len(warnings) == 1 and warnings[0]['eligible_people'] == 0

    # match: 'any' OR branch (clinic_x OR loc_y) must NOT drop people who match loc_y without clinic_x eligibility.
    or_line = {
        'id': 'line-or',
        'where': {'match': 'any', 'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': ['clinic_x']},
            {'field': 'location_ids', 'op': 'any', 'values': ['loc_y']},
        ]},
        'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
        'settings': {},
    }
    or_rule = {'id': 'team_leads', 'catalogue_version': 2, 'settings': {}, 'lines': [or_line]}
    assert rule_catalogue._pool_shortfall_warnings(
        entry, or_rule, [or_line], {'line-or': {'p1', 'p2'}}, data=data, a=A, b=B) == []

    # Location descendants: building_a has descendant room_1 (lt_room), allowed by type_1; building_b has none.
    scope_ok = {'location_id': 'building_a', 'assignment_type_id': 'type_1'}
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2', 'p3'}, scope_ok, A, B) == {'p1', 'p2'}
    scope_empty = {'location_id': 'building_b', 'assignment_type_id': 'type_1'}
    assert leadership.catalogue_staffing_pool(data, {'p1', 'p2', 'p3'}, scope_empty, A, B) == set()


def test_reach_bounds_staffing_lines_for_service_eligibility_and_rule_level_order():
    clinic_x = str(uuid.uuid4())
    p1, p2, p3 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    data = {
        'organisation': {'timezone': 'UTC'},
        'department': {'id': 'dept-1'},
        'people': {p1: {'id': p1, 'active': True}, p2: {'id': p2, 'active': True}, p3: {'id': p3, 'active': True}},
        'eligibilities': [],
        'services': {clinic_x: {'id': clinic_x, 'department_id': 'dept-1', 'starts_on': '2020-01-01'}},
        'types': {},
        'locations': {},
        'memberships': [],
        'availability': [],
        'rotations': [],
        'grants': [],
        'programme_memberships': [],
    }
    line_id = str(uuid.uuid4())
    row = {
        'id': str(uuid.uuid4()),
        'name': 'Team leads',
        'kind': 'catalogue',
        'status': 'active',
        'active': True,
        'revision': 1,
        'department_id': 'dept-1',
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'balance_between_people': True,
            'rule': {
                'kind': 'catalogue',
                'id': 'team_leads',
                'catalogue_version': 2,
                'on': True,
                'settings': {},
                'lines': [{
                    'id': line_id,
                    'where': {'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [clinic_x]}]},
                    'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
                    'settings': {},
                }],
            },
        },
    }
    would, held = rule_catalogue._reach(data, [row], A, B)
    assert would[line_id] == set()
    assert held[line_id] == set()

    # Rule-level selection_order also bounds _reach() even when line settings are empty.
    order_line_id = str(uuid.uuid4())
    ordered_row = {
        **row,
        'id': str(uuid.uuid4()),
        'definition': {
            'balance_between_people': True,
            'rule': {
                'kind': 'catalogue',
                'id': 'team_leads',
                'catalogue_version': 2,
                'on': True,
                'settings': {'team_lead_requirement': {'selection_order': [
                    {'conditions': [{'field': 'person_ids', 'values': [p1]}]},
                ]}},
                'lines': [{
                    'id': order_line_id,
                    'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
                    'settings': {},
                }],
            },
        },
    }
    would_ord, held_ord = rule_catalogue._reach(data, [ordered_row], A, B)
    assert would_ord[order_line_id] == {p1}
    assert held_ord[order_line_id] == {p1}


def test_team_leads_check_endpoint_bounds_reach_and_warns_on_ineligible_clinic(h):
    # Create a new clinic that nobody in the seeded department has eligibility for.
    new_clinic = h.configure('services', {
        'name': 'Unassigned Clinic',
        'short_code': 'UNAS',
        'starts_on': '2020-01-01',
    })['record']['id']
    lid = str(uuid.uuid4())
    resp = h.client('coordinator').post('/api/rules/catalogue/team_leads/check', json={
        'catalogue_version': 2,
        'lines': [{
            'id': lid,
            'where': {'conditions': [{'field': 'service_ids', 'values': [new_clinic]}]},
            'numbers': {'min': {'value': 1, 'level': 'mandatory'}},
        }],
    })
    assert resp.status_code == 200
    body = resp.json()
    assert body['reach'][lid] == 0
    assert any(w['kind'] == 'pool_shortfall' and w['line_id'] == lid and w['eligible_people'] == 0
               for w in body['warnings'])


def test_team_leads_check_and_catalogues_preserve_tag_uuid_display_name_contract(h):
    primary = h.configure('tags', {'name': 'Lead Primary', 'labels': ['people']})['record']
    backup = h.configure('tags', {'name': 'Lead Backup', 'labels': ['people']})['record']
    for pid, name in zip(h.seed['people'][:2], ('Lead Primary', 'Lead Backup'), strict=True):
        person = next(row for row in h.get('admin', '/api/catalogues')['people'] if row['id'] == pid)
        h.configure('people', {'display_name': person['display_name'], 'tags': [name]}, pid, person['revision'])
    people = {row['id']: row for row in h.get('admin', '/api/catalogues')['people']}
    assert people[h.seed['people'][0]]['tags'] == ['Lead Primary']
    assert people[h.seed['people'][0]]['tag_ids'] == [primary['id']]
    assert people[h.seed['people'][1]]['tag_ids'] == [backup['id']]

    line_id = str(uuid.uuid4())
    response = h.client('coordinator').post('/api/rules/catalogue/team_leads/check', json={
        'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'tags', 'values': [primary['id']]}]},
            {'conditions': [{'field': 'tags', 'values': [backup['id']]}]},
        ]}},
        'lines': [{'id': line_id, 'numbers': {'min': {'value': 2, 'level': 'mandatory'}}}],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['reach'][line_id] == 2
    assert not [warning for warning in body['warnings'] if warning['kind'] == 'pool_shortfall']

    draft = h.shift(h.workspace('HF-01 tag tier draft'), people=h.seed['people'][:2])['workspace']
    proposal = h.command('coordinator', 'rule.propose', {
        'catalogue_id': 'team_leads', 'catalogue_version': 2,
        'settings': {'team_lead_requirement': {'selection_order': [
            {'conditions': [{'field': 'tags', 'values': [primary['id']]}]},
            {'conditions': [{'field': 'tags', 'values': [backup['id']]}]},
        ]}},
        'lines': [{'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}}}],
        'reason': 'Synthetic HF-01 tag UUID tier regression',
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic regression review'},
              proposal['id'], proposal['revision'])
    checked = h.lifecycle(draft, 'validate')['workspace']['validation']
    assert not [finding for finding in checked['findings'] if finding['code'] == 'POOL_SHORTFALL']


@pytest.mark.parametrize('role', ['approver', 'programme_lead', 'auditor', 'credentialer'])
def test_non_admin_catalogue_readers_receive_canonical_person_tag_ids(h, role):
    reader = role
    if role == 'programme_lead':
        reader = 'programme_lead_reader'
        identity(h, reader, ['programme_lead'])
    tag = h.configure('tags', {'name': f'Test {role}', 'labels': ['people']})['record']
    person = h.get('admin', '/api/catalogues')['people'][0]
    h.configure('people', {'display_name': person['display_name'], 'tags': [tag['name']]},
                person['id'], person['revision'])

    people = {row['id']: row for row in h.get(reader, '/api/catalogues')['people']}
    assert people[person['id']]['tag_ids'] == [tag['id']]


def test_staffing_pool_breakdown_handles_empty_tier_people_and_privacy_safe_counts():
    data = _data()
    scope = {'conditions': [{'field': 'service_ids', 'values': ['clinic']}]}
    breakdown = leadership.staffing_pool_breakdown(
        data, {'p1', 'p2', 'p3'}, scope, A, B,
        available={'p1'}, tier_people={'p1', 'p2'})
    assert breakdown == {
        'category': 3,
        'service_eligibility': 2,
        'duty_type': 2,
        'tier': 2,
        'availability': 1,
    }
    # Empty tier_people=set() must report 0 (never fall back to len(duty_people)).
    empty_tier = leadership.staffing_pool_breakdown(
        data, {'p1', 'p2', 'p3'}, scope, A, B,
        available=set(), tier_people=set())
    assert empty_tier['tier'] == 0
    # Omitted tier_people=None defaults to duty_people.
    no_tier = leadership.staffing_pool_breakdown(
        data, {'p1', 'p2', 'p3'}, scope, A, B, available=set())
    assert no_tier['tier'] == 2


def test_finding_cause_ordered_lead_gap_validates_contract_respects_duty_context_and_aggregates_peers():
    data = _typed_data()
    s1 = _lead_shift('s1', ['clinic_a'])
    s2 = _lead_shift('s2', ['clinic_b'])
    ordered_policy = {
        'id': 'pol-lead',
        'revision': 1,
        'department_id': 'dept-1',
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'scope': {},  # Department-wide rule: breakdown must still use peer's service_ids & assignment_type_id.
            'severity': 'mandatory',
            'rule': {
                'kind': 'team_lead_requirement',
                'minimum': 1,
                'continuity': 'continuous',
                'count_scope': 'concurrent_duties',
                'selection_order': [
                    {'conditions': [{'field': 'person_ids', 'values': ['nobody']}]},
                ],
            },
        },
    }
    data['policies'] = [ordered_policy]
    data['shifts'] = [s1, s2]

    # Single-duty ordered LEAD_GAP with department-wide scope ({}) and policy=None.
    single = FindingCauses(data).coverage('LEAD_GAP', 's1', A, B, {'required': 1, 'available': 0}, policy=None)
    cause_dict = single['cause']
    # On s1 (clinic_a + type_1): category=3 (dept-wide), service_eligibility=2 (p1, p3), duty_type=1 (p1 only),
    # tier=0 (nobody matches tier), availability=0.
    assert cause_dict['eligible_people_breakdown'] == {
        'category': 3,
        'service_eligibility': 2,
        'duty_type': 1,
        'tier': 0,
        'availability': 0,
    }
    validated = TypeAdapter(PublicFindingCause).validate_python(cause_dict)
    assert validated is not None
    assert FindingCause.model_validate(cause_dict).eligible_people_breakdown.model_dump() == cause_dict['eligible_people_breakdown']

    # Concurrent-duty LEAD_GAP across s1 (clinic_a -> p1, p3; duty_type p1) and s2 (clinic_b -> p2; duty_type p2).
    concurrent = FindingCauses(data).coverage(
        'LEAD_GAP', 's1', A, B,
        {'required': 1, 'available': 0, 'affected_shift_ids': ['s1', 's2']},
        policy=ordered_policy,
    )
    assert concurrent['cause']['eligible_people_breakdown'] == {
        'category': 3,
        'service_eligibility': 3,
        'duty_type': 2,
        'tier': 0,
        'availability': 0,
    }
    assert TypeAdapter(PublicFindingCause).validate_python(concurrent['cause']) is not None

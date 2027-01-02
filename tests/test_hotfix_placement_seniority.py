"""Acceptance tests for Area 4 (cross-location placement order & skip diagnostics)
and Area 5 (whole-day alternation, sequence start date, fair rotation tolerance,
and seniority/rotation decision rationale).
"""
import copy
from datetime import date
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from pydantic import ValidationError

from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID
from packages.contracts.schemas import (
    AllocationPreference,
    TypeDefinition,
    BalanceGoal,
    CatalogueRule,
    DutyAlternation,
    PolicyDefinition,
)
from packages.domain import leadership
from packages.domain.allocation_score import _Numbers, allocation_score_items, rotation_leeway
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate as solve_cpsat
from packages.domain.fill_priority import mandatory_order_groups, skipped_priority_services
from packages.domain.generation import generate as solve_greedy
from packages.domain.rule_lines import expand
from packages.domain.solver_diagnostics import (
    explain_seniority_and_rotation_decisions,
    explain_skipped_priority_services,
    explain_unmet_requirements,
)
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import apply


def _uid():
    return str(uuid4())


def _id(name):
    return str(uuid5(NAMESPACE_URL, f'hotfix-placement-seniority:{name}'))


def test_balance_goal_ten_percent_leeway_keeps_the_bound_for_integer_turns():
    rule = {'kind': 'balance_goal', 'tolerance_percent': 10, 'tolerance_units': 0}

    assert rotation_leeway(rule, 9, 10, _Numbers()) == 1


def _base_snapshot(*, people_specs, locations, services, types, shifts, policies=None,
                   availability=None, categories=None, tags=None,
                   eligibilities=None, fairness_history=None, start='2027-01-04', end='2027-01-11'):
    dept_id = _id('dept-1')
    org_id = _id('org-1')
    ws_id = _id('ws-1')
    default_cat = _id('cat-default')
    cat_map = {default_cat: {'id': default_cat, 'name': 'Clinician', 'starts_on': '2020-01-01', 'ends_on': None}}
    for cid, row in (categories or {}).items():
        cat_map[cid] = {'starts_on': '2020-01-01', 'ends_on': None, **row}
    people = {}
    memberships = []
    for p in people_specs:
        pid = p['id']
        people[pid] = {'id': pid, 'display_name': p['name'], 'active': True, 'role': 'staff',
                       'tags': list(p.get('tags', []))}
        memberships.append({'id': _id(f'mem-{pid}'), 'person_id': pid, 'department_id': dept_id,
                            'category_id': p.get('category_id') or default_cat,
                            'starts_on': '2026-01-01', 'ends_on': None})
    loc_type_id = _id('loc-type-1')
    loc_map = {loc['id']: {'id': loc['id'], 'name': loc['name'], 'parent_id': None, 'department_id': dept_id,
                           'location_type_id': loc_type_id, 'capacity': 100,
                           'starts_on': '2020-01-01', 'ends_on': None}
               for loc in locations}
    svc_map = {svc['id']: {'id': svc['id'], 'name': svc['name'], 'department_id': dept_id,
                           'starts_on': '2020-01-01', 'ends_on': None}
               for svc in services}
    type_map = {}
    for typ in types:
        type_map[typ['id']] = {
            'id': typ['id'],
            'name': typ['name'],
            'department_id': dept_id,
            'revision': 1,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': TypeDefinition.model_validate(typ['definition']).model_dump(mode='json'),
        }
    shift_rows = []
    for sh in shifts:
        typ = type_map[sh['assignment_type_id']]
        shift_rows.append({
            'id': sh['id'],
            'workspace_id': ws_id,
            'assignment_type_id': sh['assignment_type_id'],
            'type_revision': 1,
            'type_snapshot': copy.deepcopy(typ),
            'location_id': sh['location_id'],
            'service_ids': list(sh.get('service_ids', [])),
            'start': sh['start'],
            'end': sh['end'],
            'locked': sh.get('locked', False),
            'cancelled': False,
            'closed': False,
            'attributes': {},
            'participants': list(sh.get('participants', [])),
        })
    eligs = []
    if eligibilities is None:
        for p in people_specs:
            for svc in services:
                eligs.append({'id': _id(f"el-{p['id']}-{svc['id']}"), 'person_id': p['id'],
                              'service_id': svc['id'], 'starts_on': '2026-01-01', 'ends_on': None})
    else:
        eligs = list(eligibilities)
    return {
        'fingerprint': f'test-fp-{_uid()}',
        'organisation': {'id': org_id, 'timezone': 'UTC', 'week_start': 0},
        'workspace': {'id': ws_id, 'department_id': dept_id, 'starts_on': start, 'ends_on': end,
                      'status': 'draft', 'revision': 1},
        'focus_ids': [s['id'] for s in shift_rows],
        'people': people,
        'memberships': memberships,
        'categories': cat_map,
        'tags': tags or {},
        'capabilities': {},
        'grants': [],
        'programmes': {},
        'programme_memberships': [],
        'rotation_types': {},
        'rotations': [],
        'cohorts': {},
        'cohort_memberships': [],
        'mentorships': [],
        'locations': loc_map,
        'location_types': {loc_type_id: {'id': loc_type_id, 'name': 'Clinic Room', 'starts_on': '2020-01-01', 'ends_on': None}},
        'closures': [],
        'exceptions': [],
        'calendars': [],
        'place_capacity': {'limits': {loc_id: 100 for loc_id in loc_map}, 'rules': []},
        'services': svc_map,
        'types': type_map,
        'eligibilities': eligs,
        'availability': list(availability or []),
        'policies': list(policies or []),
        'shifts': shift_rows,
        'wishes': [],
        'resources': {},
        'fairness_history': fairness_history or {},
        'generation_options': {'mode': 'fill_gaps', 'shortlist_width': 0},
    }


def _catalogue_policy(policy_id, name, catalogue_id, lines, *, settings=None, revision=3, starts_on=None, ends_on=None):
    return {
        'id': policy_id,
        'name': name,
        'department_id': _id('dept-1'),
        'status': 'active',
        'active': True,
        'revision': revision,
        'starts_on': starts_on,
        'ends_on': ends_on,
        'kind': 'catalogue',
        'definition': {
            'rule': {
                'kind': 'catalogue',
                'catalogue_version': 2,
                'id': catalogue_id,
                'on': True,
                'settings': settings or {},
                'lines': lines,
            },
        },
    }


# ---------------------------------------------------------------------------
# Contracts & Catalogue v2 schema round-trip
# ---------------------------------------------------------------------------

def test_contracts_for_cross_location_order_and_alternation():
    pref = AllocationPreference.model_validate({'kind': 'allocation_preference', 'priority': 0, 'session_priority': 40})
    assert pref.order_scope == 'location'
    assert 'order_scope' not in pref.model_dump(mode='json')
    dept_pref = AllocationPreference.model_validate({
        'kind': 'allocation_preference', 'priority': 0, 'session_priority': 40, 'order_scope': 'department',
    })
    assert dept_pref.order_scope == 'department'
    assert dept_pref.model_dump(mode='json')['order_scope'] == 'department'
    assert 'order_scope' in V2_CATALOGUE_BY_ID['allocation_order']['line_settings']['allocation_preference']
    assert 'order_scope' not in V2_CATALOGUE_BY_ID['preferences']['line_settings']['allocation_preference']

    goal = BalanceGoal.model_validate({
        'kind': 'balance_goal', 'metric': 'lead_turns', 'aim': 'least_used_lead',
        'period': 'rota', 'alternation_unit': 'day', 'sequence_starts_on': '2027-01-05',
        'tolerance_units': 1, 'tolerance_percent': 20,
    })
    assert goal.alternation_unit == 'day' and goal.sequence_starts_on == date(2027, 1, 5)
    with pytest.raises(ValidationError, match='Alternation unit'):
        BalanceGoal.model_validate({'kind': 'balance_goal', 'metric': 'lead_turns', 'aim': 'equal_share',
                                    'period': 'rota', 'alternation_unit': 'day'})
    with pytest.raises(ValidationError, match='Sequence start date'):
        BalanceGoal.model_validate({'kind': 'balance_goal', 'metric': 'lead_turns', 'aim': 'equal_share',
                                    'period': 'rota', 'sequence_starts_on': '2027-01-05'})

    alt = DutyAlternation.model_validate({
        'kind': 'duty_alternation', 'alternation_unit': 'day', 'sequence_starts_on': '2027-01-05',
        'tolerance_percent': 25, 'tolerance_units': 1, 'lead_only': False,
    })
    assert alt.kind == 'duty_alternation' and alt.alternation_unit == 'day'
    with pytest.raises(ValidationError, match='advisory'):
        PolicyDefinition.model_validate({'rule': alt.model_dump(), 'severity': 'mandatory'})

    cat = CatalogueRule.model_validate({
        'kind': 'catalogue', 'catalogue_version': 2, 'id': 'duty_alternation',
        'lines': [{
            'id': _uid(),
            'numbers': {'apply': {'value': None, 'level': 'medium'}},
            'settings': {'duty_alternation': {'alternation_unit': 'day', 'sequence_starts_on': '2027-01-05',
                                              'tolerance_units': 1}},
        }],
    })
    copies = expand({'id': _uid(), 'name': 'Procedure alternation', 'department_id': _id('dept-1'),
                     'status': 'active', 'definition': {'rule': cat.model_dump(mode='json')}})
    assert len(copies) == 1
    assert copies[0]['definition']['rule']['kind'] == 'duty_alternation'
    assert copies[0]['definition']['rule']['alternation_unit'] == 'day'


# ---------------------------------------------------------------------------
# Area 4: Cross-location mandatory 4-tier placement order + skip diagnostics
# ---------------------------------------------------------------------------

def _four_tier_cross_location_world(*, order_scope='department', max_duties=2, people=None,
                                    availability=None, eligibilities=None, extra_policies=None):
    res1 = _id('res-1')
    people = people or [{'id': res1, 'name': 'Resident One'}]
    locations = [{'id': _id(f'loc-{i}'), 'name': f'Campus {i}'} for i in range(1, 5)]
    services = [{'id': _id(f'svc-{i}'), 'name': f'Service {i}'} for i in range(1, 5)]
    types = [{
        'id': _id(f'type-{i}'), 'name': f'Clinic {i}',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'maximum': 1}]},
    } for i in range(1, 5)]
    days = ['2027-01-04', '2027-01-05', '2027-01-06', '2027-01-07']
    shifts = [{
        'id': _id(f'shift-{i}'),
        'assignment_type_id': _id(f'type-{i}'),
        'location_id': _id(f'loc-{i}'),
        'service_ids': [_id(f'svc-{i}')],
        'start': f'{days[i - 1]}T08:00:00+00:00',
        'end': f'{days[i - 1]}T12:00:00+00:00',
    } for i in range(1, 5)]
    order_lines = [{
        'id': _id(f'order-line-{i}'),
        'where': {'conditions': [{'field': 'service_ids', 'values': [_id(f'svc-{i}')]}]},
        'numbers': {'session_priority': {'value': (5 - i) * 10, 'level': 'mandatory'}},
        'settings': {'allocation_preference': {'order_scope': order_scope}},
    } for i in range(1, 5)]
    policies = [
        _catalogue_policy(_id('order-policy'), 'Resident cross-location priority', 'allocation_order',
                          order_lines, revision=7),
        {
            'id': _id('cap-policy'), 'name': 'Weekly duty cap', 'department_id': _id('dept-1'),
            'status': 'active', 'active': True, 'revision': 1,
            'kind': 'max_duties',
            'definition': {
                'scope': {}, 'severity': 'mandatory', 'strength': 'medium',
                'rule': {'kind': 'max_duties', 'window': 'week', 'maximum': max_duties},
            },
        },
        *(extra_policies or []),
    ]
    return _base_snapshot(
        people_specs=people, locations=locations, services=services, types=types, shifts=shifts,
        policies=policies, availability=availability, eligibilities=eligibilities,
    )


def test_cross_location_four_tier_mandatory_placement_order():
    s1, s2, s3, s4 = (_id(f'shift-{i}') for i in range(1, 5))
    res1 = _id('res-1')

    # Default order_scope='location' does NOT group services across distinct locations.
    loc_data = _four_tier_cross_location_world(order_scope='location', max_duties=2)
    expanded_loc = {**loc_data, 'policies': active_rules(loc_data['policies'], context=loc_data)}
    assert mandatory_order_groups(expanded_loc, loc_data['shifts'], set(loc_data['focus_ids'])) == []

    # With order_scope='department', all 4 locations form one 4-tier mandatory order chain.
    dept_data = _four_tier_cross_location_world(order_scope='department', max_duties=2)
    expanded_dept = {**dept_data, 'policies': active_rules(dept_data['policies'], context=dept_data)}
    groups = mandatory_order_groups(expanded_dept, dept_data['shifts'], set(dept_data['focus_ids']))
    assert len(groups) == 1 and len(groups[0]) == 4
    assert [[row.shift_id for row in tier] for tier in groups[0]] == [[s1], [s2], [s3], [s4]]

    # Manual out-of-order placement (filling Service 3 while Service 1 is empty) fails validation
    # with ALLOCATION_ORDER and FindingCauses explanation.
    violated = copy.deepcopy(dept_data)
    violated['shifts'][2]['participants'] = [{
        'id': _id('a-1'), 'shift_id': s3, 'person_id': res1,
        'start': violated['shifts'][2]['start'], 'end': violated['shifts'][2]['end'],
        'participation': 'staff', 'overtime': False, 'revision': 1,
    }]
    checked = evaluate(violated)
    assert not checked['valid']
    [order_err] = [f for f in finding_observations(checked) if f['code'] == 'ALLOCATION_ORDER']
    assert order_err['severity'] == 'error'
    assert order_err['rule_id'] == _id('order-policy')
    assert order_err['detail']['earlier_shift_id'] == s1
    assert order_err['detail']['later_shift_id'] == s3
    assert order_err['detail']['earlier_priority_tier'] == 40
    assert order_err['detail']['priority_tier'] == 20
    assert order_err['detail']['order_scope'] == 'department'
    assert order_err['detail']['rule_version'] == 7
    assert order_err['cause']['code'] == 'allocation_order_skipped'
    assert order_err['cause']['earlier_shift_id'] == s1
    diag_rows = explain_unmet_requirements(violated, checked, [])
    assert any(row['code'] == 'ALLOCATION_ORDER_SKIPPED' and row['finding_code'] == 'ALLOCATION_ORDER'
               for row in diag_rows)

    # Both CP-SAT and greedy strictly fill Service 1 and Service 2 (never Service 3 or 4) under cap=2.
    for engine in (lambda d: solve_cpsat(d, 5, deterministic=True), lambda d: solve_greedy(d, 5, deterministic=True)):
        result = engine(dept_data)
        assert result['status'] == 'candidate_feasible', result
        assert result['validation']['valid'], result['validation']['findings']
        candidate = apply(dept_data, result)
        filled = [s['id'] for s in candidate['shifts'] if s['participants']]
        assert filled == [s1, s2], filled


def test_higher_priority_skip_reasons_leave_restriction_unqualified_and_cap():
    s1, s2, s3 = (_id(f'shift-{i}') for i in (1, 2, 3))
    res1 = _id('res-1')

    # 1. Leave on Service 1 (with a private reason that MUST NOT leak): bypasses Service 1, fills Service 2 & 3.
    leave_data = _four_tier_cross_location_world(
        order_scope='department', max_duties=2,
        availability=[{
            'id': _id('av-1'), 'person_id': res1, 'kind': 'approved_leave',
            'start': '2027-01-04T00:00:00+00:00', 'end': '2027-01-05T00:00:00+00:00',
            'reason': 'CONFIDENTIAL_MEDICAL_LEAVE_SECRET',
        }],
    )
    res_leave = solve_cpsat(leave_data, 5, deterministic=True)
    assert res_leave['status'] == 'candidate_feasible' and res_leave['validation']['valid']
    cand_leave = apply(leave_data, res_leave)
    assert [s['id'] for s in cand_leave['shifts'] if s['participants']] == [s2, s3]
    skips = res_leave['summary']['skipped_priority_services']
    skip_s1 = next(row for row in skips if row['shift_id'] == s1)
    assert skip_s1['priority_tier'] == 40
    assert skip_s1['rule_id'] == _id('order-policy') and skip_s1['rule_version'] == 7
    assert skip_s1['service_ids'] == [_id('svc-1')] and skip_s1['service_names'] == ['Service 1']
    assert s2 in skip_s1['lower_priority_filled_shift_ids']
    assert any(r['category'] == 'leave' and r['code'] == 'UNAVAILABLE' for r in skip_s1['reasons'])
    assert 'CONFIDENTIAL_MEDICAL_LEAVE_SECRET' not in str(skip_s1)

    # 2. Restriction on Service 1: bypasses Service 1, reports restriction reason with rule id.
    rest_id = _id('rest-svc1')
    restriction = {
        'id': rest_id, 'name': 'Academic protection Monday', 'department_id': _id('dept-1'),
        'status': 'active', 'active': True, 'revision': 1, 'kind': 'restriction',
        'definition': PolicyDefinition.model_validate({
            'scope': {'person_id': res1, 'service_id': _id('svc-1')},
            'severity': 'mandatory', 'strength': 'medium',
            'rule': {'kind': 'restriction'},
        }).model_dump(mode='json'),
    }
    rest_data = _four_tier_cross_location_world(order_scope='department', max_duties=2, extra_policies=[restriction])
    res_rest = solve_cpsat(rest_data, 5, deterministic=True)
    assert res_rest['status'] == 'candidate_feasible' and res_rest['validation']['valid']
    skip_rest = next(r for r in res_rest['summary']['skipped_priority_services'] if r['shift_id'] == s1)
    assert any(r['category'] == 'restriction' and r['code'] == 'RESTRICTION' and r['rule_id'] == rest_id
               for r in skip_rest['reasons'])

    # 3. Unqualified (missing eligibility for Service 1): bypasses Service 1, reports unqualified reason.
    eligs_without_s1 = [{'id': _id(f'el-res-1-svc-{i}'), 'person_id': res1, 'service_id': _id(f'svc-{i}'),
                         'starts_on': '2026-01-01', 'ends_on': None} for i in (2, 3, 4)]
    unqual_data = _four_tier_cross_location_world(order_scope='department', max_duties=2, eligibilities=eligs_without_s1)
    res_unqual = solve_cpsat(unqual_data, 5, deterministic=True)
    assert res_unqual['status'] == 'candidate_feasible' and res_unqual['validation']['valid']
    skip_unqual = next(r for r in res_unqual['summary']['skipped_priority_services'] if r['shift_id'] == s1)
    assert any(r['category'] == 'unqualified' and r['code'] == 'ELIGIBILITY_MISSING' for r in skip_unqual['reasons'])

    # 4. Mandatory cover elsewhere overlapping Service 1: reports mandatory_cover_elsewhere.
    overlap_data = _four_tier_cross_location_world(order_scope='department', max_duties=2)
    cover_type = _id('type-cover')
    cover_shift = _id('shift-mandatory-cover')
    overlap_data['types'][cover_type] = {
        'id': cover_type, 'name': 'Mandatory Ward Cover', 'department_id': _id('dept-1'), 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': TypeDefinition.model_validate({'requirements': [{'minimum': 1, 'maximum': 1}]}).model_dump(mode='json'),
    }
    overlap_data['shifts'].append({
        'id': cover_shift, 'workspace_id': _id('ws-1'), 'assignment_type_id': cover_type,
        'type_revision': 1, 'type_snapshot': copy.deepcopy(overlap_data['types'][cover_type]),
        'location_id': _id('loc-1'), 'service_ids': [], 'start': '2027-01-04T08:00:00+00:00',
        'end': '2027-01-04T12:00:00+00:00', 'locked': True, 'cancelled': False, 'closed': False,
        'attributes': {},
        'participants': [{
            'id': _id('locked-cover'), 'shift_id': cover_shift, 'person_id': res1,
            'start': '2027-01-04T08:00:00+00:00', 'end': '2027-01-04T12:00:00+00:00',
            'participation': 'staff', 'overtime': False, 'fixed': True, 'revision': 1,
        }],
    })
    overlap_data['focus_ids'].append(cover_shift)
    overlap_data['shifts'][1]['participants'] = [{
        'id': _id('s2-assign'), 'shift_id': s2, 'person_id': res1,
        'start': overlap_data['shifts'][1]['start'], 'end': overlap_data['shifts'][1]['end'],
        'participation': 'staff', 'overtime': False, 'revision': 1,
    }]
    skips_overlap = explain_skipped_priority_services(overlap_data)
    skip_cov = next(r for r in skips_overlap if r['shift_id'] == s1)
    assert any(r['category'] == 'mandatory_cover_elsewhere' for r in skip_cov['reasons'])

    # 5. Quota cap: resident already used their 1 weekly duty on another day, Service 1 skipped due to quota_cap.
    cap_data = _four_tier_cross_location_world(order_scope='department', max_duties=1)
    cap_data['shifts'][1]['participants'] = [{
        'id': _id('s2-cap'), 'shift_id': s2, 'person_id': res1,
        'start': cap_data['shifts'][1]['start'], 'end': cap_data['shifts'][1]['end'],
        'participation': 'staff', 'overtime': False, 'revision': 1,
    }]
    skips_cap = skipped_priority_services(cap_data)
    skip_q = next(r for r in skips_cap if r['shift_id'] == s1)
    assert any(r['category'] == 'quota_cap' and r['code'] == 'MAX_DUTIES' for r in skip_q['reasons'])


# ---------------------------------------------------------------------------
# Area 5: Whole-day alternation, sequence start date, leave skipping & tolerance
# ---------------------------------------------------------------------------

def _procedure_clinic_world(*, days=('2027-01-04', '2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08'),
                            people_specs=None, alternation_settings=None, availability=None,
                            categories=None, tags=None, lead_mode=False):
    people_specs = people_specs or [
        {'id': _id('clin-a'), 'name': 'Clinician Alpha'},
        {'id': _id('clin-b'), 'name': 'Clinician Beta'},
    ]
    loc_proc = _id('loc-proc')
    svc_proc = _id('svc-proc')
    type_proc = _id('type-proc')
    locations = [{'id': loc_proc, 'name': 'Procedure Suite'}]
    services = [{'id': svc_proc, 'name': 'Procedure Clinic'}]
    req_min = 2 if lead_mode else 1
    req_max = 2 if lead_mode else 1
    types = [{
        'id': type_proc, 'name': 'Procedure Session',
        'definition': {'requirements': [{'minimum': req_min, 'maximum': req_max}]},
    }]
    shifts = []
    for day in days:
        for slot, (s_hr, e_hr) in (('am', ('08:00', '12:00')), ('pm', ('13:00', '17:00'))):
            shifts.append({
                'id': _id(f'proc-{day}-{slot}'),
                'assignment_type_id': type_proc,
                'location_id': loc_proc,
                'service_ids': [svc_proc],
                'start': f'{day}T{s_hr}:00+00:00',
                'end': f'{day}T{e_hr}:00+00:00',
            })
    policies = []
    if lead_mode:
        policies.append(_catalogue_policy(
            _id('lead-rule'), 'Procedure Lead', 'team_leads',
            [{
                'id': _id('lead-line-1'),
                'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [type_proc]}]},
                'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                'settings': {'team_lead_requirement': {'continuity': 'whole_duty'}},
            }],
        ))
    if alternation_settings is not None:
        policies.append(_catalogue_policy(
            _id('alt-rule'), 'Procedure Whole-Day Alternation', 'duty_alternation',
            [{
                'id': _id('alt-line-1'),
                'who': {'conditions': [{'field': 'person_ids', 'values': [p['id'] for p in people_specs]}]},
                'where': {'conditions': [{'field': 'service_ids', 'values': [svc_proc]}]},
                'numbers': {'apply': {'value': None, 'level': 'high'}},
                'settings': {'duty_alternation': alternation_settings},
            }],
            revision=2,
        ))
    return _base_snapshot(
        people_specs=people_specs, locations=locations, services=services, types=types, shifts=shifts,
        policies=policies, availability=availability, categories=categories, tags=tags,
    )


def test_procedure_clinic_whole_day_alternation_with_sequence_start_and_leave_recovery():
    first, second = sorted([_id('clin-a'), _id('clin-b')])
    # Sequence starts Tuesday 2027-01-05 (Monday 2027-01-04 is prior to start date and ungoverned).
    data = _procedure_clinic_world(
        people_specs=[
            {'id': first, 'name': 'Clinician Alpha'},
            {'id': second, 'name': 'Clinician Beta'},
        ],
        alternation_settings={
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-01-05',
            'tolerance_percent': 0,
            'tolerance_units': 0,
            'lead_only': False,
        },
    )
    # Fix Monday AM+PM to `first`; because Monday < sequence_starts_on, Tuesday starts fresh (0 vs 0 -> `first`!),
    # proving Monday does not count toward the anchored cadence.
    mon_ids = {_id('proc-2027-01-04-am'), _id('proc-2027-01-04-pm')}
    for s in data['shifts']:
        if s['id'] in mon_ids:
            s['participants'] = [{
                'id': _id(f"fix-{s['id']}"), 'shift_id': s['id'], 'person_id': first,
                'start': s['start'], 'end': s['end'], 'participation': 'staff',
                'overtime': False, 'fixed': True, 'revision': 1,
            }]

    for engine_name, engine in (('cpsat', lambda d: solve_cpsat(d, 5, deterministic=True)),
                                ('greedy', lambda d: solve_greedy(d, 5, deterministic=True))):
        result = engine(data)
        assert result['status'] == 'candidate_feasible', (engine_name, result)
        assert result['validation']['valid'], (engine_name, result['validation']['findings'])
        cand = apply(data, result)
        by_shift = {s['id']: [p['person_id'] for p in s['participants']] for s in cand['shifts']}
        for day in ('2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08'):
            assert by_shift[_id(f'proc-{day}-am')] == by_shift[_id(f'proc-{day}-pm')], (engine_name, day)
        seq = [by_shift[_id(f'proc-{day}-am')][0] for day in ('2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08')]
        assert seq == [first, second, first, second], (engine_name, seq)
        alt_warns = [f for f in finding_observations(evaluate(cand)) if f['code'].startswith('DUTY_ALTERNATION_')]
        assert not alt_warns, (engine_name, alt_warns)
        if engine_name == 'cpsat':
            rot_decs = result['summary']['rotation_decisions']
            assert len(rot_decs) == 8  # 4 governed days * 2 sessions (Mon excluded by sequence_starts_on)
            tue_pm = next(r for r in rot_decs if r['shift_id'] == _id('proc-2027-01-05-pm'))
            assert tue_pm['selected'][0]['person_id'] == first
            assert tue_pm['selected'][0]['reason'] == 'same_day_continuity'
            assert any(s['person_id'] == second
                       and any(x['category'] == 'same_day_continuity' for x in s['reasons'])
                       for s in tue_pm['skipped'])

    # Leave skipping & recovery: `second` is on leave on Wednesday 2027-01-06.
    leave_data = _procedure_clinic_world(
        days=('2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08'),
        people_specs=[
            {'id': first, 'name': 'Clinician Alpha'},
            {'id': second, 'name': 'Clinician Beta'},
        ],
        alternation_settings={
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-01-05',
            'tolerance_percent': 0,
            'tolerance_units': 0,
            'lead_only': False,
        },
        availability=[{
            'id': _id('leave-b-wed'), 'person_id': second, 'kind': 'approved_leave',
            'start': '2027-01-06T00:00:00+00:00', 'end': '2027-01-07T00:00:00+00:00',
            'reason': 'PRIVATE_LEAVE_NOTE',
        }],
    )
    res_leave = solve_cpsat(leave_data, 5, deterministic=True)
    assert res_leave['status'] == 'candidate_feasible' and res_leave['validation']['valid']
    cand_leave = apply(leave_data, res_leave)
    by_shift = {s['id']: [p['person_id'] for p in s['participants']] for s in cand_leave['shifts']}
    assert [by_shift[_id(f'proc-{d}-am')][0] for d in ('2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08')] == [
        first, first, second, second
    ]
    for d in ('2027-01-05', '2027-01-06', '2027-01-07', '2027-01-08'):
        assert by_shift[_id(f'proc-{d}-am')] == by_shift[_id(f'proc-{d}-pm')]
    assert not [f for f in finding_observations(evaluate(cand_leave)) if f['code'].startswith('DUTY_ALTERNATION_')]
    wed_dec = next(r for r in res_leave['summary']['rotation_decisions'] if r['shift_id'] == _id('proc-2027-01-06-am'))
    skipped_b = next(s for s in wed_dec['skipped'] if s['person_id'] == second)
    assert any(r['category'] == 'leave' for r in skipped_b['reasons'])
    assert 'PRIVATE_LEAVE_NOTE' not in str(wed_dec)


def test_duty_alternation_fair_rotation_tolerance_and_priority_tiers():
    clin_a, clin_b = _id('clin-a'), _id('clin-b')
    data = _procedure_clinic_world(
        days=('2027-01-05', '2027-01-06', '2027-01-07'),
        alternation_settings={
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-01-05',
            'tolerance_percent': 0,
            'tolerance_units': 1,
            'lead_only': False,
        },
    )
    thu_ids = {_id('proc-2027-01-07-am'), _id('proc-2027-01-07-pm')}
    within = copy.deepcopy(data)
    for s in within['shifts']:
        pid = clin_b if s['id'] in thu_ids else clin_a
        s['participants'] = [{
            'id': _id(f"p-{s['id']}"), 'shift_id': s['id'], 'person_id': pid,
            'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False, 'revision': 1,
        }]
    assert not [f for f in finding_observations(evaluate(within)) if f['code'] == 'DUTY_ALTERNATION_ORDER']

    exceeded = copy.deepcopy(data)
    for s in exceeded['shifts']:
        s['participants'] = [{
            'id': _id(f"p-{s['id']}"), 'shift_id': s['id'], 'person_id': clin_a,
            'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False, 'revision': 1,
        }]
    order_warns = [f for f in finding_observations(evaluate(exceeded)) if f['code'] == 'DUTY_ALTERNATION_ORDER']
    assert len(order_warns) == 1
    assert order_warns[0]['person_id'] == clin_a
    assert order_warns[0]['detail']['turns'] == 2 and order_warns[0]['detail']['fewest_turns'] == 0
    assert order_warns[0]['detail']['leeway'] == 1

    # Priority groups using tags: Tier 1 (Senior tag) beats Tier 2 (Junior tag); when Tier 1 is on leave, Tier 2 alternates!
    tag_sen, tag_jun = _id('tag-senior'), _id('tag-junior')
    sen1, jun1, jun2 = _id('sen-1'), _id('jun-1'), _id('jun-2')
    tags = {
        tag_sen: {'id': tag_sen, 'name': 'Senior Operator', 'members': {'people': [sen1]}},
        tag_jun: {'id': tag_jun, 'name': 'Junior Operator', 'members': {'people': [jun1, jun2]}},
    }
    people = [
        {'id': sen1, 'name': 'Senior One'},
        {'id': jun1, 'name': 'Junior One'},
        {'id': jun2, 'name': 'Junior Two'},
    ]
    prio_data = _procedure_clinic_world(
        days=('2027-01-05', '2027-01-06', '2027-01-07'),
        people_specs=people,
        tags=tags,
        alternation_settings={
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-01-05',
            'tolerance_percent': 0,
            'tolerance_units': 0,
            'lead_only': False,
            'priority_groups': [
                {'conditions': [{'field': 'tags', 'values': ['Senior Operator']}]},
                {'conditions': [{'field': 'tags', 'values': ['Junior Operator']}]},
            ],
        },
        availability=[{
            'id': _id('sen-leave'), 'person_id': sen1, 'kind': 'approved_leave',
            'start': '2027-01-06T00:00:00+00:00', 'end': '2027-01-08T00:00:00+00:00',
        }],
    )
    res_prio = solve_cpsat(prio_data, 5, deterministic=True)
    assert res_prio['status'] == 'candidate_feasible' and res_prio['validation']['valid']
    cand_prio = apply(prio_data, res_prio)
    by_shift = {s['id']: [p['person_id'] for p in s['participants']] for s in cand_prio['shifts']}
    assert by_shift[_id('proc-2027-01-05-am')] == by_shift[_id('proc-2027-01-05-pm')] == [sen1]
    assert by_shift[_id('proc-2027-01-06-am')] == by_shift[_id('proc-2027-01-06-pm')] == [jun1]
    assert by_shift[_id('proc-2027-01-07-am')] == by_shift[_id('proc-2027-01-07-pm')] == [jun2]
    assert not [f for f in finding_observations(evaluate(cand_prio)) if f['code'].startswith('DUTY_ALTERNATION_')]


def test_least_used_lead_whole_day_alternation_sequence_start_and_tolerance():
    clin_a, clin_b = _id('clin-a'), _id('clin-b')
    type_proc = _id('type-proc')
    data = _procedure_clinic_world(
        days=('2027-01-04', '2027-01-05', '2027-01-06'),
        lead_mode=True,
        alternation_settings=None,
    )
    data['policies'].append(_catalogue_policy(
        _id('fair-lead'), 'Whole-day Lead Rotation', 'fair_share',
        [{
            'id': _id('fair-lead-line'),
            'who': {'conditions': [{'field': 'person_ids', 'values': [clin_a, clin_b]}]},
            'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [type_proc]}]},
            'numbers': {'apply': {'value': None, 'level': 'high'}},
            'settings': {'balance_goal': {
                'metric': 'lead_turns', 'period': 'rota', 'aim': 'least_used_lead',
                'alternation_unit': 'day', 'sequence_starts_on': '2027-01-05',
                'tolerance_percent': 0, 'tolerance_units': 0,
            }},
        }],
    ))
    mon_ids = {_id('proc-2027-01-04-am'), _id('proc-2027-01-04-pm')}
    for s in data['shifts']:
        is_mon = s['id'] in mon_ids
        s['participants'] = [
            {'id': _id(f"a-{s['id']}"), 'shift_id': s['id'], 'person_id': clin_a,
             'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False,
             'team_lead': is_mon, 'fixed': is_mon, 'revision': 1},
            {'id': _id(f"b-{s['id']}"), 'shift_id': s['id'], 'person_id': clin_b,
             'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False,
             'team_lead': False, 'fixed': is_mon, 'revision': 1},
        ]

    for engine_name, engine in (('cpsat', lambda d: solve_cpsat(d, 5, deterministic=True)),
                                ('greedy', lambda d: solve_greedy(d, 5, deterministic=True))):
        res = engine(data)
        assert res['status'] == 'candidate_feasible' and res['validation']['valid'], (engine_name, res)
        cand = apply(data, res)
        leads_by_shift = {s['id']: [p['person_id'] for p in s['participants'] if p.get('team_lead')]
                          for s in cand['shifts']}
        assert leads_by_shift[_id('proc-2027-01-05-am')] == leads_by_shift[_id('proc-2027-01-05-pm')], (engine_name, leads_by_shift)
        assert leads_by_shift[_id('proc-2027-01-06-am')] == leads_by_shift[_id('proc-2027-01-06-pm')], (engine_name, leads_by_shift)
        assert leads_by_shift[_id('proc-2027-01-05-am')] != leads_by_shift[_id('proc-2027-01-06-am')], (engine_name, leads_by_shift)
        assert not [f for f in finding_observations(evaluate(cand)) if f['code'] == 'LEAD_TURNS_PREFERENCE']

    # Same-day switch on Tue PM triggers LEAD_TURNS_PREFERENCE with same_day_switch=True and skipped_candidates!
    split = copy.deepcopy(data)
    for s in split['shifts']:
        if s['id'] == _id('proc-2027-01-05-am'):
            s['participants'][0]['team_lead'] = True
        elif s['id'] == _id('proc-2027-01-05-pm'):
            s['participants'][1]['team_lead'] = True
        elif s['id'] in {_id('proc-2027-01-06-am'), _id('proc-2027-01-06-pm')}:
            s['participants'][1]['team_lead'] = True
    warns = [f for f in finding_observations(evaluate(split)) if f['code'] == 'LEAD_TURNS_PREFERENCE']
    pm_warn = next(f for f in warns if f['shift_id'] == _id('proc-2027-01-05-pm'))
    assert pm_warn['detail']['same_day_switch'] is True
    assert pm_warn['detail']['alternation_unit'] == 'day'
    assert any(c['person_id'] == clin_a and c['led_earlier_same_day'] for c in pm_warn['detail']['skipped_candidates'])

    # Fair rotation tolerance on least_used_lead: tolerance_units=1 allows 1-turn lead ahead without warning/loss!
    tol_data = copy.deepcopy(data)
    tol_data['policies'][-1]['definition']['rule']['lines'][0]['settings']['balance_goal'].update({
        'tolerance_units': 1, 'tolerance_percent': 0,
    })
    for s in tol_data['shifts']:
        if s['id'] not in mon_ids:
            s['participants'][0]['team_lead'] = True
    assert not [f for f in finding_observations(evaluate(tol_data)) if f['code'] == 'LEAD_TURNS_PREFERENCE']
    eff = active_rules(tol_data['policies'], context=tol_data)
    lead_losses = [item['loss'] for item in allocation_score_items({**tol_data, 'policies': eff})
                   if item['label'] == 'lead with fewer turns']
    assert all(loss == 0 for loss in lead_losses)

    # Also verify duty_alternation with lead_only=True alternates whole-day leads cleanly in CP-SAT and greedy!
    first, second = sorted([clin_a, clin_b])
    lead_alt_data = _procedure_clinic_world(
        days=('2027-01-05', '2027-01-06', '2027-01-07'),
        people_specs=[{'id': first, 'name': 'Clinician Alpha'}, {'id': second, 'name': 'Clinician Beta'}],
        lead_mode=True,
        alternation_settings={
            'alternation_unit': 'day', 'sequence_starts_on': '2027-01-05',
            'tolerance_percent': 0, 'tolerance_units': 0, 'lead_only': True,
        },
    )
    for s in lead_alt_data['shifts']:
        s['participants'] = [
            {'id': _id(f"la-{s['id']}"), 'shift_id': s['id'], 'person_id': first,
             'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False,
             'team_lead': False, 'revision': 1},
            {'id': _id(f"lb-{s['id']}"), 'shift_id': s['id'], 'person_id': second,
             'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False,
             'team_lead': False, 'revision': 1},
        ]
    for engine_name, engine in (('cpsat', lambda d: solve_cpsat(d, 5, deterministic=True)),
                                ('greedy', lambda d: solve_greedy(d, 5, deterministic=True))):
        res = engine(lead_alt_data)
        assert res['status'] == 'candidate_feasible' and res['validation']['valid'], (engine_name, res)
        cand = apply(lead_alt_data, res)
        by_s = {s['id']: [p['person_id'] for p in s['participants'] if p.get('team_lead')] for s in cand['shifts']}
        for d in ('2027-01-05', '2027-01-06', '2027-01-07'):
            assert by_s[_id(f'proc-{d}-am')] == by_s[_id(f'proc-{d}-pm')], (engine_name, d, by_s)
        assert [by_s[_id(f'proc-{d}-am')][0] for d in ('2027-01-05', '2027-01-06', '2027-01-07')] == [
            first, second, first
        ], (engine_name, by_s)
        assert not [f for f in finding_observations(evaluate(cand)) if f['code'].startswith('DUTY_ALTERNATION_')]


# ---------------------------------------------------------------------------
# Area 5: Seniority & rotation selection/skip rationale
# ---------------------------------------------------------------------------

def test_seniority_order_enrichment_and_lead_decision_rationale():
    cat_cons, cat_fel = _id('cat-consultant'), _id('cat-fellow')
    cons1, cons_leave, fellow1 = _id('cons-1'), _id('cons-leave'), _id('fellow-1')
    loc1, svc1, type1, shift1 = _id('loc-main'), _id('svc-main'), _id('type-main'), _id('shift-lead-1')
    categories = {
        cat_cons: {'id': cat_cons, 'name': 'Consultant'},
        cat_fel: {'id': cat_fel, 'name': 'Senior Fellow'},
    }
    people = [
        {'id': cons1, 'name': 'Dr. Alpha', 'category_id': cat_cons},
        {'id': cons_leave, 'name': 'Dr. Away', 'category_id': cat_cons},
        {'id': fellow1, 'name': 'Dr. Beta', 'category_id': cat_fel},
    ]
    data = _base_snapshot(
        people_specs=people,
        locations=[{'id': loc1, 'name': 'Main Clinic'}],
        services=[{'id': svc1, 'name': 'Outpatient'}],
        types=[{'id': type1, 'name': 'Day Duty', 'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]}}],
        shifts=[{
            'id': shift1, 'assignment_type_id': type1, 'location_id': loc1,
            'service_ids': [svc1], 'start': '2027-01-04T08:00:00+00:00', 'end': '2027-01-04T16:00:00+00:00',
            'participants': [
                {'id': _id('p1'), 'shift_id': shift1, 'person_id': cons1,
                 'start': '2027-01-04T08:00:00+00:00', 'end': '2027-01-04T16:00:00+00:00',
                 'participation': 'staff', 'overtime': False, 'team_lead': False, 'revision': 1},
                {'id': _id('p2'), 'shift_id': shift1, 'person_id': fellow1,
                 'start': '2027-01-04T08:00:00+00:00', 'end': '2027-01-04T16:00:00+00:00',
                 'participation': 'staff', 'overtime': False, 'team_lead': True, 'revision': 1},
            ],
        }],
        categories=categories,
        availability=[{
            'id': _id('av-away'), 'person_id': cons_leave, 'kind': 'approved_leave',
            'start': '2027-01-04T00:00:00+00:00', 'end': '2027-01-05T00:00:00+00:00',
            'reason': 'SECRET_ABSENCE_REASON',
        }],
        policies=[_catalogue_policy(
            _id('lead-order-policy'), 'Seniority Lead Order', 'team_leads',
            [{
                'id': _id('lead-order-line'),
                'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [type1]}]},
                'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                'settings': {'team_lead_requirement': {
                    'continuity': 'whole_duty',
                    'selection_order': [
                        {'conditions': [{'field': 'category_ids', 'values': [cat_cons]}]},
                        {'conditions': [{'field': 'category_ids', 'values': [cat_fel]}]},
                    ],
                }},
            }],
        )],
    )

    # 1. Enriched LEAD_NOT_QUALIFIED finding & nomination_failures surface matched tier, winning tier, and blockers!
    checked = evaluate(data)
    [order_err] = [f for f in finding_observations(checked) if f['code'] == 'LEAD_NOT_QUALIFIED']
    assert order_err['message'].startswith(leadership.LEAD_ORDER_MESSAGE)
    assert 'Consultant' in order_err['message'] and 'Dr. Alpha' in order_err['message']
    assert order_err['detail']['matched_tier'] == 2
    assert order_err['detail']['matched_tier_label'] == 'Senior Fellow'
    assert order_err['detail']['winning_tier'] == 1
    assert order_err['detail']['winning_tier_label'] == 'Consultant'
    assert order_err['detail']['higher_tier_blocker_ids'] == [cons1]
    assert order_err['detail']['higher_tier_blocker_names'] == ['Dr. Alpha']

    expanded = {**data, 'policies': active_rules(data['policies'], context=data)}
    leadership.prepare(expanded)
    boundaries = leadership.lead_order_boundaries(expanded, expanded['shifts'][0])
    failures = leadership.nomination_failures(expanded, expanded['shifts'][0], expanded['shifts'][0]['participants'][1],
                                              boundaries=boundaries)
    assert len(failures) == 1
    assert failures[0]['matched_tier'] == 2 and failures[0]['matched_tier_label'] == 'Senior Fellow'
    assert failures[0]['winning_tier'] == 1 and failures[0]['winning_tier_label'] == 'Consultant'
    assert failures[0]['higher_tier_blocker_ids'] == [cons1]

    # 2. After solving, lead_decisions in summary and explain_seniority_and_rotation_decisions explain winner & skips!
    solve_data = copy.deepcopy(data)
    solve_data['shifts'][0]['participants'][1]['team_lead'] = False
    res = solve_cpsat(solve_data, 5, deterministic=True)
    assert res['status'] == 'candidate_feasible' and res['validation']['valid']
    [lead_dec] = res['summary']['lead_decisions']
    assert lead_dec['shift_id'] == shift1
    assert lead_dec['selected'][0]['person_id'] == cons1
    assert lead_dec['selected'][0]['matched_tier'] == 1
    assert lead_dec['selected'][0]['matched_tier_label'] == 'Consultant'
    assert lead_dec['selected'][0]['reason'] == 'highest_eligible_seniority_tier'
    skipped_fellow = next(s for s in lead_dec['skipped'] if s['person_id'] == fellow1)
    assert skipped_fellow['matched_tier'] == 2
    assert any(r['category'] == 'higher_seniority_tier_present' and r['higher_tier_blocker_ids'] == [cons1]
               for r in skipped_fellow['reasons'])
    skipped_away = next(s for s in lead_dec['skipped'] if s['person_id'] == cons_leave)
    assert any(r['category'] == 'leave' for r in skipped_away['reasons'])
    assert 'SECRET_ABSENCE_REASON' not in str(lead_dec)

    cand = apply(solve_data, res)
    diag = explain_seniority_and_rotation_decisions(cand)
    assert diag['lead_decisions'][0]['selected'][0]['person_id'] == cons1

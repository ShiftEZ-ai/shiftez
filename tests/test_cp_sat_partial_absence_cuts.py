"""Pure domain regressions for kept partial-absence duty cuts."""
from copy import deepcopy
from uuid import uuid5, NAMESPACE_URL
from unittest.mock import patch

from packages.domain.cp_sat import generate as cp_sat_generate
import packages.domain.cp_sat as cp_sat_module
from packages.domain.generation import generate as greedy_generate
from packages.domain.validation import evaluate, finding_observations
from tests.test_hotfix_placement_seniority import _base_snapshot


def _id(value):
    return str(uuid5(NAMESPACE_URL, 'partial-absence:' + value))


def _world(*, overlap=False, trainee=False, override=True):
    p1, p2 = _id('p1'), _id('p2')
    loc, service, typ, shift = (_id(value) for value in ('loc', 'service', 'type', 'shift'))
    start, end = '2027-01-04T08:00:00+00:00', ('2027-01-04T12:00:00+00:00' if trainee else '2027-01-04T16:00:00+00:00')
    category = _id('trainee-category')
    definition = {'requirements': [{'minimum': 1, 'maximum': 2}]}
    people = [{'id': p1, 'name': 'Synthetic One'}]
    participants = [{
        'id': _id('assignment-1'), 'shift_id': shift, 'person_id': p1,
        'start': start, 'end': end, 'participation': 'trainee' if trainee else 'staff',
        'overtime': False, 'revision': 1, 'fixed': True,
        **({'override_reason': 'Synthetic kept leave override'} if override else {}),
    }]
    if not trainee:
        people.append({'id': p2, 'name': 'Synthetic Two'})
        participants.append({
            'id': _id('assignment-2'), 'shift_id': shift, 'person_id': p2,
            'start': start, 'end': end, 'participation': 'staff',
            'overtime': False, 'revision': 1, 'fixed': True,
            **({'override_reason': 'Synthetic kept leave override'} if override else {}),
        })
    if trainee:
        definition['supervision'] = {
            'trainee_category_ids': [category], 'capability_id': _id('supervisor-capability'),
            'trainees_per_supervisor': 1, 'require_pairing': False,
        }
    data = _base_snapshot(
        people_specs=[{**person, **({'category_id': category} if trainee else {})} for person in people],
        locations=[{'id': loc, 'name': 'Synthetic Room'}],
        services=[{'id': service, 'name': 'Synthetic Service'}],
        types=[{'id': typ, 'name': 'Synthetic Duty', 'definition': definition}],
        shifts=[{'id': shift, 'assignment_type_id': typ, 'location_id': loc,
                 'service_ids': [service], 'start': start, 'end': end,
                 'participants': participants}],
        categories={category: {'id': category, 'name': 'Synthetic Trainee'}} if trainee else None,
        availability=[],
    )
    data['focus_ids'] = [shift]
    if trainee:
        data['availability'].append({'id': _id('trainee-leave'), 'person_id': p1,
                                     'kind': 'recorded_leave', 'start': '2027-01-04T10:00:00+00:00', 'end': end})
        data['capabilities'][definition['supervision']['capability_id']] = {
            'id': definition['supervision']['capability_id'], 'name': 'Synthetic Supervision',
            'starts_on': '2020-01-01', 'ends_on': None,
        }
    elif overlap:
        data['availability'].extend([
            {'id': _id('leave-1'), 'person_id': p1, 'kind': 'recorded_leave',
             'start': '2027-01-04T11:00:00+00:00', 'end': '2027-01-04T13:00:00+00:00'},
            {'id': _id('leave-2'), 'person_id': p2, 'kind': 'recorded_leave',
             'start': '2027-01-04T11:00:00+00:00', 'end': '2027-01-04T13:00:00+00:00'},
        ])
    else:
        data['availability'].extend([
            {'id': _id('leave-1'), 'person_id': p1, 'kind': 'recorded_leave',
             'start': '2027-01-04T12:00:00+00:00', 'end': end},
            {'id': _id('leave-2'), 'person_id': p2, 'kind': 'recorded_leave',
             'start': start, 'end': '2027-01-04T12:00:00+00:00'},
        ])
    return data, shift


def _codes(result):
    return [finding['code'] for finding in finding_observations(result)]


def _pooled_world(*, staggered=False, include_healthy=False, with_policy=True):
    people = [_id('pool-p1'), _id('pool-p2')]
    if include_healthy:
        people.append(_id('pool-p3'))
    loc, service, typ = (_id(value) for value in ('pool-loc', 'pool-service', 'pool-type'))
    shifts = [_id('pool-s1'), _id('pool-s2')]
    start, end = '2027-01-04T08:00:00+00:00', '2027-01-04T16:00:00+00:00'
    people_specs = [{'id': pid, 'name': f'Synthetic Pool {index}'} for index, pid in enumerate(people, 1)]
    def participant(index, sid, pid):
        return {'id': _id(f'pool-assignment-{index}'), 'shift_id': sid, 'person_id': pid,
                'start': start, 'end': end, 'participation': 'staff', 'overtime': False,
                'revision': 1, 'fixed': True}
    shift_rows = [
        {'id': shifts[0], 'assignment_type_id': typ, 'location_id': loc, 'service_ids': [service],
         'start': start, 'end': end, 'participants': [participant(1, shifts[0], people[0])]},
        {'id': shifts[1], 'assignment_type_id': typ, 'location_id': loc, 'service_ids': [service],
         'start': start, 'end': end, 'participants': []},
    ]
    if staggered:
        shift_rows[1]['participants'] = [participant(2, shifts[1], people[1])]
    else:
        shift_rows[0]['participants'].append(participant(2, shifts[0], people[1]))
    data = _base_snapshot(
        people_specs=people_specs,
        locations=[{'id': loc, 'name': 'Synthetic Pool Room'}],
        services=[{'id': service, 'name': 'Synthetic Pool Service'}],
        types=[{'id': typ, 'name': 'Synthetic Pool Duty',
                'definition': {'requirements': [{'minimum': 0, 'maximum': 2}]}}],
        shifts=shift_rows,
        availability=[],
    )
    data['focus_ids'] = shifts
    if with_policy:
        data['policies'] = [{
            'id': _id('pool-policy'), 'revision': 1, 'name': 'Synthetic pooled cover',
            'kind': 'minimum_cover', 'status': 'active', 'active': True,
            'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {
                'scope': {'service_ids': [service]},
                'severity': 'mandatory',
                'rule': {'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
            },
        }]
    if staggered:
        data['availability'].extend([
            {'id': _id('pool-leave-1'), 'person_id': people[0], 'kind': 'recorded_leave',
             'start': '2027-01-04T12:00:00+00:00', 'end': end},
            {'id': _id('pool-leave-2'), 'person_id': people[1], 'kind': 'recorded_leave',
             'start': start, 'end': '2027-01-04T12:00:00+00:00'},
        ])
    else:
        data['availability'].extend([
            {'id': _id('pool-leave-1'), 'person_id': people[0], 'kind': 'recorded_leave',
             'start': '2027-01-04T12:00:00+00:00', 'end': end},
            {'id': _id('pool-leave-2'), 'person_id': people[1], 'kind': 'recorded_leave',
             'start': start, 'end': '2027-01-04T12:00:00+00:00'},
        ])
    return data, shifts, people


def test_service_group_peer_cuts_cover_empty_peer_without_additions():
    data, shifts, _ = _pooled_world()
    checked = evaluate(deepcopy(data))
    assert not [finding for finding in checked['findings'] if finding['code'] == 'SCOPED_COVERAGE_GAP'], checked['findings']
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL', result
    assert not result['additions'], result


def test_service_group_peer_cuts_cover_staggered_non_empty_peers_without_additions():
    data, shifts, _ = _pooled_world(staggered=True)
    checked = evaluate(deepcopy(data))
    assert not [finding for finding in checked['findings'] if finding['code'] == 'SCOPED_COVERAGE_GAP'], checked['findings']
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL', result
    assert not result['additions'], result


def test_service_group_peer_cuts_do_not_schedule_healthy_person_on_empty_peer():
    data, shifts, people = _pooled_world(include_healthy=True)
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL', result
    assert not [row for row in result['additions']
                if row['shift_id'] == shifts[1] and row['participant']['person_id'] == people[2]], result


def test_non_service_group_policy_adds_no_peer_boundary_cuts():
    data, shifts, people = _pooled_world(with_policy=False)
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL', result
    assert result['model_size'] == {'variables': 4, 'constraints': 7}, result
def test_complementary_kept_absences_cover_with_cp_sat_and_bounded_greedy():
    data, shift = _world(override=False)
    checked = evaluate(data)
    assert not [finding for finding in checked['findings'] if finding['code'] == 'COVERAGE_GAP'], checked['findings']
    assert [part['status'] for part in checked['coverage'] if part['shift_id'] == shift] == ['covered', 'covered']
    cp = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    greedy = greedy_generate(deepcopy(data), 5)
    # The two kept absences remain protected UNAVAILABLE findings. The solver and
    # bounded greedy must still agree that cover itself is complete, without
    # reporting a requirements conflict or inventing a replacement assignment.
    assert cp['status'] == greedy['status'] == 'candidate_with_gaps', (cp, greedy)
    assert cp['solver_status'] == 'OPTIMAL', cp
    assert not cp['additions'] and not greedy['additions'], (cp, greedy)
    assert 'COVERAGE_GAP' not in _codes(cp['validation'])
    assert 'COVERAGE_GAP' not in _codes(greedy['validation'])
    assert all(part['status'] == 'covered' for part in cp['validation']['coverage'])
    assert all(part['status'] == 'covered' for part in greedy['validation']['coverage'])


def test_overlapping_kept_absences_still_leave_a_mandatory_gap():
    data, shift = _world(overlap=True, override=False)
    assert 'COVERAGE_GAP' in _codes(evaluate(data))
    for result in (cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True),
                   greedy_generate(deepcopy(data), 5)):
        assert result['status'] in {'requirements_conflict', 'candidate_with_gaps'}, result
        assert result['status'] != 'candidate_feasible' or not result['validation']['valid'], result


def test_kept_trainee_partial_absence_has_no_translation_error():
    data, shift = _world(trainee=True, override=False)
    assert 'SUPERVISION_GAP' in _codes(evaluate(data))
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assert result['status'] != 'translation_error', result
    assert result['status'] == 'requirements_conflict', result


def test_open_assignment_never_uses_a_person_during_partial_absence():
    data, shift = _world(override=False)
    absent, healthy = _id('p1'), _id('p2')
    data['shifts'][0]['participants'] = []
    data['availability'] = [row for row in data['availability'] if row['person_id'] == absent]
    result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    assigned = [addition['participant']['person_id'] for addition in result['additions']]
    assert absent not in assigned, result
    assert healthy in assigned, result


def test_rotas_without_partial_absences_keep_the_existing_feasible_result():
    data, shift = _world(override=False)
    data['availability'] = []
    cp = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)
    greedy = greedy_generate(deepcopy(data), 5)
    assert cp['status'] == greedy['status'] == 'candidate_feasible'
    assert cp['validation']['valid'] and greedy['validation']['valid']
    assert 'COVERAGE_GAP' not in _codes(cp['validation'])
    assert 'COVERAGE_GAP' not in _codes(greedy['validation'])


def test_healthy_time_rules_and_preferences_do_not_add_absence_intervals():
    data, _ = _world(override=False)
    data['availability'] = []
    shift = data['shifts'][0]
    shift['type_snapshot']['definition']['requirements'][0]['target'] = 2
    data['types'][shift['assignment_type_id']]['definition']['requirements'][0]['target'] = 2
    people = [participant['person_id'] for participant in shift['participants']]
    groups = [{'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [pid]}]} for pid in people]
    data['policies'].append({
        'id': _id('healthy-time-combination'), 'revision': 1, 'name': 'Synthetic preferred combination',
        'kind': 'staffing_combinations', 'status': 'active', 'active': True,
        'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {
            'scope': {'weekdays': [0], 'start_time': '09:00', 'end_time': '11:00'},
            'severity': 'advisory',
            'rule': {'kind': 'staffing_combinations', 'groups': groups, 'combinations': [[1, 1], [2, 0]]},
        },
    })
    calls = []
    original = cp_sat_module.participation_coverage_boundaries

    def record(*args, **kwargs):
        calls.append(args[2]['person_id'])
        return original(*args, **kwargs)

    with patch.object(cp_sat_module, 'participation_coverage_boundaries', side_effect=record):
        result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible', result
    assert result['solver_status'] == 'OPTIMAL', result
    assert [(row['name'], row['value']) for row in result['objectives']] == [
        ('coverage', 0), ('desired_coverage', 0), ('weighted', 2)]
    assert result['model_size'] == {'variables': 6, 'constraints': 10}
    assert calls == people


def test_ordered_lead_duty_keeps_coverage_boundaries():
    data, shift = _world(override=False)
    data['availability'] = []
    data['shifts'][0]['participants'][0]['team_lead'] = True
    person_ids = [participant['person_id'] for participant in data['shifts'][0]['participants']]
    data['policies'].append({
        'id': _id('ordered-lead-policy'), 'revision': 1, 'name': 'Synthetic ordered lead',
        'kind': 'catalogue', 'status': 'active', 'active': True,
        'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {
            'rule': {
                'kind': 'catalogue', 'catalogue_version': 1, 'id': 'team_leads',
                'lines': [{
                    'id': _id('ordered-lead-line'),
                    'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [data['shifts'][0]['assignment_type_id']]}]},
                    'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                    'settings': {'team_lead_requirement': {'selection_order': [
                        {'conditions': [{'field': 'person_ids', 'values': [person_ids[0]]}]},
                        {'conditions': [{'field': 'person_ids', 'values': [person_ids[1]]}]},
                    ]}},
                }],
            },
        },
    })
    calls = []
    original = cp_sat_module.coverage_boundaries

    def record(*args, **kwargs):
        calls.append(args[1]['id'])
        return original(*args, **kwargs)

    with patch.object(cp_sat_module, 'coverage_boundaries', side_effect=record):
        result = cp_sat_generate(deepcopy(data), 5, workers=1, deterministic=True)

    assert result['status'] == 'candidate_feasible', result
    assert calls == [shift]

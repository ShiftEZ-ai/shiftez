"""CP-SAT cover and validation for overlapping duties with different start times."""
from collections import Counter
from datetime import timedelta
from uuid import NAMESPACE_URL, uuid5

import pytest

from packages.domain.cp_sat import generate
from packages.domain.solver_rules import COMPILER_VERSION
from packages.domain.time import aware
from packages.domain.validation import finding_observations
from tests.golden_checks import place
from tests.test_engine_workload_review import policy
from tests.test_hotfix_placement_seniority import _base_snapshot

pytestmark = pytest.mark.unit

_HOURLY = (('08:00', '16:00'), ('09:00', '17:00'), ('10:00', '18:00'),
           ('11:00', '19:00'), ('12:00', '20:00'))
_STAGGERED = tuple(sorted((*_HOURLY, ('08:30', '16:30'), ('09:30', '17:30'))))


def _uid(name):
    return str(uuid5(NAMESPACE_URL, 'cp-sat-4539-pr1:' + name))


def _grant_capability(data, capability, people):
    dates = {'starts_on': '2020-01-01', 'ends_on': None}
    data['capabilities'][capability] = {'id': capability, 'name': 'Synthetic capability', **dates}
    data['grants'].extend({
        'id': _uid(f'grant-{capability}-{pid}'), 'person_id': pid,
        'department_id': data['workspace']['department_id'], 'service_id': None,
        'capability_id': capability, **dates,
    } for pid in people)


def _staggered_world(*, days=2, people_count=16, starts=_STAGGERED, minimum=1, target=2,
                     maximum=2, with_capability=True, max_hours_week=40):
    people = [_uid(f'p-{i}') for i in range(people_count)]
    loc, service, typ, cap = map(_uid, ('loc', 'srv', 'type', 'cap'))
    requirement = {'minimum': minimum, 'maximum': maximum}
    if target is not None:
        requirement['target'] = target
    if with_capability:
        requirement['capabilities'] = [{'capability_id': cap, 'minimum': 1}]
    shifts = [
        {'id': _uid(f's-{day}-{index}'), 'assignment_type_id': typ,
         'location_id': loc, 'service_ids': [service],
         'start': f'2027-01-{4 + day:02d}T{start}:00+00:00',
         'end': f'2027-01-{4 + day:02d}T{end}:00+00:00'}
        for day in range(days) for index, (start, end) in enumerate(starts)
    ]
    data = _base_snapshot(
        people_specs=[{'id': pid, 'name': f'Synthetic {i}'} for i, pid in enumerate(people)],
        locations=[{'id': loc, 'name': 'Synthetic Clinic'}],
        services=[{'id': service, 'name': 'Synthetic Service'}],
        types=[{'id': typ, 'name': 'Staggered Clinic', 'definition': {'requirements': [requirement]}}],
        shifts=shifts,
    )
    if with_capability:
        _grant_capability(data, cap, people[:max(1, people_count * 3 // 4)])
    if max_hours_week is not None:
        data['policies'].append(policy(data, {'kind': 'max_hours', 'hours': max_hours_week, 'window': 'week'}))
    return data, data['shifts'], people


def _partial_absence_world():
    data, shifts, people = _staggered_world(days=1, people_count=10, starts=_HOURLY[:4], maximum=3,
                                           with_capability=False, max_hours_week=None)
    first = shifts[0]
    place(data, first['id'], [{'person_id': people[0], 'fixed': True}])
    data['availability'].append({
        'id': _uid('leave-p0'), 'person_id': people[0], 'kind': 'recorded_leave',
        'start': '2027-01-04T12:00:00+00:00', 'end': first['end'],
    })
    data['policies'].append(policy(data, {'kind': 'minimum_cover', 'minimum': 2},
                                   {'start_time': '10:00', 'end_time': '14:00'}))
    return data


def _supervised_world():
    data, shifts, people = _staggered_world(days=1, people_count=6, starts=_HOURLY[:4],
                                           with_capability=False, max_hours_week=None)
    category, capability = _uid('trainee-cat'), _uid('sup-cap')
    data['categories'][category] = {'id': category, 'name': 'Synthetic Trainee',
                                    'starts_on': '2020-01-01', 'ends_on': None}
    data['memberships'][0]['category_id'] = category
    _grant_capability(data, capability, people[1:])
    supervision = {'trainee_category_ids': [category], 'capability_id': capability,
                   'trainees_per_supervisor': 1, 'require_pairing': True}
    data['types'][shifts[0]['assignment_type_id']]['definition']['supervision'] = supervision
    for shift in shifts:
        shift['type_snapshot']['definition']['supervision'] = supervision
    data['policies'].append(policy(
        data, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1, 'continuity': 'continuous'},
        {'start_time': '08:00', 'end_time': '12:00'},
    ))
    return data


def _pooled_world(*, people_count=4, other_start=9):
    pool, other, loc = map(_uid, ('sg-srv-a', 'sg-srv-b', 'sg-loc'))
    split, plain, stagger = map(_uid, ('sg-t-a1', 'sg-t-a2', 'sg-t-b'))
    # Only the first peer has a local requirement boundary at 10:00.
    types = [
        {'id': split, 'name': 'Pool Split', 'definition': {'requirements': [
            {'minimum': 0, 'maximum': 2, 'from_minute': 0, 'to_minute': 120},
            {'minimum': 0, 'maximum': 2, 'from_minute': 120, 'to_minute': 480},
        ]}},
        {'id': plain, 'name': 'Pool Plain', 'definition': {'requirements': [{'minimum': 0, 'maximum': 2}]}},
        {'id': stagger, 'name': 'Other', 'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}},
    ]
    duties = [(split, pool, 8), (plain, pool, 8), (stagger, other, other_start)]
    data = _base_snapshot(
        people_specs=[{'id': _uid(f'sg-p-{i}'), 'name': f'Synthetic {i}'} for i in range(people_count)],
        locations=[{'id': loc, 'name': 'Clinic'}],
        services=[{'id': pool, 'name': 'Pool A'}, {'id': other, 'name': 'Other B'}],
        types=types,
        shifts=[
            {'id': _uid(f'sg-s{i}'), 'assignment_type_id': typ, 'location_id': loc, 'service_ids': [service],
             'start': f'2027-01-04T{hour:02d}:00:00+00:00', 'end': f'2027-01-04T{hour + 8:02d}:00:00+00:00'}
            for i, (typ, service, hour) in enumerate(duties, 1)
        ],
    )
    data['policies'].append(policy(data, {'kind': 'minimum_cover', 'minimum': 2, 'aggregation': 'service_group'},
                                   {'service_ids': [pool]}))
    return data


def _solve(data, *, status='candidate_feasible', coverage=0, desired=None, diagnostic=False):
    result = generate(data, 10, workers=1, deterministic=True, diagnostic_proposal=diagnostic)
    assert result['status'] == status, result
    assert result['solver_status'] == 'OPTIMAL', result
    validation = result['validation']
    assert validation['valid'] == (status == 'candidate_feasible'), validation['findings']
    objectives = {row['name']: row for row in result['objectives']}
    assert objectives['coverage']['proven_optimal'], objectives
    assert objectives['coverage']['value'] == coverage
    if desired is not None:
        assert objectives['desired_coverage']['value'] == desired
    return result


def test_staggered_duties_meet_target_and_capability_under_weekly_limit():
    data, shifts, _ = _staggered_world()
    result = _solve(data, desired=0)
    assert result['algorithm_version'] == COMPILER_VERSION
    assert len(result['additions']) == 2 * len(shifts)


def test_kept_partial_absence_preserves_midday_cover():
    data = _partial_absence_world()
    result = _solve(data, status='candidate_with_gaps', desired=0)
    # The fixed assignment still conflicts with leave, but neither minimum has a gap.
    errors = [f for f in finding_observations(result['validation']) if f['severity'] == 'error']
    leave = data['availability'][0]
    assert [(f['code'], f['start'], f['end']) for f in errors] == [('UNAVAILABLE', leave['start'], leave['end'])]


def test_staggered_duties_pair_the_trainee_and_supply_one_morning_lead_each():
    data = _supervised_world()
    # Six people can cover four duties, leaving two eight-hour target places open.
    result = _solve(data, desired=2 * 480)
    additions = result['additions']
    leads = [row['shift_id'] for row in additions if row['participant']['team_lead']]
    assert sorted(leads) == sorted(data['focus_ids'])
    trainee, = [row for row in additions if row['participant']['participation'] == 'trainee']
    assert any(row['shift_id'] == trainee['shift_id']
               and row['participant']['person_id'] == trainee['participant']['supervisor_person_id']
               and row['participant']['participation'] == 'supervisor' for row in additions)


def test_one_person_leaves_four_overlapping_eight_hour_duties_uncovered():
    data, _, _ = _staggered_world(days=1, people_count=1, starts=_HOURLY, target=None, maximum=1,
                                  with_capability=False, max_hours_week=None)
    result = _solve(data, status='candidate_with_gaps', coverage=4 * 480, diagnostic=True)
    assert len(result['additions']) == 1
    gaps = [f for f in finding_observations(result['validation']) if f['code'] == 'COVERAGE_GAP']
    assert len({f['shift_id'] for f in gaps}) == 4


def test_service_group_covers_split_and_plain_peers_alongside_other_service():
    data = _pooled_world()
    result = _solve(data)
    other = data['shifts'][2]
    assert len(result['additions']) == 3
    assert sum(row['shift_id'] == other['id'] for row in result['additions']) == 1


def test_pooled_shortfall_when_other_duty_starts_at_the_requirement_boundary():
    data = _pooled_world(people_count=1, other_start=10)
    # The only person covers one pooled seat. Each selected peer weights the
    # remaining seat once, and the unrelated duty is missing its own seat.
    result = _solve(data, status='candidate_with_gaps', coverage=2 * 480 + 480, diagnostic=True)
    addition, = result['additions']
    assert addition['shift_id'] in {shift['id'] for shift in data['shifts'][:2]}
    # Validation reports the shared gap once, independently of objective weights.
    missing = Counter()
    for finding in finding_observations(result['validation']):
        if finding['severity'] == 'error':
            detail = finding['detail']
            duration = aware(finding['end']) - aware(finding['start'])
            missing[finding['code']] += (detail['required'] - detail['available']) * (duration // timedelta(minutes=1))
    assert missing == {'COVERAGE_GAP': 480, 'SCOPED_COVERAGE_GAP': 480}

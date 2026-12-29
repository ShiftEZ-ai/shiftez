"""Dated workload and exception regressions from the independent engine review."""
import copy

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.cp_sat import generate
from packages.domain.generation import generate as bounded_generate
from packages.domain.rule_lines import scope_of
from packages.domain.time import aware, overlaps
from packages.domain.validation import PERSON_ROWS, _focal_workload_windows, evaluate, workload_windows
from packages.domain.work_limits import WorkLimits
from .engine_runs import COMPLETE, LEFT_OPEN, finished_run


PROGRAMME = '00000000-0000-4000-8000-000000000091'
POLICY = '00000000-0000-4000-8000-000000000092'


def policy(data, rule, selected=None, severity='mandatory', exceptions=False):
    return {'id': POLICY, 'revision': 1, 'name': 'Synthetic dated workload', 'active': True,
        'status': 'active', 'department_id': data['workspace']['department_id'],
        'starts_on': '2020-01-01', 'ends_on': None, 'kind': rule['kind'],
        'definition': PolicyDefinition.model_validate({'rule': rule, 'scope': selected or {},
            'severity': severity, 'exception_allowed': exceptions}).model_dump(mode='json')}


def one_person(data, pid):
    data['people'] = {pid: data['people'][pid]}
    for name in (*PERSON_ROWS, 'exceptions', 'wishes'):
        if name in data:
            data[name] = [row for row in data[name] if row['person_id'] == pid]
    return data


def programme_scope(nested):
    line = {'field': 'programme_ids', 'op': 'any', 'values': [PROGRAMME]}
    group = {'match': 'all', 'conditions': [line]}
    return scope_of({'who': {'match': 'all', 'conditions': [group]} if nested else group})


CASES = [
    ('duties', {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
        [('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', 0),
         ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', 0)], '2026-10-05'),
    ('hours', {'kind': 'max_hours', 'hours': 4, 'window': 'week'},
        [('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', 0),
         ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', 0)], '2026-10-05'),
    ('days', {'kind': 'max_consecutive_days', 'maximum': 1},
        [('2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00', 0),
         ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', 0)], '2026-10-05'),
    ('weekends', {'kind': 'max_consecutive_weekends', 'maximum': 1,
        'weekend_start': 4, 'weekend_days': 2},
        [('2026-10-02T08:00:00+02:00', '2026-10-02T12:00:00+02:00', 0),
         ('2026-10-09T08:00:00+02:00', '2026-10-09T12:00:00+02:00', 0)], '2026-10-09'),
    ('travel', {'kind': 'travel_buffer', 'minutes': 31},
        [('2026-10-04T23:00:00+02:00', '2026-10-04T23:30:00+02:00', 0),
         ('2026-10-05T00:00:00+02:00', '2026-10-05T00:30:00+02:00', 1)], '2026-10-05'),
]


@pytest.mark.parametrize('kind,rule,shifts,boundary', CASES, ids=[case[0] for case in CASES])
@pytest.mark.parametrize('membership', ['join', 'leave'])
@pytest.mark.parametrize('counted', [False, True])
def test_workload_counts_only_duties_inside_dated_scope(h, kind, rule, shifts, boundary, membership, counted):
    typ = h.configure('assignment_types', {'name': 'Synthetic dated workload', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    pid = h.seed['people'][0]
    workspace = h.workspace(start='2026-10-01', end='2026-10-15')
    for start, end, location in shifts:
        workspace = h.shift(workspace, start=start, end=end, typ=typ['id'], location=location,
            people=[pid])['workspace']
    data = one_person(h.snapshot(workspace), pid)
    data['organisation']['week_start'] = 6
    data['programmes'][PROGRAMME] = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    data['programme_memberships'] = [{'person_id': pid, 'programme_id': PROGRAMME,
        'starts_on': boundary if membership == 'join' else '2026-10-01',
        'ends_on': '2026-11-01' if membership == 'join' else boundary}]
    rule = copy.deepcopy(rule)
    if kind == 'travel':
        rule.update(from_location_id=h.seed['locations'][0], to_location_id=h.seed['locations'][1])
    for nested in (False, True):
        candidate = copy.deepcopy(data)
        scope = programme_scope(nested)
        if counted:
            scope.setdefault('conditions', {'match': 'all', 'conditions': []})['conditions'].append({'field': 'service_ids', 'op': 'any',
                'values': candidate['shifts'][0]['service_ids'], 'count': 'each'})
        candidate['policies'] = [policy(candidate, rule, scope)]
        findings = [f for f in evaluate(candidate)['findings'] if f.get('rule_id') == POLICY]
        if kind == 'travel':
            # Either duty names a travel pair, so both a programme join and leave keep the pair in scope.
            assert [f['code'] for f in findings] == ['TRAVEL_BUFFER'], (nested, membership, findings)
        else:
            assert findings == [], (nested, membership, findings)
        for shift in candidate['shifts']:
            shift['participants'] = []
        if kind == 'travel':
            solved = finished_run(generate, candidate, 0, ends=LEFT_OPEN, case=(nested, membership), feasibility_only=True)
            assert solved['status'] == 'requirements_conflict'
        else:
            solved = finished_run(generate, candidate, 2, case=(nested, membership), feasibility_only=True)
            assert not [f for f in solved['validation']['findings'] if f.get('rule_id') == POLICY]


@pytest.mark.parametrize('membership', ['join', 'leave'])
@pytest.mark.parametrize('external_matches', [False, True], ids=['outside', 'inside'])
def test_external_workload_counts_known_dated_membership(h, membership, external_matches):
    pid = h.seed['people'][0]
    day = 5 if membership == 'join' else 4
    workspace = h.shift(h.workspace(), start=f'2026-10-{day:02}T08:00:00+02:00',
        end=f'2026-10-{day:02}T12:00:00+02:00', people=[pid])['workspace']
    data = one_person(h.snapshot(workspace), pid)
    data['organisation']['week_start'] = 6
    data['programmes'][PROGRAMME] = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
    data['programme_memberships'] = [{'person_id': pid, 'programme_id': PROGRAMME,
        'starts_on': '2026-10-05' if membership == 'join' else '2026-10-01',
        'ends_on': '2026-11-01' if membership == 'join' else '2026-10-05'}]
    external_day = day if external_matches else 9 - day
    data['availability'].append({'id': 'synthetic-external-work', 'person_id': pid,
        'kind': 'external_commitment', 'start': f'2026-10-{external_day:02}T04:00:00+02:00',
        'end': f'2026-10-{external_day:02}T08:00:00+02:00'})
    for nested in (False, True):
        candidate = copy.deepcopy(data)
        candidate['policies'] = [policy(candidate, {'kind': 'max_hours', 'hours': 4, 'window': 'week'},
            programme_scope(nested))]
        findings = [f for f in evaluate(candidate)['findings'] if f.get('rule_id') == POLICY]
        assert [f['code'] for f in findings] == (['MAX_HOURS'] if external_matches else []), (nested, findings)
        if external_matches:
            assert findings[0]['detail']['actual'] == 8
            assert findings[0]['detail']['maximum'] == 4
        candidate['shifts'][0]['participants'] = []
        finished_run(generate, candidate, ends=LEFT_OPEN if external_matches else COMPLETE, feasibility_only=True)


@pytest.mark.parametrize('kind,rule,expected', [
    ('max_hours', {'kind': 'max_hours', 'hours': 4, 'window': 'week'}, 'MAX_HOURS'),
    ('max_duties', {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, 'MAX_DUTIES'),
    ('max_consecutive_days', {'kind': 'max_consecutive_days', 'maximum': 1}, 'CONSECUTIVE_DAYS'),
    ('max_consecutive_weekends', {'kind': 'max_consecutive_weekends', 'maximum': 1,
                                  'weekend_start': 4, 'weekend_days': 2}, 'CONSECUTIVE_WEEKENDS'),
])
def test_shared_department_workload_is_anchored_by_policy_department(h, kind, rule, expected):
    first_type = h.configure('assignment_types', {'name': 'Synthetic department A duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    second_type = h.configure('assignment_types', {'name': 'Synthetic department B duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    pid = h.seed['people'][0]
    weekend = kind == 'max_consecutive_weekends'
    workspace = h.workspace(end='2026-10-18' if weekend else '2026-10-11')
    first_day, second_day = ('2026-10-09', '2026-10-16') if weekend else ('2026-10-05', '2026-10-06')
    workspace = h.shift(workspace, typ=first_type['id'], start=f'{first_day}T08:00:00+02:00',
                         end=f'{first_day}T12:00:00+02:00', people=[pid])['workspace']
    workspace = h.shift(workspace, typ=second_type['id'], start=f'{second_day}T08:00:00+02:00',
                         end=f'{second_day}T12:00:00+02:00', people=[pid])['workspace']
    data = one_person(h.snapshot(workspace), pid)
    data['types'][second_type['id']]['department_id'] = 'synthetic-other-department'
    data['organisation']['share_people_between_departments'] = True
    data['focus_ids'] = [data['shifts'][1]['id']]
    data['policies'] = [policy(data, rule)]

    findings = [f for f in evaluate(data)['findings'] if f.get('rule_id') == POLICY]
    assert any(f['code'] == expected for f in findings), findings
    assert all(f.get('rule_id') == POLICY for f in findings)


def test_shared_department_workload_does_not_anchor_filtered_or_advisory_policy(h):
    first_type = h.configure('assignment_types', {'name': 'Synthetic filtered A duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    second_type = h.configure('assignment_types', {'name': 'Synthetic filtered B duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    pid = h.seed['people'][0]
    workspace = h.workspace()
    workspace = h.shift(workspace, typ=first_type['id'], start='2026-10-05T08:00:00+02:00',
                         end='2026-10-05T12:00:00+02:00', people=[pid])['workspace']
    workspace = h.shift(workspace, typ=second_type['id'], start='2026-10-06T08:00:00+02:00',
                         end='2026-10-06T12:00:00+02:00', people=[pid])['workspace']
    data = one_person(h.snapshot(workspace), pid)
    data['types'][second_type['id']]['department_id'] = 'synthetic-other-department'
    data['organisation']['share_people_between_departments'] = True
    data['focus_ids'] = [data['shifts'][1]['id']]
    data['policies'] = [policy(data, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
                               {'assignment_type_id': first_type['id']}, severity='advisory')]

    assert not [f for f in evaluate(data)['findings'] if f.get('rule_id') == POLICY]


def _shared_department_case(h, rule):
    first_type = h.configure('assignment_types', {'name': 'Synthetic shared A duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    second_type = h.configure('assignment_types', {'name': 'Synthetic shared B duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    shared, foreign_only = h.seed['people'][:2]
    workspace = h.workspace(end='2026-10-11')
    workspace = h.shift(workspace, typ=first_type['id'], start='2026-10-05T08:00:00+02:00',
                         end='2026-10-05T12:00:00+02:00', people=[shared])['workspace']
    workspace = h.shift(workspace, typ=second_type['id'], start='2026-10-06T08:00:00+02:00',
                         end='2026-10-06T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    data['types'][second_type['id']]['department_id'] = 'synthetic-other-department'
    data['organisation']['share_people_between_departments'] = True
    data['people'] = {shared: data['people'][shared], foreign_only: data['people'][foreign_only]}
    category = data['memberships'][0]['category_id']
    data['memberships'].extend({'person_id': person, 'department_id': 'synthetic-other-department', 'category_id': category,
                                'starts_on': '2020-01-01', 'ends_on': None} for person in (shared, foreign_only))
    data['policies'] = [policy(data, rule)]
    return data, shared, foreign_only, first_type, second_type


@pytest.mark.parametrize('engine', [generate, bounded_generate], ids=['cp_sat', 'bounded_greedy'])
def test_shared_department_workload_limits_assign_foreign_only_people(engine, h):
    data, shared, foreign_only, _first_type, second_type = _shared_department_case(
        h, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    result = engine(copy.deepcopy(data), 5, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    additions = [row for row in result['additions'] if row['shift_id'] == data['shifts'][1]['id']]
    assert [row['participant']['person_id'] for row in additions] == [foreign_only]
    assert shared not in {row['participant']['person_id'] for row in additions}
    assert data['types'][second_type['id']]['department_id'] == 'synthetic-other-department'


def test_work_limits_scope_cross_department_admission_per_person(h):
    data, shared, foreign_only, _first_type, second_type = _shared_department_case(
        h, {'kind': 'max_hours', 'hours': 4, 'window': 'week'})
    foreign_department = 'synthetic-other-department'
    data['shifts'][1]['participants'] = [{'id': 'synthetic-foreign-only', 'person_id': foreign_only,
        'participation': 'staff', 'start': data['shifts'][1]['start'], 'end': data['shifts'][1]['end'],
        'supervisor_person_id': None, 'overtime': False, 'override_reason': ''}]
    limits = WorkLimits(data, foreign_department, '2026-10-05', '2026-10-11')
    foreign_result = limits.read(data, people=[foreign_only])
    shared_result = limits.read(data, people=[shared])
    assert foreign_result['people'] == 0 and foreign_result['without'] == 0
    assert shared_result['people'] == 1 and shared_result['without'] == 0
    assert data['types'][second_type['id']]['department_id'] == foreign_department


def test_shared_department_workload_healthy_base_has_no_findings(h):
    data, _shared, foreign_only, _first_type, _second_type = _shared_department_case(
        h, {'kind': 'max_duties', 'maximum': 2, 'window': 'week'})
    data['organisation']['share_people_between_departments'] = False
    data['shifts'][1]['participants'] = [{'id': 'synthetic-foreign-only', 'person_id': foreign_only,
        'participation': 'staff', 'start': data['shifts'][1]['start'], 'end': data['shifts'][1]['end'],
        'supervisor_person_id': None, 'overtime': False, 'override_reason': ''}]
    assert not [finding for finding in evaluate(data)['findings'] if finding.get('rule_id') == POLICY]


@pytest.mark.parametrize('exception', ['expired', 'declined', 'revision_stale', 'applicable', 'partially_applicable'])
def test_unrelated_exception_does_not_change_advisory_run_penalty(h, exception):
    typ = h.configure('assignment_types', {'name': 'Synthetic exception penalty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    workspace = h.workspace()
    for day in (4, 5, 6, 7):
        workspace = h.shift(workspace, typ=typ['id'], start=f'2026-10-{day:02}T08:00:00+02:00',
            end=f'2026-10-{day:02}T12:00:00+02:00', people=[])['workspace']
    pid = h.seed['people'][0]
    data = one_person(h.snapshot(workspace), pid)
    data['policies'] = [policy(data, {'kind': 'max_consecutive_days', 'maximum': 1},
        severity='advisory', exceptions=True)]
    before = generate(data, 3, workers=1)
    data['exceptions'].append({'id': 'synthetic-exception', 'status': 'declined' if exception == 'declined' else 'approved',
        'policy_id': POLICY, 'policy_revision': 0 if exception == 'revision_stale' else 1, 'person_id': pid,
        'starts_on': '2026-01-01' if exception == 'expired' else '2026-10-04',
        'ends_on': '2026-01-02' if exception == 'expired' else
            '2026-10-06' if exception == 'partially_applicable' else '2026-10-08'})
    after = generate(data, 3, workers=1)
    assert before['status'] == after['status'] == 'candidate_feasible', (before, after)
    assert len(before['additions']) == len(after['additions']) == 4
    costs = [1 - solved['objective_components']['rules']['value'] for solved in (before, after)]
    for solved in (before, after):
        assert solved['compiled_component_values']['rules'] == solved['objective_components']['rules']['value']
    warnings = [len([f for f in solved['validation']['findings'] if f['code'] == 'CONSECUTIVE_DAYS'])
        for solved in (before, after)]
    assert costs[0] > 0 and warnings[0] == 3
    if exception == 'applicable':
        assert costs[1] == 0 and warnings[1] == 0
        assert len([f for f in after['validation']['findings'] if f['code'] == 'RULE_EXCEPTION']) == 3
    elif exception == 'partially_applicable':
        assert costs[1] == costs[0] == 1 and warnings[1] == 2  # A remaining breach fully violates this rule instance.
        assert len([f for f in after['validation']['findings'] if f['code'] == 'RULE_EXCEPTION']) == 1
    else:
        assert costs[0] == costs[1], (exception, costs)
        assert warnings == [3, 3]


@pytest.mark.parametrize('window, window_days', [('day', None), ('week', None), ('rolling', 1)])
def test_focal_workload_windows_match_half_open_overlaps_across_dst(window, window_days):
    zone = 'America/New_York'
    week_start = 6
    data = {'organisation': {'week_start': week_start}}
    rule = {'window': window, 'window_days': window_days}
    bounds = [
        ('2026-10-31T20:00:00-04:00', '2026-11-01T00:00:00-04:00'),
        ('2026-11-01T00:00:00-04:00', '2026-11-01T04:00:00-05:00'),
        ('2026-11-01T01:40:00-04:00', '2026-11-01T01:20:00-05:00'),
        ('2026-11-02T00:00:00-05:00', '2026-11-02T04:00:00-05:00'),
        ('2026-11-08T00:00:00-05:00', '2026-11-08T04:00:00-05:00'),
    ]
    selected = [(None, None, aware(start), aware(end)) for start, end in bounds]
    # The inner interval comes first, even though it starts later and ends sooner.
    focal = [selected[2], selected[1]]
    windows = {pair for _, _, start, end in selected for pair in workload_windows(start, end, rule, zone, week_start)}
    expected = sorted((start, end) for start, end in windows
                      if any(overlaps(start, end, left, right) for _, _, left, right in focal))
    actual = list(_focal_workload_windows(data, rule, selected, focal, zone))
    assert actual == expected
    if window == 'day':
        assert actual == [(aware('2026-11-01T00:00:00-04:00'), aware('2026-11-02T00:00:00-05:00'))]

from copy import deepcopy
from datetime import datetime
import uuid

from ortools.sat.python import cp_model
import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules, conditions_match, scope_tree
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.fairness import contribution
from packages.domain.generation import generate as greedy_generate
from packages.domain.recurrence import fixed_schedule_people
from packages.domain.reports import workload
from packages.domain.rule_lines import source_lines
from packages.domain.rule_map import rule_map
from packages.domain.session_units import (
    participant_session_units,
    participant_session_units_exact,
)
from packages.domain.validation import evaluate
from tests.rota_strategies import snapshot, uid


def _shift():
    return {
        'id': 'synthetic-proportional', 'start': '2026-10-05T08:00:00+00:00',
        'end': '2026-10-05T12:00:00+00:00',
        'type_snapshot': {'name': 'Synthetic virtual clinic',
                          'definition': {'session_units': 2, 'session_unit_basis': 'proportional'}},
        'participants': [], 'service_ids': [], 'location_id': None,
    }


def _participant(segments):
    return {'id': '00000000-0000-4000-8000-000000000001', 'person_id': '00000000-0000-4000-8000-000000000002',
            'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00',
            'segments': segments, 'participation': 'staff', 'overtime': False}


def test_proportional_session_units_are_one_canonical_value_for_full_and_partial_presence():
    shift = _shift()
    full = _participant([])
    partial = _participant([{'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T09:00:00+00:00'},
                            {'start': '2026-10-05T11:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}])
    assert participant_session_units(shift, full) == 2
    assert participant_session_units(shift, partial) == 1
    assert contribution('session_units', shift, partial) == 1

    snapshot = {
        'metric_version': 'scheduled-v2', 'timezone': 'UTC', 'week_start': 0,
        'input_revision': 1, 'availability_revision': 1,
        'workspace': {'starts_on': '2026-10-05', 'ends_on': '2026-10-12', 'status': 'draft'},
        'people': {'00000000-0000-4000-8000-000000000002': {'display_name': 'Synthetic Person'}},
        'shifts': [{**shift, 'participants': [full, partial]}],
    }
    rows = {r['person_id']: r['session_units'] for r in workload(snapshot)['rows']}
    assert rows == {'00000000-0000-4000-8000-000000000002': 3}


def test_proportional_session_units_keep_exact_microsecond_precision():
    shift = _shift()
    shift['end'] = '2026-10-05T11:00:00+00:00'
    participant = _participant([])
    participant['end'] = '2026-10-05T09:00:00+00:00'
    exact = participant_session_units_exact(shift, participant)
    assert exact.numerator == 2 and exact.denominator == 3
    assert participant_session_units(shift, participant) == 2 / 3


def test_exclude_fixed_schedule_only_survives_on_active_block_quota_source_lines():
    policy = {'id': 'synthetic-source', 'starts_on': '2026-10-01',
              'ends_on': '2026-11-01',
              'definition': {'rule': {
        'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
        'settings': {'block_quota': {'exclude_fixed_schedule': True}},
        'lines': [{'id': 'hours-line', 'numbers': {'max': {'value': 8}},
                   'settings': {'max_hours': {'window': 'week'}}},
                  {'id': 'quota-line', 'numbers': {'max': {'value': 16}},
                   'settings': {'block_quota': {
                       'metric': 'scheduled_hours',
                       'window_alignment': 'calendar_week'}}}]}}}
    sources = source_lines(policy)
    assert sources['synthetic-source:hours-line']['exclude_fixed_schedule'] is False
    assert sources['synthetic-source:quota-line']['exclude_fixed_schedule'] is True


def test_rule_map_places_fixed_people_on_broader_line_only():
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-15', 'people': 2,
                     'duties': [(0, 'day')], 'cover': {'day': [0, None]},
                     'rules': [], 'leave': [], 'placed': [[0, 0], [0, 1]]})
    fixed, other = data['people']
    data['shifts'][0]['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [fixed]}}
    who = {'conditions': [{'field': 'person_ids', 'values': [fixed, other]}]}
    block = {'exclude_fixed_schedule': True, 'metric': 'scheduled_hours',
             'window_alignment': 'calendar_week', 'starts_on': '2027-06-15',
             'ends_on': '2027-06-22'}
    def line(name, scope=None, settings=None):
        return {'id': uid(name),
                'numbers': {'max': {'value': 16, 'level': 'mandatory'}},
                **({'who': scope} if scope else {}),
                **({'settings': settings} if settings else {})}
    data['policies'] = [{
        'id': uid('weekly-workload'), 'name': 'Synthetic weekly workload',
        'kind': 'catalogue', 'department_id': data['workspace']['department_id'],
        'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({'rule': {
            'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
                'settings': {},
                'lines': [line('broad', settings={'block_quota': {
                              'metric': 'scheduled_hours',
                              'window_alignment': 'calendar_week',
                              'starts_on': '2027-06-15', 'ends_on': '2027-06-22'}}),
                          line('narrow', who, {'block_quota': block})]
        }}).model_dump(mode='json')
    }]
    mapped = rule_map(data)
    rule = next(item for item in mapped['rules']
                if item['id'] == uid('weekly-workload'))
    line_people = rule['line_people']
    assert {span[2] for span in line_people[fixed]} == {0}
    assert {span[2] for span in line_people[other]} == {1}
    marker = next(item for item in mapped['markers'] if item['kind'] == 'narrower_line')
    assert marker['people'] == [other]


def test_rule_map_excludes_fixed_people_from_standalone_block_quota():
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-15', 'people': 2,
                     'duties': [(0, 'day')], 'cover': {'day': [0, None]},
                     'rules': [], 'leave': [], 'placed': [[0, 0], [0, 1]]})
    fixed, other = data['people']
    data['shifts'][0]['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [fixed]}}
    data['policies'] = [{
        'id': uid('standalone-block-quota'), 'name': 'Synthetic standalone quota',
        'kind': 'block_quota', 'department_id': data['workspace']['department_id'],
        'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2027-06-15', 'ends_on': '2027-06-22',
        'definition': PolicyDefinition.model_validate({
            'scope': {'person_ids': [fixed, other]},
            'rule': {'kind': 'block_quota', 'starts_on': '2027-06-15',
                     'ends_on': '2027-06-22',
                     'metric': 'scheduled_hours', 'comparison': 'maximum', 'amount': 16,
                     'window_alignment': 'calendar_week',
                     'exclude_fixed_schedule': True}
        }).model_dump(mode='json')
    }]
    mapped = rule_map(data)
    assert set(mapped['rules'][0]['people']) == {other}


def test_fixed_session_units_ignore_presence_segments():
    shift = _shift()
    shift['type_snapshot']['definition'] = {'session_units': 2, 'session_unit_basis': 'fixed'}
    partial = _participant([{'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T09:00:00+00:00'},
                            {'start': '2026-10-05T11:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00'}])
    assert participant_session_units(shift, partial) == 2


def test_excluded_narrow_weekly_line_keeps_broader_limit_for_fixed_staff():
    person_id = '00000000-0000-4000-8000-000000000001'
    def line(who=None, excluded=False):
        settings = {'starts_on': '2026-10-04', 'ends_on': '2026-11-01',
                    'window_alignment': 'calendar_week', 'metric': 'scheduled_hours'}
        if excluded:
            settings['exclude_fixed_schedule'] = True
        return {'id': str(uuid.uuid4()), 'numbers': {'max': {'value': 8, 'level': 'mandatory'}},
                **({'who': who} if who else {}), 'settings': {'block_quota': settings}}
    narrow_who = {'conditions': [{'field': 'person_ids', 'values': [person_id]}]}
    policy = {'id': str(uuid.uuid4()), 'name': 'Synthetic weekly limit', 'kind': 'catalogue',
              'status': 'active', 'active': True, 'department_id': 'synthetic-department',
              'revision': 1, 'starts_on': '2026-01-01',
              'definition': {'rule': {'kind': 'catalogue', 'catalogue_version': 2,
                                      'id': 'workload_limit', 'settings': {},
                                      'lines': [line(), line(narrow_who, True)]}}}
    policies = active_rules([policy])
    shift = {'id': 'synthetic-fixed-shift', 'start': '2026-10-05T08:00:00+00:00',
             'end': '2026-10-05T12:00:00+00:00',
             'series_snapshot': {'definition': {'usual_assignees_fixed': True,
                                                'default_person_ids': [person_id]}}}
    data = {'organisation': {'timezone': 'UTC'}, 'people': {person_id: {}},
            'policies': policies, 'shifts': [shift]}
    assert fixed_schedule_people(data) == {person_id}
    assert conditions_match(data, scope_tree(policies[0]['definition']['scope']), person_id, shift,
                            datetime.fromisoformat('2026-10-05T00:00:00+00:00'),
                            datetime.fromisoformat('2026-10-06T00:00:00+00:00'))


def test_cp_sat_add_quotas_accepts_one_third_proportional_session_units():
    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 1,
        'duties': [(0, 'day')], 'cover': {'day': [0, 1]},
        'rules': [], 'leave': [], 'placed': [[0, 0]],
    })
    data['quota_context'] = {
        'complete': True,
        'start': '2027-06-14T00:00:00+00:00',
        'end': '2027-06-21T00:00:00+00:00',
    }
    person = next(iter(data['people']))
    shift = data['shifts'][0]
    shift['start'] = '2027-06-14T08:00:00+00:00'
    shift['end'] = '2027-06-14T11:00:00+00:00'
    shift['type_snapshot']['definition'].update(
        session_units=2, session_unit_basis='proportional',
    )
    participant = shift['participants'][0]
    participant['start'] = shift['start']
    participant['end'] = shift['end']
    participant['segments'] = [
        {'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T08:30:00+00:00'},
        {'start': '2027-06-14T10:30:00+00:00', 'end': '2027-06-14T11:00:00+00:00'},
    ]
    assert participant_session_units_exact(shift, participant).as_integer_ratio() == (2, 3)

    def _solve_max_units(amount):
        case = deepcopy(data)
        case['policies'] = [{
            'id': uid(f'quota-units-{amount}'), 'name': 'Synthetic units cap',
            'kind': 'block_quota', 'department_id': case['workspace']['department_id'],
            'status': 'active', 'active': True, 'revision': 1,
            'starts_on': '2027-06-14', 'ends_on': '2027-06-21',
            'definition': PolicyDefinition.model_validate({
                'severity': 'mandatory',
                'scope': {'person_ids': [person]},
                'rule': {
                    'kind': 'block_quota', 'starts_on': '2027-06-14',
                    'ends_on': '2027-06-21', 'metric': 'session_units',
                    'comparison': 'maximum', 'amount': amount,
                },
            }).model_dump(mode='json'),
        }]
        model = cp_model.CpModel()
        var = model.new_bool_var('proportional_duty')
        row_shift = case['shifts'][0]
        by_person = {person: [(row_shift, row_shift['participants'][0], None, None, var)]}
        issues = add_quotas(model, case, by_person, lambda *_: None)
        assert issues == []
        model.maximize(var)
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        solver.parameters.max_time_in_seconds = 5
        assert solver.solve(model) == cp_model.OPTIMAL
        return solver.value(var)

    # Exact 2/3 session units fits under 2 and is blocked by 0.5 without precision error.
    assert _solve_max_units(2) == 1
    assert _solve_max_units(0.5) == 0


def _weekly_precedence_policy(case, department_id, fixed, other):
    who = {'conditions': [{'field': 'person_ids', 'values': [fixed, other]}]}
    block_hours = {
        'metric': 'scheduled_hours', 'window_alignment': 'calendar_week',
        'starts_on': '2027-06-14', 'ends_on': '2027-06-21',
    }
    block_duties = {
        'metric': 'duties', 'window_alignment': 'calendar_week',
        'starts_on': '2027-06-14', 'ends_on': '2027-06-21',
    }

    def line(name, value, scope=None, settings=None):
        return {
            'id': uid(f'{case}-{name}'),
            'numbers': {'max': {'value': value, 'level': 'mandatory'}},
            **({'who': scope} if scope else {}),
            **({'settings': settings} if settings else {}),
        }

    if case == 'hours_per_week':
        rule = {
            'kind': 'catalogue', 'id': 'hours_per_week', 'catalogue_version': 1,
            'settings': {},
            'lines': [
                line('broad', 8, settings={'block_quota': block_hours}),
                line('narrow', 16, who, {'block_quota': {
                    **block_hours, 'exclude_fixed_schedule': True,
                }}),
            ],
        }
    elif case == 'workload_limit_block_quota':
        rule = {
            'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
            'settings': {},
            'lines': [
                line('broad', 8, settings={'block_quota': block_hours}),
                line('narrow', 16, who, {'block_quota': {
                    **block_hours, 'exclude_fixed_schedule': True,
                }}),
            ],
        }
    elif case == 'workload_limit_max_hours_block_quota':
        rule = {
            'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
            'settings': {},
            'lines': [
                line('broad', 8, settings={'max_hours': {'window': 'week'}}),
                line('narrow', 16, who, {'block_quota': {
                    **block_hours, 'exclude_fixed_schedule': True,
                }}),
            ],
        }
    elif case == 'workload_limit_max_duties_block_quota':
        rule = {
            'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2,
            'settings': {},
            'lines': [
                line('broad', 1, settings={'max_duties': {'window': 'week'}}),
                line('narrow', 2, who, {'block_quota': {
                    **block_duties, 'exclude_fixed_schedule': True,
                }}),
            ],
        }
    else:
        raise ValueError(f'Unknown case: {case}')

    return {
        'id': uid(f'weekly-precedence-{case}'),
        'name': f'Synthetic {case}',
        'kind': 'catalogue',
        'department_id': department_id,
        'status': 'active', 'active': True, 'revision': 1,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({'rule': rule}).model_dump(mode='json'),
    }


@pytest.mark.parametrize('case', [
    'hours_per_week',
    'workload_limit_block_quota',
    'workload_limit_max_hours_block_quota',
    'workload_limit_max_duties_block_quota',
])
def test_excluded_narrow_weekly_limit_preserves_broader_limit_end_to_end(case):
    # Both people work shift 0 (8h/1 duty). Shift 1 (8h/1 duty) is checked with both
    # placed (evaluate + rule_map) and left open with cover=1 (CP-SAT + bounded-greedy).
    placed_data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2,
        'duties': [(0, 'day'), (1, 'day')], 'cover': {'day': [1, 2]},
        'rules': [], 'leave': [], 'placed': [[0, 0], [0, 1], [1, 0], [1, 1]],
    })
    placed_data['quota_context'] = {
        'complete': True,
        'start': '2027-06-14T00:00:00+00:00',
        'end': '2027-06-21T00:00:00+00:00',
    }
    fixed, other = list(placed_data['people'])
    placed_data['shifts'][0]['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [fixed]},
    }
    policy = _weekly_precedence_policy(
        case, placed_data['workspace']['department_id'], fixed, other,
    )
    placed_data['policies'] = [policy]

    # 1. Validator: fixed staff violates the preserved broader limit; non-fixed staff is met.
    eval_result = evaluate(deepcopy(placed_data))
    policy_errors = [
        f for f in eval_result['findings']
        if f.get('rule_id') == policy['id'] and f.get('severity') == 'error'
    ]
    assert {f.get('person_id') for f in policy_errors} == {fixed}

    # 2. Rule map: fixed staff sees only line 0 (broad); non-fixed staff sees line 1 (narrow).
    mapped = rule_map(deepcopy(placed_data))
    rule_entry = next(item for item in mapped['rules'] if item['id'] == policy['id'])
    assert {span[2] for span in rule_entry['line_people'][fixed]} == {0}
    assert {span[2] for span in rule_entry['line_people'][other]} == {1}
    narrower = [
        item for item in mapped['markers']
        if item['kind'] == 'narrower_line' and item['rule_id'] == policy['id']
    ]
    assert len(narrower) == 1
    assert narrower[0]['people'] == [other]

    # 3. CP-SAT and bounded-greedy: only non-fixed staff can take open shift 1.
    open_data = deepcopy(placed_data)
    open_data['shifts'][1]['participants'] = []
    open_data['shifts'][1]['type_snapshot']['definition']['requirements'][0]['maximum'] = 1
    for engine_name, engine in (('cp_sat', cp_sat_generate), ('bounded_greedy', greedy_generate)):
        result = engine(deepcopy(open_data), 5, deterministic=True)
        assert result['status'] == 'candidate_feasible', f'{case}/{engine_name}: {result}'
        added = [
            row['participant']['person_id']
            for row in result['additions']
            if row['shift_id'] == open_data['shifts'][1]['id']
        ]
        assert added == [other], f'{case}/{engine_name}: expected [{other}], got {added}'

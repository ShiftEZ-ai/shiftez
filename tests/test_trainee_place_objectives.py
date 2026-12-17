"""Isolated checks of the ranked trainee place stages the solver optimises in order."""
import pytest
from ortools.sat.python import cp_model

from packages.domain.fill_priority import first_trainee_place_objectives, trainee_place_rows

DEPT = 'dept-1'
MONDAY = '2026-10-05'
NEXT_MONDAY = '2026-10-12'


def duty(sid, type_id, day):
    return {'id': sid, 'start': f'{day}T08:00:00+03:00', 'end': f'{day}T12:00:00+03:00',
            'assignment_type_id': type_id, 'service_id': 'svc-1', 'location_id': 'loc-1', 'participants': []}


def snapshot(people, type_ids):
    return {
        'organisation': {'timezone': 'Asia/Riyadh', 'week_start': 0},
        'types': {tid: {'id': tid, 'department_id': DEPT, 'definition': {}} for tid in type_ids},
        'people': {pid: {'id': pid, 'categories': [], 'programmes': [], 'tags': [], 'capabilities': []}
                   for pid in people},
        'services': {'svc-1': {'id': 'svc-1', 'location_id': 'loc-1'}},
        'locations': {'loc-1': {'id': 'loc-1', 'parent_id': None}},
        'policies': [],
    }


def place_line(rule_id, rank, ordinal, *, type_id=None, people=(), count='places', severity='mandatory'):
    scope = {'person_ids': list(people)} if people else {}
    if type_id:
        scope['assignment_type_id'] = type_id
    definition = {'severity': severity, 'scope': scope,
                  'rule': {'kind': 'allocation_preference', 'priority': 0, 'session_priority': rank,
                           'trainee_place': ordinal, 'count': count}}
    if severity == 'advisory':
        definition['strength'] = 'medium'
    return {'id': rule_id, 'department_id': DEPT, 'status': 'active',
            'template_line': {'id': f'{rule_id}:line'}, 'definition': definition}


def lexicographic(model, tiers):
    """Optimise each stage in the given order and hold it before the next, as the solver's stages do."""
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    for _, terms, _ in tiers:
        objective = sum(terms)
        model.minimize(objective)
        assert solver.solve(model) == cp_model.OPTIMAL
        model.add(objective <= round(solver.objective_value))
    model.clear_objective()
    assert solver.solve(model) == cp_model.OPTIMAL
    return solver


def test_stages_run_by_rank_first_then_by_place_within_a_rank():
    model = cp_model.CpModel()
    row = lambda rank, ordinal, sid: ((rank, ordinal), sid, 'sup', place_line(f'r{rank}-{ordinal}', rank, ordinal),
                                      model.new_bool_var(f'{rank}-{ordinal}'))
    rows = [row(10, 1, 'a'), row(20, 2, 'b'), row(20, 1, 'c'), row(5, 3, 'd')]
    names = [name for name, _, _ in first_trainee_place_objectives(rows, 'weighted', model, {'a', 'b', 'c', 'd'})]
    # A higher rank's later place still precedes a lower rank's first place.
    assert names == ['fill:trainee_places:20', 'fill:trainee_places:20:2',
                     'fill:trainee_places:10', 'fill:trainee_places:5:3']


def test_only_tiered_places_that_the_run_can_change_get_a_stage():
    model = cp_model.CpModel()
    credit = model.new_bool_var('credit')
    advisory = place_line('advisory', 10, 1, severity='advisory')
    fixed_places = place_line('fixed', 20, 1)
    fixed_reach = place_line('reach', 30, 1, count='distinct_trainees')
    rows = [((10, 1), 'open', 'sup', advisory, credit),
            ((20, 1), 'fixed', 'sup', fixed_places, credit),
            ((30, 1), 'fixed', 'sup', fixed_reach, credit)]
    # Advisory places are weighted unless the department asks for tiered order.
    assert [n for n, _, _ in first_trainee_place_objectives(rows, 'weighted', model, {'open'})] == [
        'fill:trainee_places:30']
    assert [n for n, _, _ in first_trainee_place_objectives(rows, 'tiered', model, {'open'})] == [
        'fill:trainee_places:30', 'fill:trainee_places:10']


def test_matching_lines_on_one_supervisor_place_count_it_once():
    model = cp_model.CpModel()
    one, two = model.new_constant(1), model.new_constant(1)
    rows = [((10, 1), 's', 'sup', place_line('x', 10, 1), one),
            ((10, 1), 's', 'sup', place_line('y', 10, 1), two)]
    [(_, terms, _)] = first_trainee_place_objectives(rows, 'tiered', model, {'s'})
    solver = cp_model.CpSolver()
    objective = sum(terms)
    model.minimize(objective)
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.objective_value == -1


@pytest.mark.parametrize('higher_week', [MONDAY, NEXT_MONDAY])
def test_a_higher_rank_wins_in_either_week_over_a_lower_first_place(higher_week):
    lower_week = NEXT_MONDAY if higher_week == MONDAY else MONDAY
    data = snapshot(['sup-a', 'sup-b', 'trainee', 'already'], ['high', 'low'])
    shifts = {'high': duty('high', 'high', higher_week), 'low': duty('low', 'low', lower_week)}
    model = cp_model.CpModel()
    to_high, to_low = model.new_bool_var('to_high'), model.new_bool_var('to_low')
    model.add(to_high + to_low <= 1)  # One trainee, one free session.
    pairings = {('high', 'already', 'sup-a'): 1, ('high', 'trainee', 'sup-a'): to_high,
                ('low', 'trainee', 'sup-b'): to_low}
    rules = [place_line('high-second', 20, 2, type_id='high'), place_line('low-first', 10, 1, type_id='low')]
    rows = trainee_place_rows(data, shifts, pairings, rules, model)
    tiers = first_trainee_place_objectives(rows, 'weighted', model, set(shifts))
    assert [name for name, _, _ in tiers] == ['fill:trainee_places:20:2', 'fill:trainee_places:10']
    solver = lexicographic(model, tiers)
    assert (solver.value(to_high), solver.value(to_low)) == (1, 0)


def test_within_one_rank_a_first_place_precedes_a_second_place():
    data = snapshot(['sup-a', 'sup-b', 'trainee', 'already'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    with_a, with_b = model.new_bool_var('with_a'), model.new_bool_var('with_b')
    model.add(with_a + with_b == 1)
    # Supervisor B already has a trainee, so pairing with B would only fill B's second place.
    pairings = {('s', 'already', 'sup-b'): 1, ('s', 'trainee', 'sup-a'): with_a, ('s', 'trainee', 'sup-b'): with_b}
    rules = [place_line('second', 10, 2), place_line('first', 10, 1)]
    rows = trainee_place_rows(data, shifts, pairings, rules, model)
    tiers = first_trainee_place_objectives(rows, 'weighted', model, set(shifts))
    assert [name for name, _, _ in tiers] == ['fill:trainee_places:10', 'fill:trainee_places:10:2']
    solver = lexicographic(model, tiers)
    assert (solver.value(with_a), solver.value(with_b)) == (1, 0)


@pytest.mark.parametrize('second_day, expected', [(MONDAY, 1), (NEXT_MONDAY, 2)])
def test_distinct_trainees_are_counted_once_per_calendar_week(second_day, expected):
    data = snapshot(['sup', 'trainee'], ['clinic'])
    shifts = {'one': duty('one', 'clinic', MONDAY), 'two': duty('two', 'clinic', second_day)}
    shifts['two']['start'] = shifts['two']['start'].replace('08:00', '13:00')
    shifts['two']['end'] = shifts['two']['end'].replace('12:00', '17:00')
    model = cp_model.CpModel()
    first, second = model.new_bool_var('first'), model.new_bool_var('second')
    pairings = {('one', 'trainee', 'sup'): first, ('two', 'trainee', 'sup'): second}
    rows = trainee_place_rows(data, shifts, pairings, [place_line('reach', 10, 1, count='distinct_trainees')], model)
    [(_, terms, _)] = first_trainee_place_objectives(rows, 'weighted', model, set(shifts))
    model.add(first == 1)
    model.add(second == 1)
    model.minimize(sum(terms))
    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    assert -solver.objective_value == expected
    plain = trainee_place_rows(data, shifts, {key: 1 for key in pairings},
                               [place_line('reach', 10, 1, count='distinct_trainees')])
    assert sum(credit for *_, credit in plain) == expected


@pytest.mark.parametrize('engine', ['basic', 'solver'])
def test_required_cover_and_supervision_stay_hard_with_ranked_places_on(h, engine):
    from packages.domain.cp_sat import generate as cp_generate
    from packages.domain.generation import generate as greedy_generate
    from tests.test_engine_workload_review import policy as synthetic_policy

    supervisor, first, second = h.seed['people'][:3]
    rank = h.configure('categories', {'name': 'Synthetic trainee rank', 'starts_on': '2020-01-01'})['record']['id']
    for trainee in (first, second):
        h.command('coordinator', 'membership.create', {'person_id': trainee, 'category_id': rank, 'starts_on': '2020-01-01'})
    supervision = {'trainee_category_ids': [rank], 'capability_id': h.seed['capability'],
                   'trainees_per_supervisor': 1, 'require_pairing': True}
    clinic = h.configure('assignment_types', {'name': 'Supervised clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}], 'supervision': supervision}})['record']['id']
    cover = h.configure('assignment_types', {'name': 'Required solo cover', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    start, end = '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00'
    workspace = h.shift(h.workspace(), start=start, end=end, people=[], typ=cover)['workspace']
    workspace = h.shift(workspace, start=start, end=end, people=[supervisor], typ=clinic, location=1)['workspace']
    data = h.snapshot(workspace)
    who = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [first, second]}]}
    where = {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [clinic]}]}
    # Both places outrank everything else, yet neither may leave cover short or exceed one trainee per supervisor.
    data['policies'].append(synthetic_policy(data, {
        'kind': 'catalogue', 'id': 'allocation_order', 'catalogue_version': 2,
        'lines': [{'id': f'00000000-0000-4000-8000-00000000999{ordinal}', 'starts_on': '2020-01-01',
                   'who': who, 'where': where, 'numbers': {'session_priority': {'value': 50, 'level': 'medium'}},
                   'settings': {'allocation_preference': {'trainee_place': ordinal, 'supervisor_ids': [supervisor]}}}
                  for ordinal in (1, 2)],
    }))
    data['people'] = {pid: data['people'][pid] for pid in (supervisor, first, second)}
    data['generation_options'] = {'allocation_order': 'tiered', 'shortlist_width': 0}
    result = cp_generate(data, 5, deterministic=True) if engine == 'solver' else greedy_generate(data, 5)
    assert result['status'] == 'candidate_feasible', result
    by_type = {s['assignment_type_id']: s['id'] for s in data['shifts']}
    placed = {}
    for row in result['additions']:
        placed.setdefault(row['shift_id'], []).append(row['participant'])
    assert [p['person_id'] for p in placed.get(by_type[cover], [])] in ([first], [second]), result
    [paired] = placed.get(by_type[clinic], [])
    assert paired['person_id'] in {first, second} and paired['participation'] == 'trainee', result
    assert paired.get('supervisor_person_id') == supervisor, result

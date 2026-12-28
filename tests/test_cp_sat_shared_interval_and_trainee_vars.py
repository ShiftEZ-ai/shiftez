"""Deterministic parity and model-size proofs for CP-SAT interval sharing."""
from math import gcd

from ortools.sat.python import cp_model

from packages.domain.cp_sat_goals import add_score_goals
from packages.domain.cp_sat_score import SCORE_SCALE, ScoreModel, coverage_component
from packages.domain.score_normalization import coverage_satisfaction
from tests.test_supervision_balance import DEPT, RANK, supervision_world, uid
from tests.test_weighted_goals import STRENGTHS


def _unshared_coverage_component(model, rows, factor=0.25):
    """Reference arithmetic before interval-node sharing."""
    q = ScoreModel(model)
    unit = gcd(*(duration for _, _, _, duration in rows)) or 1
    required, gaps, desired, wanted = 0, [], [], []
    for cover, minimum, targets, duration in rows:
        duration //= unit
        required += minimum * duration
        if minimum:
            gaps.append(duration * q.maximum([0, minimum - cover], minimum))
        for target in targets:
            missing = q.maximum([0, target - cover], target)
            active = q.minimum([q.positive(missing), q.positive(cover - minimum + 1)], 1)
            desired.append(duration * q.minimum([missing, target * active], target))
            wanted.append(duration * target * active)
    unfilled = q.ratio(sum(gaps), required) if required else 0
    short = q.ratio(sum(desired), required or sum(wanted)) if desired else 0
    value = coverage_satisfaction(unfilled, short, factor=factor, unit=SCORE_SCALE,
                                  multiply=q.product, divide=q.divide)
    return SCORE_SCALE - value, 1 if required else q.positive(sum(desired))


def _coverage_model(shared):
    model = cp_model.CpModel()
    first = model.new_bool_var('first')
    second = model.new_bool_var('second')
    cover = first + second
    rows = [(cover, 1, (2,), 60), (cover, 1, (2,), 90)]
    component = coverage_component(model, rows) if shared else _unshared_coverage_component(model, rows)
    return model, (first, second), component


def test_identical_interval_score_nodes_share_without_changing_all_roster_values():
    shared, _, _ = _coverage_model(True)
    reference, _, _ = _coverage_model(False)
    assert len(shared.proto.variables) < len(reference.proto.variables)
    assert len(shared.proto.constraints) < len(reference.proto.constraints)

    for first in (0, 1):
        for second in (0, 1):
            left = _coverage_model(True)
            right = _coverage_model(False)
            for model, choices, component in (left, right):
                model.add(choices[0] == first)
                model.add(choices[1] == second)
                solver = cp_model.CpSolver()
                solver.parameters.num_workers = 1
                assert solver.solve(model) == cp_model.OPTIMAL
                if not isinstance(component[0], int):
                    # Both models expose the same score expression and active flag.
                    value = solver.value(component[0])
                    if model is left[0]:
                        shared_value = value
                    else:
                        reference_value = value
                else:
                    shared_value = reference_value = 0
                if model is left[0]:
                    shared_present = solver.value(component[1]) if not isinstance(component[1], int) else component[1]
                else:
                    reference_present = solver.value(component[1]) if not isinstance(component[1], int) else component[1]
            assert (shared_value, shared_present) == (reference_value, reference_present)


def test_non_identical_interval_expressions_are_not_shared():
    model = cp_model.CpModel()
    first = model.new_bool_var('first')
    second = model.new_bool_var('second')
    coverage_component(model, [(first, 1, (2,), 60), (second, 1, (2,), 90)])
    # Each distinct cover expression needs its own shortfall arithmetic.
    assert sum(variable.name == 'score_max' for variable in model.proto.variables) >= 4


def test_shared_trainee_presence_has_one_boolean_for_identical_candidate_sets():
    data = supervision_world()
    trainee_two = uid(17)
    for shift in data['shifts']:
        trainee = shift['participants'][-1].copy()
        trainee['person_id'] = trainee_two
        trainee['participation'] = 'trainee'
        trainee.pop('supervisor_person_id', None)
        shift['participants'].append(trainee)
    data['people'][trainee_two] = {'display_name': trainee_two, 'tags': []}
    data['memberships'].append({'person_id': trainee_two, 'department_id': DEPT,
                                'category_id': RANK, 'starts_on': '2020-01-01'})
    data['policies'][0]['definition']['rule']['share_by'] = 'supervisable_sessions'

    model = cp_model.CpModel()
    participants = {(shift['id'], person['person_id']): person
                    for shift in data['shifts'] for person in shift['participants']}
    choices = {key: model.new_bool_var('choice') for key in participants}
    add_score_goals(model, data, choices, participants, {}, {}, set(data['focus_ids']), STRENGTHS)

    trainee_ids = [data['shifts'][0]['participants'][-2]['person_id'],
                   data['shifts'][0]['participants'][-1]['person_id']]
    trainee_indexes = {choices[data['shifts'][0]['id'], trainee_id].index for trainee_id in trainee_ids}
    matching = []
    for constraint in model.proto.constraints:
        if not constraint.has_linear():
            continue
        refs = {abs(ref) for ref in constraint.linear.vars}
        if trainee_indexes <= refs and len(refs) == len(trainee_indexes) + 1:
            matching.append(refs - trainee_indexes)
    assert len(matching) == 1

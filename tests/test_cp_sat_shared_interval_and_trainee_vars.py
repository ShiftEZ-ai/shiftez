"""Deterministic parity and model-size proofs for CP-SAT interval sharing."""
from itertools import pairwise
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


def test_duty_sums_reuse_only_unchanged_populations(monkeypatch):
    from packages.contracts.schemas import GenerationOptions
    from packages.domain import cp_sat
    from packages.domain.solver_control import SolverControl
    from tests.golden_checks import place
    from tests.test_hotfix_placement_seniority import _base_snapshot

    people = [uid(i) for i in range(11, 16)]
    first, second, kept = people[:3]
    edges = [0, 40, 65, 135, 180, 240, 320, 400, 480]
    requirements = [{'minimum': 1, 'target': 2, 'maximum': 4, 'from_minute': a, 'to_minute': b}
                    for a, b in pairwise(edges)]
    data = _base_snapshot(
        people_specs=[{'id': pid, 'name': pid} for pid in people],
        locations=[{'id': uid(21), 'name': 'Room'}], services=[{'id': uid(22), 'name': 'Service'}],
        types=[{'id': uid(23), 'name': 'Night', 'definition': {'requirements': requirements}}],
        shifts=[{'id': uid(day), 'location_id': uid(21), 'service_ids': [uid(22)], 'assignment_type_id': uid(23),
                 'start': f'2027-01-{day:02}T20:00:00+00:00', 'end': f'2027-01-{day + 1:02}T04:00:00+00:00'}
                for day in (4, 5)])
    data['generation_options']['mode'] = 'rebalance'
    for day, shift in enumerate(data['shifts'], 4):
        midnight = f'2027-01-{day + 1:02}T00:00:00+00:00'
        # Two movable bookings trade breaks at midnight. One fixed booking stops counting earlier.
        place(data, shift['id'], [
            {'person_id': first, 'segments': [{'start': shift['start'], 'end': midnight},
                {'start': f'2027-01-{day + 1:02}T02:40:00+00:00', 'end': shift['end']}]},
            {'person_id': second, 'segments': [{'start': shift['start'], 'end': f'2027-01-{day:02}T20:40:00+00:00'},
                {'start': midnight, 'end': shift['end']}]},
            {'person_id': kept, 'fixed': True}])
        data['availability'].append({'id': uid(30 + day), 'person_id': kept, 'kind': 'recorded_leave',
            'start': f'2027-01-{day:02}T22:15:00+00:00', 'end': f'2027-01-{day + 1:02}T02:40:00+00:00'})

    make_sum, flatten = cp_model.LinearExpr.sum, cp_model.FlatIntExpr
    sums, flattened = [], []

    def counted_sum(terms):
        if isinstance(terms, list) and all(isinstance(x, cp_model.IntVar) for x in terms):
            sums.append(tuple(x.index for x in terms))
        return make_sum(terms)

    def counted_flatten(expr):
        flattened.append(expr)
        return flatten(expr)

    monkeypatch.setattr(cp_model.LinearExpr, 'sum', staticmethod(counted_sum))
    monkeypatch.setattr(cp_model, 'FlatIntExpr', counted_flatten)
    options = GenerationOptions.model_validate(data['generation_options'])
    prepared = cp_sat._prepare(data, 5, 1, SolverControl(), options, False, False, deterministic=True)
    assert [row['minutes'] for row in prepared['coverage_floor_rows']] == [40, 25, 70, 45, 60, 80, 80, 80] * 2
    for sid in data['focus_ids']:
        def terms(*excluded, sid=sid):
            return tuple(prepared['choices'][sid, pid].index for pid in people if pid not in excluded)

        full, early, late = terms(), terms(second), terms(first)
        before, after = terms(second, kept), terms(first, kept)
        # Four total sums and two filtered sums. Equal availability uses the current total.
        assert [row for row in sums if row in (full, early, late, before, after)] == [
            full, early, before, late, after, full]
        covers = [expr for duty, expr, _ in prepared['live_coverage'] if duty == sid]
        expected = [full, early, early, before, before, after, after, full]
        assert [list(v.index for v in flatten(expr).vars) for expr in covers] == list(map(sorted, expected))
        # Each run reaches the shortfall key and score compiler once each.
        assert sum(any(expr is cover for cover in covers) for expr in flattened) == 2 * 5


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

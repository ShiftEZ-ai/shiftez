"""The required-cover repair's ordered stages: its earlier objective first, then the basic scheduler's trainee places.

Each case builds the repair's stages from real place rows and solves them in order, holding each before the next, as
the solver does. The scale case validates the stages at the supported limits without searching.
"""
from copy import deepcopy

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import STAFFING_COMBINATION_LIMITS, GenerationOptions
from packages.domain.cp_sat import required_cover_repair_stages
from packages.domain.fill_priority import trainee_place_rows
from tests.test_trainee_place_objectives import MONDAY, duty, lexicographic, place_line, snapshot

OPTIONS = GenerationOptions()


def options(*, preferences=OPTIONS.scoring.weights.preferences, order='weighted'):
    chosen = OPTIONS.model_dump()
    chosen['scoring']['weights']['preferences'] = preferences
    chosen['allocation_order'] = order
    return GenerationOptions.model_validate(chosen)


def line(rule_id, rank, ordinal, people, supervisors=(), **fields):
    policy = place_line(rule_id, rank, ordinal, people=people, **fields)
    if supervisors:
        policy['definition']['rule']['supervisor_ids'] = list(supervisors)
    return policy


def stages(model, rows, chosen=OPTIONS, *, additions=()):
    return required_cover_repair_stages(model, [], [], list(additions), rows, chosen, {'s'})


def place_names(tiers):
    return [name for name, _, _ in tiers]


def test_a_higher_ranked_first_place_beats_a_repeat_beside_a_fixed_link():
    """F is fixed with supervisor B. Placed trainee T can take A or B: T's first place with A ranks 30, with B 10, and
    a second place with B ranks 5. A flat count of filled places prefers B (two places against one) and leaves A open;
    the repair takes A, the higher priority."""
    data = snapshot(['sup-a', 'sup-b', 'fixed', 'trainee'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    with_a, with_b = model.new_bool_var('with_a'), model.new_bool_var('with_b')
    model.add(with_a + with_b == 1)
    pairings = {('s', 'fixed', 'sup-b'): 1, ('s', 'trainee', 'sup-a'): with_a, ('s', 'trainee', 'sup-b'): with_b}
    rules = [line('first-a', 30, 1, ['trainee'], ['sup-a']), line('first-b', 10, 1, ['trainee'], ['sup-b']),
             line('second-b', 5, 2, ['fixed', 'trainee'], ['sup-b'])]
    rows = trainee_place_rows(data, shifts, pairings, rules, model)
    tiers = stages(model, rows)
    assert place_names(tiers) == ['feasibility', 'fill:trainee_places:30', 'fill:trainee_places:10',
                                  'fill:trainee_places:5:2']
    solver = lexicographic(model, tiers)
    assert (solver.value(with_a), solver.value(with_b)) == (1, 0)
    filled = {name: -solver.value(sum(terms)) for name, terms, _ in tiers[1:]}
    assert filled == {'fill:trainee_places:30': 1, 'fill:trainee_places:10': 0, 'fill:trainee_places:5:2': 0}
    # The trade-off is real: B fills more places, so one sum over every place would choose it.
    counted = {}
    for supervisor in ('sup-a', 'sup-b'):
        chosen = {('s', 'fixed', 'sup-b'): 1, ('s', 'trainee', supervisor): 1}
        counted[supervisor] = sum(credit for *_, credit in trainee_place_rows(data, shifts, chosen, rules))
    assert counted == {'sup-a': 1, 'sup-b': 2}


def test_at_one_rank_a_first_place_beats_a_second_place_on_a_supervisor_with_a_trainee():
    """One line gives first and second places at the same rank. B already has a fixed trainee, so T with B fills only
    B's second place; T with A fills A's first place. One sum over every place ties them."""
    data = snapshot(['sup-a', 'sup-b', 'fixed', 'trainee'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    with_a, with_b = model.new_bool_var('with_a'), model.new_bool_var('with_b')
    model.add(with_a + with_b == 1)
    pairings = {('s', 'fixed', 'sup-b'): 1, ('s', 'trainee', 'sup-a'): with_a, ('s', 'trainee', 'sup-b'): with_b}
    rules = [line('first', 10, 1, ['fixed', 'trainee']), line('second', 10, 2, ['fixed', 'trainee'])]
    rows = trainee_place_rows(data, shifts, pairings, rules, model)
    tiers = stages(model, rows)
    assert place_names(tiers) == ['feasibility', 'fill:trainee_places:10', 'fill:trainee_places:10:2']
    solver = lexicographic(model, tiers)
    assert (solver.value(with_a), solver.value(with_b)) == (1, 0)


def test_two_lines_on_one_supervisor_place_count_it_once():
    """T and U resolve to different lines of the same rank and place. Both with A fill one place on A, not two; the
    repair puts U with B instead."""
    data = snapshot(['sup-a', 'sup-b', 't', 'u'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    u_with_a, u_with_b = model.new_bool_var('u_with_a'), model.new_bool_var('u_with_b')
    model.add(u_with_a + u_with_b == 1)
    pairings = {('s', 't', 'sup-a'): 1, ('s', 'u', 'sup-a'): u_with_a, ('s', 'u', 'sup-b'): u_with_b}
    rules = [line('t-first', 10, 1, ['t'], ['sup-a']), line('u-first', 10, 1, ['u'])]
    rows = trainee_place_rows(data, shifts, pairings, rules, model)
    # Two sources share A's first place: a sum over rows would credit U with A as much as U with B.
    assert sorted((sid, supervisor, policy['id']) for _, sid, supervisor, policy, _ in rows) == [
        ('s', 'sup-a', 't-first'), ('s', 'sup-a', 'u-first'), ('s', 'sup-b', 'u-first')]
    tiers = stages(model, rows)
    assert place_names(tiers) == ['feasibility', 'fill:trainee_places:10']
    solver = lexicographic(model, tiers)
    assert (solver.value(u_with_a), solver.value(u_with_b)) == (0, 1)


@pytest.mark.parametrize('preferences, order, expected', [
    (0, 'weighted', []),
    (OPTIONS.scoring.weights.preferences, 'weighted', ['fill:trainee_places:10']),
    (0, 'tiered', ['fill:trainee_places:10']),
])
def test_an_advisory_place_counts_only_where_the_basic_scheduler_fills_it(preferences, order, expected):
    """A weighted advisory place is the basic scheduler's to fill only while preferences carry weight, or when the
    department ranks places in tiers. With preference weight zero the repair leaves it to the earlier objective."""
    data = snapshot(['sup', 'trainee'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    linked = model.new_bool_var('linked')
    rows = trainee_place_rows(data, shifts, {('s', 'trainee', 'sup'): linked},
                              [line('advisory', 10, 1, ['trainee'], severity='advisory')], model)
    assert len(rows) == 1
    tiers = stages(model, rows, options(preferences=preferences, order=order))
    assert place_names(tiers) == ['feasibility', *expected]


def test_places_never_outrank_the_earlier_objective():
    """Adding a trainee to fill a place costs one addition: the first stage refuses it, and the later stage may not
    undo that."""
    data = snapshot(['sup', 'trainee'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    added = model.new_bool_var('added')
    rows = trainee_place_rows(data, shifts, {('s', 'trainee', 'sup'): added},
                              [line('first', 10, 1, ['trainee'])], model)
    tiers = stages(model, rows, additions=[added])
    solver = lexicographic(model, tiers)
    assert solver.value(added) == 0


@pytest.mark.parametrize('witness, expected', [
    # Only feasible: the place stage improves the first stage (2 -> 1) and changes its count of added work (0 -> 1).
    ({'gap': 1, 'added': 0}, {'first': 1, 'added': 1, 'gap': 0}),
    # Proven optimal: the first stage's counts stay fixed while the place stage runs.
    ({'gap': 0, 'added': 1}, {'first': 1, 'added': 1, 'gap': 0}),
])
def test_a_place_stage_never_worsens_the_first_stage_and_fixes_its_counts_only_at_an_optimum(witness, expected):
    """Either a desired seat stays open (gap) or the trainee is added (added). The first stage costs 2 x gap + added;
    the place stage credits the added trainee's first place. As in the solver, each stage is held at the value of the
    schedule in hand, `<=`, while the next runs."""
    data = snapshot(['sup', 'trainee'], ['clinic'])
    shifts = {'s': duty('s', 'clinic', MONDAY)}
    model = cp_model.CpModel()
    gap, added = model.new_bool_var('gap'), model.new_bool_var('added')
    model.add(gap + added == 1)
    rows = trainee_place_rows(data, shifts, {('s', 'trainee', 'sup'): added}, [line('first', 10, 1, ['trainee'])],
                              model)
    first, place = required_cover_repair_stages(model, [gap], [], [added], rows, OPTIONS, {'s'})
    assert first[0] == 'feasibility' and place[0] == 'fill:trainee_places:10'
    first_value = sum(first[1])
    held = 2 * witness['gap'] + witness['added']
    model.add(first_value <= held)
    model.minimize(sum(place[1]))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    assert solver.solve(model) == cp_model.OPTIMAL
    found = {'first': solver.value(first_value), 'added': solver.value(added), 'gap': solver.value(gap)}
    assert found == expected
    assert found['first'] <= held


def test_stages_validate_at_the_supported_scale_without_search():
    """500 eight-hour sessions with 150 decisions each and a ten-alternative staffing combination per session, and
    40 candidate supervisor places per session. One weight over every place overflowed int64 here; ordered stages
    keep the earlier objective's range and give each place stage a range of one per place."""
    sessions, per_session, cells = 500, 150, 40
    alternatives = STAFFING_COMBINATION_LIMITS['alternatives']
    model = cp_model.CpModel()
    desired = []
    for index in range(sessions):
        best = model.new_int_var(0, alternatives, f'combination:{index}')
        desired.append(480 * (alternatives - best))
    decisions = [model.new_bool_var(f'choice:{index}') for index in range(sessions * per_session)]
    moved = 2999
    moves = [1 - choice for choice in decisions[:moved]]
    additions = decisions[moved:]
    policies = [deepcopy(line(f'rank-{rank}', rank, ordinal, ['trainee']))
                for rank in (40, 30, 20, 10) for ordinal in (1, 2)]
    rows = [((policy['definition']['rule']['session_priority'], policy['definition']['rule']['trainee_place']),
             f's{session}', f'sup{cell}', policy, model.new_bool_var(f'place:{session}:{cell}'))
            for session in range(sessions) for cell, policy in zip(range(cells), policies * (cells // len(policies)))]
    assert len(rows) == 20_000
    tiers = required_cover_repair_stages(model, desired, moves, additions, rows, OPTIONS,
                                         {f's{session}' for session in range(sessions)})
    assert len(tiers) == 1 + len(policies)
    for name, terms, _ in tiers:
        model.minimize(cp_model.LinearExpr.sum(terms))
        assert model.validate() == '', name

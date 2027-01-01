"""Period round-robin must count each selected trainee duty and only active peers."""

from collections import defaultdict

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat_weekly_spread import add_weekly_spread
from packages.domain.solver_provenance import requirement


def _policy(within, advisory):
    return {
        'id': 'rotation', 'revision': 3, 'name': 'Rotation',
        'definition': {
            'severity': 'advisory' if advisory else 'mandatory',
            'rule': {'kind': 'spread_evenly', 'within': within, 'mode': 'round_robin'},
        },
    }


# Selected, eligible supervisors, attending supervisors, actual pairing.
A = (1, 'ab', 'ab', 'a')
B = (1, 'ab', 'ab', 'b')
UNPAIRED = (1, 'ab', 'ab', None)
ONLY_A = (1, 'a', 'a', 'a')


@pytest.mark.parametrize('within', ['week', 'calendar_week', 'rota'])
@pytest.mark.parametrize('symbolic', [False, True], ids=['fixed', 'decisions'])
@pytest.mark.parametrize('advisory', [False, True], ids=['mandatory', 'advisory'])
@pytest.mark.parametrize(('duties', 'violation'), [
    pytest.param([A, B], False, id='even'),
    pytest.param([A, A, B], False, id='left-by-one'),
    pytest.param([B, B, A], False, id='right-by-one'),
    pytest.param([A, A], True, id='left-by-two'),
    pytest.param([B, B], True, id='right-by-two'),
    pytest.param([A, UNPAIRED], True, id='unpaired'),
    pytest.param([A, A, UNPAIRED], True, id='both-breaches'),
    pytest.param([(1, '', '', None)], True, id='no-holders'),
    pytest.param([(0, '', '', None)], False, id='unselected-without-holders'),
    pytest.param([], False, id='empty'),
    pytest.param([ONLY_A, ONLY_A], False, id='single-supervisor'),
    pytest.param([(1, 'ab', 'b', 'b')] * 2, False, id='absent-left'),
    pytest.param([(1, 'ab', 'a', 'a')] * 2, False, id='absent-right'),
    pytest.param([(1, 'abc', 'abc', 'a')] * 2, True, id='two-imbalanced-pairs'),
    pytest.param([ONLY_A, ONLY_A, (0, 'b', 'b', None)], False, id='excluded-trainee'),
    pytest.param([ONLY_A, ONLY_A, (0, 'b', 'b', None), (1, 'ab', 'a', 'a')],
                 False, id='attendance-and-selection-on-different-duties'),
    pytest.param([ONLY_A, ONLY_A, A], True, id='one-shared-opportunity'),
    pytest.param([ONLY_A, ONLY_A, ONLY_A, (1, 'b', 'b', 'b')], True, id='distinct-profiles'),
])
def test_period_round_robin(within, symbolic, advisory, duties, violation):
    model = cp_model.CpModel()

    def choice(value):
        if not symbolic:
            return value
        selected = model.new_bool_var('selected')
        model.add(selected == value)
        return selected

    opportunities = []
    loads = defaultdict(dict)
    sessions = []
    for index, (selected, eligible, attending, paired) in enumerate(duties):
        sessions.append(f'duty-{index}')
        occurrence = (sessions[-1], 'trainee')
        holders = {pid: ((), choice(int(pid in attending))) for pid in eligible}
        opportunities.append((choice(selected), holders, occurrence))
        for pid in eligible:
            loads[pid][occurrence] = choice(int(pid == paired))
    if opportunities:
        # Observing another interval of the same duty must not add a turn.
        opportunities.append(opportunities[0])

    breach = add_weekly_spread(model, {}, _policy(within, advisory), sessions, opportunities,
                               loads, None, None, lambda: None, advisory=advisory)
    if advisory:
        penalty = 0 if breach is None else breach
        # Give the solver an incentive to return the wrong answer if either implication is missing.
        if violation:
            model.minimize(penalty)
        else:
            model.maximize(penalty)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    status = solver.solve(model)
    if advisory:
        assert status == cp_model.OPTIMAL
        assert solver.value(penalty) == int(violation)
    else:
        assert status == (cp_model.INFEASIBLE if violation else cp_model.OPTIMAL)


def test_mandatory_period_names_pairing_and_each_guarded_band():
    model = cp_model.CpModel()
    data = {}
    holders = {pid: ((), model.new_bool_var(pid)) for pid in 'abc'}
    add_weekly_spread(model, data, _policy('rota', False), ['s'], [(1, holders, ('s', 't'))],
                      {'a': {('s', 't'): 1}}, None, None, lambda: None)
    named = [requirement(c.name, data) for c in model.proto.constraints if c.name]
    assert {tuple(row['person_ids']) for row in named} == {
        ('a', 'b', 'c'), ('a', 'b'), ('a', 'c'), ('b', 'c'),
    }
    assert all(row['rule_id'] == 'rotation' and row['session_ids'] == ['s'] for row in named)

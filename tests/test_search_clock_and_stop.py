"""The search time a person sets is what they wait for, and Stop is noticed inside the long preparation loops."""
import json
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat, solver_control
from packages.domain.cp_sat_score import ScoreModel, begin_score_program
from packages.domain.solver_control import SolverControl, TimeLimit
from packages.domain.validation import record_completeness_issues
from tests.test_client_sweep_1254_polish import RICH_DOM, _node
from tests.test_solver_search_budget import snapshot


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])
    return now


def fake_solver(clock, seconds, status=cp_model.UNKNOWN):
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=60), stop_search=lambda: None)

    def solve(model, callback):
        clock[0] += seconds
        return status

    solver.solve = solve
    return solver


def test_the_search_clock_runs_between_solves_and_stands_still_outside_the_search(clock):
    control = SolverControl()
    control.search_budget = 60
    clock[0] += 30
    assert control.search_spent == 0  # preparation is not search time
    control.phase('search')
    clock[0] += 5
    control.solve(fake_solver(clock, 10), None, 0)
    clock[0] += 7
    assert control.search_spent == control.timings()['search_seconds'] == 22
    assert control.remaining() == 38
    # Completing a candidate's score belongs to the search it serves, and is not counted twice.
    control.solve(fake_solver(clock, 3, cp_model.FEASIBLE), None, None)
    assert control.search_spent == 25 and control.completion_spent == 3
    control.phase('validation')
    clock[0] += 12
    assert control.search_spent == 25 and control.remaining() == 35
    assert control.timings()['validation_seconds'] == 12
    control.phase('search')
    clock[0] += 40
    assert control.remaining() == 0


def test_a_retry_adds_the_whole_search_to_the_time_already_spent(clock):
    control = SolverControl(search_control=lambda: {'spent_seconds': 50})
    control.search_budget = 60
    control.phase('search')
    clock[0] += 4
    assert control.search_spent == 54 and control.remaining() == 6


@pytest.mark.parametrize('between', [0, 25])
def test_work_between_solves_uses_the_search_time_a_person_set(h, monkeypatch, clock, between):
    solve, calls = SolverControl.solve, []

    def slow(control, solver, model, tier):
        status = solve(control, solver, model, tier)
        if isinstance(tier, int):
            calls.append(tier)
            clock[0] += between  # reading the schedule, setting the next objective
        return status

    monkeypatch.setattr(SolverControl, 'solve', slow)
    result = cp_sat.generate(snapshot(h), 60)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert result['search_elapsed_seconds'] == between * len(calls) == result['phase_timings']['search_seconds']
    if between:
        assert len(calls) <= 3  # a fourth solve would start after the 60 seconds
    assert result['elapsed_seconds'] == pytest.approx(sum(
        result['phase_timings'].get(phase, 0) for phase in
        ('preparation_seconds', 'search_seconds', 'validation_seconds', 'summary_seconds')))


def test_stop_is_noticed_while_the_score_is_built():
    model = cp_model.CpModel()
    begin_score_program(model)
    looks = []
    model._check_budget = lambda: looks.append(1)
    score = ScoreModel(model)
    for index in range(1000):
        score.maximum([0, model.new_int_var(-1, 1, f'x{index}')])
    assert len(looks) >= 1000 // 64
    looks.clear()
    score.any([model.new_bool_var(f'choice{index}') for index in range(10_000)])
    assert len(looks) >= 10_000 // 2048

    def stopped():
        raise TimeLimit()

    model._check_budget = stopped
    with pytest.raises(TimeLimit):
        for index in range(64):
            score.maximum([0, model.new_int_var(-1, 1, f'y{index}')])


def test_stop_is_noticed_while_records_are_checked(h):
    data = snapshot(h)
    looks = []
    expected = record_completeness_issues(data, data['shifts'])
    assert record_completeness_issues({**data, '_check_budget': lambda: looks.append(1)}, data['shifts']) == expected
    assert len(looks) == len(data['people'])


@pytest.mark.parametrize(('progress', 'said'), [
    ({'stage': 'improving', 'elapsed_seconds': 100, 'search_elapsed_seconds': 40}, 'used · up to'),
    ({'stage': 'validating', 'elapsed_seconds': 100, 'search_elapsed_seconds': 60, 'checks_started_seconds': 88},
     'used · final checks 12 s'),
])
def test_the_run_names_the_final_checks_apart_from_the_search(client_modules, progress, said):
    job = {'id': 'j1', 'kind': 'generation', 'status': 'running', 'attempts': 1, 'search_control': {'minutes': 1},
           'progress': progress}
    words = _node(RICH_DOM + f"""
const go = await import({json.dumps((client_modules / 'generation_options.js').as_uri())});
console.log(JSON.stringify(go.generationProgress({json.dumps(job)}, 100).querySelector('.auto-time').textContent));
""")
    assert said in words

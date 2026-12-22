"""Regression tests for multi-worker CP-SAT portfolio (#2975), presolve settings,
retired priority bounds, and multi-seed deterministic schedule quality."""
import copy
from pathlib import Path

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply, department


FALSE_INFEASIBLE_FIXTURE = Path(__file__).parent / 'fixtures/cpsat_false_infeasible_16.pbtxt'


def _deficit_snapshot(h):
    """Two overlapping required-cover shifts for one eligible person: unavoidable positive deficit."""
    duty = h.configure('assignment_types', {
        'name': 'Required cover (deficit)',
        'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]},
    })['record']['id']
    person = h.seed['people'][0]
    workspace = h.workspace(start='2026-10-05', end='2026-10-06')
    workspace = h.shift(workspace, typ=duty, start='2026-10-05T08:00:00+02:00',
                        end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = h.snapshot(workspace)
    # Keep only one eligible person so required minimum=2 leaves an unavoidable 240-minute deficit.
    data['people'] = {person: data['people'][person]}
    data['memberships'] = [m for m in data['memberships'] if m['person_id'] == person]
    data['eligibilities'] = [e for e in data['eligibilities'] if e['person_id'] == person]
    data['generation_options'] = {'shortlist_width': 0, 'on_conflict': 'continue_flagged'}
    return data


@pytest.mark.parametrize('workers', [1, 2, 4])
def test_multi_worker_deficit_tiers_preserve_default_portfolio(h, monkeypatch, workers):
    """#2975: only workers=1 restricts deficit tiers to subsolvers=['core'].

    With workers > 1, leaving subsolvers empty preserves OR-Tools 9.15's default
    multi-worker portfolio (core, default_lp, no_lp, fj, ...) instead of replacing
    every worker with duplicate core solvers.
    """
    data = _deficit_snapshot(h)
    original = SolverControl.solve
    observed = []

    def solve(self, solver, model, tier):
        if isinstance(tier, int):
            name = self.context['objective_names'][tier]
            observed.append((name, solver.parameters.num_workers, list(solver.parameters.subsolvers)))
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat.generate(data, 5, workers=workers, deterministic=True, diagnostic_proposal=True)
    assert result['status'] == 'candidate_with_gaps', result
    coverage_calls = [row for row in observed if row[0] == 'coverage']
    assert coverage_calls
    if workers == 1:
        assert any(subsolvers == ['core'] for _, _, subsolvers in coverage_calls)
    else:
        assert len(coverage_calls) == 1, coverage_calls
        assert all(subsolvers == [] for _, _, subsolvers in coverage_calls), coverage_calls
        assert all(num_workers == workers for _, num_workers, _ in coverage_calls)
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert coverage['value'] == 240 and coverage['proven_optimal']


def test_presolve_parameters_keep_false_infeasibility_fixture_feasible(h, monkeypatch):
    """Probing level 1 + bounded clique work runs on presolved passes and never
    triggers OR-Tools 9.15's probing-level-0 false-infeasibility bug."""
    data, _ = department(h, 7, people=14, days=7, rules='full', leave_rate=0.05)
    data['generation_options'] = {'shortlist_width': 2}
    original = SolverControl.solve
    seen = []

    def solve(self, solver, model, tier):
        if isinstance(tier, int):
            p = solver.parameters
            seen.append((
                self.context['candidates'],
                self.context['objective_names'][tier],
                p.cp_model_presolve,
                p.cp_model_probing_level,
                p.merge_at_most_one_work_limit,
            ))
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert any(cand == 'shortlist' and presolve for cand, _, presolve, *_ in seen)
    assert any(cand == 'all' for cand, *_ in seen)
    for _, _, _, probing_level, clique_limit in seen:
        assert probing_level == 1
        assert clique_limit == 1_000_000

    # Verify the exact production presolve parameters on the standalone OR-Tools 9.15 fixture.
    model = cp_model.CpModel()
    model.proto.parse_text_format(FALSE_INFEASIBLE_FIXTURE.read_text(encoding='utf-8'))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 2
    solver.parameters.random_seed = 1
    solver.parameters.cp_model_probing_level = 1
    solver.parameters.merge_at_most_one_work_limit = 1_000_000
    solver.parameters.symmetry_level = 0
    solver.parameters.max_presolve_iterations = 1
    solver.parameters.find_big_linear_overlap = False
    assert solver.solve(model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)


def test_retired_priority_bounds_are_cleared_with_valid_hints(h, monkeypatch):
    """Priority bounds use direct linear constraints without auxiliary switch variables,
    and replacing or dropping a bound clears its constraint proto while keeping the hint complete."""
    data, _ = department(h, 13, people=14, days=7, rules='full', leave_rate=0.05)
    data['generation_options'] = {'shortlist_width': 2}
    original = SolverControl.solve
    initial_vars = [None]
    initial_cons = [None]
    cleared_seen = [0]

    def solve(self, solver, model, tier):
        if isinstance(tier, int):
            proto = model.proto
            assert model.validate() == ''
            if initial_vars[0] is None:
                initial_vars[0] = len(proto.variables)
                initial_cons[0] = len(proto.constraints)
            assert len(proto.variables) == initial_vars[0]
            assert not any(var.name.startswith('priority_bound:') for var in proto.variables)
            if self.context['candidates'] == 'all':
                cleared = sum(
                    1 for index in range(initial_cons[0], len(proto.constraints))
                    if not proto.constraints[index].has_linear() and not str(proto.constraints[index])
                )
                cleared_seen[0] = max(cleared_seen[0], cleared)
            if proto.solution_hint.vars:
                assert len(proto.solution_hint.vars) == len(proto.variables)
                assert len(proto.solution_hint.values) == len(proto.variables)
        return original(self, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', solve)
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert cleared_seen[0] > 0, 'Expected at least one retired priority bound to be cleared across passes'
    assert evaluate(apply(data, result))['valid']


@pytest.mark.parametrize('seed', [7, 13, 41, 77])
@pytest.mark.parametrize('workers', [1, 4])
def test_multi_seed_department_quality_and_determinism(h, seed, workers):
    """Several seeds produce valid schedules with verbatim solver status for both
    1-worker and 4-worker runs, and deterministic=True with workers=1 is repeatable."""
    data, _ = department(h, seed, people=14, days=7, rules='full', leave_rate=0.05)
    result = cp_sat.generate(copy.deepcopy(data), 3, workers=workers, deterministic=True)
    assert result['status'] == 'candidate_feasible', (seed, workers, result.get('status'))
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    assert result['optimality_proven'] == (result['solver_status'] == 'OPTIMAL')
    validation = evaluate(apply(data, result))
    assert validation['valid'] and validation['error_count'] == 0, (seed, workers, validation)
    if seed == 7 and workers == 1:
        repeat = cp_sat.generate(copy.deepcopy(data), 3, workers=1, deterministic=True)
        assert repeat['status'] == result['status']
        assert repeat['solver_status'] == result['solver_status']
        assert repeat['score'] == result['score']
        assert repeat['additions'] == result['additions']
        assert repeat['removals'] == result['removals']

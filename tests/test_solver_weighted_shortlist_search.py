"""One worker takes turns between searches on the shortlist's weighted score; every other search keeps its mode."""
import copy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply, department


@pytest.mark.parametrize('workers', [1, 2])
def test_only_one_workers_shortlist_takes_turns(h, monkeypatch, workers):
    original, seen = SolverControl._solve_once, []

    def solve(control, solver, model, tier, **options):
        status = original(control, solver, model, tier, **options)
        name = control.context['objective_names'][tier] if isinstance(tier, int) else tier
        seen.append((name, control.context.get('candidates'), list(solver.parameters.subsolvers),
                     solver.parameters.interleave_search))
        return status

    monkeypatch.setattr(SolverControl, '_solve_once', solve)
    data, _ = department(h, 7, people=14, days=7)
    data['generation_options'] = {'shortlist_width': 2}
    results = [generate(copy.deepcopy(data), 2, workers=workers, deterministic=True) for _ in range(3 - workers)]
    turns = {(name, candidates) for name, candidates, _, interleaved in seen if interleaved}
    assert turns == ({('weighted', 'shortlist')} if workers == 1 else set())
    assert all(subsolvers == ['default_lp', 'core'] for *_, subsolvers, interleaved in seen if interleaved)
    # Two workers can use up this small budget in the shortlist, so only one worker surely goes on to all candidates.
    assert ('weighted', 'all' if workers == 1 else 'shortlist') in {row[:2] for row in seen}
    for result in results:
        assert result['status'] == 'candidate_feasible' and evaluate(apply(data, result))['valid']
        assert result['optimality_proven'] == (result['solver_status'] == 'OPTIMAL')
    if workers == 1:
        first, second = results
        for key in ('additions', 'removals', 'objectives', 'solver_status', 'weighted_status', 'score'):
            assert first[key] == second[key], key

"""Truthful raw solver_status on coverage contradiction and MODEL_INVALID (#4537)."""
import copy

import pytest
from ortools.sat.python import cp_model

from apps.api.serialization import (
    job_outcome,
    job_result_metadata,
    job_result_summary,
)
from packages.contracts.schemas import (
    ContinuationPreview,
    GenerationOutcome,
    JobResult,
)
from packages.domain import cp_sat, solver_resume
from packages.domain.generation_outcome import (
    SOLVER_STATUSES,
    generation_outcome,
    solver_status,
)
from packages.domain.solver_control import SolverControl


def test_generation_outcome_and_solver_status_preserve_model_invalid():
    assert 'MODEL_INVALID' in SOLVER_STATUSES
    raw = {
        'status': 'model_invalid',
        'solver_status': 'MODEL_INVALID',
        'weighted_status': 'UNKNOWN',
        'optimality_proven': False,
        'additions': [],
        'removals': [],
        'search_stop': {
            'reason': 'failed', 'search_seconds': 0.0, 'detail': 'Invalid model',
        },
    }
    assert solver_status(raw) == 'MODEL_INVALID'
    assert solver_status({
        'status': 'model_invalid', 'weighted_status': 'UNKNOWN',
    }) == 'MODEL_INVALID'
    assert solver_status({
        'status': 'translation_error',
        'solver_status': 'MODEL_INVALID',
        'weighted_status': 'UNKNOWN',
    }) == 'MODEL_INVALID'

    outcome = generation_outcome(raw)
    assert outcome == {
        'status': 'MODEL_INVALID',
        'candidate': 'none',
        'strict_status': None,
        'optimality_proven': False,
    }
    GenerationOutcome.model_validate(outcome)

    # Diagnostic continuation hitting MODEL_INVALID after strict INFEASIBLE
    # keeps both facts.
    after_strict = generation_outcome({
        **raw, 'conflict': {'strict_status': 'INFEASIBLE'},
    })
    assert after_strict == {
        'status': 'MODEL_INVALID',
        'candidate': 'none',
        'strict_status': 'INFEASIBLE',
        'optimality_proven': False,
    }
    GenerationOutcome.model_validate(after_strict)

    full = {**raw, 'generation_outcome': outcome}
    typed = JobResult.model_validate(full)
    assert typed.solver_status == 'MODEL_INVALID'
    assert typed.generation_outcome.status == 'MODEL_INVALID'
    ContinuationPreview.model_validate({
        'status': 'inconclusive', 'solver_status': 'MODEL_INVALID',
        'earlier_revision': 1, 'later_revision': 1,
    })

    summary = job_result_summary(full)
    metadata = job_result_metadata(full)
    assert summary['solver_status'] == metadata['solver_status'] == 'MODEL_INVALID'
    assert summary['generation_outcome']['status'] == 'MODEL_INVALID'
    assert metadata['generation_outcome']['status'] == 'MODEL_INVALID'
    assert job_outcome('succeeded', full) == 'failed'


@pytest.mark.parametrize(
    'mismatch',
    [False, True],
    ids=['aligned', 'validator-contradicts-coverage-proof'],
)
def test_validator_coverage_mismatch_recomputes_raw_solver_status(
        h, monkeypatch, mismatch):
    goal = h.policy({
        'kind': 'balance_goal', 'metric': 'hours', 'period': 'rota',
        'share_by': 'equal', 'tolerance_units': 0, 'tolerance_percent': 0,
    }, severity='advisory')
    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:2]}
    data['policies'] = [goal]
    data['generation_options'] = {'shortlist_width': 0}
    before = copy.deepcopy(data)

    if mismatch:
        original_deficit = cp_sat._required_coverage_deficit
        monkeypatch.setattr(
            cp_sat, '_required_coverage_deficit',
            lambda validation: original_deficit(validation) + 1,
        )

    result = cp_sat.generate(data, 5, deterministic=True)
    assert data == before
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    coverage = next(row for row in result['objectives'] if row['name'] == 'coverage')
    assert coverage.get('solver_inconsistency', False) is mismatch
    assert coverage['proven_optimal'] is not mismatch

    expected = 'FEASIBLE' if mismatch else 'OPTIMAL'
    assert result['weighted_status'] == expected
    assert result['solver_status'] == expected
    assert result['optimality_proven'] is (not mismatch)
    assert result['generation_outcome']['status'] == expected
    assert result['fair_share_search']['status'] == expected

    typed = JobResult.model_validate(result)
    assert typed.solver_status == expected
    assert typed.generation_outcome.status == expected


@pytest.mark.parametrize(
    'entry',
    ['validate', 'search', 'split_completion', 'resume_completion'],
)
def test_model_invalid_paths_preserve_literal_solver_status(h, monkeypatch, entry):
    data = h.snapshot(h.shift(h.workspace(), people=[])['workspace'])
    data['people'] = {pid: data['people'][pid] for pid in h.seed['people'][:2]}
    data['generation_options'] = {'shortlist_width': 0}
    before = copy.deepcopy(data)

    resume_state = None
    fired = []
    if entry == 'validate':
        def fake_validate(self):
            fired.append('validate')
            return 'synthetic invalid model'

        monkeypatch.setattr(cp_model.CpModel, 'validate', fake_validate)
    elif entry == 'search':
        original_solve = SolverControl.solve

        def invalid_search(self, solver, model, tier):
            if isinstance(tier, int):
                fired.append('search')
                damaged = model.clone()
                damaged.proto.variables[0].domain.clear()
                return original_solve(self, solver, damaged, tier)
            return original_solve(self, solver, model, tier)

        monkeypatch.setattr(SolverControl, 'solve', invalid_search)
    elif entry == 'split_completion':
        original_solve = SolverControl.solve

        def invalid_completion(self, solver, model, tier):
            if tier is None:
                fired.append('split_completion')
                damaged = model.clone()
                damaged.proto.variables[0].domain.clear()
                return original_solve(self, solver, damaged, tier)
            return original_solve(self, solver, model, tier)

        monkeypatch.setattr(SolverControl, 'solve', invalid_completion)
    else:
        from tests.test_solver_search_budget import store_checkpoints

        saved = []
        warm = cp_sat.generate(
            data, 3, deterministic=True, checkpoint=store_checkpoints(saved),
        )
        assert warm['validation']['valid']
        assert saved[0].get('provisional') is False and saved[0].get('hint')
        resume_state = solver_resume.compress_state(saved[0])
        original_solve = SolverControl.solve

        def invalid_resume_completion(self, solver, model, tier):
            if tier is None:
                fired.append('resume_completion')
                damaged = model.clone()
                damaged.proto.variables[0].domain.clear()
                return original_solve(self, solver, damaged, tier)
            return original_solve(self, solver, model, tier)

        monkeypatch.setattr(SolverControl, 'solve', invalid_resume_completion)

    result = cp_sat.generate(data, 5, deterministic=True, resume_state=resume_state)
    assert fired == [entry]
    assert data == before
    assert result['status'] == 'model_invalid'
    assert result['solver_status'] == 'MODEL_INVALID'
    assert result['weighted_status'] == 'UNKNOWN'
    assert result['optimality_proven'] is False
    assert result['failure_class'] == 'code'
    assert result['search_stop']['reason'] == 'failed'
    assert result['generation_outcome'] == {
        'status': 'MODEL_INVALID',
        'candidate': 'none',
        'strict_status': None,
        'optimality_proven': False,
    }
    typed = JobResult.model_validate(result)
    assert typed.solver_status == 'MODEL_INVALID'
    assert typed.generation_outcome.status == 'MODEL_INVALID'

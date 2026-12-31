"""A checked proposal survives optional presentation work and worker loss."""
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from apps.api import models as m
from apps.api.db import retry_write, transaction
from apps.worker import main as worker
from packages.contracts.schemas import GenerationOptions, JobResult
from packages.domain import cp_sat, solver_control, solver_summary
from tests.test_autoschedule_budget_worker import expire
from tests.test_generation_population import apply, create
from tests.test_generation_stop_grace import stop_clock  # noqa: F401
from tests.test_solver_diagnostic_continuation import shortfall
from tests.test_solver_search_budget import snapshot


@pytest.mark.parametrize('interruption', ['past_search', 'timeout', 'cancel', 'worker_loss'])
def test_worker_stores_checked_schedule_before_summary(cp_sat_engine, monkeypatch, stop_clock, interruption):
    h = cp_sat_engine
    engine = h.app.state.engine
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job = create(h, workspace, generation_options={'search_minutes': 1})
    summarise = solver_summary.summarise
    stored = []
    ceilings = []
    generation_ceiling = solver_control.generation_ceiling

    def ceiling(options):
        ceilings.append(generation_ceiling(options))
        return ceilings[-1]

    monkeypatch.setattr(solver_control, 'generation_ceiling', ceiling)

    def delayed(*args, **kwargs):
        with transaction(engine) as db:
            row = db.get(m.Job, job['id'])
            stored.append((row.status, row.result))
        if interruption == 'worker_loss':
            raise SystemExit
        if interruption == 'cancel':
            raise solver_control.Cancelled
        stop_clock[0] += 61 if interruption == 'past_search' else solver_control.PHASE_SECONDS['summary'] + 1
        return summarise(*args, **kwargs)

    monkeypatch.setattr(solver_summary, 'summarise', delayed)
    if interruption == 'worker_loss':
        with pytest.raises(SystemExit):
            worker.process_one(engine, settings=h.settings)
        retry_write(engine, lambda db: expire(db, job['id']))
        assert worker.claim_pending(engine) is None
    else:
        worker.process_one(engine, settings=h.settings)
    assert ceilings == [generation_ceiling(GenerationOptions(search_minutes=1))]
    [(status, checkpoint)] = stored
    assert status == 'running' and checkpoint and checkpoint['summary_partial']
    assert checkpoint['validation']['valid'] and checkpoint['additions']
    assert checkpoint['objective_components'] and checkpoint['score_completed'] is False
    finished = h.get('coordinator', '/api/jobs/' + job['id'] + '?full=true')['job']
    assert finished['status'] == 'succeeded'
    result = finished['result']
    JobResult.model_validate(result)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert result['solver_status'] == checkpoint['solver_status'] == 'OPTIMAL'
    assert result['generation_outcome']['candidate'] == 'valid'
    assert result['additions'] == checkpoint['additions']
    assert result['objectives'] == checkpoint['objectives']
    assert '_deterministic_search_seconds' not in result
    assert result['objective_components'] == checkpoint['objective_components']
    assert result['score_completed'] is (interruption == 'past_search')
    if interruption != 'past_search':
        assert result['summary_partial'] and result.get('score') is None
    assert apply(h, workspace, job)['workspace']['validation']['valid']


def test_expired_post_search_validation_never_offers_unchecked_changes(h, monkeypatch, stop_clock):
    original = cp_sat.evaluate
    monkeypatch.setattr(solver_control, 'thread_time', lambda: stop_clock[0])

    def delayed(data, **kwargs):
        checked = original(data, **kwargs)
        if '_on_scoped_cover_gap' in data:
            stop_clock[0] += solver_control.PHASE_SECONDS['validation'] + 1
        return checked

    monkeypatch.setattr(cp_sat, 'evaluate', delayed)
    result = cp_sat.generate(snapshot(h), 60)
    assert result['status'] == 'needs_more_time'
    assert result['additions'] == result['removals'] == []


@pytest.mark.parametrize('status', [cp_model.OPTIMAL, cp_model.FEASIBLE, cp_model.INFEASIBLE, cp_model.UNKNOWN])
def test_native_search_stops_at_frozen_minutes_without_rewriting_status(stop_clock, status):
    options = GenerationOptions(search_minutes=1, max_search_minutes=1)
    control = solver_control.SolverControl(search_control=lambda: {'minutes': 1, 'spent_seconds': 58})
    control.limit_phases()
    control.search_budget = options.search_minutes * 60
    assert solver_control.generation_ceiling(options) > sum(solver_control.PHASE_SECONDS.values()) + control.search_budget
    control.phase('search')
    calls = []

    def solve(model, callback):
        calls.append(control.remaining())
        stop_clock[0] += 2
        return status

    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=2, cp_model_presolve=False),
                             solve=solve, stop_search=lambda: None)
    assert control.solve(solver, None, 0) == status
    assert control.remaining() == 0
    assert control.solve(solver, None, 1) == cp_model.UNKNOWN
    assert calls == [2]


def test_repeated_phase_shares_its_budget_but_never_spends_search_time(stop_clock, monkeypatch):
    monkeypatch.setattr(solver_control, 'thread_time', lambda: stop_clock[0])
    control = solver_control.SolverControl()
    control.limit_phases()
    control.search_budget = 60
    control.phase('validation')
    stop_clock[0] += solver_control.PHASE_SECONDS['validation'] - 1
    control.check()
    control.phase('summary')
    stop_clock[0] += 61
    control.check()
    control.phase('validation')
    stop_clock[0] += 1
    with pytest.raises(solver_control.TimeLimit):
        control.check()
    assert control.remaining() == 60


def test_summary_timeout_keeps_diagnostic_deficits_and_strict_proof(h, monkeypatch, stop_clock):
    from packages.domain.generation_outcome import DIAGNOSTIC_PROPOSAL_MESSAGE
    from packages.domain.validation import finding_observations

    def expire_summary(*args, **kwargs):
        stop_clock[0] += solver_control.PHASE_SECONDS['summary']
        return {}

    monkeypatch.setattr(solver_summary, 'summarise', expire_summary)
    result = cp_sat.generate(shortfall(h), 60, _diagnostic_continuation=True)
    assert result['summary_partial'] and result['additions']
    assert result['generation_outcome']['candidate'] == 'with_gaps'
    assert result['status'] == 'candidate_with_gaps' and not result['optimality_proven']
    assert result['conflict']['strict_status'] == 'INFEASIBLE'
    assert DIAGNOSTIC_PROPOSAL_MESSAGE in result['message']
    assert not result['validation']['valid']
    assert 'SCOPED_COVERAGE_GAP' in {f['code'] for f in finding_observations(result['validation']) if f['severity'] == 'error'}

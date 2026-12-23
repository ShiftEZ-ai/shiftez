"""The search time a person sets is what they wait for, and Stop is noticed inside the long preparation loops."""
import json
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, solver_control
from packages.domain.cp_sat_score import ScoreModel, begin_score_program
from packages.domain.solver_control import SolverControl, TimeLimit
from packages.domain.validation import record_completeness_issues
from tests.test_autoschedule_budget_api import budget_h  # noqa: F401
from tests.test_client_sweep_1254_polish import RICH_DOM, _node
from tests.test_coverage_tier_loop import _cached_department
from tests.test_generation_population import create
from tests.test_solver_search_budget import snapshot, store_checkpoints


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


def test_shares_stay_in_solver_time_while_people_wait_in_real_time(clock):
    control = SolverControl()
    control.search_budget = 60
    control.phase('search')
    clock[0] += 30
    assert control.search_waited() == 0  # setting up the first solve is not search time
    control.solve(fake_solver(clock, 10), None, 0)
    clock[0] += 7
    assert control.search_spent == 10 and control.remaining() == 50
    assert control.search_waited() == 17
    control.search_ended = clock[0]
    clock[0] += 12
    assert control.search_waited() == 17


def test_the_time_ends_improvement_but_not_the_search_for_a_first_schedule(clock):
    control = SolverControl()
    control.configure_stop_conditions(GenerationOptions(search_minutes=1, max_search_minutes=5))
    control.search_budget = 60
    control.phase('search')
    control.solve(fake_solver(clock, 1), None, 0)
    clock[0] += 100
    assert control.search_open() and control.remaining() == 59  # every guaranteed attempt keeps its share
    control.found_rota = True
    assert control.remaining() == 0 and control.search_open()  # the search may still ask for more time
    control.search_budget = 120  # Add time
    assert control.remaining() == 119
    control.found_rota = False
    clock[0] += 200
    assert control.remaining() == 0  # the maximum search time ends every search


def test_a_retry_counts_the_time_already_spent(clock):
    control = SolverControl(search_control=lambda: {'spent_seconds': 50})
    control.search_budget, control.found_rota = 60, True
    control.phase('search')
    control.solve(fake_solver(clock, 1), None, 0)
    clock[0] += 8
    assert control.search_waited() == 59 and control.remaining() == 9
    clock[0] += 1
    assert control.remaining() == 0


@pytest.mark.parametrize('between', [0, 70])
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
    assert result['search_waited_seconds'] == between * len(calls)
    assert result['search_elapsed_seconds'] == 0  # the solver itself took no time on this clock
    if between:
        assert len(calls) == 1 and result['search_stop']['reason'] == 'time_limit'  # the second stage never starts


@pytest.mark.parametrize('added', ['just before the limit', 'just after the limit', 'never'])
def test_time_added_around_the_real_limit_is_used(h, monkeypatch, clock, added):
    """The solver used 2 s, people waited a minute. The search asks for more time before it ends, as it always did."""
    solve, calls, asked, update = SolverControl.solve, [], [], {}

    def slow(control, solver, model, tier):
        status = solve(control, solver, model, tier)
        if isinstance(tier, int):
            calls.append(tier)
            if len(calls) == 1:
                control.search_spent += 2
                clock[0] += 59
                if added == 'just before the limit':
                    update['minutes'] = 2
                    control.poll()
                clock[0] += 2
        return status

    def close_search(extension_after, spent):
        asked.append((extension_after, spent))
        if added == 'just after the limit':
            update['minutes'] = 2

    monkeypatch.setattr(SolverControl, 'solve', slow)
    result = cp_sat.generate(snapshot(h), 60, search_control=lambda: update, close_search=close_search)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    if added == 'never':
        assert len(calls) == 1 and result['search_stop']['reason'] == 'time_limit' and not result['optimality_proven']
    else:
        assert len(calls) > 1 and result['time_limit_seconds'] == 120
        assert result['optimality_proven']
    # A minute added must reach past the time people already waited, not only past the solver's 2 s.
    assert asked == ([] if added == 'just before the limit' else [(61, 2)])


def test_added_time_reaches_a_running_improvement(clock):
    """The watcher reads the added time before it ends the solve that is running."""
    update, interrupted, late, looked = {'minutes': 1}, [], [], threading.Event()
    began = clock[0] - 59

    def read():
        if clock[0] - began > 60:
            late.append(1)
            if len(late) > 2:
                looked.set()  # the watcher went on past the first limit
        return update

    control = SolverControl(search_control=read)
    control.search_budget, control.found_rota = 60, True
    control.phase('search')
    control.search_began = began
    solver = SimpleNamespace(parameters=SimpleNamespace(max_time_in_seconds=60), stop_search=lambda: interrupted.append(1))

    def solve(model, callback):
        update['minutes'] = 2
        clock[0] += 2
        assert looked.wait(20)
        return cp_model.UNKNOWN

    solver.solve = solve
    control.solve(solver, None, 0)
    assert not interrupted and control.remaining() > 0


def test_a_first_schedule_found_late_is_checked_and_delivered(h, monkeypatch, clock):
    solve, calls = SolverControl.solve, []

    def late(control, solver, model, tier):
        if isinstance(tier, int):
            calls.append(tier)
            if len(calls) == 1:
                control.search_began = clock[0]
                clock[0] += 100  # model building used up the whole minute before anything was found
        return solve(control, solver, model, tier)

    monkeypatch.setattr(SolverControl, 'solve', late)
    result = cp_sat.generate(snapshot(h), 60)
    assert calls and result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert result['search_stop']['reason'] == 'time_limit' and not result['optimality_proven']


def test_a_schedule_whose_score_runs_out_of_time_is_delivered_without_one(h, monkeypatch):
    solve = SolverControl.solve
    monkeypatch.setattr(SolverControl, 'solve', lambda control, solver, model, tier: (
        cp_model.UNKNOWN if tier is None else solve(control, solver, model, tier)))
    result = cp_sat.generate(snapshot(h), 60)
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'] and result['additions'], result
    assert result['score'] is None and result['score_completed'] is False and not result['optimality_proven']


def nobody_from_the_shortlist(data, solve, searched, after=lambda: None):
    """A search on the shortlist that finds a schedule with every place still open."""
    def searching(control, solver, model, tier):
        candidates = control.context.get('candidates')
        if isinstance(tier, int):
            searched.append((control.context['objective_names'][tier], candidates))
            if candidates == 'shortlist':
                for variable in model.proto.variables:
                    if variable.name.count(':') == 1 and variable.name.split(':')[0] in data['focus_ids']:
                        variable.domain.clear()
                        variable.domain.extend([0, 0])
        status = solve(control, solver, model, tier)
        if isinstance(tier, int) and candidates == 'shortlist':
            after()
        return status
    return searching


def gaps(result):
    return sum(f['code'] == 'COVERAGE_GAP' for f in result['validation']['findings'])


@pytest.mark.parametrize('cover', ['open', 'filled'])
def test_the_real_limit_waits_for_the_attempt_with_everyone_only_while_places_are_open(h, monkeypatch, clock, cover):
    data, searched = _cached_department(h, 7, people=5, days=2), []
    data['generation_options'] = {'shortlist_width': 1}
    late = lambda: clock.__setitem__(0, clock[0] + 100)
    solve = SolverControl.solve

    def filled(control, solver, model, tier):
        status = solve(control, solver, model, tier)
        if isinstance(tier, int):
            searched.append((control.context['objective_names'][tier], control.context['candidates']))
            late()
        return status

    monkeypatch.setattr(SolverControl, 'solve', filled if cover == 'filled' else
                        nobody_from_the_shortlist(data, solve, searched, late))
    result = cp_sat.generate(data, 60, diagnostic_proposal=True)
    assert searched[0] == ('coverage', 'shortlist') and result['validation'], result
    if cover == 'open':
        assert ('coverage', 'all') in searched and gaps(result) == 0
        # With every place filled the minute is over: nothing further is improved.
        assert [name for name, candidates in searched if candidates == 'all'] == ['coverage']
    else:
        assert len(searched) == 1 and gaps(result) == 0
    assert result['search_stop']['reason'] == 'time_limit'


def test_a_gap_left_by_the_shortlist_is_shown_unfinished_and_continue_tries_everyone(h, monkeypatch):
    data, saved = _cached_department(h, 7, people=5, days=2), []
    data['generation_options'] = {'shortlist_width': 1}
    solve, searched = SolverControl.solve, []
    nobody = nobody_from_the_shortlist(data, solve, searched)

    def nobody_and_no_score(control, solver, model, tier):
        return cp_model.UNKNOWN if tier is None else nobody(control, solver, model, tier)

    with monkeypatch.context() as patch:
        patch.setattr(SolverControl, 'solve', nobody_and_no_score)
        partial = cp_sat.generate(data, 60, diagnostic_proposal=True, checkpoint=store_checkpoints(saved))
    assert searched == [('coverage', 'shortlist')] and partial['status'] == 'candidate_with_gaps' and not partial['validation']['valid']
    assert partial['score_completed'] is False and partial['score'] is None and not partial['optimality_proven']
    assert saved[0]['has_solution'] and saved[0]['hint']
    everyone = []
    monkeypatch.setattr(SolverControl, 'solve', lambda control, solver, model, tier: (
        everyone.append(control.context.get('candidates')) if tier is not None else None,
        solve(control, solver, model, tier))[1])
    continued = cp_sat.generate(data, 60, diagnostic_proposal=True, resume_state=saved[0],
                                checkpoint=store_checkpoints(saved))
    assert continued['preparation_reused'] and continued['score_completed'] and set(everyone) == {'all'}
    assert continued['additions'] and gaps(continued) < gaps(partial)


def test_a_schedule_delivered_without_a_score_can_be_continued(budget_h, monkeypatch):  # noqa: F811
    h = budget_h
    workspace = h.shift(h.workspace(), people=[])['workspace']
    job_id = create(h, workspace, generation_options={'shortlist_width': 0})['id']
    solve, generate = SolverControl.solve, cp_sat.generate
    monkeypatch.setattr(cp_sat, 'generate', lambda data, **kwargs: generate(data, 3, deterministic=True, **kwargs))
    with monkeypatch.context() as patch:
        patch.setattr(SolverControl, 'solve', lambda control, solver, model, tier: (
            cp_model.UNKNOWN if tier is None else solve(control, solver, model, tier)))
        assert h.process_jobs(solver_workers=1)
    result = h.get('coordinator', f'/api/jobs/{job_id}?full=true')['job']['result']
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'] and result['additions']
    assert result['score_completed'] is False and result['score'] is None and result['resume_available'] is True
    continued = h.command('coordinator', 'job.continue', {'minutes': 10, 'reason': 'Finish the score'}, job_id)['job']
    assert h.process_jobs(solver_workers=1)
    finished = h.get('coordinator', f"/api/jobs/{continued['id']}?full=true")['job']['result']
    assert finished['status'] == 'candidate_feasible' and finished['score_completed'] and finished['score'] is not None
    assert not finished.get('resume_available')


@pytest.mark.parametrize('ending', ['stop', 'time'])
@pytest.mark.parametrize('moment', ['the first solve ends', 'its score is completed', 'the schedule is read', 'the final check runs'])
def test_a_found_schedule_arrives_whenever_the_run_ends(h, monkeypatch, clock, moment, ending):
    """Stop (its grace already used up) or the end of the time at the moments a found schedule could get lost."""
    update, stages, reached = {}, [], []
    native, solve, evaluate = cp_model.CpSolver.solve, SolverControl.solve, cp_sat.evaluate

    def end(name):
        if name == moment and not reached:
            reached.append(name)
            clock[0] += 1000
            if ending == 'stop':
                update.update(stop=True, stop_requested_at=(solver_control.utc_now() - timedelta(seconds=1000)).isoformat())

    def native_solve(solver, *args):
        status = native(solver, *args)
        if status in (cp_model.FEASIBLE, cp_model.OPTIMAL):
            end('the first solve ends')
        return status

    def solving(control, solver, model, tier):
        if tier is None:
            end('its score is completed')
        return solve(control, solver, model, tier)

    def progress(row):
        stages.append(row['stage'])
        if row['stage'] == 'validating':
            end('the schedule is read')

    def checking(data, **kwargs):
        if stages[-1:] == ['validating']:
            end('the final check runs')
        return evaluate(data, **kwargs)

    monkeypatch.setattr(cp_model.CpSolver, 'solve', native_solve)
    monkeypatch.setattr(SolverControl, 'solve', solving)
    monkeypatch.setattr(cp_sat, 'evaluate', checking)
    result = cp_sat.generate(snapshot(h), 60, progress=progress, search_control=lambda: update)
    assert reached == [moment]
    assert result['status'] == 'candidate_feasible' and result['validation']['valid'], result
    assert result['additions'] and not result['removals']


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
    ({'stage': 'improving', 'elapsed_seconds': 100, 'search_elapsed_seconds': 20, 'search_waited_seconds': 40}, 'used · up to'),
    ({'stage': 'validating', 'elapsed_seconds': 100, 'search_elapsed_seconds': 60, 'checks_started_seconds': 88},
     'used · final checks 12 s'),
    ({'stage': 'validating', 'elapsed_seconds': 100, 'search_elapsed_seconds': 60, 'checks_started_seconds': 84},
     'used · final checks 16 s, can take a few minutes'),
    ({'stage': 'finding', 'elapsed_seconds': 100, 'search_elapsed_seconds': 30, 'search_waited_seconds': 75},
     'used · still looking for a first schedule'),
])
def test_the_run_names_the_final_checks_apart_from_the_search(client_modules, progress, said):
    job = {'id': 'j1', 'kind': 'generation', 'status': 'running', 'attempts': 1, 'search_control': {'minutes': 1},
           'progress': progress}
    words = _node(RICH_DOM + f"""
const go = await import({json.dumps((client_modules / 'generation_options.js').as_uri())});
console.log(JSON.stringify(go.generationProgress({json.dumps(job)}, 100).querySelector('.auto-time').textContent));
""")
    assert said in words
    assert ('can take a few minutes' in words) == ('can take a few minutes' in said)  # only once the wait is long

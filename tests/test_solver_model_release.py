"""The searched model is gone before the final check, and no way a run can end after that notices."""
from copy import deepcopy
import gc
import resource
import weakref

import pytest

from apps.process_memory import release_memory
from packages.domain import cp_sat, solver_resume, solver_summary
from tests.test_generation_stop_grace import stop_clock  # noqa: F401
from tests.test_ranked_turns_solver import ranked_rule, supervision, three_duties  # noqa: F401
from tests.test_solver_diagnostic_continuation import shortfall
from tests.test_solver_search_budget import snapshot, store_checkpoints
from tests.test_weekly_rounds import weekly

BALLAST = 64 << 20


def resident_bytes():
    """What the process really holds: memory freed inside the heap stays resident until the worker's own release."""
    release_memory()
    with open('/proc/self/statm') as statm:
        return int(statm.read().split()[1]) * resource.getpagesize()


def plain(value):
    """A result without what differs between two equal runs: clock readings and new assignment ids."""
    if isinstance(value, dict):
        return {key: plain(item) for key, item in value.items()
                if key not in {'id', 'live_score_metrics', 'phase_timings'} and 'seconds' not in key}
    return [plain(item) for item in value] if isinstance(value, (list, tuple)) else value


def held(monkeypatch):
    """Weak references to every model, solver and placement variable the search works with."""
    references, solve, discard = [], cp_sat.SolverControl.solve, cp_sat._discard_model

    def watch_solve(control, solver, model, tier):
        references.extend((weakref.ref(model), weakref.ref(solver)))
        return solve(control, solver, model, tier)

    def watch_discard(prepared):
        references.append(weakref.ref(prepared['model']))
        references.extend(weakref.ref(variable) for name in ('choices', 'pairings') for variable in prepared[name].values())
        discard(prepared)

    monkeypatch.setattr(cp_sat.SolverControl, 'solve', watch_solve)
    monkeypatch.setattr(cp_sat, '_discard_model', watch_discard)
    return references


def test_the_final_check_and_summary_run_without_the_searched_model(h, monkeypatch):
    references, seen, released = held(monkeypatch), {}, []
    discard, weighed = cp_sat._discard_model, []

    def weigh(prepared):
        # The Python model can be gone while one variable still keeps the native model: only its memory tells.
        prepared['model'].proto.name = 'x' * BALLAST
        weighed.append(resident_bytes())
        discard(prepared)

    def release():
        released.append(True)
        weighed.append(resident_bytes())

    monkeypatch.setattr(cp_sat, '_discard_model', weigh)
    originals = {'validating': (cp_sat, 'evaluate'), 'summarizing': (solver_summary, 'summarise')}
    stages = []
    for stage, (owner, name) in originals.items():
        original = getattr(owner, name)

        def look(*args, _stage=stage, _original=original, **kwargs):
            if stages[-1] == _stage and _stage not in seen:
                seen[_stage] = len(released), sum(ref() is not None for ref in references)
            return _original(*args, **kwargs)

        monkeypatch.setattr(owner, name, look)
    result = cp_sat.generate(snapshot(h), 5, deterministic=True, progress=lambda row: stages.append(row['stage']),
                             checkpoint=store_checkpoints([]), release_memory=release)
    assert result['status'] == 'candidate_feasible' and result['score_completed']
    assert len(references) > 5 and seen == {'validating': (1, 0), 'summarizing': (1, 0)}
    before, after = weighed
    assert before - after > BALLAST / 2, 'The native model is still in memory'


def ranked_duties(supervision):  # noqa: F811
    data, supervisor, trainees = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [trainees])]
    return data


@pytest.mark.parametrize('path', ['diagnostic', 'diagnostic, resumed', 'resumed', 'resumed by repair', 'ranked turns', 'weekly rounds'])
def test_every_way_through_the_search_gives_back_every_model(h, supervision, monkeypatch, path):  # noqa: F811
    """Beside a plain first run: again after a proof of infeasibility, from a checkpoint, and with an order of turns."""
    diagnostic, saved = 'diagnostic' in path, []
    data = (shortfall(h, quota=True) if diagnostic else ranked_duties(supervision) if path == 'ranked turns'
            else weekly(supervision, 3, 1)[0] if path == 'weekly rounds' else snapshot(h))
    options = {'deterministic': True, '_diagnostic_continuation': diagnostic}
    if 'resumed' in path:
        cp_sat.generate(deepcopy(data), 5, checkpoint=store_checkpoints(saved), **options)
        if path == 'resumed by repair':  # only the places are left of the saved schedule
            for name in ('has_solution', 'provisional', 'result', 'confirmed'):
                saved[0].pop(name, None)
            saved[0]['hint'] = []
        options['resume_state'] = solver_resume.compress_state(saved[0])
        saved = []
    solve, discard, mode = cp_sat.SolverControl.solve, cp_sat._discard_model, cp_sat.set_diagnostic_mode
    searches, copies, weighed = [], [], []

    def search(prepared, on):
        searches.append((on, id(prepared['model'])))
        mode(prepared, on)

    def weigh_copy(control, solver, model, tier):
        if id(model) != searches[-1][1]:
            copies.append(tier)
            model.proto.name = 'x' * BALLAST
        return solve(control, solver, model, tier)

    def weigh(prepared):
        prepared['model'].proto.name = 'x' * BALLAST
        weighed.append(resident_bytes())
        discard(prepared)

    def release():
        weighed.append(resident_bytes())

    monkeypatch.setattr(cp_sat, 'set_diagnostic_mode', search)
    monkeypatch.setattr(cp_sat.SolverControl, 'solve', weigh_copy)
    monkeypatch.setattr(cp_sat, '_discard_model', weigh)
    start = resident_bytes()
    result = cp_sat.generate(deepcopy(data), 5, checkpoint=store_checkpoints(saved), release_memory=release, **options)
    assert result['status'] == ('candidate_with_gaps' if diagnostic else 'candidate_feasible')
    assert [on for on, _ in searches] == {'diagnostic': [False, True], 'diagnostic, resumed': [True]}.get(path, [False])
    assert bool(result.get('preparation_reused')) is (diagnostic or 'resumed' in path)
    assert copies and ('repair' in copies) is (path == 'resumed by repair')
    held_before, held_after = (value - start for value in weighed)
    assert held_before > BALLAST / 2 > held_after, 'A native model, or a copy of it, is still in memory'


@pytest.mark.parametrize('ending', ['finished', 'stop_in_summary', 'grace_over_in_check', 'grace_over_in_summary',
                                    'cancelled_in_check', 'cancelled_in_summary', 'check_fails'])
def test_a_run_ends_the_same_with_and_without_its_model(h, monkeypatch, stop_clock, ending):  # noqa: F811
    data = snapshot(h)
    evaluate, summarise = cp_sat.evaluate, solver_summary.summarise

    def run():
        update, stages, saved = {}, [], []

        def progress(row):
            stages.append(row['stage'])
            if row['stage'] == 'improving' and ending.startswith('grace_over'):
                update['stop'] = True

        def act(phase):
            if ending == f'stop_in_{phase}':
                update['stop'] = True
            elif ending == f'grace_over_in_{phase}':
                stop_clock[0] += 100
            elif ending == f'cancelled_in_{phase}':
                update['cancel'] = True

        def check(data, **kwargs):
            if stages[-1] != 'validating':
                return evaluate(data, **kwargs)
            act('check')
            found = evaluate(data, **kwargs)
            if ending == 'check_fails':
                shift = next(s for s in data['shifts'] if s['participants'])
                error = {'code': 'TIME_OVERLAP', 'severity': 'error', 'message': 'Overlapping duties', 'rule_id': None,
                         'shift_id': shift['id'], 'person_id': shift['participants'][0]['person_id']}
                found = {**found, 'valid': False, 'error_count': 1, 'findings': [*found['findings'], error]}
            return found

        def summary(*args, **kwargs):
            act('summary')
            return summarise(*args, **kwargs)

        monkeypatch.setattr(cp_sat, 'evaluate', check)
        monkeypatch.setattr(solver_summary, 'summarise', summary)
        result = cp_sat.generate(deepcopy(data), 5, deterministic=True, progress=progress, search_control=lambda: update,
                                 cancelled=lambda: update.get('cancel', False), checkpoint=store_checkpoints(saved),
                                 release_memory=gc.collect)
        return result, stages, plain([{key: value for key, value in state.items() if key != 'prepared'} for state in saved])

    references = held(monkeypatch)
    result, stages, saved = run()
    gc.collect()
    assert references and not any(ref() for ref in references)
    monkeypatch.setattr(cp_sat, '_discard_model', lambda prepared: None)
    kept, kept_stages, kept_saved = run()
    assert (plain(result), stages, saved) == (plain(kept), kept_stages, kept_saved)
    expected = {'cancelled_in_check': 'cancelled', 'cancelled_in_summary': 'cancelled', 'check_fails': 'translation_error'}
    assert result['status'] == expected.get(ending, 'candidate_feasible')
    assert bool(result['additions']) is (ending not in expected)


@pytest.mark.parametrize('killed_in', ['check', 'summary'])
def test_a_run_killed_after_its_model_is_gone_is_taken_up_from_its_checkpoint(h, monkeypatch, killed_in):
    data, saved, stages = snapshot(h), [], []
    whole = cp_sat.generate(deepcopy(data), 5, deterministic=True, checkpoint=store_checkpoints([]))
    owner, name = (cp_sat, 'evaluate') if killed_in == 'check' else (solver_summary, 'summarise')
    original = getattr(owner, name)

    def kill(*args, **kwargs):
        if killed_in == 'summary' or stages[-1] == 'validating':
            raise SystemExit('The worker was killed')
        return original(*args, **kwargs)

    monkeypatch.setattr(cp_sat, 'CHECKPOINT_INTERVAL_SECONDS', 0)
    monkeypatch.setattr(owner, name, kill)
    with pytest.raises(SystemExit):
        cp_sat.generate(deepcopy(data), 5, deterministic=True, progress=lambda row: stages.append(row['stage']),
                        checkpoint=store_checkpoints(saved), release_memory=gc.collect)
    monkeypatch.setattr(owner, name, original)
    assert saved[0]['has_solution'] and saved[0]['checkpoint_assignments']
    resumed = cp_sat.generate(deepcopy(data), 5, deterministic=True, resume_state=saved[0], checkpoint=store_checkpoints([]),
                              release_memory=gc.collect, _recovering_checkpoint=True)
    assert resumed['preparation_reused'] and resumed['status'] == whole['status'] == 'candidate_feasible'
    assert resumed['validation']['valid'] and resumed['score'] == whole['score']
    assert plain(resumed['additions']) == plain(whole['additions'])

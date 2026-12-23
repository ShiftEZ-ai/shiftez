"""The searched model is gone before the final check, and no way a run can end after that notices."""
from copy import deepcopy
import gc
import weakref

import pytest

from packages.domain import cp_sat, solver_summary
from tests.test_generation_stop_grace import stop_clock  # noqa: F401
from tests.test_solver_search_budget import snapshot, store_checkpoints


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
                             checkpoint=store_checkpoints([]),
                             release_memory=lambda: released.append(gc.collect()))
    assert result['status'] == 'candidate_feasible' and result['score_completed']
    assert len(references) > 5 and seen == {'validating': (1, 0), 'summarizing': (1, 0)}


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

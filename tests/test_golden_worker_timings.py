"""Synthetic clock, pages and commit notifications only."""
import logging
from types import SimpleNamespace

from . import golden_worker_timings as timings


def test_first_usable_page_and_its_commit_are_separate(monkeypatch):
    blocked = {'provisional_page': True, 'candidates': [{'status': 'blocked'}]}
    choice = {'provisional_page': True, 'candidates': [{'status': 'available'}]}
    pages = [blocked, choice, choice]
    forwarded, listeners = [], []

    def fill(*, progress):
        for page in pages:
            progress(page)
        return 'final'

    def listen(db, name, callback):
        assert name == 'after_commit'
        listeners.append(callback)

    clock = iter([1.2, 1.3, 1.4, 1.6, 1.9])
    monkeypatch.setattr(timings, 'perf_counter', lambda: next(clock))
    monkeypatch.setattr(timings.staffing, 'fill_options', fill)
    monkeypatch.setattr(timings.worker, '_renew_locked_job', lambda db, claim, job, progress: job.alive)
    monkeypatch.setattr(timings.event, 'listen', listen)
    log = logging.Logger('synthetic', logging.WARNING)
    monkeypatch.setattr(timings.worker, 'log', log)
    fields = {'kind': 'fill_options', 'job_id': 'synthetic'}
    db = SimpleNamespace(in_nested_transaction=lambda: False)
    with timings.observe_worker({'fill_options'}) as marks:
        marks['claim'] = 1.1
        log.info('job_started', extra=fields)
        assert timings.staffing.fill_options(progress=forwarded.append) == 'final'
        assert forwarded == pages
        for alive, stored in [(False, choice), (True, blocked), (True, choice)]:
            job = SimpleNamespace(alive=alive, progress={'result': stored})
            assert timings.worker._renew_locked_job(db, {'id': 'synthetic'}, job, {'result': choice}) is alive
        assert marks['first_usable_progress_commit'] is None
        commit, = listeners
        commit(db)
        commit(db)
        log.info('job_computation_finished', extra=fields)
        log.info('job_finished', extra=fields)
    assert log.level == logging.WARNING and not log.filters
    assert timings.staffing.fill_options is fill
    assert timings.phase_times(marks, 1, 2, .55) == {
        'to_claim': 100, 'to_first_usable_callback': 200, 'to_staffing_return': 300,
        'to_first_usable_progress_commit': 400, 'to_compute_after_join': 600,
        'to_terminal_commit_observed': 900, 'cleanup_after_terminal': 100, 'caller_thread_cpu': 550,
    }


def test_pass_without_pages_or_confirmed_finish_has_no_synthetic_times():
    with timings.observe_worker({'fill_options'}) as marks:
        assert not timings.usable({'provisional_page': False, 'candidates': [{'status': 'available'}]})
    times = timings.phase_times(marks, 1, 2, .2)
    assert times['to_first_usable_callback'] is times['to_first_usable_progress_commit'] is None
    assert times['to_terminal_commit_observed'] is times['cleanup_after_terminal'] is None
    with timings.observe_worker({'validation'}) as validation:
        assert set(validation) == {'claim', 'compute_after_join', 'terminal_commit_observed'}

"""Observations for one controlled Golden clinic worker pass. Keep only timestamps."""
import logging
from contextlib import contextmanager
from threading import get_ident
from time import perf_counter

import pytest
from sqlalchemy import event

from apps.api.services import staffing
from apps.worker import main as worker


def usable(page):
    return page and page.get('provisional_page') and any(row['status'] != 'blocked' for row in page['candidates'])


@contextmanager
def observe_worker(kinds):
    """The caller computes and finishes. A separate lease writer can commit progress even after staffing returns."""
    marks = dict.fromkeys(('claim', 'compute_after_join', 'terminal_commit_observed'))
    caller = get_ident()
    job_id = None
    level, effective = worker.log.level, worker.log.getEffectiveLevel()

    def observe_log(record):
        nonlocal job_id
        if record.thread == caller and getattr(record, 'kind', None) in kinds:
            if record.msg == 'job_started':
                job_id = record.job_id
            elif job_id is not None and getattr(record, 'job_id', None) == job_id:
                if record.msg == 'job_computation_finished':
                    marks['compute_after_join'] = perf_counter()
                elif record.msg == 'job_finished':  # Only emitted after the outer finish transaction commits.
                    marks['terminal_commit_observed'] = perf_counter()
        return record.levelno >= effective

    fill = staffing.fill_options
    renew = worker._renew_locked_job

    def measured_fill(*args, progress=None, **kwargs):
        if get_ident() != caller or progress is None:
            return fill(*args, progress=progress, **kwargs)

        def report(page):
            if marks['first_usable_callback'] is None and usable(page):
                marks['first_usable_callback'] = perf_counter()
            return progress(page)

        result = fill(*args, progress=report, **kwargs)
        marks['staffing_return'] = perf_counter()
        return result

    def committed(db):
        if not db.in_nested_transaction() and marks['first_usable_progress_commit'] is None:
            marks['first_usable_progress_commit'] = perf_counter()

    def measured_renew(db, claim, job, progress):
        alive = renew(db, claim, job, progress)
        # Inspect the normalized value assigned to the row. A refused or rolled-back renewal publishes nothing.
        if (alive and claim['id'] == job_id and marks['first_usable_progress_commit'] is None
                and usable(job.progress.get('result'))):
            event.listen(db, 'after_commit', committed)
        return alive

    with pytest.MonkeyPatch.context() as patch:
        if 'fill_options' in kinds:
            marks.update(first_usable_callback=None, first_usable_progress_commit=None, staffing_return=None)
            patch.setattr(staffing, 'fill_options', measured_fill)
            patch.setattr(worker, '_renew_locked_job', measured_renew)
        worker.log.addFilter(observe_log)
        try:
            worker.log.setLevel(min(logging.INFO, effective))
            yield marks
        finally:
            worker.log.setLevel(level)
            worker.log.removeFilter(observe_log)


def phase_times(marks, started, ended, cpu):
    """All to_* values share the pass start and overlap. Cleanup includes metrics and memory release through return."""
    elapsed = {f'to_{key}': None if at is None else round((at - started) * 1000, 1) for key, at in marks.items()}
    terminal = marks['terminal_commit_observed']
    elapsed['cleanup_after_terminal'] = None if terminal is None else round((ended - terminal) * 1000, 1)
    elapsed['caller_thread_cpu'] = round(cpu * 1000, 1)
    return elapsed

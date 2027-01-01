"""Scheduling usage counts work on this row, independently of lease and solver budgets."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from apps.api.serialization import _finish_record
from apps.api.services import generation_sequence, hand_over
from apps.api.services.generation_resume import requeue_conflicted_generation
from apps.api.services.job_usage import KEY, job_usage, measurement_row, retain_usage
from packages.domain.usage import summarise_usage

CREATED = datetime(2026, 10, 1, tzinfo=UTC)


def run(**fields):
    return SimpleNamespace(**{
        'id': 'a', 'kind': 'generation', 'status': 'succeeded', 'attempts': 1, 'revision': 1,
        'created_at': CREATED, 'started_at': CREATED + timedelta(seconds=7), 'read_metadata': {},
        'search_control': {'spent_seconds': 0}, 'result': None, 'progress': None, 'input_snapshot': {},
        **fields,
    })


def usage(job):
    return job_usage(measurement_row(job))


def reset(job):
    requeue_conflicted_generation(job, {}, {'spent_seconds': 0}, prepared=None, checkpoint=None)


def test_same_job_multiple_phases_keep_known_work_and_first_queue_once():
    job = run(result={'phase_timings': {'request_preparation_seconds': 2, 'preparation_seconds': 3},
                      'search_elapsed_seconds': 17, 'additions': ['private']})
    reset(job)
    assert job.attempts == 1 and job.result is job.started_at is None
    assert (usage(job).queue_seconds, usage(job).preparation_seconds, usage(job).search_seconds) == (7, 5, 17)
    first = job.read_metadata[KEY]
    assert all(type(value) in (float, int, type(None)) for value in first.values())
    assert _finish_record('jobs', {'read_metadata': job.read_metadata}) == {'read_metadata': {}}
    reset(job)
    assert job.read_metadata[KEY] == first
    for attempt in range(2, 15):
        job.attempts, job.status = attempt, 'succeeded'
        job.result = {'phase_timings': {'preparation_seconds': 4}, 'search_elapsed_seconds': 5,
                      'continuation': {'search_seconds': 5, 'total_search_seconds': 17 + 5 * (attempt - 1)}}
        job.progress = {'phase_timings': {'preparation_seconds': 3}, 'search_elapsed_seconds': 4}
        if attempt < 14:
            reset(job)
    assert job.read_metadata[KEY].keys() == first.keys()
    receipt = usage(job)
    assert (receipt.queue_seconds, receipt.preparation_seconds, receipt.search_seconds) == (7, 57, 82)
    counts = summarise_usage([receipt, receipt])
    assert (counts['jobs'], counts['retries']) == (1, 0)


def test_new_job_takes_only_its_own_search_and_preparation():
    earlier = run(result={'search_elapsed_seconds': 50, 'phase_timings': {'preparation_seconds': 1}})
    later = run(id='b', result={'continuation': {'from_job_id': 'a', 'previous_search_seconds': 50,
                                                  'search_seconds': 3, 'total_search_seconds': 53},
                                'phase_timings': {'request_preparation_seconds': 2}})
    total = summarise_usage([usage(earlier), usage(later)])
    assert (total['jobs'], total['retries']) == (2, 0)
    assert (total['preparation_seconds']['total'], total['search_seconds']['total']) == (3, 53)


def handoff(job, base):
    job.read_metadata = hand_over.noted(job, base, worker_id='synthetic', release=None, at=CREATED)
    retain_usage(job, reset=False)


def test_lost_lease_then_orderly_handover_and_reset_preserve_the_real_retry():
    job = run(progress={'phase_timings': {'request_preparation_seconds': 2, 'preparation_seconds': 3},
                        'search_elapsed_seconds': 7}, search_control={'spent_seconds': 8})
    retain_usage(job, reset=False)
    assert usage(job).retry_count == 0
    retain_usage(job, reset=False)
    assert usage(job).preparation_seconds == 5
    job.attempts = 2
    job.progress = {'phase_timings': {'preparation_seconds': 5}, 'search_elapsed_seconds': 10}
    handoff(job, 0)
    assert usage(job).retry_count == 1  # the latest handover has no replacement yet
    job.attempts, job.progress = 3, None
    job.result = {'phase_timings': {'preparation_seconds': 1}, 'search_elapsed_seconds': 12}
    assert (usage(job).preparation_seconds, usage(job).search_seconds, usage(job).retry_count) == (11, 12, 1)
    reset(job)
    job.attempts = 4
    handoff(job, 3)
    job.attempts = 5
    assert usage(job).retry_count == 1
    job.attempts = 6
    job.result = {'search_elapsed_seconds': 9}
    assert (usage(job).retry_count, usage(job).search_seconds) == (2, 21)


def test_sequence_counts_retries_within_each_step_even_after_handovers_fall_out_of_history():
    job = run(kind=generation_sequence.KIND, result={'attempt_base': 0, 'step_index': 0})
    for attempt in range(1, 14):
        job.attempts = attempt
        handoff(job, 0)
    job.attempts = 14
    assert usage(job).retry_count == 0
    job.attempts = 15
    retain_usage(job, reset=True)
    job.result = {'attempt_base': 15, 'step_index': 1}
    assert usage(job).retry_count == 1
    job.attempts = 16
    handoff(job, 15)
    job.attempts = 17
    assert usage(job).retry_count == 1
    job.attempts = 18
    assert usage(job).retry_count == 2


@pytest.mark.parametrize('missing', [None, True, -1, '4', float('inf'), 10**400])
def test_legacy_unmeasured_stays_unknown_before_and_after_reset(missing):
    job = run(read_metadata=None, result={'phase_timings': {'request_preparation_seconds': missing},
                                         'continuation': {'total_search_seconds': 80},
                                         'search_elapsed_seconds': missing})
    reset(job)
    assert usage(job).preparation_seconds is usage(job).search_seconds is None
    job.attempts = 2
    job.result = {'phase_timings': {'preparation_seconds': 0}, 'search_elapsed_seconds': 0}
    assert (usage(job).preparation_seconds, usage(job).search_seconds) == (0, 0)


def test_legacy_phase_and_history_markers_do_not_exempt_real_retries():
    job = run(attempts=5, search_control={'attempts_before_requeue': 3},
              read_metadata={'attempt_history': [{'attempt': 1, 'status': 'handed_over'},
                                                 {'attempt': 3, 'status': 'succeeded'},
                                                 {'attempt': 3, 'status': 'succeeded'}]})
    assert usage(job).retry_count == 2
    job = run(kind=generation_sequence.KIND, attempts=4, result={'attempt_base': 3, 'step_index': 2})
    assert usage(job).retry_count == 1


def test_legacy_retries_do_not_invent_a_first_queue_from_invalid_metadata():
    job = run(attempts=3, search_control={'attempts_before_requeue': True},
              read_metadata={KEY: {'attempt': 4, 'preparation_seconds': 400},
                             'attempt_history': [None, {'attempt': 1, 'started_at': 'bad'},
                                                 {'attempt': True, 'status': 'handed_over'}],
                             hand_over.KEY: {'attempt': 1, 'count': 7}},
              result={'phase_timings': {'preparation_seconds': 4}})
    receipt = usage(job)
    assert (receipt.queue_seconds, receipt.preparation_seconds, receipt.retry_count) == (None, 4, 2)

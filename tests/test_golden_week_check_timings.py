"""Synthetic status reads on the same timeline as the first visible Week check result."""
import pytest

from .test_browser_new_look_budget import validation_response_ms

SAMPLE = {'pending': 100, 'end': 150, 'errors': 3}
DELTA = {'kind': 'complete_check', 'workspace_id': 'draft', 'revision': 2, 'partial': False,
         'stale': False, 'validation': {'error_count': 3}}
DONE = {'id': 'check', 'workspace_id': 'draft', 'kind': 'validation', 'status': 'succeeded', 'delta': DELTA}
RUNNING = {**DONE, 'status': 'running', 'delta': None}


def elapsed(resources, jobs):
    return validation_response_ms(resources, jobs, SAMPLE, 'check', 'draft', 2)


def test_only_the_terminal_read_before_the_visible_result_counts():
    assert elapsed([(50, 80), (90, 110), (120, 134.8), (151, 160)], [RUNNING, RUNNING, DONE, DONE]) == 15.2
    assert elapsed([(120, 150)], [DONE]) == 0


@pytest.mark.parametrize('job', [
    {}, RUNNING, {**DONE, 'status': 'failed'}, {**DONE, 'id': 'other'}, {**DONE, 'kind': 'fill_options'},
    {**DONE, 'workspace_id': 'other'}, {**DONE, 'delta': None}, {**DONE, 'delta': {**DELTA, 'revision': 1}},
    {**DONE, 'delta': {**DELTA, 'partial': True}}, {**DONE, 'delta': {**DELTA, 'stale': True}},
    {**DONE, 'delta': {**DELTA, 'validation': {'error_count': 13}}},
])
def test_unrelated_or_incomplete_checks_have_no_interval(job):
    assert elapsed([(110, 125)], [job]) is None


@pytest.mark.parametrize(('resources', 'jobs'), [
    ([], [DONE]), ([(110, 120)], [RUNNING, DONE]), ([(110, 130), (115, 140)], [RUNNING, DONE]),
    ([(110, 120), (125, 140)], [DONE, DONE]), ([(80, 99)], [DONE]), ([(115, 150.01)], [DONE]),
    ([(130, 120)], [DONE]),
])
def test_ambiguous_or_out_of_window_reads_have_no_interval(resources, jobs):
    assert elapsed(resources, jobs) is None

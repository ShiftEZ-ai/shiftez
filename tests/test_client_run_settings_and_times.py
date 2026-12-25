"""A run says the settings it was accepted with and one clock for its times (issue 4641), from the real compiled client."""
import json
import re

import pytest

from .test_client_sweep_1254_polish import RICH_DOM, _node


def options(client_modules, body, data):
    return _node(RICH_DOM + f"const m=await import({json.dumps((client_modules / 'generation_options.js').as_uri())});"
                 f"const a={json.dumps(data)};" + body)


def test_a_run_says_the_stops_it_was_accepted_with(client_modules):
    own = {'search_minutes': 8, 'stop_without_improvement_seconds': 0, 'on_conflict': 'report'}
    said = options(client_modules, "console.log(JSON.stringify(a.map(m.runStops)));", [
        {'effective_options': own},  # stopping without improvement is off: only the time
        {'effective_options': {**own, 'stop_without_improvement_seconds': 10}},
        {'effective_options': own, 'search_control': {'minutes': 13, 'stop': False}},  # Add time gave it five more
        {'effective_options': None}, {}])  # the basic scheduler has none: nothing is claimed
    assert said == ['after 8 min', 'after 8 min, or 10 s without improvement', 'after 13 min', '', '']


def finished(seconds, waited, attempts=1, continuation=None, **timings):
    whole, rest = divmod(seconds, 60)
    return {'started_at': '2026-10-05T06:00:00Z', 'completed_at': f'2026-10-05T06:{int(whole):02}:{rest:06.3f}Z', 'attempts': attempts,
            **({'continuation': continuation} if continuation else {}),
            'result': {'search_waited_seconds': waited, 'phase_timings': timings}}


def test_preparing_searching_and_final_checks_add_up_to_the_length_of_the_run(client_modules):
    whole = options(client_modules, "console.log(JSON.stringify(a.map(m.runTimes)));", [
        # The first number is what jobTiming says as Scheduling: 5 min 23 s.
        finished(323, 96.4, request_preparation_seconds=20.2, preparation_seconds=87.1, search_seconds=70, validation_seconds=30, summary_seconds=2),
        finished(100, 40, preparation_seconds=20, diagnostic_seconds=15),
        # It continues a run that had searched 60 s: this run's own 40 s are said.
        finished(70, 100, continuation={'previous_search_seconds': 60}, preparation_seconds=5),
        finished(.6, .01, preparation_seconds=.3)])
    assert whole[0] == ['Preparing 1 min 47 s', 'Searching 1 min 36 s', 'Final checks 2 min']
    assert 107 + 96 + 120 == 323
    assert whole[1] == ['Preparing 20 s', 'Searching 40 s', 'Explaining conflicts 15 s', 'Final checks 25 s']
    assert whole[2] == ['Preparing 5 s', 'Searching 40 s', 'Final checks 25 s']
    assert whole[3] == ['Preparing < 1 s', 'Searching < 1 s', 'Final checks < 1 s']


def test_stored_times_that_do_not_fit_the_run_claim_no_sum(client_modules):
    apart = options(client_modules, "console.log(JSON.stringify(a.map(m.runTimes)));", [
        finished(30, 300, preparation_seconds=1, search_seconds=300),
        finished(400, 300, attempts=2, preparation_seconds=1, search_seconds=300, validation_seconds=4)])
    assert apart == [['Preparing assignments 1 s', 'Searching 5 min'], ['Preparing assignments 1 s', 'Searching 5 min', 'Final checks 4 s']]


def running(stage, **progress):
    return {'id': 'j1', 'kind': 'generation', 'status': 'running', 'attempts': 1, 'search_control': {'minutes': 8},
            'effective_options': {'search_minutes': 8, 'stop_without_improvement_seconds': 0},
            'progress': {'stage': stage, 'improvements_found': 1, **progress}}


def test_the_first_schedule_and_the_last_better_one_are_on_the_search_clock(client_modules):
    # The engine: 107 s of preparation, a first schedule 36 s into the search, a better one seen 96 s into it.
    job = running('improving', elapsed_seconds=203, search_started_seconds=107, search_elapsed_seconds=96, search_waited_seconds=96, first_solution_seconds=143)
    said = options(client_modules, "const n=m.generationProgress(a,203);console.log(JSON.stringify("
                   "[n.querySelector('.auto-last').textContent,n.querySelector('.auto-facts').textContent]));", job)
    assert said[0] == 'First schedule after 36 s · last better at 1 min 36 s'
    assert 'Stops after no gain' not in said[1]  # off for this run, whatever the department's default is


@pytest.mark.parametrize('stage', ['scoring', 'validating', 'summarizing', 'ready'])
def test_the_step_after_the_search_has_one_name_and_is_never_ready_while_the_run_goes(client_modules, stage):
    job = running(stage, elapsed_seconds=230, search_elapsed_seconds=96, checks_started_seconds=203)
    line, step, row = options(client_modules, "const n=m.generationProgress(a,230);console.log(JSON.stringify("
                              "[n.querySelector('.auto-stage').textContent,m.LIVE_STEPS[m.liveProgress(a).step-1],m.runStage(a.progress.stage)]));", job)
    assert step == row == 'Checking result'  # the footer's strip and Recent runs
    assert line.startswith('4/5 Checking result · ') and 'Ready' not in line
    assert int(re.search(r'(\d+)%', line)[1]) < 100

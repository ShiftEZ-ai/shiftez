"""The Week save report on a fixed Chromium timeline, independent of the app clock."""
import pytest

from .test_browser_new_look_budget import puts_person, save_timings

SAMPLE = {'start': 100, 'end': 172.8}
SAVE = {'startTime': 102, 'requestStart': 104.2, 'responseStart': 154.5, 'responseEnd': 157}


def test_put_matches_the_selected_shift_and_person_only():
    command = {'kind': 'shift.update', 'payload': {'shift_id': 's', 'participants': [{'person_id': 'p'}]}}
    assert puts_person(command, 's', 'p')
    assert not puts_person(command, 'other', 'p')
    assert not puts_person(command, 's', 'other')
    assert not puts_person({**command, 'kind': 'shift.create'}, 's', 'p')
    assert not puts_person({'kind': 'shift.update', 'payload': {'shift_id': 's'}}, 's', 'p')


def test_save_segments_use_request_start_and_keep_server_costs_separate():
    commands = [{**SAVE, 'startTime': 99}, SAVE, {**SAVE, 'startTime': 180}]
    assert save_timings(SAMPLE, commands, 'app;dur=42.6, db;dur=8.3') == {
        'click_to_request_start_ms': 4.2,
        'request_to_response_start_ms': 50.3,
        'response_transfer_ms': 2.5,
        'response_to_dom_ms': 15.8,
        'server_app_ms': 42.6,
        'server_db_ms': 8.3,
    }


@pytest.mark.parametrize('commands', [
    [], [SAVE, SAVE], [{}, SAVE], [{'startTime': 101}, SAVE], [{'startTime': 101}],
    [{**SAVE, 'requestStart': 0}], [{**SAVE, 'responseStart': 158}], [{**SAVE, 'responseEnd': 172.81}],
])
def test_missing_ambiguous_or_out_of_order_resources_fail_before_rounding(commands):
    with pytest.raises(AssertionError):
        save_timings(SAMPLE, commands, '')


@pytest.mark.parametrize('header', ['', 'app;dur=12.3', 'app;dur=12.3, db;dur=0.0, db;dur=1.0'])
def test_unavailable_server_timings_are_omitted_without_losing_real_zeroes(header):
    metrics = save_timings(SAMPLE, [{**SAVE, 'responseEnd': 154.5}], header)
    assert metrics['response_transfer_ms'] == 0
    assert 'server_app_ms' not in metrics and 'server_db_ms' not in metrics

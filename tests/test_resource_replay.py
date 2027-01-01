"""Opening and resource checks replay for an unchanged duty only while no resource pool links duties."""
from copy import deepcopy
from datetime import timedelta
from unittest.mock import patch

import pytest

from packages.domain import resources
from packages.domain.time import aware
from packages.domain.validation import room_areas, valid_dates


def source(*, pools):
    calendar = {'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': {
        'timezone': 'UTC', 'overrides': [], 'week': [{'weekday': day, 'windows': [{'start_time': '09:00', 'end_time': '17:00'}]}
                                                    for day in range(5)]}}
    shifts = [{'id': sid, 'start': f'2026-10-0{day}T08:00:00+00:00', 'end': f'2026-10-0{day}T12:00:00+00:00',
               'service_ids': [], 'location_id': 'room', 'type_snapshot': {'definition': {'resources': [
                   {'resource_pool_id': 'pool', 'units': 1, 'from_minute': 0}]}}}
              for sid, day in (('a', 5), ('b', 5))]
    return {'organisation': {'timezone': 'UTC'}, 'services': {}, 'date_sets': {},
            'locations': {'room': {'id': 'room', 'name': 'Synthetic room', 'calendar_id': 'hours'}},
            'operating_calendars': {'hours': calendar},
            'resource_pools': {'pool': {'name': 'Synthetic pool', 'capacity': 1}} if pools else {}, 'shifts': shifts}


def findings(data, replay, *, may_reserve=lambda shift: True):
    result = []
    shifts = data['shifts']
    resources.evaluate_resources(data, {s['id']: s['type_snapshot']['definition'] for s in shifts}, shifts,
                                 {s['id'] for s in shifts},
                                 lambda code, message, sid, **detail: result.append((code, sid, detail.get('a'))),
                                 lambda source, location: [location], lambda *args: True,
                                 may_reserve=may_reserve, replay=replay)
    return result


def test_unpooled_duties_replay_their_opening_findings_without_rechecking(monkeypatch):
    data = source(pools=False)
    replay = {}
    fresh = findings(data, None)
    assert {code for code, _, _ in fresh} >= {'CALENDAR_CLOSED', 'RESOURCE_UNKNOWN'}
    assert findings(data, replay) == fresh
    monkeypatch.setattr(resources, 'check_calendar', lambda *args: pytest.fail('replayed duty was rechecked'))
    assert findings(data, replay) == fresh


@pytest.mark.parametrize('edit', ['start', 'location', 'object'])
def test_an_edited_duty_never_replays_stale_opening_findings(edit):
    data = source(pools=False)
    replay = {}
    findings(data, replay)
    first = data['shifts'][0]
    if edit == 'start':
        first['start'] = '2026-10-05T09:00:00+00:00'  # in place, inside opening hours
    elif edit == 'location':
        data['locations']['open'] = {'id': 'open', 'name': 'Synthetic open room'}
        first['location_id'] = 'open'
    else:
        data['shifts'] = [{**first, 'start': '2026-10-05T09:00:00+00:00'}, *data['shifts'][1:]]
    assert findings(data, replay) == findings(data, None)


def test_a_configured_pool_keeps_every_duty_counted_and_never_replays():
    data = source(pools=True)
    replay = {}
    fresh = findings(data, None)
    assert any(code == 'POOLED_RESOURCE_CAPACITY' for code, _, _ in fresh)
    assert findings(data, replay) == fresh
    assert replay == {}
    assert findings(data, replay) == fresh


def opening_findings(data, focus):
    rows = []
    shifts = data['shifts']
    resources.evaluate_resources(data, {s['id']: s['type_snapshot']['definition'] for s in shifts}, shifts, focus,
                                 lambda code, msg, sid, **detail: rows.append((code, msg, sid, detail)),
                                 room_areas, valid_dates)
    return rows


@pytest.mark.parametrize('partial', [False, True])
def test_shared_calendar_keeps_ordered_owner_details_and_counts_every_reservation(partial):
    data = source(pools=True)
    data['services'] = {key: {'calendar_id': 'hours'} for key in ('first', 'second')}
    data['locations']['room']['parent_id'] = 'site'
    data['locations']['site'] = {'name': 'Synthetic site', 'calendar_id': 'hours'}
    data['resource_pools']['pool']['calendar_id'] = 'hours'
    for shift in data['shifts']:
        shift['service_ids'] = list(data['services'])
    data['operating_calendars']['hours']['definition']['overrides'] = [
        {'on': '2026-10-05', 'label': 'Maintenance', 'windows': []}]
    first = data['shifts'][0]
    a, b = aware(first['start']), aware(first['end'])
    pool_start, pool_end = a, b
    focus = ('a', 'b')
    if partial:
        # The other duty still consumes capacity outside the focus.
        first['type_snapshot']['definition']['resources'][0].update(from_minute=30, to_minute=90)
        pool_start, pool_end = a + timedelta(minutes=30), a + timedelta(minutes=90)
        focus = ('a',)
    before = deepcopy(data)
    with patch.object(resources, '_calendar_gaps', wraps=resources._calendar_gaps) as gaps:
        rows = opening_findings(data, set(focus))
    assert data == before
    generic = 'The required interval is outside configured opening windows'
    explanation = {'display': {'closed_days': ['2026-10-05']}}
    expected = [
        ('CALENDAR_CLOSED', message, sid, dict(a=lo, b=hi, extra={**owner, 'calendar_id': 'hours'}, explanation=why))
        for sid in focus for owner, message, why, lo, hi in (
            ({'service_id': 'first'}, generic, None, a, b),
            ({'service_id': 'second'}, generic, None, a, b),
            ({'location_id': 'room'}, '“Synthetic room” is closed for “Maintenance”.', explanation, a, b),
            ({'location_id': 'site'}, '“Synthetic site” is closed for “Maintenance”.', explanation, a, b),
            ({'resource_pool_id': 'pool'}, generic, None, pool_start, pool_end))]
    expected.extend(('POOLED_RESOURCE_CAPACITY', 'Concurrent required units exceed the resource pool capacity',
                     sid, dict(a=pool_start, b=pool_end,
                               extra={'resource_pool_id': 'pool', 'required_units': 2, 'capacity': 1}))
                    for sid in focus)
    assert rows == expected
    # With and without location evidence, plus the distinct pool interval when present.
    assert gaps.call_count == (3 if partial else 2)


def test_captured_current_and_preview_openings_are_independent():
    data = source(pools=True)
    definition = data['operating_calendars']['hours']['definition']
    definition['date_set_rules'] = [{'date_set_id': 'days', 'windows': []}]
    data['date_sets']['days'] = {'name': 'Captured', 'entries': [
        {'id': 'day', 'name': 'Closure', 'repeat': 'once', 'first_day': '2026-10-05', 'last_day': '2026-10-05'}]}
    data['_date_set_cache'] = resources.prepare_date_sets(data)
    live = {**data, 'date_sets': {'days': {**data['date_sets']['days'], 'name': 'Current'}}}
    live.pop('_date_set_cache')
    data['_current_openings'] = live
    before = deepcopy(data)
    assert [msg for code, msg, _, _ in opening_findings(data, {'a'}) if code == 'CALENDAR_CLOSED'] == [
        '“Synthetic room” is closed for “Captured”.', '“Synthetic room” is closed for “Current”.']
    assert data == before
    data['_preview_openings'] = {**live, 'date_sets': {}}
    assert [msg for code, msg, _, _ in opening_findings(data, {'a'}) if code == 'CALENDAR_CLOSED'] == [
        'The required interval is outside configured opening windows']


@pytest.mark.parametrize('day', ['2026-03-29', '2026-10-25'])
def test_unresolved_opening_boundaries_are_rechecked_for_each_duty(day):
    data = source(pools=False)
    for shift in data['shifts']:
        shift.update(start=day + 'T00:00:00Z', end=day + 'T04:00:00Z')
    data['operating_calendars']['hours']['definition'].update(timezone='Europe/London', overrides=[
        {'on': day, 'windows': [{'start_time': '01:30', 'end_time': '04:00'}]}])
    with patch.object(resources, '_calendar_gaps', wraps=resources._calendar_gaps) as gaps:
        rows = findings(data, None, may_reserve=lambda _: False)
    assert rows == [('CALENDAR_TIME_UNRESOLVED', sid, aware(day + 'T00:00:00Z')) for sid in ('a', 'b')]
    assert gaps.call_count == 2


def test_indexed_override_misses_never_rescan_the_calendar():
    class Overrides(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    calendar = source(pools=False)['operating_calendars']['hours']
    overrides = Overrides([{'on': '2026-10-06', 'windows': []}])
    calendar['definition'].update(overrides=overrides, date_set_rules=[{'date_set_id': 'days', 'windows': []}])
    a, b = aware('2026-10-05T09:00:00Z'), aware('2026-10-06T11:00:00Z')
    assert resources.closed_intervals(calendar, a, b) == [(aware('2026-10-05T17:00:00Z'), b)]
    assert resources.date_set_closes(calendar, a, b)
    assert overrides.scans == 2  # Each independent evaluation builds its index once.

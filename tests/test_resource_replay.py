"""Opening and resource checks replay for an unchanged duty only while no resource pool links duties."""
import pytest

from packages.domain import resources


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

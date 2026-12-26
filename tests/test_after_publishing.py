"""Something changes after a rota was published. What the duty itself needs, its room and pool like its people, is read as it is
today by every fresh read; a rule that counts duties in an area keeps the rooms as they were published (#4843)."""
from datetime import date

import pytest

from .clock_support import freeze_clock
from .test_cover_lead_alerts import record_absence
from .test_duty_type_reads_today import DAYS, SEAT, alerted, errors_everywhere
from .test_resources_calendars import calendar, update
from .test_todays_lists import room
from .test_todays_lists_published import publication, publish
from packages.domain.time import aware

START, END = DAYS[0]
WEEK = [{'weekday': day, 'windows': [{'start_time': '00:00', 'end_time': '23:59'}]} for day in range(7)]


def area(h, name, **value):
    return h.configure('locations', {'name': name, 'location_type_id': room(h)['location_type_id'], 'starts_on': '2020-01-01',
                                     'capacity': 50, **value})['record']['id']


def move(h, parent):
    update(h, 'locations', room(h), parent_id=parent)


def into(h, **value):
    """The room moves into an area that is newer than the rota."""
    ward = area(h, 'Synthetic ward', **value)
    move(h, ward)
    return ward


def closure(h, place):
    h.command('coordinator', 'closure.create', {'location_id': place, 'start': START, 'end': END, 'reason': 'Synthetic closure'})


def out_of_use(h, place):
    """The catalogue refuses to end a place with published duties around it; an import or an older release can have."""
    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Location, place)
        row.ends_on, row.revision = date(2026, 10, 2), row.revision + 1
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1


def world(h, what):
    """What the duty asks for, and the change that comes after publishing."""
    if what == 'the room gets another kind':
        other = h.configure('location_types', {'name': 'Synthetic other kind', 'starts_on': '2020-01-01'})['record']['id']
        return {'allowed_location_type_ids': [room(h)['location_type_id']]}, lambda: update(h, 'locations', room(h), location_type_id=other)
    if 'the pool' in what:
        wing, other = area(h, 'Synthetic wing'), area(h, 'Synthetic other wing')
        move(h, wing)
        pool = h.configure('resource_pools', {'name': 'Synthetic pool', 'capacity': 2, 'starts_on': '2020-01-01', 'location_id': wing})['record']
        return {'resources': [{'resource_pool_id': pool['id'], 'units': 1}]}, (
            lambda: update(h, 'resource_pools', pool, location_id=other) if what == 'the pool moves' else move(h, other))
    if what == 'the hours of the room':
        hours = calendar(h, name='Synthetic hours', week=WEEK)
        update(h, 'locations', room(h), calendar_id=hours['id'])
        return {}, lambda: update(h, 'operating_calendars', hours, definition={**hours['definition'], 'week': []})
    if what == 'the room leaves an area that closes':
        ward, other = area(h, 'Synthetic ward'), area(h, 'Synthetic other ward')
        move(h, ward)
        return {}, lambda: (move(h, other), closure(h, ward), out_of_use(h, ward))
    return {}, {'the room closes': lambda: closure(h, h.seed['locations'][0]),
                'leave': lambda: record_absence(h, START, END),
                'into an area that is open': lambda: into(h),
                'into an area without hours': lambda: into(h, calendar_id=calendar(h, name='Synthetic closed', week=[])['id']),
                'into an area that is closed': lambda: closure(h, into(h)),
                'into an area out of use': lambda: out_of_use(h, into(h))}[what]


# What the fresh reads name, and what the coordinators are told.
CHANGES = {'the room gets another kind': ('LOCATION_TYPE', 'room'),
           'the room leaves the area of the pool': ('RESOURCE_LOCATION', 'room'),
           'the pool moves': ('RESOURCE_LOCATION', 'room'),
           'the hours of the room': ('CALENDAR_CLOSED', 'closed'),
           'the room closes': ('LOCATION_CLOSED', 'closed'),
           'leave': ('UNAVAILABLE', 'cover'),
           'into an area that is open': (None, None),
           'into an area without hours': ('CALENDAR_CLOSED', 'closed'),
           'into an area that is closed': ('LOCATION_CLOSED', 'closed'),
           'into an area out of use': ('LOCATION_INACTIVE', 'closed'),
           'the room leaves an area that closes': (None, None)}


def says(h, made):
    """The errors that each read of the published rota names, and what the coordinators would be told."""
    found = errors_everywhere(h, h.detail(made)['workspace'])
    return {'stored check': found['stored'], 'fresh check': found[False], 'check for today': found[True],
            'fix list': found['fix list'], 'coverage page': found['coverage page'], 'alert': sorted(alerted(h, made))}


def published(h, monkeypatch, what):
    freeze_clock(monkeypatch, lambda: aware('2026-10-01T10:00:00Z'))
    part, change = world(h, what)
    typ = h.configure('assignment_types', {'name': 'Synthetic clinic duty', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': 960, **SEAT, **part}})['record']['id']
    made = h.workspace('Synthetic rota', '2026-10-04', '2026-10-18')
    return publish(h, h.shift(made, START, END, typ=typ, people=[h.seed['people'][0]])['workspace']), change


@pytest.mark.parametrize('what', CHANGES)
def test_every_fresh_read_names_what_a_published_duty_lacks_today(h, monkeypatch, what):
    made, change = published(h, monkeypatch, what)
    first = says(h, made)
    assert not any(first.values()), first
    kept, (code, alert) = publication(h, made), CHANGES[what]
    change()
    after = says(h, made)
    named = [code] if code else []
    fresh = ['COVERAGE_GAP', *named] if what == 'leave' else named  # the Fix list names the person on leave, not also the open place
    assert after == {'stored check': [], 'fresh check': fresh, 'check for today': fresh, 'fix list': named, 'coverage page': fresh,
                     'alert': [alert] if alert else []}, after
    assert publication(h, made) == kept

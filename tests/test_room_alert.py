"""The room of a published duty no longer suits it: the live coverage says so and the coordinators are told, once (#5102)."""
from datetime import timedelta

import pytest

from apps.worker import main as worker
from packages.domain.time import aware
from .test_cover_lead_alerts import cover_notes, record_absence, reopen
from .clock_support import freeze_clock
from .test_duty_type_reads_today import DAYS, SEAT, alerted, entry_of, errors_everywhere
from .test_todays_lists import room, rule_for
from .test_todays_lists_published import LIMITS, publish

START, END = DAYS[0]
TITLE = 'Synthetic clinic duty no longer fits its room.'


def moved(h, ident, parent):
    now = next(row for row in h.get('admin', '/api/catalogues?include=locations')['locations'] if row['id'] == ident)
    fields = ('name', 'location_type_id', 'calendar_id', 'capacity', 'short_code', 'starts_on', 'ends_on')
    h.configure('locations', {**{key: now[key] for key in fields if key in now}, 'parent_id': parent}, ident, now['revision'])


def area(h, name, parent=None):
    return h.configure('locations', {'name': name, 'location_type_id': room(h)['location_type_id'], 'starts_on': '2020-01-01', 'capacity': 50,
                                     **({'parent_id': parent} if parent else {})})['record']['id']


def duty(h, part, days=DAYS[:1]):
    """A published rota whose duties ask for `part`."""
    typ = h.configure('assignment_types', {'name': 'Synthetic clinic duty', 'starts_on': '2020-01-01', 'definition': {
        'maximum_duration_minutes': 960, **SEAT, **part}})['record']['id']
    made = h.workspace('Synthetic rota', '2026-10-04', '2026-10-18')
    for start, end in days:
        made = h.shift(made, start, end, typ=typ, people=[h.seed['people'][0]])['workspace']
    return publish(h, made)


def suited(h):
    """A published duty in a room of the kind it asks for, and the changes of that room to another kind and back."""
    kind, leave, join = entry_of(h, 'room type')
    return duty(h, {'allowed_location_type_ids': [kind]}), leave, join


def told(h, monkeypatch, hours):
    """What stands in the coordinator's Inbox after the check that many hours before the duty."""
    freeze_clock(monkeypatch, lambda: aware(START) - timedelta(hours=hours))
    reopen(h, 'admin', 'coordinator', 'approver')  # days have passed: they sign in again
    worker.dispatch_pending(h.app.state.engine)
    return [(note['title'], note['link']['duty_date']) for note in cover_notes(h)]


@pytest.fixture
def early(monkeypatch):
    freeze_clock(monkeypatch, lambda: aware('2026-10-01T10:00:00Z'))


def test_the_coordinators_are_told_once_that_a_duty_no_longer_fits_its_room(h, early, monkeypatch):
    made, leave, join = suited(h)
    leave()
    assert alerted(h, made) == {'room'}
    assert told(h, monkeypatch, 24) == [(TITLE, '2026-10-05')]
    join(), leave()  # the room changes again before the next lead time
    assert told(h, monkeypatch, 2) == [(TITLE, '2026-10-05')]


def test_a_room_that_suits_the_duty_again_is_not_named(h, early, monkeypatch):
    made, leave, join = suited(h)
    leave(), join()
    assert alerted(h, made) == set() and told(h, monkeypatch, 24) == []


@pytest.mark.parametrize('closed', ['the room', 'the area above'])
@pytest.mark.parametrize('how', ['for these hours', 'no longer in use'])
def test_the_coordinators_are_told_that_the_room_of_a_duty_is_closed(h, early, monkeypatch, closed, how):
    from datetime import date
    from apps.api import models as m
    from apps.api.db import transaction
    ward = area(h, 'Synthetic ward')
    moved(h, h.seed['locations'][0], ward)
    made = duty(h, {})
    assert alerted(h, made) == set()
    place = h.seed['locations'][0] if closed == 'the room' else ward
    if how == 'for these hours':
        h.command('coordinator', 'closure.create', {'location_id': place, 'start': START, 'end': END, 'reason': 'Synthetic closure'})
    else:  # the catalogue refuses to end a place with published duties; an import or an older release can have
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.Location, place)
            row.ends_on, row.revision = date(2026, 10, 2), row.revision + 1
            db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    assert alerted(h, made) == {'closed'}
    assert told(h, monkeypatch, 24) == told(h, monkeypatch, 2) == [('Synthetic clinic duty: its room is closed.', '2026-10-05')]


def test_a_duty_without_cover_is_named_for_its_cover_also_after_its_room(h, early, monkeypatch):
    made, leave, _ = suited(h)
    leave()
    assert told(h, monkeypatch, 24) == [(TITLE, '2026-10-05')]
    record_absence(h, START, END)
    assert alerted(h, made) == {'cover'}
    assert sorted(title for title, _ in told(h, monkeypatch, 2)) == ['Synthetic clinic duty needs cover', TITLE]


@pytest.mark.parametrize('moves', ['the room', 'the area above'])
def test_a_pool_limited_to_an_area_follows_every_area_above_the_room(h, early, moves):
    wing, other = area(h, 'Synthetic wing'), area(h, 'Synthetic other wing')
    ward = area(h, 'Synthetic ward', wing)
    moved(h, h.seed['locations'][0], ward)
    pool = h.configure('resource_pools', {'name': 'Synthetic pool', 'capacity': 2, 'starts_on': '2020-01-01', 'location_id': wing})['record']['id']
    made = duty(h, {'resources': [{'resource_pool_id': pool, 'units': 1}]})
    assert not any(errors_everywhere(h, made).values()) and alerted(h, made) == set()
    moved(h, *((h.seed['locations'][0], other) if moves == 'the room' else (ward, other)))
    after = errors_everywhere(h, h.detail(made)['workspace'])
    assert {name for name, found in after.items() if found} == {False, True, 'coverage page', 'fix list'}, after
    assert after[True] == after['coverage page'] == ['RESOURCE_LOCATION'] and alerted(h, made) == {'room'}


@pytest.mark.parametrize('moves', ['the room', 'the area above'])
def test_a_limit_in_an_area_follows_every_area_above_the_room(h, early, moves):
    """The live coverage names the limit. No alert: the room suits each duty, and a limit of a person is no shortage."""
    wing, other = area(h, 'Synthetic wing'), area(h, 'Synthetic other wing')
    ward = area(h, 'Synthetic ward', other)
    moved(h, h.seed['locations'][0], ward)
    rule_for(h, LIMITS['duties'], {'conditions': {'match': 'all', 'conditions': [{'field': 'location_ids', 'op': 'any', 'values': [wing]}]}})
    made = duty(h, {}, DAYS)
    assert not any(errors_everywhere(h, made).values())
    moved(h, *((h.seed['locations'][0], wing) if moves == 'the room' else (ward, wing)))
    after = errors_everywhere(h, h.detail(made)['workspace'])
    assert {name for name, found in after.items() if found} == {True, 'coverage page'}, after  # a rule keeps the rooms as published (#4843)
    assert after[True] == after['coverage page'] == ['MAX_DUTIES'] and alerted(h, made) == set()


def test_a_publication_without_rows_of_its_places_is_read_as_before():
    from apps.api.publication_rules import bind_issued_places
    kinds = {'new': {'id': 'new'}, 'old': {'id': 'old'}}
    today = {'workspace': {'department_id': 'one'}, 'location_types': kinds,
             'locations': {'room': {'id': 'room', 'department_id': 'one', 'name': 'Synthetic new name', 'location_type_id': 'new', 'parent_id': 'ward'},
                           'ward': {'id': 'ward', 'department_id': 'one', 'parent_id': None}},
             'resource_pools': {'pool': {'id': 'pool', 'department_id': 'one', 'capacity': 3, 'location_id': 'ward'}}}
    for issued in ({}, {'locations': None, 'resource_pools': None}, {'locations': {'gone': {'parent_id': None}}}):
        read = dict(today)
        bind_issued_places(read, issued, today)
        assert read == today
    # The rules read the rows as published; the duty's own needs are read from what moved.
    read = {**today, 'locations': {'room': today['locations']['room']}}  # the draft did not know the area
    bind_issued_places(read, {'locations': {'room': {'name': 'Synthetic old name', 'location_type_id': 'old', 'parent_id': 'wing', 'capacity': 1}},
                              'resource_pools': {'pool': {'capacity': 1, 'location_id': None}}}, today)
    assert read['locations'] == {**today['locations'], 'room': {**today['locations']['room'], 'location_type_id': 'old', 'parent_id': 'wing'}}
    assert read['resource_pools'] == {'pool': {**today['resource_pools']['pool'], 'location_id': None}}
    assert read['_duty_places'] == {'rooms': {'room': {'kind': 'new', 'areas': ['room', 'ward']}}, 'pools': {'pool': 'ward'}, 'kinds': {}, 'published': True}
    assert today['locations']['room']['location_type_id'] == 'new'  # the caller's rows stay as they are

"""Copied sessions keep their times on the wall when the copy crosses a clock change ("Copy sessions to…" and "Copy a
previous rota"). Hours and rest stay real time. What cannot be copied is named with its reason; the others are copied."""
import uuid
from datetime import date, timedelta

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.participation import on_another_day
from packages.domain.time import aware, duration_hours, merge_intervals, repeated_ends, same_clock, zone_info
from .test_series_reconciliation import REASON, materialise, template

NEW_YORK, CAIRO, HAVANA, NO_CHANGES = 'America/New_York', 'Africa/Cairo', 'America/Havana', 'Etc/GMT-2'
SKIPPED = 'Its times do not fit the new day, because the clocks change'


@pytest.mark.parametrize('zone,stamp,copied', [
    (NEW_YORK, '2027-03-10T08:00:00-05:00', '2027-03-17T08:00:00-04:00'),
    (NEW_YORK, '2027-11-03T08:00:00-04:00', '2027-11-10T08:00:00-05:00'),
    (NEW_YORK, '2027-03-07T02:30:00-05:00', '2027-03-14T03:00:00-04:00'),  # 02:30 does not exist
    (NEW_YORK, '2027-10-31T01:30:00-04:00', '2027-11-07T01:30:00-04:00'),  # comes twice: the first
    (NEW_YORK, '2027-11-07T01:30:00-05:00', '2027-11-14T01:30:00-05:00'),  # from the second of the two
    (CAIRO, '2027-04-23T00:00:00+02:00', '2027-04-30T01:00:00+03:00'),  # midnight does not exist
    (HAVANA, '2025-10-26T00:00:00-04:00', '2025-11-02T00:00:00-04:00'),  # midnight comes twice: the first
    (NO_CHANGES, '2027-03-24T08:15:30+02:00', '2027-03-31T08:15:30+02:00')])
def test_the_same_time_on_another_day(zone, stamp, copied):
    assert same_clock(stamp, 7, zone) == aware(copied)
    assert same_clock(stamp, 0, zone) == aware(stamp)


@pytest.mark.parametrize('start,end,copied', [
    # On 30 April 2027 Cairo's day begins at 01:00: until midnight, the whole day, and the night after midnight.
    ('2027-04-29T18:00:00+02:00', '2027-04-30T01:00:00+03:00', ('2027-05-06T18:00:00+03:00', '2027-05-07T00:00:00+03:00')),
    ('2027-04-30T01:00:00+03:00', '2027-05-01T00:00:00+03:00', ('2027-05-07T00:00:00+03:00', '2027-05-08T00:00:00+03:00')),
    ('2027-04-30T01:00:00+03:00', '2027-04-30T06:00:00+03:00', ('2027-05-07T00:00:00+03:00', '2027-05-07T06:00:00+03:00'))])
def test_a_skipped_midnight_is_midnight_again_a_week_later(start, end, copied):
    row = on_another_day({'start': start, 'end': end, 'participants': [{'start': start, 'end': end, 'segments': []}]}, 7, CAIRO)
    [person] = row['participants']
    assert (row['start'], row['end']) == (person['start'], person['end']) == tuple(aware(stamp) for stamp in copied)


@pytest.mark.parametrize('zone,stamp,told', [
    (NEW_YORK, '2027-11-07T01:30:00-04:00', [{'date': '2027-11-07', 'time': '01:30'}]),
    (NEW_YORK, '2027-11-07T01:30:00-05:00', []),  # the second: somebody chose it
    (NEW_YORK, '2027-11-07T02:00:00-05:00', []), (NEW_YORK, '2027-11-14T01:30:00-05:00', []),
    (NEW_YORK, '2027-03-14T03:00:00-04:00', []),  # the first time after the hour that is skipped
    (HAVANA, '2025-11-02T00:00:00-04:00', [{'date': '2025-11-02', 'time': '00:00'}]),
    (NO_CHANGES, '2027-11-07T01:30:00+02:00', [])])
def test_only_the_first_of_a_time_that_comes_twice_is_told(zone, stamp, told):
    assert repeated_ends(zone, stamp) == told


def in_zone(h, zone):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = zone


def wall(row, zone):
    start, end = (aware(row[key]).astimezone(zone_info(zone)) for key in ('start', 'end'))
    return f'{start:%m-%d %H:%M} to {end:%m-%d %H:%M}'


def walls(h, w, zone):
    return [wall(row, zone) for row in h.detail(w)['shifts']]


def session(h, w, start, end, people=(), **options):
    return h.shift(w, start, end, people=list(people), **options)['workspace']


def duty(h, name='Long duty', **definition):
    return h.configure('assignment_types', {'name': name, 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 0}], **definition}})['record']['id']


def copy_command(h, w, days, rows=None):
    return {'kind': 'shift.copy', 'expected_revision': w['revision'], 'payload': {'workspace_id': w['id'],
        'shift_ids': [row['id'] for row in rows or h.detail(w)['shifts']], 'offset_days': days, 'reason': REASON}}


def copy_sessions(h, w, days, rows=None, **options):
    body = copy_command(h, w, days, rows)
    return h.command('coordinator', body['kind'], body['payload'], revision=body['expected_revision'], **options)


def copy_rota(h, w, starts_on, ends_on, *, people=True, status=200):
    return h.command('coordinator', 'workspace.create', {'name': 'Copy of the rota before', 'starts_on': starts_on,
        'ends_on': ends_on, 'source_workspace_id': w['id'], 'source_revision': w['revision'], 'copy_people': people}, status=status)


# Zone, first day of the source week, first day of the target week, UTC offset of the source, real hours of the copied night
# from Saturday 20:00 to Sunday 06:00.
WEEKS = [pytest.param(NEW_YORK, '2027-03-01', '2027-03-08', '-05:00', 9, id='spring'),
         pytest.param(NEW_YORK, '2027-10-25', '2027-11-01', '-04:00', 11, id='autumn'),
         pytest.param(NO_CHANGES, '2027-03-01', '2027-03-08', '+02:00', 10, id='no-changes')]


def night_and_day(h, w, first, offset, typ):
    """A night across the Sunday on which the clocks change a week later, and the day after it."""
    day = lambda n: str(date.fromisoformat(first) + timedelta(days=n))
    w = session(h, w, f'{day(5)}T20:00:00{offset}', f'{day(6)}T06:00:00{offset}', [h.seed['people'][0]], typ=typ)
    return session(h, w, f'{day(0)}T08:00:00{offset}', f'{day(0)}T12:00:00{offset}', [h.seed['people'][0]]), day


@pytest.mark.parametrize('zone,first,next_week,offset,hours', WEEKS)
@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_week_is_copied_with_its_times_on_the_wall_and_its_real_hours(h, way, zone, first, next_week, offset, hours):
    in_zone(h, zone)
    typ = duty(h, maximum_duration_minutes=840)
    w, day = night_and_day(h, h.workspace(start=first, end=next_week if way == 'rota' else '2027-03-15' if first < '2027-04' else '2027-11-08'),
                           first, offset, typ)
    before = h.detail(w)['shifts']
    if way == 'sessions':
        made = copy_sessions(h, w, 7)
        assert made['left_out'] == []
        copied = [row for row in h.detail(w)['shifts'] if row not in before]
    else:
        made = copy_rota(h, w, next_week, day(14))
        assert (made['setup'], made['left_out']) == ({'created': 2, 'skipped': 0}, [])
        copied = h.detail(made['workspace'])['shifts']
        assert h.detail(w)['shifts'] == before
    assert 'repeated_times' not in made  # no start or end is on a time that comes twice
    short = lambda n: day(n)[5:]
    assert sorted(wall(row, zone) for row in copied) == [f'{short(7)} 08:00 to {short(7)} 12:00', f'{short(12)} 20:00 to {short(13)} 06:00']
    night = max(copied, key=lambda row: row['start'])
    [person] = night['participants']
    assert duration_hours(person['start'], person['end']) == duration_hours(night['start'], night['end']) == hours


# Sunday's sessions a week before the clocks go back, as times on the wall, and the real moments of their copies.
FIRST, FIVE = '2027-11-07T01:{}:00-04:00', '2027-11-07T05:00:00-05:00'
BACK_TO_BACK = [pytest.param([('00:00', '01:30'), ('01:30', '05:00')], [('2027-11-07T00:00:00-04:00', FIRST.format('30')), (FIRST.format('30'), FIVE)],
                             id='meet-in-the-repeated-hour'),
                pytest.param([('00:00', '01:15'), ('01:15', '01:45'), ('01:45', '05:00')],
                             [('2027-11-07T00:00:00-04:00', FIRST.format('15')), (FIRST.format('15'), FIRST.format('45')), (FIRST.format('45'), FIVE)],
                             id='one-wholly-inside-the-repeated-hour')]


@pytest.mark.parametrize('way', ['sessions', 'rota'])
@pytest.mark.parametrize('people', [1, 2])
@pytest.mark.parametrize('clocks,copies', BACK_TO_BACK)
def test_sessions_without_a_gap_have_neither_an_overlap_nor_a_gap_after_the_copy(h, clocks, copies, people, way):
    """One person on all of them is not booked twice; two people in turn leave no moment without anyone."""
    in_zone(h, NEW_YORK)
    typ = duty(h, 'Short duty')
    w = h.workspace(start='2027-10-31', end='2027-11-07' if way == 'rota' else '2027-11-14')
    for n, (start, end) in enumerate(clocks):
        w = session(h, w, f'2027-10-31T{start}:00-04:00', f'2027-10-31T{end}:00-04:00', [h.seed['people'][n % people]], typ=typ)
    before = h.detail(w)['shifts']
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-11-07', '2027-11-14')
    assert saved['left_out'] == []
    detail = h.detail(saved['workspace'])
    rows = sorted((row for row in detail['shifts'] if row not in before), key=lambda row: aware(row['start']))
    spans = [tuple(aware(person[key]) for key in ('start', 'end')) for row in rows for person in row['participants']]
    assert spans == [tuple(map(aware, span)) for span in copies]
    assert merge_intervals(spans) == [(aware(copies[0][0]), aware(copies[-1][1]))]
    # Where two of them meet in the repeated hour, both are told: the end of one and the start of the next.
    ends = [clock for pair in clocks for clock in pair if clock.startswith('01:')]
    assert sorted(row['time'] for row in saved['repeated_times']) == sorted(ends)
    assert 'TIME_OVERLAP' not in {f['code'] for f in detail['workspace']['validation']['findings']}


def test_a_night_that_ends_in_the_repeated_hour_ends_at_the_first(h):
    in_zone(h, NEW_YORK)
    w = session(h, h.workspace(start='2027-10-25', end='2027-11-15'), '2027-10-30T22:00:00-04:00', '2027-10-31T01:30:00-04:00')
    copy_sessions(h, w, 7)
    night = h.detail(w)['shifts'][1]
    assert (aware(night['start']), aware(night['end'])) == (aware('2027-11-06T22:00:00-04:00'), aware('2027-11-07T01:30:00-04:00'))
    assert duration_hours(night['start'], night['end']) == 3.5


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_the_planner_is_told_where_the_first_of_two_times_was_taken(h, way):
    """Two nights end at 01:30 on the Sunday on which 01:30 comes twice; a day session beside them is not named."""
    in_zone(h, NEW_YORK)
    typ = duty(h, 'Night')
    w = h.workspace(start='2027-10-25', end='2027-11-01' if way == 'rota' else '2027-11-15')
    for start in ('22:00', '21:00'):
        w = session(h, w, f'2027-10-30T{start}:00-04:00', '2027-10-31T01:30:00-04:00', typ=typ)
    w = session(h, w, '2027-10-29T08:00:00-04:00', '2027-10-29T12:00:00-04:00', typ=typ)
    before = h.detail(w)['shifts']
    if way == 'sessions':
        shown = h.client('coordinator').post('/api/planner/preview', json=copy_command(h, w, 7)).json()
        assert [(row['name'], row['date'], row['time']) for row in shown['repeated_times']] == [('Night', '2027-11-07', '01:30')] * 2
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-11-01', '2027-11-08')
    nights = [row for row in h.detail(saved['workspace'])['shifts'] if row not in before and wall(row, NEW_YORK).endswith('11-07 01:30')]
    assert sorted(duration_hours(row['start'], row['end']) for row in nights) == [3.5, 4.5]
    assert all(aware(row['end']) == aware('2027-11-07T01:30:00-04:00') for row in nights)
    told = sorted(saved['repeated_times'], key=lambda row: row['shift_id'])
    assert told == [{'shift_id': ident, 'workspace_id': saved['workspace']['id'], 'name': 'Night', 'starts_on': '2027-11-06',
                     'date': '2027-11-07', 'time': '01:30'} for ident in sorted(row['id'] for row in nights)]


def test_rest_after_a_copied_evening_is_counted_in_real_time(h):
    """21:00 to 08:00 is 11 hours of rest in the first week, and 10 on the night the clocks go forward."""
    in_zone(h, NEW_YORK)
    h.policy({'kind': 'min_rest', 'hours': 11})
    w = h.workspace(start='2027-03-01', end='2027-03-15')
    for start, end in (('2027-03-06T14:00:00-05:00', '2027-03-06T21:00:00-05:00'), ('2027-03-07T08:00:00-05:00', '2027-03-07T12:00:00-05:00')):
        w = session(h, w, start, end, [h.seed['people'][0]])
    rest = lambda: [f for f in h.detail(w)['workspace']['validation']['findings'] if 'REST' in f['code'] and f['severity'] == 'error']
    assert not rest()
    copy_sessions(h, w, 7)
    assert walls(h, w, NEW_YORK)[2:] == ['03-13 14:00 to 03-13 21:00', '03-14 08:00 to 03-14 12:00']
    assert rest() and all(aware(f['start']) > aware('2027-03-13T00:00:00-05:00') for f in rest())


def test_next_month_keeps_the_time(h):
    in_zone(h, NEW_YORK)
    w = session(h, h.workspace(start='2027-02-15', end='2027-03-29'), '2027-02-20T08:00:00-05:00', '2027-02-20T12:00:00-05:00')
    copy_sessions(h, w, 28)
    assert walls(h, w, NEW_YORK) == ['02-20 08:00 to 02-20 12:00', '03-20 08:00 to 03-20 12:00']


def with_a_session_that_the_clocks_skip(h, end='2027-03-15'):
    """02:15 to 02:45 has no hours on Sunday 14 March 2027; 01:30 to 02:30 keeps its first half."""
    in_zone(h, NEW_YORK)
    typ = duty(h, 'Short duty')
    w = h.workspace(start='2027-03-07', end=end)
    for clocks in (('02:15', '02:45'), ('01:30', '02:30'), ('08:00', '12:00')):
        w = session(h, w, *(f'2027-03-07T{clock}:00-05:00' for clock in clocks), typ=typ)
    rows = h.detail(w)['shifts']
    skipped = next(row for row in rows if wall(row, NEW_YORK).startswith('03-07 02:15'))
    return w, rows, [{'shift_id': skipped['id'], 'name': 'Short duty, Sun 7 Mar 02:15', 'code': 'LOCAL_TIME_INVALID', 'message': SKIPPED}]


COPIED = ['03-14 01:30 to 03-14 03:00', '03-14 08:00 to 03-14 12:00']


def test_what_the_clocks_skip_is_named_the_others_are_copied_once_and_undo_takes_back_those(h):
    w, before, left_out = with_a_session_that_the_clocks_skip(h)
    body = copy_command(h, w, 7)
    shown = h.client('coordinator').post('/api/planner/preview', json=body)
    assert shown.status_code == 200, shown.text
    assert (shown.json()['left_out'], shown.json()['impact']['counts']['added']) == (left_out, 2)
    assert h.detail(w)['shifts'] == before

    key = str(uuid.uuid4())
    first, second = (h.client('coordinator').post('/api/commands', headers={'idempotency-key': key}, json=body) for _ in range(2))
    assert first.status_code == 200, first.text
    assert first.json() == second.json() and first.json()['left_out'] == left_out
    assert [wall(row, NEW_YORK) for row in h.detail(w)['shifts'] if row not in before] == COPIED
    # The same press sent again with a new key: the rota has moved on, so nothing is copied a second time.
    assert copy_sessions(h, w, 7, before, status=409)['error']['code'] == 'STALE_REVISION'
    h.command('coordinator', 'workspace.undo', {'reason': REASON}, w['id'], first.json()['workspace']['revision'])
    assert h.detail(w)['shifts'] == before


def test_with_nothing_left_to_copy_the_reason_is_the_refusal(h):
    w, before, left_out = with_a_session_that_the_clocks_skip(h)
    refused = copy_sessions(h, w, 7, [row for row in before if row['id'] == left_out[0]['shift_id']], status=422)['error']
    assert (refused['code'], refused['details']) == ('LOCAL_TIME_INVALID', {'left_out': left_out})
    assert SKIPPED in refused['message'] and h.detail(w)['shifts'] == before


def test_a_previous_rota_is_copied_without_the_session_that_the_clocks_skip(h):
    w, before, left_out = with_a_session_that_the_clocks_skip(h, end='2027-03-14')
    made = copy_rota(h, w, '2027-03-14', '2027-03-21')
    assert (made['setup'], made['left_out']) == ({'created': 2, 'skipped': 0}, left_out)
    assert walls(h, made['workspace'], NEW_YORK) == COPIED and h.detail(w)['shifts'] == before


def test_a_session_outside_the_rota_is_named_and_does_not_hold_back_the_others(h):
    w = session(h, session(h, h.workspace(), '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'),
                '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00')
    late = h.detail(w)['shifts'][1]
    saved = copy_sessions(h, w, 5)
    assert [(row['shift_id'], row['code']) for row in saved['left_out']] == [(late['id'], 'OUTSIDE_WORKSPACE')]
    assert walls(h, w, NO_CHANGES) == ['10-04 08:00 to 10-04 12:00', '10-08 08:00 to 10-08 12:00', '10-09 08:00 to 10-09 12:00']


def with_a_break(h, first, last, off_from, off_until, offset):
    """One person from 00:00 to 05:00 with a break, and a second session at 08:00 without anyone."""
    in_zone(h, NEW_YORK)
    at = lambda clock: f'{first}T{clock}:00{offset}'
    person = {'person_id': h.seed['people'][0], 'start': at('00:00'), 'end': at('05:00'),
              'segments': [{'start': at('00:00'), 'end': at(off_from)}, {'start': at(off_until), 'end': at('05:00')}]}
    w = session(h, h.workspace(start=first, end=last), at('00:00'), at('05:00'), [person])
    return session(h, w, at('08:00'), at('12:00'))


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_break_in_the_repeated_hour_stays_a_break(h, way):
    w = with_a_break(h, '2027-10-31', '2027-11-07' if way == 'rota' else '2027-11-14', '01:00', '01:30', '-04:00')
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-11-07', '2027-11-14')
    assert saved['left_out'] == []
    night = next(row for row in h.detail(saved['workspace'])['shifts'] if wall(row, NEW_YORK) == '11-07 00:00 to 11-07 05:00')
    [person] = night['participants']
    assert [(aware(part['start']), aware(part['end'])) for part in person['segments']] == [
        (aware('2027-11-07T00:00:00-04:00'), aware('2027-11-07T01:00:00-04:00')),
        (aware('2027-11-07T01:30:00-04:00'), aware('2027-11-07T05:00:00-05:00'))]
    assert [(row['shift_id'], row.get('part'), row['time']) for row in saved['repeated_times']] == [
        (night['id'], 'break', '01:00'), (night['id'], 'break', '01:30')]


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_break_that_the_clocks_skip_leaves_the_session_out(h, way):
    """Off from 02:15 to 02:45: on 14 March nothing of the break is left, and nobody chose to work through it."""
    w = with_a_break(h, '2027-03-07', '2027-03-14' if way == 'rota' else '2027-03-21', '02:15', '02:45', '-05:00')
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-03-14', '2027-03-21')
    assert [(row['name'].split(', ')[1], row['message']) for row in saved['left_out']] == [('Sun 7 Mar 00:00', SKIPPED)]
    if way == 'rota':  # without its people it has no break
        made = copy_rota(h, w, '2027-03-14', '2027-03-21', people=False)
        assert made['left_out'] == []
        assert walls(h, made['workspace'], NEW_YORK) == ['03-14 00:00 to 03-14 05:00', '03-14 08:00 to 03-14 12:00']


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_type_with_fixed_hours_is_not_copied_shorter(h, way):
    in_zone(h, NEW_YORK)
    typ = duty(h, 'Fixed duty', default_timing={'start_time': '02:30', 'end_time': '10:30'})
    w = h.workspace(start='2027-03-07', end='2027-03-14' if way == 'rota' else '2027-03-21')
    w = session(h, session(h, w, '2027-03-07T02:30:00-05:00', '2027-03-07T10:30:00-05:00', typ=typ),
                '2027-03-08T02:30:00-05:00', '2027-03-08T10:30:00-05:00', typ=typ)
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-03-14', '2027-03-21')
    assert [(row['name'], row['code']) for row in saved['left_out']] == [('Fixed duty, Sun 7 Mar 02:30', 'CONFIGURED_DURATION_REQUIRED')]
    assert walls(h, saved['workspace'], NEW_YORK)[-1] == '03-15 02:30 to 03-15 10:30'


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_night_at_its_types_maximum_is_copied_exactly_when_it_can_be_added_by_hand(h, way):
    """20:00 to 08:00 lasts 13 real hours when the clocks go back. One function says whether that fits the type."""
    in_zone(h, NEW_YORK)
    typ = duty(h, 'Night', maximum_duration_minutes=720)
    w = h.workspace(start='2027-10-25', end='2027-11-01' if way == 'rota' else '2027-11-15')
    w = session(h, session(h, w, '2027-10-30T20:00:00-04:00', '2027-10-31T08:00:00-04:00', typ=typ),
                '2027-10-29T08:00:00-04:00', '2027-10-29T12:00:00-04:00')
    other = h.workspace(name='Added by hand', start='2027-11-01', end='2027-11-08')
    by_hand = h.shift(other, '2027-11-06T20:00:00-04:00', '2027-11-07T08:00:00-05:00', people=[], typ=typ, status=(200, 422))
    saved = copy_sessions(h, w, 7) if way == 'sessions' else copy_rota(h, w, '2027-11-01', '2027-11-08')
    refused = [by_hand['error']['code']] if 'error' in by_hand else []
    assert [row['code'] for row in saved['left_out']] == refused
    assert ('11-06 20:00 to 11-07 08:00' in walls(h, saved['workspace'], NEW_YORK)) is not bool(refused)


def test_where_the_clocks_skip_midnight_the_day_begins_and_ends_at_the_first_time_there_is(h):
    in_zone(h, CAIRO)
    for source, target, start, end, copied in [
            (('2027-04-23', '2027-04-30'), ('2027-04-30', '2027-05-07'), '2027-04-23T00:00:00+02:00', '2027-04-23T06:00:00+02:00', '04-30 01:00 to 04-30 06:00'),
            # The last evening ends with the rota, at the midnight that is skipped.
            (('2027-04-16', '2027-04-23'), ('2027-04-23', '2027-04-30'), '2027-04-22T18:00:00+02:00', '2027-04-23T00:00:00+02:00', '04-29 18:00 to 04-30 01:00')]:
        w = session(h, h.workspace(name=f'Source {source[0]}', start=source[0], end=source[1]), start, end)
        made = copy_rota(h, w, *target)
        assert (made['setup'], made['left_out']) == ({'created': 1, 'skipped': 0}, [])
        assert walls(h, made['workspace'], CAIRO) == [copied]


@pytest.mark.parametrize('way', ['sessions', 'rota'])
def test_a_recurring_session_and_a_closed_one(h, way):
    """Copies are ordinary sessions. A closed one stays closed in the same rota; a new rota leaves it out and says so."""
    in_zone(h, NEW_YORK)
    series = template(h, starts_on='2027-03-01', ends_on='2027-03-08', definition={'timezone': NEW_YORK, 'anchor': '2027-03-01',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}], 'service_ids': [h.seed['services'][0]]})
    w = materialise(h, series, h.workspace(start='2027-03-01', end='2027-03-08' if way == 'rota' else '2027-03-22'))
    w = session(h, w, '2027-03-02T08:00:00-05:00', '2027-03-02T12:00:00-05:00')
    closed = h.detail(w)['shifts'][1]
    w = h.command('coordinator', 'shift.action', {'workspace_id': w['id'], 'shift_ids': [closed['id']], 'action': 'cancel',
                                                  'reason': REASON}, revision=w['revision'])['workspace']
    if way == 'sessions':
        assert copy_sessions(h, w, 14)['left_out'] == []
        copied = h.detail(w)['shifts'][2:]
        assert [(wall(row, NEW_YORK), row['cancelled'], row['series_id']) for row in copied] == [
            ('03-15 08:00 to 03-15 12:00', False, None), ('03-16 08:00 to 03-16 12:00', True, None)]
        return
    made = copy_rota(h, w, '2027-03-15', '2027-03-22')
    assert (made['setup'], made['left_out']) == ({'created': 1, 'skipped': 0, 'closed': 1}, [])
    [row] = h.detail(made['workspace'])['shifts']
    assert (wall(row, NEW_YORK), row['series_id']) == ('03-15 08:00 to 03-15 12:00', None)

"""'Move by days' moves the local date and keeps the time on the wall, for leave and for sessions, on both sides of a clock
change. A whole day stays a whole day, and Undo brings back the exact instants."""
from datetime import timedelta

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .test_bulk import REASON, preview
from .test_bulk_workspace_sources import apply, rows
from .test_copy_sessions_clock_change import copy_sessions

NEW_YORK, CAIRO, LONDON, FIXED = 'America/New_York', 'Africa/Cairo', 'Europe/London', 'Etc/GMT-2'


def in_zone(h, zone):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, db.get(m.Department, h.seed['department_id']).organisation_id).timezone = zone


def leave(h, *spans):
    """One leave record for each (start, end), the people in turn. Returns their ids."""
    with transaction(h.app.state.engine, write=True) as db:
        added = [m.Availability(department_id=h.seed['department_id'], person_id=h.seed['people'][n % 3], start=aware(start),
                                end=aware(end), kind='recorded_leave', private_reason='Synthetic absence',
                                recorded_by=h.seed['identities']['coordinator']) for n, (start, end) in enumerate(spans)]
        db.add_all(added)
        db.flush()
        return [row.id for row in added]


def spans(h, ids):
    with transaction(h.app.state.engine) as db:
        return [(aware(row.start), aware(row.end)) for row in (db.get(m.Availability, id_) for id_ in ids)]


def instants(pairs):
    return [(aware(start), aware(end)) for start, end in pairs]


def checked_apply(h, body):
    return apply(h, body, preview(h, 'coordinator', body)['fingerprint'])


def move(collection, ids, days, fields=('start', 'end')):
    return {'item_kind': {'availability': 'availability.update', 'sessions': 'shift.update'}[collection],
            'selection': {'collection': collection, 'include_ids': ids},
            'changes': [{'field': field, 'how': 'move_by', 'value': {'days': days}} for field in fields], 'reason': REASON}


# zone, days, [(start, end, moved start, moved end, real hours after the move)]
MOVES = [
    pytest.param(NEW_YORK, 7, [
        ('2027-03-07T00:00-05:00', '2027-03-08T00:00-05:00', '2027-03-14T00:00-05:00', '2027-03-15T00:00-04:00', 23),  # the day itself
        ('2027-03-08T00:00-05:00', '2027-03-10T00:00-05:00', '2027-03-15T00:00-04:00', '2027-03-17T00:00-04:00', 48),
        ('2027-03-09T13:00-05:00', '2027-03-09T17:00-05:00', '2027-03-16T13:00-04:00', '2027-03-16T17:00-04:00', 4),
        ('2027-03-06T20:00-05:00', '2027-03-07T08:00-05:00', '2027-03-13T20:00-05:00', '2027-03-14T08:00-04:00', 11),  # a night
        ('2027-03-07T02:30-05:00', '2027-03-07T06:00-05:00', '2027-03-14T03:00-04:00', '2027-03-14T06:00-04:00', 3),   # 02:30 is skipped
    ], id='spring'),
    pytest.param(NEW_YORK, 7, [
        ('2027-10-31T00:00-04:00', '2027-11-01T00:00-04:00', '2027-11-07T00:00-04:00', '2027-11-08T00:00-05:00', 25),
        ('2027-11-02T13:00-04:00', '2027-11-02T17:00-04:00', '2027-11-09T13:00-05:00', '2027-11-09T17:00-05:00', 4),
        ('2027-10-30T20:00-04:00', '2027-10-31T08:00-04:00', '2027-11-06T20:00-04:00', '2027-11-07T08:00-05:00', 13),
        ('2027-10-31T01:30-04:00', '2027-10-31T05:00-04:00', '2027-11-07T01:30-04:00', '2027-11-07T05:00-05:00', 4.5),  # first 01:30
        ('2027-10-30T22:00-04:00', '2027-10-31T01:30-04:00', '2027-11-06T22:00-04:00', '2027-11-07T01:30-04:00', 3.5),  # the first 01:30, as a copy
    ], id='autumn'),
    pytest.param(LONDON, -14, [
        ('2027-04-05T00:00+01:00', '2027-04-06T00:00+01:00', '2027-03-22T00:00+00:00', '2027-03-23T00:00+00:00', 24),
        ('2027-04-05T09:00+01:00', '2027-04-05T12:30+01:00', '2027-03-22T09:00+00:00', '2027-03-22T12:30+00:00', 3.5),
    ], id='back-over-spring'),
    pytest.param(CAIRO, 7, [
        ('2027-04-23T00:00+02:00', '2027-04-24T00:00+02:00', '2027-04-30T01:00+03:00', '2027-05-01T00:00+03:00', 23),
        ('2027-04-22T18:00+02:00', '2027-04-23T00:00+02:00', '2027-04-29T18:00+02:00', '2027-04-30T01:00+03:00', 6),
    ], id='onto-a-skipped-midnight'),
    pytest.param(CAIRO, -7, [
        ('2027-04-30T01:00+03:00', '2027-05-01T00:00+03:00', '2027-04-23T00:00+02:00', '2027-04-24T00:00+02:00', 24),
        ('2027-04-29T18:00+02:00', '2027-04-30T01:00+03:00', '2027-04-22T18:00+02:00', '2027-04-23T00:00+02:00', 6),
        ('2027-04-30T01:00+03:00', '2027-04-30T05:00+03:00', '2027-04-23T00:00+02:00', '2027-04-23T05:00+02:00', 5),  # from the day's beginning
    ], id='off-a-skipped-midnight'),
    pytest.param(FIXED, 7, [
        ('2027-03-08T00:00+02:00', '2027-03-10T00:00+02:00', '2027-03-15T00:00+02:00', '2027-03-17T00:00+02:00', 48),
        ('2027-03-09T13:00+02:00', '2027-03-09T17:00+02:00', '2027-03-16T13:00+02:00', '2027-03-16T17:00+02:00', 4),
    ], id='no-changes'),
]


@pytest.mark.parametrize('zone,days,cases', MOVES)
def test_leave_of_several_people_keeps_its_times_and_undo_restores_it(h, zone, days, cases):
    in_zone(h, zone)
    ids = leave(h, *((start, end) for start, end, *_ in cases))
    before = spans(h, ids)
    checked = preview(h, 'coordinator', move('availability', ids, days))
    assert checked['counts']['ready'] == len(cases), checked['items']
    shown = {item['target_id']: item['record'] for item in checked['items']}
    wanted = instants((start, end) for *_, start, end, _ in cases)
    assert instants((shown[id_]['start'], shown[id_]['end']) for id_ in ids) == wanted
    assert spans(h, ids) == before
    applied = apply(h, move('availability', ids, days), checked['fingerprint'])
    assert spans(h, ids) == wanted
    # The leave that starts and the leave that ends on the 01:30 that comes twice; at one time, by the name of the person.
    twice = [ident for ident, (*_, start, end, _) in zip(ids, cases) if '2027-11-07T01:30' in (start[:16], end[:16])]
    for reply in (checked, applied):
        assert [(row['availability_id'], row['date'], row['time']) for row in reply.get('repeated_times', [])] == [
            (ident, '2027-11-07', '01:30') for ident in twice]
    assert [(end - start) / timedelta(hours=1) for start, end in wanted] == [hours for *_, hours in cases]
    h.command('coordinator', **applied['undo'])
    assert spans(h, ids) == before


def test_a_move_reads_the_zone_and_the_names_once_however_many_records_it_has(h):
    """Every record ends on the time that comes twice, so each needs both. Saving a record reads the organisation, too: a
    change of the leave type shows how often."""
    in_zone(h, NEW_YORK)
    kind, seen = h.get('admin', '/api/catalogues')['leave_types'][0]['id'], []
    event.listen(h.app.state.engine, 'before_cursor_execute', lambda _conn, _cursor, sql, *_: seen.append(sql))

    def reads(body, told):
        fingerprint = preview(h, 'coordinator', body)['fingerprint']
        seen.clear()
        assert len(apply(h, body, fingerprint).get('repeated_times', [])) == told
        return sum('FROM organisations' in sql for sql in seen), sum(sql.startswith('SELECT people.id, people.display_name \n') for sql in seen)
    moved, retyped = [], []
    for count in (2, 8):
        ids = leave(h, *[(f'2027-10-30T{8 + n:02d}:00-04:00', '2027-10-31T01:30-04:00') for n in range(count)])
        moved.append(reads(move('availability', ids, 7), count))
        retyped.append(reads({**move('availability', ids, 7), 'changes': [{'field': 'leave_type_id', 'how': 'set', 'value': kind}]}, 0))
    assert moved[1][0] - moved[0][0] == retyped[1][0] - retyped[0][0]
    assert [names for _, names in moved] == [1, 1]


def test_leave_that_only_ends_later_ends_at_midnight(h):
    in_zone(h, NEW_YORK)
    ids = leave(h, ('2027-03-08T00:00-05:00', '2027-03-10T00:00-05:00'))
    checked_apply(h, move('availability', ids, 7, ('end',)))
    assert spans(h, ids) == instants([('2027-03-08T00:00-05:00', '2027-03-17T00:00-04:00')])


def test_leave_inside_the_skipped_hour_is_named_and_the_whole_change_is_refused(h):
    in_zone(h, NEW_YORK)
    ids = leave(h, ('2027-03-07T02:15-05:00', '2027-03-07T02:45-05:00'), ('2027-03-07T09:00-05:00', '2027-03-07T12:00-05:00'))
    before = spans(h, ids)
    checked = preview(h, 'coordinator', move('availability', ids, 7))
    assert (checked['counts']['problem'], checked['counts']['ready']) == (1, 1)
    problem, = (item for item in checked['items'] if item['issues'])
    assert problem['target_id'] == ids[0]
    assert [(issue['code'], issue['message']) for issue in problem['issues']] == [('BULK_DATE_OFFSET',
        'Clocks go forward on Sun 14 Mar 2027, so 02:15 doesn’t exist. Enter 03:00 or another time.')]
    assert apply(h, move('availability', ids, 7), checked['fingerprint'], status=422)['error']['code'] == 'BULK_DATE_OFFSET'
    assert spans(h, ids) == before


@pytest.mark.parametrize('zone,first,session,moved,hours', [
    (NEW_YORK, '2027-03-06', ('2027-03-06T23:00-05:00', '2027-03-07T03:00-05:00'), ('2027-03-13T23:00-05:00', '2027-03-14T03:00-04:00'), 3),
    (NEW_YORK, '2027-10-30', ('2027-10-30T22:00-04:00', '2027-10-31T01:00-04:00'), ('2027-11-06T22:00-04:00', '2027-11-07T01:00-04:00'), 3),
    (CAIRO, '2027-04-22', ('2027-04-22T20:00+02:00', '2027-04-23T00:00+02:00'), ('2027-04-29T20:00+02:00', '2027-04-30T01:00+03:00'), 4),
    (FIXED, '2027-03-06', ('2027-03-06T22:00+02:00', '2027-03-07T02:00+02:00'), ('2027-03-13T22:00+02:00', '2027-03-14T02:00+02:00'), 4)],
    ids=['spring-night', 'autumn-night', 'skipped-midnight', 'no-changes'])
def test_a_session_moves_with_all_its_people_and_undo_restores_it(h, zone, first, session, moved, hours):
    in_zone(h, zone)
    last = str((aware(first + 'T00:00+00:00') + timedelta(days=14)).date())
    draft = h.shift(h.workspace(start=first, end=last), *session, people=h.seed['people'][:2])['workspace']
    day = aware(session[0]) + timedelta(hours=18)  # an ordinary daytime session, with its cover, moves in the same change
    draft = h.shift(draft, day.isoformat(), (day + timedelta(hours=2)).isoformat())['workspace']
    before = rows(h, draft)
    ids = [row['id'] for row in before]
    checked = preview(h, 'coordinator', move('sessions', ids, 7))
    assert checked['counts']['ready'] == 2, [item['issues'] for item in checked['items']]
    applied = apply(h, move('sessions', ids, 7), checked['fingerprint'])
    night = next(row for row in rows(h, draft) if len(row['participants']) == 2)
    wanted = instants([moved])
    assert instants([(night['start'], night['end'])]) == wanted
    assert instants((person['start'], person['end']) for person in night['participants']) == wanted * 2
    assert (wanted[0][1] - wanted[0][0]) / timedelta(hours=1) == hours
    told = [{'shift_id': night['id'], 'workspace_id': draft['id'], 'name': night['type_snapshot']['name'], 'starts_on': '2027-11-06',
             'date': '2027-11-07', 'time': '01:00'}] if moved[1] == '2027-11-07T01:00-04:00' else None
    assert (checked.get('repeated_times'), applied.get('repeated_times')) == (told, told)
    h.command('coordinator', **applied['undo'])
    assert rows(h, draft) == before


@pytest.mark.parametrize('zone,start,end', [
    ('America/New_York', '2027-03-06T20:00-05:00', '2027-03-07T06:00-05:00'),
    ('Europe/London', '2027-03-27T20:00+00:00', '2027-03-28T06:00+00:00'),
    ('Australia/Lord_Howe', '2027-10-02T20:00+10:30', '2027-10-03T06:00+10:30'),
    ('Africa/Cairo', '2027-04-22T20:00+02:00', '2027-04-23T00:00+02:00'),
], ids=['new-york', 'london', 'lord-howe', 'midnight-change'])
def test_copy_and_move_put_the_same_session_at_the_same_moments(h, zone, start, end):
    """Copy sessions and Move by days share one wall-clock rule at every kind of clock change."""
    in_zone(h, zone)
    first = start[:10]
    last = str((aware(first + 'T00:00+00:00') + timedelta(days=14)).date())
    draft = h.workspace(start=first, end=last)
    source = h.shift(draft, start, end, people=[])['workspace']
    moving = h.shift(source, start, end, people=[])['workspace']
    [source_row, moving_row] = rows(h, moving)

    copy_sessions(h, moving, 7, [source_row])
    copied = next(row for row in rows(h, moving) if row['id'] != source_row['id'] and row['id'] != moving_row['id'])
    checked_apply(h, move('sessions', [moving_row['id']], 7))
    moved = next(row for row in rows(h, moving) if row['id'] == moving_row['id'])

    assert instants([(copied['start'], copied['end'])]) == instants([(moved['start'], moved['end'])])


def test_planned_presence_inside_a_night_keeps_its_times(h):
    in_zone(h, NEW_YORK)
    start, end = '2027-10-30T23:00-04:00', '2027-10-31T03:00-04:00'
    person = {'person_id': h.seed['people'][0], 'start': start, 'end': end, 'segments': [
        {'start': start, 'end': '2027-10-31T01:20-04:00'}, {'start': '2027-10-31T01:40-04:00', 'end': end}]}
    draft = h.shift(h.workspace(start='2027-10-30', end='2027-11-13'), start, '2027-10-31T03:00-04:00', people=[person])['workspace']
    row, = rows(h, draft)
    applied = checked_apply(h, move('sessions', [row['id']], 7))
    # Both ends of the break come twice on that night.
    assert [(told['part'], told['time']) for told in applied['repeated_times']] == [('break', '01:20'), ('break', '01:40')]
    row, = rows(h, draft)
    assert instants((part['start'], part['end']) for part in row['participants'][0]['segments']) == instants([
        ('2027-11-06T23:00-04:00', '2027-11-07T01:20-04:00'), ('2027-11-07T01:40-04:00', '2027-11-07T03:00-05:00')])

"""#4957: any number of rotas can lie around one, so a read by ids from several rotas may not put them all in one statement."""
from contextlib import contextmanager
from datetime import date
import uuid

import pytest
from sqlalchemy import event

from apps.api.auth import Actor
from apps.api.db import transaction
from apps.api.services import schedule_view
from apps.api.services.leave_disclosure import disclose_leave
from apps.api.services.series_conflicts import cancel_actions
from tests.test_series_reconciliation import materialise
from tests.test_source_parity_series import series

ONE_STATEMENT = 65_535  # The values one PostgreSQL statement takes.
START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
both_databases = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)


def viewer(h, *roles):
    return Actor(h.seed['identities']['coordinator'], h.seed['department_id'], h.seed['organisation_id'],
                 'Synthetic coordinator', frozenset(roles or {'coordinator'}), None, '')


def others():
    return [str(uuid.uuid4()) for _ in range(ONE_STATEMENT + 1)]


@contextmanager
def statements(h):
    """The statements sent, none with more values than PostgreSQL takes. SQLite takes more, so it is counted here."""
    sent = []

    def count(_connection, _cursor, statement, parameters, _context, executemany):
        assert executemany or len(parameters) <= ONE_STATEMENT, f'{len(parameters)} values in one statement'
        sent.append(statement)
    event.listen(h.app.state.engine, 'before_cursor_execute', count)
    try:
        yield sent
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', count)


def absence(h, kind='recorded_leave', **fields):
    h.command('coordinator', 'availability.record', {**fields, 'person_id': h.seed['people'][0], 'kind': kind,
        'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-05T00:00:00+02:00', 'private_reason': 'Synthetic absence'})


@both_databases
def test_every_double_booking_keeps_its_cancel_command(h):
    """The first and the last of very many conflicts are about sessions that exist."""
    first = h.shift(h.workspace(), START, END, people=[])
    last = h.shift(first['workspace'], START, END, people=[], service=1, location=1)
    known = [{'code': 'UNAVAILABLE', 'shift_id': made['shift_id']} for made in (first, last)]
    many = [known[0], *({'code': 'TIME_OVERLAP', 'shift_id': one, 'series_id': one} for one in others()), known[1]]
    with transaction(h.app.state.engine) as db:
        with statements(h) as sent:
            few = cancel_actions(db, viewer(h), known)
        assert len(sent) == 2  # The sessions and their rota: ordinary departments pay nothing for the batches.
        with statements(h):
            read = cancel_actions(db, viewer(h), many)
    assert [row['cancel_actions'][0]['payload']['shift_ids'] for row in few] == [[first['shift_id']], [last['shift_id']]]
    assert [read[0], read[-1]] == few and not any(row['cancel_actions'] for row in read[1:-1])


@both_databases
def test_planned_occurrences_of_very_many_series_keep_their_cancel_command(h):
    """A preview names a session by its series and day: a saved one is cancelled itself, any other through its series."""
    recurring = series(h, usual_assignees_fixed=True)
    [saved] = h.detail(materialise(h, recurring))['shifts']

    def planned(series_id, day):
        return {'code': 'TIME_OVERLAP', 'shift_id': f'series:{series_id}:{day}', 'series_id': series_id, 'occurrence_on': day}
    known = [planned(recurring['id'], saved['occurrence_on']), planned(recurring['id'], '2027-10-04')]
    many = [known[0], *(planned(one, saved['occurrence_on']) for one in others()), known[1]]
    with transaction(h.app.state.engine) as db, statements(h):
        read = cancel_actions(db, viewer(h, 'coordinator', 'admin'), many)
        few = cancel_actions(db, viewer(h, 'coordinator', 'admin'), known)
    [this], [through] = (row['cancel_actions'] for row in few)
    assert (this['kind'], this['payload']['shift_ids']) == ('shift.action', [saved['id']])
    assert (through['kind'], through['target_id']) == ('series.occurrence.cancel', recurring['id'])
    assert [read[0], read[-1]] == few and not any(row['cancel_actions'] for row in read[1:-1])


@both_databases
def test_every_absence_shows_its_leave(h):
    """One item for the person who is on leave, between items of very many other people."""
    absence(h, leave_type='Annual leave')
    away = {'code': 'UNAVAILABLE', 'person_id': h.seed['people'][0], 'start': START, 'end': END}
    many = [dict(away), *({**away, 'person_id': one} for one in others()), dict(away)]
    with transaction(h.app.state.engine) as db, statements(h):
        read = disclose_leave(db, viewer(h), many)
    assert read[0]['leave'] == read[-1]['leave'] == {'type': 'Annual', 'starts_on': '2026-10-04', 'ends_on': '2026-10-04'}
    assert not any('leave' in row for row in read[1:-1])


@both_databases
def test_day_counts_know_every_absence_that_no_reason_admits(h, monkeypatch):
    person = h.seed['people'][0]
    h.publish(h.shift(h.workspace(), START, END, people=[person])['workspace'])
    absence(h, 'off_duty')
    flags, counted, found = schedule_view.session_overlap_flags, schedule_view._people_away, []

    def crowded(*args, **kwargs):
        [shift] = flags(*args, **kwargs)
        [own] = [row for row in shift['double_booking_conflicts'] if row['code'] == 'UNAVAILABLE']
        found.append(own['availability_id'])
        return [{**shift, 'double_booking_conflicts': [own, *({**own, 'availability_id': one} for one in others())]}]

    def people_away(shifts, no_reason):
        found.append(no_reason)
        return counted(shifts, no_reason)
    monkeypatch.setattr(schedule_view, 'session_overlap_flags', crowded)
    monkeypatch.setattr(schedule_view, '_people_away', people_away)
    with transaction(h.app.state.engine) as db, statements(h):
        _, body = schedule_view.days(db, viewer(h), date(2026, 10, 1), date(2026, 11, 1))
    assert found[1] == {found[0]}
    [day] = body['days']['2026-10-04']
    assert day['away']['people'] == 1

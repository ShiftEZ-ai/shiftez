"""Work and exact records for a recurring batch, without a database."""
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
import json
from types import SimpleNamespace

from apps.api import db as database, models as m, snapshots
from apps.api.services import planning
from packages.contracts import schemas as s
from packages.domain.recurrence import expand_dated


def test_fixed_occurrences_keep_dated_absences_without_dumping_the_template(monkeypatch):
    present, absent = m.uid(), m.uid()
    day = date(2026, 10, 24)
    definition = s.DutySeriesDefinition(
        timezone='Europe/London', anchor=day, default_person_ids=[present, absent],
        days=[{'weekday': i, 'start_time': '22:00', 'end_time': '06:00'} for i in (5, 6)])
    snapshot = {'organisation': {'timezone': definition.timezone}, 'availability': [
        {'person_id': absent, 'start': '2026-10-25T01:00:00+00:00', 'end': '2026-10-25T02:00:00+00:00'}]}
    dumps, dump = [], s.DutySeriesDefinition.model_dump

    def counted(self, **kwargs):
        dumps.append(self)
        return dump(self, **kwargs)

    monkeypatch.setattr(s.DutySeriesDefinition, 'model_dump', counted)
    first, second = expand_dated(definition, day, day + timedelta(days=2))
    people, skipped = planning.occurrence_participants(definition, first, snapshot, {})
    assert people == [s.ParticipantInput(person_id=present, fixed=True, start=datetime(2026, 10, 24, 21, tzinfo=UTC),
                                         end=datetime(2026, 10, 25, 6, tzinfo=UTC))]
    assert skipped == [dict(person_id=absent, code='UNAVAILABLE', message='Approved or recorded unavailability',
                            start='2026-10-24T21:00:00+00:00', end='2026-10-25T06:00:00+00:00')]
    assert planning.occurrence_participants(definition, second, snapshot, {}) == (
        [s.ParticipantInput(person_id=pid, fixed=True, start=second['start'], end=second['end'])
         for pid in (present, absent)], [])
    assert not dumps


def test_recurring_insert_prepares_shared_values_once_and_keeps_individual_defaults(monkeypatch):
    start = date(2026, 10, 4)
    zone = 'Etc/GMT-2'
    workspace = m.Workspace(id=m.uid(), starts_on=start, ends_on=start + timedelta(days=3))
    actor = SimpleNamespace(identity_id=m.uid())
    typ = m.AssignmentType(id=m.uid(), name='Clinic', revision=2, definition=s.TypeDefinition().model_dump(mode='json'))
    location, service, person = m.uid(), m.uid(), m.uid()
    definition = s.DutySeriesDefinition(timezone=zone, anchor=start, service_ids=[service], default_person_ids=[person],
        days=[{'weekday': i, 'start_time': '08:00', 'end_time': '12:00'} for i in range(7)])
    series = m.RecurringSeries(id=m.uid(), revision=3, name='Clinic – daily', assignment_type_id=typ.id,
                               location_id=location, definition=definition.model_dump(mode='json'))
    batch = {'inputs': {'organisation': m.Organisation(timezone=zone), (m.AssignmentType, typ.id): typ,
                        (m.Location, location): object(), (m.Service, service): object(), (m.Person, person): object()}}
    snapshot = {'workspace': {'starts_on': start, 'ends_on': workspace.ends_on},
                'organisation': {'timezone': zone}, 'shifts': []}
    now = datetime(2026, 9, 1, tzinfo=UTC)
    ticks = iter(now + timedelta(microseconds=i) for i in range(9))
    monkeypatch.setattr(m, 'clock_now', lambda: next(ticks))
    encoded, inspections, inserted = Counter(), Counter(), {}
    inspect = planning.inspect

    def inspected(cls):
        inspections[cls] += 1
        return inspect(cls)

    def dumps(value):
        encoded[value['id']] += 1
        return json.dumps(value)

    def execute(stmt, rows):
        inserted[stmt.table.name] = rows
        for row in rows:
            for field in ('type_snapshot', 'series_snapshot'):
                if field in row:
                    assert database.encode_json(row[field]) == json.dumps(row[field])

    db = SimpleNamespace(info={}, no_autoflush=nullcontext(), execute=execute, flush=lambda: None)
    monkeypatch.setattr(database, 'json', SimpleNamespace(dumps=dumps))
    monkeypatch.setattr(planning, 'inspect', inspected)
    for occurrence in expand_dated(definition, start, workspace.ends_on):
        row = planning.materialise_occurrence(db, actor, workspace, series, definition, occurrence, snapshot, batch)
        row.series_revision, row.occurrence_on = series.revision, occurrence['occurrence_on']
    saved = planning.flush_shift_batch(db, batch)
    rows = snapshots.saved_shift_records(*saved)
    assert len(rows) == len(inserted['assignments']) == len(inserted['shift_services']) == 3
    for i, row in enumerate(rows):
        assert row['series_snapshot'] == planning.record(series) == inserted['shifts'][i]['series_snapshot']
        assert row['type_snapshot'] == planning.record(typ) == inserted['shifts'][i]['type_snapshot']
        assert row['series_revision'] == 3 and row['occurrence_on'] == (start + timedelta(days=i)).isoformat()
        assert row['revision'] == 1 and not row['cancelled'] and row['service_ids'] == [service]
        booking, = row['participants']
        assert booking['person_id'] == person and booking['fixed'] and booking['source'] == 'recurring'
        assert booking['source_actor_id'] == actor.identity_id and booking['shift_id'] == row['id']
        assert (booking['start'], booking['end']) == (row['start'], row['end'])
        assert [booking['source_at'], row['created_at'], booking['created_at']] == [
            (now + timedelta(microseconds=i + offset)).isoformat() for offset in (0, 3, 6)]
    assert inspections == Counter({m.Shift: 1, m.ShiftService: 1, m.Assignment: 1})
    assert encoded == Counter({typ.id: 1, series.id: 1})


def test_first_night_indexes_through_its_end_and_keeps_batch_bookings(monkeypatch):
    first, later, free = m.uid(), m.uid(), m.uid()
    day = date(2026, 10, 4)
    workspace = m.Workspace(starts_on=day, ends_on=day + timedelta(days=1))
    midnight = datetime(2026, 10, 5, tzinfo=UTC)
    snapshot = {'workspace': {'starts_on': day, 'ends_on': workspace.ends_on},
                'organisation': {'timezone': 'UTC'}, 'shifts': [
                    {'id': m.uid(), 'participants': [{'person_id': pid, 'start': midnight + timedelta(hours=hour),
                                                      'end': midnight + timedelta(hours=hour + 1)}]}
                    for pid, hour in ((first, 0), (later, 2))]}
    scanned, bookings = [], planning.template_bookings

    def counted(data, *, until=None):
        scanned.append(until)
        return bookings(data, until=until)

    def write(db, actor, workspace, value, **kwargs):
        return SimpleNamespace(id=m.uid(), people=[p.person_id for p in value.participants])

    monkeypatch.setattr(planning, 'template_bookings', counted)
    monkeypatch.setattr(planning, 'write_shift', write)
    batch = {}

    def add(end):
        definition = s.DutySeriesDefinition(timezone='UTC', anchor=day, usual_assignees_fixed=False,
            default_person_ids=[first, later, free], days=[{'weekday': 6, 'start_time': '22:00', 'end_time': end}])
        series = m.RecurringSeries(id=m.uid(), revision=1, assignment_type_id=m.uid(), location_id=m.uid(),
                                   definition=definition.model_dump(mode='json'))
        occurrence, = expand_dated(definition, day, workspace.ends_on)
        return planning.materialise_occurrence(None, None, workspace, series, definition, occurrence, snapshot, batch)

    early, long = add('02:00'), add('03:00')
    assert early.people == [later, free] and not long.people
    assert [(r['person_id'], r['code']) for r in early.template_skipped] == [(first, 'TIME_OVERLAP')]
    assert [(r['person_id'], r['code']) for r in long.template_skipped] == [
        (pid, 'TIME_OVERLAP') for pid in (first, later, free)]
    assert scanned == [midnight + timedelta(hours=2), midnight + timedelta(hours=3)]


def test_insert_keeps_distinct_snapshot_contents_and_plain_format_checks():
    first = {'id': m.uid(), 'revision': 1, 'name': 'Original'}
    second = {**first, 'name': 'Changed'}
    versioned = {'definition': {'strict_weekly_group': 'retained'}}
    values = [{'type_snapshot': row, 'series_snapshot': versioned} for row in (first, second, first)]
    planning.prepare_recurring_snapshots(values)
    assert [database.encode_json(row['type_snapshot']) for row in values] == [
        json.dumps(row) for row in (first, second, first)]
    assert all(row['series_snapshot'] is versioned for row in values)

"""Initial series expansion and its ordinary saved-object counterpart, with in-memory references."""
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, date, datetime, timedelta
import json
from types import SimpleNamespace

import pytest

from apps.api import models as m, snapshots
from apps.api.services import planning
from packages.contracts import schemas as s

CLOSED, UNSTAFFED = (f'00000000-0000-4000-8000-00000000000{i}' for i in (1, 2))


@pytest.fixture
def expansion(monkeypatch):
    start, end = date(2026, 10, 4), date(2026, 10, 6)
    actor = SimpleNamespace(organisation_id=m.uid(), department_id=m.uid(), identity_id=m.uid())
    workspace = m.Workspace(id=m.uid(), starts_on=start, ends_on=end)
    organisation = m.Organisation(id=actor.organisation_id, timezone='UTC')
    location = m.Location(id=m.uid(), department_id=actor.department_id)
    service = m.Service(id=m.uid(), department_id=actor.department_id)
    person = m.Person(id=m.uid(), organisation_id=organisation.id)
    typ = m.AssignmentType(id=m.uid(), name='Group', department_id=actor.department_id, revision=2,
                           definition=s.TypeDefinition(purpose='group').model_dump(mode='json'))

    def series(day, services):
        definition = s.DutySeriesDefinition(timezone='UTC', anchor=start, service_ids=services,
            default_person_ids=[person.id], days=[{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'}])
        return m.RecurringSeries(id=m.uid(), name=f'Group {day}', department_id=actor.department_id,
            starts_on=start, ends_on=end, revision=3, active=True, assignment_type_id=typ.id,
            location_id=location.id, definition=definition.model_dump(mode='json'))

    # Encounter an assignment before any service. Table order must still be stable.
    first, second = series(6, []), series(0, [service.id])
    command = SimpleNamespace(expected_revision=1, payload={'workspace_id': workspace.id,
                                                            'series_ids': [first.id, second.id]})
    objects = {(type(row), row.id): row for row in (organisation, location, service, person, typ, first, second)}
    inserted = []
    db = SimpleNamespace(deleted=set(), no_autoflush=nullcontext(), flush=lambda: None,
        get=lambda cls, key, **kw: objects.get((cls, key)),
        scalars=lambda query: [row for (cls, _), row in objects.items() if cls is query.column_descriptions[0]['entity']],
        execute=lambda stmt, rows: inserted.append((stmt.table.name, rows)))
    monkeypatch.setattr(planning, 'draft', lambda *args: workspace)
    monkeypatch.setattr(planning, 'require_change_authority', lambda *args, **kw: None)
    monkeypatch.setattr(planning, '_department_has_absence_closure_policy', lambda *args: False)
    monkeypatch.setattr(planning, '_defer_structural_validation', lambda *args: True)
    monkeypatch.setattr(planning, 'changed', lambda *args, **kw: kw)
    monkeypatch.setattr(snapshots, 'precondition_snapshot', lambda *args, **kw: None)

    def run(*, linked=False, existing=False, replay=False, dates=None, chosen=(first, second), created=2, ticked=6):
        inserted.clear()
        workspace.series_selection = {}
        command.payload['series_ids'] = [row.id for row in chosen]
        for row, effect in zip((first, second), dates or ({}, {}), strict=True):
            row.definition = {**{k: v for k, v in row.definition.items() if not k.endswith('date_set_ids')}, **effect}
        workspace.context_draft_id = m.uid() if linked else None
        before = [{'id': m.uid(), 'series_id': None, 'start': '2026-10-04T01:00:00+00:00'}] if existing else []
        data = {'workspace': {'starts_on': start, 'ends_on': end}, 'organisation': {'timezone': 'UTC'},
                'shifts': [], 'services': {service.id: {}}, 'locations': {location.id: {}},
                'types': {typ.id: planning.record(typ)}, '_series_selection': {}, 'date_sets': {
                    key: {'id': key, 'name': key, 'active': True, 'entries': [{'id': key, 'name': key, 'repeat': 'once',
                        'first_day': day, 'last_day': day, 'last_day_of_month': False, 'overrides': []}]}
                    for key, day in ((CLOSED, '2026-10-05'), (UNSTAFFED, '2026-10-04'))}}
        monkeypatch.setattr(snapshots, 'take_precondition', lambda *args: {
            'content': {'shifts': before}, 'edit_sources': {}, 'data': data})
        now = datetime(2026, 9, 1, int(replay), tzinfo=UTC)
        db.info = {'_planning_preparation': dict(kind='series.expand', seed='initial', next_id=0, replay=replay, at=now)}
        ticks = iter(now + timedelta(microseconds=i) for i in range(ticked))
        monkeypatch.setattr(m, 'clock_now', ticks.__next__)
        result = planning.expand_series(db, actor, command)
        assert next(ticks, None) is None
        assert result['created_count'] == created
        return result, list(inserted)

    return run, service, inserted, workspace, (first, second)


def test_initial_expansion_keeps_ordered_inserts_without_transient_entities(expansion, monkeypatch):
    run, *_ = expansion
    constructed = Counter()

    def counted(cls):
        init = cls.__init__

        def build(self, **kwargs):
            constructed[cls] += 1
            init(self, **kwargs)

        return build

    for cls in (m.Shift, m.ShiftService, m.Assignment):
        monkeypatch.setattr(cls, '__init__', counted(cls))
    attempts = []
    for replay in (False, True):
        constructed.clear()
        saved, expected = run(linked=not replay, existing=replay, replay=replay)
        assert saved['defer_full_validation'] and len(saved['known_own_shifts']) == 2 + int(replay)
        assert constructed == Counter({m.Shift: 2, m.ShiftService: 1, m.Assignment: 2})
        constructed.clear()
        result, actual = run(replay=replay)
        assert not result['defer_full_validation'] and result['known_own_shifts'] is None
        assert [(table, len(rows)) for table, rows in actual] == [('shifts', 2), ('shift_services', 1), ('assignments', 2)]
        assert actual == expected
        assert json.dumps(actual, default=str) == json.dumps(expected, default=str)
        assert not constructed
        shifts, _, bookings = (rows for _, rows in actual)
        attempts.append([row['id'] for row in shifts + bookings])
        times = [row['source_at'] for row in bookings] + [row['created_at'] for row in shifts + bookings]
        assert times == [datetime(2026, 9, 1, int(replay), microsecond=i, tzinfo=UTC) for i in range(6)]
    assert attempts[0] == attempts[1] and len(set(attempts[0])) == 4


def test_initial_expansion_matches_saved_objects_for_date_set_effects(expansion):
    """One set leaves the usual person out of a session, the other omits a session and is remembered."""
    run, _, inserted, workspace, (first, second) = expansion
    dates = {'suspend_default_date_set_ids': [UNSTAFFED]}, {'excluded_date_set_ids': [CLOSED]}
    _, expected = run(linked=True, dates=dates, created=1, ticked=1)
    reviewed = workspace.series_selection
    result, actual = run(dates=dates, created=1, ticked=1)
    assert json.dumps(actual, default=str) == json.dumps(expected, default=str)
    assert [(table, len(rows)) for table, rows in actual] == [('shifts', 1)]
    snapshot = actual[0][1][0]['series_snapshot']
    assert snapshot['defaults_suspended'] and snapshot['definition']['default_person_ids'] == []
    assert workspace.series_selection == reviewed and not result['defer_full_validation']
    assert reviewed[first.id]['omissions'] == {}
    assert reviewed[second.id]['omissions'] == {'2026-10-05': [CLOSED, None]}

    # Remembering a selection whose every date is omitted saves no session.
    run(linked=True, dates=dates, chosen=(second,), created=0, ticked=0)
    reviewed = workspace.series_selection
    run(dates=dates, chosen=(second,), created=0, ticked=0)
    assert workspace.series_selection == reviewed == {second.id: {
        'revisions': {'2026-10-04': 3}, 'dates': ['2026-10-05'], 'omissions': {'2026-10-05': [CLOSED, None]}}}
    assert not inserted


def test_initial_expansion_rechecks_service_scope_before_replay_insert(expansion):
    run, service, inserted, *_ = expansion
    run()
    service.department_id = m.uid()
    with pytest.raises(planning.Problem) as refused:
        run(replay=True)
    assert refused.value.code == 'NOT_FOUND'
    assert not inserted


def test_unmapped_link_fields_cannot_disappear_in_a_bulk_insert():
    with pytest.raises(TypeError, match='service_typo'):
        planning.insert_values(m.ShiftService, [SimpleNamespace(shift_id=m.uid(), service_typo=m.uid())])

"""Regression coverage for recurring expansion's bounded per-occurrence work."""
from collections import Counter
from datetime import UTC, date, datetime
import uuid
import time

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import SeriesDefinition
from packages.domain.recurrence import occurrence_participants
from tests import once_a_minute
from tests.test_backend_scale import scale_department


def test_occurrence_participants_uses_bookings_without_full_overlap_rebuild():
    """A candidate checks the indexed bookings directly, including both free and busy people."""
    free, busy = str(uuid.uuid4()), str(uuid.uuid4())
    definition = SeriesDefinition(
        timezone='Etc/GMT-2', anchor=date(2026, 10, 1),
        days=[{'weekday': 3, 'start_time': '08:00', 'end_time': '12:00'}],
        default_person_ids=[free, busy], usual_assignees_fixed=False)
    snapshot = {
        'organisation': {'timezone': 'Etc/GMT-2'}, 'availability': [], 'rotations': [],
        '_person_rows': {'availability': {}, 'rotations': {}},
    }
    participants, skipped = occurrence_participants(
        definition,
        {'start': datetime(2026, 10, 8, 8, tzinfo=UTC), 'end': datetime(2026, 10, 8, 12, tzinfo=UTC)},
        snapshot,
        {busy: [('existing', datetime(2026, 10, 8, 9, tzinfo=UTC), datetime(2026, 10, 8, 10, tzinfo=UTC))]},
    )
    assert [row.person_id for row in participants] == [free]
    assert skipped[0]['person_id'] == busy and skipped[0]['code'] == 'TIME_OVERLAP'


def test_large_series_expansion_has_bounded_sql_and_cpu(h):
    """A 93-day recurring series stays within the command's fixed SQL envelope."""
    value = {
        'name': 'Synthetic 93-day recurring scale', 'starts_on': '2026-10-01', 'ends_on': '2027-01-01',
        'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'definition': {
            'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
            'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in range(7)],
            'service_ids': [h.seed['services'][0]], 'default_person_ids': [h.seed['people'][0]],
            'usual_assignees_fixed': False,
        },
    }
    series = h.configure('recurring_series', value)['record']
    workspace = h.workspace('Synthetic recurring scale', '2026-10-01', '2027-01-01')
    statements = Counter()

    def counted(_connection, _cursor, statement, *_):
        statements[statement.split()[0].upper()] += 1

    once_a_minute.listen(h.app.state.engine, counted)
    try:
        result = h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_id': series['id']},
                           revision=workspace['revision'])
    finally:
        once_a_minute.remove(h.app.state.engine, counted)
    assert result['created_count'] == 92
    assert statements['SELECT'] <= 110, statements


def test_workspace_creation_with_171_series_has_bounded_sql_and_cpu(h):
    """A one-month draft with 171 active templates remains a single bounded batch."""
    definition = {
        'schema_version': 1, 'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [],
        'usual_assignees_fixed': False,
    }
    with transaction(h.app.state.engine, write=True) as db:
        rows = [m.RecurringSeries(id=m.uid(), department_id=h.seed['department_id'], name=f'Synthetic series {n}',
            assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 1),
            ends_on=date(2026, 11, 1), definition=definition) for n in range(171)]
        db.add_all(rows)
        db.flush()
        series_ids = [row.id for row in rows]
    statements = Counter()
    def counted(_connection, _cursor, statement, *_):
        statements[statement.split()[0].upper()] += 1
    once_a_minute.listen(h.app.state.engine, counted)
    try:
        result = h.command('coordinator', 'workspace.create', {
            'name': 'Synthetic 171-series draft', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'series_ids': series_ids,
        })
    finally:
        once_a_minute.remove(h.app.state.engine, counted)
    assert result['setup']['created'] == 684
    assert statements['SELECT'] <= 100, statements


@pytest.mark.cpu_budget
def test_large_series_expansion_cpu_budget(h):
    """The recurring expansion stays within its CPU budget."""
    value = {
        'name': 'Synthetic 93-day recurring CPU scale', 'starts_on': '2026-10-01', 'ends_on': '2027-01-01',
        'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'definition': {
            'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
            'days': [{'weekday': day, 'start_time': '08:00', 'end_time': '12:00'} for day in range(7)],
            'service_ids': [h.seed['services'][0]], 'default_person_ids': [h.seed['people'][0]],
            'usual_assignees_fixed': False,
        },
    }
    series = h.configure('recurring_series', value)['record']
    workspace = h.workspace('Synthetic recurring CPU scale', '2026-10-01', '2027-01-01')
    began = time.process_time()
    result = h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_id': series['id']},
                       revision=workspace['revision'])
    assert result['created_count'] == 92
    assert time.process_time() - began < 10


@pytest.mark.cpu_budget
def test_workspace_creation_cpu_budget(h):
    """Creating a draft from 171 active templates stays within its CPU budget."""
    definition = {
        'schema_version': 1, 'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [],
        'usual_assignees_fixed': False,
    }
    with transaction(h.app.state.engine, write=True) as db:
        rows = [m.RecurringSeries(id=m.uid(), department_id=h.seed['department_id'], name=f'Synthetic CPU series {n}',
            assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 1),
            ends_on=date(2026, 11, 1), definition=definition) for n in range(171)]
        db.add_all(rows)
        db.flush()
        series_ids = [row.id for row in rows]
    began = time.process_time()
    result = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic 171-series CPU draft', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
        'series_ids': series_ids,
    })
    assert result['setup']['created'] == 684
    assert time.process_time() - began < 10


def test_large_existing_draft_expansion_returns_pending_validation(h):
    """Adding to a large draft writes the delta and queues the full check."""
    workspace, *_ = scale_department(h, assigned=False)
    definition = {
        'schema_version': 1, 'timezone': 'Etc/GMT-2', 'anchor': '2026-10-01',
        'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}],
        'service_ids': [h.seed['services'][0]], 'default_person_ids': [],
        'usual_assignees_fixed': False,
    }
    with transaction(h.app.state.engine, write=True) as db:
        series = m.RecurringSeries(id=m.uid(), department_id=h.seed['department_id'], name='Synthetic pending series',
            assignment_type_id=h.seed['type'], location_id=h.seed['locations'][0], starts_on=date(2026, 10, 1),
            ends_on=date(2026, 11, 1), definition=definition)
        db.add(series)
        db.flush()
    result = h.command('coordinator', 'series.expand', {'workspace_id': workspace['id'], 'series_id': series.id},
                       revision=workspace['revision'])
    assert result['created_count'] == 4
    assert result['validation']['scope'] == 'command_changes'
    assert h.detail(workspace)['workspace']['validation_current'] is False
    while h.process_jobs():
        pass
    checked = h.detail(workspace)
    assert checked['workspace']['validation_current'] is True
    with transaction(h.app.state.engine) as db:
        job = db.scalar(select(m.Job).where(m.Job.workspace_id == workspace['id'], m.Job.kind == 'validation')
                        .order_by(m.Job.created_at.desc(), m.Job.seq.desc()))
        assert job.status == 'succeeded' and job.error_code is None

"""A catalogue preload must not grant authority or change which reference fails first."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, make_transient_to_detached

from apps.api import models as m
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services.planning import write_shift
from packages.contracts import schemas as s

START = datetime(2026, 10, 5, 8, tzinfo=UTC)
END = START + timedelta(hours=1)


def workspace():
    return m.Workspace(id=m.uid(), starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 11))


@pytest.mark.parametrize('bad_index,deleted,source', [
    (0, False, 'manual'), (1, False, 'manual'), (3, False, 'manual'), (3, True, 'import'),
])
def test_warm_references_are_still_scoped_before_setup_or_people(bad_index, deleted, source):
    actor = SimpleNamespace(department_id=m.uid())
    typ = m.AssignmentType(id=m.uid(), department_id=actor.department_id, definition={})
    location = m.Location(id=m.uid(), department_id=actor.department_id)
    services = [m.Service(id=m.uid(), department_id=actor.department_id) for _ in range(3)]
    references = [typ, location, *services]
    bad = references[bad_index]
    if not deleted:
        bad.department_id = m.uid()
    value = s.ShiftInput(assignment_type_id=typ.id, location_id=location.id, start=START, end=END,
                         service_ids=[row.id for row in services],
                         participants=[s.ParticipantInput(person_id=m.uid(), start=START, end=END)])
    with Session() as db:
        for row in references:
            make_transient_to_detached(row)
            db.add(row)
        if deleted:
            db.delete(bad)
        batch = {}
        with pytest.raises(Problem) as error:
            write_shift(db, actor, workspace(), value, batch=batch, source=source)
        assert (error.value.status, error.value.code, error.value.message) == (404, 'NOT_FOUND', 'Record not found')
        assert list(batch['inputs']) == [(type(row), row.id) for row in references[:bad_index]]
        assert not db.new and db.autoflush


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_catalogue_reads_per_pass_and_repeated_batch(h):
    actor = SimpleNamespace(department_id=h.seed['department_id'], organisation_id=h.seed['organisation_id'])
    engine = h.app.state.engine
    rota = workspace()
    with transaction(engine, write=True) as db:
        typ = m.AssignmentType(id=m.uid(), department_id=actor.department_id, name='Common duty',
                               starts_on=rota.starts_on, definition={'allow_shared_services': True,
                                                                    'shared_duty_reason': 'One team covers all'})
        services = [m.Service(id=m.uid(), department_id=actor.department_id, name=f'Service {i}',
                              starts_on=rota.starts_on) for i in range(s.MAX_SHIFT_SERVICES)]
        db.add_all([typ, *services])
    statements = []

    def capture(conn, cursor, statement, parameters, context, many):
        statements.append(statement)

    for count in (1, s.MAX_SHIFT_SERVICES):
        ids = [row.id for row in reversed(services[:count])]
        value = s.ShiftInput(assignment_type_id=typ.id, location_id=h.seed['locations'][0],
                             service_ids=ids, start=START, end=END)
        with transaction(engine) as db:
            organisation = db.get(m.Organisation, actor.organisation_id)
            batch = {'inputs': {'organisation': organisation}}
            statements.clear()
            event.listen(db.connection(), 'before_cursor_execute', capture)
            pending = m.Shift()
            db.add(pending)

            first = write_shift(db, actor, rota, value, batch=batch)
            assert len(statements) == 2, statements
            assert (first.assignment_type_id, first.location_id, first.type_snapshot['definition']) == (
                typ.id, value.location_id, typ.definition)
            assert [link.service_id for link in batch['links']] == ids
            statements.clear()
            write_shift(db, actor, rota, value, batch=batch)
            warm = {'inputs': {'organisation': organisation}}
            write_shift(db, actor, rota, value, batch=warm)
            assert not statements
            assert [link.service_id for link in warm['links']] == ids
            assert pending in db.new
            db.expunge(pending)


def test_missing_and_other_department_references_stop_at_the_first_bad_id(h):
    actor = SimpleNamespace(department_id=h.seed['department_id'], organisation_id=h.seed['organisation_id'])
    engine = h.app.state.engine
    rota = workspace()
    with transaction(engine, write=True) as db:
        other = m.Department(organisation_id=actor.organisation_id, name='Separate department')
        db.add(other)
        db.flush()
        foreign = m.Service(department_id=other.id, starts_on=rota.starts_on, name='Other service')
        db.add(foreign)
    typ, location = h.seed['type'], h.seed['locations'][0]
    first, last = h.seed['services'][:2]
    for type_id, location_id, bad_id, accepted in (
        (m.uid(), m.uid(), foreign.id, []),
        (typ, m.uid(), foreign.id, [(m.AssignmentType, typ)]),
        (typ, location, m.uid(), [(m.AssignmentType, typ), (m.Location, location), (m.Service, first)]),
        (typ, location, foreign.id, [(m.AssignmentType, typ), (m.Location, location), (m.Service, first)]),
    ):
        value = s.ShiftInput(assignment_type_id=type_id, location_id=location_id,
                             service_ids=[first, bad_id, last], start=START, end=END)
        with transaction(engine) as db:
            batch = {}
            with pytest.raises(Problem) as error:
                write_shift(db, actor, rota, value, batch=batch)
            assert (error.value.status, error.value.code, error.value.message) == (404, 'NOT_FOUND', 'Record not found')
            assert list(batch['inputs']) == accepted
            assert 'shifts' not in batch and 'links' not in batch

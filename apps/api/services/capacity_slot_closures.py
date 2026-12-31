"""Tenant-safe CRUD for durable capacity-slot absence evidence."""

from sqlalchemy import select

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain.time import aware
from .common import expected, scoped


def _shift(db, actor, shift_id):
    row = db.scalar(select(m.Shift).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
                    .join(m.Department, m.Department.id == m.Workspace.department_id)
                    .where(m.Shift.id == shift_id,
                           m.Department.id == actor.department_id,
                           m.Department.organisation_id == actor.organisation_id))
    require(row is not None, 'NOT_FOUND', 'Record not found', 404)
    return row


def _references(db, actor, value, shift):
    if value.service_id is not None:
        service = scoped(db, m.Service, value.service_id, actor)
        require(db.scalar(select(m.ShiftService.shift_id).where(
            m.ShiftService.shift_id == shift.id, m.ShiftService.service_id == service.id)) is not None,
                'INVALID_REFERENCE', 'The service is not assigned to this session', 422)
    if value.person_id is not None:
        scoped(db, m.Person, value.person_id, actor)
    if value.source_leave_id is not None:
        leave = scoped(db, m.Availability, value.source_leave_id, actor)
        require(leave.person_id == value.person_id, 'INVALID_REFERENCE',
                'The source leave does not belong to the closed person', 422)


def _bump_revision(db, actor):
    organisation = db.get(m.Organisation, actor.organisation_id)
    require(organisation is not None, 'NOT_FOUND', 'Record not found', 404)
    organisation.input_revision = (organisation.input_revision or 0) + 1


def create(db, actor, payload):
    value = s.CapacitySlotAbsenceClosureInput.model_validate(payload)
    shift = _shift(db, actor, value.shift_id)
    _references(db, actor, value, shift)
    require(aware(value.effective_start) < aware(shift.end) and aware(value.effective_end) > aware(shift.start),
            'INVALID_INTERVAL', 'The closure must overlap the session', 422)
    row = m.CapacitySlotAbsenceClosure(
        organisation_id=actor.organisation_id, department_id=actor.department_id,
        workspace_id=shift.workspace_id, **value.model_dump(mode='python'))
    db.add(row)
    db.flush()
    _bump_revision(db, actor)
    return {'record': record(row)}


def update(db, actor, closure_id, payload, expected_revision=None):
    value = s.CapacitySlotAbsenceClosureInput.model_validate(payload)
    row = scoped(db, m.CapacitySlotAbsenceClosure, closure_id, actor)
    require(row.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    expected(row, expected_revision)
    shift = _shift(db, actor, value.shift_id)
    _references(db, actor, value, shift)
    require(aware(value.effective_start) < aware(shift.end) and aware(value.effective_end) > aware(shift.start),
            'INVALID_INTERVAL', 'The closure must overlap the session', 422)
    previous = record(row)
    for key, val in value.model_dump(mode='python').items():
        setattr(row, key, val)
    row.workspace_id, row.department_id, row.organisation_id = shift.workspace_id, actor.department_id, actor.organisation_id
    row.revision += 1
    db.flush()
    _bump_revision(db, actor)
    return {'record': record(row), 'previous_value': previous}


def remove(db, actor, closure_id, expected_revision=None):
    row = scoped(db, m.CapacitySlotAbsenceClosure, closure_id, actor)
    require(row.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    expected(row, expected_revision)
    previous = record(row)
    # Closure evidence is append-only. A DELETE request retires the row so
    # snapshots stop applying it while audit/history can still reconstruct it.
    row.status = 'superseded'
    row.revision += 1
    db.flush()
    _bump_revision(db, actor)
    return {'removed': closure_id, 'previous_value': previous}

"""Tenant-safe CRUD for durable capacity-slot absence evidence."""

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain.time import aware
from .audit_log import record_event
from .common import expected, scoped
from .planning import require_open_draft
from .planning_groups import guard_change_authority
from .workspace_access import access_record

AUDITED = ('shift_id', 'service_id', 'person_id', 'capacity_slot_key', 'closure_scope', 'source_leave_id',
           'effective_start', 'effective_end', 'status')


def _shift(db, actor, shift_id):
    row = db.scalar(select(m.Shift).join(m.Workspace, m.Workspace.id == m.Shift.workspace_id)
                    .join(m.Department, m.Department.id == m.Workspace.department_id)
                    .where(m.Shift.id == shift_id,
                           m.Department.id == actor.department_id,
                           m.Department.organisation_id == actor.organisation_id))
    require(row is not None, 'NOT_FOUND', 'Record not found', 404)
    return row


def _require_editable(db, actor, workspace_id):
    """The guard of every other draft edit (`planning.draft`): a visible, open draft that this person may edit. A closure
    changes what a session offers, so in the integrated rota it needs the authority over session definitions."""
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    guard_change_authority(db, actor, workspace, None, session_definitions=True)
    require_open_draft(workspace)


def _require_interval(value, shift):
    """An active closure closes a place for the whole session. One for part of it would close nothing, because the person
    still works the rest and every rule keeps applying (capacity_absence.closures_in_force), so it is refused."""
    start, end = aware(value.effective_start), aware(value.effective_end)
    require(start < aware(shift.end) and end > aware(shift.start),
            'INVALID_INTERVAL', 'The closure must overlap the session', 422)
    require(value.status != 'active' or start <= aware(shift.start) and aware(shift.end) <= end,
            'INVALID_INTERVAL', 'The closure must cover the whole session. To close part of it, split the session first', 422)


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


def _audit(db, actor, action, row, reason, before=None):
    """Who changed which place, by id. The written reason stays in the record: it can describe someone's absence."""
    after = record(row)
    workspace = db.get(m.Workspace, row.workspace_id)
    if access_record(db, workspace)['visibility'] == 'private':
        record_event(db, actor, action, reason='Private draft operation', detail={'private': True})
        return
    record_event(db, actor, action, reason=reason, target_id=row.id,
                 changes={key: ((before or {}).get(key), after[key]) for key in AUDITED},
                 detail={'workspace_id': row.workspace_id, 'shift_id': row.shift_id})


def create(db, actor, payload):
    value = s.CapacitySlotAbsenceClosureInput.model_validate(payload)
    shift = _shift(db, actor, value.shift_id)
    _require_editable(db, actor, shift.workspace_id)
    _references(db, actor, value, shift)
    _require_interval(value, shift)
    row = m.CapacitySlotAbsenceClosure(
        organisation_id=actor.organisation_id, department_id=actor.department_id,
        workspace_id=shift.workspace_id, **value.model_dump(mode='python'))
    db.add(row)
    db.flush()  # the snapshot-input registry moves the organisation's input revision
    _audit(db, actor, 'capacity_closure.create', row, 'Capacity slot closure recorded')
    return {'record': record(row)}


def update(db, actor, closure_id, payload, expected_revision=None):
    value = s.CapacitySlotAbsenceClosureInput.model_validate(payload)
    row = scoped(db, m.CapacitySlotAbsenceClosure, closure_id, actor)
    require(row.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    _require_editable(db, actor, row.workspace_id)
    expected(row, expected_revision)
    shift = _shift(db, actor, value.shift_id)
    if shift.workspace_id != row.workspace_id:
        _require_editable(db, actor, shift.workspace_id)
    _references(db, actor, value, shift)
    _require_interval(value, shift)
    previous = record(row)
    for key, val in value.model_dump(mode='python').items():
        setattr(row, key, val)
    row.workspace_id, row.department_id, row.organisation_id = shift.workspace_id, actor.department_id, actor.organisation_id
    row.revision += 1
    db.flush()
    _audit(db, actor, 'capacity_closure.update', row, 'Capacity slot closure changed', previous)
    return {'record': record(row), 'previous_value': previous}


def remove(db, actor, closure_id, expected_revision=None):
    row = scoped(db, m.CapacitySlotAbsenceClosure, closure_id, actor)
    require(row.organisation_id == actor.organisation_id, 'NOT_FOUND', 'Record not found', 404)
    _require_editable(db, actor, row.workspace_id)
    expected(row, expected_revision)
    previous = record(row)
    # Closure evidence is append-only. A DELETE request retires the row so
    # snapshots stop applying it while audit/history can still reconstruct it.
    row.status = 'superseded'
    row.revision += 1
    db.flush()
    _audit(db, actor, 'capacity_closure.remove', row, 'Capacity slot closure retired', previous)
    return {'removed': closure_id, 'previous_value': previous}

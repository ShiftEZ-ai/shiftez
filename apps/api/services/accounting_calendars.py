"""Named accounting cadences. Writes use the audited, revision-checked command path."""
from sqlalchemy import or_, select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.serialization import record
from packages.contracts import schemas as s
from packages.domain.accounting_calendars import CadenceResolver, calendar_values
from .common import expected
from .organisation_settings import require_editor


def visible_clause(organisation_id, department_id):
    calendar = m.AccountingCalendar
    return (
        (calendar.organisation_id == organisation_id)
        & or_(calendar.department_id.is_(None), calendar.department_id == department_id)
    )


def visible(organisation_id, department_id):
    return select(m.AccountingCalendar).where(visible_clause(organisation_id, department_id))


def list_calendars(db, actor, offset, limit):
    calendar = m.AccountingCalendar
    return [record(row) for row in db.scalars(visible(actor.organisation_id, actor.department_id)
            .order_by(calendar.slug, calendar.effective_from, calendar.id).offset(offset).limit(limit))]


def resolve_effective_calendar(db, organisation_id, department_id, slug, day):
    rows = {row.id: record(row) for row in db.scalars(
        visible(organisation_id, department_id).where(m.AccountingCalendar.slug == slug))}
    try:
        resolver = CadenceResolver(calendar_values(row) for row in rows.values())
        selected = resolver.resolve_calendar_for_day(organisation_id, department_id, slug, day)
    except ValueError:
        require(False, 'NOT_FOUND', 'No accounting calendar in effect on this date', 404)
    return rows[selected.id]


def command(db, actor, command):
    require_role(actor, 'admin')
    if command.kind == 'accounting_calendar.create':
        require(command.target_id is None and command.expected_revision is None, 'CALENDAR_CREATE_TARGET',
                'Create a calendar without a target or revision')
    value = s.AccountingCalendarInput.model_validate(command.payload)
    calendar = m.AccountingCalendar
    require(value.department_id in (None, actor.department_id), 'NOT_FOUND', 'Department not found', 404)
    if value.department_id is None:
        require_editor(db, actor)
    scope = visible(actor.organisation_id, value.department_id)
    if value.payroll_calendar_id:
        require(db.scalar(scope.where(calendar.id == value.payroll_calendar_id)) is not None,
                'NOT_FOUND', 'Payroll calendar not found', 404)
    if command.kind == 'accounting_calendar.update':
        row = db.scalar(scope.where(calendar.id == command.target_id,
                                    calendar.department_id == value.department_id).with_for_update())
        require(row is not None, 'NOT_FOUND', 'Calendar not found', 404)
        expected(row, command.expected_revision)
        require(row.slug == value.slug, 'CALENDAR_SLUG', 'Create a separate calendar for a new slug')
        require(row.id != value.payroll_calendar_id, 'CALENDAR_PAYROLL', 'Choose a different payroll calendar')
    else:
        row = calendar(organisation_id=actor.organisation_id, created_by=actor.identity_id, revision=0)

    overlap = scope.where(calendar.department_id == value.department_id, calendar.slug == value.slug,
                          calendar.id != row.id,
                          or_(calendar.effective_to.is_(None), calendar.effective_to > value.effective_from))
    if value.effective_to:
        overlap = overlap.where(calendar.effective_from < value.effective_to)
    require(db.scalar(overlap.limit(1)) is None, 'CALENDAR_OVERLAP',
            'Another calendar with this slug already covers these dates', 409)
    for key, field in value.model_dump().items():
        setattr(row, key, field)
    row.updated_by = actor.identity_id
    row.revision += 1
    db.add(row)
    db.flush()
    return {'record': record(row)}

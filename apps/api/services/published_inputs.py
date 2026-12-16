"""Today's records for the inputs a publication recorded, read within its organisation and department only."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.serialization import record
from packages.domain.publication_inputs import input_changes, issued_inputs
from packages.domain.serialization import json_value

CATALOGUES = {'operating_calendars': m.OperatingCalendar, 'locations': m.Location, 'services': m.Service,
              'resource_pools': m.ResourcePool, 'date_sets': m.DateSet, 'types': m.AssignmentType}
# Only the columns the comparison can report (least privilege).
PERSON_COLUMNS = (m.Person.id, m.Person.display_name, m.Person.active, m.Person.inactive_from)
DEPARTMENT_COLUMNS = (m.Department.id, m.Department.name, m.Department.operating_calendar_id,
                      m.Department.weekend_days)


def publication_input_changes(db, publication, organisation_id):
    """INPUT CHANGED AFTER PUBLICATION advisories for one publication (team readers only; the caller checks)."""
    from apps.api.auth import department_person
    department = db.execute(select(*DEPARTMENT_COLUMNS).where(
        m.Department.id == publication.department_id, m.Department.organisation_id == organisation_id)).first()
    if department is None:
        # No owning department in this organisation: every current value is unavailable.
        return input_changes(publication.snapshot, {})
    issued = issued_inputs(publication.snapshot)
    current = {}
    for kind, model in CATALOGUES.items():
        ids = sorted(issued[kind])
        current[kind] = {row.id: record(row) for row in db.scalars(select(model).where(
            model.id.in_(ids), model.department_id == department.id))} if ids else {}
    current['department'] = ({department.id: _row(department)} if department.id in issued['department'] else {})
    people = sorted(issued['people'])
    current['people'] = {row.id: _row(row) for row in db.execute(select(*PERSON_COLUMNS).where(
        m.Person.id.in_(people), department_person(organisation_id, department.id)))} if people else {}
    return input_changes(publication.snapshot, current)


def _row(row):
    return {key: json_value(value) for key, value in row._mapping.items()}

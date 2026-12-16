"""Today's records for the inputs a publication recorded, read within the publication's organisation only."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.serialization import record
from packages.domain.publication_inputs import input_changes, issued_inputs

CATALOGUES = {'operating_calendars': m.OperatingCalendar, 'locations': m.Location, 'services': m.Service,
              'resource_pools': m.ResourcePool, 'date_sets': m.DateSet, 'types': m.AssignmentType}


def publication_input_changes(db, publication, organisation_id):
    """INPUT CHANGED AFTER PUBLICATION advisories for one publication (team readers only; the caller checks)."""
    from apps.api.auth import department_person
    from apps.api.snapshots import snapshot_department_ids
    issued = issued_inputs(publication.snapshot)
    department_ids = snapshot_department_ids(db, organisation_id)
    current = {}
    for kind, model in CATALOGUES.items():
        ids = sorted(issued[kind])
        current[kind] = {row.id: record(row) for row in db.scalars(select(model).where(
            model.id.in_(ids), model.department_id.in_(department_ids)))} if ids else {}
    current['department'] = {row.id: record(row) for row in db.scalars(select(m.Department).where(
        m.Department.id.in_(sorted(issued['department'])), m.Department.organisation_id == organisation_id))}
    people = sorted(issued['people'])
    current['people'] = {row.id: record(row, exclude=('pager',)) for row in db.scalars(select(m.Person).where(
        m.Person.id.in_(people), department_person(organisation_id, publication.department_id)))} if people else {}
    return input_changes(publication.snapshot, current)

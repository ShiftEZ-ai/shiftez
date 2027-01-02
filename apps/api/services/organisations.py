"""One way to make an organisation, for the first one (scripts/manage.py) and every later one (platform_organisations.py)."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import bind_organisation
from apps.api.settings import (
    new_department_display_settings,
    new_department_session_limits,
)
from packages.contracts import schemas as s


def first_department(db, organisation_id):
    """The home of organisation-wide history when there is no initiating department."""
    return db.scalar(select(m.Department).where(m.Department.organisation_id == organisation_id)
                     .order_by(m.Department.created_at, m.Department.id).limit(1))


def new_department_defaults():
    """Return the complete persisted settings for a newly provisioned department.

    Organisation provisioning and the department-create command must use one contract. Keeping the
    settings together prevents a new organisation from silently falling back to empty JSON values.
    """
    return {
        'generation_defaults': s.GenerationOptions().model_dump(mode='json'),
        'wish_settings': s.WishSettings().model_dump(mode='json'),
        'bulk_settings': s.BulkSettings().model_dump(mode='json'),
        'display_settings': new_department_display_settings(),
        **new_department_session_limits(),
    }


def provision(db, *, name, timezone=None, week_start, department_name, organisation_id=None):
    """Add an organisation and its first department with the default settings, and bind this unit of work to it."""
    from .contacts import seed as seed_contacts
    from .event_defaults import seed_department
    from .hierarchical_settings import new_organisation_timezone
    from .leave_types import seed as seed_leave_types
    from .scoring_defaults import seed as seed_scoring_defaults

    zone = new_organisation_timezone(db, timezone)
    organisation = m.Organisation(id=organisation_id or m.uid(), name=name, timezone=zone.value, week_start=week_start)
    bind_organisation(db, organisation.id)
    db.add(organisation)
    db.flush()
    department = m.Department(organisation_id=organisation.id, name=department_name, **new_department_defaults())
    db.add(department)
    db.flush()
    seed_department(db, department)
    seed_leave_types(db, department.id)
    seed_contacts(db, department.id)
    seed_scoring_defaults(db, department.id)
    return organisation, department

"""Department readers. Never use these projections to select process targets."""
from itertools import batched

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import department_person, department_roles
from .common import NAMED_PER_READ

OUTSIDE_PERSON = 'A person in another department'


def reader_people(actor):
    return select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id))


def reader_ids(db, actor, ids):
    return {pid for batch in batched(sorted(set(ids)), NAMED_PER_READ)
            for pid in db.scalars(reader_people(actor).where(m.Person.id.in_(batch)))}


def reader_identities(db, actor, *, bindings, identities):
    """Use today's department grants even when the message targets a past or future occurrence."""
    active = department_roles(db, actor.department_id, effective=False, bindings=bindings)
    unlinked = [i.id for i in identities if i.person_id is None and i.id in active]
    return select(m.Identity.id).where(m.Identity.person_id.in_(reader_people(actor)) |
                                       (m.Identity.person_id.is_(None) & m.Identity.id.in_(unlinked)))

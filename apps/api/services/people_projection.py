"""Department readers. Never use these projections to select process targets."""
from itertools import batched

from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import department_person
from .common import NAMED_PER_READ

OUTSIDE_PERSON = 'A person in another department'


def reader_people(actor):
    return select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id))


def reader_ids(db, actor, ids):
    return {pid for batch in batched(sorted(set(ids)), NAMED_PER_READ)
            for pid in db.scalars(reader_people(actor).where(m.Person.id.in_(batch)))}


def reader_identities(actor):
    """A sign-in without a person is scoped by its department role, never by its login name."""
    identity, binding = m.Identity, m.RoleBinding
    bound = select(binding.id).where(binding.department_id == actor.department_id,
                                      binding.identity_id == identity.id).exists()
    return select(identity.id).where(identity.person_id.in_(reader_people(actor)) |
                                     (identity.person_id.is_(None) & bound))

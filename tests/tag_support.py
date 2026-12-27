"""People with tags, set up in the database as the app leaves them (services/tags.py sync_person)."""
from sqlalchemy import select

from apps.api import models as m


def hold_tags(db, department_id, person_id, *names):
    """The person holds these tags of the department: each name on the person, a tag of that name, and their membership."""
    db.get(m.Person, person_id).tags = [*names]
    known = {tag.name.lower(): tag for tag in db.scalars(select(m.Tag).where(m.Tag.department_id == department_id))}
    for name in names:
        tag = known.get(name.lower())
        if tag is None:
            tag = known[name.lower()] = m.Tag(department_id=department_id, name=name, labels=['people'])
            db.add(tag)
            db.flush()
        db.add(m.TagMember(department_id=department_id, tag_id=tag.id, kind='people', member_id=person_id))

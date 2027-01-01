"""The person card's duty-team read projects only the fields it renders."""
import re

from sqlalchemy import event, select

from apps.api import models as m
from apps.api.auth import authenticate
from apps.api.db import transaction
from apps.api.services import person_card


def test_person_card_participant_projection_matches_full_rows_and_columns(h):
    person_ids = set(h.seed['people'])
    statements = []

    def capture(_connection, _cursor, statement, *_args):
        if ' from people ' in ' '.join(statement.lower().split()):
            statements.append(statement)

    event.listen(h.app.state.engine, 'before_cursor_execute', capture)
    try:
        with transaction(h.app.state.engine) as db:
            actor = authenticate(db, h.client('coordinator').cookies['rota_session'], settings=h.settings)
            projected = person_card._participant_names(db, actor, person_ids)
            full = {person.id: {'person_id': person.id, 'display_name': person.display_name,
                                'short_code': person.short_code}
                    for person in db.scalars(select(m.Person).where(m.Person.id.in_(person_ids),
                        person_card.department_person(actor.organisation_id, actor.department_id)))}
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', capture)

    assert projected == full
    participant_sql = [statement for statement in statements
                       if re.search(r'select\s+people\.id\s*,\s*people\.display_name\s*,\s*people\.short_code\s+from\s+people',
                                    ' '.join(statement.lower().split()))]
    assert len(participant_sql) == 1, statements
    sql = ' '.join(participant_sql[0].lower().split())
    assert 'people.staff_number' not in sql and 'people.email' not in sql

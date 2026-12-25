"""Published reads open a snapshot only when they must, after the reader's access is known, and never change it."""
import copy
import re
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import publication_facts

BOTH = pytest.mark.parametrize('database', ['h', pytest.param('pg', marks=pytest.mark.postgres)])


@contextmanager
def statements(engine):
    seen = []

    def note(_connection, _cursor, statement, *_):
        seen.append(' '.join(statement.split()))
    event.listen(engine, 'before_cursor_execute', note)
    try:
        yield seen
    finally:
        event.remove(engine, 'before_cursor_execute', note)


def published(h):
    """The ID of a newly published rota with one duty."""
    return h.publish(h.shift(h.workspace())['workspace'])['publication_id']


def snapshot_reads(seen):
    return [sql for sql in seen if re.search(r'publications\.(snapshot|validation)', sql)]


@BOTH
def test_publication_list_reads_names_once_and_filters_first(request, database):
    h = request.getfixturevalue(database)
    issued = published(h)
    first = h.get('coordinator', '/api/publications')
    assert [row['id'] for row in first['publications']] == [issued]
    assert first['publications'][0]['name'] == 'Independent acceptance fixture'
    with statements(h.app.state.engine) as seen:
        assert h.get('coordinator', '/api/publications') == first
    assert not snapshot_reads(seen)
    # A warm cache shows nothing to a person who is not on the rota, in the list or by its ID.
    with transaction(h.app.state.engine, write=True) as db:
        on = set(db.scalars(select(m.PublicationPerson.person_id)))
        other = next(pid for pid in h.seed['people'] if pid not in on)
        db.get(m.Identity, h.seed['identities']['staff']).person_id = other
    assert h.get('staff', '/api/publications') == {'publications': []}
    with statements(h.app.state.engine) as seen:
        for path in ('', '/coverage'):
            refused = h.get('staff', f"/api/publications/{issued}{path}", status=404)
            assert refused['error']['message'] == 'Publication not found'
        assert h.get('staff', f"/api/reports/{issued}", status=404)['error']['message'] == 'Publication not found'
    assert not snapshot_reads(seen)


def test_publication_facts_belong_to_one_department_and_stay_bounded(h, monkeypatch):
    issued = published(h)
    h.get('coordinator', f'/api/publications/{issued}')
    with transaction(h.app.state.engine) as db:
        publication = db.get(m.Publication, issued)
        keys = [key for key in publication_facts._publication_facts if key[2] == issued]
        assert keys and {key[1] for key in keys} == {publication.department_id}
        monkeypatch.setattr(publication_facts, '_LIMIT', 1)
        counts = publication_facts.issued_counts(db, publication)
        counts['must'] = -1  # a caller owns what it is given
        assert publication_facts.issued_counts(db, publication)['must'] != -1
        assert len(publication_facts._publication_facts) == 1


@pytest.mark.parametrize('role', ['coordinator', 'approver', 'staff'])
def test_reading_a_publication_leaves_its_stored_snapshot_alone(h, monkeypatch, role):
    issued = published(h)
    from apps.api.services import schedule_view
    held = []
    flags = schedule_view.publication_session_flags

    def keep(db, actor, publication, shifts, zone):
        held.append((publication, copy.deepcopy(publication.snapshot)))
        return flags(db, actor, publication, shifts, zone)
    monkeypatch.setattr(schedule_view, 'publication_session_flags', keep)
    with transaction(h.app.state.engine) as db:
        stored = copy.deepcopy(db.get(m.Publication, issued).snapshot)
    h.get(role, f"/api/publications/{issued}")
    (publication, before), = held
    assert before == publication.snapshot == stored

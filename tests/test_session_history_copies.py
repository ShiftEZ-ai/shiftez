"""One session's history is found in the kept copies of its rota, never by loading the whole copies."""
import copy
from contextlib import contextmanager

import pytest
from sqlalchemy import event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.session_history import kept_versions
from apps.api.snapshots import workspace_content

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


@BOTH
def test_kept_versions_equal_the_whole_copies(request, database):
    h = request.getfixturevalue(database)
    w = h.shift(h.workspace(), people=h.seed['people'][:2])['workspace']
    shift = h.detail(w)['shifts'][0]['id']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        now = workspace_content(db, row)

        def version(**changes):
            content = copy.deepcopy(now)
            content['shifts'][0].update(changes)
            return content
        gone = {**copy.deepcopy(now), 'shifts': []}
        # The session's ID beside the list of sessions is not the session, and a changed copy differs from its neighbours.
        named = {**copy.deepcopy(gone), 'workspace': {**now['workspace'], 'review_snapshot': {'shift_id': shift}}}
        moved = version(end='2026-10-04T13:00:00+02:00')
        copies = [now, moved, copy.deepcopy(moved), version(locked=True, type_snapshot={'name': 'Ünïcode "quoted"'}),
                  gone, named, copy.deepcopy(now), copy.deepcopy(now), gone]
        db.add_all([m.ChangeSet(workspace_id=w['id'], actor_id=h.seed['identities']['coordinator'], before_snapshot=content,
                                resulting_content_revision=row.content_revision, reason=f'Edit {i}')
                    for i, content in enumerate(copies)])
    with transaction(h.app.state.engine) as db:
        current = workspace_content(db, db.get(m.Workspace, w['id']))['shifts'][0]
        for limit in (3, 60):
            sets = list(db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id'])
                                   .order_by(m.ChangeSet.created_at.desc(), m.ChangeSet.seq.desc()).limit(limit)))
            for session_id, record in ((shift, current), (shift, None), ('not-in-this-rota', None)):
                expected = [(s.id, next((r for r in s.before_snapshot['shifts'] if r['id'] == session_id), None)) for s in sets]
                assert [(s.id, held) for s, held in kept_versions(db, w['id'], session_id, record, limit)] == expected
        assert kept_versions(db, 'no-such-rota', shift, current, 60) == []


@BOTH
def test_session_history_never_loads_a_whole_copy(request, database):
    h = request.getfixturevalue(database)
    w = h.shift(h.shift(h.workspace())['workspace'], start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00')['workspace']
    shift = h.detail(w)['shifts'][0]['id']
    url = f"/api/workspaces/{w['id']}/shifts/{shift}/history"
    h.get('coordinator', url)
    with statements(h.app.state.engine) as seen:
        assert [row['changes'] for row in h.get('coordinator', url)['entries']] == [['Session created']]
    copies = [sql for sql in seen if 'before_snapshot' in sql]
    assert len(copies) == 1 and copies[0].startswith('WITH RECURSIVE')

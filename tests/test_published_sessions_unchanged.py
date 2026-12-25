"""A schedule window that has not changed is answered from its revision stamp, on both databases."""
from contextlib import contextmanager

import pytest
from sqlalchemy import event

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
def test_unchanged_published_sessions_answer_without_reading_duties(request, database):
    h = request.getfixturevalue(database)
    h.publish(h.shift(h.workspace())['workspace'])
    for role in ('coordinator', 'staff'):
        client, path = h.client(role), '/api/schedule/sessions?start=2026-10-04&end=2026-10-11'
        first = client.get(path)
        assert first.status_code == 200 and first.json()['shifts']
        with statements(h.app.state.engine) as seen:
            again = client.get(path, headers={'If-None-Match': first.headers['etag']})
        assert again.status_code == 304
        assert not [sql for sql in seen if 'FROM assignments' in sql and 'assignments.source_run_id' in sql]

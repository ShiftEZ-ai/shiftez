"""Department currency must match the database, including trial writes that never commit."""
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, select, update

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import common


@pytest.fixture
def engine():
    engine = create_engine('sqlite://')
    try:
        for model in (m.Organisation, m.Department, m.Service, m.DefinitionHistory, m.WorkspaceBaseline):
            model.__table__.create(engine)
        with engine.begin() as conn:
            conn.execute(m.Organisation.__table__.insert(), [
                {'id': 'org', 'name': 'First'}, {'id': 'other', 'name': 'Second'}])
            conn.execute(m.Department.__table__.insert(), [
                {'id': 'b', 'organisation_id': 'org', 'name': 'B', 'revision': 4, 'catalogue_revision': 6},
                {'id': 'a', 'organisation_id': 'org', 'name': 'A', 'revision': 2, 'catalogue_revision': 3},
                {'id': 'c', 'organisation_id': 'other', 'name': 'C', 'revision': 7, 'catalogue_revision': 9}])
            conn.execute(m.Service.__table__.insert().values(
                id='service', department_id='a', name='Service', starts_on=date(2025, 1, 1)))
        yield engine
    finally:
        engine.dispose()


def _workspace():
    return m.Workspace(id='draft', department_id='a', revision=3, content_revision=2, status='draft',
                       starts_on=date(2030, 1, 1), ends_on=date(2030, 1, 8))


def _change_service(db, reason, *, extra=None):
    actor = SimpleNamespace(identity_id='author', department_id='a', organisation_id='org')
    service = db.get(m.Service, 'service')
    service.revision += 1
    common.history_many(db, actor, [('services', service, reason)], snapshot_extra=extra)


def test_stamps_share_the_ordered_projection_across_history_writes(engine):
    statements = []
    event.listen(engine, 'before_cursor_execute', lambda _conn, _cursor, sql, *_: statements.append(sql))
    with transaction(engine, write=True) as db:
        workspace = _workspace()
        first = snapshots.preparation_stamp(db, workspace)
        assert first['department_revisions'] == [['a', 2, 3], ['b', 4, 6]]
        assert snapshots.preparation_stamp(db, workspace) == first
        _change_service(db, 'Changed')
        second = snapshots.preparation_stamp(db, workspace)
        assert second['department_revisions'] == [['a', 2, 4], ['b', 4, 6]]
        assert second['validation_stamp'][-5] == 4
        assert snapshots.preparation_stamp(db, workspace) == second
        assert first['department_revisions'] == [['a', 2, 3], ['b', 4, 6]]
        assert not snapshots.currency_match(first, second)
        ordered = [sql for sql in statements if 'FROM departments' in sql and 'ORDER BY departments.id' in sql]
        assert len(ordered) == 1


def _current(db, org='org'):
    rows = snapshots._org_department_revisions(db, org)
    expected = db.execute(select(m.Department.id, m.Department.revision, m.Department.catalogue_revision)
                          .where(m.Department.organisation_id == org).order_by(m.Department.id))
    assert rows == tuple(tuple(row) for row in expected)
    return rows


def test_history_tracks_dirty_department_and_rollback_of_released_savepoint(engine):
    with transaction(engine, write=True) as db:
        dept = db.get(m.Department, 'a')
        before = _current(db)
        assert dept.catalogue_revision == 3
        trial = db.begin_nested()
        with db.begin_nested():
            _change_service(db, 'Trial')
            assert dept.catalogue_revision == 4
            assert _current(db)[0] == ('a', 2, 4)
        assert _current(db)[0] == ('a', 2, 4)
        trial.rollback()
        assert _current(db) == before
        assert dept.catalogue_revision == 3
        assert db.scalar(select(m.DefinitionHistory.id)) is None

        dept.name = 'Edited'
        assert dept in db.dirty
        _change_service(db, 'Saved')
        assert (dept.catalogue_revision, dept.name) == (4, 'Edited')
        assert _current(db)[0] == ('a', 2, 4)
        history = db.scalars(select(m.DefinitionHistory)).one()
        assert (history.actor_id, history.reason, history.object_revision) == ('author', 'Saved', 2)
        assert history.snapshot['revision'] == 2


def test_flush_and_session_dml_invalidate_even_revision_only_updates(engine):
    with transaction(engine, write=True) as db:
        assert _current(db, 'other') == (('c', 7, 9),)
        assert _current(db, 'org') == (('a', 2, 3), ('b', 4, 6))
        dept = db.get(m.Department, 'b')
        dept.revision += 1
        with db.no_autoflush:
            assert _current(db)[1] == ('b', 4, 6)
            assert dept in db.dirty
        assert _current(db)[1] == ('b', 5, 6)
        db.execute(update(m.Department).where(m.Department.organisation_id == 'org')
                   .values(catalogue_revision=m.Department.catalogue_revision + 2))
        assert _current(db) == (('a', 2, 5), ('b', 5, 8))
        assert _current(db, 'other') == (('c', 7, 9),)
        added = m.Department(id='d', name='New', organisation_id='org')
        db.add(added)
        db.flush()
        assert _current(db)[-1] == ('d', 1, 1)
        db.delete(added)
        assert _current(db) == (('a', 2, 5), ('b', 5, 8))


def test_session_reuse_after_outer_rollback_starts_fresh(engine):
    with transaction(engine, write=True) as db:
        before = _current(db)
        _change_service(db, 'Rolled back')
        assert _current(db)[0] == ('a', 2, 4)
        db.rollback()
        assert _current(db) == before
        assert db.scalar(select(m.DefinitionHistory.id)) is None


def test_approval_order_matches_returned_catalogue_counter(engine, monkeypatch):
    monkeypatch.setattr(common, 'RULE_PROVENANCE_WRITER', True)
    with transaction(engine, write=True) as db:
        assert _current(db)[0] == ('a', 2, 3)
        for counter in (4, 5):
            _change_service(db, 'Approved', extra={'approval_transition': True})
            assert _current(db)[0] == ('a', 2, counter)
        history = db.scalars(select(m.DefinitionHistory).order_by(m.DefinitionHistory.object_revision))
        assert [row.snapshot['approval_order'] for row in history] == [[4, 0], [5, 0]]


@pytest.mark.parametrize('snapshot', [False, True])
def test_sqlite_only_reuses_reads_inside_a_database_transaction(engine, snapshot):
    statements = []
    event.listen(engine, 'before_cursor_execute', lambda _conn, _cursor, sql, *_: statements.append(sql))
    with transaction(engine, snapshot=snapshot) as db:
        for _ in range(2):
            assert snapshots._org_department_revisions(db, 'other') == (('c', 7, 9),)
        reads = [sql for sql in statements if 'FROM departments' in sql]
        assert len(reads) == (1 if snapshot else 2)


@pytest.mark.postgres
@pytest.mark.parametrize('snapshot', [False, True])
def test_postgres_visibility_tracks_read_isolation(pg, snapshot):
    org = pg.seed['organisation_id']
    ident = pg.seed['department_id']
    engine = pg.app.state.engine
    with transaction(engine, snapshot=snapshot) as reader:
        before = _current(reader, org)
        with transaction(engine, write=True) as writer:
            writer.execute(update(m.Department).where(m.Department.id == ident)
                           .values(catalogue_revision=m.Department.catalogue_revision + 1))
        after = _current(reader, org)
        assert after == tuple((did, rev, cat + int(did == ident and not snapshot)) for did, rev, cat in before)
        assert any(did == ident for did, _, _ in after)

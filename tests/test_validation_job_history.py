"""Validation summaries read one attempt per rota, even with long or tied histories."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, event, insert, select
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateTable

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.services.rota_summary import checking_workspaces, validation_job_stamp
from tests.clock_support import freeze_clock


@pytest.mark.parametrize('skewed', [False, True])
def test_validation_history_work(monkeypatch, skewed):
    now = freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=UTC))
    engine = create_engine('sqlite://')
    ids = ['first', 'second', 'third', 'fourth']
    history = [dict(id=f'{wid}-{i}', workspace_id=wid, department_id='dept', requested_by='user',
                    kind='validation', status='succeeded', input_fingerprint='test', input_snapshot={},
                    created_at=now - timedelta(seconds=i))
               for wid in ids for i in range(64 if skewed else 256)]
    if skewed:
        # Most attempts in other departments share the requested rotas' newest timestamp.
        history.extend(dict(history[0], id=f'other-{d}-{i}', department_id=f'd-{d}', workspace_id=f'w-{d}',
                            created_at=now - timedelta(seconds=max(0, i - 384)))
                       for d in range(8) for i in range(512))
    with engine.begin() as conn:
        # The planner chooses between equal indexes by their order, and Table.create() has none: it reads them from a set.
        # By name they give the plan of a migrated database.
        conn.execute(CreateTable(m.Job.__table__))
        for index in sorted(m.Job.__table__.indexes, key=lambda index: index.name):
            index.create(conn)
        m.RecordInsertion.__table__.create(conn)
        conn.execute(insert(m.Job), history)
        conn.execute(insert(m.RecordInsertion), [dict(table_name='jobs', record_id=row['id']) for row in history])
        conn.exec_driver_sql("ANALYZE")
        queries, steps = [], []
        event.listen(conn, 'before_cursor_execute', lambda *args: queries.append(args[2]))
        raw = conn.connection.driver_connection
        with Session(conn) as db:
            raw.set_progress_handler(lambda: steps.append(1), 100)
            try:
                result = checking_workspaces(db, ids)
                batch_steps = len(steps) * 100
                steps.clear()
                stamp = validation_job_stamp(db, department_id='dept')
            finally:
                raw.set_progress_handler(None, 0)
        assert result == {wid: dict(checking=False, check_status='succeeded', check_queued_at=now.isoformat(),
                                    check_started_at=None, check_completed_at=None) for wid in ids}
        assert stamp == ((), 'fourth-0')
        assert len(queries) == 2
        # SQLite VM instructions, independent of host speed. Ranking all attempts took 111k,
        # and resolving insertion order for every job in the department stamp took 32k.
        assert batch_steps < 50_000, batch_steps
        assert len(steps) * 100 < (15_000 if skewed else 25_000), len(steps) * 100
    engine.dispose()


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_latest_validation_and_in_flight_stamp(h, monkeypatch):
    from apps.api.auth import Actor
    from apps.api.services.workspace_access import append_access, shared_scope
    from apps.api.services.workspace_reads import worker_summary_etag

    now = freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=UTC))
    old, finish = now - timedelta(days=1), now + timedelta(seconds=1)
    dept, user = h.seed['department_id'], h.seed['identities']['coordinator']
    actor = Actor(user, dept, h.seed['organisation_id'], 'Coordinator', frozenset({'coordinator'}), None, 's')
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, actor.organisation_id)

        def workspace(name, department=dept):
            row = m.Workspace(name=name, department_id=department, created_by=user, last_edited_by=user,
                              starts_on=old.date(), ends_on=now.date())
            db.add(row)
            db.flush()
            return row

        def attempt(w, job_id, status, at, kind='validation', **values):
            db.execute(insert(m.Job), dict(id=job_id, kind=kind, status=status, created_at=at,
                department_id=w.department_id, workspace_id=w.id, requested_by=user, input_fingerprint='test',
                input_snapshot={'validation_request_key': job_id}, **values))

        first, second, third = workspace('Refused'), workspace('Expired'), workspace('Failed')
        other = m.Department(organisation_id=actor.organisation_id, name='Other')
        db.add(other)
        db.flush()
        attempt(first, 'z', 'running', now, started_at=now)
        attempt(first, 'a', 'failed', now, error_code='CHECK_NOT_STARTED', completed_at=finish)
        # Exercise the migrated insert trigger before relying on its tie-breaker.
        order = dict(db.execute(select(m.Job.id, m.Job.seq).where(m.Job.workspace_id == first.id)).all())
        assert order['z'] < order['a']
        attempt(first, 'b', 'queued', old, attempts=1)
        attempt(first, 'generation', 'succeeded', finish, kind='generation')
        attempt(second, 'c', 'queued', old)
        attempt(third, 'd', 'failed', old, started_at=old, completed_at=now)
        attempt(workspace('Outside', other.id), 'outside', 'queued', finish)

        assert checking_workspaces(db, []) == {}
        assert checking_workspaces(db, [first.id, second.id, third.id, first.id, 'missing']) == {
            first.id: dict(checking=False, check_status='not_started', check_queued_at=now.isoformat(),
                           check_started_at=None, check_completed_at=finish.isoformat()),
            second.id: dict(checking=False, check_status='not_started', check_queued_at=old.isoformat(),
                            check_started_at=None, check_completed_at=None),
            third.id: dict(checking=False, check_status='failed', check_queued_at=old.isoformat(),
                           check_started_at=old.isoformat(), check_completed_at=now.isoformat()),
        }
        assert validation_job_stamp(db, workspace_id='missing') == ((), None)
        assert validation_job_stamp(db, workspace_id=first.id) == ((('b', 'queued'), ('z', 'running')), 'a')
        expected = ((('b', 'queued'), ('c', 'not_started'), ('z', 'running')), 'a')
        assert validation_job_stamp(db, department_id=dept) == expected
        private = workspace('Private')
        append_access(db, actor, private, 'private', 'sandbox', 'Synthetic draft')
        attempt(private, 'hidden', 'queued', finish)
        assert checking_workspaces(db, [private.id]) == {
            private.id: dict(checking=True, check_status='queued', check_queued_at=finish.isoformat(),
                             check_started_at=None, check_completed_at=None)}
        with shared_scope(db, actor):
            assert checking_workspaces(db, [private.id]) == {}
            assert validation_job_stamp(db, department_id=dept) == expected
        tag = worker_summary_etag(db, actor, first)
        db.get(m.Job, 'c').status = 'failed'
        db.flush()
        assert worker_summary_etag(db, actor, first) == tag
        db.get(m.Job, 'z').status = 'succeeded'
        db.flush()
        assert worker_summary_etag(db, actor, first) != tag

"""Home selects the last successful generation before inspecting its result."""
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import create_engine, insert
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.auth import Actor
from apps.api.services.job_reads import proposals
from apps.api.services.workspace_access import shared_scope


def test_single_draft_proposal_work_with_retained_successes():
    actor = Actor('planner', 'dept', 'org', 'Planner', frozenset({'coordinator'}), None, 'session')
    workspace = dict(id='draft', status='draft', department_id=actor.department_id,
                     name='Draft', starts_on=date(2026, 1, 1), ends_on=date(2026, 2, 1),
                     created_by=actor.identity_id, last_edited_by=actor.identity_id)
    draft = m.Workspace(**workspace)
    start = datetime(2026, 1, 1, tzinfo=UTC)
    result = {'status': 'candidate_feasible', 'additions': [], 'removals': [], 'optimality_proven': False}
    runs = [dict(id=f'run-{i}', workspace_id=draft.id, department_id=actor.department_id,
                 requested_by=actor.identity_id, kind='generation', status='succeeded',
                 created_at=start + timedelta(minutes=i), supersedes=[], input_fingerprint='fp',
                 input_snapshot={'generation_engine': 'cp_sat'}, result=result) for i in range(200)]
    # Insertion order breaks the tie.
    runs.append({**runs[-1], 'id': 'latest'})
    engine = create_engine('sqlite://')
    tables = [m.Workspace, m.WorkspaceAccessVersion, m.Job, m.RecordInsertion]
    m.Base.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    with Session(engine) as db, shared_scope(db, actor):
        conn = db.connection()
        conn.execute(insert(m.Workspace), workspace)
        conn.execute(insert(m.Job), runs)
        conn.execute(insert(m.RecordInsertion), [dict(table_name='jobs', record_id=r['id']) for r in runs])
        # With statistics SQLite can scan the successes in insertion order and sort them.
        conn.exec_driver_sql('ANALYZE')
        raw = conn.connection.driver_connection
        steps, statements = [], []
        raw.set_trace_callback(statements.append)
        raw.set_progress_handler(lambda: steps.append(1), 100)
        try:
            found = proposals(db, actor, [draft])
        finally:
            raw.set_progress_handler(None, 0)
            raw.set_trace_callback(None)
        assert found[draft.id]['job_id'] == 'latest'
        assert found[draft.id]['currency'] == 'unknown'
        assert len(statements) == 1
        # Allow ample headroom for planner variation while catching repeated history scans.
        assert len(steps) * 100 < 50_000, len(steps) * 100

        # A later live run with an unfilled marker must still supersede the winner.
        conn.execute(insert(m.Job), {**runs[-1], 'id': 'live', 'created_at': start + timedelta(minutes=200),
                                     'status': 'running', 'result': None, 'supersedes': None})
        assert proposals(db, actor, [draft])[draft.id]['currency'] == 'superseded'

        # The latest success is final even if its result cannot be offered again.
        conn.execute(insert(m.Job), {**runs[-1], 'id': 'done', 'created_at': start + timedelta(minutes=201),
                                     'result': {**result, 'applied': True}})
        assert proposals(db, actor, [draft]) == {}

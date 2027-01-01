"""The existing published draft supplies one verified baseline before an edit."""
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import models as m, snapshots, workspace_baselines
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import planning_preparation, published_changes
from . import once_a_minute
from .test_published_change_single_edit_perf import _seed_published_rota, both


def test_prepared_add_rechecks_metadata_without_fetching_payload_on_retry_or_stale_replay(monkeypatch):
    plan = {'kind': 'publication.change', 'seed': 'edit', 'checks': []}
    workspace = m.Workspace(id='draft', department_id='dept', base_publication_id='pub', status='draft',
                            revision=2, content_revision=2, starts_on=date(2030, 8, 1), ends_on=date(2030, 8, 5))
    parents = {m.Department: m.Department(id='dept', organisation_id='org'),
               m.Organisation: m.Organisation(id='org', timezone='UTC')}
    payload = {'departments': {'dept': {}}}
    row = m.WorkspaceBaseline(id='first', workspace_id=workspace.id, schema_version=1, included_sources=[],
                              canonical_payload=payload, payload_hash=snapshots.snapshot_hash(payload))
    reads = []

    def latest(db, workspace_id, *, include_payload=True):
        assert workspace_id == workspace.id
        reads.append(include_payload)
        return row

    def gather(db, workspace, *, _edit_sources, **options):
        baseline, verified = _edit_sources['draft_inputs']
        return {'baseline': baseline.id, 'inputs': verified}

    monkeypatch.setattr(m, 'now', lambda: datetime(2026, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(workspace_baselines, 'latest', latest)
    monkeypatch.setattr(snapshots, '_gather_snapshot', gather)

    def attempt(replay):
        with Session() as db:
            monkeypatch.setattr(db, 'connection', lambda: SimpleNamespace(info={}))
            monkeypatch.setattr(db, 'get_bind', lambda: SimpleNamespace(engine=db))
            monkeypatch.setattr(db, 'get', lambda model, ident: parents[model])
            monkeypatch.setattr(db, 'execute', lambda query: [])
            monkeypatch.setattr(db, 'scalar', lambda query: 2)
            planning_preparation.bind(db, plan, replay=replay)
            return snapshots.domain_snapshot(db, workspace, _before_published_edit=True)

    expected = {'baseline': row.id, 'inputs': payload}
    assert attempt(False) == expected
    assert attempt(False) == expected
    planning_preparation.restore_replay(plan)
    assert attempt(True) == expected
    assert attempt(True) == expected
    row.id = 'replacement'
    with pytest.raises(Problem) as stale:
        attempt(True)
    assert (stale.value.status, stale.value.code) == (409, 'STALE_INPUTS')
    assert reads == [True, False, False, False, False]

    plan = {'kind': 'publication.change', 'seed': 'next-edit', 'checks': []}
    row.canonical_payload = {}
    with pytest.raises(Problem) as corrupt:
        attempt(False)
    assert (corrupt.value.status, corrupt.value.code) == (409, 'BASELINE_INVALID')


@both
def test_second_published_add_reads_one_baseline_and_rechecks_identity_in_writer(h, monkeypatch, request):
    publication, shifts = _seed_published_rota(h, n_days=2)
    person = h.seed['people'][2]

    def add(shift, revision=None):
        return h.command('coordinator', 'publication.change', {
            'kind': 'add', 'shift_id': shift['id'], 'person_id': person, 'reason': 'Add extra cover',
        }, target=publication, revision=revision, hydrate_validation=False)

    draft = add(shifts[0])['workspace']
    engine = h.app.state.engine
    with transaction(engine) as db:
        workspace = db.get(m.Workspace, draft['id'])
        expected = snapshots._domain_snapshot(db, workspace, include_fairness=False,
                                              include_objectives=False, include_manifest=False)

    statements, reads = [], []
    original = published_changes.domain_snapshot

    def count(_connection, _cursor, statement, *_):
        statements.append(' '.join(statement.split()))

    def before_edit(db, workspace, **options):
        start = len(statements)
        data = original(db, workspace, **options)
        queries = statements[start:]
        baselines = ['workspace_baselines.canonical_payload' in sql for sql in queries
                     if 'FROM workspace_baselines ' in sql and 'ORDER BY workspace_baselines.workspace_revision' in sql]
        # An extra parent reload would offset the saved baseline read.
        for table in ('departments', 'organisations'):
            assert sum(f'FROM {table} WHERE {table}.id =' in sql for sql in queries) <= 1
        reads.append((db.info['_planning_preparation']['replay'], baselines))
        assert data == expected
        return data

    monkeypatch.setattr(published_changes, 'domain_snapshot', before_edit)
    once_a_minute.listen(engine, count)
    try:
        saved = add(shifts[1], draft['revision'])
    finally:
        once_a_minute.remove(engine, count)
    request.node.user_properties.append(('second_add_sql', len(statements)))
    # The conditional payload SELECT also covers a process-cache hit. The writer needs only metadata.
    assert reads == [(False, [True]), (True, [False])]
    assert saved['workspace']['revision'] == draft['revision'] + 1
    assert saved['change'] == saved['changes'][-1]
    with transaction(engine) as db:
        assigned = db.scalars(select(m.Assignment.shift_id).join(m.Shift).where(
            m.Shift.workspace_id == draft['id'], m.Assignment.person_id == person))
        assert set(assigned) == set(expected['focus_ids'])
        assert len(db.scalars(select(m.AuditEvent.id).where(
            m.AuditEvent.action == 'publication.change', m.AuditEvent.target_id == publication)).all()) == 2

"""Regression tests for transaction-local read projection memoization."""
from contextlib import contextmanager

import pytest
from sqlalchemy import delete, event
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.db import _invalidate_snapshot_input_caches, transaction
from apps.api.services import read_projections
from packages.domain.input_manifest import digest


@contextmanager
def _capture_projection_selects(engine):
    selects = []

    def before_execute(_conn, _cursor, statement, _parameters, _context, _many):
        sql = statement.lstrip().upper()
        if sql.startswith('SELECT') and 'WORKSPACE_READ_PROJECTIONS' in sql:
            selects.append(statement)

    event.listen(engine, 'before_cursor_execute', before_execute)
    try:
        yield selects
    finally:
        event.remove(engine, 'before_cursor_execute', before_execute)


def test_clean_read_reuses_per_workspace_memo_across_batch_and_single_reads(h):
    w1 = h.workspace('Memo batch one')['id']
    w2 = h.workspace('Memo batch two')['id']
    w3 = h.workspace('Memo batch three')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'workspace_id': workspace_id, 'count': len(builds)}

    with transaction(engine) as db, _capture_projection_selects(engine) as selects:
        batch = read_projections.cached(db, [w1, w2], 'direct_checks', {w1: 'stamp-1', w2: 'stamp-2'}, build)
        assert set(batch) == {w1, w2}
        assert len(selects) == 1
        assert builds == sorted([w1, w2])
        assert '_read_projection_memo' in db.info
        assert 'read_projection_inputs' not in db.info

        # Single-workspace read hits the prior batch read with zero extra SQL,
        # even when audience is passed explicitly as the resolved default digest.
        single = read_projections.cached(
            db, [w1], 'direct_checks', {w1: 'stamp-1'}, build, audience=digest(None))
        assert single == {w1: batch[w1]}
        assert len(selects) == 1
        assert builds == sorted([w1, w2])

        # Mixed batch queries and builds only the unmemoized workspace.
        mixed = read_projections.cached(db, [w1, w3], 'direct_checks', {w1: 'stamp-1', w3: 'stamp-3'}, build)
        assert mixed[w1] == batch[w1]
        assert mixed[w3]['workspace_id'] == w3
        assert len(selects) == 2
        assert builds == [*sorted([w1, w2]), w3]


def test_stamp_change_forces_fresh_projection_query_and_build(h):
    w1 = h.workspace('Memo stamp change')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'version': len(builds)}

    with transaction(engine) as db, _capture_projection_selects(engine) as selects:
        first = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        second = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-2'}, build)

        assert first == {w1: {'version': 1}}
        assert second == {w1: {'version': 2}}
        assert builds == [w1, w1]
        assert len(selects) == 2


@pytest.mark.parametrize('activation', [False, True])
def test_expired_value_is_rebuilt_once_even_with_a_matching_memo_stamp(h, activation):
    wid = h.workspace('Review deadline')['id']
    builds = []

    def build(_wid):
        builds.append(now)
        return {'expires': now + 1}

    with transaction(h.app.state.engine) as db:
        db.info['_activation_read'] = activation

        def read():
            return read_projections.cached(db, [wid], 'timed', {wid: 'unchanged'}, build,
                                           value_current=lambda value: now < value['expires'])[wid]

        now = 1
        assert read() == read() == {'expires': 2}
        now = 2
        assert read() == read() == {'expires': 3}
        assert builds == [1, 2]


def test_memo_isolates_caller_mutations_from_subsequent_hits(h):
    w1 = h.workspace('Memo mutation isolation')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'workspace_id': workspace_id, 'nested': {'items': [1, 2]}}

    with transaction(engine) as db, _capture_projection_selects(engine) as selects:
        first = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        first[w1]['decorated'] = True
        first[w1]['nested']['items'].append(99)

        second = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert second == {w1: {'workspace_id': w1, 'nested': {'items': [1, 2]}}}
        second[w1]['nested']['items'].append(100)

        third = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert third == {w1: {'workspace_id': w1, 'nested': {'items': [1, 2]}}}
        assert builds == [w1]
        assert len(selects) == 1


def test_rota_write_never_reads_or_writes_projection_memo(h):
    w1 = h.workspace('Memo rota write bypass')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    with transaction(engine, write=True) as db:
        memo_key = (digest(None), 'direct_checks', w1, 'stamp-1')
        db.info['_read_projection_memo'] = {memo_key: {'stale': True}}

        first = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        second = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)

        assert first == {w1: {'build': 1}}
        assert second == {w1: {'build': 2}}
        assert builds == [w1, w1]
        assert db.info['_read_projection_memo'] == {memo_key: {'stale': True}}


@pytest.mark.parametrize('mutation', ['new', 'dirty', 'deleted'])
def test_unflushed_session_changes_bypass_projection_memo(h, mutation):
    w1 = h.workspace(f'Memo bypass {mutation}')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    # Seed a deletable row in this department for the db.deleted case.
    with transaction(engine, write=True) as db:
        tag = m.Tag(department_id=h.seed['department_id'], name=f'memo-bypass-{mutation}')
        db.add(tag)
        db.flush()
        tag_id = tag.id

    with transaction(engine) as db:
        initial = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert initial == {w1: {'build': 1}}
        snapshot_memo = dict(db.info['_read_projection_memo'])

        if mutation == 'new':
            db.add(m.Tag(department_id=h.seed['department_id'], name='unflushed-new-tag'))
            assert db.new
        elif mutation == 'dirty':
            ws = db.get(m.Workspace, w1)
            ws.name = 'Unflushed dirty rename'
            assert db.dirty
        else:
            db.delete(db.get(m.Tag, tag_id))
            assert db.deleted

        bypassed = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert bypassed == {w1: {'build': 2}}
        assert builds == [w1, w1]
        assert db.info['_read_projection_memo'] == snapshot_memo
        db.rollback()


@pytest.mark.parametrize('flag', [
    {'_planner_preview': True},
    {'_planning_preparation': {'kind': 'workspace.merge.apply', 'replay': False}},
])
def test_preview_and_preparation_bypass_projection_memo(h, flag):
    w1 = h.workspace('Memo preview prep bypass')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    with transaction(engine) as db, _capture_projection_selects(engine) as selects:
        memo_key = (digest(None), 'direct_checks', w1, 'stamp-1')
        db.info['_read_projection_memo'] = {memo_key: {'stale_memo': True}}
        db.info.update(flag)

        first = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        second = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)

        assert first == {w1: {'build': 1}}
        assert second == {w1: {'build': 2}}
        assert builds == [w1, w1]
        assert len(selects) == 2
        assert db.info['_read_projection_memo'] == {memo_key: {'stale_memo': True}}


def test_activation_read_uses_activation_cache_only_and_ignores_projection_memo(h):
    w1 = h.workspace('Memo activation read')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    with transaction(engine) as db:
        memo_key = (read_projections.CANONICAL_AUDIENCE, 'fingerprint', w1, 'stamp-1')
        db.info['_read_projection_memo'] = {memo_key: {'stale_memo': True}}
        db.info['_activation_read'] = True

        first = read_projections.cached(db, [w1], 'fingerprint', {w1: 'stamp-1'}, build)
        second = read_projections.cached(db, [w1], 'fingerprint', {w1: 'stamp-1'}, build)

        assert first == second == {w1: {'build': 1}}
        assert builds == [w1]
        assert ('fingerprint', w1, 'stamp-1') in db.info['_activation_projection_cache']
        assert db.info['_read_projection_memo'] == {memo_key: {'stale_memo': True}}


def test_memo_evicts_on_invalidate_flush_dml_and_savepoint_rollback(h):
    w1 = h.workspace('Memo lifecycle eviction')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    with transaction(engine) as db, _capture_projection_selects(engine) as selects:
        # 1) Explicit _invalidate_snapshot_input_caches eviction.
        read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert '_read_projection_memo' in db.info
        _invalidate_snapshot_input_caches(db)
        assert '_read_projection_memo' not in db.info
        read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert len(selects) == 2

        # 2) ORM flush eviction (even for an excluded attribute that does not bump revisions).
        ws = db.get(m.Workspace, w1)
        ws.name = 'Flushed rename clears memo'
        db.flush()
        assert '_read_projection_memo' not in db.info
        read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert len(selects) == 3

        # 3) Session DML eviction.
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.workspace_id == w1))
        assert '_read_projection_memo' not in db.info
        read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert len(selects) == 4
        assert len(builds) == 2

        # 4) Savepoint rollback eviction (after_soft_rollback).
        with pytest.raises(RuntimeError, match='abort savepoint'):
            with db.begin_nested():
                raise RuntimeError('abort savepoint')
        assert '_read_projection_memo' not in db.info
        read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert len(selects) == 5

        db.rollback()


def test_memo_evicts_on_transaction_commit_and_rollback_reuse(h):
    w1 = h.workspace('Memo transaction end eviction')['id']
    engine = h.app.state.engine
    builds = []

    def build(workspace_id):
        builds.append(workspace_id)
        return {'build': len(builds)}

    with Session(engine, expire_on_commit=False) as db, _capture_projection_selects(engine) as selects:
        first = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert first == {w1: {'build': 1}}
        assert '_read_projection_memo' in db.info
        assert len(selects) == 1

        # Commit ends the outer transaction (after_transaction_end) and clears the memo.
        db.commit()
        assert '_read_projection_memo' not in db.info

        second = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert second == {w1: {'build': 1}}  # Re-read from persisted WorkspaceReadProjection row.
        assert len(selects) == 2
        assert '_read_projection_memo' in db.info

        # Rollback also ends the outer transaction and clears the memo.
        db.rollback()
        assert '_read_projection_memo' not in db.info

        third = read_projections.cached(db, [w1], 'direct_checks', {w1: 'stamp-1'}, build)
        assert third == {w1: {'build': 1}}
        assert len(selects) == 3
        assert builds == [w1]

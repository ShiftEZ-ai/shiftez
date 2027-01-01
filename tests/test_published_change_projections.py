"""A prepared edit stores the final check once, including when Undo cancels the last change."""
from unittest.mock import Mock

import pytest
from sqlalchemy import event
from sqlalchemy.dialects import sqlite
from sqlalchemy.orm import Session, make_transient_to_detached
from sqlalchemy.orm.attributes import set_committed_value

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import workspace_reads as reads
from apps.api.services.read_projections import CANONICAL_AUDIENCE


def _check(token):
    return dict(scope='published_changes', fingerprint=token, findings=[], coverage=[], valid=True,
                evaluated_at='2026-10-03T07:00:00+00:00', input_manifest={'token': token})


@pytest.fixture
def replay():
    workspace = m.Workspace(id='draft', base_publication_id='issued', status='draft', revision=4,
                            content_revision=2, accepted_issues=[], rule_adjustments=[], target_overrides=[],
                            validation=_check('old'))
    workspace.older_problems_stop = False
    workspace.absence_can_publish_uncovered = True
    make_transient_to_detached(workspace)
    with Session() as session:
        session.add(workspace)
        plan = dict(kind='publication.change', replay=True, checks=[object()], next_check=0,
                    validation_baselines={workspace.id: workspace.validation})
        session.info['_planning_preparation'] = plan
        yield session, workspace, plan, Mock(dialect=sqlite.dialect())


def _writes(connection):
    return [call.args[0].compile(dialect=connection.dialect).params
            for call in connection.execute.call_args_list if call.args[0].is_insert]


@pytest.mark.parametrize('kind', ['publication.change', 'publication.change.undo'])
def test_replay_skips_only_previous_check_and_preserves_final_write(replay, kind):
    session, workspace, plan, connection = replay
    workspace.revision += 1
    workspace.content_revision += 1
    # Compare both paths on the same two mapper events, including a settings change.
    ordinary = Mock(dialect=connection.dialect)

    def flush():
        del session.info['_planning_preparation']
        reads.store_check(None, ordinary, workspace)
        session.info['_planning_preparation'] = plan
        reads.store_check(None, connection, workspace)

    plan['kind'] = kind
    flush()
    set_committed_value(workspace, 'revision', workspace.revision)
    set_committed_value(workspace, 'content_revision', workspace.content_revision)
    plan['next_check'] = 1
    workspace.older_problems_stop = True
    workspace.absence_can_publish_uncovered = False
    workspace.validation = _check('new')
    flush()

    before, after = _writes(ordinary), _writes(connection)
    assert [row['value']['fingerprint'] for row in before] == ['old', 'new']
    assert after == before[1:]
    assert after[0]['stamp'] == reads.check_stamp(session, workspace)
    assert after[0]['value'] == reads.check_projection(workspace, workspace.validation,
                                                      stops=True, absence_uncovered=False)
    assert [call.args[0].is_delete for call in connection.execute.call_args_list] == [False, True]


@pytest.mark.parametrize('case', [
    'ended', 'revision_only', 'no_check', 'not_final', 'consumed', 'other_workspace', 'clear', 'deferred',
])
def test_replay_keeps_required_writes_even_without_a_later_flush(replay, case):
    session, workspace, plan, connection = replay
    workspace.revision += 1
    if case == 'ended':
        plan.update(kind='publication.change.undo', checks=[], validation_baselines={})
    elif case != 'revision_only':
        workspace.content_revision += 1
    if case == 'no_check':
        plan['checks'] = []
    elif case == 'not_final':
        plan['checks'].append(object())
    elif case == 'consumed':
        plan['next_check'] = 1
    elif case == 'other_workspace':
        plan['validation_baselines'] = {'other': {}}
    elif case == 'clear':
        workspace.validation = None
    elif case == 'deferred':
        session.expire(workspace, ['validation'])
        connection.scalar.return_value = _check('stored')
        workspace.rule_adjustments = [{'policy_id': 'rule', 'reason': 'Review this adjustment'}]

    reads.store_check(None, connection, workspace)
    check = _check('stored') if case == 'deferred' else workspace.validation
    assert connection.scalar.call_count == int(case == 'deferred')
    assert connection.execute.call_count == 1 + int(case in {'clear', 'deferred'})
    stored, = _writes(connection)
    assert stored['stamp'] == reads.check_stamp(session, workspace, validation=check)
    assert stored['value'] == reads.check_projection(workspace, check, stops=False, absence_uncovered=True)


@pytest.mark.parametrize('h', ['sqlite', 'postgresql'], indirect=True)
def test_cancel_and_undo_write_one_current_projection_per_existing_draft(h):
    from .test_published_changes import issued, stage_cancellation

    publication, shifts = issued(h)
    engine = h.app.state.engine
    projection = m.WorkspaceReadProjection
    first = stage_cancellation(h, publication, shifts[0])
    wid = first['workspace']['id']
    key = (wid, CANONICAL_AUDIENCE, 'stored_check')
    writes = []

    def record(conn, cursor, statement, parameters, context, executemany):
        if context.isinsert and context.compiled.statement.table is projection.__table__:
            writes.extend(row['stamp'] for row in context.compiled_parameters
                          if row.get('workspace_id') == wid and row.get('kind') == 'stored_check')

    def verify(reply, *, cold=False):
        with transaction(engine) as db:
            workspace = db.get(m.Workspace, wid)
            stored = db.get(projection, key)
            assert workspace.revision == reply['workspace']['revision']
            assert stored.stamp == reads.check_stamp(db, workspace)
            if not cold:
                assert writes == [stored.stamp]
                writes.clear()
            stops, uncovered = reads._setting(db, workspace, workspace.validation)
            assert stored.value == reads.check_projection(workspace, workspace.validation,
                                                         stops=stops, absence_uncovered=uncovered)
            assert db.get(projection, (wid, CANONICAL_AUDIENCE, 'warm')) is None

    def warm():
        with transaction(engine, write=True) as db:
            db.add(projection(workspace_id=wid, audience=CANONICAL_AUDIENCE, kind='warm', value={'synthetic': True}))

    verify(first, cold=True)
    event.listen(engine, 'before_cursor_execute', record)
    try:
        warm()
        second = stage_cancellation(h, publication, shifts[1], first['workspace']['revision'])
        verify(second)
        current = second
        for change in (second, first):
            warm()
            current = h.command('coordinator', 'publication.change.undo', {
                'change_id': change['change']['id'], 'reason': 'Restore the duty'},
                target=publication, revision=current['workspace']['revision'])
            verify(current)
    finally:
        event.remove(engine, 'before_cursor_execute', record)

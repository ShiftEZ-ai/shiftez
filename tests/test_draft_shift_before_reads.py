"""A staged shift update can hand off its raw, pre-edit sessions once, within the same request."""
from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from apps.api import models as m, snapshots
from apps.api.auth import Actor
from apps.api.db import DatabaseWriteTimeout, transaction
from apps.api.services import planning, planning_preparation as preparation
from packages.contracts.schemas import Command


@pytest.fixture
def staged_edit(monkeypatch):
    """Exercise save_shift up to its first authority comparison, without a database."""
    actor = Actor('planner', 'department', 'org', 'Planner', frozenset({'coordinator'}), None, 'session')
    workspace = m.Workspace(id=m.uid(), department_id=actor.department_id, status='draft', revision=3,
                            content_revision=2, name='Draft')
    shift = m.Shift(id=m.uid(), workspace_id=workspace.id, revision=1)
    command = Command(kind='shift.update', expected_revision=workspace.revision, payload={
        'workspace_id': workspace.id, 'shift_id': shift.id, 'assignment_type_id': m.uid(), 'location_id': m.uid(),
        'service_ids': [], 'start': '2026-10-04T08:00:00Z', 'end': '2026-10-04T12:00:00Z'})
    plan = {'kind': command.kind, 'checks': []}
    rows = [{'id': shift.id, 'participants': [{'person_id': 'person', 'fixed': True}], 'service_ids': ['service']}]
    reads = []

    class Compared(Exception):
        pass

    def compare(db, actor, workspace, before, **kwargs):
        raise Compared(before)

    def read(db, workspace_id):
        reads.append(workspace_id)
        return deepcopy(rows)

    monkeypatch.setattr(planning, 'draft', lambda *args: workspace)
    monkeypatch.setattr(planning, 'require_change_authority', compare)
    monkeypatch.setattr(snapshots, 'full_shifts', read)
    monkeypatch.setattr(snapshots, 'workspace_shifts', read)
    monkeypatch.setattr(snapshots, 'closure_reasons', lambda db, shifts: {'closure': db.info['reason']})

    def run(replay, *, who=actor, pending=None, written=False, **info):
        with Session() as db:
            preparation.bind(db, plan, replay=replay)
            db.info.update(workspace_actor=who, rota_organisation_id=who.organisation_id,
                           reason='now' if replay else 'then', **info)
            connection = SimpleNamespace(info={'rota_write': {'deadline': 10, 'snapshot_epoch': int(written)}}
                                         if replay else {})
            db.connection = lambda: connection
            db.get = lambda *args: shift
            if pending is not None:
                db.add(pending)
            with pytest.raises(Compared) as captured:
                planning.save_shift(db, who, command, update=True)
            return captured.value.args[0]

    return SimpleNamespace(run=run, actor=actor, workspace=workspace, shift=shift, rows=rows, reads=reads, plan=plan)


def test_only_the_first_writer_uses_the_detached_sessions(staged_edit):
    edit = staged_edit
    before = edit.run(False)
    before['shifts'][0]['participants'].clear()
    preparation.restore_replay(edit.plan)
    edit.workspace.name = 'Current name'
    saved = edit.run(True)
    assert edit.reads == [edit.workspace.id]
    assert saved['shifts'] == edit.rows
    assert saved['workspace']['name'] == 'Current name'
    assert saved[snapshots.CLOSURE_REASONS_KEY] == {'closure': 'now'}
    saved['shifts'][0]['service_ids'].clear()
    assert edit.run(True)['shifts'] == edit.rows
    assert edit.reads == [edit.workspace.id] * 2


@pytest.mark.parametrize('replay', [False, True])
def test_a_pass_that_stops_before_save_cannot_leave_a_copy_for_a_retry(staged_edit, replay):
    edit = staged_edit
    edit.run(False)
    if replay:
        preparation.restore_replay(edit.plan)
    with Session() as interrupted:
        preparation.bind(interrupted, edit.plan, replay=replay)
    if not replay:
        preparation.restore_replay(edit.plan)
    edit.rows[0]['service_ids'].clear()
    assert edit.run(True)['shifts'] == edit.rows
    assert edit.reads == [edit.workspace.id] * 2


@pytest.mark.parametrize('change', [
    'revision', 'content_revision', 'access_version_id', 'shift_revision', 'identity_id', 'organisation_id',
    'department_id', 'workspace_shared_only', 'base_publication_id', '_planner_preview', 'bulk', 'written',
    m.Shift, m.ShiftService, m.Assignment, m.CapacitySlotAbsenceClosure,
])
def test_changed_scope_or_pending_edits_read_current_sessions(staged_edit, change):
    edit = staged_edit
    edit.run(False)
    preparation.restore_replay(edit.plan)
    edit.rows[0]['participants'].clear()
    options = {}
    if isinstance(change, type):
        options['pending'] = change()
    elif change in ('identity_id', 'organisation_id', 'department_id'):
        options['who'] = replace(edit.actor, **{change: 'other'})
        if change == 'department_id':
            edit.workspace.department_id = 'other'
    elif change in ('workspace_shared_only', '_planner_preview', 'written', 'bulk'):
        options[change] = {} if change == 'bulk' else True
    elif change == 'shift_revision':
        edit.shift.revision += 1
    else:
        setattr(edit.workspace, change, 42 if change.endswith('revision') else 'changed')
    assert edit.run(True, **options)['shifts'] == edit.rows
    assert edit.reads == [edit.workspace.id] * 2


@pytest.mark.parametrize('step', ['serialize', 'restore'])
def test_deadline_stops_the_handoff(staged_edit, step):
    def expired():
        raise DatabaseWriteTimeout()

    edit = staged_edit
    with pytest.raises(DatabaseWriteTimeout):
        if step == 'serialize':
            edit.run(False, _check_budget=expired)
        else:
            edit.run(False)
            preparation.restore_replay(edit.plan, expired)
    assert edit.run(True)['shifts'] == edit.rows
    assert edit.reads == [edit.workspace.id] * 2


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_command_handoff_matches_live_sessions_and_preserves_rest_audit_and_undo(h, monkeypatch):
    from tests.test_assignment_override_reason import payload

    first, second = h.seed['people'][:2]
    h.policy({'kind': 'min_rest', 'hours': 24})
    w = h.shift(h.workspace(), people=[first])['workspace']
    span = {'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00'}
    w = h.shift(w, **span, people=[])['workspace']
    original = h.detail(w)['shifts']
    target = next(row for row in original if not row['participants'])
    content = snapshots.workspace_content
    reused = []

    def compare(db, workspace, *, shifts=None):
        result = content(db, workspace, shifts=shifts)
        if shifts is not None and db.info.get('_draft_edit_action') == 'shift.update':
            assert db.connection().info.get('rota_write')
            assert result == content(db, workspace)
            reused.append(workspace.id)
        return result

    monkeypatch.setattr(snapshots, 'workspace_content', compare)
    reason = 'Synthetic cover change'

    def edit(person, status=200):
        value = payload(h, w, target, **span, people=[person], override_reason=reason)
        return h.command('coordinator', 'shift.update', value, target['id'], w['revision'], status=status)

    refused = edit(first, 422)['error']
    assert refused['code'] == 'EDIT_INVALID'
    assert 'MIN_REST' in {finding['code'] for finding in refused['details']['findings']}
    assert h.detail(w)['shifts'] == original
    saved = edit(second)['workspace']
    assert reused == [w['id'], w['id']]
    assert saved['content_revision'] == w['content_revision'] + 1
    changed = next(row for row in h.detail(saved)['shifts'] if row['id'] == target['id'])
    assert [p['person_id'] for p in changed['participants']] == [second]
    with transaction(h.app.state.engine) as db:
        event = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action == 'shift.update', m.AuditEvent.target_id == target['id'],
            m.AuditEvent.outcome == 'success')).one()
        assert (event.actor_id, event.reason) == (h.seed['identities']['coordinator'], reason)
    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Restore the open duty'},
                       saved['id'], saved['revision'])['workspace']
    assert h.detail(undone)['shifts'] == original


def test_concurrent_edit_between_trial_and_writer_wins(h, monkeypatch):
    from tests.test_prepared_assignment_edit import between
    from tests.test_prepared_planning_reuse import edit_payload

    w = h.shift(h.workspace())['workspace']
    shift, = h.detail(w)['shifts']
    winner = []

    def other_save():
        winner.append(h.command('coordinator', 'shift.update', edit_payload(w, shift, minutes=10),
                                shift['id'], w['revision'])['workspace'])

    between(monkeypatch, other_save)
    refused = h.command('coordinator', 'shift.update', edit_payload(w, shift), shift['id'], w['revision'], status=409)
    assert refused['error']['code'] == 'STALE_REVISION'
    current = h.detail(w)
    assert current['workspace']['revision'] == winner[0]['revision'] == w['revision'] + 1
    assert current['shifts'][0]['end'] == edit_payload(w, shift, minutes=10)['end']

"""Shift saves can share a read within a transaction, never a decision between transactions."""

import pytest
from sqlalchemy import event, select

from apps.api import commands, models as m
from apps.api.db import transaction
from apps.api.services import planning, planning_preparation
from packages.contracts.schemas import Command
from tests.governance_support import second_department
from tests.test_be18_command_latency import optional_type, worker_up
from tests.test_be_wave4_draft_actions import edit_command, post
from tests.test_fix_list_performance import actor
from tests.test_planning_groups_drafts import private


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_change_list_guard_and_draft_read_share_one_statement(h):
    owner = actor(h)
    draft = private(h)
    statements = []

    def count(_conn, _cursor, statement, *_):
        statements.append(statement)

    for kind in ('shift.create', 'shift.update'):
        command = Command(kind=kind, payload={'workspace_id': draft['id']})
        statements.clear()
        with transaction(h.app.state.engine) as db:
            db.info.update(workspace_actor=owner, _request_parents={})
            connection = db.connection()
            event.listen(connection, 'before_cursor_execute', count)
            try:
                commands.require_workspace_command(db, owner, command)
                row = planning.draft(db, owner, draft['id'], draft['revision'])
                assert row.id == draft['id'] and db.info['private_workspace_ids'] == {row.id}
                assert len(statements) == 1
                assert 'publication_change_lists' in statements[0] and 'workspaces.validation' in statements[0]

                # A precondition may already hold the draft. It still needs a fresh guard but no second payload.
                statements.clear()
                commands.require_workspace_command(db, owner, command)
                assert planning.draft(db, owner, row.id, row.revision) is row
                assert len(statements) == 1
                assert 'publication_change_lists' in statements[0] and 'workspaces.validation' not in statements[0]
            finally:
                event.remove(connection, 'before_cursor_execute', count)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_change_list_created_between_trial_and_write_blocks_either_target(h, monkeypatch):
    publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    draft = h.workspace(start='2026-10-12', end='2026-10-19')
    prepare = planning_preparation.prepare_then_replay
    trials = []

    def protect_after_trial(kind, *args, **kwargs):
        plan = prepare(kind, *args, **kwargs)
        trials.append(kind)
        with transaction(h.app.state.engine, write=True) as db:
            # Membership alone is authoritative, even on a workspace with no base publication.
            assert db.get(m.Workspace, draft['id']).base_publication_id is None
            db.add(m.PublicationChangeList(department_id=h.seed['department_id'],
                                           workspace_id=draft['id'], publication_id=publication))
        return plan

    with monkeypatch.context() as patch:
        patch.setattr(planning_preparation, 'prepare_then_replay', protect_after_trial)
        denied = h.shift(draft, start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00', status=409)
    assert trials == ['shift.create']
    assert denied['error']['code'] == 'PUBLICATION_CHANGE_LIST'
    # An unknown payload workspace must not mask a protected explicit target, even before payload validation.
    denied = h.command('coordinator', 'shift.create', {'workspace_id': m.uid()}, target=draft['id'], status=409)
    assert denied['error']['code'] == 'PUBLICATION_CHANGE_LIST'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, draft['id']).revision == draft['revision']
        assert db.scalar(select(m.Shift.id).where(m.Shift.workspace_id == draft['id'])) is None


def test_shift_save_private_and_shared_draft_rejections(h):
    draft = private(h)
    assert h.shift(draft, role='admin', status=404)['error']['code'] == 'NOT_FOUND'
    shared = h.command('coordinator', 'workspace.share', {'reason': 'Share this draft for viewing'},
                       draft['id'], draft['revision'])['workspace']
    assert h.shift(shared, role='admin', status=403)['error']['code'] == 'DRAFT_OWNER_ONLY'
    second_department(h)
    assert h.shift(shared, role='separate-admin', status=404)['error']['code'] == 'NOT_FOUND'
    assert not h.detail(shared)['shifts']


def test_writer_reauthorizes_after_trial_and_audits_revocation(h, monkeypatch):
    draft = h.workspace()
    coordinator = h.seed['identities']['coordinator']
    prepare = planning_preparation.prepare_then_replay

    def revoke_after_trial(*args, **kwargs):
        plan = prepare(*args, **kwargs)
        with transaction(h.app.state.engine, write=True) as db:
            binding = db.scalar(select(m.RoleBinding).where(
                m.RoleBinding.identity_id == coordinator, m.RoleBinding.role == 'coordinator'))
            binding.revoked = True
        return plan

    monkeypatch.setattr(planning_preparation, 'prepare_then_replay', revoke_after_trial)
    assert h.shift(draft, status=403)['error']['code'] == 'FORBIDDEN'
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Workspace, draft['id']).revision == draft['revision']
        refusal, = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == draft['id'], m.AuditEvent.action == 'command.refused'))
        assert refusal.actor_id == coordinator and refusal.outcome == 'denied'
        assert refusal.detail['error_code'] == 'FORBIDDEN' and refusal.detail['command_kind'] == 'shift.create'
        assert refusal.request_id == refusal.correlation_id and refusal.trace_id


def test_assignment_save_keeps_receipt_audit_context_and_stale_revision(h):
    typ = optional_type(h)
    draft = h.shift(h.workspace(), typ=typ)['workspace']
    shift = h.detail(draft)['shifts'][0]
    worker_up(h)
    command = edit_command(draft, shift, [])
    command['payload'].pop('override_reason')
    key = m.uid()
    response = h.client('coordinator').post('/api/commands', json=command, headers={
        'idempotency-key': key, 'x-trace-id': 'synthetic-shift-save'})
    assert response.status_code == 200, response.text
    saved = response.json()
    assert saved['workspace']['revision'] == draft['revision'] + 1
    assert post(h, command, key=key)['receipt_id'] == saved['receipt_id']
    changed = edit_command(draft, shift, shift['participants'])
    assert post(h, changed, key=key, status=409)['error']['code'] == 'IDEMPOTENCY_CONFLICT'
    stale = post(h, command, status=409)['error']
    assert stale['code'] == 'STALE_REVISION' and stale['details']['stale'] is True
    assert h.detail(draft)['shifts'][0]['participants'] == []
    with transaction(h.app.state.engine) as db:
        audit, = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.detail['receipt_id'].as_string() == saved['receipt_id']))
        assert audit.action == 'shift.update' and audit.outcome == 'success'
        assert audit.actor_id == h.seed['identities']['coordinator']
        assert (audit.organisation_id, audit.department_id) == (h.seed['organisation_id'], h.seed['department_id'])
        assert audit.request_id == response.headers['x-correlation-id']
        assert audit.trace_id == 'synthetic-shift-save'

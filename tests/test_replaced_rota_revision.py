"""A publication that takes the place of an earlier one changes that rota too: its revision rises with its new status."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import swap_automation, transition
from .test_published_changes import change


def rota_of(h, publication):
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, db.get(m.Publication, publication).workspace_id)
        return row.id, row.status, row.revision


def evidence(h, publication, workspace):
    """What the replaced rota was approved and published with, stored and as its readers open it."""
    issued = h.get('coordinator', f'/api/publications/{publication}')
    with transaction(h.app.state.engine) as db:
        approvals = [(row.id, row.revision, row.content_revision) for row in db.scalars(
            select(m.Approval).where(m.Approval.workspace_id == workspace).order_by(m.Approval.id))]
        review = db.get(m.Workspace, workspace).review_snapshot
    assert approvals
    return issued['snapshot'], issued['original_validation'], approvals, review, h.get(
        'coordinator', f'/api/workspaces/{workspace}')['approvals']


def by_publication_changes(h):
    publication = h.publish(h.shift(h.workspace())['workspace'])['publication_id']
    shift, = h.get('coordinator', '/api/publications/' + publication)['snapshot']['shifts']
    changed = change(h, publication, shift)

    def replace():
        h.command('coordinator', 'publication.changes.submit', {'reason': 'Synthetic'}, publication, changed['workspace']['revision'])
        with transaction(h.app.state.engine) as db:
            row = db.scalar(select(m.Workspace).where(m.Workspace.base_publication_id == publication, m.Workspace.status == 'submitted'))
            candidate = {'id': row.id, 'revision': row.revision}
        h.lifecycle(h.lifecycle(candidate, 'approve', 'approver')['workspace'], 'publish')
    return publication, replace


def by_an_automatic_swap(h):
    from .outbox_support import process_one_after_undo
    from .test_staff_swaps import _build_source_pair
    swap_automation(h, prepare=True, publish=True)
    publication, first, second, _ = _build_source_pair(h)
    offer = h.command('staff', 'swap.offer', {'publication_id': publication, 'assignment_id': first, 'reason': 'Synthetic',
        'recipient_person_id': h.seed['people'][1], 'expires_at': (m.now() + timedelta(hours=6)).isoformat()})['swap']
    swap = transition(h, offer, 'counteroffer', 'staff_two', {'assignment_id': second, 'reason': 'Synthetic'})['swap']

    def replace():
        confirmed = transition(h, swap, 'confirm')['swap']
        for _ in range(12):
            if not process_one_after_undo(h.app.state.engine, settings=h.settings):
                break
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, db.get(m.SwapRequest, confirmed['id']).workspace_id)
            candidate = {'id': row.id, 'revision': row.revision}
        h.lifecycle(candidate, 'approve', 'approver')
    return publication, replace


@pytest.mark.parametrize('way', [by_publication_changes, by_an_automatic_swap])
def test_the_replaced_rota_gets_a_new_revision_and_keeps_its_evidence(h, way):
    publication, replace = way(h)
    workspace, status, revision = rota_of(h, publication)
    assert status == 'published'
    before = evidence(h, publication, workspace)
    replace()
    assert rota_of(h, publication) == (workspace, 'superseded', revision + 1)
    assert evidence(h, publication, workspace) == before

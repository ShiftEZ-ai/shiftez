"""Who counts as a contributor to a rota, and so cannot approve it: the same people as before kept copies were
opened one at a time, whatever the order of their edits and a reviewer's returns."""
from contextlib import contextmanager
from datetime import date
from itertools import product

import pytest
from sqlalchemy import delete, event, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import reviews
from .governance_support import identity

BOTH_DATABASES = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
EDIT = {'_edit_action': 'shift.update'}
RETURN = {'_review_action': 'return'}


def reference_contributors(db, workspace):
    """reviews.contributors as it was before #4653, kept whole: one DISTINCT that opens every kept copy."""
    identities = {workspace.created_by, workspace.last_edited_by}
    identities.update(db.scalars(select(m.ChangeSet.actor_id).where(m.ChangeSet.workspace_id == workspace.id,
        m.ChangeSet.before_snapshot['_review_action'].as_string().is_(None)).distinct()))
    identities.update(db.scalars(select(m.AuditEvent.actor_id).where(
        m.AuditEvent.department_id == workspace.department_id, m.AuditEvent.target_id == workspace.id,
        m.AuditEvent.action == 'workspace.submit').distinct()))
    identities.update(db.scalars(select(m.WorkspaceMergeProposal.actor_id).where(
        m.WorkspaceMergeProposal.target_workspace_id == workspace.id,
        m.WorkspaceMergeProposal.status == 'applied').distinct()))
    for payload in db.scalars(select(m.WorkspaceMergeProposal.payload).where(
            m.WorkspaceMergeProposal.target_workspace_id == workspace.id,
            m.WorkspaceMergeProposal.status == 'applied')):
        identities.update(payload.get('contributor_identity_ids', []))
    for rows in (workspace.rule_adjustments or [], workspace.target_overrides or []):
        identities.update(row.get('by') or row.get('actor_id') or row.get('created_by') for row in rows)
    swap = db.scalar(select(m.SwapRequest).where(m.SwapRequest.workspace_id == workspace.id))
    if swap:
        identities.update({swap.proposer_id, swap.recipient_id})
    identities.discard(None)
    people = dict(db.execute(select(m.Identity.id, m.Identity.person_id).where(m.Identity.id.in_(identities))).all())
    return {'person:' + people[i] if people.get(i) else 'identity:' + i for i in identities}


def keep(db, workspace_id, chain, **fields):
    """Keep one edit per (identity, marks) pair, oldest first."""
    rows = [m.ChangeSet(id=m.uid(), workspace_id=workspace_id, actor_id=actor, reason='Synthetic edit',
                        before_snapshot={'shifts': [], 'workspace': {'id': workspace_id}, **marks},
                        resulting_content_revision=1, **fields) for actor, marks in chain]
    db.add_all(rows)
    db.flush()
    return [row.id for row in rows]


def agreed(db, workspace):
    found = reviews.contributors(db, workspace)
    assert found == reference_contributors(db, workspace)
    return found


@contextmanager
def opened_copies(h, change_ids):
    """The kept edits whose copy a statement opened, in order. A statement that reads copies without naming one
    kept edit fails: it may open them all."""
    known, opened = set(change_ids), []

    def capture(_connection, _cursor, statement, parameters, _context, _many):
        if 'before_snapshot' in statement:
            values = parameters.values() if isinstance(parameters, dict) else parameters
            named = [value for value in values if value in known]
            assert len(named) == 1, statement
            # A condition on the copy may run before the id's, and then opens every copy of a small table.
            assert 'before_snapshot' not in statement.partition('WHERE')[2], statement
            opened.extend(named)
    event.listen(h.app.state.engine, 'before_cursor_execute', capture)
    try:
        yield opened
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', capture)


@BOTH_DATABASES
def test_every_short_history_names_the_same_contributors_as_before(h):
    """All 85 histories of up to three kept edits by two people, each an ordinary edit or a return."""
    actors = [identity(h, name, ['approver']) for name in ('first', 'second')]
    w = h.workspace()
    creator = 'identity:' + h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        steps = list(product(actors, (EDIT, RETURN)))
        for length in range(4):
            for chain in product(steps, repeat=length):
                db.execute(delete(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id))
                keep(db, workspace.id, chain)
                assert agreed(db, workspace) == {creator} | {
                    'identity:' + actor for actor, marks in chain if marks is EDIT}, chain


@BOTH_DATABASES
def test_one_ordinary_edit_among_nineteen_returns_is_always_found(h):
    editor, returner = (identity(h, name, ['approver']) for name in ('editor', 'returner'))
    w = h.workspace()
    creator = 'identity:' + h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        for position in (0, 9, 19):
            db.execute(delete(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id))
            chain = [(editor, EDIT if index == position else RETURN) for index in range(20)]
            keep(db, workspace.id, [step for own in chain for step in (own, (returner, RETURN))])
            assert agreed(db, workspace) == {creator, 'identity:' + editor}


@BOTH_DATABASES
@pytest.mark.parametrize('marks,contributes', [
    ({}, True),
    ({'_review_action': None}, True),
    ({'_edit_action': 'workspace.undo', '_undo_of': 'earlier'}, True),
    ({'_edit_action': 'bulk.apply', '_planning_group_ids': []}, True),
    ({'nested': {'_review_action': 'return'}}, True),
    (RETURN, False),
    ({**RETURN, **EDIT}, False),
    ({'_review_action': ''}, False),
    ({'_review_action': False}, False),
])
def test_only_the_return_mark_on_the_copy_itself_exempts_an_edit(h, marks, contributes):
    editor = identity(h, 'editor', ['approver'])
    w = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        for undone in (False, True):
            db.execute(delete(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id))
            keep(db, workspace.id, [(editor, marks)], undone=undone)
            assert ('identity:' + editor in agreed(db, workspace)) is contributes


@BOTH_DATABASES
def test_the_kept_edits_own_actor_decides_not_names_inside_the_copy(h):
    """The copy describes the rota before the edit, so its names are other people. A disabled sign-in still counts,
    and two sign-ins of one person count as that person."""
    named, left = identity(h, 'named', ['approver']), identity(h, 'left', ['approver'])
    person = h.seed['people'][2]
    alias, other_login = (identity(h, name, ['approver'], person) for name in ('alias', 'other_login'))
    w = h.workspace()
    with transaction(h.app.state.engine, write=True) as db:
        workspace = db.get(m.Workspace, w['id'])
        db.get(m.Identity, left).disabled = True
        inside = {'actor_id': named, 'workspace': {'id': w['id'], 'created_by': named, 'last_edited_by': named}}
        keep(db, workspace.id, [(left, inside), (alias, EDIT), (other_login, RETURN)])
        assert agreed(db, workspace) == {'identity:' + h.seed['identities']['coordinator'], 'identity:' + left,
                                         'person:' + person}
        assert reviews.contributed(db, workspace, other_login)
        assert not reviews.contributed(db, workspace, named)


@BOTH_DATABASES
def test_edits_of_another_rota_or_organisation_never_count(h):
    here, there = identity(h, 'here', ['approver']), identity(h, 'there', ['approver'])
    w, sibling = h.workspace(), h.workspace('Another rota')
    coordinator = h.seed['identities']['coordinator']
    with transaction(h.app.state.engine, write=True) as db:
        organisation = m.Organisation(name='Another synthetic organisation', timezone='UTC')
        db.add(organisation)
        db.flush()
        department = m.Department(organisation_id=organisation.id, name='Another synthetic department')
        db.add(department)
        db.flush()
        foreign = m.Workspace(department_id=department.id, name='Foreign synthetic rota', starts_on=date(2026, 10, 4),
                              ends_on=date(2026, 10, 11), created_by=there, last_edited_by=there)
        db.add(foreign)
        db.flush()
        # Each person only returned one rota and edited the others.
        keep(db, w['id'], [(here, EDIT), (there, RETURN)])
        keep(db, sibling['id'], [(here, RETURN), (there, EDIT)])
        keep(db, foreign.id, [(here, RETURN), (there, EDIT)])
        assert agreed(db, db.get(m.Workspace, w['id'])) == {'identity:' + coordinator, 'identity:' + here}
        assert agreed(db, db.get(m.Workspace, sibling['id'])) == {'identity:' + coordinator, 'identity:' + there}
        assert agreed(db, foreign) == {'identity:' + there}


@BOTH_DATABASES
def test_a_persons_copies_are_opened_only_until_an_ordinary_edit(h):
    names = ('editor', 'second_editor', 'mixed', 'returner')
    editor, second, mixed, returner = (identity(h, name, ['approver']) for name in names)
    coordinator = h.seed['identities']['coordinator']
    histories = {
        'none': [],
        'one editor': [(editor, EDIT)] * 20,
        'two editors in turn': [(editor, EDIT), (second, EDIT)] * 10,
        'creator': [(coordinator, EDIT)] * 20,
        'only returns': [(returner, RETURN)] * 5,
        'returns and one edit': [(mixed, RETURN)] * 10 + [(mixed, EDIT)] + [(mixed, RETURN)] * 9,
    }
    opened_by = {}
    for name, chain in histories.items():
        w = h.workspace(name)
        with transaction(h.app.state.engine, write=True) as db:
            ids = keep(db, w['id'], chain)
        with transaction(h.app.state.engine) as db:
            workspace = db.get(m.Workspace, w['id'])
            with opened_copies(h, ids) as opened:
                found = reviews.contributors(db, workspace)
            assert found == reference_contributors(db, workspace)
        assert len(opened) == len(set(opened)), 'No copy is opened twice'
        actor_of = dict(zip(ids, (actor for actor, _ in chain)))
        opened_by[name] = sorted(actor_of[change_id] for change_id in opened)
    assert opened_by['none'] == []
    assert opened_by['one editor'] == [editor]
    assert opened_by['two editors in turn'] == sorted([editor, second])
    # Named by the rota itself: a contributor whatever the copies say.
    assert opened_by['creator'] == []
    # Nothing but every copy can prove that somebody only returned the rota.
    assert opened_by['only returns'] == [returner] * 5
    assert 1 <= len(opened_by['returns and one edit']) <= 20


@BOTH_DATABASES
def test_an_editor_cannot_approve_but_a_reviewer_who_returned_the_rota_can(h):
    """The whole flow through the API: the return is the product's own, not a planted mark."""
    person = h.seed['people'][0]
    editor = identity(h, 'editor', ['coordinator', 'approver'])
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
              'metric': 'duties', 'comparison': 'minimum', 'amount': 3}, {'person_id': person})
    w = h.shift(h.workspace(), start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', role='editor')['workspace']
    w = h.shift(w)['workspace']  # the coordinator edits last, so only the kept edit names the editor
    assert editor not in (w['created_by'], w['last_edited_by'])

    def submit(w):
        causes = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes']
        reply = h.command('coordinator', 'workspace.submit', {'reason': 'Submit for review', 'acknowledgements': [
            {'cause_id': cause['id'], 'reason': 'Acknowledge the shortfall'} for cause in causes if cause['acknowledgeable']]},
            w['id'], w['revision'])
        assert reply['review_items']
        return reply['workspace'], [item['id'] for item in reply['review_items']]

    def decide(role, w, items, accept, status=200):
        return h.command(role, 'workspace.approve', {'reason': 'Reviewed the shortfall', 'decisions': [
            {'item_id': item, 'kind': 'gap', 'accept': accept, 'reason': 'Shortfall reviewed'} for item in items]},
            w['id'], w['revision'], status=status)

    w, items = submit(w)
    w = decide('approver', w, items, False)['workspace']
    assert w['status'] == 'draft'
    approver = h.seed['identities']['approver']
    with transaction(h.app.state.engine) as db:
        returned, = db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == w['id'], m.ChangeSet.actor_id == approver))
        assert returned.before_snapshot['_review_action'] == 'return'

    w, items = submit(w)
    path = f"/api/workspaces/{w['id']}"
    assert h.get('editor', path)['reviewer_involved'] is True
    assert h.get('approver', path)['reviewer_involved'] is False
    assert decide('editor', w, items, True, status=403)['error']['code'] == 'SELF_APPROVAL'
    with transaction(h.app.state.engine) as db:
        workspace = db.get(m.Workspace, w['id'])
        assert agreed(db, workspace) == {'identity:' + h.seed['identities']['coordinator'], 'identity:' + editor}
    assert decide('approver', w, items, True)['workspace']['status'] == 'approved'

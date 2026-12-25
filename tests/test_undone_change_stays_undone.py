"""A change to a published rota that was taken back is never sent, approved or published with the draft that held it."""
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_changes
from .clock_support import freeze_clock
from .test_published_changes import configure_urgent
from .unit_seed import fast_publish, fast_shift, fast_workspace

DAYS = [(f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00') for day in (6, 7, 8)]
PUBLISHED = [('P0',), ('P1',), ('P2',)]
KEPT = [('P0',), ('P1',), ('P0',)]
KINDS = {'replace': {}, 'sick': {'absence_reason': 'sick'}, 'add': {}, 'swap': {}, 'move': {}, 'absence': {}, 'cancel': {}}
FREES_A_PLACE = {'move', 'absence'}  # The duty needs one person, so a second one stays on it.


both_databases = pytest.mark.parametrize('rota', ['sqlite', pytest.param('postgres', marks=pytest.mark.postgres)], indirect=True)


@pytest.fixture
def rota(request):
    """A published rota on SQLite; tests of what the database itself decides ask for PostgreSQL too."""
    h = request.getfixturevalue('pg' if getattr(request, 'param', 'sqlite') == 'postgres' else 'h')
    one, two, three = h.seed['people']
    kind = getattr(request.node, 'callspec', None) and request.node.callspec.params.get('kind')
    first = [one, two] if kind in FREES_A_PLACE else [one]
    w = fast_workspace(h)
    for (start, end), people in zip(DAYS, (first, [two], [three])):
        w = fast_shift(h, w, start, end, people=people)['workspace']
    return h, fast_publish(h, w)['publication_id']


def duties(h, publication_id):
    return sorted(h.get('coordinator', '/api/publications/' + publication_id)['snapshot']['shifts'], key=lambda row: row['start'])


def schedule(h, publication_id):
    """Who is on each duty; None for a closed one."""
    names = {person: f'P{i}' for i, person in enumerate(h.seed['people'])}
    return [None if row['cancelled'] else tuple(sorted(names[p['person_id']] for p in row['participants']))
            for row in duties(h, publication_id)]


def pending(h, publication_id):
    return h.get('coordinator', f'/api/publications/{publication_id}/pending-changes')


def statuses(h, publication_id):
    return [c['status'] for c in pending(h, publication_id)['changes']]


def listed(h, publication_id, action, payload, status=200):
    """One step on the list of changes, from its current revision."""
    workspace = pending(h, publication_id)['workspace']
    return h.command('coordinator', action, {'reason': 'Synthetic step on the list', **payload}, target=publication_id,
                     revision=workspace['revision'] if workspace else None, status=status)


def change(h, publication_id, kind, *, day=0, person=2):
    one, two = duties(h, publication_id)[day], duties(h, publication_id)[1]
    payload = {'kind': 'replace' if kind == 'sick' else kind, 'shift_id': one['id'], **KINDS[kind]}
    if kind in {'replace', 'sick', 'add'}:
        payload['person_id'] = h.seed['people'][person]
    if kind not in {'add', 'cancel'}:
        payload['assignment_id'] = next(p['id'] for p in one['participants'] if p['person_id'] == h.seed['people'][day])
    if kind in {'swap', 'move'}:
        payload['target_shift_id'] = two['id']
    if kind == 'swap':
        payload['target_assignment_id'] = two['participants'][0]['id']
    return listed(h, publication_id, 'publication.change', payload)['change']['id']


def keep(h, publication_id):
    """The change that stays: on the third day the first person replaces the third, who is sick."""
    return change(h, publication_id, 'sick', day=2, person=0)


def send(h, publication_id, **more):
    return listed(h, publication_id, 'publication.changes.submit', more)['workspace']


def undo(h, publication_id, change_id):
    listed(h, publication_id, 'publication.change.undo', {'change_id': change_id})


def step(h, workspace, action, role='coordinator', status=200):
    return h.lifecycle(h.detail(workspace)['workspace'], action, role, status=status)


def refused(h, workspace, action, role='coordinator'):
    """The step is refused with the way out, and nothing at all was written."""
    def stored():
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace['id'])
            lists = [(r.id, r.revision, r.changes) for r in db.scalars(select(m.PublicationChangeList))]
            return (row.status, row.revision, row.archived_at, lists, set(db.scalars(select(m.Outbox.event_key))),
                    set(db.scalars(select(m.Publication.id))), set(db.scalars(select(m.Availability.id))))
    before = stored()
    error = step(h, workspace, action, role, status=409)['error']
    assert error['code'] == 'CHANGE_TAKEN_BACK' and 'still holds a change that was taken back' in error['message']
    assert stored() == before
    return error['message']


def finish(h, workspace):
    step(h, workspace, 'approve', 'approver')
    return step(h, workspace, 'publish')['publication_id']


def told(h):
    """(person, start) of every absence that is stored or that somebody was told about."""
    names = {person: f'P{i}' for i, person in enumerate(h.seed['people'])}
    with transaction(h.app.state.engine) as db:
        stored = {names[a.person_id] for a in db.scalars(select(m.Availability).where(m.Availability.kind == 'actual_absence'))}
        notices = {(o.kind, names[o.payload['person_id']]) for o in db.scalars(
            select(m.Outbox).where(m.Outbox.kind.in_(['absence_approved', 'availability'])))}
    return stored, notices


ONE_ABSENCE = {'P2'}, {('absence_approved', 'P2'), ('availability', 'P2')}


def sent_and_undone(h, publication_id, kind, *, kept=True):
    """A sent change is reopened by the coordinator and taken back; the reopened draft still holds it."""
    change_id = change(h, publication_id, kind)
    if kept:
        keep(h, publication_id)
    draft = send(h, publication_id)
    step(h, draft, 'reopen')
    undo(h, publication_id, change_id)
    return draft


@pytest.mark.parametrize('rota,kind', [*(('sqlite', kind) for kind in KINDS), *(
    pytest.param('postgres', kind, marks=pytest.mark.postgres) for kind in ('sick', 'swap'))], indirect=['rota'])
def test_only_the_kept_change_goes_out_after_the_other_was_taken_back(rota, kind):
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, kind)
    assert 'Archive this draft' in refused(h, draft, 'submit')
    assert statuses(h, publication_id) == ['withdrawn', 'draft']
    step(h, draft, 'archive')
    candidate = send(h, publication_id)
    review = h.get('approver', '/api/workspaces/' + candidate['id'])['change_diff']['sessions']
    assert len(review) == 1, 'the approver sees the kept change only'
    new = finish(h, candidate)
    assert schedule(h, new) == [('P0', 'P1') if kind in FREES_A_PLACE else ('P0',), *KEPT[1:]]
    assert statuses(h, publication_id) == ['withdrawn', 'published']
    assert told(h) == ONE_ABSENCE


@pytest.mark.parametrize('kind', ['sick', 'cancel'])
def test_with_nothing_kept_the_draft_is_archived_and_the_rota_stays(rota, kind):
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, kind, kept=False)
    refused(h, draft, 'submit')
    step(h, draft, 'archive')
    assert listed(h, publication_id, 'publication.changes.submit', {}, status=422)['error']['code'] == 'CHANGE_SELECTION'
    assert schedule(h, publication_id) == PUBLISHED and told(h) == (set(), set())
    keep(h, publication_id)
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


@pytest.mark.parametrize('kind', ['sick', 'add'])
def test_the_same_change_made_again_goes_out_from_the_list_only(rota, kind):
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, kind, kept=False)
    change(h, publication_id, kind)
    refused(h, draft, 'submit')
    new = finish(h, send(h, publication_id))
    assert schedule(h, new)[0] == {'sick': ('P2',), 'add': ('P0', 'P2')}[kind]
    assert statuses(h, publication_id) == ['withdrawn', 'published']


@pytest.mark.parametrize('kind,role', [('sick', 'approver'), ('sick', 'coordinator'), ('swap', 'approver'), ('swap', 'coordinator')])
def test_a_reopened_change_that_nobody_took_back_is_sent_again(rota, kind, role):
    h, publication_id = rota
    change(h, publication_id, kind)
    draft = send(h, publication_id)
    step(h, draft, 'reopen', role)
    step(h, draft, 'submit')
    assert statuses(h, publication_id) == ['submitted']
    assert schedule(h, finish(h, draft))[0] == {'sick': ('P2',), 'swap': ('P1',)}[kind]
    assert statuses(h, publication_id) == ['published']


def test_a_change_taken_back_before_sending_does_not_hold_up_the_others(rota):
    h, publication_id = rota
    undo(h, publication_id, change(h, publication_id, 'sick'))
    keep(h, publication_id)
    draft = send(h, publication_id)
    step(h, draft, 'reopen')
    step(h, draft, 'submit')
    assert schedule(h, finish(h, draft)) == KEPT
    assert told(h) == ONE_ABSENCE


def test_an_urgent_change_sent_alone_is_not_held_up_by_one_taken_back_in_the_list(rota):
    h, publication_id = rota
    configure_urgent(h)
    waiting, urgent = change(h, publication_id, 'add'), keep(h, publication_id)
    draft = send(h, publication_id, change_ids=[urgent], urgency='urgent')
    undo(h, publication_id, waiting)
    step(h, draft, 'reopen')
    step(h, draft, 'submit')
    assert schedule(h, finish(h, draft)) == KEPT
    assert statuses(h, publication_id) == ['withdrawn', 'published']


def test_archive_and_restore_keep_a_sent_change_but_not_one_taken_back(rota):
    h, publication_id = rota
    change_id = change(h, publication_id, 'add')
    draft = send(h, publication_id)
    step(h, draft, 'archive')
    step(h, draft, 'restore')
    assert statuses(h, publication_id) == ['submitted']
    step(h, draft, 'archive')
    undo(h, publication_id, change_id)
    assert 'Leave it archived' in refused(h, draft, 'restore')


def test_a_draft_withdrawn_from_the_list_does_not_bring_the_change_back_when_it_is_restored(rota):
    h, publication_id = rota
    change_id = change(h, publication_id, 'add')
    draft = send(h, publication_id)
    listed(h, publication_id, 'publication.changes.withdraw', {})
    undo(h, publication_id, change_id)
    step(h, draft, 'restore')
    refused(h, draft, 'submit')
    assert schedule(h, publication_id) == PUBLISHED


def test_withdraw_of_a_returned_set_leaves_a_change_taken_back(rota):
    h, publication_id = rota
    change_id = change(h, publication_id, 'sick')
    keep(h, publication_id)
    draft = send(h, publication_id)
    step(h, draft, 'reopen', 'approver')
    undo(h, publication_id, change_id)
    listed(h, publication_id, 'publication.changes.withdraw', {})
    assert statuses(h, publication_id) == ['withdrawn', 'draft']
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT
    assert told(h) == ONE_ABSENCE


def sent_by_the_older_version(h, publication_id, monkeypatch, *actions):
    """The older version did not look for changes taken back: it marked them as sent again and went on."""
    draft = sent_and_undone(h, publication_id, 'add')
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: set())
        for action in actions:
            step(h, draft, action, 'approver' if action == 'approve' else 'coordinator')
    return draft


@both_databases
@pytest.mark.parametrize('actions,then', [(['submit'], 'approve'), (['submit', 'approve'], 'publish')])
def test_a_draft_sent_before_the_update_is_stopped_and_the_kept_change_goes_out(rota, monkeypatch, actions, then):
    h, publication_id = rota
    draft = sent_by_the_older_version(h, publication_id, monkeypatch, *actions)
    assert statuses(h, publication_id) == [{'approve': 'submitted', 'publish': 'approved'}[then]] * 2
    assert 'Return or withdraw it' in refused(h, draft, then, 'approver')
    listed(h, publication_id, 'publication.changes.withdraw', {})
    assert statuses(h, publication_id) == ['withdrawn', 'draft']
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


@both_databases
@pytest.mark.parametrize('role', ['approver', 'coordinator'])
def test_a_draft_sent_before_the_update_can_be_returned_or_reopened(rota, monkeypatch, role):
    h, publication_id = rota
    draft = sent_by_the_older_version(h, publication_id, monkeypatch, 'submit')
    step(h, draft, 'reopen', role)
    refused(h, draft, 'submit')
    if role == 'approver':
        assert statuses(h, publication_id) == ['withdrawn', 'submitted'], 'a returned change shows as returned'
        listed(h, publication_id, 'publication.changes.withdraw', {})
    assert statuses(h, publication_id) == ['withdrawn', 'draft']
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


@both_databases
def test_a_change_the_older_version_made_unsent_again_is_not_sent_from_the_list(rota, monkeypatch):
    h, publication_id = rota
    sent_by_the_older_version(h, publication_id, monkeypatch, 'submit', 'reopen')
    assert statuses(h, publication_id) == ['draft', 'draft']
    new = finish(h, send(h, publication_id))
    assert schedule(h, new) == KEPT
    assert statuses(h, publication_id) == ['withdrawn', 'published']


@pytest.mark.parametrize('behind', [0, 30], ids=['one moment', 'undone by a server whose clock is behind'])
def test_a_change_taken_back_is_found_whatever_the_clock_says(rota, monkeypatch, behind):
    h, publication_id = rota
    moment = [m.now()]
    freeze_clock(monkeypatch, lambda: moment[0])
    change_id = change(h, publication_id, 'add')
    keep(h, publication_id)
    draft = send(h, publication_id)
    moment[0] -= timedelta(seconds=behind)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: set())
        step(h, draft, 'reopen')
        undo(h, publication_id, change_id)
        step(h, draft, 'submit')
    refused(h, draft, 'approve', 'approver')
    listed(h, publication_id, 'publication.changes.withdraw', {})
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


@pytest.mark.parametrize('before', [5, 50])
def test_a_long_list_reads_no_more_of_its_history(rota, monkeypatch, before):
    """Every version holds the whole list. Only the versions since the draft was sent count, not one for each change."""
    h, publication_id = rota
    undo(h, publication_id, change(h, publication_id, 'add'))
    with transaction(h.app.state.engine, write=True) as db:
        row = db.scalar(select(m.PublicationChangeList))
        example = db.scalar(select(m.DefinitionHistory).where(m.DefinitionHistory.object_id == row.id).limit(1))
        for number in range(before):
            row.changes = [*row.changes, {**row.changes[0], 'id': f'{number:036d}'}]
            row.revision += 1
            db.add(m.DefinitionHistory(department_id=row.department_id, kind=example.kind, object_id=row.id, actor_id=example.actor_id,
                   object_revision=row.revision, reason=example.reason, snapshot={**example.snapshot, 'changes': row.changes}))
    keep(h, publication_id)
    taken_back, read = published_changes.taken_back, []

    def counted(db, *args):
        scalars = db.scalars
        with monkeypatch.context() as spy:
            spy.setattr(db, 'scalars', lambda statement: read.append(rows := list(scalars(statement))) or rows)
            return taken_back(db, *args)
    monkeypatch.setattr(published_changes, 'taken_back', counted)

    def versions(action):
        """The most versions that one look at the history read; a command looks again in each pass that prepares it."""
        read.clear()
        return action(), max(map(len, read), default=0)
    draft, first = versions(lambda: send(h, publication_id))
    _, withdrawn = versions(lambda: listed(h, publication_id, 'publication.changes.withdraw', {}))
    draft, again = versions(lambda: send(h, publication_id))
    _, approved = versions(lambda: step(h, draft, 'approve', 'approver'))
    new, published = versions(lambda: step(h, draft, 'publish')['publication_id'])
    assert (first, withdrawn, again, approved, published) == (0, 2, 4, 2, 3)
    assert schedule(h, new) == KEPT

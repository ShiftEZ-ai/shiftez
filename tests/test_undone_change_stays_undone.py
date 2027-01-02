"""A change to a published rota that was taken back is never sent, approved or published with the draft that held it."""
from collections import Counter
from datetime import timedelta

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import published_changes
from apps.worker.main import deliver_notifications
from .clock_support import freeze_clock
from .test_published_changes import configure_urgent, leave_display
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
    assert error['code'] == 'CHANGE_TAKEN_BACK' and 'was sent with a change that was taken back' in error['message']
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
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        for action in actions:
            step(h, draft, action, 'approver' if action == 'approve' else 'coordinator')
    return draft


@both_databases
@pytest.mark.parametrize('actions,then', [(['submit'], 'approve'), (['submit', 'approve'], 'publish')])
def test_a_draft_sent_before_the_update_is_stopped_and_the_kept_change_goes_out(rota, monkeypatch, actions, then):
    h, publication_id = rota
    draft = sent_by_the_older_version(h, publication_id, monkeypatch, *actions)
    assert statuses(h, publication_id) == [{'approve': 'submitted', 'publish': 'approved'}[then]] * 2
    assert {'approve': 'Return it.', 'publish': 'Withdraw it in the list of changes.'}[then] in refused(h, draft, then, 'approver')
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


def to_review(h):
    return next((entry['count'] for entry in h.get('approver', '/api/home')['attention'] if entry['key'] == 'reviews'), 0)


def notices(h):
    """Every notice about a review so far, delivered as the worker does: how often each reader got each one."""
    with transaction(h.app.state.engine, write=True) as db:
        for event in list(db.scalars(select(m.Outbox).where(m.Outbox.kind == 'review', m.Outbox.id.not_in(
                select(m.Notification.outbox_id).where(m.Notification.outbox_id.is_not(None)))))):
            deliver_notifications(db, event)
        db.flush()
        return Counter((note.identity_id, note.title, note.message) for note in db.scalars(select(m.Notification)))


@both_databases
@pytest.mark.parametrize('kept', [True, False], ids=['with a kept change', 'alone'])
def test_a_change_the_older_version_sent_again_does_not_go_on_when_another_change_is_published(rota, monkeypatch, kept):
    """As every sent change that is overtaken, the kept one goes back to the list, to be sent again; its author is told once."""
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, 'add', kept=kept)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        old_page = step(h, draft, 'submit')['workspace']
    other = step(h, step(h, h.workspace('Another change', base=publication_id), 'submit')['workspace'], 'approve', 'approver')['workspace']
    assert to_review(h) == 1
    told_before = notices(h)
    new = step(h, other, 'publish')['publication_id']
    assert statuses(h, publication_id) == ['withdrawn', 'moved'][:1 + kept] and statuses(h, new) == ['draft'][:kept]
    assert told(h) == (set(), set()) and schedule(h, new) == PUBLISHED

    archived = h.detail(draft)['workspace']
    assert archived['archived_at'] and to_review(h) == 0
    assert archived['archive_reason'] == ('Independent test review decision' if kept else 'Every change in this draft was taken back before')
    for page in (old_page, archived):
        refusal = h.lifecycle(page, 'approve', 'approver', status=409)['error']
        assert refusal['code'] in {'WORKFLOW_STATE', 'STALE_REVISION'}, refusal
    assert refusal['message'] == 'This draft was discarded; restore it first'

    news = notices(h) - told_before
    assert [title for _, title, _ in news.elements()].count('Send your changes again') == kept
    assert max(news.values(), default=1) == 1 and all(title == 'Send your changes again' for _, title, _ in news), news
    if kept:
        assert schedule(h, finish(h, send(h, new))) == KEPT


@both_databases
@pytest.mark.parametrize('actions', [['submit'], ['submit', 'approve'], ['submit', 'reopen']], ids=lambda actions: actions[-1])
def test_an_archived_draft_whose_every_change_was_taken_back_goes_nowhere_once_restored(rota, monkeypatch, actions):
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, 'add', kept=False)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        for action in actions:
            step(h, draft, action, 'approver' if action == 'approve' else 'coordinator')
    new = h.publish(h.workspace('Another change', base=publication_id))['publication_id']
    assert h.detail(draft)['workspace']['archive_reason'] == 'Every change in this draft was taken back before'
    if actions[-1] == 'reopen':
        step(h, draft, 'restore')  # an unsent draft comes back, to be read
        assert 'Archive this draft' in refused(h, draft, 'submit')
    else:
        assert 'Leave it archived' in refused(h, draft, 'restore')
    for action, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
        step(h, draft, action, role, status=409)
    assert schedule(h, new) == PUBLISHED and statuses(h, new) == []


def unsent_again_by_the_older_version(h, publication_id, monkeypatch, kind):
    """The older version made a taken-back change unsent again when its returned set was withdrawn. The kept one is unsent too."""
    configure_urgent(h)
    undone, kept = change(h, publication_id, kind), keep(h, publication_id)
    step(h, send(h, publication_id), 'reopen', 'approver')
    undo(h, publication_id, undone)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        older.setattr(published_changes, 'active_change', lambda _: True)
        listed(h, publication_id, 'publication.changes.withdraw', {})
    assert statuses(h, publication_id) == ['draft', 'draft']
    return undone, kept


def carried_by_the_older_version(h, publication_id, monkeypatch, kind='add'):
    """The kept change was published alone; the next publication's list and its draft hold the one taken back."""
    undone, kept = unsent_again_by_the_older_version(h, publication_id, monkeypatch, kind)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        following = finish(h, send(h, publication_id, change_ids=[kept], urgency='urgent'))
    assert schedule(h, following) == KEPT and statuses(h, following) == ['draft']
    return undone, following


def send_refused(h, publication_id, **more):
    error = listed(h, publication_id, 'publication.changes.submit', more, status=409)['error']
    assert error['code'] == 'CHANGE_TAKEN_BACK' and 'Undo it in the list of changes' in error['message']
    return error['message']


@both_databases
def test_a_change_the_older_version_made_unsent_again_ends_with_its_publication(rota, monkeypatch):
    h, publication_id = rota
    _, kept = unsent_again_by_the_older_version(h, publication_id, monkeypatch, 'add')
    following = finish(h, send(h, publication_id, change_ids=[kept], urgency='urgent'))
    assert schedule(h, following) == KEPT
    assert statuses(h, publication_id) == ['withdrawn', 'published'] and statuses(h, following) == []
    change(h, following, 'add', day=1, person=0)
    assert schedule(h, finish(h, send(h, following))) == [('P0',), ('P0', 'P1'), ('P0',)]


@both_databases
def test_a_change_the_older_version_carried_on_is_not_sent_from_the_next_list(rota, monkeypatch):
    h, publication_id = rota
    undone, following = carried_by_the_older_version(h, publication_id, monkeypatch)
    change(h, following, 'add', day=1, person=0)
    assert 'The change on 6 October' in send_refused(h, following)
    undo(h, following, undone)
    assert schedule(h, finish(h, send(h, following))) == [('P0',), ('P0', 'P1'), ('P0',)]
    assert statuses(h, following) == ['withdrawn', 'published']


@pytest.mark.parametrize('action', ['approve', 'publish'])
def test_a_carried_change_the_older_version_sent_is_stopped_and_the_others_go_out(rota, monkeypatch, action):
    h, publication_id = rota
    undone, following = carried_by_the_older_version(h, publication_id, monkeypatch)
    change(h, following, 'add', day=1, person=0)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        draft = send(h, following)
        if action == 'publish':
            step(h, draft, 'approve', 'approver')
    if 'Return it.' in refused(h, draft, action, 'approver'):
        step(h, draft, 'reopen', 'approver')
    else:
        listed(h, following, 'publication.changes.withdraw', {})
    send_refused(h, following)
    undo(h, following, undone)
    assert schedule(h, finish(h, send(h, following))) == [('P0',), ('P0', 'P1'), ('P0',)]


def test_a_later_change_on_top_of_a_carried_one_never_takes_it_along(rota, monkeypatch):
    h, publication_id = rota
    undone, following = carried_by_the_older_version(h, publication_id, monkeypatch)
    later = change(h, following, 'add', person=1)
    other = change(h, following, 'add', day=1, person=0)
    send_refused(h, following)
    third = finish(h, send(h, following, change_ids=[other], urgency='urgent'))
    assert schedule(h, third) == [('P0',), ('P0', 'P1'), ('P0',)] and statuses(h, third) == ['draft', 'draft']
    send_refused(h, third)
    error = listed(h, third, 'publication.change.undo', {'change_id': undone}, status=409)['error']
    assert error['code'] == 'CHANGE_HAS_DEPENDENTS'
    undo(h, third, later)
    undo(h, third, undone)
    change(h, third, 'add', person=1)
    assert schedule(h, finish(h, send(h, third))) == [('P0', 'P1'), ('P0', 'P1'), ('P0',)]


@both_databases
@pytest.mark.parametrize('sent_by', ['older', 'this'])
def test_an_absence_taken_back_before_the_draft_was_sent_is_not_stored_or_told(rota, monkeypatch, sent_by):
    h, publication_id = rota
    unsent_again_by_the_older_version(h, publication_id, monkeypatch, 'sick')
    change(h, publication_id, 'replace')
    if sent_by == 'older':
        with monkeypatch.context() as older:
            older.setattr(published_changes, 'taken_back', lambda *_: {})
            draft = send(h, publication_id)
        assert 'Return it.' in refused(h, draft, 'approve', 'approver')
        step(h, draft, 'reopen', 'approver')
    new = finish(h, send(h, publication_id))
    assert schedule(h, new) == [('P2',), ('P1',), ('P0',)]
    assert statuses(h, publication_id) == ['withdrawn', 'published', 'published']
    assert told(h) == ONE_ABSENCE


@both_databases
def test_an_archived_draft_of_the_earlier_list_that_was_restored_does_not_bring_the_change_back(rota, monkeypatch):
    h, publication_id = rota
    configure_urgent(h)
    undone, kept = change(h, publication_id, 'sick'), keep(h, publication_id)
    draft = send(h, publication_id)
    step(h, draft, 'reopen')
    undo(h, publication_id, undone)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        for action in ('submit', 'archive'):
            step(h, draft, action)
        following = finish(h, send(h, publication_id, change_ids=[kept], urgency='urgent'))
        step(h, draft, 'restore')
    assert statuses(h, following) == ['draft']
    send_refused(h, following)
    undo(h, following, undone)
    change(h, following, 'add', day=1, person=0)
    assert schedule(h, finish(h, send(h, following))) == [('P0',), ('P0', 'P1'), ('P0',)]
    assert told(h) == ONE_ABSENCE


def two_taken_back_and_unsent_again(h, publication_id, monkeypatch, *again):
    """Two changes to the first duty, both taken back and both unsent again; the older version may have undone some once more."""
    both = change(h, publication_id, 'sick', person=1), change(h, publication_id, 'cancel')
    keep(h, publication_id)
    step(h, send(h, publication_id), 'reopen', 'approver')
    for change_id in reversed(both):
        undo(h, publication_id, change_id)
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        older.setattr(published_changes, 'active_change', lambda _: True)
        listed(h, publication_id, 'publication.changes.withdraw', {})
        assert statuses(h, publication_id) == ['draft'] * 3
        for index in again:
            undo(h, publication_id, both[index])
    return both


@both_databases
@pytest.mark.parametrize('again', [None, 1, 0], ids=['none', 'the later one', 'the earlier one'])
def test_two_changes_taken_back_on_one_duty_both_stay_out_when_one_is_undone_again(rota, monkeypatch, again):
    h, publication_id = rota
    both = two_taken_back_and_unsent_again(h, publication_id, monkeypatch)
    if again is not None:
        undo(h, publication_id, both[again])
        assert statuses(h, publication_id) == ['withdrawn', 'withdrawn', 'draft']
    change(h, publication_id, 'add')
    assert schedule(h, finish(h, send(h, publication_id))) == [('P0', 'P2'), ('P1',), ('P0',)]
    assert statuses(h, publication_id) == ['withdrawn', 'withdrawn', 'published', 'published']
    assert told(h) == ONE_ABSENCE


@both_databases
@pytest.mark.parametrize('sent', ['from the list', 'by the older version'])
def test_a_change_the_older_version_put_back_into_the_list_does_not_go_out_under_a_new_one(rota, monkeypatch, sent):
    h, publication_id = rota
    first, _ = two_taken_back_and_unsent_again(h, publication_id, monkeypatch, 1)
    later = change(h, publication_id, 'add')
    if sent == 'by the older version':
        with monkeypatch.context() as older:
            older.setattr(published_changes, 'taken_back', lambda *_: {})
            draft = send(h, publication_id)
        assert 'Return it.' in refused(h, draft, 'approve', 'approver')
        step(h, draft, 'reopen', 'approver')
        listed(h, publication_id, 'publication.changes.withdraw', {})
    send_refused(h, publication_id)
    undo(h, publication_id, later)
    undo(h, publication_id, first)
    change(h, publication_id, 'add')
    assert schedule(h, finish(h, send(h, publication_id))) == [('P0', 'P2'), ('P1',), ('P0',)]
    assert told(h) == ONE_ABSENCE


def test_alone_in_the_list_a_change_made_unsent_again_only_asks_for_undo(rota, monkeypatch):
    h, publication_id = rota
    undone, kept = unsent_again_by_the_older_version(h, publication_id, monkeypatch, 'add')
    with monkeypatch.context() as older:
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        undo(h, publication_id, kept)
    assert statuses(h, publication_id) == ['draft', 'withdrawn']
    send_refused(h, publication_id)
    send_refused(h, publication_id, change_ids=[undone], urgency='urgent')
    undo(h, publication_id, undone)
    assert statuses(h, publication_id) == ['withdrawn', 'withdrawn'] and schedule(h, publication_id) == PUBLISHED


def test_undoing_the_other_change_takes_the_one_made_unsent_again_off_the_list_too(rota, monkeypatch):
    h, publication_id = rota
    _, kept = unsent_again_by_the_older_version(h, publication_id, monkeypatch, 'sick')
    undo(h, publication_id, kept)
    assert statuses(h, publication_id) == ['withdrawn', 'withdrawn'] and schedule(h, publication_id) == PUBLISHED
    keep(h, publication_id)
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT and told(h) == ONE_ABSENCE


@pytest.mark.parametrize('actions,then,way', [(['submit'], 'approve', 'Return it.'), (['submit', 'approve'], 'publish', 'Leave it.')])
def test_a_restored_draft_that_the_list_no_longer_holds_names_a_way_that_works(rota, actions, then, way):
    h, publication_id = rota
    undone = change(h, publication_id, 'add')
    keep(h, publication_id)
    draft = send(h, publication_id)
    listed(h, publication_id, 'publication.changes.withdraw', {})
    for action in ['restore', *actions]:
        step(h, draft, action, 'approver' if action == 'approve' else 'coordinator')
    undo(h, publication_id, undone)
    assert way in refused(h, draft, then, 'approver')
    if then == 'approve':
        step(h, draft, 'reopen', 'approver')
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


def test_a_change_taken_out_of_the_draft_by_hand_is_refused_with_a_way_that_works(rota):
    h, publication_id = rota
    draft = sent_and_undone(h, publication_id, 'add')
    detail = h.detail(draft)
    shift = min(detail['shifts'], key=lambda row: row['start'])
    h.command('coordinator', 'shift.update', {
        'workspace_id': draft['id'], 'shift_id': shift['id'], 'override_reason': 'Synthetic step by hand', 'attributes': {},
        **{key: shift[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end')},
        'participants': [{'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}]},
        revision=detail['workspace']['revision'])
    assert 'What was edited in this draft itself is not in the list' in refused(h, draft, 'submit')
    step(h, draft, 'archive')
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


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
        older.setattr(published_changes, 'taken_back', lambda *_: {})
        step(h, draft, 'reopen')
        undo(h, publication_id, change_id)
        step(h, draft, 'submit')
    refused(h, draft, 'approve', 'approver')
    listed(h, publication_id, 'publication.changes.withdraw', {})
    assert schedule(h, finish(h, send(h, publication_id))) == KEPT


@pytest.mark.parametrize('before', [5, 50])
def test_a_long_list_reads_no_more_of_its_history(rota, monkeypatch, before):
    """Every version holds the whole list. Only the versions since the first draft was sent count, not one for each change."""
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
    assert (first, withdrawn, again, approved, published) == (0, 2, 4, 6, 7)
    assert schedule(h, new) == KEPT


@pytest.mark.parametrize('second_reason', [None, 'sick'])
def test_two_replacements_keep_their_issued_assignments_in_the_approval_diff(h, second_reason):
    first, second, cover = h.seed['people']
    other = h.configure('people', {'display_name': 'Synthetic cover'})['record']['id']
    h.command('coordinator', 'membership.create', {
        'person_id': other, 'category_id': h.seed['category'], 'starts_on': '2020-01-01'})
    h.command('credentialer', 'eligibility.create', {
        'person_id': other, 'service_id': h.seed['services'][0], 'starts_on': '2020-01-01'})
    workspace = fast_shift(h, fast_workspace(h), people=[first, second])['workspace']
    pub = fast_publish(h, workspace)['publication_id']
    [shift] = duties(h, pub)
    seats = {p['person_id']: p['id'] for p in shift['participants']}
    expected = []
    # Edit in reverse publication order so a positional match swaps the outcomes.
    for old, new, reason in zip(reversed(seats), (cover, other), ('sick', second_reason), strict=True):
        facts = {'kind': 'replace', 'assignment_id': seats[old], **({'absence_reason': reason} if reason else {})}
        result = listed(h, pub, 'publication.change', {**facts, 'shift_id': shift['id'], 'person_id': new})
        expected.append({**facts, 'records_absence': bool(reason)})
    [draft] = result['change_diff']['sessions']
    candidate = send(h, pub)
    [review] = h.get('approver', '/api/workspaces/' + candidate['id'])['change_diff']['sessions']
    assert draft['after']['id'] != review['after']['id']
    for session in (draft, review):
        assert {p['person_id']: p['id'] for p in session['before']['participants']} == seats
        assert session['changes'] == expected
    leave_display(h, 'none')
    [hidden] = h.get('approver', '/api/workspaces/' + candidate['id'])['change_diff']['sessions']
    assert hidden['changes'] == [{k: v for k, v in fact.items() if k != 'absence_reason'} for fact in expected]


@pytest.mark.parametrize('uncovered', [True, False])
@pytest.mark.parametrize('kind', ['replace', 'sick'])
def test_only_the_kept_replacement_can_record_and_notify_an_absence(rota, kind, uncovered):
    from .test_older_problems_stop import switch_older_problems

    h, pub = rota
    switch_older_problems(h, False, absence_can_publish_uncovered=uncovered)
    undo(h, pub, change(h, pub, 'sick' if kind == 'replace' else 'replace'))
    change(h, pub, kind)
    records = kind == 'sick'
    expected = {'kind': 'replace', 'assignment_id': duties(h, pub)[0]['participants'][0]['id'],
                'records_absence': records, **KINDS[kind]}
    draft = pending(h, pub)
    assert draft['absence_can_publish_uncovered'] is uncovered
    [kept] = [row for row in draft['changes'] if row['status'] == 'draft']
    assert kept['records_absence'] is records
    assert kept.get('absence_reason') == KINDS[kind].get('absence_reason')
    assert 'reason' not in kept
    candidate = send(h, pub)
    [session] = h.get('approver', '/api/workspaces/' + candidate['id'])['change_diff']['sessions']
    assert session['changes'] == [expected]
    review = next(row for row in h.get('approver', '/api/home')['attention'] if row['key'] == 'reviews')
    assert review['amendment'] == {'changes': 1, 'reasons': ['sick'] if records else []}
    assert told(h) == (set(), set())
    step(h, candidate, 'approve', 'approver')
    assert told(h) == (set(), {('absence_approved', 'P0')} if records else set())
    new = step(h, candidate, 'publish')['publication_id']
    assert schedule(h, new) == [('P2',), *PUBLISHED[1:]]
    who = h.seed['people'][0]
    with transaction(h.app.state.engine) as db:
        stored = db.execute(select(m.Availability.person_id, m.Availability.private_reason).where(
            m.Availability.kind == 'actual_absence')).all()
        assert stored == ([(who, 'sick')] if records else [])
        notices = db.scalars(select(m.Outbox).where(m.Outbox.kind.in_(['absence_approved', 'availability'])))
        assert sorted((o.kind, o.payload['person_id'], len(o.payload['spans'])) for o in notices) == (
            [('absence_approved', who, 1), ('availability', who, 1)] if records else [])


def test_first_home_read_leaves_out_a_taken_back_absence_without_editing_the_list(rota, monkeypatch):
    from .test_home_pending_absences import attention
    from .test_publication_facts import statements

    h, pub = rota
    unsent_again_by_the_older_version(h, pub, monkeypatch, 'sick')
    with statements(h.app.state.engine) as seen:
        item, = attention(h)
    assert item == {'key': 'absence_pending', 'count': 1, 'sample': [
        {'day': '2026-10-08', 'shift_id': duties(h, pub)[2]['id'], 'status': 'draft'}]}
    assert not any(sql.startswith(('INSERT', 'UPDATE', 'DELETE')) and 'publication_change_lists' in sql for sql in seen)
    assert statuses(h, pub) == ['draft', 'draft']
    assert attention(h, 'approver') == []
    send(h, pub)
    assert statuses(h, pub) == ['withdrawn', 'submitted']
    assert attention(h, 'approver')[0]['absence_days'] == ['2026-10-08']


@both_databases
def test_home_batches_undo_history_across_publications_and_keeps_a_real_withdrawal(rota, monkeypatch):
    from .test_home_pending_absences import attention
    from .test_publication_facts import statements

    h, pub = rota
    _, following = carried_by_the_older_version(h, pub, monkeypatch, 'sick')
    with transaction(h.app.state.engine) as db:
        carried = published_changes.change_list(db, following)
        assert carried.changes[0]['absences'] and carried.changes[0]['id'] in published_changes.taken_back(db, carried)
    w = fast_workspace(h, start='2026-10-11', end='2026-10-18')
    for day in (12, 13):
        w = fast_shift(h, w, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00',
                       people=[h.seed['people'][day - 12]])['workspace']
    other = fast_publish(h, w)['publication_id']
    for day in (0, 1):
        change(h, other, 'sick', day=day)
    send(h, other)
    listed(h, other, 'publication.changes.withdraw', {})
    with statements(h.app.state.engine) as seen:
        item, = attention(h)
    assert item['count'] == 2
    assert [d['day'] for d in item['sample']] == ['2026-10-12', '2026-10-13']
    assert len([sql for sql in seen if 'definition_history.snapshot' in sql]) == 1
    assert len([sql for sql in seen if 'publication_change_lists.changes' in sql]) == 2

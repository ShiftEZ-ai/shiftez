"""What archiving a published rota does to its people (issue 4840): they hear once that their duties to come are withdrawn,
never that an archived rota was published, and a coordinator can say that a rota was not worked, so it counts nowhere."""
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.worker.main import dispatch_batch
from .test_archived_rota_counts import archive, archived_at, rest, rota, rotas, short_rests  # noqa: F401
from .governance_support import identity


def deliver(h):
    """The worker's own delivery of every waiting notice, whatever its time."""
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.Outbox.__table__.update().where(m.Outbox.state == 'queued').values(next_attempt_at=m.now()))
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)


def inbox(h, role='staff'):
    return [(n['title'], n['message']) for n in h.get(role, '/api/notifications')['notifications']]


def two_people(h):
    """The staff member (A) with a duty today and one to come, and B with one to come."""
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)
    w = rota(h, 'October rota', '10-03', '10-10', (3, '18:00', '24:00'))
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[a])['workspace']
    w = h.shift(w, '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[b])['workspace']
    return a, b, h.publish(w)['workspace']


def test_each_person_hears_once_which_duties_are_withdrawn(rotas):  # noqa: F811
    h = rotas
    a, b, w = two_people(h)
    deliver(h)
    before = len(inbox(h)), len(inbox(h, 'staff_b'))
    assert {k: h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")[k] for k in ('worked', 'coming', 'people')} == {
        'worked': 1, 'coming': 2, 'people': 2}
    archive(h, w)
    deliver(h)
    deliver(h)
    for role, known, day in (('staff', before[0], '05 Oct'), ('staff_b', before[1], '06 Oct')):
        mine = inbox(h, role)
        assert len(mine) == known + 1
        title, message = mine[0]
        assert title == 'Your duties in October rota changed' and day in message and 'Now: No duty' in message
    assert not any('03 Oct' in message for _, message in inbox(h)[:1])  # today's duty stands


def test_a_waiting_notice_of_an_archived_rota_is_not_sent(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    archive(h, w)
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['Your duties in October rota changed']


def test_an_archive_undone_at_once_tells_nobody_and_the_first_notice_still_goes_out(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    h.lifecycle(archive(h, w), 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published']


def test_restored_after_people_heard_of_the_withdrawal_they_hear_that_it_is_back(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    archived = archive(h, w)
    deliver(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1  # something moved meanwhile
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published', 'Your duties in October rota changed', 'October rota published']


def test_a_rota_that_was_not_worked_counts_nowhere_and_the_history_says_who_said_so(rest):  # noqa: F811
    h = rest
    over = h.publish(rota(h, 'Test rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    draft = rota(h, 'Next rota', '10-03', '10-10', (3, '06:00', '10:00'))
    now = h.detail(over)['workspace']
    archived = h.command('coordinator', 'workspace.archive', {'reason': 'Only a trial', 'worked': False}, now['id'], now['revision'])['workspace']
    assert short_rests(h, draft) == []
    # Said wrongly, it is put right without restoring the rota.
    again = h.command('coordinator', 'workspace.worked', {'worked': True, 'reason': 'People did work it'}, archived['id'], archived['revision'])['workspace']
    assert short_rests(h, draft) == [6.0]
    h.command('coordinator', 'workspace.worked', {'worked': False, 'reason': 'It was a trial'}, again['id'], again['revision'])
    assert short_rests(h, draft) == []
    with transaction(h.app.state.engine) as db:
        said = [(e.action, e.reason, e.detail.get('worked'), e.actor_id) for e in db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.target_id == over['id'], m.AuditEvent.action.in_(('workspace.archive', 'workspace.worked'))).order_by(m.AuditEvent.seq))]
    me = h.seed['identities']['coordinator']
    assert said == [('workspace.archive', 'Only a trial', False, me), ('workspace.worked', 'People did work it', True, me),
                    ('workspace.worked', 'It was a trial', False, me)]


def test_only_an_archived_published_rota_can_be_marked_and_only_by_who_may_archive_it(rotas):  # noqa: F811
    h = rotas
    live = h.detail(h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace'])['workspace']
    say = lambda role, w, status: h.command(role, 'workspace.worked', {'worked': False, 'reason': 'A trial'}, w['id'], w['revision'], status=status)
    assert say('coordinator', live, 409)['error']['code'] == 'WORKFLOW_STATE'
    archived = archive(h, live)
    say('approver', archived, 403)
    say('coordinator', archived, 200)
    plan = h.lifecycle(rota(h, 'Only a plan', '10-10', '10-17'), 'archive')['workspace']
    assert say('coordinator', plan, 409)['error']['code'] == 'WORKFLOW_STATE'


def test_home_asks_about_rotas_archived_before_the_question_existed_until_somebody_answers(rotas):  # noqa: F811
    h = rotas

    def asked(role='coordinator'):
        return [r['name'] for i in h.get(role, '/api/home')['attention'] if i['key'] == 'archived_worked' for r in i['sample']]
    over = h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    archived = archive(h, over)
    rota(h, 'Next rota', '10-03', '10-10')
    assert asked() == []  # answered when it was archived
    with transaction(h.app.state.engine, write=True) as db:  # as an earlier release archived it
        row = db.get(m.Workspace, over['id'])
        row.archive_state = {k: v for k, v in row.archive_state.items() if k not in ('worked', 'inputs')}
    archived_at(h, over, '2026-10-03T06:00:00+00:00')
    assert asked() == ['September rota'] and asked('approver') == []
    h.command('coordinator', 'workspace.worked', {'worked': True, 'reason': 'Answered on Home: worked'}, archived['id'], archived['revision'])
    assert asked() == []


def test_home_does_not_ask_about_a_rota_that_nothing_open_reads(rotas):  # noqa: F811
    h = rotas
    over = h.publish(rota(h, 'September rota', '09-26', '10-03', (2, '18:00', '24:00')))['workspace']
    archive(h, over)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, over['id'])
        row.archive_state = {k: v for k, v in row.archive_state.items() if k not in ('worked', 'inputs')}
    archived_at(h, over, '2026-10-03T06:00:00+00:00')
    rota(h, 'December rota', '12-01', '12-08')
    assert [i for i in h.get('coordinator', '/api/home')['attention'] if i['key'] == 'archived_worked'] == []

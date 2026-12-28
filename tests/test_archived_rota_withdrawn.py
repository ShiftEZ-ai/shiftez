"""What archiving a published rota does to its people (issue 4840): they hear once that their duties to come are withdrawn,
never that an archived rota was published, and a coordinator can say that a rota was not worked, so it counts nowhere."""
import random
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event

import pytest
from sqlalchemy import select, text
from sqlalchemy.orm import aliased

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import archive_effect, pwa
from apps.api.services.common import UNDO_GRACE_SECONDS
from apps.worker import email_delivery, push_delivery
from apps.worker.main import dispatch_batch
from packages.contracts import schemas as s
from packages.domain.time import aware
from .test_archived_rota_counts import archive, archived_at, day, published_in_parts, rest, rota, rotas, short_rests  # noqa: F401
from .governance_support import identity
from .test_planning_groups_drafts import edit
from .test_pwa_push import ready, subscribe  # noqa: F401


def publication_of(h, workspace):
    with transaction(h.app.state.engine) as db:
        return db.scalar(select(m.Publication.id).where(m.Publication.workspace_id == workspace['id']))


def deliver(h):
    """The worker's own delivery of every waiting notice, whatever its time."""
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(m.Outbox.__table__.update().where(m.Outbox.state == 'queued').values(next_attempt_at=m.now()))
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)


def deliver_due(h):
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)


def inbox(h, role='staff'):
    return [(n['title'], n['message']) for n in h.get(role, '/api/notifications')['notifications']]


def two_people(h):
    """The staff member (A) with a duty running now and one to come, and B with one to come."""
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)
    w = rota(h, 'October rota', '10-03', '10-10', (3, '08:00', '10:00'))  # running: it is 09:00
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
    was, on = inbox(h)[0][1].split('Goes on until it ends: ')
    assert '03 Oct' in on and '03 Oct' not in was  # the running duty was worked and stays


def test_the_number_told_is_the_number_who_get_a_message(rotas):  # noqa: F811
    """Whoever archives knows it, and somebody without a sign-in gets nothing: neither is counted, and the second is said."""
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    b, c = [p for p in h.seed['people'] if p != a][:2]
    identity(h, 'lead', ['coordinator', 'staff'], person=b)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.Identity.id).where(m.Identity.person_id == c)) is None

    def published(name, first, last, *people):
        w = rota(h, name, first, last)
        for hour, person in zip((8, 10, 12), people):
            w = h.shift(w, f'2026-{first}T{hour:02}:00:00+02:00', f'2026-{first}T{hour + 2}:00:00+02:00', people=[person])['workspace']
        return h.publish(w)['workspace']
    several, own = published('October rota', '10-05', '10-10', a, b, c), published('Later rota', '10-19', '10-24', b)
    deliver(h)

    def told(w, role):
        found = h.get(role, f"/api/workspaces/{w['id']}/archive-effect")
        return found['people'], found['no_sign_in']
    assert [told(w, role) for w in (several, own) for role in ('coordinator', 'lead')] == [(2, 1), (1, 1), (1, 0), (0, 0)]
    known = len(inbox(h)), len(inbox(h, 'lead'))
    for w in several, own:
        h.command('lead', 'workspace.archive', {'reason': 'Not needed'}, w['id'], h.detail(w)['workspace']['revision'])
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'lead'))) == (known[0] + 1, known[1])


def test_whoever_has_a_duty_tonight_hears_of_the_archive_and_of_the_way_back(rotas):  # noqa: F811
    """The day of the archive stays with the archived rota, but a duty that has not begun is off all the same."""
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-01', '10-10', (3, '08:00', '10:00'), (3, '18:00', '24:00')))
    old, w = w['publication_id'], w['workspace']
    deliver(h)
    known = len(inbox(h))
    found = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
    assert (found['worked'], found['coming'], found['people'], found['on_duty']) == (1, 1, 1, 1)
    archive(h, w)
    deliver(h)
    with transaction(h.app.state.engine) as db:  # counted again when it was archived
        assert db.scalar(select(m.AuditEvent).where(m.AuditEvent.target_id == w['id'], m.AuditEvent.action == 'workspace.archive')).detail['on_duty'] == 1
    title, message = inbox(h)[0]
    assert len(inbox(h)) == known + 1 and title == 'Your duties in October rota changed'
    was, on = message.split('Goes on until it ends: ')
    assert '18:00' in was and '08:00' not in was and 'Now: No duty' in was and '08:00' in on
    # Changed before it comes back: tonight's duty is news again, the running one is not.
    draft = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-01', 'ends_on': '2026-10-10',
                      'replaces_publication_id': old})['workspace']
    done = h.publish(h.detail(draft)['workspace'])
    deliver(h)
    with transaction(h.app.state.engine) as db:
        told = db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + done['publication_id'])).payload['person_changes']
    [change] = told.values()
    assert change['removed'] == [] and [aware(d['start']).hour for d in change['added']] == [16]  # 18:00 here


def test_the_persons_own_pages_the_feed_and_who_is_on_say_the_same_as_the_notice(rotas):  # noqa: F811
    h = rotas
    me = h.get('staff', '/api/me')['person_id']
    w = h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '18:00', '23:00')))['workspace']
    [duty] = h.detail(w)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [me]
    feed = h.command('staff', 'calendar_feed.create', {})['path']
    today = 'start=2026-10-03&end=2026-10-04'

    def shown():
        card = h.get('staff', f'/api/people/{me}/card')
        return {'own schedule': [s['id'] for s in h.get('staff', '/api/schedule/sessions?' + today)['shifts']],
                'who is on, for a colleague': [s['id'] for s in h.get('staff', f'/api/schedule/sessions?{today}&include_colleagues=true')['shifts']],
                'who is on, for a planner': [s['id'] for s in h.get('coordinator', '/api/schedule/sessions?' + today)['shifts']],
                'own card': [duty['id']] * (duty['id'] in str(card)),
                'calendar feed': [duty['id']] * h.client('staff').get(feed).text.count('BEGIN:VEVENT')}
    deliver(h)
    theirs, gone = {key: [duty['id']] for key in shown()}, {key: [] for key in shown()}
    assert shown() == theirs
    archived = archive(h, w)
    deliver(h)
    assert 'Now: No duty' in inbox(h)[0][1] and shown() == gone
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert inbox(h)[0][1].startswith('Was: No duty') and shown() == theirs


def test_a_rota_archived_before_its_first_notice_went_out_is_news_to_nobody_until_it_comes_back(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    archived = archive(h, w)
    deliver(h)
    assert inbox(h) == inbox(h, 'staff_b') == []
    h.lifecycle(archived, 'restore')
    deliver(h)
    deliver(h)
    assert [title for title, _ in inbox(h)] == [title for title, _ in inbox(h, 'staff_b')] == ['October rota published']


def changed(h, w, day, person, source='base_publication_id'):
    """A published change: the duty of this day goes to somebody else. An archived rota is changed first and takes its own
    place (`replaces_publication_id`)."""
    draft = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
                      source: publication_of(h, w)})['workspace']
    duty = next(s for s in h.detail(draft)['shifts'] if s['start'].startswith(f'2026-10-0{day}'))
    draft = edit(h, draft, duty, [{'person_id': person, 'start': duty['start'], 'end': duty['end']}])['workspace']
    return h.publish(draft)['workspace']


def test_whoever_lost_a_duty_in_a_change_that_was_never_sent_hears_that_it_is_gone(rotas):  # noqa: F811
    """What counts is the last word each person was sent, also where the newest version no longer names them."""
    h = rotas
    a, b, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, changed(h, w, 5, b))
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 1, known[1] + 1)
    mine, theirs = inbox(h)[0][1], inbox(h, 'staff_b')[0][1]
    assert '05 Oct' in mine and 'Now: No duty' in mine
    assert '06 Oct' in theirs and '05 Oct' not in theirs  # B was never told of the duty of the 5th
    h.lifecycle(archived, 'restore')
    deliver(h)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 1, known[1] + 2)
    theirs = inbox(h, 'staff_b')[0][1]
    assert theirs.startswith('Was: No duty') and '05 Oct' in theirs and '06 Oct' in theirs


def test_whoever_lost_their_last_duty_in_an_unread_change_is_counted_and_told_though_nobody_is_left_on_the_rota(rotas):  # noqa: F811
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    w = h.publish(rota(h, 'October rota', '10-03', '10-10', (5, '08:00', '12:00')))['workspace']
    deliver(h)
    known = len(inbox(h))
    draft = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
                      'base_publication_id': publication_of(h, w)})['workspace']
    [duty] = h.detail(draft)['shifts']
    assert [p['person_id'] for p in duty['participants']] == [a]
    draft = h.command('coordinator', 'shift.action', {'workspace_id': draft['id'], 'shift_ids': [duty['id']], 'action': 'cancel',
                      'reason': 'Closed that day'}, revision=draft['revision'])['workspace']
    w = h.publish(draft)['workspace']
    found = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
    assert (found['coming'], found['people']) == (0, 1)
    archive(h, w)
    deliver(h)
    assert len(inbox(h)) == known + 1 and '05 Oct' in inbox(h)[0][1] and 'Now: No duty' in inbox(h)[0][1]


def test_the_dialog_counts_only_what_the_rota_still_holds(rotas):  # noqa: F811
    """A newer rota took its place from 7 October. The same after an Undo; and only those people are told."""
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)
    w = rota(h, 'October rota', '10-01', '10-10', (1, '08:00', '12:00'))
    for day, pid in ((5, a), (8, a), (9, b)):
        w = h.shift(w, f'2026-10-0{day}T08:00:00+02:00', f'2026-10-0{day}T12:00:00+02:00', people=[pid])['workspace']
    publication = h.publish(w)
    newer = h.command('coordinator', 'workspace.create', {'name': 'From the seventh', 'starts_on': '2026-10-07', 'ends_on': '2026-10-10',
                      'replaces_publication_id': publication['publication_id']})['workspace']
    if copied := [duty['id'] for duty in h.detail(newer)['shifts']]:
        newer = h.command('coordinator', 'shift.action', {'workspace_id': newer['id'], 'shift_ids': copied, 'action': 'remove',
                          'reason': 'Planned anew'}, revision=newer['revision'])['workspace']
    h.publish(h.shift(newer, '2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', people=[b])['workspace'])
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    w = h.detail(publication['workspace'])['workspace']
    for _ in range(2):
        found = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
        assert {key: found[key] for key in ('worked', 'coming', 'people')} == {'worked': 1, 'coming': 1, 'people': 1}
        w = h.lifecycle(archive(h, w), 'restore')['workspace']
    archive(h, w)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 1, known[1])
    assert '05 Oct' in inbox(h)[0][1] and '08 Oct' not in inbox(h)[0][1]


ALL, LATER = '10-04', '10-05'  # The new rota begins with the archived one, or a day later.
MORNING = '08:00', '12:00'
HERS = {7: (7, MORNING), 8: (8, MORNING), 'later on 8': (8, ('14:00', '18:00'))}


@pytest.mark.parametrize('first, hers, path', [
    (ALL, None, 'straight'), (ALL, 7, 'straight'), (ALL, 8, 'straight'), (ALL, 'later on 8', 'straight'),
    (LATER, None, 'straight'), (LATER, 7, 'straight'), (LATER, 8, 'straight'), (LATER, 'later on 8', 'straight'),
    (ALL, None, 'archived twice'), (LATER, None, 'archived again after it'), (LATER, 7, 'also changed after it'),
    (ALL, 7, 'new one archived'), (ALL, 8, 'new one archived'), (ALL, 'later on 8', 'new one archived'),
    (ALL, 7, 'new one archived and back'),
])
def test_a_new_rota_on_the_days_does_not_swallow_that_a_duty_is_gone(rotas, first, hers, path):  # noqa: F811
    """A was told of the 5th and the 8th, the rota is archived, and an independent new one has the days before the worker
    comes. A hears once that they are gone, also when the new rota is announced to them. The very same duty in the new
    rota (`hers` 8) is not gone, and at another time that day it is what A has now. B is only on the new rota and hears only of that."""
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    identity(h, 'staff_b', ['staff'], person=b)

    def planned(name, start, *duties):
        w = h.workspace(name, '2026-' + start, '2026-10-10')
        for when, hours, person in duties:
            w = h.shift(w, *day(when, *hours), people=[person])['workspace']
        return w
    old = h.publish(planned('October rota', ALL, (5, MORNING, a), (8, MORNING, a)))['workspace']
    deliver(h)
    known = len(inbox(h))
    archived = archive(h, old)
    if path == 'archived twice':
        archived = archive(h, h.lifecycle(archived, 'restore')['workspace'])
    new = h.publish(planned('New rota', first, (9, ('14:00', '18:00'), b), *([(*HERS[hers], a)] if hers else [])))['workspace']
    if path == 'archived again after it':
        archive(h, h.lifecycle(h.detail(archived)['workspace'], 'restore')['workspace'])
    if path == 'also changed after it':
        rest_of_it = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-' + ALL, 'ends_on': '2026-' + first,
                               'replaces_publication_id': publication_of(h, old)})['workspace']
        c = next(p for p in h.seed['people'] if p not in (a, b))
        h.publish(h.shift(rest_of_it, *day(4, *MORNING), people=[c])['workspace'])
    if path.startswith('new one archived'):
        new = archive(h, new)
        if path.endswith('back'):
            h.lifecycle(new, 'restore')
    for _ in range(3):
        deliver(h)
    heard = inbox(h)[:len(inbox(h)) - known]
    announced = path != 'new one archived'
    [gone] = [message for title, message in heard if title == 'Your duties in October rota changed']
    was, now = gone.split('Now: ')
    assert '05 Oct' in was and ('08 Oct' in was) == (hers != 8 or not announced)
    if announced and hers == 'later on 8':
        assert '08 Oct 2026 14:00' in now and 'No duty' not in now
    else:
        assert now.startswith('No duty')
    assert [title for title, _ in heard if 'October rota' not in title] == ['New rota published'] * bool(hers and announced)
    assert [title for title, _ in inbox(h, 'staff_b')] == ['New rota published'] * announced
    with transaction(h.app.state.engine) as db:  # on the phone and by e-mail too
        note = db.scalar(select(m.Notification).where(m.Notification.message == gone))
        assert pwa.notification_reaches(db, note)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('case', ['same duty', 'other time', 'other place', 'other type', 'other role', 'other day', 'no duty'])
def test_what_a_person_has_that_day_in_a_new_rota_is_said_once_in_the_app_by_push_and_by_email(ready, case):  # noqa: F811
    """A was told of 5 October, 08:00 to 12:00, before an independent rota took the days. Only the very same duty is not gone."""
    h = ready
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(
            smtp_enabled=True, sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
    h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
              'event_defaults': {'duty_changed': {'email': 'on'}}, 'reason': 'All channels'}, revision=2)
    subscribe(h, 'staff')
    kind = h.configure('assignment_types', {'name': 'Open clinic', 'starts_on': '2020-01-01',
                       'definition': {'purpose': 'staffed', 'requirements': [{'from_minute': 0, 'minimum': 0}]}})['record']['id']
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)

    def planned(name, when, hours, person, *, role='staff', **more):
        start, end = day(when, *hours)
        return h.shift(h.workspace(name, '2026-10-04', '2026-10-10'), start, end,
                       people=[{'person_id': person, 'start': start, 'end': end, 'participation': role}], **more)['workspace']
    old = h.publish(planned('October rota', 5, MORNING, a))['workspace']
    deliver(h)
    archive(h, old)
    h.publish({'same duty': lambda: planned('New rota', 5, MORNING, a), 'other time': lambda: planned('New rota', 5, ('13:00', '17:00'), a),
               'other place': lambda: planned('New rota', 5, MORNING, a, location=1), 'other type': lambda: planned('New rota', 5, MORNING, a, typ=kind),
               'other role': lambda: planned('New rota', 5, MORNING, a, role='supervisor'), 'other day': lambda: planned('New rota', 6, MORNING, a),
               'no duty': lambda: planned('New rota', 5, MORNING, b)}[case]())
    for _ in range(3):
        deliver(h)
    with transaction(h.app.state.engine) as db:
        notes = [note for note in db.scalars(select(m.Notification).where(m.Notification.title == 'Your duties in October rota changed'))]
        reached = [(len(list(db.scalars(select(channel).where(channel.source_outbox_id == note.outbox_id, channel.identity_id == note.identity_id)))),
                    pwa.notification_reaches(db, note)) for note in notes for channel in (m.PushDelivery, m.EmailDelivery)]
        if case == 'same duty':
            assert notes == []
            return
        place = db.get(m.Location, h.seed['locations'][1]).name
    [note] = notes
    assert note.identity_id == h.seed['identities']['staff'] and reached == [(1, True), (1, True)]
    was, now = note.message.split('Now: ')
    assert 'Mon 05 Oct 2026 08:00–12:00' in was
    if case in ('other day', 'no duty'):
        assert now.startswith('No duty')
    else:
        assert {'other time': 'Mon 05 Oct 2026 13:00–17:00', 'other place': f'{place} · Mon 05 Oct 2026 08:00–12:00',
                'other type': 'Open clinic · ', 'other role': '08:00–12:00 · as supervisor'}[case] in now
        assert ('as staff' in was) == (case == 'other role')


def test_whoever_was_never_told_of_a_duty_hears_only_of_the_new_rota(rotas):  # noqa: F811
    h = rotas
    archive(h, h.publish(rota(h, 'October rota', '10-04', '10-10', (5, *MORNING)))['workspace'])
    h.publish(rota(h, 'New rota', '10-04', '10-10', (7, *MORNING)))
    for _ in range(2):
        deliver(h)
    assert [title for title, _ in inbox(h)] == ['New rota published']


def test_where_a_notice_is_missing_people_count_as_told(rotas):  # noqa: F811
    """No release deletes notices, but nobody may be left with a duty because nobody knows what they were sent."""
    h = rotas
    _, _, w = two_people(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(db.scalar(select(m.Outbox).where(m.Outbox.event_key == 'publication:' + publication_of(h, w))))
    archive(h, w)
    deliver(h)
    assert [title for title, _ in inbox(h)] == [title for title, _ in inbox(h, 'staff_b')] == ['Your duties in October rota changed']


def test_a_swap_that_its_own_message_told_counts_as_told(rotas):  # noqa: F811
    """The notice of the version waits and is dropped, but both colleagues read that the swap is in the published rota."""
    h = rotas
    a, b, w = two_people(h)
    deliver(h)
    duty = next(s for s in h.detail(w)['shifts'] if s['start'].startswith('2026-10-05'))
    swap = h.command('staff', 'swap.offer', {'kind': 'give', 'publication_id': publication_of(h, w), 'recipient_person_id': b,
        'assignment_id': duty['participants'][0]['id'], 'expires_at': (m.now() + timedelta(hours=6)).isoformat(), 'reason': 'Away that day'})['swap']
    swap = h.command('staff_b', 'swap.accept', {'reason': 'Happy to cover'}, swap['id'], swap['revision'])['swap']
    h.command('staff', 'swap.confirm', {'reason': 'Agreed'}, swap['id'], swap['revision'])
    with transaction(h.app.state.engine) as db:
        change = db.get(m.Workspace, db.get(m.SwapRequest, swap['id']).workspace_id)
        change = {'id': change.id, 'revision': change.revision}
    h.command('approver', 'workspace.approve', {'reason': 'Fine'}, change['id'], change['revision'])
    now = h.detail(change)['workspace']
    assert now['status'] == 'published'
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archive(h, now)
    deliver(h)
    mine, theirs = inbox(h)[:len(inbox(h)) - known[0]], inbox(h, 'staff_b')[:len(inbox(h, 'staff_b')) - known[1]]
    assert 'Give-away published' in [title for title, _ in mine] and not any('changed' in title for title, _ in mine)
    title, message = theirs[0]
    assert title.endswith('changed') and '05 Oct' in message and '06 Oct' in message and 'Now: No duty' in message


def test_archived_again_before_back_went_out_nobody_hears_the_same_thing_twice(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    deliver(h)
    again = archive(h, h.lifecycle(archived, 'restore')['workspace'])
    deliver(h)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 1, known[1] + 1)
    assert final(h, again)


def test_a_part_of_a_running_duty_that_has_not_begun_is_withdrawn_from_its_person(rotas):  # noqa: F811
    h = rotas
    a = h.get('staff', '/api/me')['person_id']
    b = next(p for p in h.seed['people'] if p != a)
    start, noon, end = (f'2026-10-03T{hour}:00:00+02:00' for hour in ('08', '14', '20'))
    w = h.shift(h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10'})['workspace'],
                start, end, people=[b, a])['workspace']
    w = published_in_parts(h, w, noon, b, a)
    deliver(h)
    known = len(inbox(h))
    found = h.get('coordinator', f"/api/workspaces/{w['id']}/archive-effect")
    assert (found['worked'], found['coming'], found['people'], found['on_duty']) == (1, 1, 1, 1)
    archive(h, w)
    deliver(h)
    assert len(inbox(h)) == known + 1 and 'Now: No duty' in inbox(h)[0][1]


def test_changed_before_it_comes_back_while_the_worker_stands_still_whoever_keeps_a_duty_hears_nothing(rotas):  # noqa: F811
    h = rotas
    a, b, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archive(h, w)
    changed(h, w, 5, b, 'replaces_publication_id')
    deliver(h)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 1, known[1] + 1)
    assert '05 Oct' in inbox(h)[0][1] and 'Now: No duty' in inbox(h)[0][1]
    theirs = inbox(h, 'staff_b')[0][1]
    assert theirs.startswith('Was: No duty') and '05 Oct' in theirs and '06 Oct' not in theirs


@pytest.mark.parametrize('seed', range(6))
def test_whatever_the_order_the_last_word_is_true_and_every_message_was_news(rotas, monkeypatch, seed):  # noqa: F811
    """Changes, archives, restores and changes before a restore drawn at random, the worker in time or late. Read is only what stands in the Inbox."""
    from .clock_support import freeze_clock
    h, draw = rotas, random.Random(4840 + seed)
    a, b, w = two_people(h)
    c = next(p for p in h.seed['people'] if p not in (a, b))
    identity(h, 'staff_c', ['staff'], person=c)
    roles, clock, path = {a: 'staff', b: 'staff_b', c: 'staff_c'}, [m.now()], []
    freeze_clock(monkeypatch, lambda: clock[0])
    versions, live = {}, True

    def in_force(w):
        """{person: the starts of their duties to come} of the version published now, read from the rota."""
        rows = [(p['person_id'], aware(s['start'])) for s in h.detail(w)['shifts'] for p in s['participants']]
        return {pid: {start for who, start in rows if who == pid and start > clock[0]} for pid in roles}

    def believed(pid):
        """What this person takes for true after reading every message in turn."""
        known = set()
        with transaction(h.app.state.engine) as db:
            rows = db.execute(select(m.Notification.title, m.Outbox.payload).join(m.Outbox, m.Outbox.id == m.Notification.outbox_id).where(
                m.Notification.identity_id == h.seed['identities'][roles[pid]], m.Outbox.kind == 'publication').order_by(m.Notification.seq)).all()
        for title, payload in rows:
            if title.endswith('goes on'):
                continue  # A duty under way: nothing changes, and it is none to come.
            if title.endswith('changed'):
                change = payload['person_changes'][pid]
                gone, new = ({aware(d['start']) for d in change[key]} for key in ('removed', 'added'))
                assert gone <= known and not new & known and gone | new, (path, title, 'told twice, or of a duty never named')
                known = known - gone | new
            else:
                assert known != versions[payload['publication_id']][pid] or not known, (path, title, 'told twice')
                known = set(versions[payload['publication_id']][pid])
        return known
    versions[publication_of(h, w)] = in_force(w)
    for _ in range(9):
        step = draw.choice(['worker', 'worker', 'turn', 'turn', 'change'] if live else ['worker', 'turn', 'change'])
        path.append(step)
        if step == 'turn':
            w = h.lifecycle(h.detail(w)['workspace'], 'archive' if live else 'restore')['workspace']
            live = not live
        elif step == 'change':
            day, pid = draw.choice([5, 6]), draw.choice([a, b, c])
            path[-1] = f'{day} Oct to {"abc"[[a, b, c].index(pid)]}'
            if any(start.day == day for start in in_force(w)[pid]):
                continue
            w = changed(h, w, day, pid, 'base_publication_id' if live else 'replaces_publication_id')
            live = True
            versions[publication_of(h, w)] = in_force(w)
        else:
            deliver_due(h)
        clock[0] += timedelta(seconds=draw.choice([1, 11, 60]))
    for _ in range(2):
        clock[0] += timedelta(minutes=5)
        deliver_due(h)
    true = in_force(w) if live else {pid: set() for pid in roles}
    assert {pid: believed(pid) for pid in roles} == true, path


def test_an_archive_undone_at_once_tells_nobody_and_the_first_notice_still_goes_out(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    h.lifecycle(archive(h, w), 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published']
    # A second time is as quiet as the first.
    h.lifecycle(archive(h, w), 'restore')
    deliver(h)
    assert [title for title, _ in inbox(h)] == ['October rota published']


def test_back_after_a_minute_exactly_the_people_who_were_sent_the_withdrawal_hear_it(rotas, monkeypatch):  # noqa: F811
    """The withdrawal goes out seconds after the archive. Whoever read it must not stay at home (issue 4840)."""
    from .clock_support import freeze_clock
    h = rotas
    a, b, w = two_people(h)
    # C is on the rota too, with a duty that is running only: nothing of theirs is withdrawn.
    c = next(p for p in h.seed['people'] if p not in (a, b))
    identity(h, 'staff_c', ['staff'], person=c)
    change = h.command('coordinator', 'workspace.create', {'name': 'October rota', 'starts_on': '2026-10-03', 'ends_on': '2026-10-10',
                       'base_publication_id': publication_of(h, w)})['workspace']
    w = h.publish(h.shift(change, '2026-10-03T08:30:00+02:00', '2026-10-03T16:00:00+02:00', people=[c])['workspace'])['workspace']
    deliver(h)
    known = {role: len(inbox(h, role)) for role in ('staff', 'staff_b', 'staff_c')}
    archived = archive(h, w)
    deliver(h)
    assert {role: len(inbox(h, role)) - n for role, n in known.items()} == {'staff': 1, 'staff_b': 1, 'staff_c': 1}
    goes_on = inbox(h, 'staff_c')  # C is on duty at the archive, so C hears once that the duty goes on, and nothing of the return
    assert goes_on[0] == ('Your duty in October rota goes on',
                          'Clinical review session · North consulting room · Sat 03 Oct 2026 08:30–16:00. '
                          'The rota was archived. This duty stays yours, and in Schedule, until it ends.')
    minute = m.now() + timedelta(minutes=1)
    freeze_clock(monkeypatch, lambda: minute)
    h.lifecycle(archived, 'restore')
    minute += timedelta(minutes=1)
    deliver(h)
    deliver(h)
    assert {role: len(inbox(h, role)) - n for role, n in known.items()} == {'staff': 2, 'staff_b': 2, 'staff_c': 1}
    assert inbox(h, 'staff_c') == goes_on
    for role, date in (('staff', '05 Oct'), ('staff_b', '06 Oct')):
        title, message = inbox(h, role)[0]
        assert title == 'Your duties in October rota changed' and message.startswith('Was: No duty') and date in message


def test_back_names_only_the_duties_still_to_come(rotas, monkeypatch):  # noqa: F811
    from .clock_support import freeze_clock
    h = rotas
    old = h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '10:00', '12:00'), (5, *MORNING)))['workspace']
    deliver(h)
    archived = archive(h, old)
    deliver(h)
    assert '03 Oct 2026 10:00' in inbox(h)[0][1] and '05 Oct 2026 08:00' in inbox(h)[0][1]
    later = m.now() + timedelta(minutes=90)  # half past ten
    freeze_clock(monkeypatch, lambda: later)
    h.lifecycle(archived, 'restore')
    deliver(h)
    title, message = inbox(h)[0]
    assert title == 'Your duties in October rota changed' and message.startswith('Was: No duty')
    assert '05 Oct 2026 08:00' in message and '03 Oct' not in message


def test_a_message_that_waits_to_go_to_a_phone_stays_back_while_its_rota_is_archived(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    archived = archive(h, w)
    deliver(h)

    def reached():
        with transaction(h.app.state.engine) as db:
            notes = db.scalars(select(m.Notification).where(m.Notification.identity_id == h.seed['identities']['staff']).order_by(m.Notification.seq))
            return [(note.title, pwa.notification_reaches(db, note)) for note in notes]
    assert reached() == [('October rota published', False), ('Your duties in October rota changed', True)]
    h.lifecycle(archived, 'restore')
    assert reached()[0] == ('October rota published', True)


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('restored', [False, True], ids=['archived', 'archived and restored'])
@pytest.mark.parametrize('way', ['push', 'email'])
def test_a_message_that_failed_once_is_asked_again_before_the_next_try(ready, monkeypatch, way, restored):  # noqa: F811
    """The first message is queued for the phone or as an e-mail and its first try fails; then the rota is archived. While
    that holds the old message is not sent, however late the next try: only the withdrawal is. Undone in time it still goes."""
    h, tried, working = ready, [], [False]

    def attempt():
        """What the worker's own loop does for this way of sending, whatever the time of the next try."""
        with transaction(h.app.state.engine, write=True) as db:
            db.execute(m.Outbox.__table__.update().where(m.Outbox.kind == way, m.Outbox.state.in_(('queued', 'retry'))).values(next_attempt_at=m.now()))
        tried.clear()
        if way == 'push':
            push_delivery.dispatch_pending(h.app.state.engine, h.settings)
        else:
            for _ in range(12):
                email_delivery.dispatch_one(h.app.state.engine, h.settings, h.seed['department_id'])
        return len(tried)

    def post(*_args):
        tried.append('push')
        return (201 if working[0] else 503), None

    def send(*_args):
        tried.append('email')
        if not working[0]:
            raise email_delivery.DeliveryError('SMTP_UNAVAILABLE', retry=True)
    monkeypatch.setattr(push_delivery.transport, 'post', post)
    monkeypatch.setattr(email_delivery, 'send', send)

    def states():
        """[(what the message is, its state)] of this way of sending, oldest first."""
        child, source, D = aliased(m.Outbox), aliased(m.Outbox), m.PushDelivery if way == 'push' else m.EmailDelivery
        with transaction(h.app.state.engine) as db:
            return [('withdrawn' if ':withdrawn:' in key else 'first', state, error) for key, state, error in db.execute(
                select(source.event_key, child.state, child.last_error).join(D, D.outbox_id == child.id).join(source, source.id == D.source_outbox_id)
                .where(D.identity_id == h.seed['identities']['staff']).order_by(child.seq))]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).email_settings = s.EmailSettings(
            smtp_enabled=True, sender_address='rota@example.org', smtp_host='relay.example.org').model_dump(mode='json')
        db.get(m.Person, db.get(m.Identity, h.seed['identities']['staff']).person_id).work_email = 'person@example.org'
    h.command('admin', 'notification.policy.update', {'department_id': h.seed['department_id'], 'push_enabled': True,
              'event_defaults': {kind: {'email': 'on'} for kind in ('publication', 'duty_changed')}, 'reason': 'All channels'}, revision=2)
    subscribe(h, 'staff')
    w = h.publish(rota(h, 'October rota', '10-04', '10-10', (5, *MORNING)))['workspace']
    deliver(h)
    assert attempt() >= 1 and [(what, state) for what, state, _ in states()] == [('first', 'retry')]
    archived = archive(h, w)
    if restored:
        h.lifecycle(archived, 'restore')
    else:
        deliver(h)
    working[0] = True
    attempt()
    first, *more = states()
    if restored:
        assert first[1] == 'sent' and more == []
    else:
        assert first[1] != 'sent' and first[2] == {'push': 'PUSH_ACCESS_ENDED', 'email': 'EMAIL_ACCESS_ENDED'}[way]
        assert [(what, state) for what, state, _ in more] == [('withdrawn', 'sent')]
        assert attempt() == 0


def test_back_before_the_worker_sent_anything_nobody_hears_of_it_however_late(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:  # an hour ago, while the worker stood still
        db.get(m.Workspace, w['id']).archived_at = m.now() - timedelta(hours=1)
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == known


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


def final(h, workspace):
    with transaction(h.app.state.engine) as db:
        return archive_effect.is_final(db, db.get(m.Workspace, workspace['id']))


def withdrawal(db, publication_id):
    return db.scalar(select(m.Outbox).where(m.Outbox.event_key.startswith(archive_effect.withdrawn_key(publication_id)))
                     .order_by(m.Outbox.seq.desc()).limit(1))


def test_the_archive_is_final_once_the_worker_sent_the_withdrawal_however_long_it_stands_still(rotas):  # noqa: F811
    h = rotas
    _, b, w = two_people(h)
    pid = publication_of(h, w)
    duty = sorted(h.get('coordinator', '/api/publications/' + pid)['snapshot']['shifts'], key=lambda s: s['start'])[1]
    h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': duty['id'], 'assignment_id': duty['participants'][0]['id'],
              'person_id': b, 'reason': 'Waits for its approval'}, pid)
    waiting = lambda: h.get('coordinator', f'/api/publications/{pid}/pending-changes')['changes']
    before = waiting()
    assert len(before) == 1
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Workspace, w['id'])
        due = archive_effect.final_at(row)
        assert due == aware(row.archived_at) + timedelta(seconds=UNDO_GRACE_SECONDS)
        assert aware(withdrawal(db, pid).next_attempt_at) == due
        row.archived_at = m.now() - timedelta(hours=1)  # an hour ago, while the worker stood still
    assert not final(h, w)
    restored = h.lifecycle(archived, 'restore')['workspace']
    assert waiting() == before and not final(h, w)
    archive(h, restored)
    assert not final(h, w)
    deliver(h)
    assert final(h, w)


def test_an_archive_with_nobody_to_tell_becomes_final_too_and_nobody_hears_of_it(rotas):  # noqa: F811
    h = rotas
    w = h.publish(rota(h, 'October rota', '10-03', '10-10', (3, '08:00', '08:30')))['workspace']  # over at 09:00
    deliver(h)
    known = {role: inbox(h, role) for role in ('staff', 'approver', 'admin')}
    archived = archive(h, w)
    assert not final(h, w)
    deliver(h)
    assert final(h, w)
    h.lifecycle(archived, 'restore')
    deliver(h)
    assert {role: inbox(h, role) for role in known} == known


def test_an_archive_of_an_earlier_release_is_final_when_its_time_is_over(rotas):  # noqa: F811
    h = rotas
    _, _, w = two_people(h)
    archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:
        db.delete(withdrawal(db, publication_of(h, w)))
    assert not final(h, w)
    archived_at(h, w, '2026-10-03T06:00:00+00:00')
    assert final(h, w)


def test_what_ends_with_the_archive_and_the_withdrawal_happen_both_or_neither(rotas, monkeypatch):  # noqa: F811
    from apps.worker import main as worker
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    pid, known, calls = publication_of(h, w), len(inbox(h)), []
    archive(h, w)

    def ends(db, event, fails=True):
        calls.append(event.payload['publication_id'])
        db.get(m.Workspace, w['id']).archive_reason = 'Ended with it'
        db.flush()
        if fails:
            raise RuntimeError('cannot end it')

    def reason():
        with transaction(h.app.state.engine) as db:
            return db.get(m.Workspace, w['id']).archive_reason, withdrawal(db, pid).state
    monkeypatch.setattr(worker, 'on_final', ends)
    before = reason()[0]
    deliver(h)
    assert reason() == (before, 'retry') and before != 'Ended with it'
    assert len(inbox(h)) == known and not final(h, w)
    monkeypatch.setattr(worker, 'on_final', lambda db, event: ends(db, event, fails=False))
    with transaction(h.app.state.engine, write=True) as db:
        withdrawal(db, pid).next_attempt_at = m.now()
    deliver(h)
    deliver(h)
    assert reason() == ('Ended with it', 'available_in_app') and calls == [pid, pid]
    assert len(inbox(h)) == known + 1 and final(h, w)


def test_only_the_people_named_hear_of_an_archive_and_a_failed_withdrawal_dies_with_the_restore(rotas):  # noqa: F811
    """Coordinators and approvers get every publication notice: this one would tell them that the rota was published."""
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    known = {role: inbox(h, role) for role in ('approver', 'admin')}
    archived = archive(h, w)
    deliver(h)
    restored = h.lifecycle(archived, 'restore')['workspace']
    deliver(h)
    assert {role: inbox(h, role) for role in known} == known
    heard = len(inbox(h))
    again = archive(h, restored)
    with transaction(h.app.state.engine, write=True) as db:
        withdrawal(db, publication_of(h, w)).state = 'failed'
    assert not final(h, w)
    h.lifecycle(again, 'restore')
    with transaction(h.app.state.engine) as db:
        assert withdrawal(db, publication_of(h, w)).state == 'superseded'  # an operator can no longer send it
    deliver(h)
    assert len(inbox(h)) == heard


def test_a_back_notice_lost_to_a_second_archive_is_made_up_for(rotas, monkeypatch):  # noqa: F811
    """Told of the withdrawal, restored, archived again before the worker sent "back", undone: the last word stays right."""
    from .clock_support import freeze_clock
    h = rotas
    _, _, w = two_people(h)
    deliver(h)
    freeze_clock(monkeypatch)  # the second withdrawal is never due by itself, however slow the machine is
    archived = archive(h, w)
    deliver(h)
    restored = h.lifecycle(archived, 'restore')['workspace']
    again = archive(h, restored)
    with transaction(h.app.state.engine, write=True) as db:
        dispatch_batch(db)  # only what is due: "back" is, and dropped; the second withdrawal is not yet
    h.lifecycle(again, 'restore')
    deliver(h)
    heard = [message for title, message in inbox(h) if title == 'Your duties in October rota changed']
    assert len(heard) == 2 and heard[0].startswith('Was: No duty') and 'Now: No duty' in heard[1]


@pytest.mark.postgres
def test_a_restore_while_the_worker_sends_waits_and_tells_the_same_people(pg, monkeypatch):
    """The withdrawal is written but not yet stored when Restore is pressed: it must not be missed."""
    from apps.worker import main as worker
    h = pg
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    sending, go_on = Event(), Event()

    def held(db, event):
        sending.set()
        assert go_on.wait(20)
    monkeypatch.setattr(worker, 'on_final', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            delivery = pool.submit(deliver, h)
            assert sending.wait(20)
            pressed = pool.submit(h.lifecycle, archived, 'restore')
            waits = text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND query LIKE 'SELECT outbox%'")
            with h.app.state.engine.connect() as probe:
                for _ in range(200):  # Restore stands at the notices and waits for the delivery under way.
                    if (waiting := probe.scalar(waits)) or pressed.done():
                        break
                    probe.rollback()
                    Event().wait(.1)
            assert waiting and not pressed.done()
        finally:
            go_on.set()
        delivery.result(30)
        assert pressed.result(30)['workspace']['status'] == 'published'
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == (known[0] + 2, known[1] + 2)
    assert inbox(h)[0][1].startswith('Was: No duty') and 'Now: No duty' in inbox(h)[1][1]


@pytest.mark.postgres
def test_a_delivery_while_restore_is_under_way_sends_no_withdrawal(pg, monkeypatch):
    from apps.api.services import restore_check
    h = pg
    _, _, w = two_people(h)
    deliver(h)
    known = len(inbox(h)), len(inbox(h, 'staff_b'))
    archived = archive(h, w)
    with transaction(h.app.state.engine, write=True) as db:  # due now
        withdrawal(db, publication_of(h, w)).next_attempt_at = m.now()
    told, go_on, tell = Event(), Event(), restore_check.tell

    def held(*args):
        answer = tell(*args)
        args[0].flush()
        told.set()
        assert go_on.wait(20)
        return answer
    monkeypatch.setattr(restore_check, 'tell', held)
    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            pressed = pool.submit(h.lifecycle, archived, 'restore')
            assert told.wait(20)
            delivery = pool.submit(deliver_due, h)
            Event().wait(.5)
        finally:
            go_on.set()
        assert pressed.result(30)['workspace']['status'] == 'published'
        delivery.result(30)
    deliver(h)
    assert (len(inbox(h)), len(inbox(h, 'staff_b'))) == known

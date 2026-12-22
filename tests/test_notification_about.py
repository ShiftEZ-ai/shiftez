"""GET /api/notifications `about`: who, what and when a request or absence notice is about, read from the record itself
under the reader's own visibility, so the Inbox can say it and offer the next step."""
import pytest

from apps.api.db import transaction
from apps.api import models as m
from tests.outbox_support import process_one_after_undo


def deliver(h):
    """Every notice now due, past the few seconds a save's own notice waits for its Undo."""
    while process_one_after_undo(h.app.state.engine):
        pass


def notes(h, role, kind):
    return [n for n in h.get(role, '/api/notifications')['notifications'] if n['kind'] == kind]


def leave(h, person=0):
    return h.command('coordinator', 'request.create', {
        'person_id': h.seed['people'][person], 'start': '2026-10-05T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00',
        'private_reason': 'Synthetic private reason', 'kind': 'leave'})['record']


def test_a_request_notice_says_who_what_and_when_and_where_it_stands_now(h):
    request = leave(h)
    deliver(h)
    note, = notes(h, 'approver', 'request')
    with transaction(h.app.state.engine) as db:
        name = db.get(m.Person, h.seed['people'][0]).display_name
    about = note['about']
    assert (about['person_id'], about['person_name'], about['source'], about['kind']) == (h.seed['people'][0], name, 'request', 'leave')
    assert (about['start'][:10], about['stage'], about['asked']) == (request['start'][:10], 'waiting', True)
    assert 'Synthetic private reason' not in str(note)
    # Decided since: the same notice now says so, so nobody opens it to find it done.
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Cover arranged'}, request['id'], request['revision'])
    deliver(h)
    asked = next(n for n in notes(h, 'approver', 'request') if n['id'] == note['id'])
    assert asked['about']['stage'] == 'approved' and asked['about']['asked'] is True
    # Its requester's own decision notice is not one that asks for anything.
    own = [n for n in notes(h, 'staff', 'request') if not n['about']['asked']]
    assert own and all(n['about']['person_id'] == h.seed['people'][0] and n['about']['stage'] == 'approved' for n in own)


def test_a_reader_who_can_no_longer_open_the_record_keeps_only_the_stored_words(h):
    leave(h)
    deliver(h)
    note, = notes(h, 'approver', 'request')
    with transaction(h.app.state.engine, write=True) as db:
        # The same stored notice held by a colleague who may not read this person's requests.
        source = db.get(m.Notification, note['id'])
        db.add(m.Notification(outbox_id=source.outbox_id, identity_id=h.seed['identities']['auditor'], title=source.title, message=source.message))
    for held in notes(h, 'auditor', 'request'):
        assert held['about'] is None and held['title']


@pytest.mark.parametrize('role,seen', [('coordinator', True), ('approver', True), ('auditor', False)])
def test_an_absence_notice_names_the_person_only_to_those_who_see_the_leave_list(h, role, seen):
    saved = h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][1], 'kind': 'recorded_leave', 'leave_type': 'Annual leave', 'start': '2026-10-05T00:00:00+02:00',
        'end': '2026-10-07T00:00:00+02:00', 'private_reason': 'Synthetic private reason'})
    deliver(h)
    with transaction(h.app.state.engine, write=True) as db:
        event = db.query(m.Outbox).filter_by(kind='availability').one()
        if not db.query(m.Notification).filter_by(outbox_id=event.id, identity_id=h.seed['identities'][role]).count():
            db.add(m.Notification(outbox_id=event.id, identity_id=h.seed['identities'][role], title='Absence recorded', message='Fictional'))
    note, = notes(h, role, 'availability')
    assert saved and 'Synthetic private reason' not in str(note)
    if seen:
        assert (note['about']['person_id'], note['about']['source'], note['about']['stage'], note['about']['asked']) == (
            h.seed['people'][1], 'availability', 'recorded', False)
    else:
        assert note['about'] is None

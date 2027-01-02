"""Approval follows the staged change across review candidates. Publication records every duty."""
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from .governance_support import identity, route
from .test_be16_published import send
from .test_home_pending_absences import attention, withdraw
from .test_published_changes import change, issued


def test_resending_approved_changes_only_notifies_for_new_absences(h):
    w = h.shift(h.workspace())['workspace']
    w = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    pub = h.publish(w)['publication_id']
    first, second = h.get('coordinator', '/api/publications/' + pub)['snapshot']['shifts']

    def approve(result):
        sent = send(h, pub, result)['workspace']
        return h.lifecycle(sent, 'approve', 'approver')['workspace']

    def notices():
        with transaction(h.app.state.engine) as db:
            return sorted([span['start'][:10] for span in row.payload['spans']]
                          for row in db.scalars(select(m.Outbox).where(m.Outbox.kind == 'absence_approved')))

    original = approve(change(h, pub, first, absence_reason='sick'))
    assert notices() == [['2026-10-04']]
    assert approve(withdraw(h, pub))['id'] != original['id']
    assert notices() == [['2026-10-04']]
    withdraw(h, pub)
    approved = approve(change(h, pub, second, absence_reason='leave'))
    assert notices() == [['2026-10-04'], ['2026-10-05']]
    h.lifecycle(approved, 'publish')
    with transaction(h.app.state.engine) as db:
        recorded, = db.scalars(select(m.Outbox).where(m.Outbox.kind == 'availability'))
        assert len(recorded.payload['spans']) == 2


def test_each_review_step_keeps_its_notice_and_only_its_reviewer_sees_the_day(h):
    pub, shifts = issued(h)
    identity(h, 'programme', ['programme_lead'])
    route(h, [{'key': 'programme', 'label': 'Programme review', 'role': 'programme_lead'},
              {'key': 'clinical', 'label': 'Clinical review', 'role': 'approver'}])
    sent = send(h, pub, change(h, pub, shifts[0], absence_reason='sick'))['workspace']
    assert not attention(h, 'approver')
    first, = attention(h, 'programme')
    assert first['absence_days'] == ['2026-10-04']
    next_step = h.lifecycle(sent, 'approve', 'programme')['workspace']
    assert not attention(h, 'programme')
    second, = attention(h, 'approver')
    assert second['absence_days'] == first['absence_days']
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.Outbox.id).where(m.Outbox.kind == 'absence_approved'))
    h.lifecycle(next_step, 'approve', 'approver')
    with transaction(h.app.state.engine) as db:
        notices = list(db.scalars(select(m.Outbox).where(m.Outbox.event_key.startswith(f"review:{sent['id']}:"))))
        assert sorted(n.payload['step_key'] for n in notices) == ['clinical', 'programme']
        approved, = db.scalars(select(m.Outbox).where(m.Outbox.kind == 'absence_approved'))
        assert approved.payload['person_id'] == h.seed['people'][0]

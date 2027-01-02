"""Push and generic email read the Inbox audience without rebinding it as a list."""
from collections import namedtuple
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.dialects.postgresql import psycopg

from apps.api import auth, models as m
from apps.api.services import pwa
from apps.worker import email_delivery


@pytest.mark.unit
@pytest.mark.parametrize('queue,size', [(pwa.queue_for_event, 65_533), (email_delivery.queue_notifications, 65_534)])
def test_recipient_read_binds_do_not_grow_with_inbox(queue, size):
    """Compile the real reads with expanding parameters rendered, without creating 65k delivery rows."""
    parent = m.Outbox(id='parent', department_id='dept', kind='request', created_at=datetime(2026, 1, 1, tzinfo=UTC),
                      payload={'delivery_at_enqueue': {'push': True, 'smtp': True}})
    department = m.Department(organisation_id='org', email_settings={
        'smtp_enabled': True, 'smtp_host': 'smtp.example.org', 'sender_address': 'sender@example.org'})
    policy = m.NotificationPolicyVersion(revision=1, definition={
        'push_enabled': True, 'event_defaults': {'request': {'email': 'on'}}})
    Note = namedtuple('Note', 'id identity_id')
    dialect = psycopg.dialect()

    def reads(count):
        identities = [SimpleNamespace(id=str(i), person_id=None, disabled=i != 0) for i in range(count)]
        db = Mock(info={})
        db.get.side_effect = lambda model, key: department if model is m.Department else m.Organisation(timezone='UTC')
        db.scalar.side_effect = [policy, m.PwaSystemVersion(definition={'enabled': True})]
        db.scalars.return_value = []
        if queue is pwa.queue_for_event:
            db.execute.side_effect = [
                Mock(all=lambda: [Note('n' + row.id, row.id) for row in identities]),
                Mock(all=lambda: identities), Mock(all=lambda: [('sub', '0')]), Mock(all=list), Mock(all=list),
            ]
        else:
            db.execute.return_value = [(Note('n' + row.id, row.id), row, None, None) for row in identities]
        assert queue(db, parent) == 1
        compiled = [args[0].compile(dialect=dialect, compile_kwargs={'render_postcompile': True})
                    for method, args, _ in db.method_calls if method in ('execute', 'scalar', 'scalars')]
        scoped = [query for query in compiled if 'IN (SELECT notifications.identity_id' in str(query)]
        return [len(query.params) for query in compiled], db.get.call_count, scoped

    tiny, gets, scoped = reads(1)
    large, large_gets, _ = reads(size)
    assert max(large) <= 65_535, (tiny, large)
    assert large == tiny and large_gets == gets
    assert len(scoped) == (4 if queue is pwa.queue_for_event else 2)
    assert all(parent.id in query.params.values() for query in scoped)


def test_roles_of_accepts_generators_and_selects_with_the_same_dated_grants():
    day = datetime(2026, 1, 1, tzinfo=UTC).date()
    db = Mock()
    db.scalars.return_value = [
        m.RoleBinding(identity_id='a', department_id='dept', role='admin', starts_on=day),
        m.RoleBinding(identity_id='a', department_id='dept', role='auditor', starts_on=day, revoked=True),
        m.RoleBinding(identity_id='b', department_id='dept', role='staff', starts_on=day + timedelta(days=1)),
        m.RoleBinding(identity_id='b', department_id='dept', role='admin', starts_on=day - timedelta(days=1), ends_on=day),
        m.RoleBinding(identity_id='b', department_id='other', role='admin', starts_on=day),
    ]
    assert auth.roles_of(db, 'dept', iter(()), day=day) == {}
    db.scalars.assert_not_called()
    for ids in (iter(('a', 'b')), pwa.notification_identity_ids('parent')):
        roles = auth.roles_of(db, 'dept', ids, day=day)
        assert set(roles) == {'a'}
        assert 'coordinator' in roles['a'] and 'auditor' not in roles['a']

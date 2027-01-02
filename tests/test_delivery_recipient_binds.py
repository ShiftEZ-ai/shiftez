"""Exercise the actual fan-out statements without needing a PostgreSQL server."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, event as sql_event, select
from sqlalchemy.dialects.postgresql import psycopg
from sqlalchemy.orm import Session

from apps.api import models as m
from apps.api.services import announcements, audiences, event_delivery, pwa
from apps.worker import email_delivery

DAY = date(2026, 10, 3)
START = datetime(2026, 10, 3, 9, tzinfo=UTC)


def postgres_session():
    db = Mock(spec=Session)
    db.bind = db.get_bind.return_value
    db.bind.dialect = psycopg.dialect()
    db.bind.get_execution_options.return_value = {}
    db.execute.return_value = SimpleNamespace(rowcount=0)
    db.scalars.return_value = []
    return db


def envelope(kind):
    key = 'event_id' if kind == 'event' else 'content_id'
    return m.Outbox(id='send', department_id='dept', kind=kind, event_key='send',
                    payload={key: 'source', 'revision': 1})


def notice():
    return m.DepartmentContent(id='source', department_id='dept', name='Briefing', kind='announcement',
                               starts_on=DAY, active=True, audience={'everyone': True}, sent_outbox_id='send')


def delivery_statements(kind, ids):
    db = postgres_session()
    if kind == 'preferences':
        pwa.preference_rows(db, 'dept', ids)
        return [db.scalars.call_args.args[0]]
    if kind == 'announcement':
        announcements._deliver(db, notice(), envelope(kind), ids)
    else:
        db.info = {
            'event_recipient_facts': {'dept': (None, None, {'organisation': {'timezone': 'UTC'}})},
            'event_recipient_contexts': {('dept', DAY): ({}, [SimpleNamespace(id=i) for i in ids],
                                                        {None: {'date': DAY}}, {})},
        }
        db.get.side_effect = [m.Event(id='source', department_id='dept', revision=1)]
        db.scalars.side_effect = [[m.EventOccurrence(id='slot', department_id='dept', start=START, data={})], []]
        event_delivery.deliver(db, envelope(kind))
    return [call.args[0] for call in db.execute.call_args_list]


def parameters(statement):
    # Include expanding IN lists, counting repeated named parameters (e.g. both CASEs) just once.
    return statement.compile(dialect=psycopg.dialect(), compile_kwargs={'render_postcompile': True}).params


@pytest.mark.parametrize(('kind', 'size'), [('event', 32_763), ('announcement', 65_528), ('preferences', 65_534)])
def test_first_overflow_keeps_all_recipients_in_bounded_statements(kind, size):
    ids = {str(i) for i in range(size)}
    statements = delivery_statements(kind, ids)
    bound = [parameters(statement) for statement in statements]
    assert max(map(len, bound)) <= 65_535
    arrays = [v for params in bound for v in params.values() if isinstance(v, list) and v]
    # Current and pending are independent, even when they happen to contain the same people.
    assert len(arrays) == (4 if kind == 'event' else 1)
    assert all(set(values) == ids for values in arrays)


@pytest.mark.parametrize('kind', ['event', 'announcement', 'preferences'])
def test_small_recipient_lists_still_use_inline_parameters(kind):
    ids = {'one', 'two'}
    bound = [parameters(statement) for statement in delivery_statements(kind, ids)]
    assert any(ids <= {v for v in params.values() if isinstance(v, str)} for params in bound)
    assert not any(v for params in bound for v in params.values() if isinstance(v, list))


def test_preference_rows_keeps_the_parent_inbox_select_in_sql():
    db = postgres_session()
    ids = select(m.Notification.identity_id).where(m.Notification.outbox_id == 'parent')
    pwa.preference_rows(db, 'dept', ids)
    db.scalars.assert_called_once()
    query = db.scalars.call_args.args[0].compile(dialect=psycopg.dialect())
    assert 'IN (SELECT notifications.identity_id' in str(query)
    assert sorted(query.params.values()) == ['dept', 'dept', 'parent']


@pytest.mark.parametrize('size', [0, 2, 65_534])
def test_preference_rows_accepts_one_shot_iterators(size):
    db = postgres_session()
    ids = [str(i) for i in range(size)]
    pwa.preference_rows(db, 'dept', iter(ids))
    bound = parameters(db.scalars.call_args.args[0])
    assert len(bound) <= 65_535
    values = [v for v in bound.values() if v != 'dept']
    if size == 65_534:
        [values] = values
    assert set(values) == set(ids)


def test_person_lookups_keep_role_and_profile_sets_separate():
    db = postgres_session()
    db.info = {}
    db.get.return_value = m.Organisation(timezone='UTC', week_start=0)
    people = {f'p{i}' for i in range(32_768)}
    identities = {f'i{i}' for i in range(32_768)}
    audiences.profile_context(db, 'dept', 'org', people)
    queries = [parameters(call.args[0]) for call in db.scalars.call_args_list]
    assert all(len(params) <= 2 for params in queries)
    assert [set(v) for params in queries for v in params.values() if isinstance(v, list)] == [people] * 5
    db.scalars.return_value = [SimpleNamespace(identity_id=i) for i in identities]
    db.execute.return_value = []
    audiences.person_role_context(db, 'dept', people)
    filters = parameters(db.execute.call_args.args[0])
    assert {frozenset(v) for v in filters.values()} == {frozenset(identities), frozenset(people)}


@pytest.fixture
def inbox():
    engine = create_engine('sqlite://')
    tables = (m.Organisation, m.Department, m.Identity, m.RoleBinding, m.Event, m.EventOccurrence,
              m.AnnouncementReceipt, m.Outbox, m.Notification, m.DepartmentContent, m.EmailDelivery,
              m.NotificationPreferenceVersion, m.NotificationPolicyVersion, m.PwaSystemVersion, m.Account,
              m.Person, m.Tag, m.TagMember)
    m.Base.metadata.create_all(engine, tables=[model.__table__ for model in tables])
    with Session(engine) as db:
        db.add_all([m.Organisation(id='org', name='Demo', timezone='UTC'),
                    m.Department(id='dept', name='Demo', organisation_id='org'),
                    m.Organisation(id='outside', name='Outside', timezone='UTC'),
                    m.Department(id='other', name='Other', organisation_id='outside')])
        for iid in ['current', 'former', 'disabled', 'elsewhere']:
            db.add(m.Identity(id=iid, issuer='test', subject=iid, display_name=iid, disabled=iid == 'disabled'))
            db.add(m.RoleBinding(identity_id=iid, department_id='other' if iid == 'elsewhere' else 'dept',
                                 starts_on=DAY, role='staff'))
        db.flush()
        yield db
    engine.dispose()


@pytest.mark.parametrize('padding', [0, 65_536])
def test_reminder_and_latest_preferences_keep_exact_scope(inbox, padding):
    db, row, event = inbox, notice(), envelope('announcement')
    ids = ['current', 'current', 'former', 'disabled', 'elsewhere', *map(str, range(padding))]
    db.add_all([row, event])
    for dept, revision, choice in [('dept', 1, 'on'), ('dept', 2, 'off'), ('other', 3, 'on')]:
        db.add(m.NotificationPreferenceVersion(department_id=dept, identity_id='current', revision=revision,
               actor_id='current', reason='test', definition={'event_overrides': {'announcement': {'email': choice}}}))
    assert pwa.preference_rows(db, 'dept', []) == {}
    prefs = pwa.preference_rows(db, 'dept', ids)
    assert set(prefs) == {'current'}
    assert prefs['current'].definition['event_overrides']['announcement']['email'] == 'off'
    assert announcements.sync_receipts(db, row, DAY, identity_ids=[]) == (set(), 0)
    assert announcements.sync_receipts(db, row, DAY, identity_ids=ids) == ({'current', 'former'}, 2)
    receipts = {r.identity_id: r for r in db.scalars(select(m.AnnouncementReceipt))}
    assert set(receipts) == {'current', 'former'}
    receipts['former'].read_at = m.now()
    assert announcements.queue_reminder(db, row, day=DAY, targets=ids) == 1
    event.payload = {**event.payload, 'reminder': True}
    assert announcements._deliver(db, row, event, ids) == 1
    assert announcements._deliver(db, row, event, ids) == 0
    db.expire_all()
    assert list(db.scalars(select(m.Notification.identity_id))) == ['current']
    assert receipts['current'].delivered_at and receipts['former'].delivered_at is None


def add_members(db, size, role):
    for i in range(size):
        db.add(m.Identity(id=str(i), issuer='test', subject=str(i), display_name='Extra'))
        db.add(m.RoleBinding(identity_id=str(i), department_id='dept', starts_on=DAY, role=role))


@pytest.mark.parametrize('extra', [0, 24])
def test_cancelled_event_redacts_former_recipient_and_replays_once(inbox, extra):
    db, event = inbox, envelope('event')
    start = START
    end = start + timedelta(hours=1)
    db.add(m.Event(id='source', department_id='dept', event_type_id='type', heading='Private', start=start, end=end))
    db.add(m.EventOccurrence(id='slot', department_id='dept', event_id='source', cancelled=True,
                             original_start=start, start=start, end=end,
                             data={'audience': {'roles': ['coordinator']}, 'heading': 'Private', 'description': 'Details'}))
    db.add(m.AnnouncementReceipt(event_occurrence_id='slot', identity_id='former', read_at=start))
    db.add(m.AnnouncementReceipt(event_occurrence_id='slot', identity_id='disabled'))
    db.add(event)
    db.add(m.RoleBinding(identity_id='current', department_id='dept', starts_on=DAY, role='coordinator'))
    add_members(db, extra, 'coordinator')
    assert [occurrence.id for occurrence in event_delivery.deliver(db, event)] == ['slot']
    assert len(list(db.scalars(select(m.Notification)))) == 2 + extra
    assert [occurrence.id for occurrence in event_delivery.deliver(db, event)] == ['slot']
    assert len(list(db.scalars(select(m.Notification)))) == 2 + extra
    assert {n.identity_id: (n.title, n.message) for n in db.scalars(select(m.Notification))} == {
        **{i: ('Cancelled: Private', 'Details') for i in ['current', *map(str, range(extra))]},
        'former': ('Cancelled: Event', 'An event previously shared with you has been cancelled.')}
    receipts = {r.identity_id: r for r in db.scalars(select(m.AnnouncementReceipt))}
    assert {i for i, r in receipts.items() if r.delivered_at} == {'current', 'former', *map(str, range(extra))}
    assert receipts['former'].read_at and receipts['former'].revision == 2


def test_email_contacts_keep_opt_out_distinct_from_eligibility(inbox):
    db, row, event = inbox, notice(), envelope('announcement')
    db.get(m.Department, 'dept').email_settings = {
        'smtp_enabled': True, 'smtp_host': 'relay.example.org', 'sender_address': 'sender@example.org'}
    row.also_email = True
    db.add_all([row, event])
    db.add(m.NotificationPreferenceVersion(department_id='dept', identity_id='current',
           actor_id='current', reason='test', definition={'event_overrides': {'announcement': {'email': 'off'}}}))
    add_members(db, 24, 'staff')
    db.flush()
    contacts = []

    @sql_event.listens_for(db.connection(), 'before_cursor_execute')
    def capture(_conn, _cursor, sql, params, _context, _many):
        if 'JOIN accounts' in sql:
            contacts.append(params)

    assert email_delivery.queue(db, event) == 25
    assert len(contacts) == 2 and all(len(params) <= 3 for params in contacts)
    assert email_delivery.queue(db, event) == 0
    expected = {'former', *map(str, range(24))}
    assert set(db.scalars(select(m.EmailDelivery.identity_id))) == expected
    assert set(db.scalars(select(m.AnnouncementReceipt.identity_id))) == expected

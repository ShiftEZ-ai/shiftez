"""Announcement and event email fan-out, through the worker's per-parent savepoint."""
from dataclasses import replace
from datetime import date, timedelta

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.worker import email_delivery
from .test_email_delivery import configuration


def _audience(db, h, kind):
    department = h.seed['department_id']
    foreign = m.uid()
    db.execute(insert(m.Organisation), [{'id': foreign, 'name': 'Other organisation'}])
    # Two chunks each of account holders and additional people. One sign-in has a
    # department role here but its linked work address belongs to the other org.
    people = [dict(id=m.uid(), organisation_id=foreign if i == 4 else h.seed['organisation_id'],
                   display_name=f'Person {i}', work_email=f'person-{i}@example.test') for i in range(105)]
    people[0]['work_email'] = 'invalid'
    people[1]['work_email'] = people[54]['work_email'] = ''
    identities = [dict(id=m.uid(), issuer='batch', subject=str(i), display_name=f'Identity {i}',
                       person_id=p['id'], disabled=i == 2) for i, p in enumerate(people[:54])]
    db.execute(insert(m.Person), people)
    db.execute(insert(m.Identity), identities)
    db.execute(insert(m.RoleBinding), [dict(identity_id=i['id'], department_id=department,
               role='staff', starts_on=date(2020, 1, 1)) for i in identities])
    db.add(m.Account(identity_id=identities[1]['id'], username='fallback', email='account@example.test'))
    db.add(m.NotificationPreferenceVersion(department_id=department, identity_id=identities[3]['id'],
        actor_id=identities[3]['id'], definition={'event_overrides': {kind: {'email': 'off'}}}, reason='Opt out'))
    expected = {}
    for i, person in enumerate(people):
        if i in (2, 3):
            continue
        identity_id = identities[i]['id'] if i < len(identities) else None
        address = {0: '', 1: 'account@example.test', 4: ''}.get(i, person['work_email'])
        expected[identity_id, None if i == 4 else person['id']] = address
    return {'person_ids': [p['id'] for p in people]}, expected


def _parent(db, h, kind, audience):
    department = h.seed['department_id']
    if kind == 'announcement':
        row = m.DepartmentContent(department_id=department, name='Notice', starts_on=date(2020, 1, 1),
                                  also_email=True, audience=audience)
        db.add(row)
        db.flush()
        payload = {'content_id': row.id}
        occurrences = {None: None}
    else:
        typ = m.EventType(department_id=department, name='Meeting', starts_on=date(2020, 1, 1))
        db.add(typ)
        db.flush()
        start = m.now()
        row = m.Event(department_id=department, event_type_id=typ.id, heading='Meeting',
                      start=start, end=start + timedelta(hours=1))
        db.add(row)
        db.flush()
        payload = {'event_id': row.id}
        occurrences = {}
        for week in range(3):
            when = start + timedelta(weeks=week)
            occurrence = m.EventOccurrence(id=m.uid(), department_id=department, event_id=row.id,
                original_start=when, start=when, end=when + timedelta(hours=1), revision=week + 1,
                data={'audience': audience, 'also_email': week != 1})
            db.add(occurrence)
            if week != 1:
                occurrences[occurrence.id] = occurrence.revision
    parent = m.Outbox(kind=kind, department_id=department, event_key=m.uid(), attempts=2,
        payload={**payload, 'revision': row.revision, 'actor_id': h.seed['identities']['coordinator']})
    db.add(parent)
    db.flush()
    return parent.id, occurrences


@pytest.mark.parametrize('kind', ['announcement', 'event'])
def test_queue_flushes_bounded_pairs_in_order_and_retries_atomically(h, kind, monkeypatch):
    configuration(h)
    engine = h.app.state.engine.execution_options(rota_write_settings=replace(h.settings, bulk_chunk_size=50))
    with transaction(engine, write=True) as db:
        audience, expected = _audience(db, h, kind)
        parent_id, occurrences = _parent(db, h, kind, audience)

    deliveries = select(m.EmailDelivery).where(m.EmailDelivery.source_outbox_id == parent_id)
    children = select(m.Outbox).where(m.Outbox.payload['source_outbox_id'].as_string() == parent_id)
    with transaction(engine, write=True) as db:
        bind_organisation(db, h.seed['organisation_id'])
        parent = db.get(m.Outbox, parent_id)
        batches = {m.Outbox: [], m.EmailDelivery: []}

        inject_fault = True

        @event.listens_for(db, 'before_flush')
        def observe(session, *_):
            for model, sizes in batches.items():
                pending = [r for r in session.new if isinstance(r, model)]
                if not pending:
                    continue
                sizes.append(len(pending))
                if inject_fault and model is m.EmailDelivery and len(sizes) == 2:
                    pending[-1].outbox_id = m.uid()  # Fail the FK after the first batch succeeded.

        with pytest.raises(IntegrityError), db.begin_nested():
            email_delivery.queue(db, parent)
        assert len(batches[m.EmailDelivery]) == 2
        inject_fault = False
        assert not db.scalar(children) and not db.scalar(deliveries)
        assert not db.scalar(select(m.AnnouncementReceipt).where(
            m.AnnouncementReceipt.identity_id.in_([i for i, _ in expected if i])))
        for sizes in batches.values():
            sizes.clear()
        # The contact query has no fixed sort. Compare with the order actually consumed.
        address = email_delivery.email_messages._address
        resolved = []

        def observe_address(identity, person, account):
            resolved.append((identity.id, person.id if person else None))
            return address(identity, person, account)

        monkeypatch.setattr(email_delivery.email_messages, '_address', observe_address)
        with db.begin_nested():
            assert email_delivery.queue(db, parent) == len(expected) * len(occurrences)
            assert not db.new
        assert parent.attempts == 2
        assert batches[m.Outbox] == batches[m.EmailDelivery] == [50, 2, 50, 1] * len(occurrences)

    with transaction(engine, write=True) as db:
        bind_organisation(db, h.seed['organisation_id'])
        assert email_delivery.queue(db, db.get(m.Outbox, parent_id)) == 0
        rows = list(db.scalars(deliveries.order_by(m.EmailDelivery.seq)))
        outbox = list(db.scalars(children.order_by(m.Outbox.seq)))
        assert [r.event_occurrence_id for r in rows] == [oid for oid in occurrences for _ in expected]
        assert [(r.identity_id, r.person_id) for r in rows] == resolved
        assert [r.outbox_id for r in rows] == [child.id for child in outbox]
        receipts = {r.id: r for r in db.scalars(select(m.AnnouncementReceipt).where(
            m.AnnouncementReceipt.id.in_([r.receipt_id for r in rows if r.receipt_id])))}
        for oid in occurrences:
            assert {(r.identity_id, r.person_id): r.address for r in rows if r.event_occurrence_id == oid} == expected
        for row, child in zip(rows, outbox, strict=True):
            assert row.department_id == child.department_id == h.seed['department_id']
            assert row.sender_mode == 'smtp' and row.sender_identity_id == h.seed['identities']['coordinator']
            assert child.attempts == 0 and child.kind == 'email'
            assert child.payload.get('occurrence_revision') == occurrences[row.event_occurrence_id]
            suffix = f"person:{row.person_id}:{row.event_occurrence_id or ''}"
            if row.identity_id:
                receipt = receipts[row.receipt_id]
                assert (receipt.identity_id, receipt.event_occurrence_id) == (row.identity_id, row.event_occurrence_id)
                suffix = receipt.id
            else:
                assert row.receipt_id is None
            assert child.event_key == f'email:{parent_id}:{suffix}'
            assert row.state == child.state == ('queued' if row.address else 'failed')
            assert row.error_code == child.last_error == (None if row.address else 'EMAIL_ADDRESS_MISSING')


@pytest.mark.parametrize('dialect,configured,limit', [('sqlite', 64, 64), ('sqlite', 800, 500), ('postgresql', 800, 800)])
def test_recipient_batches_consume_only_one_write_chunk_and_preserve_duplicates(dialect, configured, limit):
    from types import SimpleNamespace

    from apps.api.services.common import chunked_ids

    settings = SimpleNamespace(bulk_chunk_size=configured)
    bind = SimpleNamespace(dialect=SimpleNamespace(name=dialect),
                           get_execution_options=lambda: {'rota_write_settings': settings})
    db = SimpleNamespace(get_bind=lambda: bind)
    # Receipt and person keys decide eligibility in queue. Batching must not hash or deduplicate contacts.
    contacts = [SimpleNamespace(id=i) for i in range(limit)]
    contacts.insert(1, contacts[0])
    consumed = []

    def rows():
        for contact in contacts:
            consumed.append(contact)
            yield contact

    batches = email_delivery._recipient_batches(db, rows())
    assert list(next(batches)) == consumed == contacts[:limit]
    assert list(next(batches)) == contacts[limit:]
    assert next(batches, None) is None
    # Existing ID callers retain deduplication and can still request larger read chunks.
    ids = [row.id for row in contacts] + [limit]
    assert list(chunked_ids(ids, db=db)) == [list(range(limit)), [limit]]
    assert list(chunked_ids(ids, size=limit + 1, db=db)) == [list(range(limit + 1))]

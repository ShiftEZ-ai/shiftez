"""Durable poison-job controls stay tenant-scoped and payload-free."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.notification_audiences import TIMED_DUTY_UNCONFIRMED
from .governance_support import identity
from .test_pwa_push import ready  # noqa: F401

URL = '/api/operator/dead-letters'


def failed(db, department_id, kind='request', code='SYNTHETIC_SECRET'):
    row = m.Outbox(department_id=department_id, event_key=m.uid(), kind=kind, payload={'body': 'private content'},
                   state='failed', attempts=4, first_failed_at=m.now(), dead_lettered_at=m.now(),
                   last_error='synthetic@example.test', dead_letter_reason=code)
    db.add(row)
    db.flush()
    return row.id


@pytest.mark.parametrize('action', ['replay', 'discard'])
def test_operator_dead_letters_are_redacted_scoped_and_idempotent(h, action):
    with transaction(h.app.state.engine, write=True) as db:
        visible = failed(db, h.seed['department_id'])
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic department')
        db.add(other)
        db.flush()
        hidden = failed(db, other.id)
    client = h.client('operator')
    response = client.get(URL)
    assert [row['id'] for row in response.json()['outbox']] == [visible]
    assert response.json()['outbox'][0]['error_code'] == 'WORKER_FAILURE'
    path = f'{URL}/outbox/{visible}/{action}'
    assert h.client('coordinator').get(URL).status_code == 403
    assert h.client('coordinator').post(path + '?expected_revision=1').status_code == 403
    assert client.post(path.replace(visible, hidden) + '?expected_revision=1').status_code == 404
    assert client.post(path).status_code == 428
    assert client.post(path + '?expected_revision=2').status_code == 409
    result = client.post(path + '?expected_revision=1')
    assert result.status_code == 200 and result.json()['state'] == ('queued' if action == 'replay' else 'failed')
    assert client.post(path + '?expected_revision=1').status_code == 409
    assert client.get(URL).json()['outbox'] == []
    shown, = h.get('auditor', f'/api/audit?group=system&target_id={visible}')['events']
    assert shown['summary'] == action + 'ed a failed item'
    for marker in ('private content', 'SYNTHETIC_SECRET', '@example.test'):
        assert marker not in response.text + result.text + str(shown)
    with transaction(h.app.state.engine) as db:
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id.in_([visible, hidden])))
        assert event.id == shown['id'] and event.target_id == visible and event.action == 'dead_letter.' + action
        assert event.department_id == h.seed['department_id'] and event.actor_id == h.seed['identities']['operator']
        assert event.detail == {'kind': 'outbox', 'from_revision': 1} and event.reason == 'Operator ' + action
        assert event.correlation_id == result.headers['X-Correlation-ID']
        assert db.get(m.Outbox, hidden).revision == 1
        row = db.get(m.Outbox, visible)
        assert row.revision == 2 and row.attempts == (0 if action == 'replay' else 4)
        assert (row.dead_lettered_at is None) == (action == 'replay')


def test_only_one_operator_wins_and_a_new_failure_cannot_be_replayed_by_an_old_request(h):
    identity(h, 'second', ['operator'])
    clients = [h.client('operator'), h.client('second')]
    with transaction(h.app.state.engine, write=True) as db:
        item = failed(db, h.seed['department_id'])
    start = Barrier(2)

    def act(index):
        action = ('discard', 'replay')[index]
        start.wait()
        return clients[index].post(f'{URL}/outbox/{item}/{action}?expected_revision=1')

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(act, range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    with transaction(h.app.state.engine, write=True) as db:
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == item))
        row = db.get(m.Outbox, item)
        assert row.revision == 2
        if results[0].status_code == 200:
            assert event.action == 'dead_letter.discard' and row.dead_letter_reason == 'OPERATOR_DISCARDED'
            assert event.actor_id == h.seed['identities']['operator']
        else:
            assert event.action == 'dead_letter.replay' and row.state == 'queued'
            assert event.actor_id == h.seed['identities']['second']
            row.state, row.dead_lettered_at, row.revision = 'failed', m.now(), 3
    assert clients[0].post(f'{URL}/outbox/{item}/replay?expected_revision=1').status_code == 409


@pytest.mark.parametrize('legacy', [False, True])
def test_only_consumer_supported_test_pushes_can_retry(ready, legacy):  # noqa: F811
    from apps.worker.push_delivery import finish
    from .test_pwa_push import claims, subscribe
    h = ready
    item = h.command('staff', 'push.test', {'installation_id': subscribe(h)[0]['installation_id'],
                                           'reason': 'Synthetic test'})['outbox_id']
    claim, = claims(h)
    with transaction(h.app.state.engine, write=True) as db:
        assert finish(db, claim, 413, None, 1)
        row = db.get(m.Outbox, item)
        assert row.kind == 'push' and row.state == 'failed' and row.dead_lettered_at
        revision = row.revision
        if legacy:
            row.kind = 'push_test'
    if legacy:
        path = f'{URL}/outbox/{item}/replay?expected_revision={revision}'
        assert h.client('operator').post(path).status_code == 409
    h.command('operator', 'outbox.retry', {'reason': 'Retry test'}, item, revision, status=409 if legacy else 200)
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Outbox, item)
        actions = list(db.scalars(select(m.AuditEvent.action).where(m.AuditEvent.target_id == item)))
        if legacy:
            assert (row.state, row.revision, row.attempts, actions) == ('failed', revision, 1, [])
            assert row.dead_lettered_at and row.dead_letter_reason == 'PUSH_PROVIDER_413'
            return
        assert actions == ['outbox.retry'] and row.state == 'queued'
    retry, = claims(h)
    with transaction(h.app.state.engine, write=True) as db:
        assert finish(db, retry, 201, None, 1)
        row = db.get(m.Outbox, item)
        assert row.state == 'sent' and row.attempts == 2 and row.dead_lettered_at is None


@pytest.mark.parametrize('code,status', [(next(iter(TIMED_DUTY_UNCONFIRMED.values())), 409), ('GRAPH_THROTTLED', 429)])
def test_delivery_fences_and_discard_apply_to_both_retry_routes(h, code, status):
    with transaction(h.app.state.engine, write=True) as db:
        item = failed(db, h.seed['department_id'], 'email', code)
        db.get(m.Outbox, item).next_attempt_at = m.now() + timedelta(hours=1)
    path = f'{URL}/outbox/{item}/'
    client = h.client('operator')
    assert client.post(path + 'replay?expected_revision=1').status_code == status
    h.command('operator', 'outbox.retry', {'reason': 'Synthetic retry'}, item, 1, status=status)
    assert client.post(path + 'discard?expected_revision=1').status_code == 200
    reply = h.command('operator', 'outbox.retry', {'reason': 'Synthetic retry'}, item, 2, status=409)
    assert reply['error']['code'] == 'OUTBOX_STATE'
    with transaction(h.app.state.engine) as db:
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == item))
        assert event.action == 'dead_letter.discard' and event.actor_id == h.seed['identities']['operator']
        assert event.detail == {'kind': 'outbox', 'from_revision': 1} and event.correlation_id
    assert client.get(URL).json()['outbox'] == []


def test_validation_replay_requires_current_admission_and_preserves_failed_job(h):
    workspace = h.workspace()
    identity(h, 'planner', ['operator', 'coordinator'])
    with transaction(h.app.state.engine, write=True) as db:
        job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace['id'], kind='validation',
                    requested_by=h.seed['identities']['coordinator'], status='failed', attempts=2,
                    input_fingerprint='a' * 64, input_snapshot={'obsolete': True}, error_code='SYNTHETIC_SECRET',
                    first_failed_at=m.now(), dead_lettered_at=m.now(), terminal_failure_code='SYNTHETIC_SECRET')
        db.add(job)
        db.flush()
        old = job.id
    path = f'{URL}/job/{old}/replay?expected_revision=1'
    assert h.client('operator').post(path).status_code == 403
    client = h.client('planner')
    reply = client.post(path)
    assert reply.status_code == 200 and 'SYNTHETIC_SECRET' not in reply.text
    assert client.post(path).status_code == 409
    with transaction(h.app.state.engine) as db:
        previous = db.get(m.Job, old)
        assert previous.status == 'failed' and previous.attempts == 2 and previous.input_snapshot == {'obsolete': True}
        new = db.get(m.Job, reply.json()['replacement_id'])
        assert new.status == 'queued' and new.input_snapshot['validation_basis'] == 'current'
        assert new.requested_by == h.seed['identities']['planner'] and new.id != old
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id == old))
        assert event.action == 'dead_letter.replay' and event.actor_id == new.requested_by
        assert event.detail == {'kind': 'job', 'from_revision': 1, 'replacement_id': new.id}


@pytest.mark.parametrize('channel', ['email', 'push'])
def test_discard_preserves_history_and_only_clears_the_selected_failure(ready, channel):  # noqa: F811
    from .test_bulk_collection_permissions import bulk_ids
    from .test_pwa_push import event, subscribe

    h, dept = ready, ready.seed['department_id']
    client = h.client('operator')
    source = event(h, fan_out=False)
    if channel == 'push':
        subscription = subscribe(h)[0]['subscription_id']
    assert all(item['key'] != 'failed_notifications' for item in h.get('operator', '/api/home')['attention'])
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.Outbox(department_id=dept, event_key=m.uid(), kind=channel, state='retry', payload={}))
        discarded = failed(db, dept, channel)
        replay = failed(db, dept, channel)
        legacy = failed(db, dept, channel, None)
        db.get(m.Outbox, legacy).dead_lettered_at = None
        for item in (replay, legacy):
            fields = dict(department_id=dept, identity_id=h.seed['identities']['staff'],
                          outbox_id=item, source_outbox_id=source)
            if channel == 'email':
                db.add(m.EmailDelivery(**fields, sender_mode='smtp', state='failed'))
            else:
                db.add(m.PushDelivery(**fields, subscription_id=subscription, event_id='availability',
                                      detail_cap='generic', expires_at=m.now() + timedelta(hours=1)))

    def check(*expected):
        result = h.get('operator', '/api/operations?state=failed')
        assert result['metrics']['outbox_states']['failed'] == result['total'] == len(expected)
        assert result['metrics']['outbox_states']['retry'] == 1
        assert {row['id'] for row in result['outbox']} == set(expected)
        assert all('dead_letter_reason' not in row for row in result['outbox'])
        attention = h.get('operator', '/api/home')['attention']
        assert [row['count'] for row in attention if row['key'] == 'failed_notifications'] == (
            [len(expected)] if expected else [])

    check(discarded, replay, legacy)
    assert client.post(f'{URL}/outbox/{discarded}/discard?expected_revision=1').status_code == 200
    check(replay, legacy)
    assert {row['id'] for row in h.get('operator', URL)['outbox']} == {replay}
    assert bulk_ids(h, 'auditor', 'outbox', include=[discarded, replay, legacy]) == {replay, legacy}
    assert client.post(f'{URL}/outbox/{discarded}/replay?expected_revision=2').status_code == 409
    h.command('operator', 'outbox.retry', {'reason': 'Refuse discarded'}, discarded, 2, status=409)
    assert client.post(f'{URL}/outbox/{replay}/replay?expected_revision=1').status_code == 200
    check(legacy)
    h.command('operator', 'outbox.retry', {'reason': 'Retry legacy'}, legacy, 1)
    check()
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Outbox, discarded)
        assert (row.state, row.dead_letter_reason) == ('failed', 'OPERATOR_DISCARDED')
        assert row.dead_lettered_at is not None and row.attempts == 4
        assert db.scalar(select(m.AuditEvent.action).where(m.AuditEvent.target_id == discarded)) == 'dead_letter.discard'

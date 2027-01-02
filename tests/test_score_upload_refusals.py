"""Refusals at the multipart boundary must never store the submitted evidence."""
import asyncio
from contextlib import closing
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s
from .test_accounts import anonymous

START = '/api/score-imports'
ADD = START + '/00000000-0000-4000-8000-000000000001/sources'
FILE = ('private-name.csv', b'private-content', 'text/csv')


@pytest.mark.usefixtures('score_check_enabled')
@pytest.mark.parametrize(('path', 'parts', 'code', 'status'), [
    (START, {'profile_id': (None, 'private-field')}, 'EMPTY_IMPORT', 422),
    (ADD, {'private-field': FILE}, 'UPLOAD_FIELD', 422),
    (ADD, {'revision': (None, 'private-revision'), 'files': FILE}, 'UPLOAD_REVISION', 422),
    (START, {'revision': (None, '1'), 'files': FILE}, 'UPLOAD_REVISION', 422),
    (ADD, {'profile_id': (None, 'private-profile'), 'files': FILE}, 'UPLOAD_FIELD', 422),
    (START, {'files': ('private-empty.csv', b'')}, 'UPLOAD_LIMIT', 413),
    (ADD, {'privacy_acknowledged': (None, 'private-consent'), 'files': FILE}, 'UPLOAD_CONSENT', 422),
    (START + '/private-path/sources', {'files': FILE}, 'SCHEMA_INVALID', 422),
])
def test_upload_refusal_is_minimal_scoped_and_replay_safe(h, path, parts, code, status):
    client = h.client('coordinator')
    headers = {'idempotency-key': 'private-key-' + str(uuid4()), 'user-agent': 'private-agent',
               'x-trace-id': 'private-trace', 'x-impersonator-id': 'private-actor',
               'x-request-id': 'private-request', 'x-forwarded-for': 'private-peer'}
    first = client.post(path, files=parts, headers=headers)
    for response in (first, client.post(path, files=parts, headers=headers)):
        assert response.status_code == status and response.json()['error']['code'] == code
    with transaction(h.app.state.engine) as db:
        event, = db.scalars(select(m.AuditEvent).where(
            m.AuditEvent.action.in_(['command.refused', 'score_import.upload', 'score_import.add_files'])))
        assert event.action == 'command.refused' and event.outcome == 'denied'
        assert event.organisation_id == h.seed['organisation_id'] and event.department_id == h.seed['department_id']
        assert event.actor_id == h.seed['identities']['coordinator']
        assert event.impersonator_id is event.support_grant_id is event.target_id is None
        assert event.request_id == event.trace_id == event.correlation_id == first.json()['correlation_id']
        assert event.reason == 'Command refused' and event.target_type == 'command'
        kind = 'score_import.upload' if path == START else 'score_import.add_files'
        assert event.detail == {'command_kind': kind, 'error_code': code, 'status': status,
                                'target_kind': 'score_import', 'target_id': None, 'roles': []}
        assert 'private-' not in repr(vars(event))
        assert db.scalar(select(m.ScoreCheckImportBatch.id)) is None
        assert db.scalar(select(m.ImportSource.id)) is None
        assert db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.command_kind == kind)) is None
        event_id = event.id
    projected = h.get('auditor', f'/api/audit/{event_id}')
    assert projected['outcome'] == 'denied' and 'private-' not in repr(projected)
    assert h.client('staff').get(f'/api/audit/{event_id}').status_code == 403


@pytest.mark.usefixtures('score_check_enabled')
def test_upload_refusals_without_keys_remain_distinct_and_parser_errors_keep_their_reply(h):
    client = h.client('coordinator')
    replies = [client.post(START, json={}) for _ in range(2)]
    malformed = client.post(ADD, headers={'content-type': 'multipart/form-data'}, content=b'private-content')
    assert malformed.status_code == 400 and malformed.json() == {'detail': 'Missing boundary in multipart.'}
    assert all(r.status_code == 415 and r.json()['error']['code'] == 'UPLOAD_MULTIPART' for r in replies)
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'command.refused')))
        assert len(events) == 3
        assert {e.correlation_id for e in events} == {r.headers['x-correlation-id'] for r in [*replies, malformed]}
        assert sorted(e.detail['status'] for e in events) == [400, 415, 415]
        assert all(e.detail['error_code'] == 'UPLOAD_MULTIPART' and e.outcome == 'denied' for e in events)


def unread_body():
    pytest.fail('Read an upload before authorising it')
    yield b''


def test_disabled_uploads_keep_distinct_command_kinds_even_with_the_same_key(h):
    client = h.client('coordinator')
    headers = {'idempotency-key': str(uuid4())}
    for path in (START, ADD):
        reply = client.post(path, content=unread_body(), headers=headers)
        assert reply.status_code == 404 and reply.json()['error']['code'] == 'SCORE_CHECK_DISABLED'
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'command.refused')))
        assert sorted(e.detail['command_kind'] for e in events) == ['score_import.add_files', 'score_import.upload']
        assert all(e.detail['error_code'] == 'SCORE_CHECK_DISABLED' and e.outcome == 'denied' for e in events)


@pytest.mark.usefixtures('score_check_enabled')
@pytest.mark.parametrize('path', [START, ADD])
def test_no_upload_read_or_attribution_without_a_valid_write_session(h, path):
    client = h.client('coordinator')
    with closing(anonymous(h)) as guest:
        for sender, headers, status, code in [
            (guest, {}, 401, 'AUTH_REQUIRED'),
            (guest, {'cookie': 'rota_session=private-invalid'}, 401, 'SESSION_EXPIRED'),
            (client, {'x-csrf-token': 'private-invalid'}, 403, 'CSRF_FAILED'),
            (client, {'x-session-id': 'private-stale'}, 401, 'SESSION_EXPIRED'),
        ]:
            reply = sender.post(path, content=unread_body(), headers={'content-type': 'multipart/form-data', **headers})
            assert reply.status_code == status and reply.json()['error']['code'] == code
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.action == 'command.refused')) is None


@pytest.mark.usefixtures('score_check_enabled')
@pytest.mark.parametrize('role', ['staff', s.BILLING_ROLE])
def test_forbidden_upload_stops_before_the_body_and_keeps_the_authenticated_actor(h, role):
    reply = h.client(role).post(ADD, content=unread_body())
    assert reply.status_code == 403 and reply.json()['error']['code'] == 'FORBIDDEN'
    with transaction(h.app.state.engine) as db:
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'command.refused'))
        assert event.actor_id == h.seed['identities'][role] and event.outcome == 'denied'
        assert event.detail['error_code'] == 'FORBIDDEN' and event.target_id is None


@pytest.mark.usefixtures('score_check_enabled')
@pytest.mark.parametrize(('path', 'media'), [
    (START, 'multipart/form-data; boundary=example'),
    (START, 'application/json'),
    (ADD, 'multipart/form-data'),
])
def test_upload_body_limit_works_without_a_content_length(h, monkeypatch, path, media):
    monkeypatch.setitem(s.SCORE_CHECK_LIMITS, 'upload_body_bytes', 12)
    session = h.client('coordinator')

    async def chunks():
        yield b'--example\r\n'
        yield b'private'

    async def upload():
        # TestClient joins request iterators. Use ASGI directly to cross the cap in a later receive.
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url=h.settings.public_origin,
                                     headers=dict(session.headers), cookies=dict(session.cookies)) as client:
            return await client.post(path, headers={'content-type': media}, content=chunks())

    reply = asyncio.run(upload())
    assert reply.status_code == 413
    assert reply.json() == {'error': {'code': 'BODY_TOO_LARGE', 'message': 'Request body exceeds the supported size'}}
    with transaction(h.app.state.engine) as db:
        event, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == 'command.refused'))
        assert event.detail['error_code'] == 'BODY_TOO_LARGE' and event.outcome == 'denied'

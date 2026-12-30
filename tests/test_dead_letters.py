"""Durable poison-job controls stay tenant-scoped and payload-free."""
from datetime import timedelta

from apps.api import models as m
from apps.api.db import transaction


def test_readiness_reports_redacted_dependency_states(h):
    h.app.state.process_warmed = 'done'
    body = h.client('operator').get('/health/ready').json()
    assert {'database', 'migrations', 'worker', 'queue', 'mail', 'payment'} <= set(body['dependencies'])
    assert all('secret' not in str(value).lower() for value in body['dependencies'].values())


def test_operator_dead_letters_are_redacted_scoped_and_idempotent(h):
    with transaction(h.app.state.engine, write=True) as db:
        visible = m.Outbox(
            department_id=h.seed['department_id'], event_key=m.uid(), kind='email',
            payload={'secret': 'synthetic-secret', 'body': 'private content'}, state='failed', attempts=4,
            first_failed_at=m.now() - timedelta(minutes=2), dead_lettered_at=m.now(),
            dead_letter_reason='SMTP_TIMEOUT')
        db.add(visible)
        db.flush()
        visible_id, visible_revision = visible.id, visible.revision
        other = m.Department(organisation_id=h.seed['organisation_id'], name='Other synthetic department')
        db.add(other)
        db.flush()
        db.add(m.Outbox(department_id=other.id, event_key=m.uid(), kind='email', payload={'secret': 'hidden'},
                        state='failed', attempts=4, first_failed_at=m.now(), dead_lettered_at=m.now(),
                        dead_letter_reason='SMTP_TIMEOUT'))

    response = h.client('operator').get('/api/operator/dead-letters')
    assert response.status_code == 200
    body = response.json()
    assert [row['id'] for row in body['outbox']] == [visible_id]
    assert 'secret' not in response.text and 'body' not in response.text

    replay = h.client('operator').post(
        f'/api/operator/dead-letters/outbox/{visible_id}/replay',
        params={'expected_revision': visible_revision})
    assert replay.status_code == 200
    assert replay.json()['state'] == 'queued'
    duplicate = h.client('operator').post(f'/api/operator/dead-letters/outbox/{visible_id}/replay')
    assert duplicate.status_code == 409


def test_dead_letter_controls_require_operator(h):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.Outbox(department_id=h.seed['department_id'], event_key=m.uid(), kind='email', payload={},
                       state='failed', dead_lettered_at=m.now(), dead_letter_reason='SMTP_TIMEOUT')
        db.add(row)
        db.flush()
        row_id = row.id
    response = h.client('coordinator').get('/api/operator/dead-letters')
    assert response.status_code == 403
    response = h.client('coordinator').post(f'/api/operator/dead-letters/outbox/{row_id}/replay')
    assert response.status_code == 403

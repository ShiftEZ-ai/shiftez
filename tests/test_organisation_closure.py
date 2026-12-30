"""Organisation closure export, cancellation, retention and purge invariants."""
from datetime import timedelta

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import organisation_closure
from apps.api.services.organisation_closure import PurgeIncomplete, purge_one

from .conftest import grant_branding_editor


def test_closure_requires_export_can_be_cancelled_and_purges_only_one_tenant(h):
    grant_branding_editor(h)
    client = h.client('admin')
    requested = client.post('/api/organisation/closure', json={
        'confirmation': True, 'reason': 'Synthetic organisation closure test'})
    assert requested.status_code == 200, requested.text
    status = requested.json()
    assert status['state'] == 'pending' and status['exported_at'] is None

    exported = client.post('/api/organisation/closure/export')
    assert exported.status_code == 200
    assert exported.headers['content-type'].startswith('application/json')
    assert exported.json()['organisation_id'] == h.seed['organisation_id']
    assert exported.json()['tables']

    cancelled = client.post('/api/organisation/closure/cancel')
    assert cancelled.status_code == 200 and cancelled.json()['state'] == 'cancelled'

    requested = client.post('/api/organisation/closure', json={
        'confirmation': True, 'reason': 'Synthetic organisation closure test'})
    assert requested.status_code == 200
    client.post('/api/organisation/closure/export').raise_for_status()
    with transaction(h.app.state.engine) as db:
        closure = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == h.seed['organisation_id']))
        closure.purge_at = m.now() - timedelta(seconds=1)
    # Immutable audit/history rows make this tenant ineligible for destructive completion. The worker must roll back
    # the partial delete and leave an explicit blocked state instead of claiming the purge succeeded.
    assert not purge_one(h.app.state.engine)
    assert not purge_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        closure = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == h.seed['organisation_id']))
        assert closure.state == 'blocked' and closure.purged_at is None
        assert db.scalar(select(m.OrganisationClosureEvent.id).where(
            m.OrganisationClosureEvent.organisation_id == h.seed['organisation_id'],
            m.OrganisationClosureEvent.action == 'blocked')) is not None
        assert db.scalar(select(m.Organisation.closed_at).where(
            m.Organisation.id == h.seed['organisation_id'])) is None
        assert db.scalar(select(m.Person.id).where(
            m.Person.organisation_id == h.seed['organisation_id'])) is not None


def test_closure_rolls_back_and_blocks_when_deletion_fails(h, monkeypatch):
    grant_branding_editor(h)
    client = h.client('admin')
    client.post('/api/organisation/closure', json={'confirmation': True, 'reason': 'Synthetic failure test'}).raise_for_status()
    client.post('/api/organisation/closure/export').raise_for_status()
    with transaction(h.app.state.engine) as db:
        closure = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == h.seed['organisation_id']))
        closure.purge_at = m.now() - timedelta(seconds=1)

    def fail(*_args, **_kwargs):
        raise PurgeIncomplete('synthetic_delete_failure')

    monkeypatch.setattr(organisation_closure, '_delete_owned_rows', fail)
    assert not purge_one(h.app.state.engine)
    with transaction(h.app.state.engine) as db:
        closure = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == h.seed['organisation_id']))
        assert closure.state == 'blocked' and closure.purged_at is None
        assert db.scalar(select(m.Person.id).where(
            m.Person.organisation_id == h.seed['organisation_id'])) is not None

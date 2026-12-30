"""Organisation closure export, cancellation, retention and purge invariants."""
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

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


def _composite_scope_rows(db, h):
    """Create one row for each composite closure key with its real tenant parents."""
    identity_id = h.seed['identities']['admin']
    workspace = m.Workspace(department_id=h.seed['department_id'], name='Synthetic closure workspace',
                            starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 5), created_by=identity_id,
                            last_edited_by=identity_id)
    db.add(workspace)
    db.flush()
    job = m.Job(department_id=h.seed['department_id'], workspace_id=workspace.id, requested_by=identity_id,
                kind='validation', input_fingerprint='synthetic-closure', input_snapshot={})
    db.add(job)
    start = datetime(2026, 10, 4, 8, tzinfo=UTC)
    shift = m.Shift(workspace_id=workspace.id, assignment_type_id=h.seed['type'], type_revision=1,
                    type_snapshot={}, location_id=h.seed['locations'][0], start=start,
                    end=start + timedelta(hours=1), attributes={})
    db.add_all([job, shift])
    db.flush()
    db.add_all([
        m.JobCandidateEvidence(job_id=job.id, ordinal=1, shift_id=shift.id, payload={'synthetic': 'candidate'}),
        m.JobFeasibilityResult(job_id=job.id, attempt=1, payload={'synthetic': 'feasible'}),
        m.ShiftService(shift_id=shift.id, service_id=h.seed['services'][0]),
        m.WorkspaceReadProjection(workspace_id=workspace.id, audience='closure-test', kind='snapshot',
                                  stamp='synthetic', value={'synthetic': True}),
        m.IntegrationCredential(department_id=h.seed['department_id'], kind='github_issues', repo='synthetic/repo',
                               token_ciphertext=b'synthetic-secret-ciphertext', token_hint='test',
                               connected_by=identity_id),
    ])
    contact_type = m.ContactType(department_id=h.seed['department_id'], name='Synthetic phone', kind='phone',
                                starts_on=date(2026, 1, 1), visibility={})
    db.add(contact_type)
    db.flush()
    person_contact = m.PersonContact(department_id=h.seed['department_id'], person_id=h.seed['people'][0],
                                     contact_type_id=contact_type.id, value='synthetic-contact')
    db.add(person_contact)
    db.flush()
    return workspace, job, shift, contact_type, person_contact


def test_closure_exports_deletes_and_detects_composite_key_rows(h, monkeypatch):
    """Composite-key children follow their tenant parent through all three closure phases.

    Including ``contact_types`` makes ``_owned_ids`` traverse its composite FK to
    ``person_contacts`` instead of relying on the child's direct department predicate.
    """
    organisation_id = h.seed['organisation_id']
    identity_id = h.seed['identities']['admin']
    with transaction(h.app.state.engine, write=True) as db:
        workspace, job, shift, contact_type, person_contact = _composite_scope_rows(db, h)
        db.add(m.OrganisationClosure(organisation_id=organisation_id, requested_by=identity_id,
                                     reason='Synthetic composite closure test', state='pending',
                                     purge_at=m.now(), retention_until=m.now() + timedelta(days=30)))
        db.flush()
        actor = SimpleNamespace(identity_id=identity_id, organisation_id=organisation_id)
        tables = dict(m.Base.metadata.tables)
        scoped_names = ('workspaces', 'jobs', 'shifts', 'job_candidate_evidence',
                        'job_feasibility_results', 'shift_services', 'workspace_read_projections',
                        'integration_credentials', 'contact_types', 'person_contacts')
        monkeypatch.setattr(m.Base.metadata, 'tables', {name: tables[name] for name in scoped_names})
        monkeypatch.setattr(organisation_closure, 'require_editor', lambda *_args: None)

        payload, _ = organisation_closure.export(db, actor)
        assert {name for name in ('job_candidate_evidence', 'job_feasibility_results', 'shift_services',
                                  'workspace_read_projections', 'contact_types', 'person_contacts') if name in payload['tables']} == {
                                      'job_candidate_evidence', 'job_feasibility_results', 'shift_services',
                                      'workspace_read_projections', 'contact_types', 'person_contacts'}
        assert 'token_ciphertext' not in payload['tables']['integration_credentials'][0]

        departments, people, identities, _shared, owned = organisation_closure._scope(db, organisation_id)
        assert (h.seed['department_id'], contact_type.id) in owned['contact_types']
        assert person_contact.id in owned['person_contacts']
        before = organisation_closure._remaining_rows(db, organisation_id, departments, people, identities, owned)
        assert before['contact_types'] == len(owned['contact_types'])
        assert all(before.get(name) == 1 for name in (
            'job_candidate_evidence', 'job_feasibility_results', 'shift_services', 'workspace_read_projections',
            'person_contacts'))

        organisation_closure._delete_owned_rows(db, organisation_id, departments, people, identities, owned)
        after = organisation_closure._remaining_rows(db, organisation_id, departments, people, identities, owned)
        assert not after


def test_closure_preserves_platform_rows_for_shared_identity(h, monkeypatch):
    """Tenant identity rows are removed while platform classifications and leases survive."""
    organisation_id = h.seed['organisation_id']
    identity_id = h.seed['identities']['admin']
    with transaction(h.app.state.engine, write=True) as db:
        other = m.Organisation(name='Synthetic second organisation')
        db.add(other)
        db.flush()
        other_department = m.Department(organisation_id=other.id, name='Synthetic second department')
        db.add(other_department)
        db.flush()
        db.add(m.RoleBinding(identity_id=identity_id, department_id=other_department.id, role='staff',
                             starts_on=date(2020, 1, 1)))
        lease = m.EventStreamLease(id='synthetic-shared-lease', identity_id=identity_id,
                                   expires_at=m.now() + timedelta(hours=1))
        db.add(lease)
        db.flush()
        classification_id = db.scalar(select(m.TestClassification.id).where(
            m.TestClassification.identity_id == identity_id))
        departments, people, identities, shared, owned = organisation_closure._scope(db, organisation_id)
        assert identity_id in shared and identity_id not in identities

        tables = dict(m.Base.metadata.tables)
        scoped_names = ('role_bindings', 'event_stream_leases', 'test_classifications')
        monkeypatch.setattr(m.Base.metadata, 'tables', {name: tables[name] for name in scoped_names})
        organisation_closure._delete_owned_rows(db, organisation_id, departments, people, identities, owned)

        assert db.get(m.RoleBinding, next(iter(owned['role_bindings']))) is None
        assert db.get(m.Identity, identity_id) is not None
        assert db.get(m.EventStreamLease, lease.id) is not None
        assert db.get(m.TestClassification, classification_id) is not None

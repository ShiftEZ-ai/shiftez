"""Organisation closure export, cancellation, retention and purge invariants."""
import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from apps.api import auth, models as m
from apps.api.db import organisation_engine, transaction
from apps.api.errors import Problem
from apps.api.services import organisation_closure
from apps.api.services.organisation_closure import PurgeIncomplete, purge_one

from .clock_support import freeze_clock
from .conftest import grant_branding_editor
from .test_snapshot_input_stamp import other_organisation_and_department


def test_closed_admin_neither_pauses_sign_in_nor_allows_recovery(monkeypatch):
    now = freeze_clock(monkeypatch, datetime(2026, 10, 4, tzinfo=UTC))
    db, identity = Mock(), SimpleNamespace(id='shared', disabled=False)
    live = dict(starts_on=now.date(), ends_on=None, revoked=False, timezone='UTC')
    admin = SimpleNamespace(**live, department_id='first', role='admin', closed_at=now, paused_at=now)
    staff = SimpleNamespace(**live, department_id='open', role='staff', closed_at=None, paused_at=None)
    db.execute.return_value.all.return_value = [admin, staff]
    assert auth.active_department_roles(db, identity.id) == ({'open': {'staff'}}, False)
    db.execute.assert_called_once()
    assert db.execute.call_args.args[0].selected_columns.closed_at.shares_lineage(m.Organisation.closed_at)
    admin.paused_at = None
    assert auth.allowed_departments(db, identity) == ['open']
    assert auth.allowed_departments(db, identity, recovery=True) == []
    admin.closed_at, admin.paused_at = None, now
    assert auth.active_department_roles(db, identity.id) == ({'open': {'staff'}}, True)
    admin.paused_at = None
    assert auth.allowed_departments(db, identity, recovery=True) == ['first']
    admin.revoked = True
    assert auth.allowed_departments(db, identity, recovery=True) == []


@pytest.fixture
def writers_ready(monkeypatch):
    monkeypatch.setattr(organisation_closure, '_writers_ready', lambda: True)


@pytest.fixture
def cleared(monkeypatch, writers_ready):
    def guard(db, organisation_id):
        assert db.info['rota_organisation_id'] == organisation_id
        return True

    monkeypatch.setattr(organisation_closure, '_hold_guard', lambda: guard)


def test_snapshot_omits_oauth_flows_and_nested_secrets_without_changing_purge_scope():
    data = {'people': [{'id': 'synthetic', 'legalHoldReason': 'private', 'access_token': 'private',
                        'legal_hold': {'set_by': 'private'}, 'one_time_link': 'private', 'clientSecret': 'private'}]}
    original = json.dumps(data)
    rows = {'jobs': [{'input_snapshot': data}], 'audit_events': [{'detail': data}]}
    reads, db, org = [], Mock(), m.uid()

    def execute(query):
        name = query.get_final_froms()[0].name
        reads.append(name)
        records = [{'id': 'flow'}] if name == 'mailbox_oauth_flows' else rows.get(name, [])
        return SimpleNamespace(mappings=lambda: records,
                               all=lambda: [('flow',)] if name == 'mailbox_oauth_flows' else [])

    db.execute.side_effect = execute
    _, encoded = organisation_closure._snapshot(db, org, m.now())
    assert 'mailbox_oauth_flows' not in reads and b'mailbox_oauth_flows' not in encoded
    clean = {'people': [{'id': 'synthetic'}]}
    payload = json.loads(encoded)
    assert payload['tables'] == {'jobs': [{'input_snapshot': clean}], 'audit_events': [{'detail': clean}]}
    assert payload['inventory'] == [{'table': name, 'rows': 1} for name in sorted(rows)]
    assert json.dumps(data) == original
    assert organisation_closure._scope(db, org) == {'mailbox_oauth_flows': {('flow',)}}


def test_disabled_closure_does_no_io_even_from_direct_helpers():
    engine, now, org = object(), m.now(), m.uid()
    assert not organisation_closure.purge_due(engine)
    assert not organisation_closure.purge_due(engine, one=True)
    assert not purge_one(engine, organisation_id=org)
    assert not organisation_closure._expire_retained(engine, org, now=now)
    with pytest.raises(PurgeIncomplete):
        organisation_closure._delete_owned_rows(object(), org, {'people': {('synthetic',)}})


def test_person_clearance_alone_cannot_start_retained_expiry(cleared):
    assert not organisation_closure._expire_retained(object(), m.uid(), now=m.now())


def test_closure_authorises_before_status_or_rollout_lookup():
    actor = SimpleNamespace(agent_grant_id='synthetic')
    for action, args in ((organisation_closure.status, ()), (organisation_closure.request, (None, None)),
                         (organisation_closure.export, ()), (organisation_closure.cancel, ())):
        with pytest.raises(Problem) as denied:
            action(object(), actor, *args)
        assert (denied.value.status, denied.value.code) == (403, 'ORGANISATION_ADMIN_REQUIRED')


def test_disabled_writers_do_not_access_storage(monkeypatch):
    monkeypatch.setattr(organisation_closure, 'require_editor', lambda *_: None)
    for action, args in ((organisation_closure.request, (None, None)), (organisation_closure.export, ())):
        with pytest.raises(Problem) as disabled:
            action(object(), object(), *args)
        assert (disabled.value.status, disabled.value.code) == (409, 'CLOSURE_DISABLED')


@pytest.mark.parametrize('mixed_schema', [False, True])
def test_disabled_posts_preserve_export_and_allow_authorised_cancellation(h, branding_editor, monkeypatch, mixed_schema):
    admin, staff = h.client('admin'), h.client('staff')
    org = h.seed['organisation_id']
    bound = organisation_engine(h.app.state.engine, org)
    path = '/api/organisation/closure'
    body = {'confirmation': True, 'reason': 'Synthetic rollout test'}
    if mixed_schema:
        monkeypatch.setattr(organisation_closure, '_writers_ready', lambda: True)
        monkeypatch.setattr(organisation_closure, 'supported_revision', lambda: 'other_schema')

    def refused(response, status=409, code='CLOSURE_DISABLED'):
        assert response.status_code == status
        assert response.json()['error']['code'] == code

    refused(admin.post(path, json=body))
    artifact = b'synthetic retained bytes'
    digest = hashlib.sha256(artifact).hexdigest()
    query = select(m.OrganisationClosure).filter_by(organisation_id=org)
    events = select(m.OrganisationClosureEvent.action).filter_by(organisation_id=org)
    with transaction(bound, write=True) as db:
        assert db.scalar(query) is None and db.scalar(events) is None
        db.add(m.OrganisationClosure(organisation_id=org, requested_by=h.seed['identities']['admin'],
                                     reason=body['reason'], state='pending', purge_at=m.now() + timedelta(days=1),
                                     retention_until=m.now() + timedelta(days=2), exported_at=m.now(),
                                     export_sha256=digest, export_artifact=artifact))
    for response in (staff.get(path), staff.post(path, json=body), staff.post(path + '/export'),
                     staff.post(path + '/cancel')):
        refused(response, 403, 'ORGANISATION_ADMIN_REQUIRED')
        assert digest not in response.text
    assert admin.get(path).json()['export_sha256'] == digest
    refused(admin.post(path + '/export'))
    with transaction(bound) as db:
        assert db.scalar(query).revision == 1 and db.scalar(events) is None
    assert admin.post(path + '/cancel').json()['state'] == 'cancelled'
    refused(admin.post(path, json=body))
    with transaction(bound) as db:
        row = db.scalar(query)
        assert (row.state, row.revision, row.export_artifact, row.export_sha256) == ('cancelled', 2, artifact, digest)
        assert list(db.scalars(events)) == ['cancelled']


def _allow_retained(monkeypatch):
    def guard(db, tenant, closure_id, digest):
        assert db.info['rota_organisation_id'] == tenant
        assert closure_id and digest
        return True

    monkeypatch.setattr(organisation_closure, '_retained_guard', lambda: guard)


def test_closure_requires_export_can_be_cancelled_and_purges_only_one_tenant(h, cleared, monkeypatch):
    grant_branding_editor(h)
    client = h.client('admin')
    request = {'confirmation': True, 'reason': 'Synthetic organisation closure test'}
    requested = client.post('/api/organisation/closure', json=request)
    assert requested.status_code == 200, requested.text
    status = requested.json()
    assert status['state'] == 'pending' and status['exported_at'] is None

    exported = client.post('/api/organisation/closure/export')
    assert exported.status_code == 200
    assert 'no-store' in exported.headers['cache-control']
    assert exported.headers['content-type'].startswith('application/json')
    assert exported.json()['organisation_id'] == h.seed['organisation_id']
    assert exported.json()['tables']

    cancelled = client.post('/api/organisation/closure/cancel')
    assert cancelled.status_code == 200 and cancelled.json()['state'] == 'cancelled'

    protected = client.post('/api/organisation/closure', json=request)
    assert protected.status_code == 409 and protected.json()['error']['code'] == 'CLOSURE_EXPORT_PROTECTED'
    _allow_retained(monkeypatch)
    _assert_blocked_purge(h, client, request)


@pytest.mark.parametrize('failure', [PurgeIncomplete('synthetic identity'), IntegrityError(
    'synthetic query', {'identity': 'private'}, ValueError('synthetic driver details'))])
def test_closure_rolls_back_and_blocks_when_deletion_fails(isolated_closure, monkeypatch, cleared, failure):
    # Use an eligible tenant so this reaches the DELETE path even with protected-row preflight.
    engine, actor = isolated_closure
    org = actor.organisation_id
    delete_rows = organisation_closure._delete_owned_rows
    attempts = []

    def fail(db, organisation_id, owned):
        attempts.append(delete_rows(db, organisation_id, owned))
        raise failure

    monkeypatch.setattr(organisation_closure, '_delete_owned_rows', fail)
    assert not purge_one(engine, organisation_id=org)
    assert not purge_one(engine, organisation_id=org)
    assert attempts == [{'organisation_settings': 1}]
    with transaction(organisation_engine(engine, org)) as db:
        closure = db.scalar(organisation_closure._closure(org))
        assert db.scalars(select(m.OrganisationClosureEvent.detail).where(
            m.OrganisationClosureEvent.organisation_id == org,
            m.OrganisationClosureEvent.action == 'blocked')).one() == {'reason': 'purge_rolled_back'}
        assert db.get(m.Organisation, org).closed_at is None
        assert closure.state == 'blocked' and closure.purged_at is None
        assert db.scalar(select(m.OrganisationSettings).filter_by(organisation_id=org)).values == {'example': 'initial'}


def _assert_blocked_purge(h, client, request):
    engine, org = h.app.state.engine, h.seed['organisation_id']
    assert client.post('/api/organisation/closure', json=request).status_code == 200
    client.post('/api/organisation/closure/export').raise_for_status()
    query = select(m.OrganisationClosure).filter_by(organisation_id=org)
    with transaction(engine) as db:
        db.scalar(query).purge_at = m.now() - timedelta(seconds=1)
    assert not purge_one(engine, organisation_id=org)
    assert not purge_one(engine, organisation_id=org)
    with transaction(engine) as db:
        closure = db.scalar(query)
        assert closure.state == 'blocked' and closure.purged_at is None
        assert db.get(m.Organisation, org).closed_at is None
        assert db.scalar(select(m.Person.id).filter_by(organisation_id=org)) is not None
        return db.scalars(select(m.OrganisationClosureEvent.detail).filter_by(organisation_id=org, action='blocked')).one()


def _composite_scope_rows(db, h):
    """Create one row for each composite closure key with its real tenant parents."""
    department, identity_id = h.seed['department_id'], h.seed['identities']['admin']
    workspace = m.Workspace(department_id=department, name='Synthetic closure workspace', created_by=identity_id,
                            last_edited_by=identity_id, starts_on=date(2026, 10, 4), ends_on=date(2026, 10, 5))
    contact_type = m.ContactType(department_id=department, name='Synthetic phone', kind='phone',
                                 starts_on=date(2026, 1, 1), visibility={})
    db.add_all([workspace, contact_type])
    db.flush()
    job = m.Job(department_id=department, workspace_id=workspace.id, requested_by=identity_id,
                kind='validation', input_fingerprint='synthetic-closure', input_snapshot={})
    start = datetime(2026, 10, 4, 8, tzinfo=UTC)
    shift = m.Shift(workspace_id=workspace.id, assignment_type_id=h.seed['type'], type_revision=1,
                    type_snapshot={}, location_id=h.seed['locations'][0], start=start,
                    end=start + timedelta(hours=1), attributes={})
    person_contact = m.PersonContact(department_id=department, person_id=h.seed['people'][0],
                                     contact_type_id=contact_type.id, value='synthetic-contact')
    db.add_all([job, shift])
    db.flush()
    db.add_all([
        person_contact,
        m.JobCandidateEvidence(job_id=job.id, ordinal=1, shift_id=shift.id, payload={'synthetic': 'candidate'}),
        m.JobFeasibilityResult(job_id=job.id, attempt=1, payload={'synthetic': 'feasible'}),
        m.ShiftService(shift_id=shift.id, service_id=h.seed['services'][0]),
        m.WorkspaceReadProjection(workspace_id=workspace.id, audience='closure-test', kind='snapshot',
                                  stamp='synthetic', value={'synthetic': True}),
        m.IntegrationCredential(department_id=department, kind='github_issues', connected_by=identity_id,
                                repo='synthetic/repo', token_ciphertext=b'synthetic-secret-ciphertext', token_hint='test'),
    ])
    db.flush()
    return workspace, job, shift, contact_type, person_contact


def test_closure_exports_deletes_and_detects_composite_key_rows(h, monkeypatch, cleared):
    """Composite-key children follow their tenant parent through all three closure phases."""
    organisation_id, identity_id = h.seed['organisation_id'], h.seed['identities']['admin']
    with transaction(h.app.state.engine, write=True) as db:
        _, _, _, contact_type, person_contact = _composite_scope_rows(db, h)
        db.add(m.OrganisationClosure(organisation_id=organisation_id, requested_by=identity_id,
                                     reason='Synthetic composite closure test', state='pending',
                                     purge_at=m.now(), retention_until=m.now() + timedelta(days=30)))
        db.flush()
        actor = SimpleNamespace(identity_id=identity_id, organisation_id=organisation_id)
        singletons = {'job_candidate_evidence', 'job_feasibility_results', 'shift_services',
                      'workspace_read_projections', 'person_contacts'}
        scoped_names = singletons | {'workspaces', 'jobs', 'shifts', 'integration_credentials', 'contact_types'}
        tables = [t for t in organisation_closure._tenant_tables(db) if t.name in scoped_names]
        monkeypatch.setattr(organisation_closure, '_tenant_tables', lambda db: tables)
        monkeypatch.setattr(organisation_closure, 'require_editor', lambda *_args: None)

        payload, _ = organisation_closure.export(db, actor)
        assert singletons | {'contact_types'} <= payload['tables'].keys()
        assert not {'token_ciphertext', 'token_hint'}.intersection(payload['tables']['integration_credentials'][0])

        owned = organisation_closure._scope(db, organisation_id)
        assert (h.seed['department_id'], contact_type.id) in owned['contact_types']
        assert (person_contact.id,) in owned['person_contacts']
        assert organisation_closure._scope(db, organisation_id) == owned
        assert all(len(owned[name]) == 1 for name in singletons)

        organisation_closure._delete_owned_rows(db, organisation_id, owned)
        assert not organisation_closure._scope(db, organisation_id)


def test_closure_preserves_platform_rows_for_shared_identity(h, monkeypatch, cleared):
    """Tenant identity rows are removed while platform classifications and leases survive."""
    organisation_id, identity_id = h.seed['organisation_id'], h.seed['identities']['admin']
    _, other_department = other_organisation_and_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(identity_id=identity_id, department_id=other_department, role='staff',
                             starts_on=date(2020, 1, 1)))
        lease = m.EventStreamLease(id='synthetic-shared-lease', identity_id=identity_id,
                                   expires_at=m.now() + timedelta(hours=1))
        db.add(lease)
        db.flush()
        classification_id = db.scalar(select(m.TestClassification.id).filter_by(identity_id=identity_id))
        owned = organisation_closure._scope(db, organisation_id)
        assert 'identities' not in owned
        other_binding = db.scalar(select(m.RoleBinding.id).where(m.RoleBinding.department_id == other_department))
        assert other_binding and (other_binding,) not in owned['role_bindings']

        scoped_names = ('role_bindings', 'event_stream_leases', 'test_classifications')
        tables = [t for t in organisation_closure._tenant_tables(db) if t.name in scoped_names]
        monkeypatch.setattr(organisation_closure, '_tenant_tables', lambda db: tables)
        organisation_closure._delete_owned_rows(db, organisation_id, owned)

        assert db.get(m.RoleBinding, next(iter(owned['role_bindings']))) is None
        assert db.get(m.RoleBinding, other_binding).identity_id == identity_id
        assert db.get(m.Identity, identity_id) is not None
        assert db.get(m.EventStreamLease, lease.id) is not None
        assert db.get(m.TestClassification, classification_id) is not None


@pytest.fixture
def isolated_closure(h, monkeypatch, writers_ready):
    """A tenant without immutable history, beside the migrated synthetic tenant."""
    engine, org = h.app.state.engine, m.uid()
    actor = SimpleNamespace(identity_id=m.uid(), organisation_id=org)
    monkeypatch.setattr(organisation_closure, 'require_editor', lambda *_args: None)
    with transaction(organisation_engine(engine, org), write=True) as db:
        db.add(m.Organisation(id=org, name='Synthetic empty organisation'))
        db.flush()
        db.add(m.OrganisationSettings(organisation_id=org, values={'example': 'initial'}))
        db.add(m.OrganisationClosure(organisation_id=org, requested_by=actor.identity_id, reason='Synthetic',
                                     state='pending', purge_at=m.now(), retention_until=m.now() + timedelta(days=30)))
        db.flush()
        payload, _ = organisation_closure.export(db, actor)
        assert set(payload['tables']) == {'organisation_settings'}
    return engine, actor


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_stale_export_refresh_then_purge_and_expiry(h, isolated_closure, cleared, monkeypatch):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    settings = select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == org)
    closure = select(m.OrganisationClosure).where(m.OrganisationClosure.organisation_id == org)
    with transaction(bound, write=True) as db:
        db.scalar(settings).values = {'example': 'changed'}
    with monkeypatch.context() as held:
        held.setattr(organisation_closure, '_hold_guard', lambda: lambda db, org: False)
        assert not purge_one(engine, organisation_id=org)
        with transaction(bound, write=True) as db, pytest.raises(PurgeIncomplete):
            organisation_closure._delete_owned_rows(db, org, organisation_closure._scope(db, org))
    with monkeypatch.context() as mixed:
        mixed.setattr(organisation_closure, 'supported_revision', lambda: 'earlier_release')
        assert not purge_one(engine, organisation_id=org)
        with transaction(bound) as db:
            assert db.scalar(closure).state == 'pending'
    assert not purge_one(engine, organisation_id=org)
    with transaction(bound, write=True) as db:
        assert db.scalar(closure).state == 'blocked'
        assert db.get(m.Organisation, org).closed_at is None
        assert db.scalar(settings).values == {'example': 'changed'}
        assert db.scalar(select(m.OrganisationClosureEvent.detail).where(
            m.OrganisationClosureEvent.organisation_id == org,
            m.OrganisationClosureEvent.action == 'blocked')) == {'reason': 'verified_export_stale'}
        with monkeypatch.context() as refresh:
            _allow_retained(refresh)
            _, refreshed = organisation_closure.export(db, actor)
        assert b'changed' in refreshed
    assert purge_one(engine, organisation_id=org)
    later = m.now() + timedelta(days=31)
    with transaction(bound) as db:
        assert db.scalar(select(m.Person.id).where(m.Person.organisation_id == org)) is None
        closure_id = db.scalar(closure).id
    assert not organisation_closure._expire_retained(engine, org, now=later)
    fenced, checked = [], []

    def retained(db, tenant, request_id, digest):
        assert db.info['rota_organisation_id'] == tenant == org
        assert request_id == closure_id and digest == hashlib.sha256(refreshed).hexdigest()
        checked.append(db)
        return False if db in fenced else verdict

    monkeypatch.setattr(organisation_closure, '_retained_guard', lambda: retained)
    for result in (None, False, 1):
        verdict = result
        assert not organisation_closure._expire_retained(engine, org, now=later)
    verdict = True
    with monkeypatch.context() as mixed:
        mixed.setattr(organisation_closure, 'supported_revision', lambda: 'earlier_release')
        assert not organisation_closure._expire_retained(engine, org, now=later)
    with monkeypatch.context() as race:
        fence = organisation_closure._fence

        def concurrent_hold(db):
            fence(db)
            fenced.append(db)

        race.setattr(organisation_closure, '_fence', concurrent_hold)
        assert not organisation_closure._expire_retained(engine, org, now=later)
        assert len(fenced) == 1 and checked[-2:] == [fenced[0], fenced[0]]
    if engine.dialect.name == 'postgresql':
        with transaction(bound, write=True, serialize=False) as writer:
            writer.connection().exec_driver_sql('LOCK TABLE organisation_settings IN ROW EXCLUSIVE MODE')
            assert not organisation_closure._expire_retained(engine, org, now=later)
    with transaction(bound) as db:
        row = db.scalar(closure)
        assert row.state == 'purged' and row.deleted_counts == {'organisation_settings': 1}
        assert row.export_artifact == refreshed and db.scalar(settings) is None
    checked.clear()
    assert organisation_closure._expire_retained(engine, org, now=later)
    assert len(checked) == 2 and checked[0] is checked[1]
    with transaction(bound) as db:
        assert db.scalar(closure).export_artifact is None
    with transaction(organisation_engine(engine, h.seed['organisation_id'])) as db:
        assert db.get(m.Person, h.seed['people'][0]) is not None


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
def test_unserialized_writer_refuses_purge(h, isolated_closure, cleared, caplog):
    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    with transaction(bound, write=True, serialize=False) as writer:
        settings = writer.scalar(select(m.OrganisationSettings).where(m.OrganisationSettings.organisation_id == org))
        settings.values = {'example': 'in flight'}
        writer.flush()
        assert not purge_one(engine, organisation_id=org)
    assert [(r.phase, r.reason) for r in caplog.records if r.name == organisation_closure.__name__] == [
        ('fence', 'lock_unavailable')]
    with transaction(bound) as db:
        assert db.get(m.OrganisationSettings, settings.id).values == {'example': 'in flight'}
        assert db.get(m.Organisation, org).closed_at is None
        assert db.scalar(select(m.OrganisationClosure.state).where(m.OrganisationClosure.organisation_id == org)) == 'blocked'
        assert db.scalars(select(m.OrganisationClosureEvent.detail).filter_by(
            organisation_id=org, action='blocked')).one() == {'reason': 'purge_lock_unavailable'}


@pytest.mark.postgres
@pytest.mark.parametrize('h', ['postgresql'], indirect=True)
@pytest.mark.parametrize('operation', ['purge', 'retention_expiry', 'replacement'])
def test_deferred_closure_failure_retains_original_rows_and_export(
        h, isolated_closure, cleared, monkeypatch, caplog, operation):
    from apps.api.logging_setup import JsonFormatter

    engine, actor = isolated_closure
    org = actor.organisation_id
    bound = organisation_engine(engine, org)
    _allow_retained(monkeypatch)
    with transaction(bound, write=True) as db:
        row = db.scalar(organisation_closure._closure(org))
        if operation == 'retention_expiry':
            row.state = 'cancelled'
        original = (row.exported_at, row.export_sha256, row.export_artifact, row.retention_until)
        state, revision = row.state, row.revision
    event = organisation_closure._event
    attempted = []
    sentinel = 'synthetic-deferred-key@example.invalid'

    def defer_failure(db, row, action, *args, **kwargs):
        event(db, row, action, *args, **kwargs)
        if action in ('purged', 'export_expired', 'exported'):
            db.flush()
            db.connection().exec_driver_sql(
                'CREATE TEMP TABLE synthetic_closure_reference (id TEXT PRIMARY KEY, '
                'parent TEXT REFERENCES synthetic_closure_reference(id) DEFERRABLE INITIALLY DEFERRED)')
            db.connection().exec_driver_sql(
                "INSERT INTO synthetic_closure_reference VALUES ('child', %s)", (sentinel,))
            attempted.append(action)

    monkeypatch.setattr(organisation_closure, '_event', defer_failure)
    caplog.clear()
    if operation == 'purge':
        assert not purge_one(engine, organisation_id=org)
    else:
        with pytest.raises(Problem) as refused:
            if operation == 'retention_expiry':
                organisation_closure._expire_retained(engine, org, now=original[3])
            else:
                with organisation_closure.write_transaction(bound) as db:
                    organisation_closure.export(db, actor)
        assert refused.value.code == 'CLOSURE_WRITE_FAILED' and sentinel not in str(refused.value)
    assert attempted == [{'purge': 'purged', 'retention_expiry': 'export_expired', 'replacement': 'exported'}[operation]]
    assert [(r.operation, r.phase, r.reason) for r in caplog.records if r.name == organisation_closure.__name__] == [
        (operation, 'flush_or_commit', 'rolled_back')]
    assert any(r.getMessage() == 'write_phase_failed' and r.phase == 'commit' for r in caplog.records)
    for record in caplog.records:
        rendered = JsonFormatter().format(record)
        assert sentinel not in rendered and 'synthetic_closure_reference' not in rendered
    with transaction(bound) as db:
        row = db.scalar(organisation_closure._closure(org))
        assert (row.exported_at, row.export_sha256, row.export_artifact, row.retention_until) == original
        assert (row.state, row.revision) == (('blocked', revision + 1) if operation == 'purge' else (state, revision))
        assert row.deleted_counts is row.purged_at is None
        owner = db.get(m.Organisation, org)
        assert owner.closed_at is owner.paused_at is owner.closed_reason is owner.paused_reason is None
        assert db.scalar(select(m.OrganisationSettings).filter_by(organisation_id=org)).values == {'example': 'initial'}
        events = list(db.scalars(select(m.OrganisationClosureEvent).filter_by(organisation_id=org)))
        assert sorted(e.action for e in events) == (['blocked', 'exported'] if operation == 'purge' else ['exported'])
        if operation == 'purge':
            assert next(e.detail for e in events if e.action == 'blocked') == {'reason': 'purge_rolled_back'}


def test_housekeeping_resumes_after_budget_and_cools_down(h, cleared, monkeypatch):
    engine, visited = h.app.state.engine, []
    with transaction(engine, write=True) as db:
        db.add_all(m.Organisation(name='Synthetic') for _ in range(3))
        db.flush()
        expected = list(db.scalars(select(m.Organisation.id).order_by(m.Organisation.id)))
    clock = [organisation_closure.time.monotonic()]
    monkeypatch.setattr(organisation_closure, 'time', SimpleNamespace(monotonic=lambda: clock[0]))

    def visit(_engine, *, organisation_id, now, deadline):
        assert deadline > clock[0]
        visited.append(organisation_id)
        clock[0] += 1
        return False

    monkeypatch.setattr(organisation_closure, 'purge_one', visit)
    monkeypatch.setattr(organisation_closure, '_expire_retained', lambda *a, **kw: False)
    organisation_closure.purge_due(engine, budget_seconds=1)
    assert visited == expected[:1]
    organisation_closure.purge_due(engine, limit=2, budget_seconds=10)
    assert visited == expected[:3]
    organisation_closure.purge_due(engine, budget_seconds=10)
    organisation_closure.purge_due(engine)
    assert visited == expected
    clock[0] += 600
    organisation_closure.purge_due(engine, limit=1)
    assert visited == expected + expected[:1]

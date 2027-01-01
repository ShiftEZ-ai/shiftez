"""Organisation copy-on-adopt policy blueprints: lifecycle, isolation, provenance, drift, resync & UI."""
from contextlib import closing
from datetime import date, datetime
import json

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.main import create_app
from apps.api.services.org_blueprints import content_hash
from apps.api.snapshots import domain_snapshot
from apps.api.workspace_baselines import latest
from packages.contracts import schemas as s
from .clock_support import freeze_clock
from .governance_support import identity, second_department
from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS
from .test_exports_inbox_notifications_sql_speed import capture_sql
from .test_organisation_isolation import create_sibling_department, second_organisation
from .test_postgres_roles import runtime  # noqa: F401 (the production-shaped role harness)


def _headers(h, client):
    return {'origin': h.settings.public_origin, 'x-csrf-token': client.cookies['rota_csrf']}


def _grant_org_admin(h, username, department_id=None):
    dept_id = department_id or h.seed['department_id']
    with transaction(h.app.state.engine, write=True) as db:
        db.add(m.RoleBinding(
            identity_id=h.seed['identities'][username],
            department_id=dept_id,
            role=s.INSTALLATION_ADMIN_ROLE,
            starts_on=date(2020, 1, 1),
        ))


def _blueprint_payload(name='Standard 11h rest', hours=11, description='Copy-on-adopt rest standard'):
    return {
        'name': name,
        'description': description,
        'rule_kind': 'min_rest',
        'definition_json': {'rule': {'kind': 'min_rest', 'hours': hours}},
        'reason': 'Synthetic org blueprint change',
    }


def test_blueprint_contract_validation_and_deterministic_hash():
    valid = s.OrganisationPolicyBlueprintInput.model_validate(_blueprint_payload(hours=11))
    assert valid.rule_kind == 'min_rest'
    h1 = content_hash('min_rest', {'rule': {'hours': 11, 'kind': 'min_rest'}, 'severity': 'mandatory'})
    h2 = content_hash('min_rest', {'severity': 'mandatory', 'rule': {'kind': 'min_rest', 'hours': 11}})
    h3 = content_hash('min_rest', {'rule': {'kind': 'min_rest', 'hours': 12}})
    assert h1 == h2 and len(h1) == 64
    assert h1 != h3

    # Rejects advisory severity for safety rule kind.
    with pytest.raises(ValidationError):
        s.OrganisationPolicyBlueprintInput.model_validate({
            'name': 'Bad advisory safety',
            'rule_kind': 'min_rest',
            'definition_json': {'severity': 'advisory', 'rule': {'kind': 'min_rest', 'hours': 11}},
        })
    # Rejects invalid numeric rule values.
    with pytest.raises(ValidationError):
        s.OrganisationPolicyBlueprintInput.model_validate({
            'name': 'Negative rest',
            'rule_kind': 'min_rest',
            'definition_json': {'rule': {'kind': 'min_rest', 'hours': -3}},
        })
    # Rejects mismatched rule_kind vs definition_json.rule.kind.
    with pytest.raises(ValidationError, match='must match'):
        s.OrganisationPolicyBlueprintInput.model_validate({
            'name': 'Mismatched kind',
            'rule_kind': 'max_hours',
            'definition_json': {'rule': {'kind': 'min_rest', 'hours': 11}},
        })
    # Rejects department-local scope references.
    with pytest.raises(ValidationError, match='department-local'):
        s.OrganisationPolicyBlueprintInput.model_validate({
            'name': 'Dept bound',
            'rule_kind': 'min_rest',
            'definition_json': {'scope': {'service_ids': ['00000000-0000-0000-0000-000000000001']},
                                'rule': {'kind': 'min_rest', 'hours': 11}},
        })
    # Rejects department-local links such as replaces_id / overrides.
    with pytest.raises(ValidationError, match='department-local'):
        s.OrganisationPolicyBlueprintInput.model_validate({
            'name': 'Linked rule',
            'rule_kind': 'min_rest',
            'definition_json': {'replaces_id': '00000000-0000-0000-0000-000000000001',
                                'rule': {'kind': 'min_rest', 'hours': 11}},
        })


def test_org_admin_lifecycle_roles_and_cross_org_isolation(h):
    from apps.api.auth import PASSWORDS
    from .conftest import TEST_PASSWORD

    _grant_org_admin(h, 'admin')
    identity(h, 'plain_inst_admin', [s.INSTALLATION_ADMIN_ROLE])
    identity(h, 'dept_only_admin', ['admin'])

    org_admin = h.client('admin')
    coord = h.client('coordinator')
    staff = h.client('staff')
    plain_inst = h.client('plain_inst_admin')
    dept_admin = h.client('dept_only_admin')

    # Non-org-admin roles cannot create blueprints.
    for client in (coord, staff, plain_inst, dept_admin):
        denied = client.post('/api/organisation/policy-blueprints', headers=_headers(h, client), json=_blueprint_payload())
        assert denied.status_code == 403, (client, denied.text)

    # Invalid definition returns 422 cleanly.
    bad = org_admin.post('/api/organisation/policy-blueprints', headers=_headers(h, org_admin), json={
        'name': 'Broken rule', 'rule_kind': 'min_rest',
        'definition_json': {'rule': {'kind': 'min_rest', 'hours': 0}},
    })
    assert bad.status_code == 422

    # Create draft blueprint.
    created = org_admin.post('/api/organisation/policy-blueprints', headers=_headers(h, org_admin),
                             json=_blueprint_payload(hours=11))
    assert created.status_code == 200, created.text
    bp = created.json()
    bp_id = bp['id']
    assert bp['status'] == 'draft'
    assert bp['revision'] == 1
    assert bp['published_revision'] is None
    assert len(bp['content_hash']) == 64

    # Coordinators do not see unpublished drafts; org admins do.
    assert not any(row['id'] == bp_id for row in coord.get('/api/organisation/policy-blueprints').json()['blueprints'])
    assert any(row['id'] == bp_id for row in org_admin.get('/api/organisation/policy-blueprints').json()['blueprints'])
    assert staff.get('/api/organisation/policy-blueprints').status_code == 403

    # Stale expected_revision refused on update; valid update bumps revision & hash.
    stale = org_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, org_admin),
                          json={**_blueprint_payload(hours=12), 'expected_revision': 99})
    assert stale.status_code == 409 and stale.json()['error']['code'] == 'STALE_REVISION'

    revised = org_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, org_admin),
                            json={**_blueprint_payload(hours=12), 'expected_revision': 1})
    assert revised.status_code == 200, revised.text
    bp_v2 = revised.json()
    assert bp_v2['revision'] == 2
    assert bp_v2['content_hash'] != bp['content_hash']
    assert bp_v2['status'] == 'draft'

    # Non-org-admin cannot publish or archive.
    assert coord.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, coord)).status_code == 403
    assert dept_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, dept_admin)).status_code == 403

    # Publish blueprint.
    published = org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, org_admin))
    assert published.status_code == 200, published.text
    bp_pub = published.json()
    assert bp_pub['status'] == 'published'
    assert bp_pub['published_revision'] == 2
    assert bp_pub['published_content_hash'] == bp_v2['content_hash']
    assert bp_pub['published_at'] is not None

    # Coordinator now sees the published blueprint.
    listed = coord.get('/api/organisation/policy-blueprints').json()
    assert listed['can_manage'] is False
    assert [row['id'] for row in listed['blueprints']] == [bp_id]

    # Cross-organisation isolation: Org B admin (with installation_admin) and coordinator cannot access Org A's blueprint.
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, PASSWORDS.hash(TEST_PASSWORD))
    h.seed['identities'].update(other['identities'])
    _grant_org_admin(h, 'b_admin', other['department_id'])
    b_admin = h.client('b_admin')
    b_coord = h.client('b_coordinator')

    assert b_admin.get('/api/organisation/policy-blueprints').json()['blueprints'] == []
    assert b_coord.get('/api/organisation/policy-blueprints').json()['blueprints'] == []
    assert b_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, b_admin),
                       json=_blueprint_payload(hours=13)).status_code == 404
    assert b_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, b_admin)).status_code == 404
    assert b_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/archive', headers=_headers(h, b_admin)).status_code == 404
    assert b_coord.post(f'/api/organisation/policy-blueprints/{bp_id}/preview-adopt', json={}).status_code == 404
    assert b_coord.post(f'/api/organisation/policy-blueprints/{bp_id}/adopt', headers=_headers(h, b_coord), json={}).status_code == 404
    assert b_coord.post(f'/api/organisation/policy-blueprints/{bp_id}/resync', headers=_headers(h, b_coord), json={}).status_code == 404

    # Archiving prevents further revision, publish, adopt, or resync.
    archived = org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/archive', headers=_headers(h, org_admin))
    assert archived.status_code == 200 and archived.json()['status'] == 'archived'
    assert archived.json()['archived_at'] is not None
    assert org_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, org_admin),
                         json=_blueprint_payload(hours=14)).status_code == 409
    assert coord.post(f'/api/organisation/policy-blueprints/{bp_id}/adopt', headers=_headers(h, coord), json={}).status_code == 409


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_blueprint_changes_refresh_only_adopters_policy_catalogues(h, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    sibling = create_sibling_department(h)
    identity(h, 'sibling_coord', ['coordinator'], department=sibling['id'])
    second_department(h)
    with transaction(h.app.state.engine, write=True) as db:
        other = second_organisation(db, db.get(m.Identity, h.seed['identities']['staff']).password_hash)
    h.seed['identities'].update(other['identities'])
    _grant_org_admin(h, 'admin')
    admin = h.client('admin')
    adopters = [h.client('coordinator'), h.client('sibling_coord')]
    separate = h.client('separate-admin')
    path = '/api/catalogues?include=policies'

    def published(name):
        base = '/api/organisation/policy-blueprints'
        created = admin.post(base, json=_blueprint_payload(name=name))
        assert created.status_code == 200, created.text
        url = f"{base}/{created.json()['id']}"
        assert admin.post(f'{url}/publish').status_code == 200
        return url

    url = published('Rest standard')
    for client in adopters:
        adopted = client.post(f'{url}/adopt', json={'starts_on': '2026-10-04'})
        assert adopted.status_code == 200, adopted.text
        if client is adopters[0]:
            policy = adopted.json()['record']
            h.command('approver', 'policy.activate', {'reason': 'Independent review'}, policy['id'], policy['revision'])
    other_url = published('Other standard')
    assert separate.post(f'{other_url}/adopt', json={}).status_code == 200
    draft = h.workspace()
    checked = h.command('coordinator', 'workspace.validate', {'reason': 'Check before blueprint changes'},
                        draft['id'], draft['revision'], hydrate_validation=False)['validation']
    before = h.snapshot(draft)['input_manifest']
    unchanged = [(client, route, client.get(route).headers['etag']) for client, route in (
        (separate, path), (h.client('b_coordinator'), path), (adopters[0], '/api/catalogues?include=services'))]
    previous = [client.get(path) for client in adopters]
    assert admin.post(f'{url}/publish').status_code == 409
    for client, initial in zip(adopters, previous, strict=True):
        assert client.get(path, headers={'If-None-Match': initial.headers['etag']}).status_code == 304

    def check_change(response, status, drift, latest):
        assert response.status_code == 200, response.text
        fresh_app = create_app(h.settings, engine=h.app.state.engine)
        for index, client in enumerate(adopters):
            old = previous[index]
            headers = {'If-None-Match': old.headers['etag']}
            warm = client.get(path)
            with capture_sql(h.app.state.engine) as queries:
                conditional = client.get(path, headers=headers)
            assert not any('policy_blueprint_adoptions' in query for query in queries)
            with closing(TestClient(fresh_app, base_url=h.settings.public_origin, cookies=client.cookies)) as fresh:
                cold_conditional = fresh.get(path, headers=headers)
                cold = fresh.get(path)
            assert (conditional.status_code, cold_conditional.status_code) == (200, 200)
            body = warm.json()
            assert body == cold.json() == conditional.json() == cold_conditional.json()
            assert warm.headers['etag'] == cold.headers['etag'] != old.headers['etag']
            version = old.json()['_versions']['policies']
            assert body['_versions']['policies'] != version
            assert client.get(f'{path}&known={version}').json() == body
            row = next(p for p in body['policies'] if p.get('blueprint_id') == response.json()['id'])
            assert row['status'] == ('active' if index == 0 else 'proposed')
            assert row['definition']['rule']['hours'] == 11 and row['blueprint_revision'] == 1
            info = row['blueprint_drift']
            assert (info['blueprint_name'], info['blueprint_status'], info['status'], info['latest_revision']) == (
                'Revised standard', status, drift, latest)
            previous[index] = warm
        for client, route, etag in unchanged:
            assert client.get(route, headers={'If-None-Match': etag}).status_code == 304

    with capture_sql(h.app.state.engine) as queries:
        revised = admin.put(url, json={**_blueprint_payload(name='Revised standard', hours=13), 'expected_revision': 1})
    check_change(revised, 'draft', 'in_sync', 1)
    writes = [query for query in queries if 'policy_blueprint_adoptions' in query]
    assert len(writes) == 1 and writes[0].startswith('UPDATE departments')
    check_change(admin.post(f'{url}/publish'), 'published', 'update_available', 2)
    check_change(admin.post(f'{url}/archive'), 'archived', 'blueprint_archived', 2)
    assert h.snapshot(draft)['input_manifest'] == before
    assert h.detail(draft)['current_fingerprint'] == checked['fingerprint']


@pytest.mark.parametrize('backend', ['h', pytest.param('runtime', marks=pytest.mark.postgres)])
def test_blueprint_archive_refreshes_rules_catalogue(request, backend, monkeypatch):
    freeze_clock(monkeypatch, datetime.fromisoformat('2026-10-01T09:00:00+00:00'))
    h = request.getfixturevalue(backend)
    sibling = create_sibling_department(h)
    identity(h, 'sibling_coord', ['coordinator'], department=sibling['id'])
    _grant_org_admin(h, 'admin')
    admin, coordinator = h.client('admin'), h.client('sibling_coord')
    base = '/api/organisation/policy-blueprints'
    rule = {'kind': 'catalogue', 'id': 'rest_between_duties', 'catalogue_version': 1,
            'lines': [{'id': m.uid(), 'numbers': {'min': {'value': 11, 'level': 'mandatory'}}}]}
    created = admin.post(base, json={'name': 'Rest standard', 'rule_kind': 'catalogue',
                                    'definition_json': {'rule': rule}})
    assert created.status_code == 200, created.text
    url = f"{base}/{created.json()['id']}"
    assert admin.post(f'{url}/publish').status_code == 200
    adopted = coordinator.post(f'{url}/adopt', json={})
    assert adopted.status_code == 200, adopted.text
    path = '/api/rules/catalogue'

    def proposal(response):
        entry = next(row for row in response.json()['entries'] if row['id'] == rule['id'])
        assert entry['proposed']['id'] == adopted.json()['record']['id']
        return entry['proposed']

    initial = coordinator.get(path)
    before = proposal(initial)
    assert before['blueprint_drift']['blueprint_status'] == 'published'
    headers = {'If-None-Match': initial.headers['etag']}
    with capture_sql(h.app.state.engine) as queries:
        assert coordinator.get(path, headers=headers).status_code == 304
    assert admin.post(f'{url}/archive').status_code == 200
    warm = coordinator.get(path)
    conditional = coordinator.get(path, headers=headers)
    assert conditional.status_code == 200
    assert warm.headers['etag'] == conditional.headers['etag'] != initial.headers['etag']
    after = proposal(warm)
    assert after == proposal(conditional)
    assert after['definition'] == before['definition']
    assert after['blueprint_drift']['status'] == 'blueprint_archived'
    assert after['blueprint_drift']['blueprint_status'] == 'archived'
    stamp_query, = (query for query in queries if 'blueprint_drift_revision' in query)
    assert 'catalogue_revision' in stamp_query and 'availability_revision' in stamp_query


def test_copy_on_adopt_provenance_frozen_baseline_and_drift_transitions(h):
    sibling = create_sibling_department(h)
    _grant_org_admin(h, 'admin')

    org_admin = h.client('admin')
    coord = h.client('coordinator')
    approver = h.client('approver')

    # 1. Org admin creates and publishes blueprint v1 (11h rest).
    bp = org_admin.post('/api/organisation/policy-blueprints', headers=_headers(h, org_admin),
                        json=_blueprint_payload(name='Rest floor template', hours=11)).json()
    bp_id = bp['id']
    bp_v1 = org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, org_admin)).json()
    h1 = bp_v1['published_content_hash']

    # 2. Department coordinator previews adoption.
    preview = coord.post(f'/api/organisation/policy-blueprints/{bp_id}/preview-adopt',
                         json={'starts_on': '2026-10-04'})
    assert preview.status_code == 200, preview.text
    pbody = preview.json()
    assert pbody['already_adopted'] is False
    assert pbody['compatible'] is True
    assert pbody['blueprint_revision'] == 1
    assert pbody['blueprint_content_hash'] == h1
    assert pbody['preview_policy']['status'] == 'proposed'

    # 3. Department coordinator adopts -> creates standard PROPOSED department policy with immutable provenance.
    adopted = coord.post(f'/api/organisation/policy-blueprints/{bp_id}/adopt', headers=_headers(h, coord),
                         json={'starts_on': '2026-10-04'})
    assert adopted.status_code == 200, adopted.text
    pol_v1 = adopted.json()['record']
    assert pol_v1['status'] == 'proposed'
    assert pol_v1['blueprint_id'] == bp_id
    assert pol_v1['blueprint_revision'] == 1
    assert pol_v1['blueprint_content_hash'] == h1
    assert pol_v1['definition']['rule']['hours'] == 11

    # Duplicate adopt in the same department is refused.
    dup = coord.post(f'/api/organisation/policy-blueprints/{bp_id}/adopt', headers=_headers(h, coord), json={})
    assert dup.status_code == 409 and dup.json()['error']['code'] == 'ALREADY_ADOPTED'

    # Policies table remains unaltered; provenance lives in tenant-scoped policy_blueprint_adoptions.
    assert 'blueprint_id' not in m.Policy.__table__.c
    # Sibling department remains completely untouched.
    with transaction(h.app.state.engine) as db:
        adoption_row = db.scalar(select(m.PolicyBlueprintAdoption).where(
            m.PolicyBlueprintAdoption.policy_id == pol_v1['id']))
        assert adoption_row is not None
        assert adoption_row.blueprint_id == bp_id
        assert adoption_row.blueprint_revision == 1
        assert adoption_row.blueprint_content_hash == h1
        sibling_adoptions = list(db.scalars(select(m.PolicyBlueprintAdoption).where(
            m.PolicyBlueprintAdoption.department_id == sibling['id'],
            m.PolicyBlueprintAdoption.blueprint_id == bp_id)))
        assert sibling_adoptions == []

    # 4. Independent department approver activates the adopted policy.
    activated = h.command('approver', 'policy.activate', {'reason': 'Independent department review'},
                          pol_v1['id'], pol_v1['revision'])['record']
    assert activated['status'] == 'active'

    def _active_policy():
        rows = coord.get('/api/policies?status=active').json()['policies']
        return next(row for row in rows if row.get('blueprint_id') == bp_id)

    active_v1 = _active_policy()
    assert active_v1['blueprint_drift']['status'] == 'in_sync'
    assert active_v1['blueprint_drift']['adopted_revision'] == 1
    assert active_v1['blueprint_drift']['latest_revision'] == 1

    # 5. Create a draft workspace and capture its frozen baseline under v1 (11h rest).
    draft = h.workspace('Frozen baseline copy-on-adopt')
    with transaction(h.app.state.engine) as db:
        baseline_before = latest(db, draft['id'])
        baseline_hash_before = baseline_before.payload_hash
        snap_before = domain_snapshot(db, db.get(m.Workspace, draft['id']))
        snap_pol_before = next(p for p in snap_before['policies'] if p['id'] == pol_v1['id'])
        assert snap_pol_before['definition']['rule']['hours'] == 11

    # 6. Org admin revises blueprint to v2 (13h rest, draft) -> NOT published yet, so dept stays in_sync.
    bp_v2_draft = org_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, org_admin),
                                json={**_blueprint_payload(name='Rest floor template', hours=13), 'expected_revision': 1}).json()
    assert bp_v2_draft['revision'] == 2 and bp_v2_draft['status'] == 'draft'
    assert _active_policy()['blueprint_drift']['status'] == 'in_sync'

    # 7. Org admin publishes v2 -> drift becomes update_available; existing policy & frozen baseline remain 100% UNCHANGED!
    bp_v2 = org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, org_admin)).json()
    h2 = bp_v2['published_content_hash']
    assert h2 != h1

    active_after_pub = _active_policy()
    assert active_after_pub['definition']['rule']['hours'] == 11
    assert active_after_pub['blueprint_revision'] == 1
    assert active_after_pub['blueprint_content_hash'] == h1
    assert active_after_pub['blueprint_drift']['status'] == 'update_available'
    assert active_after_pub['blueprint_drift']['latest_revision'] == 2

    with transaction(h.app.state.engine) as db:
        baseline_after = latest(db, draft['id'])
        assert baseline_after.payload_hash == baseline_hash_before
        snap_after = domain_snapshot(db, db.get(m.Workspace, draft['id']))
        snap_pol_after = next(p for p in snap_after['policies'] if p['id'] == pol_v1['id'])
        assert snap_pol_after['definition']['rule']['hours'] == 11

    # 8. Opt-in re-sync creates a PROPOSED replacement policy; active v1 stays active until independently approved.
    resync = coord.post(f'/api/organisation/policy-blueprints/{bp_id}/resync', headers=_headers(h, coord), json={})
    assert resync.status_code == 200, resync.text
    pol_v2 = resync.json()['record']
    assert pol_v2['status'] == 'proposed'
    assert pol_v2['definition']['replaces_id'] == pol_v1['id']
    assert pol_v2['definition']['rule']['hours'] == 13
    assert pol_v2['blueprint_revision'] == 2
    assert pol_v2['blueprint_content_hash'] == h2

    # Active policy is still v1 until department approver approves pol_v2.
    assert _active_policy()['id'] == pol_v1['id']

    # Approver activates the re-sync proposal -> drift returns to in_sync!
    h.command('approver', 'policy.activate', {'reason': 'Approve blueprint v2 resync'}, pol_v2['id'], pol_v2['revision'])
    active_v2 = _active_policy()
    assert active_v2['id'] == pol_v2['id']
    assert active_v2['definition']['rule']['hours'] == 13
    assert active_v2['blueprint_drift']['status'] == 'in_sync'
    assert active_v2['blueprint_drift']['adopted_revision'] == 2

    # Re-syncing while already in_sync is refused cleanly.
    redundant = coord.post(f'/api/organisation/policy-blueprints/{bp_id}/resync', headers=_headers(h, coord), json={})
    assert redundant.status_code == 409 and redundant.json()['error']['code'] == 'ALREADY_IN_SYNC'

    # 9. Local department edit -> provenance preserved, drift becomes locally_modified.
    local_edit = h.command('coordinator', 'policy.create', {
        'name': active_v2['name'],
        'owner': 'Department',
        'source': 'Local department adjustment to 14h',
        'starts_on': '2026-10-04',
        'active': True,
        'definition': {
            **active_v2['definition'],
            'replaces_id': active_v2['id'],
            'rule': {'kind': 'min_rest', 'hours': 14},
        },
    })['record']
    assert local_edit['blueprint_id'] == bp_id
    assert local_edit['blueprint_revision'] == 2
    assert local_edit['blueprint_content_hash'] == h2
    h.command('approver', 'policy.activate', {'reason': 'Approve local adjustment'}, local_edit['id'], local_edit['revision'])

    active_local = _active_policy()
    assert active_local['blueprint_drift']['status'] == 'locally_modified'

    # 10. Org admin publishes v3 while department has local edits -> update_available_and_locally_modified.
    org_admin.put(f'/api/organisation/policy-blueprints/{bp_id}', headers=_headers(h, org_admin),
                  json={**_blueprint_payload(name='Rest floor template', hours=15), 'expected_revision': 2})
    org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/publish', headers=_headers(h, org_admin))
    assert _active_policy()['blueprint_drift']['status'] == 'update_available_and_locally_modified'

    # 11. Org admin archives blueprint -> blueprint_archived; department rule stays active and independent.
    org_admin.post(f'/api/organisation/policy-blueprints/{bp_id}/archive', headers=_headers(h, org_admin))
    active_archived = _active_policy()
    assert active_archived['status'] == 'active'
    assert active_archived['definition']['rule']['hours'] == 14
    assert active_archived['blueprint_drift']['status'] == 'blueprint_archived'

    # 12. Organisation-wide audit log contains all lifecycle, adopt, and resync events.
    audit_actions = {e['action'] for e in h.get('auditor', '/api/audit?group=organisation')['events']}
    expected_actions = {
        'organisation.policy_blueprint.create',
        'organisation.policy_blueprint.update',
        'organisation.policy_blueprint.publish',
        'organisation.policy_blueprint.archive',
        'organisation.policy_blueprint.adopt',
        'organisation.policy_blueprint.resync',
    }
    assert expected_actions <= audit_actions


def test_blueprint_drift_ui_and_panel_render_compact_with_zero_inline_styles(client_modules):
    got = node(DOM_GLOBALS + f"const base={json.dumps(client_modules.as_uri() + '/')};" + r"""
N.prototype.addEventListener = function(ev, fn) { (this._listeners ??= {})[ev] = fn; };
const {blueprintDriftBadge}=await import(base+'blueprint_drift.js');
const {renderBlueprintList}=await import(base+'org_blueprints.js');

function walk(el, out){
  if(!el||typeof el!=='object')return;
  if(el.attributes && ('style' in el.attributes)) out.inlineStyles.push(el.tagName);
  if(el.style){
    for(const [k,v] of Object.entries(el.style)){
      if(typeof v!=='function' && v) out.inlineStyles.push(`${el.tagName}:${k}`);
    }
  }
  for(const c of el.childNodes||[]) walk(c, out);
}

const statuses=['in_sync','update_available','locally_modified','update_available_and_locally_modified','blueprint_archived'];
const badges={};
const audit={inlineStyles:[]};
let clicked=null;
for(const st of statuses){
  const nodeEl=blueprintDriftBadge({
    id:'p-1',
    blueprint_drift:{
      status:st, blueprint_id:'bp-1', blueprint_name:'Rest Standard', blueprint_status:'published',
      adopted_revision:1, latest_revision:2, adopted_content_hash:'a', current_content_hash:'b', latest_content_hash:'c',
    },
  }, d=>{clicked=d.status;});
  walk(nodeEl, audit);
  badges[st]={tag:nodeEl.tagName.toLowerCase(), cls:nodeEl.className, text:nodeEl.textContent, drift:nodeEl.attributes?.['data-blueprint-drift']};
  const handler=nodeEl._listeners?.click || nodeEl.onclick;
  if(st==='update_available' && typeof handler==='function') handler({stopPropagation(){}});
}

const listEl=renderBlueprintList([
  {id:'bp-z', name:'Zeta fairness', description:'Fairness goal', rule_kind:'balance_goal', status:'published',
   revision:1, published_revision:1, content_hash:'h1', published_content_hash:'h1', department_adoption:null},
  {id:'bp-a', name:'Alpha rest', description:'Minimum rest', rule_kind:'min_rest', status:'published',
   revision:2, published_revision:2, content_hash:'h2', published_content_hash:'h2',
   department_adoption:{policy_id:'p-1', policy_name:'Alpha rest', policy_status:'active',
     adopted_revision:1, adopted_content_hash:'h1', drift_status:'update_available', pending_proposal_id:null}},
], {canAdopt:true, focusId:'bp-a', onPreview:async()=>{}, onAdopt:async()=>{}, onResync:async()=>{}});
walk(listEl, audit);

const orderedIds=(listEl.children||[]).map(c=>c.attributes?.['data-blueprint-id']);
const listText=listEl.textContent;
console.log(JSON.stringify({badges, clicked, orderedIds, hasPreviewBtn:listText.includes('Preview & adopt'),
  hasResyncBtn:listText.includes('Propose re-sync'), inlineStyles:audit.inlineStyles}));
""")
    assert got['inlineStyles'] == []
    assert got['badges']['in_sync'] == {'tag': 'span', 'cls': 'badge neutral bp-drift-badge', 'text': 'Blueprint v1', 'drift': 'in_sync'}
    assert got['badges']['update_available']['tag'] == 'button'
    assert got['badges']['update_available']['text'] == 'Blueprint v2 · Update available'
    assert 'warn' in got['badges']['update_available']['cls']
    assert got['clicked'] == 'update_available'
    assert got['badges']['locally_modified']['text'] == 'Blueprint v1 · Locally modified'
    assert got['badges']['update_available_and_locally_modified']['text'] == 'Blueprint v2 · Update & local edits'
    assert got['badges']['blueprint_archived']['text'] == 'Blueprint v1 · Archived'
    # Canonical byLabel ordering: Alpha rest before Zeta fairness.
    assert got['orderedIds'] == ['bp-a', 'bp-z']
    assert got['hasPreviewBtn'] is True
    assert got['hasResyncBtn'] is True

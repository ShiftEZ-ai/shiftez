"""One valid request per write route other than the command endpoint (Refs #109).

Each case prepares synthetic records in the seeded department and returns the request that succeeds there;
tests/test_api_valid_write_route_sweep.py refuses it for everyone else first."""
from dataclasses import dataclass, field

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from packages.contracts import schemas as s
from .api_command_cases import (DATA_KEY_ATTR, REASON, at, catalogue_rule, closable, draft, proposal, relation, residency, scoring,
                                service, with_accounts)

ROUTES = {}


@dataclass
class Send:
    role: str
    body: dict | list | None = None
    params: dict = field(default_factory=dict)
    path: dict = field(default_factory=dict)  # path parameters
    options: dict = field(default_factory=dict)  # files or raw content instead of a JSON body
    patches: tuple = ()
    environ: dict = field(default_factory=dict)


def route(*keys):
    def register(build):
        for key in keys:
            method, path = key.split(' ')
            assert (method, path) not in ROUTES, key
            ROUTES[method, path] = build
        return build
    return register


# ---- Sign-in and accounts ----

@route('POST /api/v1/commands')
def _(h, method, path):
    from .api_command_cases import CASES
    kind = 'notification.ack_all'
    change = CASES[kind](h, kind)
    return Send(change.role, {'kind': kind, 'payload': change.payload})


@route('POST /api/ui-preference')
def _(h, method, path):
    return Send('staff', {'ui': 'auto'})


@route('HEAD /auth/session', 'POST /auth/refresh', 'POST /auth/logout')
def _(h, method, path):
    return Send('staff')


@route('POST /api/account/password')
def _(h, method, path):
    from .test_accounts import PASSWORD, accepted, sign_in
    with_accounts(h)
    h.seed['identities']['new.person'] = accepted(h)
    h.clients['new.person'], _ = sign_in(h, 'new.person', PASSWORD)
    return Send('new.person', {'current_password': PASSWORD, 'new_password': 'A separate synthetic password 53'})


@route('POST /api/account-onboarding/preview', 'POST /api/account-onboarding/apply')
def _(h, method, path):
    with_accounts(h)
    body = {'rows': [{'person_id': h.seed['people'][1], 'username': 'new.person', 'email': 'new.person@example.test'}],
            'reason': REASON}
    if path.endswith('apply'):
        reviewed = h.client('admin').post('/api/account-onboarding/preview', json=body)
        assert reviewed.status_code == 200, reviewed.text
        body['expected_fingerprint'] = reviewed.json()['expected_fingerprint']
    return Send('admin', body)


@route('PUT /api/admin/auth-config', 'DELETE /api/admin/auth-config', 'POST /api/admin/auth-config/undo',
       'POST /api/admin/auth-config/test-connection')
def _(h, method, path):
    from apps.api import oidc
    body = {'expected_revision': 0, 'confirmed': True, 'reason': REASON, 'remember_me_days': 45}
    saved = h.client('operator').put('/api/admin/auth-config', json=body)
    assert saved.status_code == 200, saved.text
    body['expected_revision'] = saved.json()['revision']
    if method == 'PUT':
        return Send('operator', {**body, 'remember_me_days': 60})
    if path.endswith('test-connection'):
        with transaction(h.app.state.engine, write=True) as db:
            row = db.get(m.AuthConfiguration, 'environment')
            row.data = {**row.data, 'mode': 'both', 'institutional_enabled': True, 'issuer': 'https://idp.test',
                        'client_id': 'synthetic-client', 'allowed_hosts': ['idp.test']}
        return Send('operator', {'expected_revision': body['expected_revision']}, patches=(
            (oidc, 'document', lambda settings: {'jwks_uri': 'https://idp.test/jwks'}),
            (oidc, 'signing_keys', lambda settings, uri: {'keys': [{'kid': 'synthetic', 'kty': 'RSA'}]})))
    return Send('operator', {key: body[key] for key in ('expected_revision', 'confirmed', 'reason')})


@route('POST /api/admin/branding/images')
def _(h, method, path):
    from .test_branding_configuration import raster
    return Send('operator', options={'content': raster(), 'headers': {'content-type': 'image/png'}})


@route('POST /api/billing/checkout', 'POST /api/billing/checkout/refresh')
def _(h, method, path):
    from apps.api.services import payment_providers as providers
    from .test_billing_invoices import set_up
    from .test_billing_online_payment import connect
    from .test_billing_plans import choose, save_plan
    object.__setattr__(h.settings, DATA_KEY_ATTR, '17' * 32)
    set_up(h)
    choose(h, save_plan(h))
    connect(h)
    patches = ((providers.Moyasar, 'open_page', lambda self, page: providers.Page('synthetic', 'https://pay.example.test/1')),
               (providers.Moyasar, 'look_up', lambda self, reference: providers.Outcome((providers.Received('synthetic', 1, 'SAR'),), True)))
    if path.endswith('refresh'):
        from datetime import timedelta
        with transaction(h.app.state.engine, write=True) as db:
            db.add(m.BillingCheckout(organisation_id=h.seed['organisation_id'], provider='moyasar', live=False, token='synthetic', url='',
                                     opened_by=h.seed['identities']['billing'],
                                     reference='synthetic', amount_minor=1, currency='SAR', expires_at=m.now() + timedelta(hours=1)))
    return Send('billing', patches=patches)


@route('PUT /api/organisation/feature-flags/{flag_key}')
def _(h, method, path):
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:  # an administrator who also holds the installation role
        for name, department in (('admin', h.seed['department_id']), ('sibling_admin', h.seed['neighbours']['sibling']['department_id']),
                                 ('b_admin', h.seed['neighbours']['organisation']['department_id'])):
            db.add(m.RoleBinding(identity_id=h.seed['identities'][name], department_id=department,
                                 role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    return Send('admin', {'enabled': True, 'note': 'Synthetic pilot'}, path={'flag_key': 'pilot_planner'})


@route('POST /api/organisation/compliance-floors')
def _(h, method, path):
    return Send('local_installation_admin', {
        'name': 'Synthetic minimum rest floor',
        'kind': 'min_rest',
        'starts_on': '2026-10-04',
        'definition': {'rule': {'kind': 'min_rest', 'hours': 11}},
        'reason': REASON,
    })


@route('POST /api/organisation/compliance-floors/{floor_id}/activate',
       'POST /api/organisation/compliance-floors/{floor_id}/retire',
       'POST /api/organisation/compliance-floors/{floor_id}/restore')
def _(h, method, path):
    from datetime import date
    status = 'proposed' if path.endswith('activate') else ('active' if path.endswith('retire') else 'retired')
    with transaction(h.app.state.engine, write=True) as db:
        row = m.OrganisationComplianceFloor(
            organisation_id=h.seed['organisation_id'],
            name='Synthetic minimum rest floor',
            kind='min_rest',
            status=status,
            definition={'schema_version': 1, 'scope': {}, 'severity': 'mandatory', 'strength': 'medium',
                        'balance_between_people': True, 'exception_allowed': False,
                        'rule': {'kind': 'min_rest', 'hours': 11},
                        'overrides': [], 'per_person': [], 'listed_only': False},
            starts_on=date(2026, 10, 4),
            proposed_by=h.seed['identities']['sibling_installation_admin'],
            approved_by=None if status == 'proposed' else h.seed['identities']['local_installation_admin'],
            retired_at=m.now() if status == 'retired' else None,
        )
        db.add(row)
        db.flush()
        floor_id = row.id
    return Send('local_installation_admin', path={'floor_id': floor_id})


@route('POST /api/capacity-slot-absence-closures', 'PATCH /api/capacity-slot-absence-closures/{closure_id}',
       'DELETE /api/capacity-slot-absence-closures/{closure_id}')
def _(h, method, path):
    person = h.seed['people'][0]
    _, shift = draft(h, people=[person])
    body = {'shift_id': shift['id'], 'person_id': person, 'capacity_slot_key': person, 'closure_scope': 'person_capacity',
            'reason': REASON, 'effective_start': shift['start'], 'effective_end': shift['end']}
    if method == 'POST':
        return Send('coordinator', body)
    saved = h.client('coordinator').post(path.removesuffix('/{closure_id}'), json=body)
    assert saved.status_code == 200, saved.text
    row = saved.json()['record']
    return Send('coordinator', {**body, 'status': 'ended'} if method == 'PATCH' else None,
                params={'expected_revision': row['revision']}, path={'closure_id': row['id']})


def _seed_policy_blueprint(h, *, status='published', revision=1, hours=11,
                           grant_sibling_org_admin=False, adopt_in_departments=()):
    from datetime import date
    from apps.api.services.org_blueprints import content_hash
    definition = {
        'schema_version': 1, 'scope': {}, 'severity': 'mandatory', 'strength': 'medium',
        'balance_between_people': True, 'exception_allowed': False,
        'rule': {'kind': 'min_rest', 'hours': hours},
        'overrides': [], 'per_person': [], 'listed_only': False,
    }
    digest = content_hash('min_rest', definition)
    with transaction(h.app.state.engine, write=True) as db:
        grants = [('admin', h.seed['department_id']), ('b_admin', h.seed['neighbours']['organisation']['department_id'])]
        if grant_sibling_org_admin:
            grants.append(('sibling_admin', h.seed['neighbours']['sibling']['department_id']))
        for name, department in grants:
            db.add(m.RoleBinding(identity_id=h.seed['identities'][name], department_id=department,
                                 role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
        now = m.now()
        bp = m.OrganisationPolicyBlueprint(
            organisation_id=h.seed['organisation_id'],
            name='Synthetic rest blueprint',
            description='Synthetic minimum rest template',
            rule_kind='min_rest',
            definition_json=definition,
            status=status,
            revision=revision,
            content_hash=digest,
            published_revision=revision if status == 'published' else None,
            published_content_hash=digest if status == 'published' else None,
            created_by=h.seed['identities']['admin'],
            updated_by=h.seed['identities']['admin'],
            published_by=h.seed['identities']['admin'] if status == 'published' else None,
            published_at=now if status == 'published' else None,
        )
        db.add(bp)
        db.flush()
        for dept_id, adopted_rev, adopted_hours, policy_status in adopt_in_departments:
            pol_def = {**definition, 'rule': {'kind': 'min_rest', 'hours': adopted_hours}}
            pol_hash = content_hash('min_rest', pol_def)
            policy = m.Policy(
                department_id=dept_id,
                name='Synthetic rest blueprint',
                kind='min_rest',
                definition=pol_def,
                status=policy_status,
                owner='Department',
                source='Adopted from synthetic blueprint',
                starts_on=date(2026, 10, 4),
                active=True,
                created_by=h.seed['identities']['coordinator'],
                approved_by=h.seed['identities']['approver'] if policy_status == 'active' else None,
            )
            db.add(policy)
            db.flush()
            db.add(m.PolicyBlueprintAdoption(
                organisation_id=h.seed['organisation_id'],
                department_id=dept_id,
                policy_id=policy.id,
                blueprint_id=bp.id,
                blueprint_revision=adopted_rev,
                blueprint_content_hash=pol_hash,
            ))
        db.flush()
        return bp.id


@route('POST /api/organisation/policy-blueprints')
def _(h, method, path):
    from datetime import date
    with transaction(h.app.state.engine, write=True) as db:
        for name, department in (('admin', h.seed['department_id']),
                                 ('sibling_admin', h.seed['neighbours']['sibling']['department_id']),
                                 ('b_admin', h.seed['neighbours']['organisation']['department_id'])):
            db.add(m.RoleBinding(identity_id=h.seed['identities'][name], department_id=department,
                                 role=s.INSTALLATION_ADMIN_ROLE, starts_on=date(2020, 1, 1)))
    return Send('admin', {
        'name': 'Synthetic standard rest',
        'description': 'Synthetic copy-on-adopt rest blueprint',
        'rule_kind': 'min_rest',
        'definition_json': {'rule': {'kind': 'min_rest', 'hours': 11}},
        'reason': REASON,
    })


@route('PUT /api/organisation/policy-blueprints/{blueprint_id}')
def _(h, method, path):
    bp_id = _seed_policy_blueprint(h, status='draft', revision=1, hours=11)
    return Send('admin', {
        'name': 'Synthetic standard rest v2',
        'description': 'Revised synthetic rest blueprint',
        'rule_kind': 'min_rest',
        'definition_json': {'rule': {'kind': 'min_rest', 'hours': 12}},
        'expected_revision': 1,
        'reason': REASON,
    }, path={'blueprint_id': bp_id})


@route('POST /api/organisation/policy-blueprints/{blueprint_id}/publish',
       'POST /api/organisation/policy-blueprints/{blueprint_id}/archive')
def _(h, method, path):
    status = 'draft' if path.endswith('publish') else 'published'
    bp_id = _seed_policy_blueprint(h, status=status, revision=1, hours=11)
    return Send('admin', path={'blueprint_id': bp_id})


@route('POST /api/organisation/policy-blueprints/{blueprint_id}/preview-adopt')
def _(h, method, path):
    bp_id = _seed_policy_blueprint(h, status='published', revision=1, hours=11)
    return Send('coordinator', {}, path={'blueprint_id': bp_id})


@route('POST /api/organisation/policy-blueprints/{blueprint_id}/adopt')
def _(h, method, path):
    bp_id = _seed_policy_blueprint(
        h, status='published', revision=1, hours=11,
        adopt_in_departments=[(h.seed['neighbours']['sibling']['department_id'], 1, 11, 'active')],
    )
    return Send('coordinator', {}, path={'blueprint_id': bp_id})


@route('POST /api/organisation/policy-blueprints/{blueprint_id}/resync')
def _(h, method, path):
    bp_id = _seed_policy_blueprint(
        h, status='published', revision=2, hours=12,
        adopt_in_departments=[(h.seed['department_id'], 1, 11, 'active')],
    )
    return Send('coordinator', {}, path={'blueprint_id': bp_id})


@route('PUT /api/releases/{version}')
def _(h, method, path):
    return Send('operator', {'expected_revision': None, 'title': 'Synthetic release', 'summary': 'Synthetic notes', 'items': [],
                             'published': True}, path={'version': '0.0.1'})


@route('PUT /api/feature-rollouts/{flag_key}')
def _(h, method, path):
    return Send('operator', {'expected_revision': None, 'name': 'Synthetic feature', 'stage': 'gradual', 'percent': 10},
                path={'flag_key': 'synthetic_feature'})


@route('DELETE /api/feature-rollouts/{flag_key}')
def _(h, method, path):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.FeatureRollout(flag_key='synthetic_feature', name='Synthetic feature')
        db.add(row)
        db.flush()
        rollout_id = row.id
    return Send('operator', None, path={'flag_key': 'synthetic_feature'}, params={'rollout_id': rollout_id, 'expected_revision': 1})


@route('POST /api/platform/organisations')
def _(h, method, path):
    from .test_platform_organisations import value
    with_accounts(h)
    return Send('operator', value())


@route('POST /api/platform/organisations/{organisation_id}/pause', 'POST /api/platform/organisations/{organisation_id}/reactivate',
       'POST /api/platform/organisations/{organisation_id}/invitation')
def _(h, method, path):
    from .test_platform_organisations import post, value
    with_accounts(h)
    made = value()
    post(h, body=made)
    if path.endswith('reactivate'):
        post(h, f"/{made['id']}/pause")
    return Send('operator', {'reason': REASON}, path={'organisation_id': made['id']})


def support_grant(h, there, asker, *, approved=False):
    """A department of one organisation, asked for by someone of another."""
    from datetime import timedelta
    with transaction(h.app.state.engine, write=True) as db:
        bind_organisation(db, there['organisation_id'])
        grant = m.SupportGrant(department_id=there['department_id'], requested_by=h.seed['identities'][asker],
                               reason=REASON, hours=4)
        if approved:
            grant.decided_by, grant.decided_at = h.seed['identities']['b_admin'], m.now()
            grant.expires_at = m.now() + timedelta(hours=4)
        db.add(grant)
        db.flush()
        return {'organisation_id': there['organisation_id'], 'grant_id': grant.id}


@route('POST /api/platform/organisations/{organisation_id}/support', 'POST /api/platform/organisations/{organisation_id}/support/{grant_id}/end',
       'POST /api/platform/organisations/{organisation_id}/support/{grant_id}/open')
def _(h, method, path):
    there = h.seed['neighbours']['organisation']
    if path.endswith('support'):
        return Send('operator', {'department_id': there['department_id'], 'hours': 4, 'reason': REASON},
                    path={'organisation_id': there['organisation_id']})
    ids = support_grant(h, there, 'operator', approved=path.endswith('open'))
    return Send('operator', {'reason': REASON} if path.endswith('end') else None, path=ids)


@route('POST /api/support-access/{grant_id}/{decision}')
def _(h, method, path):
    return Send('admin', {'reason': REASON}, path={'grant_id': support_grant(h, h.seed, 'b_admin')['grant_id'], 'decision': 'approve'})


@route('POST /api/platform/organisations/{organisation_id}/payments')
def _(h, method, path):
    from .test_billing_invoices import payment, set_up
    from .test_billing_plans import choose, save_plan
    set_up(h)
    choose(h, save_plan(h))
    return Send('operator', payment(h, 57500), path={'organisation_id': h.seed['organisation_id']})


@route('PUT /api/system/monitor-integration')
def _(h, method, path):
    object.__setattr__(h.settings, DATA_KEY_ATTR, '17' * 32)
    return Send('operator', {'rotate': True, 'reason': REASON})


@route('POST /api/feedback')
def _(h, method, path):
    return Send('staff', {'kind': 'problem', 'message': 'Synthetic feedback', 'route': '#planner'})


# ---- Bulk selections and files ----

@route('POST /api/bulk/leave-file')
def _(h, method, path):
    return Send('coordinator', options={'files': {'file': ('Leave.csv', b'Person,Leave type\n10423,Annual leave\n')}})


@route('POST /api/bulk/leave-file/check')
def _(h, method, path):
    kind = h.get('admin', '/api/catalogues')['leave_types'][0]
    return Send('coordinator', [{'person_id': h.seed['people'][0], 'leave_type_id': kind['id'], 'start': at(6), 'end': at(6, '12:00')}])


@route('POST /api/bulk/resolve')
def _(h, method, path):
    return Send('coordinator', {'collection': 'people', 'include_ids': [h.seed['people'][0]]})


@route('POST /api/bulk/rows')
def _(h, method, path):
    return Send('coordinator', {'selection': {'collection': 'people', 'include_ids': [h.seed['people'][0]]}})


@route('POST /api/bulk/staged/{staged_id}/reopen')
def _(h, method, path):
    from .api_command_cases import CASES
    return Send('coordinator', path={'staged_id': CASES['bulk.staged.drop'](h, 'bulk.staged.drop').target})


@route('POST /api/bulk/jobs/{job_id}/cancel')
def _(h, method, path):
    from datetime import timedelta
    with transaction(h.app.state.engine, write=True) as db:
        bulk_job = m.BulkJob(
            organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'],
            requested_by=h.seed['identities']['coordinator'], idempotency_key='synthetic-route-sweep-bulk-job',
            total_items=1, chunk_size=1, total_chunks=1, request_payload={'items': []},
            expires_at=m.now() + timedelta(days=1), result_summary={'chunks': []})
        db.add(bulk_job)
        db.flush()
    return Send('coordinator', path={'job_id': bulk_job.id})


# ---- Previews of a change ----

@route('POST /api/commands/preview')
def _(h, method, path):
    from .api_command_cases import CASES
    return Send('coordinator', {'kind': 'bulk.apply', 'payload': CASES['bulk.apply'](h, 'bulk.apply').payload})


@route('POST /api/catalogue/preview')
def _(h, method, path):
    row = service(h)
    return Send('admin', {'kind': 'catalogue.update', 'target_id': row['id'], 'expected_revision': row['revision'],
        'payload': {'catalogue': 'services', 'value': {'name': 'Synthetic renamed clinic', 'starts_on': '2020-01-01'}, 'reason': REASON}})


@route('POST /api/conditions/parse-date')
def _(h, method, path):
    return Send('staff', {'text': 'today'})


@route('POST /api/conditions/resolve-operand')
def _(h, method, path):
    return Send('staff', {'field': 'date', 'operand': '2026-10-03'})


@route('POST /api/conditions/resolve-operands')
def _(h, method, path):
    return Send('staff', {'operands': [{'field': 'date', 'operand': '2026-10-03'}]})


@route('POST /api/time/resolve')
def _(h, method, path):
    return Send('coordinator', {'locals': ['2026-10-04T08:00']})


@route('POST /api/people/properties')
def _(h, method, path):
    return Send('coordinator', {'person_ids': [h.seed['people'][0]], 'keys': ['person.away']})


@route('POST /api/eligibilities/{credential_id}/published-impact')
def _(h, method, path):
    row = relation(h, 'eligibility')
    return Send('credentialer', {'ends_on': '2027-01-01', 'reason': REASON}, path={'credential_id': row['id']})


@route('POST /api/tags/{tag_id}/preview')
def _(h, method, path):
    tag = h.configure('tags', {'name': 'Synthetic team', 'labels': ['people']})['record']
    return Send('coordinator', {'add': [{'kind': 'people', 'id': h.seed['people'][0]}], 'remove': []}, path={'tag_id': tag['id']})


@route('POST /api/series/preview')
def _(h, method, path):
    from .test_series_overlap_api import candidate
    return Send('coordinator', {'value': candidate(h)})


@route('POST /api/timeline/preview')
def _(h, method, path):
    return Send('programme_lead', {'action': 'create', **residency(h).value, 'reason': REASON})


@route('POST /api/rotation-board/reference-preview')
def _(h, method, path):
    from json import dumps
    past = {**residency(h).value, 'starts_on': '2026-08-01', 'ends_on': '2026-09-01'}
    return Send('coordinator', {'file_text': dumps({'rotations': [past]}), 'reason': REASON})


# ---- The planner ----

def on(workspace, **values):
    return {'workspace_id': workspace['id'], 'expected_revision': workspace['revision'], **values}


@route('POST /api/planner/fill-options', 'POST /api/planner/staffing-suggestions')
def _(h, method, path):
    workspace, shift = draft(h, people=[])
    return Send('coordinator', on(workspace, shift_id=shift['id']))


@route('POST /api/planner/why')
def _(h, method, path):
    workspace, shift = draft(h, people=[])
    return Send('coordinator', on(workspace, shift_ids=[shift['id']]))


@route('POST /api/planner/supervisor-options')
def _(h, method, path):
    from .test_supervisor_options import DAY, body, seat, supervised
    case = supervised(h, grant={})
    return Send('coordinator', body(h, h.workspace(), case.typ, [seat(case.trainee, DAY, participation='trainee')], case.trainee))


@route('POST /api/planner/issues/replace-preview')
def _(h, method, path):
    from apps.api.services.issues import issue_key
    from .test_resolve_issues import _build_leave_rota, issues
    workspace = _build_leave_rota(h)
    return Send('coordinator', on(workspace, keys=[issue_key(row) for row in issues(h, workspace, 'UNAVAILABLE')]))


@route('POST /api/planner/preview')
def _(h, method, path):
    workspace, shift = draft(h)
    return Send('coordinator', {'kind': 'shift.action', 'expected_revision': workspace['revision'], 'payload': {
        'workspace_id': workspace['id'], 'shift_ids': [shift['id']], 'action': 'cancel', 'reason': REASON}})


@route('POST /api/planner/selection-preview')
def _(h, method, path):
    from .api_command_cases import CASES
    change = CASES['generation.apply'](h, 'generation.apply')
    return Send('coordinator', change.payload, params={'revision': change.revision})


@route('POST /api/planner/continuation-preview')
def _(h, method, path):
    from .test_generation_sequence import linked
    from .test_generation_apply_scale import completed_proposal
    object.__setattr__(h.settings, 'generation_engine', 'cp_sat')
    earlier, later = linked(h)
    shift, = h.detail(earlier)['shifts']
    job = completed_proposal(h, earlier, [{'shift_id': shift['id'], 'participant': {
        'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}}])
    earlier, later = (h.detail(row)['workspace'] for row in (earlier, later))
    return Send('coordinator', {'proposal': {'workspace_id': earlier['id'], 'job_id': job['id'], 'reason': REASON},
        'earlier_revision': earlier['revision'], 'later_workspace_id': later['id'], 'later_revision': later['revision']})


@route('POST /api/fairness/preview')
def _(h, method, path):
    return Send('coordinator', {'workspace_id': h.workspace()['id'], 'definition': {'severity': 'advisory',
        'rule': {'kind': 'balance_goal', 'metric': 'duties', 'period': 'month'}}})


@route('POST /api/schedule/continuity/download', 'POST /api/schedule/continuity/preview')
def _(h, method, path):
    from .test_schedule_export import published_source
    from .unit_seed import fast_publish, fast_shift, fast_workspace
    published = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])
    source = published_source(h, published['publication_id'])
    if path == s.CONTINUITY_DOWNLOAD_PATH:
        return Send('coordinator', source)
    download = h.client('coordinator').post(s.CONTINUITY_DOWNLOAD_PATH, json=source)
    assert download.status_code == 200, download.text
    return Send('coordinator', options={'files': {'file': ('rota.xlsx', download.content)}})


@route('POST /api/schedule/export')
def _(h, method, path):
    workspace, _ = draft(h)
    return Send('coordinator', {'source': {'kind': 'draft', 'id': workspace['id'], 'revision': workspace['revision']}, 'format': 'xlsx'})


@route('POST /api/workspaces/{workspace_id}/reconcile-closures')
def _(h, method, path):
    workspace = closable(h)
    return Send('coordinator', params={'expected_revision': workspace['revision']}, path={'workspace_id': workspace['id']})


@route('POST /api/workspaces/{workspace_id}/lead-context')
def _(h, method, path):
    workspace, shift = draft(h)
    return Send('coordinator', {'shift': {'assignment_type_id': h.seed['type'], 'location_id': h.seed['locations'][0],
        'start': shift['start'], 'end': shift['end'], 'service_ids': [h.seed['services'][0]],
        'participants': [{'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}]}},
        path={'workspace_id': workspace['id']})


@route('POST /api/workspaces/{workspace_id}/readiness',
       'POST /api/workspaces/{workspace_id}/observations/{observation_id}/evidence')
def _(h, method, path):
    workspace, _ = draft(h, people=[])
    where = {'workspace_id': workspace['id']}
    if path.endswith('evidence'):
        where['observation_id'] = h.get('coordinator', f"/api/workspaces/{workspace['id']}/summary")['observations'][0]['id']
    return Send('coordinator', {'expected_fingerprint': h.detail(workspace)['current_fingerprint']}, path=where)


@route('POST /api/workspaces/{workspace_id}/adjustment-effect')
def _(h, method, path):
    workspace, _ = draft(h)
    policy = h.policy({'kind': 'max_duties', 'maximum': 0, 'window': 'week'}, severity='advisory')
    return Send('coordinator', {'expected_revision': workspace['revision'], 'adjustment': {'policy_id': policy['id'],
        'mode': 'off', 'reason': REASON}}, path={'workspace_id': workspace['id']})


# ---- Rules ----

@route('POST /api/policies/check')
def _(h, method, path):
    return Send('coordinator', {'definition': {'rule': {'kind': 'min_rest', 'hours': 11},
                                               'scope': {'service_ids': [h.seed['services'][0]]}}})


@route('POST /api/policies/{policy_id}/review')
def _(h, method, path):
    return Send('coordinator', {'replaces_ids': []}, path={'policy_id': proposal(h)['id']})


@route('POST /api/policies/{policy_id}/relax')
def _(h, method, path):
    from .test_be5_governance import binding_fixture
    line, policy, workspace = binding_fixture(h)
    return Send('coordinator', {'workspace_id': workspace['id'], 'person_id': h.seed['people'][0], 'binding_line_id': line['id'],
                                'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, path={'policy_id': policy['id']})


@route('POST /api/policies/{policy_id}/promote-adjustment')
def _(h, method, path):
    from .test_rule_catalogue_api import approve, line, propose
    policy = approve(h, propose(h, 'duties_per_week', [line(numbers={'max': {'value': 6}})])['record'])
    workspace, _ = draft(h)
    workspace = h.command('coordinator', 'workspace.rule_adjust', {'policy_id': policy['id'], 'number': 'max', 'mode': 'set',
        'line_id': policy['definition']['rule']['lines'][0]['id'], 'amount': 4, 'reason': REASON}, workspace['id'],
        workspace['revision'])['workspace']
    return Send('coordinator', {'workspace_id': workspace['id'],
        'adjustment_id': h.detail(workspace)['workspace']['rule_adjustments'][0]['id']}, path={'policy_id': policy['id']})


@route('POST /api/rules/catalogue/{catalogue_id}/check', 'POST /api/rules/catalogue/{catalogue_id}/effect')
def _(h, method, path):
    person = {'conditions': [{'field': 'person_ids', 'values': [h.seed['people'][0]]}]}
    line = {**catalogue_rule(h)['lines'][0], 'who': person}
    if path.endswith('check'):
        return Send('coordinator', {'lines': [line]}, path={'catalogue_id': 'duties_per_period'})
    return Send('coordinator', {'catalogue_version': 2, 'line': {**line, 'numbers': {'max': {'value': 1, 'level': 'mandatory'}}}},
                path={'catalogue_id': 'workload_limit'})


@route('POST /api/schedule/continuity/stage')
def _(h, method, path):
    from .test_continuity_api import download, edited, preview
    from .test_schedule_export import published_source
    from .unit_seed import fast_publish, fast_shift, fast_workspace
    pub = fast_publish(h, fast_shift(h, fast_workspace(h))['workspace'])['publication_id']
    data = edited(download(h, published_source(h, pub)), I2='Absent')
    selection = s.ContinuitySelection(fingerprint=preview(h, data)['fingerprint'],
                                      rows=[s.ContinuityChoice(row=2, decision='sick')])
    return Send('coordinator', options={'files': {'file': ('rota.xlsx', data)},
                                        'data': {'selection': selection.model_dump_json()}})


# ---- Score imports: the multipart form of score_import.upload and score_import.add_files ----

@route('POST /api/score-imports', 'POST /api/score-imports/{import_id}/sources')
def _(h, method, path):
    from .test_score_check_frontend_api import upload
    scoring(h)
    rows = (b'Group,Residents\nPerson,Date,Code,Clinic,Start,End\n'
            b'Staff 01(test),2026-10-05,Clinical review session,Continuity clinic,08:00,12:00\n')
    options = {'files': [('files', ('residents.csv', rows, 'text/csv'))]}
    if not path.endswith('sources'):
        return Send('coordinator', options=options)
    value = upload(h)
    return Send('coordinator', options={**options, 'data': {'revision': str(value['revision'])}}, path={'import_id': value['id']})

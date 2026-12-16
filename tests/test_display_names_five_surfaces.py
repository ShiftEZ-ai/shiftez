"""Display names and linked person identifiers across Home, Recent changes, Audit, Feedback and Requests details."""
from datetime import date, timedelta
import uuid

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import audit_log, home
from packages.contracts import schemas as s
from packages.domain.time import now as clock_now
from .governance_support import identity


def _set_handle_and_link(h, role, handle, person_id):
    """Point a seeded or helper identity at a login-handle display name and a linked person record."""
    with transaction(h.app.state.engine, write=True) as db:
        ident = db.get(m.Identity, h.seed['identities'][role])
        ident.display_name = handle
        ident.person_id = person_id


def test_home_and_recent_changes_use_linked_display_names_and_person_ids(h):
    person_one, person_two, _ = h.seed['people']
    identity(h, 'linked_coord', ['coordinator'], person_one)
    identity(h, 'linked_approver', ['approver'], person_two)
    _set_handle_and_link(h, 'linked_coord', 'raw_coord_handle', person_one)
    _set_handle_and_link(h, 'linked_approver', 'raw_approver_handle', person_two)

    # Rule proposal by linked coordinator -> Home rules attention and Recent changes.
    h.command('linked_coord', 'policy.create', {
        'name': 'Display name coverage rule', 'owner': 'Test owner', 'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'},
    })
    # Submitted request -> Home requests attention sample carries person_id.
    day = (clock_now().date() + timedelta(days=10)).isoformat()
    next_day = (clock_now().date() + timedelta(days=11)).isoformat()
    h.command('staff', 'request.create', {
        'person_id': person_one, 'kind': 'leave',
        'start': f'{day}T00:00:00+02:00', 'end': f'{next_day}T00:00:00+02:00',
        'private_reason': 'Synthetic leave request',
    })
    # Returned rota by linked approver -> Home returned attention carries display name and by_person_id.
    workspace = h.shift(h.workspace('Returned display rota'))['workspace']
    workspace = h.lifecycle(workspace, 'submit')['workspace']
    h.command('linked_approver', 'workspace.reopen', {'reason': 'Needs clinic balance'},
              workspace['id'], workspace['revision'])

    approver_home = h.get('approver', '/api/home')
    approver_attention = {item['key']: item for item in approver_home['attention']}
    rule_sample = approver_attention['rules']['sample'][0]
    assert rule_sample['by'] == 'Staff 01(test)'
    assert rule_sample['by_person_id'] == person_one
    assert 'raw_coord_handle' not in str(rule_sample)

    req_sample = approver_attention['requests']['sample'][0]
    assert req_sample['person'] == 'Staff 01(test)'
    assert req_sample['person_id'] == person_one

    coord_home = h.get('coordinator', '/api/home')
    coord_attention = {item['key']: item for item in coord_home['attention']}
    returned_sample = coord_attention['returned']['sample'][0]
    assert returned_sample['by'] == 'Staff 02(test)'
    assert returned_sample['by_person_id'] == person_two
    assert 'raw_approver_handle' not in str(returned_sample)

    # Recent changes on Home for auditor must show linked display names and actor_person_id.
    auditor_home = h.get('auditor', '/api/home')
    recent_by_action = {}
    for row in auditor_home['recent_changes']:
        recent_by_action.setdefault(row['action'], []).append(row)
    policy_event = next(r for r in recent_by_action['policy.create'] if r['actor_id'] == h.seed['identities']['linked_coord'])
    assert policy_event['actor_display_name'] == 'Staff 01(test)'
    assert policy_event['actor_person_id'] == person_one
    reopen_event = next(r for r in recent_by_action['workspace.reopen'] if r['actor_id'] == h.seed['identities']['linked_approver'])
    assert reopen_event['actor_display_name'] == 'Staff 02(test)'
    assert reopen_event['actor_person_id'] == person_two

    # Unlinked actor stays plain display_name with actor_person_id = None.
    submit_event = next(r for r in recent_by_action['workspace.submit'] if r['actor_id'] == h.seed['identities']['coordinator'])
    assert submit_event['actor_display_name'] == 'Coordinator · Demo'
    assert submit_event['actor_person_id'] is None


def test_home_swaps_and_scheduling_facts_carry_linked_person_references(h):
    person_one, person_two, _ = h.seed['people']
    identity(h, 'fact_proposer', ['coordinator'], person_two)
    _set_handle_and_link(h, 'fact_proposer', 'raw_fact_handle', person_two)
    identity(h, 'swap_colleague', ['staff'], person_two)

    # Swap offer -> Home my_swaps sample carries both proposer_id and recipient_id.
    day = clock_now().date() + timedelta(days=14)
    workspace = h.workspace('Swap display rota', day.isoformat(), (day + timedelta(days=7)).isoformat())
    workspace = h.shift(workspace, f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00', people=[person_one])['workspace']
    workspace = h.shift(workspace, f'{day + timedelta(days=1)}T08:00:00+02:00',
                        f'{day + timedelta(days=1)}T12:00:00+02:00', people=[person_two])['workspace']
    publication_id = h.publish(workspace)['publication_id']
    duty = h.get('staff', '/api/swaps/options')['assignments'][0]
    h.command('staff', 'swap.offer', {
        'publication_id': publication_id, 'assignment_id': duty['assignment_id'],
        'recipient_person_id': person_two, 'expires_at': (clock_now() + timedelta(hours=6)).isoformat(),
        'reason': 'Synthetic swap offer',
    })
    colleague_home = h.get('swap_colleague', '/api/home')
    swap_item = next(i for i in colleague_home['attention'] if i['key'] == 'my_swaps')
    sample = swap_item['sample'][0]
    assert sample['proposer'] == 'Staff 01(test)' and sample['proposer_id'] == person_one
    assert sample['recipient'] == 'Staff 02(test)' and sample['recipient_id'] == person_two

    # Scheduling fact proposed by linked coordinator -> Home and Requests approval item use linked Person display name.
    from .test_scheduling_facts_api import workload
    created_fact = h.command('fact_proposer', 'person.workload.propose', workload(h, person_id=person_one))['fact']
    approver_home = h.get('approver', '/api/home')
    fact_item = next(i for i in approver_home['attention'] if i['key'] == 'scheduling_facts')
    fact_sample = fact_item['sample'][0]
    assert fact_sample['proposer_name'] == 'Staff 02(test)'
    assert fact_sample['proposer_person_id'] == person_two
    assert 'raw_fact_handle' not in str(fact_sample)

    detail = h.get('approver', '/api/requests/all?id=' + created_fact['id'])
    s.RequestListDetail.model_validate(detail)
    assert detail['item']['proposer_name'] == 'Staff 02(test)'
    assert detail['item']['proposer_person_id'] == person_two
    assert detail['history'][0]['actor'] == 'Staff 02(test)'
    assert detail['history'][0]['actor_person_id'] == person_two


def test_audit_raw_folded_people_search_and_csv_use_linked_display_names(h):
    person_one = h.seed['people'][0]
    identity(h, 'audit_actor', ['coordinator'], person_one)
    _set_handle_and_link(h, 'audit_actor', 'raw_audit_handle', person_one)
    h.command('audit_actor', 'policy.create', {
        'name': 'Audit display rule', 'owner': 'Test owner', 'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 4}, 'scope': {}, 'severity': 'mandatory'},
    })

    raw = h.get('auditor', '/api/audit?action=policy')
    s.AuditPage.model_validate(raw)
    event = next(e for e in raw['events'] if e['actor_id'] == h.seed['identities']['audit_actor'])
    assert event['actor_display_name'] == 'Staff 01(test)'
    assert event['actor_person_id'] == person_one

    folded = h.get('auditor', '/api/audit?action=policy&fold=true')
    s.AuditPage.model_validate(folded)
    folded_event = next(e for e in folded['events'] if e['actor_id'] == h.seed['identities']['audit_actor'])
    assert folded_event['actor_display_name'] == 'Staff 01(test)'
    assert folded_event['actor_person_id'] == person_one

    person_filter_entry = next(p for p in raw['people'] if p['id'] == h.seed['identities']['audit_actor'])
    assert person_filter_entry['display_name'] == 'Staff 01(test)'
    assert person_filter_entry['person_id'] == person_one

    searched = h.get('auditor', '/api/audit?action=policy&q=Staff+01%28test%29')
    assert any(e['id'] == event['id'] for e in searched['events'])

    csv_text = h.client('auditor').get('/api/audit.csv?action=policy').text
    assert 'Staff 01(test)' in csv_text
    assert 'raw_audit_handle' not in csv_text

    # Unlinked coordinator stays non-linked.
    h.command('coordinator', 'policy.create', {
        'name': 'Unlinked audit rule', 'owner': 'Test owner', 'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 5}, 'scope': {}, 'severity': 'mandatory'},
    })
    raw_after = h.get('auditor', '/api/audit?action=policy&people=false')
    unlinked_event = next(e for e in raw_after['events'] if e['actor_id'] == h.seed['identities']['coordinator'])
    assert unlinked_event['actor_display_name'] == 'Coordinator · Demo'
    assert unlinked_event['actor_person_id'] is None

    # account.invite subject_detail never substitutes login username when display_name is absent.
    with transaction(h.app.state.engine) as db:
        detail = audit_log.subject_detail(db, 'account.invite', {
            'identity': {'id': str(uuid.uuid4()), 'username': 'never_show_handle', 'display_name': ''},
        }, department_id=h.seed['department_id'])
    assert 'never_show_handle' not in detail['target_label']


def test_feedback_exposes_linked_display_name_and_person_id_without_breaking_unlinked(h):
    person_one = h.seed['people'][0]
    _set_handle_and_link(h, 'staff', 'raw_staff_handle', person_one)

    for role in ('staff', 'admin'):
        response = h.client(role).post(
            '/api/feedback',
            json={'kind': 'question', 'message': f'Synthetic report by {role}', 'route': '#home'},
            headers={'idempotency-key': str(uuid.uuid4())},
        )
        assert response.status_code == 200, response.text

    listed = h.get('operator', '/api/feedback')
    s.FeedbackList.model_validate(listed)
    by_identity = {row['reporter_identity_id']: row for row in listed['rows']}

    staff_row = by_identity[h.seed['identities']['staff']]
    assert staff_row['reporter_person_id'] == person_one
    assert staff_row['reporter_display_name'] == 'Staff 01(test)'
    staff_detail = h.get('operator', '/api/feedback/' + staff_row['id'])
    s.FeedbackRow.model_validate(staff_detail)
    assert staff_detail['reporter_person_id'] == person_one
    assert staff_detail['reporter_display_name'] == 'Staff 01(test)'

    admin_row = by_identity[h.seed['identities']['admin']]
    assert admin_row['reporter_person_id'] is None
    assert admin_row['reporter_display_name'] == 'Admin · Demo'


def test_requests_details_history_resolves_linked_actors_and_keeps_unlinked_safe(h):
    person_one, person_two, _ = h.seed['people']
    _set_handle_and_link(h, 'staff', 'raw_requester_handle', person_one)
    identity(h, 'linked_decider', ['approver'], person_two)
    _set_handle_and_link(h, 'linked_decider', 'raw_decider_handle', person_two)

    day = (clock_now().date() + timedelta(days=12)).isoformat()
    next_day = (clock_now().date() + timedelta(days=13)).isoformat()
    req = h.command('staff', 'request.create', {
        'person_id': person_one, 'kind': 'leave',
        'start': f'{day}T00:00:00+02:00', 'end': f'{next_day}T00:00:00+02:00',
        'private_reason': 'Synthetic leave',
    })['record']
    h.command('linked_decider', 'request.decide', {'decision': 'approve', 'reason': 'Approved cleanly'},
              req['id'], req['revision'])

    detail = h.get('coordinator', '/api/requests/all?id=' + req['id'])
    s.RequestListDetail.model_validate(detail)
    by_action = {entry['action']: entry for entry in detail['history']}
    assert by_action['created']['actor'] == 'Staff 01(test)'
    assert by_action['created']['actor_person_id'] == person_one
    assert by_action['request.decide']['actor'] == 'Staff 02(test)'
    assert by_action['request.decide']['actor_person_id'] == person_two
    assert 'raw_requester_handle' not in str(detail['history'])
    assert 'raw_decider_handle' not in str(detail['history'])

    # Decision by unlinked approver keeps actor_person_id = None.
    req2 = h.command('staff', 'request.create', {
        'person_id': person_one, 'kind': 'meeting',
        'start': f'{day}T10:00:00+02:00', 'end': f'{day}T11:00:00+02:00',
        'private_reason': 'Synthetic meeting',
    })['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Approved by unlinked'},
              req2['id'], req2['revision'])
    detail2 = h.get('coordinator', '/api/requests/all?id=' + req2['id'])
    decided = next(e for e in detail2['history'] if e['action'] == 'request.decide')
    assert decided['actor'] == 'Approver · Demo'
    assert decided['actor_person_id'] is None


def test_cross_organisation_linked_person_is_never_disclosed_on_any_surface(h):
    with transaction(h.app.state.engine, write=True) as db:
        foreign_org = m.Organisation(name='Foreign Organisation', timezone='UTC', week_start=0)
        db.add(foreign_org)
        db.flush()
        foreign_person = m.Person(organisation_id=foreign_org.id, display_name='Foreign Secret Clinician')
        db.add(foreign_person)
        db.flush()
        foreign_person_id = foreign_person.id

    identity(h, 'cross_org_actor', ['coordinator', 'approver', 'staff'], None)
    _set_handle_and_link(h, 'cross_org_actor', 'Local Account Label', foreign_person_id)

    h.command('cross_org_actor', 'policy.create', {
        'name': 'Cross org guard rule', 'owner': 'Test owner', 'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {'rule': {'kind': 'maximum_participants', 'maximum': 3}, 'scope': {}, 'severity': 'mandatory'},
    })
    response = h.client('cross_org_actor').post(
        '/api/feedback',
        json={'kind': 'question', 'message': 'Cross org feedback guard', 'route': '#home'},
        headers={'idempotency-key': str(uuid.uuid4())},
    )
    assert response.status_code == 200, response.text
    report_id = response.json()['id']

    day = (clock_now().date() + timedelta(days=15)).isoformat()
    next_day = (clock_now().date() + timedelta(days=16)).isoformat()
    req = h.command('staff', 'request.create', {
        'person_id': h.seed['people'][0], 'kind': 'leave',
        'start': f'{day}T00:00:00+02:00', 'end': f'{next_day}T00:00:00+02:00',
        'private_reason': 'Synthetic leave',
    })['record']
    h.command('cross_org_actor', 'request.decide', {'decision': 'approve', 'reason': 'Cross org check'},
              req['id'], req['revision'])

    home._HOME_CACHE.clear()
    approver_home = h.get('approver', '/api/home')
    auditor_home = h.get('auditor', '/api/home')
    audit_page = h.get('auditor', '/api/audit?action=policy')
    fb_detail = h.get('operator', '/api/feedback/' + report_id)
    req_detail = h.get('coordinator', '/api/requests/all?id=' + req['id'])

    for payload in (approver_home, auditor_home, audit_page, fb_detail, req_detail):
        text = str(payload)
        assert 'Foreign Secret Clinician' not in text
        assert foreign_person_id not in text

    assert fb_detail['reporter_person_id'] is None
    assert fb_detail['reporter_display_name'] == 'Local Account Label'
    audit_event = next(e for e in audit_page['events'] if e['actor_id'] == h.seed['identities']['cross_org_actor'])
    assert audit_event['actor_person_id'] is None
    assert audit_event['actor_display_name'] == 'Local Account Label'
    decided = next(e for e in req_detail['history'] if e['action'] == 'request.decide')
    assert decided['actor_person_id'] is None
    assert decided['actor'] == 'Local Account Label'

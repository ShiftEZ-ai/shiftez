"""Leave wording follows the department's setting everywhere: every answer that lists absences uses the words the
department chose, and those who record leave or decide on it keep the kind of absence."""
import json
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from starlette.requests import Request

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services.leave_disclosure import disclose_leave, general_leave_wording, overlap_labels, with_leave_wording
from packages.contracts import schemas as s
from packages.domain.request_leave_provenance import UNAVAILABLE_SAFE_MESSAGE, UNRESOLVED_SAFE_MESSAGE
from .governance_support import identity
from .test_api_get_role_privacy_sweep import GET_EXPECTATIONS
from .test_leave_disclosure import setting

BOTH = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
FACT = 'duties_during_approved_leave'
KINDS = {'approved_leave', 'recorded_leave', 'off_duty'}
DECIDERS, READERS = ('coordinator', 'approver', 'admin'), ('programme_lead', 'auditor')
PERIOD = {'start': '2026-10-04', 'end': '2026-10-25'}
SPAN = {'start': '2026-10-04T00:00:00+02:00', 'end': '2026-10-25T00:00:00+02:00'}
NOTE = 'Synthetic private note'


# Routes the test of every answer leaves out, as they list no absences: a stream and the contracts, a person's own account,
# or a record this world does not have. A new route is read, or is named here on purpose.
NOT_READ = {
    '/api/events', '/api/openapi.json', '/api/contracts', '/api/people/{person_id}/accounts', '/api/people/{person_id}/agent-grants',
    '/api/people/{person_id}/auth-activity', '/api/people/{person_id}/contacts/history', '/api/people/{person_id}/sessions',
    '/api/requests/{request_id}/leave-balances', '/api/catalogues/{kind}/{object_id}/history', '/api/exceptions/{exception_id}/approval',
    '/api/feedback/{report_id}', '/api/feedback/{report_id}/screenshot', '/api/programme-calendar-entries/{entry_id}/protections',
    '/api/rules/catalogue/conversions/{conversion_id}', '/api/rules/catalogue/{catalogue_id}/detail',
    '/api/rules/catalogue/{catalogue_id}/history', '/api/scheduling-facts/{fact_id}',
}


def kinds_named(value, at=''):
    """Where an answer names the kind of an absence."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key == 'leave_shift_ids':
                yield at + '.' + key
            yield from kinds_named(child, at + '.' + key)
    elif isinstance(value, list):
        for child in value:
            yield from kinds_named(child, at + '[]')
    elif isinstance(value, str) and (value in KINDS | {FACT} or 'during approved leave' in value.lower() or NOTE in value):
        yield at


def duty(h, w, day, person, **extra):
    span = {'start': f'2026-10-{day}T08:00:00+02:00', 'end': f'2026-10-{day}T12:00:00+02:00'}
    return h.command('coordinator', 'shift.create', {'workspace_id': w['id'], 'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]], **span,
        'participants': [{'person_id': person, **span}], **extra}, revision=w['revision'])['workspace']


@pytest.fixture
def world(h):
    """Three people on duty and away: approved leave, leave a coordinator recorded, and a day off. A draft, a submitted
    rota, a published rota and a waiting change all keep a check that was stored before the setting changes."""
    for role in READERS:
        if role not in h.seed['identities']:
            identity(h, role, [role])
    people = h.seed['people'][:3]
    h.policy({'kind': 'block_quota', 'starts_on': '2026-10-11', 'ends_on': '2026-10-18', 'metric': 'duties',
              'comparison': 'minimum', 'amount': 3}, {'person_id': people[0]})
    draft = h.workspace('Synthetic draft', '2026-10-11', '2026-10-18')
    for day, person in enumerate(people):
        draft = duty(h, draft, 12 + day, person)
    request = h.command('staff', 'request.create', {'kind': 'leave', 'person_id': people[0], **SPAN, 'private_reason': NOTE})['record']
    h.command('approver', 'request.decide', {'decision': 'approve', 'reason': 'Synthetic decision'}, request['id'], request['revision'])
    # On duty all the same, with a reason: the conflict stays in the check that is submitted and published.
    kept = {'override_reason': 'Synthetic cover is arranged'}
    published = duty(h, h.workspace('Synthetic published', '2026-10-04', '2026-10-11'), '05', people[0], **kept)
    published = duty(h, published, '06', people[0], **kept)
    publication = h.publish(published)['publication_id']
    # The change moves one of their two duties, so the change lists the other one.
    shift = next(row for row in h.detail(published)['shifts'] if row['start'].startswith('2026-10-06'))
    h.command('coordinator', 'publication.change', {'kind': 'replace', 'shift_id': shift['id'],
        'assignment_id': shift['participants'][0]['id'], 'person_id': people[2], 'reason': 'Synthetic change'}, target=publication)
    submitted = duty(h, h.workspace('Synthetic submitted', '2026-10-18', '2026-10-25'), 19, people[0], **kept)
    submitted = h.lifecycle(submitted, 'submit')['workspace']
    for person, kind in zip(people[1:], ('recorded_leave', 'off_duty')):
        h.command('coordinator', 'availability.record', {'person_id': person, 'kind': kind, **SPAN, 'private_reason': NOTE})
    draft = h.lifecycle(h.detail(draft)['workspace'], 'validate')['workspace']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).score_check_enabled = True
        db.get(m.Workspace, submitted['id']).origin = 'import'
        checked = db.get(m.Workspace, draft['id'])
        comparison = m.BenchmarkResult(department_id=checked.department_id, starts_on=checked.starts_on, ends_on=checked.ends_on,
            created_by=h.seed['identities']['coordinator'], workspace_ids=[checked.id],
            report={'rotas': [{'workspace_id': checked.id, 'findings': checked.validation['findings']}]})
        db.add(comparison)
        db.flush()
        comparison = comparison.id
        audit_event_id = db.scalar(select(m.AuditEvent.id).where(m.AuditEvent.department_id == h.seed['department_id']).order_by(m.AuditEvent.seq))
    return SimpleNamespace(people=people, publication=publication, draft=draft['id'], submitted=submitted['id'],
                           issued=published['id'], request=request['id'], shift=h.detail(draft)['shifts'][0]['id'],
                           comparison=comparison, audit_event_id=audit_event_id)


def table(world):
    """The answers that word absences."""
    draft = f'/api/workspaces/{world.draft}'
    return {
        'rota': (draft, {}), 'review': (draft + '/review', {}), 'parts': (draft + '/parts', {**PERIOD, 'part': 'validation'}),
        'fix list': (draft + '/fix-list', {}), 'short fix list': (draft + '/fix-list', {'view': 'lean'}),
        'summary': (draft + '/summary', {}), 'causes': (draft + '/summary', {'view': 'causes'}),
        'submitted rota': (f'/api/workspaces/{world.submitted}', {}),
        'coverage': (f'/api/publications/{world.publication}/coverage', {}),
        'published rota': (f'/api/publications/{world.publication}', {}),
        'waiting changes': (f'/api/publications/{world.publication}/pending-changes', {}),
        'schedule': ('/api/schedule/sessions', {'start': PERIOD['start'], 'end': '2026-10-11'}),
        'comparisons': ('/api/benchmarks', {}), 'comparison': (f'/api/benchmarks/{world.comparison}', {}),
        'timeline': ('/api/timeline', PERIOD), 'one line': ('/api/timeline', {**PERIOD, 'bucket': 'day'}),
        'person timeline': (f'/api/people/{world.people[0]}/timeline', PERIOD),
    }


def read(h, role, path, params):
    response = h.client(role).get(path, params=params)
    assert response.status_code == 200, (role, path, response.text)
    return response.json()


@BOTH
def test_each_answer_words_leave_as_the_setting_allows_for_each_role(h, world):
    answers = table(world)
    shown = {}
    for mode in ('details', 'type', 'none'):
        setting(h, mode)
        for role in (*DECIDERS, *READERS):
            for name, (path, params) in answers.items():
                if role == 'programme_lead' and name in ('coverage', 'published rota'):
                    assert h.client(role).get(path).status_code == 403
                    continue
                answer = read(h, role, path, params)
                shown[mode, role, name] = {place for place in kinds_named(answer) if not place.endswith(('.note', '.label'))}
                if role == 'programme_lead' or mode == 'none' and role in READERS:
                    assert not set(kinds_named(answer)), (role, name)
                    if name == 'one line':
                        assert 'approved' not in {segment.get('status') for person in answer['people'] for segment in person['segments']}
                if name in ('fix list', 'short fix list'):
                    general = role == 'programme_lead' or mode == 'none' and role in READERS
                    away = {person: [(cause['sentence'], cause['action']['kind'], [fix['kind'] for fix in cause['fixes']])
                                     for cause in answer['causes'] if person in cause['person_ids']] for person in world.people}
                    approved, *others = away.values()
                    if general:
                        # Every absence reads the same.
                        assert others and all(row == approved == [('Duties while on leave or away', 'choose_cover', ['choose_cover'])]
                                              for row in others)
                    else:
                        assert approved[0][:2] == ('Duties during approved leave', 'choose_cover')
                        assert not any('leave' in row[0].lower() for rows in others for row in rows)
    # Those who decide on leave keep the kind in every setting, and so does everyone while the setting shows leave.
    for (mode, role, name), places in shown.items():
        if mode != 'none' or role in DECIDERS:
            assert places == shown['details', role, name], (mode, role, name)
        if role == 'approver' and name not in ('one line', 'causes'):
            assert places, name
        if role == 'approver' and name == 'waiting changes':
            assert any(place.startswith('.changes[].findings[]') for place in places)


@BOTH
def test_every_answer_uses_the_general_words_when_the_department_chooses_them(h, world):
    setting(h, 'none')
    from apps.api import main
    kept, main.asset_url = main.asset_url, lambda *_: '/assets/print.css'
    found, read_at, expected = {}, set(), set()
    more = {'/api/benchmark': {'workspace': world.submitted}, '/api/fairness/sessions': {'person_id': world.people[0]},
            '/api/policies/applies': {'person_id': world.people[0]},
            '/api/search/references': {'collection': 'people', 'kind': 'people', 'q': 'Staff'},
            '/api/reports/{publication_id}': {'format': 'print', 'on': '2026-10-05', 'layout': 'week'},
            '/api/bulk/rows': {'query': json.dumps({'selection': {'collection': 'people'}, 'limit': 1})}}
    try:
        for role in READERS:
            # A programme lead reads the general words in every setting, so theirs is read at the most open one.
            setting(h, 'details' if role == 'programme_lead' else 'none')
            client = h.client(role)
            for route, spec in GET_EXPECTATIONS.items():
                if spec.expected_status(role) != 200 or route in NOT_READ:
                    continue
                expected.add((role, route))
                for workspace in (world.draft, world.submitted, world.issued) if '{workspace_id}' in route else (world.draft,):
                    ids = {'workspace_id': workspace, 'publication_id': world.publication, 'person_id': world.people[0],
                           'catalogue_id': 'rest_between_duties',
                           'shift_id': world.shift, 'day': '2026-10-05', 'request_id': world.request, 'result_id': world.comparison}
                    ids['event_id'] = world.audit_event_id
                    path = route.format_map(ids)
                    params = {**spec.params, **({'other_id': world.issued} if route.endswith('/compare') else {}),
                              **(PERIOD if 'start' in spec.params else {}), **more.get(route, {})}
                    response = client.get(path, params=params)
                    if response.status_code != 200:
                        continue
                    read_at.add((role, route))
                    try:
                        places = set(kinds_named(response.json()))
                    except ValueError:  # A page, a table or a calendar.
                        places = {'text'} & {'text' if word in response.text.lower() else ''
                                             for word in (*KINDS, FACT, 'during approved leave', NOTE.lower())}
                    if places:
                        found[role, route] = places
            for collection in s.BULK_COLLECTIONS:
                response = client.get('/api/bulk/rows', params={'query': json.dumps({'selection': {'collection': collection}, 'limit': 50})})
                if response.status_code == 200 and (places := set(kinds_named(response.json()))):
                    found[role, collection] = places
    finally:
        main.asset_url = kept
    assert expected - read_at == set()
    assert found == {}


@BOTH
def test_questions_about_a_rota_word_leave_neutrally_and_planning_tools_stay_with_the_coordinator(h, world):
    setting(h, 'none')
    draft = f'/api/workspaces/{world.draft}'
    detail = h.detail(world.draft)
    planning = {'expected_fingerprint': detail['current_fingerprint']}
    observations = h.get('coordinator', draft + '/summary')['observations']
    job = h.command('coordinator', 'job.create', {'kind': 'generation', 'workspace_id': world.draft},
                    revision=detail['workspace']['revision'])['job']
    for role in READERS:
        client = h.client(role)
        questions = [
            (draft + '/readiness', planning),
            *((draft + f"/observations/{row['id']}/evidence", planning) for row in observations),
            *(('/api/planner/why', {'workspace_id': world.draft, 'expected_revision': detail['workspace']['revision'],
                                    'shift_ids': [shift['id']]}) for shift in detail['shifts']),
        ]
        for path, body in questions:
            answer = client.post(path, json=body)
            assert answer.status_code == 200, (role, path, answer.text)
            assert not set(kinds_named(answer.json())), (role, path)
        export = client.post(s.SCHEDULE_EXPORT_PATH, json={'source': {'kind': 'draft', 'id': world.draft,
            'revision': detail['workspace']['revision']}, 'format': 'csv', 'grouping': 'day', 'include_findings': True})
        assert export.status_code == 200 and not any(word in export.text for word in (*KINDS, 'approved leave', NOTE))
        # Filling a place and auto-schedule results are the coordinator's: these readers get neither.
        fill = {'workspace_id': world.draft, 'expected_revision': detail['workspace']['revision'], 'shift_id': world.shift}
        assert client.post('/api/planner/fill-options', json=fill).status_code == 403
        for path in (f"/api/jobs/{job['id']}", f"/api/jobs/{job['id']}/evidence"):
            assert client.get(path).status_code == 403, (role, path)


@BOTH
def test_a_programme_lead_still_reads_the_requests_they_decide(h, world):
    with transaction(h.app.state.engine, write=True) as db:
        programme = m.Programme(department_id=h.seed['department_id'], name='Synthetic programme', starts_on=date(2020, 1, 1),
                                owner_identity_id=h.seed['identities']['programme_lead'])
        db.add(programme)
        db.flush()
        db.add(m.ProgrammeMembership(department_id=h.seed['department_id'], programme_id=programme.id, person_id=world.people[0],
                                     starts_on=date(2020, 1, 1), ends_on=date(2030, 1, 1)))
    for mode in ('none', 'type', 'details'):
        setting(h, mode)
        assert [(row['person_id'], row['kind'], row['private_reason']) for row in h.get('programme_lead', '/api/requests')['requests']] == [
            (world.people[0], 'leave', NOTE)]
        assert h.get('programme_lead', '/api/requests/all', status=200)['total'] == 1
        # The rota itself says only that somebody is away, in every setting.
        assert FACT not in json.dumps(h.get('programme_lead', f'/api/workspaces/{world.draft}/fix-list'))


def test_live_updates_follow_the_setting_for_each_reader(h):
    for role in READERS:
        if role not in h.seed['identities']:
            identity(h, role, [role])
    cause = {'id': 'cause', 'sentence': 'Duties during approved leave', 'action': {'kind': 'choose_cover', 'scope': {'classification': FACT}}}
    change = {'scope': 'workspace', 'id': h.workspace()['id'], 'shared': True, 'fix_list_delta': {'new': [], 'cleared': [], 'causes': [cause]},
              'delta': {'findings': {'items': [{'code': 'UNAVAILABLE', 'classification': FACT, 'leave_shift_ids': ['duty'],
                                                'detail': {'classification': FACT, 'leave_shift_ids': ['duty']}}]}}}
    change['fix_list_delta']['lean_patch'] = {'causes': [cause], 'patches': {}, 'rows': [['cause', 'hash']]}
    pulse_state = next(cell.cell_contents for route in h.app.routes if route.path == '/api/pulse'
                       for cell in route.endpoint.__closure__ if getattr(cell.cell_contents, '__name__', '') == 'pulse_state')
    bare = {key: value for key, value in change.items() if key != 'shared'}
    before = deepcopy(change)
    for mode in ('details', 'type', 'none'):
        setting(h, mode)
        for role in (*DECIDERS, *READERS):
            request = h.client(role).build_request('GET', '/api/pulse')
            scope = {'type': 'http', 'method': 'GET', 'path': '/api/pulse', 'query_string': b'', 'app': h.app, 'state': {},
                     'headers': [(key.lower(), value) for key, value in request.headers.raw]}
            [sent], [plain] = (pulse_state(Request(scope), changes=[row])['changes'] for row in (change, bare))
            assert sent.keys() == {'scope', 'id', 'delta', 'fix_list_delta'} and change == before
            disclosed = role in DECIDERS or role == 'auditor' and mode != 'none'
            assert bool(set(kinds_named(sent))) == disclosed, (mode, role)
            assert ('lean_patch' in sent['fix_list_delta']) == disclosed
            if role == 'coordinator' and mode == 'details':
                legacy = {**scope, 'headers': [(k, v) for k, v in scope['headers']
                                               if k != s.FIX_LIST_WIRE[0].lower().encode()]}
                assert pulse_state(Request(legacy), changes=[change])['changes'] == [
                    {'scope': 'workspace', 'id': change['id']}]
                assert change == before
            # A change that is not marked as shared carries its rota's ID only, in every setting.
            assert plain == {'scope': 'workspace', 'id': change['id']}, (mode, role)


def test_wording_reads_the_department_once_and_only_when_it_is_needed(h):
    """A rota without an absence: explaining a duty reads the department once for every role."""
    for role in READERS:
        if role not in h.seed['identities']:
            identity(h, role, [role])
    rota = h.shift(h.workspace('Synthetic rota'), people=[h.seed['people'][0]])['workspace']
    duty = h.detail(rota)['shifts'][0]['id']
    statements = []
    record = lambda _connection, _cursor, statement, *_: statements.append(' '.join(statement.split()))
    read = lambda: [text for text in statements if text.startswith('SELECT departments.') and 'FROM departments WHERE departments.id = ' in text]
    for role in ('coordinator', *READERS):
        client = h.client(role)
        event.listen(h.app.state.engine, 'before_cursor_execute', record)
        try:
            statements.clear()
            answer = client.post('/api/planner/why', json={'workspace_id': rota['id'], 'expected_revision': rota['revision'], 'shift_ids': [duty]})
            assert answer.status_code == 200 and len(read()) == 1, (role, read())
        finally:
            event.remove(h.app.state.engine, 'before_cursor_execute', record)
    # Those who decide on leave, and an answer without content, need no setting at all.
    decider, reader = (SimpleNamespace(department_id='department', person_id=None, support_grant_id=None, permits=lambda *asked, role=role: role in asked)
                       for role in ('coordinator', 'auditor'))
    body = {'findings': [{'code': 'UNAVAILABLE', 'classification': FACT}]}
    assert with_leave_wording(None, decider, body) is body and with_leave_wording(None, reader, []) == []


@pytest.mark.parametrize('roles,mode,general', [
    (('programme_lead',), 'none', True), (('auditor',), 'none', True), (('auditor', 'programme_lead'), 'none', True),
    (('auditor', 'coordinator'), 'none', False), (('approver',), 'none', False),
    (('auditor',), 'type', False), (('programme_lead',), 'type', True), (('programme_lead',), 'details', True),
    (('auditor', 'programme_lead'), 'details', False),
])
def test_one_rule_chooses_the_words_and_leaves_stored_checks_as_they_are(monkeypatch, roles, mode, general):
    from apps.api.services import leave_disclosure
    department = SimpleNamespace(leave_reason_display=mode)
    monkeypatch.setattr(leave_disclosure, 'current_request_parent', lambda *_: department)
    actor = SimpleNamespace(department_id='department', organisation_id='organisation', person_id='reader',
                            support_grant_id=None, permits=lambda *asked: bool(set(asked) & set(roles)))
    stored = {'causes': [{'sentence': 'Duties during approved leave', 'action': {'scope': {'classification': FACT}},
                          'attribution': {'classification': 'shared'},
                          'evidence': [{'code': 'UNAVAILABLE', 'classification': FACT, 'leave_shift_ids': ['duty']}]}]}
    stored['findings'] = [
        {'code': 'UNAVAILABLE', 'message': UNAVAILABLE_SAFE_MESSAGE},
        {'code': 'UNAVAILABLE', 'message': UNRESOLVED_SAFE_MESSAGE},
        {'code': 'UNAVAILABLE', 'message': NOTE},
        {'code': 'TIME_OVERLAP', 'message': NOTE, 'detail': {'overlap': {'leave_shift_ids': ['duty']}}},
        {'code': 'TIME_OVERLAP', 'message': 'Rotation clash', 'detail': {'overlap': {
            'code': 'EXTERNAL_ROTATION', 'availability_id': 'rotation', 'label': 'Unavailable'}}},
    ]
    stored['fix_list_delta'] = {'lean_patch': {'patches': {'one': {'$d': {
        'sentence': 'Duties during approved leave', 'action': {'$d': {'available': True}},
    }}}}}
    before = deepcopy(stored)
    assert general_leave_wording(department, actor) is general
    for answer in (with_leave_wording(None, actor, stored), overlap_labels(None, actor, stored),
                   disclose_leave(None, actor, stored)):
        assert not set(kinds_named(answer)) if general else answer == before
        assert ('lean_patch' in answer['fix_list_delta']) is not general
        if general:
            assert [item['message'] for item in answer['findings']] == [
                UNAVAILABLE_SAFE_MESSAGE, UNRESOLVED_SAFE_MESSAGE, 'On leave or away', 'On leave or away', 'Rotation clash']
        assert answer['causes'][0]['attribution'] == {'classification': 'shared'}
    assert stored == before

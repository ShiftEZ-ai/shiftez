"""Export events record the authorised view and count without retaining exported rows."""
import csv
import io
import re
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from datetime import UTC, datetime
from email import message_from_bytes, policy

import pytest
from fastapi.testclient import TestClient

from apps.api import main, models as m
from apps.api.db import transaction
from .clock_support import freeze_clock
from .test_account_onboarding import APPLY, payload, people, reviewed
from .test_accounts import with_users_file
from .test_block_quotas import quota
from .test_email_api import notice, staff_address
from .test_events import event
from .test_export_role_format_matrix import _ensure_print_asset_url
from .test_feedback_api import submit
from .test_rate_limits import limit


pytestmark = pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
RECORD = '/api/exports/record'
METADATA = {'view_hash': 'a' * 64, 'format': 'csv', 'row_count': 3, 'truncated': False}


def event_for(h, response, collection, role, format, count, *, truncated=False):
    assert response.status_code in (200, 204), response.text
    changes = h.get('auditor', f'/api/audit?action={collection}&people=false')['events']
    [export] = [row for row in changes if row['correlation_id'] == response.headers['x-correlation-id']]
    assert export['action'] == collection + '.export'
    assert export['summary'].startswith('exported ')
    with transaction(h.app.state.engine) as db:
        event = db.get(m.AuditEvent, export['id'])
        assert (event.organisation_id, event.target_type, event.outcome) == (h.seed['organisation_id'], collection, 'success')
        assert event.request_id == export['correlation_id'] and event.trace_id and event.schema_version == 1
    assert export['actor_id'] == h.seed['identities'][role]
    assert export['department_id'] == h.seed['department_id']
    assert export['target_id'] is None and export['reason'] == 'Exported collection'
    detail = export['detail']
    assert re.fullmatch('[0-9a-f]{64}', detail['view_hash'])
    assert detail['collection'] == collection
    assert detail['format'] == format
    assert detail['row_count'] == count
    assert detail['truncated'] is truncated
    assert detail['privacy_mode'] in {'standard', 'restricted', 'client'}
    assert detail['target_scope'] in {'department', 'personal', 'private', 'team'}
    assert set(detail) == {'collection', 'view_hash', 'format', 'row_count', 'truncated', 'privacy_mode', 'target_scope'}
    return detail['view_hash']


def csv_rows(response):
    return list(csv.reader(io.StringIO(response.text)))


def test_publication_files_record_rows_and_the_used_view(h, monkeypatch):
    _ensure_print_asset_url(monkeypatch)
    quota(h)
    person = h.seed['people'][0]
    workspace = h.shift(h.workspace(), people=[person])['workspace']
    quotas = h.client('coordinator').get(f"/api/workspaces/{workspace['id']}/quotas")
    event_for(h, quotas, 'quota_report', 'coordinator', 'csv', len(csv_rows(quotas)) - 1)
    path = '/api/reports/' + h.publish(workspace)['publication_id']
    client = h.client('coordinator')

    report = client.get(path)
    assert report.status_code == 200
    assert h.get('auditor', '/api/audit?action=workload_report')['events'] == []

    csv_report = client.get(path, params={'format': 'csv'})
    count = len(csv_rows(csv_report)) - 2
    assert count == len(report.json()['rows']) > 0
    first_hash = event_for(h, csv_report, 'workload_report', 'coordinator', 'csv', count)
    grouped = client.get(path, params={'format': 'csv', 'grouping': 'week'})
    assert event_for(h, grouped, 'workload_report', 'coordinator', 'csv', len(csv_rows(grouped)) - 2) != first_hash
    assert event_for(h, client.get(path, params={'format': 'csv'}),
                     'workload_report', 'coordinator', 'csv', count) == first_hash

    quotas = client.get(path, params={'format': 'quotas'})
    assert len(csv_rows(quotas)) > 1
    event_for(h, quotas, 'quota_report', 'coordinator', 'csv', len(csv_rows(quotas)) - 1)

    assignments = client.get(path, params={'format': 'assignments'})
    assert len(csv_rows(assignments)) == 2
    event_for(h, assignments, 'publication', 'coordinator', 'csv', 1)
    printed = client.get(path, params={'format': 'print', 'layout': 'day', 'on': '2026-10-04'})
    assert 'class="duty-time"' in printed.text
    event_for(h, printed, 'publication', 'coordinator', 'html', 1)

    calendar = h.client('staff').get(path, params={'format': 'ics'})
    assert calendar.text.count('BEGIN:VEVENT') == 1
    event_for(h, calendar, 'calendar', 'staff', 'ics', 1)
    denied = h.client('staff').get(path, params={'format': 'ics', 'person_id': h.seed['people'][1]})
    assert denied.status_code == 403
    assert len(h.get('auditor', '/api/audit?action=calendar')['events']) == 1


def test_calendar_subscription_records_delivery_under_link_holder(h, monkeypatch):
    freeze_clock(monkeypatch, datetime(2026, 10, 4, 12, tzinfo=UTC))
    me = h.get('staff', '/api/me')['person_id']
    h.publish(h.shift(h.workspace(), people=[me])['workspace'])
    path = h.command('staff', 'calendar_feed.create')['path']
    with TestClient(h.app, base_url=h.settings.public_origin) as client:
        response = client.get(path)
        assert response.text.count('BEGIN:VEVENT') == 1
        event_for(h, response, 'calendar_feed', 'staff', 'ics', 1)
        cached = client.get(path, headers={'If-None-Match': response.headers['etag']})
        assert cached.status_code == 304
    changes = h.get('auditor', '/api/audit?action=calendar_feed')['events']
    assert len([row for row in changes if row['action'] == 'calendar_feed.export']) == 1


def test_decision_history_snapshot_excludes_its_export_and_records_truncation(h, monkeypatch):
    h.workspace()
    expected = h.get('auditor', '/api/audit?people=false')['events']
    client = h.client('auditor')
    response = client.get('/api/audit.csv')
    assert [row[-3] for row in csv_rows(response)[1:]] == [row['correlation_id'] for row in expected]
    full_hash = event_for(h, response, 'audit', 'auditor', 'csv', len(expected))

    monkeypatch.setattr(main, 'AUDIT_EXPORT_MAX', 1)
    shortened = client.get('/api/audit.csv', params={'action': 'workspace'})
    assert shortened.headers.get('x-export-truncated') is None
    assert len(csv_rows(shortened)) == 2
    assert event_for(h, shortened, 'audit', 'auditor', 'csv', 1) != full_hash

    truncated = client.get('/api/audit.csv')
    assert truncated.headers['x-export-truncated'] == '1'
    assert len(csv_rows(truncated)) == 3
    assert csv_rows(truncated)[2][-3] == shortened.headers['x-correlation-id']
    assert event_for(h, truncated, 'audit', 'auditor', 'csv', 1, truncated=True) == full_hash


def test_staff_import_template_records_the_example_row(h):
    response = h.client('credentialer').get('/api/staff-imports/template.csv')
    assert len(csv_rows(response)) == 2
    event_for(h, response, 'staff_import', 'credentialer', 'csv', 1)


def test_email_drafts_record_recipient_counts(h):
    staff_address(h)
    announcement = notice(h)
    meeting = event(h)
    client = h.client('coordinator')
    for route, source, collection in [('content', announcement, 'department_content'), ('events', meeting, 'event')]:
        response = client.get(f"/api/{route}/{source['id']}/draft.eml")
        assert response.status_code == 200, response.text
        message = message_from_bytes(response.content, policy=policy.default)
        assert len(message['Bcc'].addresses) == 1
        event_for(h, response, collection, 'coordinator', 'eml', 1)


def test_feedback_github_export_records_redacted_receipt(h):
    report = submit(h)
    result = h.command('operator', 'feedback.export_github', {'id': report['id']})
    assert result['body']
    events = h.get('auditor', '/api/audit?action=feedback')['events']
    exports = [row for row in events if row['action'] == 'feedback.export']
    assert len(exports) == 1
    detail = exports[0]['detail']
    assert detail['format'] == 'github' and detail['row_count'] == 1
    assert detail['privacy_mode'] == 'restricted'
    assert 'body' not in detail and report['id'] not in str(detail)


@pytest.mark.parametrize("format", ["json", "csv"])
def test_invitation_file_records_only_review_hash_and_count(h, tmp_path, format):
    h = with_users_file(h, tmp_path)
    value, _ = reviewed(h, payload(people(h, 1)))
    path = APPLY if format == 'json' else APPLY + '?download_format=csv'
    response = h.client('admin').post(path, json=value)
    assert response.status_code == 200, response.text
    assert len(response.json()['invitations']) == 1
    assert event_for(h, response, 'account_invitations', 'admin', format, 1) == value['expected_fingerprint']
    assert h.client('admin').post(path, json=value).json()['invitations'] == []
    assert len(h.get('auditor', '/api/audit?action=account_invitations')['events']) == 1


def test_invitation_csv_refused_before_issuing_links(h, tmp_path, monkeypatch):
    h = with_users_file(h, tmp_path)
    freeze_clock(monkeypatch)
    limit(h, rate_exports_per_minute=1)
    value, _ = reviewed(h, payload(people(h, 1)))
    client = h.client('admin')
    assert client.post(RECORD, json={**METADATA, 'collection': 'schedule'}).status_code == 204
    path = APPLY + '?download_format=csv'
    assert client.post(path, json=value).status_code == 429
    assert not h.get('auditor', '/api/audit?action=account_invitations')['events']
    limit(h, rate_exports_per_minute=10)
    assert len(client.post(path, json=value).json()['invitations']) == 1


@pytest.mark.parametrize('role,collection,format', [
    ('staff', 'schedule', 'pdf'), ('coordinator', 'people', 'png'),
    ('coordinator', 'rule', 'text'), ('admin', 'account_invitations', 'csv'),
])
def test_client_export_records_validated_metadata_as_signed_in_actor(h, role, collection, format):
    value = {**METADATA, 'collection': collection, 'format': format, 'truncated': True}
    response = h.client(role).post(RECORD, json=value)
    assert response.status_code == 204 and not response.content
    assert event_for(h, response, collection, role, format, 3, truncated=True) == METADATA['view_hash']
    h.get('staff', '/api/audit', status=403)
    if collection == 'rule':
        assert not h.get('operator', '/api/audit?action=rule')['events']


def test_client_export_refuses_unreadable_collections_and_private_drafts(h):
    staff = h.client('staff')
    for value in ({'collection': 'people'}, {'collection': 'rule', 'format': 'pdf'}, {'collection': 'account_invitations'},
                  {'collection': 'schedule', 'team': True}):
        response = staff.post(RECORD, json={**METADATA, **value})
        assert response.status_code == 403, response.text
    draft = h.command('coordinator', 'workspace.create', {
        'name': 'Private export fixture', 'starts_on': '2026-10-04',
        'ends_on': '2026-10-11', 'visibility': 'private', 'purpose': 'sandbox',
    })['workspace']
    value = {**METADATA, 'collection': 'schedule', 'workspace_id': draft['id']}
    assert h.client('approver').post(RECORD, json=value).status_code == 404
    assert not h.get('auditor', '/api/audit?action=people&action=rule&action=schedule&action=account_invitations')['events']
    response = h.client('coordinator').post(RECORD, json=value)
    assert response.status_code == 204
    [receipt] = h.get('auditor', '/api/audit?action=schedule')['events']
    assert receipt['target_id'] is None and receipt['detail'] == {'private': True}
    assert receipt['reason'] == 'Private draft operation'


def test_client_export_checks_csrf_and_rejects_untrusted_fields(h):
    client = h.client('coordinator')
    value = {**METADATA, 'collection': 'schedule'}
    denied = client.post(RECORD, headers={'x-csrf-token': ''}, json=value)
    assert denied.status_code == 403 and denied.json()['error']['code'] == 'CSRF_FAILED'
    for bad in ({'actor_id': h.seed['identities']['admin']}, {'view_hash': 'raw filter text'},
                {'collection': 'unknown'}, {'row_count': -1}, {'truncated': 'false'}, {'row_count': True},
                {'collection': 'rule', 'format': 'zip'}, {'collection': 'rota_check'},
                {'collection': 'account_invitations', 'team': True}):
        response = client.post(RECORD, json={**value, **bad})
        assert response.status_code == 422, response.text
    assert not h.get('auditor', '/api/audit?action=schedule')['events']


def test_client_export_uses_identity_export_rate_limit(h, monkeypatch):
    freeze_clock(monkeypatch)
    limit(h, rate_exports_per_minute=1)
    value = {**METADATA, 'collection': 'schedule'}
    client = h.client('coordinator')
    assert client.post(RECORD, json=value).status_code == 204
    refused = client.post(RECORD, json=value)
    assert refused.status_code == 429 and int(refused.headers['retry-after']) > 0
    assert client.get('/api/reports/unknown').status_code == 429
    assert h.client('staff').post(RECORD, json=value).status_code == 204
    events = h.get('auditor', '/api/audit?action=schedule')['events']
    assert {row['actor_id'] for row in events} == {h.seed['identities'][role] for role in ('coordinator', 'staff')}
    assert len(events) == 2


def test_client_export_idempotency_key_deduplicates_without_export_data(h):
    value = {**METADATA, 'collection': 'schedule'}
    client = h.client('coordinator')
    headers = {'X-Export-Idempotency-Key': 'browser-export-2026-10-04'}
    barrier = Barrier(2)

    def retry():
        barrier.wait(timeout=5)
        return client.post(RECORD, headers=headers, json=value)

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(retry) for _ in range(2)]
        assert [future.result().status_code for future in futures] == [204, 204]
    assert client.post(RECORD, headers=headers, json=value).status_code == 204
    assert client.post(RECORD, headers=headers, json={**value, 'row_count': 4}).status_code == 409
    assert client.post(RECORD, headers={'X-Export-Idempotency-Key': 'x' * 129}, json=value).status_code == 422
    assert client.post(RECORD, headers={'X-Export-Idempotency-Key': 'another-action'}, json=value).status_code == 204
    assert h.client('staff').post(RECORD, headers=headers, json=value).status_code == 204
    events = h.get('auditor', '/api/audit?action=schedule')['events']
    assert len(events) == 3
    assert sorted(e['detail']['view_hash'] for e in events) == [value['view_hash']] * 3
    assert headers['X-Export-Idempotency-Key'] not in str(events)


def test_check_csv_requires_visible_workspace_and_records_all_findings(h):
    value = {**METADATA, 'collection': 'rota_check', 'workspace_id': h.workspace()['id']}
    client = h.client('coordinator')
    assert h.client('staff').post(RECORD, json=value).status_code == 403
    assert client.post(RECORD, json={**value, 'format': 'html'}).status_code == 422
    assert client.post(RECORD, json={**value, 'workspace_id': '00000000-0000-0000-0000-000000000000'}).status_code == 404
    response = client.post(RECORD, json=value)
    event_for(h, response, 'rota_check', 'coordinator', 'csv', 3)
    assert len(h.get('auditor', '/api/audit?action=rota_check')['events']) == 1


def test_filtered_audit_downloads_share_definition_and_keep_independent_cursor(h):
    h.workspace()
    client = h.client('auditor')
    params = {'action': 'workspace', 'from': '2026-01-01'}
    response = client.get('/api/audit.csv', params=params)
    count = len(csv_rows(response)) - 1
    assert count > 0
    definition = event_for(h, response, 'audit', 'auditor', 'csv', count)
    stream = client.get('/api/audit.jsonl', params=params)
    assert int(stream.headers['x-audit-count']) == count
    assert event_for(h, stream, 'audit', 'auditor', 'jsonl', count) == definition
    cursor = stream.headers['x-audit-next-cursor']
    assert client.get('/api/audit.jsonl', params={**params, 'cursor': cursor}).status_code == 200

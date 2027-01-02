"""Review and submit explicit spreadsheet additions through the normal command boundary."""
from copy import deepcopy
from datetime import date, timedelta
import json

from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import request_import
from packages.contracts import schemas as s
from scripts.system_command import LEGACY_PREFIX
from . import once_a_minute
from .test_bulk import preview
from .test_score_check_parser import workbook

PRIVATE = 'Synthetic private reason entered in the portal'
HEADER = ','.join(s.REQUEST_FILE_COLUMNS)
MEETING = 'me,meeting,2035-01-03,2035-01-03,10:00,11:00,,'
WISH = 'me,prefer_off,2035-01-05,2035-01-05,,,2,'
WEEKLY = 'me,weekly_unavailable,2035-01-08,2035-01-22,14:00,17:00,,'


def upload(h, *lines, role='staff', data=None, columns=None, status=200):
    file = ('Requests.xlsx', data) if data else ('Requests.csv', '\n'.join([HEADER, *lines]).encode())
    response = h.client(role).post(s.REQUEST_FILE_PATH, files={'file': file},
                                   data={'columns': json.dumps(columns)} if columns else {})
    assert response.status_code == status, response.text
    return response.json()


def selected(rows):
    payload = {'reason': 'Review additions', 'items': [], 'request_import': []}
    for row in rows:
        assert row['problem'] is None, row
        item = deepcopy(row['item'])
        if item['item_kind'] == 'request.create':
            item['payload']['private_reason'] = PRIVATE
        payload['items'].append(item)
        payload['request_import'].append({'row': row['row'], 'fingerprint': row['fingerprint']})
    return payload


def test_mixed_import_is_explicit_pending_private_idempotent_and_reversible(h):
    lines = (MEETING, WISH, WEEKLY, 'me,prefer_on,2035-01-25,2035-01-25,,,1,')
    reviewed = upload(h, *lines)
    body = selected(reviewed['rows'][:3])
    body['reason'] = PRIVATE  # A repeated private note cannot escape through the shared batch reason.
    check = preview(h, 'staff', body)
    assert [row['result'] for row in check['rows']] == ['waiting', 'ready', 'waiting'], check
    assert PRIVATE not in str(check)
    stamp = check['expected_fingerprint']
    assert h.command('staff', 'bulk.apply', body, status=428)['error']['code'] == 'PREVIEW_REQUIRED'
    key = m.uid()
    result = h.command('staff', 'bulk.apply', body, key=key, expected_fingerprint=stamp)
    assert result == h.command('staff', 'bulk.apply', body, key=key, expected_fingerprint=stamp)
    assert result == h.committed('staff', key)
    assert PRIVATE not in str(result)
    assert [row['result'] for row in result['rows']] == ['waiting', 'changed', 'waiting']
    assert h.command('staff', 'bulk.apply', body, status=409, expected_fingerprint=stamp)['error']['code'] == 'STALE_PREVIEW'
    with transaction(h.app.state.engine) as db:
        request = db.scalars(select(m.RequestRecord)).one()
        assert (request.status, request.decided_by, request.private_reason) == ('submitted', None, PRIVATE)
        assert (request.source_kind, request.import_row_no) == ('import', 2)
        assert request.source_ref == 'request-file:' + reviewed['rows'][0]['fingerprint']
        pattern = db.scalars(select(m.AvailabilityPattern)).one()
        assert (pattern.status, pattern.decided_by, pattern.decided_at) == ('proposed', None, None)
        assert (pattern.weekdays, pattern.ends_on) == ([0], date(2035, 1, 23))
        wish = db.scalars(select(m.StaffWish)).one()
        assert (wish.kind, wish.points, wish.status) == ('prefer_off', 2, 'open')
        assert request.created_by == pattern.created_by == wish.created_by == h.seed['identities']['staff']
        assert not db.scalar(select(m.Availability.id))
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.target_id.in_([request.id, pattern.id, wish.id]))))
        assert {e.detail['import_row_no'] for e in events if e.detail.get('source_kind') == 'import'} == {2, 3, 4}
        assert all(PRIVATE not in str((e.reason, e.detail)) for e in events)
        assert PRIVATE not in str(db.get(m.CommandReceipt, result['receipt_id']).result)
    undo = result['undo']
    reversed_rows = h.command('staff', undo['kind'], undo['payload'])
    assert PRIVATE not in str(reversed_rows)
    with transaction(h.app.state.engine) as db:
        assert db.scalar(select(m.RequestRecord.status)) == 'withdrawn'
        assert db.scalar(select(m.StaffWish.status)) == 'withdrawn'
        assert db.scalar(select(m.AvailabilityPattern.status)) == 'ended'
    assert [bool(row['problem']) for row in upload(h, *lines)['rows']] == [True, True, True, False]


def test_coordinator_never_activates_patterns_and_only_an_authorised_actor_can_return(h):
    from .governance_support import identity, other_department_person
    role = 'sheet_owner'
    author = identity(h, role, ['staff', 'coordinator'], h.seed['people'][0])
    foreign = other_department_person(h)
    other = h.seed['people'][1]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, other).short_code = 'S2'
        db.get(m.Person, foreign).short_code = 'S3'
    leave_type = h.get('admin', '/api/catalogues')['leave_types'][0]
    leave = f"S2,leave,2035-01-03,2035-01-03,00:00,24:00,,{leave_type['short_code']}"
    lines = (leave, WEEKLY.replace('me,', 'S2,'), WISH.replace('me,', 'S2,'))
    upload(h, *lines, role='auditor', status=403)
    rejected = upload(h, *lines, WISH.replace('me,', 'S3,'), WISH.replace('me,', 'XYZ,'))
    assert len({row['problem'] for row in rejected['rows']}) == 1
    assert all(row['item'] is None and row['person'] is None for row in rejected['rows'])
    assert other not in str(rejected) and foreign not in str(rejected)
    assert upload(h, WISH.replace('me,', 'S3,'), role=role)['rows'][0]['problem']
    rows = upload(h, *lines, role=role)['rows']
    assert rows[0]['leave_type'] == leave_type['name']
    body = selected(rows)
    check = preview(h, role, body)
    assert check['counts']['waiting'] == 2
    stamp = check['expected_fingerprint']
    for actor in ['staff', 'coordinator']:
        refused = h.command(actor, 'bulk.apply', body, status=409, expected_fingerprint=stamp)
        assert refused['error']['code'] == 'STALE_PREVIEW'
    key = m.uid()
    result = h.command(role, 'bulk.apply', body, key=key, expected_fingerprint=stamp)
    pattern = result['rows'][1]['record']
    assert (pattern['status'], pattern['created_by'], pattern['decided_by']) == ('proposed', author, None)
    request = result['rows'][0]['record']
    assert (request['status'], request['created_by'], request['leave_type_id']) == ('submitted', author, leave_type['id'])
    assert h.committed(role, key) == result
    with transaction(h.app.state.engine, write=True) as db:
        assert db.scalar(select(m.Availability.id)) is None
        db.scalar(select(m.RoleBinding).where(m.RoleBinding.identity_id == author,
                                               m.RoleBinding.role == 'coordinator')).revoked = True
    assert h.get(role, '/api/commands/' + key, status=403)['error']['code'] == 'FORBIDDEN'
    assert h.command(role, 'bulk.apply', body, status=403, key=key,
                     expected_fingerprint=stamp)['error']['code'] == 'FORBIDDEN'


def test_file_binding_cannot_be_repurposed_or_staged_and_rechecks_changes(h):
    body = selected(upload(h, MEETING, WEEKLY, WISH)['rows'])
    stamp = preview(h, 'staff', body)['expected_fingerprint']

    def refuse(bad, status=409):
        reply = h.command('staff', 'bulk.apply', bad, expected_fingerprint=stamp, status=status)
        assert PRIVATE not in str(reply)
        return reply['error']['code']

    missing = deepcopy(body)
    del missing['items'][0]['payload']['private_reason']
    refuse(missing, 422)
    for index, change in enumerate([{'kind': 'clinic_change'}, {'weekdays': [2]}, {'points': 3}]):
        bad = deepcopy(body)
        bad['items'][index]['payload'].update(change)
        assert refuse(bad) == 'STALE_PREVIEW'
    changed = deepcopy(body)
    changed['items'][0]['payload']['private_reason'] = 'Changed in portal'
    assert refuse(changed) == 'STALE_PREVIEW'
    assert refuse({**body, 'only': [1]}, 422) == 'REQUEST_FILE_ADD_ONLY'
    assert refuse({**body, 'request_import': body['request_import'][::-1]}) == 'STALE_PREVIEW'
    assert refuse({**body, 'items': [{'item_kind': 'request.decide', 'payload': {'decision': 'approve'}}] * 3},
                  422) == 'REQUEST_FILE_ADD_ONLY'
    naked = {'reason': 'Direct submit', 'items': body['items'][:1]}
    assert h.command('staff', 'bulk.apply', naked, status=422)['error']['code'] == 'REQUEST_FILE_REQUIRED'
    for item in body['items'][1:]:
        h.command('staff', 'bulk.apply', {**naked, 'items': [item]}, status=422)
    with transaction(h.app.state.engine, write=True) as db:
        assert not db.scalar(select(m.RequestRecord.id))
        assert not db.scalar(select(m.AvailabilityPattern.id))
        assert not db.scalar(select(m.StaffWish.id))
        db.get(m.Person, h.seed['people'][0]).revision += 1
    assert refuse(body) == 'STALE_PREVIEW'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][0]).short_code = 'S1'
    coordinator_body = selected(upload(h, MEETING.replace('me,', 'S1,'), role='coordinator')['rows'])
    refused = h.command('coordinator', 'bulk.stage', {'payload': coordinator_body}, status=409)
    assert refused['error']['code'] == 'BULK_STAGE_UNAVAILABLE' and PRIVATE not in str(refused)


def test_last_row_failure_rolls_back_pending_requests_and_no_duplicate_replay(h):
    rows = upload(h, MEETING, WISH, WISH)['rows']
    assert all(row['item'] is None and row['problem'] == 'Repeated row in this file.' for row in rows[1:])
    body = selected(upload(h, MEETING, WISH, WISH.replace('prefer_off', 'prefer_on'))['rows'])
    check = preview(h, 'staff', body)
    assert check['items'][-1]['issues'][0]['code'] == 'WISH_OVERLAP'
    result = h.command('staff', 'bulk.apply', body, expected_fingerprint=check['expected_fingerprint'], status=409)
    assert result['error']['code'] == 'WISH_OVERLAP'
    assert result['error']['details']['completed'] == 0
    assert all(row['item'] for row in upload(h, MEETING, WISH)['rows'])
    body = selected(upload(h, WEEKLY)['rows'])
    stamp = preview(h, 'staff', body)['expected_fingerprint']
    normal = body['items'][0]['payload'].copy()
    normal.pop('import_row_no')
    h.command('staff', 'availability_pattern.propose', normal)
    raced = h.command('staff', 'bulk.apply', body, status=409, expected_fingerprint=stamp)
    assert raced['error']['code'] == 'STALE_PREVIEW'


def test_excel_resave_explicit_mapping_formula_and_time_boundaries(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Organisation, h.seed['organisation_id']).timezone = 'America/New_York'
    columns = list(s.REQUEST_FILE_COLUMNS)
    header = {f'{col}1': value for col, value in zip('ABCDEFGH', columns, strict=True)}

    def cells(row, day):
        serial = {'s': 1, 'value': (day - date(1899, 12, 30)).days}
        return {f'A{row}': 'me', f'B{row}': 'meeting', f'C{row}': serial, f'D{row}': serial,
                f'E{row}': {'s': 2, 'value': 0}, f'F{row}': {'s': 2, 'value': 1}}

    sheet = {**header, **cells(4, date(2027, 3, 14)), **cells(5, date(2027, 11, 7)),
             **cells(6, date(2027, 4, 2)), 'E6': {'formula': PRIVATE, 'value': '0'}}
    data = workbook({'Requests': sheet})
    review = upload(h, data=data)
    assert review['timezone'] == 'America/New_York'
    assert PRIVATE not in str(review)
    first, second, error = review['rows']
    assert first['row'] == 4 and first['item']['payload']['start'] == '2027-03-14T05:00:00Z'
    assert first['item']['payload']['end'] == '2027-03-15T04:00:00Z'
    assert second['item']['payload']['start'] == '2027-11-07T04:00:00Z'
    assert second['item']['payload']['end'] == '2027-11-08T05:00:00Z'
    assert error['problem'] and not error['item']
    for day, time in [('2027-03-14', '02:15'), ('2027-11-07', '01:15')]:
        bad = upload(h, f'me,meeting,{day},{day},{time},04:00,,')['rows'][0]
        assert 'clock changes' in bad['problem'] and bad['item'] is None
    renamed = workbook({'Requests': {**sheet, 'A1': 'Colleague'}})
    mismatch = upload(h, data=renamed, status=422)['error']
    assert mismatch['code'] == 'REQUEST_FILE_COLUMNS'
    assert mismatch['details']['columns'] == ['', *columns[1:]]
    assert 'Colleague' not in str(mismatch)
    assert upload(h, data=renamed, columns=columns) == review
    upload(h, data=renamed, columns=['Person'] * len(columns), status=422)
    notes = workbook({'Requests': {**sheet, 'I1': 'Private reason', 'I4': PRIVATE}})
    assert PRIVATE not in str(upload(h, data=notes, columns=columns, status=422))


def test_intake_lookups_do_not_grow_per_row(h):
    h.client('staff')

    def measured(count):
        days = [date(2035, 2, 1) + timedelta(days=i) for i in range(count)]
        reads = []

        def queried(conn, cursor, statement, parameters, context, executemany):
            if statement.lower().startswith('select'):
                reads.append(statement)

        once_a_minute.listen(h.app.state.engine, queried)
        try:
            rows = upload(h, *(f'me,meeting,{day},{day},10:00,11:00,,' for day in days))['rows']
        finally:
            once_a_minute.remove(h.app.state.engine, queried)
        assert len(rows) == count and all(row['item'] for row in rows)
        return len(reads)
    assert measured(1) == measured(100)


def test_portal_edit_retains_source_and_cannot_reopen_an_applied_file_row(h):
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][0]).short_code = 'S1'
    body = selected(upload(h, MEETING, WISH)['rows'])
    stamp = preview(h, 'staff', body)['expected_fingerprint']
    submitted = h.command('staff', 'bulk.apply', body, expected_fingerprint=stamp)['rows']
    record, wish = (row['record'] for row in submitted)
    h.command('staff', 'wish.update', {'kind': wish['kind'], 'person_id': wish['person_id'],
        'first_day': '2035-01-12', 'last_day': '2035-01-12', 'points': 2}, wish['id'], wish['revision'])
    edited = h.command('staff', 'request.edit', {'kind': 'meeting', 'person_id': record['person_id'],
        'start': '2035-01-09T09:00:00Z', 'end': '2035-01-09T10:00:00Z', 'private_reason': PRIVATE},
        record['id'], record['revision'])['record']
    assert (edited['source_kind'], edited['import_row_no']) == ('import', 2)
    for role in ('coordinator', 'admin'):
        reopened = upload(h, WISH.replace('me,', 'S1,'), MEETING.replace('me,', 'S1,'), role=role)['rows']
        assert all(row['item'] is None and 'already exists' in row['problem'] for row in reopened)
    assert h.command('staff', 'bulk.apply', body, expected_fingerprint=stamp,
                     status=409)['error']['code'] == 'STALE_PREVIEW'


def test_import_replay_is_private_and_tracks_original_subject_after_reassignment(h):
    original, other = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, original).short_code = 'S1'
        db.get(m.Person, other).short_code = 'S2'
    lines = [line.replace('me,', 'S1,') for line in (WISH, MEETING)]
    reviewed = upload(h, *lines, role='coordinator')['rows']
    body = selected(reviewed)
    check = preview(h, 'coordinator', body)
    key = m.uid()
    result = h.command('coordinator', 'bulk.apply', body, key=key, expected_fingerprint=check['expected_fingerprint'])
    wish = result['rows'][0]['record']
    for response in (reviewed, check, result, h.committed('coordinator', key)):
        assert 'request_file_entry' not in str(response)
        assert PRIVATE not in str(response)
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.in_(['wish.create', 'request.create']))))
        assert {event.detail['import_row_no'] for event in events} == {2, 3}
        assert all(set(event.detail) == {'batch_id', 'receipt_id', 'source_kind', 'import_row_no'} for event in events)
    for path in ('/api/audit', '/api/audit.jsonl', '/api/audit.csv'):
        reply = h.client('auditor').get(path)
        assert reply.status_code == 200 and 'wish.create' in reply.text
        assert 'request_file_entry' not in reply.text and PRIVATE not in reply.text
        assert all(row['fingerprint'] not in reply.text for row in reviewed)
    changed = h.command('coordinator', 'wish.update', {**{k: wish[k] for k in ('kind', 'first_day', 'last_day', 'points')},
        'person_id': other}, wish['id'], wish['revision'])['wish']
    assert changed['person_id'] == other
    object.__setattr__(h.settings, f'{LEGACY_PREFIX}_data_key', '17' * 32)
    assert 'already exists' in upload(h, WISH)['rows'][0]['problem']
    rows = upload(h, lines[0], WISH.replace('me,', 'S2,'), lines[0].replace('01-05', '01-06'), role='admin')['rows']
    assert [bool(row['item']) for row in rows] == [False, False, True]


def test_meeting_apply_batches_checks_writes_and_undo_targets(h):
    def measured(count, month):
        days = [date(2035, month, 1) + timedelta(days=i) for i in range(count)]
        body = selected(upload(h, *(f'me,meeting,{day},{day},10:00,11:00,,' for day in days))['rows'])
        stamp = preview(h, 'staff', body)['expected_fingerprint']
        statements = []

        def queried(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        once_a_minute.listen(h.app.state.engine, queried)
        try:
            result = h.command('staff', 'bulk.apply', body, expected_fingerprint=stamp)
        finally:
            once_a_minute.remove(h.app.state.engine, queried)
        assert len(result['rows']) == count
        ids = {row['record']['id'] for row in result['rows'] if row['record']['status'] == 'submitted'}
        assert len(ids) == count
        assert {item['target_id'] for item in result['undo']['payload']['items']} == ids
        with transaction(h.app.state.engine) as db:
            assert set(db.scalars(select(m.RequestRecord.id).where(m.RequestRecord.id.in_(ids)))) == ids
            notices = db.scalars(select(m.Outbox.payload).where(m.Outbox.kind == 'request'))
            assert ids <= {notice['request_id'] for notice in notices}
        return len(statements)

    assert measured(1, 1) == measured(20, 2) == measured(60, 3)


def test_original_lookup_expands_only_relevant_edited_receipts(h, monkeypatch):
    from types import SimpleNamespace

    from sqlalchemy import func

    first, other = h.seed['people'][:2]
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, first).short_code = 'S1'
        db.get(m.Person, other).short_code = 'S2'

    def submit(*lines):
        body = selected(upload(h, *lines, role='coordinator')['rows'])
        stamp = preview(h, 'coordinator', body)['expected_fingerprint']
        return h.command('coordinator', 'bulk.apply', body, expected_fingerprint=stamp)

    withdrawn = submit(MEETING.replace('me,', 'S1,'), WISH.replace('me,', 'S1,'))
    undo = withdrawn['undo']
    h.command('coordinator', undo['kind'], undo['payload'])
    for code in ('S1', 'S2'):
        rows = submit(*(MEETING.replace('me,', f'{code},').replace('01-03', day) for day in ('01-07', '01-08')))['rows']
        for row, day in zip(rows, ('2035-01-09', '2035-01-10'), strict=True):
            item = row['record']
            h.command('coordinator', 'request.edit', {'kind': 'meeting', 'person_id': item['person_id'],
                'start': f'{day}T09:00:00Z', 'end': f'{day}T10:00:00Z', 'private_reason': PRIVATE},
                item['id'], item['revision'])

    # Count actual inputs to SQLite's json_each, before any filtering of the expanded rows.
    expand = request_import.json_array_rows
    monkeypatch.setattr(request_import, 'json_array_rows',
                        lambda db, value, name: expand(db, func.measure_receipt(value), name))
    actor = SimpleNamespace(department_id=h.seed['department_id'])
    opened = []
    with transaction(h.app.state.engine) as db:
        connection = db.connection().connection.driver_connection
        connection.create_function('measure_receipt', 1, lambda rows: opened.append(len(rows)) or rows)
        try:
            requests = list(request_import._originals(db, actor, s.RequestFileRequest, m.RequestRecord, [first]))
            wishes = list(request_import._originals(db, actor, s.RequestFileWish, m.StaffWish, [first]))
        finally:
            connection.create_function('measure_receipt', 1, None)
    assert (len(opened), len(requests), len(wishes)) == (1, 2, 0)
    assert {row.person_id for row in requests} == {first}

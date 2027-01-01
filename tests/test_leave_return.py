"""Excel leave corrections use revision-bound bulk handlers, including their existing Undo."""
from datetime import datetime
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .test_bulk import preview
from .test_rotation_leave_policy import approved_leave

URL = '/api/bulk/leave-file/changes'
ROLE = 'coordinator'
SECRET = 'Synthetic confidential note'


def example(h, owner=None):
    first, second, *_ = h.seed['people']
    with transaction(owner or h.app.state.engine, write=True) as db:
        db.get(m.Person, first).staff_number = '00123'
        db.get(m.Person, second).staff_number = '00124'
    kind, other, *_ = h.get('admin', '/api/catalogues')['leave_types']
    values = {'person_id': first, 'kind': 'recorded_leave', 'leave_type_id': kind['id'],
              'start': '2027-04-01T00:00:00+02:00', 'end': '2027-04-03T00:00:00+02:00',
              'private_reason': SECRET}
    leave = h.command(ROLE, 'availability.record', values)['record']
    line = {'row': 8, 'staff_number': '00123', 'leave_type': kind['short_code'],
            'first': '2027-04-01', 'last': '2027-04-02', 'action': 'withdraw'}
    return values, leave, line, other


def body(*items):
    return {'items': list(items), 'reason': 'Leave spreadsheet changes', 'leave_return': True}


def resolve(h, *lines):
    response = h.client(ROLE).post(URL, json=lines)
    assert response.status_code == 200, response.text
    assert SECRET not in response.text
    return body(*(result['item'] for result in response.json()))


def test_leave_return_review_replay_undo_and_missing_rows(h):
    values, leave, line, other = example(h)
    second, third = [h.command(ROLE, 'availability.record', {**values, 'person_id': pid})['record']
                     for pid in h.seed['people'][1:]]
    edit = {**line, 'action': 'amend', 'new_last': '2027-04-04', 'new_type': other['name']}
    withdraw = {**line, 'row': 3, 'staff_number': '00124'}
    payload = resolve(h, withdraw, edit)
    assert [(item['target_id'], item['item_kind'], item['expected_revision']) for item in payload['items']] == [
        (second['id'], 'availability.retract', second['revision']),
        (leave['id'], 'availability.update', leave['revision'])]
    assert h.command(ROLE, 'bulk.apply', payload, status=428)['error']['code'] == 'PREVIEW_REQUIRED'
    checked = preview(h, ROLE, payload)
    assert checked['counts']['ready'] == 2 and SECRET not in str(checked)

    def check(applied):
        with transaction(h.app.state.engine) as db:
            one, two, three = (db.get(m.Availability, r['id']) for r in (leave, second, third))
            assert one.leave_type_id == (other['id'] if applied else values['leave_type_id'])
            assert aware(one.end) == datetime.fromisoformat('2027-04-05T00:00:00+02:00' if applied else values['end'])
            assert one.private_reason == SECRET and not one.retracted
            assert two.retracted is applied and not three.retracted and three.revision == third['revision']

    check(False)
    fingerprint = checked['source_fingerprint']
    key = str(uuid4())
    saved = h.command(ROLE, 'bulk.apply', payload, expected_fingerprint=fingerprint, key=key)
    assert saved['counts']['changed'] == 2
    same = h.command(ROLE, 'bulk.apply', payload, expected_fingerprint=fingerprint, key=key)
    assert same['receipt_id'] == saved['receipt_id']
    check(True)
    replay = h.command(ROLE, 'bulk.apply', payload, expected_fingerprint=fingerprint, status=409)
    assert replay['error']['code'] == 'STALE_PREVIEW'
    assert h.client(ROLE).post(URL, json=[withdraw, edit]).json()['error']['code'] == 'LEAVE_MATCH'
    h.command(ROLE, **saved['undo'])
    check(False)


def test_leave_return_rejects_ambiguous_people_records_and_duplicate_rows(h):
    values, _, line, _ = example(h)
    client = h.client(ROLE)
    assert h.client('staff').post(URL, json=[line]).status_code == 403
    assert client.post(URL, json=[{**line, 'private_reason': SECRET}]).status_code == 422
    assert client.post(URL, json=[{**line, 'action': ''}]).status_code == 422
    assert client.post(URL, json=[{**line, 'new_last': line['last']}]).json()['error']['code'] == 'LEAVE_WITHDRAW'
    assert client.post(URL, json=[line, line]).json()['error']['code'] == 'LEAVE_REPEATED'
    assert client.post(URL, json=[{**line, 'first': '01/04/2027'}]).status_code == 422
    number = client.post(URL, json=[{**line, 'staff_number': 123}])
    assert number.status_code == 422
    assert client.post(URL, json=[{**line, 'staff_number': '123'}]).json()['error']['code'] == 'LEAVE_PERSON'
    h.command(ROLE, 'availability.record', values)
    assert client.post(URL, json=[line]).json()['error']['code'] == 'LEAVE_MATCH'
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][1]).staff_number = line['staff_number']
    assert client.post(URL, json=[line]).json()['error']['code'] == 'LEAVE_PERSON'


def test_leave_return_rechecks_target_revision_and_duplicate_destination(h):
    values, leave, line, other = example(h)
    edit = {**line, 'action': 'amend', 'new_type': other['name']}
    duplicate = resolve(h, edit)
    h.command(ROLE, 'availability.record', {**values, 'leave_type_id': other['id']})
    refused = h.client(ROLE).post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': duplicate})
    assert refused.status_code == 409 and refused.json()['error']['code'] == 'LEAVE_CONFLICT'
    change = resolve(h, line)
    checked = preview(h, ROLE, change)
    h.command(ROLE, 'availability.update', {'end': '2027-04-04T00:00:00+02:00', 'reason': 'Another edit'},
              leave['id'], leave['revision'])
    stale = h.command(ROLE, 'bulk.apply', change, expected_fingerprint=checked['source_fingerprint'], status=409)
    assert stale['error']['code'] == 'STALE_PREVIEW'


def test_approved_and_request_linked_leave_are_protected_even_for_direct_bulk_input(h):
    _, _, line, _ = example(h)
    request, row = approved_leave(h, start='2026-10-04T00:00:00+02:00', end='2026-10-06T00:00:00+02:00')
    kind = next(t for t in h.get('admin', '/api/catalogues')['leave_types'] if t['id'] == row['leave_type_id'])
    line.update(first='2026-10-04', last='2026-10-05', leave_type=kind['name'])

    def rejected(record):
        assert h.client(ROLE).post(URL, json=[line]).json()['error']['code'] == 'LEAVE_PROTECTED'
        change = body({'item_kind': 'availability.retract', 'target_id': record['id'],
                       'expected_revision': record['revision']})
        refused = h.client(ROLE).post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': change})
        assert refused.status_code == 409 and refused.json()['error']['code'] == 'STALE_PREVIEW'
    rejected(row)
    linked = h.command(ROLE, 'availability.update', {'kind': 'recorded_leave', 'reason': 'Change kind'},
                       row['id'], row['revision'])['record']
    rejected(linked)
    with transaction(h.app.state.engine) as db:
        assert db.get(m.RequestRecord, request['id']).status == 'approved'
        assert not db.get(m.Availability, row['id']).retracted


def test_leave_return_workbook_keeps_text_rejects_coerced_ids_and_partial_days():
    from apps.api.services.leave_import import read_file
    from .test_score_check_parser import workbook

    data = workbook({'Leave': {
        'A1': 'Staff number', 'B1': 'From', 'C1': 'Action',
        'A2': '00123', 'B2': {'s': 1, 'value': '46000'}, 'C2': 'Withdraw',
        'A3': {'value': '123'}, 'B3': {'s': 1, 'value': '46000.5'}, 'C3': {'formula': '1', 'value': '1'},
    }})
    first, coerced = read_file(data, 'Leave.xlsx', corrections=True)['rows']
    assert first['cells'][0] == '00123' and first['cells'][1] == '2025-12-09'
    assert not coerced['cells'] and set(coerced['problems']) == {0, 1, 2}
    assert 'Text' in coerced['problems'][0] and 'zeros' in coerced['problems'][0]
    assert read_file(data, 'Leave.xlsx')['rows'][1]['cells'] == {0: '123', 1: '2025-12-09'}


def test_leave_return_preserves_text_blanks_and_rejects_ambiguous_dates(client_modules):
    from .test_client_sheet_paste import node

    header = ['Action', 'Until', 'Staff number', 'Leave type', 'From', 'New until']
    row = ['Amend', '2027-04-02', '00123', 'Annual', '2027-04-01', '2027-04-05']
    inputs = [{'header': header, 'rows': [{'number': 4, 'cells': cells, 'problems': {}},
               {'number': 7, 'cells': ['', *row[1:-1]], 'problems': {}}]} for cells in (
                   row, [*row[:-1], '04/05/2027'], ['Withdraw', '01/02/2027', *row[2:-1]],
                   ['Remove', *row[1:-1]])]
    inputs.append({**inputs[0], 'header': [*header, 'Action']})
    inputs.append({**inputs[0], 'header': [*header, 'Private reason']})
    result = node(client_modules, 'leave_return.js',
                  'input.map(x=>{try{return m.leaveLines(x)}catch(e){return e.message}})', inputs)
    assert result[0] == [{'action': 'amend', 'row': 4, 'first': '2027-04-01', 'last': '2027-04-02',
                          'staff_number': '00123', 'leave_type': 'Annual', 'new_last': '2027-04-05'}]
    assert all('YYYY-MM-DD' in error for error in result[1:3])
    assert 'Amend or Withdraw' in result[3]
    assert all('headings' in error for error in result[4:])


def test_merged_withdrawal_does_not_repeat_on_other_rows():
    from apps.api.errors import Problem
    from apps.api.services.leave_import import read_file
    from .test_excel_parser_sc03 import xlsx

    data = xlsx([('Changes', None, {'A1': 'Action', 'A2': 'Withdraw'}, ['A2:A3'])])
    with pytest.raises(Problem, match='unmerged cells'):
        read_file(data, 'Changes.xlsx', corrections=True)

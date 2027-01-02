"""Excel leave corrections use revision-bound bulk handlers, including their existing Undo."""
from datetime import datetime
from uuid import uuid4

import pytest

from apps.api import models as m
from apps.api.db import transaction
from packages.domain.time import aware
from .governance_support import identity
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
    change = resolve(h, {**line, 'row': 3, 'leave_type': other['name']}, line)
    checked = preview(h, ROLE, change)
    h.command(ROLE, 'availability.update', {'end': '2027-04-04T00:00:00+02:00', 'reason': 'Another edit'},
              leave['id'], leave['revision'])
    stale = h.command(ROLE, 'bulk.apply', change, expected_fingerprint=checked['source_fingerprint'], status=409)
    assert stale['error']['code'] == 'STALE_PREVIEW'
    assert stale['error']['details'] == {'failed_index': 1}


def test_leave_return_offers_only_supported_actions_and_keeps_own_row_blocked(h):
    values, leave, line, _ = example(h)
    second = h.command(ROLE, 'availability.record', {**values, 'person_id': h.seed['people'][1]})['record']
    identity(h, 'own_leave', ['coordinator'], person=values['person_id'])
    change = resolve(h, {**line, 'action': 'amend', 'new_last': '2027-04-05'},
                     {**line, 'row': 9, 'staff_number': '00124'})
    ordinary = preview(h, 'own_leave', {k: v for k, v in change.items() if k != 'leave_return'})
    options = {r['id'] for r in ordinary['items'][0]['issues'][0]['resolutions']}
    assert options == {'skip', 'send_for_approval'}
    for option in options:
        response = h.client('own_leave').post('/api/commands/preview', json={
            'kind': 'bulk.apply', 'payload': {**change, 'resolutions': {'0': option}}})
        assert response.status_code == 422 and response.json()['error']['code'] == 'LEAVE_RETURN'
    checked = preview(h, 'own_leave', change)
    assert [row['result'] for row in checked['items']] == ['problem', 'ready']
    for issue in [checked['items'][0]['issues'][0], checked['groups'][0]]:
        assert issue['code'] == 'SELF_APPROVAL' and not issue['fixable_here']
        assert not issue.get('resolutions') and not issue.get('handoff')
    saved = h.command('own_leave', 'bulk.apply', {**change, 'apply_ready_only': True},
                      expected_fingerprint=checked['source_fingerprint'])
    assert [row['result'] for row in saved['items']] == ['skipped', 'changed']
    assert saved['count'] == 1 and saved['counts']['skipped'] == saved['counts']['changed'] == 1
    assert not saved['staged'] and saved['staged_count'] == 0
    assert 'different coordinator' in saved['items'][0]['issues'][0]['message']
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Availability, leave['id']).revision == leave['revision']
        assert db.get(m.Availability, second['id']).retracted
    h.command('own_leave', **saved['undo'])
    with transaction(h.app.state.engine) as db:
        assert db.get(m.Availability, leave['id']).revision == leave['revision']
        assert not db.get(m.Availability, second['id']).retracted


def test_archived_text_only_leave_requires_an_active_replacement(h):
    values, leave, line, other = example(h)
    with transaction(h.app.state.engine, write=True) as db:
        kind = db.get(m.LeaveType, values['leave_type_id'])
        kind.active = False
        record = db.get(m.Availability, leave['id'])
        record.leave_type_id, record.leave_type = None, kind.name
    edit = {**line, 'action': 'amend', 'new_last': '2027-04-05'}
    error = h.client(ROLE).post(URL, json=[edit]).json()['error']
    assert error['code'] == 'LEAVE_TYPE'
    assert error['message'] == ('Row 8: this archived type is stored as text. Choose an active New type '
                                'or remove this row and review it in Leave & availability.')
    item, = resolve(h, {**edit, 'new_type': other['name']})['items']
    assert item['payload']['leave_type_id'] == other['id']


def test_leave_return_keeps_archived_type_for_date_edits_only(h):
    values, leave, line, other = example(h)
    with transaction(h.app.state.engine, write=True) as db:
        for type_id in (values['leave_type_id'], other['id']):
            kind = db.get(m.LeaveType, type_id)
            kind.active = False
            kind.counts_as_unavailable = not leave['counts_as_unavailable']
    edit = {**line, 'action': 'amend', 'new_last': '2027-04-05'}
    refused = h.client(ROLE).post(URL, json=[{**edit, 'new_type': other['name']}])
    assert refused.json()['error']['code'] == 'LEAVE_TYPE'
    change = resolve(h, edit)
    checked = preview(h, ROLE, change)
    assert checked['items'][0]['result'] == 'ready'
    saved = h.command(ROLE, 'bulk.apply', change, expected_fingerprint=checked['source_fingerprint'])
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Availability, leave['id'])
        assert row.leave_type_id == values['leave_type_id'] and not row.manual_type_override
        assert row.counts_as_unavailable == leave['counts_as_unavailable']
        assert aware(row.end) == datetime.fromisoformat('2027-04-06T00:00:00+02:00')
    h.command(ROLE, **saved['undo'])


def test_leave_return_explains_occupied_and_previously_withdrawn_dates(h):
    values, _, line, _ = example(h)
    other = h.command(ROLE, 'availability.record', {**values, 'end': '2027-04-06T00:00:00+02:00'})['record']
    move = {**line, 'action': 'amend', 'new_last': '2027-04-05'}
    occupied = {**line, 'row': 2, 'last': move['new_last']}

    def conflict(*lines):
        refused = h.client(ROLE).post('/api/commands/preview', json={'kind': 'bulk.apply', 'payload': resolve(h, *lines)})
        assert refused.status_code == 409 and refused.json()['error']['code'] == 'LEAVE_CONFLICT'
        return refused.json()['error']['message']

    assert 'move it first' in conflict(move, {**occupied, 'action': 'amend', 'new_last': '2027-04-06'})
    assert 'move it first' in conflict(occupied, move)
    h.command(ROLE, 'availability.retract', {'reason': 'Wrong dates'}, other['id'], other['revision'])
    assert 'previously withdrawn' in conflict(move)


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


@pytest.mark.parametrize('separator', [',', '\t'])
def test_paste_counts_blank_rows_before_headings_and_between_records(client_modules, separator):
    from .test_client_sheet_paste import node

    header = separator.join(['Staff number', 'Leave type', 'From', 'Until', 'Action'])
    row = separator.join(['00123', 'Annual', '2027-04-01', '2027-04-02', 'Withdraw'])
    pasted = f'\r\n{header}\r\n\r\n{row}\r\n  \r\n{row}'
    accepted, refused = node(client_modules, 'leave_return.js',
        'input.map(x=>{try{return m.leaveLines(x).map(r=>r.row)}catch(e){return e.message}})',
        [pasted, pasted.removesuffix('Withdraw') + 'Delete'])
    assert accepted == [4, 6]
    assert refused == 'Row 6: enter Amend or Withdraw in Action.'


def test_merged_withdrawal_does_not_repeat_on_other_rows():
    from apps.api.errors import Problem
    from apps.api.services.leave_import import read_file
    from .test_excel_parser_sc03 import xlsx

    data = xlsx([('Changes', None, {'A1': 'Action', 'A2': 'Withdraw'}, ['A2:A3'])])
    with pytest.raises(Problem, match='unmerged cells'):
        read_file(data, 'Changes.xlsx', corrections=True)


def test_sheet_row_errors_survive_stale_preview_and_apply(client_modules):
    from .test_client_bulk_permissions import _run_node
    from .test_client_withdraw_confirmation import DOM_EXTRAS

    out = _run_node(client_modules, {'bulk': 'bulk.js', 'change': 'bulk_change.js', 'table': 'table_view.js'},
                    DOM_EXTRAS + r"""
table.setTableAccount('account','dept');
bulk.setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id});
const shell=document.createElement('div'),main=document.createElement('main');
shell.className='shell';main.id='main';shell.append(main);document.body.append(shell);
const items=['a','b'].map((target_id,index)=>({target_id,index,result:'ready',item_kind:'availability.update'}));
const conflict={code:'LEAVE_CONFLICT',message:'Check dates.',details:{failed_index:1}};
const stale={code:'STALE_PREVIEW',message:'Check again.',details:{failed_index:0}};
const blocked={...items[1],result:'problem',issues:[{code:'SELF_APPROVAL',message:'Unavailable',fixable_here:false}]};
const replies=[conflict,null,conflict,stale,conflict,null];
globalThis.fetch=async (path,init)=>{
  const reply=(data,status=200)=>new Response(JSON.stringify(data),{status,headers:{'Content-Type':'application/json'}});
  if(!path.startsWith('/api/commands'))return reply({settings:{bulk_direct_max:0},views:[],defaults:{}});
  const error=replies.shift();
  if(error)return reply({error},409);
  if(path.endsWith('/preview'))return reply({source_fingerprint:'checked',items:replies.length?items:[items[0],blocked]});
  if(JSON.parse(init.body).payload.apply_ready_only){
    document.querySelector('.dock-panel').remove();
    return reply({items:[{...items[0],result:'changed'},{...blocked,result:'skipped'}],staged_count:0});
  }
  throw new Error('Expected only ready rows');
};
const review=()=>change.runBulk({collection:'availability',noun:['entry','entries'],review:true,
  body:{items,leave_return:true,reason:'Leave changes'},sheetRowOf:id=>id==='b'?7:2});
try{await review();}catch(e){out.initial=e.message;}
await review();await settle();
const stage=document.querySelector('.bulk-stage'),apply=()=>stage.querySelector('.bulk-foot button.primary');
const again=()=>stage.querySelector('.bulk-stale button');
const press=async b=>{b.click();await settle();};
await press(apply());out.apply=stage.querySelector('[role=alert]').textContent;
await press(apply());out.stale=apply().disabled;
out.staleRow=stage.querySelector('[role=alert]').textContent;
await press(again());out.again=stage.querySelector('[role=alert]').textContent;
out.blocked=apply().disabled;
if(again()){await press(again());out.recovered=!apply().disabled&&!again()&&!stage.querySelector('[role=alert]');}
await press(apply());out.toast=document.querySelector('#toast-tray .toast').textContent;
""")
    assert out == {'initial': 'Row 7: Check dates.', 'apply': 'Row 7: Check dates.', 'again': 'Row 7: Check dates.',
                   'staleRow': 'Row 2: Check again.', 'toast': '1 entry changed · 1 skipped',
                   'stale': True, 'blocked': True, 'recovered': True}

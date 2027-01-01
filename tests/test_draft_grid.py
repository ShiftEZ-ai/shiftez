"""Draft Excel uses the same batch, admission, receipt and one-step Undo as the planner."""
from copy import deepcopy
from dataclasses import replace

import pytest
from sqlalchemy import select

from apps.api import models as m
from apps.api.auth import session_actor
from apps.api.db import transaction
from apps.api.errors import Problem
from apps.api.services import bulk, draft_grid, draft_workbook as book
from apps.api.snapshots import workspace_shifts
from packages.contracts import schemas as s
from packages.domain.schedule_export import XLSX_MEDIA

from .governance_support import identity
from .test_bulk_single_commands import availability
from .test_draft_workbook import sheets
from .test_schedule_export import draft_source, events
from .test_score_check_parser import workbook
from .unit_seed import SqliteScenarioPool, fast_shift, fast_workspace, restore_scenario


@pytest.fixture(scope='module')
def pool(tmp_path_factory, database_template):
    pool = SqliteScenarioPool(tmp_path_factory.mktemp('draft-grid'), *database_template)
    try:
        yield pool
    finally:
        pool.close()


def scope(workspace):
    return {'source': draft_source(workspace), 'range': {'start': workspace['starts_on'], 'end': workspace['ends_on']}}


def seed(h):
    with transaction(h.app.state.engine, write=True) as db:
        for pid, name in zip(h.seed['people'], ('First', 'Second', 'Third'), strict=True):
            person = db.get(m.Person, pid)
            person.display_name = name
            person.short_code = name[:2].upper()
            person.work_phone = 'Private contact'
    first = fast_shift(h, fast_workspace(h, 'October draft'))
    second = fast_shift(h, first['workspace'], '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
    return scope(second['workspace'])


@pytest.fixture
def month(pool):
    h = pool.prepare_test()
    value = restore_scenario(h, 'month', seed)
    return h, value, download(h, value)


def download(h, value):
    response = h.client('coordinator').post(s.DRAFT_GRID_DOWNLOAD_PATH, json=value)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == XLSX_MEDIA and 'attachment;' in response.headers['content-disposition']
    assert response.headers['cache-control'] == 'private, no-store'
    return response.content


def edited(data, **changes):
    cells = sheets(data)
    cells[book.GRID].update(changes)
    return workbook(cells)


def preview(h, data, status=200):
    response = h.client('coordinator').post(s.DRAFT_GRID_PREVIEW_PATH, files={'file': ('private.xlsx', data)})
    assert response.status_code == status, response.text
    assert 'private.xlsx' not in response.text and 'Private contact' not in response.text
    assert 'no-store' in response.headers['cache-control']
    return response.json()


def state(h, value):
    with transaction(h.app.state.engine) as db:
        ws = db.get(m.Workspace, value['source']['id'])
        assert ws.status == 'draft' and not db.scalar(select(m.Publication.id))
        return ws.revision, workspace_shifts(db, ws.id)


def apply(h, command, key=None, status=200):
    result = h.client('coordinator').post('/api/commands', headers={'idempotency-key': key or m.uid()}, json=command)
    assert result.status_code == status, result.text
    return result.json()


def test_download_preview_mixed_batch_idempotent_merge_and_one_undo(month):
    h, value, data = month
    event, = events(h)
    assert event.target_id == value['source']['id']
    assert event.detail == {**value['range'], 'revision': value['source']['revision'], 'source': 'draft',
                            'row_count': 2, 'format': 'xlsx'}
    assert 'Private contact' not in str(sheets(data))
    before = state(h, value)
    unchanged = preview(h, data)
    assert unchanged['command'] is None and unchanged['changed'] == unchanged['issues'] == []
    assert unchanged['unchanged'] == 4
    edited_data = edited(data, I2='TH', I3='Second', J2=book.REMOVE)
    checked = preview(h, edited_data)
    assert checked['source'] == value['source'] and checked['range'] == value['range']
    assert checked['source_name'] == 'October draft' and checked['unchanged'] == 1
    assert not checked['issues'], checked
    assert [(item['cell_ref'], item['action'], item['before'], item['after'], item['item_index'])
            for item in checked['changed']] == [
        ('Assignments!I2', 'replace', 'First', 'Third', 0),
        ('Assignments!J2', 'remove', 'First', None, 1),
        ('Assignments!I3', 'add', None, 'Second', 0)]
    assert state(h, value) == before and len(events(h)) == 1
    command = checked['command']
    assert command['kind'] == 'bulk.apply' and command['expected_fingerprint']
    assert 'participants' not in str(command) and 'override_reason' not in str(command)
    key = m.uid()
    result = apply(h, command, key)
    assert result['counts']['changed'] == 2
    assert len(result['undo']['payload']['items']) == 1
    after = state(h, value)
    assert [{p['person_id'] for p in row['participants']} for row in after[1]] == [set(h.seed['people'][1:]), set()]
    assert apply(h, command, key)['batch_id'] == result['batch_id']
    assert state(h, value) == after
    apply(h, result['undo'])
    assert state(h, value)[1] == before[1]


def test_invalid_or_missing_cells_never_apply_other_edits(month):
    h, value, data = month
    before = state(h, value)
    for changes, code in [({'I2': ''}, 'blank_assignment'), ({'I3': 'Unknown private name'}, 'unknown_person'),
                          ({'H2': ''}, 'wrong_slots'), ({'D2': 'Modified'}, 'changed_duty')]:
        result = preview(h, edited(data, J2=book.REMOVE, **changes))
        assert result['issues'][0]['code'] == code
        assert result['command'] is None and not result['changed'] and 'Unknown private name' not in str(result)
    assert state(h, value) == before


def test_apply_refuses_partial_or_retargeted_choices_and_stale_revisions(month):
    h, value, data = month
    before = state(h, value)
    changes = edited(data, I2='Second', J2=book.REMOVE)
    command = preview(h, changes)['command']
    assert apply(h, {**command, 'expected_fingerprint': None}, status=428)['error']['code'] == 'PREVIEW_REQUIRED'
    incomplete = deepcopy(command)
    del incomplete['payload']['draft_grid']['edits'][1]['covering_id']
    assert apply(h, incomplete, status=422)['error']['code']
    partial = {**command, 'payload': {**command['payload'], 'only': [0]}}
    assert apply(h, partial, status=422)['error']['code']
    tampered = deepcopy(command)
    tampered['payload']['draft_grid']['edits'][0]['covering_id'] = h.seed['people'][2]
    assert apply(h, tampered, status=409)['error']['code'] == 'STALE_PREVIEW'
    assert state(h, value) == before
    fast_shift(h, value['source'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    current = state(h, value)
    for result in (preview(h, changes, 409), apply(h, command, status=409)):
        assert result['error']['code'] == 'STALE_REVISION' and 'Keep your edited file' in result['error']['message']
    assert state(h, value) == current


def test_recheck_directory_even_when_draft_revision_is_current(month):
    h, value, data = month
    before = state(h, value)
    changes = edited(data, I2='Second')
    command = preview(h, changes)['command']
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][1]).display_name = 'Changed'
    assert apply(h, command, status=409)['error']['code'] == 'STALE_PREVIEW'
    result = preview(h, changes)
    assert result['issues'][0]['code'] == 'wrong_draft' and result['command'] is None
    assert state(h, value) == before


def test_new_leave_invalidates_the_review_and_is_visible_before_a_draft_merge(month):
    h, value, data = month
    changes = edited(data, I2='Second', J2=book.REMOVE)
    command = preview(h, changes)['command']
    availability(h, person_id=h.seed['people'][1])
    before = state(h, value)
    assert apply(h, command, status=409)['error']['code'] == 'STALE_PREVIEW'
    checked = preview(h, changes)
    assert checked['command'] and not checked['issues']
    assert any(issue['cell_ref'] == 'Assignments!I2' and issue['code'] == 'UNAVAILABLE'
               for issue in checked['warnings']), checked
    assert 'PRIVATE' not in str(checked)
    assert state(h, value) == before


def test_blocked_second_duty_rolls_back_first_and_rejects_the_entire_grid(month):
    h, value, data = month
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Person, h.seed['people'][1]).active = False
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1
    before = state(h, value)
    checked = preview(h, edited(data, I2=book.REMOVE, J2='Second'))
    assert checked['command'] is None and len(checked['changed']) == 2
    assert any(issue['cell_ref'] == 'Assignments!J2' and issue['code'] == 'EDIT_INVALID'
               for issue in checked['issues']), checked
    assert state(h, value) == before


def test_private_draft_and_upload_authority(month):
    h, value, data = month
    ws = h.command('coordinator', 'workspace.create', {'name': 'Synthetic private', 'starts_on': '2026-10-12',
        'ends_on': '2026-10-19', 'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    private = scope(fast_shift(h, ws, '2026-10-12T08:00:00+02:00', '2026-10-12T12:00:00+02:00')['workspace'])
    content = download(h, private)
    event = events(h)[-1]
    assert event.target_id is None and event.detail == {'private': True}
    identity(h, 'other-coordinator', ['coordinator'])
    for path, args in [(s.DRAFT_GRID_DOWNLOAD_PATH, {'json': private}),
                       (s.DRAFT_GRID_PREVIEW_PATH, {'files': {'file': ('input.xlsx', content)}})]:
        assert h.client('other-coordinator').post(path, **args).status_code == 404
        for role in ('staff', 'approver', 'auditor'):
            assert h.client(role).post(path, **args).status_code == 403
        assert h.client('coordinator').post(path, **args, headers={'x-csrf-token': ''}).status_code == 403
        assert h.client('coordinator').post(path + '?workspace_id=foreign', **args).status_code == 422
    assert len(events(h)) == 2
    assert preview(h, b'not a workbook', 422)['error']['code'] == 'INVALID_WORKBOOK'
    foreign = sheets(data)
    foreign[book.INFO]['B2'] = m.uid()
    assert preview(h, workbook(foreign), 404)['error']['code'] == 'NOT_FOUND'


def test_rebuild_requires_current_tenant_and_rejects_support_even_with_coordinator_role(month):
    h, value, data = month
    client = h.client('coordinator')
    command = preview(h, edited(data, I2='Second'))['command']
    with transaction(h.app.state.engine) as db:
        actor = session_actor(db, client.cookies['rota_session'], client.cookies['rota_csrf'], h.settings)
        for wrong, code in ((replace(actor, organisation_id=m.uid()), 'NOT_FOUND'),
                            (replace(actor, support_grant_id=m.uid()), 'SUPPORT_READ_ONLY')):
            with pytest.raises(Problem) as denied:
                draft_grid.download(db, wrong, s.DraftGridInput.model_validate(value), m.uid())
            assert denied.value.code == code
            with pytest.raises(Problem) as denied:
                draft_grid.rebuild(db, wrong, s.BulkApply.model_validate(command['payload']))
            assert denied.value.code == code


def test_late_transaction_failure_leaves_no_receipt_or_edits(month, monkeypatch):
    h, value, data = month
    before = state(h, value)
    command = preview(h, edited(data, I2='Second', J2=book.REMOVE))['command']
    native = bulk.apply

    def refuse_after_write(db, actor, command, settings):
        reply = native(db, actor, command, settings)
        assert reply['counts']['changed'] == 2
        assert workspace_shifts(db, value['source']['id']) != before[1]
        raise Problem(409, 'STALE_INPUTS', 'Synthetic failure before commit.')

    key = m.uid()
    monkeypatch.setattr(bulk, 'apply', refuse_after_write)
    assert apply(h, command, key, status=409)['error']['code'] == 'STALE_INPUTS'
    assert h.committed('coordinator', key) is None
    assert state(h, value) == before

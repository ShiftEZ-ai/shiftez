"""The coordinator stages exactly the checked workbook rows, through the real command writer."""
import json
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy import select

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts import schemas as s

from . import test_continuity_api as api
from .test_continuity_api import download, edited, preview
from .test_published_replace_hands_over import colleague
from .test_reason_stays_with_its_person import send
from .test_schedule_export import published_source
from .unit_seed import fast_publish, fast_shift, fast_workspace

pool, issued = api.pool, api.issued
PRIVATE = 'Synthetic private worksheet value'
KIND = 'publication.changes.stage'


def test_selection_limit_accepts_a_full_batch_and_rejects_one_more_row():
    rows = [{'row': n + 2, 'decision': 'not_absent'} for n in range(s.PUBLICATION_CHANGE_LIMIT)]
    value = s.ContinuitySelection(fingerprint='a' * 64, rows=rows)
    assert len(value.rows) == s.PUBLICATION_CHANGE_LIMIT
    with pytest.raises(ValidationError) as error:
        s.ContinuitySelection(fingerprint=value.fingerprint, rows=[*rows, {'row': len(rows) + 2}])
    assert error.value.errors()[0]['type'] == 'too_long'


def stage(h, data, review, rows, *, key=None, status=200, role='coordinator', **fields):
    selection = {'fingerprint': review['fingerprint'], 'rows': rows, **fields}
    response = h.client(role).post(s.CONTINUITY_STAGE_PATH, files={'file': (PRIVATE, data)},
        data={'selection': json.dumps(selection)}, headers={'idempotency-key': key or str(uuid4())})
    assert response.status_code == status, response.text
    assert PRIVATE not in response.text
    return response.json() if status == 200 else response.json()['error']


def untouched(h, source, shifts):
    assert h.get('coordinator', '/api/publications/' + source['id'])['snapshot']['shifts'] == shifts
    with transaction(h.app.state.engine) as db:
        assert not db.scalar(select(m.PublicationChangeList.id))
        assert not db.scalar(select(m.Workspace.id).where(m.Workspace.base_publication_id == source['id']))
        assert not db.scalar(select(m.CommandReceipt.id).where(m.CommandReceipt.command_kind == KIND))
        assert not db.scalar(select(m.DefinitionHistory.id).where(m.DefinitionHistory.kind == 'publication_change_lists'))


def test_draft_preserves_history_replays_once_and_undo_uses_the_same_list(issued, caplog):
    h, source, shifts = issued
    original = download(h, source)
    data = edited(original, H2='Th', I2='Replace', H3='Th', I3='Replace')
    review, key = preview(h, data), str(uuid4())
    rows = [{'row': 3, 'decision': 'sick'}, {'row': 2, 'decision': 'not_absent'}]
    result = stage(h, data, review, rows, key=key)
    assert result['publication_id'] == source['id'] and result['staged_rows'] == [2, 3]
    assert result['held_rows'] == result['issue_rows'] == result['unselected_rows'] == []
    cover, absent = result['changes']
    assert cover['kind'] == 'replace' and cover['person_id'] == h.seed['people'][2] and not cover['records_absence']
    assert absent['kind'] == 'replace' and absent['records_absence']
    assert result['workspace']['status'] == cover['status'] == absent['status'] == 'draft'
    assert h.get('coordinator', '/api/publications/' + source['id'])['snapshot']['shifts'] == shifts
    assert result == stage(h, data, review, rows, key=key)
    assert h.get('coordinator', '/api/commands/' + key)['result'] == result
    for file, choices in [(original, rows), (data, rows[:1])]:
        assert stage(h, file, review, choices, key=key, status=409)['code'] == 'IDEMPOTENCY_CONFLICT'
    assert stage(h, data, review, rows, status=409)['code'] == 'CONTINUITY_STALE'
    with transaction(h.app.state.engine) as db:
        receipt, = db.scalars(select(m.CommandReceipt).where(m.CommandReceipt.command_kind == KIND))
        audit, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == KIND))
        assert audit.actor_id == receipt.actor_id == h.seed['identities']['coordinator']
        assert audit.target_id == source['id'] and audit.detail['receipt_id'] == receipt.id == result['receipt_id']
        assert PRIVATE not in str([receipt.result, audit.reason, audit.detail, [vars(record) for record in caplog.records]])
        assert not db.scalar(select(m.Availability.id).where(m.Availability.kind == 'actual_absence'))
    undone = h.command('coordinator', 'publication.change.undo', {'change_id': absent['id'], 'reason': 'Undo'},
                       target=source['id'], revision=result['workspace']['revision'])
    assert [c['status'] for c in undone['changes']] == ['draft', 'withdrawn']


def test_empty_invalid_or_changed_selections_cannot_forge_duties_or_decisions(issued):
    h, source, shifts = issued
    original = download(h, source)
    data = edited(original, H2='Th', I2='Replace', I3='Absent')
    review = preview(h, data)
    choice = {'row': 2, 'decision': 'other'}
    blank = preview(h, original)
    for file, seen, rows in [
        (original, blank, [choice]), (data, review, []), (data, review, [choice, choice]),
        (data, review, [choice, {'row': 7}]), (data, review, [{'row': 2}]), (data, review, [{'row': 3}]),
        (data, review, [{'row': 3, 'decision': 'not_absent'}]), (data, review, [{**choice, 'decision': PRIVATE}]),
        (data, review, [{**choice, 'row': '2'}]), (data, review, [{**choice, 'person_id': h.seed['people'][1]}]),
    ]:
        error = stage(h, file, seen, rows, status=422)
        assert error['code'] in {'CONTINUITY_SELECTION', 'ABSENCE_DECISION_REQUIRED'}
    assert stage(h, data, review, [choice], target_id=source['id'], status=422)['code'] == 'CONTINUITY_SELECTION'
    for changed in (edited(original, H2='Third', I2='Replace', I3='Absent'), original):
        assert stage(h, changed, review, [choice], status=409)['code'] == 'CONTINUITY_STALE'
    untouched(h, source, shifts)


def test_authorization_upload_and_command_guards_precede_any_staging(issued):
    h, source, shifts = issued
    data = edited(download(h, source), H2='Th', I2='Extra')
    review = preview(h, data)
    assert stage(h, data, review, [{'row': 2, 'decision': 'other'}], status=422)['code'] == 'ABSENCE_DECISION_REQUIRED'
    assert stage(h, data, review, [{'row': 2}], status=403, role='staff')['code'] == 'FORBIDDEN'
    client = h.client('coordinator')
    files = {'file': (PRIVATE, data)}
    form = {'selection': json.dumps({'fingerprint': review['fingerprint'], 'rows': [{'row': 2}]})}
    for headers, status in [({}, 428), ({'x-csrf-token': ''}, 403),
                            ({'content-length': str(2 * s.SCORE_CHECK_LIMITS['file_bytes'])}, 413)]:
        assert client.post(s.CONTINUITY_STAGE_PATH, files=files, data=form, headers=headers).status_code == status
    duplicate = form['selection'].replace('"row": 2', '"row": 3, "row": 2')
    for fields in [{}, {'selection': PRIVATE}, {**form, 'person_id': PRIVATE}, {'selection': duplicate}]:
        response = client.post(s.CONTINUITY_STAGE_PATH, files=files, data=fields)
        assert response.status_code == 422 and PRIVATE not in response.text
    assert h.command('coordinator', KIND, form, status=422)['error']['code'] == 'UPLOAD_MULTIPART'
    untouched(h, source, shifts)
    result = stage(h, data, review, [{'row': 2}])
    assert result['changes'][0]['kind'] == 'add' and result['changes'][0]['person_id'] == h.seed['people'][2]


def test_combined_mandatory_rest_failure_rolls_back_every_row(issued):
    h, source, shifts = issued
    rule = h.policy({'kind': 'min_rest', 'hours': 24}, {})
    data = edited(download(h, source), H2='Th', I2='Replace', H3='Th', I3='Replace')
    review = preview(h, data)
    assert [r['row'] for r in review['changed']] == [2, 3]
    error = stage(h, data, review, [{'row': n, 'decision': 'not_absent'} for n in (2, 3)], status=422)
    assert error['code'] == 'VALIDATION_FAILED'
    assert any(f['code'] == 'MIN_REST' and f['rule_id'] == rule['id'] for f in error['details']['findings'])
    untouched(h, source, shifts)


def test_changed_safety_and_held_rows_are_rechecked(issued):
    h, source, shifts = issued
    source_file = download(h, source)
    data = edited(source_file, H2='Th', I2='Replace', I3='Absent')
    early = preview(h, data)
    first, second = [{'row': n, 'decision': 'other'} for n in (2, 3)]
    h.command('coordinator', 'availability.record', {'person_id': h.seed['people'][2], 'start': shifts[0]['start'],
        'end': shifts[0]['end'], 'kind': 'actual_absence', 'private_reason': 'Synthetic absence'})
    assert stage(h, data, early, [second], status=409)['code'] == 'CONTINUITY_STALE'
    current = preview(h, data)
    assert current['held'][0]['row'] == 2
    assert stage(h, data, current, [first, second], status=422)['code'] == 'CONTINUITY_SELECTION'
    untouched(h, source, shifts)
    assert stage(h, data, current, [second])['held_rows'] == [2]


def test_only_selected_rows_and_no_private_file_data_in_receipts(issued, caplog):
    h, source, _ = issued
    data = edited(download(h, source), H2=PRIVATE, I2='Replace', I3='Absent')
    current = preview(h, data)
    result = stage(h, data, current, [{'row': 3, 'decision': 'emergency'}])
    assert result['issue_rows'] == [2] and result['staged_rows'] == [3]
    with transaction(h.app.state.engine) as db:
        receipt = db.get(m.CommandReceipt, result['receipt_id'])
        audit, = db.scalars(select(m.AuditEvent).where(m.AuditEvent.action == KIND))
        assert PRIVATE not in str([receipt.result, audit.reason, audit.detail, [vars(record) for record in caplog.records]])


@pytest.mark.parametrize('recorded, outstanding', [(2, 3), (3, 2)])
def test_only_outstanding_replacement_stages_on_successor(pool, recorded, outstanding):
    h = pool.prepare_test()
    people = api.name_people(h)
    cover = {2: people['Third'], 3: colleague(h, 'Fourth')}
    w = fast_shift(h, fast_workspace(h), people=h.seed['people'][:2])['workspace']
    pub = fast_publish(h, w)['publication_id']
    original = download(h, published_source(h, pub))
    names = api.cells(original)
    data = edited(original, H2='Third', I2='Replace', H3='Fourth', I3='Replace')
    assert [r['related_rows'] for r in preview(h, data)['changed']] == [[2, 3], [2, 3]]

    def place(publication, row):
        shift, = h.get('coordinator', f'/api/publications/{publication}')['snapshot']['shifts']
        person = people[names[f'G{row}']]
        seat, = [p for p in shift['participants'] if p['person_id'] == person]
        return shift['id'], seat['id']

    shift, seat = place(pub, recorded)
    changed = h.command('coordinator', 'publication.change', {
        'kind': 'replace', 'shift_id': shift, 'assignment_id': seat, 'person_id': cover[recorded],
        'absence_reason': '', 'reason': 'Arrange cover in the portal'}, target=pub, hydrate_validation=False)
    successor = api.approve_and_publish(h, send(h, pub, changed))
    review = preview(h, data)
    assert review['target']['id'] == successor and review['stage_blocker'] is None
    assert [(r['row'], r['code']) for r in review['held']] == []
    assert review['issues'] == []
    done, = review['recorded']
    todo, = review['changed']
    assert (done['row'], done['related_rows'], done['code']) == (recorded, [recorded], 'already_recorded')
    assert (todo['row'], todo['related_rows'], todo['status'], todo['required_decision']) == (
        outstanding, [outstanding], 'ready', 'absence_or_not_absent')
    refused = stage(h, data, review, [{'row': recorded, 'decision': 'not_absent'}], status=422)
    assert refused['code'] == 'CONTINUITY_SELECTION'
    result = stage(h, data, review, [{'row': outstanding, 'decision': 'not_absent'}])
    assert result['publication_id'] == successor and result['staged_rows'] == [outstanding]
    pending = h.get('coordinator', f'/api/publications/{successor}/pending-changes')
    change, = pending['changes']
    assert change['status'] == pending['workspace']['status'] == 'draft'
    assert change['kind'] == 'replace' and not change['records_absence']
    assert change['person_id'] == cover[outstanding]
    assert (change['shift_id'], change['assignment_id']) == place(successor, outstanding)


def test_linked_rows_cannot_split_or_restage_unsent_work(h):
    w = fast_shift(h, fast_workspace(h), people=h.seed['people'][:2])['workspace']
    pub = fast_publish(h, w)['publication_id']
    data = edited(download(h, published_source(h, pub)), I2='Absent', I3='Absent')
    review = preview(h, data)
    assert review['changed'][0]['related_rows'] == [2, 3]
    rows = [{'row': n, 'decision': 'sick'} for n in (2, 3)]
    assert stage(h, data, review, rows[:1], status=422)['code'] == 'CONTINUITY_RELATED'
    assert not h.get('coordinator', f'/api/publications/{pub}/pending-changes')['workspace']
    result = stage(h, data, review, rows)
    assert result['staged_rows'] == [2, 3]
    assert stage(h, data, preview(h, data), rows, status=409)['code'] == 'CONTINUITY_BLOCKED'


def test_mixed_uncovered_draft_is_refused_and_other_pending_changes_stay_separate(issued):
    h, source, shifts = issued
    data = edited(download(h, source), H2='Th', I2='Replace', I3='Absent')
    review = preview(h, data)
    rows = [{'row': 2, 'decision': 'not_absent'}, {'row': 3, 'decision': 'sick'}]
    error = stage(h, data, review, rows, status=422)
    assert error['code'] == 'VALIDATION_FAILED'
    assert any(f['code'] == 'COVERAGE_GAP' for f in error['details']['findings'])
    untouched(h, source, shifts)
    first = stage(h, data, review, rows[:1])
    assert first['unselected_rows'] == [3]
    refreshed = preview(h, data)
    assert refreshed['stage_blocker'] == 'unsent_changes' and refreshed['changed'][0]['row'] == 3
    assert stage(h, data, refreshed, rows[1:], status=409)['code'] == 'CONTINUITY_BLOCKED'
    pending = h.get('coordinator', '/api/publications/' + source['id'] + '/pending-changes')
    assert [c['id'] for c in pending['changes']] == [first['changes'][0]['id']]


def test_overlapping_transfer_needs_both_rows_and_no_absence(h):
    source, _ = api.issue(h, overlap=True)
    pub = source['id']
    first, _, third = h.seed['people']
    data = edited(download(h, source), H2='Third', I2='Replace', H3='First', I3='Extra')
    review = preview(h, data)
    assert [r['related_rows'] for r in review['changed']] == [[2, 3], [2, 3]]
    join = {'row': 3}
    assert stage(h, data, review, [join], status=422)['code'] == 'CONTINUITY_RELATED'
    error = stage(h, data, review, [{'row': 2, 'decision': 'sick'}, join], status=422)
    assert error['code'] == 'VALIDATION_FAILED'
    assert not h.get('coordinator', f'/api/publications/{pub}/pending-changes')['workspace']
    result = stage(h, data, review, [{'row': 2, 'decision': 'not_absent'}, join])
    assert [(c['kind'], c['person_id']) for c in result['changes']] == [('replace', third), ('add', first)]

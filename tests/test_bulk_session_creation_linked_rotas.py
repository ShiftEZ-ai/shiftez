"""One batch may add sessions to a draft and to the earlier draft it uses as context: each check counts them all."""
from types import SimpleNamespace

import pytest
from sqlalchemy import event

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import bulk, planning
from .test_bulk import REASON, preview
from .test_manual_attachment_pairing import pairing_setup


DATABASES = ['h', pytest.param('pg', marks=pytest.mark.postgres)]


def rests(findings):
    return [f for f in findings if f['code'] == 'MIN_REST' and f['severity'] == 'error']


def linked(h, *weeks):
    """Drafts of one week each, every one with the draft before it as context; 11 hours of rest are mandatory."""
    h.policy({'kind': 'min_rest', 'hours': 11})
    drafts = []
    for start, end in weeks:
        draft = h.workspace(f'Synthetic week of {start}', start, end)
        if drafts:
            draft = h.command('coordinator', 'workspace.context', {
                'context_draft_id': drafts[-1]['id'], 'reason': 'Synthetic context'}, draft['id'], draft['revision'])['workspace']
        drafts.append(draft)
    return drafts


def open_duty(h):
    return h.configure('assignment_types', {'name': 'Synthetic open duty', 'starts_on': '2020-01-01',
                                            'definition': {'requirements': [{'minimum': 0}]}})['record']['id']


def creation(h, draft, duty, day, start, end, person):
    start, end = f'{day}T{start}:00+02:00', f'{day}T{end}:00+02:00'
    return {'item_kind': 'shift.create', 'target_id': draft['id'], 'expected_revision': draft['revision'], 'payload': {
        'workspace_id': draft['id'], 'assignment_type_id': duty, 'location_id': h.seed['locations'][0],
        'service_ids': [h.seed['services'][0]], 'start': start, 'end': end, 'attributes': {},
        'participants': [{'person_id': person, 'start': start, 'end': end}]}}


def whole_check(h, draft):
    with transaction(h.app.state.engine) as db:
        return planning.revalidate(db, db.get(m.Workspace, draft['id']), store=False)


def record_checks(monkeypatch):
    checked, original = [], planning.revalidate

    def revalidate(db, workspace, *args, **kwargs):
        checked.append(workspace.id)
        return original(db, workspace, *args, **kwargs)

    monkeypatch.setattr(planning, 'revalidate', revalidate)
    return checked


@pytest.mark.parametrize('database', DATABASES)
@pytest.mark.parametrize('order', ['LEL', 'LE', 'EL'])
def test_a_rest_breach_over_two_linked_drafts_is_stored_and_refused_in_every_order(request, database, order):
    h = request.getfixturevalue(database)
    person, other = h.seed['people'][:2]
    earlier, later = linked(h, ('2026-10-12', '2026-10-19'), ('2026-10-19', '2026-10-26'))
    duty = open_duty(h)
    evening = creation(h, earlier, duty, '2026-10-18', '18:00', '22:00', person)
    morning = creation(h, later, duty, '2026-10-19', '05:00', '08:00', person)
    items = {'LEL': [creation(h, later, duty, '2026-10-22', '08:00', '12:00', other), evening, morning],
             'LE': [morning, evening], 'EL': [evening, morning]}[order]
    body = {'items': items, 'reason': REASON}

    checked = preview(h, 'coordinator', body)
    replies = [reply for item in checked['items'] for reply in item['results'] if reply['workspace']['id'] == later['id']]
    assert replies and all((reply['validation']['valid'], reply['validation']['error_count']) == (False, 1) for reply in replies)
    assert len(rests(checked['warnings'])) == 1
    assert h.detail(earlier)['shifts'] == h.detail(later)['shifts'] == []

    applied = h.command('coordinator', 'bulk.apply', body)
    assert len(rests(applied['warnings'])) == 1
    detail, fresh = h.detail(later), whole_check(h, later)
    stored = detail['workspace']['validation']
    assert len(rests(stored['findings'])) == len(rests(fresh['findings'])) == 1
    assert stored['valid'] is False and stored['error_count'] == fresh['error_count']
    assert stored['fingerprint'] == fresh['fingerprint'] == detail['current_fingerprint']
    assert h.detail(earlier)['workspace']['validation']['valid'] is True

    refused = h.lifecycle(detail['workspace'], 'submit', status=409)['error']
    assert refused['code'] == 'CONTEXT_DRAFT_UNPUBLISHED'
    h.publish(h.detail(earlier)['workspace'])
    current = h.detail(later)['workspace']
    refused = h.lifecycle(current, 'submit', status=422)['error']
    assert refused['code'] == 'VALIDATION_FAILED' and len(rests(refused['details']['findings'])) == 1
    for action, role in (('approve', 'approver'), ('publish', 'coordinator')):
        assert h.lifecycle(current, action, role, status=409)['error']['code'] == 'WORKFLOW_STATE'


@pytest.mark.parametrize('database', DATABASES)
def test_a_chain_of_context_drafts_is_checked_from_its_first_draft(request, database, monkeypatch):
    h = request.getfixturevalue(database)
    first, second = h.seed['people'][:2]
    a, b, c = linked(h, ('2026-10-05', '2026-10-12'), ('2026-10-12', '2026-10-19'), ('2026-10-19', '2026-10-26'))
    duty = open_duty(h)
    items = [creation(h, c, duty, '2026-10-19', '05:00', '08:00', second),
             creation(h, b, duty, '2026-10-18', '18:00', '22:00', second),
             creation(h, b, duty, '2026-10-12', '05:00', '08:00', first),
             creation(h, a, duty, '2026-10-11', '18:00', '22:00', first)]
    checked = record_checks(monkeypatch)
    h.command('coordinator', 'bulk.apply', {'items': items, 'reason': REASON})
    assert checked == [a['id'], b['id'], c['id']]
    for draft, breaches in ((a, 0), (b, 1), (c, 1)):
        detail, fresh = h.detail(draft), whole_check(h, draft)
        stored = detail['workspace']['validation']
        assert len(rests(stored['findings'])) == len(rests(fresh['findings'])) == breaches
        assert stored['fingerprint'] == fresh['fingerprint'] == detail['current_fingerprint']


def test_one_rota_is_still_written_and_checked_once(h, monkeypatch):
    [draft] = linked(h, ('2026-10-12', '2026-10-19'))
    duty, inserts, checked = open_duty(h), [], record_checks(monkeypatch)

    def statement(connection, cursor, sql, parameters, context, executemany):
        if sql.startswith(('INSERT INTO shifts ', 'INSERT INTO assignments ')):
            inserts.append(sql.split()[2])

    event.listen(h.app.state.engine, 'before_cursor_execute', statement)
    try:
        h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [
            creation(h, draft, duty, f'2026-10-{day}', '08:00', '12:00', h.seed['people'][0]) for day in (13, 14, 15)]})
    finally:
        event.remove(h.app.state.engine, 'before_cursor_execute', statement)
    assert checked == [draft['id']]
    assert sorted(inserts) == ['assignments', 'shifts']
    assert len(h.detail(draft)['shifts']) == 3


def test_linked_rota_bulk_pairing_respects_supervisor_limit(h):
    flexible, constrained, first, second, duty = pairing_setup(h, 'required')
    earlier, later = linked(h, ('2026-10-12', '2026-10-19'), ('2026-10-19', '2026-10-26'))

    def supervised_creation(draft, day, trainee):
        start, end = f'{day}T08:00:00+02:00', f'{day}T12:00:00+02:00'
        participants = [
            {'person_id': trainee, 'start': start, 'end': end, 'participation': 'trainee'},
            {'person_id': first, 'start': start, 'end': end, 'participation': 'supervisor'},
            {'person_id': second, 'start': start, 'end': end, 'participation': 'supervisor'},
        ]
        return {'item_kind': 'shift.create', 'target_id': draft['id'], 'expected_revision': draft['revision'],
                'payload': {'workspace_id': draft['id'], 'assignment_type_id': duty,
                            'location_id': h.seed['locations'][0], 'service_ids': [h.seed['services'][0]],
                            'start': start, 'end': end, 'attributes': {}, 'participants': participants}}

    # Apply the later rota first to reproduce the old visibility gap. The batch must still name the
    # constrained trainee's required supervisor before choosing for the linked rota's flexible trainee.
    result = h.command('coordinator', 'bulk.apply', {'reason': REASON, 'items': [
        supervised_creation(later, '2026-10-19', flexible),
        supervised_creation(earlier, '2026-10-18', constrained),
    ]})
    assert result['counts']['changed'] == 2
    rows = {draft['id']: h.detail(draft)['shifts'][0] for draft in (earlier, later)}
    pairs = {
        draft_id: next(person['supervisor_person_id'] for person in row['participants']
                       if person['person_id'] == trainee)
        for draft_id, row, trainee in ((earlier['id'], rows[earlier['id']], constrained),
                                       (later['id'], rows[later['id']], flexible))}
    assert pairs == {earlier['id']: first, later['id']: second}


def test_a_check_is_never_stored_while_sessions_of_the_batch_are_unwritten(h, monkeypatch):
    [draft] = linked(h, ('2026-10-12', '2026-10-19'))
    item = creation(h, draft, open_duty(h), '2026-10-13', '08:00', '12:00', h.seed['people'][0])
    before = h.detail(draft)
    monkeypatch.setattr(planning, 'flush_shift_batch', lambda db, batch: None)
    stored, original = [], planning.revalidate

    def revalidate(*args, **kwargs):
        with pytest.raises(RuntimeError, match='still unwritten') as refused:
            original(*args, **kwargs)
        stored.append(refused.value)
        raise refused.value

    monkeypatch.setattr(planning, 'revalidate', revalidate)
    h.command('coordinator', 'bulk.apply', {'items': [item], 'reason': REASON}, status=500)
    assert len(stored) == 1
    assert h.detail(draft) == before


def test_context_order_keeps_unlinked_rotas_in_place_and_ends_on_a_loop():
    def order(**contexts):
        groups = {key: {'workspace': SimpleNamespace(id=key, context_draft_id=context)} for key, context in contexts.items()}
        return [group['workspace'].id for group in bulk._context_first(groups)]

    assert order(x=None, c='b', y='absent', b='a', a=None) == ['x', 'a', 'b', 'c', 'y']
    assert sorted(order(a='c', b='a', c='b', d='b')) == ['a', 'b', 'c', 'd']
    assert order(a='a') == ['a']

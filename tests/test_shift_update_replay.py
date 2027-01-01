"""Check the detached edit against independent reads at replay and after commit."""
from uuid import uuid4

import pytest

from apps.api import models as m, snapshots
from apps.api.db import transaction
from apps.api.services import planning
from tests.clock_support import freeze_clock
from tests.test_attachments import people, setup
from tests.test_shift_update_currency import edit_payload


@pytest.mark.parametrize('change', [
    'none', 'write', 'writer', 'role', 'org', 'pass', 'transaction', 'nested', 'preview',
    'revision', 'availability', 'unresolved', 'amendment', 'other_read', 'no_baseline', 'replay', 'assigned',
])
def test_prewrite_handoff_requires_the_same_unchanged_draft_and_reader(change):
    from dataclasses import replace
    from types import SimpleNamespace

    from apps.api.auth import Actor

    actor = Actor('a', 'd', 'o', 'Synthetic', frozenset({'coordinator'}), None, 'session')
    connection = SimpleNamespace(info={})
    tx = object()
    db = SimpleNamespace(
        info={'workspace_actor': actor, 'rota_organisation_id': 'o', '_assignment_reply': False},
        connection=lambda: connection, autoflush=True, in_nested_transaction=lambda: change == 'nested',
        get_transaction=lambda: tx, get_nested_transaction=lambda: None)
    state = {'kind': 'shift.update', 'seed': 'one', 'next_snapshot': 1, 'replay': False}
    row = m.Workspace(id='draft', department_id='d', status='draft')
    record = {'id': row.id, 'revision': 1}
    stamp = {'validation_stamp': (1, 1, 'draft', None), 'baseline': ['baseline', 'hash']}
    shifts = [{'assignment_type_id': 'type', 'location_id': 'place', 'service_ids': ['service']}]
    inputs = {'organisation': {'id': 'o'}}

    def acquire(options):
        reader = snapshots._draft_prewrite_actor(db, state, row, stamp)
        return snapshots._edit_snapshot_sources(db, state, row, record, stamp, options, prewrite_actor=reader)

    assert acquire({'shared_inputs': inputs, 'own_shifts': shifts}) is None
    state['next_snapshot'] += 1
    if change == 'write':
        connection.info['_rota_core_write'] = True  # flushed, but still the same workspace revision
    elif change == 'writer':
        connection.info['rota_write'] = {'snapshot_epoch': 0}
    elif change == 'replay':
        state['replay'] = True
    elif change == 'assigned':
        db.info['_assignment_reply'] = True
    elif change == 'role':
        db.info['workspace_actor'] = replace(actor, roles=frozenset({'staff'}))
    elif change == 'org':
        db.info['rota_organisation_id'] = 'other'
    elif change == 'pass':
        state['seed'] = 'other'
    elif change == 'transaction':
        tx = object()
    elif change == 'preview':
        db.info['_planner_preview'] = True
    elif change == 'revision':
        record = {**record, 'revision': 2}
    elif change == 'availability':
        stamp = {**stamp, 'availability_revision': 2}
    elif change == 'unresolved':
        stamp = {**stamp, 'event_local_date': snapshots.HINT_DATE_UNRESOLVED}
    elif change == 'amendment':
        row.base_publication_id = 'p'
    elif change == 'other_read':
        state['next_snapshot'] += 1
    elif change == 'no_baseline':
        stamp = {**stamp, 'baseline': [None, None]}
    placement = acquire({'own_shifts': []}) or {}
    if change == 'none':
        assert placement == {'shared_inputs': inputs, 'placement_shifts': shifts}
    else:
        assert placement == {}


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
def test_full_fingerprint_placement_uses_the_old_services_only_before_the_edit(h, monkeypatch):
    freeze_clock(monkeypatch)
    workspace = h.shift(h.workspace(), people=[])['workspace']
    before = h.snapshot(workspace)
    shift, = before['shifts']
    service = h.seed['services'][1]
    assert shift['service_ids'] != [service]
    payload = edit_payload(workspace, shift, service_ids=[service], participants=[
        {'person_id': h.seed['people'][0], 'start': shift['start'], 'end': shift['end']}])
    references = []
    draft_refs = snapshots._draft_catalogue_refs

    def observe(db, row, **kwargs):
        result = draft_refs(db, row, **kwargs)
        state = db.info.get('_planning_preparation') or {}
        if state.get('kind') == 'shift.update' and not state['replay']:
            references.append(result[2])
        return result

    with monkeypatch.context() as patch:
        patch.setattr(snapshots, '_draft_catalogue_refs', observe)
        h.command('coordinator', 'shift.update', payload, revision=workspace['revision'],
                  expected_fingerprint=before['fingerprint'], hydrate_validation=False)
    assert references[:2] == [set(shift['service_ids'])] * 2  # precondition and placement
    assert references[2:] and all(ids == {service} for ids in references[2:])
    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        fresh = snapshots.domain_snapshot(db, row)
        assert fresh['shifts'][0]['service_ids'] == [service]
        assert row.validation['fingerprint'] == fresh['fingerprint']


@pytest.mark.parametrize('h', ['sqlite', pytest.param('postgresql', marks=pytest.mark.postgres)], indirect=True)
@pytest.mark.parametrize('supervised', [False, True])
def test_edit_replay_uses_current_session_records_and_stores_fresh_check(h, monkeypatch, supervised):
    freeze_clock(monkeypatch)
    if supervised:
        trainee, assistant, mentor, duty_type = setup(h)
        participants = people(trainee, assistant, mentor)
        workspace = h.shift(h.workspace(), typ=duty_type, people=participants[1:])['workspace']
    else:
        workspace = h.shift(h.workspace(), people=h.seed['people'][:2])['workspace']
    shift = h.detail(workspace)['shifts'][0]
    payload = edit_payload(workspace, shift)
    payload['participants'] = participants if supervised else payload['participants'][:-1]

    domain_snapshot = planning.domain_snapshot
    after_edit = []

    def inspect_replay(db, row, *args, **kwargs):
        data = domain_snapshot(db, row, *args, **kwargs)
        preparation = db.info.get('_planning_preparation') or {}
        if preparation.get('replay') and db.connection().info.get('rota_write') and data['focus_ids']:
            focus = set(data['focus_ids'])
            prepared_rows = [item for item in data['shifts'] if item['id'] in focus]
            assert prepared_rows == snapshots.workspace_shifts(db, row.id)
            if row.revision == workspace['revision'] + 1:
                after_edit.extend(prepared_rows)
        return data

    monkeypatch.setattr(planning, 'domain_snapshot', inspect_replay)
    response = h.client('coordinator').post('/api/commands', headers={'idempotency-key': str(uuid4())}, json={
        'kind': 'shift.update', 'payload': payload, 'expected_revision': workspace['revision']})
    assert response.status_code == 200, response.text
    assert [row['id'] for row in after_edit] == [shift['id']]
    if supervised:
        assert next(row['supervisor_person_id'] for row in after_edit[0]['participants']
                    if row['person_id'] == trainee) == mentor

    with transaction(h.app.state.engine) as db:
        row = db.get(m.Workspace, workspace['id'])
        stored = row.validation
        current = planning.revalidate(db, row, store=False, include_internal=True)
    edit_receipts = {'fix_list_delta', 'fix_list_state'}
    assert {key: value for key, value in stored.items() if key not in edit_receipts} == {
        key: value for key, value in current.items() if key not in edit_receipts}

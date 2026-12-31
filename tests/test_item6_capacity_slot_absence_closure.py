"""Per-person capacity closure projections stay consistent across consumers."""
import copy
import json
from datetime import timedelta
from operator import itemgetter
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.contracts import tenancy
from packages.domain import cp_sat, validation
from packages.domain.capacity_absence import (
    CLOSED_PERSON_CAPACITY,
    CLOSED_SESSION,
    UNAVAILABLE_STAFF,
    UNFILLED_CAPACITY,
    project_capacity_slot_absence,
)
from packages.domain.recurrence import series_state
from packages.domain.schedule_facts import shift_state
from packages.domain.time import aware


def _shift(*, absent=(), slots=2, required=None):
    people = tuple(f"person-{i}" for i in range(slots))
    return {
        "id": "shift-1",
        "start": "2026-10-05T08:00:00+00:00",
        "end": "2026-10-05T12:00:00+00:00",
        "cancelled": False,
        "closed": False,
        "capacity_slots": [{"capacity_slot_key": pid, "person_id": pid} for pid in people],
        "participants": [{"person_id": pid, "start": "2026-10-05T08:00:00+00:00",
                          "end": "2026-10-05T12:00:00+00:00"} for pid in people],
        "absence_reports": [{"person_id": pid} for pid in absent],
        **({"required_capacity": required} if required is not None else {}),
    }


def test_one_absent_person_closes_only_their_slot_and_keeps_session_open():
    result = project_capacity_slot_absence(_shift(absent=("person-0",)), absent_person_ids={"person-0"})
    assert result["state"] == UNAVAILABLE_STAFF
    assert result["session_state"] == "open"
    assert result["slots"][0]["state"] == CLOSED_PERSON_CAPACITY
    assert result["slots"][1]["state"] == "available_capacity"
    assert shift_state({**_shift(absent=("person-0",)), "capacity_absence": result}) == "scheduled"


def test_all_slots_absent_close_the_whole_session():
    shift = _shift(absent=("person-0", "person-1"))
    result = project_capacity_slot_absence(shift, absent_person_ids={"person-0", "person-1"})
    assert result["state"] == CLOSED_SESSION
    assert result["closed_session"] is True
    assert shift_state({**shift, "capacity_absence": result}) == "closed"


def test_open_capacity_is_distinct_from_absent_staff():
    result = project_capacity_slot_absence(_shift(slots=1, required=2), valid_cover_person_ids=())
    assert result["state"] == UNFILLED_CAPACITY
    assert result["session_state"] == "open"


def test_schema_and_tenancy_are_declared_for_the_durable_record():
    assert tenancy.TABLES["capacity_slot_absence_closures"].owner.kind == "organisation"
    table = m.CapacitySlotAbsenceClosure.__table__
    assert {"organisation_id", "shift_id", "person_id", "capacity_slot_key", "closure_scope",
            "effective_start", "effective_end", "status"} <= set(table.c.keys())


def test_shift_id_chunks_postgresql_handles_empty_and_small_inputs():
    db = SimpleNamespace(get_bind=lambda: SimpleNamespace(dialect=SimpleNamespace(name='postgresql')))

    assert list(snapshots._shift_id_chunks(db, [])) == []
    assert list(snapshots._shift_id_chunks(db, ['s1', 's2'])) == [['s1', 's2']]


def test_persisted_closure_reaches_snapshot_validation_solver_and_export(h):
    from packages.domain import cp_sat, validation
    from packages.domain.schedule_export import presence_rows

    workspace = h.workspace()
    created = h.shift(workspace, people=[h.seed['people'][0], h.seed['people'][1]])
    workspace = created['workspace']
    shift = h.detail(workspace)['shifts'][0]
    person_id = h.seed['people'][0]
    response = h.client('coordinator').post('/api/capacity-slot-absence-closures', json={
        'shift_id': shift['id'],
        'person_id': person_id,
        'capacity_slot_key': person_id,
        'closure_scope': 'person_capacity',
        'reason': 'Synthetic absence evidence',
        'effective_start': shift['start'],
        'effective_end': shift['end'],
    })
    assert response.status_code == 200, response.text

    snapshot = h.snapshot(workspace)
    saved = next(row for row in snapshot['shifts'] if row['id'] == shift['id'])
    assert saved['capacity_slot_closures'][0]['person_id'] == person_id
    assert saved['capacity_absence']['state'] == UNAVAILABLE_STAFF
    assert not saved['capacity_absence']['closed_session']

    checked = validation.evaluate(snapshot)
    assert checked['capacity_absence'][shift['id']]['state'] == UNAVAILABLE_STAFF
    generated = cp_sat.generate(snapshot, time_budget_seconds=1, workers=1, feasibility_only=True)
    assert generated['status'] in {'candidate_feasible', 'requirements_conflict'}
    assert all(row['participant']['person_id'] != person_id for row in generated.get('additions', ()))

    exported = list(presence_rows(
        [saved], {person_id: 'Synthetic person', h.seed['people'][1]: 'Synthetic cover'}, {}, {},
        snapshot['organisation']['timezone'], validation=checked, snapshot=snapshot,
    ))
    assert exported and any('closed_person_capacity' in str(cell) for row in exported for cell in row.cells)


def test_clearing_the_people_leaves_one_persons_closed_place_and_an_open_session(h):
    from packages.domain import cp_sat

    workspace, shift = staffed(h)
    away = h.seed['people'][0]
    close(h, shift, away)
    h.command('coordinator', 'shift.action', {
        'workspace_id': workspace['id'], 'shift_ids': [shift['id']], 'action': 'unassign', 'reason': REASON},
        revision=h.detail(workspace)['workspace']['revision'])
    snapshot = h.snapshot(workspace)
    cleared, = snapshot['shifts']
    assert cleared['participants'] == [] and not cleared['closed'] and shift_state(cleared) == 'unassigned'
    state = cleared['capacity_absence']
    assert state['state'] == UNAVAILABLE_STAFF and not state['closed_session']
    assert [(row['person_id'], row['closed']) for row in state['slots']] == [(away, True)]
    # The open session is filled again, never with the person whose place is closed.
    generated = cp_sat.generate(snapshot, time_budget_seconds=1, workers=1, feasibility_only=True)
    assert away not in {row['participant']['person_id'] for row in generated.get('additions', ())}
    close(h, shift, away, closure_scope='whole_session')
    assert h.snapshot(workspace)['shifts'][0]['closed'], 'a closure of the whole session still closes it'


URL = '/api/capacity-slot-absence-closures'
REASON = 'Synthetic absence evidence'


@pytest.fixture(params=['h', pytest.param('pg', marks=pytest.mark.postgres)])
def backend(request):
    return request.getfixturevalue(request.param)


def staffed(h, count=2, workspace=None):
    created = h.shift(workspace or h.workspace(), people=h.seed['people'][:count])
    shift, = h.detail(created['workspace'])['shifts']
    return created['workspace'], shift


def close(h, shift, person, **extra):
    response = h.client('coordinator').post(URL, json={
        'shift_id': shift['id'], 'person_id': person, 'capacity_slot_key': person, 'closure_scope': 'person_capacity',
        'reason': REASON, 'effective_start': shift['start'], 'effective_end': shift['end'], **extra})
    assert response.status_code == 200, response.text
    return response.json()['record']


def selects(h, read):
    """`read(db)` and the SELECT statements it ran."""
    found = []

    def executed(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().upper().startswith('SELECT '):
            found.append(statement)

    engine = h.app.state.engine
    with transaction(engine) as db:
        event.listen(engine, 'before_cursor_execute', executed)
        try:
            return read(db), found
        finally:
            event.remove(engine, 'before_cursor_execute', executed)


def test_a_rota_without_closures_costs_no_other_statement(backend):
    h = backend
    workspace, shift = staffed(h)
    for participants in (True, False):
        def read(db, participants=participants):
            row = db.get(m.Shift, shift['id'])
            return snapshots.shift_records(db, [row], include_participants=participants)
        (record,), statements = selects(h, read)
        assert 'capacity_slot_closures' not in record
        assert len(statements) == 2, 'the session, then one read of its links'  # db.get and the union
    person = h.seed['people'][0]
    second = close(h, shift, h.seed['people'][1])
    first = close(h, shift, person)
    retired = close(h, shift, person)
    assert h.client('coordinator').delete(f"{URL}/{retired['id']}?expected_revision=1").status_code == 200
    rows, statements = selects(h, lambda db: snapshots.workspace_shifts(db, workspace['id']))
    assert len(statements) == 3, 'only a rota that has closures reads them'
    assert [row['id'] for row in rows[0]['capacity_slot_closures']] == sorted([first['id'], second['id']])
    assert rows[0]['service_ids'] == shift['service_ids'] and len(rows[0]['participants']) == 2
    with transaction(h.app.state.engine) as db:
        assert snapshots.shift_record(db, db.get(m.Shift, shift['id'])) == rows[0]


def test_closures_are_registered_live_snapshot_inputs_and_move_the_input_revision_once(backend):
    h = backend
    spec, = (spec for spec in snapshots.snapshot_input_specs() if spec.model is m.CapacitySlotAbsenceClosure)
    assert spec.key == 'capacity_slot_absence_closures' and spec.category == 'general'
    # One rota's evidence: never copied into the department inputs another rota's baseline captures.
    assert spec.shape is None and spec.baseline.classification == 'live' and not spec.baseline.groups
    assert m.CapacitySlotAbsenceClosure in snapshots.snapshot_input_classes()
    assert spec.key in snapshots.SNAPSHOT_INPUT_BASELINE
    workspace, shift = staffed(h)

    def state():
        with transaction(h.app.state.engine) as db:
            row = db.get(m.Workspace, workspace['id'])
            return (db.get(m.Organisation, h.seed['organisation_id']).input_revision,
                    snapshots.domain_snapshot(db, row)['input_manifest'])

    revision, manifest = state()
    row = close(h, shift, h.seed['people'][0])
    after, closed = state()
    assert after == revision + 1 and closed != manifest, 'the dependency evidence of a check names the closure'
    assert h.client('coordinator').delete(f"{URL}/{row['id']}?expected_revision=1").status_code == 200
    assert state()[0] == revision + 2


def test_undo_keeps_a_closure_and_a_deleted_draft_takes_it_along(backend):
    h = backend
    workspace, shift = staffed(h, 1)
    revision = h.detail(workspace)['workspace']['revision']
    edited = h.command('coordinator', 'shift.action', {
        'workspace_id': workspace['id'], 'shift_ids': [shift['id']], 'action': 'cancel', 'reason': REASON},
        revision=revision)['workspace']
    closed = close(h, shift, h.seed['people'][0])

    def stored():
        with transaction(h.app.state.engine) as db:
            return [row.id for row in db.scalars(select(m.CapacitySlotAbsenceClosure))]

    undone = h.command('coordinator', 'workspace.undo', {'reason': REASON}, workspace['id'], edited['revision'])['workspace']
    assert not h.detail(undone)['shifts'][0]['cancelled'] and stored() == [closed['id']]
    h.command('coordinator', 'workspace.undo', {'reason': REASON}, workspace['id'], undone['revision'])
    assert h.detail(undone)['shifts'] == [] and stored() == []


def closure_rows(h):
    with transaction(h.app.state.engine) as db:
        return {row.id: snapshots.record(row) for row in db.scalars(select(m.CapacitySlotAbsenceClosure))}


def test_undo_of_a_deleted_session_brings_its_closed_places_back(backend):
    h = backend
    workspace, shift = staffed(h)
    # A second session, so that the edit is stored as a delta as well as (below) in full.
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                        people=h.seed['people'][:2])['workspace']
    other, = (row for row in h.detail(workspace)['shifts'] if row['id'] != shift['id'])
    closed = close(h, shift, h.seed['people'][0], service_id=shift['service_ids'][0])
    kept = close(h, other, h.seed['people'][1])
    before, projected = closure_rows(h), h.snapshot(workspace)['shifts']
    assert set(before) == {closed['id'], kept['id']}

    def step(kind, payload, target=None):
        revision = h.detail(workspace)['workspace']['revision']
        h.command('coordinator', kind, {'reason': REASON, **payload}, target, revision)

    for removed, left in (([shift['id']], {kept['id']}), ([shift['id'], other['id']], set())):
        step('shift.action', {'workspace_id': workspace['id'], 'shift_ids': removed, 'action': 'remove'})
        assert set(closure_rows(h)) == left
        step('workspace.undo', {}, workspace['id'])
        assert closure_rows(h) == before, 'the same evidence, active, in its own organisation, rota and session'
        for old, new in zip(projected, h.snapshot(workspace)['shifts'], strict=True):
            assert new['capacity_slot_closures'] == old['capacity_slot_closures']
            assert new['capacity_absence'] == old['capacity_absence']
        # Redo deletes them again, and its own Undo brings them back again.
        step('workspace.redo', {}, workspace['id'])
        assert set(closure_rows(h)) == left
        step('workspace.undo', {}, workspace['id'])
        assert closure_rows(h) == before


def test_undo_of_a_deleted_session_leaves_a_reopened_place_open(backend):
    h = backend
    workspace, shift = staffed(h)
    row = close(h, shift, h.seed['people'][0])
    assert h.client('coordinator').delete(f"{URL}/{row['id']}?expected_revision=1").status_code == 200
    for kind, payload, target in (
            ('shift.action', {'workspace_id': workspace['id'], 'shift_ids': [shift['id']], 'action': 'remove'}, None),
            ('workspace.undo', {}, workspace['id'])):
        h.command('coordinator', kind, {'reason': REASON, **payload}, target, h.detail(workspace)['workspace']['revision'])
    restored, = h.snapshot(workspace)['shifts']
    assert restored['id'] == shift['id'] and 'capacity_slot_closures' not in restored


def test_a_published_session_shows_the_state_and_never_the_written_reason(backend):
    h = backend
    own, colleague = h.seed['people'][:2]
    # One published rota: a day without closures, one with the colleague's place closed and one with both.
    workspace, shifts = h.workspace(), {}
    for day in ('04', '05', '06'):
        created = h.shift(workspace, f'2026-10-{day}T08:00:00+02:00', f'2026-10-{day}T12:00:00+02:00', people=[own, colleague])
        workspace, shifts[day] = created['workspace'], created['shifts'][0]
    close(h, shifts['05'], colleague)
    close(h, shifts['06'], colleague)
    close(h, shifts['06'], own)
    h.publish(h.detail(workspace)['workspace'])

    def session(role, day):
        body = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-07')
        assert REASON not in json.dumps(body) and 'capacity_slot_closures' not in json.dumps(body), role
        return next((row for row in body['shifts'] if row['id'] == shifts[day]['id']), None)

    assert 'capacity_absence' not in session('staff', '04') and 'capacity_absence' not in session('coordinator', '04')
    planner = session('coordinator', '05')
    assert not planner['closed'] and [row['closed'] for row in planner['capacity_absence']['slots']].count(True) == 1
    assert 'capacity_absence' not in session('staff', '05'), "a colleague's closed place is not shown to staff"
    planner = session('coordinator', '06')
    assert planner['closed'] and planner['capacity_absence']['closed_session']
    seen = session('staff', '06')
    assert seen is None or seen['closed'] and {row['person_id'] for row in seen['capacity_absence']['slots']} <= {own}


def write(h, role, method, shift, row=None):
    """The answer to one closure write by `role`: a new one on `shift`, or a change or removal of `row`."""
    person = h.seed['people'][0]
    body = {'shift_id': shift['id'], 'person_id': person, 'capacity_slot_key': person, 'closure_scope': 'person_capacity',
            'reason': 'Synthetic later reason', 'effective_start': shift['start'], 'effective_end': shift['end']}
    path = URL if method == 'POST' else f"{URL}/{row['id']}?expected_revision={row['revision']}"
    return h.client(role).request(method, path, json=None if method == 'DELETE' else body)


def stored_closures(h):
    with transaction(h.app.state.engine) as db:
        closure = m.CapacitySlotAbsenceClosure
        return {row.id: (row.shift_id, row.workspace_id, row.revision, row.status, row.reason)
                for row in db.scalars(select(closure))}


def refused(h, answers, status, code):
    for response in answers:
        assert response.status_code == status, response.text
        assert response.json()['error']['code'] == code


WRITES = ('POST', 'PATCH', 'DELETE')


def test_closures_change_only_while_the_rota_is_an_open_draft(backend):
    h = backend
    workspace, shift = staffed(h)
    row = close(h, shift, h.seed['people'][0])
    before = stored_closures(h)
    current = h.detail(workspace)['workspace']
    for action, role in (('submit', 'coordinator'), ('approve', 'approver'), ('publish', 'coordinator')):
        result = h.lifecycle(current, action, role)
        current = result['workspace']
        refused(h, [write(h, 'coordinator', method, shift, row) for method in WRITES], 409, 'WORKFLOW_STATE')
        assert stored_closures(h) == before, action
    # Nor does a closure of an open draft move onto the published session.
    amendment = h.workspace(base=result['publication_id'])
    copied, = h.detail(amendment)['shifts']
    own = close(h, copied, h.seed['people'][1])
    before = stored_closures(h)
    refused(h, [write(h, 'coordinator', 'PATCH', shift, own)], 409, 'WORKFLOW_STATE')
    assert stored_closures(h) == before


def test_only_its_creator_changes_the_closures_of_a_sandbox(backend):
    h = backend
    assert write(h, 'admin', 'POST', staffed(h)[1]).status_code == 200, 'an ordinary draft: the other planner has the role'
    sandbox = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic sandbox', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    sandbox, shift = staffed(h, 2, sandbox)
    row = close(h, shift, h.seed['people'][0])
    before = stored_closures(h)
    refused(h, [write(h, 'admin', method, shift, row) for method in WRITES], 404, 'NOT_FOUND')
    current = h.detail(sandbox)['workspace']
    h.lifecycle(current, 'share')
    refused(h, [write(h, 'admin', method, shift, row) for method in WRITES], 403, 'DRAFT_OWNER_ONLY')
    assert stored_closures(h) == before
    changed = write(h, 'coordinator', 'PATCH', shift, row)
    assert changed.status_code == 200, changed.text
    assert write(h, 'coordinator', 'DELETE', shift, changed.json()['record']).status_code == 200
    assert write(h, 'coordinator', 'POST', shift).status_code == 200


def test_an_integrated_rotas_closures_need_its_rota_coordinator(h):
    from .test_planning_groups_drafts import integrated

    workspace, shift, _ = integrated(h)
    refused(h, [write(h, 'coordinator', 'POST', shift)], 403, 'SESSION_DEFINITION_AUTHORITY')
    assert not stored_closures(h)
    assert write(h, 'admin', 'POST', shift).status_code == 200


COPIED = ('organisation_id', 'department_id', 'service_id', 'person_id', 'capacity_slot_key', 'closure_scope',
          'source_leave_id', 'effective_start', 'effective_end', 'status')


def copied_correctly(h, source, target):
    """Every closure in force on `source` is on the matching session of `target`, under its own id, and is projected."""
    was, now, stored = h.snapshot(source), h.snapshot(target), closure_rows(h)
    assert len(was['shifts']) == len(now['shifts'])
    seen = 0
    for old, new in zip(was['shifts'], now['shifts'], strict=True):
        left, right = old.get('capacity_slot_closures', []), new.get('capacity_slot_closures', [])
        assert old['id'] != new['id'] and old['start'] == new['start']
        assert [[row[k] for k in COPIED] for row in sorted(left, key=itemgetter('person_id'))] == [
            [row[k] for k in COPIED] for row in sorted(right, key=itemgetter('person_id'))]
        assert all((row['shift_id'], row['workspace_id']) == (new['id'], target['id']) for row in right)
        assert {stored[row['id']]['reason'] for row in (*left, *right)} <= {REASON}
        assert not any('reason' in row for row in (*left, *right)), 'the written reason is no part of a session record'
        assert not {row['id'] for row in left} & {row['id'] for row in right}
        if left:
            assert new['capacity_absence']['state'] == old['capacity_absence']['state']
        seen += len(left)
    return seen


@pytest.mark.parametrize('purpose,visibility', [('sandbox', 'private'), ('alternative', 'shared')])
def test_a_copied_draft_keeps_the_closed_places_and_leaves_the_original_alone(backend, purpose, visibility):
    h = backend
    workspace, shift = staffed(h)
    created = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=h.seed['people'][:2])
    workspace = created['workspace']
    close(h, shift, h.seed['people'][0], service_id=shift['service_ids'][0])
    retired = close(h, shift, h.seed['people'][1])
    assert h.client('coordinator').delete(f"{URL}/{retired['id']}?expected_revision=1").status_code == 200
    before = stored_closures(h)
    copy = {'name': 'Synthetic copy', 'visibility': visibility, 'purpose': purpose, 'source_workspace_id': workspace['id'],
            'source_revision': h.detail(workspace)['workspace']['revision'], 'copy_people': True}
    target = h.command('coordinator', 'workspace.create', {
        **copy, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']
    assert copied_correctly(h, workspace, target) == 1, 'the retired closure stays history of the original'
    after = stored_closures(h)
    assert {ident: after[ident] for ident in before} == before and len(after) == len(before) + 1
    # The copy is its own: reopening its place leaves the original's closed.
    row, = (row for shift in h.snapshot(target)['shifts'] for row in shift.get('capacity_slot_closures', ()))
    assert h.client('coordinator').delete(f"{URL}/{row['id']}?expected_revision={row['revision']}").status_code == 200
    assert {ident: stored_closures(h)[ident] for ident in before} == before
    # Another week is another day: the absence was for the original's dates.
    later = h.command('coordinator', 'workspace.create', {
        **copy, 'starts_on': '2026-10-11', 'ends_on': '2026-10-18'})['workspace']
    assert not any('capacity_slot_closures' in row for row in h.snapshot(later)['shifts'])


@pytest.mark.parametrize('purpose,visibility', [('sandbox', 'private'), ('alternative', 'shared')])
def test_a_copy_without_people_closes_no_session_for_one_persons_place(backend, purpose, visibility):
    h = backend
    workspace, one = staffed(h)
    workspace = h.shift(workspace, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00',
                        people=h.seed['people'][:2])['workspace']
    whole, = (row for row in h.detail(workspace)['shifts'] if row['id'] != one['id'])
    close(h, one, h.seed['people'][0])
    close(h, whole, h.seed['people'][0], closure_scope='whole_session')
    before = stored_closures(h)
    assert [bool(row.get('closed')) for row in h.snapshot(workspace)['shifts']] == [False, True]
    target = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic copy', 'visibility': visibility, 'purpose': purpose, 'source_workspace_id': workspace['id'],
        'source_revision': h.detail(workspace)['workspace']['revision'], 'copy_people': False,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11'})['workspace']
    opened, still = h.snapshot(target)['shifts']
    assert opened['participants'] == [] == still['participants']
    assert not opened.get('closed') and 'capacity_slot_closures' not in opened and 'capacity_absence' not in opened
    assert still['closed'] and [row['closure_scope'] for row in still['capacity_slot_closures']] == ['whole_session']
    after = stored_closures(h)
    assert {ident: after[ident] for ident in before} == before and len(after) == len(before) + 1


def test_a_new_copy_is_checked_with_the_closures_it_saved(h, monkeypatch):
    from apps.api.services import planning

    workspace, shift = staffed(h)
    for person in h.seed['people'][:2]:
        close(h, shift, person)
    kept, flush = [], planning.flush_shift_batch

    def watched(db, batch):
        saved = flush(db, batch)
        for row in saved[0]:
            kept.append((snapshots.saved_shift_records([row], [link for link in saved[1] if link.shift_id == row.id])[0],
                         snapshots.shift_record(db, row)))
        return saved

    monkeypatch.setattr(planning, 'flush_shift_batch', watched)
    h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic copy', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'visibility': 'private',
        'purpose': 'sandbox', 'source_workspace_id': workspace['id'],
        'source_revision': h.detail(workspace)['workspace']['revision'], 'copy_people': True})
    assert kept and all(len(held['capacity_slot_closures']) == 2 and held == read for held, read in kept)


def test_an_amendment_starts_with_the_published_closures(backend):
    h = backend
    workspace, shift = staffed(h)
    close(h, shift, h.seed['people'][0])
    published = h.publish(h.detail(workspace)['workspace'])
    before = stored_closures(h)
    amendment = h.workspace(base=published['publication_id'])
    assert copied_correctly(h, workspace, amendment) == 1
    after = stored_closures(h)
    assert {ident: after[ident] for ident in before} == before


def test_every_change_is_audited_by_id_and_a_private_draft_only_as_private(h):
    workspace, shift = staffed(h)
    person = h.seed['people'][0]
    row = close(h, shift, person)
    body = {'shift_id': shift['id'], 'person_id': person, 'closure_scope': 'whole_session', 'reason': REASON,
            'effective_start': shift['start'], 'effective_end': shift['end']}
    assert h.client('coordinator').patch(f"{URL}/{row['id']}?expected_revision=1", json=body).status_code == 200
    assert h.client('coordinator').delete(f"{URL}/{row['id']}?expected_revision=2").status_code == 200
    private = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic private draft', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'visibility': 'private', 'purpose': 'sandbox'})['workspace']
    hidden = staffed(h, 1, private)[1]
    close(h, hidden, person)
    with transaction(h.app.state.engine) as db:
        events = list(db.scalars(select(m.AuditEvent).where(m.AuditEvent.action.like('capacity_closure.%'))
                                 .order_by(m.AuditEvent.seq)))
        assert [row.action.split('.')[1] for row in events] == ['create', 'update', 'remove', 'create']
        assert {row.target_id for row in events[:3]} == {row['id']} and events[0].detail['shift_id'] == shift['id']
        changes = [{c['field']: (c['before'], c['after']) for c in row.detail['changes']} for row in events[:3]]
        assert changes[0]['person_id'] == (None, person)
        assert changes[1] == {'closure_scope': ('person_capacity', 'whole_session'), 'capacity_slot_key': (person, None)}
        assert changes[2] == {'status': ('active', 'superseded')}
        assert REASON not in json.dumps([[row.reason, row.detail] for row in events])
        assert events[3].target_id is None and events[3].detail == {'private': True}


def test_sessions_sharing_a_time_keep_their_own_projection_and_others_keep_their_fields():
    from packages.domain.recurrence import SERIES_STATE_FIELDS, with_series_state

    def session(ident, people, **extra):
        return {'id': ident, 'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00', 'cancelled': False,
                'series_snapshot': {'definition': {'default_person_ids': ['away'], 'usual_assignees_fixed': True}},
                'participants': [{'person_id': pid} for pid in people], **extra}

    closure = [{'person_id': 'away', 'capacity_slot_key': 'away', 'closure_scope': 'person_capacity', 'status': 'active',
                'effective_start': '2026-10-05T08:00:00+00:00', 'effective_end': '2026-10-05T12:00:00+00:00'}]
    data = {'organisation': {'timezone': 'UTC'}, 'availability': [], 'rotations': [], 'shifts': [
        session('closed', ['away'], capacity_slot_closures=closure),
        session('covered', ['away', 'cover'], capacity_slot_closures=closure),
        session('ordinary', ['away'], closed=True, closure_reason='usual_assignees_unavailable')]}
    result = with_series_state(data, cache=True)
    closed, covered, ordinary = result['shifts']
    assert closed['closed'] and closed['closure_reason'] == 'all_capacity_slots_unavailable'
    assert not covered['closed'] and covered['capacity_absence']['state'] == UNAVAILABLE_STAFF
    assert {key: ordinary[key] for key in SERIES_STATE_FIELDS} == {
        'closed': False, 'closure_reason': None, 'usual_assignee_unavailability': []}
    assert 'capacity_absence' not in ordinary
    # The closure ends: what was derived from it goes with it.
    ended = with_series_state({**result, 'shifts': [{k: v for k, v in closed.items() if k != 'capacity_slot_closures'}]})
    assert not ended['shifts'][0]['closed'] and 'capacity_absence' not in ended['shifts'][0]


EVENING = ('2026-10-04T16:00:00+02:00', '2026-10-05T00:00:00+02:00')
NEXT_MORNING = ('2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')
SAME_EVENING = ('2026-10-04T18:00:00+02:00', '2026-10-04T22:00:00+02:00')


def duty_type(h, minimum, maximum=2):
    return h.configure('assignment_types', {'name': f'Synthetic duty for {minimum}', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': minimum, 'maximum': maximum}]}})['record']['id']


def rota(h, typ, *duties):
    """A rota with one session for each (times, people), and those sessions in that order."""
    workspace, sessions = h.workspace(), []
    for (start, end), people in duties:
        reply = h.shift(workspace, start, end, people=people, typ=typ)
        workspace = reply['workspace']
        sessions.append(reply['shift_id'])
    found = {row['id']: row for row in h.detail(workspace)['shifts']}
    return workspace, [found[ident] for ident in sessions]


def edit(h, workspace, shift, people, end=None, status=200):
    end = end or shift['end']
    revision = h.detail(workspace)['workspace']['revision']
    return h.command('coordinator', 'shift.update', {
        'workspace_id': workspace['id'], 'shift_id': shift['id'], 'assignment_type_id': shift['assignment_type_id'],
        'location_id': shift['location_id'], 'service_ids': shift['service_ids'], 'attributes': shift['attributes'],
        'start': shift['start'], 'end': end,
        'participants': [{'person_id': pid, 'start': shift['start'], 'end': end} for pid in people]},
        revision=revision, status=status)


def close_first_hour(h, shift, person, scope):
    """Such a row stays behind when a session is made longer after its closure; the API records none itself."""
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Shift, shift['id'])
        db.add(m.CapacitySlotAbsenceClosure(
            organisation_id=h.seed['organisation_id'], department_id=h.seed['department_id'], workspace_id=row.workspace_id,
            shift_id=row.id, person_id=person, capacity_slot_key=person, closure_scope=scope, reason=REASON,
            effective_start=aware(row.start), effective_end=aware(row.start) + timedelta(hours=1)))


def errors(checked):
    return sorted((f['code'], f['shift_id'] or '', f['person_id'] or '') for f in checked['findings'] if f['severity'] == 'error')


def solved(snapshot, people, *, empty=None, locked=None, mode=None):
    """What the solver proposes with only these people: its status, who it adds where, and what it removes."""
    data = copy.deepcopy(dict(snapshot))
    data['people'] = {pid: data['people'][pid] for pid in people}
    for shift in data['shifts']:
        if shift['id'] == empty:
            shift['participants'] = []
        if shift['id'] == locked:
            shift['locked'] = True
    if mode:
        data['generation_options'] = {'mode': mode}
    result = cp_sat.generate(data, time_budget_seconds=5, workers=1)
    return (result['status'], sorted((row['shift_id'], row['participant']['person_id']) for row in result.get('additions', ())),
            result.get('removals', []))


@pytest.mark.parametrize('scope', ['person_capacity', 'whole_session'])
@pytest.mark.parametrize('rule,code,minimum', [
    ({'kind': 'min_rest', 'hours': 12}, 'MIN_REST', 1),
    ({'kind': 'max_consecutive_duty_days', 'maximum': 1}, 'CONSECUTIVE_DUTY_DAYS', 1),
    (None, 'COVERAGE_GAP', 2)])
def test_closing_one_hour_of_a_duty_waives_no_mandatory_rule(h, rule, code, minimum, scope):
    person, typ = h.seed['people'][0], duty_type(h, minimum)
    if rule:
        h.policy({**rule, **({'assignment_type_ids': [typ]} if 'consecutive' in rule['kind'] else {})})
    workspace, (evening, morning) = rota(h, typ, (EVENING, [person]), (NEXT_MORNING, [person]))
    before = h.snapshot(workspace)
    broken = errors(validation.evaluate(before))
    assert code in {row[0] for row in broken}
    close_first_hour(h, evening, person, scope)
    after = h.snapshot(workspace)
    partly = next(row for row in after['shifts'] if row['id'] == evening['id'])
    assert len(partly['capacity_slot_closures']) == 1, 'the evidence stays on the session'
    assert not partly.get('closed') and 'capacity_absence' not in partly and shift_state(partly) == 'scheduled'
    assert errors(validation.evaluate(after)) == broken
    revision = h.detail(workspace)['workspace']['revision']
    refusal = h.command('coordinator', 'workspace.submit', {'reason': REASON}, workspace['id'], revision, status=422)
    assert refusal['error']['code'] == 'VALIDATION_FAILED'
    # The solver may not place the person into the breach either.
    proposed = solved(after, [person], empty=morning['id'])
    assert proposed == solved(before, [person], empty=morning['id'])
    assert proposed[0] != 'candidate_feasible' and (morning['id'], person) not in proposed[1] or not rule


def test_a_closure_is_recorded_only_for_the_whole_session_and_ends_with_a_longer_one(h):
    person = h.seed['people'][0]
    h.policy({'kind': 'min_rest', 'hours': 12})
    short = (EVENING[0], '2026-10-04T17:00:00+02:00')
    workspace, (evening, _) = rota(h, duty_type(h, 1), (short, [person]), (NEXT_MORNING, [person]))
    body = {'shift_id': evening['id'], 'person_id': person, 'capacity_slot_key': person, 'closure_scope': 'person_capacity',
            'reason': REASON, 'effective_start': evening['start'], 'effective_end': '2026-10-04T16:30:00+02:00'}
    coordinator = h.client('coordinator')
    refused(h, [coordinator.post(URL, json=body), coordinator.post(URL, json={**body, 'closure_scope': 'whole_session'})],
            422, 'INVALID_INTERVAL')
    row = close(h, evening, person)
    path = f"{URL}/{row['id']}?expected_revision=1"
    refused(h, [coordinator.patch(path, json=body)], 422, 'INVALID_INTERVAL')
    assert next(r for r in h.snapshot(workspace)['shifts'] if r['id'] == evening['id'])['closed']
    # Longer than its closure, the duty is worked again: the rest rule refuses the breach, and otherwise it is open.
    refusal = edit(h, workspace, evening, [person], end=EVENING[1], status=422)
    assert [row['code'] for row in refusal['error']['details']['findings']] == ['MIN_REST']
    edit(h, workspace, evening, [person], end='2026-10-04T19:00:00+02:00')
    snapshot = h.snapshot(workspace)
    longer = next(r for r in snapshot['shifts'] if r['id'] == evening['id'])
    assert not longer.get('closed') and 'capacity_absence' not in longer
    assert validation.evaluate(snapshot)['valid']
    # A closure that no longer covers its session can still be ended.
    assert coordinator.patch(path, json={**body, 'status': 'ended'}).status_code == 200


@pytest.mark.parametrize('until,closed', [('2026-10-05T09:00:00+00:00', False), ('2026-10-05T12:00:00+00:00', True)])
def test_a_usual_person_away_for_part_of_the_duty_closes_nothing(until, closed):
    shift = {'id': 'duty', 'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T12:00:00+00:00',
             'participants': [{'person_id': 'usual'}], 'series_snapshot': {'definition': {
                 'default_person_ids': ['usual'], 'usual_assignees_fixed': True, 'capacity_slot_absence_closure': True}}}
    data = {'organisation': {'timezone': 'UTC'}, 'rotations': [], 'shifts': [shift], 'availability': [
        {'id': 'leave', 'person_id': 'usual', 'start': '2026-10-05T08:00:00+00:00', 'end': until}]}
    state = series_state(data, shift)
    assert [row['person_id'] for row in state['usual_assignee_unavailability']] == ['usual']
    assert state['closed'] is closed and state['capacity_absence']['closed_session'] is closed


@pytest.mark.parametrize('mode', [None, 'rebalance'])
@pytest.mark.parametrize('other', [NEXT_MORNING, SAME_EVENING])
def test_the_solver_still_sees_the_duty_of_a_person_whose_place_is_closed(h, other, mode):
    away, colleague, free = h.seed['people'][:3]
    h.policy({'kind': 'min_rest', 'hours': 12})
    workspace, (evening, empty) = rota(h, duty_type(h, 1), (EVENING, [away, colleague]), (other, []))
    people = [away, colleague, free]
    expected = ('candidate_feasible', [(empty['id'], free)], [])
    if mode is None:
        assert solved(h.snapshot(workspace), people) == expected
        # Without the free person nobody can take the empty session: both already work the evening.
        nobody = solved(h.snapshot(workspace), [away, colleague], locked=evening['id'])
        assert nobody[0] == 'requirements_conflict' and nobody[1:] == ([], [])
    close(h, evening, away)
    snapshot = h.snapshot(workspace)
    assert not any(row.get('closed') for row in snapshot['shifts'])
    if mode is None:
        assert solved(snapshot, people) == expected, 'the free person, and nobody is taken off a session'
        assert solved(snapshot, people, locked=evening['id']) == expected
        # Forgetting the kept duty would offer the closed person here, and end as "Solver and validation disagree".
        assert solved(snapshot, [away, colleague], locked=evening['id']) == nobody
    else:  # this mode may move people, but never into a closed place or against the final check
        status, additions, _ = solved(snapshot, people, mode=mode)
        assert status == 'candidate_feasible' and (evening['id'], away) not in additions


def test_a_closed_place_stays_closed_after_its_person_is_unassigned(h):
    away, colleague, free = h.seed['people'][:3]
    workspace, (evening,) = rota(h, duty_type(h, 2), (EVENING, [away, colleague]))
    close(h, evening, away)
    edit(h, workspace, evening, [colleague])
    snapshot = h.snapshot(workspace)
    left, = snapshot['shifts']
    state = left['capacity_absence']
    assert [row['person_id'] for row in left['participants']] == [colleague]
    assert state['closed_capacity'] == 1 and not state['closed_session'] and not left['closed']
    assert {row['person_id']: row['closed'] for row in state['slots']} == {colleague: False, away: True}
    assert solved(snapshot, [away, colleague])[1] == [], 'the closed place is not filled with the same person'
    assert solved(snapshot, [away, colleague, free]) == ('candidate_feasible', [(evening['id'], free)], [])


def test_each_unassigned_person_keeps_a_closed_place_even_under_one_shared_key():
    times = {'effective_start': '2026-10-05T08:00:00+00:00', 'effective_end': '2026-10-05T12:00:00+00:00'}
    closures = [{'person_id': pid, 'capacity_slot_key': 'room', 'status': status, **times}
                for pid, status in ((None, 'ended'), ('one', 'active'), ('two', 'active'), ('two', 'active'), ('three', 'ended'))]
    state = project_capacity_slot_absence({**_shift(slots=1), 'capacity_slots': None, 'capacity_slot_closures': closures})
    assert [(row['person_id'], row['closed']) for row in state['slots']] == [('person-0', False), ('one', True), ('two', True)]
    assert state['closed_capacity'] == 2 and not state['closed_session'] and state['unfilled_capacity'] == 0


def test_only_the_closures_route_answers_with_the_written_reason(h):
    readers = ('admin', 'coordinator', 'approver', 'auditor')
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Department, h.seed['department_id']).leave_reason_display = 'none'
    workspace, shift = staffed(h)
    close(h, shift, h.seed['people'][0])
    path = f"/api/workspaces/{workspace['id']}"

    def silent(*paths):
        for role in readers:
            for address in paths:
                body = h.get(role, address)
                assert REASON not in json.dumps(body), (role, address)
                assert 'capacity_slot_closures' in json.dumps(body) or address.endswith('/review'), (role, address)

    silent(path)
    current = h.lifecycle(h.detail(workspace)['workspace'], 'submit')['workspace']
    silent(path, path + '/review')
    current = h.lifecycle(current, 'approve', 'approver')['workspace']
    publication = h.lifecycle(current, 'publish')['publication_id']
    silent(path, path + '/review', f'/api/publications/{publication}')
    with transaction(h.app.state.engine) as db:
        assert REASON not in json.dumps(db.get(m.Publication, publication).snapshot), 'nor is it kept in the issued rota'
    for role in readers:
        response = h.client(role).get(path + '/capacity-slot-absence-closures')
        if role in ('admin', 'coordinator'):
            assert [row['reason'] for row in response.json()['closures']] == [REASON]
        else:
            assert response.status_code == 403 and REASON not in response.text


def _generated(h, draft):
    from apps.worker.main import process_one

    job = h.command('coordinator', 'job.create', {'workspace_id': draft['id'], 'kind': 'generation'},
                    revision=draft['revision'])['job']
    assert process_one(h.app.state.engine, settings=h.settings)
    return h.get('coordinator', f"/api/jobs/{job['id']}")['job']


@pytest.mark.parametrize('transient', [False, True])
def test_overlay_recomputes_capacity_absence_canonically_without_mutating_caller(transient):
    from packages.domain.input_manifest import manifest, shift_input
    from packages.domain.proposal_reconciliation import overlay
    from packages.domain.recurrence import with_series_state

    start, end = '2026-10-05T08:00:00+00:00', '2026-10-05T12:00:00+00:00'
    low_id = '00000000-0000-0000-0000-000000000001'
    closed_id = '00000000-0000-0000-0000-000000000002'
    high_id = 'ffffffff-ffff-ffff-ffff-ffffffffffff'
    shift = {
        'id': 'shift-1', 'lineage_id': 'shift-1', 'revision': 1, 'workspace_id': 'ws-1',
        'assignment_type_id': 'type-1', 'type_revision': 1, 'location_id': 'loc-1',
        'start': start, 'end': end, 'cancelled': False, 'locked': False,
        'attributes': {}, 'service_ids': ['svc-1'],
        'type_snapshot': {'id': 'type-1', 'department_id': 'dept-1', 'active': True, 'revision': 1,
                          'starts_on': '2026-01-01', 'ends_on': None,
                          'definition': {'requirements': [{'minimum': 2}]}},
        'participants': [{'id': 'a-z', 'person_id': high_id, 'start': start, 'end': end,
                          'participation': 'staff', 'overtime': False, 'fixed': False,
                          'supervisor_person_id': None, 'team_lead': False, 'segments': [], 'revision': 1}],
        'capacity_slot_closures': [{'id': 'c-1', 'shift_id': 'shift-1', 'person_id': closed_id,
                                    'capacity_slot_key': closed_id, 'closure_scope': 'person_capacity',
                                    'effective_start': start, 'effective_end': end, 'status': 'active'}],
    }
    base = with_series_state({
        'organisation': {'id': 'org-1', 'timezone': 'UTC', 'week_start': 0},
        'department': {'id': 'dept-1', 'operating_calendar_id': None, 'weekend_days': [5, 6]},
        'workspace': {'id': 'ws-1', 'department_id': 'dept-1', 'starts_on': '2026-10-04',
                      'ends_on': '2026-10-11', 'origin': 'manual', 'status': 'draft',
                      'content_revision': 1, 'base_publication_id': None, 'replaces_publication_id': None,
                      'rule_adjustments': [], 'target_overrides': []},
        'focus_ids': ['shift-1'], 'shifts': [shift], 'policies': [], 'people': {},
        'types': {'type-1': shift['type_snapshot']}, 'memberships': [], 'eligibilities': [],
        'grants': [], 'rotations': [], 'availability': [], 'closures': [], 'locations': {},
        'services': {}, 'categories': {}, 'capabilities': {}, 'location_types': {},
        'operating_calendars': {}, 'date_sets': {}, 'resource_pools': {}, 'programmes': {},
        'rotation_types': {}, 'cohorts': {}, 'recurring_series': [], 'exceptions': [],
        'scheduling_facts': [], 'wishes': [], 'tags': [], 'programme_memberships': [],
        'mentorships': [], 'rotation_type_service_grants': [], 'type_lead_ownership': [],
    })
    base['input_manifest'] = manifest(base)
    base['fingerprint'] = base['input_manifest']['token']
    saved = copy.deepcopy(base)

    # Add a person whose id sorts BEFORE the existing participant to prove order-independent slots.
    proposal = {'additions': [{'shift_id': 'shift-1', 'participant': {
        'id': 'a-a', 'person_id': low_id, 'start': start, 'end': end,
        'participation': 'staff', 'overtime': False, 'fixed': False,
        'supervisor_person_id': None, 'team_lead': False, 'segments': []}}], 'removals': []}
    overlaid = overlay(base, proposal, [0], [], transient=transient)

    assert base == saved, 'overlay must not mutate the caller snapshot'
    row = overlaid['shifts'][0]
    assert [(s['person_id'], s['closed']) for s in row['capacity_absence']['slots']] == [
        (low_id, False), (high_id, False), (closed_id, True)]
    assert row['capacity_absence']['available_capacity'] == 2
    assert row['capacity_absence']['closed_capacity'] == 1

    # Compare against DB-sorted participant order (person-a before person-z).
    db_row = {**row, 'participants': sorted(row['participants'], key=itemgetter('person_id'))}
    db_row.pop('capacity_absence', None)
    db_data = with_series_state({**overlaid, 'shifts': [db_row]})
    assert shift_input(db_data['shifts'][0]) == shift_input(row)
    if not transient:
        assert overlaid['fingerprint'] == overlaid['input_manifest']['token'] == manifest(db_data)['token']


def test_prepared_assignment_trial_recomputes_capacity_absence_for_closures():
    from packages.contracts.schemas import TypeDefinition

    start, end = '2026-10-05T08:00:00+00:00', '2026-10-05T12:00:00+00:00'
    definition = TypeDefinition.model_validate({'requirements': [{'minimum': 1}]}).model_dump(mode='json')
    shift = {
        'id': 'shift-1', 'lineage_id': 'shift-1', 'revision': 1, 'workspace_id': 'ws-1',
        'assignment_type_id': 'type-1', 'type_revision': 1, 'location_id': 'loc-1',
        'start': start, 'end': end, 'cancelled': False, 'locked': False,
        'attributes': {}, 'service_ids': ['svc-1'],
        'type_snapshot': {'id': 'type-1', 'department_id': 'dept-1', 'active': True, 'revision': 1,
                          'starts_on': '2026-01-01', 'ends_on': None, 'definition': definition},
        'participants': [],
        'capacity_slot_closures': [{'id': 'c-1', 'shift_id': 'shift-1', 'person_id': 'person-closed',
                                    'capacity_slot_key': 'person-closed', 'closure_scope': 'person_capacity',
                                    'effective_start': start, 'effective_end': end, 'status': 'active'}],
    }
    base = {
        'organisation': {'id': 'org-1', 'timezone': 'UTC', 'week_start': 0},
        'department': {'id': 'dept-1', 'operating_calendar_id': None, 'weekend_days': [5, 6]},
        'workspace': {'id': 'ws-1', 'department_id': 'dept-1', 'starts_on': '2026-10-04',
                      'ends_on': '2026-10-11', 'origin': 'manual', 'status': 'draft',
                      'content_revision': 1, 'base_publication_id': None, 'replaces_publication_id': None,
                      'rule_adjustments': [], 'target_overrides': []},
        'focus_ids': ['shift-1'], 'shifts': [shift], 'policies': [],
        'people': {'person-open': {'id': 'person-open', 'display_name': 'Open', 'active': True},
                   'person-closed': {'id': 'person-closed', 'display_name': 'Closed', 'active': True}},
        'types': {'type-1': shift['type_snapshot']}, 'memberships': [], 'eligibilities': [],
        'grants': [], 'rotations': [], 'availability': [], 'closures': [], 'locations': {'loc-1': {
            'id': 'loc-1', 'department_id': 'dept-1', 'location_type_id': 'lt-1',
            'parent_id': None, 'capacity': 2, 'active': True}},
        'services': {'svc-1': {'id': 'svc-1', 'department_id': 'dept-1', 'active': True}},
        'categories': {}, 'capabilities': {},
        'location_types': {'lt-1': {'id': 'lt-1', 'department_id': 'dept-1', 'active': True}},
        'operating_calendars': {},
        'date_sets': {}, 'resource_pools': {}, 'programmes': {}, 'rotation_types': {}, 'cohorts': {},
        'recurring_series': [], 'exceptions': [], 'scheduling_facts': [], 'wishes': [], 'tags': [],
        'programme_memberships': [], 'mentorships': [], 'rotation_type_service_grants': [],
        'type_lead_ownership': [],
    }
    prepared = validation.prepare_assignment_trials(base)
    assert prepared['shifts'][0]['capacity_absence']['available_capacity'] == 0
    trial_shift = {**prepared['shifts'][0], 'participants': [{
        'id': 'a-1', 'person_id': 'person-open', 'start': start, 'end': end,
        'participation': 'staff', 'overtime': False, 'fixed': False,
        'supervisor_person_id': None, 'team_lead': False, 'segments': [], 'revision': 1}]}
    checked = validation.evaluate({**prepared, 'shifts': [trial_shift]})
    state = checked['capacity_absence']['shift-1']
    assert state['available_capacity'] == 1
    assert [(s['person_id'], s['closed']) for s in state['slots']] == [
        ('person-open', False), ('person-closed', True)]


@pytest.mark.parametrize('full_check', [False, True], ids=['allow_partial', 'full_check'])
def test_generation_apply_succeeds_on_capacity_slot_closure_and_roundtrips_undo_redo(
    cp_sat_engine, monkeypatch, full_check
):
    from apps.api.services import planning

    h = cp_sat_engine
    if full_check:
        monkeypatch.setattr(planning, 'background_checks_available', lambda _db: False)
    draft = h.shift(h.workspace(), people=[])['workspace']
    shift, = h.detail(draft)['shifts']
    away = h.seed['people'][0]
    close(h, shift, away)
    draft = h.detail(draft)['workspace']

    job = _generated(h, draft)
    assert job['status'] == 'succeeded', job
    assert job['result']['additions']
    assert all(row['participant']['person_id'] != away for row in job['result']['additions'])

    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': draft['id'],
        'job_id': job['id'],
        'reason': 'Synthetic placements with capacity closure',
    }, revision=draft['revision'])
    assert applied['reconciliation']['status'] == 'applied'
    applied_ws = applied['workspace']
    saved_shift, = h.detail(applied_ws)['shifts']
    added_people = sorted(row['participant']['person_id'] for row in job['result']['additions'])
    assert sorted(p['person_id'] for p in saved_shift['participants']) == added_people
    assert away not in added_people
    assert saved_shift['capacity_absence']['closed_capacity'] == 1
    assert saved_shift['capacity_absence']['available_capacity'] == len(added_people)
    assert not saved_shift['capacity_absence']['closed_session']

    validated = h.command('coordinator', 'workspace.validate', {'reason': 'Check applied closure rota'},
                          applied_ws['id'], applied_ws['revision'])
    assert validated['validation']['valid']
    assert validated['validation']['capacity_absence'][shift['id']] == saved_shift['capacity_absence']
    assert h.snapshot(applied_ws)['shifts'][0]['capacity_absence'] == saved_shift['capacity_absence']

    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo applied placements'},
                       applied_ws['id'], validated['workspace']['revision'])['workspace']
    undone_shift, = h.detail(undone)['shifts']
    assert undone_shift['participants'] == []
    assert undone_shift['capacity_absence']['closed_capacity'] == 1
    assert [(s['person_id'], s['closed']) for s in undone_shift['capacity_absence']['slots']] == [(away, True)]

    redone = h.command('coordinator', 'workspace.redo', {'reason': 'Redo applied placements'},
                       undone['id'], undone['revision'])['workspace']
    redone_shift, = h.detail(redone)['shifts']
    assert sorted(p['person_id'] for p in redone_shift['participants']) == added_people
    assert redone_shift['capacity_absence'] == saved_shift['capacity_absence']


def test_generation_apply_succeeds_with_prestaffed_multi_slot_and_whole_session_closures(cp_sat_engine):
    h = cp_sat_engine
    ordered = sorted(h.seed['people'])
    away, existing = ordered[0], ordered[-1]
    typ = duty_type(h, 2)
    workspace, (open_shift, closed_shift) = rota(h, typ, (EVENING, [existing]), (NEXT_MORNING, [away]))
    # Open shift: existing has the lexicographically highest id so CP-SAT adds a person with a lower id.
    close(h, open_shift, away)
    # Second shift: whole-session closure stays closed while the open shift is filled.
    close(h, closed_shift, away, closure_scope='whole_session')
    draft = h.detail(workspace)['workspace']

    job = _generated(h, draft)
    assert job['status'] == 'succeeded', job
    assert [row['shift_id'] for row in job['result']['additions']] == [open_shift['id']]
    added_person = job['result']['additions'][0]['participant']['person_id']
    assert added_person != away and added_person < existing

    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': draft['id'],
        'job_id': job['id'],
        'reason': 'Synthetic multi-slot and whole-session closure placements',
    }, revision=draft['revision'])
    assert applied['reconciliation']['status'] == 'applied'
    shifts = {row['id']: row for row in h.detail(applied['workspace'])['shifts']}
    assert sorted(p['person_id'] for p in shifts[open_shift['id']]['participants']) == [added_person, existing]
    assert [(s['person_id'], s['closed']) for s in shifts[open_shift['id']]['capacity_absence']['slots']] == [
        (added_person, False), (existing, False), (away, True)]
    assert shifts[closed_shift['id']]['closed'] is True
    assert shifts[closed_shift['id']]['capacity_absence']['closed_session'] is True

    validated = h.command('coordinator', 'workspace.validate', {'reason': 'Validate multi-closure rota'},
                          applied['workspace']['id'], applied['workspace']['revision'])
    assert validated['validation']['valid']


def test_generation_apply_succeeds_on_recurring_series_with_capacity_slot_closure(cp_sat_engine):
    h = cp_sat_engine
    away, existing = h.seed['people'][:2]
    typ = duty_type(h, 2)
    series = h.configure('recurring_series', {
        'name': 'Synthetic recurring capacity closure series',
        'starts_on': '2026-10-01',
        'ends_on': '2026-11-01',
        'assignment_type_id': typ,
        'location_id': h.seed['locations'][0],
        'definition': {
            'timezone': 'Etc/GMT-2',
            'anchor': '2026-10-04',
            'days': [{'weekday': 6, 'start_time': '08:00', 'end_time': '12:00'}],
            'service_ids': [h.seed['services'][0]],
            'default_person_ids': [away, existing],
            'usual_assignees_fixed': False,
        },
    })['record']
    draft = h.command('coordinator', 'workspace.create', {
        'name': 'Synthetic recurring closure draft',
        'starts_on': '2026-10-04',
        'ends_on': '2026-10-11',
        'series_ids': [series['id']],
    })['workspace']
    shift, = h.detail(draft)['shifts']
    assert shift['series_id'] == series['id']
    close(h, shift, away)
    # Remove the closed usual assignee while keeping their colleague so the recurring occurrence stays open for CP-SAT cover.
    edited = edit(h, draft, shift, [existing])['workspace']

    job = _generated(h, edited)
    assert job['status'] == 'succeeded', job
    assert job['result']['additions']
    assert all(row['participant']['person_id'] != away for row in job['result']['additions'])

    applied = h.command('coordinator', 'generation.apply', {
        'workspace_id': edited['id'],
        'job_id': job['id'],
        'reason': 'Apply recurring series placement around closed slot',
    }, revision=edited['revision'])
    assert applied['reconciliation']['status'] == 'applied'
    saved_shift, = h.detail(applied['workspace'])['shifts']
    assert saved_shift['series_modified'] is True
    assert len(saved_shift['participants']) == 2
    assert away not in {p['person_id'] for p in saved_shift['participants']}
    assert saved_shift['capacity_absence']['closed_capacity'] == 1
    assert saved_shift['capacity_absence']['available_capacity'] == 2

    validated = h.command('coordinator', 'workspace.validate', {'reason': 'Validate recurring closure apply'},
                          applied['workspace']['id'], applied['workspace']['revision'])
    assert validated['validation']['valid']
    assert validated['validation']['capacity_absence'][shift['id']] == saved_shift['capacity_absence']

    undone = h.command('coordinator', 'workspace.undo', {'reason': 'Undo recurring series apply'},
                       applied['workspace']['id'], validated['workspace']['revision'])['workspace']
    undone_shift, = h.detail(undone)['shifts']
    assert [p['person_id'] for p in undone_shift['participants']] == [existing]
    assert undone_shift['capacity_absence']['closed_capacity'] == 1

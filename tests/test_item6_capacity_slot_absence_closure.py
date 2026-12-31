"""Per-person capacity closure projections stay consistent across consumers."""
import json

import pytest
from sqlalchemy import event, select

from apps.api import models as m, snapshots
from apps.api.db import transaction
from packages.contracts import tenancy
from packages.domain.capacity_absence import (
    CLOSED_PERSON_CAPACITY,
    CLOSED_SESSION,
    UNAVAILABLE_STAFF,
    UNFILLED_CAPACITY,
    project_capacity_slot_absence,
)
from packages.domain.schedule_facts import shift_state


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


def test_a_published_session_shows_the_state_and_never_the_written_reason(backend):
    h = backend
    workspace, shift = staffed(h)
    h.publish(workspace)
    own, colleague = h.seed['people'][:2]

    def session(role):
        body = h.get(role, '/api/schedule/sessions?start=2026-10-04&end=2026-10-05')
        assert REASON not in json.dumps(body) and 'capacity_slot_closures' not in json.dumps(body), role
        return next((row for row in body['shifts'] if row['id'] == shift['id']), None)

    assert 'capacity_absence' not in session('staff') and 'capacity_absence' not in session('coordinator')
    close(h, shift, colleague)
    planner = session('coordinator')
    assert not planner['closed'] and [row['closed'] for row in planner['capacity_absence']['slots']].count(True) == 1
    assert 'capacity_absence' not in session('staff'), "a colleague's closed place is not shown to staff"
    close(h, shift, own)
    planner = session('coordinator')
    assert planner['closed'] and planner['capacity_absence']['closed_session']
    seen = session('staff')
    assert seen is None or seen['closed'] and {row['person_id'] for row in seen['capacity_absence']['slots']} <= {own}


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

    closure = [{'person_id': 'away', 'capacity_slot_key': 'away', 'closure_scope': 'person_capacity', 'status': 'active'}]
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

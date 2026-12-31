"""Per-person capacity closure projections stay consistent across consumers."""
from apps.api import models as m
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

"""Regression coverage for durable request/leave provenance lifecycle semantics."""
from datetime import datetime, timedelta, timezone, UTC
from types import SimpleNamespace

import pytest

from apps.api import models as m
from packages.domain.request_leave_provenance import effective_status, provenance_values, row_is_operational
from packages.domain.validation import attendance_blockers


def test_request_and_availability_have_the_same_durable_provenance_columns():
    expected = {"source_kind", "source_ref", "import_batch_id", "import_row_no", "category",
                "effective_from", "effective_until", "unresolved"}
    assert expected <= set(m.RequestRecord.__table__.columns.keys())
    assert expected <= set(m.Availability.__table__.columns.keys())


def test_import_provenance_is_typed_and_traceable():
    values = provenance_values(source_kind="import", source_ref="leave.csv#row-7",
                               import_batch_id="batch-1", import_row_no=7, category="leave")
    assert values == {
        "source_kind": "import", "source_ref": "leave.csv#row-7", "import_batch_id": "batch-1",
        "import_row_no": 7, "category": "leave", "unresolved": False,
        "effective_from": None, "effective_until": None,
    }


def test_unresolved_period_is_fail_closed_and_visible():
    row = SimpleNamespace(unresolved=True, status="unresolved", retracted=False,
                          effective_until=None, end=None)
    assert effective_status(row) == "unresolved"
    assert row_is_operational(row)


def test_effective_until_retires_without_mutating_the_row():
    until = datetime.now(UTC) - timedelta(days=1)
    row = SimpleNamespace(unresolved=False, status="approved", retracted=False,
                          effective_until=until, end=until + timedelta(days=2))
    assert effective_status(row) == "retired"
    assert row.status == "approved"
    assert row_is_operational(row) is False


def test_snapshot_mapping_preserves_unresolved_and_retired_states():
    unresolved = {"unresolved": True, "status": "unresolved", "effective_until": None, "retracted": False}
    retired = {"unresolved": False, "status": "approved", "effective_until": datetime.now(UTC) - timedelta(days=1),
               "retracted": False}
    assert effective_status(unresolved) == "unresolved"
    assert effective_status(retired) == "retired"
    assert row_is_operational(unresolved)
    assert not row_is_operational(retired)


def test_unresolved_period_is_explicit_in_preflight_blocker_message():
    data = {
        "people": {"p1": {"active": True}},
        "availability": [{"id": "a1", "person_id": "p1", "start": "2026-01-01T08:00:00+00:00",
                           "end": "2026-01-01T12:00:00+00:00", "unresolved": True, "status": "unresolved",
                           "effective_until": None, "retracted": False}],
    }
    shift = {"start": "2026-01-01T09:00:00+00:00", "end": "2026-01-01T10:00:00+00:00"}
    blockers = list(attendance_blockers(data, shift, {}, "p1",
                                        datetime(2026, 1, 1, 9, tzinfo=UTC),
                                        datetime(2026, 1, 1, 10, tzinfo=UTC)))
    assert any("Unresolved" in message for _, message, _, _ in blockers)


def test_unresolved_availability_with_false_count_is_kept_and_blocks_generation(h):
    """Snapshot projection must keep unresolved leave even when its count flag is false."""
    from apps.api import models as m
    from apps.api.db import transaction
    from packages.domain.cp_sat import generate
    from packages.domain.validation import evaluate
    from packages.domain.time import aware

    people = [h.seed['people'][0]]
    workspace = h.shift(h.workspace(), people=people)['workspace']
    start, end = aware('2026-10-04T08:00:00+02:00'), aware('2026-10-04T12:00:00+02:00')
    with transaction(h.app.state.engine, write=True) as db:
        db.add_all(m.Availability(
            department_id=h.seed['department_id'], person_id=person, start=start, end=end,
            kind='recorded_leave', counts_as_unavailable=False, private_reason='Synthetic unresolved leave',
            source_ref='test:unresolved-false-count',
            recorded_by=h.seed['identities']['coordinator'], status='unresolved', unresolved=True,
        ) for person in h.seed['people'])
        organisation = db.get(m.Organisation, h.seed['organisation_id'])
        organisation.availability_revision += 1

    snapshot = h.snapshot(workspace)
    rows = [row for row in snapshot['availability'] if row.get('source_ref') == 'test:unresolved-false-count']
    assert {row['person_id'] for row in rows} == set(h.seed['people'])
    assert all(not row['counts_as_unavailable'] for row in rows)
    evaluation = evaluate(snapshot, explain_findings=False)
    assert any(row['code'] == 'UNAVAILABLE' for row in evaluation['findings'])
    result = generate(snapshot, 5, workers=1, deterministic=True)
    assert not result['additions']


@pytest.mark.parametrize("bad", [-1, "1"])
def test_import_row_number_is_rejected(bad):
    with pytest.raises(ValueError):
        provenance_values(source_kind="import", import_row_no=bad)

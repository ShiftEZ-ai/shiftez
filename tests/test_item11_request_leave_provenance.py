"""Regression coverage for durable request/leave provenance lifecycle semantics."""
from datetime import datetime, timedelta, timezone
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
    until = datetime.now(timezone.utc) - timedelta(days=1)
    row = SimpleNamespace(unresolved=False, status="approved", retracted=False,
                          effective_until=until, end=until + timedelta(days=2))
    assert effective_status(row) == "retired"
    assert row.status == "approved"
    assert row_is_operational(row) is False


def test_snapshot_mapping_preserves_unresolved_and_retired_states():
    unresolved = {"unresolved": True, "status": "unresolved", "effective_until": None, "retracted": False}
    retired = {"unresolved": False, "status": "approved", "effective_until": datetime.now(timezone.utc) - timedelta(days=1),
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
                                        datetime(2026, 1, 1, 9, tzinfo=timezone.utc),
                                        datetime(2026, 1, 1, 10, tzinfo=timezone.utc)))
    assert any("Unresolved" in message for _, message, _, _ in blockers)


@pytest.mark.parametrize("bad", [-1, "1"])
def test_import_row_number_is_rejected(bad):
    with pytest.raises(ValueError):
        provenance_values(source_kind="import", import_row_no=bad)

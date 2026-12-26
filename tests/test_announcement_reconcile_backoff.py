"""Announcement reconciliation failures back off per department without hiding healthy work."""
from datetime import date, datetime, timedelta, timezone

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import announcements


def _active_notice(h):
    with transaction(h.app.state.engine, write=True) as db:
        row = m.DepartmentContent(department_id=h.seed["department_id"], name="Synthetic retry notice",
                                  kind="announcement", starts_on=date(2020, 1, 1))
        db.add(row)
        db.flush()
        return row.id


def test_reconciliation_failure_backs_off_and_quarantines_one_department(h, monkeypatch, caplog):
    department_id = h.seed["department_id"]
    _active_notice(h)
    now = [datetime(2026, 1, 1, tzinfo=timezone.utc)]
    calls = []

    monkeypatch.setattr(m, "now", lambda: now[0])
    monkeypatch.setattr(announcements, "_reconcile_retry_settings", lambda db: (10, 40))
    monkeypatch.setattr(announcements, "_RECONCILE_QUARANTINE_AFTER", 2)

    def fail(db, department, *, pending_only=False):
        calls.append((department.id, pending_only))
        raise RuntimeError("synthetic failure")

    monkeypatch.setattr(announcements, "_reconcile_department", fail)
    with transaction(h.app.state.engine, write=True) as db:
        assert announcements.reconcile(db) == set()
    assert calls == [(department_id, False)]

    # The failed department is invisible to the worker's cheap pending probe until its retry is due.
    with transaction(h.app.state.engine, write=True) as db:
        assert announcements.reconcile(db, pending_only=True) == set()
    assert calls == [(department_id, False)]

    now[0] += timedelta(seconds=9)
    with transaction(h.app.state.engine, write=True) as db:
        assert announcements.reconcile(db) == set()
    assert calls == [(department_id, False)]

    now[0] += timedelta(seconds=1)
    with transaction(h.app.state.engine, write=True) as db:
        assert announcements.reconcile(db) == set()
    assert calls == [(department_id, False), (department_id, False)]
    failure = announcements._reconcile_failure(db, department_id)
    assert failure["attempts"] == 2 and failure["quarantined"]
    assert caplog.records[-1].message == "announcement_reconcile_quarantined"
    assert caplog.records[-1].retry_seconds == 20

    now[0] += timedelta(seconds=20)
    with transaction(h.app.state.engine, write=True) as db:
        assert announcements.reconcile(db) == set()
    assert calls == [(department_id, False), (department_id, False)]

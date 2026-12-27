"""A person's leave and weekly availability, under the existing absence-reading permissions."""
from types import SimpleNamespace
from datetime import date, timedelta

from sqlalchemy import or_, select

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.serialization import record
from .leave_disclosure import disclosure_scope, leave_wording
from . import leave_types
from .person_record import require_person


def list_availability(db, actor, person_id, start, end):
    require_role(actor, "staff", "coordinator", "approver")
    require_person(db, actor, person_id, ("coordinator", "approver"))
    from .availability import read_window, visible_record_clause
    lo, hi = read_window(db, actor, start, end)
    department = db.get(m.Department, actor.department_id)
    rows = list(db.scalars(select(m.Availability).where(
        m.Availability.department_id == actor.department_id, m.Availability.person_id == person_id,
        visible_record_clause(), m.Availability.start < hi, m.Availability.end > lo)
        .order_by(m.Availability.start, m.Availability.id).limit(2001)))
    report_ids = {row.request_id for row in rows if row.request_id}
    reports = {row.id: row for row in db.scalars(select(m.RequestRecord).where(
        m.RequestRecord.department_id == actor.department_id, m.RequestRecord.id.in_(report_ids),
        m.RequestRecord.kind == 'absence_report'))} if report_ids else {}
    requests = list(db.scalars(select(m.RequestRecord).where(
        m.RequestRecord.department_id == actor.department_id, m.RequestRecord.person_id == person_id,
        m.RequestRecord.kind == "leave", m.RequestRecord.start < hi, m.RequestRecord.end > lo)
        .order_by(m.RequestRecord.start, m.RequestRecord.id).limit(2001)))
    patterns = list(db.scalars(select(m.AvailabilityPattern).where(
        m.AvailabilityPattern.department_id == actor.department_id, m.AvailabilityPattern.person_id == person_id,
        m.AvailabilityPattern.starts_on < end,
        or_(m.AvailabilityPattern.ends_on.is_(None), m.AvailabilityPattern.ends_on > start))
        .order_by(m.AvailabilityPattern.starts_on, m.AvailabilityPattern.id).limit(2001)))
    team = actor.permits("coordinator", "approver")
    names = {row['id']: row['leave_type_name'] for row in leave_types.names(db, actor.department_id,
             [record(row) for row in rows[:2000] + requests[:2000]])}
    pattern_points = []
    pattern_days = {}
    first, last = date.fromisoformat(start) if isinstance(start, str) else start, date.fromisoformat(end) if isinstance(end, str) else end
    for pattern in patterns[:2000]:
        day = max(first, pattern.starts_on)
        stop = min(last, pattern.ends_on) if pattern.ends_on else last
        while day < stop:
            if day.weekday() in pattern.weekdays:
                pattern_points.append((pattern.person_id, day, day + timedelta(days=1)))
                pattern_days.setdefault(pattern.id, day)
            day += timedelta(days=1)
    leave_scope = disclosure_scope(db, actor, [(row.person_id, row.start, row.end) for row in rows[:2000] + requests[:2000]]
                                   + pattern_points)
    return {"person_id": person_id, "start": start.isoformat(), "end": end.isoformat(),
            "leave_reason_display": department.leave_reason_display,
            "availability": [{**record(row, exclude=("private_reason", "leave_type")),
                              **leave_wording(department, actor, reports.get(row.request_id) or row, names[row.id],
                                              scope=leave_scope, on=row.start, until=row.end)}
                             for row in rows[:2000]],
            "requests": [{**record(row, exclude=("private_reason", "decision_reason", *(() if team else ("workspace_id",)))),
                          **leave_wording(department, actor, SimpleNamespace(
                              person_id=row.person_id, kind="approved_leave", leave_type="", leave_type_id=row.leave_type_id,
                              private_reason=row.private_reason, end=row.end), names[row.id], scope=leave_scope, on=row.start, until=row.end)}
                         for row in requests[:2000]],
            "patterns": [{**record(row, exclude=("note",)), **leave_wording(department, actor, SimpleNamespace(
                person_id=row.person_id, kind="weekly_unavailable", leave_type="", private_reason=row.note),
                scope=leave_scope, on=pattern_days.get(row.id, row.starts_on))}
                         for row in patterns[:2000]],
            "availability_partial": len(rows) > 2000, "requests_partial": len(requests) > 2000,
            "patterns_partial": len(patterns) > 2000, "balances_supported": False}

"""Deterministic aggregation of published duty cover gaps.

The API supplies one row per published duty.  This module deliberately knows
nothing about persistence or authorisation so the same aggregation can be used
by reports and small in-memory tests.
"""

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Mapping


@dataclass(frozen=True)
class StaffingGapDuty:
    shift_id: str
    start: str
    end: str
    assignment_type_id: str
    location_id: str
    status: str
    places_needed: int
    places_open: int


@dataclass(frozen=True)
class StaffingGapGroup:
    day: date
    department_id: str
    assignment_type_id: str
    location_id: str
    duties_checked: int
    duties_below_cover: int
    places_open: int
    duties_cancelled: int
    duties_unavailable: int
    duties: tuple[StaffingGapDuty, ...]


def _day(value) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _number(value) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _duty_status(slot: Mapping) -> tuple[str, int, int]:
    if slot.get("cancelled") or slot.get("status") in {"cancelled", "closed"}:
        return "cancelled", 0, 0
    if not slot.get("evidence", True):
        return "unavailable", 0, 0
    open_places = _number(slot.get("places_open", slot.get("open")))
    needed = max(_number(slot.get("places_needed", slot.get("required"))), open_places)
    if open_places:
        return "understaffed", needed, open_places
    return "checked", needed, 0


def aggregate_staffing_gaps(
    slots: Iterable[Mapping],
    *,
    starts_on: date | None = None,
    ends_on: date | None = None,
    organisation_id: str | None = None,
    department_id: str | None = None,
    location_ids: Iterable[str] = (),
) -> dict:
    """Group published duty evidence by local day, duty type and location.

    ``ends_on`` is exclusive.  When an organisation or department is supplied,
    rows outside that scope are ignored before aggregation.  This makes the
    reducer safe for callers that combine rows from several tenants while the
    API still enforces the same scope at the database boundary.
    """
    locations = frozenset(location_ids)
    groups: dict[tuple, dict] = {}
    totals = {key: 0 for key in (
        "duties_checked", "duties_below_cover", "places_open",
        "duties_cancelled", "duties_unavailable",
    )}
    for slot in slots:
        if organisation_id is not None and slot.get("organisation_id") != organisation_id:
            continue
        if department_id is not None and slot.get("department_id") != department_id:
            continue
        location_id = slot.get("location_id")
        if locations and location_id not in locations:
            continue
        day = _day(slot.get("day", slot.get("start")))
        if starts_on is not None and day < starts_on:
            continue
        if ends_on is not None and day >= ends_on:
            continue
        assignment_type_id = str(slot.get("assignment_type_id") or "")
        department = str(slot.get("department_id") or "")
        location = str(location_id or "")
        status, needed, open_places = _duty_status(slot)
        key = (day, department, assignment_type_id, location)
        group = groups.setdefault(key, {
            "day": day, "department_id": department,
            "assignment_type_id": assignment_type_id, "location_id": location,
            "duties_checked": 0, "duties_below_cover": 0, "places_open": 0,
            "duties_cancelled": 0, "duties_unavailable": 0, "duties": [],
        })
        if status == "cancelled":
            group["duties_cancelled"] += 1
            totals["duties_cancelled"] += 1
        elif status == "unavailable":
            group["duties_unavailable"] += 1
            totals["duties_unavailable"] += 1
        else:
            group["duties_checked"] += 1
            totals["duties_checked"] += 1
            if status == "understaffed":
                group["duties_below_cover"] += 1
                group["places_open"] += open_places
                totals["duties_below_cover"] += 1
                totals["places_open"] += open_places
        group["duties"].append(StaffingGapDuty(
            shift_id=str(slot["shift_id"]), start=str(slot["start"]), end=str(slot["end"]),
            assignment_type_id=assignment_type_id, location_id=location,
            status=status, places_needed=needed, places_open=open_places,
        ))

    ordered = []
    for key in sorted(groups):
        row = groups[key]
        row["duties"].sort(key=lambda duty: (duty.start, duty.shift_id))
        ordered.append(StaffingGapGroup(**row))
    return {
        "duties_checked": totals["duties_checked"],
        "duties_below_cover": totals["duties_below_cover"],
        "places_open": totals["places_open"],
        "shortfall": totals["places_open"],
        "duties_cancelled": totals["duties_cancelled"],
        "duties_unavailable": totals["duties_unavailable"],
        "groups": ordered,
    }


# A descriptive alias for callers that want the report vocabulary.
staffing_gap_summary = aggregate_staffing_gaps

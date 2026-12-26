"""Read-only historical staffing gap report over published duty evidence."""

from datetime import date, timedelta
from dataclasses import asdict
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from apps.api import models as m
from apps.api.auth import require_permission
from apps.api.errors import require
from packages.domain.coverage import coverage_rows
from packages.domain.staffing_gaps import aggregate_staffing_gaps
from packages.domain.time import aware, local_midnight


MAX_DAYS = 366


def _coverage_by_shift(validation):
    if not isinstance(validation, dict) or not isinstance(validation.get("coverage"), list):
        return None
    rows = coverage_rows(validation)
    result = {}
    for row in rows:
        result.setdefault(row.get("shift_id"), []).append(row)
    return result


def _published_rows(db, actor, starts_on, ends_on, location_ids):
    """Load the immutable publication evidence in one scoped SQL statement."""
    P, W, D = m.Publication, m.Workspace, m.Department
    query = (select(P)
             .join(W, W.id == P.workspace_id)
             .join(D, D.id == P.department_id)
             .where(
                 P.department_id == actor.department_id,
                 D.organisation_id == actor.organisation_id,
                 P.current.is_(True),
                 W.archived_at.is_(None),
                 P.starts_on < ends_on,
                 func.coalesce(P.effective_until, P.ends_on) > starts_on,
             )
             .order_by(P.starts_on, P.sequence))
    zone = db.get(m.Organisation, actor.organisation_id).timezone
    lower, upper = local_midnight(starts_on, zone), local_midnight(ends_on, zone)
    slots = []
    for publication in db.scalars(query):
        snapshot = publication.snapshot if isinstance(publication.snapshot, dict) else {}
        validation = _coverage_by_shift(publication.validation)
        for shift in snapshot.get("shifts", ()):
            if not isinstance(shift, dict) or not shift.get("id") or not shift.get("start"):
                continue
            start = aware(shift["start"])
            if start < lower or start >= upper:
                continue
            # A replacement publication owns its date range.  Overnight duties
            # remain with the publication on the day they started.
            if publication.effective_until and start >= local_midnight(publication.effective_until, zone):
                continue
            location_id = shift.get("location_id")
            if location_ids and location_id not in location_ids:
                continue
            rows = (validation or {}).get(shift["id"], ()) if validation is not None else ()
            active = [row for row in rows if row.get("status") not in {"cancelled", "closed"}]
            if shift.get("cancelled") or shift.get("closed") or (rows and not active):
                status, needed, open_places = "cancelled", 0, 0
            elif validation is None or not rows:
                status, needed, open_places = "unavailable", 0, 0
            else:
                needed = max((int(row.get("places_needed", row.get("required", 0)) or 0) for row in active), default=0)
                open_places = max((int(row.get("places_open", 0) or 0) for row in active), default=0)
                status = "understaffed" if open_places else "checked"
            slots.append({
                "organisation_id": actor.organisation_id,
                "department_id": publication.department_id,
                "day": start.astimezone(ZoneInfo(zone)).date(),
                "shift_id": shift["id"], "start": start.isoformat(),
                "end": aware(shift.get("end", shift["start"])).isoformat(),
                "assignment_type_id": shift.get("assignment_type_id"),
                "location_id": location_id,
                "cancelled": status == "cancelled", "evidence": status != "unavailable",
                "places_needed": needed, "places_open": open_places,
            })
    return slots


def report(db, actor, starts_on: date | None, ends_on: date | None, *, weeks: int = 4,
           department_id: str | None = None, location_id: str | None = None,
           location_ids: list[str] | None = None):
    require_permission(actor, "staffing_outlook.read")
    require(department_id in (None, actor.department_id), "NOT_FOUND", "Department not found", 404)
    if starts_on is None:
        starts_on = m.now().astimezone(ZoneInfo(
            db.get(m.Organisation, actor.organisation_id).timezone)).date()
    if ends_on is None:
        ends_on = starts_on + timedelta(days=weeks * 7)
    require(ends_on > starts_on, "INVALID_RANGE", "Choose a period with an end after its start", 422)
    require((ends_on - starts_on).days <= MAX_DAYS, "INVALID_RANGE", "Choose a period of at most one year", 422)
    filters = set(location_ids or ())
    if location_id:
        filters.add(location_id)
    if len(filters) > 100:
        require(False, "INVALID_FILTER", "Choose at most 100 locations", 422)
    if filters:
        found = set(db.scalars(select(m.Location.id).where(
            m.Location.department_id == actor.department_id, m.Location.id.in_(filters))))
        require(found == filters,
                "NOT_FOUND", "Location not found", 404)
    result = aggregate_staffing_gaps(
        _published_rows(db, actor, starts_on, ends_on, filters),
        starts_on=starts_on, ends_on=ends_on,
        organisation_id=actor.organisation_id, department_id=actor.department_id,
        location_ids=filters,
    )
    return {"starts_on": starts_on, "ends_on": ends_on,
            **{**result, "groups": [asdict(group) for group in result["groups"]]}}

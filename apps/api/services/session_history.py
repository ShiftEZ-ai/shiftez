"""What changed on a rota's sessions, newest first, read from the rota's own change sets."""
from datetime import date, datetime, time
from functools import cache
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, column, func, select, true
from sqlalchemy.exc import DataError
from sqlalchemy.orm import defer

from packages.contracts import schemas as s
from packages.domain.time import UTC, aware

from .. import models as m
from .. import undo_copies
from ..snapshots import workspace_shifts
from .access import department_person, require_role, scoped

EDITS = 60
PERSON_FIELDS = (("start", "Assignment start"), ("end", "Assignment end"), ("participation", "Participation"),
                 ("fixed", "Fixed assignment"), ("overtime", "Overtime"), ("team_lead", "Team lead"),
                 ("supervisor_person_id", "Supervision"), ("segments", "Assignment segments"))


def marked_copy(change):
    """Whether a copy carries either form marker, including an unknown or malformed marker."""
    return (change.before_snapshot.op("->")("_form").is_not(None)
            | change.before_snapshot.op("->")("_shared").is_not(None))


def view(shift):
    if shift is None:
        return None
    return {"start": shift["start"], "end": shift["end"], "cancelled": bool(shift.get("cancelled")), "locked": bool(shift.get("locked")),
            "location_id": shift.get("location_id"), "people": {p["person_id"]: {
                "start": p.get("start", shift["start"]), "end": p.get("end", shift["end"]),
                "participation": p.get("participation", "staff"), "fixed": bool(p.get("fixed")),
                "overtime": bool(p.get("overtime")), "team_lead": bool(p.get("team_lead")),
                "supervisor_person_id": p.get("supervisor_person_id"), "segments": p.get("segments") or []}
                for p in shift.get("participants", [])}}


def words(before, after, people):
    """What one edit changed on a session, in words; empty when it changed nothing."""
    a, b = view(before), view(after)
    if a == b:
        return []
    if a is None:
        return ["Session created"]
    if b is None:
        return ["Session removed"]
    changes = []
    added = [people.get(p, "Unknown") for p in sorted(b["people"]) if p not in a["people"]]
    removed = [people.get(p, "Unknown") for p in sorted(a["people"]) if p not in b["people"]]
    if added:
        changes.append("Added " + ", ".join(added))
    if removed:
        changes.append("Removed " + ", ".join(removed))
    for person_id in sorted(a["people"].keys() & b["people"].keys()):
        for field, label in PERSON_FIELDS:
            if a["people"][person_id][field] != b["people"][person_id][field]:
                changes.append(f"{label} changed for {people.get(person_id, 'Unknown')}")
    if (a["start"], a["end"]) != (b["start"], b["end"]):
        changes.append("Time changed")
    if a["location_id"] != b["location_id"]:
        changes.append("Location changed")
    if a["cancelled"] != b["cancelled"]:
        changes.append("Closed" if b["cancelled"] else "Reopened")
    if a["locked"] != b["locked"]:
        changes.append("Locked" if b["locked"] else "Unlocked")
    return changes or ["Details changed"]


def whole_copies(db, change_ids):
    """(edit id, session) for every session of the rota copies these edits keep for Undo, one copy in memory at a time."""
    for change_id in change_ids:
        copy = db.scalar(select(m.ChangeSet.before_snapshot).where(m.ChangeSet.id == change_id))
        for row in undo_copies.content(copy).get("shifts", []):
            yield change_id, row


def kept_sessions(db):
    """The sessions inside the kept copies as rows, so the database picks out the few that are asked for."""
    kept = m.ChangeSet.before_snapshot
    if db.get_bind().dialect.name == "postgresql":
        return func.json_array_elements(kept["shifts"]).table_valued(column("value", JSON)).render_derived(name="kept_session")
    return func.json_each(kept, "$.shifts").table_valued(column("value", JSON)).alias("kept_session")


def read(db, query, otherwise):
    """The query's rows. PostgreSQL opens no JSON that has a character its text cannot hold (NUL) anywhere in it, though it
    stores it: then `otherwise` finds the same rows in the whole copies."""
    try:
        with db.begin_nested():
            return db.execute(query).all()
    except DataError:
        return otherwise()


def sessions_on(db, workspace_id, change_ids, day, on_day):
    """Ids of the sessions that start on the day now, or did in any kept copy. The database narrows to the days around it,
    which hold every time zone's idea of the day; `on_day` decides."""
    n = day.toordinal()
    near = [date.fromordinal(x) for x in range(max(n - 2, 1), min(n + 2, date.max.toordinal()) + 1)]
    has_marked_copy = db.scalar(select(func.count()).select_from(m.ChangeSet).where(
        m.ChangeSet.id.in_(change_ids), marked_copy(m.ChangeSet)))
    if has_marked_copy:
        before = ((row["id"], row["start"]) for _, row in whole_copies(db, change_ids))
    else:
        kept = kept_sessions(db)
        key, start = (kept.c.value[name].as_string().label(name) for name in ("id", "start"))
        query = (select(key, start).select_from(m.ChangeSet).join(kept, true()).where(
            m.ChangeSet.id.in_(change_ids), func.substr(start, 1, 10).in_([x.isoformat() for x in near])).distinct())
        before = read(db, query, lambda: ((row["id"], row["start"]) for _, row in whole_copies(db, change_ids)))
    now = db.execute(select(m.Shift.id, m.Shift.start).where(m.Shift.workspace_id == workspace_id,
        m.Shift.start >= datetime.combine(near[0], time.min, UTC), m.Shift.start <= datetime.combine(near[-1], time.max, UTC)))
    return {key for rows in (before, now) for key, start in rows if on_day(start)}


def edits(db, actor, workspace_id, wanted):
    """The rota's last edits as (edit, sessions before, sessions after), newest first, and names for the words.

    Only the sessions `wanted(rota id, edit ids)` names are read: every edit keeps a copy of the whole rota."""
    require_role(actor, *s.PERMISSIONS["planning.read"])
    workspace = scoped(db, m.Workspace, workspace_id, actor, options=(
        defer(m.Workspace.validation), defer(m.Workspace.review_snapshot)))
    C = m.ChangeSet
    sets = db.execute(select(C.id, C.created_at, C.actor_id, C.reason, C.undone).where(C.workspace_id == workspace.id)
                      .order_by(C.created_at.desc(), C.seq.desc()).limit(EDITS)).all()
    people = dict(db.execute(select(m.Person.id, m.Person.display_name).where(
        department_person(actor.organisation_id, actor.department_id))).all())

    @cache
    def who(identity_id):
        row = db.get(m.Identity, identity_id)
        return row.display_name if row else "Unknown"

    copies, after = {change.id: {} for change in sets}, {}
    if ids := wanted(workspace.id, list(copies)):
        has_marked_copy = db.scalar(select(func.count()).select_from(C).where(C.id.in_(copies), marked_copy(C)))
        if has_marked_copy:
            rows = (x for x in whole_copies(db, copies) if x[1]["id"] in ids)
        else:
            kept = kept_sessions(db)
            query = (select(C.id, kept.c.value).select_from(C).join(kept, true())
                     .where(C.id.in_(copies), kept.c.value["id"].as_string().in_(ids)))
            rows = read(db, query, lambda: (x for x in whole_copies(db, copies) if x[1]["id"] in ids))
        for change_id, row in rows:
            copies[change_id][row["id"]] = row
        after = {row["id"]: row for row in workspace_shifts(db, workspace.id, shift_ids=ids)}
    steps = []
    for change in sets:
        before = copies[change.id]
        steps.append((change, before, after))
        after = before

    def entry(change, changes):
        return {"at": change.created_at.isoformat(), "by": who(change.actor_id), "reason": change.reason,
                "undone": change.undone, "changes": changes}
    return steps, people, entry


def of_session(db, actor, workspace_id, shift_id):
    # No session has a NUL in its id, and PostgreSQL refuses one in a text parameter.
    steps, people, entry = edits(db, actor, workspace_id, lambda *_: set() if "\x00" in shift_id else {shift_id})
    entries = [entry(change, changes) for change, before, after in steps
               if (changes := words(before.get(shift_id), after.get(shift_id), people))]
    return {"shift_id": shift_id, "entries": entries, "partial": len(steps) == EDITS}


def of_day(db, actor, workspace_id, day: date):
    """Every session that starts on the day, or did before the edit; one that moved is on both its days."""
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)

    @cache
    def on_day(start):
        return aware(start).astimezone(zone).date() == day

    steps, people, entry = edits(db, actor, workspace_id,
                                 lambda rota_id, change_ids: sessions_on(db, rota_id, change_ids, day, on_day))
    entries = []
    for change, before, after in steps:
        found = {key: row for rows in (before, after) for key, row in rows.items() if on_day(row["start"])}
        for key, row in sorted(found.items(), key=lambda x: (x[1]["start"], x[0])):
            if changes := words(before.get(key), after.get(key), people):
                entries.append({**entry(change, changes), "session": {
                    "id": key, "start": row["start"], "end": row["end"], "assignment_type_id": row.get("assignment_type_id"),
                    "location_id": row.get("location_id"), "service_ids": row.get("service_ids") or []}})
    return {"day": day.isoformat(), "entries": entries, "partial": len(steps) == EDITS}

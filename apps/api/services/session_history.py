"""What changed on a rota's sessions, newest first, read from the rota's own change sets."""
from datetime import date, datetime, time
from functools import cache
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, case, column, func, literal, select, true
from sqlalchemy.exc import DataError
from sqlalchemy.orm import defer

from packages.contracts import schemas as s
from packages.domain.solver_summary import FINDING_NAMES, NOT_USABLE
from packages.domain.time import UTC, aware
from packages.domain.validation import said_role

from .. import models as m
from ..change_snapshots import (
    ADDED_SHIFT_IDS_KEY,
    DELTA_FORMAT,
    SNAPSHOT_FORMAT_KEY,
    validate_snapshot_format,
)
from ..errors import require
from ..snapshots import workspace_shifts
from .access import department_person, require_role, scoped

EDITS = 60
PERSON_FIELDS = (("start", "Assignment start"), ("end", "Assignment end"), ("participation", "Participation"),
                 ("fixed", "Fixed assignment"), ("overtime", "Overtime"), ("team_lead", "Team lead"),
                 ("supervisor_person_id", "Supervision"), ("segments", "Assignment segments"),
                 ("override_reason", "Exception reason"))


def view(shift):
    if shift is None:
        return None
    return {"start": shift["start"], "end": shift["end"], "cancelled": bool(shift.get("cancelled")), "locked": bool(shift.get("locked")),
            "location_id": shift.get("location_id"), "people": {p["person_id"]: {
                "start": p.get("start", shift["start"]), "end": p.get("end", shift["end"]),
                "participation": said_role(p), "override_reason": p.get("override_reason"), "fixed": bool(p.get("fixed")),
                "overtime": bool(p.get("overtime")), "team_lead": bool(p.get("team_lead")),
                "supervisor_person_id": p.get("supervisor_person_id"), "segments": p.get("segments") or []}
                for p in shift.get("participants", [])}}


def words(before, after, people, override=None):
    """What one edit changed on a session, in words; empty when it changed nothing."""
    a, b = view(before), view(after)
    changes = []
    if override and (not after or override['shift_id'] != after['id']):
        override = None
    if override:
        # Record categories at decision time. Never reconstruct leave details or rule names from today's inputs.
        name = people.get(override['person_id'], 'Unknown')
        labels = [NOT_USABLE.get(code) or FINDING_NAMES.get(code, 'rule limit') for code in override['codes']]
        changes.append(f"Reason for {name} · {', '.join(labels)}")
    if a == b:
        return changes
    if a is None:
        return ["Session created", *changes]
    if b is None:
        return ["Session removed"]
    added = [people.get(p, "Unknown") for p in sorted(b["people"]) if p not in a["people"]]
    removed = [people.get(p, "Unknown") for p in sorted(a["people"]) if p not in b["people"]]
    if added:
        changes.append("Added " + ", ".join(added))
    if removed:
        changes.append("Removed " + ", ".join(removed))
    for person_id in sorted(a["people"].keys() & b["people"].keys()):
        for field, label in PERSON_FIELDS:
            if field == "override_reason" and override and override["person_id"] == person_id:
                continue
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
        snap = db.scalar(select(m.ChangeSet.before_snapshot).where(m.ChangeSet.id == change_id)) or {}
        validate_snapshot_format(snap.get(SNAPSHOT_FORMAT_KEY))
        for row in snap.get("shifts", []):
            yield change_id, row


def _walk_edit_copies(db, change_ids, ids):
    """Stream matching sessions and snapshot modes one ChangeSet at a time when SQL JSON extraction cannot run."""
    for change_id in change_ids:
        snap = db.scalar(select(m.ChangeSet.before_snapshot).where(m.ChangeSet.id == change_id)) or {}
        fmt = snap.get(SNAPSHOT_FORMAT_KEY)
        validate_snapshot_format(fmt)
        added = snap.get(ADDED_SHIFT_IDS_KEY)
        matched = [row for row in snap.get("shifts", []) if row["id"] in ids]
        if matched:
            for row in matched:
                yield change_id, row, fmt, added, snap.get("_assignment_override")
        else:
            yield change_id, None, fmt, added, snap.get("_assignment_override")


def kept_sessions(db):
    """The sessions inside the kept copies as rows, so the database picks out the few that are asked for."""
    kept = m.ChangeSet.before_snapshot
    if db.get_bind().dialect.name == "postgresql":
        shifts = kept["shifts"]
        listed = case((func.json_typeof(shifts) == "array", shifts), else_=literal([], JSON))
        return func.json_array_elements(listed).table_valued(column("value", JSON)).render_derived(name="kept_session")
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

    copies, modes, after, overrides = {change.id: {} for change in sets}, {}, {}, {}
    if ids := wanted(workspace.id, list(copies)):
        kept = kept_sessions(db)
        query = (
            select(
                C.id,
                kept.c.value,
                C.before_snapshot[SNAPSHOT_FORMAT_KEY].as_string(),
                C.before_snapshot[ADDED_SHIFT_IDS_KEY],
                C.before_snapshot["_assignment_override"],
            )
            .select_from(C)
            .outerjoin(kept, kept.c.value["id"].as_string().in_(ids))
            .where(C.id.in_(copies))
        )
        for change_id, row, fmt, added, override in read(db, query, lambda: _walk_edit_copies(db, copies, ids)):
            validate_snapshot_format(fmt)
            if override:
                overrides[change_id] = override
            if fmt == DELTA_FORMAT and added is not None:
                require(isinstance(added, list) and all(isinstance(sid, str) for sid in added),
                        "UNDO_SNAPSHOT_INVALID",
                        "This edit history snapshot is malformed and cannot be read safely", 409)
            if change_id not in modes:
                modes[change_id] = (fmt, frozenset(added) if isinstance(added, list) else frozenset())
            if row is not None:
                copies[change_id][row["id"]] = row
        after = {row["id"]: row for row in workspace_shifts(db, workspace.id, shift_ids=ids)}
    steps = []
    for change in sets:
        fmt, added_ids = modes.get(change.id, (None, frozenset()))
        if fmt == DELTA_FORMAT:
            before = {sid: row for sid, row in after.items() if sid not in added_ids}
            before.update(copies[change.id])
        else:
            before = copies[change.id]
        steps.append((change, before, after))
        after = before

    def entry(change, changes):
        return {"at": change.created_at.isoformat(), "by": who(change.actor_id), "reason": change.reason,
                "undone": change.undone, "changes": changes}
    def describe(change, before, after):
        return words(before, after, people, overrides.get(change.id))
    return steps, describe, entry


def of_session(db, actor, workspace_id, shift_id):
    # No session has a NUL in its id, and PostgreSQL refuses one in a text parameter.
    steps, describe, entry = edits(db, actor, workspace_id, lambda *_: set() if "\x00" in shift_id else {shift_id})
    entries = [entry(change, changes) for change, before, after in steps
               if (changes := describe(change, before.get(shift_id), after.get(shift_id)))]
    return {"shift_id": shift_id, "entries": entries, "partial": len(steps) == EDITS}


def of_day(db, actor, workspace_id, day: date):
    """Every session that starts on the day, or did before the edit; one that moved is on both its days."""
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)

    @cache
    def on_day(start):
        return aware(start).astimezone(zone).date() == day

    steps, describe, entry = edits(db, actor, workspace_id,
                                 lambda rota_id, change_ids: sessions_on(db, rota_id, change_ids, day, on_day))
    entries = []
    for change, before, after in steps:
        # Compact edits carry unchanged rows through by identity. Keep both sides of a move.
        found = {key: row for rows, other in ((before, after), (after, before)) for key, row in rows.items()
                 if on_day(row["start"]) and row is not other.get(key)}
        for key, row in sorted(found.items(), key=lambda x: (x[1]["start"], x[0])):
            if changes := describe(change, before.get(key), after.get(key)):
                entries.append({**entry(change, changes), "session": {
                    "id": key, "start": row["start"], "end": row["end"], "assignment_type_id": row.get("assignment_type_id"),
                    "location_id": row.get("location_id"), "service_ids": row.get("service_ids") or []}})
    return {"day": day.isoformat(), "entries": entries, "partial": len(steps) == EDITS}

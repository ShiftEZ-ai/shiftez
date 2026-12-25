"""What changed on a rota's sessions, newest first, read from the rota's own change sets."""
from datetime import date
from functools import cache
import json
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, Text, case, cast, column, func, literal, null, select

from packages.contracts import schemas as s
from packages.domain.time import aware

from .. import models as m
from ..snapshots import workspace_content, workspace_shifts
from .access import department_person, require_role, scoped

EDITS = 60
PERSON_FIELDS = (("start", "Assignment start"), ("end", "Assignment end"), ("participation", "Participation"),
                 ("fixed", "Fixed assignment"), ("overtime", "Overtime"), ("team_lead", "Team lead"),
                 ("supervisor_person_id", "Supervision"), ("segments", "Assignment segments"))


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


def kept_versions(db, workspace_id, shift_id, current, limit):
    """The newest `limit` change sets of a rota, each with this session as the copy before that edit holds it (or None).

    `current` is the session's record now. Most edits leave a given session alone, and then the copy holds the same words
    as the newer one: finding them is far cheaper than reading the copy's JSON, which happens only where they changed.
    A session's record holds its own ID and stands only in the copy's list of sessions, so its words prove it."""
    C = m.ChangeSet
    newest = select(C.id, C.created_at, C.actor_id, C.reason, C.undone).where(
        C.workspace_id == workspace_id).order_by(C.created_at.desc(), C.seq.desc()).limit(limit)
    sets = list(db.execute(newest))
    if not sets:
        return []
    postgres = db.get_bind().dialect.name == 'postgresql'
    order = (C.created_at.desc(), C.seq.desc())
    copies = select(C.id, func.row_number().over(order_by=order).label('n')).where(
        C.id.in_([row.id for row in sets])).cte('kept_copies')
    find = func.strpos if postgres else func.instr
    words = cast(C.before_snapshot, Text)
    entries = (func.json_array_elements(C.before_snapshot['shifts']).table_valued(
        column('value', JSON), with_ordinality='place', name='kept_session').render_derived() if postgres else
        func.json_each(C.before_snapshot, '$.shifts').table_valued(column('value', JSON), column('key'), name='kept_session'))
    held = select(cast(entries.c.value, Text)).select_from(entries).where(
        (entries.c.value['id'].as_string() if postgres else func.json_extract(entries.c.value, '$.id')) == shift_id
        ).order_by(entries.c.place if postgres else entries.c.key).limit(1).correlate(C).scalar_subquery()
    seed = json.dumps(current) if current is not None else None
    walk = select(literal(0).label('n'), (cast(literal(seed), Text) if seed else cast(null(), Text)).label('held')
                  ).cte('kept_versions', recursive=True)
    walk = walk.union_all(select(walk.c.n + 1, case(
        (find(words, walk.c.held) > 0, walk.c.held),
        (find(words, json.dumps(shift_id)) == 0, null()),
        else_=held)).select_from(walk).join(copies, copies.c.n == walk.c.n + 1).join(C, C.id == copies.c.id))
    rows = db.scalars(select(walk.c.held).where(walk.c.n > 0).order_by(walk.c.n))
    return [(row, json.loads(value) if value is not None else None) for row, value in zip(sets, rows, strict=True)]


def opened(db, actor, workspace_id):
    """The rota, names for the words, and how an edit is listed."""
    require_role(actor, *s.PERMISSIONS["planning.read"])
    workspace = scoped(db, m.Workspace, workspace_id, actor)
    people = dict(db.execute(select(m.Person.id, m.Person.display_name).where(
        department_person(actor.organisation_id, actor.department_id))).all())

    @cache
    def who(identity_id):
        row = db.get(m.Identity, identity_id)
        return row.display_name if row else "Unknown"

    def entry(change, changes):
        return {"at": change.created_at.isoformat(), "by": who(change.actor_id), "reason": change.reason,
                "undone": change.undone, "changes": changes}
    return workspace, people, entry


def edits(db, workspace):
    """The rota's last edits as (edit, sessions before, sessions after), newest first."""
    sets = list(db.scalars(select(m.ChangeSet).where(m.ChangeSet.workspace_id == workspace.id)
                           .order_by(m.ChangeSet.created_at.desc(), m.ChangeSet.seq.desc()).limit(EDITS)))
    after, steps = {x["id"]: x for x in workspace_content(db, workspace)["shifts"]}, []
    for change in sets:
        before = {x["id"]: x for x in change.before_snapshot.get("shifts", [])}
        steps.append((change, before, after))
        after = before
    return steps


def of_session(db, actor, workspace_id, shift_id):
    workspace, people, entry = opened(db, actor, workspace_id)
    after = next(iter(workspace_shifts(db, workspace.id, shift_ids=[shift_id])), None)
    steps, entries = kept_versions(db, workspace.id, shift_id, after, EDITS), []
    for change, before in steps:
        if changes := words(before, after, people):
            entries.append(entry(change, changes))
        after = before
    return {"shift_id": shift_id, "entries": entries, "partial": len(steps) == EDITS}


def of_day(db, actor, workspace_id, day: date):
    """Every session that starts on the day, or did before the edit; one that moved is on both its days."""
    workspace, people, entry = opened(db, actor, workspace_id)
    steps = edits(db, workspace)
    zone = ZoneInfo(db.get(m.Organisation, actor.organisation_id).timezone)

    @cache
    def on_day(start):
        return aware(start).astimezone(zone).date() == day

    entries = []
    for change, before, after in steps:
        found = {key: row for rows in (before, after) for key, row in rows.items() if on_day(row["start"])}
        for key, row in sorted(found.items(), key=lambda x: (x[1]["start"], x[0])):
            if changes := words(before.get(key), after.get(key), people):
                entries.append({**entry(change, changes), "session": {
                    "id": key, "start": row["start"], "end": row["end"], "assignment_type_id": row.get("assignment_type_id"),
                    "location_id": row.get("location_id"), "service_ids": row.get("service_ids") or []}})
    return {"day": day.isoformat(), "entries": entries, "partial": len(steps) == EDITS}

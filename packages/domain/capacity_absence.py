"""Canonical per-person and per-capacity-slot absence projection.

This is a pure snapshot helper. Re-check, solver adapters and exports can all use
the same result without mutating the snapshot they were given.
"""
from collections.abc import Iterable, Mapping

from packages.domain.time import aware


CLOSED_SESSION = "closed_session"
UNAVAILABLE_STAFF = "unavailable_staff"
CLOSED_PERSON_CAPACITY = "closed_person_capacity"
UNFILLED_CAPACITY = "unfilled_capacity"


def _slots(shift: Mapping) -> tuple[dict, ...]:
    explicit = shift.get("capacity_slots")
    if explicit:
        result = []
        for raw in explicit:
            if isinstance(raw, str):
                result.append({"capacity_slot_key": raw, "person_id": None})
            elif isinstance(raw, Mapping):
                result.append({"capacity_slot_key": raw.get("capacity_slot_key") or raw.get("slot_key"),
                               "person_id": raw.get("person_id"),
                               "required": raw.get("required", True),
                               "closed": bool(raw.get("closed"))})
        # Durable closure rows are evidence on top of the configured capacity slots.
        return tuple(result)
    people = []
    seen = set()
    definition = (shift.get("series_snapshot") or {}).get("definition") or {}
    participant_ids = sorted({row["person_id"] for row in shift.get("participants", ()) if row.get("person_id")})
    for pid in (*definition.get("default_person_ids", ()), *participant_ids):
        if pid not in seen:
            seen.add(pid)
            people.append({"capacity_slot_key": pid, "person_id": pid, "required": True})
    return tuple(people)


def _covers_duty(shift: Mapping, start, end) -> bool:
    """Whether this interval takes in the whole duty. Without all four times nothing proves it, so it does not."""
    if not (start and end and shift.get("start") and shift.get("end")):
        return False
    return aware(start) <= aware(shift["start"]) and aware(shift["end"]) <= aware(end)


def closures_in_force(shift: Mapping) -> tuple[Mapping, ...]:
    """The active closures of the whole duty. A closure of part of it closes nothing: the person still works the rest, so
    every rest, consecutive-duty and cover rule keeps applying. One can remain after a session is made longer."""
    return tuple(row for row in shift.get("capacity_slot_closures") or ()
                 if isinstance(row, Mapping) and row.get("status", "active") == "active"
                 and _covers_duty(shift, row.get("effective_start"), row.get("effective_end")))


def _closed_places(shift: Mapping, slots: tuple[dict, ...]) -> tuple[dict, ...]:
    """The places only a closure names, because its person is no longer on the session. They stay closed."""
    people = {str(slot["person_id"]) for slot in slots if slot.get("person_id")}
    unnamed = {str(slot["capacity_slot_key"]) for slot in slots if slot.get("capacity_slot_key") and not slot.get("person_id")}
    keys, result = set(), []
    for row in closures_in_force(shift):
        person, key = row.get("person_id"), row.get("capacity_slot_key") or row.get("slot_key") or row.get("person_id")
        # A person is one place, whatever key each closure gives it; a closure without a person names its place by key.
        if str(key) in unnamed or (str(person) in people if person else str(key) in people | keys):
            continue
        (people if person else keys).add(str(person or key))
        result.append({"capacity_slot_key": key, "person_id": person, "required": True, "closed": True})
    return tuple(result)


def project_capacity_slot_absence(shift: Mapping, *, absent_person_ids: Iterable[str] = (),
                                  closed_capacity_slots: Iterable[str] = (),
                                  valid_cover_person_ids: Iterable[str] = (),
                                  required_capacity: int | None = None) -> dict:
    """Return one immutable, explicit projection for a session and its slots.

    A closed person slot is removed from effective capacity. A session closes only
    when every slot and valid cover is unavailable. Unknown or malformed slot rows
    fail closed by leaving the session closed when no usable capacity remains.
    """
    slots = _slots(shift)
    closed_places = _closed_places(shift, slots)
    # Closures alone say nothing about how many places the session has: with nobody on it, it stays open.
    known_places = len(slots) + len(closed_places) if slots else 0
    slots += closed_places
    absent = frozenset(str(pid) for pid in absent_person_ids)
    closed_keys = frozenset(str(key) for key in closed_capacity_slots)
    covers = frozenset(str(pid) for pid in valid_cover_person_ids)
    projected = []
    open_slots = 0
    closed_slots = 0
    for index, slot in enumerate(slots):
        person = slot.get("person_id")
        key = str(slot.get("capacity_slot_key") or person or f"slot-{index}")
        closed = bool(slot.get("closed")) or key in closed_keys or (person is not None and str(person) in absent)
        if closed:
            closed_slots += 1
            state = CLOSED_PERSON_CAPACITY if person is not None else UNAVAILABLE_STAFF
        else:
            open_slots += 1
            state = "available_capacity"
        projected.append({"capacity_slot_key": key, "person_id": person, "state": state,
                          "closed": closed, "required": bool(slot.get("required", True))})
    configured_required = max(0, int(required_capacity if required_capacity is not None else
                                     shift.get("required_capacity", known_places)))
    slot_people = {str(row.get("person_id")) for row in projected if row.get("person_id")}
    # A valid cover already occupying an open slot is that slot's capacity, not
    # an additional place.
    usable = open_slots + len(covers - slot_people)
    required = max(0, configured_required - closed_slots)
    session_closed = bool(shift.get("cancelled") or shift.get("closed")) or (configured_required > 0 and usable == 0)
    if session_closed:
        state = CLOSED_SESSION
    elif any(row["state"] in {CLOSED_PERSON_CAPACITY, UNAVAILABLE_STAFF} for row in projected):
        state = UNAVAILABLE_STAFF
    elif usable < required:
        state = UNFILLED_CAPACITY
    else:
        state = "available_capacity"
    if not session_closed and usable < required:
        for row in projected:
            if row["state"] == "available_capacity":
                row["state"] = UNFILLED_CAPACITY
    return {"state": state, "session_state": CLOSED_SESSION if session_closed else "open",
            "closed_session": session_closed, "required_capacity": required,
            "available_capacity": usable, "closed_capacity": closed_slots,
            "unfilled_capacity": max(0, required - usable), "slots": projected}


def has_capacity_evidence(shift: Mapping) -> bool:
    """Whether this session uses capacity slots at all; every other session keeps its existing states."""
    definition = (shift.get("series_snapshot") or {}).get("definition") or {}
    return bool(shift.get("capacity_slots") or shift.get("capacity_slot_closures") and closures_in_force(shift)
                or definition.get("capacity_slot_absence_closure"))


def project_recorded_closures(shift: Mapping, absent_person_ids: Iterable[str]) -> dict:
    """Project a session's closures in force together with the people known to be away for all of it."""
    absent = frozenset(absent_person_ids)
    covers = {row.get("person_id") for row in shift.get("participants") or ()
              if row.get("person_id") and row.get("person_id") not in absent}
    active = closures_in_force(shift)
    # A durable person-capacity row may identify the person without repeating the configured slot key. Match both
    # forms so the same evidence closes the slot in snapshots that use either representation.
    closed = {value for row in active
              for value in (row.get("capacity_slot_key"), row.get("slot_key"), row.get("person_id")) if value}
    if any(row.get("closure_scope") == "whole_session" for row in active):
        shift = {**shift, "closed": True}
    return project_capacity_slot_absence(shift, absent_person_ids=absent, closed_capacity_slots=closed,
                                         valid_cover_person_ids=covers)


def projection_for_shift(shift: Mapping) -> dict | None:
    """Project an opted-in shift using its recorded absence/closure evidence.

    Legacy shifts have no capacity-slot evidence and continue through their
    existing absence projection. The opt-in guard prevents a generic absence
    report from changing the historical session state by itself.
    """
    if isinstance(shift.get("capacity_absence"), Mapping):
        projection = shift["capacity_absence"]
        if isinstance(projection.get("slots"), (list, tuple)) and isinstance(projection.get("state"), str):
            return projection
    if not has_capacity_evidence(shift):
        return None
    absent = {row.get("person_id") for row in shift.get("absence_reports") or () if row.get("person_id")}
    absent.update(row.get("person_id") for row in shift.get("double_booking_conflicts") or ()
                  if row.get("person_id") and row.get("code") in {"UNAVAILABLE", "EXTERNAL_ROTATION"}
                  and _covers_duty(shift, row.get("start"), row.get("end")))
    return project_recorded_closures(shift, absent)


# Short aliases keep integrations readable while retaining one implementation.
capacity_slot_absence_projection = project_capacity_slot_absence
evaluate_capacity_slot_absence = project_capacity_slot_absence

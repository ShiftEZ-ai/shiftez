"""Canonical per-person and per-capacity-slot absence projection.

This is a pure snapshot helper. Re-check, solver adapters and exports can all use
the same result without mutating the snapshot they were given.
"""
from collections.abc import Iterable, Mapping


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
    definition = (shift.get("series_snapshot") or {}).get("definition") or {}
    for pid in (*definition.get("default_person_ids", ()),
                *(row.get("person_id") for row in shift.get("participants", ()) if row.get("person_id"))):
        if pid not in {row.get("person_id") for row in people}:
            people.append({"capacity_slot_key": pid, "person_id": pid, "required": True})
    return tuple(people)


def _closure_slots(shift: Mapping) -> tuple[dict, ...]:
    """The places only a closure names, once nobody is on the session. They stay closed, but say nothing about how many
    places the session has."""
    return tuple({"capacity_slot_key": row.get("capacity_slot_key") or row.get("slot_key"),
                  "person_id": row.get("person_id"), "required": True,
                  "closed": bool(row.get("closed"))}
                 for row in shift.get("capacity_slot_closures") or () if isinstance(row, Mapping))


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
    known_places = len(slots)
    slots = slots or _closure_slots(shift)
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
    return bool(shift.get("capacity_slots") or shift.get("capacity_slot_closures")
                or definition.get("capacity_slot_absence_closure"))


def project_recorded_closures(shift: Mapping, absent_person_ids: Iterable[str]) -> dict:
    """Project a session's active closure records together with the people known to be away."""
    absent = frozenset(absent_person_ids)
    covers = {row.get("person_id") for row in shift.get("participants") or ()
              if row.get("person_id") and row.get("person_id") not in absent}
    active = tuple(row for row in shift.get("capacity_slot_closures") or () if row.get("status", "active") == "active")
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
                  if row.get("person_id") and row.get("code") in {"UNAVAILABLE", "EXTERNAL_ROTATION"})
    return project_recorded_closures(shift, absent)


# Short aliases keep integrations readable while retaining one implementation.
capacity_slot_absence_projection = project_capacity_slot_absence
evaluate_capacity_slot_absence = project_capacity_slot_absence

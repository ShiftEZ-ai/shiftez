"""Canonical per-participant session-unit accounting."""

from .participation import presence_intervals
from .time import aware, duration_hours, union_hours


def shift_session_units(shift) -> int | float:
    """The configured units for a complete duty, used when no participant is present."""
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    raw = definition.get("session_units")
    if raw is None:
        raw = shift.get("session_units", 1)
    value = float(1 if raw is None else raw)
    rounded = round(value, 4)
    return int(rounded) if rounded == int(rounded) else rounded


def participant_session_units(shift, participant, *, segmented=True, start=None, end=None) -> float:
    """Return one participant's configured session-unit contribution."""
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    raw = definition.get("session_units")
    if raw is None:
        raw = shift.get("session_units", 1)
    base = float(1 if raw is None else raw)
    reserved = (aware(participant["start"]), aware(participant["end"]))
    if start is not None:
        start, end = aware(start), aware(end)
        if reserved[1] <= start or reserved[0] >= end:
            return 0.0
    counted = start is None or start <= reserved[0] < end
    if definition.get("session_unit_basis", "fixed") != "proportional":
        return base if counted else 0.0
    intervals = presence_intervals(participant) if segmented else [reserved]
    if start is not None:
        intervals = [(max(a, start), min(b, end)) for a, b in intervals if a < end and b > start]
    hours = union_hours(intervals)
    shift_hours = duration_hours(aware(shift.get("start", participant["start"])),
                                 aware(shift.get("end", participant["end"])))
    return base * hours / shift_hours if shift_hours > 0 else 0.0

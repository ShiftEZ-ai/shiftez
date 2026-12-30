"""Canonical per-participant session-unit accounting."""

from fractions import Fraction

from .participation import presence_intervals
from .time import aware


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
    return float(participant_session_units_exact(
        shift, participant, segmented=segmented, start=start, end=end))


def participant_session_units_exact(
        shift, participant, *, segmented=True, start=None, end=None) -> Fraction:
    """Return one participant's session-unit contribution without losing precision."""
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    raw = definition.get("session_units")
    if raw is None:
        raw = shift.get("session_units", 1)
    base = Fraction(str(1 if raw is None else raw))
    reserved = (aware(participant["start"]), aware(participant["end"]))
    if start is not None:
        start, end = aware(start), aware(end)
        if reserved[1] <= start or reserved[0] >= end:
            return Fraction(0)
    counted = start is None or start <= reserved[0] < end
    if definition.get("session_unit_basis", "fixed") != "proportional":
        return base if counted else Fraction(0)
    intervals = presence_intervals(participant) if segmented else [reserved]
    if start is not None:
        intervals = [(max(a, start), min(b, end)) for a, b in intervals
                     if a < end and b > start]
    hours = sum(_microseconds(b - a) for a, b in _merged_intervals(intervals))
    shift_start = aware(shift.get("start", participant["start"]))
    shift_end = aware(shift.get("end", participant["end"]))
    shift_microseconds = _microseconds(shift_end - shift_start)
    return (base * Fraction(hours, shift_microseconds)
            if shift_microseconds > 0 else Fraction(0))


def _microseconds(duration):
    return ((duration.days * 24 * 60 * 60 + duration.seconds) * 1_000_000
            + duration.microseconds)


def _merged_intervals(intervals):
    merged = []
    parsed = [(aware(a), aware(b)) for a, b in intervals]
    for start, end in sorted((a, b) for a, b in parsed if a < b):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged

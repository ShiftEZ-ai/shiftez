"""Canonical facts for every schedule projection.

The viewer, reports and file exports must agree on what one session means.  This
module deliberately contains only deterministic snapshot calculations so API
and worker callers can reuse it without a database or a browser.
"""
from dataclasses import dataclass

from .participation import presence_intervals
from .recurrence import active_absence_closure_policies, counts_in_workload_targets, inactive
from .supervision_teams import session_supervision_summary
from .time import aware


def session_units(shift) -> int | float:
    """The configured full-shift units, including shifts with no participants."""
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    value = definition.get("session_units", shift.get("session_units", 1))
    try:
        value = float(1 if value is None else value)
    except (TypeError, ValueError):
        value = 1.0
    return int(value) if value.is_integer() else round(value, 4)


def participant_intervals(participant):
    """Explicit planned presence intervals, preserving segmented attendance."""
    return tuple((start, end) for start, end in presence_intervals(participant, cache_result=False))


def _capacity(shift, validation=None):
    required = shift.get("required")
    available = shift.get("available")
    if isinstance(validation, dict):
        for row in validation.get("coverage", ()):
            if row.get("shift_id") == shift.get("id"):
                required = row.get("required", required)
                available = row.get("available_eligible", row.get("available", available))
                break
    if required is None:
        required = shift.get("cover", {}).get("required") if isinstance(shift.get("cover"), dict) else None
    if available is None:
        available = shift.get("cover", {}).get("available") if isinstance(shift.get("cover"), dict) else None
    required = int(required or 0)
    available = int(available or 0)
    return required, available, max(0, required - available), max(0, available - required)


def session_facts(shift, *, snapshot=None, validation=None, closure_policies=None):
    """Return the immutable facts shared by viewer, print and tabular exports."""
    if closure_policies is None and snapshot is not None:
        closure_policies = active_absence_closure_policies(snapshot)
    counted = True if snapshot is None else counts_in_workload_targets(
        snapshot, shift, policies=closure_policies)
    participants = tuple(shift.get("participants") or ())
    required, available, open_places, over = _capacity(shift, validation)
    closed = bool(shift.get("closed"))
    cancelled = bool(shift.get("cancelled"))
    if cancelled:
        state = "cancelled"
    elif closed:
        state = "closed"
    elif participants:
        state = "scheduled"
    else:
        state = "unassigned"
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    mode = shift.get("consultation_mode") or shift.get("mode") or definition.get("consultation_mode")
    if mode is None and snapshot is not None:
        modes = {(snapshot.get("services") or {}).get(sid, {}).get("mode") for sid in shift.get("service_ids", ())}
        modes.discard(None)
        mode = "virtual" if modes == {"virtual"} else "physical" if modes == {"physical"} else None
    return {
        "id": shift.get("id"),
        "state": state,
        "closed": closed,
        "cancelled": cancelled,
        "counts_in_workload": counted,
        "units": session_units(shift),
        "virtual": mode == "virtual",
        "required": required,
        "available": available,
        "open": open_places,
        "over": over,
        "supervision": session_supervision_summary(participants),
        "participants": tuple({**p, "presence_intervals": participant_intervals(p)} for p in participants),
        "draft": bool(snapshot and (snapshot.get("workspace") or {}).get("status") == "draft"),
    }


def canonical_schedule_facts(snapshot, *, validation=None, person_id=None):
    """Facts for all snapshot sessions in stable source order.

    Filtering a person changes only the participant projection.  It never
    changes session capacity or unit totals, which prevents cell expansion from
    changing the numbers shown by a schedule surface.
    """
    facts = []
    policies = active_absence_closure_policies(snapshot)
    for shift in snapshot.get("shifts", ()):
        fact = session_facts(shift, snapshot=snapshot, validation=validation, closure_policies=policies)
        if person_id is not None:
            fact = {**fact, "participants": tuple(p for p in fact["participants"] if p.get("person_id") == person_id)}
        facts.append(fact)
    return tuple(facts)


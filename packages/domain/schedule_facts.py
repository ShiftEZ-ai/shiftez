"""Canonical facts for every schedule projection.

The viewer, reports and file exports must agree on what one session means.  This
module deliberately contains only deterministic snapshot calculations so API
and worker callers can reuse it without a database or a browser.
"""
import math

from .participation import presence_intervals
from .recurrence import active_absence_closure_policies, counts_in_workload_targets
from .supervision_teams import session_supervision_summary


def session_units(shift) -> int | float:
    """The configured full-shift units, including shifts with no participants."""
    definition = (shift.get("type_snapshot") or {}).get("definition") or {}
    raw = definition.get("session_units")
    if raw is None:
        raw = shift.get("session_units")
    if raw is None:
        return 1
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return 1
    if not math.isfinite(value):
        return 1
    rounded = round(value, 4)
    whole = int(rounded)
    return whole if rounded == whole else rounded


def shift_session_units(shift) -> int | float:
    """Lightweight helper returning the cleaned full-shift session units."""
    return session_units(shift)


def shift_state(shift, *, participants=None) -> str:
    """Canonical session state shared by viewer, print and tabular exports."""
    if shift.get("cancelled"):
        return "cancelled"
    if shift.get("closed"):
        return "closed"
    people = shift.get("participants") if participants is None else participants
    return "scheduled" if people else "unassigned"


def participant_intervals(participant):
    """Explicit planned presence intervals, preserving segmented attendance."""
    return tuple((start, end) for start, end in presence_intervals(participant, cache_result=False))


def _index_validation(validation):
    if not isinstance(validation, dict):
        return None
    coverage = {}
    cancelled_ids = set()
    for row in validation.get("coverage") or ():
        if not isinstance(row, dict):
            continue
        sid = row.get("shift_id")
        if sid is None:
            continue
        if row.get("status") == "cancelled":
            cancelled_ids.add(sid)
            continue
        coverage.setdefault(sid, []).append(row)
    shared_gaps = {}
    for finding in validation.get("findings") or ():
        if (not isinstance(finding, dict) or finding.get("severity") != "error"
                or finding.get("code") != "SCOPED_COVERAGE_GAP"):
            continue
        detail = finding.get("detail") or {}
        affected = detail.get("affected_shift_ids")
        if not isinstance(affected, list):
            continue
        for sid in set(affected):
            shared_gaps.setdefault(sid, []).append(detail)
    return coverage, shared_gaps, cancelled_ids


def _capacity(shift, validation=None, *, _indexed=None):
    shift_id = shift.get("id")
    if shift_id is not None and (_indexed is not None or isinstance(validation, dict)):
        if _indexed is not None:
            cov_rows = _indexed[0].get(shift_id, ())
            gap_details = _indexed[1].get(shift_id, ())
            saw_cancelled = shift_id in _indexed[2]
        else:
            cov_rows = []
            saw_cancelled = False
            for row in validation.get("coverage") or ():
                if not isinstance(row, dict) or row.get("shift_id") != shift_id:
                    continue
                if row.get("status") == "cancelled":
                    saw_cancelled = True
                    continue
                cov_rows.append(row)
            gap_details = [
                finding.get("detail") or {}
                for finding in (validation.get("findings") or ())
                if isinstance(finding, dict) and finding.get("severity") == "error"
                and finding.get("code") == "SCOPED_COVERAGE_GAP"
                and isinstance((finding.get("detail") or {}).get("affected_shift_ids"), list)
                and shift_id in finding["detail"]["affected_shift_ids"]
            ]
        if cov_rows or gap_details:
            required = 0
            available = math.inf
            open_places = 0
            for row in cov_rows:
                row_required = row.get("required")
                if row_required is None:
                    row_required = int(row.get("status") == "gap")
                row_avail = row.get("available_eligible")
                if row_avail is None:
                    row_avail = row.get("available")
                avail_val = 0 if row_avail is None else int(row_avail)
                needed = int(row_required if row.get("places_needed") is None else row["places_needed"])
                row_open = int(
                    max(0, int(row_required) - avail_val)
                    if row.get("places_open") is None
                    else row["places_open"]
                )
                raw_filled = avail_val if row.get("places_filled") is None else int(row["places_filled"])
                filled = raw_filled if row_open > 0 else max(raw_filled, avail_val)
                required = max(required, needed)
                if needed > 0:
                    available = min(available, filled)
                open_places = max(open_places, row_open)
            for detail in gap_details:
                f_req = max(0, int(detail.get("required") or 0))
                f_avail = max(0, int(detail.get("available") or 0))
                f_open = max(0, f_req - f_avail)
                required = max(required, f_req)
                available = f_avail if available is math.inf else min(available, f_avail)
                open_places = max(open_places, f_open)
            avail_int = 0 if available is math.inf else int(available)
            return required, avail_int, open_places, max(0, avail_int - required)
        if saw_cancelled:
            return 0, 0, 0, 0
    required = shift.get("required")
    available = shift.get("available")
    if required is None:
        required = shift.get("cover", {}).get("required") if isinstance(shift.get("cover"), dict) else None
    if available is None:
        available = shift.get("cover", {}).get("available") if isinstance(shift.get("cover"), dict) else None
    required = int(required or 0)
    available = int(available or 0)
    return required, available, max(0, required - available), max(0, available - required)


def session_facts(shift, *, snapshot=None, validation=None, closure_policies=None, _validation_index=None):
    """Return the immutable facts shared by viewer, print and tabular exports."""
    if closure_policies is None and snapshot is not None:
        closure_policies = active_absence_closure_policies(snapshot)
    counted = counts_in_workload_targets(snapshot, shift, policies=closure_policies)
    participants = tuple(shift.get("participants") or ())
    required, available, open_places, over = _capacity(shift, validation, _indexed=_validation_index)
    closed = bool(shift.get("closed"))
    cancelled = bool(shift.get("cancelled"))
    state = shift_state(shift, participants=participants)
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
    indexed = _index_validation(validation)
    for shift in snapshot.get("shifts", ()):
        fact = session_facts(
            shift, snapshot=snapshot, validation=validation,
            closure_policies=policies, _validation_index=indexed,
        )
        if person_id is not None:
            fact = {**fact, "participants": tuple(p for p in fact["participants"] if p.get("person_id") == person_id)}
        facts.append(fact)
    return tuple(facts)

"""Shared lifecycle rules for dated request and leave provenance records."""
from datetime import date, datetime, UTC
from collections.abc import Mapping

from .time import aware, now

SOURCE_KINDS = frozenset({"manual", "import", "roster_feed", "api", "unresolved_source"})
PERIOD_CATEGORIES = frozenset({"request", "leave", "break", "absence", "availability"})
UNAVAILABLE_SAFE_MESSAGE = "Known unavailability overlaps the scheduled participation; no private reason is disclosed"
UNRESOLVED_SAFE_MESSAGE = "Unresolved unavailability overlaps the scheduled participation; resolve its source before assigning"


def effective_status(row, at=None):
    at = at or now()
    # ``end`` bounds interval overlap. Retirement is explicit when a row carries
    # an effective-until date, preserving legacy list stages for older rows.
    read = row.get if isinstance(row, Mapping) else lambda key, default=None: getattr(row, key, default)
    until = read("effective_until")
    if until is not None:
        if isinstance(until, date) and not isinstance(until, datetime):
            until = datetime.combine(until, datetime.min.time(), UTC)
        # A stored row carries an instant, a snapshot its ISO text.
        if aware(until) <= at:
            return "retired"
    if bool(read("unresolved", False)) or read("status") == "unresolved":
        return "unresolved"
    return read("status") or "approved"


def row_is_operational(row, at=None):
    retracted = row.get("retracted", False) if isinstance(row, Mapping) else getattr(row, "retracted", False)
    return effective_status(row, at) != "retired" and not bool(retracted)


def row_is_unresolved(row, at=None):
    return row_is_operational(row, at) and effective_status(row, at) == "unresolved"


def provenance_values(*, source_kind="manual", source_ref=None, import_batch_id=None,
                      import_row_no=None, category="leave", unresolved=False,
                      effective_from=None, effective_until=None):
    if source_kind not in SOURCE_KINDS:
        raise ValueError(f"Unknown provenance source kind: {source_kind}")
    if category not in PERIOD_CATEGORIES:
        raise ValueError(f"Unknown provenance category: {category}")
    if import_row_no is not None and (type(import_row_no) is not int or import_row_no < 0):
        raise ValueError("import_row_no must be a non-negative integer")
    if unresolved and source_kind == "manual":
        source_kind = "unresolved_source"
    return {"source_kind": source_kind, "source_ref": source_ref,
            "import_batch_id": import_batch_id, "import_row_no": import_row_no,
            "category": category, "unresolved": unresolved,
            "effective_from": effective_from, "effective_until": effective_until}

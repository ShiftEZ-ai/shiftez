"""Compact, lossless, fail-closed encoding and materialization for ChangeSet.before_snapshot.

Backward compatibility (expand/contract with zero DB migrations):
- Legacy rows (no ``_snapshot_format`` key): full ``{"workspace": ..., "shifts": [...]}`` snapshots.
- ``full_v1``: full pre-edit shift list with repeated ``type_snapshot`` and ``series_snapshot`` payloads
  stored once in top-level lookup tables (``_type_snapshots``, ``_series_snapshots``).
- ``delta_v1``: stores ``workspace``, only the shifts modified or removed by the edit in ``shifts``
  (with repeated type/series snapshots deduplicated), ``_added_shift_ids`` for shifts created by the edit,
  and exact pre/post shift counts (``_before_shift_count``, ``_after_shift_count``) for fail-closed checks.

All existing top-level SQL JSON paths remain unchanged:
``workspace.revision``, ``workspace.content_revision``, ``workspace.status``, ``shifts``,
``_edit_action``, ``_undo_of``, ``_review_action``, ``_planning_group_ids``,
``_baseline_id``, ``_unapplied_job_ids``.
"""
from __future__ import annotations

import json
from typing import Any

from packages.domain.recurrence import CAPACITY_STATE_FIELD, SERIES_STATE_FIELDS
from packages.domain.time import aware

from .errors import Problem, require

SNAPSHOT_FORMAT_KEY = "_snapshot_format"
DELTA_FORMAT = "delta_v1"
FULL_FORMAT = "full_v1"
SUPPORTED_FORMATS = frozenset({None, DELTA_FORMAT, FULL_FORMAT})

ADDED_SHIFT_IDS_KEY = "_added_shift_ids"
BEFORE_SHIFT_COUNT_KEY = "_before_shift_count"
AFTER_SHIFT_COUNT_KEY = "_after_shift_count"
TYPE_SNAPSHOTS_KEY = "_type_snapshots"
SERIES_SNAPSHOTS_KEY = "_series_snapshots"
TYPE_SNAPSHOT_REF_KEY = "_type_snapshot_key"
SERIES_SNAPSHOT_REF_KEY = "_series_snapshot_key"

DERIVED_SHIFT_FIELDS = frozenset((*SERIES_STATE_FIELDS, CAPACITY_STATE_FIELD, "capacity_slot_closures",
                                  "series_state_frozen", "double_booking_conflicts"))
INTERNAL_SNAPSHOT_KEYS = frozenset({
    SNAPSHOT_FORMAT_KEY,
    ADDED_SHIFT_IDS_KEY,
    BEFORE_SHIFT_COUNT_KEY,
    AFTER_SHIFT_COUNT_KEY,
    TYPE_SNAPSHOTS_KEY,
    SERIES_SNAPSHOTS_KEY,
})

_INVALID_CODE = "UNDO_SNAPSHOT_INVALID"
_INVALID_MESSAGE = "This undo snapshot cannot be applied safely to the current rota"


def _is_non_negative_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _parse_shift_start(value: Any):
    """Parse a shift ``start`` timestamp, failing closed with 409 on malformed values."""
    require(isinstance(value, str) and value != "", _INVALID_CODE, _INVALID_MESSAGE, 409)
    try:
        return aware(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise Problem(409, _INVALID_CODE, _INVALID_MESSAGE) from exc


def validate_snapshot_format(fmt: Any) -> None:
    """Fail closed when a stored ChangeSet carries an unknown snapshot format."""
    require(fmt is None or (isinstance(fmt, str) and fmt in SUPPORTED_FORMATS), _INVALID_CODE,
            "This edit history uses a newer snapshot format that this version cannot read", 409)


def _shift_equal_ignoring_derived(before_row: dict, after_row: dict) -> bool:
    """Exact comparison of persisted shift fields, ignoring derived validation/recurrence overlays."""
    if before_row is after_row:
        return True
    before_keys = before_row.keys()
    after_keys = after_row.keys()
    if before_keys == after_keys:
        if DERIVED_SHIFT_FIELDS.isdisjoint(before_keys):
            return before_row == after_row
    for key in before_keys:
        if key in DERIVED_SHIFT_FIELDS:
            continue
        if key not in after_row or before_row[key] != after_row[key]:
            return False
    for key in after_keys:
        if key not in before_row and key not in DERIVED_SHIFT_FIELDS:
            return False
    return True


def _dedupe_field(shifts: list[dict], field: str, ref_key: str, prefix: str) -> tuple[list[dict], dict[str, dict]]:
    """Factor out repeated dict values of ``field`` into a lookup table without mutating inputs."""
    if len(shifts) < 2:
        return shifts, {}
    id_to_canonical: dict[int, str] = {}
    counts: dict[str, int] = {}
    first_value: dict[str, dict] = {}
    row_canonicals: list[str | None] = []
    for row in shifts:
        value = row.get(field)
        if not isinstance(value, dict):
            row_canonicals.append(None)
            continue
        obj_id = id(value)
        canonical = id_to_canonical.get(obj_id)
        if canonical is None:
            canonical = json.dumps(value, sort_keys=True, separators=(",", ":"))
            id_to_canonical[obj_id] = canonical
        row_canonicals.append(canonical)
        counts[canonical] = counts.get(canonical, 0) + 1
        if canonical not in first_value:
            first_value[canonical] = value

    repeated = [canonical for canonical, count in counts.items() if count >= 2]
    if not repeated:
        return shifts, {}

    key_by_canonical = {canonical: f"{prefix}{index}" for index, canonical in enumerate(repeated)}
    table = {key_by_canonical[canonical]: first_value[canonical] for canonical in repeated}
    compacted: list[dict] = []
    for row, canonical in zip(shifts, row_canonicals):
        if canonical is not None and canonical in key_by_canonical:
            copy_row = {k: v for k, v in row.items() if k != field}
            copy_row[ref_key] = key_by_canonical[canonical]
            compacted.append(copy_row)
        else:
            compacted.append(row)
    return compacted, table


def _dedupe_shift_snapshots(shifts: list[dict]) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    """Deduplicate repeated ``type_snapshot`` and ``series_snapshot`` objects across ``shifts``."""
    compacted, type_table = _dedupe_field(shifts, "type_snapshot", TYPE_SNAPSHOT_REF_KEY, "t")
    compacted, series_table = _dedupe_field(compacted, "series_snapshot", SERIES_SNAPSHOT_REF_KEY, "s")
    return compacted, type_table, series_table


def _expand_shift_snapshots(
    shifts: Any,
    type_table: Any,
    series_table: Any,
) -> list[dict]:
    """Expand deduplicated type/series snapshot references without mutating inputs."""
    require(isinstance(shifts, list), _INVALID_CODE, _INVALID_MESSAGE, 409)
    require(type_table is None or isinstance(type_table, dict), _INVALID_CODE, _INVALID_MESSAGE, 409)
    require(series_table is None or isinstance(series_table, dict), _INVALID_CODE, _INVALID_MESSAGE, 409)

    expanded: list[dict] = []
    seen_ids: set[str] = set()
    for row in shifts:
        require(isinstance(row, dict), _INVALID_CODE, _INVALID_MESSAGE, 409)
        shift_id = row.get("id")
        require(isinstance(shift_id, str) and shift_id != "" and shift_id not in seen_ids,
                _INVALID_CODE, _INVALID_MESSAGE, 409)
        _parse_shift_start(row.get("start"))
        seen_ids.add(shift_id)

        has_type_ref = TYPE_SNAPSHOT_REF_KEY in row
        has_series_ref = SERIES_SNAPSHOT_REF_KEY in row
        if not has_type_ref and not has_series_ref:
            expanded.append(row)
            continue

        restored = {
            k: v for k, v in row.items()
            if k not in (TYPE_SNAPSHOT_REF_KEY, SERIES_SNAPSHOT_REF_KEY)
        }
        if has_type_ref:
            ref = row[TYPE_SNAPSHOT_REF_KEY]
            require(isinstance(ref, str) and type_table is not None and ref in type_table
                    and isinstance(type_table[ref], dict),
                    _INVALID_CODE, _INVALID_MESSAGE, 409)
            restored["type_snapshot"] = type_table[ref]
        if has_series_ref:
            ref = row[SERIES_SNAPSHOT_REF_KEY]
            require(isinstance(ref, str) and series_table is not None and ref in series_table
                    and isinstance(series_table[ref], dict),
                    _INVALID_CODE, _INVALID_MESSAGE, 409)
            restored["series_snapshot"] = series_table[ref]
        expanded.append(restored)
    return expanded


def compact_before_snapshot(
    before: dict,
    after_shifts: list[dict],
    *,
    edit_action: str | None = None,
    extra_meta: dict[str, Any] | None = None,
) -> dict:
    """Encode ``before`` relative to ``after_shifts`` as ``delta_v1`` or ``full_v1``.

    Never mutates ``before`` or ``after_shifts``.
    """
    before_shifts = before.get("shifts") or []
    before_by_id = {row["id"]: row for row in before_shifts}
    after_by_id = {row["id"]: row for row in after_shifts}

    changed_or_removed = [
        row for row in before_shifts
        if row["id"] not in after_by_id or not _shift_equal_ignoring_derived(row, after_by_id[row["id"]])
    ]
    added_ids = sorted(sid for sid in after_by_id if sid not in before_by_id)

    before_count = len(before_shifts)
    after_count = len(after_shifts)

    meta = {
        key: value for key, value in before.items()
        if key not in ("workspace", "shifts") and key not in INTERNAL_SNAPSHOT_KEYS
    }
    if extra_meta:
        meta.update(extra_meta)
    if edit_action:
        meta["_edit_action"] = edit_action

    # Use delta_v1 when it avoids storing unchanged sessions; fall back to full_v1 when before is empty
    # or when most/all sessions changed (e.g., whole-rota generation, clear, or mass import).
    use_delta = before_count > 0 and (
        (not changed_or_removed and not added_ids)
        or (len(changed_or_removed) < before_count
            and (len(changed_or_removed) + len(added_ids) / 15.0) < before_count * 0.85)
    )

    if use_delta:
        compact_shifts, type_table, series_table = _dedupe_shift_snapshots(changed_or_removed)
        payload: dict[str, Any] = {
            **meta,
            SNAPSHOT_FORMAT_KEY: DELTA_FORMAT,
            "workspace": before["workspace"],
            "shifts": compact_shifts,
            BEFORE_SHIFT_COUNT_KEY: before_count,
            AFTER_SHIFT_COUNT_KEY: after_count,
        }
        if added_ids:
            payload[ADDED_SHIFT_IDS_KEY] = added_ids
    else:
        compact_shifts, type_table, series_table = _dedupe_shift_snapshots(list(before_shifts))
        payload = {
            **meta,
            SNAPSHOT_FORMAT_KEY: FULL_FORMAT,
            "workspace": before["workspace"],
            "shifts": compact_shifts,
        }

    if type_table:
        payload[TYPE_SNAPSHOTS_KEY] = type_table
    if series_table:
        payload[SERIES_SNAPSHOTS_KEY] = series_table
    return payload


def metadata_only_before_snapshot(
    workspace_record: dict,
    *,
    shift_count: int,
    extra_meta: dict[str, Any] | None = None,
) -> dict:
    """Compact ``before_snapshot`` for metadata-only edits where zero shifts changed."""
    meta = dict(extra_meta or {})
    if shift_count == 0:
        return {
            **meta,
            SNAPSHOT_FORMAT_KEY: FULL_FORMAT,
            "workspace": workspace_record,
            "shifts": [],
        }
    return {
        **meta,
        SNAPSHOT_FORMAT_KEY: DELTA_FORMAT,
        "workspace": workspace_record,
        "shifts": [],
        BEFORE_SHIFT_COUNT_KEY: shift_count,
        AFTER_SHIFT_COUNT_KEY: shift_count,
    }


def materialize_before_snapshot(stored: dict, current: dict) -> dict:
    """Reconstruct the full ``before_snapshot`` from legacy, ``full_v1``, or ``delta_v1`` storage.

    Never mutates ``stored`` or ``current``. Fails closed on malformed or incompatible snapshots.
    """
    require(isinstance(stored, dict), _INVALID_CODE, _INVALID_MESSAGE, 409)
    fmt = stored.get(SNAPSHOT_FORMAT_KEY)
    validate_snapshot_format(fmt)
    if fmt is None:
        return stored

    require(isinstance(stored.get("workspace"), dict), _INVALID_CODE, _INVALID_MESSAGE, 409)
    expanded = _expand_shift_snapshots(
        stored.get("shifts"),
        stored.get(TYPE_SNAPSHOTS_KEY),
        stored.get(SERIES_SNAPSHOTS_KEY),
    )
    meta = {
        key: value for key, value in stored.items()
        if key not in ("workspace", "shifts") and key not in INTERNAL_SNAPSHOT_KEYS
    }

    if fmt == FULL_FORMAT:
        return {**meta, "workspace": stored["workspace"], "shifts": expanded}

    # DELTA_FORMAT
    require(isinstance(current, dict) and isinstance(current.get("shifts"), list),
            _INVALID_CODE, _INVALID_MESSAGE, 409)
    before_count = stored.get(BEFORE_SHIFT_COUNT_KEY)
    after_count = stored.get(AFTER_SHIFT_COUNT_KEY)
    require(_is_non_negative_int(before_count) and _is_non_negative_int(after_count),
            _INVALID_CODE, _INVALID_MESSAGE, 409)
    require(len(current["shifts"]) == after_count, _INVALID_CODE, _INVALID_MESSAGE, 409)

    raw_added = stored.get(ADDED_SHIFT_IDS_KEY)
    if raw_added is None:
        added_ids: list[str] = []
    else:
        require(isinstance(raw_added, list) and all(isinstance(sid, str) and sid != "" for sid in raw_added),
                _INVALID_CODE, _INVALID_MESSAGE, 409)
        added_ids = raw_added

    added_set = set(added_ids)
    require(len(added_set) == len(added_ids), _INVALID_CODE, _INVALID_MESSAGE, 409)
    delta_ids = {row["id"] for row in expanded}
    require(added_set.isdisjoint(delta_ids), _INVALID_CODE, _INVALID_MESSAGE, 409)

    by_id: dict[str, dict] = {}
    start_by_id: dict[str, Any] = {}
    for row in current["shifts"]:
        require(isinstance(row, dict), _INVALID_CODE, _INVALID_MESSAGE, 409)
        shift_id = row.get("id")
        require(isinstance(shift_id, str) and shift_id != "" and shift_id not in by_id,
                _INVALID_CODE, _INVALID_MESSAGE, 409)
        by_id[shift_id] = row
        start_by_id[shift_id] = _parse_shift_start(row.get("start"))

    for sid in added_ids:
        require(sid in by_id, _INVALID_CODE, _INVALID_MESSAGE, 409)
        del by_id[sid]
        del start_by_id[sid]
    for row in expanded:
        shift_id = row["id"]
        by_id[shift_id] = row
        start_by_id[shift_id] = _parse_shift_start(row["start"])

    require(len(by_id) == before_count, _INVALID_CODE, _INVALID_MESSAGE, 409)
    restored_shifts = [
        by_id[shift_id]
        for shift_id in sorted(by_id, key=lambda sid: (start_by_id[sid], sid))
    ]
    return {**meta, "workspace": stored["workspace"], "shifts": restored_shifts}

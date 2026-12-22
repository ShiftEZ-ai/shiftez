"""Capture and read projections for the immutable row-level baseline dependency index.

The aggregate ``WorkspaceBaseline.canonical_payload`` remains authoritative for
planning. This module captures and exposes the additive evidence/index tables,
and remains safe for older baselines that do not have a manifest row yet.
"""
from copy import deepcopy
import hashlib
import json

from sqlalchemy import func, select
from sqlalchemy.orm import object_session

from apps.api import models as m
from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE


def _rows(value):
    """Yield canonical row dictionaries from either keyed or listed payload families."""
    if isinstance(value, dict):
        for key, row in value.items():
            if isinstance(row, dict):
                yield key, row
    elif isinstance(value, list):
        for row in value:
            if isinstance(row, dict):
                yield None, row


def _stable_entity_id(entity_kind, row, position):
    """Return a bounded stable identifier for rows without a persisted id."""
    import uuid
    value = row.get("id") if isinstance(row, dict) else None
    if isinstance(value, str) and value and len(value) <= 36:
        return value
    # Some derived list records are intentionally anonymous. UUID5 keeps their
    # identity stable across retries while satisfying the UUID-sized column.
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"shiftez:baseline:{entity_kind}:{position}:{row_hash(row)}"))


def row_hash(row):
    # Snapshot rows can contain date/datetime values. ``default=str`` keeps the
    # evidence encoder deterministic without mutating the canonical payload.
    return hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def _row_identity(key, row, entity_kind=None, position=0):
    value = row.get("id") or key
    return str(value) if value is not None else _stable_entity_id(entity_kind or "row", row, position)


def _row_revision(row):
    value = row.get("revision", 1)
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return 1


def _evidence_hash(evidence):
    """The digest of a manifest's rows, whatever their order. It leaves out the baseline, so a copy keeps it."""
    ordered = sorted(evidence, key=lambda item: (item["source"], item["entity_kind"], item["entity_id"]))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


def capture_manifest(db, baseline, payload, included_sources):
    """Persist immutable row evidence using the shared snapshot-input registry."""
    from apps.api.workspace_baselines import SOURCE_KEYS

    specs = SNAPSHOT_INPUT_BASELINE
    evidence = []
    for source in tuple(included_sources or ()):
        keys = sorted(SOURCE_KEYS.get(source, ()))
        for entity_kind in keys:
            value = (payload or {}).get(entity_kind)
            if isinstance(value, dict):
                rows = list(value.items()) if not isinstance(value.get("id"), str) else [(None, value)]
            elif isinstance(value, list):
                rows = [(None, row) for row in value]
            else:
                rows = []
            spec = specs.get(entity_kind)
            mode = getattr(spec, "classification", "derived")
            if mode == "live" and (getattr(spec, "overlay", None) == "operational"
                                    or entity_kind in {"scheduling_facts", "type_lead_ownership"}):
                mode = "safety_overlay"
            for position, (key, row) in enumerate(rows):
                if not isinstance(row, dict):
                    continue
                identity = _row_identity(key, row, entity_kind, position)
                field_scope = sorted(str(name) for name in row if not str(name).startswith("_"))
                if entity_kind == "departments" and spec is not None:
                    field_scope = sorted(name for name, groups in (spec.fields or {}).items() if source in groups) or None
                history_id = row.get("history_id") or row.get("definition_history_id")
                if history_id is not None:
                    history = db.get(m.DefinitionHistory, str(history_id))
                    if history is None or history.department_id != baseline.department_id:
                        history_id = None
                evidence.append({"source": source, "entity_kind": entity_kind, "entity_id": identity,
                                 "entity_revision": _row_revision(row), "row_hash": row_hash(row), "mode": mode,
                                 "field_scope": field_scope,
                                 "history_id": str(history_id) if history_id is not None else None})

    organisation = (payload or {}).get("organisation")
    if isinstance(organisation, dict) and organisation.get("id"):
        evidence.append({"source": "derived", "entity_kind": "organisation", "entity_id": str(organisation["id"]),
                         "entity_revision": _row_revision(organisation), "row_hash": row_hash(organisation),
                         "mode": "derived", "field_scope": None, "history_id": None})
    deduped = {(item["source"], item["entity_kind"], item["entity_id"]): item for item in evidence}
    evidence = [deduped[key] for key in sorted(deduped)]
    from collections import Counter
    modes = Counter(item["mode"] for item in evidence)
    sources = Counter(item["source"] for item in evidence)
    counts = {mode: modes.get(mode, 0) for mode in ("captured", "captured_safety", "live", "safety_overlay", "derived")}
    counts["by_source"] = dict(sorted(sources.items()))
    manifest = m.WorkspaceBaselineManifest(
        department_id=baseline.department_id, workspace_id=baseline.workspace_id,
        baseline_id=baseline.id, schema_version=1, dependency_count=len(evidence),
        source_counts=counts, manifest_hash=_evidence_hash(evidence), completeness="complete")
    db.add(manifest)
    db.flush()
    db.add_all([m.WorkspaceBaselineDependency(department_id=baseline.department_id,
        manifest_id=manifest.id, **item) for item in evidence])
    db.flush()
    return manifest


def _evidence(db, manifest):
    """The manifest's rows as they were hashed."""
    row = m.WorkspaceBaselineDependency
    fields = (row.source, row.entity_kind, row.entity_id, row.entity_revision, row.row_hash, row.mode, row.field_scope,
              row.history_id)
    return [dict(found) for found in db.execute(select(*fields).where(row.manifest_id == manifest.id)).mappings()]


def copy_manifest(db, source, copy):
    """Give ``copy``, a restored copy of the baseline ``source``, the same evidence as rows of its own.

    A baseline from before manifests existed has none, and neither does its copy."""
    earlier = db.scalar(select(m.WorkspaceBaselineManifest).where(m.WorkspaceBaselineManifest.baseline_id == source.id))
    if earlier is None:
        return None
    manifest = m.WorkspaceBaselineManifest(
        department_id=copy.department_id, workspace_id=copy.workspace_id, baseline_id=copy.id,
        schema_version=earlier.schema_version, dependency_count=earlier.dependency_count,
        source_counts=deepcopy(earlier.source_counts), manifest_hash=earlier.manifest_hash, completeness=earlier.completeness)
    db.add(manifest)
    db.flush()
    db.add_all([m.WorkspaceBaselineDependency(department_id=copy.department_id, manifest_id=manifest.id, **item)
                for item in _evidence(db, earlier)])
    db.flush()
    return manifest


def _dependency(row):
    return {
        "id": row.id,
        "source_family": row.source,
        "source": row.source,
        "row_id": row.entity_id,
        "row_revision": row.entity_revision,
        "canonical_hash": row.row_hash,
        "mode": row.mode,
        "field_scope": row.field_scope or [],
        "definition_history_id": row.history_id,
        "metadata": {"entity_kind": row.entity_kind},
    }


def manifest_is_intact(db, manifest):
    """Recompute the immutable manifest digest from its child rows."""
    if manifest is None:
        return False
    evidence = _evidence(db, manifest)
    return manifest.dependency_count == len(evidence) and _evidence_hash(evidence) == manifest.manifest_hash


def _counts(manifest, db):
    counts = manifest.source_counts if isinstance(manifest.source_counts, dict) else {}
    # Older writers may have stored only source totals.  The page remains useful
    # when exact mode counters are absent, so derive them from the child rows.
    if not any(key in counts for key in ("captured", "live", "safety_overlay", "derived")):
        rows = db.execute(select(m.WorkspaceBaselineDependency.mode,
                                 func.count(m.WorkspaceBaselineDependency.id))
                          .where(m.WorkspaceBaselineDependency.manifest_id == manifest.id)
                          .group_by(m.WorkspaceBaselineDependency.mode)).all()
        counts = {mode: amount for mode, amount in rows}
    return counts


def manifest_projection(manifest, db=None, *, include_dependencies=False):
    if manifest is None:
        return None
    counts = _counts(manifest, db) if db is not None else (manifest.source_counts or {})
    result = {
        "id": manifest.id,
        "baseline_id": manifest.baseline_id,
        "workspace_id": manifest.workspace_id,
        "manifest_hash": manifest.manifest_hash,
        "dependency_count": manifest.dependency_count,
        "captured_count": counts.get("captured", 0) + counts.get("captured_safety", 0),
        "live_count": counts.get("live", 0),
        "safety_overlay_count": counts.get("safety_overlay", 0),
        "derived_count": counts.get("derived", 0),
    }
    if include_dependencies and db is not None:
        result["dependencies"] = [_dependency(row) for row in db.scalars(
            select(m.WorkspaceBaselineDependency)
            .where(m.WorkspaceBaselineDependency.manifest_id == manifest.id)
            .order_by(m.WorkspaceBaselineDependency.source,
                      m.WorkspaceBaselineDependency.entity_kind,
                      m.WorkspaceBaselineDependency.entity_id)).all()]
    return result


def dependencies_page(db, baseline_id, *, limit=100, offset=0, source_family=None, mode=None):
    manifest = db.scalar(select(m.WorkspaceBaselineManifest)
                         .where(m.WorkspaceBaselineManifest.baseline_id == baseline_id))
    if manifest is None:
        return {"items": [], "total": 0, "limit": limit, "offset": offset,
                "has_more": False, "manifest": None}
    query = select(m.WorkspaceBaselineDependency).where(
        m.WorkspaceBaselineDependency.manifest_id == manifest.id)
    if source_family:
        query = query.where(m.WorkspaceBaselineDependency.source == source_family)
    if mode:
        query = query.where(m.WorkspaceBaselineDependency.mode.in_(("captured", "captured_safety"))
                            if mode == "captured" else m.WorkspaceBaselineDependency.mode == mode)
    query = (query.order_by(m.WorkspaceBaselineDependency.source,
                            m.WorkspaceBaselineDependency.entity_kind,
                            m.WorkspaceBaselineDependency.entity_id)
             .offset(offset).limit(limit + 1))
    rows = list(db.scalars(query))
    has_more = len(rows) > limit
    rows = rows[:limit]
    total_query = select(func.count(m.WorkspaceBaselineDependency.id)).where(
        m.WorkspaceBaselineDependency.manifest_id == manifest.id)
    if source_family:
        total_query = total_query.where(m.WorkspaceBaselineDependency.source == source_family)
    if mode:
        total_query = total_query.where(m.WorkspaceBaselineDependency.mode.in_(("captured", "captured_safety"))
                                        if mode == "captured" else m.WorkspaceBaselineDependency.mode == mode)
    total = db.scalar(total_query) or 0
    return {"items": [_dependency(row) for row in rows], "total": total,
            "limit": limit, "offset": offset, "has_more": has_more,
            "manifest": manifest_projection(manifest, db)}


def baseline_manifest_summary(baseline):
    """Return compact provenance when a manifest exists, preserving legacy fallback."""
    db = object_session(baseline)
    if db is None:
        return None
    manifest = db.scalar(select(m.WorkspaceBaselineManifest)
                         .where(m.WorkspaceBaselineManifest.baseline_id == baseline.id))
    if manifest is None:
        return None
    projected = manifest_projection(manifest, db)
    return {key: projected[key] for key in (
        "id", "baseline_id", "workspace_id", "manifest_hash", "dependency_count", "captured_count", "live_count",
        "safety_overlay_count", "derived_count")}


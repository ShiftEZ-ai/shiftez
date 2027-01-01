"""Capture and read projections for the immutable row-level baseline dependency index.

The aggregate ``WorkspaceBaseline.canonical_payload`` remains authoritative for
planning. This module captures and exposes the additive evidence/index tables,
and remains safe for older baselines that do not have a manifest row yet.
"""
from collections import Counter
from copy import deepcopy
import hashlib
import hmac
import json

from sqlalchemy import and_, func, insert, literal, or_, select, union_all
from sqlalchemy.orm import object_session

from apps.api import models as m
from apps.api.errors import require
from apps.api.snapshots import SNAPSHOT_INPUT_BASELINE, snapshot_input_specs
from packages.contracts import schemas as s

# A run's stored baseline reference names its manifest under this key. It is not "manifest": a v0.1.2 worker checks that
# key without binding the organisation, so row security hides the manifest from it and it would fail every such run.
MANIFEST_REFERENCE = "manifest_reference"
# How this version makes a manifest's digest, stored in `schema_version`. A manifest with another number was made by a later
# version and cannot be checked here.
MANIFEST_FORMAT = 1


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
    """The digest of a manifest's rows, whatever their order. It leaves out the baseline, so a copy keeps it.

    A change here needs a new MANIFEST_FORMAT first, otherwise older versions read the manifest as damaged."""
    ordered = sorted(evidence, key=lambda item: (item["source"], item["entity_kind"], item["entity_id"]))
    return hashlib.sha256(json.dumps(ordered, sort_keys=True, separators=(",", ":"), default=str).encode()).hexdigest()


PREPARED_MANIFEST_INFO_KEY = "_prepared_baseline_manifest"
PREPARED_OUT_INFO_KEY = "_prepared_baseline_out"


def capture_manifest(db, baseline, payload, included_sources, *, prepared=None, prepared_out=None):
    """Persist immutable row evidence using the shared snapshot-input registry."""
    if prepared is None:
        prepared = db.info.get(PREPARED_MANIFEST_INFO_KEY)
    if prepared_out is None:
        prepared_out = db.info.get(PREPARED_OUT_INFO_KEY)
    if prepared is not None:
        evidence = prepared["evidence"]
        manifest = m.WorkspaceBaselineManifest(
            department_id=baseline.department_id, workspace_id=baseline.workspace_id,
            baseline_id=baseline.id, schema_version=prepared["schema_version"],
            dependency_count=prepared["dependency_count"],
            source_counts=deepcopy(prepared["source_counts"]),
            manifest_hash=prepared["manifest_hash"], completeness=prepared["completeness"])
        db.add(manifest)
        db.flush()
        if evidence:
            db.execute(insert(m.WorkspaceBaselineDependency).execution_options(render_nulls=True), [
                {"department_id": baseline.department_id, "manifest_id": manifest.id, **item}
                for item in evidence
            ])
        return manifest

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
    modes = Counter(item["mode"] for item in evidence)
    sources = Counter(item["source"] for item in evidence)
    counts = {mode: modes.get(mode, 0) for mode in ("captured", "captured_safety", "live", "safety_overlay", "derived")}
    counts["by_source"] = dict(sorted(sources.items()))
    manifest_hash = _evidence_hash(evidence)
    if prepared_out is not None:
        prepared_out["manifest"] = {
            "schema_version": MANIFEST_FORMAT,
            "dependency_count": len(evidence),
            "source_counts": deepcopy(counts),
            "manifest_hash": manifest_hash,
            "completeness": "complete",
            "evidence": deepcopy(evidence),
        }
    manifest = m.WorkspaceBaselineManifest(
        department_id=baseline.department_id, workspace_id=baseline.workspace_id,
        baseline_id=baseline.id, schema_version=MANIFEST_FORMAT, dependency_count=len(evidence),
        source_counts=counts, manifest_hash=manifest_hash, completeness="complete")
    db.add(manifest)
    # The manifest row supplies the foreign-key identity. Flush only that row,
    # then insert dependency evidence as one Core executemany batch instead of
    # constructing and flushing one ORM object per captured source row. This
    # preserves the immutable evidence shape while avoiding substantial
    # Python instrumentation overhead on department-sized drafts.
    # render_nulls keeps rows with and without an empty column in that one batch.
    db.flush()
    if evidence:
        db.execute(insert(m.WorkspaceBaselineDependency).execution_options(render_nulls=True), [
            {"department_id": baseline.department_id, "manifest_id": manifest.id, **item}
            for item in evidence
        ])
    return manifest


_EVIDENCE_KEYS = ("source", "entity_kind", "entity_id", "entity_revision", "row_hash", "mode", "field_scope",
                  "history_id")


def _evidence(db, manifest):
    """The manifest's rows as they were hashed."""
    row = m.WorkspaceBaselineDependency
    fields = (row.source, row.entity_kind, row.entity_id, row.entity_revision, row.row_hash, row.mode, row.field_scope,
              row.history_id)
    rows = db.execute(select(*fields).where(row.manifest_id == manifest.id)
                      .order_by(row.source, row.entity_kind, row.entity_id)).all()
    return [dict(zip(_EVIDENCE_KEYS, found)) for found in rows]


def copy_manifest(db, source, copy):
    """Give ``copy``, a restored copy of the baseline ``source``, the same evidence as rows of its own.

    A baseline from before manifests existed has none, and neither does its copy. A later version's format (or an
    already unavailable copy) may cover what this version cannot copy, so the copy records an ``unavailable`` marker
    rather than reading as ``not_recorded``."""
    earlier = _manifest_of(db, source.id)
    if earlier is None:
        return None
    if earlier.completeness == "unavailable" or earlier.schema_version != MANIFEST_FORMAT:
        manifest = m.WorkspaceBaselineManifest(
            department_id=copy.department_id, workspace_id=copy.workspace_id, baseline_id=copy.id,
            schema_version=earlier.schema_version, dependency_count=0,
            source_counts={}, manifest_hash="", completeness="unavailable")
        db.add(manifest)
        db.flush()
        return manifest
    earlier, evidence = require_intact_manifest(db, source.id)
    manifest = m.WorkspaceBaselineManifest(
        department_id=copy.department_id, workspace_id=copy.workspace_id, baseline_id=copy.id,
        schema_version=earlier.schema_version, dependency_count=earlier.dependency_count,
        source_counts=deepcopy(earlier.source_counts), manifest_hash=earlier.manifest_hash, completeness=earlier.completeness)
    db.add(manifest)
    db.flush()
    if evidence:
        db.execute(insert(m.WorkspaceBaselineDependency).execution_options(render_nulls=True), [
            {"department_id": copy.department_id, "manifest_id": manifest.id, **item}
            for item in evidence
        ])
    return manifest


def saved_manifest_reference(reference):
    """What a run's baseline reference says about its manifest, or None when it says nothing."""
    found = reference.get(MANIFEST_REFERENCE)
    return found if found is not None else reference.get("manifest")


def _dependency(row):
    return {
        "id": row.id,
        "source_family": row.source,
        "source": row.source,
        "row_id": row.entity_id,
        "row_revision": row.entity_revision,
        "mode": row.mode,
        "field_scope": row.field_scope or [],
        "definition_history_id": row.history_id,
        "metadata": {"entity_kind": row.entity_kind},
    }


def _intact_evidence(db, manifest):
    """The manifest's rows while they still match its count and digest, else None."""
    if manifest is None:
        return None
    evidence = _evidence(db, manifest)
    if manifest.dependency_count != len(evidence) or _evidence_hash(evidence) != manifest.manifest_hash:
        return None
    return evidence


def manifest_is_intact(db, manifest):
    """Recompute the immutable manifest digest from its child rows."""
    evidence = _intact_evidence(db, manifest)
    if evidence is not None and (sink := db.info.get("_manifest_evidence_sink")) is not None:
        sink[manifest.id] = evidence
    return evidence is not None


def manifest_state(db, manifest):
    """The one place that tells a damaged manifest from one that was never recorded.

    `damaged`: the rows no longer match their digest and are not shown. `not_recorded`: a baseline from before rows were
    recorded. `unavailable`: rows could not be carried over (such as Undo of a later version's format). `unknown_format`:
    made by a later version, so it cannot be checked here. An answer without a state is a verified continuation page of
    an open list."""
    if manifest is None:
        return "not_recorded"
    if manifest.completeness == "unavailable":
        return "unavailable"
    if manifest.schema_version != MANIFEST_FORMAT:
        return "unknown_format"
    return "intact" if manifest_is_intact(db, manifest) else "damaged"


def require_intact_manifest(db, baseline_id):
    """The baseline's manifest and its rows; (None, None) when no usable manifest exists (legacy or unavailable).

    A damaged manifest is refused here, so no caller can take it for a missing one. One in a later version's format is
    returned unchecked: during an update an older worker goes on with the run, which still names the same manifest hash."""
    manifest = _manifest_of(db, baseline_id)
    if manifest is None or manifest.completeness == "unavailable":
        return None, None
    if manifest.schema_version != MANIFEST_FORMAT:
        return manifest, _evidence(db, manifest)
    evidence = _intact_evidence(db, manifest)
    require(evidence is not None,
            "BASELINE_INVALID", "The generation baseline manifest failed its integrity check", 409)
    return manifest, evidence


# The records of one department, read by their own `department_id`. A kind in neither set is not shown: classify it here.
DEPARTMENT_KINDS = {spec.key: spec.model for spec in snapshot_input_specs() if spec.key in {
    "capabilities", "catalogue_conversions", "categories", "closures", "cohorts", "date_sets", "eligibilities", "exceptions",
    "grants", "location_types", "locations", "memberships", "mentorships", "operating_calendars", "policies",
    "policy_seed_lines", "programme_memberships", "programmes", "recurring_series", "resource_pools", "rotation_types",
    "rotation_type_service_grants",
    "rotations", "scheduling_facts", "services", "source_bindings", "tags", "type_lead_ownership", "types"}}
# The caller's own organisation and department, and the people and accounting calendars the caller may see.
OTHER_KINDS = frozenset({"organisation", "departments", "people", "accounting_calendars"})


def _visible_people(db, actor):
    """The department's people and, while the organisation shares people, those its people picker offers this caller."""
    from .auth import department_person
    from .services import independence
    from .services.people import shared_people_matches

    people = set(db.scalars(select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id))))
    if (db.get(m.Organisation, actor.organisation_id).share_people_between_departments
            and actor.permits("admin", "coordinator")):
        shared = shared_people_matches(actor, independence.today(db, actor.department_id))
        people |= {row.id for row in db.execute(shared) if not row.ambiguous}
    return people


def _visible_people_clause(db, actor):
    """SQL subquery or bounded ID set for visible people; avoids giant IN-lists when sharing is off."""
    from .auth import department_person

    if (db.get(m.Organisation, actor.organisation_id).share_people_between_departments
            and actor.permits("admin", "coordinator")):
        return _visible_people(db, actor)
    return select(m.Person.id).where(department_person(actor.organisation_id, actor.department_id))


def _visible_evidence_counts(db, actor, evidence):
    """Count visible manifest rows by mode directly from already-verified evidence in bounded batched SQL."""
    from .auth import department_person
    from .services import scheduling_facts
    from .services.training import catalogue_scope

    if not evidence:
        return {}
    kinds = {item["entity_kind"] for item in evidence}
    allowed = {}
    if "organisation" in kinds:
        allowed["organisation"] = {actor.organisation_id}
    if "departments" in kinds:
        allowed["departments"] = {actor.department_id}
    branches = []
    if "people" in kinds:
        if (db.get(m.Organisation, actor.organisation_id).share_people_between_departments
                and actor.permits("admin", "coordinator")):
            allowed["people"] = _visible_people(db, actor)
        else:
            branches.append(select(literal("people").label("kind"), m.Person.id.label("id")).where(
                department_person(actor.organisation_id, actor.department_id)))
    if "accounting_calendars" in kinds:
        from .services.accounting_calendars import visible_clause as visible_accounting_calendars
        branches.append(select(literal("accounting_calendars").label("kind"), m.AccountingCalendar.id.label("id")).where(
            visible_accounting_calendars(actor.organisation_id, actor.department_id)))
    if "scheduling_facts" in kinds:
        allowed["scheduling_facts"] = set(db.scalars(
            scheduling_facts.scoped_query(db, actor).with_only_columns(m.SchedulingFact.id)))
    dept_kinds = sorted(kinds & (DEPARTMENT_KINDS.keys() - {"scheduling_facts"}))
    for kind in dept_kinds:
        model = DEPARTMENT_KINDS[kind]
        branches.append(
            select(literal(kind).label("kind"), model.id.label("id")).where(
                model.department_id == actor.department_id,
                catalogue_scope(db, actor, kind, model),
            )
        )
    if branches:
        query = branches[0] if len(branches) == 1 else union_all(*branches)
        for kind, ident in db.execute(query.execution_options(include_withdrawn=True)).all():
            allowed.setdefault(kind, set()).add(ident)
    counts = Counter()
    for item in evidence:
        ids = allowed.get(item["entity_kind"])
        if ids is not None and item["entity_id"] in ids:
            counts[item["mode"]] += 1
    return dict(counts)


def _visible(db, actor, manifest):
    """The manifest's rows that this caller may see: a condition for every read of them, counts included."""
    from .services import scheduling_facts
    from .services.accounting_calendars import visible_clause as visible_accounting_calendars
    from .services.training import catalogue_scope

    row = m.WorkspaceBaselineDependency
    own = {"organisation": [actor.organisation_id], "departments": [actor.department_id],
           "people": _visible_people_clause(db, actor),
           "accounting_calendars": select(m.AccountingCalendar.id).where(
               visible_accounting_calendars(actor.organisation_id, actor.department_id))}
    # Read here, because the evidence reads include withdrawn records and this scope must not follow withdrawn links.
    own["scheduling_facts"] = db.scalars(scheduling_facts.scoped_query(db, actor).with_only_columns(m.SchedulingFact.id)).all()
    for kind, model in DEPARTMENT_KINDS.items():
        if kind not in own:
            own[kind] = select(model.id).where(model.department_id == actor.department_id,
                                               catalogue_scope(db, actor, kind, model))
    return and_(row.manifest_id == manifest.id,
                or_(*(and_(row.entity_kind == kind, row.entity_id.in_(ids)) for kind, ids in own.items())))


def _by_mode(db, visible):
    row = m.WorkspaceBaselineDependency
    return dict(db.execute(select(row.mode, func.count()).where(visible).group_by(row.mode)
                           .execution_options(include_withdrawn=True)).all())


def manifest_projection(manifest, counts, total):
    return {
        "id": manifest.id,
        "baseline_id": manifest.baseline_id,
        "workspace_id": manifest.workspace_id,
        "manifest_hash": manifest.manifest_hash,
        "dependency_count": total,
        "captured_count": counts.get("captured", 0) + counts.get("captured_safety", 0),
        "live_count": counts.get("live", 0),
        "safety_overlay_count": counts.get("safety_overlay", 0),
        "derived_count": counts.get("derived", 0),
    }


def generation_manifest_fields(manifest_summary):
    """Canonical generation-section manifest fields shared by launch records and scoped reads."""
    if not isinstance(manifest_summary, dict):
        return {}
    count = lambda key: 0 if manifest_summary.get(key) is None else manifest_summary[key]
    return s.GenerationBaselineManifestSummary(
        baseline_manifest_hash=manifest_summary.get("manifest_hash"),
        baseline_dependency_count=count("dependency_count"),
        baseline_dependency_counts=s.GenerationBaselineDependencyCounts(
            captured=count("captured_count"),
            live=count("live_count"),
            safety_overlay=count("safety_overlay_count"),
            derived=count("derived_count"),
        ),
    ).model_dump(mode="json")


def _manifest_of(db, baseline_id):
    return db.scalar(select(m.WorkspaceBaselineManifest).where(m.WorkspaceBaselineManifest.baseline_id == baseline_id))


def _checked_manifest_state(db, manifest):
    """Run `manifest_state` while capturing verified evidence for in-memory visibility counting."""
    sink = {}
    previous = db.info.get("_manifest_evidence_sink")
    db.info["_manifest_evidence_sink"] = sink
    try:
        state = manifest_state(db, manifest)
    finally:
        if previous is None:
            db.info.pop("_manifest_evidence_sink", None)
        else:
            db.info["_manifest_evidence_sink"] = previous
    return state, sink.get(manifest.id) if manifest is not None else None


def visible_manifest(db, actor, baseline):
    """The manifest as this caller may see it, `{"state", "summary"}`: every number counts only the rows they can list."""
    manifest = _manifest_of(db, baseline.id)
    state, evidence = _checked_manifest_state(db, manifest)
    if state != "intact":
        return {"state": state, "summary": None}
    counts = (_visible_evidence_counts(db, actor, evidence) if evidence is not None
              else _by_mode(db, _visible(db, actor, manifest)))
    return {"state": state, "summary": manifest_projection(manifest, counts, sum(counts.values()))}


def visible_run_manifest(db, actor, snapshot, *, result=None, read=None):
    """visible_manifest of the baseline a run used, or None when the run names no readable baseline.

    `read` keeps the answers by baseline for one read of many runs: each check reads and hashes every row."""
    reference = snapshot.get('baseline') if isinstance(snapshot, dict) else None
    if not isinstance(reference, dict):
        launch = snapshot.get('generation_manifest') if isinstance(snapshot, dict) else None
        reference = launch.get('baseline') if isinstance(launch, dict) else None
    if not isinstance(reference, dict) and isinstance(result, dict):
        launch = result.get('generation_manifest')
        reference = launch.get('baseline') if isinstance(launch, dict) else None
    baseline_id = reference.get('id') if isinstance(reference, dict) else None
    if not isinstance(baseline_id, str) or not baseline_id:
        return None
    baseline = db.get(m.WorkspaceBaseline, baseline_id)
    if baseline is None or baseline.department_id != actor.department_id:
        return None
    read = {} if read is None else read
    if baseline_id not in read:
        read[baseline_id] = visible_manifest(db, actor, baseline)
    found = read[baseline_id]
    saved = saved_manifest_reference(reference)
    if saved is None or found["state"] == "unknown_format" or (isinstance(saved, dict) and found["summary"] is not None
                         and saved.get("manifest_hash") == found["summary"]["manifest_hash"]):
        return found
    return {"state": "damaged", "summary": None}  # the run was bound to rows that are no longer there


def _page_token(manifest, settings):
    """Stateless HMAC proving this manifest was verified intact when the list was opened."""
    if manifest is None or settings is None:
        return None
    from .auth import purpose_key
    key = purpose_key(settings, b"baseline-evidence-page:v1")
    body = (
        f"{manifest.department_id}:{manifest.id}:{manifest.manifest_hash}:"
        f"{manifest.schema_version}:{manifest.dependency_count}"
    ).encode()
    return hmac.new(key, body, "sha256").hexdigest()


def _valid_page_token(manifest, token, settings):
    expected = _page_token(manifest, settings)
    return (
        isinstance(token, str)
        and expected is not None
        and hmac.compare_digest(token.encode("utf-8"), expected.encode("utf-8"))
    )


def dependencies_page(db, actor, baseline_id, *, limit=100, offset=0, source_family=None, mode=None,
                      page_token=None, settings=None):
    """Check the manifest unless this is a verified continuation page of an already-checked intact list."""
    manifest = _manifest_of(db, baseline_id)
    verified_continuation = (
        offset > 0
        and manifest is not None
        and manifest.completeness == "complete"
        and manifest.schema_version == MANIFEST_FORMAT
        and _valid_page_token(manifest, page_token, settings)
    )
    if verified_continuation:
        state, evidence = None, None
    else:
        state, evidence = _checked_manifest_state(db, manifest)
    if state not in (None, "intact"):
        return {"items": [], "total": 0, "limit": limit, "offset": offset,
                "has_more": False, "manifest": None, "manifest_state": state}
    row = m.WorkspaceBaselineDependency
    visible = _visible(db, actor, manifest)
    chosen = [visible]
    if source_family:
        chosen.append(row.source == source_family)
    if mode:
        chosen.append(row.mode.in_(("captured", "captured_safety")) if mode == "captured" else row.mode == mode)
    # Evidence is history: a record of the department that was withdrawn since the capture stays listed.
    rows = db.scalars(select(row).where(*chosen).order_by(row.source, row.entity_kind, row.entity_id)
                      .offset(offset).limit(limit + 1).execution_options(include_withdrawn=True)).all()
    counts = _visible_evidence_counts(db, actor, evidence) if evidence is not None else _by_mode(db, visible)
    total = sum(counts.values()) if len(chosen) == 1 else sum(_by_mode(db, and_(*chosen)).values())
    token = _page_token(manifest, settings)
    return {"items": [_dependency(found) for found in rows[:limit]], "total": total,
            "limit": limit, "offset": offset, "has_more": len(rows) > limit,
            "manifest": manifest_projection(manifest, counts, sum(counts.values())),
            **({"manifest_state": state} if state else {}),
            **({"page_token": token} if token else {})}


def baseline_manifest_summary(baseline):
    """The whole manifest in numbers, for a run's stored provenance and its check. A reader gets visible_manifest.

    None only for a baseline without a manifest; a damaged manifest is refused."""
    db = object_session(baseline)
    if db is None:
        return None
    manifest, evidence = require_intact_manifest(db, baseline.id)
    if manifest is None:
        return None
    return manifest_projection(manifest, Counter(item["mode"] for item in evidence), manifest.dependency_count)

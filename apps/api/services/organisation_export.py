"""Tenant-scoped logical export and restore primitives.

This module deliberately stays below the HTTP layer.  Callers provide the
already-authorised transaction and, when an audit trail is required, the
authenticated actor.  The tenancy inventory is the only source used to decide
which rows belong to an organisation.  Rows reached through an organisation's
department, workspace, person, or session are selected recursively from that
same inventory.

The bundle is a canonical JSON document.  It is suitable for handing to the
existing encrypted storage pipeline, but this module never writes an archive or
handles keys.  Restore is transactional and refuses a target that already has
the requested organisation.  It never deletes or updates an existing row.
"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import and_, false, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.sql.schema import MetaData, Table

from apps.api import models as m
from packages.contracts import tenancy
from packages.domain.time import now as clock_now

EXPORT_FORMAT = 1
_ARTIFACT_METADATA = ("artifact_id", "organisation_id", "created_at", "expires_at", "content_sha256")
_BYTES = "bytes"
_DATE = "date"
_DATETIME = "datetime"
_DECIMAL = "decimal"
_TIME = "time"
_UUID = "uuid"
_TAG = "__shiftez_export_type__"


class OrganisationExportError(ValueError):
    """The bundle or its requested target is unsafe to export or restore."""


def _file_parts(files, *, organisation_id):
    """Canonicalise declared object-store files and refuse unscoped paths."""
    result = []
    for item in files or ():
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str):
            raise OrganisationExportError("Declared organisation file has no path")
        path = item["path"]
        if not path or path.startswith("/") or ".." in path.split("/") or not path.startswith(f"{organisation_id}/"):
            raise OrganisationExportError("Declared organisation file is outside its organisation prefix")
        raw = item.get("content", b"")
        if not isinstance(raw, bytes):
            raise OrganisationExportError("Declared organisation file content must be bytes")
        result.append({"path": path, "sha256": hashlib.sha256(raw).hexdigest(), "content": _json_value(raw)})
    result.sort(key=lambda value: value["path"])
    return result


def _validate_files(files, organisation_id):
    seen = set()
    for item in files:
        if not isinstance(item, dict) or set(item) != {"path", "sha256", "content"}:
            raise OrganisationExportError("Organisation export has an invalid file section")
        path = item["path"]
        if path in seen:
            raise OrganisationExportError("Organisation export contains a duplicate file")
        seen.add(path)
        expected = hashlib.sha256(_from_json_value(item["content"])).hexdigest()
        if not path.startswith(f"{organisation_id}/") or item["sha256"] != expected:
            raise OrganisationExportError("Checksum mismatch for exported organisation file")


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {_TAG: _BYTES, "value": base64.b64encode(value).decode("ascii")}
    if isinstance(value, datetime):
        return {_TAG: _DATETIME, "value": value.isoformat()}
    if isinstance(value, date):
        return {_TAG: _DATE, "value": value.isoformat()}
    if isinstance(value, time):
        return {_TAG: _TIME, "value": value.isoformat()}
    if isinstance(value, Decimal):
        return {_TAG: _DECIMAL, "value": str(value)}
    if isinstance(value, UUID):
        return {_TAG: _UUID, "value": str(value)}
    if isinstance(value, Mapping):
        return {str(key): _json_value(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_value(child) for child in value]
    return value


def _from_json_value(value: Any) -> Any:
    if isinstance(value, list):
        return [_from_json_value(child) for child in value]
    if not isinstance(value, dict):
        return value
    if set(value) == {_TAG, "value"}:
        kind = value[_TAG]
        if kind == _BYTES:
            return base64.b64decode(value["value"], validate=True)
        if kind == _DATE:
            return date.fromisoformat(value["value"])
        if kind == _DATETIME:
            return datetime.fromisoformat(value["value"])
        if kind == _DECIMAL:
            return Decimal(value["value"])
        if kind == _TIME:
            return time.fromisoformat(value["value"])
        if kind == _UUID:
            return UUID(value["value"])
    return {key: _from_json_value(child) for key, child in value.items()}


def _canonical(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def _scope(metadata: MetaData, inventory: Mapping[str, tenancy.Table]) -> None:
    names = set(metadata.tables)
    if names != set(inventory):
        missing = sorted(names - set(inventory))
        extra = sorted(set(inventory) - names)
        raise OrganisationExportError(f"Ownership inventory does not match storage: missing={missing}, extra={extra}")


def _table_rows(db, table: Table, predicate) -> list[dict[str, Any]]:
    return [dict(row) for row in db.execute(select(table).where(predicate)).mappings()]


def _owned_rows(db, metadata: MetaData, inventory: Mapping[str, tenancy.Table], organisation_id: str) -> dict[str, list[dict[str, Any]]]:
    cache: dict[str, list[dict[str, Any]]] = {}
    visiting: set[str] = set()

    def rows(name: str) -> list[dict[str, Any]]:
        if name in cache:
            return cache[name]
        if name in visiting:
            raise OrganisationExportError(f"Circular ownership path at {name}")
        visiting.add(name)
        table = metadata.tables[name]
        owner = inventory[name].owner
        if owner.kind != "organisation":
            cache[name] = []
        elif owner.scope:
            column = "id" if name == "organisations" and owner.scope == "id" else owner.scope
            if column not in table.c:
                raise OrganisationExportError(f"{name} has no declared scope column {column}")
            cache[name] = _table_rows(db, table, table.c[column] == organisation_id)
        else:
            predicates = []
            for column_name, parent_name in owner.parents:
                parent = metadata.tables[parent_name]
                parent_key = next(iter(parent.primary_key), None)
                if parent_key is None or column_name not in table.c:
                    raise OrganisationExportError(f"Invalid ownership path {name}.{column_name} -> {parent_name}")
                parent_values = [row[parent_key.name] for row in rows(parent_name)]
                if parent_values:
                    predicates.append(table.c[column_name].in_(parent_values))
            predicate = false() if not predicates else predicates[0]
            for alternative in predicates[1:]:
                predicate = predicate | alternative
            cache[name] = _table_rows(db, table, predicate)
        visiting.remove(name)
        for row in cache[name]:
            if "organisation_id" in row and row["organisation_id"] != organisation_id:
                raise OrganisationExportError(f"Cross-organisation row selected from {name}")
        return cache[name]

    for name in metadata.tables:
        rows(name)
    return {name: cache[name] for name in metadata.tables if inventory[name].owner.kind == "organisation"}


def _bundle_from_rows(organisation_id: str, rows: Mapping[str, list[dict[str, Any]]], files=()) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for name in sorted(rows):
        encoded = [{key: _json_value(value) for key, value in row.items()} for row in rows[name]]
        encoded.sort(key=_canonical)
        tables[name] = {"rows": encoded, "count": len(encoded), "sha256": _digest(encoded)}
    declared_files = _file_parts(files, organisation_id=organisation_id)
    content = {"organisation_id": organisation_id, "tables": tables, "files": declared_files}
    return {
        "format": EXPORT_FORMAT,
        "organisation_id": organisation_id,
        "created_at": clock_now().isoformat(),
        "tables": tables,
        "files": declared_files,
        "content_sha256": _digest(content),
    }


def export_organisation_bundle(db, organisation_id: str, *, metadata: MetaData | None = None,
                              inventory: Mapping[str, tenancy.Table] | None = None,
                              actor=None, reason: str = "Organisation export", correlation_id: str | None = None,
                              files=()) -> dict[str, Any]:
    """Build one canonical organisation bundle from an authorised transaction."""
    metadata = metadata or m.Base.metadata
    inventory = inventory or tenancy.TABLES
    _scope(metadata, inventory)
    rows = _owned_rows(db, metadata, inventory, organisation_id)
    if not rows.get("organisations"):
        raise OrganisationExportError("Organisation not found")
    bundle = _bundle_from_rows(organisation_id, rows, files)
    if actor is not None:
        _audit(db, actor, "organisation.export", organisation_id, bundle, reason, correlation_id)
    return bundle


def export_organisation(db, organisation_id: str, **kwargs) -> bytes:
    """Return the canonical bytes for one organisation's bundle."""
    return _canonical(export_organisation_bundle(db, organisation_id, **kwargs)) + b"\n"


def _load_bundle(payload: bytes | bytearray | str | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(payload, Mapping):
        bundle = dict(payload)
    else:
        try:
            bundle = json.loads(payload.decode("utf-8") if isinstance(payload, (bytes, bytearray)) else payload)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
            raise OrganisationExportError("Invalid organisation export JSON") from exc
    if bundle.get("format") != EXPORT_FORMAT or not isinstance(bundle.get("organisation_id"), str):
        raise OrganisationExportError("Unsupported organisation export format")
    tables = bundle.get("tables")
    if not isinstance(tables, dict) or not isinstance(bundle.get("files"), list):
        raise OrganisationExportError("Organisation export is missing its table or file inventory")
    for name, part in tables.items():
        if (not isinstance(name, str) or not isinstance(part, dict) or not isinstance(part.get("rows"), list)
                or not all(isinstance(row, dict) for row in part["rows"])):
            raise OrganisationExportError("Organisation export has an invalid table section")
        if part.get("count") != len(part["rows"]) or part.get("sha256") != _digest(part["rows"]):
            raise OrganisationExportError(f"Checksum mismatch for exported table {name}")
    _validate_files(bundle["files"], bundle["organisation_id"])
    content = {"organisation_id": bundle["organisation_id"], "tables": tables, "files": bundle["files"]}
    if bundle.get("content_sha256") != _digest(content):
        raise OrganisationExportError("Organisation export content checksum mismatch")
    return bundle


def _bundle_rows(bundle: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
    return {name: [{key: _from_json_value(value) for key, value in row.items()}
                   for row in part["rows"]] for name, part in bundle["tables"].items()}


def _validate_bundle_ownership(bundle: Mapping[str, Any], metadata: MetaData,
                               inventory: Mapping[str, tenancy.Table]) -> None:
    """Reject validly-checksummed rows that point outside the exported tenant."""
    source_id = bundle["organisation_id"]
    try:
        rows_by_table = _bundle_rows(bundle)
    except (TypeError, ValueError, UnicodeError) as exc:
        raise OrganisationExportError("Organisation export contains an invalid encoded value") from exc
    primary_values = {
        name: {row[next(iter(metadata.tables[name].primary_key)).name] for row in rows}
        for name, rows in rows_by_table.items() if rows and metadata.tables[name].primary_key
    }
    for name, rows in rows_by_table.items():
        declaration = inventory[name].owner
        if declaration.scope:
            column = "id" if name == "organisations" and declaration.scope == "id" else declaration.scope
            if any(row.get(column) != source_id for row in rows):
                raise OrganisationExportError(f"Export row in {name} is outside its organisation scope")
            continue
        paths = declaration.parents
        for row in rows:
            if not any(row.get(column) in primary_values.get(parent, set()) for column, parent in paths):
                raise OrganisationExportError(f"Export row in {name} has no in-bundle organisation parent")
            if "organisation_id" in row and row["organisation_id"] != source_id:
                raise OrganisationExportError(f"Export row in {name} is outside its organisation scope")


def _hold_restore_revisions(db, organisation_id: str) -> None:
    """Restoring a captured snapshot must not make it stale during its insert flush."""
    info = getattr(db, "info", None)
    if info is None:
        return
    state = info.setdefault("_snapshot_input_revisions", {
        "general": set(), "availability": set(), "savepoints": {}, "organisations": {},
    })
    state.setdefault("general", set()).add(organisation_id)
    state.setdefault("availability", set()).add(organisation_id)


def _content_digest(bundle: Mapping[str, Any], *, replace_from: str | None = None,
                    replace_to: str | None = None) -> str:
    tables = deepcopy(bundle["tables"])
    if replace_from is not None:
        for name, part in tables.items():
            for row in part["rows"]:
                if name == "organisations" and row.get("id") == replace_from:
                    row["id"] = replace_to
                if row.get("organisation_id") == replace_from:
                    row["organisation_id"] = replace_to
            part["sha256"] = _digest(part["rows"])
        files = []
        prefix = f"{replace_from}/"
        replacement = f"{replace_to}/"
        for item in bundle["files"]:
            files.append({**item, "path": replacement + item["path"][len(prefix):]
                          if item["path"].startswith(prefix) else item["path"]})
    else:
        files = bundle["files"]
    return _digest({"organisation_id": replace_to or bundle["organisation_id"], "tables": tables,
                    "files": files})


def _organisation_foreign_keys(metadata: MetaData, inventory: Mapping[str, tenancy.Table], name: str):
    table = metadata.tables[name]
    for constraint in table.foreign_key_constraints:
        elements = tuple(constraint.elements)
        if not elements:
            continue
        parent = elements[0].column.table.name
        if parent in inventory and inventory[parent].owner.kind == "organisation":
            yield parent, tuple(element.parent.name for element in elements), tuple(element.column.name for element in elements)


def _column_values(table: Table, row: Mapping[str, Any]) -> dict[str, Any]:
    """Translate database-column names in a bundle to SQLAlchemy column keys."""
    values = {}
    for column in table.c:
        if column.name in row:
            values[column.key] = row[column.name]
        elif column.key in row:
            values[column.key] = row[column.key]
    return values


def _validate_foreign_keys(db, bundle: Mapping[str, Any], metadata: MetaData,
                           inventory: Mapping[str, tenancy.Table]) -> None:
    rows_by_table = _bundle_rows(bundle)
    for name, rows in rows_by_table.items():
        table = metadata.tables[name]
        for parent, local_names, parent_names in _organisation_foreign_keys(metadata, inventory, name):
            parent_table = metadata.tables[parent]
            parent_keys = {tuple(row[column] for column in parent_names) for row in rows_by_table[parent]}
            for row in rows:
                values = tuple(row.get(column) for column in local_names)
                if any(value is None for value in values):
                    continue
                if values not in parent_keys:
                    raise OrganisationExportError(f"Export row in {name} references an organisation row outside the bundle")

        # Platform-owned parents must already exist in the target. The bundle is
        # intentionally tenant data only and must never invent platform rows.
        for constraint in table.foreign_key_constraints:
            elements = tuple(constraint.elements)
            if not elements:
                continue
            parent = elements[0].column.table.name
            if parent not in inventory or inventory[parent].owner.kind != "platform":
                continue
            parent_table = elements[0].column.table
            for row in rows:
                values = tuple(row.get(element.parent.name) for element in elements)
                if any(value is None for value in values):
                    continue
                predicate = and_(*[column == value for column, value in zip(parent_table.primary_key, values)])
                primary_key = next(iter(parent_table.primary_key), None)
                if primary_key is None:
                    raise OrganisationExportError(f"Platform parent {parent} has no primary key")
                if db.scalar(select(primary_key).where(predicate).limit(1)) is None:
                    raise OrganisationExportError(f"Restore target is missing platform parent for {name}")


def _insert_rows(db, bundle: Mapping[str, Any], target_id: str, metadata: MetaData,
                 inventory: Mapping[str, tenancy.Table]) -> dict[str, int]:
    source_id = bundle["organisation_id"]
    pending = {name: [{key: _from_json_value(value) for key, value in row.items()}
                      for row in bundle["tables"][name]["rows"]] for name in bundle["tables"]}
    inserted_rows: dict[str, list[dict[str, Any]]] = {name: [] for name in pending}
    deferred: list[tuple[Table, dict[str, Any], dict[str, Any]]] = []
    counts = dict.fromkeys(pending, 0)

    def remap(row, name):
        row = dict(row)
        if name == "organisations" and row.get("id") == source_id:
            row["id"] = target_id
        if row.get("organisation_id") == source_id:
            row["organisation_id"] = target_id
        return row

    # A nullable FK is normally a dependency, even when the database permits
    # NULL.  Inserting it as NULL and repairing it later would mutate
    # append-only evidence rows and can trip immutable-history triggers.  The
    # handful of known schema cycles have an explicitly mutable break point.
    safe_cycle_columns = {
        "departments": {"operating_calendar_id", "swap_review_route_id"},
        "workspaces": {"access_version_id", "base_publication_id", "context_draft_id", "replaces_publication_id"},
    }
    deferred_workspace_status: list[tuple[Table, dict[str, Any], str]] = []

    while pending:
        progressed = False
        for name in list(pending):
            table = metadata.tables[name]
            remaining = []
            for original in pending[name]:
                row = remap(original, name)
                missing = []
                for parent, local_names, parent_names in _organisation_foreign_keys(metadata, inventory, name):
                    values = tuple(row.get(column) for column in local_names)
                    if any(value is None for value in values):
                        continue
                    parent_rows = inserted_rows.get(parent, ())
                    if not any(tuple(parent_row.get(column) for column in parent_names) == values
                               for parent_row in parent_rows):
                        missing.append(local_names)
                if missing:
                    # Wait for a parent whenever possible.  Only break a
                    # confirmed cycle at an explicitly mutable nullable FK.
                    can_break_cycle = all(
                        table.c[column].nullable and column in safe_cycle_columns.get(name, set())
                        for group in missing for column in group
                    )
                    if not can_break_cycle:
                        remaining.append(original)
                        continue
                    saved = dict(row)
                    for group in missing:
                        for column in group:
                            row[column] = None
                    deferred.append((table, row, saved))
                if name == "workspaces" and row.get("status") in {"published", "superseded"}:
                    # Published duties are immutable.  Load the workspace as a
                    # draft, insert its shifts and evidence, then transition to
                    # the captured lifecycle state through the normal guarded
                    # UPDATE path.
                    saved_status = row["status"]
                    row["status"] = "draft"
                    deferred_workspace_status.append((table, row, saved_status))
                db.execute(table.insert().values(_column_values(table, row)))
                inserted_rows[name].append(row)
                counts[name] += 1
                progressed = True
            if remaining:
                pending[name] = remaining
            else:
                del pending[name]
        if not progressed:
            raise OrganisationExportError("Organisation restore has an unresolvable foreign-key cycle")

    for table, inserted, original in deferred:
        values = _column_values(table, original)
        pk = {column.name: inserted[column.name] for column in table.primary_key}
        db.execute(table.update().where(and_(*[table.c[key] == value for key, value in pk.items()])).values(values))
    for table, inserted, status in deferred_workspace_status:
        pk = {column.name: inserted[column.name] for column in table.primary_key}
        db.execute(table.update().where(and_(*[table.c[key] == value for key, value in pk.items()])).values(status=status))
    return counts


def _audit(db, actor, action: str, organisation_id: str, bundle: Mapping[str, Any], reason: str,
           correlation_id: str | None) -> None:
    if getattr(actor, "organisation_id", None) != organisation_id and not actor.permits("operator"):
        raise OrganisationExportError("Audit actor is outside the exported organisation")
    from .audit_log import record_event
    counts = {name: part["count"] for name, part in bundle["tables"].items()}
    # Keep the public audit contract unchanged while the future export command
    # surface is still below HTTP. The detail records the exact operation.
    record_event(db, actor, "schedule.export", reason=reason, target_id=organisation_id, target_label="Organisation",
                 correlation_id=correlation_id,
                 detail={"operation": action, "content_sha256": bundle["content_sha256"], "table_counts": counts})


def _target_is_empty(db, metadata: MetaData, inventory: Mapping[str, tenancy.Table], organisation_id: str) -> None:
    for name, declaration in inventory.items():
        if declaration.owner.kind != "organisation":
            continue
        table = metadata.tables[name]
        if declaration.owner.scope:
            column = "id" if name == "organisations" and declaration.owner.scope == "id" else declaration.owner.scope
            if db.scalar(select(table.c[column]).where(table.c[column] == organisation_id).limit(1)) is not None:
                raise OrganisationExportError("Restore target already contains organisation data")


def restore_organisation(db, payload: bytes | bytearray | str | Mapping[str, Any], *, target_organisation_id: str | None = None,
                         metadata: MetaData | None = None, inventory: Mapping[str, tenancy.Table] | None = None,
                         actor=None, reason: str = "Organisation restore", correlation_id: str | None = None,
                         file_writer=None) -> dict[str, Any]:
    """Restore a validated bundle into an empty organisation slot in ``db``.

    The surrounding transaction owns commit or rollback.  Existing rows are
    never updated or deleted, and any foreign-key failure aborts the operation.
    """
    metadata = metadata or m.Base.metadata
    inventory = inventory or tenancy.TABLES
    _scope(metadata, inventory)
    bundle = _load_bundle(payload)
    source_id = bundle["organisation_id"]
    target_id = target_organisation_id or source_id
    _target_is_empty(db, metadata, inventory, target_id)
    unknown = sorted(set(bundle["tables"]) - {name for name, item in inventory.items() if item.owner.kind == "organisation"})
    missing = sorted({name for name, item in inventory.items() if item.owner.kind == "organisation"} - set(bundle["tables"]))
    if unknown or missing:
        raise OrganisationExportError(f"Export ownership inventory mismatch: missing={missing}, unknown={unknown}")
    _validate_bundle_ownership(bundle, metadata, inventory)
    _validate_foreign_keys(db, bundle, metadata, inventory)
    if bundle["files"] and file_writer is None:
        raise OrganisationExportError("Restore requires an organisation-scoped file writer")
    source_prefix = f"{source_id}/"
    target_prefix = f"{target_id}/"
    written_files = [{"path": target_prefix + item["path"][len(source_prefix):]
                               if item["path"].startswith(source_prefix) else item["path"],
                      "content": _from_json_value(item["content"])} for item in bundle["files"]]

    try:
        _hold_restore_revisions(db, target_id)
        counts = _insert_rows(db, bundle, target_id, metadata, inventory)
        if hasattr(db, "flush"):
            db.flush()
    except (IntegrityError, KeyError, TypeError, ValueError) as exc:
        raise OrganisationExportError("Organisation restore failed; transaction must be rolled back") from exc

    result = {"organisation_id": target_id, "source_content_sha256": bundle["content_sha256"], "table_counts": counts}
    readback = export_organisation_bundle(db, target_id, metadata=metadata, inventory=inventory, files=written_files)
    readback_digest = (_content_digest(readback, replace_from=target_id, replace_to=source_id)
                       if target_id != source_id else readback["content_sha256"])
    if readback_digest != bundle["content_sha256"]:
        raise OrganisationExportError("Organisation restore readback checksum mismatch")
    try:
        for item in written_files:
            file_writer(item["path"], item["content"])
    except Exception as exc:
        raise OrganisationExportError("Organisation file restore failed; transaction must be rolled back") from exc
    result["readback_content_sha256"] = readback_digest
    if actor is not None:
        _audit(db, actor, "organisation.restore", target_id, bundle, reason, correlation_id)
    return result


def create_export_artifact(db, actor, settings, *, expires_in=timedelta(days=7), files=(), reason="Organisation export",
                           correlation_id=None):
    """Create an encrypted, expiring artifact in the command receipt's durable result."""
    from apps.api.auth import require_role
    require_role(actor, "admin", "operator")
    if not isinstance(expires_in, timedelta) or not timedelta(minutes=5) <= expires_in <= timedelta(days=30):
        raise OrganisationExportError("Export expiry must be between five minutes and thirty days")
    bundle = export_organisation_bundle(db, actor.organisation_id, actor=actor, reason=reason,
                                        correlation_id=correlation_id, files=files)
    artifact_id = str(uuid4())
    created = clock_now()
    expires = created + expires_in
    artifact = {"artifact_id": artifact_id, "organisation_id": actor.organisation_id,
                "created_at": created.isoformat(), "expires_at": expires.isoformat(),
                "content_sha256": bundle["content_sha256"]}
    sealed = {"format": EXPORT_FORMAT, **artifact, "bundle": bundle}
    from apps.api.data_crypto import encrypt_secret
    # The artifact id is the stable lookup key.  Organisation identity is
    # authenticated inside the sealed metadata, so caller tenancy never
    # becomes part of the decryption context for an operator restore.
    context = f"organisation-export:{artifact_id}"
    artifact["envelope"] = encrypt_secret(_canonical(sealed).decode("utf-8"), context, settings)
    return artifact


def open_export_artifact(db, actor, settings, artifact, *, correlation_id=None):
    """Decrypt and audit an artifact access, refusing expiry or organisation mismatch."""
    from apps.api.auth import require_role
    require_role(actor, "admin", "operator")
    if not isinstance(artifact, Mapping) or (artifact.get("organisation_id") != actor.organisation_id
                                             and not actor.permits("operator")):
        raise OrganisationExportError("Export artifact belongs to another organisation")
    try:
        expires = datetime.fromisoformat(artifact["expires_at"])
        if expires <= clock_now():
            raise OrganisationExportError("Export artifact has expired")
        from apps.api.data_crypto import decrypt_secret
        context = f"organisation-export:{artifact['artifact_id']}"
        sealed = json.loads(decrypt_secret(artifact["envelope"], context, settings))
        if (not isinstance(sealed, dict) or sealed.get("format") != EXPORT_FORMAT
                or any(sealed.get(key) != artifact.get(key) for key in _ARTIFACT_METADATA)):
            raise OrganisationExportError("Export artifact metadata mismatch")
        bundle = _load_bundle(sealed.get("bundle"))
    except (KeyError, TypeError, ValueError, RuntimeError) as exc:
        if isinstance(exc, OrganisationExportError):
            raise
        raise OrganisationExportError("Export artifact cannot be opened") from exc
    if bundle["content_sha256"] != artifact.get("content_sha256"):
        raise OrganisationExportError("Export artifact checksum mismatch")
    _audit(db, actor, "organisation.export.access", bundle["organisation_id"], bundle,
           "Organisation export accessed", correlation_id)
    return bundle


def export_person_data(db, actor, person_id, *, metadata: MetaData | None = None):
    """Return a self-service DSAR snapshot limited to one person and organisation."""
    metadata = metadata or m.Base.metadata
    person = db.scalar(select(m.Person).where(m.Person.id == person_id, m.Person.organisation_id == actor.organisation_id))
    if person is None or (actor.person_id != person_id and not actor.permits("admin", "operator")):
        raise OrganisationExportError("Person data is unavailable")
    identity_ids = set(db.scalars(select(m.Identity.id).where(m.Identity.person_id == person_id)))
    selected = {}
    for name, table in metadata.tables.items():
        columns = {column.name for column in table.c}
        predicates = []
        if "person_id" in columns:
            predicates.append(table.c.person_id == person_id)
        if identity_ids and "identity_id" in columns:
            predicates.append(table.c.identity_id.in_(identity_ids))
        if name == "people":
            predicates.append(table.c.id == person_id)
        if predicates:
            selected[name] = _table_rows(db, table, or_(*predicates))
    secret_words = ("password", "token", "ciphertext", "private_key", "client_secret", "refresh_secret")
    def safe(row):
        return {key: _json_value(value) for key, value in row.items()
                if not any(word in key.casefold() for word in secret_words)}
    payload = {"format": 1, "organisation_id": actor.organisation_id, "person_id": person_id,
               "tables": {name: [safe(row) for row in rows] for name, rows in sorted(selected.items())}}
    payload["content_sha256"] = _digest(payload)
    return payload


def verify_person_erasure(db, actor, person_id):
    """Verify the existing leaver anonymisation contract without exposing old values."""
    person = db.scalar(select(m.Person).where(m.Person.id == person_id, m.Person.organisation_id == actor.organisation_id))
    if person is None:
        raise OrganisationExportError("Person data is unavailable")
    from .leavers import ANONYMISED_FIELDS
    if any(getattr(person, field) for field in ANONYMISED_FIELDS):
        raise OrganisationExportError("Person erasure is incomplete")
    identity_ids = list(db.scalars(select(m.Identity.id).where(m.Identity.person_id == person_id)))
    identities = db.scalars(select(m.Identity).where(m.Identity.id.in_(identity_ids))) if identity_ids else ()
    if any(not identity.disabled or not identity.display_name.startswith("Former staff member")
           for identity in identities):
        raise OrganisationExportError("Person erasure is incomplete")
    accounts = db.scalars(select(m.Account).where(m.Account.identity_id.in_(identity_ids))) if identity_ids else ()
    if any(account.email for account in accounts):
        raise OrganisationExportError("Person erasure is incomplete")
    contacts = db.scalars(select(m.PersonContact).where(m.PersonContact.person_id == person_id))
    if any(contact.value or contact.visibility_override is not None for contact in contacts):
        raise OrganisationExportError("Person erasure is incomplete")
    return {"person_id": person_id, "verified": True, "organisation_id": actor.organisation_id}


def resolve_person_legal_hold(db, actor, person_id):
    """Read the server-managed legal-hold state for one person, failing closed on uncertainty.

    The command payload is untrusted and is deliberately not consulted.  A missing row, a null state, a schema
    mismatch, or an unavailable database read all mean that erasure cannot be proven safe.
    """
    try:
        state = m.Person.legal_hold
        return db.scalar(select(state).where(
            m.Person.id == person_id,
            m.Person.organisation_id == actor.organisation_id,
        ).with_for_update())
    except (AttributeError, SQLAlchemyError, RuntimeError, TypeError, ValueError):
        return None


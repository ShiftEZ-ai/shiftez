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
from datetime import date, datetime, time
from decimal import Decimal
import hashlib
import json
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import false, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.sql.schema import MetaData, Table

from apps.api import models as m
from packages.contracts import tenancy


EXPORT_FORMAT = 1
_BYTES = "bytes"
_DATE = "date"
_DATETIME = "datetime"
_DECIMAL = "decimal"
_TIME = "time"
_UUID = "uuid"


class OrganisationExportError(ValueError):
    """The bundle or its requested target is unsafe to export or restore."""


def _json_value(value: Any) -> Any:
    if isinstance(value, bytes):
        return {_BYTES: base64.b64encode(value).decode("ascii")}
    if isinstance(value, datetime):
        return {_DATETIME: value.isoformat()}
    if isinstance(value, date):
        return {_DATE: value.isoformat()}
    if isinstance(value, time):
        return {_TIME: value.isoformat()}
    if isinstance(value, Decimal):
        return {_DECIMAL: str(value)}
    if isinstance(value, UUID):
        return {_UUID: str(value)}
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
    if set(value) == {_BYTES}:
        return base64.b64decode(value[_BYTES], validate=True)
    if set(value) == {_DATE}:
        return date.fromisoformat(value[_DATE])
    if set(value) == {_DATETIME}:
        return datetime.fromisoformat(value[_DATETIME])
    if set(value) == {_DECIMAL}:
        return Decimal(value[_DECIMAL])
    if set(value) == {_TIME}:
        return time.fromisoformat(value[_TIME])
    if set(value) == {_UUID}:
        return UUID(value[_UUID])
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
                parent_values = [row[parent_key.name] for row in rows(parent)]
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


def _bundle_from_rows(organisation_id: str, rows: Mapping[str, list[dict[str, Any]]]) -> dict[str, Any]:
    tables: dict[str, Any] = {}
    for name in sorted(rows):
        encoded = [{key: _json_value(value) for key, value in row.items()} for row in rows[name]]
        encoded.sort(key=_canonical)
        tables[name] = {"rows": encoded, "count": len(encoded), "sha256": _digest(encoded)}
    content = {"organisation_id": organisation_id, "tables": tables, "files": []}
    return {
        "format": EXPORT_FORMAT,
        "organisation_id": organisation_id,
        "created_at": datetime.now().astimezone().isoformat(),
        "tables": tables,
        "files": [],
        "content_sha256": _digest(content),
    }


def export_organisation_bundle(db, organisation_id: str, *, metadata: MetaData | None = None,
                              inventory: Mapping[str, tenancy.Table] | None = None,
                              actor=None, reason: str = "Organisation export", correlation_id: str | None = None) -> dict[str, Any]:
    """Build one canonical organisation bundle from an authorised transaction."""
    metadata = metadata or m.Base.metadata
    inventory = inventory or tenancy.TABLES
    _scope(metadata, inventory)
    rows = _owned_rows(db, metadata, inventory, organisation_id)
    if not rows.get("organisations"):
        raise OrganisationExportError("Organisation not found")
    bundle = _bundle_from_rows(organisation_id, rows)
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
        if not isinstance(name, str) or not isinstance(part, dict) or not isinstance(part.get("rows"), list):
            raise OrganisationExportError("Organisation export has an invalid table section")
        if part.get("count") != len(part["rows"]) or part.get("sha256") != _digest(part["rows"]):
            raise OrganisationExportError(f"Checksum mismatch for exported table {name}")
    content = {"organisation_id": bundle["organisation_id"], "tables": tables, "files": bundle["files"]}
    if bundle.get("content_sha256") != _digest(content):
        raise OrganisationExportError("Organisation export content checksum mismatch")
    return bundle


def _audit(db, actor, action: str, organisation_id: str, bundle: Mapping[str, Any], reason: str,
           correlation_id: str | None) -> None:
    if getattr(actor, "organisation_id", None) != organisation_id:
        raise OrganisationExportError("Audit actor is outside the exported organisation")
    from .audit_log import record_event
    counts = {name: part["count"] for name, part in bundle["tables"].items()}
    record_event(db, actor, action, reason=reason, target_id=organisation_id, target_label="Organisation",
                 correlation_id=correlation_id, detail={"content_sha256": bundle["content_sha256"], "table_counts": counts})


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
                         actor=None, reason: str = "Organisation restore", correlation_id: str | None = None) -> dict[str, Any]:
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

    by_name = {table.name: table for table in metadata.sorted_tables}
    ordered = [name for name in by_name if name in bundle["tables"]]
    ordered.extend(name for name in sorted(bundle["tables"]) if name not in ordered)
    counts: dict[str, int] = {}
    try:
        for name in ordered:
            table = metadata.tables[name]
            rows = []
            for encoded in bundle["tables"][name]["rows"]:
                row = {key: _from_json_value(value) for key, value in encoded.items()}
                if name == "organisations" and row.get("id") == source_id:
                    row["id"] = target_id
                if "organisation_id" in row and row["organisation_id"] == source_id:
                    row["organisation_id"] = target_id
                rows.append(row)
            if rows:
                db.execute(table.insert(), rows)
            counts[name] = len(rows)
        db.flush()
    except (IntegrityError, KeyError, TypeError, ValueError) as exc:
        raise OrganisationExportError("Organisation restore failed; transaction must be rolled back") from exc

    result = {"organisation_id": target_id, "source_content_sha256": bundle["content_sha256"], "table_counts": counts}
    if target_id == source_id:
        readback = export_organisation_bundle(db, target_id, metadata=metadata, inventory=inventory)
        if readback["content_sha256"] != bundle["content_sha256"]:
            raise OrganisationExportError("Organisation restore readback checksum mismatch")
        result["readback_content_sha256"] = readback["content_sha256"]
    if actor is not None:
        _audit(db, actor, "organisation.restore", target_id, bundle, reason, correlation_id)
    return result


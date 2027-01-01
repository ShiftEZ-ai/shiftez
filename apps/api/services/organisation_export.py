"""Internal, authenticated organisation recovery. Use a fresh transaction per call.

The caller supplies a consistent snapshot, platform prerequisites and declared file
bytes. Publish the returned staged files only after the target transaction commits.
Never put artifacts, plaintext or staged files in a command receipt or a log.
"""
import base64
import hashlib
import json
import re
import uuid
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from datetime import date, datetime, timedelta

from pydantic.alias_generators import to_snake
from sqlalchemy import JSON, Date, DateTime, Integer, LargeBinary, bindparam, inspect, literal, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation, ensure_savepoint_parent, require_organisation_id
from apps.api.errors import require
from packages.contracts import tenancy
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE, RELATIVE_TOKEN_CATALOGUE, ROLE_GRANT_PERMISSIONS, SYSTEM_ROLES
from packages.domain.input_manifest import digest as manifest_digest
from packages.domain.time import now

from .audit_log import record_event, secret_field

EXPORT_FORMAT = 1
# The authenticated envelope version distinguishes redacted rows from genuine
# pre-hold rows, even for a legacy reader which has never seen the hold column.
_REDACTED_PEOPLE_FORMAT = 2
_canonical = json.JSONEncoder(sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode

# Keep empty inventory entries for credentials, deliveries and receipts (which may contain older exports).
_NON_PORTABLE = {
    "account_links", "agent_calls", "agent_grants", "agent_tokens", "billing_checkouts",
    "bulk_jobs", "bulk_staged", "calendar_feeds", "command_receipts", "email_deliveries",
    "integration_credentials", "mailbox_connections", "mailbox_oauth_flows", "monitor_integrations",
    "organisation_closures",
    "push_installations", "push_enrollments", "push_subscription_versions", "push_deliveries",
    "push_attempts", "push_transport_leases", "support_grants",
}
_DISCONNECTED = {
    "ai_provider_profiles": {"key_ciphertext": None, "key_saved_at": None, "enabled": False},
    "score_check_extraction_jobs": {"claim_token": None, "lease_expires_at": None},
    # Even without an outbox item an enabled schedule can advance billing state.
    "subscription_dunning_schedules": {"enabled": False},
}
_DELIVERY_HISTORY = {
    "outbox": {"sent", "available_in_app", "superseded"},
    "subscription_dunning_outbox": {"sent", "superseded"},
}
_SUPPORT_ATTRIBUTION = ("support_grant_id", "impersonator_id")


class OrganisationExportError(ValueError):
    """Unsafe archive, ownership or destination."""


def _non_portable_tables():
    # Follow ownership, not foreign keys. A second independent path to a tenant
    # means this could be durable evidence and must still be checked.
    sessions = {"sessions"}
    while children := {
        name for name, item in tenancy.TABLES.items()
        if name not in sessions and not item.owner.scope and item.owner.parents
        and all(parent in sessions for _, parent in item.owner.parents)
    }:
        sessions.update(children)
    return _NON_PORTABLE | sessions


def _restricted_action(action):
    # The actor can be the revoker, and even consistent owner IDs cannot prove
    # a pruned session was not delegated. Sign-in does not open support access.
    return isinstance(action, str) and (
        action.startswith("support.") or action in ("auth.sign_out", "auth.session_revoke", "session.revoke")
    )


def restricted_export_evidence(name: str, row: Mapping[str, object]) -> bool:
    """Classify the original row before removing private fields or projecting JSON.

    This supplements whole-table exclusions. It cannot grant permission to
    transfer credentials, sessions, receipts or their dependent rows.
    """
    if name in ("support_grants", "support_audit_events"):
        return True
    if any(row.get(key) is not None for key in _SUPPORT_ATTRIBUTION):
        return True
    if name == "definition_history":
        return row.get("kind") == "session"
    if name == "command_receipts":
        return _restricted_action(row.get("command_kind"))
    if name != "audit_events":
        return False
    if any(key not in row for key in _SUPPORT_ATTRIBUTION):
        # A projected event has already lost the evidence needed for this decision.
        return True
    detail = row.get("detail")
    return (
        _restricted_action(row.get("action")) or row.get("target_type") == "support"
        or isinstance(detail, Mapping) and (
            detail.get("error_code") == "SUPPORT_READ_ONLY" or _restricted_action(detail.get("command_kind"))
        )
    )


def _require_portable_evidence(name, row):
    # Recovery must preserve immutable history exactly or refuse the archive.
    if restricted_export_evidence(name, row):
        raise OrganisationExportError(f"Non-portable data in {name}")


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _encode(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    return value.isoformat() if isinstance(value, date) else value


def _decode(column, value):
    # A JSON field must round-trip literally, even when it looks like a type tag.
    if value is not None:
        if isinstance(column.type, LargeBinary):
            return base64.b64decode(value, validate=True)
        if isinstance(column.type, (DateTime, Date)):
            return column.type.python_type.fromisoformat(value)
    return value


def _files(organisation_id, files):
    require_organisation_id(organisation_id)
    parts = {}
    for path, raw in files:
        if (not isinstance(path, str) or not path.startswith(f"{organisation_id}/")
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or "\\" in path or ":" in path or "\x00" in path or path in parts or not isinstance(raw, bytes)):
            raise OrganisationExportError("Invalid or duplicate organisation file")
        parts[path] = {"sha256": hashlib.sha256(raw).hexdigest(), "content": _encode(raw)}
    return parts


def _disconnect(name, row):
    if name == "role_bindings" and ROLE_GRANT_PERMISSIONS[row["role"]] == "access.system_roles":
        return {**row, "revoked": True}
    # Announcements and notifications reference the outbox even after a send
    # has been cancelled. Keep the key, never a resumable delivery or payload.
    if name in _DELIVERY_HISTORY and row["state"] not in _DELIVERY_HISTORY[name]:
        return {**row, "state": "superseded", "payload": {}, "last_error": None}
    if name == "departments" and any(row["email_settings"].get(k) for k in ("smtp_enabled", "m365_enabled")):
        return {**row, "email_settings": {**row["email_settings"], "smtp_enabled": False, "m365_enabled": False}}
    if name == "score_check_extraction_jobs" and row["state"] in {"queued", "running"}:
        return {**row, "state": "cancelled"}
    if name == "jobs":
        from .jobs import _FILL_OPTIONS_CONSUMERS
        if _FILL_OPTIONS_CONSUMERS in (snapshot := row["input_snapshot"]):
            row = {**row, "input_snapshot": {k: v for k, v in snapshot.items() if k != _FILL_OPTIONS_CONSUMERS}}
        if row["status"] in {"queued", "running"}:
            return {**row, "status": "cancelled", "worker_id": None, "heartbeat_at": None}
    return row


_TOKEN_COUNTS = {"input_tokens", "output_tokens", "max_tokens"}
_RELATIVE_TOKENS = frozenset(row["token"] for row in RELATIVE_TOKEN_CATALOGUE)


def sensitive_export_field(key):
    # Include acronym boundaries (APIKey) and aliases beyond the audit writer's vocabulary.
    name = key if key.islower() and "-" not in key else to_snake(key)
    name = name.replace(".", "_").replace(" ", "_")
    return (secret_field(name) or "legalhold" in name.replace("_", "")
            or name.startswith("encrypted_") or name.endswith(("_ciphertext", "_encrypted"))
            or not {"secret", "token", "password"}.isdisjoint(name.split("_"))
            or name in {"recovery_hashes", "csrf_hash", "one_time_link", "admin_invite_link"})


def _inventory():
    tables = m.Base.metadata.tables
    if tables.keys() != tenancy.TABLES.keys():
        raise OrganisationExportError("Ownership inventory does not match storage")
    owned = {name: tables[name] for name, item in tenancy.TABLES.items() if item.owner.kind == "organisation"}
    excluded = _non_portable_tables()
    for name, table in owned.items():
        if name in excluded:
            continue
        secrets = set(getattr(tenancy.TABLES[name], "secret_columns", ()))
        secrets.update(c.name for c in table.c if sensitive_export_field(c.name)
                       and not (c.name in _TOKEN_COUNTS and isinstance(c.type, Integer)))
        if not secrets:
            continue
        projected = {c.name for c in _archive_columns(table)}
        reset = _DISCONNECTED.get(name, {})
        for key in secrets:
            if key not in table.c or (key in projected and (key not in reset or reset[key] is not None)):
                raise OrganisationExportError(f"Unhandled credential column {name}.{key}")
    return owned


def _archive_columns(table):
    # A hold is neither portable nor visible to the administrator opening the archive.
    return [c for c in table.c if not (table.name == "people" and c.name == "legal_hold")]


def _verify_people_schema(db, table):
    # During a rolling upgrade an older model may omit a live hold column.
    # Empty or partial reflection cannot establish a pre-hold schema.
    try:
        names = [c["name"] for c in inspect(db.connection()).get_columns(table.name)]
    except (SQLAlchemyError, NotImplementedError, KeyError, TypeError) as exc:
        raise OrganisationExportError("Cannot inspect people schema") from exc
    if len(names) != len(table.c) or set(names) != {c.name for c in table.c}:
        raise OrganisationExportError("Inconsistent people schema requires independent legal hold verification")


def _fingerprint(value):
    return isinstance(value, str) and re.fullmatch("[0-9a-f]{64}", value) is not None


def _safe_evidence(parent, record, key, value):
    # Preserve typed counters, audit flags, relative operands and scheduling fingerprints.
    if key in _TOKEN_COUNTS:
        return value is None or (type(value) is int and value >= 0)
    if key == "client_secret_changed":
        return type(value) is bool
    if key == "overlap_conflict_token" and isinstance(record.get("overlap_conflicts"), list):
        return _fingerprint(value)
    if parent == "provenance" and key == "input_manifest_tokens":
        return isinstance(value, list) and all(_fingerprint(item) for item in value)
    if key == "token" and record.get("kind") == "relative":
        return isinstance(value, str) and value in _RELATIVE_TOKENS
    if parent == "input_manifest" and key in {"token", "review_token"}:
        components = record.get("components")
        return (isinstance(components, dict) and type(record.get("format")) is int
                and record.get("token") == manifest_digest({"format": record["format"], **components})
                and _fingerprint(value))
    return False


def sensitive_export_entry(parent, record, key):
    """Whether to deny this entry. Pass the containing object's key, or None at the root."""
    # Audit changes store the field's name beside its values instead of as their key.
    if key in ("before", "after") and isinstance(record.get("field"), str):
        field = record["field"]
    else:
        field = key
    if field in _SUPPORT_ATTRIBUTION and record[key] is not None:
        return True
    return not isinstance(field, str) or (sensitive_export_field(field) and not _safe_evidence(parent, record, field, record[key]))


def _portable_json(value, parent=None):
    if isinstance(value, dict):
        return all(not sensitive_export_entry(parent, value, k) and _portable_json(v, k) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_portable_json(item) for item in value)
    return True


def _portable_value(column, value):
    if isinstance(column.type, JSON):
        return _portable_json(value)
    if value is None:
        return column.nullable
    expected = str if isinstance(column.type, (LargeBinary, DateTime, Date)) else column.type.python_type
    return type(value) is expected


def _scope(tables, name, organisation_id):
    owner = tenancy.TABLES[name].owner
    table = tables[name]
    if owner.scope:
        return table.c[owner.scope] == organisation_id
    # The inventory defines each parent link against its parent's id. Subqueries
    # keep large workspaces out of IN parameter lists and avoid per-row queries.
    return or_(*(table.c[key].in_(select(tables[parent].c.id).where(_scope(tables, parent, organisation_id)))
                 for key, parent in owner.parents))


def _retarget(name, rows, source, target):
    key = "id" if name == "organisations" else "organisation_id"
    for row in rows:
        if name == "hierarchical_settings" and row["scope_type"] == "organisation":
            if row["scope_id"] != source or row["locked_by"] not in (None, f"organisation:{source}"):
                raise OrganisationExportError("Mismatched organisation setting scope")
            row["scope_id"] = target
            if row["locked_by"] is not None:
                row["locked_by"] = f"organisation:{target}"
        if row.get(key) == source:
            row[key] = target


def _snapshot(db, organisation_id, files, *, readback_as=None):
    tables = _inventory()
    excluded = _non_portable_tables()
    parts = {}
    for name, table in tables.items():
        rows = []
        if readback_as or name not in excluded:
            # Project replacements in SQL so the service never loads credentials.
            reset = {} if readback_as else _DISCONNECTED.get(name, {})
            fields = _archive_columns(table)
            columns = [literal(reset[c.name]).label(c.name) if c.name in reset else c for c in fields]
            result = db.execute(select(*columns).where(_scope(tables, name, organisation_id)))
            for values in result:
                row = {c.name: _encode(value) for c, value in zip(fields, values, strict=True)}
                _require_portable_evidence(name, row)
                rows.append(row if readback_as else _disconnect(name, row))
            if readback_as:
                _retarget(name, rows, organisation_id, readback_as)
        rows.sort(key=_canonical)
        parts[name] = {"rows": rows, "count": len(rows), "sha256": _digest(rows)}
    if parts["organisations"]["count"] != 1:
        raise OrganisationExportError("Organisation not found")
    file_parts = _files(organisation_id, files)
    if readback_as:
        file_parts = {readback_as + path[len(organisation_id):]: part for path, part in file_parts.items()}
    return {"organisation_id": readback_as or organisation_id, "tables": parts, "files": file_parts}


def _validated_rows(content, tables):
    if (not isinstance(content, dict) or content.keys() != {"organisation_id", "tables", "files"}
            or not isinstance(content["tables"], dict) or not isinstance(content["files"], dict)):
        raise OrganisationExportError("Invalid export structure")
    source = content["organisation_id"]
    require_organisation_id(source)
    if any(not isinstance(part, dict) or part.keys() != {"content", "sha256"}
           or not isinstance(part["content"], str) or not isinstance(part["sha256"], str)
           for part in content["files"].values()):
        raise OrganisationExportError("Invalid file structure")
    if content["tables"].keys() != tables.keys():
        raise OrganisationExportError("Export ownership inventory mismatch")
    excluded = _non_portable_tables()
    rows = {}
    for name, table in tables.items():
        part = content["tables"][name]
        if (not isinstance(part, dict) or part.keys() != {"rows", "count", "sha256"}
                or not isinstance(part["rows"], list) or type(part["count"]) is not int):
            raise OrganisationExportError(f"Invalid table structure for {name}")
        data = part["rows"]
        if len(data) != part["count"] or _digest(data) != part["sha256"]:
            raise OrganisationExportError(f"Checksum mismatch for table {name}")
        fields = _archive_columns(table)
        names = {column.name for column in fields}
        if any(not isinstance(row, dict) or row.keys() != names for row in data):
            raise OrganisationExportError(f"Column inventory mismatch for table {name}")
        reset = _DISCONNECTED.get(name, {})
        if data and name in excluded:
            raise OrganisationExportError(f"Non-portable data in {name}")
        rows[name] = []
        for row in data:
            _require_portable_evidence(name, row)
            parents = tenancy.TABLES[name].owner.parents
            if parents and all(row[key] is None for key, _ in parents):
                raise OrganisationExportError(f"Missing organisation parent in {name}")
            if (any(not _portable_value(c, row[c.name]) for c in fields)
                    or any(row[key] is not value for key, value in reset.items())):
                raise OrganisationExportError(f"Non-portable data in {name}")
            try:
                disconnected = _disconnect(name, row)
                rows[name].append({c.key: _decode(c, row[c.name]) for c in fields})
            except (AttributeError, KeyError, TypeError, ValueError):
                raise OrganisationExportError(f"Non-portable data in {name}") from None
            if disconnected != row:
                raise OrganisationExportError(f"Non-portable data in {name}")
    if len(rows["organisations"]) != 1:
        raise OrganisationExportError("Expected exactly one organisation")
    ids = {name: {row.get("id") for row in data} for name, data in rows.items()}
    for name, data in rows.items():
        owner = tenancy.TABLES[name].owner
        for row in data:
            legacy = name == "audit_events" and owner == tenancy.DEPARTMENT and row.get("organisation_id") is None
            if not legacy and (row.get("organisation_id", source) != source or (owner.scope and row[owner.scope] != source)):
                raise OrganisationExportError(f"Foreign organisation in {name}")
            parents = [(row[key], parent) for key, parent in owner.parents if row[key] is not None]
            if any(value not in ids[parent] for value, parent in parents):
                raise OrganisationExportError(f"Missing organisation parent in {name}")
    return rows


def _dependencies(tables, rows):
    """Require complete tenant references. Destination FKs enforce existing platform identities."""
    references = defaultdict(list)
    for name, table in tables.items():
        if not rows[name]:
            continue
        for constraint in table.foreign_key_constraints:
            parent = constraint.referred_table.name
            if parent not in tables:
                continue
            local = tuple(key.parent.key for key in constraint.elements)
            remote = tuple(key.column.key for key in constraint.elements)
            index = {tuple(row[key] for key in remote): i for i, row in enumerate(rows[parent])}
            for i, row in enumerate(rows[name]):
                values = tuple(row[key] for key in local)
                if None in values:
                    continue
                if values not in index:
                    raise OrganisationExportError(f"Reference outside the organisation in {name}")
                references[name, i].append(((parent, index[values]), local))
    return references


# Only these mutable links may break a cycle. Immutable evidence must be
# inserted complete, and a published workspace must receive its duties first.
_MUTABLE_LINKS = {
    "departments": {"operating_calendar_id", "swap_review_route_id"},
    "workspaces": {"access_version_id", "base_publication_id", "context_draft_id", "replaces_publication_id"},
}


def _insert(db, tables, rows):
    references = _dependencies(tables, rows)
    pending = {(name, i): row for name, data in rows.items() for i, row in enumerate(data)}
    deferred = defaultdict(list)
    statuses = []
    while pending:
        ready = defaultdict(list)
        for key, original in pending.items():
            name, _ = key
            missing = {col for parent, columns in references[key] if parent in pending for col in columns}
            if missing and not missing.issubset(_MUTABLE_LINKS.get(name, ())):
                continue
            row = original.copy()
            if missing:
                columns = tuple(sorted(missing))
                deferred[name, columns].append({"_pk": row["id"], **{col: row[col] for col in columns}})
                row.update(dict.fromkeys(columns))
            if name == "workspaces" and row["status"] in {"published", "superseded"}:
                statuses.append({"_pk": row["id"], "status": row["status"]})
                row["status"] = "draft"
            ready[name].append((key, row))
        if not ready:
            raise OrganisationExportError("Unresolvable foreign key cycle")
        for name, batch in ready.items():
            db.execute(tables[name].insert(), [row for _, row in batch])
            for key, _ in batch:
                del pending[key]
    if statuses:
        deferred["workspaces", ("status",)] = statuses
    for (name, columns), batch in deferred.items():
        table = tables[name]
        statement = table.update().where(table.c.id == bindparam("_pk"))
        db.execute(statement.values({key: bindparam(key) for key in columns}), batch)


def _authorise(actor):
    require_role(actor, *SYSTEM_ROLES, INSTALLATION_ADMIN_ROLE)
    require(actor.agent_grant_id is None and actor.support_grant_id is None, "FORBIDDEN",
            "Delegated access cannot transfer an organisation", 403)


def _audit(db, actor, action, metadata, target):
    record_event(db, actor, action, reason="Organisation data recovery", target_id=target,
                 detail={key: metadata[key] for key in ("artifact_id", "content_sha256", "expires_at")})
    db.flush()


def create_export_artifact(db, actor, settings, *, files=(), expires_in=timedelta(days=7)):
    """Seal a snapshot of the actor's organisation and (path, bytes) files."""
    _authorise(actor)
    if not isinstance(expires_in, timedelta) or not timedelta(minutes=5) <= expires_in <= timedelta(days=30):
        raise OrganisationExportError("Expiry must be between five minutes and thirty days")
    source = actor.organisation_id
    bind_organisation(db, source)
    ensure_savepoint_parent(db.connection())
    created = now()
    content = _snapshot(db, source, files)
    tables = _inventory()
    _dependencies(tables, _validated_rows(content, tables))
    version = EXPORT_FORMAT
    if content["tables"]["people"]["count"]:
        _verify_people_schema(db, tables["people"])
        if "legal_hold" in tables["people"].c:
            version = _REDACTED_PEOPLE_FORMAT
    metadata = {"format": version, "artifact_id": m.uid(), "organisation_id": source,
                "created_at": created.isoformat(), "expires_at": (created + expires_in).isoformat(),
                "content_sha256": _digest(content)}
    envelope = encrypt_secret(_canonical(content), "organisation-export:" + _canonical(metadata), settings)
    _audit(db, actor, "organisation.export", metadata, source)
    return {**metadata, "envelope": envelope}


def _open(actor, settings, artifact):
    _authorise(actor)
    if not isinstance(artifact, dict) or artifact.keys() != {
        "format", "artifact_id", "organisation_id", "created_at", "expires_at", "content_sha256", "envelope"
    }:
        raise OrganisationExportError("Invalid export artifact")
    if artifact["organisation_id"] != actor.organisation_id and not actor.permits(*SYSTEM_ROLES):
        raise OrganisationExportError("Export belongs to another organisation")
    metadata = artifact.copy()
    envelope = metadata.pop("envelope")
    try:
        value = decrypt_secret(envelope, "organisation-export:" + _canonical(metadata), settings)
        content = json.loads(value)
        created = datetime.fromisoformat(metadata["created_at"])
        expires = datetime.fromisoformat(metadata["expires_at"])
        if str(uuid.UUID(metadata["artifact_id"])) != metadata["artifact_id"] or not (created.tzinfo and expires.tzinfo):
            raise ValueError
    except (AttributeError, TypeError, ValueError, RuntimeError, OverflowError) as exc:
        raise OrganisationExportError("Cannot authenticate export artifact") from exc
    if (type(metadata["format"]) is not int or metadata["format"] not in (EXPORT_FORMAT, _REDACTED_PEOPLE_FORMAT)
            or not isinstance(content, dict) or content.get("organisation_id") != metadata["organisation_id"]):
        raise OrganisationExportError("Unsupported or inconsistent export")
    if expires <= now():
        raise OrganisationExportError("Export artifact has expired")
    if _digest(content) != metadata["content_sha256"]:
        raise OrganisationExportError("Export content checksum mismatch")
    return content


def _verified_artifact(actor, settings, artifact):
    content = _open(actor, settings, artifact)
    tables = _inventory()
    rows = _validated_rows(content, tables)
    try:
        files = [(path, base64.b64decode(part["content"], validate=True)) for path, part in content["files"].items()]
    except ValueError as exc:
        raise OrganisationExportError("Invalid file structure") from exc
    if _files(content["organisation_id"], files) != content["files"]:
        raise OrganisationExportError("File checksum mismatch")
    return content, tables, rows, files


def open_export_artifact(db, actor, settings, artifact):
    """Audit access before returning plaintext to a trusted recovery caller."""
    content, tables, rows, _ = _verified_artifact(actor, settings, artifact)
    _dependencies(tables, rows)
    source = content["organisation_id"]
    bind_organisation(db, source)
    if source != actor.organisation_id:
        department = db.scalar(select(m.Department.id).where(
            m.Department.organisation_id == source).order_by(m.Department.id).limit(1))
        if department is None:
            raise OrganisationExportError("Export read requires a source department for audit")
        actor = replace(actor, organisation_id=source, department_id=department, person_id=None)
    _audit(db, actor, "organisation.export.read", artifact, source)
    return content


def restore_organisation(db, actor, settings, artifact, *, target_organisation_id=None):
    """Recover paused into an empty tenant slot. Promote verified files after commit, before reactivation."""
    if target_organisation_id is not None and target_organisation_id != actor.organisation_id:
        require_role(actor, *SYSTEM_ROLES)
    content, tables, rows, files = _verified_artifact(actor, settings, artifact)
    source = content["organisation_id"]
    target = source if target_organisation_id is None else target_organisation_id
    # Neither a redacted source nor a legacy archive predating a new hold
    # establishes current clearance, regardless of the destination model.
    if rows["people"] and (artifact["format"] != EXPORT_FORMAT or "legal_hold" in tables["people"].c):
        raise OrganisationExportError("People recovery requires independent legal hold verification")
    bind_organisation(db, target)
    # SQLite legacy mode leaves SELECT and reflection outside a physical transaction.
    ensure_savepoint_parent(db.connection())
    if rows["people"]:
        # Hold the relation open through insert so a concurrent migration
        # cannot add a defaulted hold between reflection and recovery.
        db.execute(select(tables["people"].c.id).limit(0))
        _verify_people_schema(db, tables["people"])
    if target != source:
        # Baselines, job inputs and other stored snapshots may bind the source
        # in hashed evidence. Refuse these archives before inserting any rows.
        for name, data in rows.items():
            stored = tenancy.TABLES[name].stored.split()
            if any(source in _canonical(row[key]) for row in content["tables"][name]["rows"] for key in stored):
                raise OrganisationExportError(f"Cannot remap stored organisation reference in {name}")
            _retarget(name, data, source, target)
    if db.scalar(select(m.Organisation.id).where(m.Organisation.id == target)):
        raise OrganisationExportError("Restore target already exists")
    staged = {target + path[len(source):]: data for path, data in files}
    try:
        with db.begin_nested():
            _insert(db, tables, rows)
            # The normal session writers advance these stamps as scheduling
            # inputs arrive. The new tenant already has its captured stamps.
            organisation = db.get(m.Organisation, target)
            organisation.input_revision = rows["organisations"][0]["input_revision"]
            organisation.availability_revision = rows["organisations"][0]["availability_revision"]
            db.flush()
            readback = _snapshot(db, target, staged.items(), readback_as=source)
            checksum = _digest(readback)
            if checksum != artifact["content_sha256"]:
                changed = sorted(name for name, part in readback["tables"].items()
                                 if part != content["tables"][name])
                raise OrganisationExportError(f"Restore readback checksum mismatch: {changed}")
            department = min((row["id"] for row in rows["departments"]), default=None)
            if department is None:
                raise OrganisationExportError("Restore requires a department for audit")
            if organisation.paused_at is None:
                from .platform_organisations import change_state
                change_state(db, actor.identity_id, target, True, "Pending recovery verification", artifact["artifact_id"])
            audit_actor = replace(actor, organisation_id=target, department_id=department, person_id=None)
            _audit(db, audit_actor, "organisation.restore", artifact, target)
    except IntegrityError as exc:
        raise OrganisationExportError("Restore conflicts with destination constraints") from exc
    return {"organisation_id": target, "readback_content_sha256": checksum, "files": staged,
            "table_counts": {name: len(data) for name, data in rows.items()}}

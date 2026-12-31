"""Internal, authenticated organisation recovery. Use a fresh transaction per call.

The caller supplies a consistent snapshot, platform prerequisites and declared file
bytes. Publish the returned staged files only after the target transaction commits.
Never put artifacts, plaintext or staged files in a command receipt or a log.
"""
import base64
import hashlib
import json
from collections import defaultdict
from dataclasses import replace
from datetime import date, datetime, timedelta
from uuid import uuid4

from sqlalchemy import Date, DateTime, LargeBinary, bindparam, literal, or_, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.auth import require_role
from apps.api.data_crypto import decrypt_secret, encrypt_secret
from apps.api.db import bind_organisation
from apps.api.errors import require
from packages.contracts import tenancy
from packages.contracts.schemas import INSTALLATION_ADMIN_ROLE, SYSTEM_ROLES
from packages.domain.time import now

from .audit_log import record_event

EXPORT_FORMAT = 1

# Reconnect external services and sign in again after recovery. Never move
# bearer capabilities, transient delivery state, or arbitrary command responses
# (which can themselves contain a previous export). Keep their inventory entries.
_NON_PORTABLE = {
    "account_links", "agent_tokens", "billing_checkouts", "calendar_feeds", "command_receipts",
    "integration_credentials", "mailbox_connections", "mailbox_oauth_flows", "monitor_integrations",
    "push_installations", "push_enrollments", "push_subscription_versions", "push_deliveries",
    "push_attempts", "push_transport_leases", "sessions", "session_activity",
}
_DISCONNECTED = {
    "ai_provider_profiles": {"key_ciphertext": None, "key_saved_at": None, "enabled": False},
    "score_check_extraction_jobs": {"claim_token": None},
}


class OrganisationExportError(ValueError):
    """Unsafe archive, ownership or destination."""


def _canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _digest(value):
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def _encode(value):
    if isinstance(value, bytes):
        return base64.b64encode(value).decode()
    if isinstance(value, date):
        return value.isoformat()
    return value


def _decode(column, value):
    # A JSON field must round-trip literally, even when it looks like a type tag.
    if value is not None:
        if isinstance(column.type, LargeBinary):
            return base64.b64decode(value, validate=True)
        if isinstance(column.type, DateTime):
            return datetime.fromisoformat(value)
        if isinstance(column.type, Date):
            return date.fromisoformat(value)
    return value


def _files(organisation_id, files):
    parts = {}
    for path, raw in files:
        if (not isinstance(path, str) or not path.startswith(f"{organisation_id}/")
                or any(part in {"", ".", ".."} for part in path.split("/"))
                or "\\" in path or "\x00" in path or path in parts or not isinstance(raw, bytes)):
            raise OrganisationExportError("Invalid or duplicate organisation file")
        parts[path] = {"sha256": hashlib.sha256(raw).hexdigest(), "content": _encode(raw)}
    return parts


def _inventory():
    tables = m.Base.metadata.tables
    if tables.keys() != tenancy.TABLES.keys():
        raise OrganisationExportError("Ownership inventory does not match storage")
    return {name: tables[name] for name, item in tenancy.TABLES.items() if item.owner.kind == "organisation"}


def _scope(tables, name, organisation_id):
    owner = tenancy.TABLES[name].owner
    table = tables[name]
    if owner.scope:
        return table.c[owner.scope] == organisation_id
    # The inventory defines each parent link against its parent's id. Subqueries
    # keep large workspaces out of IN parameter lists and avoid per-row queries.
    return or_(*(table.c[key].in_(select(tables[parent].c.id).where(_scope(tables, parent, organisation_id)))
                 for key, parent in owner.parents))


def _snapshot(db, organisation_id, files, *, readback=False):
    tables = _inventory()
    parts = {}
    for name, table in tables.items():
        rows = []
        if readback or name not in _NON_PORTABLE:
            # Project replacements in SQL so the service never loads credentials.
            reset = {} if readback else _DISCONNECTED.get(name, {})
            columns = [literal(reset[c.name]).label(c.name) if c.name in reset else c for c in table.c]
            result = db.execute(select(*columns).where(_scope(tables, name, organisation_id)))
            rows = [{c.name: _encode(value) for c, value in zip(table.c, row, strict=True)} for row in result]
        rows.sort(key=_canonical)
        parts[name] = {"rows": rows, "count": len(rows), "sha256": _digest(rows)}
    if parts["organisations"]["count"] != 1:
        raise OrganisationExportError("Organisation not found")
    return {"organisation_id": organisation_id, "tables": parts, "files": _files(organisation_id, files)}


def _validated_rows(content, tables):
    source = content["organisation_id"]
    if content["tables"].keys() != tables.keys():
        raise OrganisationExportError("Export ownership inventory mismatch")
    rows = {}
    for name, table in tables.items():
        part = content["tables"][name]
        data = part["rows"]
        if len(data) != part["count"] or _digest(data) != part["sha256"]:
            raise OrganisationExportError(f"Checksum mismatch for table {name}")
        reset = _DISCONNECTED.get(name, {})
        if (data and name in _NON_PORTABLE) or any(
            row.get(key) != value for row in data for key, value in reset.items()
        ):
            raise OrganisationExportError(f"Non-portable data in {name}")
        names = {column.name for column in table.c}
        if any(row.keys() != names for row in data):
            raise OrganisationExportError(f"Column inventory mismatch for table {name}")
        rows[name] = [{col.key: _decode(col, row[col.name]) for col in table.c} for row in data]
    if len(rows["organisations"]) != 1:
        raise OrganisationExportError("Expected exactly one organisation")
    ids = {name: {row.get("id") for row in data} for name, data in rows.items()}
    for name, data in rows.items():
        owner = tenancy.TABLES[name].owner
        for row in data:
            if row.get("organisation_id", source) != source or (owner.scope and row[owner.scope] != source):
                raise OrganisationExportError(f"Foreign organisation in {name}")
            parents = [(row[key], parent) for key, parent in owner.parents if row[key] is not None]
            if owner.parents and (not parents or any(value not in ids[parent] for value, parent in parents)):
                raise OrganisationExportError(f"Missing organisation parent in {name}")
    return rows


def _dependencies(tables, rows):
    """Require complete composite references, even if another tenant has a matching id.

    Platform parents are deliberately absent. The target's live FK constraints
    enforce their existence, without copying or altering any platform identity.
    """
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
    require(not actor.agent_grant_id and not actor.support_grant_id, "FORBIDDEN",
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
    created = now()
    content = _snapshot(db, source, files)
    tables = _inventory()
    _dependencies(tables, _validated_rows(content, tables))
    metadata = {"format": EXPORT_FORMAT, "artifact_id": str(uuid4()), "organisation_id": source,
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
        expires = datetime.fromisoformat(metadata["expires_at"])
    except (TypeError, ValueError, RuntimeError, OverflowError) as exc:
        raise OrganisationExportError("Cannot authenticate export artifact") from exc
    if metadata["format"] != EXPORT_FORMAT or content["organisation_id"] != metadata["organisation_id"]:
        raise OrganisationExportError("Unsupported or inconsistent export")
    if expires <= now():
        raise OrganisationExportError("Export artifact has expired")
    if _digest(content) != metadata["content_sha256"]:
        raise OrganisationExportError("Export content checksum mismatch")
    return content


def open_export_artifact(db, actor, settings, artifact):
    """Audit access before returning plaintext to a trusted recovery caller."""
    content = _open(actor, settings, artifact)
    bind_organisation(db, actor.organisation_id)
    _audit(db, actor, "organisation.export.read", artifact, content["organisation_id"])
    return content


def restore_organisation(db, actor, settings, artifact, *, target_organisation_id=None):
    """Insert only into an empty tenant slot. Return verified files for post-commit promotion."""
    content = _open(actor, settings, artifact)
    source = content["organisation_id"]
    target = source if target_organisation_id is None else target_organisation_id
    if target != source:
        require_role(actor, *SYSTEM_ROLES)
    bind_organisation(db, target)
    tables = _inventory()
    rows = _validated_rows(content, tables)
    if db.scalar(select(m.Organisation.id).where(m.Organisation.id == target)):
        raise OrganisationExportError("Restore target already exists")
    files = [(path, base64.b64decode(part["content"], validate=True)) for path, part in content["files"].items()]
    if _files(source, files) != content["files"]:
        raise OrganisationExportError("File checksum mismatch")
    staged = {target + path[len(source):]: data for path, data in files}
    if target != source:
        rows["organisations"][0]["id"] = target
        for data in rows.values():
            for row in data:
                if "organisation_id" in row:
                    row["organisation_id"] = target
    try:
        with db.begin_nested():
            _insert(db, tables, rows)
            # The normal session writers advance these stamps as scheduling
            # inputs arrive. The new tenant already has its captured stamps.
            organisation = db.get(m.Organisation, target)
            organisation.input_revision = rows["organisations"][0]["input_revision"]
            organisation.availability_revision = rows["organisations"][0]["availability_revision"]
            db.flush()
            readback = _snapshot(db, target, staged.items(), readback=True)
            if target != source:
                readback["organisation_id"] = source
                readback["files"] = _files(source, files)
                for name, part in readback["tables"].items():
                    for row in part["rows"]:
                        if name == "organisations":
                            row["id"] = source
                        if "organisation_id" in row:
                            row["organisation_id"] = source
                    part["rows"].sort(key=_canonical)
                    part["sha256"] = _digest(part["rows"])
            checksum = _digest(readback)
            if checksum != artifact["content_sha256"]:
                changed = sorted(name for name, part in readback["tables"].items()
                                 if part != content["tables"][name])
                raise OrganisationExportError(f"Restore readback checksum mismatch: {changed}")
            # The audit belongs to the recovered organisation, never to a
            # neighbouring operator department. Keep the real actor identity.
            departments = sorted(row["id"] for row in rows["departments"])
            if not departments:
                raise OrganisationExportError("Restore requires a department for audit")
            audit_actor = replace(actor, organisation_id=target, department_id=departments[0])
            _audit(db, audit_actor, "organisation.restore", artifact, target)
    except IntegrityError as exc:
        raise OrganisationExportError("Restore conflicts with destination constraints") from exc
    return {"organisation_id": target, "readback_content_sha256": checksum, "files": staged,
            "table_counts": {name: len(data) for name, data in rows.items()}}

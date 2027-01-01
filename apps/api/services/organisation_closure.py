"""Customer initiated organisation closure, export gating and tenant purge."""
import base64
import hashlib
import json
import sqlite3
import time
from datetime import timedelta
from weakref import WeakKeyDictionary

from sqlalchemy import delete, or_, select, text, tuple_
from sqlalchemy.exc import DBAPIError, IntegrityError

from apps.api import models as m, session_activity
from apps.api.db import bind_organisation, organisation_engine, transaction
from apps.api.errors import require
from apps.api.schema import supported_revision
from apps.api.serialization import json_value
from packages.contracts.tenancy import TABLES as TENANCY_TABLES

from .audit_log import secret_field
from .organisation_settings import require_editor

CLOSURE_DELETE_BATCH = 500
_CLOSURE_EVIDENCE_TABLES = {'organisations', 'organisation_closures', 'organisation_closure_events', 'record_insertions'}
_scan_position = WeakKeyDictionary()


class PurgeIncomplete(RuntimeError):
    """The tenant could not be completely deleted, so closure must remain blocked."""


def _status(row):
    return {key: json_value(getattr(row, key)) for key in (
        'organisation_id', 'state', 'purge_at', 'retention_until', 'exported_at', 'purged_at', 'export_sha256')}


def _event(db, closure, action, actor_id=None, **detail):
    db.add(m.OrganisationClosureEvent(organisation_id=closure.organisation_id, action=action,
                                      actor_id=actor_id, detail=detail))


def _closure(organisation_id):
    return select(m.OrganisationClosure).where(m.OrganisationClosure.organisation_id == organisation_id)


def _writers_ready():
    """A separate release must verify all writers and hold integrations before activation."""
    return False


def _exact_schema(db):
    return list(db.scalars(text('SELECT version_num FROM alembic_version'))) == [supported_revision()]


def _require_writer(db, actor):
    require_editor(db, actor)
    require(_writers_ready() is True and _exact_schema(db), 'CLOSURE_DISABLED',
            'New organisation closures and exports are unavailable', 409)


def status(db, actor):
    require_editor(db, actor)
    row = db.scalar(_closure(actor.organisation_id))
    return _status(row) if row else None


def request(db, actor, value, settings):
    _require_writer(db, actor)
    require(value.confirmation is True, 'CONFIRMATION_REQUIRED', 'Confirm organisation closure to continue', 409)
    existing = db.scalar(_closure(actor.organisation_id).with_for_update())
    if existing is not None and existing.state != 'cancelled':
        return _status(existing)
    moment = m.now()
    grace = settings.organisation_closure_grace_days
    retention = settings.organisation_closure_retention_days
    require(1 <= grace <= 365 and 1 <= retention <= 3650, 'CLOSURE_POLICY_INVALID',
            'Organisation closure policy is outside its safe bounds', 500)
    if existing is None:
        existing = m.OrganisationClosure(organisation_id=actor.organisation_id, requested_by=actor.identity_id,
                                         reason=value.reason, state='pending',
                                         purge_at=moment + timedelta(days=grace),
                                         retention_until=moment + timedelta(days=grace + retention))
        db.add(existing)
    else:
        existing.requested_by, existing.reason = actor.identity_id, value.reason
        existing.state = 'pending'
        existing.purge_at = moment + timedelta(days=grace)
        existing.retention_until = moment + timedelta(days=grace + retention)
        existing.exported_at = existing.export_sha256 = existing.export_artifact = None
        existing.purged_at = existing.deleted_counts = None
        existing.revision += 1
    _event(db, existing, 'requested', actor.identity_id, purge_at=existing.purge_at.isoformat(),
           retention_until=existing.retention_until.isoformat())
    db.flush()
    return _status(existing)


def cancel(db, actor):
    require_editor(db, actor)
    row = db.scalar(_closure(actor.organisation_id).with_for_update())
    require(row is not None, 'CLOSURE_NOT_FOUND', 'No closure is scheduled for this organisation', 404)
    require(row.state in {'pending', 'blocked'}, 'CLOSURE_NOT_CANCELLABLE', 'This closure can no longer be cancelled', 409)
    row.state = 'cancelled'
    row.revision += 1
    _event(db, row, 'cancelled', actor.identity_id)
    return _status(row)


def _hold_metadata(name):
    return 'legalhold' in name.lower().replace('_', '').replace('-', '')


def _tenant_tables(db):
    # Process children first, including logical links such as the separately stored session activity.
    for table in reversed(list(m.Base.metadata.tables.values())):
        if (_hold_metadata(table.name) or table.name in _CLOSURE_EVIDENCE_TABLES
                or TENANCY_TABLES[table.name].owner.kind != 'organisation'):
            continue
        yield session_activity.table(db.connection()) if table is m.SessionActivity else table


def _predicate(table, organisation_id):
    """Only declared ownership paths confer scope. References to a shared principal never do."""
    owner = TENANCY_TABLES[table.name].owner
    if owner.scope:
        return table.c[owner.scope] == organisation_id
    paths = []
    for key, name in owner.parents:
        parent = m.Base.metadata.tables[name]
        paths.append(table.c[key].in_(select(parent.c.id).where(_predicate(parent, organisation_id))))
    return or_(*paths)


def _scope(db, organisation_id):
    """Remember composite keys too, so removing a parent cannot hide a surviving child."""
    owned = {}
    for table in _tenant_tables(db):
        keys = db.execute(select(*table.primary_key).where(_predicate(table, organisation_id))).all()
        if keys:
            owned[table.name] = {tuple(key) for key in keys}
    return owned


def _export_value(value):
    if isinstance(value, dict):
        return {key: _export_value(v) for key, v in value.items()
                if not (secret_field(key) or _hold_metadata(key) or key in ('one_time_link', 'token_hint'))}
    if isinstance(value, (list, tuple)):
        return [_export_value(v) for v in value]
    if isinstance(value, bytes):
        return {'encoding': 'base64', 'sha256': hashlib.sha256(value).hexdigest(),
                'value': base64.b64encode(value).decode('ascii')}
    return json_value(value)


def _snapshot(db, organisation_id, moment):
    tables = {}
    for table in _tenant_tables(db):
        secret = TENANCY_TABLES[table.name].secret_columns
        columns = [col for col in table.c if col.name not in secret and not _hold_metadata(col.name)]
        query = select(*columns).where(_predicate(table, organisation_id)).order_by(*table.primary_key)
        records = [{k: _export_value(v) for k, v in row.items()} for row in db.execute(query).mappings()]
        if records:
            tables[table.name] = records
    inventory = [{'table': name, 'rows': len(rows)} for name, rows in sorted(tables.items())]
    payload = {'version': 2, 'organisation_id': organisation_id, 'exported_at': json_value(moment),
               'inventory': inventory, 'tables': tables}
    return payload, json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode()


def export(db, actor):
    _require_writer(db, actor)
    row = db.scalar(_closure(actor.organisation_id).with_for_update())
    require(row is not None and row.state in {'pending', 'blocked'}, 'CLOSURE_NOT_PENDING',
            'Schedule closure before requesting the final export', 409)
    moment = m.now()
    payload, encoded = _snapshot(db, actor.organisation_id, moment)
    row.exported_at, row.export_sha256, row.export_artifact = moment, hashlib.sha256(encoded).hexdigest(), encoded
    row.state, row.revision = 'pending', row.revision + 1
    _event(db, row, 'exported', actor.identity_id, sha256=row.export_sha256, tables=len(payload['tables']), bytes=len(encoded))
    return payload, encoded


def _hold_guard():
    """Stay disabled through #4073 schema and writer rollout. Activation requires a separate change."""
    return None


def _retained_guard():
    """Requires separate rollout of durable export holds. Purged people cannot establish clearance."""
    return None


def _cleared(db, organisation_id, guard, *scope):
    if guard is None:
        return False
    bind_organisation(db, organisation_id)
    # Rolling compatibility is sufficient for normal traffic, never for erasure.
    return _exact_schema(db) and guard(db, organisation_id, *scope) is True


def _fence(db):
    """Cover non-serialized job writers too. Never wait on a live writer or use a partial fence."""
    connection = db.connection()
    if connection.dialect.name == 'postgresql':
        quote = connection.dialect.identifier_preparer.format_table
        names = sorted(quote(t) for t in m.Base.metadata.tables.values() if TENANCY_TABLES[t.name].owner.kind == 'organisation')
        connection.exec_driver_sql('LOCK TABLE ' + ', '.join(names) + ' IN SHARE ROW EXCLUSIVE MODE NOWAIT')
    elif connection.dialect.name == 'sqlite':
        # BEGIN IMMEDIATE reserves the primary, but activity may live in an attached database.
        session_activity.lock_policy(connection, None, changing=True)
    else:
        raise PurgeIncomplete()


def _delete_owned_rows(db, organisation_id, owned):
    if not _cleared(db, organisation_id, _hold_guard()):
        raise PurgeIncomplete()
    counts = {}
    pending = {table: list(owned[table.name]) for table in _tenant_tables(db) if table.name in owned}
    while pending:
        progress = False
        for table, keys in list(pending.items()):
            batch = keys[-CLOSURE_DELETE_BATCH:]
            try:
                with db.begin_nested():
                    result = db.execute(delete(table).where(_predicate(table, organisation_id),
                                                           tuple_(*table.primary_key).in_(batch)))
            except IntegrityError:  # retry after the child tables have been cleared
                continue
            if result.rowcount != len(batch):
                raise PurgeIncomplete()
            counts[table.name] = counts.get(table.name, 0) + result.rowcount
            del keys[-len(batch):]
            if not keys:
                del pending[table]
            progress = True
        if not progress:
            raise PurgeIncomplete()
    return counts


def _block(db, row, reason):
    if reason not in ('verified_export_missing', 'verified_export_hash_mismatch', 'verified_export_stale', 'purge_rolled_back'):
        raise ValueError('Unknown closure reason')
    row.state, row.revision = 'blocked', row.revision + 1
    _event(db, row, 'blocked', reason=reason)
    return False


def _purge_bound(engine, organisation_id, *, now, deadline=None):
    if _hold_guard() is None:
        return False
    bound = organisation_engine(engine, organisation_id)
    revision = None
    try:
        with transaction(bound, write=True, deadline=deadline, context={'operation': 'organisation_closure.purge'}) as db:
            row = db.scalar(_closure(organisation_id).where(
                m.OrganisationClosure.state == 'pending',
                m.OrganisationClosure.purge_at <= now).with_for_update(skip_locked=True))
            if row is None or not _cleared(db, organisation_id, _hold_guard()):
                return False
            revision = row.revision
            if not row.export_artifact or not row.exported_at or not row.export_sha256:
                return _block(db, row, 'verified_export_missing')
            if hashlib.sha256(row.export_artifact).hexdigest() != row.export_sha256:
                return _block(db, row, 'verified_export_hash_mismatch')
            _fence(db)
            if _snapshot(db, organisation_id, row.exported_at)[1] != row.export_artifact:
                return _block(db, row, 'verified_export_stale')
            row.state = 'purging'
            organisation = db.get(m.Organisation, organisation_id)
            if organisation is None:
                raise PurgeIncomplete()
            organisation.closed_at, organisation.closed_reason = now, 'organisation_closed'
            organisation.paused_at, organisation.paused_reason = now, 'organisation_closed'
            db.flush()
            counts = _delete_owned_rows(db, organisation_id, _scope(db, organisation_id))
            if _scope(db, organisation_id):
                raise PurgeIncomplete()
            row.state, row.purged_at, row.deleted_counts = 'purged', now, counts
            row.revision += 1
            _event(db, row, 'purged', deleted_counts=counts, retention_until=row.retention_until.isoformat())
            return True
    except (PurgeIncomplete, DBAPIError):
        # The failed transaction is gone. Never block a concurrently refreshed or re-requested export.
        if revision is None:
            raise
        with transaction(bound, write=True, deadline=deadline, context={'operation': 'organisation_closure.blocked'}) as db:
            row = db.scalar(_closure(organisation_id).where(
                m.OrganisationClosure.state == 'pending',
                m.OrganisationClosure.revision == revision).with_for_update())
            if row is not None:
                _block(db, row, 'purge_rolled_back')
        return False


def _expire_retained(engine, organisation_id, *, now, deadline=None):
    guard = _retained_guard()
    if guard is None:
        return False
    bound = organisation_engine(engine, organisation_id)
    with transaction(bound, write=True, deadline=deadline, context={'operation': 'organisation_closure.retention_expiry'}) as db:
        row = db.scalar(_closure(organisation_id).where(
            m.OrganisationClosure.state == 'purged',
            m.OrganisationClosure.retention_until <= now,
            m.OrganisationClosure.export_artifact.is_not(None)).with_for_update(skip_locked=True))
        if row is None or not row.export_sha256 or hashlib.sha256(row.export_artifact).hexdigest() != row.export_sha256:
            return False
        if not _cleared(db, organisation_id, guard, row.id, row.export_sha256):
            return False
        try:
            with db.begin_nested():
                _fence(db)
        except DBAPIError as exc:
            if (getattr(exc.orig, 'sqlstate', None) == '55P03'
                    or getattr(exc.orig, 'sqlite_errorcode', None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)):
                return False
            raise
        if not _cleared(db, organisation_id, guard, row.id, row.export_sha256):
            return False
        row.export_artifact = None
        row.revision += 1
        _event(db, row, 'export_expired', retention_until=row.retention_until.isoformat())
        return True


def purge_one(engine, *, organisation_id=None, now=None):
    if organisation_id is None:
        return purge_due(engine, now=now, one=True)
    return _purge_bound(engine, organisation_id, now=now or m.now())


def purge_due(engine, *, stop=None, now=None, one=False, limit=20, budget_seconds=2):
    if _hold_guard() is None or limit <= 0 or budget_seconds <= 0 or (stop and stop.asked.is_set()):
        return False
    after, due = _scan_position.get(engine, (None, 0))
    if not one and time.monotonic() < due:
        return False
    deadline, moment = time.monotonic() + budget_seconds, now or m.now()
    query = select(m.Organisation.id).order_by(m.Organisation.id).limit(limit)
    if after:
        query = query.where(m.Organisation.id > after)
    with transaction(engine, deadline=deadline) as db:
        ids = list(db.scalars(query))
    worked = False
    for organisation_id in ids:
        if time.monotonic() >= deadline or (stop and stop.asked.is_set()):
            break
        _scan_position[engine] = (organisation_id, 0)
        if _purge_bound(engine, organisation_id, now=moment, deadline=deadline):
            if one:
                return True
            worked = True
        elif not one and time.monotonic() < deadline and not (stop and stop.asked.is_set()):
            worked = _expire_retained(engine, organisation_id, now=moment, deadline=deadline) or worked
    else:
        if len(ids) < limit:
            _scan_position[engine] = (None, time.monotonic() + 600)
    return worked

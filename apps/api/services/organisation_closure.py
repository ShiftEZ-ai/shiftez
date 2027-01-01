"""Customer initiated organisation closure, export gating and tenant purge."""
import base64
import hashlib
import json
import logging
import sqlite3
import time
from contextlib import contextmanager
from datetime import timedelta
from enum import StrEnum
from weakref import WeakKeyDictionary

from sqlalchemy import delete, or_, select, text, tuple_
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from apps.api import models as m, session_activity
from apps.api.db import DatabaseCommitUnconfirmed, bind_organisation, organisation_engine, transaction
from apps.api.errors import Problem, require
from apps.api.schema import supported_revision
from apps.api.serialization import json_value
from apps.api.settings import Settings
from packages.contracts.tenancy import TABLES as TENANCY_TABLES
from packages.domain.time import aware

from . import jobs
from .audit_log import secret_field
from .export_projection import UnsafePushOutbox, project_push_outbox
from .organisation_settings import require_editor

CLOSURE_DELETE_BATCH = 500
_CLOSURE_EVIDENCE_TABLES = {'organisations', 'organisation_closures', 'organisation_closure_events', 'record_insertions'}
_EXPIRABLE = ('cancelled', 'blocked', 'purged')
_scan_position = WeakKeyDictionary()
_single_position = WeakKeyDictionary()
log = logging.getLogger(__name__)


class PurgeIncomplete(RuntimeError):
    """The tenant could not be completely deleted, so closure must remain blocked."""


class _Reason(StrEnum):
    DENIED = 'privilege_denied'
    BUSY = 'lock_unavailable'
    ROLLBACK = 'rolled_back'


def _reason(error):
    # Never derive codes from statement text, parameters, driver messages or diagnostics.
    original = getattr(error, 'orig', error)
    state = getattr(original, 'sqlstate', None)
    if type(state) is str and state == '42501':
        return _Reason.DENIED
    if type(state) is str and state == '55P03':
        return _Reason.BUSY
    code = getattr(original, 'sqlite_errorcode', None)
    if type(code) is int and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return _Reason.BUSY
    return _Reason.ROLLBACK


class _ClosureFailure(Problem):
    def __init__(self, reason):
        super().__init__(500, 'CLOSURE_WRITE_FAILED', 'The organisation closure change could not be saved')
        self.reason = reason


def _failure(operation, phase, error):
    reason = _reason(error)
    log.warning('organisation_closure_failed', extra={'operation': operation, 'phase': phase, 'reason': reason.value})
    return _ClosureFailure(reason)


@contextmanager
def write_transaction(engine, *, operation='replacement', deadline=None):
    """Include flush and COMMIT in the same redaction boundary as the operation."""
    if type(operation) is not str or operation not in ('purge', 'blocked', 'retention_expiry', 'replacement'):
        raise ValueError('Unknown closure operation')
    phase = 'write'
    context = {'operation': 'organisation_closure.' + operation, 'redact_errors': True}
    try:
        with transaction(engine, write=True, deadline=deadline, context=context) as db:
            yield db
            phase = 'flush_or_commit'
    except DatabaseCommitUnconfirmed:
        # The write may have succeeded. Never record a rollback or attempt a second write.
        log.warning('organisation_closure_failed', extra={'operation': operation, 'phase': phase,
                                                          'reason': 'commit_unconfirmed'})
        raise
    except (PurgeIncomplete, SQLAlchemyError, engine.dialect.loaded_dbapi.Error) as error:
        raise _failure(operation, phase, error) from None


def _status(row):
    return {key: json_value(getattr(row, key)) for key in (
        'organisation_id', 'state', 'purge_at', 'retention_until', 'exported_at', 'purged_at', 'export_sha256')}


def _event(db, closure, action, actor_id=None, **detail):
    db.add(m.OrganisationClosureEvent(organisation_id=closure.organisation_id, action=action,
                                      actor_id=actor_id, detail=detail))


def _closure(organisation_id):
    return (select(m.OrganisationClosure).where(m.OrganisationClosure.organisation_id == organisation_id)
            .execution_options(populate_existing=True))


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


def _retention_days(settings):
    days = settings.organisation_closure_retention_days
    require(1 <= days <= 3650, 'CLOSURE_POLICY_INVALID', 'Invalid export retention period', 500)
    return days


def request(db, actor, value, settings):
    _require_writer(db, actor)
    require(value.confirmation is True, 'CONFIRMATION_REQUIRED', 'Confirm organisation closure to continue', 409)
    existing = db.scalar(_closure(actor.organisation_id).with_for_update())
    if existing is not None and existing.state != 'cancelled':
        return _status(existing)
    moment = m.now()
    grace = settings.organisation_closure_grace_days
    retention = _retention_days(settings)
    require(1 <= grace <= 365, 'CLOSURE_POLICY_INVALID',
            'Organisation closure policy is outside its safe bounds', 500)
    if existing is None:
        existing = m.OrganisationClosure(organisation_id=actor.organisation_id, requested_by=actor.identity_id,
                                         reason=value.reason, state='pending',
                                         purge_at=moment + timedelta(days=grace),
                                         retention_until=moment + timedelta(days=grace + retention))
        db.add(existing)
    else:
        _require_replacement(db, actor, existing, 'requested')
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


def _excluded_from_closure_export(policy):
    if policy.exclude_from_closure_export:
        return True
    return not policy.owner.scope and all(
        _excluded_from_closure_export(TENANCY_TABLES[parent]) for _, parent in policy.owner.parents)


def _tenant_tables(db, *, for_export=False):
    # Process children first, including logical links such as the separately stored session activity.
    for table in reversed(list(m.Base.metadata.tables.values())):
        if (_hold_metadata(table.name) or table.name in _CLOSURE_EVIDENCE_TABLES
                or TENANCY_TABLES[table.name].owner.kind != 'organisation'):
            continue
        if for_export and _excluded_from_closure_export(TENANCY_TABLES[table.name]):
            continue
        yield session_activity.table(db.connection()) if table is m.SessionActivity else table


def _predicate(table, organisation_id, *, for_export=False):
    """Only declared ownership paths confer scope. References to a shared principal never do."""
    owner = TENANCY_TABLES[table.name].owner
    if owner.scope:
        return table.c[owner.scope] == organisation_id
    paths = []
    for key, name in owner.parents:
        # Mixed ownership can still be proved without reading an excluded parent in a subquery.
        if for_export and _excluded_from_closure_export(TENANCY_TABLES[name]):
            continue
        parent = m.Base.metadata.tables[name]
        predicate = _predicate(parent, organisation_id, for_export=for_export)
        paths.append(table.c[key].in_(select(parent.c.id).where(predicate)))
    return or_(*paths)


def _scope(db, organisation_id):
    """Remember composite keys too, so removing a parent cannot hide a surviving child."""
    owned = {}
    for table in _tenant_tables(db):
        keys = db.execute(select(*table.primary_key).where(_predicate(table, organisation_id))).all()
        if keys:
            owned[table.name] = {tuple(key) for key in keys}
    return owned


def _export_value(value, *, omit=None):
    if isinstance(value, dict):
        return {key: _export_value(v) for key, v in value.items()
                if key != omit and not (secret_field(key) or _hold_metadata(key) or key in ('one_time_link', 'token_hint'))}
    if isinstance(value, (list, tuple)):
        return [_export_value(v) for v in value]
    if isinstance(value, bytes):
        return {'encoding': 'base64', 'sha256': hashlib.sha256(value).hexdigest(),
                'value': base64.b64encode(value).decode('ascii')}
    return json_value(value)


def _snapshot(db, organisation_id, moment):
    tables = {}
    for table in _tenant_tables(db, for_export=True):
        policy = TENANCY_TABLES[table.name]
        columns = [col for col in table.c if col.name not in policy.secret_columns and not _hold_metadata(col.name)]
        predicate = _predicate(table, organisation_id, for_export=True)
        query = select(*columns).where(predicate).order_by(*table.primary_key)
        # Only the frozen job input carries login consumers. Other session IDs can refer to scheduled shifts.
        omissions = {'input_snapshot': jobs._FILL_OPTIONS_CONSUMERS} if table is m.Job.__table__ else {}
        rows = db.execute(query).mappings()
        if table is m.Outbox.__table__:
            rows = map(project_push_outbox, rows)
        records = [{k: _export_value(v, omit=omissions.get(k)) for k, v in row.items()} for row in rows]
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
    _require_replacement(db, actor, row, 'exported')
    moment = m.now()
    # A late refresh (including after blocked expiry) must not inherit an elapsed deadline.
    settings = db.get_bind().get_execution_options().get('rota_write_settings') or Settings()
    row.retention_until = max(aware(row.retention_until), moment + timedelta(days=_retention_days(settings)))
    try:
        payload, encoded = _snapshot(db, actor.organisation_id, moment)
    except UnsafePushOutbox:
        raise Problem(409, 'CLOSURE_EXPORT_UNSAFE', 'Cannot safely export notification records') from None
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
    if not callable(guard):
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
            except SQLAlchemyError as error:
                raise _failure('purge', 'delete', error) from None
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
    if type(reason) is not str or reason not in (
            'verified_export_missing', 'verified_export_hash_mismatch', 'verified_export_stale',
            *('purge_' + cause for cause in _Reason)):
        raise ValueError('Unknown closure reason')
    row.state, row.revision = 'blocked', row.revision + 1
    _event(db, row, 'blocked', reason=reason)
    return False


def purge_one(engine, *, organisation_id, now=None, deadline=None):
    if not organisation_id or not callable(_hold_guard()):
        return False
    now = now or m.now()
    bound = organisation_engine(engine, organisation_id)
    revision = None
    try:
        with write_transaction(bound, operation='purge', deadline=deadline) as db:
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
            try:
                _fence(db)
            except SQLAlchemyError as error:
                raise _failure('purge', 'fence', error) from None
            try:
                current = _snapshot(db, organisation_id, row.exported_at)[1]
            except UnsafePushOutbox:
                return _block(db, row, 'verified_export_stale')
            if current != row.export_artifact:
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
    except _ClosureFailure as failure:
        # The failed transaction is gone. Never block a concurrently refreshed or re-requested export.
        if revision is None:
            raise
        with write_transaction(bound, operation='blocked', deadline=deadline) as db:
            row = db.scalar(_closure(organisation_id).where(
                m.OrganisationClosure.state == 'pending',
                m.OrganisationClosure.revision == revision).with_for_update())
            if row is not None:
                _block(db, row, 'purge_' + failure.reason)
        return False


def _consistent(db, row, organisation_id):
    """A partial purge or a contradictory tombstone cannot authorise losing evidence."""
    if row.organisation_id != organisation_id or not row.id or aware(row.retention_until) <= aware(row.purge_at):
        return False
    owner = db.execute(select(m.Organisation.id, m.Organisation.closed_at).where(
        m.Organisation.id == organisation_id).with_for_update(skip_locked=True)).one_or_none()
    if owner is None:
        return False
    if row.state == 'purged':
        return (row.purged_at is not None and owner.closed_at is not None
                and aware(row.purged_at) == aware(owner.closed_at) and isinstance(row.deleted_counts, dict))
    return (row.state in ('cancelled', 'blocked', 'pending') and owner.closed_at is None
            and row.purged_at is None and row.deleted_counts is None)


def _artifact_evidence(row):
    return dict(closure_id=row.id, sha256=row.export_sha256, state=row.state,
                exported_at=json_value(row.exported_at), retention_until=json_value(row.retention_until),
                closure_revision=row.revision)


def _artifact_cleared(db, row, organisation_id, *, replacing=False):
    """Caller holds the closure and organisation locks until the replacement or expiry commits."""
    if (row.organisation_id != organisation_id or not row.id or not row.export_artifact
            or not row.exported_at or aware(row.exported_at) >= aware(row.retention_until)
            or hashlib.sha256(row.export_artifact).hexdigest() != row.export_sha256):
        return False
    artifact, evidence = row.export_artifact, _artifact_evidence(row)
    scope = row.id, row.export_sha256
    if not _cleared(db, organisation_id, _retained_guard(), *scope):
        return False
    try:
        with db.begin_nested():
            _fence(db)
    except SQLAlchemyError as error:
        failure = _failure('replacement' if replacing else 'retention_expiry', 'fence', error)
        if failure.reason in (_Reason.DENIED, _Reason.BUSY):
            return False
        raise failure from None
    return (_cleared(db, organisation_id, _retained_guard(), *scope)
            and row.export_artifact == artifact and _artifact_evidence(row) == evidence
            and _consistent(db, row, organisation_id))


def _already_expired(db, row):
    # A missing blob with metadata is ambiguous unless this exact export was retired.
    if row.export_sha256 is None and row.exported_at is None:
        return True
    if not row.export_sha256 or not row.exported_at:
        return False
    event = m.OrganisationClosureEvent
    return db.scalar(select(event.id).where(
        event.organisation_id == row.organisation_id, event.action == 'export_expired',
        event.detail['closure_id'].as_string() == row.id,
        event.detail['sha256'].as_string() == row.export_sha256,
        event.detail['exported_at'].as_string() == json_value(row.exported_at)).limit(1)) is not None


def _require_replacement(db, actor, row, action):
    org = actor.organisation_id
    allowed = _consistent(db, row, org) and (
        _already_expired(db, row) if row.export_artifact is None else _artifact_cleared(db, row, org, replacing=True))
    require(allowed, 'CLOSURE_EXPORT_PROTECTED', 'The previous export cannot be replaced', 409)
    if row.export_artifact is not None:
        _event(db, row, 'export_replaced', actor.identity_id, replacement=action, **_artifact_evidence(row))


def _expire_retained(engine, organisation_id, *, now, deadline=None):
    if not organisation_id or not callable(_retained_guard()):
        return False
    bound = organisation_engine(engine, organisation_id)
    with write_transaction(bound, operation='retention_expiry', deadline=deadline) as db:
        if not _exact_schema(db):
            return False
        row = db.scalar(_closure(organisation_id).where(
            m.OrganisationClosure.state.in_(_EXPIRABLE),
            m.OrganisationClosure.retention_until <= now,
            m.OrganisationClosure.export_artifact.is_not(None)).with_for_update(skip_locked=True))
        if row is None or not _consistent(db, row, organisation_id) or not _artifact_cleared(db, row, organisation_id):
            return False
        evidence = _artifact_evidence(row)
        row.export_artifact = None
        row.revision += 1
        _event(db, row, 'export_expired', **evidence)
        return True


def purge_due(engine, *, stop=None, now=None, one=False, limit=20, budget_seconds=2):
    purge = callable(_hold_guard())
    expire = not one and callable(_retained_guard())
    if not (purge or expire) or limit <= 0 or budget_seconds <= 0 or (stop and stop.asked.is_set()):
        return False
    positions = _single_position if one else _scan_position
    after, resume_expiry, due = positions.get(engine, (None, False, 0))
    resume_expiry = resume_expiry and expire
    if not one and time.monotonic() < due:
        return False
    deadline, moment = time.monotonic() + budget_seconds, now or m.now()
    query = select(m.Organisation.id).order_by(m.Organisation.id).limit(limit)
    if after:
        query = query.where(m.Organisation.id >= after if resume_expiry else m.Organisation.id > after)
    with transaction(engine, deadline=deadline) as db:
        if not _exact_schema(db):
            return False
        ids = list(db.scalars(query))
    worked = False
    for organisation_id in ids:
        if time.monotonic() >= deadline or (stop and stop.asked.is_set()):
            return worked
        # Advance before each attempt so a timeout cannot starve later tenants, or expiry
        # for this tenant when purge consistently consumes the remaining budget.
        if purge and not (resume_expiry and organisation_id == after):
            positions[engine] = (organisation_id, expire, 0)
            if purge_one(engine, organisation_id=organisation_id, now=moment, deadline=deadline):
                if one:
                    return True
                worked = True
        if expire:
            if time.monotonic() >= deadline or (stop and stop.asked.is_set()):
                return worked
            positions[engine] = (organisation_id, False, 0)
            worked = _expire_retained(engine, organisation_id, now=moment, deadline=deadline) or worked
    if len(ids) < limit:
        positions[engine] = (None, False, time.monotonic() + 600)
    return worked

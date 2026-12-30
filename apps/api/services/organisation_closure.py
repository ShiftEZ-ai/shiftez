"""Customer initiated organisation closure, export gating and tenant purge."""
import base64
import hashlib
import json
from datetime import timedelta

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, organisation_engine, transaction
from apps.api.errors import require
from apps.api.serialization import json_value
from packages.contracts.tenancy import TABLES as TENANCY_TABLES

from .organisation_settings import require_editor

CLOSURE_DELETE_BATCH = 500
_CLOSURE_EVIDENCE_TABLES = {'organisations', 'organisation_closures', 'organisation_closure_events', 'record_insertions'}
class PurgeIncomplete(RuntimeError):
    """The tenant could not be completely deleted, so closure must remain blocked."""


def _status(row):
    return {key: json_value(getattr(row, key)) for key in (
        'organisation_id', 'state', 'purge_at', 'retention_until', 'exported_at', 'purged_at', 'export_sha256')}


def _event(db, closure, action, actor_id=None, **detail):
    db.add(m.OrganisationClosureEvent(organisation_id=closure.organisation_id, action=action,
                                      actor_id=actor_id, detail=detail))


def status(db, actor):
    row = db.scalar(select(m.OrganisationClosure).where(m.OrganisationClosure.organisation_id == actor.organisation_id))
    return _status(row) if row else None


def request(db, actor, value, settings):
    require_editor(db, actor)
    require(value.confirmation is True, 'CONFIRMATION_REQUIRED', 'Confirm organisation closure to continue', 409)
    existing = db.scalar(select(m.OrganisationClosure).where(
        m.OrganisationClosure.organisation_id == actor.organisation_id).with_for_update())
    if existing is not None and existing.state in {'pending', 'purging', 'purged'}:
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
    row = db.scalar(select(m.OrganisationClosure).where(
        m.OrganisationClosure.organisation_id == actor.organisation_id).with_for_update())
    require(row is not None, 'CLOSURE_NOT_FOUND', 'No closure is scheduled for this organisation', 404)
    require(row.state == 'pending', 'CLOSURE_NOT_CANCELLABLE', 'This closure can no longer be cancelled', 409)
    row.state = 'cancelled'
    row.revision += 1
    _event(db, row, 'cancelled', actor.identity_id)
    return _status(row)


def _owned_ids(db, organisation_id, department_ids, person_ids, identity_ids):
    """Expand direct tenant ownership through foreign keys, matching the purge graph."""
    owned = {
        'organisations': {organisation_id},
        'departments': set(department_ids),
        'people': set(person_ids),
        'identities': set(identity_ids),
    }
    tables = m.Base.metadata.tables.values()
    for _ in range(len(owned) + len(list(tables)) + 1):
        changed = False
        for table in tables:
            # Platform rows can reference an identity, but that reference does not make the
            # platform row tenant-owned.  The ownership contract is the source of truth here.
            if TENANCY_TABLES[table.name].owner.kind != 'organisation':
                continue
            primary_key = list(table.primary_key.columns)
            for foreign_key in table.foreign_key_constraints:
                elements = list(foreign_key.elements)
                parent_table = elements[0].column.table
                if any(element.column.table is not parent_table for element in elements):
                    continue
                parent_values = owned.get(parent_table.name)
                if not parent_values:
                    continue
                parent_primary_key = list(parent_table.primary_key.columns)
                parent_keys = parent_values if len(parent_primary_key) == 1 else {
                    tuple(value) for value in parent_values
                }
                parent_filter = _key_predicate(parent_primary_key, parent_keys)
                referenced = db.execute(select(*(element.column for element in elements)).where(
                    parent_filter)).all()
                referenced = {row[0] for row in referenced} if len(elements) == 1 else {
                    tuple(row) for row in referenced
                }
                if not referenced:
                    continue
                found = db.execute(select(*primary_key).where(
                    _key_predicate([element.parent for element in elements], referenced))).all()
                if len(primary_key) == 1:
                    found = {row[0] for row in found}
                else:
                    found = {tuple(row) for row in found}
                target = owned.setdefault(table.name, set())
                before = len(target)
                target.update(found)
                changed |= len(target) != before
        if not changed:
            break
    # session_activity deliberately has no foreign key to sessions. It is still tenant-owned by session id.
    session_ids = set(db.scalars(select(m.Session.id).where(m.Session.department_id.in_(department_ids)))) if department_ids else set()
    if session_ids:
        owned['session_activity'] = session_ids
    return owned


def _key_predicate(columns, values):
    """Match scalar or composite keys without binding tuples to scalar IN expressions."""
    if len(columns) == 1:
        return columns[0].in_(values)
    return or_(*(and_(*(column == value for column, value in zip(
        columns, key, strict=False)))
                 for key in values))


def _scope(db, organisation_id):
    departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == organisation_id)))
    people = list(db.scalars(select(m.Person.id).where(m.Person.organisation_id == organisation_id)))
    candidates = set(db.scalars(select(m.RoleBinding.identity_id).where(
        m.RoleBinding.department_id.in_(departments)))) if departments else set()
    if people:
        candidates.update(db.scalars(select(m.Identity.id).where(m.Identity.person_id.in_(people))))
    # An identity may be a member of several organisations. Such an identity and its global account survive this
    # purge, while the target organisation's role binding and tenant rows are still deleted.
    bound = db.execute(select(m.RoleBinding.identity_id, m.Department.organisation_id)
                       .join(m.Department, m.Department.id == m.RoleBinding.department_id)
                       .where(m.RoleBinding.identity_id.in_(candidates))).all() if candidates else []
    shared = {identity_id for identity_id, bound_org in bound if bound_org != organisation_id}
    deletable = candidates - shared
    owned = _owned_ids(db, organisation_id, departments, people, deletable)
    # Tenant-scoped rows keyed only by identity (notifications, delivery state, etc.) still belong to this tenant
    # when the identity is shared. Keep the identity and account records themselves protected below.
    owned['_all_identity_ids'] = candidates
    owned['identities'] = set(deletable)
    return departments, people, deletable, shared, owned


def _tenant_predicates(table, organisation_id, department_ids, person_ids, identity_ids, owned):
    if TENANCY_TABLES[table.name].owner.kind != 'organisation':
        return []
    columns = {column.name for column in table.columns}
    predicates = []
    if 'organisation_id' in columns:
        predicates.append(table.c.organisation_id == organisation_id)
    if 'department_id' in columns and department_ids:
        predicates.append(table.c.department_id.in_(department_ids))
    if 'person_id' in columns and person_ids:
        predicates.append(table.c.person_id.in_(person_ids))
    if 'identity_id' in columns:
        scoped_identity_ids = identity_ids
        if table.name not in {'identities', 'accounts'}:
            scoped_identity_ids = owned.get('_all_identity_ids', identity_ids)
        if scoped_identity_ids:
            predicates.append(table.c.identity_id.in_(scoped_identity_ids))
    primary_key = list(table.primary_key.columns)
    keys = owned.get(table.name)
    if keys:
        predicates.append(_key_predicate(primary_key, keys))
    return predicates


def _export_value(value):
    if isinstance(value, bytes):
        return {'encoding': 'base64', 'sha256': hashlib.sha256(value).hexdigest(),
                'value': base64.b64encode(value).decode('ascii')}
    return json_value(value)


def export(db, actor):
    require_editor(db, actor)
    row = db.scalar(select(m.OrganisationClosure).where(
        m.OrganisationClosure.organisation_id == actor.organisation_id).with_for_update())
    require(row is not None and row.state == 'pending', 'CLOSURE_NOT_PENDING',
            'Schedule closure before requesting the final export', 409)
    departments, people, identities, _shared, owned = _scope(db, actor.organisation_id)
    department_ids = list(departments)
    tables = {}
    for table in m.Base.metadata.tables.values():
        if table.name in _CLOSURE_EVIDENCE_TABLES:
            continue
        predicates = _tenant_predicates(table, actor.organisation_id, department_ids, people, identities, owned)
        if not predicates:
            continue
        records = []
        for values in db.execute(select(table).where(*predicates)).mappings():
            secret_columns = TENANCY_TABLES[table.name].secret_columns
            records.append({key: _export_value(value) for key, value in values.items()
                            if key not in secret_columns})
        if records:
            tables[table.name] = records
    inventory = [{'table': name, 'rows': len(rows)} for name, rows in sorted(tables.items())]
    moment = m.now()
    payload = {'version': 2, 'organisation_id': actor.organisation_id, 'exported_at': moment.isoformat(),
               'inventory': inventory, 'tables': tables}
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode()
    row.exported_at, row.export_sha256, row.export_artifact = moment, hashlib.sha256(encoded).hexdigest(), encoded
    row.revision += 1
    _event(db, row, 'exported', actor.identity_id, sha256=row.export_sha256, tables=len(inventory), bytes=len(encoded))
    return payload, encoded


def _delete_owned_rows(db, organisation_id, department_ids, person_ids, identity_ids, owned):
    excluded = _CLOSURE_EVIDENCE_TABLES
    tables = [table for table in m.Base.metadata.tables.values() if table.name not in excluded]
    counts, errors = {}, []
    for _ in range(len(tables) + 1):
        progress = False
        errors = []
        for table in tables:
            predicates = _tenant_predicates(table, organisation_id, department_ids, person_ids, identity_ids, owned)
            if not predicates:
                continue
            primary_key = list(table.primary_key.columns)
            if not primary_key:
                continue
            selected = list(db.execute(select(*primary_key).where(*predicates).limit(CLOSURE_DELETE_BATCH)))
            if not selected:
                continue
            identity_filters = []
            for values in selected:
                identity_filters.append(and_(*(key == value for key, value in zip(
                    primary_key, values, strict=False))))
            try:
                with db.begin_nested():
                    result = db.execute(delete(table).where(or_(*identity_filters)))
            except IntegrityError:
                errors.append(table.name)
                continue
            deleted = result.rowcount or 0
            if deleted:
                counts[table.name] = counts.get(table.name, 0) + deleted
                progress = True
        if not progress:
            break
    if errors:
        raise PurgeIncomplete(json.dumps({'integrity_errors': sorted(set(errors))}, sort_keys=True))
    return counts


def _remaining_rows(db, organisation_id, department_ids, person_ids, identity_ids, owned):
    remaining = {}
    for table in m.Base.metadata.tables.values():
        if table.name in _CLOSURE_EVIDENCE_TABLES:
            continue
        predicates = _tenant_predicates(table, organisation_id, department_ids, person_ids, identity_ids, owned)
        if not predicates:
            continue
        count = db.scalar(select(func.count()).select_from(table).where(*predicates)) or 0
        if count:
            remaining[table.name] = count
    return remaining


def _mark_blocked(engine, organisation_id, reason):
    bound_engine = organisation_engine(engine, organisation_id)
    with transaction(bound_engine, write=True, context={'operation': 'organisation_closure.blocked'}) as db:
        bind_organisation(db, organisation_id)
        row = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == organisation_id).with_for_update())
        if row is not None and row.state in {'pending', 'purging'}:
            row.state, row.revision = 'blocked', row.revision + 1
            _event(db, row, 'blocked', None, reason=reason)


def _purge_bound(engine, organisation_id, *, now):
    bound_engine = organisation_engine(engine, organisation_id)
    try:
        with transaction(bound_engine, write=True, context={'operation': 'organisation_closure.purge'}) as db:
            # FORCE RLS applies to the closure row itself. Bind before the first closure query.
            bind_organisation(db, organisation_id)
            row = db.scalar(select(m.OrganisationClosure).where(
                m.OrganisationClosure.organisation_id == organisation_id,
                m.OrganisationClosure.state == 'pending',
                m.OrganisationClosure.purge_at <= now).with_for_update(skip_locked=True))
            if row is None:
                return False
            if not row.export_artifact or not row.export_sha256:
                row.state, row.revision = 'blocked', row.revision + 1
                _event(db, row, 'blocked', None, reason='verified_export_missing')
                return False
            if hashlib.sha256(row.export_artifact).hexdigest() != row.export_sha256:
                row.state, row.revision = 'blocked', row.revision + 1
                _event(db, row, 'blocked', None, reason='verified_export_hash_mismatch')
                return False
            try:
                artifact = json.loads(row.export_artifact)
            except (UnicodeDecodeError, json.JSONDecodeError):
                row.state, row.revision = 'blocked', row.revision + 1
                _event(db, row, 'blocked', None, reason='verified_export_invalid')
                return False
            if artifact.get('organisation_id') != organisation_id or not isinstance(artifact.get('tables'), dict):
                row.state, row.revision = 'blocked', row.revision + 1
                _event(db, row, 'blocked', None, reason='verified_export_scope_mismatch')
                return False

            row.state, row.revision = 'purging', row.revision + 1
            db.flush()
            departments, people, identities, shared, owned = _scope(db, organisation_id)
            organisation = db.get(m.Organisation, organisation_id)
            if organisation is None:
                raise PurgeIncomplete('organisation_missing')
            moment = now
            organisation.closed_at, organisation.closed_reason = moment, 'organisation_closed'
            organisation.paused_at, organisation.paused_reason = moment, 'organisation_closed'
            db.flush()
            counts = _delete_owned_rows(db, organisation_id, departments, people, identities, owned)
            remaining = _remaining_rows(db, organisation_id, departments, people, identities, owned)
            if remaining:
                raise PurgeIncomplete(json.dumps({'remaining': remaining, 'shared_identities': len(shared)}, sort_keys=True))
            row.state, row.purged_at, row.deleted_counts = 'purged', moment, counts
            row.revision += 1
            _event(db, row, 'purged', None, deleted_counts=counts, shared_identities=len(shared),
                   retention_until=row.retention_until.isoformat())
            return True
    except (PurgeIncomplete, IntegrityError) as exc:
        _mark_blocked(engine, organisation_id, str(exc) or type(exc).__name__)
        return False


def _organisation_ids(engine):
    # organisations is the platform index and is not tenant-scoped. Every closure query itself is bound below.
    with transaction(engine) as db:
        return list(db.scalars(select(m.Organisation.id).order_by(m.Organisation.id)))


def _expire_retained(engine, organisation_id, *, now):
    bound_engine = organisation_engine(engine, organisation_id)
    with transaction(bound_engine, write=True, context={'operation': 'organisation_closure.retention_expiry'}) as db:
        bind_organisation(db, organisation_id)
        row = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.organisation_id == organisation_id,
            m.OrganisationClosure.state == 'purged',
            m.OrganisationClosure.retention_until <= now,
            m.OrganisationClosure.export_artifact.is_not(None)).with_for_update())
        if row is None:
            return False
        row.export_artifact = None
        row.revision += 1
        _event(db, row, 'export_expired', None, retention_until=row.retention_until.isoformat())
        return True


def purge_one(engine, *, organisation_id=None, now=None):
    moment = now or m.now()
    ids = [organisation_id] if organisation_id is not None else _organisation_ids(engine)
    for current in ids:
        if _purge_bound(engine, current, now=moment):
            return True
    return False


def purge_due(engine):
    moment = m.now()
    worked = False
    for organisation_id in _organisation_ids(engine):
        worked = _purge_bound(engine, organisation_id, now=moment) or worked
        worked = _expire_retained(engine, organisation_id, now=moment) or worked
    return worked

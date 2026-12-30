"""Customer initiated organisation closure, export gating and tenant purge."""
import hashlib
import json
from datetime import timedelta

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError

from apps.api import models as m
from apps.api.db import bind_organisation, transaction
from apps.api.errors import require
from apps.api.serialization import json_value

from .organisation_settings import require_editor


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
        existing.exported_at = existing.export_sha256 = existing.purged_at = existing.deleted_counts = None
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


def export(db, actor):
    require_editor(db, actor)
    row = db.scalar(select(m.OrganisationClosure).where(
        m.OrganisationClosure.organisation_id == actor.organisation_id).with_for_update())
    require(row is not None and row.state == 'pending', 'CLOSURE_NOT_PENDING',
            'Schedule closure before requesting the final export', 409)
    departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == actor.organisation_id)))
    inventory = []
    # Metadata contains intentional department/configuration cycles, so asking SQLAlchemy for a global topological
    # order emits a warning. Export inventory is order-independent and purge uses savepoints for those cycles.
    for table in m.Base.metadata.tables.values():
        columns = {column.name for column in table.columns}
        if 'organisation_id' in columns:
            count = db.execute(select(func.count()).select_from(table).where(
                table.c.organisation_id == actor.organisation_id)).scalar_one()
        elif 'department_id' in columns:
            count = db.execute(select(func.count()).select_from(table).where(
                table.c.department_id.in_(departments))).scalar_one() if departments else 0
        else:
            continue
        inventory.append({'table': table.name, 'rows': count})
    payload = {'version': 1, 'organisation_id': actor.organisation_id,
               'exported_at': m.now().isoformat(), 'inventory': inventory}
    encoded = json.dumps(payload, sort_keys=True, separators=(',', ':'), default=str).encode()
    row.exported_at, row.export_sha256 = m.now(), hashlib.sha256(encoded).hexdigest()
    row.revision += 1
    _event(db, row, 'exported', actor.identity_id, sha256=row.export_sha256, tables=len(inventory))
    return payload, encoded


def _owned_ids(db, organisation_id, department_ids, person_ids, identity_ids):
    """Expand direct tenant ownership through foreign keys, matching the same row graph used by purge."""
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
            primary_key = list(table.primary_key.columns)
            if len(primary_key) != 1:
                continue
            for foreign_key in table.foreign_keys:
                parent_values = owned.get(foreign_key.column.table.name)
                if not parent_values:
                    continue
                found = set(db.scalars(select(primary_key[0]).where(
                    foreign_key.parent.in_(parent_values))))
                target = owned.setdefault(table.name, set())
                before = len(target)
                target.update(found)
                changed |= len(target) != before
        if not changed:
            break
    return owned


def _delete_owned_rows(db, organisation_id, department_ids, person_ids, identity_ids, owned):
    excluded = {'organisations', 'organisation_closures', 'organisation_closure_events', 'record_insertions'}
    tables = [table for table in m.Base.metadata.tables.values() if table.name not in excluded]
    counts = {}
    # Existing schema cycles mean one pass can encounter a parent before a child. Repeat bounded passes until every
    # directly-owned row that can be removed is gone, while savepoints keep an unrelated FK failure local.
    for _ in range(len(tables) + 1):
        progress = False
        for table in tables:
            columns = {column.name for column in table.columns}
            predicates = []
            if 'organisation_id' in columns:
                predicates.append(table.c.organisation_id == organisation_id)
            if 'department_id' in columns and department_ids:
                predicates.append(table.c.department_id.in_(department_ids))
            if 'person_id' in columns and person_ids:
                predicates.append(table.c.person_id.in_(person_ids))
            if 'identity_id' in columns and identity_ids:
                predicates.append(table.c.identity_id.in_(identity_ids))
            primary_key = list(table.primary_key.columns)
            if len(primary_key) == 1 and owned.get(table.name):
                predicates.append(primary_key[0].in_(owned[table.name]))
            if not predicates:
                continue
            try:
                with db.begin_nested():
                    result = db.execute(delete(table).where(*predicates))
            except IntegrityError:
                continue
            deleted = result.rowcount or 0
            if deleted:
                counts[table.name] = counts.get(table.name, 0) + deleted
                progress = True
        if not progress:
            break
    return counts


def purge_one(engine, *, now=None):
    moment = now or m.now()
    with transaction(engine) as db:
        row = db.scalar(select(m.OrganisationClosure).where(
            m.OrganisationClosure.state == 'pending', m.OrganisationClosure.purge_at <= moment,
            m.OrganisationClosure.exported_at.is_not(None)).with_for_update(skip_locked=True))
        if row is None:
            return False
        bind_organisation(db, row.organisation_id)
        row.state = 'purging'
        row.revision += 1
        departments = list(db.scalars(select(m.Department.id).where(m.Department.organisation_id == row.organisation_id)))
        people = list(db.scalars(select(m.Person.id).where(m.Person.organisation_id == row.organisation_id)))
        identity_ids = set(db.scalars(select(m.RoleBinding.identity_id).where(
            m.RoleBinding.department_id.in_(departments)))) if departments else set()
        if people:
            identity_ids.update(db.scalars(select(m.Identity.id).where(m.Identity.person_id.in_(people))))
        identities = list(identity_ids)
        owned = _owned_ids(db, row.organisation_id, departments, people, identities)
        counts = _delete_owned_rows(db, row.organisation_id, departments, people, identities, owned)
        organisation = db.get(m.Organisation, row.organisation_id)
        if organisation is not None:
            organisation.closed_at, organisation.closed_reason = moment, 'organisation_closed'
            organisation.name = 'Closed organisation'
            organisation.paused_at, organisation.paused_reason = moment, 'organisation_closed'
        row.state, row.purged_at, row.deleted_counts = 'purged', moment, counts
        row.revision += 1
        _event(db, row, 'purged', None, deleted_counts=counts, retention_until=row.retention_until.isoformat())
        return True


def purge_due(engine):
    return purge_one(engine)

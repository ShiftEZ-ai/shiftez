"""Read-only purge preflight. Protected keys are blockers, never permission to delete the complement."""
import re
from collections import Counter, defaultdict
from typing import NamedTuple

from sqlalchemy import and_, column, inspect, select, table as sql_table, text

from apps.api import models as m
from packages.contracts.tenancy import TABLES

EVIDENCE_TABLES = frozenset({'organisations', 'organisation_closures', 'organisation_closure_events', 'record_insertions'})


class PurgeIncomplete(RuntimeError):
    """The tenant could not be completely deleted, so closure must remain blocked."""


class InaccessibleScope(PurgeIncomplete):
    """The installed role cannot prove access to the complete tenant scope."""


class Plan(NamedTuple):
    owned: dict[str, set[tuple]]
    protected: dict[str, set[tuple]]


# Unconditional DELETE guards, including the evidence and retirement-only rows in database-roles.sql.
# Compare with the installed triggers before trusting either the list or the database.
_GUARDED = frozenset({
    'audit_events', 'definition_history', 'approvals', 'command_receipts', 'publications',
    'review_decisions', 'swap_events', 'review_routes', 'review_delegations', 'swap_requests',
    'reference_imports', 'source_mappings', 'policy_seed_lines', 'type_lead_ownership',
    'planning_group_versions', 'planning_settings_versions', 'workspace_access_versions',
    'notification_policy_versions', 'notification_preference_versions', 'push_attempts',
    'workspace_fork_bases', 'score_settings_versions', 'workspace_baselines', 'workspace_config_keeps',
    'department_draft_settings', 'workspace_baseline_manifests', 'workspace_baseline_dependencies',
    'publication_rules', 'billing_invoices', 'billing_payments',
})
_DUTIES = {'shifts', 'assignments', 'shift_services'}
_ISSUED = ('published', 'superseded')


def _sqlite_guards(db, activity):
    # The separately attached activity store and connection-local triggers can also affect deletion.
    for schema in {'main', 'temp', activity.schema or 'main'}:
        catalog = sql_table('sqlite_master', column('tbl_name'), column('name'), column('sql'),
                            column('type'), schema=schema)
        query = select(catalog.c.tbl_name, catalog.c.name, catalog.c.sql).where(catalog.c.type == 'trigger')
        for table, name, sql in db.execute(query):
            if re.search(r'\bDELETE\s+ON\b', sql, re.I):
                yield table, name


def postgres_privileges(db):
    """Check the same relations unqualified SQL will reach. Ownership cascades cannot prove access."""
    installed, denied = set(), set()
    for name, readable, deletable in db.execute(text("""
        SELECT relname, pg_table_is_visible(oid) AND has_table_privilege(oid, 'SELECT'),
               has_table_privilege(oid, 'DELETE')
        FROM pg_catalog.pg_class WHERE relnamespace=current_schema()::regnamespace
          AND relkind IN ('r','p','f') AND relname <> 'alembic_version'
    """)):
        installed.add(name)
        policy = TABLES.get(name)
        if policy is None or policy.owner.kind not in ('platform', 'organisation'):
            raise InaccessibleScope()
        if policy.owner.kind == 'platform' and name != m.Identity.__tablename__:
            continue
        if readable is not True or type(deletable) is not bool:
            raise InaccessibleScope()
        if not deletable:
            denied.add(name)
    if installed != TABLES.keys() or m.Base.metadata.tables.keys() != TABLES.keys():
        raise InaccessibleScope()
    return denied


def _check_guards(db, tables):
    connection = db.connection()
    expected = {name for name, policy in TABLES.items() if policy.owner.kind == 'organisation'} - EVIDENCE_TABLES
    if tables.keys() != expected or any(policy.owner.kind not in ('platform', 'organisation') for policy in TABLES.values()):
        raise PurgeIncomplete()
    if connection.dialect.name == 'sqlite':
        if set(inspect(connection).get_table_names()) - {'alembic_version'} != TABLES.keys():
            raise PurgeIncomplete()
        guards = _sqlite_guards(db, tables['session_activity'])
        suffix = '_delete_guard'
        denied = set()
    elif connection.dialect.name == 'postgresql':
        denied = postgres_privileges(db)
        guards = db.execute(text("""
            SELECT c.relname, t.tgname FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid
            WHERE c.relnamespace=current_schema()::regnamespace AND NOT t.tgisinternal
              AND t.tgenabled IN ('O', 'A') AND (t.tgtype & 8) <> 0
        """))
        suffix = '_guard'
    else:
        raise PurgeIncomplete()
    found = Counter()
    for table, name in guards:
        if table in tables:
            if table in _DUTIES and name != table + suffix:
                raise PurgeIncomplete()
            found[table] += 1
    if found != Counter(_GUARDED | _DUTIES):
        raise PurgeIncomplete()
    return denied


class _Link(NamedTuple):
    local: tuple[str, ...]
    parent: str
    remote: tuple[str, ...]


def _links(table, tables):
    # A CASCADE or SET NULL still requires the parent to survive to preserve the original child.
    for fk in table.foreign_key_constraints:
        parent = fk.referred_table.name
        if parent in tables:
            yield _Link(tuple(e.parent.name for e in fk.elements), parent, tuple(e.column.name for e in fk.elements))
        elif parent != 'organisations' and TABLES[parent].owner.kind != 'platform':
            raise PurgeIncomplete()
    policy = TABLES[table.name]
    if policy.logical_key:
        for key, parent in policy.owner.parents:
            yield _Link((key,), parent, ('id',))


def _read_keys(db, org, tables, predicates, links):
    """One projection per table. Include both sides of alternative and composite keys, never row payloads."""
    columns = {name: set(table.primary_key.columns.keys()) for name, table in tables.items()}
    columns['workspaces'].add('status')
    for name, edges in links.items():
        for edge in edges:
            columns[name].update(edge.local)
            columns[edge.parent].update(edge.remote)
    rows = {}
    for name, table in tables.items():
        if 'organisation_id' in table.c:
            columns[name].add('organisation_id')
        required = [key for key in columns[name] if not table.c[key].nullable]
        query = select(*(table.c[key] for key in sorted(columns[name]))).where(predicates[name])
        keys = rows[name] = {}
        for row in db.execute(query).mappings():
            key = tuple(row[c.name] for c in table.primary_key)
            if not key or key in keys or any(row[c] is None for c in required):
                raise PurgeIncomplete()
            # Legacy audit envelopes have no organisation_id. Department ownership still applies.
            if row.get('organisation_id') not in (None, org):
                raise PurgeIncomplete()
            keys[key] = row
    return rows


def _index(rows, columns):
    result = {}
    for key, row in rows.items():
        value = tuple(row[c] for c in columns)
        if value in result or None in value:
            raise PurgeIncomplete()
        result[value] = key
    return result


def _dependencies(rows, links):
    """Resolve every non-null reference inside this tenant, even on a row we expect to delete."""
    indexes = {}
    for name, edges in links.items():
        if not rows[name]:
            continue
        for edge in edges:
            ref = edge.parent, edge.remote
            if ref not in indexes:
                indexes[ref] = _index(rows[edge.parent], edge.remote)
    parents = {}
    for name, keys in rows.items():
        for key, row in keys.items():
            targets = []
            for local, parent, remote in links[name]:
                value = tuple(row[c] for c in local)
                if None in value:  # SQL MATCH SIMPLE, including optional composite links
                    continue
                target = indexes[parent, remote].get(value)
                if target is None:
                    raise PurgeIncomplete()
                targets.append((parent, target))
            if targets:
                parents[name, key] = targets
    return parents


def _protected(rows, parents, linked_people):
    roots = [(name, key) for name in _GUARDED for key in rows[name]]
    roots.extend(('people', (person,)) for person in linked_people)
    issued = set()
    for key, row in rows['workspaces'].items():
        if row['status'] in _ISSUED:
            issued.add(key)
        elif row['status'] not in ('draft', 'submitted', 'approved'):
            raise PurgeIncomplete()
    if any((row['workspace_id'],) not in issued for row in rows['publications'].values()):
        raise PurgeIncomplete()
    # 0002/0003 guard the workspace status, independently of publication.current and of any approval.
    duties = {key for key, row in rows['shifts'].items() if (row['workspace_id'],) in issued}
    roots.extend(('shifts', key) for key in duties)
    for name in ('assignments', 'shift_services'):
        roots.extend((name, key) for key, row in rows[name].items() if (row['shift_id'],) in duties)
    protected = defaultdict(set)
    while roots:
        name, key = roots.pop()
        if key not in rows[name]:
            raise PurgeIncomplete()
        if key not in protected[name]:
            protected[name].add(key)
            roots.extend(parents.get((name, key), ()))
    return dict(protected)


def _check_cascades(db, tables, predicates, owned):
    """A hidden, independently owned child could be changed by a referential action even under RLS."""
    for name, child in tables.items():
        for fk in child.foreign_key_constraints:
            parent = fk.referred_table
            if not fk.ondelete or parent.name not in owned:
                continue
            owner = TABLES[name].owner
            if any(owner.parents == ((e.parent.name, parent.name),) and e.column.name == 'id'
                   for e in fk.elements):
                continue
            if db.connection().dialect.name == 'postgresql' and db.scalar(
                    text('SELECT row_security_active(to_regclass(:name))'), {'name': name}) is not False:
                raise PurgeIncomplete()
            match = and_(*(e.parent == e.column for e in fk.elements))
            outside = select(1).select_from(child.join(parent, match)).where(
                predicates[parent.name], predicates[name].is_not(True))
            if db.scalar(outside.limit(1)):
                raise PurgeIncomplete()


def purge_plan(db, org, tenant_tables, predicate):
    """Only for the locked tenant after schema, hold, fence and artifact checks."""
    if not org or db.info.get('rota_organisation_id') != org:
        raise PurgeIncomplete()
    tables = {t.name: t for t in tenant_tables}
    denied = _check_guards(db, tables)
    predicates = {name: predicate(table, org) for name, table in tables.items()}
    links = {name: tuple(_links(table, tables)) for name, table in tables.items()}
    rows = _read_keys(db, org, tables, predicates, links)
    owned = {name: set(keys) for name, keys in rows.items() if keys}
    if denied.intersection(owned) - _GUARDED:
        raise PurgeIncomplete()
    # The sole platform -> tenant FK. Never pull a platform identity or its other memberships into scope.
    people = tables['people']
    linked = db.scalars(select(people.c.id).where(
        predicates['people'], people.c.id.in_(select(m.Identity.__table__.c.person_id))))
    protected = _protected(rows, _dependencies(rows, links), linked)
    if not protected:
        _check_cascades(db, tables, predicates, owned)
    return Plan(owned, protected)

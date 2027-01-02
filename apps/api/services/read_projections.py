"""Durable read work, stored best-effort; authoritative command checks never consume it."""
import logging
import re
from copy import deepcopy
from sqlite3 import SQLITE_BUSY, SQLITE_LOCKED
from sqlalchemy import column, delete, func, select, text, values as sql_values
from sqlalchemy.exc import OperationalError, SQLAlchemyError, TimeoutError as PoolTimeout
from apps.api import models as m
from apps.api.db import (FrozenJsonObject, _set_organisation, bind_organisation, bump_snapshot_input_revisions,
                         read_side_write, request_database, sqlite_no_busy_wait)
from apps.api.errors import incompatible_supervision, may_hold_new_format, ranked_turn_format
from apps.api.settings import Settings
from apps.api.workspace_baselines import workspace_generation_defaults
from packages.contracts import schemas
from packages.domain.input_manifest import advice_cache_hint, digest


# Shared planning context is eligible for the same audience as published context.
CANONICAL_AUDIENCE = digest(None)
# Part of each stamp and validator that rests on a rota's fingerprint. Raise it when stored fingerprints or checks can be
# wrong although no input moved. 2: a warmed published rota could lack rules added after its draft was made.
FINGERPRINT_VERSION = 2
log = logging.getLogger('rota.read_projections')


def source_identity(db):
    held = db.info.setdefault('read_projection_inputs', {})
    if 'source' not in held:
        from . import catalogue_proof_identity
        held['source'] = catalogue_proof_identity._STARTUP_SOURCE
    return held['source']


def input_stamp(db, workspace, *, for_feasibility=False, context_hint=None):
    from apps.api.snapshots import context_draft_hint, current_toolchain_digest, draft_policy_hint

    # Keep strong references within this transaction (SQLAlchemy's identity map is weak).
    held = db.info.setdefault('read_projection_inputs', {})
    def get(cls, key):
        if (cls, key) not in held:
            held[cls, key] = db.get(cls, key)
        return held[cls, key]
    department = get(m.Department, workspace.department_id)
    org = get(m.Organisation, department.organisation_id)
    # The versioned evaluator/toolchain is the projection contract.  The raw
    # source digest changes on every deployment (including read-only code),
    # which used to discard otherwise valid Postgres projections at restart.
    # Release preparation bumps the evaluator versions when their output
    # changes, so revision-keyed read work survives an API deploy safely.
    policy_basis = draft_policy_hint(workspace)
    context_hint = context_draft_hint(db, workspace) if context_hint is None else context_hint
    # Feasibility excludes run objectives. Retain its existing revision stamp
    # so only the snapshot needs to read the draft baseline.
    return digest([org.input_revision, org.availability_revision,
        workspace.revision, workspace.content_revision, workspace.status,
        department.generation_defaults if for_feasibility else workspace_generation_defaults(db, workspace, department),
        current_toolchain_digest(), *policy_basis.values(), *context_hint.values()])


def fingerprint_stamp(db, workspace, *, context_hint=None):
    """A first baseline capture and expiring projected events need no revision bump."""
    from apps.api.snapshots import _baseline_hint
    from .events import projection_expiry

    stamp = input_stamp(db, workspace, context_hint=context_hint)
    held = db.info.setdefault('read_projection_inputs', {})
    department = held.get((m.Department, workspace.department_id)) or db.get(m.Department, workspace.department_id)
    return digest([FINGERPRINT_VERSION, stamp, _baseline_hint(db, workspace),
                   projection_expiry(db, department.organisation_id), *advice_cache_hint(workspace.status).values()])


# Legacy digests and quoted ETags cannot establish whether the producer observed invalidation.
# Keep the new stamp a valid ETag too: the goals response uses the stored validator directly.
_ORDERED = '"rp1-'
_DIGITS = 56
_STAMP = rf'^{_ORDERED}[0-9a-f]{{{_DIGITS}}}"$'


def _ordered(stamp):
    return stamp is not None and re.fullmatch(_STAMP, stamp) is not None


def ordered_stamp(stamp):
    if _ordered(stamp):
        return stamp
    return _ORDERED + digest(stamp)[:_DIGITS] + '"'


def _personal_rows(organisation_id):
    C, W, D = m.WorkspaceReadProjection.__table__.c, m.Workspace.__table__.c, m.Department.__table__.c
    return C.kind.not_in(NAMELESS) & C.workspace_id.in_(
        select(W.id).where(W.department_id.in_(select(D.id).where(D.organisation_id == organisation_id))))


def has_unverified_projections(db, organisation_id):
    """For erasure verification only. A legacy stamp cannot prove order even if it matches today's inputs."""
    from .audit_log import erased_people

    bind_organisation(db, organisation_id)
    C = m.WorkspaceReadProjection.__table__.c
    legacy = (C.stamp.is_(None) | (func.length(C.stamp) != len(_ORDERED) + _DIGITS + 1)
              | ~C.stamp.regexp_match(_STAMP))
    return db.scalar(select(erased_people(organisation_id).exists() &
                            select(1).where(_personal_rows(organisation_id), legacy).exists()))


def _projection_key(organisation_id):
    # Dedicated organisation scope, independent of the command queue and ordinary input edits.
    return int(digest(['read-projection-invalidation', organisation_id])[:15], 16)


def _sources(ids, organisation_id=None):
    W, D, Org = m.Workspace, m.Department, m.Organisation
    query = (select(W.id, Org.id, Org.input_revision).select_from(W).join(D, D.id == W.department_id)
             .join(Org, Org.id == D.organisation_id).where(W.id.in_(ids)))
    return query.where(Org.id == organisation_id) if organisation_id is not None else query


def _write_batch(connection, audience, kind, values, stamps, seen, source):
    """At most one update and one insert. A vanished or locked observation never becomes a miss."""
    table = m.WorkspaceReadProjection.__table__
    C = table.c
    key = (C.audience == audience, C.kind == kind)
    if source:
        ids = {wid for wid, org, revision in connection.execute(_sources(values, source[0]))
               if (org, revision) == source}
    else:
        ids = set(values)
    refresh = ids.intersection(seen)
    if connection.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
        if refresh:
            refresh = set(connection.scalars(select(C.workspace_id).where(C.workspace_id.in_(refresh), *key)
                                             .with_for_update(skip_locked=True)))
    else:
        from sqlalchemy.dialects.sqlite import insert
    written = 0
    if refresh:
        updates = sql_values(column('wid', C.workspace_id.type), column('observed', C.stamp.type),
                             column('stamp', C.stamp.type), column('value', C.value.type)).data([
            (wid, seen[wid], stamps[wid], values[wid]) for wid in sorted(refresh)]).cte('refresh')
        update = table.update().where(*key, C.workspace_id == updates.c.wid,
            C.stamp.is_not_distinct_from(updates.c.observed)).values(value=updates.c.value, stamp=updates.c.stamp)
        # sqlite3 reports rowcount -1 for a statement starting with WITH.
        written = (len(list(connection.execute(update.returning(1)))) if connection.dialect.name == 'sqlite'
                   else connection.execute(update).rowcount)
    if new := sorted(ids.difference(seen)):
        written += connection.execute(insert(table).values([{'workspace_id': wid, 'audience': audience, 'kind': kind,
            'value': values[wid], 'stamp': stamps[wid]} for wid in new]).on_conflict_do_nothing(
            index_elements=['workspace_id', 'audience', 'kind'])).rowcount
    return written == len(values)


def _incompatible_format(values):
    if schemas.SUPERVISION_WRITES and schemas.CANDIDATE_TIER_WRITES:
        return False
    # A match may be a retired rule or catalogue text. Only the exact checks can refuse a write.
    return may_hold_new_format(values) and (incompatible_supervision(values) or ranked_turn_format(values))


def _store(db, audience, kind, values, stamps, seen, *, source=None):
    """Only refresh rows observed at the same stamp. A miss permits an insert only.

    For personal rows, source is the organisation and input revision *before* building the payload.
    """
    if ((kind not in NAMELESS and (source is None or db.info.get('rota_organisation_id', source[0]) != source[0]))
            or _incompatible_format(values)):
        db.info['read_projection_store_skipped'] = True
        return
    bind = db.get_bind()
    engine = getattr(bind, 'engine', bind)
    seen = seen or {}
    if engine.dialect.name != 'postgresql':
        connection = db.connection()
        raw = connection.connection.driver_connection
        try:
            # In legacy SQLite mode a SELECT may not have started a transaction.
            # Releasing an outermost SAVEPOINT would commit the cache before the caller commits.
            if not raw.in_transaction:
                connection.exec_driver_sql('BEGIN')
            with read_side_write(connection), sqlite_no_busy_wait(connection), connection.begin_nested():
                # Validate in the write snapshot. A concurrent commit after this SELECT makes the
                # upgrade to writer fail with BUSY_SNAPSHOT, handled like any other lost cache race.
                if not _write_batch(connection, audience, kind, values, stamps, seen, source):
                    db.info['read_projection_store_skipped'] = True
        except OperationalError as exc:
            # The low byte is the primary result code, including for SQLITE_BUSY_SNAPSHOT.
            if (getattr(exc.orig, 'sqlite_errorcode', 0) & 0xff) not in {SQLITE_BUSY, SQLITE_LOCKED}:
                raise
            db.info['read_projection_store_skipped'] = True
            log.warning('read_projection_store_skipped', extra={'error_code': type(exc).__name__})
        return
    request_db = request_database.get()
    if request_db is not None:
        # Capture the shared map before viewer decoration. Its database text is the entire deferred value.
        if kind == 'rule_map' and audience == CANONICAL_AUDIENCE:
            try:
                snapshot = {wid: FrozenJsonObject(value) for wid, value in values.items()}
            except (TypeError, ValueError, OverflowError, RecursionError) as exc:
                # Serialization used to fail in the best-effort callback, after the response.
                db.info['read_projection_store_skipped'] = True
                log.warning('read_projection_store_skipped', extra={'error_code': type(exc).__name__})
                return
        else:
            snapshot = deepcopy(values)
        request_db.after_response(_store_postgres, engine, audience, kind, snapshot,
                                  {wid: stamps[wid] for wid in values}, seen, source=source, deferred=True)
    elif not _store_postgres(engine, audience, kind, values, stamps, seen, source=source):
        db.info['read_projection_store_skipped'] = True


def _store_postgres(engine, audience, kind, values, stamps, seen, *, source, deferred=False):
    if kind not in NAMELESS and source is None:
        return
    try:
        with engine.connect() as connection:
            # A reader engine can be read-only or repeatable-read. Recheck in a fresh statement
            # snapshot AFTER the lock, even if an invalidation committed while acquiring it.
            connection.execution_options(postgresql_readonly=False, isolation_level='READ COMMITTED')
            with read_side_write(connection), connection.begin():
                settings = engine.get_execution_options().get('rota_write_settings') or Settings()
                connection.execute(text("SELECT set_config('lock_timeout', :value, true)"),
                                   {'value': f'{settings.command_lock_timeout_ms}ms'})
                if source:
                    _set_organisation(connection, source[0])
                    if not connection.scalar(select(func.pg_try_advisory_xact_lock_shared(_projection_key(source[0])))):
                        return
                return _write_batch(connection, audience, kind, values, stamps, seen, source)
    except SQLAlchemyError as exc:
        # Disposable: the next read recomputes.
        if not deferred and not isinstance(exc, (OperationalError, PoolTimeout)):
            raise
        log.warning('read_projection_store_skipped', extra={'error_code': type(exc).__name__})


# Kinds whose value holds no person's name. `stored_check` repeats the saved check, which owns those words.
NAMELESS = ('fingerprint', 'feasibility_fingerprint', 'review_currency', 'generation_defaults', 'warm', 'stored_check',
            'direct_checks')


def forget_names(db, organisation_id):
    """Order deletion before any later backfill, including inside a bulk command with autoflush disabled."""
    if db.info.get('rota_organisation_id') != organisation_id:
        bind_organisation(db, organisation_id)
    if db.get_bind().dialect.name == 'postgresql':
        db.execute(select(func.pg_advisory_xact_lock(_projection_key(organisation_id)))).close()
    # Same once-per-transaction authority as the Person flush. Never force an intermediate bulk flush.
    bump_snapshot_input_revisions(db, {organisation_id})
    db.execute(delete(m.WorkspaceReadProjection.__table__).where(_personal_rows(organisation_id)))


def department_anchor(db, department_id):
    """Return a stable FK anchor for department-level disposable projections."""
    return db.scalar(select(m.Workspace.id).where(
        m.Workspace.department_id == department_id).order_by(m.Workspace.created_at, m.Workspace.id).limit(1))


def department_audience(db, actor, audience_values=(), *, shared_body=False):
    """Keep personal projections actor-scoped; explicitly shared bodies use effective rights."""
    shared_only = db.info.get('workspace_shared_only', False) if db is not None else False
    if shared_body:
        from packages.contracts.schemas import PERMISSIONS
        reader = sorted(name for name, roles in PERMISSIONS.items() if actor.permits(*roles))
        return digest([actor.department_id, reader, shared_only, *audience_values])
    return digest([actor.identity_id, actor.person_id, sorted(actor.roles), bool(actor.support_grant_id), shared_only, *audience_values])


def cached_department(db, actor, kind, stamp, build, *, audience_values=(), anchor=None, audience=None,
                      source_revision=None):
    """Share an actor-scoped department read across API workers using the existing projection table.

    ``WorkspaceReadProjection`` predates department projections and intentionally
    keeps a workspace FK.  A stable workspace in the department is only storage
    plumbing; the default audience includes the actor and read variant. An explicit
    audience may share a body only after its caller removes personal data. Departments without a
    workspace use the caller's bounded fallback because there is no valid FK
    anchor yet.
    """
    anchor = department_anchor(db, actor.department_id) if anchor is None else anchor
    if anchor is None:
        return build()
    audience = department_audience(db, actor, audience_values) if audience is None else audience
    return cached(db, [anchor], kind, {anchor: stamp}, lambda _anchor: build(), audience=audience,
                  source_revision=source_revision)[anchor]


def cached(db, workspaces, kind, stamps, build=None, *, build_many=None, audience=None, reuse=False,
           source_revision=None):
    """One batch read; misses compute without holding locks and are stored best-effort afterwards.

    Pass `source_revision` when the builder uses inputs already read before this lookup.
    With `reuse`, `build(wid, stale)` also gets this audience's outdated stored value (or None), to keep the parts it
    proves still current."""
    if not workspaces:
        return {}
    if kind not in NAMELESS:
        stamps = {wid: ordered_stamp(stamps[wid]) for wid in workspaces}
    stale = {}
    def acquire(ids):
        if build_many:
            return build_many(ids)
        return {wid: build(wid, stale.get(wid)) if reuse else build(wid) for wid in ids}
    # Activation preparation is a repeatable read.  Consume an already-warmed
    # canonical projection before rebuilding a full rota snapshot; the final
    # writer still rechecks its relational activation stamp.  Misses stay
    # request-local and are deliberately not written from this read path.
    if db.info.get('_activation_read'):
        memo = db.info.setdefault('_activation_projection_cache', {})
        canonical = kind in {'fingerprint', 'feasibility_fingerprint', 'summary_check_v2'}
        activation_audience = CANONICAL_AUDIENCE if canonical else audience
        if activation_audience is None:
            actor = db.info.get('workspace_actor')
            activation_audience = digest([actor.identity_id, sorted(actor.roles),
                                          db.info.get('workspace_shared_only', False)] if actor else None)
        C = m.WorkspaceReadProjection
        rows = {wid: (stamp, value) for wid, stamp, value in db.execute(
            select(C.workspace_id, C.stamp, C.value).where(
                C.workspace_id.in_(workspaces), C.audience == activation_audience, C.kind == kind))}
        missing = [wid for wid in workspaces
                   if (kind, wid, stamps[wid]) not in memo
                   and (wid not in rows or rows[wid][0] != stamps[wid] or rows[wid][1] is None)]
        memo.update({(kind, wid, stamps[wid]): value for wid, value in acquire(missing).items()})
        return {wid: memo[(kind, wid, stamps[wid])] if (kind, wid, stamps[wid]) in memo else rows[wid][1]
                for wid in workspaces}
    if db.connection().info.get('rota_write') or db.new or db.dirty or db.deleted:
        return acquire(workspaces)
    if audience is None:
        actor = db.info.get('workspace_actor')
        audience = digest([actor.identity_id, sorted(actor.roles), db.info.get('workspace_shared_only', False)]
                          if actor else None)
        if kind in {'fingerprint', 'feasibility_fingerprint', 'summary_check_v2'}:
            audience = CANONICAL_AUDIENCE
    # Clean reads can ask for the same projection repeatedly within one transaction
    # (for instance a batch read followed by a single-workspace lookup). Key by
    # individual (audience, kind, wid, stamp) with defensive copies so callers
    # decorating returned payloads cannot poison later hits or shared caches.
    memoize = not db.info.get('_planner_preview') and not db.info.get('_planning_preparation')
    projection_memo = db.info.setdefault('_read_projection_memo', {}) if memoize else None
    if projection_memo is not None:
        unmemoized = list(dict.fromkeys(
            wid for wid in workspaces if (audience, kind, wid, stamps[wid]) not in projection_memo))
    else:
        unmemoized = list(dict.fromkeys(workspaces))
    if not unmemoized:
        return {wid: deepcopy(projection_memo[audience, kind, wid, stamps[wid]]) for wid in workspaces}
    C = m.WorkspaceReadProjection
    stored = select(C.workspace_id, C.stamp, C.value).where(
        C.workspace_id.in_(unmemoized), C.audience == audience, C.kind == kind)
    sources = {}
    if kind in NAMELESS:
        rows = {wid: (stamp, value) for wid, stamp, value in db.execute(stored)}
    else:
        # One visible workspace lookup, even on a miss. Capture before build(), including any
        # nested reads it makes, without locking the reader or refreshing a previously loaded input.
        projection = stored.subquery()
        query = _sources(unmemoized, db.info.get('rota_organisation_id')).outerjoin(
            projection, projection.c.workspace_id == m.Workspace.id).add_columns(*projection.c)
        rows = {}
        for wid, org, revision, found, stamp, value in db.execute(query):
            if found is not None:
                rows[wid] = stamp, value
            held = db.info.get('read_projection_inputs', {}).get((m.Organisation, org))
            if ((source_revision is None or source_revision == revision)
                    and (held is None or held.input_revision == revision)):
                sources[wid] = org, revision
    missing = sorted(wid for wid in unmemoized if wid not in rows or rows[wid][0] != stamps[wid])
    if reuse:
        stale.update((wid, rows[wid][1]) for wid in missing if wid in rows and
                     (kind in NAMELESS or _ordered(rows[wid][0])))
    values = acquire(missing) if missing else {}
    if values and memoize:
        batches = {}
        for wid, value in values.items():
            if kind in NAMELESS or wid in sources:
                batches.setdefault(sources.get(wid), {})[wid] = value
            else:
                db.info['read_projection_store_skipped'] = True
        for source, batch in batches.items():
            _store(db, audience, kind, batch, stamps, {wid: rows[wid][0] for wid in batch if wid in rows},
                   source=source)
    if projection_memo is not None:
        for wid in unmemoized:
            value = values[wid] if wid in values else rows[wid][1]
            projection_memo[audience, kind, wid, stamps[wid]] = deepcopy(value)
        return {wid: deepcopy(projection_memo[audience, kind, wid, stamps[wid]]) for wid in workspaces}
    return {wid: (values[wid] if wid in values else rows[wid][1]) for wid in workspaces}

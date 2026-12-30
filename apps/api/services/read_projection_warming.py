"""Warm one stale workspace per pass; unchanged successes and cooling failures do no work."""
import logging
from weakref import WeakKeyDictionary
from sqlalchemy import and_, case, func, or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, defer

from apps.api import models as m
from apps.api.db import (DatabaseWriteDeferred, DatabaseWriteTimeout, DatabaseWriterBusy, bind_organisation,
                         bind_worker_queue_scope, organisation_engine, transaction)
from apps.api.settings import Settings
from apps.api.snapshots import _baseline_hint, current_toolchain_digest
from apps.api.workspace_baselines import latest_baseline_id
from packages.domain.input_manifest import digest
from packages.domain.time import LocalTimeChoiceMismatch, LocalTimeUnresolved, zone_info
from .events import projection_expiry
from .read_projections import cached, fingerprint_stamp, source_identity, CANONICAL_AUDIENCE, FINGERPRINT_VERSION
from .schedule import LIVE

log = logging.getLogger('rota.worker')


def warm_process(engine):
    """Prime one API process using shared definitions and read-only SQL."""
    from apps.api.auth import prepare_session_reads
    from apps.api.serialization import record
    from packages.contracts.schemas import TypeDefinition, table_condition_registry
    from packages.domain.rule_lines import prepare_catalogue_rule

    m.Base.registry.configure()
    TypeDefinition.model_rebuild()
    table_condition_registry()
    with Session(engine, autoflush=False) as db:
        # Startup has no selected tenant. Catalogue policies are the one intentional
        # worker discovery read. Session SQL is primed below in each tenant context.
        if engine.dialect.name == 'postgresql':
            db.execute(text('SET TRANSACTION READ ONLY'))
        bind_worker_queue_scope(db)
        # Scan active department definitions once. Exclude draft-owned rules and retired history.
        policies = db.scalars(select(m.Policy).where(m.Policy.status == 'active', m.Policy.kind == 'catalogue',
            m.Policy.definition['workspace_id'].as_string().is_(None)).execution_options(yield_per=100))
        for policy in policies:
            prepare_catalogue_rule(record(policy))
        organisation_ids = list(db.scalars(select(m.Organisation.id)))
    for organisation_id in organisation_ids:
        with Session(engine, autoflush=False) as db:
            if engine.dialect.name == 'postgresql':
                db.execute(text('SET TRANSACTION READ ONLY'))
            bind_organisation(db, organisation_id)
            prepare_session_reads(db)


# An idle pass looks in this many organisations and goes on from there in the next one.
ORGANISATIONS_PER_PASS = 16
_last_warmed = WeakKeyDictionary()  # engine -> the organisation the last pass ended at


def _organisations(engine):
    with transaction(engine) as db:
        bind_worker_queue_scope(db)
        return list(db.execute(
            select(m.Organisation.id, m.Organisation.timezone)
            .where(m.Organisation.paused_at.is_(None))
            .order_by(m.Organisation.id)
        ))


def _warm_priority(today):
    """Order stale workspaces: today's current published rotas, active drafts by recent activity, then older rotas."""
    W, P = m.Workspace, m.Publication
    current_published_today = and_(
        W.status == 'published',
        P.id.is_not(None),
        P.starts_on <= today,
        func.coalesce(P.effective_until, P.ends_on) > today,
    )
    tier = case(
        (current_published_today, 0),
        (W.status.in_(LIVE), 1),
        else_=2,
    )
    latest_edit = (
        select(func.max(m.ChangeSet.created_at))
        .where(m.ChangeSet.workspace_id == W.id)
        .correlate(W)
        .scalar_subquery()
    )
    activity_at = func.coalesce(P.created_at, W.submitted_at, latest_edit, W.created_at)
    return (tier, activity_at.desc(), W.id)


def warm_one(engine, *, settings=None):
    """Warm one stale workspace, if the organisations of this pass have any."""
    organisations, last = _organisations(engine), _last_warmed.get(engine, '')
    turn = [row for row in organisations if row[0] > last] + [row for row in organisations if row[0] <= last]
    for organisation_id, timezone in turn[:ORGANISATIONS_PER_PASS]:
        _last_warmed[engine] = organisation_id
        warmed = _warm_organisation(engine, organisation_id, timezone=timezone, settings=settings)
        if warmed is not None:
            return warmed
    return False


def _warm_organisation(engine, organisation_id, *, timezone=None, cursor_key='workspaces', blocking=False, settings=None):
    """Warm the organisation's next stale workspace: None if it has none, False if that failed or another warmer is busy.

    Every reader shares what is stored, so it is worked out with the published rules they can read."""
    engine = organisation_engine(engine, organisation_id)
    settings = settings or engine.get_execution_options().get('rota_write_settings') or Settings()
    reader = engine.execution_options(isolation_level='REPEATABLE READ') if engine.dialect.name == 'postgresql' else engine
    failed, report_failure = None, False
    with transaction(reader) as db:
        W, D, O, C = m.Workspace, m.Department, m.Organisation, m.WorkspaceReadProjection
        B, P = m.WorkspaceBaseline, m.Publication
        today = m.now().astimezone(zone_info(timezone)).date() if timezone else m.now().date()
        compiler = current_toolchain_digest()
        fields = {'input': O.input_revision, 'availability': O.availability_revision,
                  'workspace': W.revision, 'content': W.content_revision, 'department': D.revision}
        # Revisit live reviews warmed before the worker stored their review currency.
        fields['review_fingerprint'] = case((W.status.in_(('submitted', 'approved')), 2))
        # A source digest changes on every deployment, including API-only
        # changes that cannot alter evaluator output.  The release-versioned
        # toolchain is the durable projection contract; keep warm rows across
        # deploys and rebuild only when that contract or data revisions move.
        # A missing source is retryable state for a row that failed before its source was captured;
        # a valid stored source remains warm across deployments.
        failure = C.value['failure']
        retry_at = failure['retry_at'].as_float()
        retry_due = retry_at <= m.now().timestamp()
        source_missing = C.value['source'].as_string().is_(None)
        stale = [C.stamp.is_(None), C.value.is_(None),
                 source_missing if blocking else and_(source_missing, or_(retry_at.is_(None), retry_due)),
                 C.value['toolchain'].as_string().is_distinct_from(compiler),
                 # Older receipts cannot prove clock currency, even for drafts without a baseline.
                 C.value['fingerprint_version'].as_integer().is_distinct_from(FINGERPRINT_VERSION),
                 C.value['baseline_id'].as_string().is_distinct_from(B.id),
                 C.value['baseline_hash'].as_string().is_distinct_from(B.payload_hash),
                 C.value['events_until'].as_float() <= m.now().timestamp()]
        stale += [C.value[key].as_integer().is_distinct_from(column) for key, column in fields.items()]
        # Failure receipts are disposable maintenance state, never successful read projections.
        stale.append(failure['error_code'].as_string().is_not(None) if blocking else
                     retry_due)
        query = select(W).options(defer(W.validation), defer(W.review_snapshot)).join(D).join(O).outerjoin(
            B, B.id == latest_baseline_id()).outerjoin(
            P, and_(P.workspace_id == W.id, P.current.is_(True))).outerjoin(C,
            (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'warm')).where(
            W.archived_at.is_(None), O.id == organisation_id, O.paused_at.is_(None), or_(*stale)).order_by(
            *_warm_priority(today)).limit(1)
        workspace = db.scalar(query)
        if workspace is None:
            return None
        source = source_identity(db)
        if engine.dialect.name == 'postgresql':
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        # Only background warmers share this row; no interactive writer waits on it.
        Cursor = m.ReadProjectionWarmCursor
        if db.get(Cursor, cursor_key) is None:
            db.execute(insert(Cursor).values(key=cursor_key).on_conflict_do_nothing(index_elements=['key']))
        if db.scalar(select(Cursor).where(Cursor.key == cursor_key).with_for_update(skip_locked=not blocking)) is None:
            return False
        baseline_id, baseline_hash = _baseline_hint(db, workspace)
        department = db.get(D, workspace.department_id)
        organisation = db.get(O, department.organisation_id)
        under_review = workspace.status in ('submitted', 'approved')
        revisions = {'input': organisation.input_revision, 'availability': organisation.availability_revision,
            'workspace': workspace.revision, 'content': workspace.content_revision, 'department': department.revision,
            'review_fingerprint': 2 if under_review else None,
            'fingerprint_version': FINGERPRINT_VERSION,
            'baseline_id': baseline_id, 'baseline_hash': baseline_hash,
            'source': source, 'toolchain': compiler}
        previous = db.scalar(select(C.value).where(C.workspace_id == workspace.id,
            C.audience == CANONICAL_AUDIENCE, C.kind == 'warm')) or {}
        expiry = previous.get('events_until')
        previous_failure = (previous.get('failure') or {}) if (
            (expiry is None or expiry > m.now().timestamp())
            and all(previous.get(key) == value for key, value in revisions.items())) else {}
        if blocking and previous_failure.get('retry_at', 0) > m.now().timestamp():
            raise RuntimeError(f"Read projection warming failed for {workspace.id} "
                               f"({previous_failure['projection_kind']}: {previous_failure['error_code']}); retry pending")
        from .workspace_reads import stored_checks
        from .rota_summary import summary_check
        from apps.api.snapshots import REVIEW_CURRENCY_PROJECTION, fingerprints
        stage = 'source_identity'
        try:
            # Roll back partial local cache writes, but commit a failed-attempt receipt outside the savepoint.
            with db.begin_nested():
                if source is None:
                    raise RuntimeError('Source changed since startup; restart before warming projections')
                stage = 'fingerprint_stamp'
                revisions['events_until'] = projection_expiry(db, organisation.id)
                stamp = fingerprint_stamp(db, workspace)
                stage = 'stored_check'
                check = stored_checks(db, [workspace])
                stage = 'fingerprint'
                tokens = fingerprints(db, [workspace], checks=check, review=under_review)
                if under_review:
                    # Save both projections even when the stored check's hint resolved them.
                    cached(db, [workspace.id], REVIEW_CURRENCY_PROJECTION, {workspace.id: stamp},
                           lambda wid: tokens[wid], audience=CANONICAL_AUDIENCE)
                    cached(db, [workspace.id], 'fingerprint', {workspace.id: stamp}, lambda wid: tokens[wid][0])
                stage = 'summary_check'
                full = tokens[workspace.id][0] if under_review else tokens[workspace.id]
                summary_check(db, workspace, current_fingerprint=full)
        except (SQLAlchemyError, DatabaseWriteDeferred, DatabaseWriteTimeout, DatabaseWriterBusy):
            raise  # Connection/transaction failures belong to the worker's database retry policy.
        except Exception as exc:
            stamp = digest(revisions)
            failed = (type(exc), exc, exc.__traceback__)
            origin = exc.__traceback__
            while origin.tb_next is not None:
                origin = origin.tb_next
            location = {'module': origin.tb_frame.f_globals.get('__name__'),
                        'function': origin.tb_frame.f_code.co_name, 'line': origin.tb_lineno}
            # Keep the warm receipt and retry identity stable across richer clock editor diagnostics.
            error_code = 'ValueError' if isinstance(exc, (LocalTimeUnresolved, LocalTimeChoiceMismatch)) else type(exc).__name__
            identity = digest([stage, error_code, location])
            retry_seconds = min(settings.worker_projection_retry_max_seconds,
                max(settings.worker_projection_retry_seconds, previous_failure.get('retry_seconds', 0) * 2))
            report_failure = identity != previous_failure.get('identity')
            revisions['failure'] = {'identity': identity, 'error_code': error_code,
                'projection_kind': stage, 'error_location': location, 'retry_seconds': retry_seconds,
                'retry_at': m.now().timestamp() + retry_seconds}
        if db.info.get('read_projection_store_skipped'):
            # A reader that lost the SQLite write race cannot publish a successful warm receipt.
            if blocking:
                raise RuntimeError('Read projection warming could not store a projection')
            return False
        value = dict(workspace_id=workspace.id, audience=CANONICAL_AUDIENCE, kind='warm', stamp=stamp, value=revisions)
        db.execute(insert(C).values(**value).on_conflict_do_update(
            index_elements=['workspace_id', 'audience', 'kind'], set_={'stamp': stamp, 'value': revisions}))
    if report_failure:
        log.warning('read_projection_warm_failed', exc_info=failed, extra={
            'workspace_id': workspace.id, 'projection_kind': stage, 'input_stamp': stamp,
            **{key: revisions['failure'][key] for key in ('error_code', 'error_location', 'retry_seconds')}})
    if failed and blocking:
        raise failed[1].with_traceback(failed[2])
    return failed is None


def warm_all(engine, *, settings=None):
    """Drain current stale revisions; subsequent calls are read-only until inputs move."""
    count = 0
    for organisation_id, timezone in _organisations(engine):
        while _warm_organisation(engine, organisation_id, timezone=timezone, cursor_key='deployment', blocking=True, settings=settings):
            count += 1
    return count

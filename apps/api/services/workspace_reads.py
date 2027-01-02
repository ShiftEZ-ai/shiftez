"""Compact stored-check metadata; one owner for write-time and legacy streaming projection."""
from collections import OrderedDict
from functools import cache
import hashlib
import pickle
from threading import Lock
from types import SimpleNamespace
from weakref import ref
from zoneinfo import ZoneInfo

from sqlalchemy import Integer, String, and_, bindparam, case, cast, exists, func, inspect, literal, or_, select, true, union_all
from sqlalchemy.orm import defer, object_session
from apps.api import models as m
from apps.api.snapshots import (DRAFT_POLICY_BASIS, REVIEW_CURRENCY_PROJECTION, UNPUBLISHED_ROTA_STATES,
                                context_draft_hint, current_toolchain_digest, draft_policy_hint)
from packages.domain.input_manifest import advice_cache_hint, digest
from .planning import health
from .conditional_reads import revision_etag, row_revision_stamp
from .read_projections import _store, source_identity, CANONICAL_AUDIENCE, FINGERPRINT_VERSION


def fingerprint_environment(db, actor, workspace=None):
    """Inputs that can change without moving a workspace or organisation revision."""
    from apps.api.snapshots import _baseline_hint
    from apps.api.publication_rules import SUPPORTED
    from .events import projection_expiry

    baseline = _baseline_hint(db, workspace) if workspace is not None else None
    return digest([FINGERPRINT_VERSION, current_toolchain_digest(), SUPPORTED,
                   projection_expiry(db, actor.organisation_id), baseline,
                   *advice_cache_hint(workspace.status if workspace is not None else 'draft').values()])


def stored_check_stamp(workspace_id):
    return select(m.WorkspaceReadProjection.stamp).where(
        m.WorkspaceReadProjection.workspace_id == workspace_id,
        m.WorkspaceReadProjection.audience == CANONICAL_AUDIENCE,
        m.WorkspaceReadProjection.kind == 'stored_check').correlate_except(m.WorkspaceReadProjection).scalar_subquery()


_FAST_ETAG_KIND_NAMES = (
    'approvals',
    'review_decisions',
    'change_sets',
    'fork_base',
    'access_versions',
    'swaps',
    'change_lists',
    'audit_events',
    'review_routes',
    'review_delegations',
    'publications',
    'planning_settings',
    'planning_groups',
    'dept_change_lists',
    'definition_history',
)


@cache
def _fast_etag_metadata_query():
    """Static 15-table metadata revision union; built once so hot reads only bind parameters."""
    workspace_id, department_id = bindparam('workspace_id'), bindparam('department_id')
    workspace_tables = (
        (m.Approval, m.Approval.workspace_id),
        (m.ReviewDecision, m.ReviewDecision.workspace_id),
        (m.ChangeSet, m.ChangeSet.workspace_id),
        (m.WorkspaceForkBase, m.WorkspaceForkBase.workspace_id),
        (m.WorkspaceAccessVersion, m.WorkspaceAccessVersion.workspace_id),
        (m.SwapRequest, m.SwapRequest.workspace_id),
        (m.PublicationChangeList, m.PublicationChangeList.workspace_id),
    )
    metadata_queries = [
        select(literal(index).label('kind'), func.max(cls.revision).label('revision'),
               func.max(cls.created_at).label('created_at')).where(column == workspace_id)
        for index, (cls, column) in enumerate(workspace_tables)
    ]
    dept_tables = (
        (m.AuditEvent, func.max),
        (m.ReviewRoute, func.max),
        (m.ReviewDelegation, func.max),
        (m.Publication, func.max),
        (m.PlanningSettingsVersion, func.max),
        (m.PlanningGroupVersion, func.sum),
        (m.PublicationChangeList, func.sum),
        (m.DefinitionHistory, func.sum),
    )
    for offset, (cls, rev_agg) in enumerate(dept_tables):
        query = select(literal(len(workspace_tables) + offset).label('kind'), rev_agg(cls.revision).label('revision'),
                       func.max(cls.created_at).label('created_at')).where(cls.department_id == department_id)
        if cls is m.AuditEvent:
            query = query.where(cls.target_id == workspace_id)
        metadata_queries.append(query)
    return union_all(*metadata_queries)


def _row_stamp_value_for_dialect(dialect_name, *columns):
    """Encode composite row columns into a collision-free value for row_revision_stamp()."""
    if dialect_name == 'sqlite':
        return func.json_array(*columns).label('revision')
    return cast(func.json_build_array(*columns), String).label('revision')


def _row_stamp_value(db, *columns):
    """Encode composite row columns into a collision-free value for row_revision_stamp()."""
    return _row_stamp_value_for_dialect(db.get_bind().dialect.name, *columns)


def _workspace_identity_ids(workspace):
    """Collect identity IDs directly referenced on the already-loaded workspace row."""
    ids = {
        ident
        for ident in (workspace.archived_by, workspace.created_by, workspace.last_edited_by)
        if isinstance(ident, str) and ident
    }
    for rows in (workspace.rule_adjustments, workspace.target_overrides, workspace.accepted_issues):
        if isinstance(rows, list):
            for row in rows:
                if isinstance(row, dict) and isinstance(row.get('by'), str) and row['by']:
                    ids.add(row['by'])
    if isinstance(workspace.return_note, dict) and isinstance(workspace.return_note.get('by'), str) and workspace.return_note['by']:
        ids.add(workspace.return_note['by'])
    return ids


def _remember_no_recurring_blockers(db, organisation_id, has_blockers):
    if not has_blockers:
        db.info.setdefault('read_projection_inputs', {})['event_expiry', db.get_transaction(), organisation_id] = None


def _job_totals_subquery(db, *, department_id=None, workspace_id=None, now=None):
    from .job_slots import expired_validation
    scope = (m.Job.department_id == department_id if department_id is not None
             else m.Job.workspace_id == workspace_id)
    return select(
        func.count(m.Job.id).label('job_count'),
        func.coalesce(func.sum(m.Job.revision), 0).label('job_rev_sum'),
        func.max(m.Job.revision).label('job_rev_max'),
        func.max(m.Job.created_at).label('job_created_max'),
        func.count().filter(expired_validation(db, now)).label('job_expired'),
    ).where(scope).subquery()


def fast_etag(db, actor, workspace, *, include_check_state=False, include_job_state=False, metadata_out=None):
    """Validate detail and Fix list reads before acquiring a full scheduling snapshot."""
    from apps.api.snapshots import remember_baseline_hint
    from apps.api.workspace_baselines import _latest_ordering
    from .events import recurring_blockers

    department, organisation, B = m.Department, m.Organisation, m.WorkspaceBaseline
    latest_baseline = (
        select(B.id.label('baseline_id'), B.payload_hash.label('baseline_hash'))
        .where(B.workspace_id == workspace.id)
        .order_by(*_latest_ordering())
        .limit(1)
        .subquery()
    )
    has_blockers_col = exists(recurring_blockers(actor.organisation_id).with_only_columns(literal(1))).label('has_blockers')
    RB, I, W, A = m.RoleBinding, m.Identity, m.Workspace, m.WorkspaceAccessVersion
    role_bindings_stamp = row_revision_stamp(
        db,
        select(
            RB.id,
            _row_stamp_value(db, RB.revision, RB.identity_id, RB.revoked, RB.role, RB.starts_on, RB.ends_on),
        ).where(RB.department_id == actor.department_id),
    )
    dept_identity_ids = select(RB.identity_id).where(RB.department_id == actor.department_id)
    explicit_identity_ids = _workspace_identity_ids(workspace)
    identity_scope = (
        or_(I.id.in_(dept_identity_ids), I.id.in_(sorted(explicit_identity_ids)))
        if explicit_identity_ids
        else I.id.in_(dept_identity_ids)
    )
    identities_stamp = row_revision_stamp(
        db,
        select(
            I.id,
            _row_stamp_value(db, I.revision, I.display_name, I.disabled, I.person_id),
        ).where(identity_scope),
    )
    siblings_stamp = row_revision_stamp(
        db,
        select(
            W.id,
            _row_stamp_value(
                db,
                W.revision, W.status, W.archived_at, W.starts_on, W.ends_on,
                W.access_version_id, W.context_draft_id, A.purpose, A.revision,
            ),
        )
        .select_from(W)
        .outerjoin(A, A.id == W.access_version_id)
        .where(
            W.department_id == workspace.department_id,
            or_(
                and_(W.starts_on < workspace.ends_on, W.ends_on > workspace.starts_on),
                W.context_draft_id == workspace.id,
            ),
        ),
    )
    columns = [
        stored_check_stamp(workspace.id),
        department.revision, department.catalogue_revision, department.leave_reason_display,
        organisation.revision, organisation.input_revision, organisation.availability_revision, organisation.timezone,
        latest_baseline.c.baseline_id, latest_baseline.c.baseline_hash, has_blockers_col,
        role_bindings_stamp, identities_stamp, siblings_stamp,
    ]
    if workspace.base_publication_id:
        columns.append(
            select(m.Publication.effective_until).where(
                m.Publication.id == workspace.base_publication_id).scalar_subquery()
        )
    query = (
        select(*columns)
        .select_from(department)
        .join(organisation, organisation.id == department.organisation_id)
        .outerjoin(latest_baseline, true())
        .where(department.id == workspace.department_id)
    )
    if include_job_state:
        jobs = _job_totals_subquery(db, workspace_id=workspace.id)
        query = query.add_columns(
            jobs.c.job_count, jobs.c.job_rev_sum, jobs.c.job_rev_max, jobs.c.job_created_max, jobs.c.job_expired
        ).join(jobs, true())
    row = db.execute(query).one()
    validation_stamp = row[0]
    dept_rev, dept_cat_rev, leave_display = row[1], row[2], row[3]
    org_rev, org_in_rev, org_avail_rev, timezone = row[4], row[5], row[6], row[7]
    baseline_id, baseline_hash, has_blockers = row[8], row[9], bool(row[10])
    role_bindings_val, identities_val, siblings_val = row[11], row[12], row[13]
    cursor = 14
    base_until = None
    if workspace.base_publication_id:
        base_until = row[cursor]
        cursor += 1
    job_state = tuple(row[cursor:cursor + 5]) if include_job_state else None
    remember_baseline_hint(db, workspace, baseline_id, baseline_hash)
    _remember_no_recurring_blockers(db, actor.organisation_id, has_blockers)
    # What is said of a rule can change with the department's day (duty_relative.rota_notices).
    parent_revisions = [
        dept_rev, dept_cat_rev, leave_display,
        org_rev, org_in_rev, org_avail_rev,
        actor.support_grant_id is not None,  # it reads leave in other words
        str(m.now().astimezone(ZoneInfo(timezone)).date()),
        role_bindings_val, identities_val, siblings_val,
    ]
    if validation_stamp is None:
        # Legacy rows may lack the projection; use the writer's full validation stamp.
        validation_stamp = check_stamp(db, workspace)
    stamp = [REVIEW_CURRENCY_PROJECTION, workspace.revision, workspace.content_revision, workspace.status,
             workspace.name, workspace.archived_at, workspace.archived_by, workspace.rule_adjustments,
             workspace.target_overrides, workspace.accepted_issues, workspace.return_note,
             validation_stamp, fingerprint_environment(db, actor, workspace), *parent_revisions,
             *draft_policy_hint(workspace).values(),
             *context_draft_hint(db, workspace).values()]
    if workspace.base_publication_id:
        from .rota_summary import display_contract
        stamp.extend((display_contract(), workspace.base_publication_id, base_until))
    if include_check_state:
        from .rota_summary import validation_job_stamp
        stamp.append(validation_job_stamp(db, workspace_id=workspace.id))
    if include_job_state:
        stamp.append(job_state)
    rows = sorted(db.execute(_fast_etag_metadata_query(), {
        'workspace_id': workspace.id,
        'department_id': actor.department_id,
    }))
    if metadata_out is not None:
        for kind_idx, revision, created_at in rows:
            metadata_out[_FAST_ETAG_KIND_NAMES[kind_idx]] = (revision is not None or created_at is not None)
    stamp.extend((revision, created_at) for _, revision, created_at in rows)
    has_fork = any(_FAST_ETAG_KIND_NAMES[kind_idx] == 'fork_base' and (rev is not None or at is not None)
                   for kind_idx, rev, at in rows)
    parent = (db.execute(select(m.Workspace.revision, m.Workspace.content_revision).join(
        m.WorkspaceForkBase, m.Workspace.id == m.WorkspaceForkBase.source_workspace_id).where(
            m.WorkspaceForkBase.workspace_id == workspace.id)).first() if has_fork else None)
    stamp.append(tuple(parent) if parent is not None else None)
    return revision_etag("workspace-detail-v3", workspace.id, actor.organisation_id, actor.department_id,
                        actor.identity_id, actor.person_id, sorted(actor.roles), actor.is_test, stamp)


def part_etag(db, actor, workspace, query, settings):
    """Single-query revision validator for windowed `part=shifts` and `part=validation` reads."""
    from apps.api.snapshots import remember_baseline_hint
    from apps.api.workspace_baselines import _latest_ordering
    from packages.domain.validation import ENGINE_VERSION
    from .events import recurring_blockers
    from .rota_summary import display_contract, live_amendment

    is_validation = query.part == 'validation'
    amendment_live = is_validation and live_amendment(workspace)
    department, organisation, W = m.Department, m.Organisation, m.Workspace
    dept_workspaces = (
        select(
            func.count(W.id).label('ws_count'),
            func.coalesce(func.sum(W.revision), 0).label('ws_rev_sum'),
            func.max(W.revision).label('ws_rev_max'),
        )
        .where(W.department_id == workspace.department_id)
        .subquery()
    )
    columns = [
        department.revision, department.catalogue_revision, department.leave_reason_display,
        organisation.revision, organisation.input_revision, organisation.availability_revision,
        organisation.timezone, organisation.week_start,
        dept_workspaces.c.ws_count, dept_workspaces.c.ws_rev_sum, dept_workspaces.c.ws_rev_max,
    ]
    if is_validation:
        columns.append(stored_check_stamp(workspace.id))
    pub_scope = workspace.base_publication_id is not None or workspace.status == 'published'
    if pub_scope:
        if workspace.base_publication_id:
            pub_until = select(m.Publication.effective_until).where(
                m.Publication.id == workspace.base_publication_id).scalar_subquery()
        else:
            pub_until = select(m.Publication.effective_until).where(
                m.Publication.workspace_id == workspace.id).order_by(
                m.Publication.sequence.desc()).limit(1).scalar_subquery()
        columns.append(pub_until)
    stmt = (
        select(*columns)
        .select_from(department)
        .join(organisation, organisation.id == department.organisation_id)
        .join(dept_workspaces, true())
        .where(department.id == workspace.department_id)
    )
    if amendment_live:
        B = m.WorkspaceBaseline
        latest_baseline = (
            select(B.id.label('baseline_id'), B.payload_hash.label('baseline_hash'))
            .where(B.workspace_id == workspace.id)
            .order_by(*_latest_ordering())
            .limit(1)
            .subquery()
        )
        has_blockers_col = exists(recurring_blockers(actor.organisation_id).with_only_columns(literal(1)))
        stmt = stmt.add_columns(
            latest_baseline.c.baseline_id, latest_baseline.c.baseline_hash, has_blockers_col
        ).outerjoin(latest_baseline, true())

    row = db.execute(stmt).one()
    dept_rev, dept_cat_rev, leave_display = row[0], row[1], row[2]
    org_rev, org_in_rev, org_avail_rev, timezone, week_start = row[3], row[4], row[5], row[6], row[7]
    ws_agg = (row[8], row[9], row[10])
    cursor = 11
    validation_stamp = None
    if is_validation:
        validation_stamp = row[cursor]
        cursor += 1
        if validation_stamp is None:
            validation_stamp = check_stamp(db, workspace)
    base_until = None
    if pub_scope:
        base_until = row[cursor]
        cursor += 1
    amendment_extra = None
    if amendment_live:
        baseline_id, baseline_hash, has_blockers = row[cursor], row[cursor + 1], bool(row[cursor + 2])
        remember_baseline_hint(db, workspace, baseline_id, baseline_hash)
        _remember_no_recurring_blockers(db, actor.organisation_id, has_blockers)
        amendment_extra = (
            fingerprint_environment(db, actor, workspace),
            display_contract(),
            *draft_policy_hint(workspace).values(),
            *context_draft_hint(db, workspace).values(),
        )
    today = str(m.now().astimezone(ZoneInfo(timezone)).date())
    # Published shifts can project qualified lead marks before returning this page.
    live_marks = query.part == 'shifts' and workspace.status in ('published', 'superseded')
    return revision_etag(
        "workspace-part-v3", *([ENGINE_VERSION] if live_marks else []),
        workspace.id, workspace.revision, workspace.content_revision, workspace.status,
        workspace.starts_on, workspace.ends_on, workspace.archived_at,
        workspace.base_publication_id, workspace.replaces_publication_id,
        actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
        sorted(actor.roles), actor.is_test, actor.support_grant_id is not None,
        query.model_dump(mode="json"), settings.workspace_read_max_days, settings.workspace_read_page_size,
        dept_rev, dept_cat_rev, leave_display,
        org_rev, org_in_rev, org_avail_rev, timezone, week_start, today,
        ws_agg, validation_stamp, base_until, amendment_extra,
    )


def _collection_row_revision_stamp(db, actor):
    from apps.api.workspace_baselines import latest_baseline_id

    W, B, P = m.Workspace, m.WorkspaceBaseline, m.Publication
    C = m.WorkspaceReadProjection
    # As in the rule map, give each projection its own SELECT scope. The workspace
    # visibility predicate refers to the mapped table, which an aliased join hides.
    revision = (func.coalesce(stored_check_stamp(W.id), '') + '|' + func.coalesce(C.stamp, '') + '|'
                + func.coalesce(B.id, '') + '|' + func.coalesce(B.payload_hash, '') + '|'
                + func.coalesce(P.id, '') + '|' + func.coalesce(P.effective_until.cast(String), ''))
    rows = (select(W.id, revision.label('revision')).select_from(W)
            .outerjoin(C, (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE)
                       & (C.kind == 'fingerprint'))
            .outerjoin(B, B.id == latest_baseline_id())
            .outerjoin(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
            .where(W.department_id == actor.department_id, W.status.in_(UNPUBLISHED_ROTA_STATES),
                   W.archived_at.is_(None)))
    return row_revision_stamp(db, rows)


def collection_fingerprint_stamp(db, actor):
    """Neither background checks nor the first baseline require a workspace revision."""
    from .rota_summary import display_contract

    return _collection_row_revision_stamp(db, actor).concat(digest([fingerprint_environment(db, actor), display_contract()]))


def _dept_actor_stamps_static(dialect_name, department_id, identity_id, *, extra_identity_subquery=None):
    """Row revision stamps for department role bindings, self-approval permissions, and visible identities."""
    RB, Ident, SA = m.RoleBinding, m.Identity, m.SelfApprovalPermission
    dept_ids = select(RB.identity_id).where(RB.department_id == department_id)
    id_or = [Ident.id == identity_id, Ident.id.in_(dept_ids)]
    if extra_identity_subquery is not None:
        id_or.append(Ident.id.in_(extra_identity_subquery))

    def stamp(q):
        return row_revision_stamp(None, q, dialect_name=dialect_name)

    def val(*cols):
        return _row_stamp_value_for_dialect(dialect_name, *cols)

    return (
        stamp(select(RB.id, val(RB.revision, RB.identity_id, RB.revoked, RB.role, RB.starts_on, RB.ends_on))
              .where(RB.department_id == department_id)),
        stamp(select(Ident.id, val(Ident.revision, Ident.display_name, Ident.disabled, Ident.person_id)).where(or_(*id_or))),
        stamp(select(SA.id, val(SA.revision, SA.identity_id, SA.role, SA.revoked, SA.starts_on, SA.ends_on))
              .where(SA.department_id == department_id)),
    )


@cache
def _workspace_list_etag_query(dialect_name):
    """Static workspace-list validator query; built once per dialect so hot reads only bind parameters."""
    from apps.api.workspace_baselines import latest_baseline_id
    from .events import recurring_blockers
    from . import schedule

    department_id, organisation_id, identity_id, job_cutoff = (
        bindparam('department_id'), bindparam('organisation_id'), bindparam('identity_id'), bindparam('job_cutoff'))

    def stamp_rows(model, prefix):
        return select(
            func.count(model.id).label(f'{prefix}_count'), func.coalesce(func.sum(model.revision), 0).label(f'{prefix}_rev_sum'),
            func.max(model.revision).label(f'{prefix}_rev_max'), func.max(model.created_at).label(f'{prefix}_created_max'),
        ).where(model.department_id == department_id).subquery()

    W, B, P, C, AE, PG, RA, J = (
        m.Workspace, m.WorkspaceBaseline, m.Publication, m.WorkspaceReadProjection,
        m.AuditEvent, m.PlanningGroupVersion, m.RuleAcknowledgement, m.Job)
    fp_rev = (func.coalesce(stored_check_stamp(W.id), '') + '|' + func.coalesce(C.stamp, '') + '|'
              + func.coalesce(B.id, '') + '|' + func.coalesce(B.payload_hash, '') + '|'
              + func.coalesce(P.id, '') + '|' + func.coalesce(P.effective_until.cast(String), ''))
    fp_rows = (select(W.id, fp_rev.label('revision')).select_from(W)
               .outerjoin(C, (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'fingerprint'))
               .outerjoin(B, B.id == latest_baseline_id())
               .outerjoin(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
               .where(W.department_id == department_id, W.status.in_(UNPUBLISHED_ROTA_STATES), W.archived_at.is_(None)))
    workspaces_agg = select(
        func.count(W.id).label('w_count'), func.coalesce(func.sum(W.revision), 0).label('w_rev_sum'),
        func.coalesce(func.sum(W.content_revision), 0).label('w_crev_sum'),
        func.max(W.revision).label('w_rev_max'), func.max(W.content_revision).label('w_crev_max'),
        func.max(W.created_at).label('w_created_max'), func.max(W.starts_on).label('w_starts_max'),
        func.max(W.ends_on).label('w_ends_max'),
        row_revision_stamp(None, fp_rows, dialect_name=dialect_name).label('w_fp_stamp'),
        func.count(W.archived_at).label('w_archived_count'), func.count(W.access_version_id).label('w_access_count'),
    ).where(W.department_id == department_id).subquery()
    publications, change_lists, fork_bases, swaps = (
        stamp_rows(m.Publication, 'p'), stamp_rows(m.PublicationChangeList, 'cl'),
        stamp_rows(m.WorkspaceForkBase, 'fb'), stamp_rows(m.SwapRequest, 'sw'))
    hist_audits = select(func.count(AE.id).label('ha_count'), func.max(AE.created_at).label('ha_max')).where(
        AE.department_id == department_id, AE.action.in_(('workspace.submit', 'workspace.publish'))).subquery()
    pg_versions = select(func.count(PG.id).label('pg_count'), func.coalesce(func.sum(PG.revision), 0).label('pg_rev_sum'),
                         func.max(PG.revision).label('pg_rev_max')).where(PG.department_id == department_id).subquery()
    ps_rev = select(func.max(m.PlanningSettingsVersion.revision)).where(
        m.PlanningSettingsVersion.department_id == department_id).scalar_subquery()
    rule_acks = select(func.count(RA.id).label('ra_count'), func.max(RA.created_at).label('ra_max')).where(
        RA.department_id == department_id).subquery()
    expired = and_(J.kind == 'validation', J.status == 'queued', J.attempts == 0, J.started_at.is_(None),
                   J.worker_id.is_(None), J.heartbeat_at.is_(None), J.created_at <= job_cutoff)
    jobs = select(func.count(J.id).label('job_count'), func.coalesce(func.sum(J.revision), 0).label('job_rev_sum'),
                  func.max(J.revision).label('job_rev_max'), func.max(J.created_at).label('job_created_max'),
                  func.count().filter(expired).label('job_expired')).where(J.department_id == department_id).subquery()
    has_blockers = exists(recurring_blockers(organisation_id).with_only_columns(literal(1))).label('has_blockers')
    archived_by = select(W.archived_by).where(W.department_id == department_id, W.archived_by.is_not(None))
    rb_stamp, id_stamp, sa_stamp = _dept_actor_stamps_static(dialect_name, department_id, identity_id, extra_identity_subquery=archived_by)
    return (
        select(
            m.Department.revision, m.Department.catalogue_revision, m.Organisation.revision,
            m.Organisation.input_revision, m.Organisation.availability_revision, m.Organisation.timezone,
            has_blockers, workspaces_agg, publications, change_lists, fork_bases, jobs,
            swaps, hist_audits, pg_versions, ps_rev, rule_acks,
            rb_stamp, id_stamp, sa_stamp, schedule.any_archived(department_id).label('any_archived'),
        )
        .select_from(m.Department).join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .join(workspaces_agg, true()).join(publications, true()).join(change_lists, true())
        .join(fork_bases, true()).join(jobs, true()).join(swaps, true())
        .join(hist_audits, true()).join(pg_versions, true()).join(rule_acks, true())
        .where(m.Department.id == department_id)
    )


def workspace_list_etag(db, actor, representation, *, metadata_out=None):
    """Return the validator and its local day so the page cannot roll over mid-request."""
    from .operations import worker_heartbeat_cutoff
    from .rota_summary import display_contract

    now = m.now()
    # Access versions are immutable history. Every access transition also
    # increments the owning workspace revision, so workspace_stamp already
    # invalidates this ETag; scanning the full access history here was a
    # repeated 3M-row read on large departments.
    stmt = _workspace_list_etag_query(db.get_bind().dialect.name)
    row = db.execute(stmt, {
        'department_id': actor.department_id,
        'organisation_id': actor.organisation_id,
        'identity_id': actor.identity_id,
        'job_cutoff': worker_heartbeat_cutoff(db, now),
    }).one()
    dept_rev, dept_cat_rev, org_rev, org_in_rev, org_avail_rev, timezone, has_blockers = row[:7]
    _remember_no_recurring_blockers(db, actor.organisation_id, bool(has_blockers))
    workspace_stamp = (*row[7:15], f"{row[15] or ''}{digest([fingerprint_environment(db, actor), display_contract()])}")
    w_archived_count, w_access_count = int(row[16] or 0), int(row[17] or 0)
    pub_stamp = row[18:22]
    cl_stamp = row[22:26]
    fb_stamp = row[26:30]
    job_state = row[30:35]
    swap_stamp = row[35:39]
    hist_stamp = row[39:41]
    pg_stamp = row[41:44]
    ps_rev_val = row[44]
    ack_stamp = row[45:47]
    role_bindings_val, identities_val, self_approval_val, any_archived = row[47:51]
    if metadata_out is not None:
        metadata_out.update({
            'w_count': int(row[7] or 0),
            'w_archived_count': w_archived_count,
            'w_access_count': w_access_count,
            'pub_count': int(pub_stamp[0] or 0),
            'cl_count': int(cl_stamp[0] or 0),
            'fb_count': int(fb_stamp[0] or 0),
            'swap_count': int(swap_stamp[0] or 0),
            'hist_count': int(hist_stamp[0] or 0),
            'pg_count': int(pg_stamp[0] or 0),
            'any_archived': bool(any_archived),
            'timezone': timezone,
        })
    today = now.astimezone(ZoneInfo(timezone)).date()
    tag = revision_etag("workspace-list-7", actor.organisation_id, actor.department_id,
                        actor.identity_id, actor.person_id, sorted(actor.roles),
                        actor.is_test, actor.support_grant_id is not None, representation,
                        (dept_rev, dept_cat_rev, org_rev, org_in_rev, org_avail_rev, timezone,
                         today, workspace_stamp, job_state,
                         pub_stamp, cl_stamp, fb_stamp, swap_stamp, hist_stamp, pg_stamp,
                         ps_rev_val, ack_stamp, role_bindings_val, identities_val, self_approval_val,
                         DRAFT_POLICY_BASIS, REVIEW_CURRENCY_PROJECTION))
    return tag, today


def summary_etag(db, actor, workspace, view, group_version_id):
    """One-row validator for summary projections, before validation hydration."""
    C = m.WorkspaceReadProjection
    stored_join = (C.workspace_id == m.Workspace.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'stored_check')
    row = db.execute(
        select(m.Workspace.revision, m.Workspace.content_revision, m.Workspace.status,
               case((C.stamp.is_not(None), C.value['evaluated_at'].as_string()),
                    else_=m.Workspace.validation['evaluated_at'].as_string()),
               case((C.stamp.is_not(None), C.value['fingerprint'].as_string()),
                    else_=m.Workspace.validation['fingerprint'].as_string()),
               m.Department.revision, m.Department.catalogue_revision,
               m.Organisation.revision, m.Organisation.input_revision,
               m.Organisation.availability_revision, m.Organisation.timezone)
        .select_from(m.Workspace)
        .outerjoin(C, stored_join)
        .join(m.Department, m.Department.id == m.Workspace.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Workspace.id == workspace.id)
    ).one()
    periods = db.execute(select(
        func.count(m.Workspace.id), func.coalesce(func.sum(m.Workspace.revision), 0),
        func.coalesce(func.sum(m.Workspace.content_revision), 0), func.max(m.Workspace.revision),
        func.max(m.Workspace.content_revision), func.max(m.Workspace.created_at)
    ).where(m.Workspace.department_id == workspace.department_id, m.Workspace.archived_at.is_(None))).one()
    from packages.domain.validation import ENGINE_VERSION
    from .operations import worker_state
    from .rota_summary import display_contract, validation_job_stamp
    from apps.api.version import release_evidence
    now = m.now()
    day = now.astimezone(ZoneInfo(row.timezone)).date()
    versions = (ENGINE_VERSION,)
    if workspace.base_publication_id:
        base_until = db.scalar(select(m.Publication.effective_until).where(m.Publication.id == workspace.base_publication_id))
        versions += (display_contract(), workspace.base_publication_id, base_until)
    return revision_etag("workspace-summary-v7", workspace.id, actor.organisation_id, actor.department_id,
                         actor.identity_id, actor.person_id, sorted(actor.roles), actor.is_test,
                         view, group_version_id, tuple(row), tuple(periods), day, *versions,
                         fingerprint_environment(db, actor, workspace), validation_job_stamp(db, workspace_id=workspace.id),
                         worker_state(db, now)['worker_liveness'],
                         workspace.rule_adjustments or [], workspace.target_overrides or [],
                         workspace.accepted_issues or [], *draft_policy_hint(workspace).values(),
                         *context_draft_hint(db, workspace).values(), release_evidence())


def worker_summary_etag(db, actor, workspace):
    """Validator for the bounded worker evidence projection."""
    from .operations import worker_heartbeat_max_age_seconds, worker_state
    from .rota_summary import validation_job_stamp
    from apps.api.version import release_evidence
    now = m.now()
    return revision_etag("workspace-summary-worker-v2", workspace.id, workspace.revision,
                         validation_job_stamp(db, workspace_id=workspace.id),
                         actor.organisation_id, actor.department_id, actor.identity_id, actor.person_id,
                         sorted(actor.roles), worker_state(db, now)['worker_liveness'],
                         worker_heartbeat_max_age_seconds(db), release_evidence())


@cache
def _rule_map_etag_query(dialect_name):
    """Static rule-map workspace + validator query; built once per dialect so hot reads only bind parameters."""
    from apps.api.workspace_baselines import _latest_ordering
    from .events import recurring_blockers

    workspace_id, department_id, organisation_id, identity_id = (
        bindparam('workspace_id'), bindparam('department_id'), bindparam('organisation_id'), bindparam('identity_id'))
    W, D, Org, A, P, B, C, Pol = (m.Workspace, m.Department, m.Organisation, m.WorkspaceAccessVersion,
                                  m.Publication, m.WorkspaceBaseline, m.WorkspaceReadProjection, m.Policy)
    rm_stamp = select(C.stamp).where(
        C.workspace_id == W.id, C.audience == CANONICAL_AUDIENCE, C.kind == 'rule_map').correlate_except(C).scalar_subquery()
    latest_baseline = select(B.id.label('baseline_id'), B.payload_hash.label('baseline_hash')).where(
        B.workspace_id == workspace_id).order_by(*_latest_ordering()).limit(1).subquery()
    has_blockers = exists(recurring_blockers(organisation_id).with_only_columns(literal(1)))
    is_prop, is_act = Pol.status == 'proposed', Pol.status == 'active'
    policies_agg = select(
        func.count(Pol.id).filter(is_prop).label('pp_count'), func.coalesce(func.sum(Pol.revision).filter(is_prop), 0).label('pp_rev_sum'),
        func.max(Pol.revision).filter(is_prop).label('pp_rev_max'), func.max(Pol.id).filter(is_prop).label('pp_id_max'),
        func.count(Pol.id).filter(is_act).label('ap_count'), func.coalesce(func.sum(Pol.revision).filter(is_act), 0).label('ap_rev_sum'),
        func.max(Pol.revision).filter(is_act).label('ap_rev_max'), func.max(Pol.id).filter(is_act).label('ap_id_max'),
    ).where(Pol.department_id == department_id, Pol.status.in_(('active', 'proposed'))).subquery()
    rb_stamp, id_stamp, sa_stamp = _dept_actor_stamps_static(dialect_name, department_id, identity_id)
    return (
        select(
            W, D, Org, A, stored_check_stamp(W.id), C.stamp, C.value, rm_stamp, P.id, P.effective_until,
            latest_baseline.c.baseline_id, latest_baseline.c.baseline_hash, has_blockers,
            policies_agg.c.pp_count, policies_agg.c.pp_rev_sum, policies_agg.c.pp_rev_max, policies_agg.c.pp_id_max,
            policies_agg.c.ap_count, policies_agg.c.ap_rev_sum, policies_agg.c.ap_rev_max, policies_agg.c.ap_id_max,
            rb_stamp, id_stamp, sa_stamp,
            select(func.count(P.id)).where(P.department_id == department_id).scalar_subquery(),
            select(func.count(D.id)).where(D.organisation_id == organisation_id).scalar_subquery(),
            select(func.count(m.PlanningGroupVersion.id)).where(m.PlanningGroupVersion.department_id == department_id).scalar_subquery(),
            select(func.count(W.access_version_id)).where(W.department_id == department_id).scalar_subquery(),
        )
        .select_from(W).join(D, D.id == W.department_id).join(Org, Org.id == D.organisation_id)
        .outerjoin(A, A.id == W.access_version_id)
        .outerjoin(P, (P.id == W.base_publication_id) & (P.department_id == W.department_id))
        .outerjoin(C, (C.workspace_id == W.id) & (C.audience == CANONICAL_AUDIENCE) & (C.kind == 'fingerprint'))
        .outerjoin(latest_baseline, true()).join(policies_agg, true())
        .options(defer(W.validation), defer(W.review_snapshot))
        .where(W.id == workspace_id, W.department_id == department_id)
    )


def load_workspace_and_rule_map_etag(db, actor, workspace_id):
    """Load a visible workspace and compute its rule-map ETag + content stamp in one SQL query."""
    from apps.api.errors import require
    from apps.api.snapshots import remember_baseline_hint
    from .rota_summary import display_contract

    require(bool(workspace_id), "TARGET_REQUIRED", "A target record is required")
    stmt = _rule_map_etag_query(db.get_bind().dialect.name)
    row = db.execute(stmt, {
        'workspace_id': workspace_id,
        'department_id': actor.department_id,
        'organisation_id': actor.organisation_id,
        'identity_id': actor.identity_id,
    }).one_or_none()
    require(row is not None and row[0] not in db.deleted, "NOT_FOUND", "Record not found", 404)
    workspace, department, org, access_row = row[0], row[1], row[2], row[3]
    if workspace.access_version_id is not None:
        require(access_row is not None and access_row.workspace_id == workspace.id,
                'WORKSPACE_ACCESS_INVALID', 'Workspace access must be repaired before continuing', 409)
        require(access_row.visibility == 'shared'
                or (workspace.created_by == actor.identity_id and actor.permits('coordinator')),
                "NOT_FOUND", "Record not found", 404)

    saved, fp_stamp, fp_value, rm_stamp = row[4], row[5], row[6], row[7]
    pub_id, pub_until = row[8], row[9]
    baseline_id, baseline_hash, has_blockers = row[10], row[11], bool(row[12])
    proposed_stamp = tuple(row[13:17])
    active_stamp = tuple(row[17:21])
    role_bindings_val, identities_val, self_approval_val = row[21], row[22], row[23]
    dept_pubs, org_depts, pg_versions, ws_accesses = int(row[24] or 0), int(row[25] or 0), int(row[26] or 0), int(row[27] or 0)

    if (parents := db.info.get('_request_parents')) is not None:
        parents[(m.Department, department.id)] = department
        parents[(m.Organisation, org.id)] = org
    remember_baseline_hint(db, workspace, baseline_id, baseline_hash)
    _remember_no_recurring_blockers(db, actor.organisation_id, has_blockers)
    if org_depts == 1:
        db.info.setdefault('_snapshot_department_ids', {})[actor.organisation_id] = [actor.department_id]
    if pg_versions == 0 and ws_accesses == 0:
        db.info.setdefault('default_rotas', {})[(workspace.department_id, workspace.starts_on, workspace.ends_on)] = None

    env = fingerprint_environment(db, actor, workspace)
    draft_hint = draft_policy_hint(workspace)
    ctx_hint = context_draft_hint(db, workspace)
    content_stamp = digest([
        'rule-map-content-v3', workspace.id,
        *(str(value) for value in (
            workspace.revision, workspace.content_revision, workspace.status,
            workspace.starts_on, workspace.ends_on,
            department.revision, department.catalogue_revision,
            org.revision, org.input_revision, org.availability_revision,
        )),
        workspace.rule_adjustments or [], workspace.target_overrides or [],
        env, *draft_hint.values(), *ctx_hint.values(), active_stamp,
    ])
    inputs = [
        fp_stamp, fp_value, pub_id, pub_until,
        workspace.revision, workspace.content_revision, workspace.status,
        department.revision, department.catalogue_revision,
        org.revision, org.input_revision, org.availability_revision, org.timezone,
        role_bindings_val, identities_val, self_approval_val,
        active_stamp,
    ]
    if proposed_stamp[0]:
        inputs.append(str(m.now().astimezone(ZoneInfo(org.timezone)).date()))
    tag = revision_etag(
        "workspace-rule-map-v7", workspace.id, actor.organisation_id, actor.department_id,
        actor.identity_id, actor.person_id, sorted(actor.roles), actor.is_test,
        actor.support_grant_id is not None, saved or check_stamp(db, workspace), inputs,
        env, display_contract(), workspace.rule_adjustments or [], *draft_hint.values(),
        workspace.target_overrides or [], proposed_stamp, *ctx_hint.values(),
    )
    meta = {
        'content_stamp': content_stamp,
        'rule_map_proj_stamp': rm_stamp,
        'proposed_count': int(proposed_stamp[0] or 0),
        'dept_pub_count': dept_pubs,
        'has_context_draft': bool(ctx_hint),
        'org_dept_count': org_depts,
        'timezone': org.timezone,
        'department': department,
        'organisation': org,
    }
    return workspace, tag, meta


def rule_map_etag(db, actor, workspace):
    """Revision validator for rule-map rechecks; no domain snapshot is built."""
    _, tag, _ = load_workspace_and_rule_map_etag(db, actor, workspace.id)
    return tag


def _policy_stamp(db, workspace, status):
    """Detect inserts, deletes and edits without clock-precision timestamps."""
    P = m.Policy
    return tuple(db.execute(select(func.count(P.id), func.coalesce(func.sum(P.revision), 0), func.max(P.revision),
                                   func.max(P.id)).where(P.department_id == workspace.department_id,
                                                         P.status == status)).one())


def rule_map_content_stamp(db, actor, workspace):
    """Key the shared rule-map body by what `rule_map(data, originals)` reads, never the viewer or the stored check.

    Organisation input revisions cover people, leave and every policy row; the active-policy stamp repeats that
    for the rules this map lists. A new proposal still moves the input revision, so it rebuilds the body once."""
    row = db.execute(
        select(m.Workspace.revision, m.Workspace.content_revision, m.Workspace.status, m.Workspace.starts_on,
               m.Workspace.ends_on, m.Department.revision, m.Department.catalogue_revision,
               m.Organisation.revision, m.Organisation.input_revision, m.Organisation.availability_revision)
        .join(m.Department, m.Department.id == m.Workspace.department_id)
        .join(m.Organisation, m.Organisation.id == m.Department.organisation_id)
        .where(m.Workspace.id == workspace.id)
    ).one()
    return digest(['rule-map-content-v3', workspace.id, *(str(value) for value in row),
                   workspace.rule_adjustments or [], workspace.target_overrides or [],
                   fingerprint_environment(db, actor, workspace),
                   *draft_policy_hint(workspace).values(), *context_draft_hint(db, workspace).values(),
                   _policy_stamp(db, workspace, 'active')])


def publication_coverage_etag(db, actor, publication, workspace, organisation, department):
    """Revision validator for publication coverage before loading its snapshot."""
    from apps.api.publication_rules import SUPPORTED
    from packages.domain.validation import ENGINE_VERSION
    return revision_etag("publication-coverage-v8", ENGINE_VERSION, SUPPORTED, publication.id, actor.identity_id, actor.person_id,
                         sorted(actor.roles), publication.revision, publication.effective_until,
                         workspace.revision, workspace.content_revision, department.revision,
                         department.catalogue_revision, organisation.revision,
                         organisation.input_revision, organisation.availability_revision)


def check_projection(workspace, check, *, stops=None, absence_uncovered=None, retained=None, summary_cache=None):
    """What lists read of a stored check. `stops` & `absence_uncovered`: the department's settings for this change (#4952),
    kept with the projection so that a list read after either changed knows to build it again (`stored_checks`)."""
    from .acknowledged_gaps import review_items
    from .published_changes import with_older_problems_setting
    from apps.api.serialization import CHECK_SUMMARY
    from packages.domain.coverage import COUNTED_SESSIONS
    from .rota_summary import amendment_evidence, reusable_proof, whole_amendment_evidence
    amended = (check or {}).get('scope') == 'published_changes'
    check = with_older_problems_setting(None, check, stops, absence_uncovered=absence_uncovered) if amended else check
    manifest = (check or {}).get('input_manifest') or {}
    context = SimpleNamespace(id=workspace.id, older_problems_stop=stops, absence_can_publish_uncovered=absence_uncovered,
                              validation=check, accepted_issues=workspace.accepted_issues,
                              rule_adjustments=workspace.rule_adjustments, target_overrides=workspace.target_overrides)
    if retained is None:
        current = None if any(row.get('cause_id') for row in workspace.accepted_issues or []) else {'causes': []}
        items = review_items(context, current=current)
        check_health = health(context, summary_cache=summary_cache)
    else:
        items = retained.get('review_items')
        if items is None:
            items = review_items(context, current={'causes': []})
        check_health = {**retained.get('health', {}), 'checked': bool(check), 'score': None,
                        'uncapped_score': None, 'capped': False}
    proof = reusable_proof(check) if retained is None and not workspace.base_publication_id else None
    return {'checked': bool(check),
        'validation': {key: check[key] for key in CHECK_SUMMARY if key in (check or {})},
        **({COUNTED_SESSIONS: check[COUNTED_SESSIONS]} if COUNTED_SESSIONS in (check or {}) else {}),
        'review_items': items,
        **{key: (check or {}).get(key) for key in ('fingerprint', 'evaluated_at')},
        **({'amendment': amendment_evidence(check), 'older_problems_stop': stops,
            'absence_can_publish_uncovered': absence_uncovered} if amended else {}),
        **({'whole_amendment': whole_amendment_evidence(check)}
           if check and not check.get('scope') and workspace.base_publication_id else {}),
        **({'reusable_proof': proof} if retained is None and not workspace.base_publication_id else {}),
        **({'published_check_version': check['published_check_version']}
           if check and 'published_check_version' in check else {}),
        'input_manifest': {key: manifest[key] for key in ('token', 'dirty_hint', 'components', 'review_token') if key in manifest},
        'health': check_health}


def _setting(db, workspace, check):
    """The department's settings for this change, where the check is one of a published change."""
    from .published_changes import published_change_settings_for
    if (check or {}).get('scope') == 'published_changes':
        vals = published_change_settings_for(workspace, db)
        return vals['older_problems_stop'], vals['absence_can_publish_uncovered']
    return None, None


def _validation_stamp_summary(val):
    """Compact semantic stamp for a structured rota check without sorting multi-MB JSON."""
    from apps.api.serialization import CHECK_SUMMARY
    from packages.domain.coverage import COUNTED_SESSIONS, PENDING_ASSIGNMENT_COVERAGE
    manifest = val.get('input_manifest')
    manifest_part = ({key: manifest[key] for key in ('format', 'token', 'dirty_hint', 'components', 'review_token')
                      if key in manifest} if isinstance(manifest, dict) else manifest)
    score = val.get('score')
    score_part = ({key: score[key] for key in ('score', 'uncapped_score', 'capped', 'publishable', 'version', 'settings')
                   if key in score} if isinstance(score, dict) else score)
    quota = val.get('quota_report')
    quota_part = (quota.get('complete'), quota.get('context_complete')) if isinstance(quota, dict) else quota
    findings = val['findings']
    coverage = val['coverage']
    f_hash = hashlib.sha256()
    for f in findings:
        if isinstance(f, dict):
            detail = f.get('detail')
            cause_id = detail.get('cause_id') if isinstance(detail, dict) else None
            f_hash.update((f"{f.get('code')}|{f.get('severity')}|{f.get('shift_id')}|"
                           f"{f.get('person_id')}|{f.get('rule_id')}|{cause_id}|{f.get('message')}\n").encode('utf-8'))
        else:
            f_hash.update(repr(f).encode('utf-8'))
    c_hash = hashlib.sha256()
    for c in coverage:
        if isinstance(c, dict):
            c_hash.update((f"{c.get('shift_id')}|{c.get('status')}|{c.get('required')}|"
                           f"{c.get('available')}|{c.get('extra_cover_places_open')}\n").encode('utf-8'))
        else:
            c_hash.update(repr(c).encode('utf-8'))
    pending_cov = val.get(PENDING_ASSIGNMENT_COVERAGE)
    pending_part = ([(c.get('shift_id'), c.get('status'), c.get('required'), c.get('available'))
                     for c in pending_cov if isinstance(c, dict)]
                    if isinstance(pending_cov, list) else pending_cov)
    fix_ctx = val.get('fix_list_context')
    return [
        'compact-check-stamp-v1',
        *(val.get(key) for key in CHECK_SUMMARY),
        val.get('published_check_version'),
        val.get('diagnostic_version'),
        val.get('_rounds_pending'),
        val.get('_ranked_pending'),
        val.get('display_pending'),
        val.get('checking'),
        val.get('stale'),
        val.get('partial'),
        val.get('base_publication_id'),
        val.get('base_effective_until'),
        val.get('contracts'),
        val.get('score_dependencies'),
        '_session_parts' in val,
        isinstance(fix_ctx, dict) and 'sessions' in fix_ctx,
        quota_part,
        manifest_part,
        score_part,
        pending_part,
        *([val[COUNTED_SESSIONS]] if COUNTED_SESSIONS in val else []),
        len(findings), f_hash.hexdigest(),
        len(coverage), c_hash.hexdigest(),
    ]


def check_stamp(db, workspace, *, validation=...):
    val = workspace.validation if validation is ... else validation
    if (isinstance(val, dict) and 'fingerprint' in val
            and isinstance(val.get('findings'), list) and isinstance(val.get('coverage'), list)):
        return digest([source_identity(db), workspace.revision,
                       getattr(workspace, 'content_revision', None), workspace.accepted_issues,
                       _validation_stamp_summary(val)])
    return digest([source_identity(db), workspace.revision, workspace.accepted_issues, val])


def stored_checks(db, workspaces):
    workspaces = {w.id: w for w in workspaces}
    if not workspaces:
        return {}
    writing = db.connection().info.get('rota_write') or db.new or db.dirty
    projection = m.WorkspaceReadProjection
    # A check can commit without moving the workspace revision. Read the stamp and value together so a list
    # straddling that commit cannot put the old ETag back onto the new check.
    stored = {} if writing else {wid: (stamp, value) for wid, stamp, value in db.execute(
        select(projection.workspace_id, projection.stamp, projection.value).where(
            projection.workspace_id.in_(workspaces), projection.audience == CANONICAL_AUDIENCE,
            projection.kind == 'stored_check'))}
    # Stream old amendment projections once to recover the scope proof from the saved check.
    legacy, settings = {}, {}
    from .published_changes import department_published_change_settings

    def setting_moved(workspace, value):
        """The settings are no part of the check, so their change leaves the stored projection behind; a sent change keeps its own."""
        if 'older_problems_stop' not in value or 'absence_can_publish_uncovered' not in value:
            return True
        if workspace.status != 'draft':
            return False
        dept = workspace.department_id
        if dept not in settings:
            settings[dept] = department_published_change_settings(db, dept)
        return (value['older_problems_stop'] != settings[dept]['older_problems_stop']
                or value['absence_can_publish_uncovered'] != settings[dept]['absence_can_publish_uncovered'])
    for wid, (stamp, value) in stored.items():
        scope = (value.get('validation') or {}).get('scope')
        if ((scope == 'published_changes' and ('amendment' not in value or setting_moved(workspaces[wid], value)))
                or (not scope and value.get('checked') and 'whole_amendment' not in value
                    and workspaces[wid].base_publication_id)):
            legacy[wid] = stamp
    checks = {wid: value for wid, (_, value) in stored.items() if wid not in legacy}
    backfill = {}
    for wid, workspace in workspaces.items():
        if 'validation' in workspace.__dict__:
            stamp = check_stamp(db, workspace)
            if wid not in checks or stored[wid][0] != stamp:
                stops, uncovered = _setting(db, workspace, workspace.validation)
                checks[wid] = check_projection(workspace, workspace.validation, stops=stops, absence_uncovered=uncovered)
                if wid not in stored or wid in legacy:
                    backfill[wid] = stamp
    if missing := workspaces.keys() - checks.keys():
        # Strip and Home defer adjustments. Stream those fields alongside legacy validation
        # so rebuilding a compact row never triggers a lazy read per workspace.
        W = m.Workspace
        rows = db.execute(select(W.id, W.validation, W.base_publication_id, W.rule_adjustments, W.target_overrides, W.accepted_issues,
                                 W.revision, W.content_revision, W.status, W.department_id, W.review_snapshot).where(W.id.in_(missing)).execution_options(yield_per=1))
        for row in rows:
            stops, uncovered = _setting(db, row, row.validation)
            checks[row.id] = check_projection(row, row.validation, stops=stops, absence_uncovered=uncovered)
            backfill[row.id] = check_stamp(db, row)
    # ORM writers own existing rows. A writer that fills a missing row while a reader streams its legacy
    # validation keeps its projection.
    if (backfill and not writing and not db.info.get('_activation_read')
            and not db.info.get('_planner_preview') and not db.info.get('_planning_preparation')):
        for ids, seen in ((backfill.keys() - legacy.keys(), None), (legacy.keys(), legacy)):
            if ids:
                _store(db, CANONICAL_AUDIENCE, 'stored_check', {wid: checks[wid] for wid in ids}, backfill, seen=seen)
    return checks


def store_check(_mapper, connection, workspace):
    state = inspect(workspace)
    projection_changed = any(state.attrs[key].history.has_changes() for key in
                             ('validation', 'accepted_issues', 'rule_adjustments', 'target_overrides'))
    if 'validation' not in workspace.__dict__ and not projection_changed:
        return  # Unrelated metadata edits need no deferred validation read.
    db = object_session(workspace)
    preparation = db.info.get('_planning_preparation') if db is not None else None
    if (db is not None and db.info.get('_planner_preview')) or (preparation and not preparation['replay']):
        return  # Rolled-back preparation trials and previews never persist read projections.
    assignment_reply = db is not None and db.info.get('_assignment_reply')
    if assignment_reply or (preparation and preparation.get('kind') == 'shift.update'):
        if not projection_changed:
            return  # The intermediate flush still holds the same display evidence.
    if (not projection_changed and preparation and preparation.get('kind') in {'publication.change', 'publication.change.undo'}
            and state.persistent and state.attrs.revision.history.has_changes() and state.attrs.content_revision.history.has_changes()
            and workspace.id in preparation.get('validation_baselines', {})
            and preparation.get('checks') and preparation.get('next_check') == len(preparation['checks']) - 1):
        # changed() flushes both revisions before revalidate() consumes the final prepared check.
        # Dismissing an ended change only bumps revision and has no replacement check.
        return
    check = workspace.__dict__.get('validation', ...)
    if check is ...:
        workspace_table = m.Workspace.__table__
        check = connection.scalar(select(workspace_table.c.validation).where(workspace_table.c.id == workspace.id))
    if connection.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    C = m.WorkspaceReadProjection.__table__
    retained = None
    if assignment_reply and (check or {}).get('display_pending'):
        # Keep the last complete display projection with the new pending validation metadata.
        retained = connection.scalar(select(C.c.value).where(C.c.workspace_id == workspace.id,
            C.c.audience == CANONICAL_AUDIENCE, C.c.kind == 'stored_check')) or {}
    stops, uncovered = _setting(db, workspace, check)
    value = dict(workspace_id=workspace.id, audience=CANONICAL_AUDIENCE, kind='stored_check',
                 stamp=check_stamp(db, workspace, validation=check),
                 # The command that stored this check has usually summarised it already.
                 value=check_projection(workspace, check, stops=stops, absence_uncovered=uncovered, retained=retained, summary_cache=(
                     preparation or db.info.get('_generation_plan') or {}).get('summary_cache') if db is not None else None))
    connection.execute(insert(C).values(**value).on_conflict_do_update(
        index_elements=['workspace_id', 'audience', 'kind'], set_={key: value[key] for key in ('stamp', 'value')}))
    if projection_changed:
        connection.execute(C.delete().where(C.c.workspace_id == workspace.id, C.c.kind == 'warm'))


def count_direct_check(db, workspace_id):
    """Count a check a command ran itself, for the live stream's own look (live.activity): it moves no revision and
    leaves no finished job, so a page that missed its one announcement would keep the old result."""
    if db.bind.dialect.name == 'postgresql':
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    C = m.WorkspaceReadProjection.__table__
    first = dict(workspace_id=workspace_id, audience=CANONICAL_AUDIENCE, kind='direct_checks', stamp='1', value=None)
    db.execute(insert(C).values(**first).on_conflict_do_update(
        index_elements=['workspace_id', 'audience', 'kind'], set_={'stamp': cast(cast(C.c.stamp, Integer) + 1, String)}))


_SHARED_INPUTS_CACHE: OrderedDict = OrderedDict()
_SHARED_INPUTS_LOCK = Lock()


def cached_shared_inputs(db, organisation):
    """Read-only per-process memo of organisation snapshot_inputs, stored as immutable pickle bytes.

    Keyed by engine ref, organisation_id, workspace visibility actor_scope, org/department revisions,
    and a union_all aggregate over every department input model, Person, RotationAttachment, and
    WorkspaceAccessVersion. Every call returns a freshly deserialized copy (or fresh cold build after
    serializing the cache blob), so callers and baseline overlays can never alias or mutate cached rows.
    """
    from apps.api.snapshots import SNAPSHOT_INPUT_SOURCE_SPECS, snapshot_inputs
    if db.new or db.dirty or db.deleted or db.connection().info.get('rota_write'):
        return snapshot_inputs(db, organisation)
    engine_ref = ref(db.get_bind().engine)
    actor = db.info.get('workspace_actor')
    actor_scope = ((actor.identity_id, bool(actor.permits('coordinator') and not db.info.get('workspace_shared_only')))
                   if actor is not None else None)
    depts = tuple(sorted(db.execute(select(
        m.Department.id, m.Department.revision, m.Department.catalogue_revision, m.Department.leave_reason_display
    ).where(m.Department.organisation_id == organisation.id)).all()))
    dept_ids = [d[0] for d in depts]
    dept_models = list(dict.fromkeys([
        spec.model for spec in SNAPSHOT_INPUT_SOURCE_SPECS
        if spec.scope == 'department' and spec.shape in {'keyed', 'listed', 'date_set', 'tag', 'tag_member', 'scheduling'}
    ] + [m.Rotation]))
    queries = []
    for idx, cls in enumerate(dept_models):
        withdrawn_col = (func.coalesce(func.sum(cast(cls.withdrawn, Integer)), 0)
                         if issubclass(cls, m.Withdrawable) else literal(0))
        queries.append(
            select(literal(idx).label('k'), func.count(cls.id).label('c'),
                   func.coalesce(func.sum(cls.revision), 0).label('r'),
                   func.coalesce(func.max(cls.revision), 0).label('m'),
                   withdrawn_col.label('w'),
                   cast(func.max(cls.created_at), String).label('t'))
            .where(cls.department_id.in_(dept_ids))
        )
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.Person.id).label('c'),
               func.coalesce(func.sum(m.Person.revision), 0).label('r'),
               func.coalesce(func.max(m.Person.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.Person.created_at), String).label('t'))
        .where(m.Person.organisation_id == organisation.id)
    )
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.OrganisationComplianceFloor.id).label('c'),
               func.coalesce(func.sum(m.OrganisationComplianceFloor.revision), 0).label('r'),
               func.coalesce(func.max(m.OrganisationComplianceFloor.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.OrganisationComplianceFloor.updated_at), String).label('t'))
        .where(m.OrganisationComplianceFloor.organisation_id == organisation.id)
    )
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.AccountingCalendar.id).label('c'),
               func.coalesce(func.sum(m.AccountingCalendar.revision), 0).label('r'),
               func.coalesce(func.max(m.AccountingCalendar.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.AccountingCalendar.updated_at), String).label('t'))
        .where(m.AccountingCalendar.organisation_id == organisation.id)
    )
    rot_ids = select(m.Rotation.id).where(m.Rotation.department_id.in_(dept_ids))
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.RotationAttachment.rotation_id).label('c'),
               func.coalesce(func.sum(m.RotationAttachment.synced_revision), 0).label('r'),
               func.coalesce(func.max(m.RotationAttachment.synced_revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.RotationAttachment.mentorship_id), String).label('t'))
        .where(m.RotationAttachment.rotation_id.in_(rot_ids))
    )
    ws_ids = select(m.Workspace.id).where(m.Workspace.department_id.in_(dept_ids))
    queries.append(
        select(literal(len(queries)).label('k'), func.count(m.WorkspaceAccessVersion.id).label('c'),
               func.coalesce(func.sum(m.WorkspaceAccessVersion.revision), 0).label('r'),
               func.coalesce(func.max(m.WorkspaceAccessVersion.revision), 0).label('m'),
               literal(0).label('w'),
               cast(func.max(m.WorkspaceAccessVersion.created_at), String).label('t'))
        .where(m.WorkspaceAccessVersion.workspace_id.in_(ws_ids))
    )
    agg = tuple((k, c, r, mx, w, t) for k, c, r, mx, w, t in sorted(db.execute(union_all(*queries))))
    key = (engine_ref, organisation.id, actor_scope, organisation.revision, organisation.input_revision,
           organisation.availability_revision, organisation.timezone, depts, agg)
    with _SHARED_INPUTS_LOCK:
        found = _SHARED_INPUTS_CACHE.get(key)
        if found is not None:
            _SHARED_INPUTS_CACHE.move_to_end(key)
            return pickle.loads(found)
    built = snapshot_inputs(db, organisation)
    payload = pickle.dumps(built, protocol=pickle.HIGHEST_PROTOCOL)
    with _SHARED_INPUTS_LOCK:
        for old_key in [k for k in _SHARED_INPUTS_CACHE
                        if k[0]() is None or (k[0] == engine_ref and k[1] == organisation.id
                                              and k[2] == actor_scope and k != key)]:
            _SHARED_INPUTS_CACHE.pop(old_key, None)
        _SHARED_INPUTS_CACHE[key] = payload
        _SHARED_INPUTS_CACHE.move_to_end(key)
        while len(_SHARED_INPUTS_CACHE) > 16:
            _SHARED_INPUTS_CACHE.popitem(last=False)
    return built

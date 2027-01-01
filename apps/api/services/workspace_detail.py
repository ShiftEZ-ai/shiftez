"""Small first read and windowed detail, using the existing review/check owners."""
from sqlalchemy import or_, select, true
from sqlalchemy.orm import aliased, object_session

from apps.api import models as m
from apps.api.errors import require
from apps.api.serialization import record
from apps.api.snapshots import (fingerprints, full_shifts, project_draft_type_labels, project_series_shifts,
                                shift_records, shift_select_columns)
from packages.domain.time import aware
from .common import local_date_span, neutral_rota_name, visible_rota_name
from .duty_types import visible_shifts
from .former_staff import published_check
from . import approved_rules, reviews
from .planning import allowed_actions, edit_availability
from .planning_groups import unrestricted
from .workspace_access import access_record
from .workspace_reads import check_projection, stored_checks


def reader_validation(db, actor, workspace, current_fingerprint=None):
    from copy import deepcopy
    from .rota_summary import workspace_validation
    from .series_conflicts import finding_actions
    from .leave_disclosure import disclose_leave
    # Leave presentation writes into the projection, never into the stored check.
    return disclose_leave(db, actor, finding_actions(
        db, actor, deepcopy(workspace_validation(db, workspace, current_fingerprint))))


def approval_reply(db, actor, result, *, current_fingerprint=None):
    """Keep the committed workspace stable and attach a patch only for its current revision."""
    from apps.api.serialization import projection_json_value, schedule_check
    from apps.api.snapshots import cheap_fingerprints
    from .acknowledged_gaps import review_items
    from .common import scoped
    from .people import with_adjustment_names
    from .planning import health
    from .rota_summary import current_check, saved_check_fresh

    saved = result['workspace']
    workspace = scoped(db, m.Workspace, saved['id'], actor)
    name = visible_rota_name(db, actor, workspace.id, saved['name'])
    result = {**result, 'workspace': with_adjustment_names(db, actor, {**saved, 'name': name})}
    if result.get('approval_base_revision') is None or workspace.revision != saved['revision']:
        return result

    # Fresh approvals already verified the inputs under the writer. Only reuse a
    # recovered reply as a patch when the stored input hints still prove currency.
    check = workspace.validation
    if current_fingerprint is None:
        current_fingerprint = cheap_fingerprints(db, [workspace], checks={workspace.id: check}).get(workspace.id)
        if current_fingerprint is None:
            return result
        _, outdated = reviews.read_input_status(db, [workspace], checks={workspace.id: check})
        if workspace.id in outdated:
            return result
        result['review_progress'] = projection_json_value(
            reviews.viewer_progress(db, actor, workspace, stale_inputs=False))

    org = db.get(m.Organisation, actor.organisation_id)
    fields = {key: result['workspace'][key] for key in ('name', 'status', 'revision', 'submitted_at', 'accepted_issues')}
    fields['allowed_actions'] = allowed_actions(db, actor, workspace)
    validation_current = current_check(db, workspace, current_fingerprint)
    fresh = (validation_current if workspace.base_publication_id and (check or {}).get('scope') else
             saved_check_fresh(db, workspace, current_fingerprint))
    detail = {
        'workspace': fields, 'review_snapshot': workspace.review_snapshot,
        'current_fingerprint': current_fingerprint, 'current_input_revision': org.input_revision,
        'current_availability_revision': org.availability_revision,
        'approvals': [record(row) for row in db.scalars(select(m.Approval).where(m.Approval.workspace_id == workspace.id))],
        'validation_current': validation_current,
        'validation': schedule_check(reader_validation(db, actor, workspace, current_fingerprint=current_fingerprint)) or None,
        'health': {**health(workspace), 'fresh': fresh},
    }
    if saved['purpose'] == 'integrated':
        from .rota_summary import workspace_fix_list
        combined = workspace_fix_list(db, actor, workspace)
        detail.update(review_items=combined['review_items'], planning_context=combined['planning_context'],
                      linked_summary=combined['planning_context']['held'])
    else:
        detail['review_items'] = review_items(workspace)
    return {**result, 'approval_detail': projection_json_value(detail)}


def compact(db, actor, workspace, *, current=None, review_progress=None, etag_meta=None):
    from apps.api.snapshots import _baseline_hint
    from apps.api.workspace_baselines import attach as attach_baseline, baseline_rows, latest as latest_baseline
    from .published_changes import published_change_settings_for
    from .rota_summary import current_check_from_stored, live_amendment, summary_check
    if live_amendment(workspace):
        current, validation, _, _ = summary_check(db, workspace, include_shifts=False, current_fingerprint=current)
        pc_settings = published_change_settings_for(workspace, db)
        check = check_projection(workspace, validation, stops=pc_settings['older_problems_stop'],
                                 absence_uncovered=pc_settings['absence_can_publish_uncovered'])
    else:
        check = stored_checks(db, [workspace])[workspace.id]
    if review_progress is None:
        review_inputs, outdated = reviews.read_input_status(db, [workspace], checks={workspace.id: check})
        if current is None:
            current = review_inputs.get(workspace.id) or fingerprints(
                db, [workspace], checks={workspace.id: check}, reload=False)[workspace.id]
        review_progress = reviews.viewer_progress(db, actor, workspace, stale_inputs=workspace.id in outdated,
                                                  include_warning=True)
    elif current is None:
        current = fingerprints(db, [workspace], checks={workspace.id: check}, reload=False)[workspace.id]
    org = db.get(m.Organisation, actor.organisation_id)
    base_record = record(workspace, exclude=('validation', 'review_snapshot'))
    baseline = None
    if _baseline_hint(db, workspace)[0] is not None:
        held = baseline_rows(db).get((workspace.id, workspace.revision))
        baseline = (held if held is not None and object_session(held) is db
                    else latest_baseline(db, workspace.id, include_payload=False))
    metadata = attach_baseline(db, workspace, base_record, baseline=baseline) if baseline is not None else base_record
    from .people import with_adjustment_names
    metadata = with_adjustment_names(db, actor, metadata)
    want_pub = etag_meta is None or etag_meta.get('publications', True)
    want_hist = etag_meta is None or etag_meta.get('audit_events', True)
    has_swaps = etag_meta is None or etag_meta.get('swaps', True)
    want_fork = etag_meta is None or etag_meta.get('fork_base', True)
    publication_id, historical, swap_id, fork_info = None, False, None, None
    cols = []
    if want_pub:
        cols.append(select(m.Publication.id).where(m.Publication.workspace_id == workspace.id).limit(1).scalar_subquery().label('pub_id'))
    if want_hist:
        cols.append(select(m.AuditEvent.id).where(
            m.AuditEvent.department_id == actor.department_id, m.AuditEvent.target_id == workspace.id,
            m.AuditEvent.action.in_({'workspace.submit', 'workspace.publish'})).limit(1).scalar_subquery().label('hist_id'))
    if has_swaps:
        cols.append(select(m.SwapRequest.id).where(m.SwapRequest.workspace_id == workspace.id).limit(1).scalar_subquery().label('swap_id'))
    fork_sub = None
    if want_fork:
        FB, ParentW = m.WorkspaceForkBase, aliased(m.Workspace)
        fork_sub = (
            select(
                FB.id.label('fork_id'),
                FB.source_workspace_id.label('fork_source_id'),
                FB.source_revision.label('fork_source_rev'),
                FB.source_content_revision.label('fork_source_crev'),
                ParentW.revision.label('fork_parent_rev'),
            )
            .outerjoin(ParentW, ParentW.id == FB.source_workspace_id)
            .where(FB.workspace_id == workspace.id)
            .limit(1)
            .subquery()
        )
        cols.extend((fork_sub.c.fork_id, fork_sub.c.fork_source_id, fork_sub.c.fork_source_rev,
                     fork_sub.c.fork_source_crev, fork_sub.c.fork_parent_rev))
    if cols:
        stmt = select(*cols)
        if fork_sub is not None:
            stmt = stmt.select_from(select(true().label('_one')).subquery().outerjoin(fork_sub, true()))
        row = db.execute(stmt).one()._mapping
        if want_pub:
            publication_id = row['pub_id']
        if want_hist:
            historical = row['hist_id'] is not None
        if has_swaps:
            swap_id = row['swap_id']
        if want_fork and row['fork_id'] is not None:
            src_rev = row['fork_source_rev']
            fork_info = {
                'id': row['fork_id'], 'source_workspace_id': row['fork_source_id'],
                'source_revision': src_rev, 'source_content_revision': row['fork_source_crev'],
                'parent_changed_since': max(0, (row['fork_parent_rev'] or src_rev) - src_rev),
            }
    validation = check['validation'] or None  # an empty check is none: the page would count it as one that found nothing
    if validation and validation.get('stale_shift_ids'):
        from packages.domain.coverage import counted_sessions
        validation = {**validation, 'counted_shift_ids': counted_sessions(check, org.input_revision, org.availability_revision)}
    rota_name = (visible_rota_name(db, actor, workspace.id, workspace.name)
                 if has_swaps else neutral_rota_name(db, workspace))
    delete_refused = ((workspace.archived_at is not None)
                      if baseline is not None and baseline.department_id == workspace.department_id else None)
    metadata.update(name=rota_name,
        publication_id=publication_id, validation=validation,
        allowed_actions=allowed_actions(db, actor, workspace, historical=historical,
                                        published=publication_id is not None, delete_refused=delete_refused))
    undo, can_redo = (({'can_undo': False, 'undo_edit': None}, False)
                      if etag_meta is not None and not etag_meta.get('change_sets', True)
                      else edit_availability(db, actor, workspace))
    metadata.update(undo)
    if fork_info is not None:
        metadata['fork_base'] = fork_info
    health = {**check['health'], 'fresh': bool(check['checked'] and check['fingerprint'] == current)}
    metadata['validation_current'] = health['fresh'] and current_check_from_stored(db, workspace, check, current)
    review_items, extra = check['review_items'], {}
    if metadata.get('purpose') == 'integrated':
        from .rota_summary import workspace_fix_list
        # The same grouped review owner as the whole read, so group scope and Submit authority show on first paint.
        combined = workspace_fix_list(db, actor, workspace)
        review_items = combined['review_items']
        extra = {'planning_context': combined['planning_context']}
    return {'view': 'compact', 'workspace': metadata, **extra,
        'current_input_revision': org.input_revision, 'current_availability_revision': org.availability_revision,
        'current_fingerprint': current, 'health': health, 'summary': health.get('summary'),
        'review_progress': review_progress,
        'rule_changes': approved_rules.for_reader(db, actor, workspace, outdated=review_progress.get('stale_inputs')),
        'review_items': review_items, 'reviewer_involved': reviews.contributed(db, workspace, actor.identity_id),
        'can_change_fixed': actor.permits('coordinator') and unrestricted(db, actor, access_record(db, workspace)),
        'can_redo': can_redo,
        'swap_id': swap_id,
        'approvals': ([record(row) for row in db.scalars(select(m.Approval).where(m.Approval.workspace_id == workspace.id))]
                      if etag_meta is None or etag_meta.get('approvals', True) else [])}


def _window(db, actor, workspace, query, settings):
    """The rota's sessions in the days asked for: the query, its bounds and the department's time zone."""
    require(0 < (query.end - query.start).days <= settings.workspace_read_max_days,
            'WORKSPACE_READ_WINDOW', f'Choose 1 to {settings.workspace_read_max_days} days', 422)
    org = db.get(m.Organisation, actor.organisation_id)
    lo, hi = local_date_span(query.start, query.end, org.timezone)
    return select(m.Shift).where(m.Shift.workspace_id == workspace.id, m.Shift.start < hi, m.Shift.end > lo), lo, hi, org.timezone


def _sessions(db, workspace, shifts, lo, hi, *, page=None):
    """Projected sessions and the total before paging. Edits need the entire window."""
    columns = shift_select_columns(db)
    selected = list(db.execute(shifts.with_only_columns(*columns).order_by(m.Shift.start, m.Shift.id)).mappings())
    total = len(selected)
    if not total:
        return [], 0
    # Issued rows can disappear in projection. Only an ordinary draft pages one-to-one.
    partial = (page is not None and (page.start > 0 or page.stop < total)
               and workspace.status == 'draft' and workspace.base_publication_id is None
               and workspace.replaces_publication_id is None and workspace.context_draft_id is None
               and workspace.archived_at is None and access_record(db, workspace)['purpose'] == 'alternative')
    focus = {row['id'] for row in (selected[page] if partial else selected)}
    if not focus:
        return [], total
    peers = []
    first = min(aware(row['start']) for row in selected)
    last = max(aware(row['end']) for row in selected)
    required = focus if partial else None
    if first < lo or last > hi:
        # Overnight tails can meet an own session outside the displayed day, just as external ones can.
        peers = list(db.execute(select(*columns).where(m.Shift.workspace_id == workspace.id,
            m.Shift.start < last, m.Shift.end > first, or_(m.Shift.start >= hi, m.Shift.end <= lo))).mappings())
        if partial:
            # Even empty overnight duties can extend the external work and absence lookup.
            required = focus.union(row['id'] for row in selected if aware(row['start']) < lo or aware(row['end']) > hi)
            required.update(row['id'] for row in peers)
    records = shift_records(db, [*selected, *peers], draft_page=required)
    projected = project_series_shifts(db, workspace, records, window=(lo, hi))
    rows = [row for row in projected if row['id'] in focus]
    if partial:
        return rows, total
    return (rows if page is None else rows[page]), len(rows)


def _labelled(db, actor, workspace, rows, query, timezone, *, include_wishes=True):
    """Sessions as this reader sees them, with window wishes on first pages and edits."""
    from packages.contracts.schemas import PERMISSIONS
    from .people import duty_ranks
    from .series_conflicts import session_actions
    from .wishes import planner_effects, snapshot_wishes
    if workspace.status in ('published', 'superseded') and not actor.permits(*PERMISSIONS['publications.read_team']):
        from .leadership import qualified_lead_marks
        rows = qualified_lead_marks(db, actor.department_id, rows, workspace_id=workspace.id)
    items = duty_ranks(db, actor.department_id, rows, timezone, issued=workspace.status in ('published', 'superseded'))
    items = session_actions(db, actor, project_draft_type_labels(db, workspace, items))
    # Even on later pages, participant effects need the full rota allocation before date clipping.
    has_participants = any(row['participants'] for row in items)
    rota_wishes = snapshot_wishes(db, [workspace.department_id], workspace) if include_wishes or has_participants else []
    if has_participants and rota_wishes:
        planner_effects({'workspace': {'starts_on': workspace.starts_on, 'ends_on': workspace.ends_on},
                         'wishes': rota_wishes, 'shifts': items}, timezone, outcomes=False)
    items = visible_shifts(actor, items)
    if not include_wishes:
        return items, []
    start, end = query.start.isoformat(), query.end.isoformat()
    return items, [{k: v for k, v in row.items() if k != 'outcome_reasons'} for row in rota_wishes
                   if row['first_day'] < end and row['last_day'] >= start]


def _related(finding):
    """The sessions each observation of a finding speaks of: (observation, their ids)."""
    from packages.domain.validation import finding_observations
    for row in finding_observations({'findings': [finding]}):
        related = set((row.get('detail') or {}).get('affected_shift_ids') or [])
        if row.get('shift_id'):
            related.add(row['shift_id'])
        yield row, related


def _checks(db, workspace, shifts, lo, hi):
    """The findings and cover rows of these days, and the ids of the rota's own sessions, as far as its check knows them."""
    from .rota_summary import workspace_validation
    ids = set(db.scalars(shifts.with_only_columns(m.Shift.id)))

    def in_window(finding):
        for row, related in _related(finding):
            if related:
                if related & ids:
                    return True
            elif not row.get('start') or not row.get('end') or (aware(row['start']) < hi and aware(row['end']) > lo):
                return True  # Unlocated, rota-wide findings must never disappear.
        return False

    validation = published_check(db, workspace, workspace_validation(db, workspace) or {})
    rows = [row for row in validation.get('findings', []) if in_window(row)]
    coverage = [row for row in validation.get('coverage', []) if row['shift_id'] in ids
        and (not row.get('start') or not row.get('end') or (aware(row['start']) < hi and aware(row['end']) > lo))]
    return rows, coverage, {*ids, *(row['shift_id'] for row in validation.get('coverage') or ())}


def _disclosed(db, actor, findings, own):
    from .leave_disclosure import disclose_leave
    from .series_conflicts import finding_actions
    return disclose_leave(db, actor, finding_actions(db, actor, {'findings': findings}, own=own))['findings']


def part(db, actor, workspace, query, settings):
    shifts, lo, hi, timezone = _window(db, actor, workspace, query, settings)
    limit = query.limit or settings.workspace_read_page_size
    require(limit <= settings.workspace_read_page_size, 'WORKSPACE_READ_LIMIT',
            f'Read at most {settings.workspace_read_page_size} items at a time', 422)
    page = slice(query.offset, query.offset + limit)
    coverage, wishes = [], []
    if query.part == 'shifts':
        rows, total = _sessions(db, workspace, shifts, lo, hi, page=page)
        items, wishes = _labelled(db, actor, workspace, rows, query, timezone, include_wishes=query.offset == 0)
    else:
        rows, coverage, own = _checks(db, workspace, shifts, lo, hi)
        items = _disclosed(db, actor, rows[page], own)
        total = len(rows)
    return {'workspace_id': workspace.id, 'revision': workspace.revision, 'part': query.part,
        'start': query.start.isoformat(), 'end': query.end.isoformat(), 'items': items, 'total': total, 'offset': query.offset,
        'limit': limit, 'has_more': query.offset + len(items) < total,
        'coverage': coverage[page], 'coverage_total': len(coverage),
        'coverage_has_more': query.offset + limit < len(coverage), 'wishes': wishes}


def edited(db, actor, workspace, query, settings, shift_ids):
    """What `part` and `compact` say of these days now, without the sessions, cover and findings that `shift_ids` leave
    as they were: a page that holds the days replaces exactly what this names, and shows what a fresh read shows."""
    require(bool(shift_ids), 'WORKSPACE_READ_SESSIONS', 'Name the sessions to read', 422)
    # First: once the rota's check is loaded, `stored_checks` no longer takes the display kept while a check is pending.
    detail = compact(db, actor, workspace)
    shifts, lo, hi, timezone = _window(db, actor, workspace, query, settings)
    rows, _ = _sessions(db, workspace, shifts, lo, hi)
    named = set(shift_ids)
    # A session these now overlap with shows it too, though nothing in it was edited.
    named |= {conflict['other_shift_id'] for row in rows if row['id'] in named
              for conflict in row.get('double_booking_conflicts', ()) if conflict.get('other_shift_id')}
    items, wishes = _labelled(db, actor, workspace, [row for row in rows if row['id'] in named], query, timezone)
    findings, coverage, own = _checks(db, workspace, shifts, lo, hi)
    findings = [row for row in findings if any(not related or related & named for _, related in _related(row))]
    coverage = [row for row in coverage if row['shift_id'] in named]
    return {'workspace_id': workspace.id, 'revision': workspace.revision, 'part': query.part,
        'start': query.start.isoformat(), 'end': query.end.isoformat(), 'items': items, 'total': len(items), 'offset': 0, 'limit': len(items),
        'has_more': False, 'coverage': coverage, 'coverage_total': len(coverage), 'coverage_has_more': False,
        'wishes': wishes, 'shift_ids': sorted(named), 'findings': _disclosed(db, actor, findings, own),
        'detail': detail}

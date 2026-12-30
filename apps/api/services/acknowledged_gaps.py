"""Exact, reviewed non-safety gaps on the existing accepted-issues state."""
from sqlalchemy import func, select
from apps.api import models as m
from apps.api.change_snapshots import metadata_only_before_snapshot
from apps.api.errors import require
from apps.api.snapshots import workspace_content, workspace_snapshot_record
from packages.domain.rota_summary import rota_summary
from . import reviews
from .rota_adjustments import adjustment_review_items, remove_rejected_adjustments


def projection(workspace, validation=None, *, summary=None, db=None, actor=None):
    from .published_changes import with_older_problems_setting
    value = (summary if summary is not None else rota_summary(
        with_older_problems_setting(workspace, validation if validation is not None else workspace.validation),
        accepted_issues=workspace.accepted_issues or []))['fix_list']
    value = {**value, 'summary': {**value['summary'], 'check_status': None, 'check_queued_at': None}}
    projected = {**value, 'workspace_id': workspace.id, 'revision': workspace.revision,
                 'review_items': review_items(workspace, current=value)}
    if db is not None and actor is not None:
        from .finding_privacy import redact_fix_list
        projected = redact_fix_list(db, actor, projected)
    return projected


def require_accepted(db, actor, workspace, result, *, reviewed=False, changed_rules=()):
    require(not result.get('scope') or bool(workspace.base_publication_id), 'PARTIAL_CHECK',
            'A partial check cannot qualify a whole rota; check the complete rota before review or publication', 422)
    raw_value = projection(workspace, result)
    must = [c for c in raw_value['causes'] if c['level'] == 'must']
    blocked = raw_value['summary']['submit_blocked']
    refresh = blocked and any(
        row.get('rule_id') in changed_rules or (row.get('detail') or {}).get('refresh_baseline')
        for cause in must if not cause['acknowledgement']
        for row in cause['evidence'])
    cache = {}
    value = raw_value
    if db is not None and actor is not None:
        from .finding_privacy import redact_fix_list
        value = redact_fix_list(db, actor, raw_value, cache=cache)
    message = ('A department rule changed since this draft was created. Refresh the draft baseline to review the change.'
               if refresh else 'Fix safety findings and acknowledge each remaining mandatory cause with a reason')
    open_causes = [cause for cause in value['causes'] if cause['level'] == 'must' and not cause['acknowledgement']]
    capacity_messages = list(dict.fromkeys(
        row['message'] for cause in open_causes for row in cause['evidence']
        if (row.get('detail') or {}).get('current_capacity') and row.get('message')))
    if capacity_messages:
        message = ' '.join(capacity_messages[:3])
        if len(capacity_messages) > 3:
            message += f' And {len(capacity_messages) - 3} more in the Fix list.'
    if result.get('scope') == 'published_changes' and open_causes and not refresh and not any(cause['acknowledgeable'] for cause in open_causes):
        # Nothing here can be accepted with a reason, so never offer it: say what is open, also where it was not changed.
        message = ' '.join(['Fix this first.', *dict.fromkeys(cause['sentence'] for cause in open_causes[:3]),
                            *([f'And {len(open_causes) - 3} more in the Fix list.'] if len(open_causes) > 3 else [])])
    if not refresh and (older := [cause for cause in open_causes if cause.get('already_published')]):
        # Only where the department wants older problems to stop a change (#4952).
        message = ' '.join([
            f"{'This problem is' if len(older) == 1 else 'These problems are'} older than your change:" if len(older) == len(open_causes)
            else 'Your change and older problems stop it:', *dict.fromkeys(cause['sentence'] for cause in open_causes[:3]),
            *([f'And {len(open_causes) - 3} more in the Fix list.'] if len(open_causes) > 3 else []),
            f'Repair {"it" if len(older) == 1 else "them"} in this change, or ask an admin to let changes pass beside older problems.'])
    if (result.get('fix_list_state') or {}).get('assignment_limits'):
        message = 'Fix the mandatory conflicts found after saving the draft assignment, or undo the edit.'
    if blocked:
        # The other rota's duty is named in the details only: a refused swap keeps the message, and its staff read that.
        from apps.api.serialization import without_round_evidence
        from .series_conflicts import finding_actions
        projected_result = finding_actions(db, actor, without_round_evidence(result))
        require(False, 'VALIDATION_FAILED', message, 422,
                {**projected_result, 'fix_list': value, **({'refresh_baseline': True} if refresh else {})})
    if reviewed:
        require(all(c['acknowledgement'].get('decisions') for c in must), 'GAPS_NOT_REVIEWED',
                'An independent approver must decide every acknowledged gap before publication', 409)
        require_absence_confirmations(db, workspace, result)
    return value


def absence_open_review_items(workspace, *, check=None):
    """Per-point confirmation review items for everything an absence-only change leaves open (#4952)."""
    from packages.domain.published_problems import absence_open_points
    from .published_changes import with_published_change_settings
    resolved = with_published_change_settings(workspace, check if check is not None else workspace.validation)
    if (not resolved or resolved.get('scope') != 'published_changes'
            or not resolved.get('only_absences') or not resolved.get('absence_can_publish_uncovered')):
        return []
    return [
        {
            'id': point['id'],
            'kind': 'absence_open_point',
            'name': point['label'],
            'sentence': point['sentence'],
            'rule_id': point.get('rule_id'),
            'reason': None,
            'source': point,
        }
        for point in absence_open_points(resolved, workspace_id=workspace.id)
    ]


def require_absence_confirmations(db, workspace, result):
    """Verify every current absence-open point matches the exact confirmed evidence from approval (#4952)."""
    current = absence_open_review_items(workspace, check=result)
    expected_pairs = {(item['id'], item['source']['evidence_hash']) for item in current}
    recorded = [
        row for row in (workspace.validation or {}).get('review_item_decisions', [])
        if row.get('kind') == 'absence_open_point'
        and row.get('accept') is True
        and row.get('content_revision') == workspace.content_revision
        and row.get('fingerprint') == workspace.submitted_fingerprint
    ]
    if not expected_pairs and not recorded:
        return
    active_decisions = reviews.decisions(db, workspace)
    require(bool(active_decisions), 'STALE_APPROVAL',
            'The open points from this absence require renewed confirmation before publishing.', 409)
    for dec in active_decisions:
        confirmed = {
            (row['item_id'], row.get('evidence_hash'))
            for row in recorded
            if row.get('review_decision_id') == dec.id
        }
        require(confirmed == expected_pairs, 'STALE_APPROVAL',
                'The open points from this absence changed since approval. Reopen or withdraw, check and obtain renewed confirmation before publishing.',
                409)


def submit(db, actor, workspace, result, acknowledgements, reason, *, changed_rules=()):
    if (result.get('fix_list_state') or {}).get('assignment_limits'):
        return require_accepted(db, actor, workspace, result, changed_rules=changed_rules)
    value = projection(workspace, result)
    by_id = {c['id']: c for c in value['causes'] if c['level'] == 'must'}
    selected = [a.cause_id for a in acknowledgements]
    require(len(set(selected)) == len(selected), 'DUPLICATE_ACKNOWLEDGEMENT', 'Give one reason per cause')
    for item in acknowledgements:
        require(item.cause_id in by_id, 'CAUSE_CHANGED', 'The cause changed; read the current Fix list', 409)
        require(by_id[item.cause_id]['acknowledgeable'], 'SAFETY_RULE', 'Safety findings cannot be acknowledged', 409)
    active = {c['id'] for c in value['causes'] if c['acknowledgement']}
    retained = [row for row in workspace.accepted_issues or [] if not row.get('cause_id') or row['cause_id'] in active]
    if acknowledgements or retained != (workspace.accepted_issues or []):
        shift_count = db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id)) or 0
        before = metadata_only_before_snapshot(workspace_snapshot_record(workspace), shift_count=shift_count)
        replaced = {key for cid in selected for key in by_id[cid]['finding_keys']}
        at = m.now().isoformat()
        workspace.accepted_issues = [a for a in retained if a['key'] not in replaced and a.get('cause_id') not in selected] + [
            {'key': key, 'cause_id': item.cause_id, 'evidence_hash': by_id[item.cause_id]['evidence_hash'],
             'reason': item.reason, 'by': actor.identity_id, 'at': at,
             'content_revision': workspace.content_revision, 'decisions': []}
            for item in acknowledgements for key in by_id[item.cause_id]['finding_keys']]
        db.add(m.ChangeSet(workspace_id=workspace.id, before_snapshot=before,
            resulting_content_revision=workspace.content_revision, actor_id=actor.identity_id, reason=reason))
    return require_accepted(db, actor, workspace, result, changed_rules=changed_rules)


def require_gap_decisions(db, actor, workspace, result, value):
    current = require_accepted(db, actor, workspace, result)
    must = [c for c in current['causes'] if c['level'] == 'must']
    accepted = {d.item_id for d in value.decisions if d.kind == 'gap' and d.accept}
    require(accepted == {c['id'] for c in must}, 'GAP_DECISION_REQUIRED',
            'Explicitly accept every acknowledged cause or return the rota to its coordinator', 409)


def _expected_decision_kind(item):
    if item['kind'] == 'acknowledged_gap':
        return 'gap'
    if item['kind'] == 'absence_open_point':
        return 'absence_open_point'
    return 'adjustment'


def validate_item_decisions(db, actor, workspace, value):
    items = {item['id']: item for item in review_items(workspace)}
    selected = {d.item_id: d for d in value.decisions}
    require(len(selected) == len(value.decisions) and selected.keys() == items.keys(),
            'REVIEW_DECISIONS_REQUIRED', 'Decide every current adjustment, acknowledged gap and absence open point once', 409)
    require(all(d.kind == _expected_decision_kind(items[ident])
                for ident, d in selected.items()), 'REVIEW_ITEM_CHANGED', 'Use the current item kind', 409)
    for ident, d in selected.items():
        if items[ident]['kind'] == 'absence_open_point':
            require(isinstance(d.evidence_hash, str) and bool(d.evidence_hash.strip())
                    and d.evidence_hash == items[ident]['source']['evidence_hash'],
                    'REVIEW_ITEM_CHANGED',
                    'An open point changed since you read it; reload and confirm the current open points', 409)
    if items:
        require_item_reviewer(db, actor, workspace, value)


def require_item_reviewer(db, actor, workspace, value):
    delegation = db.get(m.ReviewDelegation, value.delegation_id) if value.delegation_id else None
    require(reviews.can_review(db, actor, workspace,
            authority_id=delegation.delegator_id if delegation else None), 'SELF_APPROVAL',
            'Rota review items require an independent approver', 403)


def review_items(workspace, *, current=None):
    open_items = absence_open_review_items(workspace)
    acknowledged = audit_rows(workspace)
    if not acknowledged:
        # The Fix list only filters acknowledgements; with none, rebuilding it cannot change the items.
        return open_items + adjustment_review_items(workspace)
    from .published_changes import with_older_problems_setting
    current = current if current is not None else rota_summary(with_older_problems_setting(workspace, workspace.validation),
        accepted_issues=workspace.accepted_issues or [])['fix_list']
    active = {c['id'] for c in current['causes'] if c['acknowledgement']}
    return open_items + adjustment_review_items(workspace) + [
        {'id': row['cause_id'], 'kind': 'acknowledged_gap', 'reason': row['reason'], 'source': row}
        for row in acknowledged if row['cause_id'] in active]


def reject_items(db, actor, workspace, value):
    """Reject selected entries; a modified candidate always returns for repair and renewed review."""
    from . import planning
    selected = {d.item_id for d in value.decisions if not d.accept}
    items = {item['id']: item for item in review_items(workspace)}
    require(selected <= items.keys(),
            'REVIEW_ITEM_CHANGED', 'Select current review items once each', 409)
    reviews.approve_step(db, actor, workspace, value, record_decision=False)
    decisions_audit = decision_rows(actor, value, workspace=workspace, items=items)
    before = workspace_content(db, workspace)
    remove_rejected_adjustments(workspace, selected)
    workspace.accepted_issues = [row for row in workspace.accepted_issues or [] if row.get('cause_id') not in selected]
    workspace.status = 'draft'
    workspace.submitted_fingerprint = None
    workspace.submitted_at = None
    workspace.review_snapshot = None
    person = db.get(m.Identity, actor.identity_id)
    workspace.return_note = {'by': actor.identity_id, 'by_name': person.display_name,
                            'at': m.now().isoformat(), 'reason': value.recorded_reason}
    from .published_changes import on_reviewed
    on_reviewed(db, actor, workspace, value.recorded_reason)
    from .common import supersede_outbox
    supersede_outbox(db, actor, [], prefixes=(f'review:{workspace.id}:',),
                     states=("queued", "retry", "available_in_app"))
    planning.outbox(db, actor, f'review_rejected:{workspace.id}:{workspace.content_revision}',
                    'returned', {'workspace_id': workspace.id})
    reply = planning.changed(db, actor, workspace, before, value.recorded_reason, review_rejection=True)
    return {**reply, 'fix_list': projection(workspace, db=db, actor=actor), 'review_items': review_items(workspace),
            'gap_acknowledgements': audit_rows(workspace),
            'review_item_decisions': decisions_audit,
            'rejected_review_items': [items[key] for key in sorted(selected)]}


def record_decision(actor, workspace, value, decision):
    if not value.decisions:
        return
    self_approval = {'self_approval_id': decision.self_approval_id} if decision.self_approval_id else {}
    items = {item['id']: item for item in review_items(workspace)}
    rows = decision_rows(actor, value, self_approval=self_approval, workspace=workspace, items=items, decision=decision)
    prior = [
        row for row in (workspace.validation or {}).get('review_item_decisions', [])
        if row.get('kind') == 'absence_open_point'
        and row.get('content_revision') == workspace.content_revision
        and row.get('review_decision_id') not in {None, decision.id}
    ]
    workspace.validation = {**(workspace.validation or {}), 'review_item_decisions': prior + rows}
    gaps = {row['item_id']: {'by': row['by'], 'at': row['at'], 'reason': row['reason'],
                           'review_decision_id': decision.id, **self_approval}
            for row in rows if row['kind'] == 'gap'}
    if gaps:
        workspace.accepted_issues = [{**a, 'decisions': [*a.get('decisions', []), gaps[a['cause_id']]]}
                                     if a.get('cause_id') in gaps else a for a in workspace.accepted_issues or []]


def decision_rows(actor, value, *, self_approval=None, workspace=None, items=None, decision=None):
    at = m.now().isoformat()
    rows = []
    for item in value.decisions:
        row = {**item.model_dump(mode='json', exclude_none=True), 'reason': item.reason or value.recorded_reason,
               'by': actor.identity_id, 'at': at, **(self_approval or {})}
        if item.kind == 'absence_open_point' and items and item.item_id in items:
            source = items[item.item_id]['source']
            require(isinstance(item.evidence_hash, str) and bool(item.evidence_hash.strip())
                    and item.evidence_hash == source['evidence_hash'],
                    'REVIEW_ITEM_CHANGED',
                    'An open point changed since you read it; reload and confirm the current open points', 409)
            row.update({
                'point_kind': source['point_kind'],
                'code': source['code'],
                'evidence_hash': item.evidence_hash,
                'finding_key': source['finding_key'],
                'person_id': source.get('person_id'),
                'shift_id': source.get('shift_id'),
                'shift_ids': source.get('shift_ids'),
                'rule_id': source.get('rule_id'),
                'sentence': source.get('sentence'),
            })
            if workspace is not None:
                row['fingerprint'] = workspace.submitted_fingerprint
                row['content_revision'] = workspace.content_revision
            if decision is not None:
                row['review_decision_id'] = decision.id
                row['step_key'] = decision.step_key
        rows.append(row)
    return rows


def reopen_undo(db, actor, workspace, reason):
    """Reopening increments content revision; retain an acknowledgement-only Undo at that revision."""
    if not any(a.get('cause_id') for a in workspace.accepted_issues or []):
        return
    shift_count = db.scalar(select(func.count()).select_from(m.Shift).where(m.Shift.workspace_id == workspace.id)) or 0
    before = metadata_only_before_snapshot(workspace_snapshot_record(workspace), shift_count=shift_count)
    before['workspace']['accepted_issues'] = [a for a in workspace.accepted_issues or [] if not a.get('cause_id')]
    db.add(m.ChangeSet(workspace_id=workspace.id, before_snapshot=before,
        resulting_content_revision=workspace.content_revision + 1, actor_id=actor.identity_id, reason=reason))


def audit_rows(workspace):
    grouped = {}
    for row in workspace.accepted_issues or []:
        if row.get('cause_id'):
            grouped[row['cause_id']] = {k: v for k, v in row.items() if k != 'key'}
    return list(grouped.values())

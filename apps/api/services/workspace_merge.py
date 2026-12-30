"""Authorized, fingerprint-bound three-way merge through the ordinary planning writer."""
from copy import deepcopy
from datetime import date

from sqlalchemy import insert, select

from apps.api import models as m
from apps.api.errors import require
from apps.api.snapshots import domain_snapshot, workspace_content, snapshot_hash
from packages.contracts import schemas as s
from packages.domain.workspace_merge import plan, overlay
from packages.domain.proposal_reconciliation import comparison
from packages.domain.time import aware, local_midnight
from . import planning_groups as groups
from .common import expected, scoped
from .planning_preparation import command_compute, command_id, command_time
from .workspace_access import require_edit, append_access
from .job_slots import heavy_queue_admission


# Why something is not merged, in the planner's words (packages/domain/workspace_merge.py names the cause).
LEFT_OUT = {
    'another_group': 'This change is outside your group.',
    'gone': 'This session is no longer in the rota.',
    'added': 'You added this session in your draft. Neither the session nor its people are merged.',
    'deleted': 'You deleted this session in your draft. The rota keeps it and its people.',
    'no_base': 'This session has no match in the rota.',
    'locked': 'Locked in your draft only. The people are merged, the lock is not.',
    'unlocked': 'Unlocked in your draft only. The rota keeps its lock.',
    'type_version': 'Your draft has another version of this duty type. The people are merged, the version is not.',
    'details': 'You changed other details of the session. The people are merged, the details are not.',
    'keep_assigned': 'Only a Rota Coordinator sets “Keep assigned” in the rota. The rota’s own setting stays.'}


# What stays behind without anybody's work being lost, by its own name.
KEPT_BEHIND = {'locked': 'Locks', 'unlocked': 'Unlocked sessions', 'type_version': 'Duty type version', 'details': 'Session details',
               'keep_assigned': 'Keep assigned'}


def left_out_words(facts):
    if 'moved' not in facts['causes']:
        return ' '.join(LEFT_OUT[cause] for cause in facts['causes'])
    others = [word for word in facts['fields'] if word != 'closed']
    did = [f"changed the {', '.join(others)}"] if others else []
    if 'closed' in facts['fields']:
        did.append('closed the session' if facts['closed'] else 'reopened the session')
    return f"You {' and '.join(did)} in your draft. The rota keeps its own; your people here are not merged."


def admit(db, actor, source, target):
    require_edit(db, actor, source)
    require_edit(db, actor, target)
    require(source.created_by == actor.identity_id, 'DRAFT_OWNER_ONLY', 'Only the draft creator can merge it', 403)
    require(source.id != target.id and source.status == target.status == 'draft'
            and source.archived_at is target.archived_at is None,
            'WORKFLOW_STATE', 'Choose two active drafts', 409)
    require(groups.access_record(db, source)['purpose'] == 'sandbox' and
            groups.access_record(db, target)['purpose'] == 'integrated',
            'MERGE_TARGET_INVALID', 'Merge a sandbox into the department rota', 409)
    require(source.starts_on == target.starts_on and source.ends_on == target.ends_on,
            'MERGE_PERIOD', 'Draft and rota must cover the same period', 409)
    fork, _ = merge_chain(db, source, target)
    return fork


def merge_chain(db, source, target):
    """Return the first-copy fork and the intermediate copies leading to it.

    Each copy records a map from its new session ids to its parent's ids. The
    root fork remains the three-way base for the merge, while the maps let a
    later copy be compared with that same first copy.
    """
    current, chain, seen = source, [], set()
    while True:
        require(current.id not in seen, 'FORK_BASE_REQUIRED',
                'This draft has no mergeable base for this rota', 409)
        seen.add(current.id)
        fork = db.scalar(select(m.WorkspaceForkBase).join(m.Workspace, m.Workspace.id == m.WorkspaceForkBase.workspace_id).where(
            m.WorkspaceForkBase.workspace_id == current.id, m.Workspace.department_id == source.department_id))
        require(fork is not None, 'FORK_BASE_REQUIRED',
                'This draft has no mergeable base for this rota', 409)
        # A copy without people cannot safely be merged through a later copy.
        # Its empty participants are indistinguishable from an intentional removal.
        if fork.source_workspace_id == target.id:
            return fork, chain
        require(not copy_omitted_people(fork), 'FORK_BASE_REQUIRED',
                'This copy did not include people and cannot be merged', 409)
        chain.append(fork)
        current = db.get(m.Workspace, fork.source_workspace_id)
        require(current is not None and current.department_id == source.department_id,
                'FORK_BASE_REQUIRED', 'This draft has no mergeable base for this rota', 409)


def copy_omitted_people(fork):
    """Whether a fork snapshot deliberately copied sessions without their people."""
    base_rows = {row['id']: row for row in (fork.base_content or {}).get('shifts', [])}
    return any(base_rows.get((fork.session_map or {}).get(copied.get('id')), {}).get('participants')
               and not copied.get('participants')
               for copied in (fork.fork_content or {}).get('shifts', []))


def first_copy_content(source_content, chain):
    """Rename a final copy's sessions to the ids used by the first copy."""
    if not chain:
        return source_content
    mapped = deepcopy(source_content)
    maps = [fork.session_map or {} for fork in chain]
    for row in mapped.get('shifts', []):
        sid = row['id']
        for session_map in maps:
            sid = session_map.get(sid, sid)
        row['id'] = sid
    return mapped


def prepare(db, actor, source, target):
    fork = admit(db, actor, source, target)
    _, chain = merge_chain(db, source, target)
    content = workspace_content(db, target)
    source_content = first_copy_content(workspace_content(db, source), chain)
    data = domain_snapshot(db, target)
    versions = groups.load_groups(db, actor.department_id, starts_on=target.starts_on, ends_on=target.ends_on)
    live_group_data = groups._live_group_data(db, target, data, versions)
    resolver = groups._live_group_resolver(db, target, data, versions, prepared=live_group_data)
    is_coordinator = groups.coordinator(db, actor)
    def allowed(pid, shift, row):
        primary = resolver.primary(pid, shift, row)
        # D19 assigns unowned/ambiguous people to the coordinator; other groups remain excluded.
        return is_coordinator if primary is None else actor.identity_id in primary['editor_identity_ids']
    def adjustment_allowed(row):
        pid = row.get('person_id')
        if not pid:
            return False
        interval = {'id': 'adjustment', '_date_projection': True,
            'start': local_midnight(date.fromisoformat(str(row.get('starts_on') or target.starts_on)), data['organisation']['timezone']).isoformat(),
            'end': local_midnight(date.fromisoformat(str(row.get('ends_on') or target.ends_on)), data['organisation']['timezone']).isoformat()}
        return allowed(pid, interval, interval)
    settled = []
    bundles = plan(source.id, fork.base_content, fork.fork_content, source_content, content,
                   fork.session_map, assignment_allowed=allowed, adjustment_allowed=adjustment_allowed, settled=settled,
                   coordinator=is_coordinator, organisation=data['organisation'])
    for bundle in bundles:
        adjustment = bundle.get('yours') or bundle.get('before') or {}
        person = data['people'].get(bundle.get('person_id') or adjustment.get('person_id'), {})
        subject = person.get('display_name') or 'This session'
        sentence = (adjustment.get('sentence') or f"{subject}: {adjustment.get('policy_name') or 'rota adjustment'}"
            if bundle.get('field') else f"{subject}: {len(bundle['changes'])} assignment changes" if bundle.get('person_id')
            else f"{len(bundle['changes'])} assignment change" + ('' if len(bundle['changes']) == 1 else 's') if bundle['changes'] else
            KEPT_BEHIND.get(next(iter(bundle['facts'].get('causes', ())), None), 'Session changes'))
        explanations = {
            'fits': 'These draft changes fit the current rota.',
            'both_changed': 'The draft and current rota both changed this work. Choose which to retain.',
            'protected_coupling': ' '.join(sorted(set(bundle['facts'].get('protection_reasons', [])))) or 'Keep this protected work in the rota.',
            'input_changed': 'The session definition changed after this draft was copied. Review the current inputs.',
            'out_of_scope': LEFT_OUT['another_group'] if bundle.get('field') else left_out_words(bundle['facts'])}
        if bundle.get('person_id') and len(bundle['changes']) == 1:
            sentence = f"{subject}: 1 assignment change"
        bundle['facts'].update(sentence=sentence, detail=explanations[bundle['kind']],
            shift_ids=sorted({c['shift_id'] for c in bundle['changes']} | {
                row['shift_id'] for row in bundle['facts'].get('sessions', ()) if row['shift_id']}))
        for changed in bundle['changed_inputs']:
            changed['what'] = 'Session definition changed'
    # The preview uses the same final-pairing authority as a direct edit. A draft
    # change that fails this gate remains visible but cannot be selected.
    from apps.api.errors import Problem
    from .supervisor_options import require_final_pairings
    default_choices = {b['id']: 'yours' for b in bundles if b['kind'] == 'fits'}
    candidate = overlay(content, bundles, default_choices)
    current_by_id = {row['id']: row for row in content['shifts']}
    changed_shift_ids = {change['shift_id'] for bundle in bundles for change in bundle.get('changes', ())}
    entries = [({**row, 'type_snapshot': None}, row['participants'], current_by_id.get(row['id']), ())
               for row in candidate['shifts'] if row['id'] in changed_shift_ids
               and any(p.get('supervisor_person_id') for p in row.get('participants', ()))]
    if entries:
        try:
            require_final_pairings(db, actor, target, entries)
        except Problem:
            for bundle in bundles:
                if bundle.get('kind') == 'fits' and any(c['shift_id'] in {row[0]['id'] for row in entries}
                                                        for c in bundle.get('changes', ())):
                    bundle.update(kind='protected_coupling', allowed_choices=['not_merged'])
                    bundle['facts'].setdefault('protection_reasons', []).append(
                        'This supervisor pairing fails the same authority check as a direct edit.')
    binding = {'source_hash': snapshot_hash(source_content), 'source_revision': source.revision,
        'target_fingerprint': data['fingerprint'], 'target_revision': target.revision,
        'group_versions': versions, 'settings': groups.settings_definition(db, actor.department_id),
        'fork_base_id': fork.id, 'bundles': bundles,
        'generation_role_bindings': live_group_data.get('generation_role_bindings')}
    # Sessions and adjustments, as the preview counts them; the people of one session are one change.
    already = len({key if len(key) == 2 and isinstance(key[1], tuple) else key[0] for key in settled})
    return content, data, bundles, snapshot_hash(binding), fork, already, chain


def checked(db, data, content, bundles, choices, binding, *, for_apply=False):
    candidate = overlay(content, bundles, choices)
    touched = {c['shift_id'] for b in bundles if choices.get(b['id']) in {'yours', 'left_out'} for c in b['changes']}
    for shift in candidate['shifts']:
        if shift['id'] in touched:
            shift['revision'] += 1
            if shift.get('series_id'):
                shift['series_modified'] = True
    workspace = db.get(m.Workspace, data['workspace']['id'])
    original = workspace.rule_adjustments, workspace.target_overrides
    try:
        with db.no_autoflush:
            workspace.rule_adjustments = candidate['workspace'].get('rule_adjustments', [])
            workspace.target_overrides = candidate['workspace'].get('target_overrides', [])
            after_data = domain_snapshot(db, workspace, own_shifts=candidate['shifts'])
    finally:
        workspace.rule_adjustments, workspace.target_overrides = original
    from .planning import complete_check
    defaults = data['department'].get('generation_defaults')
    baseline = workspace.validation if complete_check(workspace.validation, data, defaults) else None
    from packages.domain.input_manifest import manifest
    after_data['workspace'] = {**after_data['workspace'], 'content_revision': workspace.content_revision + 1}
    after_data['input_manifest'] = manifest(after_data)
    after_data['fingerprint'] = after_data['input_manifest']['token']
    # The request's cooperative budget, if it has one: a synchronous merge's check stops at its deadline, as
    # every other prepared check does. Captured now; the check computes after this transaction ends.
    budget = {'_check_budget': check} if (check := db.info.get('_check_budget')) else {}
    def compute():
        from packages.domain.validation import evaluate
        from packages.domain.rota_summary import rota_summary, fix_list_context
        value = after_data
        before = baseline if baseline is not None else evaluate({**data, **budget}, session_parts=True)
        if baseline is None:
            before['input_manifest'] = data['input_manifest']
        # A merge that changes only participants can reuse the target's complete receipt.
        # Session definitions, dates, adjustments and rule/input changes keep the full fallback.
        from .planning import assignment_validation_scope
        partial = assignment_validation_scope(value, {
            'workspace': data['workspace'], 'shifts': content['shifts'], 'input_manifest': data['input_manifest'],
        }, before)
        from packages.domain.generation import requires_strict_proof
        if requires_strict_proof(value):
            partial = None
        after = evaluate({**value, **budget, **({'_partial': partial} if partial is not None else {})},
                         session_parts=for_apply, _skip_rounds=False)
        # Preview consumes findings only; the saved canonical check also owns its full score.
        if for_apply:
            from packages.domain.score import schedule_score, score_dependencies
            from packages.domain.finding_causes import DIAGNOSTIC_VERSION
            after.update(score=schedule_score({**value, **budget}, after, defaults), diagnostic_version=DIAGNOSTIC_VERSION,
                         score_dependencies=score_dependencies(defaults))
        after['fix_list_context'] = fix_list_context(value)
        compared = comparison(before, after)
        from .issues import issue_key
        old_surplus = {issue_key(f): f['detail']['scheduled'] - f['detail']['places']
                       for f in before['findings'] if f['code'] == 'SURPLUS_COVER'}
        surplus = [f for f in after['findings'] if f['code'] == 'SURPLUS_COVER' and
            f['detail']['scheduled'] - f['detail']['places'] > old_surplus.get(issue_key(f), 0)]
        if surplus:
            compared = {**compared, 'no_new_problems': False,
                        'new_or_worse_findings': [*compared['new_or_worse_findings'], *surplus]}
        return {'validation': after, 'comparison': compared,
                'fix_list': rota_summary(after, candidate['shifts'], candidate['workspace'].get('accepted_issues') or [])['fix_list']}
    result = command_compute(db, 'workspace_merge', data, compute, options={'binding': binding, 'choices': choices,
        'after': after_data['fingerprint'], 'for_apply': for_apply})
    return {**result, 'data': after_data}


def reasoned_blockers(findings, rows):
    """What the merged reasons admit into the rota, for its audit event: codes and ids, never the reason itself."""
    reasoned = [row for row in rows if row['override_reason']]
    # Rule findings can cover several sessions. Match their evidence set so an
    # admitted reason is recorded without importing older exceptions elsewhere.
    def matched(finding):
        person_id = finding.get('person_id')
        if not person_id:
            return False
        detail = finding.get('detail') or {}
        sessions = set(detail.get('affected_shift_ids') or ())
        sessions.update(value for key in ('previous_shift_id', 'next_shift_id', 'from_shift_id', 'to_shift_id')
                        if (value := detail.get(key)))
        if finding.get('shift_id'):
            sessions.add(finding['shift_id'])
        if any(row['person_id'] == person_id and row['shift_id'] in sessions for row in reasoned):
            return True
        # Limit findings describe a person's whole workload window and often
        # choose an older duty as their representative shift. A reasoned duty
        # inside that window is the admitted exception being audited.
        if finding.get('code') not in {'MAX_HOURS', 'MAX_DUTIES', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_WEEKENDS'}:
            return False
        start, end = finding.get('start'), finding.get('end')
        if not start or not end:
            return False
        start, end = aware(start), aware(end)
        return any(row['person_id'] == person_id and
                   aware(row['start']) < end and start < aware(row['end'])
                   for row in reasoned)

    found = [{key: f[key] for key in ('code', 'person_id', 'shift_id', 'rule_id') if f.get(key)} for f in findings
             if (f.get('detail') or {}).get('override_applied')
             and matched(f)]
    return [row for index, row in enumerate(found) if row not in found[:index]]


def preview(db, actor, command):
    value = s.WorkspaceMergePreviewInput.model_validate(command.payload)
    if value.background:
        return enqueue(db, actor, command, value)
    target = scoped(db, m.Workspace, command.target_id, actor)
    expected(target, command.expected_revision)
    source = scoped(db, m.Workspace, value.source_workspace_id, actor)
    content, data, bundles, binding, fork, already, _ = prepare(db, actor, source, target)
    # Each bundle's first choice is the careful one: what fits is merged, what is contested stays the rota's.
    choices = {b['id']: value.choices[b['id']] if value.choices.get(b['id']) in b['allowed_choices'] else b['allowed_choices'][0]
               for b in bundles}
    selected = {key: choice for key, choice in choices.items() if choice == 'yours'}
    check = checked(db, data, content, bundles, selected, binding)
    payload = {'source_workspace_id': source.id, 'target_workspace_id': target.id,
        'source_revision': source.revision, 'source_content_revision': source.content_revision,
        'target_revision': target.revision, 'target_content_revision': target.content_revision,
        'fork_base_id': fork.id, 'copied_at': fork.created_at.isoformat(), 'binding': binding, 'bundles': bundles,
        'already_in_rota': already, 'choices': choices, 'selected_bundle_ids': sorted(selected), 'after': check['fix_list']['summary'],
        'new_or_worse_findings': check['comparison']['new_or_worse_findings'],
        'can_apply': check['comparison']['no_new_problems']}
    proposal = m.WorkspaceMergeProposal(id=command_id(db), created_at=command_time(db),
        department_id=actor.department_id, source_workspace_id=source.id, target_workspace_id=target.id,
        source_revision=source.revision, source_content_revision=source.content_revision,
        target_revision=target.revision, target_content_revision=target.content_revision,
        payload=payload, actor_id=actor.identity_id, reason=value.reason)
    db.add(proposal)
    db.flush()
    return {'merge': {'id': proposal.id, **payload}}


def apply(db, actor, command):
    from .planning import changed, chunks, remove_participants, selected_shifts, assignment_source
    value = s.WorkspaceMergeApplyInput.model_validate(command.payload)
    if value.background:
        return enqueue(db, actor, command, value)
    target = scoped(db, m.Workspace, command.target_id, actor)
    expected(target, command.expected_revision)
    proposal = scoped(db, m.WorkspaceMergeProposal, value.merge_id, actor)
    require(proposal.actor_id == actor.identity_id, 'NOT_FOUND', 'Record not found', 404)
    require(proposal.status == 'preview' and proposal.target_workspace_id == target.id,
            'MERGE_STATE', 'Choose an unused preview for this rota', 409)
    source = scoped(db, m.Workspace, proposal.source_workspace_id, actor)
    before, data, bundles, binding, _, _, chain = prepare(db, actor, source, target)
    require(binding == proposal.payload['binding'], 'MERGE_STALE',
            'The draft, rota or scheduling inputs changed; preview the merge again', 409)
    by_id = {b['id']: b for b in bundles}
    stored_selected = set(proposal.payload['selected_bundle_ids'])
    if value.bundle_ids is not None:
        require(set(value.bundle_ids) == stored_selected, 'MERGE_STALE',
                'The selected merge changes differ from the preview; preview the merge again', 409)
    require(value.choices.keys() <= by_id.keys(), 'MERGE_BUNDLE', 'Choose bundles from this preview', 422)
    stored_choices = proposal.payload['choices']
    for key, choice in value.choices.items():
        require(choice == stored_choices.get(key), 'MERGE_CHOICE',
                'The merge choice differs from the preview; preview the merge again', 422)
    choices = dict(stored_choices)
    selected = stored_selected
    active = [b for b in bundles if choices.get(b['id']) in {'yours', 'left_out'}]
    require(active, 'NO_MERGE_CHANGES', 'Choose at least one authorized draft change', 422)
    changes = [c for b in active for c in b['changes']]
    touched = {c['shift_id'] for c in changes}
    check = checked(db, data, before, bundles, choices, binding, for_apply=True)
    require(check['comparison']['no_new_problems'], 'MERGE_CONFLICT',
            'These changes introduce or worsen mandatory findings or exceed cover places; resolve them before merging', 409,
            check['comparison']['new_or_worse_findings'])
    proposed = overlay(before, bundles, choices)
    from .supervisor_options import require_final_pairings
    before_by_id = {row['id']: row for row in before['shifts']}
    pairing_entries = []
    for row in proposed['shifts']:
        if row['id'] not in touched or not any(p.get('supervisor_person_id') for p in row.get('participants', ())):
            continue
        pairing_entries.append(({**row, 'type_snapshot': None}, row['participants'], before_by_id.get(row['id']), ()))
    if pairing_entries:
        require_final_pairings(db, actor, target, pairing_entries)
    # Imported adjustments retain their author/reason, and are re-admitted against current rule definitions.
    from .policies import effective_sources
    from .planning import rule_adjustment_rows
    policy_ids = {b['yours']['policy_id'] for b in active if b.get('field') and b.get('yours')}
    policies = {p.id: p for p in db.scalars(select(m.Policy).where(m.Policy.id.in_(policy_ids)))} if policy_ids else {}
    effective = effective_sources(db, actor, list(policies.values())) if policies else {}
    for b in active:
        entry = b.get('yours')
        if b.get('field') and entry:
            policy = policies.get(entry['policy_id'])
            require(policy is not None and policy.department_id == actor.department_id,
                    'MERGE_RULE_CHANGED', 'An adjusted rule is no longer available', 409)
            policy = effective[policy.id]
            require(policy['revision'] == entry.get('policy_revision'), 'MERGE_RULE_CHANGED',
                    'An adjusted rule changed; update the draft adjustment first', 409)
            if b['field'] == 'rule_adjustments':
                args = {k: entry[k] for k in s.RuleAdjustmentInput.model_fields if k in entry}
                rule_adjustment_rows(target, policy, s.RuleAdjustmentInput.model_validate(args), entry['by'], db=db)
            else:
                rule = policy['definition']['rule']
                require(rule['kind'] == 'block_quota' and rule['comparison'] == 'target',
                        'TARGET_ONLY', 'Only configurable targets may be imported', 409)
    shifts = selected_shifts(db, target, touched)
    remove_participants(db, [(c['shift_id'], c['person_id']) for c in changes])
    planned_assignments = {(row['id'], p['person_id']): p for row in check['data']['shifts'] for p in row['participants']}
    rows, authors = [], {actor.identity_id, *(workspace.created_by for workspace in
        [source, *[scoped(db, m.Workspace, fork.source_workspace_id, actor) for fork in chain]])}
    for b in active:
        if b.get('yours') and b.get('field'):
            authors.add(b['yours'].get('by'))
        for c in b['changes']:
            if c.get('source', {}).get('source_actor_id'):
                authors.add(c['source']['source_actor_id'])
            if c['yours'] is not None:
                reason = c['yours']['override_reason']
                p = s.ParticipantInput.model_validate(
                    {key: value for key, value in c['yours'].items() if key not in s.AssignmentSource.model_fields}).model_dump(mode='json')
                p['start'], p['end'] = aware(p['start']), aware(p['end'])
                planned = planned_assignments[c['shift_id'], c['person_id']]
                provenance = assignment_source(actor, planned['source'])
                if reason:
                    # The merge is audited by its actor below. The assignment keeps the author and instant of the
                    # typed reason, so its exception remains attributable after the draft is archived.
                    reason_at = c['yours'].get('source_at') or c.get('source', {}).get('source_at')
                    provenance.update(source_actor_id=c['yours'].get('source_actor_id')
                                      or c.get('source', {}).get('source_actor_id') or actor.identity_id,
                                      source_at=aware(reason_at) if reason_at else provenance['source_at'])
                rows.append({'id': planned['id'], 'created_at': command_time(db), 'revision': planned['revision'],
                    'shift_id': c['shift_id'], **p, **provenance, 'override_reason': reason})
    for batch in chunks(rows):
        db.execute(insert(m.Assignment), batch)
    if blockers := reasoned_blockers(check['validation']['findings'], rows):
        db.info.setdefault('_assignment_override_blockers', []).extend(blockers)
    for row in shifts.values():
        row.revision += 1
        if row.series_id:
            row.series_modified = True
    target.rule_adjustments = proposed['workspace'].get('rule_adjustments', [])
    target.target_overrides = proposed['workspace'].get('target_overrides', [])
    db.flush()
    result = changed(db, actor, target, before, value.reason, prepared=(check['validation'], check['data']))
    if groups.access_record(db, source)['visibility'] == 'private':
        append_access(db, actor, source, 'shared', 'sandbox', value.reason)
    source.archived_at = command_time(db)
    source.revision += 1
    proposal.status, proposal.revision = 'applied', proposal.revision + 1
    proposal.payload = {**proposal.payload, 'applied_bundle_ids': [b['id'] for b in active],
                        'contributor_identity_ids': sorted(authors - {None}), 'final_fix_list': check['fix_list']}
    result.update(merge_id=proposal.id, source_workspace_id=source.id, shared=True,
                  applied_bundle_ids=[b['id'] for b in active])
    return result


def enqueue(db, actor, command, value):
    from apps.api.serialization import job_record
    target = scoped(db, m.Workspace, command.target_id, actor)
    expected(target, command.expected_revision)
    if command.kind == 'workspace.merge.preview':
        source = scoped(db, m.Workspace, value.source_workspace_id, actor)
    else:
        proposal = scoped(db, m.WorkspaceMergeProposal, value.merge_id, actor)
        require(proposal.actor_id == actor.identity_id, 'NOT_FOUND', 'Record not found', 404)
        require(proposal.status == 'preview' and proposal.target_workspace_id == target.id,
                'MERGE_STATE', 'Choose an unused preview for this rota', 409)
        source = scoped(db, m.Workspace, proposal.source_workspace_id, actor)
    admit(db, actor, source, target)
    admission = heavy_queue_admission(db, target.department_id)
    require(admission['allowed'], 'HEAVY_QUEUE_CAP',
            'This organisation has reached its heavy-job queue limit. Wait for a run to finish or ask an operator to raise the limit.',
            429, {key: admission[key] for key in ('queued', 'queued_cap', 'running', 'running_cap')})
    inputs = {'workspace': {'id': target.id}, 'source_id': source.id, 'source_revision': source.revision,
              'command': command.model_copy(update={'payload': {**command.payload, 'background': False}}).model_dump(mode='json')}
    job = m.Job(department_id=actor.department_id, workspace_id=target.id, requested_by=actor.identity_id,
                kind='merge_preview' if command.kind == 'workspace.merge.preview' else 'merge_apply',
                input_fingerprint=snapshot_hash(inputs), input_snapshot=inputs)
    db.add(job)
    db.flush()
    return {'job': job_record(job)}

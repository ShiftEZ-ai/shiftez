"""Schedule › Resolve issues: one action on many findings of a draft's rota check.

An issue is one finding of the check stored on the draft, named by `issue_key` (the web client builds the same key in
apps/web/src/issues.ts). Each batch is ONE command: one change set (so one Undo), one audit event, one full re-check.
Its reply carries what the page patches in place: the sessions it touched, the sessions it removed and the issues that
came and went, so the page never reloads the rota.

Replace puts, in each issue's place, the best available person exactly as Pick someone ranks them
(staffing.check_people with best=True: never anyone a mandatory rule blocks; no new finding first; fewest hours this
week, then in the rota, then a per-session stable shuffle of person ids). Issues are taken in session order and each
pick is placed before the next, so later picks see earlier ones. The plan is deterministic for the same rota, so Apply recomputes it (or reuses the
preview's, worked out from the same inputs) and refuses when it differs from the preview the coordinator saw (`plan_hash`).
"""
import copy
from sqlalchemy import select
from apps.api import models as m
from apps.api.auth import require_role
from apps.api.errors import require
from apps.api.snapshots import domain_snapshot, fingerprint, snapshot_hash, shift_records, workspace_content
from packages.contracts import schemas as s
from packages.domain.validation import evaluate
from packages.domain.feasibility import compare_findings
from packages.domain.rota_summary import acceptance, accepted_by_key, normalized_check, issue_key
from .common import scoped, expected
from .staffing import (_cached_events_current, _engine_refs, _ephemeral_snapshot, _get_staffing_bundle,
                       _staffing_index_key, check_people, move_seat, people_index, MAX_SCOPE_SHIFTS)
from . import planning
from .planning_groups import require_change_authority, unrestricted
from .workspace_access import require_edit

def _indexed_check(workspace):
    """Keep all normalized evidence for freshness and safety, including rows sharing one issue key."""
    check = normalized_check(workspace.validation)
    require(check is not None, 'NOT_CHECKED', 'Check the rota before resolving its issues', 409)
    return check, {issue_key(f): f for f in check.get('findings', [])}


def stored_findings(workspace):
    return _indexed_check(workspace)[1]


def chosen(db, workspace, keys, *, source=None, indexed=None):
    check, found = indexed if indexed is not None else _indexed_check(workspace)
    current_fp = source['fingerprint'] if source is not None else None
    if current_fp is None and db is not None and hasattr(workspace, 'id'):
        from apps.api.snapshots import cheap_fingerprints
        current_fp = cheap_fingerprints(db, [workspace], checks={workspace.id: workspace.validation}).get(workspace.id)
    if current_fp is None:
        current_fp = fingerprint(db, workspace)
    if workspace.validation.get('fingerprint') != current_fp:
        # Organisation revisions include unrelated edits; only a changed full check invalidates these issues.
        snap = source if source is not None else domain_snapshot(db, workspace)
        fresh = evaluate({**snap, '_skip_rounds': True})['findings']
        stored = check['findings']
        def evidence(value):
            # Candidate explanations may change while the checked breach stays the same. The key and evidence
            # state are derived from it, and checks stored before they existed lack them.
            if isinstance(value, dict):
                return {key: evidence(item) for key, item in value.items()
                        if key not in {'cause', 'fix_hints', 'finding_key', 'evidence_state'}}
            if isinstance(value, list):
                return [evidence(item) for item in value]
            return value
        require(sorted(evidence(fresh), key=snapshot_hash) == sorted(evidence(stored), key=snapshot_hash), 'STALE_CHECK',
                'The rota issues changed. Check the rota again and select its current issues before resolving them.', 409)
    gone = sum(k not in found for k in keys)
    require(not gone, 'ISSUE_GONE', f'{gone} of the selected issues {"is" if gone == 1 else "are"} no longer in the rota check; '
            'reload the list', 409)
    return [found[k] for k in dict.fromkeys(keys)]


def seats(findings):
    """(session, person) → the issue keys about that person on that session, in key order."""
    out = {}
    for f in findings:
        if f.get('shift_id') and f.get('person_id'):
            out.setdefault((f['shift_id'], f['person_id']), []).append(issue_key(f))
    return out


# The plans worked out lately, by everything they are worked out from: Apply after a preview of the same rota and
# selection reuses the preview's plan instead of ranking every place again (best_replacements is pure).
# shortcut: per process, up to 16 plans (then cleared); a miss (a restart, another process) only works the plan out again.
PLANS = {}


def _plan_engine_scope(db):
    """Weak (root_engine, current_pool) identity for process-local PLANS isolation, or None if unavailable."""
    if not hasattr(db, 'get_bind'):
        return None
    try:
        return _engine_refs(db)
    except Exception:
        return None


def _plan_key_dead(key):
    if not isinstance(key, tuple) or len(key) < 2:
        return False
    if key[0] == 'fast':
        return key[1][0]() is None or key[1][-1]() is None
    if key[0] == 'plan':
        return key[1][0]() is None or key[1][1]() is None
    return False


def _prune_dead_plan_keys():
    for key in [k for k in list(PLANS) if _plan_key_dead(k)]:
        PLANS.pop(key, None)


def plan_replacements(db, actor, workspace, keys, findings=None, *, read_only_preview=False):
    """Who would take each selected person's place (see `best_replacements`) and the plan's hash."""
    if findings is None:
        indexed = _indexed_check(workspace)
        stored = indexed[1]
        selected = seats([stored[k] for k in keys if k in stored])
    else:
        selected = seats(findings)
    access = require_edit(db, actor, workspace)
    is_unrestricted = unrestricted(db, actor, access)
    before = None
    if not is_unrestricted:
        before = workspace_content(db, workspace)
        require_change_authority(db, actor, workspace, before, after={**before, 'shifts': [
            {**row, 'participants': [p for p in row['participants'] if (row['id'], p['person_id']) not in selected]}
            for row in before['shifts']]})

    fast_key = None
    cache_key = event_meta = None
    if read_only_preview and findings is None:
        cache_key, event_meta = _staffing_index_key(db, actor, workspace, allow_read_only_in_write_tx=True)
        if cache_key is not None:
            dedup_keys = tuple(dict.fromkeys(keys))
            fast_key = ('fast', cache_key, dedup_keys, (workspace.validation or {}).get('fingerprint'))
            cached = PLANS.get(fast_key)
            if cached is not None:
                c_rows, _c_inputs, c_starts, c_cached_at, c_event_window, c_has_recurring = cached
                if _cached_events_current(
                        db, workspace,
                        cached_at=c_cached_at,
                        event_window=c_event_window,
                        has_recurring_events=c_has_recurring):
                    rows = copy.deepcopy(c_rows)
                    from .supervisor_options import require_destination_people_by_day
                    require_destination_people_by_day(db, actor, [({'start': c_starts[r['shift_id']]}, ids)
                                                                  for r in rows if r.get('replacement_id') and (ids := {
                                                                      *filter(None, [r.get('supervisor_person_id')]),
                                                                      *([r['replacement_id']] if r.get('trainee_ids') else [])})])
                    return rows, snapshot_hash({'workspace_id': workspace.id,
                                                'content_revision': workspace.content_revision, 'plan': rows})
                PLANS.pop(fast_key, None)

    bundle = None
    if read_only_preview and cache_key is not None:
        bundle = _get_staffing_bundle(db, actor, workspace, precomputed_key=(cache_key, event_meta),
                                      allow_read_only_in_write_tx=True)
        source = bundle['source']
    else:
        source = domain_snapshot(db, workspace)

    targets = seats(chosen(db, workspace, keys, source=source, indexed=indexed)) if findings is None else selected
    require(len(source['shifts']) <= MAX_SCOPE_SHIFTS * 2, 'STAFFING_SCOPE_LIMIT', 'Narrow the planning period to replace people.', 409)
    people = (set(bundle['department_people']) if bundle is not None
              else {row['person_id'] for row in source['memberships'] if row['department_id'] == actor.department_id})
    engine_scope = _plan_engine_scope(db)
    inputs = snapshot_hash({'organisation_id': actor.organisation_id, 'department_id': actor.department_id,
                            'workspace_id': workspace.id, 'fingerprint': source['fingerprint'],
                            'people': sorted(people), 'targets': sorted([*k, v] for k, v in targets.items())})
    rows = None
    if engine_scope is not None:
        rows = PLANS.get(('plan', engine_scope, inputs))
        if rows is None:
            rows = next(
                (v[0] for k, v in list(PLANS.items())
                 if isinstance(k, tuple) and len(k) >= 2 and k[0] == 'fast'
                 and (k[1][0], k[1][-1]) == engine_scope
                 and k[1][0]() is not None and k[1][-1]() is not None
                 and v[1] == inputs),
                None,
            )
    if rows is None:
        rows = best_replacements(source, targets, people)
        if engine_scope is not None:
            _prune_dead_plan_keys()
            if len(PLANS) >= 16:
                PLANS.clear()
            if fast_key is None or bundle is None:
                PLANS[('plan', engine_scope, inputs)] = rows
    if before is not None:
        starts = {row['id']: row['start'] for row in before['shifts']}
    elif bundle is not None:
        starts = {sid: row['start'] for sid, row in bundle['shifts_by_id'].items()}
    else:
        starts = {row['id']: row['start'] for row in source['shifts'] if row.get('workspace_id') == workspace.id}
    if fast_key is not None and bundle is not None:
        _prune_dead_plan_keys()
        if len(PLANS) >= 16 and fast_key not in PLANS:
            PLANS.clear()
        used_starts = {r['shift_id']: starts[r['shift_id']] for r in rows if r['shift_id'] in starts}
        PLANS[fast_key] = (rows, inputs, used_starts, bundle['cached_at'], bundle['event_window'],
                           bundle['has_recurring_events'])
    rows = copy.deepcopy(rows)  # the kept plan never changes with a reply
    # Each proposed supervisor needs strict authority on its session's local day now, on every call: a kept plan
    # cannot outlive a sharing or membership change, and preview refuses exactly what Apply would.
    from .supervisor_options import require_destination_people_by_day
    require_destination_people_by_day(db, actor, [({'start': starts[r['shift_id']]}, ids)
                                                  for r in rows if r.get('replacement_id') and (ids := {
                                                      *filter(None, [r.get('supervisor_person_id')]),
                                                      *([r['replacement_id']] if r.get('trainee_ids') else [])})])
    return rows, snapshot_hash({'workspace_id': workspace.id, 'content_revision': workspace.content_revision, 'plan': rows})


def seat_duties(shift, seat):
    """What the person in `seat` does for the others on the session: leads the team, supervises these assignments."""
    return {'team_lead': bool(seat.get('team_lead')),
            'trainee_ids': [p['id'] for p in shift['participants'] if p['id'] != seat['id']
                            and p.get('supervisor_person_id') == seat['person_id']]}


def takes_over(index, shift, seat, holds, people):
    """Those of `people` who may lead and supervise in `seat`'s place, by the validator's own tests. Their duties, rest
    and limits are `check_people`'s to judge."""
    from packages.domain import leadership
    from packages.domain.time import aware
    from packages.domain.validation import can_supervise_rank, qualified_supervisor
    data = dict(index['fast'])
    leadership.prepare(data)
    duty = {**shift, 'participants': [p for p in shift['participants'] if p['id'] != seat['id']]}
    boundaries = leadership.lead_order_boundaries(data, duty) if holds['team_lead'] else None
    trainees = [(p, max(aware(p['start']), aware(seat['start'])), min(aware(p['end']), aware(seat['end'])))
                for p in duty['participants'] if p['id'] in holds['trainee_ids']]
    trainees = [(p, a, b) for p, a, b in trainees if a < b]

    def able(pid):
        row = {**seat, 'person_id': pid, 'supervisor_person_id': None, 'fixed': False}
        return (all(qualified_supervisor(data, shift, row, a, b) and can_supervise_rank(data, shift, pid, p['person_id'], a, b)
                    for p, a, b in trainees)
                and (not holds['team_lead'] or not leadership.nomination_failures(data, duty, row, boundaries=boundaries)))
    present = {p['person_id'] for p in shift['participants']}
    return {pid for pid in people if pid not in present and able(pid)}


def best_replacements(source, targets, people):
    """One row per (session, person) of `targets` ({(shift_id, person_id): keys}), in session order: the best available
    of `people` for that place, or `replacement_id` None (stays open) with why. Pure: `source` is not changed."""
    focus = set(source['focus_ids'])  # picks are placed in copies of these sessions' seats
    shifts = {row['id']: dict(row, participants=[dict(p) for p in row['participants']]) for row in source['shifts'] if row['id'] in focus}
    work = {**source, 'shifts': [shifts.get(row['id'], row) for row in source['shifts']],
            '_resolver_clock_cache': {}}
    # Only calendar clocks survive candidate changes; membership intersections belong to each evaluation.
    work.pop('_scope_interval_cache', None)
    index = people_index(work)  # worked out once; each pick keeps it current
    index['_batch_targets'] = len(targets)
    rows = []
    with _ephemeral_snapshot(index):
        for shift_id, person_id in sorted(targets, key=lambda t: (shifts[t[0]]['start'] if t[0] in shifts else '', *t)):
            shift = shifts.get(shift_id)
            seat = next((p for p in shift['participants'] if p['person_id'] == person_id), None) if shift else None
            row = {'keys': targets[(shift_id, person_id)], 'shift_id': shift_id, 'person_id': person_id,
                   'assignment_id': seat['id'] if seat else None, 'replacement_id': None, 'replacement_name': None,
                   'status': 'open', 'why': None, 'findings': []}
            if seat is None:
                row['why'] = 'They are no longer on this session'
            elif shift['locked'] or shift['cancelled']:
                row['why'] = 'The session is locked or cancelled'
            else:
                # Someone who can take over the team lead and the trainees too comes first: a stand-in without them only
                # moves the problem. Nobody can: the place is still covered, and the row says what is left to choose.
                holds = seat_duties(shift, seat)
                able = takes_over(index, shift, seat, holds, people) if any(holds.values()) else set()
                best = check_people(work, shift, seat, able, best=True, index=index, holds=holds, own_role=True)[0] if able else []
                taken = bool(best)  # only this check judged them with the lead and the trainees too
                if not best:
                    best, _ = check_people(work, shift, seat, people, best=True, index=index, own_role=True)
                if not best:
                    row['why'] = 'No one free who no rule stops'
                else:
                    pick = best[0]
                    row.update(replacement_id=pick['person_id'], replacement_name=pick['display_name'], status=pick['status'],
                               findings=pick['findings'])
                    supervisor = ((pick.get('supervision') or {}).get('proposal') or {}).get('supervisor_person_id')
                    if supervisor:
                        row['supervisor_person_id'] = supervisor
                    if taken:
                        row.update({k: v for k, v in holds.items() if v})
                    elif any(holds.values()):
                        row['left'] = [k for k, v in holds.items() if v]
                    if taken and holds['trainee_ids']:
                        for other in shift['participants']:
                            if other['id'] in holds['trainee_ids']:
                                other['supervisor_person_id'] = pick['person_id']
                    move_seat(index, shift, seat, pick['person_id'], supervisor, team_lead=taken and holds['team_lead'])
                    row.update(participation=seat['participation'], overtime=seat['overtime'])
            rows.append(row)
    return rows


def seat_supervisors(rows):
    """Who supervises each assignment `rows` change, in the plan's own order: a later row decides over an earlier one.
    The trainees of someone replaced go with the place when the plan says so; one replaced after that keeps their own."""
    out = {}
    for row in rows:
        out[row['assignment_id']] = row.get('supervisor_person_id')
        out.update(dict.fromkeys(row.get('trainee_ids', ()), row['replacement_id']))
    return out


def preview(db, actor, value: s.IssuePreviewInput) -> dict:
    require_role(actor, 'coordinator')
    workspace = scoped(db, m.Workspace, value.workspace_id, actor)
    expected(workspace, value.expected_revision)
    require(workspace.status == 'draft' and workspace.archived_at is None, 'WORKFLOW_STATE', 'Only a draft can be changed', 409)
    plan, plan_hash = plan_replacements(db, actor, workspace, value.keys, read_only_preview=True)
    found = sum(r['replacement_id'] is not None for r in plan)
    return {'workspace_id': workspace.id, 'workspace_revision': workspace.revision, 'plan': plan, 'plan_hash': plan_hash,
            'replaceable': found, 'open': len(plan) - found,
            'basis': 'Best available first, as Pick someone ranks them: no new issue, then fewest hours this week. '
                     'Nobody a mandatory rule stops is chosen. Nothing is saved until you apply.'}


def batch(db, actor, command):
    value = s.IssueBatch.model_validate(command.payload)
    workspace = planning.draft(db, actor, value.workspace_id, command.expected_revision)
    before = workspace_content(db, workspace)
    baseline, stored = _indexed_check(workspace)
    selected = seats([stored[k] for k in value.keys if k in stored])
    after = {**before, 'shifts': [
        {**row, 'participants': [p for p in row['participants'] if (row['id'], p['person_id']) not in selected]}
        for row in before['shifts']]}
    require_change_authority(db, actor, workspace, before, after=after,
                             session_definitions=value.action == 'remove')
    findings = chosen(db, workspace, value.keys, indexed=(baseline, stored))
    touched, removed, plan, rows = set(), [], None, {}

    def sessions(ids):
        rows = planning.selected_shifts(db, workspace, ids)
        locked = sum(r.locked for r in rows.values())
        require(not locked, 'ASSIGNMENT_LOCKED', f'{locked} of the selected sessions {"is" if locked == 1 else "are"} locked; unlock them first', 409)
        return rows

    if value.action == 'replace':
        plan, plan_hash = plan_replacements(db, actor, workspace, value.keys, findings=findings)
        require(plan_hash == value.plan_hash, 'PLAN_CHANGED', 'The rota changed since the preview; preview the replacements again', 409)
        chosen_rows = [r for r in plan if r['replacement_id']]
        require(chosen_rows, 'NOTHING_TO_REPLACE', 'No one free who no rule stops for the selected issues', 409)
        rows = sessions({r['shift_id'] for r in chosen_rows})
        assignments = {row.id: row for chunk in planning.chunks(sorted({r['assignment_id'] for r in chosen_rows}))
                       for row in db.scalars(select(m.Assignment).where(m.Assignment.id.in_(chunk),
                                                                      m.Assignment.shift_id.in_(rows)))}
        planning.prime_shift_batch(db, actor, {}, ((m.Person, {r['replacement_id'] for r in chosen_rows}),))
        supervisors = seat_supervisors(chosen_rows)
        for r in chosen_rows:
            seat = assignments.get(r['assignment_id'])
            require(seat is not None and seat.shift_id == r['shift_id'] and seat.person_id == r['person_id'],
                    'NOT_FOUND', 'Assignment not found', 404)
            seat.person_id, seat.supervisor_person_id, seat.team_lead, seat.fixed = r['replacement_id'], supervisors[r['assignment_id']], bool(r.get('team_lead')), False
            seat.participation, seat.overtime = 'staff', r['overtime']  # Nobody chose a role: rank and skill decide.
            for key, field in planning.assignment_source(actor, 'manual').items():
                setattr(seat, key, field)
            seat.revision += 1
            touched.add(r['shift_id'])
        moved = {trainee: person for trainee, person in supervisors.items() if trainee not in assignments}
        for chunk in planning.chunks(sorted(moved)):
            for trainee in db.scalars(select(m.Assignment).where(m.Assignment.id.in_(chunk), m.Assignment.shift_id.in_(rows))):
                trainee.supervisor_person_id = moved[trainee.id]
                trainee.revision += 1
    elif value.action == 'unassign':
        pairs = seats(findings)
        require(pairs, 'NOTHING_TO_UNASSIGN', 'None of the selected issues is about a person on a session', 409)
        rows = sessions({sid for sid, _ in pairs})
        planning.remove_participants(db, pairs)
        touched.update(rows)
    elif value.action == 'remove':
        ids = {f['shift_id'] for f in findings if f.get('shift_id')}
        require(ids, 'NOTHING_TO_REMOVE', 'None of the selected issues is about a session', 409)
        rows = sessions(ids)
        planning.remove_selected_shifts(db, workspace, rows)
        removed = sorted(rows)
    else:  # accept
        blocking = sum(f['severity'] == 'error' for f in findings)
        require(not blocking, 'ACCEPT_ADVISORY_ONLY', f'Only advisory issues can be accepted; {blocking} selected '
                f'{"is" if blocking == 1 else "are"} mandatory', 409)
        have = accepted_by_key(workspace.accepted_issues)
        at = m.now().isoformat()
        workspace.accepted_issues = [*(workspace.accepted_issues or []),
                                     *({'key': issue_key(f), 'by': actor.identity_id, 'at': at} for f in findings if acceptance(have, f) is None)]
    for sid in touched:
        row = rows[sid]
        if row.series_id:
            row.series_modified = True
        row.revision += 1
    result = planning.changed(db, actor, workspace, before, value.reason, content_changed=value.action != 'accept',
                              issues_before=stored.keys())
    if plan:  # the full check confirms the reduced one: nobody placed may break a mandatory rule there
        broken = compare_findings(baseline, result['validation'], protect_intervals=True)['new_or_worse_findings']
        require(not broken, 'REPLACEMENT_BLOCKED', 'A replacement would break a mandatory rule; nothing was changed', 409)
    return {**result, 'plan': plan, 'shifts': shift_records(db, [rows[sid] for sid in sorted(touched)]), 'removed_shift_ids': removed}


def issue_changes(before_keys, after):
    """The issues that came and went: `before_keys` the keys checked before, `after` {key: finding} now."""
    return {'added': [f for k, f in after.items() if k not in before_keys], 'removed': sorted(before_keys - set(after))}


def exceptions(db, actor, command):
    """Exception requests for many issues: each checked as `exception.create`; safety rules never."""
    from .policies import create_exception
    value = s.ExceptionBatch.model_validate(command.payload)
    records = []
    for item in value.items:
        policy = scoped(db, m.Policy, item.policy_id, actor)
        require(not s.safety_rule(policy.definition), 'SAFETY_RULE', f'“{policy.name}” keeps people safe, so it cannot have an exception', 409)
        records.append(create_exception(db, actor, s.ExceptionInput(**item.model_dump(), reason=value.reason)))
    return {'records': records}

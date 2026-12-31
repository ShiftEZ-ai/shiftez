"""Select only frozen proposal bundles; current saved work is never rescheduled."""
import copy
from collections import defaultdict
from time import monotonic

from ortools.sat.python import cp_model
from packages.contracts.schemas import GenerationOptions, ParticipantInput
from . import leadership
from .assignment_override import retained_override_reason
from .conditions import resolved_rule_context
from .generation import (allocation_overtime_allowed, assignment_fixed, can_promote_usual_assignee,
                         overtime_role_depends_on_lead)
from .generation_scope import protects_existing
from .input_manifest import shift_input, manifest
from .recurrence import inactive, series_placement_allowed, with_series_state
from .solver_control import SolverControl, TimeLimit
from .validation import chosen_role, evaluate
from .weekly_rounds import current_round_proof
from .time import aware
from .feasibility import compare_findings


def comparison(before, after, *, aggregate_coverage=True, severities=('error',), protect_intervals=True):
    def check(value):
        return {**value, 'status': 'candidate_feasible' if value['valid'] else 'requirements_conflict',
                'diagnostics': [], 'candidate_evidence': []}
    result = compare_findings(check(before), check(after), aggregate_coverage=aggregate_coverage,
                              severities=severities, protect_intervals=protect_intervals)
    if not all((value.get('quota_report') or {}).get('complete', True) for value in (before, after)):
        result.update(comparison_complete=False, no_new_problems=False)
    # An unverified or avoidable round remains a hold even if the baseline
    # already had the same finding. A different retained subset needs a new proof.
    if (after.get('weekly_rounds') or {}).get('decision') in ('avoidable', 'unverified'):
        result.update(comparison_complete=False, no_new_problems=False)
    return result


def participant(row):
    value = ParticipantInput.model_validate({key: row[key] for key in ParticipantInput.model_fields if key in row}).model_dump(mode='json')
    for key in ('start', 'end'):
        value[key] = aware(value[key]).isoformat()
    value['segments'] = [{key: aware(part[key]).isoformat() for key in ('start', 'end')} for part in value['segments']]
    return value


def recurring_lead_promotions(snapshot, result):
    """Recognize a paired edit that keeps the usual assignee and changes only their lead flag."""
    removals = {(r['shift_id'], r['assignment_id'], r['person_id']): i
                for i, r in enumerate(result.get('removals', []))}
    candidates = {}
    for i, addition in enumerate(result.get('additions', [])):
        p = addition['participant']
        key = addition['shift_id'], p.get('id'), p['person_id']
        if p.get('team_lead') and key in removals:
            candidates[key] = i, p
    if not candidates or snapshot['workspace'].get('base_publication_id'):
        return {}
    promotions = {}
    for shift in snapshot['shifts']:
        for old in shift['participants']:
            key = shift['id'], old['id'], old['person_id']
            if key in candidates and can_promote_usual_assignee(snapshot, shift, old):
                i, proposed = candidates[key]
                if participant(proposed) == participant({**old, 'team_lead': True}):
                    promotions[old['id']] = i, removals[key]
    return promotions


def fill_gaps_supervisor_relinks(snapshot, result):
    """Recognize a paired fill-gaps edit that keeps an unprotected booking and changes only its supervisor."""
    if (snapshot.get('generation_options', {}).get('mode') != 'fill_gaps'
            or snapshot['workspace'].get('base_publication_id')):
        return {}
    removals = {(r['shift_id'], r['person_id']): (i, r['assignment_id'])
                for i, r in enumerate(result.get('removals', []))}
    candidates = {}
    for i, addition in enumerate(result.get('additions', [])):
        p = addition['participant']
        key = addition['shift_id'], p['person_id']
        if key in removals:
            candidates[key] = i, p
    if not candidates:
        return {}
    relinks = {}
    for shift in snapshot['shifts']:
        for old in shift['participants']:
            key = shift['id'], old['person_id']
            if key not in candidates or removals[key][1] != old['id']:
                continue
            if assignment_fixed(shift, old) or protects_existing(snapshot, shift, old):
                continue
            i, proposed = candidates[key]
            if (proposed.get('supervisor_person_id') != old.get('supervisor_person_id')
                    and participant(proposed) == participant({**old, 'supervisor_person_id': proposed.get('supervisor_person_id')})):
                relinks[old['id']] = i, removals[key][0]
    return relinks


def keeps_overtime_booking(old, proposed):
    if old is None or not old.get('overtime'):
        return False
    before, after = participant(old), participant(proposed)
    # A paired lead edit can retain an existing overtime booking, including a manual one.
    return all(before[key] == after[key] for key in before if key not in {'team_lead', 'fixed'})


def replaced_bookings(shift, removed):
    """The bookings of this session that a proposal takes out, by person."""
    return {p['person_id']: p for p in shift['participants'] if p['id'] in removed}


def written_role(replaced, participant):
    """The participation and source of a place that a proposal writes. Where the same person stays on the duty, a role
    that a planner chose stays as a chosen one, whatever role the proposal brings; every other role came from rank and
    skill. `replaced`: `replaced_bookings` of the duty."""
    chosen = chosen_role(replaced.get(participant['person_id']) or {})
    return (chosen, 'manual') if chosen else (participant['participation'], 'auto_schedule')


def written_source(replaced, participant):
    """The source of a place that a proposal writes."""
    return written_role(replaced, participant)[1]


def overlay(data, result, additions, removals, *, transient=False):
    """The proposal on its baseline: superseded assignments leave first, then each person holds one place per session.

    The session and person identify a proposed place, so several proposals can share one snapshot, in any order, and
    repeating one changes no assignment.
    """
    # Only sessions and the rota row change: the tables stay shared, and working caches never pass between the two rotas.
    value = {key: copy.deepcopy(part) if key.startswith('_') else part for key, part in data.items()}
    value['workspace'] = {**data['workspace']}
    value['shifts'] = [{**row, 'participants': [{**p} for p in row['participants']]} for row in data['shifts']]
    removed = {result['removals'][i]['assignment_id'] for i in removals}
    places = defaultdict(dict)
    for i in additions:
        addition = result['additions'][i]
        sid, person = addition['shift_id'], addition['participant']['person_id']
        places[sid][person] = {**participant(addition['participant']),
            'id': addition['participant'].get('id') or f'proposal-{sid}-{person}', 'revision': 1}
    changes = defaultdict(list, {sid: list(people.values()) for sid, people in places.items()})
    touched = set(changes) | {result['removals'][i]['shift_id'] for i in removals}
    for row in value['shifts']:
        if row['id'] not in touched:
            continue
        previous = {p['id']: p for p in row['participants']}
        replaced = replaced_bookings(row, removed)
        for p in changes[row['id']]:
            # Apply stores this too: a replaced booking keeps its reason only for the same person and times.
            p['override_reason'] = retained_override_reason(replaced, p['person_id'], p['start'], p['end'])
        proposed = []
        for p in changes[row['id']]:
            role, source = written_role(replaced, p)
            if p['id'] in removed and p['id'] in previous:
                prior = previous[p['id']]
                proposed.append({**prior, **p, 'participation': role, 'source': source,
                                 'revision': prior['revision'] + int(not transient)})
            else:
                proposed.append({**p, 'participation': role, 'source': source})
        row['participants'] = [p for p in row['participants'] if p['id'] not in removed
                               and p['person_id'] not in places.get(row['id'], ())] + proposed
        if not transient:
            row['revision'] += 1
        if row.get('series_id'):
            row['series_modified'] = True
    # Recompute derived per-session state (e.g. capacity_absence) against the overlaid participants
    # before validation or manifest fingerprinting so reviewed plans match saved DB reconciliation.
    value = with_series_state(value)
    if not transient:
        value['workspace']['content_revision'] += 1
        value['input_manifest'] = manifest(value)
        value['fingerprint'] = value['input_manifest']['token']
    return value


def reconcile(current, frozen, result, addition_indexes, removal_indexes, *, subset_search_percent, baseline=None, evaluator=None, check_budget=None):
    from .generation import requires_strict_proof
    evaluator = evaluator or evaluate
    weekly = requires_strict_proof(current)
    deadline = None
    if weekly:
        options = GenerationOptions.model_validate(current.get('generation_options') or {})
        deadline = monotonic() + options.diagnostic_seconds
    original = {s['id']: s for s in frozen['shifts']}
    now = {s['id']: s for s in current['shifts']}
    existing_people = {sid: {p['person_id'] for p in shift['participants']} for sid, shift in now.items()}
    bundles = {}
    replacement_sessions = {result['removals'][i]['shift_id'] for i in removal_indexes}
    owners = {}
    for field, indexes in (('addition_indexes', addition_indexes), ('removal_indexes', removal_indexes)):
        for i in indexes:
            row = result['additions' if field == 'addition_indexes' else 'removals'][i]
            sid = row['shift_id']
            key = sid if sid in replacement_sessions else 'addition:' + str(i)
            bundle = bundles.setdefault(key, {'shift_id': sid, 'addition_indexes': [], 'removal_indexes': []})
            bundle[field].append(i)
            if field == 'addition_indexes':
                owners[sid, row['participant']['person_id']] = key
    # A proposed named-supervisor relationship is one inseparable proposal bundle.
    for i in addition_indexes:
        row = result['additions'][i]
        own = owners[row['shift_id'], row['participant']['person_id']]
        supervisor = owners.get((row['shift_id'], row['participant'].get('supervisor_person_id')))
        if supervisor and own != supervisor and own in bundles and supervisor in bundles:
            for field in ('addition_indexes', 'removal_indexes'):
                bundles[supervisor][field].extend(bundles[own][field])
            del bundles[own]
            owners = {pair: supervisor if key == own else key for pair, key in owners.items()}
    conflicts, eligible = [], {}
    overtime_context = launch_overtime_context = None
    for key, bundle in bundles.items():
        sid = bundle['shift_id']
        shift, old = now.get(sid), original.get(sid)
        code = None
        if not shift or not old or shift_input(shift) != shift_input(old):
            code = 'CONTENT_CONFLICT'
        elif shift['locked'] or shift.get('cancelled') or inactive(shift):
            code = 'SESSION_NOT_EDITABLE'
        elif any(not series_placement_allowed(current, shift, result['additions'][i]['participant']['person_id'],
                                              existing_people=existing_people[sid])
                 for i in bundle['addition_indexes']):
            code = 'RECURRING_POOL_CHANGED'
        else:
            removed = {result['removals'][i]['assignment_id'] for i in bundle['removal_indexes']}
            replaced = replaced_bookings(shift, removed)
            for i in bundle['addition_indexes']:
                proposed = result['additions'][i]['participant']
                pid = proposed['person_id']
                if not proposed.get('overtime'):
                    continue
                previous = replaced.get(pid)
                retained = keeps_overtime_booking(previous, proposed)
                lead_changed = retained and bool(previous.get('team_lead')) != bool(proposed.get('team_lead'))
                if retained and not lead_changed:
                    continue
                if overtime_context is None:
                    overtime_context = resolved_rule_context(copy.deepcopy(current))
                if proposed.get('team_lead') and not leadership.coverage_qualified(
                        overtime_context, pid, shift, aware(shift['start']), aware(shift['end'])):
                    code = 'LEAD_NOT_QUALIFIED'
                    break
                role, source = written_role(replaced, proposed)
                effective = {**proposed, 'participation': role, 'source': source}
                if retained:
                    if launch_overtime_context is None:
                        launch_overtime_context = resolved_rule_context(copy.deepcopy(frozen))
                    if not overtime_role_depends_on_lead(
                            overtime_context, shift, pid, effective, launch=launch_overtime_context):
                        continue
                if not allocation_overtime_allowed(overtime_context, shift, pid, participant=effective):
                    code = 'OVERTIME_NOT_ALLOWED'
                    break
        if code:
            conflicts.append({'bundle_id': key, **bundle, 'code': code, 'findings': [],
                'launch': shift_input(old) if old else None, 'current': shift_input(shift) if shift else None})
        else:
            eligible[key] = bundle
    for sid, bundle in bundles.items():
        bundle['person_ids'] = sorted({result['additions'][i]['participant']['person_id'] for i in bundle['addition_indexes']} |
                                     {result['removals'][i]['person_id'] for i in bundle['removal_indexes']})
    def indexes(selected):
        return ([i for sid in selected for i in eligible[sid]['addition_indexes']],
                [i for sid in selected for i in eligible[sid]['removal_indexes']])

    promotions = recurring_lead_promotions(frozen, result)

    def check_selection(candidate, additions, removals):
        # Scope and protection belong to the launch. Only pre-existing rows
        # can be protected by fill-gaps, never the selected additions themselves.
        removed = {result['removals'][i]['assignment_id'] for i in removals}
        # Both halves of a recognized in-place promotion preserve the booking.
        removed.difference_update(ident for ident, (i, _) in promotions.items() if i in additions)
        trial = {**candidate, '_round_launch': (frozen, current, removed)}
        if deadline is not None:
            trial['_round_deadline'] = deadline
        if check_budget is not None:
            trial['_check_budget'] = check_budget
        validation = evaluator(trial)
        if weekly and not current_round_proof(trial, validation, launch=frozen):
            return {**validation, 'valid': False}
        return validation

    def compare(before, after):
        changes = comparison(before, after, aggregate_coverage=not weekly)
        if weekly and not current_round_proof(candidate, after, launch=frozen):
            changes.update(comparison_complete=False, no_new_problems=False)
        return changes

    accepted = list(eligible)
    ai, ri = indexes(accepted)
    candidate = overlay(current, result, ai, ri)
    checked = check_selection(candidate, ai, ri)
    selection_rounds = checked.get('weekly_rounds')
    # The chosen selection's own turn order: when it is not proven, the receipt says so even if nothing is kept.
    selection_turns = checked.get('ranked_turns')
    # A complete valid candidate cannot worsen a mandatory finding.  Only a
    # candidate with gaps needs the baseline comparison and subset search.
    if checked['valid'] and (checked.get('quota_report') or {}).get('complete', True):
        changes = {'new_or_worse_findings': [], 'comparison_complete': True, 'no_new_problems': True}
    else:
        if baseline is None:
            if weekly:
                baseline = evaluate({**current, **({'_check_budget': check_budget} if check_budget else {})},
                                    _skip_rounds=True)
            else:
                baseline = evaluator(current)
        changes = compare(baseline, checked)
    optimal, solver_status, phase_timings = True, None, {}
    full_conflicts = changes['new_or_worse_findings']
    if full_conflicts or not changes['comparison_complete']:
        accepted, optimal, solver_status, phase_timings = retain_bundles(
            current, result, eligible, subset_search_percent=subset_search_percent, check_budget=check_budget, deadline=deadline)
        retained = indexes(accepted)
        # The same selection on the same snapshot already has its exact
        # verdict. Never retry an unverified witness with a fresh budget.
        if retained != (ai, ri):
            ai, ri = retained
            candidate = overlay(current, result, ai, ri)
            checked = check_selection(candidate, ai, ri)
            changes = compare(baseline, checked)
        if not changes['no_new_problems']:
            accepted, ai, ri = [], [], []
            candidate, checked = current, baseline
            optimal = False
        for sid in sorted(eligible.keys() - set(accepted)):
            bundle = eligible[sid]
            findings = [f for f in full_conflicts if f.get('proven') is not False
                        and not f.get('implementation_error') and (
                            f.get('shift_id') == bundle['shift_id'] or
                            f.get('person_id') in bundle['person_ids'])]
            conflicts.append({'bundle_id': sid, **bundle,
                              'code': 'MANDATORY_CONFLICT' if findings else 'RECONCILIATION_UNRESOLVED',
                              'findings': findings})
    for conflict in conflicts:
        conflict['person_ids'] = bundles[conflict['bundle_id']]['person_ids']
    status = ('partial' if conflicts else 'ready') if ai or ri else (
        'content_conflict' if any(c['code'] == 'CONTENT_CONFLICT' for c in conflicts) else 'unresolved')
    return {'status': status, 'addition_indexes': sorted(ai), 'removal_indexes': sorted(ri),
            **({'rejected_rounds': selection_rounds} if selection_rounds
               and selection_rounds['decision'] in ('avoidable', 'unverified') else {}),
            **({'rejected_turns': selection_turns} if selection_turns
               and selection_turns['decision'] in ('avoidable', 'unverified') else {}),
            'conflicting_placements': conflicts, 'retention_optimal': optimal,
            'solver_status': solver_status, 'reconciliation_allowance_exhausted': solver_status == 'UNKNOWN',
            'retention_phase_timings': phase_timings,
            'validation': checked, 'data': candidate}


def retain_bundles(current, result, bundles, *, subset_search_percent, check_budget=None, deadline=None):
    """Reuse CP-SAT constraints, cap each existing deficit, then maximize atomic edit bundles.

    The final canonical comparison remains authoritative. A baseline that cannot be
    represented safely or is not proven optimal retains the proposal and commits nothing.
    """
    if type(subset_search_percent) is not int or not 1 <= subset_search_percent <= 99:
        raise ValueError('subset_search_percent must be an integer from 1 to 99')
    control = SolverControl(check_budget=check_budget or current.get('_check_budget'))
    options = GenerationOptions.model_validate({**(current.get('generation_options') or {}), 'mode': 'rebalance'})
    deadline = deadline if deadline is not None else control.started + options.diagnostic_seconds
    control.deadline = deadline - (deadline - control.started) * subset_search_percent / 100
    try:
        selected, optimal, status = _retain_bundles(current, result, bundles, control, options, deadline)
    except TimeLimit:
        selected, optimal, status = [], False, 'UNKNOWN'
    measured = control.timings()
    timings = {phase: measured.get(phase, 0) for phase in ('preparation_seconds', 'baseline_seconds', 'subset_search_seconds')}
    return selected, optimal, status, timings


def _retain_bundles(current, result, bundles, control, options, deadline):
    from .cp_sat import _prepare

    data = copy.deepcopy(current)
    data['generation_options'] = options.model_dump(mode='json')
    data['generation_session_ids'] = sorted({b['shift_id'] for b in bundles.values()})
    removed = {result['removals'][i]['assignment_id'] for b in bundles.values() for i in b['removal_indexes']}
    for row in data['shifts']:
        row['participants'] = [{**p, 'fixed': True} if p['id'] not in removed else p for p in row['participants']]
    prepared = _prepare(data, options.diagnostic_seconds, 1, control, options, False, True, _for_reconciliation=True)
    if 'status' in prepared:
        return [], False, prepared['status']
    model, choices = prepared['model'], prepared['choices']
    base = {(s['id'], p['person_id']): p for s in current['shifts'] for p in s['participants']}
    desired = {}
    flags = {sid: model.new_bool_var('retain:' + sid) for sid in bundles}
    for key, bundle in bundles.items():
        control.check()
        sid = bundle['shift_id']
        for i in bundle['removal_indexes']:
            row = result['removals'][i]
            desired[sid, row['person_id']] = (key, None)
        for i in bundle['addition_indexes']:
            row = result['additions'][i]
            desired[sid, row['participant']['person_id']] = (key, row['participant'])
    pairing_subjects = {(sid, pid) for sid, pid, _supervisor in prepared['pairings']}
    exact = True
    for pair in base.keys() | desired.keys():
        control.check()
        represented = prepared['participants'].get(pair)
        desired_row = desired.get(pair, (None, None))[1]
        if desired_row is not None and pair in base and base[pair]['id'] in removed:
            role, _ = written_role({pair[1]: base[pair]}, desired_row)
            desired_row = {**desired_row, 'participation': role}
        frozen_rows = [base.get(pair), desired_row]
        for row in frozen_rows:
            if row is None:
                continue
            if represented is None:
                exact = False
                continue
            proposed, compiled = participant(row), participant(represented)
            exact = exact and all(proposed[key] == compiled[key] for key in ('start', 'end', 'segments', 'participation'))
            for key, variables in (('overtime', prepared['overtime_choices']), ('team_lead', prepared['lead_vars'])):
                if pair not in variables and proposed[key] != compiled[key]:
                    exact = False
            if pair not in pairing_subjects:
                exact = exact and proposed['supervisor_person_id'] == compiled['supervisor_person_id']
    for pair in set(choices) | set(desired):
        control.check()
        old = base.get(pair)
        sid, new = desired.get(pair, (None, old))
        flag = flags[sid] if sid is not None else 0
        x = choices.get(pair, 0)
        model.add(x == int(old is not None) + (int(new is not None) - int(old is not None)) * flag)
        # A changed role, overtime flag or named supervisor is part of the same indivisible edit.
        for field, variables in (('overtime', prepared['overtime_choices']), ('team_lead', prepared['lead_vars'])):
            if pair in variables:
                before, after = int(bool((old or {}).get(field))), int(bool((new or {}).get(field)))
                model.add(variables[pair] == before + (after - before) * flag)
    for (sid, pid, supervisor), variable in prepared['pairings'].items():
        control.check()
        old = base.get((sid, pid)) or {}
        owner, new = desired.get((sid, pid), (None, old))
        flag = flags[owner] if owner is not None else 0
        before, after = int(old.get('supervisor_person_id') == supervisor), int((new or {}).get('supervisor_person_id') == supervisor)
        model.add(variable == before + (after - before) * flag)
    baseline = model.clone()
    for flag in flags.values():
        baseline.add(baseline.get_bool_var_from_proto_index(flag.index) == 0)
    domains = prepared['diagnostic_domains']
    baseline.minimize(sum(baseline.get_int_var_from_proto_index(i) for i in domains))

    def solve(value):
        solver = cp_model.CpSolver()
        solver.parameters.num_search_workers = 1
        # The diagnostic limit preserves a native incumbent and bounds its infeasibility confirmation.
        phase_deadline = control.deadline
        control.diagnostic_deadline, control.deadline = phase_deadline, None
        try:
            return solver, control.solve(solver, value, 'diagnostics')
        finally:
            control.deadline = phase_deadline

    control.deadline -= control.reserve_seconds
    control.phase('baseline')
    baseline_solver, status = solve(baseline)
    if status != cp_model.OPTIMAL:
        return [], False, baseline_solver.status_name(status)
    control.deadline = deadline - control.reserve_seconds
    control.phase('preparation')
    for index in domains:
        control.check()
        # Each source/interval keeps its own deficit ceiling; no cross-person compensation.
        model.add(model.get_int_var_from_proto_index(index) <= baseline_solver.value(baseline.get_int_var_from_proto_index(index)))
    model.maximize(sum(flag * (len(bundles[key]['addition_indexes']) + len(bundles[key]['removal_indexes']))
                       for key, flag in flags.items()))
    control.check()
    control.phase('subset_search')
    solver, status = solve(model)
    if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        return [], False, solver.status_name(status)
    return [sid for sid, flag in flags.items() if solver.value(flag)], status == cp_model.OPTIMAL and exact, solver.status_name(status)

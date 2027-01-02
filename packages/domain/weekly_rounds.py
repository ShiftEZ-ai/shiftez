"""Strict weekly supervision rounds over the scheduler's legal named pair variables."""
from collections import defaultdict
from time import monotonic

from .conditions import DRAFT_PROOF_AUTHORITY_KEYS
from .fill_priority import allocation_week, trainee_place_credit
from .generation_scope import pooled_anchor, selected_session_ids


# The only ranked fair turn results that clear a roster: a literal OPTIMAL, or nothing left for a solver to decide.
RANKED_CLEARED = (('proven', 'OPTIMAL'), ('proven', 'no_choices'), ('not_applicable', 'no_counted_places'))


def strict_rules(policies):
    return [p for p in policies if p['definition']['rule'].get('strict_weekly_group') is not None]


def blocking_breach(validation):
    from .cp_sat import _PERMITTED_DIAGNOSTIC_DEFICITS
    findings = validation.get('findings') if isinstance(validation, dict) else None
    if not isinstance(findings, list):
        return True
    for finding in findings:
        if (not isinstance(finding, dict) or finding.get('severity') not in ('error', 'warning')
                or not isinstance(finding.get('code'), str) or not finding['code']
                or finding.get('detail') is not None and not isinstance(finding['detail'], dict)):
            return True
        if finding['severity'] == 'error' and (
                finding['code'] not in _PERMITTED_DIAGNOSTIC_DEFICITS or
                finding['code'] == 'LEAD_GAP' and 'maximum' in (finding.get('detail') or {})):
            return True
    return False


def verified_rounds(data, validation, *, proposal=None, launch=None):
    """Only a current whole-rota result can clear weekly rounds or ranked turn order."""
    from .generation import requires_strict_proof

    if not requires_strict_proof(data):
        return True
    if proposal is not None:
        from .proposal_reconciliation import overlay
        launch = data
        data = overlay(data, proposal, range(len(proposal.get('additions', ()))), range(len(proposal.get('removals', ()))),
                       transient=True)
        data['_round_baseline'] = launch
    return current_round_proof(data, validation, launch=launch)


def strict_order_words(data):
    """The strict orders in effect for this rota, as a refusal names them."""
    from .generation import requires_weekly_solver
    from .ranked_turns import requires_ranked_solver
    return ' and '.join(words for words, needed in (('weekly trainee rounds', requires_weekly_solver(data)),
                                                    ('ranked fair turns', requires_ranked_solver(data))) if needed)


def current_round_proof(data, validation, *, launch=None):
    from pydantic import ValidationError
    from packages.contracts.schemas import RankedTurnReport, WeeklyRoundReport
    from .generation import requires_weekly_solver
    from .ranked_turns import requires_ranked_solver
    from .validation import ENGINE_VERSION

    if blocking_breach(validation):
        return False
    if (validation.get('scope') is not None
            or validation.get('_rounds_pending', False) is not False
            or validation.get('_ranked_pending', False) is not False
            or not isinstance(data.get('fingerprint'), str) or not data['fingerprint']
            or validation.get('fingerprint') != data['fingerprint']
            or validation.get('engine_version') != ENGINE_VERSION
            or not data.get('policies')):
        return False
    if requires_ranked_solver(data):
        try:
            ranked = RankedTurnReport.model_validate(validation.get('ranked_turns'))
        except ValidationError:
            return False
        if (ranked.decision, ranked.reason) not in RANKED_CLEARED:
            return False
    if not requires_weekly_solver(data):
        return True
    try:
        report = WeeklyRoundReport.model_validate(validation.get('weekly_rounds'))
    except ValidationError:
        return False
    if not report.rules:
        return False
    from .recurrence import inactive
    from .validation import prepare_assignment_trials

    context = prepare_assignment_trials(data)
    rules = strict_rules(context['policies'])
    shifts = [s for s in context['shifts'] if not inactive(s)]
    return bool(rules) and round_report(
        context, shifts, rules, data['policies'], None, data.get('_check_budget') or (lambda: None),
        retained=report.model_dump(mode='json'), selection=launch)


def round_rule_rows(rules, reached, selected):
    return [{'rule_id': p['id'], 'revision': p.get('revision'), 'line': (p.get('template_line') or {}).get('line', 0) + 1,
             'line_id': (p.get('template_line') or {}).get('id'),
             'group': p['definition']['rule']['strict_weekly_group'],
             'priority': p['definition']['rule']['session_priority'],
             'sessions': len(reached[id(p)]), 'outside_selection': len(reached[id(p)] - selected)}
            for p in rules]


def matching_groups(data, rules, shift, trainee):
    from .generation import allocation_policy_matches

    groups = defaultdict(list)
    for policy in rules:
        if allocation_policy_matches(data, policy, shift, trainee):
            groups[policy['definition']['rule']['strict_weekly_group']].append(policy)
    return groups


def rank_for(data, policies, shift, trainee, supervisor):
    from .generation import preferred_supervisors

    return max((p['definition']['rule']['session_priority'] for p in policies
                if preferred_supervisors(data, p['definition']['rule'], shift, trainee, {supervisor})), default=None)


def round_edges(data, shifts, rules, pairs):
    """One credit per link per pool, even when several lines select the same link."""
    weeks = {allocation_week(data, s) for s in shifts.values() if s['id'] in data['focus_ids']}
    groups = {}
    for (sid, tid, supervisor), pair in pairs.items():
        shift = shifts[sid]
        if (sid, tid) not in groups:
            week = allocation_week(data, shift)
            groups[sid, tid] = week, matching_groups(data, rules, shift, tid) if week in weeks else {}
        week, matches = groups[sid, tid]
        for group, policies in matches.items():
            rank = rank_for(data, policies, shift, tid, supervisor)
            if rank is not None:
                yield (week, group), sid, tid, supervisor, rank, pair


def round_scores(data, edges, model, check, rules, shifts, *, cell_counts=None):
    """Maximise breadth at each ordinal before comparing priorities within that ordinal.

    A supervisor's highest ranked link takes their first place, their next highest
    takes their second, etc. Cumulative rank thresholds avoid assigning slot numbers.
    """
    from .validation import _effective_type_definition_view

    weekly = defaultdict(lambda: defaultdict(list))
    sessions, trainees, links = defaultdict(list), defaultdict(list), defaultdict(list)
    sessions_by_trainee = defaultdict(lambda: defaultdict(list))
    for pool, sid, trainee, supervisor, rank, pair in edges:
        check()
        weekly[pool, supervisor][rank].append((sid, pair))
        sessions[pool, sid, supervisor].append(pair)
        sessions_by_trainee[pool, sid][trainee].append(pair)
        trainees[pool, trainee].append(pair)
        links[pool, trainee, supervisor].append(pair)

    scores = defaultdict(list)
    ranks = sorted({p['definition']['rule']['session_priority'] for p in rules}, reverse=True)

    def thresholds(terms, maximum):
        if model is None:
            total = sum(terms)
            return [int(total >= n) for n in range(1, maximum + 1)]
        # Share the load expression across the ordinal tests. Otherwise a large
        # candidate pool gets repeated in the model once for every possible seat.
        load = model.new_int_var(0, len(terms), 'round_load')
        model.add(load == sum(terms))
        credits = [model.new_bool_var('round_reached') for _ in range(maximum)]
        # A descending row with exactly load ones is the unary representation
        # of the place count. Its sum gives CP-SAT a direct bound on later rounds.
        for previous, following in zip(credits, credits[1:]):
            model.add(previous >= following)
        if maximum == len(terms):
            model.add(sum(credits) == load)
        else:
            sum_load = model.new_int_var(0, maximum, 'credited_places')
            model.add_min_equality(sum_load, [load, maximum])
            model.add(sum(credits) == sum_load)
        return credits

    def limit(sid, total):
        shift = shifts[sid]
        cap = _effective_type_definition_view(data, shift)['supervision']['trainees_per_supervisor']
        # A simultaneous cap does not bound successive partial attendances.
        if cap is None or any(p.get('segments') or p['start'] != shift['start'] or p['end'] != shift['end']
                              for p in shift['participants']):
            return total
        # An existing overload still counts in the observed ordinal vector.
        booked = defaultdict(int)
        for person in shift['participants']:
            if supervisor := person.get('supervisor_person_id'):
                booked[supervisor] += 1
        return min(total, max(cap, max(booked.values(), default=0)))

    for by_rank in weekly.values():
        check()
        cumulative = []
        counts = defaultdict(int)
        last = []
        for rank in ranks:
            if rank in by_rank:
                for sid, term in by_rank[rank]:
                    cumulative.append(term)
                    counts[sid] += 1
                last = thresholds(cumulative, sum(limit(sid, count) for sid, count in counts.items()))
            for n, credit in enumerate(last, 1):
                # The lowest threshold is the total, which precedes all service tie breakers.
                scores[n, None if rank == ranks[-1] else rank].append(credit)
    keys = sorted(scores, key=lambda key: (key[0], key[1] is not None, -(key[1] or 0)))
    total = sum(pair for terms in trainees.values() for pair in terms)
    if model is not None and weekly:
        model.add(sum(credit for (_, rank), terms in scores.items() if rank is None for credit in terms) <= total)
    for n, rank in keys:
        yield f'weekly_round:{n}' + (f':{rank}' if rank is not None else ''), sum(scores[n, rank])
    if weekly:
        # With weekly loads fixed, prefer lighter sessions, then avoid piling
        # the session's trainees onto a single supervisor.
        if cell_counts is not None:
            cell_counts['weekly_round:lighter_sessions'] = len(sessions_by_trainee)
            cell_counts['weekly_round:lighter_supervisors'] = len(sessions)
        yield 'weekly_round:lighter_sessions', -sum(
            n * credit for members in sessions_by_trainee.values()
            for n, credit in enumerate(thresholds([sum(terms) for terms in members.values()], len(members))) if n)
        yield 'weekly_round:lighter_supervisors', -sum(
            n * credit for (_, sid, _), terms in sessions.items()
            for n, credit in enumerate(thresholds(terms, limit(sid, len(terms)))) if n)
        for label, cells in [('distinct_trainees', trainees), ('distinct_links', links)]:
            distinct = sum(trainee_place_credit(terms, model) for terms in cells.values())
            if model is not None:
                model.add(distinct <= total)
            yield 'weekly_round:' + label, distinct


def compile_rounds(model, data, shifts, editable, rules, pairings, choices, participants, check, strict_constraints, *, verifying, optimise, cell_counts, round_pools):
    from .fill_priority import trainee_place_pairs
    from .validation import trainee_intervals

    if not rules:
        return []
    # Existing strict trainee places may move between services within a week.
    # Hold their volume as a floor in generation and exactly in a proof of a
    # retained selection. Non-trainee roles and unrelated links stay put in proof.
    volumes = defaultdict(list)
    retained = {(sid, p['person_id']): p for sid in editable for p in shifts[sid]['participants']}
    scoped = set()
    for (sid, pid), person in retained.items():
        if trainee_intervals(data, shifts[sid], person):
            for group in matching_groups(data, rules, shifts[sid], pid):
                volumes[allocation_week(data, shifts[sid]), group].append(-1)
    if verifying and retained.keys() - choices.keys():
        strict_constraints.add(model.add(False).index)
    for key, choice in choices.items():
        sid, pid = key
        if sid not in editable:
            continue
        shift = shifts[sid]
        groups = (matching_groups(data, rules, shift, pid)
                  if trainee_intervals(data, shift, participants[key]) else {})
        if verifying and not groups:
            strict_constraints.add(model.add(choice == int(key in retained)).index)
        for group in groups:
            scoped.add(key)
            pool = allocation_week(data, shift), group
            volumes[pool].append(choice)
            round_pools[pool].append(choice)
    if verifying:
        for (sid, pid, supervisor), pair in pairings.items():
            if (sid, pid) not in scoped:
                expected = retained.get((sid, pid), {}).get('supervisor_person_id') == supervisor
                strict_constraints.add(model.add(pair == int(expected)).index)
    for terms in volumes.values():
        floor = model.add(sum(terms) == 0 if verifying else sum(terms) >= 0)
        strict_constraints.add(floor.index)
    if not optimise:
        return []
    pairs = trainee_place_pairs(data, shifts, pairings, editable)
    return list(round_scores(data, round_edges(data, shifts, rules, pairs), model, check, rules, shifts, cell_counts=cell_counts))


def _prove(snapshot, observed, check, opportunities, deadline):
    """Ask the full hard model for a lexicographically better legal allocation."""
    from ortools.sat.python import cp_model
    from packages.contracts.schemas import GenerationOptions
    from .cp_sat import _prepare
    from .solver_control import SolverControl

    options = GenerationOptions.model_validate({**(snapshot.get('generation_options') or {}), 'mode': 'rebalance'})
    control = SolverControl(check_budget=check)
    control.deadline = deadline
    control.check()
    prepared = _prepare(snapshot, options.diagnostic_seconds, 1, control, options, True, False,
                        _for_reconciliation=True, _round_check=True)
    if 'status' in prepared:
        return 'unverified', prepared['status']
    model = prepared['model']
    booked = {(s['id'], p['person_id']): p for s in snapshot['shifts'] for p in s['participants']}
    baseline = model.clone()
    for field, variables in (('team_lead', prepared['lead_vars']), ('overtime', prepared['overtime_choices'])):
        for key, flag in variables.items():
            control.check()
            observed_flag = bool(booked.get(key, {}).get(field))
            baseline.add(flag == int(observed_flag))
            if key in booked:
                # Preserve a retained seat's attributes without forcing the seat to stay.
                model.add(flag == (prepared['choices'][key] if observed_flag else 0))
            elif field == 'team_lead':
                model.add(flag == 0)
    # Compare against the actual attendance and named links. Minimise the
    # dormant shortfalls with every placement pinned, then preserve each duty,
    # interval and person separately. A gain elsewhere cannot buy a worse gap.
    control.reserve_seconds = 0
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    domains = prepared['diagnostic_domains']
    for key, choice in prepared['choices'].items():
        control.check()
        baseline.add(choice == int(key in booked))
    for (sid, tid, supervisor), pair in prepared['pairings'].items():
        control.check()
        baseline.add(pair == int(booked.get((sid, tid), {}).get('supervisor_person_id') == supervisor))
    baseline.minimize(sum(baseline.get_int_var_from_proto_index(i) for i in domains))
    status = control.solve(solver, baseline, 'diagnostics')
    if status != cp_model.OPTIMAL:
        return 'unverified', solver.status_name(status)
    unsafe = any(solver.value(model.get_int_var_from_proto_index(i)) for i in prepared['comparison_excess'])
    # The earlier staffing priority limits total extra duties, while leaving their allocation free.
    if prepared['shortage_extras']:
        extras = sum(prepared['shortage_extras'])
        model.add(extras <= solver.value(extras))
    for index in domains:
        control.check()
        deficit = model.get_int_var_from_proto_index(index)
        model.add(deficit <= solver.value(deficit))
    possible = dict(prepared['round_scores'])
    if not observed or not observed.keys() <= possible.keys():
        return 'unverified', 'missing_opportunity'
    # At fixed weekly volume every place earns exactly one ordinal credit.
    # Once earlier ordinals match, later ones cannot use their credits again.
    # Each score is a sum of (possibly negated) Boolean credits. Eliminate
    # impossible improvements by these bounds before asking CP-SAT to search.
    ordinals = [key for key in possible if key.count(':') == 1 and key.split(':')[1].isdigit()]
    volume = sum(observed.get(key, 0) for key in ordinals)
    remaining = volume
    previous = None
    better = []
    for key, score in possible.items():
        control.check()
        actual = observed.get(key, 0)
        flat = cp_model.FlatIntExpr(cp_model.LinearExpr.sum([score]))
        upper = min(volume, flat.offset + sum(max(0, c) for c in flat.coeffs))
        if key in ordinals:
            upper = min(upper, remaining)
            remaining -= actual
        if cells := prepared['round_cell_counts'].get(key):
            # A cell containing k links costs k*(k-1)/2. Even with all
            # restrictions removed the cheapest distribution is q or q+1
            # per cell. This bound includes every candidate, even empty cells.
            q, r = divmod(volume, cells)
            upper = -(cells * q * (q - 1) // 2 + r * q)
        if actual != solver.value(score) or actual > upper:
            return 'unverified', 'changed_links'
        if actual < upper:
            improve = model.new_bool_var('better_round')
            model.add(score > actual).only_enforce_if(improve)
            if previous is not None:
                model.add(improve <= previous)
            better.append(improve)
        equal = model.new_bool_var('same_round')
        model.add(score == actual).only_enforce_if(equal)
        if previous is not None:
            model.add(equal <= previous)
        previous = equal
    if better:
        model.add_at_most_one(better)
        model.maximize(sum(better))
        control.check()
        status = control.solve(solver, model, 'diagnostics')
        if status != cp_model.OPTIMAL:
            return 'unverified', solver.status_name(status)
    decision = 'avoidable' if better and solver.objective_value else 'proven'
    # Prove many alternatives with one witness. No pair is called impossible
    # unless the best possible remaining count is zero. Share the original
    # deadline and leave any unfinished alternatives explicitly unknown.
    # An observed breach is a diagnostic comparator, never a legal witness.
    if unsafe:
        return decision, 'OPTIMAL'
    pending = {edge: prepared['pairings'][edge] for edge in opportunities if edge in prepared['pairings']}
    while pending and control.remaining() > 0:
        control.check()
        for edge in [edge for edge, pair in pending.items() if solver.value(pair)]:
            opportunities[edge] = True
            del pending[edge]
        if not pending:
            break
        model.maximize(sum(pending.values()))
        status = control.solve(solver, model, 'diagnostics')
        if status != cp_model.OPTIMAL:
            break
        if not solver.objective_value:
            opportunities.update(dict.fromkeys(pending, False))
            break
    return decision, 'OPTIMAL'


def launch_scope(data):
    """(launch, baseline, protected) for a recheck of a chosen selection: the run's launch, the saved rota it
    reconciles against and the saved assignments that launch keeps (fill-gaps), never the removals chosen with it."""
    from .generation import keep_assignment

    if '_round_launch' not in data:
        return data, data.get('_round_baseline', data), set()
    launch, current, removed = data['_round_launch']
    protected = {p['id'] for s in current['shifts'] for p in s['participants']
                 if p['id'] not in removed and keep_assignment(launch, s, p)}
    return launch, current, protected


def launch_proof_snapshot(data, snapshot, launch, protected):
    """A whole-rota proof of a selection may change only what its launch could: the launch's sessions,
    population and scope, with the assignments it kept fixed as witnesses.

    Someone a fill-gaps launch kept without a supervisor, or whose supervisor the run changed, only stays there: the
    run was free to choose that link, so the proof must be too.
    """
    from .generation import assignment_fixed
    from .generation_scope import protects_existing

    if '_round_launch' not in data:
        return snapshot
    before = {(s['id'], p['person_id']): (s, p) for s in data['_round_launch'][1]['shifts'] for p in s['participants']}

    def witness(shift, seat):
        if seat.get('id') not in protected:
            return seat
        saved = before.get((shift['id'], seat.get('person_id')))
        whole = saved is None or assignment_fixed(*saved) or protects_existing(launch, *saved) or (
            saved[1].get('supervisor_person_id') is not None
            and saved[1]['supervisor_person_id'] == seat.get('supervisor_person_id'))
        return {**seat, '_witness_fixed' if whole else '_witness_present': True}
    snapshot = {**snapshot, **{key: launch[key] for key in ('generation_session_ids', 'planning_population',
                                                            'generation_scope', 'generation_options') if key in launch}}
    if snapshot.get('generation_scope'):
        snapshot['generation_scope'] = {**snapshot['generation_scope'], 'protection': 'rebalance_selected'}
    snapshot['shifts'] = [{**s, 'participants': [witness(s, p) for p in s['participants']]} for s in snapshot['shifts']]
    return snapshot


def round_report(data, shifts, rules, raw_policies, add, check, *, proof=None, breaches=frozenset(),
                 retained=None, selection=None):
    if not rules:
        return None
    from .candidate_evidence import candidate_eligible
    from .generation_scope import population_allows
    from .participation import presence_intervals
    from .solver_control import TimeLimit
    from .generation import assignment_fixed
    from .time import aware
    from .validation import (attached_to, booked_duty, coverage_eligible, effective_type_definition, participation_for,
                             qualified_supervisor, supervision_limit_policies, supervision_opportunity, trainee_intervals)
    from packages.contracts.schemas import GenerationOptions
    options = GenerationOptions.model_validate(data.get('generation_options') or {})
    deadline = data.get('_round_deadline', monotonic() + options.diagnostic_seconds)
    weeks = {allocation_week(data, s) for s in shifts if s['id'] in data['focus_ids']}
    launch, baseline, protected = launch_scope(data)
    if selection is not None and '_round_launch' not in data:
        launch = selection
    selected = set(selected_session_ids(launch))
    audience = defaultdict(lambda: defaultdict(set))
    for shift in shifts:
        week = allocation_week(data, shift)
        if week in weeks:
            for p in shift['participants']:
                tid = p['person_id']
                if trainee_intervals(data, shift, p):
                    audience[week][tid].update(matching_groups(data, rules, shift, tid))
    cells = {}
    alternatives = defaultdict(set)
    excluded = defaultdict(set)
    reached = defaultdict(set)
    baseline_loads = defaultdict(int)
    balance = defaultdict(int)
    baseline_sessions = set()
    previous = {}
    active_ids = {s['id'] for s in shifts}
    for shift in baseline['shifts']:
        if shift['id'] not in active_ids:
            continue
        week = allocation_week(data, shift)
        if week in weeks:
            previous[shift['id']] = shift
            for p in shift['participants']:
                supervisor = p.get('supervisor_person_id')
                if trainee_intervals(data, shift, p):
                    for group in matching_groups(data, rules, shift, p['person_id']):
                        if supervisor:
                            baseline_loads[week, group, supervisor] += 1
                        if shift['id'] in selected:
                            baseline_sessions.add(shift['id'])
                            balance[week, group] -= 1
    pairs = {}
    affected = set()
    invalid = False
    for shift in shifts:
        week, sid = allocation_week(data, shift), shift['id']
        if week not in weeks:
            continue
        definition = effective_type_definition(data, shift)
        if not definition.get('supervision'):
            continue
        roster = {p['person_id']: p for p in shift['participants']}
        booked = {pid: booked_duty(shift, seat) for pid, seat in roster.items()}
        editable = sid in selected and not shift['locked']
        start, end = aware(shift['start']), aware(shift['end'])
        for tid in sorted(audience[week]):
            check()
            trainee = roster.get(tid)
            if trainee is None:
                if (not editable or not population_allows(launch, shift, tid)
                        or not candidate_eligible(data, tid, shift)):
                    continue
                trainee = {'person_id': tid, 'start': shift['start'], 'end': shift['end'],
                           'participation': participation_for(data, tid, shift, start, end)}
            intervals = trainee_intervals(data, shift, trainee)
            if not intervals:
                continue
            trainee_duty = booked.get(tid, shift)
            for group, policies in matching_groups(data, rules, shift, tid).items():
                if group not in audience[week][tid]:
                    continue
                if tid in roster:
                    affected.add(sid)
                    if sid in selected:
                        balance[week, group] += 1
                    for policy in policies:
                        reached[id(policy)].add(sid)
                named = trainee.get('supervisor_person_id')
                fixed = not editable or tid in roster and (
                    assignment_fixed(shift, trainee) or trainee.get('id') in protected)
                required = {q for q, strength in attached_to(data, tid, shift, start, end).items()
                            if strength == 'required' and q in roster}
                linked = False
                for staff in shift['participants']:
                    supervisor = staff['person_id']
                    if (supervisor == tid or rank_for(data, policies, shift, tid, supervisor) is None
                            or not all(any(lo <= a and b <= hi for lo, hi in presence_intervals(staff))
                                       and coverage_eligible(data, booked[supervisor], definition, supervisor, a, b)
                                       and coverage_eligible(data, trainee_duty, definition, tid, a, b)
                                       and qualified_supervisor(data, shift, staff, a, b, definition=definition)
                                       for a, b in intervals)):
                        continue
                    key = week, group, supervisor
                    eligible = True
                    for a, b in intervals:
                        limits = supervision_limit_policies(data, shift, supervisor, a, b)
                        if supervision_opportunity(data, limits, tid, a, b) is None:
                            ranks = [p for p in limits if p['definition']['rule']['mode'] == 'allowed_ranks']
                            excluded[key].add('rank' if supervision_opportunity(data, ranks, tid, a, b) is None
                                              else 'capacity')
                            eligible = False
                            break
                    if not eligible:
                        continue
                    cell = cells.setdefault(key, {
                        'week': week.isoformat(), 'group': group, 'supervisor_person_id': supervisor,
                        'baseline': baseline_loads[key], 'opportunities': 0, 'links': []})
                    if (not fixed or named == supervisor) and not required - {supervisor}:
                        cell['opportunities'] += 1
                        alternatives[key].add((sid, tid, supervisor))
                    if supervisor == named:
                        linked = True
                        pairs[sid, tid, supervisor] = 1
                        reason = 'required_attachment' if supervisor in required else 'fixed' if fixed else None
                        cell['links'].append({'shift_id': sid, 'person_id': tid, 'reason': reason})
                if tid in roster and not linked:
                    if retained is not None:
                        return False
                    invalid = True
                    add('SUPERVISION_PAIRING', 'Strict weekly rounds require a named eligible supervisor',
                        sid, tid, rule=policies[0])
    exclusions = [{'week': week.isoformat(), 'group': group, 'supervisor_person_id': supervisor,
                   'reasons': sorted(excluded[week, group, supervisor])}
                  for week, group, supervisor in sorted(excluded.keys() - cells.keys())]
    for cell in cells.values():
        cell['links'].sort(key=lambda link: (link['shift_id'], link['person_id']))
    if retained is not None:
        # Reuse the writer's exact eligibility and named pair calculation.
        # Reading a proof must never trigger another optimisation.
        applies = affected.intersection(data['focus_ids'])
        expected = ('proven', 'OPTIMAL') if applies else ('not_applicable', 'no_matching_trainees')
        if ((retained['decision'], retained['reason']) != expected or retained['excluded'] != exclusions
                or retained['rules'] != round_rule_rows(rules, reached, selected)
                or len(retained['supervisors']) != len(cells)):
            return False
        for key, saved in zip(sorted(cells), retained['supervisors']):
            cell = cells[key]
            if any(cell[field] != saved[field] for field in ('week', 'group', 'supervisor_person_id')):
                return False
            if saved['feasible'] + saved['unverified'] > saved['opportunities']:
                return False
            if selection is None or '_round_baseline' in data or '_round_launch' in data:
                if any(cell[field] != saved[field] for field in ('baseline', 'opportunities', 'links')):
                    return False
            else:
                # After selection the previous roster is no longer available.
                # Protection can change reasons and counts, never pair identity.
                def pairs_for(row):
                    return [(link['shift_id'], link['person_id']) for link in row['links']]
                if pairs_for(cell) != pairs_for(saved):
                    return False
        return True
    # A retained removal must not improve the round score by deleting the
    # supervisor who would otherwise have received a first place.
    reduced = set()
    if '_round_launch' in data:
        from .validation import coverage_boundaries, rule_coverage_people
        considered = (affected | baseline_sessions) & selected & previous.keys()
        for shift in shifts:
            sid = shift['id']
            if sid not in considered:
                continue
            old = previous[sid]
            if old['participants'] == shift['participants']:
                continue
            bounds = sorted(set().union(*(coverage_boundaries(data, duty, duty['start'], duty['end'])
                                          for duty in (old, shift))))
            for a, b in zip(bounds, bounds[1:]):
                def supervisors(duty):
                    return sum(qualified_supervisor(data, duty, staff, a, b)
                               for staff in rule_coverage_people(data, duty, a, b))
                if supervisors(old) > supervisors(shift):
                    reduced.add(sid)
                    break
    opportunities = dict.fromkeys(edge for edges in alternatives.values() for edge in edges)
    if any(delta < 0 for delta in balance.values()):
        affected.update(baseline_sessions)
        decision, reason = 'unverified', 'trainee_volume_reduced'
    elif reduced:
        affected.update(reduced)
        decision, reason = 'unverified', 'supervisor_volume_reduced'
    elif not affected.intersection(data['focus_ids']):
        decision, reason = 'not_applicable', 'no_matching_trainees'
    elif invalid:
        decision, reason = 'unverified', 'missing_link'
    else:
        by_id = {s['id']: s for s in shifts}
        edges = round_edges(data, by_id, rules, pairs)
        observed = dict(round_scores(data, edges, None, check, rules, by_id))
        if proof is not None:
            # Only a freshly solved model passes a proof, and its exact objective
            # vector must describe the translated participants, including context.
            matches = all(proof.get(key, 0) == observed.get(key, 0) for key in proof.keys() | observed.keys())
            decision, reason = ('proven', 'OPTIMAL') if matches else ('unverified', 'changed_links')
        else:
            snapshot = {k: v for k, v in data.items()
                        if not k.startswith('_') or k in DRAFT_PROOF_AUTHORITY_KEYS}
            snapshot['policies'] = raw_policies
            snapshot['_round_breaches'] = breaches
            if '_overtime_originals' in data:
                snapshot['policies'] = list(data['_overtime_originals'].values())
            snapshot = launch_proof_snapshot(data, snapshot, launch, protected)
            try:
                # Only the authorised selection detail needs extra alternative
                # witnesses. Keep ordinary validation to the optimality proof.
                decision, reason = _prove(snapshot, observed, check,
                                          opportunities if '_round_launch' in data else {}, deadline)
            except TimeLimit:
                decision, reason = 'unverified', 'UNKNOWN'
    if decision in ('avoidable', 'unverified'):
        add('WEEKLY_TRAINEE_ROUNDS', 'A better legal weekly trainee allocation exists' if decision == 'avoidable'
            else 'Weekly trainee rounds could not be verified',
            pooled_anchor(affected, selected, data['focus_ids']), rule=rules[0],
            explanation={'proven': decision == 'avoidable'},
            extra={'decision': decision, 'reason': reason, 'affected_shift_ids': sorted(affected)})
    if decision == 'proven' and not breaches:
        # Only an otherwise valid translated roster witnesses its own links.
        opportunities.update({edge: True for edge in pairs})
    for key, cell in cells.items():
        cell['feasible'] = sum(opportunities[edge] is True for edge in alternatives[key])
        cell['unverified'] = sum(opportunities[edge] is None for edge in alternatives[key])
    return {'decision': decision, 'reason': reason, 'supervisors': [cells[key] for key in sorted(cells)],
            'excluded': exclusions,
            'rules': round_rule_rows(rules, reached, selected)}

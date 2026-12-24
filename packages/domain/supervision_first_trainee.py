"""First-trainee supervision priority for multi-supervisor sessions.

After the scored rota and supervision spread tie-breaker settle, give each
eligible attending supervisor in a multi-supervisor session with at least two
paired trainees a first trainee before any supervisor takes a second or third.

Invariants:
- Attendance, overtime/lead flags, and every trainee's paired status stay fixed:
  never drops wanted trainees and never adds duties.
- Every prior active priority tier (coverage, mandatory rules, weighted score,
  and supervision_spread_tiebreak) is constrained <= its incumbent value, so no
  higher-priority objective or overall supervision spread ever worsens.
- All ALWAYS_MANDATORY_KINDS and model constraints remain enforced verbatim on
  the cloned model; full canonical validation runs on the resulting rota.
- Any timeout, stop, cancellation, or non-improving solve keeps the exact
  pre-pass incumbent untouched.
- `proven_optimal` is True only when the missing count is already at its proven
  lower bound (0) or CP-SAT returned OPTIMAL on the searched pairing model.
"""
from collections import defaultdict

from ortools.sat.python import cp_model

FIRST_TRAINEE_STAGE = 'supervision_first_trainee'
# Bounded post-pass: attendance is fixed, so pairing re-optimisation solves in milliseconds.
FIRST_TRAINEE_SECONDS = 5
FIRST_TRAINEE_GRACE_SECONDS = 2


def eval_linear_expr(expression, solution):
    """Evaluate an OR-Tools linear expression (or constant int) against a solution vector."""
    if isinstance(expression, int):
        return expression
    flat = cp_model.FlatIntExpr(expression)
    return int(flat.offset) + sum(
        coefficient * solution[variable.index]
        for variable, coefficient in zip(flat.vars, flat.coeffs)
    )


def prioritise_first_trainee(
    sessions,
    attending,
    pairings,
    choices,
    *,
    overtime_choices=None,
    lead_vars=None,
    model,
    solution,
    protected,
    solve,
    may_search=True,
):
    """Minimise uncovered eligible supervisors on multi-supervisor sessions with >= 2 paired trainees.

    Returns ``(new_solution_prefix_or_None, stage_row_or_None)``.
    Returns ``(None, None)`` when no multi-supervisor session has >= 2 paired trainees.
    """
    if not sessions or model is None or not solution:
        return None, None

    pairs_by_trainee = defaultdict(dict)
    for (sid, tid, sup), pair in pairings.items():
        pairs_by_trainee[sid, tid][sup] = pair

    # Identify qualifying sessions: >= 2 attending eligible supervisors and >= 2 paired trainees.
    groups = []
    for sid, eligible_by_sup in sessions.items():
        on_duty = attending.get(sid, ())
        if len(on_duty) < 2:
            continue
        session_trainees = sorted({tid for pids in eligible_by_sup.values() for tid in pids})
        paired_trainees = []
        for tid in session_trainees:
            pairs = pairs_by_trainee.get((sid, tid))
            if not pairs:
                continue
            has_pair = sum(solution[pair.index] for pair in pairs.values())
            if tid in on_duty and has_pair:
                paired_trainees.append(tid)
        paired_count = len(paired_trainees)
        if paired_count < 2:
            continue
        paired_set = set(paired_trainees)
        peers = {}
        for sup, eligible_trainees in sorted(eligible_by_sup.items()):
            if sup not in on_duty:
                continue
            sup_pairs = [
                pairs_by_trainee[sid, tid][sup]
                for tid in eligible_trainees
                if tid in paired_set and sup in pairs_by_trainee.get((sid, tid), {})
            ]
            if sup_pairs:
                peers[sup] = sup_pairs
        if len(peers) < 2:
            continue
        groups.append((sid, peers, paired_count))

    if not groups:
        return None, None

    # Measure current uncovered supervisors without cloning the model.
    missing_before = 0
    for _, peers, paired_count in groups:
        covered_now = sum(
            1 for sup_pairs in peers.values()
            if sum(solution[pair.index] for pair in sup_pairs) > 0
        )
        missing_before += min(len(peers), paired_count) - covered_now

    if missing_before <= 0:
        return None, {
            'name': FIRST_TRAINEE_STAGE,
            'value': 0,
            'proven_optimal': True,
            'stopped_without_improvement': False,
            'search_status': 'OPTIMAL',
        }

    if not may_search:
        return None, {
            'name': FIRST_TRAINEE_STAGE,
            'value': missing_before,
            'proven_optimal': False,
            'stopped_without_improvement': False,
            'search_status': 'NOT_RUN',
        }

    # Clone the model, fix attendance/flags and each trainee's pairing count, and protect all prior tiers.
    orig_var_count = len(solution)
    candidate = model.clone()
    hint_values = list(solution)

    fixed_indices = set()
    for table in (choices, overtime_choices or {}, lead_vars or {}):
        for var in table.values():
            if not isinstance(var, int) and 0 <= var.index < orig_var_count:
                fixed_indices.add(var.index)
    for idx in sorted(fixed_indices):
        val = hint_values[idx]
        domain = candidate.proto.variables[idx].domain
        domain.clear()
        domain.extend([val, val])

    for pairs in pairs_by_trainee.values():
        has_pair = sum(hint_values[pair.index] for pair in pairs.values())
        candidate.add(sum(pairs.values()) == has_pair)

    for expression in protected:
        if not isinstance(expression, int):
            candidate.add(expression <= eval_linear_expr(expression, hint_values))

    missing_expr = 0
    for sid, peers, paired_count in groups:
        target = min(len(peers), paired_count)
        covered_vars = []
        for sup, sup_pairs in peers.items():
            load_expr = cp_model.LinearExpr.sum(sup_pairs)
            load_now = sum(hint_values[pair.index] for pair in sup_pairs)
            has_trainee = candidate.new_bool_var(f'first_trainee:{sid}:{sup}')
            candidate.add(has_trainee <= load_expr)
            hint_values.append(int(load_now > 0))
            covered_vars.append(has_trainee)
        missing_expr += target - cp_model.LinearExpr.sum(covered_vars)

    candidate.add(missing_expr <= missing_before)
    candidate.minimize(missing_expr)
    candidate.clear_hints()
    hint = candidate.proto.solution_hint
    hint.vars.extend(range(len(hint_values)))
    hint.values.extend(hint_values)

    found = solve(candidate)
    if found is None:
        return None, {
            'name': FIRST_TRAINEE_STAGE,
            'value': missing_before,
            'proven_optimal': False,
            'stopped_without_improvement': False,
            'search_status': 'NOT_RUN',
        }

    status_name, candidate_solution = found
    if candidate_solution is None or status_name not in {'OPTIMAL', 'FEASIBLE'}:
        return None, {
            'name': FIRST_TRAINEE_STAGE,
            'value': missing_before,
            'proven_optimal': False,
            'stopped_without_improvement': False,
            'search_status': status_name,
        }

    missing_after = eval_linear_expr(missing_expr, candidate_solution)
    if missing_after > missing_before:
        return None, {
            'name': FIRST_TRAINEE_STAGE,
            'value': missing_before,
            'proven_optimal': False,
            'stopped_without_improvement': False,
            'search_status': 'UNKNOWN',
        }

    proven = status_name == 'OPTIMAL' or missing_after <= 0
    row = {
        'name': FIRST_TRAINEE_STAGE,
        'value': missing_after,
        'proven_optimal': proven,
        'stopped_without_improvement': False,
        'search_status': 'OPTIMAL' if proven else 'FEASIBLE',
    }
    if missing_after < missing_before:
        return list(candidate_solution[:orig_var_count]), row
    return None, row

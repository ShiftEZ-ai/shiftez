"""Byte-identical CP-SAT model proto and behavior parity for Issue #4810 build optimizations.

Covers:
1. Skipping dead interval splitting for context sessions outside focus.
2. Lazy per-session mandatory-restriction filtering / EvaluationSnapshot creation only when
   candidate_evidence actually runs on a non-extra-cover session.
3. Single-pass lin_max/candidate collection and int64 overflow guard in keep_no_worse.
"""
from collections import Counter
from copy import deepcopy
from datetime import timedelta

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, GenerationOptions
from packages.domain import cp_sat, leadership
from packages.domain.conditions import EvaluationSnapshot
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate, finding_observations


def _clone_model(model):
    clone = cp_model.CpModel()
    clone.proto.copy_from(model.proto)
    return clone


def _reference_keep_no_worse(model, exempt, exempt_indexes=()):
    """Original multi-scan keep_no_worse algorithm (before Issue #4810) for exact parity proofs."""
    known = [(list(v.domain)[0], list(v.domain)[-1]) for v in model.proto.variables]

    def bounds(ref):
        lo, hi = known[ref if ref >= 0 else -ref - 1]
        return (lo, hi) if ref >= 0 else (-hi, -lo)

    def span(expr):
        low = high = expr.offset
        for ref, coeff in zip(expr.vars, expr.coeffs):
            lo, hi = bounds(ref)
            low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
        return low, high

    def tighten():
        changed = False
        for constraint in model.proto.constraints:
            if not constraint.has_lin_max() or constraint.enforcement_literal or len(constraint.lin_max.target.vars) != 1:
                continue
            spans = [span(e) for e in constraint.lin_max.exprs]
            if not spans:
                continue
            target = constraint.lin_max.target
            ref, coeff, offset = target.vars[0], target.coeffs[0], target.offset
            lo, hi = max(x for x, _ in spans), max(y for _, y in spans)
            index = ref if ref >= 0 else -ref - 1
            sign = coeff if ref >= 0 else -coeff
            if abs(sign) != 1:
                continue
            new = (lo - offset, hi - offset) if sign == 1 else (offset - hi, offset - lo)
            old = known[index]
            merged = (max(old[0], new[0]), min(old[1], new[1]))
            if merged != old and merged[0] <= merged[1]:
                known[index], changed = merged, True
        return changed

    for _ in range(4):
        if not tighten():
            break

    def fixed_true(literal):
        lo, hi = bounds(literal) if literal >= 0 else (1 - bounds(-literal - 1)[1], 1 - bounds(-literal - 1)[0])
        return lo == hi == 1

    loosened = 0
    for index, constraint in enumerate(model.proto.constraints):
        strict_floor = constraint.name in exempt and not (
            constraint.has_linear() and constraint.linear.domain[0] < 0)
        if index in exempt_indexes or strict_floor or not all(fixed_true(literal) for literal in constraint.enforcement_literal):
            continue
        if constraint.has_linear() and len(constraint.linear.domain) == 2:
            low = high = 0
            for ref, coeff in zip(constraint.linear.vars, constraint.linear.coeffs):
                lo, hi = bounds(ref)
                low, high = low + min(coeff * lo, coeff * hi), high + max(coeff * lo, coeff * hi)
            floor, ceiling = list(constraint.linear.domain)
            if high < floor or low > ceiling:
                constraint.linear.domain.clear()
                constraint.linear.domain.extend([min(floor, high), max(ceiling, low)])
                loosened += 1
        elif constraint.has_at_most_one() and sum(fixed_true(literal) for literal in constraint.at_most_one.literals) > 1:
            free = [-literal - 1 for literal in constraint.at_most_one.literals if not fixed_true(literal)]
            constraint.clear_at_most_one()
            constraint.bool_and.literals.extend(free)
            loosened += 1
        elif constraint.has_bool_or() and all(fixed_true(-literal - 1) for literal in constraint.bool_or.literals):
            constraint.clear_bool_or()
            loosened += 1
    return loosened


def _assert_keep_no_worse_byte_identical(model, exempt, exempt_indexes=()):
    expected = _clone_model(model)
    actual = _clone_model(model)
    expected_count = _reference_keep_no_worse(expected, exempt, exempt_indexes)
    actual_count = cp_sat.keep_no_worse(actual, exempt, exempt_indexes)
    assert actual_count == expected_count
    assert str(actual.proto) == str(expected.proto)
    return actual, actual_count


@pytest.mark.unit
def test_keep_no_worse_all_lin_max_kinds_and_nesting_depth_parity():
    """Max, min, abs, offset, negative-ref, nested depth 1..5, and skipped lin_max forms match byte-for-byte."""
    model = cp_model.CpModel()
    c1 = model.new_constant(1)
    c0 = model.new_constant(0)
    f = model.new_bool_var('free')
    x_pos = model.new_int_var(3, 3, 'x_pos')
    x_neg = model.new_int_var(-2, -2, 'x_neg')

    # add_max_equality (sign == +1)
    m_max = model.new_bool_var('m_max')
    model.add_max_equality(m_max, [c0, c1, f])  # tightens to [1, 1]

    # add_min_equality (sign == -1)
    m_min = model.new_bool_var('m_min')
    model.add_min_equality(m_min, [c1, m_max])  # tightens on pass 2 to [1, 1]

    # add_abs_equality (sign == +1, multiple expressions)
    m_abs = model.new_int_var(0, 10, 'm_abs')
    model.add_abs_equality(m_abs, x_pos - x_neg)  # tightens to [5, 5]

    # Multi-level nesting through 5 levels (tighten runs at most 4 passes)
    chain = [m_max]
    for depth in range(5):
        nxt = model.new_bool_var(f'lvl_{depth}')
        # Add in reverse order so each level requires an additional pass.
        chain.append(nxt)
    for depth in reversed(range(5)):
        model.add_max_equality(chain[depth + 1], [c0, chain[depth]])

    # lin_max with target offset, and with abs(coeff) != 1 (must be skipped), and enforced (must be skipped)
    t_off = model.new_int_var(0, 10, 't_off')
    c_off = model.proto.constraints.add()
    c_off.lin_max.target.vars.append(t_off.index)
    c_off.lin_max.target.coeffs.append(1)
    c_off.lin_max.target.offset = 2
    e_off = c_off.lin_max.exprs.add()
    e_off.vars.append(x_pos.index)
    e_off.coeffs.append(1)
    e_off.offset = 4  # target + 2 = 7 => t_off == 5

    t_scale = model.new_int_var(0, 10, 't_scale')
    c_scale = model.proto.constraints.add()
    c_scale.lin_max.target.vars.append(t_scale.index)
    c_scale.lin_max.target.coeffs.append(2)  # abs(sign) != 1 -> skipped
    e_scale = c_scale.lin_max.exprs.add()
    e_scale.offset = 6

    t_enf = model.new_bool_var('t_enf')
    model.add_max_equality(t_enf, [c0, c1]).only_enforce_if(c1)  # enforced lin_max -> skipped

    # Constraints gated by propagated literals and tightened bounds
    model.add(m_abs <= 3).only_enforce_if(m_min)  # ceiling breach: loosened to 5
    model.add(t_off >= 8).only_enforce_if(m_max)  # floor breach: loosened to 5
    model.add(t_scale <= 1)  # not tightened, stays [0, 10] -> not loosened
    model.add(c1 + f >= 5).only_enforce_if(chain[4])  # enforced by level-4 tightened flag
    model.add(c1 + f >= 5).only_enforce_if(chain[5])  # level 5 not tightened in 4 passes
    model.add(c1 + f >= 5).only_enforce_if(t_enf)  # enforced lin_max skipped -> not loosened
    model.add(x_pos <= 1).only_enforce_if(c0.Not())  # negated fixed-false literal -> fixed true!

    # Exempt floor vs non-exempt upper cap on same exempt name, plus exempt_indexes
    model.add(c1 + c1 >= 4).with_name('duty:s1')  # exempt floor (domain[0] >= 0) -> kept strict
    model.add(c1 + c1 <= 1).with_name('duty:s1')  # exempt name, upper bound (domain[0] < 0) -> loosened
    strict_idx = model.add(c1 + c1 <= 1).with_name('other').index  # exempt_indexes -> kept strict

    # Disjoint linear domain (len(domain) == 4) -> untouched
    d_var = model.new_int_var(5, 5, 'd_var')
    disjoint_idx = model.add_linear_expression_in_domain(
        d_var, cp_model.Domain.from_intervals([(0, 1), (3, 4)])
    ).index

    # at_most_one: 2 fixed-true with free var, 2 fixed-true with no free vars, 1 fixed-true, exempt
    model.add_at_most_one([m_max, m_min, f])
    model.add_at_most_one([m_max, m_min])
    model.add_at_most_one([m_max, f])
    model.add_at_most_one([m_max, m_min, f]).with_name('duty:s1')

    # bool_or: all-false, empty folded-False, mixed, exempt
    model.add_bool_or([c0, m_max.Not()])
    model.add_bool_or([])
    model.add_bool_or([c0, f])
    model.add_bool_or([c0]).with_name('duty:s1')

    # Pass tuple for exempt_indexes and list for exempt to test non-set containers too.
    actual, count = _assert_keep_no_worse_byte_identical(model, ['duty:s1'], (strict_idx,))
    assert count == 9
    assert list(actual.proto.constraints[disjoint_idx].linear.domain) == [0, 1, 3, 4]
    assert actual.validate() == ''


@pytest.mark.unit
def test_keep_no_worse_large_bound_int64_overflow_guard():
    """Overflowing linear sums clamp to [INT_MIN, INT_MAX] without crashing; safe large bounds match reference."""
    # 1. Safe large bound within int64: byte-identical to reference and valid CP-SAT model.
    safe_model = cp_model.CpModel()
    half_safe = 2**60
    a = safe_model.new_int_var(half_safe, half_safe, 'a')
    b = safe_model.new_int_var(half_safe, half_safe, 'b')
    safe_model.add(a + b <= 10)
    actual_safe, count_safe = _assert_keep_no_worse_byte_identical(safe_model, set())
    assert count_safe == 1
    assert list(actual_safe.proto.constraints[0].linear.domain) == [cp_model.INT_MIN, 2 * half_safe]
    assert actual_safe.validate() == ''

    # 2. Ceiling overflow (low > INT_MAX): clamps to INT_MAX instead of raising TypeError.
    pos_overflow = cp_model.CpModel()
    p1 = pos_overflow.new_int_var(2**62, 2**62, 'p1')
    p2 = pos_overflow.new_int_var(2**62, 2**62, 'p2')
    pos_overflow.add(p1 + p2 <= 10)
    assert cp_sat.keep_no_worse(pos_overflow, set()) == 1
    assert list(pos_overflow.proto.constraints[0].linear.domain) == [cp_model.INT_MIN, cp_model.INT_MAX]

    # 3. Floor underflow (high < INT_MIN): clamps to INT_MIN instead of raising TypeError.
    neg_overflow = cp_model.CpModel()
    n1 = neg_overflow.new_int_var(-(2**62), -(2**62), 'n1')
    n2 = neg_overflow.new_int_var(-(2**62), -(2**62), 'n2')
    n3 = neg_overflow.new_int_var(-(2**62), -(2**62), 'n3')
    neg_overflow.add(n1 + n2 + n3 >= 0)
    assert cp_sat.keep_no_worse(neg_overflow, set()) == 1
    assert list(neg_overflow.proto.constraints[0].linear.domain) == [cp_model.INT_MIN, cp_model.INT_MAX]

    # 4. Already at INT_MIN / INT_MAX limit with overflowing sum: no crash and no spurious count.
    already_wide = cp_model.CpModel()
    w1 = already_wide.new_int_var(2**62, 2**62, 'w1')
    w2 = already_wide.new_int_var(2**62, 2**62, 'w2')
    already_wide.add_linear_constraint(w1 + w2, 0, cp_model.INT_MAX)
    assert cp_sat.keep_no_worse(already_wide, set()) == 0
    assert list(already_wide.proto.constraints[0].linear.domain) == [0, cp_model.INT_MAX]


def _context_heavy_partial_snapshot(h):
    """Partial-rota snapshot with published context sessions, mandatory safety rules, restrictions, and locked conflicts."""
    from tests.scheduler_departments import START, department

    base, _ = department(h, seed=17, people=12, days=14, rules='full', leave_rate=0.0, clinics=1)
    people_ids = sorted(base['people'])
    cutoff_focus = (START + timedelta(days=7)).isoformat()
    cutoff_selected = (START + timedelta(days=11)).isoformat()

    ctx_shifts, focus_shifts = [], []
    for idx, shift in enumerate(base['shifts']):
        row = deepcopy(shift)
        if row['start'][:10] < cutoff_focus:
            row['workspace_id'] = 'published-context-ws'
            row['locked'] = True
            pid = people_ids[idx % len(people_ids)]
            row['participants'] = [{
                'id': f'ctx-part-{idx}',
                'shift_id': row['id'],
                'person_id': pid,
                'start': row['start'],
                'end': row['end'],
                'participation': 'staff',
                'overtime': False,
                'revision': 1,
                'team_lead': False,
                'fixed': True,
            }]
            ctx_shifts.append(row)
        else:
            focus_shifts.append(row)

    # Add an earlier month of published context sessions outside focus.
    older_ctx = []
    for shift in ctx_shifts:
        cs = deepcopy(shift)
        cs['id'] = f'older-{shift["id"]}'
        cs['start'] = (cp_sat.aware(shift['start']) - timedelta(days=28)).isoformat()
        cs['end'] = (cp_sat.aware(shift['end']) - timedelta(days=28)).isoformat()
        for part in cs['participants']:
            part['id'] = f'older-{part["id"]}'
            part['shift_id'] = cs['id']
            part['start'] = cs['start']
            part['end'] = cs['end']
        older_ctx.append(cs)

    # Add multiple mandatory restriction policies to verify lazy restriction filtering.
    base_restr = next(p for p in base['policies'] if p['definition']['rule']['kind'] == 'restriction')
    extra_restrictions = []
    for r_i in range(6):
        rp = deepcopy(base_restr)
        rp['id'] = f'extra-restr-{r_i}'
        rp['definition']['scope'] = {'person_id': people_ids[r_i % len(people_ids)]}
        rp['definition']['rule'] = {
            'kind': 'restriction',
            'weekdays': [r_i % 7],
            'start_time': '00:00',
            'end_time': '24:00',
        }
        extra_restrictions.append(rp)

    focus_ids = [s['id'] for s in focus_shifts]
    selected_ids = [s['id'] for s in focus_shifts if s['start'][:10] < cutoff_selected]

    # Put a protected overlap on two unselected focus sessions so keep_no_worse loosens real constraints.
    unselected_focus = [s for s in focus_shifts if s['id'] not in set(selected_ids)]
    assert len(unselected_focus) >= 2
    s0, s1 = unselected_focus[0], unselected_focus[1]
    s1['start'] = s0['start']
    s1['end'] = s0['end']
    for k, s in enumerate((s0, s1)):
        s['locked'] = True
        s['participants'] = [{
            'id': f'locked-overlap-{k}',
            'shift_id': s['id'],
            'person_id': people_ids[0],
            'start': s['start'],
            'end': s['end'],
            'participation': 'staff',
            'overtime': False,
            'revision': 1,
            'team_lead': False,
            'fixed': True,
        }]

    snapshot = deepcopy(base)
    snapshot['shifts'] = older_ctx + ctx_shifts + focus_shifts
    snapshot['focus_ids'] = focus_ids
    snapshot['generation_session_ids'] = selected_ids
    snapshot['policies'] = base['policies'] + extra_restrictions
    return snapshot, {
        'context_ids': {s['id'] for s in older_ctx + ctx_shifts},
        'focus_ids': set(focus_ids),
        'selected_ids': set(selected_ids),
        'people_ids': people_ids,
    }


def _prepare_with_keep_no_worse_parity(snapshot, monkeypatch, *, feasibility_only=False, diagnostic_proposal=False):
    """Run _prepare and assert keep_no_worse produces a byte-identical proto vs _reference_keep_no_worse."""
    calls = []
    real_knw = cp_sat.keep_no_worse

    def checked_keep_no_worse(model, exempt, exempt_indexes=()):
        reference = _clone_model(model)
        ref_count = _reference_keep_no_worse(reference, exempt, exempt_indexes)
        actual_count = real_knw(model, exempt, exempt_indexes)
        assert actual_count == ref_count
        assert str(model.proto) == str(reference.proto)
        calls.append(actual_count)
        return actual_count

    options = GenerationOptions.model_validate(snapshot.get('generation_options') or {})
    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'keep_no_worse', checked_keep_no_worse)
        prepared = cp_sat._prepare(
            deepcopy(snapshot), 30, 1, SolverControl(), options,
            feasibility_only, diagnostic_proposal,
        )
    assert 'model' in prepared, prepared.get('status')
    return prepared, calls


def test_context_heavy_partial_rota_skips_dead_work_with_byte_identical_proto(h, monkeypatch):
    """Context sessions outside focus skip interval splitting and restriction snapshots with identical proto and safety."""
    snapshot, info = _context_heavy_partial_snapshot(h)
    assert len(info['context_ids']) >= 40
    assert info['selected_ids'] < info['focus_ids']

    # Confirm the scenario actually exercises ALWAYS_MANDATORY_KINDS safety rules.
    present_kinds = {p['definition']['rule']['kind'] for p in snapshot['policies']}
    expected_mandatory = {'min_rest', 'forbidden_transition', 'restriction', 'supervision_limit', 'maximum_participants'}
    assert expected_mandatory <= present_kinds
    assert expected_mandatory <= ALWAYS_MANDATORY_KINDS

    # Track leadership.segments (interval splitting) and EvaluationSnapshot calls on context sessions.
    segment_sids = []
    real_segments = leadership.segments

    def counted_segments(data, shift, a, b, *, people=()):
        segment_sids.append(shift['id'])
        return real_segments(data, shift, a, b, people=people)

    restriction_snapshots = Counter()
    real_snapshot_cls = cp_sat.EvaluationSnapshot

    def counted_snapshot(facts):
        if isinstance(facts, dict) and '_categories_cache' in facts and facts['_categories_cache'] == {}:
            restriction_snapshots['candidate_data'] += 1
        return real_snapshot_cls(facts)

    with monkeypatch.context() as patch:
        patch.setattr(leadership, 'segments', counted_segments)
        patch.setattr(cp_sat, 'EvaluationSnapshot', counted_snapshot)
        prepared_full, knw_calls = _prepare_with_keep_no_worse_parity(snapshot, monkeypatch)

    # Optimization 1: zero context sessions outside focus entered interval splitting.
    assert set(segment_sids).isdisjoint(info['context_ids'])
    assert set(segment_sids) <= info['focus_ids']
    assert len(segment_sids) == len(info['focus_ids'])

    # Optimization 2: candidate_data built at most once per focus session (never for context sessions).
    assert 0 < restriction_snapshots['candidate_data'] <= len(info['focus_ids'])

    # Optimization 3: keep_no_worse ran on real partial-rota locked conflicts and matched reference byte-for-byte.
    assert knw_calls and knw_calls[0] > 0
    assert prepared_full['result']['loosened_constraints'] == knw_calls[0]

    # Feasibility-only and diagnostic modes also compile cleanly and deterministically.
    prepared_feas, _ = _prepare_with_keep_no_worse_parity(snapshot, monkeypatch, feasibility_only=True)
    prepared_diag, knw_diag = _prepare_with_keep_no_worse_parity(snapshot, monkeypatch, diagnostic_proposal=True)
    assert knw_diag and knw_diag[0] == knw_calls[0]
    assert prepared_feas['model'].validate() == ''
    assert prepared_diag['model'].validate() == ''

    # Re-preparing the same snapshot yields a byte-identical proto across all modes.
    again_full, _ = _prepare_with_keep_no_worse_parity(snapshot, monkeypatch)
    assert str(again_full['model'].proto) == str(prepared_full['model'].proto)
    assert again_full['evidence'] == prepared_full['evidence']
    assert again_full['result']['loosened_constraints'] == prepared_full['result']['loosened_constraints']

    # Full deterministic solve respects cross-rota context safety rules without errors.
    solved = cp_sat.generate(deepcopy(snapshot), 10, workers=1, deterministic=True)
    assert solved['status'] in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict'}
    if solved['status'] in {'candidate_feasible', 'candidate_with_gaps'}:
        assert solved['loosened_constraints'] == knw_calls[0]
        assert not any(
            f['severity'] == 'error' and f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION', 'RESTRICTION'}
            and f.get('shift_id') in info['selected_ids']
            for f in finding_observations(solved['validation'])
        )


def test_lazy_restriction_list_parity_zero_candidates_vs_candidates(h, monkeypatch):
    """Sessions with zero candidates or extra-cover skip restriction snapshot while candidate sessions enforce it."""
    snapshot, info = _context_heavy_partial_snapshot(h)
    # Lock an empty focus session so it has zero candidates in generating mode, and mark another as extra_cover.
    editable_focus = [s for s in snapshot['shifts'] if s['id'] in info['selected_ids']]
    assert len(editable_focus) >= 3
    empty_locked = editable_focus[0]
    empty_locked['locked'] = True
    empty_locked['participants'] = []

    extra_shift = editable_focus[1]
    extra_shift['type_snapshot']['definition']['extra_cover'] = True

    # Verify mandatory restriction policy still blocks restricted person on candidate-bearing sessions.
    restricted_policy = next(p for p in snapshot['policies'] if p['id'] == 'extra-restr-0')
    restricted_pid = restricted_policy['definition']['scope']['person_id']
    restricted_weekday = restricted_policy['definition']['rule']['weekdays'][0]

    built_for_shifts = []
    real_snapshot = cp_sat.EvaluationSnapshot

    def spy_snapshot(facts):
        obj = real_snapshot(facts)
        if isinstance(facts, dict) and '_categories_cache' in facts and facts['_categories_cache'] == {}:
            built_for_shifts.append(len(facts['policies']))
        return obj

    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'EvaluationSnapshot', spy_snapshot)
        prepared, _ = _prepare_with_keep_no_worse_parity(snapshot, monkeypatch)

    # Locked empty session and extra-cover session did not build candidate_data (and context sessions did not either).
    # Only non-extra-cover focus sessions with at least one evaluated candidate should have built candidate_data.
    max_expected = len(info['focus_ids']) - 2
    assert 0 < len(built_for_shifts) <= max_expected

    # Check candidate evidence still records RESTRICTION exclusion on matching weekday for the restricted person.
    matching_evidence = [
        row for row in prepared['evidence']
        if row['person_id'] == restricted_pid
        and row['shift_id'] in info['selected_ids']
        and row['shift_id'] not in {empty_locked['id'], extra_shift['id']}
        and cp_sat.aware(row['start']).weekday() == restricted_weekday
    ]
    assert matching_evidence
    assert all(
        not row['eligible_and_available']
        and any(ex['code'] == 'RESTRICTION' for ex in row['exclusions'])
        for row in matching_evidence
    )


def test_boundary_context_session_still_enforces_mandatory_min_rest(h):
    """Skipping interval splitting on context sessions outside focus never weakens cross-rota mandatory rest."""
    first_person = h.seed['people'][0]
    second_person = h.seed['people'][1]
    ws = h.workspace(start='2026-10-05', end='2026-10-06')
    # Focus session starts 08:00; context session outside focus ends at 04:00 (only 4h rest < 11h mandatory min_rest).
    ws = h.shift(
        ws,
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
        service=0,
    )['workspace']
    h.policy({'kind': 'min_rest', 'hours': 11}, {})
    snap = h.snapshot(ws)
    focus_shift = snap['shifts'][0]
    context_shift = deepcopy(focus_shift)
    context_shift['id'] = 'published-context-night'
    context_shift['workspace_id'] = 'previous-published-ws'
    context_shift['locked'] = True
    context_shift['start'] = '2026-10-04T20:00:00+02:00'
    context_shift['end'] = '2026-10-05T04:00:00+02:00'
    context_shift['participants'] = [{
        'id': 'ctx-night-p0',
        'shift_id': context_shift['id'],
        'person_id': first_person,
        'start': context_shift['start'],
        'end': context_shift['end'],
        'participation': 'staff',
        'overtime': False,
        'revision': 1,
        'team_lead': False,
        'fixed': True,
    }]
    snap['shifts'] = [context_shift, focus_shift]
    snap['focus_ids'] = [focus_shift['id']]
    snap['people'] = {pid: snap['people'][pid] for pid in (first_person, second_person)}

    solved = cp_sat.generate(snap, 10, workers=1, deterministic=True)
    assert solved['status'] == 'candidate_feasible'
    assigned = {row['participant']['person_id'] for row in solved['additions'] if row['shift_id'] == focus_shift['id']}
    assert first_person not in assigned
    assert second_person in assigned
    assert not any(f['code'] == 'MIN_REST' for f in finding_observations(solved['validation']))


@pytest.mark.parametrize('mode', ['usual_assignees_fixed', 'planning_population'])
def test_feasibility_check_preserves_complete_candidate_evidence_and_memoizes_admission(h, monkeypatch, mode):
    """Feasibility checks keep full candidate_evidence and evaluate admission predicates at most once per (shift, pid)."""
    from packages.domain import feasibility

    p0, p1 = h.seed['people'][:2]
    ws = h.workspace(start='2026-10-05', end='2026-10-06')
    ws = h.shift(
        ws,
        start='2026-10-05T08:00:00+02:00',
        end='2026-10-05T12:00:00+02:00',
        people=[],
        service=0,
    )['workspace']
    snap = h.snapshot(ws)
    snap['people'] = {pid: snap['people'][pid] for pid in (p0, p1)}
    shift = snap['shifts'][0]
    sid = shift['id']
    if mode == 'usual_assignees_fixed':
        shift['series_snapshot'] = {
            'id': 'series-fixed-1',
            'definition': {'default_person_ids': [p0], 'usual_assignees_fixed': True},
        }
    else:
        snap['planning_population'] = {sid: [p0]}

    real_prepare = cp_sat._prepare
    real_pop = cp_sat.population_allows
    real_series = cp_sat.series_placement_allowed
    per_prepare_counts = []

    def tracked_prepare(*args, **kwargs):
        pop_counts = Counter()
        series_counts = Counter()
        with monkeypatch.context() as patch:
            def spy_pop(data, target_shift, pid, *p_args, **p_kwargs):
                pop_counts[target_shift['id'], pid] += 1
                return real_pop(data, target_shift, pid, *p_args, **p_kwargs)

            def spy_series(data, target_shift, pid, *s_args, **s_kwargs):
                series_counts[target_shift['id'], pid] += 1
                return real_series(data, target_shift, pid, *s_args, **s_kwargs)

            patch.setattr(cp_sat, 'population_allows', spy_pop)
            patch.setattr(cp_sat, 'series_placement_allowed', spy_series)
            prepared = real_prepare(*args, **kwargs)
        per_prepare_counts.append((pop_counts, series_counts))
        return prepared

    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, '_prepare', tracked_prepare)
        checked = feasibility.check({
            'baseline': deepcopy(snap),
            'proposed': deepcopy(snap),
            'bindings': [],
            'fingerprint': snap['fingerprint'],
            'check_seconds': 10,
            'second_pass_seconds': 70,
        })
        assert checked['status'] == 'feasible'
        assert checked['comparison_complete'] is True
        assert checked['no_new_problems'] is True
        expected_pairs = {(sid, p0), (sid, p1)}
        for phase in ('baseline', 'proposed'):
            actual_pairs = {
                (row['shift_id'], row['person_id'])
                for row in checked['checks'][phase]['candidate_evidence']
            }
            assert actual_pairs == expected_pairs

        # Also verify generating mode memoizes both predicates across completeness, Pass 1, and Pass 2.
        options = GenerationOptions.model_validate(snap.get('generation_options') or {})
        generated = cp_sat._prepare(deepcopy(snap), 10, 1, SolverControl(), options, False, False)
        assert (sid, p0) in generated['decisions']
        assert (sid, p1) not in generated['decisions']

    assert len(per_prepare_counts) == 3
    for pop_counts, series_counts in per_prepare_counts:
        assert pop_counts
        assert all(count <= 1 for count in pop_counts.values()), pop_counts
        assert all(count <= 1 for count in series_counts.values()), series_counts
    # Both predicates were exercised across the feasibility and generating runs.
    assert any(series_counts for _, series_counts in per_prepare_counts)

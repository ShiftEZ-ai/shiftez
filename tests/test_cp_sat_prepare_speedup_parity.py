"""Parity, immutability, determinism, SolverControl, and address-safety tests for CP-SAT _prepare speedups."""
from copy import deepcopy
import hashlib
import weakref

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, GenerationOptions
from packages.domain import candidate_evidence as ce, cp_sat, cp_sat_score, feasibility, solver_control
from packages.domain.solver_control import Cancelled, SolverControl, StopGraceExpired, TimeLimit
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import department


def _proto_sha256(model):
    return hashlib.sha256(str(model.proto).encode('utf-8')).hexdigest()


def test_prepare_fast_path_matches_fallback_byte_identical_proto_and_evidence(h, monkeypatch):
    """Fast internal _prepare paths match 3-arg candidate_evidence and unindexed fallbacks byte-for-byte."""
    snap, _ = department(h, seed=13, people=18, days=7, rules='full', leave_rate=0.1, clinics=2)
    original = deepcopy(snap)
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})

    # Verify mandatory safety kinds are active in the test fixture.
    present_kinds = {p['definition']['rule']['kind'] for p in snap['policies']}
    assert {'min_rest', 'forbidden_transition', 'restriction', 'supervision_limit', 'maximum_participants'} <= present_kinds
    assert {'min_rest', 'forbidden_transition', 'restriction', 'supervision_limit', 'maximum_participants'} <= ALWAYS_MANDATORY_KINDS

    for feasibility_only in (False, True):
        fast = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, feasibility_only, False)
        again = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, feasibility_only, False)
        assert 'model' in fast and 'model' in again
        assert _proto_sha256(fast['model']) == _proto_sha256(again['model'])
        assert fast['evidence'] == again['evidence']

        # Force every fallback path via 3-arg wrappers (verifies monkeypatch compatibility too).
        ev_calls = []
        real_ce = ce.candidate_evidence
        real_pop = cp_sat.population_allows
        real_ser = cp_sat.series_placement_allowed
        real_cat = cp_sat.categories_for
        real_cap = cp_sat.capabilities_for
        real_trn = cp_sat.is_trainee
        real_prt = cp_sat.participation_for
        real_sup = cp_sat.qualified_supervisor

        def wrapped_ce(data, pid, shift):
            ev_calls.append((shift['id'], pid))
            return real_ce(data, pid, shift)

        with monkeypatch.context() as patch:
            patch.setattr(cp_sat, 'candidate_evidence', wrapped_ce)
            patch.setattr(cp_sat, 'population_allows', lambda *a, **kw: real_pop(*a, **kw))
            patch.setattr(cp_sat, 'series_placement_allowed', lambda *a, **kw: real_ser(*a, **kw))
            patch.setattr(cp_sat, 'categories_for', lambda *a, **kw: real_cat(*a, **kw))
            patch.setattr(cp_sat, 'capabilities_for', lambda *a, **kw: real_cap(*a, **kw))
            patch.setattr(cp_sat, 'is_trainee', lambda *a, **kw: real_trn(*a, **kw))
            patch.setattr(cp_sat, 'participation_for', lambda *a, **kw: real_prt(*a, **kw))
            patch.setattr(cp_sat, 'qualified_supervisor', lambda *a, **kw: real_sup(*a, **kw))
            fallback = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, feasibility_only, False)

        assert ev_calls, '3-arg monkeypatched candidate_evidence hook must be invoked on fallback'
        assert len(fast['model'].proto.variables) == len(fallback['model'].proto.variables)
        assert len(fast['model'].proto.constraints) == len(fallback['model'].proto.constraints)
        assert _proto_sha256(fast['model']) == _proto_sha256(fallback['model'])
        assert fast['evidence'] == fallback['evidence']
        assert fast['score_program'] == fallback['score_program']
        assert fast['shortages'] == fallback['shortages']

    # Caller snapshot is never mutated.
    assert snap == original

    # Full deterministic solve respects mandatory safety rules.
    solved = cp_sat.generate(deepcopy(snap), 10, workers=1, deterministic=True)
    assert solved['status'] in {'candidate_feasible', 'candidate_with_gaps', 'requirements_conflict'}
    if solved['status'] in {'candidate_feasible', 'candidate_with_gaps'}:
        assert not any(
            f['severity'] == 'error' and f['code'] in {'MIN_REST', 'FORBIDDEN_TRANSITION', 'RESTRICTION'}
            for f in finding_observations(solved['validation'])
        )
    assert snap == original


def test_prepare_feasibility_check_preserves_comparison_complete(h):
    """Feasibility checks keep comparison_complete=True and complete candidate evidence."""
    snap, _ = department(h, seed=19, people=12, days=5, rules='full', leave_rate=0.05, clinics=1)
    checked = feasibility.check({
        'baseline': deepcopy(snap),
        'proposed': deepcopy(snap),
        'bindings': [],
        'fingerprint': snap['fingerprint'],
        'check_seconds': 10,
        'second_pass_seconds': 30,
    })
    assert checked['comparison_complete'] is True
    assert checked['no_new_problems'] is True
    expected_count = len(snap['shifts']) * len(snap['people'])
    for phase in ('baseline', 'proposed'):
        assert len(checked['checks'][phase]['candidate_evidence']) == expected_count


def test_prepare_candidate_evidence_cache_keeps_public_copies_detached(h):
    """Public candidate_evidence() returns detached mutable copies even when sharing PrepareCandidateEvidence caches."""
    snap, _ = department(h, seed=23, people=6, days=2, rules='none', leave_rate=0.0, clinics=1)
    shift = snap['shifts'][0]
    pid = next(iter(snap['people']))
    # Remove eligibilities so qualification_failures returns a record with existing_record_ids list.
    snap['eligibilities'] = [row for row in snap['eligibilities'] if row['person_id'] != pid]
    snap['_qualification_failures_cache'] = {}
    snap['_qualification_cache'] = {}
    snap['_qualification_evidence_cache'] = snap['_qualification_cache']
    snap['_person_dates_cache'] = {}
    snap['_candidate_evidence_cache'] = {}
    snap['_candidate_evidence_policy_source'] = snap['policies']

    reader = ce.PrepareCandidateEvidence(snap)
    a, b = cp_sat.aware(shift['start']), cp_sat.aware(shift['end'])
    eval_shift = reader.shift_reader(shift, shift['type_snapshot']['definition'], a, b)
    readonly_row = eval_shift(snap, pid, (False, set(), []))
    assert not readonly_row['eligible_and_available']
    assert any(r['code'] == 'ELIGIBILITY_MISSING' for r in readonly_row['exclusions'])

    public_a = ce.candidate_evidence(snap, pid, shift)
    assert public_a == readonly_row
    # Mutating public_a must never corrupt cached entries or future reads.
    public_a['exclusions'].append({'code': 'MUTATED'})
    for item in public_a['exclusions']:
        if 'existing_record_ids' in item:
            item['existing_record_ids'].append('mutated-id')
    public_b = ce.candidate_evidence(snap, pid, shift)
    assert public_b == readonly_row
    assert all(r['code'] != 'MUTATED' for r in public_b['exclusions'])


def test_direct_coverage_shortages_fast_path_and_shortage_parity(h):
    """direct_coverage_shortages fast path finds zero false shortages and reports exact diagnostics on real shortages."""
    snap, _ = department(h, seed=29, people=10, days=3, rules='full', leave_rate=0.0, clinics=1)
    editable = {s['id'] for s in snap['shifts']}
    evidence = [ce.candidate_evidence(snap, pid, s) for s in snap['shifts'] for pid in snap['people']]
    assert ce.direct_coverage_shortages(snap, evidence, editable) == []

    # Force a real capability shortage on the first afternoon clinic (requires capability minimum=1).
    cap_shift = next(s for s in snap['shifts'] if any(
        r.get('capabilities') for r in s['type_snapshot']['definition']['requirements']))
    short_snap = deepcopy(snap)
    short_snap['grants'] = []
    short_ev = [ce.candidate_evidence(short_snap, pid, s) for s in short_snap['shifts'] for pid in short_snap['people']]
    findings = ce.direct_coverage_shortages(short_snap, short_ev, editable)
    cap_findings = [f for f in findings if f['shift_id'] == cap_shift['id'] and f['code'] == 'INSUFFICIENT_CAPABILITY_CANDIDATES']
    assert cap_findings
    assert cap_findings[0]['available_upper_bound'] == 0
    assert len(cap_findings[0]['candidates']) == len(short_snap['people'])
    assert all(any(r['code'] == 'CAPABILITY_NOT_GRANTED' for r in c['exclusions']) for c in cap_findings[0]['candidates'])


@pytest.mark.unit
def test_solver_control_check_deadline_cancellation_stop_grace_and_cadence(monkeypatch):
    """SolverControl.check() stays immediate for deadlines/cancellation/stop-grace and strides tight live loops."""
    # 1. Default no-op callbacks: immediate deadline enforcement.
    now = [100.0]
    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])
    ctrl = SolverControl()
    ctrl.deadline = 105.0
    ctrl.check()
    now[0] = 105.0
    with pytest.raises(TimeLimit):
        ctrl.check()

    # 2. Frozen clock with cancellation + search_control: immediate detection on every call (zero stale stride).
    flagged = [False]
    update = {}
    ctrl2 = SolverControl(cancelled=lambda: flagged[0], search_control=lambda: update)
    ctrl2.check()
    flagged[0] = True
    with pytest.raises(Cancelled):
        ctrl2.check()

    flagged[0] = False
    update['stop'] = True
    with pytest.raises(TimeLimit):
        ctrl2.check()

    # 3. Stop grace expiration under frozen/stepped clock.
    now[0] = 100.0
    ctrl3 = SolverControl(search_control=lambda: {'stop': True})
    ctrl3.configure_stop_conditions(GenerationOptions(generation_stop_grace_seconds=2))
    ctrl3.search_budget = 60
    ctrl3.poll()
    assert ctrl3.stop_deadline == 102.0
    ctrl3.check()
    now[0] = 102.0
    with pytest.raises(StopGraceExpired):
        ctrl3.check()

    # 4. Near-deadline (< 1s) disables stride even under an advancing clock.
    monkeypatch.undo()
    polls = [0]
    stop_flag = [False]

    def count_control():
        polls[0] += 1
        return {'stop': stop_flag[0]}

    ctrl4 = SolverControl(search_control=count_control)
    for _ in range(5000):
        ctrl4.check()
    # Tight live loop strides polls dramatically (~5000 / 256 ~= 20 polls), never 5000.
    assert 1 <= polls[0] < 100, polls[0]
    # force=True and phase/stage boundaries always poll immediately.
    before_force = polls[0]
    stop_flag[0] = True
    with pytest.raises(TimeLimit):
        ctrl4.check(force=True)
    assert polls[0] == before_force + 1


@pytest.mark.unit
def test_score_model_expression_caches_keep_objects_alive(monkeypatch):
    """ScoreModel expression caches retain strong references beside id() so GC address reuse cannot alias bounds."""
    known = []

    class ExprBox:
        __slots__ = ('expr', '__weakref__')

        def __init__(self, expr):
            self.expr = expr

    real_id = id

    def reused_id(value):
        if isinstance(value, cp_model.LinearExpr) and not isinstance(value, cp_model.IntVar):
            for ref, token in known:
                if ref() is value:
                    return token
            dead = next((row for row in known if row[0]() is None), None)
            if dead:
                known.remove(dead)
            token = dead[1] if dead else -len(known) - 1
            try:
                known.append((weakref.ref(value), token))
            except TypeError:
                return real_id(value)
            return token
        return real_id(value)

    model = cp_model.CpModel()
    x = model.new_int_var(0, 3, 'x')
    y = model.new_int_var(0, 7, 'y')
    q = cp_sat_score.ScoreModel(model)

    monkeypatch.setattr(cp_sat_score, 'id', reused_id, raising=False)
    e1 = x + 1
    enc1, b1 = q.score_and_bounds(e1)
    assert b1 == (1, 4)
    assert q.bounds(e1) == (1, 4)
    assert q.score_expr(e1) == enc1
    # Drop local ref to e1; strong ref in q._expr_bounds/_expr_score prevents id() aliasing with e2.
    del e1
    e2 = y + 5
    enc2, b2 = q.score_and_bounds(e2)
    assert b2 == (5, 12)
    assert q.bounds(e2) == (5, 12)
    assert q.score_expr(e2) == enc2
    assert enc2 != enc1

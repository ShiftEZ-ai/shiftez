"""Parity, immutability, determinism, SolverControl, and address-safety tests for CP-SAT _prepare speedups."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import uuid
import weakref

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import ALWAYS_MANDATORY_KINDS, GenerationOptions
from packages.domain import candidate_evidence as ce, cp_sat, cp_sat_score, feasibility, quotas, solver_control
from packages.domain.conditions import COUNTED, OUTRANKED
from packages.domain.solver_control import Cancelled, SolverControl, StopGraceExpired, TimeLimit
from packages.domain.validation import evaluate, finding_observations, week_parts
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
def test_solver_control_check_deadline_cancellation_stop_grace_and_noop_fast_path(monkeypatch):
    """SolverControl.check() skips no-op sentinels in O(1) and invokes custom callbacks on every call."""
    # 1. Default no-op callbacks: zero clock reads when no deadline, immediate enforcement when deadline set.
    clock_reads = [0]
    now = [100.0]

    def read_clock():
        clock_reads[0] += 1
        return now[0]

    monkeypatch.setattr(solver_control.time, 'monotonic', read_clock)
    ctrl = SolverControl()
    assert ctrl.cancelled is solver_control._no_cancel
    assert ctrl.search_control is solver_control._no_search_control
    clock_reads[0] = 0
    for _ in range(100):
        ctrl.check()
    assert clock_reads[0] == 0
    ctrl.deadline = 105.0
    ctrl.check()
    assert clock_reads[0] == 1
    now[0] = 105.0
    with pytest.raises(TimeLimit):
        ctrl.check()

    # 2. Custom cancellation + search_control callbacks are invoked on every check(), never throttled.
    flagged = [False]
    update = {}
    ctrl2 = SolverControl(cancelled=lambda: flagged[0], search_control=lambda: update)
    ctrl2.check()
    now[0] = 105.001
    flagged[0] = True
    with pytest.raises(Cancelled):
        ctrl2.check()

    flagged[0] = False
    update['stop'] = True
    now[0] = 105.002
    with pytest.raises(TimeLimit):
        ctrl2.check()

    # 3. Stop grace expiration under stepped clock.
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

    # 4. Tight live loop with custom search_control polls on every check (including immediate extensions).
    monkeypatch.undo()
    polls = [0]
    extension = {}

    def count_control():
        polls[0] += 1
        return extension

    ctrl4 = SolverControl(search_control=count_control)
    ctrl4.search_budget = 60
    polls[0] = 0
    for _ in range(5):
        ctrl4.check()
    assert polls[0] == 5
    extension['minutes'] = 2
    ctrl4.check()
    assert polls[0] == 6
    assert ctrl4.search_budget == 120
    extension['stop'] = True
    ctrl4.search_budget = None
    with pytest.raises(TimeLimit):
        ctrl4.check()
    assert polls[0] == 7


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


@pytest.mark.unit
def test_solver_control_check_advancing_clock_never_skips_custom_callbacks(monkeypatch):
    """Advancing clocks enforce deadline and invoke custom callbacks on every check without throttling."""
    now = [100.0]
    monkeypatch.setattr(solver_control.time, 'monotonic', lambda: now[0])

    # 1. Sub-millisecond advancing clock still invokes custom search_control on every check and enforces deadline.
    polls = [0]
    ctrl = SolverControl(cancelled=lambda: False, search_control=lambda: (polls.__setitem__(0, polls[0] + 1) or {}))
    polls[0] = 0  # Ignore the initial search_spent read in __init__.
    ctrl.deadline = 105.0
    ctrl.check()
    assert polls[0] == 1
    now[0] = 100.001
    ctrl.check()
    assert polls[0] == 2
    now[0] = 105.0
    with pytest.raises(TimeLimit):
        ctrl.check()
    assert polls[0] == 3

    # 2. Cancellation is detected on the very next check even 1ms later under an advancing clock.
    now[0] = 200.0
    flagged = [False]
    cancel_calls = [0]

    def check_cancelled():
        cancel_calls[0] += 1
        return flagged[0]

    ctrl2 = SolverControl(cancelled=check_cancelled)
    ctrl2.check()
    assert cancel_calls[0] == 1
    flagged[0] = True
    now[0] = 200.001
    with pytest.raises(Cancelled):
        ctrl2.check()
    assert cancel_calls[0] == 2

    # 3. set_diagnostic_mode with empty diagnostic_domains never requires a 'model' key.
    stub_prepared = {
        'result': {},
        'diagnostic_domains': {},
        'diagnostic_objectives': {},
        'objective_order': [],
        'objectives': [],
    }
    cp_sat.set_diagnostic_mode(stub_prepared, False)
    assert stub_prepared['result']['diagnostic_proposal'] is False
    cp_sat.set_diagnostic_mode(stub_prepared, True)
    assert stub_prepared['result']['diagnostic_proposal'] is True


def test_prepare_candidate_evidence_trainee_exemption_on_fixed_usual_supervised_session(h, monkeypatch):
    """PrepareCandidateEvidence honors the trainee exemption on usual_assignees_fixed=True supervised sessions."""
    snap, _ = department(h, seed=31, people=10, days=1, rules='none', leave_rate=0.0, clinics=1)
    # Use the built-in supervised afternoon clinic shift so eligibilities and categories are canonical.
    shift = next(s for s in snap['shifts'] if s['type_snapshot']['definition'].get('supervision'))
    sid = shift['id']
    a, b = cp_sat.aware(shift['start']), cp_sat.aware(shift['end'])
    # Classify eligible people on this supervised shift by canonical participation_for.
    roles = {pid: cp_sat.participation_for(snap, pid, shift, a, b) for pid in sorted(snap['people'])}
    eligible = {pid for pid in roles if ce.candidate_evidence(snap, pid, shift)['eligible_and_available']}
    sup_pid = next(pid for pid in sorted(eligible) if roles[pid] == 'supervisor')
    trainee_pid = next(pid for pid in sorted(eligible) if roles[pid] == 'trainee')
    outsider_pid = next(pid for pid in sorted(eligible) if pid != sup_pid and roles[pid] != 'trainee')

    shift['series_id'] = 'series-fixed-supervised'
    shift['series_snapshot'] = {'definition': {'usual_assignees_fixed': True, 'default_person_ids': [sup_pid]}}
    shift['participants'] = []

    # Direct PrepareCandidateEvidence parity against canonical candidate_evidence.
    reader = ce.PrepareCandidateEvidence(snap)
    eval_shift = reader.shift_reader(shift, shift['type_snapshot']['definition'], a, b, existing_people={})
    fast_trainee = eval_shift(snap, trainee_pid, (False, set(), []))
    canon_trainee = ce.candidate_evidence(snap, trainee_pid, shift)
    assert fast_trainee == canon_trainee
    assert fast_trainee['eligible_and_available'] is True
    assert all(r['code'] != 'USUAL_ASSIGNEES_FIXED' for r in fast_trainee['exclusions'])

    fast_outsider = eval_shift(snap, outsider_pid, (False, set(), []))
    canon_outsider = ce.candidate_evidence(snap, outsider_pid, shift)
    assert fast_outsider == canon_outsider
    assert fast_outsider['eligible_and_available'] is False
    assert any(r['code'] == 'USUAL_ASSIGNEES_FIXED' for r in fast_outsider['exclusions'])

    # Full _prepare fast vs fallback parity: trainee gets a decision variable, outsider does not.
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})
    fast = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    real_ce = ce.candidate_evidence
    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'candidate_evidence', lambda d, p, s: real_ce(d, p, s))
        fallback = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    assert (sid, trainee_pid) in fast['choices']
    assert (sid, outsider_pid) not in fast['choices']
    assert _proto_sha256(fast['model']) == _proto_sha256(fallback['model'])
    assert fast['evidence'] == fallback['evidence']


def test_prepare_rule_boundaries_preserves_midnight_cuts_for_empty_scope_overnight_duty(h):
    """Empty-scope `{}` policies keep local-midnight cuts on overnight duties in rule_boundaries."""
    snap, _ = department(h, seed=37, people=6, days=1, rules='none', leave_rate=0.0, clinics=1)
    # Keep a single overnight duty spanning UTC midnight (22:00 -> 06:00).
    shift = deepcopy(snap['shifts'][0])
    shift['start'] = '2026-05-04T22:00:00+00:00'
    shift['end'] = '2026-05-05T06:00:00+00:00'
    shift['participants'] = []
    req = {**shift['type_snapshot']['definition']['requirements'][0], 'minimum': 1, 'from_minute': 0, 'to_minute': None}
    shift['type_snapshot']['definition']['requirements'] = [req]
    snap['types'][shift['assignment_type_id']]['definition']['requirements'] = [deepcopy(req)]
    snap['shifts'] = [shift]
    snap['focus_ids'] = [shift['id']]
    snap['organisation']['timezone'] = 'UTC'
    dept = snap['types'][shift['assignment_type_id']]['department_id']
    org_id = snap['organisation']['id']

    empty_scope_policy = {
        'id': 'pol-empty-scope-midnight', 'organisation_id': org_id, 'department_id': dept,
        'name': 'Empty scope rest', 'revision': 1, 'status': 'active', 'active': True,
        'starts_on': None, 'ends_on': None,
        'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 8}},
    }
    explicit_all_days_policy = deepcopy(empty_scope_policy)
    explicit_all_days_policy['definition']['scope'] = {'weekdays': [0, 1, 2, 3, 4, 5, 6]}

    # An undated min_rest rule has identical constraints on both sides of midnight, so
    # interval merging collapses the duty to one span while preserving exact parity.
    snap_empty = {**deepcopy(snap), 'policies': [empty_scope_policy]}
    snap_explicit = {**deepcopy(snap), 'policies': [explicit_all_days_policy]}
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})

    prep_empty = cp_sat._prepare(
        snap_empty, 30, 1, SolverControl(), options, False, False,
    )
    prep_explicit = cp_sat._prepare(
        snap_explicit, 30, 1, SolverControl(), options, False, False,
    )
    rest_spans = [
        (row['start'], row['end'])
        for row in prep_empty['coverage_floor_rows']
        if row['shift_id'] == shift['id']
    ]
    assert rest_spans == [
        ('2026-05-04T22:00:00+00:00', '2026-05-05T06:00:00+00:00'),
    ]
    assert _proto_sha256(prep_empty['model']) == _proto_sha256(prep_explicit['model'])

    # A dated empty-scope cover rule changes at midnight: rule_boundaries must still
    # emit the local-midnight cut for `{}` and interval merging must keep both halves.
    dated_empty_cover = {
        'id': 'pol-empty-scope-dated-cover',
        'organisation_id': org_id,
        'department_id': dept,
        'name': 'Dated empty scope cover',
        'revision': 1,
        'status': 'active',
        'active': True,
        'starts_on': '2026-05-05',
        'ends_on': None,
        'definition': {
            'severity': 'mandatory',
            'scope': {},
            'rule': {'kind': 'minimum_cover', 'minimum': 2},
        },
    }
    dated_explicit_cover = deepcopy(dated_empty_cover)
    dated_explicit_cover['definition']['scope'] = {
        'weekdays': [0, 1, 2, 3, 4, 5, 6],
    }

    prep_dated_empty = cp_sat._prepare(
        {**deepcopy(snap), 'policies': [dated_empty_cover]},
        30, 1, SolverControl(), options, False, False,
    )
    prep_dated_explicit = cp_sat._prepare(
        {**deepcopy(snap), 'policies': [dated_explicit_cover]},
        30, 1, SolverControl(), options, False, False,
    )
    cover_spans = [
        (row['start'], row['end'])
        for row in prep_dated_empty['coverage_floor_rows']
        if row['shift_id'] == shift['id'] and row['code'] == 'COVERAGE_GAP'
    ]
    scoped_spans = [
        (row['start'], row['end'])
        for row in prep_dated_empty['coverage_floor_rows']
        if row['shift_id'] == shift['id'] and row['code'] == 'SCOPED_COVERAGE_GAP'
    ]
    explicit_cover_spans = [
        (row['start'], row['end'])
        for row in prep_dated_explicit['coverage_floor_rows']
        if row['shift_id'] == shift['id'] and row['code'] == 'COVERAGE_GAP'
    ]
    explicit_scoped_spans = [
        (row['start'], row['end'])
        for row in prep_dated_explicit['coverage_floor_rows']
        if row['shift_id'] == shift['id'] and row['code'] == 'SCOPED_COVERAGE_GAP'
    ]
    assert cover_spans == explicit_cover_spans == [
        ('2026-05-04T22:00:00+00:00', '2026-05-05T00:00:00+00:00'),
        ('2026-05-05T00:00:00+00:00', '2026-05-05T06:00:00+00:00'),
    ]
    assert scoped_spans == explicit_scoped_spans == [
        ('2026-05-05T00:00:00+00:00', '2026-05-05T06:00:00+00:00'),
    ]
    assert len(prep_dated_empty['model'].proto.variables) == len(
        prep_dated_explicit['model'].proto.variables,
    )
    assert len(prep_dated_empty['model'].proto.constraints) == len(
        prep_dated_explicit['model'].proto.constraints,
    )


def test_session_reach_unwraps_counted_for_week_parts_overnight_max_hours(h, monkeypatch):
    """session_reach unwraps COUNTED on week_parts-split overnight duties straddling starts_on/ends_on."""
    snap, _ = department(h, seed=41, people=4, days=1, rules='none', leave_rate=0.0, clinics=1)
    shift = deepcopy(snap['shifts'][0])
    # Sunday 22:00 -> Monday 06:00 UTC straddles the Monday week boundary (week_start=0).
    shift['start'] = '2026-05-03T22:00:00+00:00'
    shift['end'] = '2026-05-04T06:00:00+00:00'
    shift['participants'] = []
    snap['shifts'] = [shift]
    snap['focus_ids'] = [shift['id']]
    snap['organisation']['timezone'] = 'UTC'
    snap['organisation']['week_start'] = 0
    snap['workspace']['starts_on'] = '2026-05-03'
    snap['workspace']['ends_on'] = '2026-05-06'
    dept = snap['types'][shift['assignment_type_id']]['department_id']
    org_id = snap['organisation']['id']
    other_pid = sorted(snap['people'])[0]

    # Catalogue hours_per_week rule with a person-specific override generates OUTRANKED on the dated mandatory lines,
    # triggering week_parts() splitting of the Sunday->Monday overnight duty inside cp_sat._prepare.
    catalogue_policy = {
        'id': 'pol-max-hours-lines', 'organisation_id': org_id, 'department_id': dept,
        'name': 'Weekly max hours lines', 'revision': 1, 'status': 'active', 'active': True,
        'starts_on': None, 'ends_on': None,
        'definition': {
            'severity': 'mandatory', 'scope': {},
            'rule': {
                'kind': 'catalogue', 'id': 'hours_per_week',
                'lines': [
                    {'id': '11111111-1111-1111-1111-111111111111', 'starts_on': '2026-05-04',
                     'numbers': {'max': {'value': 1, 'level': 'mandatory'}}},
                    {'id': '22222222-2222-2222-2222-222222222222', 'ends_on': '2026-05-04',
                     'numbers': {'max': {'value': 1, 'level': 'mandatory'}}},
                    {'id': '33333333-3333-3333-3333-333333333333',
                     'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [other_pid]}]},
                     'numbers': {'max': {'value': 40, 'level': 'mandatory'}}},
                ],
            },
        },
    }
    snap['policies'] = [catalogue_policy]

    # Verify direct week_parts + session_reach parity on both expanded dated mandatory policies.
    from packages.domain.conditions import active_rules
    expanded = [p for p in active_rules([catalogue_policy]) if p.get('starts_on') or p.get('ends_on')]
    assert len(expanded) == 2
    a, b = cp_sat.aware(shift['start']), cp_sat.aware(shift['end'])
    reaches = cp_sat.session_reach(snap)
    for policy in expanded:
        parts = week_parts(snap, policy, [(shift, None, a, b)])
        assert len(parts) == 2
        assert COUNTED in parts[0][0] and COUNTED in parts[1][0]
        s_policy = {**policy, 'definition': {**policy['definition'], 'scope': cp_sat.session_scope(policy['definition']['scope'])}}
        for part_shift, _, lo, hi in parts:
            expected = cp_sat.policy_applies(snap, s_policy, None, part_shift, lo, hi)
            assert expected is True
            assert reaches(policy, part_shift, lo, hi) is expected

    # Full _prepare parity: fast session_reach matches fallback policy_applies byte-for-byte.
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})
    fast = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    real_applies = cp_sat.policy_applies
    with monkeypatch.context() as patch:
        patch.setattr(cp_sat, 'policy_applies', lambda *args, **kwargs: real_applies(*args, **kwargs))
        fallback = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)
    assert 'model' in fast and 'model' in fallback
    assert _proto_sha256(fast['model']) == _proto_sha256(fallback['model'])


def test_prepare_uuid5_parity_diagnostic_domains_and_p1_guards(h):
    """Covers UUIDv5 participant IDs, _score_domains refresh on diagnostic clamping, and P1 fail-closed guards."""
    snap, _ = department(h, seed=43, people=8, days=2, rules='full', leave_rate=0.0, clinics=1)
    options = GenerationOptions.model_validate(snap.get('generation_options') or {})
    prepared = cp_sat._prepare(deepcopy(snap), 30, 1, SolverControl(), options, False, False)

    # 1. UUIDv5 parity for every editable candidate participant ID.
    assert prepared['decisions']
    for sid, pid in prepared['decisions']:
        expected_id = str(uuid.uuid5(uuid.NAMESPACE_URL, snap['fingerprint'] + sid + pid))
        assert prepared['participants'][sid, pid]['id'] == expected_id

    # 2. diagnostic_domains entries are refreshed in model._score_domains when clamped/toggled.
    assert prepared['diagnostic_domains']
    score_domains = getattr(prepared['model'], '_score_domains', {})
    for idx in prepared['diagnostic_domains']:
        assert list(prepared['model'].proto.variables[idx].domain) == [0, 0]
        assert score_domains.get(idx) == (0, 0)
    cp_sat.set_diagnostic_mode(prepared, True)
    for idx, maximum in prepared['diagnostic_domains'].items():
        assert list(prepared['model'].proto.variables[idx].domain) == [0, maximum]
        assert score_domains.get(idx) == (0, maximum)

    # 3. _quota_credit fails closed on malformed participant records (matching participation.py guards).
    shift = snap['shifts'][0]
    a, b = cp_sat.aware(shift['start']), cp_sat.aware(shift['end'])
    quota_policy = {'definition': {'rule': {'metric': 'scheduled_hours'}}}
    for bad in (
        {'person_id': 'p1', 'start': shift['start'], 'end': shift['end'], 'participation': 'staff', 'segments': ''},
        {'person_id': 'p1', 'start': shift['start'], 'end': shift['end'], 'participation': 'bogus'},
        {'person_id': '', 'start': shift['start'], 'end': shift['end'], 'participation': 'staff'},
        {'person_id': 'p1', 'start': '2026-05-04T08:00:00', 'end': '2026-05-04T12:00:00', 'participation': 'staff'},
    ):
        with pytest.raises(quotas.InvalidQuotaPresence):
            quotas._quota_credit(snap, quota_policy, shift, bad, a, b, a, b)

    # 4. PrepareCandidateEvidence stores immutable frozen reason tuples in cache.
    snap_cache = deepcopy(snap)
    snap_cache['_candidate_evidence_cache'] = {}
    snap_cache['_candidate_evidence_policy_source'] = snap_cache['policies']
    reader = ce.PrepareCandidateEvidence(snap_cache)
    pid = next(iter(snap_cache['people']))
    eval_shift = reader.shift_reader(shift, shift['type_snapshot']['definition'], a, b)
    row = eval_shift(snap_cache, pid, (False, set(), []))
    row['exclusions'].append({'code': 'MUTATED_AFTER_RETURN'})
    bucket = next(iter(snap_cache['_candidate_evidence_cache'].values()))
    assert bucket[0] is snap_cache['policies']
    frozen = next(iter(bucket[1].values()))
    assert isinstance(frozen, tuple)
    assert all(
        item['code'] != 'MUTATED_AFTER_RETURN'
        for item in ce.candidate_evidence(snap_cache, pid, shift)['exclusions']
    )

    # 5. session_reach aligns dept_by_type with type_department's non-blank string guard.
    blank_snap = deepcopy(snap)
    tid = shift['assignment_type_id']
    blank_snap['types'][tid]['department_id'] = '   '
    blank_policy = {
        'id': 'pol-blank-dept', 'organisation_id': blank_snap['organisation']['id'], 'department_id': '   ',
        'name': 'Blank dept', 'revision': 1, 'status': 'active', 'active': True,
        'starts_on': None, 'ends_on': None,
        'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 8}},
    }
    assert cp_sat.session_reach(blank_snap)(blank_policy, shift, a, b) is False

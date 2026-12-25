"""Equivalence and work-done guards for Lane S CP-SAT & worker speedups (synthetic data only)."""
import copy
import hashlib
import json
from types import MappingProxyType

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import GenerationOptions, NEVER_OVERRIDDEN
from packages.domain import (
    candidate_evidence, cp_sat, cp_sat_quotas, cp_sat_workload,
    solver_provenance, solver_resume, validation, weekends,
)
from packages.domain.conditions import reported_rule_id
from packages.domain.cp_sat_score import DryRunScoreModel, begin_score_program, finish_score_program
from packages.domain.solver_control import Cancelled, SolverControl
from packages.domain.time import aware
from tests.scheduler_departments import department


def _reference_policy_name(policy, *, data=None, row=None, person_ids=(), session_ids=(), start=None, end=None):
    from packages.domain.rule_lines import source_key as line_key

    rule = policy['definition'].get('rule', {})
    line = policy.get('template_line') or {}
    row = row or {}
    definition_hash = hashlib.sha256(json.dumps(policy['definition'], sort_keys=True, default=str).encode()).hexdigest()
    reference = {
        'kind': 'policy', 'rule_id': reported_rule_id(policy), 'revision': policy['revision'], 'name': policy['name'],
        'source_kind': 'fact' if policy.get('_fact_source') else 'policy',
        'line_id': row.get('line_id', line.get('id')), 'line': row.get('line', line.get('line')),
        'slot': row.get('slot') or line.get('slot') or rule.get('comparison'),
        'rule_kind': rule.get('kind'), 'safety': rule.get('kind') in NEVER_OVERRIDDEN,
        'person_ids': sorted(set(person_ids)), 'session_ids': sorted(set(session_ids)),
        'starts_on': row.get('starts_on', policy.get('starts_on')), 'ends_on': row.get('ends_on', policy.get('ends_on')),
        'start': str(start) if start is not None else None, 'end': str(end) if end is not None else None,
        'comparison': row.get('comparison', rule.get('comparison')),
        'amount': row.get('amount', rule.get('minimum', rule.get('maximum', rule.get('amount')))),
        'metric': row.get('metric', rule.get('metric')),
        'definition_hash': definition_hash,
    }
    if 'count_bucket' in policy:
        reference['count_bucket'] = policy['count_bucket']
    sources = policy.get('_catalogue_sources') or {}
    source = sources.get(line_key(policy, line)) if line.get('id') else None
    inherited = (source or {}).get('inherit') or {}
    contributors = {key for slot in (reference['slot'] or '').split('+')
                    for key in (inherited.get(slot) or {}).get('sources', [])}
    source_rows = tuple(
        (sources[key]['policy_id'], sources[key]['id'], sources[key]['line'])
        for key in sorted(contributors) if key in sources)
    reference['sources'] = [{'rule_id': pid, 'line_id': lid, 'line': sline}
                            for pid, lid, sline in source_rows]
    encoded = json.dumps(reference, sort_keys=True, separators=(',', ':'), default=str)
    if data is not None:
        token = hashlib.sha256(encoded.encode()).hexdigest()
        data.setdefault('_solver_provenance', {}).setdefault(token, reference)
        header = {key: reference[key] for key in ('revision', 'line_id', 'line', 'slot')}
        header['rule_id'] = policy['id']
        header['ref'] = token
        encoded = json.dumps(header, sort_keys=True, separators=(',', ':'))
    return 'policy:' + encoded


def test_policy_name_template_cache_is_byte_identical_and_avoids_repeated_json_dumps(monkeypatch):
    policies = [
        {
            'id': 'pol-1', 'name': 'Rest "11h" — عيادة', 'revision': 3,
            'starts_on': '2026-10-01', 'ends_on': None,
            'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 11}},
        },
        {
            'id': 'pol-2', 'name': 'Monthly cap', 'revision': 2,
            'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'count_bucket': 'clinic-a', '_fact_source': True,
            'template_line': {'id': 'line-1', 'line': 0, 'slot': 'max'},
            'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {
                'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 8,
            }},
        },
    ]
    ref_data, fast_data = {'_policy_name_static': {}}, {'_policy_name_static': {}}
    cases = [
        (policies[0], None, (), (), None, None),
        (policies[0], None, ['p1'], ['s1'], '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'),
        (policies[0], None, ['p2', 'p1', 'p2'], ['s2', 's1'], aware('2026-10-04T08:00:00+02:00'), None),
        (policies[1], {'amount': 6, 'comparison': 'maximum', 'metric': 'duties',
                       'starts_on': '2026-10-01', 'ends_on': '2026-10-15', 'slot': 'max'},
         ['p1'], ['s1', 's2', 's3'], None, None),
    ]
    for pol, row, pids, sids, start, end in cases:
        # Compare without data (inline JSON) and with data (hashed provenance header).
        assert solver_provenance.policy_name(pol, row=row, person_ids=pids, session_ids=sids, start=start, end=end) == (
            _reference_policy_name(pol, row=row, person_ids=pids, session_ids=sids, start=start, end=end)
        )
        got = solver_provenance.policy_name(pol, data=fast_data, row=row, person_ids=pids, session_ids=sids, start=start, end=end)
        exp = _reference_policy_name(pol, data=ref_data, row=row, person_ids=pids, session_ids=sids, start=start, end=end)
        assert got == exp
    assert fast_data['_solver_provenance'] == ref_data['_solver_provenance']

    # Work-done guard: 500 calls on cached policies should invoke json.dumps only once per unique static template.
    dumps_calls = 0
    real_dumps = solver_provenance.json.dumps

    def counted_dumps(*args, **kwargs):
        nonlocal dumps_calls
        dumps_calls += 1
        return real_dumps(*args, **kwargs)

    work_data = {'_policy_name_static': {}}
    monkeypatch.setattr(solver_provenance.json, 'dumps', counted_dumps)
    for i in range(250):
        solver_provenance.policy_name(
            policies[0], data=work_data, person_ids=[f'p-{i}'], session_ids=[f's-{i}', f's-{i + 1}'],
            start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00',
        )
        solver_provenance.policy_name(
            policies[1], data=work_data,
            row={'amount': 8, 'comparison': 'maximum', 'metric': 'duties', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01'},
            person_ids=[f'p-{i}'], session_ids=[f's-{i}'],
        )
    assert dumps_calls < 40, f'Expected template caching to avoid per-call json.dumps, got {dumps_calls}'

    # Transient policy dicts with distinct definitions never collide via id() reuse while static_cache lives.
    transient_data = {'_policy_name_static': {}}
    names = []
    for i in range(20):
        pol = {
            'id': f'tmp-{i}', 'name': f'Tmp {i}', 'revision': 1,
            'starts_on': '2026-10-01', 'ends_on': None,
            'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {'kind': 'min_rest', 'hours': 10 + i}},
        }
        names.append(solver_provenance.policy_name(pol, data=transient_data, person_ids=['p1']))
    assert len(set(names)) == 20


@pytest.fixture(scope='module')
def small_dept(scale_harness):
    return department(scale_harness('h'), 23, people=24, days=7, rules='full', leave_rate=0.05)


def test_dry_run_footer_score_program_matches_cloned_model_and_leaves_base_untouched(small_dept):
    data, _ = copy.deepcopy(small_dept)
    # Differ footer scoring weights from run options to trigger the footer score_program compilation path.
    data['generation_defaults'] = {'scoring': {'weights': {'coverage': 50, 'rules': 25, 'fairness': 15, 'preferences': 10, 'stability': 0}}}
    data['generation_options'] = {'scoring': {'weights': {'coverage': 60, 'rules': 20, 'fairness': 10, 'preferences': 10, 'stability': 0}}}
    options = GenerationOptions.model_validate(data['generation_options'])
    prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared and prepared['score_program'] is not None
    # Verify DryRunScoreModel produces an identical score_program to cloning on synthetic arithmetic.
    base = prepared['model']
    prefix = prepared['score_variable_start']
    before_vars, before_cons = len(base.proto.variables), len(base.proto.constraints)
    dry = DryRunScoreModel(base, prefix)
    clone = base.clone()
    begin_score_program(dry, prefix)
    begin_score_program(clone, prefix)
    sample_choices = [var for _, var in list(sorted(prepared['choices'].items()))[:5]]
    from packages.domain.cp_sat_score import ScoreModel
    for target in (dry, clone):
        q = ScoreModel(target)
        s = q.var(cp_model.LinearExpr.sum(sample_choices), 0, len(sample_choices), 'sum_test')
        r = q.ratio(s, len(sample_choices))
        prog = finish_score_program(target, {'coverage': (r, q.positive(s))}, q.any(sample_choices))
        if target is dry:
            dry_prog = prog
        else:
            clone_prog = prog
    assert dry_prog == clone_prog
    assert (len(base.proto.variables), len(base.proto.constraints)) == (before_vars, before_cons)


def test_direct_score_completion_matches_cp_sat_solver_and_preserves_determinism(small_dept):
    data, _ = copy.deepcopy(small_dept)
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared and prepared['_completion_ops'] is not None
    model = prepared['model']
    prefix_size = prepared['score_variable_start']

    # Solve coverage-only model (omitting score constraints) to get a verified prefix.
    cov_model = model.clone()
    for index in range(prepared['score_constraint_start'], prepared['score_constraint_end']):
        c = cov_model.proto.constraints[index]
        c.copy_from(type(c)())
    cov_model.minimize(cp_model.LinearExpr.sum(prepared['objectives'][0]))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.random_seed = 1
    assert solver.solve(cov_model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    prefix = list(solver.response_proto.solution)[:prefix_size]

    # Evaluate via Python completion_ops vs full CP-SAT clone.
    fast_sol = cp_sat._eval_completion_ops(model, prepared['_completion_ops'], prefix_size, prefix, lambda: None)
    assert fast_sol is not None and len(fast_sol) == len(model.proto.variables)

    ref_model = model.clone()
    ref_model.clear_objective()
    ref_model.clear_hints()
    for idx, val in enumerate(prefix):
        d = ref_model.proto.variables[idx].domain
        d.clear()
        d.extend([val, val])
    ref_solver = cp_model.CpSolver()
    ref_solver.parameters.num_workers = 1
    assert ref_solver.solve(ref_model) in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    ref_sol = list(ref_solver.response_proto.solution)
    assert fast_sol == ref_sol

    # Verify deterministic full solve produces valid 0-error proposal.
    r1 = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)
    r2 = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True)
    assert r1['status'] == r2['status'] == 'candidate_feasible'
    assert r1['validation']['error_count'] == 0
    assert [(a['shift_id'], a['participant']['person_id']) for a in r1['additions']] == [
        (a['shift_id'], a['participant']['person_id']) for a in r2['additions']
    ]


def test_direct_score_completion_falls_back_when_solver_control_hook_is_patched(small_dept, monkeypatch):
    data, _ = copy.deepcopy(small_dept)
    data['generation_options'] = {'shortlist_width': 0}
    seen_models = []
    original = SolverControl._solve_once

    def observe(self, solver, model, tier, *, extend_slice=True):
        if tier is None:
            seen_models.append(model)
        return original(self, solver, model, tier, extend_slice=extend_slice)

    monkeypatch.setattr(SolverControl, '_solve_once', observe)
    res = cp_sat.generate(data, 2, workers=1, deterministic=True)
    assert res['status'] == 'candidate_feasible'
    assert seen_models and all(isinstance(m, cp_model.CpModel) for m in seen_models)


def test_quota_fast_path_caches_person_free_scope_once_per_shift(small_dept, monkeypatch):
    data, _ = copy.deepcopy(small_dept)
    calls = 0
    real_scope = cp_sat_quotas.scope_matches_throughout

    def counted_scope(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_scope(*args, **kwargs)

    monkeypatch.setattr(cp_sat_quotas, 'scope_matches_throughout', counted_scope)
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared
    # 24 people x 21 shifts = 504 person-shift pairs; person_free quota scope should evaluate <= 21 times (once per shift).
    assert calls <= len(data['shifts']), f'Expected <= {len(data["shifts"])} scope evaluations, got {calls}'


def test_checkpoint_compact_pair_encoding_roundtrips_identically(small_dept):
    data, _ = copy.deepcopy(small_dept)
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared
    key = solver_resume.resume_key(data, options, False, False)
    state = solver_resume.prepared_state(key, prepared)
    assert isinstance(state['model'], str) and state['model'].startswith('pb:')
    fields = state['prepared']['mapping']
    assert 'pair_vars' in fields['choices']
    assert 'pair_json' in fields['participants']
    assert 'pair_set' in fields['decisions']
    encoded = solver_resume.compress_state(state)
    restored = solver_resume.restore(solver_resume.decompress_state(encoded), key)
    assert str(restored['model'].proto) == str(prepared['model'].proto)
    assert restored['decisions'] == prepared['decisions']
    assert restored['participants'] == prepared['participants']
    assert {k: v.index for k, v in restored['choices'].items()} == {k: v.index for k, v in prepared['choices'].items()}

    # Legacy text-format protobuf checkpoints still restore identically.
    legacy_state = {**state, 'model': str(prepared['model'].proto)}
    legacy_restored = solver_resume.restore(legacy_state, key)
    assert str(legacy_restored['model'].proto) == str(prepared['model'].proto)

    # Damaged foreign pb: checkpoint falls back cleanly to fresh preparation in cp_sat.generate.
    bad_resume = {'key': key, 'model': 'pb:CAA=', 'prepared': {'mapping': {}}, 'hint': [], 'has_solution': False}
    recovered = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True, resume_state=bad_resume)
    assert recovered['status'] == 'candidate_feasible' and not recovered.get('preparation_reused')


def test_record_completeness_issues_handles_midperiod_boundaries(small_dept):
    data, _ = copy.deepcopy(small_dept)
    # Introduce a mid-period eligibility expiry and an inactive cutover on two synthetic people.
    pids = sorted(data['people'].keys())
    p_end, p_inactive = pids[0], pids[1]
    shift_dates = sorted({s['start'][:10] for s in data['shifts']})
    mid_day = shift_dates[len(shift_dates) // 2]
    for row in data['eligibilities']:
        if row['person_id'] == p_end:
            row['ends_on'] = mid_day
    data['people'][p_inactive]['active'] = False
    data['people'][p_inactive]['inactive_from'] = mid_day

    # Compare deduplicated fast path (population_filter=None) against full-shift path
    # (identity population_filter forces scanning every active shift).
    fast = validation.record_completeness_issues(data, data['shifts'])
    brute = validation.record_completeness_issues(data, data['shifts'], population_filter=lambda _s, _p: True)
    assert fast == brute
    codes = {row['code'] for row in fast}
    assert 'ELIGIBILITY_ENDED' in codes
    assert 'PERSON_INACTIVE' in codes


def test_direct_coverage_shortages_matches_on_sufficient_and_shortage_cases(small_dept):
    data, _ = copy.deepcopy(small_dept)
    editable = {s['id'] for s in data['shifts']}
    assert candidate_evidence.direct_coverage_shortages(data, [], editable) == []

    # Force a capability shortage by revoking all grants for one required capability on the first shift.
    target = data['shifts'][0]
    req_caps = [c['capability_id'] for r in target['type_snapshot']['definition']['requirements']
                for c in r.get('capabilities', ())]
    if req_caps:
        cap = req_caps[0]
        for g in data['grants']:
            if g['capability_id'] == cap:
                g['revoked'] = True
        shortages = candidate_evidence.direct_coverage_shortages(data, [], editable)
        assert any(f['shift_id'] == target['id'] and f['capability_id'] == cap
                   and f['code'] == 'INSUFFICIENT_CAPABILITY_CANDIDATES' for f in shortages)
        cap_finding = next(f for f in shortages if f['shift_id'] == target['id'] and f['capability_id'] == cap)
        assert any(any(r['code'] == 'CAPABILITY_NOT_GRANTED' for r in c['exclusions'])
                   for c in cap_finding['candidates'])
        # Even when a serialized/stale `_person_rows` lacks grants, existing_record_ids still cites data['grants'].
        stale = copy.deepcopy(data)
        stale['_person_rows'] = {'memberships': {}, 'grants': {}, 'eligibilities': {},
                                 'availability': {}, 'rotations': {}, 'programme_memberships': {}, 'mentorships': {}}
        stale_shortages = candidate_evidence.direct_coverage_shortages(stale, [], editable)
        stale_cap = next(f for f in stale_shortages if f['shift_id'] == target['id'] and f['capability_id'] == cap)
        revoked_ids = {g['id'] for g in data['grants'] if g['capability_id'] == cap}
        cited_ids = {rid for c in stale_cap['candidates'] for r in c['exclusions']
                     if r['code'] == 'CAPABILITY_NOT_GRANTED' for rid in r['existing_record_ids']}
        assert revoked_ids and revoked_ids <= cited_ids


def test_workload_person_free_scope_caches_once_per_shift(small_dept, monkeypatch):
    data, _ = copy.deepcopy(small_dept)
    calls = 0
    real_wm = cp_sat_workload.workload_matches

    def counted_wm(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_wm(*args, **kwargs)

    monkeypatch.setattr(cp_sat_workload, 'workload_matches', counted_wm)
    options = GenerationOptions.model_validate(data.get('generation_options', {}))
    prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared
    # With 24 people and 21 shifts, caching person-free workload_matches per shift avoids O(P x S) blowup.
    workload_pols = sum(1 for p in data['policies']
                        if p['definition']['rule']['kind'] in ('max_hours', 'max_duties', 'max_consecutive_days',
                                                               'travel_buffer', 'max_consecutive_weekends'))
    assert calls <= max(1, workload_pols) * len(data['shifts']) * 2, (
        f'Expected O(policies x shifts) workload_matches calls, got {calls}'
    )


def test_weekends_memoization_returns_isolated_copies():
    intervals = [(aware('2026-10-02T08:00:00+02:00'), aware('2026-10-03T12:00:00+02:00'))]
    rule = {'weekend_start': 4, 'weekend_days': 2}
    d1 = weekends.presence_days(intervals, 'UTC')
    d1.clear()
    assert len(weekends.presence_days(intervals, 'UTC')) >= 2
    w1 = weekends.presence_weekends(intervals, 'UTC', rule)
    w1.clear()
    assert len(weekends.presence_weekends(intervals, 'UTC', rule)) == 1


def test_solver_control_immutable_mapping_proxy_poll_tracks_updates():
    box = [MappingProxyType({'minutes': 2, 'stop': False})]
    control = SolverControl(search_control=lambda: box[0])
    control.search_budget = 60
    control.poll()
    assert control.search_budget == 120 and not control.stopped
    # Repeated polls on the same immutable proxy remain consistent.
    control.poll()
    assert control.search_budget == 120 and not control.stopped
    # Swapping to a new immutable proxy is observed immediately.
    box[0] = MappingProxyType({'minutes': 5, 'stop': True})
    control.poll()
    assert control.search_budget == 300 and control.stopped
    # Post-init replacement of search_control / cancelled hooks must also be observed.
    late = SolverControl()
    late.search_control = lambda: {'stop': True}
    late.poll()
    assert late.stopped
    late_cancel = SolverControl()
    late_cancel.cancelled = lambda: True
    with pytest.raises(Cancelled):
        late_cancel.check()


def test_weekly_spread_and_linear_sum_preserve_integer_expressions():
    from packages.domain import cp_sat_score, cp_sat_weekly_spread

    assert cp_sat_score._linear_sum([]) == 0 and type(cp_sat_score._linear_sum([])) is int
    assert cp_sat_score._linear_sum([1, 2, 3]) == 6 and type(cp_sat_score._linear_sum([1, 2, 3])) is int
    m = cp_model.CpModel()
    load, upper = cp_sat_weekly_spread._load(m, [1, 1])
    assert (load, upper) == (2, 2) and type(load) is int
    assert len(m.proto.variables) == 0 and len(m.proto.constraints) == 0
    # Integer-only opportunity signatures must stay integers (not allocate weekly_spread_key IntVars).
    opportunities = [(1, {'s1': (('a',), 1), 's2': (('a',), 1)})]
    packed, _, _ = cp_sat_weekly_spread._signatures(m, opportunities, lambda: None)
    assert all(isinstance(v, int) for sig in packed.values() for v in sig)
    assert len(m.proto.variables) == 0


def test_binary_checkpoint_rejects_foreign_tampered_unknown_and_mismatched_payloads():
    import base64

    model = cp_model.CpModel()
    x = model.new_bool_var('x')
    model.add(x == 1)
    prepared = {'model': model, 'choices': {('s1', 'p1'): x}}
    state = solver_resume.prepared_state('k', prepared)
    assert state['model'].startswith('pb:')
    assert state['model_variables'] == 1
    assert state['model_constraints'] == 1
    assert isinstance(state['model_sha256'], str) and len(state['model_sha256']) == 64

    # Valid binary checkpoint round-trips identically (raw and gzip-compressed).
    restored = solver_resume.restore(state, 'k')
    assert restored is not None and str(restored['model'].proto) == str(model.proto)
    compressed = solver_resume.decompress_state(solver_resume.compress_state(state))
    restored_gz = solver_resume.restore(compressed, 'k')
    assert restored_gz is not None and str(restored_gz['model'].proto) == str(model.proto)

    # Mutable checkpoint overlay cannot tamper with immutable model metadata.
    overlaid = solver_resume.decompress_state({
        **solver_resume.compress_state(state),
        'checkpoint': {'key': 'k', 'model_sha256': '0' * 64, 'model_variables': 99, 'model_constraints': 99},
    })
    assert overlaid['model_sha256'] == state['model_sha256']
    assert overlaid['model_variables'] == 1 and overlaid['model_constraints'] == 1
    assert solver_resume.restore(overlaid, 'k') is not None

    # Legacy text-format checkpoint without binary metadata still restores identically.
    legacy = {'key': 'k', 'model': str(model.proto), 'prepared': state['prepared'], 'hint': [], 'has_solution': False}
    restored_legacy = solver_resume.restore(legacy, 'k')
    assert restored_legacy is not None and str(restored_legacy['model'].proto) == str(model.proto)

    # Foreign/damaged pb: bytes without metadata fall back cleanly (None).
    assert solver_resume.restore({'key': 'k', 'model': 'pb:CAA=', 'prepared': {'mapping': {}}}, 'k') is None

    # Foreign/unknown top-level protobuf field even WITH matching digest & 0/0 counts is rejected.
    foreign_raw = base64.b64decode('CAA=')
    assert solver_resume.restore({
        'key': 'k', 'model': 'pb:CAA=',
        'model_sha256': hashlib.sha256(foreign_raw).hexdigest(),
        'model_variables': 0, 'model_constraints': 0,
        'prepared': {'mapping': {}},
    }, 'k') is None

    # Appended unknown protobuf field on an otherwise valid model (even with recomputed digest) is rejected.
    valid_raw = base64.b64decode(state['model'][3:])
    with_unknown = valid_raw + foreign_raw
    assert solver_resume.restore({
        **state,
        'model': 'pb:' + base64.b64encode(with_unknown).decode('ascii'),
        'model_sha256': hashlib.sha256(with_unknown).hexdigest(),
    }, 'k') is None

    # Nested unknown protobuf field inside a variable submessage (with matching digest & counts) is rejected.
    nested_unknown = b'\x12\x02\x78\x01'
    assert solver_resume.restore({
        'key': 'k', 'model': 'pb:' + base64.b64encode(nested_unknown).decode('ascii'),
        'model_sha256': hashlib.sha256(nested_unknown).hexdigest(),
        'model_variables': 1, 'model_constraints': 0,
        'prepared': {'mapping': {}},
    }, 'k') is None

    # Corrupted base64, empty pb:, truncated bytes, wrong digest, missing metadata, and mismatched counts all return None.
    truncated = valid_raw[:-3]
    for bad in (
        {**state, 'model': 'pb:!!!not-base64!!!'},
        {**state, 'model': 'pb:'},
        {**state, 'model': 'pb:' + base64.b64encode(truncated).decode('ascii')},
        {**state, 'model': 'pb:' + base64.b64encode(truncated).decode('ascii'),
         'model_sha256': hashlib.sha256(truncated).hexdigest()},
        {**state, 'model_sha256': '0' * 64},
        {k: v for k, v in state.items() if k != 'model_sha256'},
        {k: v for k, v in state.items() if k != 'model_variables'},
        {k: v for k, v in state.items() if k != 'model_constraints'},
        {**state, 'model_variables': 2},
        {**state, 'model_constraints': 0},
        {**state, 'model_variables': True},
    ):
        assert solver_resume.restore(bad, 'k') is None, bad


def test_policy_name_amount_type_distinguishes_int_and_float():
    """Python treats 1 == 1.0 in dict keys; provenance template cache must keep their JSON and types distinct."""
    from fractions import Fraction

    pol = {
        'id': 'pol-amount', 'name': 'Monthly quota', 'revision': 1,
        'starts_on': '2026-10-01', 'ends_on': '2026-10-31',
        'template_line': {'id': 'line-1', 'line': 0, 'slot': 'max'},
        'definition': {'severity': 'mandatory', 'scope': {}, 'rule': {
            'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
        }},
    }
    for order in ((1, 1.0, Fraction(1, 1)), (1.0, 1, Fraction(1, 1))):
        fast_data, ref_data = {'_policy_name_static': {}}, {}
        names = []
        for idx, amt in enumerate(order):
            row = {'amount': amt, 'comparison': 'maximum', 'metric': 'duties',
                   'starts_on': '2026-10-01', 'ends_on': '2026-10-31', 'slot': 'max'}
            inline = solver_provenance.policy_name(pol, row=row, person_ids=[f'p{idx}'])
            assert inline == _reference_policy_name(pol, row=row, person_ids=[f'p{idx}'])
            got = solver_provenance.policy_name(pol, data=fast_data, row=row, person_ids=[f'p{idx}'])
            exp = _reference_policy_name(pol, data=ref_data, row=row, person_ids=[f'p{idx}'])
            assert got == exp
            names.append(got)
        assert len(set(names)) == 3
        assert fast_data['_solver_provenance'] == ref_data['_solver_provenance']
        amount_types = {type(entry['amount']) for entry in fast_data['_solver_provenance'].values()}
        assert amount_types == {int, float, Fraction}


@pytest.mark.parametrize('old', ['cp-sat-69', 'cp-sat-90'])
def test_current_and_earlier_compilers_refuse_each_others_checkpoints_and_proofs(small_dept, monkeypatch, old):
    """This compiler refuses an earlier one's checkpoints and feasibility proofs, and an earlier worker refuses this one's."""
    from types import SimpleNamespace
    from apps.api.services import jobs as job_services, rule_effects
    from apps.api.settings import quota_policy_limit
    from apps.worker import main as worker
    from packages.domain import feasibility, generation, input_manifest, solver_rules

    current = solver_rules.COMPILER_VERSION
    assert current != old

    data, _ = copy.deepcopy(small_dept)
    options = GenerationOptions.model_validate(data.get('generation_options', {}))

    def snap_with_toolchain(version):
        with monkeypatch.context() as mp:
            mp.setattr(solver_rules, 'COMPILER_VERSION', version)
            tc = input_manifest.digest(input_manifest.toolchain(quota_policy_limit()))
        manifest = copy.deepcopy(data['input_manifest'])
        manifest['components']['toolchain'] = tc
        return {**data, 'generation_engine': 'cp_sat', 'compiler_version': version, 'input_manifest': manifest}

    def build_for(version):
        with monkeypatch.context() as mp:
            for mod in (solver_rules, solver_resume, cp_sat, feasibility, rule_effects):
                mp.setattr(mod, 'COMPILER_VERSION', version)
            prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, False, False)
            key = solver_resume.resume_key(data, options, False, False)
            feas_key = solver_resume.resume_key(data, options, True, False)
            state = solver_resume.prepared_state(key, prepared)
            feas_prepared = cp_sat._prepare(copy.deepcopy(data), 30, 1, SolverControl(), options, True, False)
            feas_state = solver_resume.prepared_state(feas_key, feas_prepared)
            return key, state, feas_key, feas_state

    key_now, state_now, feas_key_now, feas_state_now = build_for(current)
    key_old, state_old, feas_key_old, feas_state_old = build_for(old)
    assert key_old != key_now and feas_key_old != feas_key_now

    def check_direction(running_version, foreign_version, own_key, foreign_state, own_feas_key, foreign_feas_state):
        foreign_snap = snap_with_toolchain(foreign_version)
        own_snap = snap_with_toolchain(running_version)
        with monkeypatch.context() as mp:
            for mod in (solver_rules, solver_resume, cp_sat, feasibility, rule_effects):
                mp.setattr(mod, 'COMPILER_VERSION', running_version)
            # Checkpoints (both regular and feasibility-only) are refused and fall back to fresh preparation.
            assert solver_resume.restore(foreign_state, own_key) is None
            assert solver_resume.restore(foreign_feas_state, own_feas_key) is None
            res = cp_sat.generate(copy.deepcopy(data), 2, workers=1, deterministic=True, resume_state=foreign_state)
            assert res['status'] == 'candidate_feasible'
            assert not res.get('preparation_reused')
            assert res['algorithm_version'] == running_version

            # Worker, frozen-toolchain, and generation version guards reject the foreign compiler version.
            assert job_services.frozen_toolchain_stale(foreign_snap) is True
            assert job_services.frozen_toolchain_stale(own_snap) is False
            assert worker.stale_generation_compiler(foreign_snap) is True
            assert worker.stale_generation_compiler(own_snap) is False
            assert generation.scheduler_version_stale(foreign_snap, {'algorithm_version': foreign_version}) is True
            assert generation.scheduler_version_stale(own_snap, {'algorithm_version': running_version}) is False

            # Feasibility proofs (rule-effect receipts) accept own version and refuse foreign version.
            job = SimpleNamespace(input_fingerprint='fp-1')
            bindings = [{'policy_id': 'p1', 'source_hash': 'sh-1', 'checked_hash': 'ch-1',
                         'safety_selector_currency': None, 'temporary_change': False}]
            foreign_receipt = {'compiler_version': foreign_version, 'bindings': bindings}
            own_receipt = {'compiler_version': running_version, 'bindings': bindings}
            assert rule_effects.receipt_current(job, foreign_receipt, 'fp-1', {'p1': 'sh-1'}, {'p1': 'ch-1'}) is False
            assert rule_effects.receipt_current(job, own_receipt, 'fp-1', {'p1': 'sh-1'}, {'p1': 'ch-1'}) is True

    # old -> current (new worker refusing old checkpoint & feasibility proof)
    check_direction(current, old, key_now, state_old, feas_key_now, feas_state_old)
    # current -> old (old worker refusing new checkpoint & feasibility proof)
    check_direction(old, current, key_old, state_now, feas_key_old, feas_state_now)

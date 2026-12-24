"""Dedicated tests for Option B PR 2: First-Trainee Supervision Priority (Item 3.3).

Synthetic data only.
"""
from collections import Counter
import copy
import gc
from uuid import NAMESPACE_URL, uuid5
import weakref

from ortools.sat.python import cp_model
import pytest

from packages.domain import cp_sat, solver_summary
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.score import saved_rota_score
from packages.domain.supervision_first_trainee import FIRST_TRAINEE_STAGE, prioritise_first_trainee
from packages.domain.validation import evaluate
from tests.scheduler_departments import apply
from tests.synthetic_departments import seed_synthetic
from tests.test_supervision_distribution_and_outputs import _multi_session_supervision_data


def _uid(*parts):
    return str(uuid5(NAMESPACE_URL, 'supervision-first-trainee:' + ':'.join(map(str, parts))))


def _companion_ge_two_policy(data, sup_cat, trn_cat, *, minimum=2):
    return {
        'id': _uid('companion-cover', minimum),
        'name': f'Target {minimum} trainees per supervisor',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'rule': {
                'kind': 'catalogue',
                'id': 'companion_cover',
                'catalogue_version': 2,
                'lines': [{
                    'id': _uid('companion-cover-line', minimum),
                    'who': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]},
                    'numbers': {'target': {'value': minimum, 'level': 'high'}},
                    'settings': {
                        'minimum_cover': {
                            'companion_count': 'supervisor',
                            'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [sup_cat]}]},
                        },
                    },
                }],
            },
        },
    }


def _loads_for(draft, supervisors, trainees):
    counts = Counter(
        p['supervisor_person_id']
        for p in draft['shifts'][0]['participants']
        if p['person_id'] in trainees and p.get('supervisor_person_id')
    )
    return [counts.get(sid, 0) for sid in supervisors]


def _supervision_spread(draft):
    counts = Counter(
        p['supervisor_person_id']
        for s in draft['shifts']
        for p in s['participants']
        if p.get('participation') == 'trainee' and p.get('supervisor_person_id')
    )
    if not counts:
        return 0
    return max(counts.values()) - min(counts.values())


@pytest.mark.parametrize(
    ('n_supervisors', 'n_trainees', 'minimum', 'expected_sorted'),
    [
        (4, 4, 2, [1, 1, 1, 1]),
        (3, 4, 3, [1, 1, 2]),
    ],
)
def test_companion_count_ge_2_gives_each_supervisor_first_trainee_instead_of_piling(
    h, n_supervisors, n_trainees, minimum, expected_sorted,
):
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h,
        n_supervisors=n_supervisors,
        n_trainees=n_trainees,
        sessions=1,
        trainees_per_supervisor=n_trainees,
    )
    data['policies'] = [_companion_ge_two_policy(data, h.seed['category'], trn_cat, minimum=minimum)]
    # Even with supervision_spread_tiebreak=False, companion_count >= 2 activates first-trainee priority.
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}

    result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert result['validation']['valid'] and result['validation']['error_count'] == 0
    draft = apply(copy.deepcopy(data), result)
    check = evaluate(draft)
    assert check['valid'] and check['error_count'] == 0

    loads = _loads_for(draft, supervisors, trainees)
    assert sorted(loads) == expected_sorted, loads
    assert sum(loads) == n_trainees
    assert len(draft['shifts'][0]['participants']) == n_supervisors + n_trainees

    ft_rows = [row for row in result['objectives'] if row['name'] == FIRST_TRAINEE_STAGE]
    assert len(ft_rows) == 1
    assert ft_rows[0]['value'] == 0
    assert ft_rows[0]['proven_optimal'] is True


def test_multi_supervisor_session_breaks_spread_tiebreak_tie_without_mutating_objective_names(h):
    # 4 fixed supervisors, 4 trainees; S0 already has 2 fixed trainees so both [2, 2, 0, 0] and
    # [2, 1, 1, 0] have identical max-min spread (= 2) in main's 8th tier supervision_spread_tiebreak.
    # First-trainee priority must break the tie to [2, 1, 1, 0] while keeping supervision_spread_tiebreak
    # intact and never mutating caller-visible progress objective_names.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=4, n_trainees=4, sessions=1, trainees_per_supervisor=4,
    )
    shift = data['shifts'][0]
    for tid in trainees[:2]:
        shift['participants'].append({
            'id': _uid('fixed-trainee', tid),
            'person_id': tid,
            'start': shift['start'],
            'end': shift['end'],
            'participation': 'trainee',
            'supervisor_person_id': supervisors[0],
            'overtime': False,
            'fixed': True,
        })
    data['policies'] = [{
        'id': _uid('allowed-ranks-tie'),
        'name': 'Allowed trainee rank',
        'revision': 1,
        'department_id': data['workspace']['department_id'],
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': {
            'severity': 'mandatory',
            'scope': {},
            'rule': {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat]},
        },
    }]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': True}

    updates = []
    result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True, progress=updates.append)
    assert result['status'] == 'candidate_feasible', result
    assert result['validation']['valid'] and result['validation']['error_count'] == 0

    draft = apply(copy.deepcopy(data), result)
    loads = _loads_for(draft, supervisors, trainees)
    assert loads[0] == 2
    assert sorted(loads) == [0, 1, 1, 2], loads

    # Main's 8th tier remains intact and first-trainee stage follows with exact proven value 1.
    names = [row['name'] for row in result['objectives']]
    assert 'supervision_spread_tiebreak' in names
    assert names[-1] == FIRST_TRAINEE_STAGE
    spread_row = next(row for row in result['objectives'] if row['name'] == 'supervision_spread_tiebreak')
    ft_row = result['objectives'][-1]
    # Session spread (2) + weekly spread (2) = 4 for both [2, 2, 0, 0] and [2, 1, 1, 0].
    assert spread_row['value'] == 4
    assert ft_row['value'] == 1
    assert ft_row['proven_optimal'] is True

    # Progress objective_names must never be mutated.
    searching = [u for u in updates if u['stage'] in {'finding', 'improving'} and 'objective_names' in u]
    assert searching
    seen_names = {tuple(u['objective_names']) for u in searching}
    assert len(seen_names) == 1
    assert FIRST_TRAINEE_STAGE not in next(iter(seen_names))


def test_first_trainee_priority_never_worsens_weighted_score_or_drops_trainees(h):
    # 3 fixed supervisors, 4 trainees; strong preference for S0 on T0 and T1.
    # Weighted score wants S0 to supervise T0 & T1; T2 & T3 tie across supervisors.
    # First-trainee priority must keep S0's preferred trainees (never worsening weighted score)
    # and place T2 & T3 on S1 and S2 -> [2, 1, 1] with zero dropped trainees.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=4, sessions=1, trainees_per_supervisor=4,
    )
    data['policies'] = [
        {
            'id': _uid('prefer-sup0-high'),
            'name': 'Strong preference for supervisor 0',
            'revision': 1,
            'department_id': data['workspace']['department_id'],
            'status': 'active',
            'active': True,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': {
                'severity': 'advisory',
                'strength': 'high',
                'scope': {'conditions': {'conditions': [{'field': 'person_ids', 'values': trainees[:2]}]}},
                'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]},
            },
        },
        {
            'id': _uid('allowed-ranks-pref'),
            'name': 'Allowed trainee rank',
            'revision': 1,
            'department_id': data['workspace']['department_id'],
            'status': 'active',
            'active': True,
            'starts_on': '2020-01-01',
            'ends_on': None,
            'definition': {
                'severity': 'mandatory',
                'scope': {},
                'rule': {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat]},
            },
        },
    ]
    baseline_data = copy.deepcopy(data)
    baseline_data['generation_options'] = {
        'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False,
    }
    baseline = cp_sat_generate(baseline_data, 15, workers=1, deterministic=True)
    result = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)

    assert result['status'] == baseline['status'] == 'candidate_feasible'
    assert result['validation']['valid'] and result['validation']['error_count'] == 0
    assert result['score'] >= baseline['score']
    base_weighted = next(r['value'] for r in baseline['objectives'] if r['name'] == 'weighted')
    head_weighted = next(r['value'] for r in result['objectives'] if r['name'] == 'weighted')
    assert head_weighted <= base_weighted

    draft = apply(copy.deepcopy(data), result)
    assert evaluate(draft)['valid']
    loads = _loads_for(draft, supervisors, trainees)
    assert loads == [2, 1, 1], loads
    by_trainee = {
        p['person_id']: p.get('supervisor_person_id')
        for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees
    }
    assert by_trainee[trainees[0]] == supervisors[0]
    assert by_trainee[trainees[1]] == supervisors[0]


@pytest.mark.parametrize('stop_mode', ['not_run', 'timeout_unknown', 'operator_stop'])
def test_mid_pass_stop_and_timeout_keep_exact_pre_pass_incumbent(h, monkeypatch, stop_mode):
    # Direct unit proof: piled incumbent [2, 0] with 2 supervisors and 2 trainees.
    model = cp_model.CpModel()
    c_s0 = model.new_bool_var('c_s0')
    c_s1 = model.new_bool_var('c_s1')
    c_t0 = model.new_bool_var('c_t0')
    c_t1 = model.new_bool_var('c_t1')
    p_t0_s0 = model.new_bool_var('p_t0_s0')
    p_t0_s1 = model.new_bool_var('p_t0_s1')
    p_t1_s0 = model.new_bool_var('p_t1_s0')
    p_t1_s1 = model.new_bool_var('p_t1_s1')
    model.add(p_t0_s0 + p_t0_s1 == c_t0)
    model.add(p_t1_s0 + p_t1_s1 == c_t1)
    # Pre-pass incumbent has both trainees under s0: [2, 0] -> missing_before == 1.
    incumbent = [1, 1, 1, 1, 1, 0, 1, 0]
    sessions = {'sh1': {'s0': ['t0', 't1'], 's1': ['t0', 't1']}}
    attending = {'sh1': {'s0', 's1', 't0', 't1'}}
    pairings = {
        ('sh1', 't0', 's0'): p_t0_s0, ('sh1', 't0', 's1'): p_t0_s1,
        ('sh1', 't1', 's0'): p_t1_s0, ('sh1', 't1', 's1'): p_t1_s1,
    }
    choices = {('sh1', 's0'): c_s0, ('sh1', 's1'): c_s1, ('sh1', 't0'): c_t0, ('sh1', 't1'): c_t1}

    def fake_solve(candidate):
        if stop_mode == 'not_run':
            return None
        return 'UNKNOWN', None

    new_sol, row = prioritise_first_trainee(
        sessions, attending, pairings, choices,
        model=model, solution=incumbent, protected=[],
        solve=fake_solve, may_search=stop_mode != 'not_run',
    )
    assert new_sol is None
    assert row['name'] == FIRST_TRAINEE_STAGE
    assert row['value'] == 1
    assert row['proven_optimal'] is False
    assert row['search_status'] == ('NOT_RUN' if stop_mode == 'not_run' else 'UNKNOWN')

    # End-to-end proof through cp_sat.generate: mid-pass stop/timeout keeps exact pre-pass incumbent
    # and reports truthful proven_optimal=False / weighted_status=FEASIBLE.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=4, n_trainees=4, sessions=1, trainees_per_supervisor=4,
    )
    data['policies'] = [_companion_ge_two_policy(data, h.seed['category'], trn_cat, minimum=2)]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}

    # Capture the exact pre-pass incumbent by skipping the first-trainee solve cleanly.
    orig_solve = cp_sat.SolverControl.solve
    stop_flag = {'stop': False}
    seen_ft = []

    def interrupt_first_trainee(control, solver, candidate_model, tier):
        if tier == 'first_trainee':
            seen_ft.append(tier)
            if stop_mode == 'operator_stop':
                stop_flag['stop'] = True
                control.poll()
            return cp_model.UNKNOWN
        return orig_solve(control, solver, candidate_model, tier)

    # First run with first-trainee interrupted to verify pre-pass incumbent preservation.
    monkeypatch.setattr(cp_sat.SolverControl, 'solve', interrupt_first_trainee)
    interrupted = cp_sat_generate(
        copy.deepcopy(data), 15, workers=1, deterministic=True,
        search_control=lambda: stop_flag,
    )
    assert interrupted['status'] == 'candidate_feasible', interrupted
    assert interrupted['validation']['valid'] and interrupted['validation']['error_count'] == 0
    ft_row = next(r for r in interrupted['objectives'] if r['name'] == FIRST_TRAINEE_STAGE)
    assert seen_ft == ['first_trainee'], f'Expected pre-pass piling so first_trainee runs, got {ft_row}'
    assert ft_row['value'] > 0
    assert ft_row['proven_optimal'] is False
    assert interrupted['optimality_proven'] is False
    assert interrupted['weighted_status'] == 'FEASIBLE'

    # Compare against a reference run where prioritise_first_trainee is a pure no-op:
    # assignments and pairings must match the exact pre-pass incumbent.
    from packages.domain import supervision_first_trainee as sft
    monkeypatch.setattr(cp_sat.SolverControl, 'solve', orig_solve)
    monkeypatch.setattr(sft, 'prioritise_first_trainee', lambda *args, **kwargs: (None, None))
    pre_pass = cp_sat_generate(copy.deepcopy(data), 15, workers=1, deterministic=True)
    pre_pairs = sorted(
        (a['shift_id'], a['participant']['person_id'], a['participant'].get('supervisor_person_id'))
        for a in pre_pass['additions']
    )
    int_pairs = sorted(
        (a['shift_id'], a['participant']['person_id'], a['participant'].get('supervisor_person_id'))
        for a in interrupted['additions']
    )
    assert int_pairs == pre_pairs


def test_first_trainee_pass_releases_cloned_model_before_final_check(h, monkeypatch):
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=4, n_trainees=4, sessions=1, trainees_per_supervisor=4,
    )
    data['policies'] = [_companion_ge_two_policy(data, h.seed['category'], trn_cat, minimum=2)]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}

    references, stages, seen, tiers_seen = [], [], {}, []
    orig_solve = cp_sat.SolverControl.solve
    orig_discard = cp_sat._discard_model

    def watch_solve(control, solver, model, tier):
        tiers_seen.append(tier)
        references.extend((weakref.ref(model), weakref.ref(solver)))
        return orig_solve(control, solver, model, tier)

    def watch_discard(prepared):
        references.append(weakref.ref(prepared['model']))
        references.extend(
            weakref.ref(var) for name in ('choices', 'pairings') for var in prepared[name].values()
        )
        orig_discard(prepared)

    monkeypatch.setattr(cp_sat.SolverControl, 'solve', watch_solve)
    monkeypatch.setattr(cp_sat, '_discard_model', watch_discard)

    for stage, (owner, name) in {'validating': (cp_sat, 'evaluate'), 'summarizing': (solver_summary, 'summarise')}.items():
        original = getattr(owner, name)

        def look(*args, _stage=stage, _original=original, **kwargs):
            if stages and stages[-1] == _stage and _stage not in seen:
                gc.collect()
                seen[_stage] = sum(ref() is not None for ref in references)
            return _original(*args, **kwargs)

        monkeypatch.setattr(owner, name, look)

    result = cp_sat_generate(
        copy.deepcopy(data), 15, workers=1, deterministic=True,
        progress=lambda row: stages.append(row['stage']),
        release_memory=gc.collect,
    )
    assert result['status'] == 'candidate_feasible' and result['validation']['valid']
    assert 'first_trainee' in tiers_seen, tiers_seen
    assert seen == {'validating': 0, 'summarizing': 0}, seen
    assert any(row['name'] == FIRST_TRAINEE_STAGE for row in result['objectives'])


def test_s0_deterministic_fixed_scenario_preserves_spread_and_score(h, monkeypatch):
    from packages.domain import supervision_first_trainee as sft

    department = seed_synthetic(h, 's', 'clinic', 0)
    data = department.snapshot()

    head = cp_sat_generate(copy.deepcopy(data), 3, workers=1, deterministic=True)
    assert head['status'] == 'candidate_feasible', head
    assert head['validation']['valid'] and head['validation']['error_count'] == 0

    monkeypatch.setattr(sft, 'prioritise_first_trainee', lambda *args, **kwargs: (None, None))
    base = cp_sat_generate(copy.deepcopy(data), 3, workers=1, deterministic=True)
    assert base['status'] == 'candidate_feasible', base
    assert base['validation']['valid'] and base['validation']['error_count'] == 0

    base_draft = apply(copy.deepcopy(data), base)
    head_draft = apply(copy.deepcopy(data), head)
    base_spread = _supervision_spread(base_draft)
    head_spread = _supervision_spread(head_draft)
    assert head_spread <= base_spread, (head_spread, base_spread)

    base_links = sum(
        1 for s in base_draft['shifts'] for p in s['participants']
        if p.get('participation') == 'trainee' and p.get('supervisor_person_id')
    )
    head_links = sum(
        1 for s in head_draft['shifts'] for p in s['participants']
        if p.get('participation') == 'trainee' and p.get('supervisor_person_id')
    )
    assert head_links == base_links

    scoring = data.get('generation_defaults') or data.get('generation_options') or {}
    base_score = saved_rota_score(base_draft, evaluate(base_draft, _skip_rounds=True), scoring)['score']
    head_score = saved_rota_score(head_draft, evaluate(head_draft, _skip_rounds=True), scoring)['score']
    assert head_score >= base_score, (head_score, base_score)
    assert len((head.get('summary') or {}).get('open_places') or []) == 0

"""Session-local supervision levelling; CI runs these on the supported toolchain."""

import time
from itertools import combinations
from uuid import uuid4

import pytest

from packages.contracts.schemas import CatalogueRule, SpreadEvenly
from packages.domain.supervision_levelling import levelled_finding, levelled_pairing


def test_spread_evenly_is_a_catalogue_line_with_a_configurable_gap():
    line = {'id': str(uuid4()), 'numbers': {'max': {'value': 1, 'level': 'mandatory'}},
            'settings': {'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}}}
    rule = CatalogueRule(kind='catalogue', id='spread_evenly', catalogue_version=2,
                         settings={'spread_evenly': {'holder': 'supervisors', 'within': 'session', 'mode': 'levelled'}},
                         lines=[line])
    assert rule.lines[0].numbers['max'].value == 1
    assert SpreadEvenly(kind='spread_evenly', mode='maximum_gap', maximum_gap=7).maximum_gap == 7
    assert SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=0).maximum_gap == 0
    with pytest.raises(ValueError, match='maximum gap of 1 or less'):
        SpreadEvenly(kind='spread_evenly', mode='levelled', maximum_gap=2)


@pytest.mark.parametrize('eligible', [False, True])
def test_advisory_spread_counts_only_rank_eligible_overflow(golden_case, eligible):
    from copy import deepcopy
    from packages.contracts.schemas import PolicyDefinition
    from packages.domain.validation import evaluate
    from tests.golden_checks import place, shift
    from tests.golden_safety import policy

    data, ids = deepcopy(golden_case('A-SPREAD-01', lambda data, ids, spec: (data, ids)))
    spread = policy(data, ids['spread'])
    spread['definition']['severity'] = 'advisory'
    duty = shift(data, ids['one'])
    data['shifts'], data['focus_ids'] = [duty], [duty['id']]
    rank = ids['trainee_rank'] if eligible else str(uuid4())
    data['categories'][rank] = {**data['categories'][ids['trainee_rank']], 'id': rank}
    limit = PolicyDefinition.model_validate({'severity': 'mandatory', 'scope': {}, 'rule': {
        'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 1,
        'overflow_maximum': 1, 'overflow_category_ids': [rank]}})
    data['policies'] = [spread, {**spread, 'kind': 'supervision_limit', 'id': str(uuid4()),
                                 'definition': limit.model_dump(mode='json')}]
    place(data, duty['id'], [{'person_id': ids[key], 'participation': 'supervisor'} for key in ('p0', 'p1')] +
          [{'person_id': ids[key], 'participation': 'trainee', 'supervisor_person_id': ids['p0']}
           for key in ('p2', 'p3', 'p4')])
    [warning] = [f for f in evaluate(data)['findings'] if f['code'] == 'SUPERVISION_LEVEL']
    assert warning['severity'] == 'warning'
    assert warning['detail']['reason'] == ('imbalance' if eligible else 'capacity')


def test_five_trainees_and_three_supervisors_level_to_two_two_one():
    result = levelled_pairing(['t1', 't2', 't3', 't4', 't5'], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [1, 2, 2]
    assert result['reason'] is None


def test_seven_trainees_and_three_supervisors_level_to_three_two_two():
    result = levelled_pairing([f't{i}' for i in range(7)], ['s1', 's2', 's3'])
    assert sorted(result['counts'].values()) == [2, 2, 3]
    assert result['reason'] is None


def test_allowed_rank_restrictions_are_respected_before_levelling():
    eligible = {'t1': {'s1'}, 't2': {'s1', 's2'}, 't3': {'s2', 's3'}, 't4': {'s2', 's3'}}
    result = levelled_pairing(list(eligible), ['s1', 's2', 's3'], eligible=eligible)
    assert result['reason'] is None
    assert all(result['assignment'][trainee] in supervisors for trainee, supervisors in eligible.items())
    assert max(result['counts'].values()) - min(result['counts'].values()) <= 1


def test_capacity_cap_reports_impossible_levelled_assignment():
    result = levelled_pairing([f't{i}' for i in range(5)], ['s1', 's2', 's3'],
                              capacities={'s1': 1, 's2': 1, 's3': 1})
    assert result['reason'] == 'capacity'


def test_solver_and_validator_share_the_same_levelled_result():
    trainees, supervisors = [f't{i}' for i in range(5)], ['s1', 's2', 's3']
    result = levelled_pairing(trainees, supervisors)
    assert levelled_finding(trainees, supervisors, result['assignment']) is None
    skewed = {**result['assignment'], 't1': 's1', 't2': 's1', 't3': 's1'}
    finding = levelled_finding(trainees, supervisors, skewed)
    assert finding and finding['reason'] == 'imbalance'
    strict = levelled_finding(trainees, supervisors, result['assignment'], maximum_gap=0)
    assert strict and strict['reason'] == 'unavoidable_gap'


@pytest.mark.parametrize('left,right,extra_trainee,symbolic,feasible', [
    (0, 1, None, False, True),
    (2, 0, None, False, False),
    (0, 2, False, False, False),
    (2, 0, True, False, True),
    (2, 0, False, True, False),
    (2, 0, True, True, True),
])
def test_weekly_spread_enforces_the_gap_only_for_comparable_supervisors(left, right, extra_trainee, symbolic, feasible):
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread

    model = cp_model.CpModel()
    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week'}}}
    opportunities = [(1, {'first': ((), 1), 'second': ((), 1)})]
    if extra_trainee is not None:
        active = model.new_bool_var('extra_trainee')
        model.add(active == int(extra_trainee))
        opportunities.append((active, {'first': ((), 1)}))
    first = left
    if symbolic:
        first = model.new_int_var(0, 2, 'first_load')
        model.add(first == left)
    loads = {'first': {0: first}, 'second': {0: right}}

    add_weekly_spread(model, {}, policy, (), opportunities, loads, None, None, lambda: None)
    expected = cp_model.OPTIMAL if feasible else cp_model.INFEASIBLE
    assert cp_model.CpSolver().solve(model) == expected


def _pairwise_opportunity_bound(model, opportunities, loads, gap):
    """Reference the original per-pair, per-opportunity guard."""
    pairs = {pair for _, holders in opportunities for pair in combinations(sorted(holders), 2)
             if holders[pair[0]][0] == holders[pair[1]][0]}
    for left, right in sorted(pairs):
        comparable = []
        for member, holders in opportunities:
            lhs_profile, lhs = holders.get(left, (None, 0))
            rhs_profile, rhs = holders.get(right, (None, 0))
            if lhs is rhs and lhs_profile == rhs_profile:
                continue
            delta = lhs - rhs if None in (lhs_profile, rhs_profile) or lhs_profile == rhs_profile else lhs + rhs
            if isinstance(delta, int):
                if not delta:
                    continue
                if isinstance(member, int):
                    break
                comparable.append(member.Not())
                continue
            different = model.new_bool_var('opportunity_differs')
            model.add(delta != 0).only_enforce_if(different)
            model.add(delta == 0).only_enforce_if(different.Not())
            if not isinstance(member, int):
                active_difference = model.new_bool_var('active_opportunity_differs')
                model.add_min_equality(active_difference, [member, different])
                different = active_difference
            comparable.append(different.Not())
        else:
            model.add_linear_constraint(loads[left][0] - loads[right][0], -gap, gap).only_enforce_if(comparable)


@pytest.mark.parametrize('symbolic', [False, True])
def test_packed_weekly_spread_has_the_pairwise_feasible_set(symbolic):
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread
    from packages.domain.solver_provenance import requirement

    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week', 'maximum_gap': 1}}}

    def feasible_set(packed):
        model = cp_model.CpModel()
        data = {}
        tracked = []

        def choice():
            if not symbolic:
                return 1
            term = model.new_bool_var('present')
            tracked.append(term)
            return term

        shared = {pid: ((), 1) for pid in ('a', 'b', 'c')}
        different_profile = (((), 2, 0, ()),)
        holders = {'a': ((), choice()), 'b': ((), choice()), 'c': (different_profile, choice())}
        opportunities = [(1, shared)]
        if symbolic:
            # Distinguishing opportunities must remain visible beyond the first packed key.
            for _ in range(24):
                present = model.new_bool_var('common_presence')
                model.add(present == 1)
                opportunities.append((1, {pid: ((), present) for pid in shared}))
        opportunities.extend((choice(), holders) for _ in range(3))
        opportunities.append((choice(), {'a': holders['a'], 'b': holders['b']}))
        loads = {pid: {0: model.new_int_var(0, 2, 'load')} for pid in shared}
        tracked.extend(terms[0] for terms in loads.values())
        if packed:
            add_weekly_spread(model, data, policy, ('duty',), opportunities, loads, None, None, lambda: None)
            explained = [requirement(c.name, data) for c in model.proto.constraints if c.name]
            people = {tuple(row['person_ids']) for row in explained}
            assert people == ({('a', 'b'), ('a', 'c'), ('b', 'c')} if symbolic else {('a', 'b')})
            assert all(row['session_ids'] == ['duty'] for row in explained)
        else:
            _pairwise_opportunity_bound(model, opportunities, loads, 1)

        class Solutions(cp_model.CpSolverSolutionCallback):
            def __init__(self):
                super().__init__()
                self.rows = set()

            def on_solution_callback(self):
                self.rows.add(tuple(self.value(term) for term in tracked))

        solver = cp_model.CpSolver()
        solver.parameters.enumerate_all_solutions = True
        solver.parameters.num_search_workers = 1
        solver.parameters.max_deterministic_time = 5
        solutions = Solutions()
        assert solver.solve(model, solutions) == cp_model.OPTIMAL
        return solutions.rows, len(model.proto.variables), len(model.proto.constraints)

    old, old_variables, old_constraints = feasible_set(False)
    new, new_variables, new_constraints = feasible_set(True)
    assert new == old
    if symbolic:
        assert new_variables < old_variables
        assert new_constraints < old_constraints


def test_dense_weekly_spread_model_size_is_bounded_at_department_scale():
    from ortools.sat.python import cp_model
    from packages.domain.cp_sat import add_weekly_spread

    model = cp_model.CpModel()
    policy = {'id': 'weekly', 'name': 'Weekly supervision', 'revision': 1,
              'definition': {'rule': {'kind': 'spread_evenly', 'within': 'calendar_week'}}}
    supervisors = range(100)
    weeks, sessions_per_week = 4, 133
    chunks = (sessions_per_week + 23) // 24  # Each uniform opportunity is one bit.
    weekly_additions = [0, 0]
    for _ in range(weeks):
        loads = {pid: {} for pid in supervisors}
        opportunities = []
        for duty in range(sessions_per_week):
            holders = {}
            for pid in supervisors:
                present = model.new_bool_var('supervisor_present')
                holders[pid] = ((), present)
                loads[pid][duty] = present
            opportunities.extend((model.new_bool_var('trainee_present'), holders) for _ in range(3))
        before = len(model.proto.variables), len(model.proto.constraints)
        add_weekly_spread(model, {}, policy, (), opportunities, loads, None, None, lambda: None)
        weekly_additions[0] += len(model.proto.variables) - before[0]
        weekly_additions[1] += len(model.proto.constraints) - before[1]

    assert model.validate() == ''
    pairs = len(supervisors) * (len(supervisors) - 1) // 2
    assert sum(row.name.startswith('policy:') for row in model.proto.constraints) == weeks * pairs
    linear = len(supervisors) * (sessions_per_week + chunks + 1) + sessions_per_week
    variables, constraints = weekly_additions
    assert 0 < variables <= weeks * (linear + pairs * chunks)
    assert 0 < constraints <= weeks * (linear + pairs * (2 * chunks + 1))


@pytest.mark.cpu_budget
def test_department_scale_pairing_helper_stays_bounded():
    began = time.process_time()
    for session in range(500):
        levelled_pairing([f't{session}-{i}' for i in range(5)], ['s1', 's2', 's3'])
    elapsed = time.process_time() - began
    # CI records the actual value; this generous budget catches accidental
    # rota-wide scans while remaining independent of CP-SAT search time.
    from tests.test_performance_budget import python_budget
    assert elapsed < python_budget(2)


def test_rotas_can_override_spread_settings_per_line_without_changing_supervision_modes():
    from packages.contracts.schemas import PolicyDefinition

    def policy(**line):
        return PolicyDefinition.model_validate({'rule': {'kind': 'spread_evenly', 'maximum_gap': 0},
            'listed_only': True, 'per_person': [line]})

    settings = {'holder': 'supervisors', 'within': 'calendar_week', 'mode': 'maximum_gap'}
    saved = policy(settings=settings, amount=2)
    assert saved.per_person[0].settings.chosen() == settings
    assert saved.rule.maximum_gap == 0
    for invalid in (-1, .5, 101):
        with pytest.raises(ValueError):
            policy(settings=settings, amount=invalid)
    with pytest.raises(ValueError, match='maximum gap of 1 or less'):
        policy(settings={'mode': 'levelled'}, amount=2)
    with pytest.raises(ValueError):
        policy(settings={'mode': 'capacity'})
    with pytest.raises(ValueError):
        PolicyDefinition.model_validate({'rule': {'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': 2},
            'listed_only': True, 'per_person': [{'settings': {'mode': 'levelled'}}]})


@pytest.mark.parametrize('mode', ['mandatory_spread', 'advisory_spread', 'tiebreak_only'])
def test_three_supervisors_and_two_trainees_level_to_one_one_zero_and_never_two_zero_zero(h, mode):
    from collections import Counter
    from copy import deepcopy
    from packages.domain.cp_sat import generate as cp_sat_generate
    from packages.domain.validation import evaluate
    from tests.scheduler_departments import apply
    from tests.test_supervision_distribution_and_outputs import _multi_session_supervision_data, _uid

    # Pure helper + validator check: 3 supervisors / 2 trainees -> 1/1/0, and 2/0/0 is flagged as imbalance.
    helper = levelled_pairing(['t1', 't2'], ['s1', 's2', 's3'])
    assert helper['reason'] is None
    assert sorted(helper['counts'].values()) == [0, 1, 1]
    assert levelled_finding(['t1', 't2'], ['s1', 's2', 's3'], helper['assignment']) is None
    piled = levelled_finding(['t1', 't2'], ['s1', 's2', 's3'], {'t1': 's1', 't2': 's1'})
    assert piled is not None and piled['reason'] == 'imbalance' and sorted(piled['actual'].values()) == [0, 0, 2]

    # End-to-end CP-SAT regression: 3 fixed supervisors, 2 trainees, cap=2 (so 2/0/0 would be capacity-feasible).
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=2, sessions=1, trainees_per_supervisor=2,
    )
    if mode == 'mandatory_spread':
        data['policies'] = [{
            'id': _uid('mandatory-spread-3s-2t'), 'name': 'Mandatory session spread', 'revision': 1,
            'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {
                'severity': 'mandatory',
                'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
                'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
                         'mode': 'levelled', 'maximum_gap': 1},
            },
        }]
        data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}
    elif mode == 'advisory_spread':
        data['policies'] = [
            {
                'id': _uid('advisory-spread-3s-2t'), 'name': 'Advisory session spread', 'revision': 1,
                'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
                'starts_on': '2020-01-01', 'ends_on': None,
                'definition': {
                    'severity': 'advisory', 'strength': 'high',
                    'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
                    'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
                             'mode': 'levelled', 'maximum_gap': 1},
                },
            },
            {
                'id': _uid('opposing-pref-3s-2t'), 'name': 'Opposing preference for first supervisor', 'revision': 1,
                'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
                'starts_on': '2020-01-01', 'ends_on': None,
                'definition': {
                    'severity': 'advisory', 'strength': 'low',
                    'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
                    'rule': {'kind': 'allocation_preference', 'priority': 10, 'supervisor_ids': [supervisors[0]]},
                },
            },
        ]
        data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': False}
    else:
        # Explicit pairing model without spread_evenly rule: default tie-breaker still levels to 1/1/0.
        data['policies'] = [{
            'id': _uid('allowed-ranks-3s-2t'), 'name': 'Allowed trainee rank', 'revision': 1,
            'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {
                'severity': 'mandatory', 'scope': {},
                'rule': {'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat]},
            },
        }]
        data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0, 'supervision_spread_tiebreak': True}

    frozen = deepcopy(data)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert data == frozen
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    assert not any(f['code'] == 'SUPERVISION_LEVEL' for f in check['findings'])
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees)
    assert sorted(loads.get(s, 0) for s in supervisors) == [0, 1, 1]


def test_missing_and_absent_supervisor_triggers_levelling_and_gap_handling(h):
    from collections import Counter
    from copy import deepcopy
    from packages.domain.cp_sat import generate as cp_sat_generate
    from packages.domain.validation import evaluate
    from tests.scheduler_departments import apply
    from tests.test_supervision_distribution_and_outputs import _multi_session_supervision_data, _uid

    # Pure helper triggers: missing supervisors and unpaired trainees.
    assert levelled_pairing(['t1', 't2'], [])['reason'] == 'no_eligible_supervisor'
    unpaired = levelled_finding(['t1', 't2'], ['s1', 's2'], {'t1': 's1'}, mandatory=True)
    assert unpaired is not None and unpaired['reason'] == 'unpaired' and unpaired['missing'] == 1

    # Case 1: 1 of 3 supervisors is absent (on approved leave); the 2 present supervisors level to 1/1.
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=2, sessions=1, trainees_per_supervisor=2, fixed_supervisors=False,
    )
    absent = supervisors[0]
    present = supervisors[1:]
    shift = data['shifts'][0]
    shift['participants'] = [p for p in shift['participants'] if p['person_id'] != absent]
    for p in shift['participants']:
        p['fixed'] = True
    shift['type_snapshot']['definition']['requirements'][0].update(minimum=4, maximum=4)
    data['availability'] = [{
        'id': _uid('absent-sup-leave'), 'person_id': absent, 'kind': 'approved_leave',
        'start': shift['start'], 'end': shift['end'],
    }]
    data['policies'] = [{
        'id': _uid('spread-absent-sup'), 'name': 'Mandatory session spread', 'revision': 1,
        'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {
            'severity': 'mandatory',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
                     'mode': 'levelled', 'maximum_gap': 1},
        },
    }]
    frozen = deepcopy(data)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert data == frozen
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['valid']
    scheduled_ids = {p['person_id'] for p in draft['shifts'][0]['participants']}
    assert absent not in scheduled_ids
    loads = Counter(p['supervisor_person_id'] for p in draft['shifts'][0]['participants'] if p['person_id'] in trainees)
    assert loads == dict.fromkeys(present, 1)

    # Case 2: all supervisors absent/unqualified -> validator reports SUPERVISION_GAP, CP-SAT is infeasible.
    no_sup = deepcopy(data)
    no_sup['shifts'][0]['participants'] = [
        {'id': _uid('unsupervised-trn', tid), 'person_id': tid, 'start': shift['start'], 'end': shift['end'],
         'participation': 'trainee', 'overtime': False, 'fixed': True}
        for tid in trainees
    ]
    no_sup['shifts'][0]['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
    no_sup['availability'] = [
        {'id': _uid('leave-all', sid), 'person_id': sid, 'kind': 'approved_leave',
         'start': shift['start'], 'end': shift['end']}
        for sid in supervisors
    ]
    assert 'SUPERVISION_GAP' in {f['code'] for f in evaluate(no_sup)['findings']}
    infeasible = cp_sat_generate(no_sup, 15, workers=1, deterministic=True, feasibility_only=True)
    assert (infeasible['status'], infeasible['solver_status']) == ('requirements_conflict', 'INFEASIBLE')


def test_named_and_locked_supervision_work_preserved_while_levelling_remaining(h):
    from collections import Counter
    from copy import deepcopy
    from packages.domain.cp_sat import generate as cp_sat_generate
    from packages.domain.validation import evaluate
    from tests.scheduler_departments import apply
    from tests.test_supervision_distribution_and_outputs import _multi_session_supervision_data, _uid

    # 2 sessions: session 0 is locked with a named 2/0/0 pairing (must stay untouched);
    # session 1 is editable with 1 fixed named pairing on supervisors[0] and 1 open trainee slot
    # that must level to 1/1/0 (never piling onto supervisors[0]).
    data, supervisors, trainees, trn_cat = _multi_session_supervision_data(
        h, n_supervisors=3, n_trainees=2, sessions=2, trainees_per_supervisor=2, fixed_supervisors=True,
    )
    locked_shift, editable_shift = data['shifts']
    locked_shift['locked'] = True
    for tid in trainees:
        locked_shift['participants'].append({
            'id': _uid('locked-trn', tid), 'person_id': tid, 'start': locked_shift['start'], 'end': locked_shift['end'],
            'participation': 'trainee', 'supervisor_person_id': supervisors[0], 'overtime': False, 'fixed': True,
        })
    editable_shift['participants'].append({
        'id': _uid('fixed-named-trn', trainees[0]), 'person_id': trainees[0],
        'start': editable_shift['start'], 'end': editable_shift['end'],
        'participation': 'trainee', 'supervisor_person_id': supervisors[0], 'overtime': False, 'fixed': True,
    })
    data['policies'] = [{
        'id': _uid('advisory-spread-locked'), 'name': 'Advisory session spread', 'revision': 1,
        'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
        'starts_on': '2020-01-01', 'ends_on': None,
        'definition': {
            'severity': 'advisory', 'strength': 'high',
            'scope': {'conditions': {'conditions': [{'field': 'category_ids', 'values': [trn_cat]}]}},
            'rule': {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session',
                     'mode': 'levelled', 'maximum_gap': 1},
        },
    }]
    data['generation_options'] = {'mode': 'fill_gaps', 'shortlist_width': 0}

    frozen = deepcopy(data)
    result = cp_sat_generate(data, 15, workers=1, deterministic=True)
    assert data == frozen
    assert result['status'] == 'candidate_feasible', result
    assert not any(r['shift_id'] == locked_shift['id'] for r in result['removals'])
    assert not any(a['shift_id'] == locked_shift['id'] for a in result['additions'])

    draft = apply(data, result)
    # Locked session keeps its exact named pairings untouched.
    draft_locked = next(s for s in draft['shifts'] if s['id'] == locked_shift['id'])
    assert draft_locked['participants'] == locked_shift['participants']
    # Editable session keeps the fixed named pairing on supervisors[0] and levels the second trainee to 1/1/0.
    draft_editable = next(s for s in draft['shifts'] if s['id'] == editable_shift['id'])
    by_trainee = {p['person_id']: p['supervisor_person_id']
                  for p in draft_editable['participants'] if p['person_id'] in trainees}
    assert by_trainee[trainees[0]] == supervisors[0]
    assert by_trainee[trainees[1]] in set(supervisors[1:])
    editable_loads = Counter(by_trainee.values())
    assert sorted(editable_loads.get(s, 0) for s in supervisors) == [0, 1, 1]

    # Validator still reports advisory SUPERVISION_LEVEL on the locked 2/0/0 session, not on the levelled editable one.
    level_findings = [f for f in evaluate(draft)['findings'] if f['code'] == 'SUPERVISION_LEVEL']
    assert [f['shift_id'] for f in level_findings] == [locked_shift['id']]
    assert level_findings[0]['severity'] == 'warning'


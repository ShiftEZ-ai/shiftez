"""A ranked fair turns rule changes only WHO fills a place (issue 3851).

Against the same rota without the rule it keeps how many people each duty has, which duties have them and how the
trainees are divided between the supervisors. The named cases came from an independent review; the seeded comparison
solves many small rotas with and without the rule.
"""
from collections import Counter
from copy import deepcopy
from random import Random
from uuid import UUID, uuid4

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate
from packages.domain.ranked_turns import ranked_goals
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import (assert_apply_parity, away, every_partner, links, named,  # noqa: F401
                                            ranked_rule, supervising, supervision, three_duties)
from tests.test_ranked_turns_volume import policy, requires

SPREAD = {'kind': 'spread_evenly', 'holder': 'supervisors', 'within': 'session', 'mode': 'levelled', 'maximum_gap': 1}
CONTINUITY = {'kind': 'supervision_continuity', 'minimum_pairings': 2, 'period_days': 7, 'same_supervisor': True,
              'chain_rotations': True, 'supervisor_conditions': None}


def solved(data, policies):
    data = {**deepcopy(data), 'policies': policies}
    result = generate(data, 10, deterministic=True)
    return data, result


def division(draft):
    """People on each duty, and trainees of each supervisor on each duty."""
    return ({s['id']: len(s['participants']) for s in draft['shifts']},
            Counter((s['id'], p['supervisor_person_id']) for s in draft['shifts'] for p in s['participants']
                    if p.get('supervisor_person_id')))


def compared(data, others, ranked):
    """The rota without and with the ranked line; both feasible, the second proven by the run and by a fresh check."""
    plain, before = solved(data, others)
    alone = feasible(plain, before)
    ruled, after = solved(data, [*others, *ranked])
    draft = feasible(ruled, after)
    assert_apply_parity(after, draft)
    return alone, draft


def duties(supervision, count, trainees=4, places=None):  # noqa: F811
    """`count` duties with supervisors X and Y seated; `places` required trainee places each, or optional ones."""
    data, x, pool = three_duties(supervision, trainees)
    y = supervision[1]['p1']
    data['people'][y] = deepcopy(supervision[0]['people'][y])
    data['shifts'] = data['shifts'][:count]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    requires(data, 2 + (places or 0), 2 + places if places else None)
    for duty in data['shifts']:
        place(data, duty['id'], [supervising(x), supervising(y)])
    return data, x, y, pool


def stored(supervision, name):  # noqa: F811
    return deepcopy(next(p for p in supervision[0]['policies'] if name in p['name']))


def first_places(supervision, level='medium'):  # noqa: F811
    row = stored(supervision, 'Allocation order')
    [line] = row['definition']['rule']['lines']
    line.update(numbers={'session_priority': {'value': 20, 'level': level}}, who=None,
                settings={'allocation_preference': {'first_trainee_places': True}})
    return row


def rebalance(data):
    data['generation_options'] = {**(data.get('generation_options') or {}), 'mode': 'rebalance'}


def busy_on(data, person, duty):
    day = duty['start'][:10]
    away(data, person, day, day[:8] + '%02d' % (int(day[8:]) + 1))


@pytest.mark.parametrize('spread', [False, True], ids=['tie-break only', 'advisory spread'])
def test_a_rule_on_one_supervisor_never_sends_their_trainees_to_another(supervision, spread):  # noqa: F811
    data, x, y, (a, b, c, d) = duties(supervision, 3, places=2)
    others = [policy(data, SPREAD)] if spread else []
    alone, draft = compared(data, others, [ranked_rule(data, x, [[a, b], [c], [d]])])
    assert [len(links(alone, s)) for s in (x, y)] == [len(links(draft, s)) for s in (x, y)] == [3, 3]
    assert set(links(draft, x)) <= {a, b}


def test_a_ranked_line_keeps_the_weighted_first_trainee_places(supervision):  # noqa: F811
    data, x, y, (a, b, c, d) = duties(supervision, 2)
    alone, draft = compared(data, [first_places(supervision)], [ranked_rule(data, x, [[a, b], [c], [d]])])
    assert division(alone) == division(draft) and sum(division(draft)[1].values()) == 4
    assert set(links(draft, x)) == {a, b}


def two_clinics(supervision):  # noqa: F811
    """X alone on two duties: the first at the stored clinic, the second at another one. No trainee is required."""
    data, x, pool = three_duties(supervision)
    requires(data, 1, None)
    data['shifts'] = data['shifts'][:2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    first, second = data['shifts']
    [service] = first['service_ids']
    other = {**deepcopy(data['services'][service]), 'id': str(uuid4()), 'name': 'Synthetic other clinic'}
    data['services'][other['id']] = other
    data['eligibilities'].extend([{**row, 'id': str(uuid4()), 'service_id': other['id']}
                                  for row in list(data['eligibilities']) if row['service_id'] == service])
    second['service_ids'] = [other['id']]
    return data, x, pool, service


def clinic_rule(data, supervisor, service, tiers):
    return ranked_rule(data, supervisor, tiers, metric='duties', service_ids=[service], pairing='present', partners=None)


def test_a_ranked_clinic_is_never_starved_for_an_unranked_one(supervision):  # noqa: F811
    """C must have one duty and prefers the ranked clinic. The rule may not move that place to the other clinic."""
    from tests.test_weekly_rounds import mandatory
    data, x, (a, b, c, d), service = two_clinics(supervision)
    first, second = data['shifts']
    data['policies'] = []
    mandatory(data, supervision, c, {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
              'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']})
    prefer = policy(data, {'kind': 'allocation_preference', 'priority': 9}, conditions={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': [service]}]})
    alone, draft = compared(data, [*data['policies'], prefer], [clinic_rule(data, x, service, [[a, b], [c], [d]])])
    assert division(alone) == division(draft)
    people, _ = division(draft)
    assert people[first['id']] > 1 and people[second['id']] == 1


def test_a_rebalance_adds_no_place_and_relinks_nobody(supervision):  # noqa: F811
    """One saved trainee, C with X on the first day. A, in the first tier, is free only on the second."""
    data, x, y, (a, b, c, d) = duties(supervision, 2)
    first, second = data['shifts']
    place(data, first['id'], [supervising(x), supervising(y), {'person_id': c, 'supervisor_person_id': x}])
    busy_on(data, a, first)
    rebalance(data)
    alone, draft = compared(data, [], [ranked_rule(data, x, [[a], [c]])])
    assert division(alone) == division(draft) == ({first['id']: 3, second['id']: 2}, Counter({(first['id'], x): 1}))
    assert links(draft, x) == [c]


def test_a_saved_optional_place_stays_on_its_duty_in_the_run_and_in_the_check(supervision):  # noqa: F811
    data, x, (a, b, c, d) = three_duties(supervision)
    requires(data, 1, None)
    data['shifts'] = data['shifts'][:2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    first, second = data['shifts']
    place(data, first['id'], [supervising(x), {'person_id': c, 'supervisor_person_id': x}])
    busy_on(data, a, first)
    rebalance(data)
    ranked = ranked_rule(data, x, [[a], [c]])
    alone, draft = compared(data, [], [ranked])
    assert division(alone) == division(draft) and division(draft)[1] == {(first['id'], x): 1}
    # The check agrees with the run: A on the other duty is another place, not a better order for this one.
    data['policies'] = [ranked]
    assert evaluate(data)['ranked_turns']['decision'] == 'proven'
    data['availability'] = []  # control: once A can take this very place, C's turn is avoidable
    assert evaluate(data)['ranked_turns']['decision'] == 'avoidable'


@pytest.mark.parametrize('continuity,prefer', [('low', 'high'), ('high', 'low')])
def test_advisory_continuity_never_decides_how_links_are_divided_before_the_order(supervision, continuity,  # noqa: F811
                                                                                  prefer):
    """Without the rule each supervisor has one trainee: a named preference outweighs meeting one supervisor twice.
    Continuity for people the order then replaces must not give both places to one supervisor."""
    data, x, y, pool = duties(supervision, 2, places=1)
    a, b, c, d = pool
    again = policy(data, CONTINUITY, conditions=named(pool))
    again['definition']['strength'] = continuity
    preferences = [stored(supervision, name) for name in ('first pairing preference', 'second pairing preference')]
    for row in preferences:
        row['definition'].update(strength=prefer)
        row['definition']['scope']['person_ids'] = pool
    alone, draft = compared(data, [again, *preferences], [every_partner(data, [x, y], [[a, b], [c, d]])])
    assert [len(links(alone, s)) for s in (x, y)] == [len(links(draft, s)) for s in (x, y)] == [1, 1]
    assert {*links(draft, x), *links(draft, y)} == {a, b}


def test_a_supervisor_the_line_itself_ranks_can_be_replaced_with_their_trainees(supervision):  # noqa: F811
    """A service group line may rank the supervisors. Who supervises is then who fills the place, so holding each
    supervisor's own links would forbid the order it exists for; the duty keeps its one trainee."""
    data, x, (a, b, c, d) = three_duties(supervision)
    y = supervision[1]['p1']
    data['people'][y] = deepcopy(supervision[0]['people'][y])
    duty = data['shifts'][0]
    data['shifts'], data['focus_ids'] = [duty], [duty['id']]
    place(data, duty['id'], [{'person_id': y, 'participation': 'supervisor'},
                             {'person_id': a, 'supervisor_person_id': y, 'fixed': False}])
    rebalance(data)
    [service] = duty['service_ids']
    data['policies'] = [clinic_rule(data, x, service, [[x], [y]])]
    data['policies'][0]['definition']['scope'] = {'conditions': named([x, y])}
    assert evaluate(data)['ranked_turns']['decision'] == 'avoidable'
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert division(draft) == ({duty['id']: 2}, Counter({(duty['id'], x): 1}))
    assert_apply_parity(result, draft)


def case(seed, supervision, salt=0):  # noqa: F811
    """One small rota: (data with the other rules, their name, the ranked line). The same seed gives the same ids too:
    the scheduler orders people by id, so random ones would make every run another case."""
    from unittest.mock import patch
    ids = Random(f'ids:{seed}:{salt}')
    with patch.multiple('tests.test_ranked_turns_solver', uuid4=(same := lambda: UUID(int=ids.getrandbits(128), version=4))), \
            patch('tests.test_weekly_rounds.uuid4', same), patch('tests.golden_checks.uuid4', same, create=True), \
            patch(f'{__name__}.uuid4', same):
        return _case(Random(seed), supervision)


def _case(pick, supervision):  # noqa: F811
    from tests.test_weekly_rounds import mandatory
    count, places = pick.choice([2, 2, 3]), pick.choice([None, 1, 2, 2])
    data, x, y, pool = duties(supervision, count, places=places)
    a, b, c, d = pool
    supervisors, cap = [x, y], pick.choice([1, 2, 4])
    requires(data, 2 + (places or 0), 2 + places if places else None, cap=max(cap, places or 1))
    if places and pick.random() < .25:  # a required place and an optional one beside it
        requires(data, 2 + places, 3 + places, cap=4)
    first, *_, last = data['shifts']
    clinic = None
    if pick.random() < .3:  # an unranked clinic beside the ranked one
        [clinic] = first['service_ids']
        other = {**deepcopy(data['services'][clinic]), 'id': str(uuid4()), 'name': 'Synthetic other clinic'}
        data['services'][other['id']] = other
        data['eligibilities'].extend([{**row, 'id': str(uuid4()), 'service_id': other['id']}
                                      for row in list(data['eligibilities']) if row['service_id'] == clinic])
        last['service_ids'] = [other['id']]
    if pick.random() < .6:  # saved links, some fixed
        for duty in data['shifts']:
            chosen = pick.sample(pool, pick.randint(0, min(places or 1, 2)))
            place(data, duty['id'], [supervising(x), supervising(y), *(
                {'person_id': person, 'supervisor_person_id': supervisors[n % 2], 'fixed': pick.random() < .3}
                for n, person in enumerate(chosen))])
    if pick.random() < .4:
        person = pick.choice(pool)
        duty = pick.choice(data['shifts'])
        if person not in {p['person_id'] for p in duty['participants']}:
            busy_on(data, person, duty)
    data['generation_options'] = {**(data.get('generation_options') or {}),
                                  'mode': pick.choice(['fill_gaps', 'rebalance'])}
    data['policies'] = []
    if pick.random() < .25:
        mandatory(data, supervision, pick.choice(pool), {
            'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
            'starts_on': data['workspace']['starts_on'], 'ends_on': data['workspace']['ends_on']})
    extra = pick.choice(['none', 'first places', 'ordered first places', 'weekly', 'spread', 'mandatory spread',
                         'continuity', 'preferences', 'alternation', 'department order'])
    if extra == 'first places':
        data['policies'].append(first_places(supervision))
    elif extra == 'ordered first places':
        data['policies'].append(first_places(supervision, level='mandatory'))
    elif extra == 'weekly':
        row = stored(supervision, 'Allocation order')
        [line] = row['definition']['rule']['lines']
        line['numbers']['session_priority']['level'] = 'mandatory'
        line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
        if pick.random() < .5:  # a second group that shares some of the first one's people
            row['definition']['rule']['lines'].append({
                **deepcopy(line), 'id': str(uuid4()), 'who': named(pick.sample(pool, 2)),
                'settings': {'allocation_preference': {'strict_weekly_group': 2}}})
        data['policies'].append(row)
    elif 'spread' in extra:
        data['policies'].append(policy(data, SPREAD, severity='mandatory' if 'mandatory' in extra else 'advisory'))
    elif extra == 'continuity':
        data['policies'].append(policy(data, CONTINUITY, conditions=named(pick.sample(pool, 2))))
    elif extra == 'preferences':
        for name in ('first pairing preference', 'second pairing preference'):
            row = stored(supervision, name)
            row['definition']['scope']['person_ids'] = pick.sample(pool, 3)
            data['policies'].append(row)
    elif extra == 'alternation':
        data['policies'].append(policy(data, {
            'kind': 'duty_alternation', 'alternation_unit': 'day', 'sequence_starts_on': None, 'tolerance_percent': 0,
            'tolerance_units': None, 'lead_only': False, 'priority_groups': []}, conditions=named(pool)))
    elif extra == 'department order':
        row = stored(supervision, 'Allocation order')
        [line] = row['definition']['rule']['lines']
        lines = [{**deepcopy(line), 'id': str(uuid4()), 'who': named([person]), 'numbers': {
            'session_priority': {'value': rank, 'level': 'mandatory'}},
            'settings': {'allocation_preference': {'order_scope': 'department'}}}
            for person, rank in zip(pick.sample(pool, 2), (40, 20))]
        row['definition']['rule']['lines'] = lines
        data['policies'].append(row)
    order = pick.sample(pool, 4)
    tiers = pick.choice([[order[:2], order[2:]], [order[:1], order[1:3], order[3:]], [order], [order[:2]]])
    if clinic and pick.random() < .6:
        ranked = clinic_rule(data, x, clinic, tiers)
    elif pick.random() < .7:
        ranked = ranked_rule(data, x, tiers)
    else:
        ranked = every_partner(data, supervisors, tiers)
    return data, extra, ranked


def saved_places(data, *, fixed_only):
    return {(s['id'], p['person_id'], p['supervisor_person_id'] if fixed_only else None)
            for s in data['shifts'] for p in s['participants']
            if p.get('supervisor_person_id') and (p.get('fixed') or not fixed_only)}


CASES = 120
BATCH = 10


@pytest.mark.parametrize('start', range(0, CASES, BATCH))
def test_the_same_rota_with_and_without_the_rule_differs_only_in_who(supervision, start):  # noqa: F811
    """Equal people on every duty, equal trainees of every supervisor on every duty, equal required cover, no moved
    place. No difference is allowed: even among equally good rotas the ranked run starts from the unranked one."""
    ran = Counter()
    for seed in range(start, start + BATCH):
        data, extra, ranked = case(seed, supervision)
        others = data['policies']
        plain, before = solved(data, others)
        ruled, after = solved(data, [*others, ranked])
        label = seed, extra, data['generation_options']['mode'], before['status'], after['status']
        if before['status'] != 'candidate_feasible':
            # No rota without the rule: the ranked line may not invent one.
            assert after['status'] == before['status'], label
            ran['no rota'] += 1
            continue
        assert after['status'] == 'candidate_feasible' and after['weighted_status'] == 'OPTIMAL', label
        alone, draft = apply(plain, before), apply(ruled, after)
        cover = [next(row['value'] for row in result['objectives'] if row['name'] == 'coverage')
                 for result in (before, after)]
        assert cover[0] == cover[1], label
        assert division(alone) == division(draft), label
        ran['equal'] += 1
        ran['other people'] += [s['participants'] for s in alone['shifts']] != [s['participants'] for s in draft['shifts']]
        assert saved_places(data, fixed_only=True) <= saved_places(draft, fixed_only=True), label
        if data['generation_options']['mode'] == 'fill_gaps':
            assert saved_places(data, fixed_only=False) <= saved_places(draft, fixed_only=False), label
        if ranked_goals(ruled) and after['validation'].get('ranked_turns'):
            run, check = after['validation']['ranked_turns'], evaluate(draft)['ranked_turns']
            assert run['decision'] in ('proven', 'not_applicable'), (label, run['decision'], run['reason'])
            if data['generation_options']['mode'] == 'rebalance':  # a check may move whatever a rebalance may
                assert check['decision'] == run['decision'], (label, check['decision'], check['reason'])
    print('ranked comparison', start, dict(ran))
    assert ran['equal'] >= BATCH // 2, ran


@pytest.mark.parametrize('start', range(0, 60, 10))
def test_the_places_are_settled_on_exactly_the_model_without_the_rule(supervision, monkeypatch, start):  # noqa: F811
    """Every search before the places are held is the search of the rota without the rule, model for model, so not even
    a tie can fall differently because the rule exists."""
    from packages.domain.solver_control import SolverControl
    solve, ran = SolverControl.solve, 0
    for seed in range(start, start + 10):
        data, _, ranked = case(seed, supervision)
        seen = {}
        for rules in ('plain', 'ranked'):
            models = seen[rules] = []

            def observe(control, solver, model, tier):
                name = control.context['objective_names'][tier] if isinstance(tier, int) else None
                if name:
                    models.append((name, str(model.proto)))
                return solve(control, solver, model, tier)
            monkeypatch.setattr(SolverControl, 'solve', observe)
            _, result = solved(data, [*data['policies'], *([ranked] if rules == 'ranked' else [])])
        if not any(row['name'].startswith('ranked_') for row in result.get('objectives', ())):
            continue  # no choice could change the order
        ran += 1
        before = [(name.removeprefix('turn_volume:'), model) for name, model in seen['ranked'][:len(seen['plain'])]]
        assert [name for name, _ in before] == [name for name, _ in seen['plain']], seed
        # Bounds carry their stage's number, which is the only text that may differ.
        assert before == seen['plain'], seed
    assert ran >= 5


def test_the_order_still_runs_when_the_settled_rota_is_not_proven_best(supervision, monkeypatch):  # noqa: F811
    """Large departments rarely prove their schedule score. The settled places are then those of the best rota found:
    the order is proven for them, and the run as a whole is reported as FEASIBLE, never OPTIMAL."""
    from packages.domain.solver_control import SolverControl
    data, x, y, (a, b, c, d) = duties(supervision, 3, places=2)
    solve = SolverControl.solve

    def unproven(control, solver, model, tier):
        status = solve(control, solver, model, tier)
        name = control.context['objective_names'][tier] if isinstance(tier, int) else ''
        return cp_model.FEASIBLE if name == 'turn_volume:weighted' and status == cp_model.OPTIMAL else status
    monkeypatch.setattr(SolverControl, 'solve', unproven)
    ruled, result = solved(data, [policy(data, SPREAD), ranked_rule(data, x, [[a, b], [c], [d]])])
    draft = feasible(ruled, result)
    assert result['weighted_status'] == 'FEASIBLE' and set(links(draft, x)) <= {a, b}
    assert_apply_parity(result, draft)


def test_a_restored_run_keeps_the_same_places_and_order(supervision):  # noqa: F811
    """A run saved before or after its first solution resumes from plain data with the same division and proof."""
    from packages.domain.solver_resume import compress_state
    data, x, y, (a, b, c, d) = duties(supervision, 3, places=2)
    data['policies'] = [ranked_rule(data, x, [[a, b], [c], [d]])]
    states = []
    first = feasible(data, generate(data, 10, deterministic=True, checkpoint=lambda state: states.append(deepcopy(state))))
    assert states
    for state in (states[0], states[-1]):
        result = generate(data, 10, deterministic=True, resume_state=compress_state(state))
        draft = feasible(data, result)
        assert division(draft) == division(first) and set(links(draft, x)) <= {a, b}
        assert_apply_parity(result, draft)


def test_the_check_holds_each_weekly_pool_as_the_scheduler_does(supervision):  # noqa: F811
    """Two strict weekly groups and one place: C counts in the first, A in both. How much of each group's work a week
    has is settled before the order, so C's place stays C's: A would add work to the second group. The check once
    held only the total over all groups and called that a better order, which the scheduler could never give."""
    data, x, (a, b, c, d) = three_duties(supervision)
    data['shifts'] = data['shifts'][:1]
    data['focus_ids'] = [data['shifts'][0]['id']]
    weekly = stored(supervision, 'Allocation order')
    [line] = weekly['definition']['rule']['lines']
    weekly['definition']['rule']['lines'] = [
        {**deepcopy(line), 'id': str(uuid4()), 'who': named(people),
         'numbers': {'session_priority': {'value': 20, 'level': 'mandatory'}},
         'settings': {'allocation_preference': {'strict_weekly_group': group}}} for group, people in ((1, [c, a]), (2, [a]))]
    ruled, result = solved(data, [weekly, ranked_rule(data, x, [[a], [c]])])
    assert_apply_parity(result, feasible(ruled, result))
    for person in (a, c):
        place(ruled, data['focus_ids'][0], [supervising(x), {'person_id': person, 'supervisor_person_id': x}])
        report = evaluate(ruled)['ranked_turns']
        assert (report['decision'], report['reason']) == ('proven', 'OPTIMAL'), person

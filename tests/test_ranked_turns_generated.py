"""Ranked fair turns against generated rotas and the cases a second independent review found (issue 3851).

The scheduler searches the order and the check proves it on two models. Whatever one accepts the other must accept, and
neither may miss a better legal order. `ranked_turn_cases` holds the generator and a search over every legal roster.
"""
from collections import Counter
from copy import deepcopy
from random import Random
from uuid import uuid4

import pytest

from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate
from tests.golden_checks import feasible, place
from tests.ranked_turn_brute_force import better_roster
from tests.ranked_turn_cases import (UNLINKED, assert_same_rosters, case, checked, compare, kinds, links_of,
                                      order_models, order_value, renamed, settled_links, solved)
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import (assert_apply_parity, every_partner, links, named, ranked_rule,  # noqa: F401
                                            supervising, supervision, three_duties)

PLAIN_SEAT = {'participation': 'supervisor', 'fixed': False}


def one_duty(supervision, supervisors, trainees, people, *, required=True, cap=4, mode='rebalance'):  # noqa: F811
    """One duty needing exactly `people` people; ids run X, Y, Z, ... then the trainees, in id order."""
    data, x, pool = three_duties(supervision, trainees)
    data['shifts'] = data['shifts'][:1]
    data['focus_ids'] = [data['shifts'][0]['id']]
    seats = [x]
    for _ in range(supervisors - 1):
        pid = str(uuid4())
        seats.append(pid)
        data['people'][pid] = {**deepcopy(data['people'][x]), 'id': pid}
        for table in ('memberships', 'eligibilities', 'grants'):
            data[table].extend([{**r, 'id': str(uuid4()), 'person_id': pid} for r in data[table] if r['person_id'] == x])
    for definition in [data['types'][data['shifts'][0]['assignment_type_id']]['definition'],
                       data['shifts'][0]['type_snapshot']['definition']]:
        definition['requirements'][0].update(minimum=people, maximum=people)
        definition['supervision'].update(trainees_per_supervisor=cap, require_pairing=required)
    data['generation_options'] = {**data['generation_options'], 'mode': mode}
    data['policies'] = []
    return data, data['shifts'][0], seats, pool


def group_rule(data, scope, tiers):
    [service] = data['shifts'][0]['service_ids']
    row = ranked_rule(data, 'x', tiers, metric='duties', service_ids=[service], pairing='present', partners=None)
    row['definition']['scope'] = {'conditions': named(scope)}
    return row


def loads(draft):
    return Counter(link for link in links_of(draft['shifts'][0]).values() if link)


def seat(pid, link=None, **extra):
    return {'person_id': pid, 'fixed': False, **({'supervisor_person_id': link} if link else {}), **extra}


def test_an_optional_link_goes_to_the_first_tier(supervision):  # noqa: F811
    """A and C are both there and only C is linked. The run once kept that link and called the order proven."""
    data, duty, [x], (a, c) = one_duty(supervision, 1, 2, 3, required=False)
    place(data, duty['id'], [supervising(x), seat(c, x), seat(a)])
    data['policies'] = [ranked_rule(data, x, [[a], [c]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links(draft, x) == [a]
    assert_apply_parity(result, draft)


def test_a_counted_supervisor_outside_every_tier_gives_way_to_the_first_tier(supervision):  # noqa: F811
    """X and Y are counted, only X has a tier. Y's trainee once held Y in place, and the check agreed."""
    from tests.test_ranked_turns_only_who import SPREAD
    from tests.test_ranked_turns_volume import policy
    data, duty, (x, y), (a, b) = one_duty(supervision, 2, 2, 2)
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, seat(a, y)])
    data['policies'] = [policy(data, SPREAD), group_rule(data, [x, y], [[x]])]
    assert evaluate(data)['ranked_turns']['decision'] == 'avoidable'
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links_of(draft['shifts'][0]) in ({x: None, a: x}, {x: None, b: x})
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('order', ['x first', 'z first'])
def test_a_replacement_takes_over_the_trainees_and_the_others_keep_theirs(supervision, order):  # noqa: F811
    """Y has two trainees and Z one. X replaces Y and takes both; Z's one once became two, whatever the ids."""
    data, duty, (x, y, z), pool = one_duty(supervision, 3, 3, 5)
    fresh = sorted(str(uuid4()) for _ in range(3))
    names = dict(zip((x, y, z) if order == 'x first' else (z, y, x), fresh))
    data.pop('_person_rows', None)
    data = renamed(data, names)
    x, y, z = names[x], names[y], names[z]
    a, b, c = pool
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, {'person_id': z, **PLAIN_SEAT},
                             seat(a, y), seat(b, y), seat(c, z)])
    plain, before = solved(data, [])
    assert loads(feasible(plain, before)) == {y: 2, z: 1}
    data['policies'] = [group_rule(data, [x, y], [[x], [y]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert loads(draft) == {x: 2, z: 1}
    assert_apply_parity(result, draft)


def test_supervisors_counted_together_keep_their_own_numbers_unless_the_order_needs_them(supervision):  # noqa: F811
    """Everybody is counted and A is in the first tier: A replaces a trainee, and Y still has two trainees and Z one."""
    data, duty, (x, y, z), (a, b, c, d) = one_duty(supervision, 3, 4, 5)
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, {'person_id': z, **PLAIN_SEAT},
                             seat(b, y), seat(c, y), seat(d, z)])
    data['policies'] = [group_rule(data, [x, y, z, a, b, c, d], [[a, y, z], [b, c, d]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert a in links_of(draft['shifts'][0]) and loads(draft) == {y: 2, z: 1}
    assert_apply_parity(result, draft)


def test_an_optional_link_never_exceeds_the_new_supervisors_capacity(supervision):  # noqa: F811
    """Y and Z are full with one trainee each. X, in the first tier, takes one place and one trainee, never two."""
    data, duty, (x, y, z), (a, b) = one_duty(supervision, 3, 2, 4, required=False, cap=1)
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, {'person_id': z, **PLAIN_SEAT}, seat(a, y), seat(b, z)])
    data['policies'] = [group_rule(data, [x, y, z], [[x], [y, z]]), every_partner(data, [x, y, z], [[a, b]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert sorted(loads(draft).values()) == [1, 1] and loads(draft)[x] == 1
    assert_apply_parity(result, draft)


def test_a_group_order_moves_a_named_supervisors_places_with_the_supervisor(supervision):  # noqa: F811
    """A named supervisor line counts links with X and Y. It may not keep Y there against the group's own order."""
    data, duty, (x, y), (a, b) = one_duty(supervision, 2, 2, 2)
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, seat(b, y)])
    data['policies'] = [group_rule(data, [x, y], [[x], [y]]), every_partner(data, [x, y], [[a], [b]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links_of(draft['shifts'][0]) == {x: None, a: x}
    assert_apply_parity(result, draft)


def test_a_fixed_trainee_keeps_a_supervisor_the_group_order_would_replace(supervision):  # noqa: F811
    """Links are optional, and a fixed trainee has Y. Replacing Y would leave that link with nobody."""
    data, duty, (x, y), (a, b) = one_duty(supervision, 2, 2, 2, required=False)
    place(data, duty['id'], [{'person_id': y, **PLAIN_SEAT}, seat(a, y, fixed=True)])
    data['policies'] = [group_rule(data, [x, y], [[x], [y]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links_of(draft['shifts'][0]) == {y: None, a: y}
    assert_apply_parity(result, draft)


def test_a_kept_person_whose_link_is_named_by_the_run_stays_kept_in_the_check(supervision):  # noqa: F811
    """Fill gaps keeps C on the duty and names X for them. That rewrites C's assignment, but it frees no place for A."""
    data, duty, [x], (a, c) = one_duty(supervision, 1, 2, 2, mode='fill_gaps')
    place(data, duty['id'], [supervising(x), seat(c)])
    data['policies'] = [ranked_rule(data, x, [[a], [c]])]
    result = generate(data, 10, deterministic=True)
    draft = apply(data, result)
    assert links(draft, x) == [c] and result['validation']['ranked_turns']['decision'] == 'proven'
    check = checked(data, draft, run=result, saved=data)
    assert check['valid'] and check['ranked_turns']['decision'] == 'proven'


def test_a_kept_optional_link_counts_even_when_the_search_named_nobody(supervision):  # noqa: F811
    """Links are optional and nothing asks for one, so the search may leave a kept link out while the rota keeps it."""
    from tests.test_ranked_turns_only_who import SPREAD
    from tests.test_ranked_turns_volume import policy
    data, duty, [x], (a, b, c) = one_duty(supervision, 1, 3, 4, required=False, mode='fill_gaps')
    place(data, duty['id'], [supervising(x), seat(a, x, fixed=True), seat(b, x), seat(c)])
    data['policies'] = [policy(data, SPREAD), ranked_rule(data, x, [[a, b, c]])]
    result = generate(data, 10, deterministic=True)
    assert result['status'] == 'candidate_feasible', result.get('message')
    draft = apply(data, result)
    assert {a, b} <= set(links(draft, x))
    check = checked(data, draft, run=result, saved=data)
    assert check['valid'] and check['ranked_turns']['decision'] == result['validation']['ranked_turns']['decision'] == 'proven'


@pytest.mark.parametrize('saved, first', [  # who a fill-gaps run keeps, and whether A can still go to X
    ({'C': None}, True), ({'C': 'X'}, False), ({'C': None, 'D': None}, True), ({'C': None, 'D': 'X'}, ...)],
    ids=['one without a supervisor', 'one with', 'two without', 'one with and one without'])
@pytest.mark.parametrize('flip', [False, True], ids=['ascending ids', 'descending ids'])
@pytest.mark.parametrize('required', [True, False], ids=['pairing required', 'pairing optional'])
def test_someone_kept_without_a_supervisor_holds_only_their_place(supervision, required, flip, saved, first):  # noqa: F811
    """C is kept and nobody supervises C yet. The run gave C to X by id and then held that link against A, who is in
    X's first tier; the check held it too and called the order proven."""
    data, duty, (x, y), pool = one_duty(supervision, 2, len(saved) + 1, len(saved) + 3, required=required, mode='fill_gaps')
    who = dict(zip('XYACD', (x, y, *pool)))
    place(data, duty['id'], [supervising(x), supervising(y), *(seat(who[c], who.get(link)) for c, link in saved.items())])
    ranked = [ranked_rule(data, x, [[who['A']], [who[c] for c in saved]])]
    names = dict(zip(who.values(), sorted(who.values(), reverse=flip)))
    data.pop('_person_rows', None)
    data, ranked = renamed(data, names), renamed(ranked, names)
    data['people'] = dict(sorted(data['people'].items()))
    who = {letter: names[pid] for letter, pid in who.items()}
    about = {'supervisors': [who['X'], who['Y']], 'pool': [who[c] for c in 'ACD' if c in who], 'required': required,
             'mode': 'fill_gaps', 'limits': 0, 'extra': 'none', 'counted': set(), 'partners': {who['X']}}
    plain, before = solved(data, [])
    ruled, after = solved(data, ranked)
    assert after['status'] == 'candidate_feasible', after.get('message')
    draft = apply(ruled, after)
    links = links_of(draft['shifts'][0])
    if required and first is not ...:
        assert (links[who['A']] == who['X']) is first
    assert all(links[who[c]] == who[link] for c, link in saved.items() if link)
    assert after['validation']['ranked_turns']['decision'] == 'proven'
    check = checked(ruled, draft, run=after, saved=ruled)
    assert check['valid'] and check['ranked_turns']['decision'] == 'proven'
    found, _ = better_roster(data, [], about, settled_links(data, [], about, apply(plain, before)), draft,
                             lambda duties: order_value(ranked, duties))
    assert found is None


def search_budgets(monkeypatch, data, policies):
    """The first time limit each priority was given, in the deterministic clock."""
    from packages.domain.solver_control import SolverControl
    solve, given = SolverControl.solve, {}

    def observe(control, solver, model, tier):
        if isinstance(tier, int):
            given.setdefault(control.context['objective_names'][tier], solver.parameters.max_deterministic_time)
        return solve(control, solver, model, tier)
    with monkeypatch.context() as patch:
        patch.setattr(SolverControl, 'solve', observe)
        _, result = solved(data, policies)
    return given, result


def test_the_places_are_settled_with_the_time_they_have_without_the_rule(supervision, monkeypatch):  # noqa: F811
    """Dozens of quick order stages once left the first schedule score a sliver of the time. Only what the
    order needs is set aside, and one of its stages may use all of that."""
    from tests.test_ranked_turns_only_who import SPREAD, duties
    from tests.test_ranked_turns_volume import policy
    data, x, y, (a, b, c, d) = duties(supervision, 3, places=2)
    others = [policy(data, SPREAD)]
    plain, _ = search_budgets(monkeypatch, data, others)
    ruled, result = search_budgets(monkeypatch, data, [*others, every_partner(data, [x, y], [[a], [b], [c], [d]])])
    assert sum(row['name'].startswith('ranked_') for row in result['objectives']) > 5
    assert ruled['turn_volume:weighted'] > .85 * plain['weighted']
    assert ruled['coverage'] == plain['coverage']


def test_the_order_keeps_enough_time_for_all_its_stages():
    from packages.domain.ranked_turns import order_reserve
    assert order_reserve(300, 30, .1) == 30  # quick stages: the least part
    assert order_reserve(300, 30, 2) == 120  # slower ones: twice what they should take
    assert order_reserve(300, 30, 60) == 150  # never more than half
    assert order_reserve(300, 30, 0) == 30  # nothing measured yet


# The first eight fail on the reviewed version; the rest are simply the next seeds.
SEEDS = [10, 72, 75, 149, 154, 225, 1028, 1071, *range(28, 44)]
SEEDS_4022 = [100029, 100067, 100072, 100082, 100099, 100100, 100106, 100119]


@pytest.mark.parametrize('seeds', [SEEDS[:8], SEEDS[8:16], SEEDS[16:], SEEDS_4022],
                         ids=['found by the review', 'first', 'second', 'with the rules of 4022'])
def test_generated_rotas_keep_their_numbers_agree_with_the_check_and_have_the_best_order(supervision, seeds):  # noqa: F811
    ran, covered = Counter(), Counter()
    for seed in seeds:
        about, outcome = compare(seed, supervision)
        ran.update(outcome)
        covered.update(kinds(about))
    print('generated', dict(ran), dict(covered))
    assert ran['equal'] >= len(seeds) // 2 and ran['tried all'], ran


def test_generated_rotas_with_people_kept_without_a_supervisor(supervision):  # noqa: F811
    ran, covered = Counter(), Counter()
    for seed in range(UNLINKED, UNLINKED + 16):
        about, outcome = compare(seed, supervision)
        ran.update(outcome)
        covered.update(kinds(about))
    print('generated', dict(ran), dict(covered))
    assert ran['equal'] >= 8 and ran['tried all'] and any(k.startswith('kept without a supervisor') for k in covered), ran


def test_the_search_and_the_check_allow_exactly_the_same_rosters(supervision):  # noqa: F811
    """The order is searched on one model and proved on another. Compare what they allow, not only what they answer."""
    ran = 0
    for seed in range(44, 56):
        data, others, ranked, about = case(seed, supervision)
        if found := order_models(data, [*others, *ranked]):
            assert_same_rosters(*found[:2], Random(seed), (seed, about['mode'], about['lines'], about['extra']),
                                weekly=about['extra'] == 'weekly')
            ran += 1
    assert ran >= 8

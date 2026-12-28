"""One Allocation-order credit per tier reaches exactly what a credit per person reaches (#4828)."""
import copy
from itertools import permutations, product
from random import Random
from types import SimpleNamespace

import pytest
from ortools.sat.python import cp_model

from packages.domain.cp_sat import generate
from packages.domain.fill_priority import FillPriority


class PerPerson(FillPriority):
    def _credited_per_tier(self, terms):
        return False


def build(form, people, amount, *, include_unranked=True, gated=False, trainee=None):
    """One target. Each person is (quantity, tiers of their duties, kind).

    `seat`: the term is a separate choice within the duty, as a capability seat is.
    `fixed`: the duty is kept work. Several tiers: one pooled place over several duties.
    `trainee`: the person whose place is a tiered trainee place."""
    model = cp_model.CpModel()
    choices, tiers, terms, free, chosen_terms = {}, {}, [], [], []
    for index, (quantity, own_tiers, kind) in enumerate(people):
        keys = [(f'duty-{number}', str(index)) for number in range(len(own_tiers))]
        for key, tier in zip(keys, own_tiers):
            choices[key] = model.new_constant(1) if kind == 'fixed' else model.new_bool_var(':'.join(key))
            tiers[key] = tier
            if kind != 'fixed':
                free.append(choices[key])
        chosen = choices[keys[0]]
        if kind == 'seat':
            chosen = model.new_bool_var(f'seat:{index}')
            model.add(chosen <= choices[keys[0]])
            free.append(chosen)
        elif len(keys) > 1:
            chosen = model.new_bool_var(f'pooled:{index}')
            model.add_max_equality(chosen, [choices[key] for key in keys])
        chosen_terms.append(chosen)
        terms.append((quantity, chosen, [(key, choices[key]) for key in keys]))
    active = model.new_bool_var('active') if gated else 1
    if gated:
        free.append(active)
    flag = None if trainee is None else model.new_bool_var('tiered_trainee')
    before = len(model.proto.variables), len(model.proto.constraints)
    priorities = form(model, tiers, choices, include_unranked=include_unranked,
                      tiered_trainees=None if trainee is None else lambda key: flag if key[1] == str(trainee) else None)
    priorities.target(terms, amount, active)
    return SimpleNamespace(
        model=model, choices=choices, free=free, chosen=chosen_terms, priorities=priorities, active=active,
        costs={int(name.rsplit(':', 1)[1]): cost for name, [cost], _ in priorities.objectives()},
        size=(len(model.proto.variables) - before[0], len(model.proto.constraints) - before[1]),
        credits=sum(variable.name == 'fill_stage_credit' for variable in model.proto.variables))


def forbid_together(built, *people):
    """A mandatory line: these people never work at the same time."""
    built.model.add(sum(choice for (_, person), choice in built.choices.items() if person in people) <= 1)


def optimum(built, order, roster=None):
    """The solver status and the stage costs, minimised in this order, for one roster or over every roster."""
    model = built.model.clone()
    for variable, value in zip(built.free, roster or ()):
        model.add(model.get_int_var_from_proto_index(variable.index) == value)
    costs = []
    for tier in order:
        cost = model.get_int_var_from_proto_index(built.costs[tier].index)
        model.minimize(cost)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        status = solver.solve(model)
        if status != cp_model.OPTIMAL:
            return status, None
        costs.append(solver.response_proto.solution[cost.index])
        model.add(cost <= costs[-1])
    return cp_model.OPTIMAL, costs


def expected(built, people, amount, order, roster, *, apart=()):
    """The same answer by plain arithmetic: each stage takes all the credit its people can supply from what is left."""
    value = {variable.index: chosen for variable, chosen in zip(built.free, roster)}
    works = [[value[choice.index] for (_, person), choice in built.choices.items() if person == str(index)]
             for index in range(len(people))]
    present = []
    for index, (_, _, kind) in enumerate(people):
        seat = value[built.chosen[index].index] if kind == 'seat' else max(works[index])
        if seat > max(works[index]):
            return cp_model.INFEASIBLE, None
        present.append(seat)
    if sum(sum(works[int(person)]) for person in apart) > 1:
        return cp_model.INFEASIBLE, None
    active = 1 if isinstance(built.active, int) else value[built.active.index]
    left = capacity = amount * active
    supplied = sum(quantity * here for (quantity, _, _), here in zip(people, present))
    surplus = max(0, supplied - amount) if active else 0
    costs = []
    for tier in order:
        credit = min(left, sum(min(quantity, amount) * here
                               for (quantity, tiers, _), here in zip(people, present) if tiers[0] == tier))
        left -= credit
        costs.append(-(-1000 * (capacity - credit + surplus) // amount))
    return cp_model.OPTIMAL, costs


def assert_same_everywhere(people, amount, rosters=None, *, apart=(), **options):
    built = [build(form, people, amount, **options) for form in (FillPriority, PerPerson)]
    per_tier, per_person = built
    assert per_tier.credits == len(per_tier.costs)
    assert per_tier.costs.keys() == per_person.costs.keys()
    if apart:
        for form in built:
            forbid_together(form, *apart)
    every = list(product((0, 1), repeat=len(per_tier.free)))
    statuses = set()
    for order in permutations(per_tier.costs):
        for roster in every if rosters is None else rosters(every):
            answer = expected(per_tier, people, amount, order, roster, apart=apart)
            assert optimum(per_tier, order, roster) == optimum(per_person, order, roster) == answer, (order, roster)
            statuses.add(answer[0])
        assert optimum(per_tier, order) == optimum(per_person, order), order
    return statuses


@pytest.mark.parametrize('amount', [1, 2, 3, 4, 7])
def test_every_roster_keeps_its_stage_costs(amount):
    people = [(1, (2,), 'duty'), (2, (1,), 'duty'), (3, (2,), 'duty')]
    assert assert_same_everywhere(people, amount, gated=True) == {cp_model.OPTIMAL}


@pytest.mark.parametrize('seed', range(8))
def test_varied_targets_keep_stage_costs_and_statuses(seed):
    rng = Random(seed)
    # The first two people hold two tiers, so there is always an order to decide.
    last = rng.choice((-1, 0))
    people = [(rng.randint(1, 5), (tier,), 'duty') for tier in (last, 2)]
    for _ in range(2):
        tier = rng.choice((last, 1, 2))
        people.append((rng.randint(1, 5), (tier,), 'duty'))
    statuses = assert_same_everywhere(
        people, rng.randint(1, 8), lambda every: [every[-1], *rng.sample(every, 8)],
        apart=('0', '1'), gated=bool(seed % 2))
    assert cp_model.INFEASIBLE in statuses  # The last roster has everyone at work, which the mandatory line forbids.


def test_people_outside_the_order_still_count_as_surplus():
    people = [(1, (3,), 'duty'), (2, (1,), 'duty'), (2, (0,), 'duty')]
    assert_same_everywhere(people, 2, include_unranked=False)


def test_a_mandatory_conflict_stays_infeasible():
    for form in (FillPriority, PerPerson):
        built = build(form, [(1, (2,), 'duty'), (1, (1,), 'duty')], 2)
        forbid_together(built, '0', '1')
        built.model.add(sum(built.chosen) >= 2)
        assert optimum(built, (2, 1)) == (cp_model.INFEASIBLE, None)


@pytest.mark.parametrize('special, options', [
    ((1, (1,), 'fixed'), {}),
    ((1, (1, 2), 'duty'), {}),
    ((1, (0, 1), 'duty'), {'include_unranked': False}),
    ((1, (1,), 'seat'), {}),
    ((1, (1,), 'duty'), {'trainee': 2}),
], ids=['fixed-work', 'two-tiers', 'partly-credited', 'partially-credited-source', 'tiered-trainee-place'])
@pytest.mark.parametrize('gated', [False, True], ids=['always', 'triggered'])
def test_these_targets_keep_a_credit_per_person(special, options, gated):
    people = [(1, (1,), 'duty'), (2, (1,), 'duty'), special]
    aggregated, per_person = (build(form, people, 2, gated=gated, **options) for form in (FillPriority, PerPerson))
    assert aggregated.credits >= len(people)
    # The same model, so the same rosters, stage optima and statuses.
    assert str(aggregated.model.proto) == str(per_person.model.proto)
    # Without the special person the target does use one credit.
    assert build(FillPriority, people[:2], 2, gated=gated).credits == 1


def test_a_department_without_a_trainee_in_the_target_is_credited_per_tier():
    people = [(1, (1,), 'duty'), (1, (1,), 'duty'), (1, (2,), 'duty')]
    assert build(FillPriority, people, 2, trainee=99).credits == 2


def test_zero_allowance_builds_no_fill_credit_model():
    people = [(1, (1,), 'duty'), (4, (2,), 'duty')]
    for form in (FillPriority, PerPerson):
        built = build(form, people, 0)
        assert built.credits == 0
        assert not built.priorities.costs


def test_one_person_spanning_terms_and_tiers_keeps_per_person_credits():
    model = cp_model.CpModel()
    first = model.new_bool_var('first')
    second = model.new_bool_var('second')
    choices = {('session-a', 'person'): first, ('session-b', 'person'): second}
    priorities = FillPriority(model, {('session-a', 'person'): 1, ('session-b', 'person'): 2}, choices)
    priorities.target([(1, first, [(('session-a', 'person'), first)]),
                       (1, second, [(('session-b', 'person'), second)])], 1)
    assert sum(variable.name == 'fill_stage_credit' for variable in model.proto.variables) == 2


def test_a_target_grows_with_its_tiers_and_not_with_its_people():
    people = [(1, (index % 3,), 'duty') for index in range(100)]
    # Per tier a credit and a cost, and one surplus. Per person a credit with two limits.
    assert build(FillPriority, people, 3).size == (7, 8)
    assert build(PerPerson, people, 3).size == (104, 205)


def test_multi_session_model_size_is_exactly_reduced_by_tier_aggregation():
    def size(form):
        model = cp_model.CpModel()
        choices = {(session, str(person)): model.new_bool_var(f'{session}:{person}')
                   for session in range(5) for person in range(100)}
        tiers = {key: int(key[1]) % 3 for key in choices}
        priorities = form(model, tiers, include_unranked=True)
        for session in range(5):
            priorities.target([(1, choices[session, str(person)],
                                [((session, str(person)), choices[session, str(person)])])
                               for person in range(100)], 3)
        return len(model.proto.variables), len(model.proto.constraints)

    assert size(FillPriority) == (535, 40)
    assert size(PerPerson) == (1020, 1025)


@pytest.fixture
def ordered_department(h):
    """The first day needs all three people, because mandatory rest keeps anyone from working both of its duties."""
    first, second, _ = people = h.seed['people'][:3]
    h.policy({'kind': 'min_rest', 'hours': 11})
    for person, position in ((first, 10), (second, 5)):
        h.policy({'kind': 'allocation_preference', 'priority': 0, 'session_priority': position},
                 {'person_id': person}, 'advisory')
    duties = {places: h.configure('assignment_types', {'name': f'Ordered places {places}', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': places, 'maximum': places}]}})['record']['id'] for places in (1, 2)}
    workspace = h.workspace()
    for start, end, places in (('2026-10-04T08:00', '2026-10-04T12:00', 1), ('2026-10-04T14:00', '2026-10-04T18:00', 2),
                               ('2026-10-05T08:00', '2026-10-05T12:00', 2)):
        workspace = h.shift(workspace, start=start + ':00+02:00', end=end + ':00+02:00', people=[],
                            typ=duties[places])['workspace']
    data = h.snapshot(workspace)
    data['people'] = {pid: data['people'][pid] for pid in people}
    data['generation_options'] = {'allocation_order': 'tiered', 'shortlist_width': 0}
    return data


def both_forms(data, monkeypatch, **options):
    """Run the scheduler with each form. Returns their receipts and which targets were credited per tier."""
    decide, used, receipts = FillPriority._credited_per_tier, [], []

    def spy(self, terms):
        used.append(decide(self, terms))
        return used[-1]

    for form in (spy, PerPerson._credited_per_tier):
        with monkeypatch.context() as patch:
            patch.setattr(FillPriority, '_credited_per_tier', form)
            result = generate(copy.deepcopy(data), 5, workers=1, deterministic=True, **options)
        receipts.append({
            **{key: result.get(key) for key in ('status', 'solver_status', 'weighted_status')},
            'valid': (result.get('validation') or {}).get('valid'),
            'objectives': [(row['name'], row.get('value'), row['proven_optimal']) for row in result.get('objectives', ())]})
    return receipts, used


def test_generation_reaches_the_same_stage_optima(ordered_department, monkeypatch):
    (per_tier, per_person), used = both_forms(ordered_department, monkeypatch)
    assert per_tier == per_person
    assert used and all(used)
    assert (per_tier['status'], per_tier['solver_status'], per_tier['valid']) == ('candidate_feasible', 'OPTIMAL', True)
    assert any(name.startswith('fill:') for name, _, _ in per_tier['objectives'])
    assert all(proven for _, _, proven in per_tier['objectives'])


@pytest.mark.parametrize('kept, forms', [('locked', {True}), ('fixed', {True, False})])
def test_kept_work_reaches_the_same_stage_optima(ordered_department, monkeypatch, kept, forms):
    """A locked duty sets no fill target. A fixed person in an open duty keeps that target credited per person."""
    duty = min(ordered_department['shifts'], key=lambda shift: shift['start'])
    person = list(ordered_department['people'])[-1]
    duty['locked'] = kept == 'locked'
    duty['participants'] = [{
        'id': 'kept-place', 'shift_id': duty['id'], 'person_id': person, 'start': duty['start'], 'end': duty['end'],
        'participation': 'staff', 'overtime': False, 'revision': 1, 'team_lead': False, 'fixed': kept == 'fixed'}]
    (per_tier, per_person), used = both_forms(ordered_department, monkeypatch)
    assert per_tier == per_person
    assert set(used) == forms
    assert per_tier['status'] == 'candidate_feasible' and per_tier['valid']


def test_a_shortage_under_mandatory_rest_reads_the_same_in_both_modes(ordered_department, monkeypatch):
    people = list(ordered_department['people'])[:2]
    ordered_department['people'] = {pid: ordered_department['people'][pid] for pid in people}
    (per_tier, per_person), _ = both_forms(ordered_department, monkeypatch)
    assert per_tier == per_person
    assert (per_tier['status'], per_tier['solver_status']) == ('requirements_conflict', 'INFEASIBLE')
    (per_tier, per_person), used = both_forms(ordered_department, monkeypatch, diagnostic_proposal=True)
    assert per_tier == per_person
    assert used and all(used)
    assert per_tier['status'] == 'candidate_with_gaps'

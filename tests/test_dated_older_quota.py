"""A quota in the older format, with rows of its own for some people: a row replaces everyone's number on its own days only (#4887).

On each day one number holds. The one of the last duty in a period counts all duties there, one before it those of its own days
(#5044). A quota of one whole block is the exception: there a row is a block of its own."""
import copy
import random
from collections import Counter

import pytest

from apps.api.workspace_baselines import _overlay_zero_limits
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import OWN_LINE, active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rule_catalogue_migration import after_snapshot, plan, plan_v2
from packages.domain.rule_lines import bound_policies
from packages.domain.rule_migration_proof import strict_expanded
from packages.domain.validation import evaluate, finding_observations

from .last_number import counted
from .rota_strategies import CLINIC, DEPARTMENT, uid
from .test_blank_dated import DAYS, KINDS, WEEKS, on, world
from .test_rule_catalogue_migration import same
from .test_rule_simplification import WEEK_START

QUOTAS = [kind for kind in KINDS if kind.startswith('a quota')]
WEEKLY = 'a quota each calendar week'
P = uid('p0')


def older(everyone, rows, kind=WEEKLY):
    """`rows`: (number, first day, end day) of the one person; a number of None is the rule's own number."""
    definition = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'rule': {'kind': 'block_quota', 'comparison': 'maximum', 'amount': everyone, **KINDS[kind][1]},
        'per_person': [{'person_id': P, 'amount': number, 'starts_on': on(a), 'ends_on': on(b)} for number, a, b in rows]}).model_dump(mode='json')
    return {'id': uid('older-rule'), 'name': 'Synthetic older quota', 'kind': 'block_quota', 'department_id': DEPARTMENT, 'status': 'active', 'active': True,
            'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def periods(kind, first, end):
    if kind in ('a quota each seven days', 'a quota each fourteen days'):
        size = 7 if 'seven' in kind else 14
        return [(a, min(a + size, end)) for a in range(first, end, size)]
    return [(max(a, first), min(b, end)) for a, b in {'a quota each calendar month': [(0, 17), (17, DAYS)], 'a quota of the whole block': [(0, DAYS)]}.get(kind, WEEKS)
            if max(a, first) < min(b, end)]


def judged(kind, everyone, rows, days):
    """How often each (number, count) is broken: in each period the number of the last duty has all of it (last_number.py)."""
    spans = [(everyone if number is None else number, 0 if a is None else a, DAYS if b is None else b) for number, a, b in rows]
    whole, broken = kind == 'a quota of the whole block', Counter()

    def holds(day):
        return [n for n, (_, a, b) in enumerate(spans) if a <= day < b] or ['everyone']
    for (who, count), times in counted(periods(kind, 0, DAYS), days, holds).items():
        number = everyone if who == 'everyone' else spans[who][0]
        if count > number and (who == 'everyone' or not whole):
            broken[number, count] += times
    for number, a, b in spans if whole else ():  # the row is a block of its own, and that block its period
        if (count := sum(a <= day < b for day in days)) > number:
            broken[number, count] += 1
    return broken


def told(data, *policies):
    ids = {p['id'] for p in policies}
    return Counter((f['detail']['amount'], f['detail']['actual']) for f in finding_observations(evaluate({**copy.deepcopy(data), 'policies': copy.deepcopy(list(policies))}))
                   if f.get('rule_id') in ids and f['severity'] == 'error')


def planned(engine, days, *policies, **how):
    empty = world(days, placed=False, **how)
    chosen = {row['shift_id'] for row in engine({**empty, 'policies': copy.deepcopy(list(policies))}, 5, deterministic=True).get('additions', ())}
    return [d for d, shift in zip(days, empty['shifts']) if shift['id'] in chosen]


@pytest.mark.parametrize('kind', QUOTAS)
def test_drawn_rows_break_exactly_what_the_meaning_breaks(kind):
    rng, outside = random.Random(f'older {kind}'), 0
    for n in range(40):
        everyone, cuts = rng.randint(0, 4), sorted(rng.sample((0, 3, 7, 10, 14, 17, 21, 24, DAYS), rng.randint(2, 4)))
        rows = [(rng.randint(0, 5), a, b) for a, b in zip(cuts, cuts[1:]) if rng.random() < .8] or [(2, *cuts[:2])]
        days = sorted(rng.sample(range(DAYS), rng.randint(4, 14)))
        expected = judged(kind, everyone, rows, days)
        assert told(world(days), older(everyone, rows, kind)) == expected, (everyone, rows, days)
        outside += bool(expected - judged(kind, 99, rows, days))
        if n < 4:
            for engine in (cp_sat, basic):
                placed = planned(engine, days, older(everyone, rows, kind))
                assert not judged(kind, everyone, rows, placed), (engine.__module__, everyone, rows, days, placed)
    assert outside > 10  # everyone's number is broken on a day outside the rows


@pytest.mark.parametrize('rows,days,duty,expected', [
    ([(4, None, 7)], range(14, 19), 'day', {(2, 5): 1}),
    ([(4, 21, None)], range(14, 19), 'day', {(2, 5): 1}),
    ([(4, 0, 14), (4, 14, None)], range(14, 19), 'day', {(4, 5): 1}),
    ([(9, 0, 15), (9, 16, None)], range(14, 19), 'day', {}),
    ([(0, 0, 15), (0, 16, None)], [15], 'day', {}),
    ([(4, 0, 17)], range(14, 21), 'day', {(2, 7): 1}),
    ([(4, 17, None)], range(14, 21), 'day', {(2, 3): 1, (4, 7): 1}),
    ([(1, 0, 17)], [16, 17, 18], 'night', {(2, 3): 1}),
    ([(1, 0, 17)], [15, 16, 17, 18], 'night', {(1, 2): 1, (2, 4): 1}),
    ([(4, 0, 17)], [16, 17, 18, 19], 'night', {(2, 4): 1}),
], ids=['after the row', 'before the row', 'two rows without a gap', 'one free day is one of everyone', 'the free day is allowed two', 'a row that ends on a Thursday',
        'a row that begins on a Thursday', 'the night over its last day is its own', 'two nights of the row', 'three nights after it'])
def test_everyones_number_holds_on_each_day_no_row_covers(rows, days, duty, expected):
    """Everyone at most two duties each calendar week. Of two numbers in one week the later one counts all of it."""
    days, policy = list(days), older(2, rows)
    assert told(world(days, duty=duty), policy) == Counter(expected)
    for engine in (cp_sat, basic):
        placed = planned(engine, days, policy, duty=duty)
        assert not told(world(placed, duty=duty), policy)
        assert bool(expected) == (len(placed) < len(days)), engine.__module__


def test_a_free_day_between_two_rows_is_counted_alone_against_everyones_number():
    assert told(world([15]), older(0, [(9, 0, 15), (9, 16, None)])) == {(0, 1): 1}
    assert not told(world([15]), older(0, [(9, 0, 15), (9, 15, None)]))


@pytest.mark.parametrize('rows,whole', [([(4, None, None)], True), ([(4, 0, 14), (4, 14, None)], True), ([(4, 0, 14), (4, 15, None)], False), ([(4, 0, 14)], False)])
def test_only_rows_for_the_whole_block_leave_a_person_out_for_good(rows, whole):
    [everyone, *_] = active_rules([older(2, rows)])
    fields = {line['field'] for line in everyone['definition']['scope']['conditions']['conditions']}
    assert fields == ({'person_ids'} if whole else {OWN_LINE})


def test_a_row_without_a_number_takes_nobody_out():
    """It keeps the rule's own number on its days, and everyone's holds on the others."""
    policy = older(2, [(None, 0, 7)])
    assert told(world([0, 1, 2]), policy) == {(2, 3): 1} == told(world([7, 8, 9]), policy)
    for engine in (cp_sat, basic):
        assert len(planned(engine, [0, 1, 2, 7, 8, 9], policy)) == 4


@pytest.mark.parametrize('rows', [[(4, 0, 14)], [(4, 14, DAYS)], [(4, 7, 21)], [(4, 0, 7), (3, 14, DAYS)], [(4, 0, 14), (3, 14, DAYS)]],
                         ids=['until', 'from', 'between', 'with a gap', 'throughout'])
def test_moving_into_the_catalogue_changes_no_finding(rows):
    policy = older(2, rows)
    proposals, report = plan([policy], {}, WEEK_START, DEPARTMENT)
    assert report == [] and same([policy], proposals)
    [moved] = [{**row['row'], 'active': True, 'status': 'active', 'starts_on': row['row'].get('starts_on') or '2020-01-01'} for row in proposals]
    broken = 0
    for days in (range(0, 5), range(7, 12), range(14, 19), range(21, 26)):
        found = told(world(list(days)), policy)
        assert found == told(world(list(days)), moved), list(days)
        broken += bool(found)
    assert broken == 4


@pytest.mark.parametrize('kept', [True, False], ids=['also kept with the rota', 'approved after it'])
def test_no_duties_for_everyone_reaches_a_draft_outside_the_persons_own_row(kept):
    """Everyone none, one person four until the second Monday: the live limit names the row with its dates."""
    policy = older(0, [(4, None, 7)])
    policies = _overlay_zero_limits([policy] if kept else [], [policy])
    after, inside = ({**world(days), 'policies': copy.deepcopy(policies)} for days in ([14], [1]))
    assert [f['code'] for f in evaluate(after)['findings'] if f['severity'] == 'error'] == ['QUOTA_ABOVE_MAXIMUM']
    assert not [f for f in evaluate(inside)['findings'] if f['severity'] == 'error']


def converted(data, policy):
    """The rule's rows as approved entries of the person, in the order of the rows, and the snapshot that holds them."""
    before = {**data, 'policies': [policy], 'scheduling_facts': [], 'source_bindings': []}
    plan_ = plan_v2([copy.deepcopy(policy)], department_id=DEPARTMENT)
    assert plan_['blocked'] == []
    after = after_snapshot(before, plan_)
    entries = {next(iter(fact['data']['line']['source_bindings'].values()))['line_index']: fact for fact in after['scheduling_facts'] if fact.get('person_id')}
    return after, [entries[n] for n in range(len(policy['definition']['per_person']))]


@pytest.mark.parametrize('rows', [[(4, 10, None)], [(4, None, 10)], [(1, None, 10), (4, 10, None)], [(4, None, None)]], ids=['from', 'until', 'one after the other', 'throughout'])
@pytest.mark.parametrize('kind', [WEEKLY, 'a quota each calendar month'])
def test_the_proof_of_a_conversion_reads_the_numbers_beside_a_row_as_the_rows(kind, rows):
    """A number that begins or ends inside a week knows the ones beside it. What the conversion notes on those is no difference."""
    data, policy = world([8, 9, 11]), older(2, rows, kind)
    before, (after, _) = {**data, 'policies': [policy], 'scheduling_facts': [], 'source_bindings': []}, converted(data, policy)
    assert strict_expanded(before, after)['equal']


def redated(entry, number, a, b):
    """An approved change of one entry: its number and its days."""
    entry['revision'] += 1
    for dates in (entry, entry['data']['line']):
        dates.update(starts_on=on(a), ends_on=on(b))
    entry['data']['line']['numbers']['max']['value'] = number


@pytest.mark.parametrize('duty', ['day', 'night'])
@pytest.mark.parametrize('kind', [WEEKLY, 'a quota each calendar month', 'a quota of the whole block'])
def test_an_entry_that_gets_other_days_later_gives_the_others_back_to_everyone(kind, duty):
    """The entry holds its approved days, not those of the row it came from."""
    rng, given_back = random.Random(f'entries {kind} {duty}'), 0
    for n in range(25):
        everyone, cut = rng.randint(0, 3), rng.choice((7, 10, 14, 17, 21))
        rows = rng.choice([[(5, None, None)], [(5, 0, DAYS)], [(4, None, cut), (5, cut, None)]])
        days = sorted(rng.sample(range(DAYS), rng.randint(4, 14)))
        data, entries = converted(world(days, duty=duty), older(everyone, rows, kind))
        assert told_of(data) == judged(kind, everyone, rows, days), (everyone, rows, days)
        k = rng.randrange(len(rows))
        a, b = (0 if rows[k][1] is None else rows[k][1]), (DAYS if rows[k][2] is None else rows[k][2])
        now = [*rows]
        now[k] = (rng.randint(0, 5), *rng.choice([(rows[k][1], rng.randint(a + 1, b - 1)), (rng.randint(a + 1, b - 1), rows[k][2])]))
        redated(entries[k], *now[k])
        assert told_of(data) == judged(kind, everyone, now, days), (everyone, rows, now, days)
        given_back += judged(kind, everyone, now, days) != judged(kind, 99, now, days)
    assert given_back > 5


def told_of(data):
    result = evaluate(copy.deepcopy(data))
    assert result['quota_report']['complete'], result['findings'][:2]
    return Counter((f['detail']['amount'], f['detail']['actual']) for f in finding_observations(result)
                   if f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f['severity'] == 'error')


@pytest.mark.parametrize('engine', [cp_sat, basic], ids=['cp_sat', 'basic'])
def test_the_schedulers_keep_to_everyones_number_after_an_entry_that_got_an_end(engine):
    days = list(range(14, 19))
    data, [entry] = converted(world(days, placed=False), older(2, [(5, None, None)]))
    assert len(engine(copy.deepcopy(data), 5, deterministic=True)['additions']) == 5
    redated(entry, 5, None, 14)
    assert len(engine(copy.deepcopy(data), 5, deterministic=True)['additions']) == 2


def states(data, policy):
    """One rule as it is written, converted, and with the personal entries but no conversion records yet; each also bound a second time."""
    full, _ = converted(data, policy)
    without_records = {key: value for key, value in {**data, 'policies': [policy], 'scheduling_facts': full['scheduling_facts']}.items() if key != 'source_bindings'}
    for name, state in (('written', {**data, 'policies': [policy]}), ('converted', full), ('records missing', without_records)):
        yield name, state
        bound = {**state, 'policies': bound_policies(copy.deepcopy(state['policies']), state), '_catalogue_v2_materialized': True}
        yield f'{name}, bound', bound
        yield f'{name}, read as copies', {**bound, 'policies': active_rules(copy.deepcopy(bound['policies']), context=bound)}


@pytest.mark.parametrize('audience', ['everybody', 'the person by name', 'each clinic'])
@pytest.mark.parametrize('kind', [WEEKLY, 'a quota each calendar month', 'a quota of the whole block'])
def test_a_row_without_a_number_keeps_the_rules_number_in_every_state(kind, audience):
    """The rule's own number holds on the days of the row, in the row's own periods."""
    rng, hit = random.Random(f'no number {kind} {audience}'), 0
    scope = {'everybody': {}, 'the person by name': {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [P]}]}},
             'each clinic': {'conditions': {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [CLINIC], 'count': 'each'}]}}}[audience]
    for _ in range(12):
        everyone, cut = rng.randint(0, 3), rng.choice((3, 7, 10, 14, 17, 21))
        rows = rng.choice([[(None, None, None)], [(None, 0, cut)], [(None, cut, DAYS)], [(None, 0, cut), (4, cut, DAYS)], [(4, 0, cut), (None, cut, DAYS)]])
        days = sorted(rng.sample(range(DAYS), rng.randint(4, 14)))
        policy = older(everyone, rows, kind)
        policy['definition'] = PolicyDefinition.model_validate({**policy['definition'], 'scope': scope}).model_dump(mode='json')
        expected = judged(kind, everyone, rows, days)
        for name, state in states(world(days), policy):
            assert told_of(state) == expected, (name, everyone, rows, days)
        hit += bool(expected)
    assert hit > 5


def quota_findings(data):
    result = evaluate(copy.deepcopy(data))
    assert result['quota_report']['complete'], result['findings'][:2]
    return Counter((f['code'], f['severity'], f['detail'].get('amount'), f['detail'].get('actual')) for f in finding_observations(result) if f['code'].startswith('QUOTA'))


@pytest.mark.parametrize('comparison', ['minimum', 'target', 'range', 'minimum with a target'])
def test_every_side_of_the_rule_holds_for_a_row_without_a_number(comparison):
    """Only the number that a row can set itself is missing in its entry; a range keeps its minimum as well."""
    rng, hit = random.Random(f'sides {comparison}'), 0
    for _ in range(12):
        kind, cut = rng.choice([WEEKLY, 'a quota each calendar month', 'a quota of the whole block']), rng.choice((7, 10, 14, 17, 21))
        policy = older(rng.randint(1, 3), rng.choice([[(None, None, None)], [(None, 0, cut)], [(None, cut, DAYS)], [(4, 0, cut), (None, cut, DAYS)]]), kind)
        definition, rule = policy['definition'], policy['definition']['rule']
        rule['comparison'] = comparison.split()[0]
        if comparison == 'range':
            rule['maximum_amount'] = 4
        if comparison == 'minimum with a target':
            rule.update(target_amount=4, target_strength='medium')
        if comparison == 'target':
            definition.update(severity='advisory', strength='medium')
        policy['definition'] = PolicyDefinition.model_validate(definition).model_dump(mode='json')
        (_, written), *others = states(world(sorted(rng.sample(range(DAYS), rng.randint(2, 12)))), policy)
        expected = quota_findings(written)
        for name, state in others:
            assert quota_findings(state) == expected, (name, kind, definition['per_person'])
        hit += bool(expected)
    assert hit > 5


@pytest.mark.parametrize('kind', [WEEKLY, 'a quota each calendar month', 'a quota of the whole block'])
def test_a_row_without_a_number_takes_the_number_approved_for_the_person_since(kind):
    """The rule names one person: their entry of the rule itself changes later, and the row follows it."""
    policy = older(1, [(None, 7, 21)], kind)
    policy['definition'] = PolicyDefinition.model_validate({**policy['definition'], 'scope': {
        'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [P]}]}}}).model_dump(mode='json')
    days = [0, 1, 2, 8, 9, 10, 11, 12, 18, 19, 20, 24, 25, 26]
    for name, state in states(world(days), policy):
        if name in ('converted', 'records missing'):
            state = copy.deepcopy(state)
            [entry] = [f for f in state['scheduling_facts'] if next(iter(f['data']['line']['source_bindings'].values()))['line_index'] is None]
            entry['revision'] += 1
            entry['data']['line']['numbers']['max']['value'] = 2
            assert told_of(state) == judged(kind, 2, [(None, 7, 21)], days), name


@pytest.mark.parametrize('listed', [False, True], ids=['with a number for everyone', 'for the listed person only'])
def test_a_number_that_is_cleared_after_the_conversion_reads_the_same_in_every_state(listed):
    """Everyone's number holds again where there is one; a rule for its listed people only has none, so there is no limit."""
    policy, days = older(1, [(3, 7, 21)]), [0, 1, 2, 8, 9, 10, 11, 12, 18, 19, 20, 24, 25, 26]
    policy['definition'] = PolicyDefinition.model_validate({**policy['definition'], 'listed_only': listed}).model_dump(mode='json')
    for name, state in states(world(days), policy):
        if name in ('converted', 'records missing'):
            state = copy.deepcopy(state)
            [entry] = [f for f in state['scheduling_facts'] if next(iter(f['data']['line']['source_bindings'].values()))['line_index'] == 0]
            entry['revision'] += 1
            entry['data']['line']['numbers']['max']['value'] = None
            if listed:
                assert not [f for f in evaluate(state)['findings'] if f['code'].startswith('QUOTA')], name
            else:
                assert told_of(state) == judged(WEEKLY, 1, [(None, 7, 21)], days), name


@pytest.mark.parametrize('kind', [WEEKLY, 'a quota each calendar month', 'a quota of the whole block'])
@pytest.mark.parametrize('row', [(4, None, None), (4, 0, DAYS)], ids=['without dates', 'for the whole block'])
def test_everyones_number_does_not_come_back_after_the_rule_has_ended(row, kind):
    """Everyone 1, the person 4 for as long as the rule holds. The rule ends on day 22, inside its block, and three duties lie
    on both sides of that day. A conversion gives the entry the rule's own end: still nobody returns to everyone's number."""
    days, policy = [18, 22, 23], {**older(1, [row], kind), 'ends_on': on(22)}
    for name, state in states(world(days), policy):
        assert told_of(state) == {}, name
    for name, state in states(world(days, placed=False), policy):
        for engine in (cp_sat, basic):
            assert len(engine(copy.deepcopy(state), 5, deterministic=True).get('additions') or ()) == 3, (name, engine.__module__)

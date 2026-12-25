"""A quota in the older format, with rows of its own for some people: a row replaces everyone's number on its own days only (#4887).

In this format a row is a block of its own: a period of seven days begins with the row, not with the rule. The judge below counts by
hand: everyone's number on the days no row covers, and each row's number on its days."""
import copy
import random
from collections import Counter

import pytest

from apps.api.workspace_baselines import _overlay_zero_limits
from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import OWN_LINE, active_rules
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rule_catalogue_migration import plan
from packages.domain.validation import evaluate, finding_observations

from .rota_strategies import DEPARTMENT, uid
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
    """How often each (number, count) is broken."""
    spans = [(everyone if number is None else number, 0 if a is None else a, DAYS if b is None else b) for number, a, b in rows]
    free = [d for d in days if not any(a <= d < b for _, a, b in spans)]
    return Counter((number, count) for number, first, end, counted in [(everyone, 0, DAYS, free), *((*span, days) for span in spans)]
                   for a, b in periods(kind, first, end) if (count := sum(a <= d < b for d in counted)) > number)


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
    ([(4, 0, 17)], range(14, 21), 'day', {(2, 4): 1}),
    ([(4, 17, None)], range(14, 21), 'day', {(2, 3): 1}),
    ([(1, 0, 17)], [16, 17, 18], 'night', {}),
    ([(1, 0, 17)], [15, 16, 17, 18], 'night', {(1, 2): 1}),
    ([(4, 0, 17)], [16, 17, 18, 19], 'night', {(2, 3): 1}),
], ids=['after the row', 'before the row', 'two rows without a gap', 'one free day is one of everyone', 'the free day is allowed two', 'a row that ends on a Thursday',
        'a row that begins on a Thursday', 'the night over its last day is its own', 'two nights of the row', 'three nights after it'])
def test_everyones_number_holds_on_each_day_no_row_covers(rows, days, duty, expected):
    """Everyone at most two duties each calendar week."""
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

"""Ranked fair turns decide who takes a place, never how many places there are (issue 3851).

The scheduler settles the counted work first (no place added that nothing asked for, no saved place dropped that
nothing displaced) and how many links each named supervisor has, then searches the order. The same duties are also
checked with the rules that share links or duties in other ways: supervisor spread and continuity, whole-day
alternation and department-wide mandatory placement order.
"""
from collections import Counter
from copy import deepcopy

import pytest

from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate
from packages.domain.weekly_rounds import current_round_proof, verified_rounds
from tests.golden_checks import feasible, place
from tests.test_ranked_turns_solver import (assert_apply_parity, every_partner, links, ranked_rule,  # noqa: F401
                                            supervising, supervision, three_duties)
from tests.scheduler_departments import apply


def requires(data, minimum, maximum, cap=4):
    for definition in [data['types'][data['shifts'][0]['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=minimum, maximum=maximum)
        definition['supervision'].update(trainees_per_supervisor=cap, require_pairing=True)


def policy(data, rule, *, severity='advisory', **scope):
    row = ranked_rule(data, 'x', [['x']])  # the stored record's shape; its rule is replaced
    return {**row, 'name': 'Synthetic ' + rule['kind'],
            'definition': {'severity': severity, 'strength': 'high', 'scope': scope, 'rule': rule}}


def stages(result):
    return [row['name'] for row in result['objectives']]


@pytest.mark.parametrize('minimum,maximum,needed', [(1, None, 0), (2, None, 3), (2, 4, 3)])
def test_a_ranked_line_never_creates_work_nothing_asked_for(supervision, minimum, maximum, needed):  # noqa: F811
    """The fixed supervisor already meets a minimum of one. Spare trainee capacity is not demand: with the ranked
    line the run places exactly as many people as without it, in the first tier only."""
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    requires(data, minimum, maximum)
    data['policies'] = []
    assert len(generate(data, 10, deterministic=True)['additions']) == needed
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert len(result['additions']) == needed
    assert sorted(Counter(links(draft, supervisor)).values()) == ([1, 2] if needed else [])
    assert set(links(draft, supervisor)) <= {a, b}
    assert stages(result).index('turn_volume') < stages(result).index('ranked_tier:1')
    assert_apply_parity(result, draft)


def test_saved_optional_work_is_kept_and_only_who_does_it_changes(supervision):  # noqa: F811
    """Two saved trainees on duties that need none: neither place is dropped, and the first tier takes both."""
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    requires(data, 1, None)
    seat = {'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}
    for duty, person in zip(data['shifts'], (c, d)):
        place(data, duty['id'], [seat, {'person_id': person, 'participation': 'trainee',
                                        'supervisor_person_id': supervisor}])
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    data['generation_options'] = {**(data.get('generation_options') or {}), 'mode': 'rebalance'}
    draft = feasible(data, generate(data, 10, deterministic=True))
    assert links(draft, supervisor) == sorted([a, b])


def shared(supervision, places):  # noqa: F811
    """Three duties, each with supervisors X and Y seated and `places` trainee places."""
    data, x, trainees = three_duties(supervision)
    source = deepcopy(supervision)[0]
    y = supervision[1]['p1']
    data['people'][y] = source['people'][y]
    requires(data, 2 + places, 2 + places)
    for duty in data['shifts']:
        place(data, duty['id'], [supervising(x), supervising(y)])
    return data, x, y, trainees


def per_duty(draft, supervisors):
    return [sorted(Counter(p['supervisor_person_id'] for p in s['participants'] if p.get('supervisor_person_id'))[x]
                   for x in supervisors) for s in draft['shifts']]


def test_an_even_split_between_supervisors_is_chosen_before_the_links_are_held(supervision):  # noqa: F811
    """Two places and two seated supervisors on each duty, with room for a pile: the even tie-break still gives each
    supervisor one, and the ranked line still gives every place to its first tier."""
    data, x, y, (a, b, c, d) = shared(supervision, 2)
    data['policies'] = [every_partner(data, [x, y], [[a, b], [c, d]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert per_duty(draft, [x, y]) == [[1, 1]] * 3
    assert Counter(links(draft, x) + links(draft, y)) == {a: 3, b: 3}
    order = stages(result)
    assert order.index('turn_volume') < order.index('turn_supervisors') < order.index('ranked_tier:1')
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_continuity_and_ranked_turns_on_the_same_duties(supervision, severity):  # noqa: F811
    """C, in the second tier, needs one pairing with an eligible supervisor. Mandatory continuity is a hard rule, so C
    has exactly one place and the first tier the other two; advisory continuity never outranks the strict order."""
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    continuity = policy(data, {'kind': 'supervision_continuity', 'minimum_pairings': 1, 'period_days': 7,
                               'same_supervisor': True, 'chain_rotations': True, 'supervisor_conditions': None},
                        severity=severity, conditions={'match': 'all', 'conditions': [
                            {'field': 'person_ids', 'op': 'any', 'values': [c]}]})
    first, last = (min(s['start'] for s in data['shifts'])[:10], max(s['start'] for s in data['shifts'])[:10])
    data['workspace'].update(starts_on=first)
    ranked = ranked_rule(data, supervisor, [[a, b], [c], [d]])
    data['policies'] = [continuity]
    alone = evaluate(data)
    assert any(f['code'] == 'SUPERVISION_CONTINUITY' for f in alone['findings']), (first, last)
    data['policies'] = [continuity, ranked]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    turns = Counter(links(draft, supervisor))
    assert turns == {a: 1, b: 1, c: 1} if severity == 'mandatory' else sorted(turns.items()) in (
        sorted({a: 2, b: 1}.items()), sorted({a: 1, b: 2}.items()))
    assert_apply_parity(result, draft)


def test_whole_day_alternation_yields_to_the_strict_order_on_the_same_duties(supervision):  # noqa: F811
    """Alternation gives the three days to three different people; the strict order keeps every lower tier out."""
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    alternation = policy(data, {'kind': 'duty_alternation', 'alternation_unit': 'day', 'sequence_starts_on': None,
                                'tolerance_percent': 0, 'tolerance_units': None, 'lead_only': False,
                                'priority_groups': []},
                         conditions={'match': 'all', 'conditions': [
                             {'field': 'person_ids', 'op': 'any', 'values': [a, b, c, d]}]})
    ranked = ranked_rule(data, supervisor, [[a, b], [c], [d]])
    data['policies'] = [alternation]
    alone = links(feasible(data, generate(data, 10, deterministic=True)), supervisor)
    assert len(alone) == len(set(alone)) == 3
    data['policies'] = [alternation, ranked]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert sorted(Counter(links(draft, supervisor)).values()) == [1, 2] and set(links(draft, supervisor)) == {a, b}
    assert stages(result).index('ranked_tier:1') < stages(result).index('duty_alternation')
    assert_apply_parity(result, draft)


def test_only_a_literal_optimal_or_decided_order_clears_a_current_check(supervision):  # noqa: F811
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    data['fingerprint'] = 'current'
    draft = apply(data, generate(data, 10, deterministic=True))
    check = evaluate(draft)
    assert verified_rounds(draft, check) and current_round_proof(draft, check)
    for changed in ({'ranked_turns': None}, {'_ranked_pending': True}, {'scope': 'partial'}, {'fingerprint': 'other'},
                    {'engine_version': 'other'}, {'findings': None},
                    *({'ranked_turns': {**check['ranked_turns'], 'reason': status}}
                      for status in ('FEASIBLE', 'INFEASIBLE', 'UNKNOWN', 'unknown_history', 'changed_links', None)),
                    *({'ranked_turns': {**check['ranked_turns'], 'decision': decision}}
                      for decision in ('avoidable', 'unverified', None))):
        assert not verified_rounds(draft, {**check, **changed}), changed
    # An empty fingerprint identifies nothing, even when both sides hold it.
    assert not verified_rounds({**draft, 'fingerprint': ''}, {**check, 'fingerprint': ''})

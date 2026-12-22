"""Ranked fair turns beside the rules #4022 added: share caps, closed sessions that count as work, quotas that leave out
fixed staff, and the weekly supervision spread (issue 3851). A ranked rule changes only who fills a place."""
from copy import deepcopy
from datetime import date, timedelta

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import BalanceGoal, PolicyDefinition
from packages.domain.cp_sat import generate
from packages.domain.validation import evaluate
from packages.domain.weekly_rounds import verified_rounds
from tests.golden_checks import feasible, place
from tests.ranked_turn_cases import links_of, quotas_read, solved
from tests.test_ranked_turns_generated import group_rule, one_duty, seat
from tests.scheduler_departments import apply
from tests.test_ranked_turns_solver import (assert_apply_parity, away, links, named, ranked_rows, ranked_rule,  # noqa: F401
                                            supervising, supervision, three_duties)
from tests.test_ranked_turns_only_who import SPREAD
from tests.test_ranked_turns_volume import policy


def stored(data, rule, scope=None, severity='mandatory'):
    return {**ranked_rule(data, 'x', [['x']]), 'name': 'Synthetic ' + rule['kind'], 'definition': PolicyDefinition.model_validate(
        {'severity': severity, 'scope': scope or {}, 'rule': rule}).model_dump(mode='json')}


def share_cap(data, people, day, share=.5):
    return stored(data, {
        'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share', 'distribution': 'share', 'period': 'rota',
        'share_bound': 'maximum', 'target_share': share, 'within': {'match': 'all', 'conditions': [
            {'field': 'date', 'op': 'is', 'value': day}]}}, {'conditions': named(people)})


def errors(check):
    return [f['code'] for f in check['findings'] if f['severity'] == 'error']


def test_the_order_never_breaks_a_mandatory_share_cap(supervision):  # noqa: F811
    """A is first in the order, but at most half of A's duties may fall on the first day: A alone there is illegal."""
    data, x, (a, b, c) = three_duties(supervision, 3)
    data['shifts'] = data['shifts'][:1]
    data['focus_ids'] = [data['shifts'][0]['id']]
    order = ranked_rule(data, x, [[a], [b, c]])
    data['policies'] = [order]
    assert links(feasible(data, generate(data, 10, deterministic=True)), x) == [a]
    data['policies'] = [order, share_cap(data, [a], data['shifts'][0]['start'][:10])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links(draft, x) in ([b], [c])
    assert_apply_parity(result, draft)
    # The same rota with A in the place breaks the cap, and the check says so; it is never the "better order".
    place(data, data['shifts'][0]['id'], [supervising(x), seat(a, x)])
    assert 'BALANCE_GOAL' in errors(evaluate(data))


def test_a_share_cap_lets_the_order_pair_a_capped_day_with_another(supervision):  # noqa: F811
    """With two duties A may take both (one of two on the first day is half), and the order gives A exactly that."""
    data, x, (a, b, c) = three_duties(supervision, 3)
    data['shifts'] = data['shifts'][:2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    data['policies'] = [ranked_rule(data, x, [[a], [b, c]]), share_cap(data, [a], data['shifts'][0]['start'][:10])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links(draft, x) == [a, a]
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('counts', [True, False])
def test_a_closed_session_is_a_turn_exactly_where_it_counts_as_work(supervision, counts):  # noqa: F811
    """A had a turn on a session that was closed. Where the closure rule counts it, the open turn is B's; it is also what
    the published history of the same rota counts. Where it does not, both start level and nothing is counted for A."""
    data, x, (a, b) = three_duties(supervision, 2)
    open_duty, closed = data['shifts'][:2]
    data['shifts'] = [open_duty, closed]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    place(data, closed['id'], [supervising(x), seat(a, x)])
    place(data, open_duty['id'], [supervising(x), seat(a, x)])
    data['shifts'][1].update(closed=True, cancelled=True)
    data['policies'] = [ranked_rule(data, x, [[a, b]]),
                        stored(data, {'kind': 'absence_closure', 'exclude_from_workload_targets': not counts})]
    assert evaluate(data)['ranked_turns']['decision'] == ('avoidable' if counts else 'proven')
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    turns = {row['person_id']: row['turns'] for row in result['validation']['ranked_turns']['rows']}
    if counts:
        assert links_of(draft['shifts'][0])[b] == x and turns == {a: 1, b: 1}
    else:
        assert sum(turns.values()) == 1
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('comparison', ['maximum', 'minimum'])
def test_a_quota_that_leaves_out_fixed_staff_still_binds_everyone_else(supervision, comparison):  # noqa: F811
    """The first tier may take every duty only while no quota stops it. X is on a fixed schedule and outside the quota."""
    data, x, (a, b, c) = three_duties(supervision, 3)
    data['shifts'][0]['series_snapshot'] = {'name': 'Synthetic fixed clinic', 'definition': {
        'usual_assignees_fixed': True, 'default_person_ids': [x]}}
    quotas_read(data)
    order = ranked_rule(data, x, [[a], [b, c]])
    data['policies'] = [order]
    assert links(feasible(data, generate(data, 10, deterministic=True)), x) == [a, a, a]
    data['policies'] = [order, stored(data, {
        'kind': 'block_quota', 'metric': 'duties', 'comparison': comparison, 'amount': 1, 'exclude_fixed_schedule': True,
        'starts_on': '2027-01-01', 'ends_on': '2027-01-10'})]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert links(draft, x) == sorted([a, b, c])  # one each; X has all three duties
    assert not errors(evaluate(draft))
    assert_apply_parity(result, draft)


def test_the_weekly_spread_settles_the_numbers_and_the_order_only_who(supervision):  # noqa: F811
    """Two supervisors and one trainee place on each of two duties. The spread gives each supervisor one, and the order
    keeps those numbers although one supervisor for both would serve its first tier no worse."""
    data, x, (a, b, c) = three_duties(supervision, 3)
    data['shifts'] = data['shifts'][:2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    y = 'ffffffff-0000-4000-8000-000000000001'
    data['people'][y] = {**deepcopy(data['people'][x]), 'id': y}
    for table in ('memberships', 'eligibilities', 'grants'):
        data[table].extend([{**r, 'id': r['id'][:-4] + 'ffff', 'person_id': y} for r in data[table] if r['person_id'] == x])
    data.pop('_person_rows', None)
    for definition in [data['types'][data['shifts'][0]['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=3, maximum=3)
    for duty in data['shifts']:
        place(data, duty['id'], [supervising(x), supervising(y)])
    named_early = policy(data, SPREAD)  # the search names links itself, so the weekly spread sees them
    plain, before = solved(data, [named_early])
    counts = lambda draft: sorted((len(links(draft, x)), len(links(draft, y))))
    assert counts(feasible(plain, before)) == [1, 1]
    data['policies'] = [named_early, ranked_rule(data, x, [[a], [b, c]], partners=named([x, y]))]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert counts(draft) == [1, 1] and sorted(links(draft, x) + links(draft, y)) == [a, a]
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('ignored', [{'exclude_fixed_schedule': True}, {'tolerance_percent': 0}, {'tolerance_units': 2}])
def test_a_ranked_rule_refuses_settings_it_would_ignore(ignored):
    rule = {'kind': 'balance_goal', 'metric': 'duties', 'service_ids': ['00000000-0000-4000-8000-000000000001'],
            'aim': 'tiered_turns', 'turn_period': 'rota', 'history_length': 0,
            'tiers': [named(['00000000-0000-4000-8000-000000000002'])]}
    BalanceGoal.model_validate(rule)
    with pytest.raises(ValidationError, match='no leeway or fixed-schedule exclusion'):
        BalanceGoal.model_validate({**rule, **ignored})


def test_a_group_order_replaces_a_supervisor_inside_the_share_cap(supervision):  # noqa: F811
    """X is first among the counted supervisors but capped out of this day, so Y keeps the place and the trainee."""
    data, duty, (x, y), (a, b) = one_duty(supervision, 2, 2, 2)
    place(data, duty['id'], [{'person_id': y, 'participation': 'supervisor', 'fixed': False}, seat(a, y)])
    data['policies'] = [group_rule(data, [x, y], [[x], [y]]), share_cap(data, [x], duty['start'][:10])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert set(links_of(draft['shifts'][0])) - {a, b} == {y}
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('breach', ['leave', 'share cap'])
@pytest.mark.parametrize('first', ['fixed person', 'others'])
def test_a_breach_in_fixed_work_is_reported_and_the_order_still_decides_the_rest(supervision, breach, first):  # noqa: F811
    """A is fixed on the first duty while on leave, or beyond a share cap. Nobody can change that, so it stays a named
    breach; the other two duties still follow the order, and the rule check answers as it does without the order."""
    data, x, (a, b, c) = three_duties(supervision, 3)
    duty = data['shifts'][0]
    place(data, duty['id'], [supervising(x), {**seat(a, x), 'fixed': True}])
    day, others = date.fromisoformat(duty['start'][:10]), []
    if breach == 'leave':
        away(data, a, day.isoformat(), (day + timedelta(days=1)).isoformat())
    else:
        others = [share_cap(data, [a], day.isoformat(), .25)]
    code = {'leave': 'UNAVAILABLE', 'share cap': 'BALANCE_GOAL'}[breach]
    order = ranked_rule(data, x, [[a], [b, c]] if first == 'fixed person' else [[b], [a, c]])
    checks = []
    for policies in (others, [*others, order]):
        check = generate({**data, 'policies': policies}, 10, feasibility_only=True)
        checks.append((check['status'], check['solver_status'], [row['code'] for row in check['fixed_breaches']]))
    assert checks[0] == checks[1]
    assert checks[0][:2] == ('candidate_feasible', 'FEASIBLE') and code in checks[0][2]

    data['policies'] = [*others, order]
    original = deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == original
    assert result['status'] == 'candidate_with_gaps' and [row['code'] for row in result['issues']] == [code]
    draft = apply(data, result)
    assert errors(evaluate(draft)) == errors(result['validation']) == [code]
    assert sorted(links(draft, x)) == sorted([a, *([a, a] if first == 'fixed person' else [b, b])])
    generated, check = result['validation']['ranked_turns'], evaluate(draft)
    applied = check['ranked_turns']
    assert (generated['decision'], generated['reason']) == (applied['decision'], applied['reason']) == ('proven', 'OPTIMAL')
    assert ranked_rows(generated) == ranked_rows(applied)
    assert not verified_rounds(draft, check)  # a proven order never clears a rota with another mandatory breach

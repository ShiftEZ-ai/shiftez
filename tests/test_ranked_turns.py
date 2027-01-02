"""Ranked fair turns read the saved rota the way the scheduler counts it (issue 3851).

Synthetic people A-D; ranks R1 (first tier) and R2 (second tier). No solver runs here.
"""
from copy import deepcopy

import pytest

from packages.contracts.schemas import RANKED_TURNS, PolicyDefinition
from packages.domain import fairness as f
from packages.domain import ranked_turns as r
from packages.domain.rule_lines import expand
from tests.test_engine_fairness_review import A, B, DEPT, POLICY, duty, uid, world

C, D, SUPERVISOR, CLINIC_A, CLINIC_B, R1, R2 = (uid(n) for n in range(60, 67))


def tier(rank):
    return {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [rank]}]}


def ranked(rule=None):
    definition = PolicyDefinition.model_validate({'severity': 'mandatory', 'rule': {
        'kind': 'balance_goal', 'metric': 'duties', 'service_ids': [CLINIC_A, CLINIC_B], 'turn_period': 'rota',
        'history_length': 0, 'aim': RANKED_TURNS, 'tiers': [tier(R1), tier(R2)], **(rule or {})}}).model_dump(mode='json')
    return {'id': POLICY, 'name': 'Synthetic ranked turns', 'department_id': DEPT, 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1, 'definition': definition}


def department(shifts, ranks=None, first='2026-10-01', last='2026-11-01'):
    data = world(shifts, first, last)
    people = (A, B, C, D)
    data['people'] = {pid: {'display_name': pid[-2:], 'tags': [], 'active': True} for pid in people}
    ranks = ranks or {A: R1, B: R1, C: R2, D: None}
    data['memberships'] = [{'person_id': pid, 'department_id': DEPT, 'category_id': rank, 'starts_on': '2020-01-01'}
                           for pid, rank in ranks.items() if not isinstance(rank, list)]
    for pid, rank in ranks.items():
        if isinstance(rank, list):  # [(rank, starts_on, ends_on)]
            data['memberships'] += [{'person_id': pid, 'department_id': DEPT, 'category_id': value,
                                     'starts_on': start, 'ends_on': end} for value, start, end in rank]
    data['categories'] = {R1: {'active': True}, R2: {'active': True}}
    data['services'] = {CLINIC_A: {'department_id': DEPT}, CLINIC_B: {'department_id': DEPT}}
    data['policies'] = [ranked()]
    return data


def rows(data):
    return sorted((pid[-2:], sid[-3:], tier) for policies in [r.ranked_goals(data)] for policy in policies
                  for _, sid, pid, tier in r.placements(data, policy, data['shifts']))


def test_a_duty_counts_once_in_its_service_group_and_tiers_read_the_rank_at_duty_time():
    both = duty(1, 5, [A], [CLINIC_A, CLINIC_B])
    elsewhere = duty(2, 6, [B], ['00000000-0000-4000-8000-00000000ffff'])
    promoted = duty(3, 20, [C], [CLINIC_A])
    data = department([both, elsewhere, promoted], {A: R1, B: R1, C: [(R2, '2020-01-01', '2026-10-15'),
                                                                     (R1, '2026-10-15', None)], D: R2})
    assert rows(data) == [(A[-2:], both['id'][-3:], 1), (C[-2:], promoted['id'][-3:], 1)]
    data['shifts'][2]['start'] = data['shifts'][2]['participants'][0]['start'] = '2026-10-10T08:00:00+00:00'
    data['shifts'][2]['end'] = data['shifts'][2]['participants'][0]['end'] = '2026-10-10T12:00:00+00:00'
    assert rows(data)[1][2] == 2


WEEKLY = {'turn_period': 'week', 'history_length': 28, 'history_unit': 'days'}


def ledger(data, policy, window, people=None, pairs=None, coverage='complete'):
    """Inject the published history the loader would read for one interval of one turn period."""
    key = f.goal_identity(r.probe(policy, window))
    data.setdefault('fairness_history', {})[key] = {'people': people or {}, 'pairs': pairs or {}, 'coverage': coverage}


def day(text):
    from datetime import date
    return date.fromisoformat(text)


def two_weeks(shifts, rule=WEEKLY, first='2026-10-12', last='2026-10-26'):
    data = department(shifts, first=first, last=last)
    data['policies'] = [ranked(rule)]
    return data, sorted(r.ranked_goals(data), key=lambda goal: goal['_period_override'])


def test_a_weekly_turn_period_resolves_its_dates_and_28_days_of_history():
    data, (week, following) = two_weeks([])
    assert r.resolved(data, week) == {'period': {'starts_on': '2026-10-12', 'ends_on': '2026-10-18'},
                                      'history': {'starts_on': '2026-09-14', 'ends_on': '2026-10-11'}}
    parts = r.windows(data, following)
    assert parts['period'] == (day('2026-10-19'), day('2026-10-26'))
    # Week two's history is published work before the rota plus this rota's own first week.
    assert (parts['external'], parts['inside'], parts['elapsed']) == (
        (day('2026-09-21'), day('2026-10-12')), (day('2026-10-12'), day('2026-10-19')), None)
    # The loader reads exactly the published intervals, each once and all before the rota.
    assert sorted(p['_period_override'] for p in r.history_probes(data, [week, following])) == [
        (day('2026-09-14'), day('2026-10-12')), (day('2026-09-21'), day('2026-10-12'))]


def timed(number, people, start, end):
    row = duty(number, 12, people, [CLINIC_A])
    row['start'], row['end'] = start, end
    for participant in row['participants']:
        participant.update(start=start, end=end)
    return row


def test_local_midnight_on_the_first_day_belongs_to_the_current_week():
    # Two hours east of UTC: local midnight on 12 October is 22:00 UTC on the 11th.
    midnight = timed(1, [A], '2026-10-11T22:00:00+00:00', '2026-10-12T02:00:00+00:00')
    before = timed(2, [B], '2026-10-11T21:00:00+00:00', '2026-10-11T21:59:00+00:00')
    data = department([midnight, before], first='2026-10-11', last='2026-10-26')
    data['organisation']['timezone'] = 'Etc/GMT-2'
    data['policies'] = [ranked(WEEKLY)]
    earlier, week, _ = sorted(r.ranked_goals(data), key=lambda goal: goal['_period_override'])
    assert week['_period_override'] == (day('2026-10-12'), day('2026-10-19'))
    assert [pid for _, _, pid, _ in r.placements(data, week, data['shifts'])] == [A]
    assert [pid for _, _, pid, _ in r.placements(data, earlier, data['shifts'])] == [B]
    # The duty before midnight is history for the current week, read once from this rota.
    assert [pid for _, _, pid in r.history_placements(data, week, data['shifts'])] == [B]


def test_a_week_one_change_moves_week_two_prior_for_the_same_supervisor_only():
    shifts = [duty(1, 13, [A], [CLINIC_A]), duty(2, 14, [A], [CLINIC_A]), duty(3, 20, [B], [CLINIC_A])]
    data, (week, following) = two_weeks(shifts)
    ledger(data, week, (day('2026-09-14'), day('2026-10-12')), {A: {'value': 1.0}})
    ledger(data, following, (day('2026-09-21'), day('2026-10-12')), {A: {'value': 1.0}})
    pool = r.pool_key(following)
    eligible = {(1, pool): [A, B]}
    seen = r.observed(data, [week, following], data['shifts'], eligible)['totals']
    assert (seen[1, pool, A], seen[1, pool, B]) == (
        {'prior': 3, 'earlier': 0, 'turns': 0}, {'prior': 0, 'earlier': 0, 'turns': 1})
    changed = deepcopy(data['shifts'])
    changed[1]['participants'][0]['person_id'] = B  # one first-week turn moves from A to B
    seen = r.observed(data, [week, following], changed, eligible)['totals']
    assert (seen[1, pool, A]['prior'], seen[1, pool, B]['prior']) == (2, 1)
    # No history: week two starts from nothing, whatever week one holds.
    data, (week, following) = two_weeks(shifts, {'turn_period': 'week', 'history_length': 0})
    seen = r.observed(data, [week, following], data['shifts'], {(1, r.pool_key(following)): [A, B]})['totals']
    assert seen[1, r.pool_key(following), A] == {'prior': 0, 'earlier': 0, 'turns': 0}
    assert r.history_probes(data, [week, following]) == []


def test_each_named_supervisor_keeps_its_own_count_and_zero_is_listed():
    x, y = SUPERVISOR, uid(70)
    rule = {**WEEKLY, 'metric': 'pair_exposure', 'pairing': 'supervised', 'service_ids': [],
            'partners': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [x, y]}]}}
    shifts = [duty(1, 13, [A], [CLINIC_A]), duty(2, 20, [B], [CLINIC_A])]
    for row in shifts:
        row['participants'][0]['supervisor_person_id'] = x
    data, (week, following) = two_weeks(shifts, rule)
    data['people'].update({pid: {'display_name': 'S', 'tags': [], 'active': True} for pid in (x, y)})
    for goal, window in ((week, ('2026-09-14', '2026-10-12')), (following, ('2026-09-21', '2026-10-12'))):
        ledger(data, goal, tuple(map(day, window)), pairs={A: {y: 2.0}})
    pools = {partner: r.pool_key(following, partner) for partner in (x, y)}
    eligible = {(1, pool): [A, B] for pool in pools.values()}
    seen = r.observed(data, [week, following], data['shifts'], eligible)['totals']
    # A's first-week link was with X; the two published links were with Y. Neither crosses over.
    assert seen[1, pools[x], A] == {'prior': 1, 'earlier': 0, 'turns': 0}
    assert seen[1, pools[y], A] == {'prior': 2, 'earlier': 0, 'turns': 0}
    assert seen[1, pools[y], B] == {'prior': 0, 'earlier': 0, 'turns': 0}


def test_a_midweek_start_counts_the_week_s_earlier_published_work_once():
    data, (week, following) = two_weeks([duty(1, 15, [A], [CLINIC_A])], first='2026-10-14')
    parts = r.windows(data, week)
    assert parts['period'] == (day('2026-10-12'), day('2026-10-19'))
    assert (parts['external'], parts['elapsed'], parts['inside']) == (
        (day('2026-09-14'), day('2026-10-12')), (day('2026-10-12'), day('2026-10-14')), None)
    ledger(data, week, parts['external'], {A: {'value': 2.0}})
    ledger(data, week, parts['elapsed'], {A: {'value': 1.0}, B: {'value': 1.0}})
    assert r.outside_turns(data, week, A) == (2, 1)
    eligible = {(1, r.pool_key(week)): [A, B]}
    seen = r.observed(data, [week], data['shifts'], eligible)['totals']
    assert seen[1, r.pool_key(week), A] == {'prior': 2, 'earlier': 1, 'turns': 1}
    assert r.total(seen[1, r.pool_key(week), A]) == 4 and r.total(seen[1, r.pool_key(week), B]) == 1


def test_future_turns_never_count_and_the_first_week_reads_no_later_work():
    data, (week, following) = two_weeks([duty(1, 13, [A], [CLINIC_A]), duty(2, 21, [A], [CLINIC_A])])
    ledger(data, week, (day('2026-09-14'), day('2026-10-12')))
    ledger(data, following, (day('2026-09-21'), day('2026-10-12')))
    eligible = {(1, r.pool_key(week)): [A], (1, r.pool_key(following)): [A]}
    seen = r.observed(data, [week, following], data['shifts'], eligible)['totals']
    assert seen[1, r.pool_key(week), A] == {'prior': 0, 'earlier': 0, 'turns': 1}
    assert seen[1, r.pool_key(following), A] == {'prior': 1, 'earlier': 0, 'turns': 1}
    assert all(p['_period_override'][1] <= day('2026-10-12') for p in r.history_probes(data, [week, following]))


@pytest.mark.parametrize('coverage', [None, 'missing', 'ambiguous'])
def test_missing_or_overlapping_history_is_unknown_and_never_proves(coverage):
    data, (week, _) = two_weeks([duty(1, 13, [A], [CLINIC_A])])
    if coverage:
        ledger(data, week, (day('2026-09-14'), day('2026-10-12')), {A: {'value': 0.0}}, coverage=coverage)
    assert r.outside_turns(data, week, A) == (None, 0)  # never read as zero
    pool = r.pool_key(week)
    seen = r.observed(data, [week], data['shifts'], {(1, pool): [A]})
    assert seen['totals'][1, pool, A]['prior'] is None and r.unknown_history(seen['totals'])
    # Even a fresh solver vector that matches the rota exactly does not prove an order with unknown history.
    values = r.stage_values(seen['tiers'], seen['levels'])
    found = []
    report = r.ranked_report(data, data['shifts'], [week], data['policies'], lambda *args, **kw: found.append(args[0]),
                             lambda: None, proof={'eligible': {(1, pool): [A]}, 'values': values})
    assert (report['decision'], report['reason']) == ('unverified', 'unknown_history')
    assert found == ['RANKED_FAIR_TURNS']
    assert report['rows'][0]['prior'] is None


def test_known_complete_history_proves_with_a_listed_zero():
    data, (week, _) = two_weeks([duty(1, 13, [A], [CLINIC_A])])
    ledger(data, week, (day('2026-09-14'), day('2026-10-12')), {A: {'value': 0.0}})
    pool = r.pool_key(week)
    seen = r.observed(data, [week], data['shifts'], {(1, pool): [A, B]})
    report = r.ranked_report(data, data['shifts'], [week], data['policies'], lambda *args, **kw: None, lambda: None,
                             proof={'eligible': {(1, pool): [A, B]},
                                    'values': r.stage_values(seen['tiers'], seen['levels'])})
    assert report['decision'] == 'proven'
    assert {row['person_id']: (row['prior'], row['turns']) for row in report['rows']} == {A: (0, 1), B: (0, 0)}
    assert report['pools'][0]['history'] == {'starts_on': '2026-09-14', 'ends_on': '2026-10-11'}


def test_ledger_coverage_needs_every_day_published_exactly_once():
    window = (day('2026-09-14'), day('2026-10-12'))
    spans = [(day('2026-09-01'), day('2026-09-28')), (day('2026-09-28'), day('2026-10-26'))]
    assert r.ledger_coverage(spans, window) == 'complete'
    assert r.ledger_coverage(spans[:1], window) == 'missing'
    assert r.ledger_coverage([spans[0], (day('2026-09-29'), day('2026-10-26'))], window) == 'missing'
    assert r.ledger_coverage([*spans, (day('2026-10-05'), day('2026-10-12'))], window) == 'ambiguous'
    assert r.ledger_coverage([], window) == 'missing'
    # Publications that only overlap outside the window are not ambiguous inside it.
    assert r.ledger_coverage([(day('2026-08-01'), day('2026-09-20')), (day('2026-09-01'), day('2026-10-12'))],
                             (day('2026-09-20'), day('2026-10-12'))) == 'complete'


def test_the_strict_order_is_never_a_weighted_fair_share_goal():
    data = department([duty(1, 5, [A], [CLINIC_A]), duty(2, 6, [A], [CLINIC_A])])
    assert f.goal_groups(data) == [] and len(f.goal_groups(data, ranked=True)) == 1
    assert len(f.goal_groups(data, ranked=None)) == 1
    found = []
    assert f.evaluate_goals(data, lambda code, *args, **kwargs: found.append(code)) == [] and not found


def test_turn_levels_keep_first_seen_stage_order_across_tiers_and_pools():
    totals = {
        (2, 'one', A): {'prior': None, 'earlier': 0, 'turns': 0},
        (1, 'one', B): {'prior': 0, 'earlier': None, 'turns': 1},
        (2, 'two', A): {'prior': 1, 'earlier': 1, 'turns': 0},
        (1, 'two', B): {'prior': 2, 'earlier': 1, 'turns': 1},
        (1, 'one', C): {'prior': 4, 'earlier': 0, 'turns': 0},
        (2, 'one', D): {'prior': None, 'earlier': 1, 'turns': 2},
    }
    original = deepcopy(totals)
    stages = r.stage_values([2, 0], r.turn_levels(totals))
    assert list(stages.items()) == [
        ('ranked_tier:1', 2), ('ranked_tier:2', 0),
        ('ranked_turns:1:1', -3), ('ranked_turns:2:1', -2), ('ranked_turns:2:2', -2),
        ('ranked_turns:1:2', -2), ('ranked_turns:1:3', -2), ('ranked_turns:1:4', -2),
        ('ranked_turns:2:3', -1),
    ]
    assert totals == original


def test_turn_levels_do_not_revisit_every_history_level_for_each_person():
    def lookups(people, history):
        probes = 0

        class Tier(int):
            def __hash__(self):
                nonlocal probes
                probes += 1
                return super().__hash__()

        tier = Tier(1)
        totals = {
            (tier, 'pool', pid): {'prior': history, 'earlier': 0, 'turns': 0}
            for pid in range(people)
        }
        probes = 0
        levels = r.turn_levels(totals)
        assert levels == {(1, level): people for level in range(1, history + 1)}
        return probes

    # Counting people and emitting levels should cost the sum of the two jobs.
    assert lookups(128, 180) <= lookups(128, 1) + lookups(1, 180)


def test_observed_vector_counts_zero_turns_and_the_first_tier_before_fallback():
    shifts = [duty(n, 5 + n, [pid], [CLINIC_A]) for n, pid in enumerate((A, B, A), 1)]
    data = department(shifts)
    [goal] = r.ranked_goals(data)
    pool = r.pool_key(goal)
    eligible = {(1, pool): [A, B], (2, pool): [C]}
    best = r.observed(data, [goal], shifts, eligible)
    assert best['tiers'] == [0, 0]
    assert best['totals'][2, pool, C] == {'prior': 0, 'earlier': 0, 'turns': 0}
    fallback = deepcopy(shifts)
    fallback[2]['participants'][0]['person_id'] = C
    worse = r.observed(data, [goal], fallback, eligible)
    assert worse['tiers'] == [1, 0]
    assert r.compare(r.stage_values(best['tiers'], best['levels']), r.stage_values(worse['tiers'], worse['levels'])) < 0


def catalogue_line(level='medium', aim=RANKED_TURNS):
    settings = {'balance_goal': {'metric': 'duties', 'service_ids': [CLINIC_A], 'aim': aim, 'period': 'rota',
                                 **({'tiers': [tier(R1)], 'turn_period': 'rota', 'history_length': 0}
                                    if aim == RANKED_TURNS else {})}}
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'id': 'fair_share', 'catalogue_version': 2, 'settings': settings,
        'lines': [{'id': uid(90), 'numbers': {'apply': {'value': None, 'level': level}}}]}}).model_dump(mode='json')
    return {'id': POLICY, 'name': 'Synthetic ranked line', 'department_id': DEPT, 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None, 'revision': 1, 'definition': definition}


def test_a_catalogue_line_expands_to_one_strict_order_without_strength():
    [copy] = expand(catalogue_line())
    assert (copy['definition']['severity'], copy['definition']['strength']) == ('mandatory', 'medium')
    assert copy['definition']['rule']['aim'] == RANKED_TURNS
    [advisory] = expand(catalogue_line(aim='equal_share'))
    assert advisory['definition']['severity'] == 'advisory'
    with pytest.raises(ValueError, match='strict order'):
        expand(catalogue_line(level='off'))


def test_counted_places_are_held_on_each_duty_and_the_model_gains_nothing_before_that():
    from ortools.sat.python import cp_model
    shifts = [duty(1, 13, [], [CLINIC_A]), duty(2, 14, [], [CLINIC_A])]
    data = department(shifts)
    [goal] = r.ranked_goals(data)
    model = cp_model.CpModel()
    keys = [(row['id'], pid) for row in shifts for pid in (A, C)]
    choices = {key: model.new_bool_var('choice') for key in keys}
    times = {row['id']: row for row in shifts}
    participants = {key: {'start': times[key[0]]['start'], 'end': times[key[0]]['end']} for key in keys}
    stages, _, places, eligible, people = r.compile_ranked(data, times, set(times), [goal], choices, {}, participants,
                                                           lambda: None)
    # Each duty keeps its own total: the order never moves a place between duties, however equal they are.
    assert {key: len(terms) for key, terms in places.items()} == {(r.pool_key(goal), row['id']): 2 for row in shifts}
    held = r.held_places(data, times, [goal], places, choices, {}, participants, set(times))
    assert sorted(sorted(term.name + str(term.index) for term in terms) for terms in held) == sorted(
        2 * [sorted('choice' + str(choices[row['id'], pid].index) for pid in (A, C)) for row in shifts])
    assert len(model.proto.variables) == 4 and not model.proto.constraints
    levels, added = r.level_terms(model, people)
    assert set(levels) == {name for name, _ in stages if name.startswith('ranked_turns:')} and len(added) == 2
    assert eligible == {(1, r.pool_key(goal)): [A], (2, r.pool_key(goal)): [C]}
    names = [name for name, _ in stages]
    # Everyone is in tier 1 or 2, so only the tier-1 count is searched; the tier-2 count is a constant zero.
    assert names[0] == 'ranked_tier:1' and 'ranked_tier:2' not in names


def test_closed_or_cancelled_duties_never_count_and_a_split_duty_counts_once():
    open_duty, closed, cancelled = duty(1, 13, [A], [CLINIC_A]), duty(2, 14, [B], [CLINIC_A]), duty(3, 15, [B], [CLINIC_A])
    closed['closed'], cancelled['cancelled'] = True, True
    split = duty(4, 16, [B], [CLINIC_A])
    part = split['participants'][0]
    part['segments'] = [{'start': '2026-10-16T08:00:00+00:00', 'end': '2026-10-16T09:00:00+00:00'},
                        {'start': '2026-10-16T10:00:00+00:00', 'end': '2026-10-16T12:00:00+00:00'}]
    data = department([open_duty, closed, cancelled, split])
    [goal] = r.ranked_goals(data)
    assert sorted((pid, sid) for _, sid, pid, _ in r.placements(data, goal, data['shifts'])) == sorted(
        [(A, open_duty['id']), (B, split['id'])])


def test_independent_service_groups_keep_independent_orders():
    first = ranked({'service_ids': [CLINIC_A], 'tiers': [tier(R1)]})
    second = {**ranked({'service_ids': [CLINIC_B], 'tiers': [tier(R2), tier(R1)]}), 'id': uid(91)}
    data = department([duty(1, 13, [A], [CLINIC_A]), duty(2, 14, [A], [CLINIC_B])])
    data['policies'] = [first, second]
    goals = r.ranked_goals(data)
    assert len({r.pool_key(goal) for goal in goals}) == 2
    tiers = {goal['id']: [tier_ for _, _, _, tier_ in r.placements(data, goal, data['shifts'])] for goal in goals}
    # The same person is tier 1 for clinic A's order and tier 2 for clinic B's: each group keeps its own priorities.
    assert tiers == {POLICY: [1], uid(91): [2]}


def test_no_eligible_person_reports_the_place_as_a_fallback_outside_every_tier():
    data = department([duty(1, 13, [D], [CLINIC_A])])  # D holds no rank in any tier
    [goal] = r.ranked_goals(data)
    seen = r.observed(data, [goal], data['shifts'], {})
    assert seen['tiers'] == [1, 1]
    report = r.ranked_report(data, data['shifts'], [goal], data['policies'], lambda *args, **kw: None, lambda: None,
                             proof={'eligible': {}, 'values': r.stage_values(seen['tiers'], seen['levels'])})
    assert report['decision'] == 'proven'
    [row] = report['rows']  # D's place is listed as a fallback outside every tier, with no compared counts
    assert (row['person_id'], row['tier'], row['prior'], row['links'][0]['reason']) == (D, None, None, 'fallback')
    # Nobody in a tier and nothing counted: the strict order has nothing to decide.
    empty = department([duty(1, 13, [], [CLINIC_A])])
    [goal] = r.ranked_goals(empty)
    report = r.ranked_report(empty, empty['shifts'], [goal], empty['policies'], lambda *args, **kw: None, lambda: None,
                             proof={'eligible': {}, 'values': {}})
    assert (report['decision'], report['reason']) == ('not_applicable', 'no_counted_places')


def test_a_midweek_rank_change_is_compared_once_with_each_place_at_its_own_duty_time_tier_and_rank():
    from ortools.sat.python import cp_model
    before, after = duty(1, 13, [C], [CLINIC_A]), duty(2, 16, [C], [CLINIC_A])
    data = department([before, after], {A: R1, B: R1, C: [(R2, '2020-01-01', '2026-10-15'), (R1, '2026-10-15', None)],
                                         D: R2})
    [goal] = r.ranked_goals(data)
    pool = r.pool_key(goal)
    model, times = cp_model.CpModel(), {row['id']: row for row in data['shifts']}
    keys = [(sid, pid) for sid in times for pid in (A, C)]
    choices = {key: model.new_bool_var('choice') for key in keys}
    participants = {key: {'start': times[key[0]]['start'], 'end': times[key[0]]['end']} for key in keys}
    stages, constants, _, eligible, people = r.compile_ranked(data, times, set(times), [goal], choices, {}, participants,
                                                             lambda: None)
    # C is in tier 2 on the 13th and tier 1 on the 16th: compared once, in tier 1, beside the zero-turn peer A.
    assert eligible == {(1, pool): [A, C]}
    levels, _ = r.level_terms(model, people)
    level_credits = [len(levels[name]) for name, _ in stages if name.startswith('ranked_turns:')]
    assert level_credits and all(count <= 2 for count in level_credits)  # one credit per person per level, never per tier
    seen = r.observed(data, [goal], data['shifts'], eligible)
    assert list(seen['totals']) == [(1, pool, A), (1, pool, C)]
    report = r.ranked_report(data, data['shifts'], [goal], data['policies'], lambda *args, **kw: None, lambda: None,
                             proof={'eligible': eligible, 'values': r.stage_values(seen['tiers'], seen['levels'])})
    rows = {row['person_id']: row for row in report['rows']}
    assert len(report['rows']) == 2 and rows[A]['turns'] == 0 and rows[A]['links'] == []
    assert rows[C]['tier'] == 1 and rows[C]['rank_category_id'] is None  # the rank changed between the two places
    assert [(link['shift_id'], link['tier'], link['rank_category_id']) for link in rows[C]['links']] == [
        (before['id'], 2, R2), (after['id'], 1, R1)]
    # The tier-2 place is a fallback while A (tier 1) took nothing: what happened, for the proof to judge rota-wide.
    assert [link['reason'] for link in rows[C]['links']] == ['fallback', 'repeat']

"""One monthly, quarterly or yearly Fair share rule is a goal for each period of the rota, and goals read together with
one cache answer exactly as goals read alone (#5157)."""
from copy import deepcopy
from datetime import date

import pytest

from packages.domain import fairness as f
from packages.domain.fairness_distribution import greedy_goals, marginal_priority
from packages.domain.score import schedule_score
from packages.domain.validation import evaluate
from tests.test_engine_fairness_review import A, B, T, duty, policy, world
from tests.test_fairness_context_cache import modern

# period: the rota's first day and end, the first day of its second period, and one duty day in each period
ROTAS = {'month': ('2026-10-19', '2026-11-16', '2026-11-01', '2026-10-20', '2026-11-10'),
         'quarter': ('2026-09-14', '2026-10-12', '2026-10-01', '2026-09-15', '2026-10-06'),
         'year': ('2026-12-14', '2027-01-11', '2027-01-01', '2026-12-15', '2027-01-05')}


def rota(period, *, second=1):
    """A belongs to the first period only and B to the second. A has one duty there, B has `second` of them."""
    first, last, change, early, late = ROTAS[period]
    data = modern(world([duty(1, early, [A]), *(duty(2 + n, late, [B]) for n in range(second))], first, last))
    for row in data['memberships']:
        row.update({'ends_on': change} if row['person_id'] == A else {'starts_on': change})
    return data


def shared(data):
    return {**data, '_distribution_cache': {}}


def monthly(data, **rule):
    data['policies'] = [policy({'metric': 'duties', 'period': 'month', **rule})]
    return data


@pytest.mark.parametrize('order', [1, -1], ids=['first period first', 'second period first'])
@pytest.mark.parametrize('period', ROTAS)
def test_each_period_of_a_rule_keeps_its_own_people_dates_and_shares(period, order):
    data = rota(period)
    data['policies'] = [policy({'metric': 'duties', 'period': period})]
    untouched = deepcopy(data)
    groups = f.goal_groups(data)[::order]
    alone = [f.goal_report(data, f.comparison_goal(group)) for group in groups]
    assert [[(row['person_id'], row['actual'], row['expected']) for row in report['people']] for report in alone] == [
        [(A, 1, 1)], [(B, 1, 1)]][::order]
    assert [report['period_start'] for report in alone][::order][1] == ROTAS[period][2]
    together = shared(data)
    assert [f.goal_people(together, goal)['who'] for [goal] in groups] == [[A], [B]][::order]
    assert f.goal_reports(shared(data), groups) == alone
    assert data == untouched


@pytest.mark.parametrize('period', ROTAS)
def test_the_cache_key_names_the_period_and_equal_goals_still_share_it(period):
    data = shared(rota(period))
    data['policies'] = [policy({'metric': 'duties', 'period': period})]
    [first], [second] = f.goal_groups(data)
    assert f._goal_context_key(data, first) != f._goal_context_key(data, second)
    assert f._goal_context_key(data, second) == f._goal_context_key(data, deepcopy(second))


def test_a_comparison_of_several_lines_keeps_the_period_of_its_sources():
    data = rota('month')
    lines = [policy({'metric': 'duties', 'period': 'month'}, {'person_ids': [pid]}) for pid in (A, B)]
    october = f.comparison_goal(lines)
    november = f.comparison_goal([{**line, '_period_override': (date(2026, 11, 1), date(2026, 12, 1))} for line in lines])
    together = shared(data)
    assert f._goal_context_key(together, october) != f._goal_context_key(together, november)
    reports = [f.goal_report(together, goal) for goal in (october, november)]
    assert reports == [f.goal_report(data, goal) for goal in (october, november)]
    assert [[row['person_id'] for row in report['people']] for report in reports] == [[A], [B]]


def test_the_cache_key_names_the_compared_audience():
    """A person's copy of a line keeps the goal ID, and so the history, of the audience it is compared with."""
    data = rota('month')
    goals = [{**policy({'metric': 'duties', 'period': 'month'}), '_comparison_scope': scope}
             for scope in ([['ranks'], []], [['clinics'], ['ranks']])]
    together = shared(data)
    assert len({f._goal_context_key(together, goal) for goal in goals}) == 2
    assert [f.goal_report(together, goal)['goal_id'] for goal in goals] == [f.goal_identity(goal) for goal in goals]


def test_a_mandatory_monthly_share_limit_is_checked_in_the_second_month():
    data = rota('month', second=2)
    monthly(data, distribution='share', share_bound='maximum', target_share=.5, within={
        'conditions': [{'field': 'assignment_type_ids', 'values': [T]}]})
    data['policies'][0]['definition']['severity'] = 'mandatory'
    data['shifts'][0]['participants'] = []  # nobody is over the limit in October

    def breaches(snapshot):
        found = []
        f.evaluate_goals(snapshot, lambda code, *args, **extra: found.append((code, extra['person'], extra['severity'])))
        return found

    assert breaches(data) and {person for _, person, _ in breaches(data)} == {B}
    assert breaches(shared(data)) == breaches(data)


def test_basic_scheduling_weighs_a_duty_by_the_goal_of_its_own_month():
    data = monthly(rota('month'), aim='target', amount=4, optimize_greedy=True)
    data['shifts'][1]['participants'] = []
    [shift], [person] = data['shifts'][1:], duty(2, ROTAS['month'][4], [B])['participants']
    data['_distribution_revision'], goals = 0, greedy_goals(data)
    assert len(goals) == 2
    alone = sum(marginal_priority(shared(data), shift, person, goals=[goal]) for goal in goals)
    assert alone > 0
    together = shared(data)
    for goal in goals:  # a run has already read October's goal when it reaches November
        f.goal_report(together, goal)
    assert marginal_priority(together, shift, person, goals=goals) == alone


def test_the_check_and_score_of_a_rota_over_two_months_equal_a_read_without_a_cache(h):
    leaver, joiner = h.seed['people'][:2]
    h.policy({'kind': 'balance_goal', 'metric': 'duties', 'period': 'month', 'aim': 'target', 'amount': 20,
              'tolerance_percent': 0, 'tolerance_units': 0}, {'person_ids': [leaver, joiner]}, severity='advisory')
    workspace = h.workspace(start='2026-10-26', end='2026-11-09')
    for day in ('2026-10-27', '2026-11-03'):
        workspace = h.shift(workspace, start=f'{day}T08:00:00+01:00', end=f'{day}T12:00:00+01:00', people=[])['workspace']
    data = h.snapshot(workspace)
    data['memberships'] = [{**row, **({'ends_on': '2026-11-01'} if row['person_id'] == leaver else
                                      {'starts_on': '2026-11-01'} if row['person_id'] == joiner else {})}
                           for row in data['memberships']]
    plain, cached = evaluate(data), evaluate(shared(data))
    monthly_goals = [goal for goal in plain['goals'] if goal['period'] == 'month']
    assert [[row['person_id'] for row in goal['people']] for goal in monthly_goals] == [[leaver], [joiner]]
    assert cached['goals'] == plain['goals']
    assert cached['findings'] == plain['findings']
    assert schedule_score(shared(data), cached) == schedule_score(data, plain)

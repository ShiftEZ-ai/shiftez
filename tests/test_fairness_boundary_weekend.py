"""One weekend worked across two consecutive rotas is one weekend in a goal that covers both (#4822).

The published rota's history and the new rota's own count, the solver and a greedy trial must agree on it, for every
configured weekend. Synthetic data only.
"""
import json
from copy import deepcopy
from datetime import date

import pytest
from ortools.sat.python import cp_model

from packages.domain import fairness as f
from packages.domain.cp_sat_goals import add_balance_goals, add_score_goals
from packages.domain.fairness_distribution import people_marginal_cost
from tests.test_engine_fairness_boundaries import read_history
from tests.test_engine_fairness_review import A, B, duty, policy, uid, world
from tests.test_fairness_dashboard import session
from tests.test_weighted_goals import STRENGTHS, assert_losses, report_losses, solver_losses

CLINIC = uid(40)
YEAR_BACK = {'period': 'rolling', 'period_months': 12}
FRI_SAT, SAT_SUN, SUN_MON = ({'weekend_start': start, 'weekend_days': 2} for start in (4, 5, 6))
# weekend -> the day worked in the published rota, the new rota's first day (worked too), its last day (exclusive)
SPLITS = {
    'fri-sat': (FRI_SAT, '2026-07-31', '2026-08-01', '2026-09-01'),
    'sat-sun': (SAT_SUN, '2026-08-01', '2026-08-02', '2026-08-30'),
    'sun-mon': (SUN_MON, '2026-08-02', '2026-08-03', '2026-08-31'),
}
# The ledger supplies a plain goal's history; a goal limited to a clinic reads the published duties themselves.
SCOPES = {'ledger': {}, 'published-duties': {'conditions': {'conditions': [
    {'field': 'service_ids', 'op': 'any', 'values': [CLINIC]}]}}}


def on(number, day, people=()):
    return duty(number, day, people, [CLINIC])


def night(number, start_day, end_day, people):
    shift = on(number, start_day, people)
    for row in (shift, *shift['participants']):
        row.update(start=start_day + 'T20:00:00+00:00', end=end_day + 'T08:00:00+00:00')
    return shift


def rotas(rule, published, planned, first, last, scope=None):
    """The new rota's facts with the history of the rota published up to its first day, and its weekend goal."""
    from packages.contracts.schemas import PolicyDefinition
    before = world(published, '2026-07-01', first)
    if scope:
        definition = PolicyDefinition.model_validate(
            {'severity': 'advisory', 'scope': scope, 'rule': {'kind': 'balance_goal', 'metric': 'weekends', **rule}},
            context={'historical': True, 'resolved_catalogue_line': True},
        ).model_dump(mode='json')
        goal = {**policy({'metric': 'weekends', **rule}), 'definition': definition}
    else:
        goal = policy({'metric': 'weekends', **rule}, scope)
    data = world(planned, first, last)
    data['policies'] = [goal]
    data['fairness_history'] = read_history(data, [goal], before)
    return data, goal


def counts(data, goal, person=A):
    row = next(row for row in f.goal_report(data, goal)['people'] if row['person_id'] == person)
    return row['prior'], row['planned'], row['actual']


@pytest.mark.parametrize('scope', SCOPES.values(), ids=list(SCOPES))
@pytest.mark.parametrize('period', [YEAR_BACK, {'period': 'year'}], ids=['12-months', 'calendar-year'])
@pytest.mark.parametrize('case', SPLITS.values(), ids=list(SPLITS))
def test_weekend_split_between_two_rotas_counts_once(case, period, scope):
    shape, worked, first, last = case
    data, goal = rotas({**period, **shape}, [on(1, worked, [A])], [on(2, first, [A, B])], first, last, scope)
    before = deepcopy(data)
    assert counts(data, goal) == (1, 0, 1)
    # Whoever worked only the second day has that weekend from this rota.
    assert counts(data, goal, B) == (0, 1, 1)
    assert data == before
    assert json.loads(json.dumps(data['fairness_history'])) == data['fairness_history']


def test_only_the_shared_weekend_is_left_out():
    # An earlier weekend in the history and a later one in the rota both still count.
    data, goal = rotas({**YEAR_BACK, **FRI_SAT}, [on(1, '2026-07-10', [A]), on(2, '2026-07-31', [A])],
                       [on(3, '2026-08-01', [A]), on(4, '2026-08-07', [A])], '2026-08-01', '2026-09-01')
    assert counts(data, goal) == (2, 1, 3)
    # An earlier weekend alone never hides the one at the boundary.
    data, goal = rotas({**YEAR_BACK, **FRI_SAT}, [on(1, '2026-07-10', [A])], [on(3, '2026-08-01', [A])],
                       '2026-08-01', '2026-09-01')
    assert counts(data, goal) == (1, 1, 2)


@pytest.mark.parametrize('scope', SCOPES.values(), ids=list(SCOPES))
@pytest.mark.parametrize('shape,later', [(FRI_SAT, '2026-08-01'), (SAT_SUN, '2026-08-02')], ids=['fri-sat', 'sat-sun'])
def test_night_into_the_new_rota_and_a_duty_that_weekend_count_once(shape, later, scope):
    data, goal = rotas({**YEAR_BACK, **shape}, [night(1, '2026-07-31', '2026-08-01', [A])], [on(2, later, [A])],
                       '2026-08-01', '2026-09-01', scope)
    assert counts(data, goal)[2] == 1


def test_calendar_month_goal_counts_the_weekend_in_each_month():
    data, goal = rotas({'period': 'month', **FRI_SAT}, [on(1, '2026-07-31', [A])], [on(2, '2026-08-01', [A])],
                       '2026-08-01', '2026-09-01')
    assert counts(data, goal) == (0, 1, 1)
    july = world([on(1, '2026-07-31', [A])], '2026-07-01', '2026-08-01')
    assert counts(july, goal) == (0, 1, 1)
    # The same inside one rota that covers both months: each month is its own comparison.
    both = world([on(1, '2026-07-31', [A]), on(2, '2026-08-01', [A])], '2026-07-15', '2026-08-15')
    both['policies'] = [goal]
    both['fairness_history'] = read_history(both, [goal], world([], '2026-07-01', '2026-07-15'))
    reports = f.goal_reports(both)
    assert [next(row['actual'] for row in report['people'] if row['person_id'] == A) for report in reports] == [1, 1]


def saturday_rota(people=()):
    """A worked Friday 31 July and B an earlier weekend: one each, and one Saturday still to give."""
    return rotas({**YEAR_BACK, **FRI_SAT, 'aim': 'target', 'amount': 1, 'tolerance_percent': 0, 'tolerance_units': 0},
                 [on(1, '2026-07-31', [A]), on(2, '2026-07-10', [B])], [on(3, '2026-08-01', people)],
                 '2026-08-01', '2026-09-01')


@pytest.mark.parametrize('production', [True, False], ids=['score-goals', 'balance-goals'])
def test_auto_schedule_gives_saturday_to_whoever_worked_friday(production):
    data, _ = saturday_rota()
    [shift] = data['shifts']
    model = cp_model.CpModel()
    choices = {(shift['id'], pid): model.new_bool_var(pid) for pid in (A, B)}
    participants = {key: {'person_id': key[1], 'start': shift['start'], 'end': shift['end']} for key in choices}
    model.add_exactly_one(choices.values())
    args = model, data, choices, participants, {}, {}, set(data['focus_ids']), STRENGTHS
    model.minimize(sum(loss for _, loss in add_score_goals(*args)) if production else sum(add_balance_goals(*args)[0]))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(model) == cp_model.OPTIMAL
    assert solver.objective_value == 0  # nobody is over one weekend
    assert [solver.value(choices[shift['id'], pid]) for pid in (A, B)] == [1, 0]


@pytest.mark.parametrize('person,total', [(A, 1), (B, 2)], ids=['worked-friday', 'worked-an-earlier-weekend'])
def test_solver_and_report_give_the_same_loss(person, total):
    data, goal = saturday_rota([person])
    assert counts(data, goal, person)[2] == total
    assert_losses(solver_losses(data), report_losses(data))


def test_greedy_trial_charges_only_a_new_weekend():
    data, goal = saturday_rota()
    data.update(_distribution_goals=[goal], _distribution_cache={}, _distribution_revision=0)
    [shift] = data['shifts']
    cost = {pid: people_marginal_cost(data, goal, shift, {'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                                                          'overtime': False}) for pid in (A, B)}
    assert cost[A] == 0 < cost[B]


def test_goal_and_distribution_agree_after_publication(h):
    from packages.domain.validation import evaluate

    person = h.seed['people'][0]
    saved = h.policy({'kind': 'balance_goal', 'metric': 'weekends', **YEAR_BACK, **FRI_SAT}, {'person_id': person},
                     severity='advisory')
    h.publish(session(h, h.workspace('Friday', '2026-10-09', '2026-10-10'), 9, [person]))
    saturday = session(h, h.workspace('Saturday', '2026-10-10', '2026-10-11'), 10, [person])
    data = h.snapshot(saturday)
    goal = next(goal for goal in f.balance_goals(data) if goal['id'] == saved['id'])
    assert counts(data, goal, person) == (1, 0, 1)
    assert f.open_weekends(data, goal) == {person: date(2026, 10, 9)}
    evaluated = evaluate(data)
    report = next(report for report in evaluated['goals'] if report['goal_id'] == f.goal_identity(goal))
    assert next(row['actual'] for row in report['people'] if row['person_id'] == person) == 1
    h.publish(saturday)
    shown = h.get('coordinator', '/api/fairness/distribution?metric=weekends&starts_on=2026-10-01&ends_on=2026-11-01')
    assert next(row['value'] for row in shown['people'] if row['person_id'] == person) == 1

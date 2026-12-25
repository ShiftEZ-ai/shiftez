"""Mandatory rolling limits: a small model with exactly the schedules of the full one, and of the validator."""
import copy
import uuid
from datetime import datetime, timedelta
from itertools import product
from random import Random

from ortools.sat.python import cp_model
import pytest

from packages.domain import cp_sat_workload
from packages.domain.cp_sat import generate, keep_no_worse
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.scheduler_departments import department
from tests.test_engine_workload_review import POLICY, one_person, policy

ZONES = ('America/New_York', 'Europe/Berlin', 'Africa/Johannesburg')
# Both clock changes of the autumn fall inside the generated days.
FIRST = {'America/New_York': '2026-10-30T00:00:00+00:00', 'Europe/Berlin': '2026-10-23T00:00:00+00:00',
         'Africa/Johannesburg': '2026-10-04T00:00:00+00:00'}


add_workload_limits = cp_sat_workload.add_workload_limits


def full_form(model, data, by_person, pairings, penalise, *, allowance=None):
    """Every window with its switches: a caller that measures each window by itself keeps the full form."""
    add_workload_limits(model, data, by_person, pairings, penalise, allowance=allowance or (lambda ceiling: 0))


def base(h):
    workspace = h.shift(h.workspace(), people=[h.seed['people'][0]])['workspace']
    data = one_person(h.snapshot(workspace), h.seed['people'][0])
    data['availability'] = []
    return data


def random_case(original, rng, *, complications=True, size=9):
    """One person's possible duties (some already kept, outside the rota or in both pay forms) under one limit."""
    data = copy.deepcopy(original)
    template, = data['shifts']
    participant, = template['participants']
    zone = data['organisation']['timezone'] = rng.choice(ZONES)
    first = datetime.fromisoformat(FIRST[zone])
    data['shifts'], data['focus_ids'], rows, editable = [], [], [], set()
    for n in range(rng.randint(3, size)):
        # Quarter-hour steps on a coarse grid give many equal and touching ends; some duties outlast a one-day window.
        start = first + timedelta(hours=rng.randrange(0, 144, rng.choice((1, 4, 12))), minutes=rng.choice((0, 0, 15)))
        end = start + timedelta(hours=rng.choice((1, 4, 8, 12, 12, 24, 30, 54)))
        kind = rng.choice(('open',) * 8 + ('kept', 'outside', 'readonly')) if complications else 'open'
        shift = {**copy.deepcopy(template), 'id': f'duty-{n}', 'start': start.isoformat(), 'end': end.isoformat(),
                 'participants': []}
        data['shifts'].append(shift)
        if kind != 'outside':
            data['focus_ids'].append(shift['id'])
        if kind in ('open', 'kept'):
            editable.add(shift['id'])
        for overtime in (False, True) if kind == 'open' and rng.random() < .3 else (rng.random() < .2,):
            rows.append((shift, {**participant, 'id': f'{shift["id"]}:{overtime}', 'shift_id': shift['id'],
                                 'start': shift['start'], 'end': shift['end'], 'overtime': overtime}, kind))
    hours = rng.random() < .5
    days = rng.choice((1, 1, 2, 3, 5))
    rule = ({'kind': 'max_hours', 'hours': rng.choice((0, 4, 8, 12, 12.5, 20, 30, 40))} if hours
            else {'kind': 'max_duties', 'maximum': rng.choice((0, 1, 1, 2, 2, 3))})
    rule.update(window='rolling', window_days=days, include_overtime=rng.random() < .8)
    scope, exceptions = {}, False
    if complications:
        if not hours and rng.random() < .15:
            rule['group_by'] = 'weekday'
        if rng.random() < .3:
            scope = rng.choice(({'weekdays': [0, 1, 5, 6]}, {'start_time': '08:00', 'end_time': '20:00'}))
        exceptions = rng.random() < .3
    data['policies'] = [policy(data, rule, scope, exceptions=exceptions)]
    if complications and rng.random() < .2:
        data['policies'][0]['starts_on'] = (first + timedelta(days=2)).date().isoformat()
    if exceptions:
        day = first.date() + timedelta(days=rng.randrange(5))
        data['exceptions'] = [{'id': 'approved', 'status': 'approved', 'policy_id': POLICY, 'policy_revision': 1,
            'person_id': participant['person_id'], 'starts_on': day.isoformat(),
            'ends_on': (day + timedelta(days=rng.randint(1, 5))).isoformat()}]
    if complications and rng.random() < .15:
        start = first + timedelta(hours=rng.randrange(144))
        data['availability'] = [{'id': 'elsewhere', 'person_id': participant['person_id'], 'kind': 'external_commitment',
            'start': start.isoformat(), 'end': (start + timedelta(hours=8)).isoformat()}]
    data['_generation_editable'] = editable
    return data, rows


def compiled(add_limits, data, rows, *, loosen=False):
    """The workload model of one person, with the exclusions of overlapping work that cp_sat always adds."""
    model, data = cp_model.CpModel(), copy.deepcopy(data)
    entries = [(shift, participant, aware(shift['start']), aware(shift['end']),
                model.new_bool_var(participant['id']) if kind == 'open' else model.new_constant(1))
               for shift, participant, kind in rows]
    choices = [row[4] for row in entries]
    focus = set(data['focus_ids'])
    for i, (s, _, a, b, x) in enumerate(entries):
        for t, _, c, d, y in entries[:i]:
            if a < d and c < b and (s['id'] in focus or t['id'] in focus):
                model.add_at_most_one([x, y])
    limits = len(model.proto.constraints)
    add_limits(model, data, {rows[0][1]['person_id']: sorted(entries, key=lambda row: (row[2], row[3]))}, {},
               lambda *args: None)
    if loosen:
        keep_no_worse(model, set())
    return model, choices, list(model.proto.constraints)[limits:]


class Rosters(cp_model.CpSolverSolutionCallback):
    def __init__(self, choices):
        super().__init__()
        self.choices, self.found = choices, set()

    def on_solution_callback(self):
        self.found.add(tuple(self.value(x) for x in self.choices))


def rosters(model, choices):
    """Every selection of duties the model allows, and the solver's own status."""
    solver, collect = cp_model.CpSolver(), Rosters(choices)
    solver.parameters.num_workers = 1
    solver.parameters.enumerate_all_solutions = True
    status = solver.solve(model, collect)
    return solver.status_name(status), collect.found


def allowed_by_validator(data, rows, selected):
    witness = copy.deepcopy({k: v for k, v in data.items() if k != '_generation_editable'})
    shifts = {shift['id']: shift for shift in witness['shifts']}
    for (shift, participant, _), chosen in zip(rows, selected):
        if chosen:
            shifts[shift['id']]['participants'].append(dict(participant))
    return not [f for f in evaluate(witness)['findings'] if f.get('rule_id') == POLICY and f['severity'] == 'error']


def terms(constraints):
    """Asking for another kind of constraint than the one held would turn it into that kind: ask what it is first."""
    return sum(len(c.enforcement_literal) + (len(c.linear.vars) if c.has_linear() else len(c.bool_or.literals)
               if c.has_bool_or() else len(c.bool_and.literals) if c.has_bool_and() else 0) for c in constraints)


@pytest.mark.parametrize('loosen', [False, True], ids=['strict', 'beside-kept-work'])
@pytest.mark.parametrize('complications', [False, True], ids=['plain', 'complicated'])
def test_every_allowed_roster_is_the_same_as_with_every_window_and_switch(h, complications, loosen):
    original, rng = base(h), Random(4812)
    smaller = 0
    for case in range(60):
        data, rows = random_case(original, rng, complications=complications)
        full, full_choices, full_limits = compiled(full_form, data, rows, loosen=loosen)
        small, small_choices, small_limits = compiled(add_workload_limits, data, rows, loosen=loosen)
        assert rosters(small, small_choices) == rosters(full, full_choices), (case, data['policies'], rows)
        assert terms(small_limits) <= terms(full_limits)
        smaller += terms(small_limits) < terms(full_limits)
    assert smaller > (40 if not complications else 10)


def test_every_allowed_roster_is_one_the_validator_accepts(h):
    original, rng = base(h), Random(20261101)
    refused = 0
    for case in range(12):
        data, rows = random_case(original, rng, complications=False, size=6)
        model, choices, _ = compiled(add_workload_limits, data, rows)
        _, found = rosters(model, choices)
        spans = [(aware(shift['start']), aware(shift['end'])) for shift, _, _ in rows]
        for selected in product((0, 1), repeat=len(rows)):
            work = [span for span, chosen in zip(spans, selected) if chosen]
            if any(a < d and c < b for i, (a, b) in enumerate(work) for c, d in work[:i]):
                continue  # overlapping work is refused before any limit
            allowed = allowed_by_validator(data, rows, selected)
            assert (selected in found) is allowed, (case, data['policies'], selected)
            refused += not allowed
    assert refused > 50


def daily(h, rule, **changes):
    """Twelve daily duties of eight hours that one person may take."""
    data = base(h)
    template, = data['shifts']
    participant, = template['participants']
    first = datetime.fromisoformat('2026-10-04T08:00:00+00:00')
    data['shifts'] = [{**template, 'id': f'duty-{n}', 'participants': [], 'start': (first + timedelta(days=n)).isoformat(),
                       'end': (first + timedelta(days=n, hours=8)).isoformat()} for n in range(12)]
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    data['_generation_editable'] = set(data['focus_ids'])
    data['policies'] = [policy(data, {**rule, 'window': 'rolling', 'window_days': 7}, **changes)]
    return data, [(shift, {**participant, 'id': shift['id'], 'shift_id': shift['id'], 'overtime': False}, 'open')
                  for shift in data['shifts']]


@pytest.mark.parametrize('rule', [{'kind': 'max_duties', 'maximum': 3}, {'kind': 'max_hours', 'hours': 24}],
                         ids=['duties', 'hours'])
def test_a_limit_over_rota_work_only_is_one_plain_line_for_each_start(h, rule):
    data, rows = daily(h, rule)
    model, choices, limits = compiled(add_workload_limits, data, rows)
    assert len(model.proto.variables) == len(choices) == 12  # no switch
    assert len(limits) == 12 and not any(c.enforcement_literal for c in limits)
    assert terms(limits) == 6 * 7 + sum(range(1, 7))  # seven days from each start, fewer at the end
    assert terms(compiled(full_form, data, rows)[2]) > 4 * terms(limits)


@pytest.mark.parametrize('kept', ['advice', 'exception', 'fixed work'])
def test_advice_exceptions_and_fixed_work_keep_every_window_and_switch(h, kept):
    data, rows = daily(h, {'kind': 'max_hours', 'hours': 24}, severity='advisory' if kept == 'advice' else 'mandatory',
                       exceptions=kept == 'exception')
    if kept == 'exception':
        data['exceptions'] = [{'id': 'approved', 'status': 'approved', 'policy_id': POLICY, 'policy_revision': 1,
            'person_id': rows[0][1]['person_id'], 'starts_on': '2026-10-04', 'ends_on': '2026-10-08'}]
    elif kept == 'fixed work':
        rows = [*rows[:5], (*rows[5][:2], 'kept')]  # within a window's length of every other duty
    small, full = (compiled(form, data, rows)[0] for form in (add_workload_limits, full_form))
    assert str(small.proto) == str(full.proto)


@pytest.mark.parametrize('rules, outcome', [
    ([{'kind': 'max_duties', 'maximum': 2, 'window': 'rolling', 'window_days': 2},
      {'kind': 'max_hours', 'hours': 24, 'window': 'rolling', 'window_days': 2}], 'OPTIMAL'),
    ([{'kind': 'max_hours', 'hours': 10, 'window': 'rolling', 'window_days': 7},
      {'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 7}], 'INFEASIBLE')], ids=['met', 'too-low'])
def test_a_department_keeps_its_status_and_the_best_value_of_every_stage(h, monkeypatch, rules, outcome):
    data, _ = department(h, 3, people=6, days=3, rules='none')
    data['policies'] = [{**policy(data, rule, severity=severity), 'id': str(uuid.UUID(int=n + 1))}
        for n, (rule, severity) in enumerate([*((rule, 'mandatory') for rule in rules),
            ({'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 2}, 'advisory')])]
    reports = []
    for form in (add_workload_limits, full_form):
        with monkeypatch.context() as patch:
            patch.setattr(cp_sat_workload, 'add_workload_limits', form)
            strict = generate(copy.deepcopy(data), 60, feasibility_only=True, deterministic=True)
            stages = []
            compiled_only = generate(copy.deepcopy(data), 60, deterministic=True, _on_objectives=lambda model, tiers:
                                     stages.append(best_of_every_stage(model, tiers)))
            assert compiled_only['status'] == 'model_ready'
        reports.append((strict['solver_status'], strict['status'], stages))
    assert reports[0] == reports[1]
    assert (reports[0][0] == 'INFEASIBLE') is (outcome == 'INFEASIBLE')
    assert {status for _, status, _ in reports[0][2][0]} == {outcome}


def best_of_every_stage(model, tiers):
    """The proven best of each stage while every earlier one keeps its own."""
    found = []
    for name, losses, _ in tiers:
        loss = cp_model.LinearExpr.sum(losses)
        model.minimize(loss)
        solver = cp_model.CpSolver()
        solver.parameters.num_workers = 1
        solver.parameters.max_deterministic_time = 60
        status = solver.status_name(solver.solve(model))
        found.append((name, status, solver.objective_value if status == 'OPTIMAL' else None))
        if status != 'OPTIMAL':
            break
        model.add(loss == round(solver.objective_value))
    return found


def test_work_before_the_rule_starts_keeps_the_switch(h):
    """Duties the rule does not count share a window with duties it does: only the switch tells the two apart."""
    data, rows = daily(h, {'kind': 'max_duties', 'maximum': 3})
    data['policies'][0]['starts_on'] = '2026-10-08'
    model, choices, _ = compiled(add_workload_limits, data, rows)
    selected = (1,) * 4 + (0,) * 8  # four duties, all before the rule starts
    assert allowed_by_validator(data, rows, selected)
    allowed = rosters(model, choices)[1]
    assert selected in allowed
    assert (1,) * 5 + (0,) * 7 not in allowed

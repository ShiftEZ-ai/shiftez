"""Solver/validator 3-way parity for overtime duty alternation and fixed non-editable quota hours (#4536)."""
import copy

import pytest
from ortools.sat.python import cp_model

from packages.domain import cp_sat, generation, validation
from packages.domain.cp_sat_patterns import add_patterns
from packages.domain.cp_sat_score import begin_score_program, finish_score_program
from packages.domain.time import aware
from tests.rota_strategies import participant, policy, snapshot, uid


def _apply_additions(data, result):
    """Apply generator additions onto a fresh copy of `data` without mutating the caller."""
    updated = copy.deepcopy(data)
    by_id = {shift['id']: shift for shift in updated['shifts']}
    for addition in result['additions']:
        by_id[addition['shift_id']]['participants'].append(copy.deepcopy(addition['participant']))
    return updated


def _alternation_codes(check):
    return [f['code'] for f in validation.finding_observations(check) if f['code'].startswith('DUTY_ALTERNATION_')]


def _alternation_overtime_snapshot(*, duties, cover=None, extra_policies=(), wishes=()):
    data = snapshot({
        'zone': 'Etc/UTC',
        'first': '2027-06-14',
        'people': 2,
        'duties': duties,
        'rules': [],
        'leave': [],
        'cover': cover or {'day': [1, 1]},
        'placed': [],
    })
    data['policies'] = [
        policy('ot', {'kind': 'allocation_overtime'}, severity='advisory'),
        *extra_policies,
    ]
    data['wishes'] = list(wishes)
    return data


def test_duty_alternation_order_with_overtime_offer_three_way_parity():
    """With allocation_overtime active, regular duties still count as alternation turns across validator, CP-SAT, and greedy."""
    p0, p1 = uid('p0'), uid('p1')
    alt = policy(
        'alt',
        {
            'kind': 'duty_alternation',
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-06-14',
            'tolerance_percent': 0,
            'tolerance_units': 0,
        },
        severity='advisory',
        strength='critical',
    )
    # Low-weight wish nudging p0 onto both days must lose to critical duty_alternation.
    wishes = [
        {'id': uid('w0'), 'person_id': p0, 'kind': 'prefer_on', 'first_day': '2027-06-14', 'last_day': '2027-06-15', 'weight': 1},
    ]
    data = _alternation_overtime_snapshot(duties=[[0, 'day'], [1, 'day']], extra_policies=[alt], wishes=wishes)
    before = copy.deepcopy(data)

    # Validator reports DUTY_ALTERNATION_ORDER when p0 takes both days regularly OR regular + overtime.
    for second_overtime in (False, True):
        repeated = copy.deepcopy(data)
        for idx, shift in enumerate(sorted(repeated['shifts'], key=lambda s: s['start'])):
            part = participant(shift['id'], p0, shift['start'], shift['end'])
            part['overtime'] = second_overtime if idx == 1 else False
            shift['participants'] = [part]
        assert 'DUTY_ALTERNATION_ORDER' in _alternation_codes(validation.evaluate(repeated))

    # Both CP-SAT and greedy alternate across the two days with zero alternation warnings.
    for solver_name, result in (
        ('cp_sat', cp_sat.generate(data, 6, deterministic=True)),
        ('greedy', generation.generate(data)),
    ):
        assert result['status'] == 'candidate_feasible', (solver_name, result.get('message'))
        assert len(result['additions']) == 2, solver_name
        assigned = {row['participant']['person_id'] for row in result['additions']}
        assert assigned == {p0, p1}, (solver_name, assigned)
        assert _alternation_codes(result['validation']) == [], solver_name
        assert _alternation_codes(validation.evaluate(_apply_additions(data, result))) == [], solver_name

    assert data == before


def test_duty_alternation_priority_tier_with_overtime_offer_three_way_parity():
    """Priority-tier alternation counts regular and overtime choices together (no missed or false priority breaches)."""
    p0, p1 = uid('p0'), uid('p1')
    alt = policy(
        'alt-priority',
        {
            'kind': 'duty_alternation',
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-06-14',
            'tolerance_percent': 0,
            'tolerance_units': 0,
            'priority_groups': [
                {'conditions': [{'field': 'person_ids', 'values': [p0]}]},
                {'conditions': [{'field': 'person_ids', 'values': [p1]}]},
            ],
        },
        severity='advisory',
        strength='critical',
    )
    wishes = [
        {'id': uid('w1'), 'person_id': p1, 'kind': 'prefer_on', 'first_day': '2027-06-14', 'last_day': '2027-06-14', 'weight': 1},
    ]
    data = _alternation_overtime_snapshot(duties=[[0, 'day']], extra_policies=[alt], wishes=wishes)

    # Validator flags p1 working regularly when higher-tier p0 is unassigned.
    lower_only = copy.deepcopy(data)
    shift = lower_only['shifts'][0]
    shift['participants'] = [participant(shift['id'], p1, shift['start'], shift['end'])]
    assert 'DUTY_ALTERNATION_PRIORITY' in _alternation_codes(validation.evaluate(lower_only))

    # Both CP-SAT and greedy select higher-tier p0 with zero alternation findings.
    for solver_name, result in (
        ('cp_sat', cp_sat.generate(data, 6, deterministic=True)),
        ('greedy', generation.generate(data)),
    ):
        assert result['status'] == 'candidate_feasible', (solver_name, result.get('message'))
        assert [row['participant']['person_id'] for row in result['additions']] == [p0], solver_name
        assert _alternation_codes(result['validation']) == [], solver_name
        assert _alternation_codes(validation.evaluate(_apply_additions(data, result))) == [], solver_name


def test_duty_alternation_same_day_split_with_overtime_offer_three_way_parity():
    """Whole-day alternation keeps same-day morning and afternoon sessions with one person even when overtime is offered."""
    p0, p1 = uid('p0'), uid('p1')
    alt = policy(
        'alt-day',
        {
            'kind': 'duty_alternation',
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-06-14',
            'tolerance_percent': 0,
            'tolerance_units': 0,
        },
        severity='advisory',
        strength='critical',
    )
    data = snapshot({
        'zone': 'Etc/UTC',
        'first': '2027-06-14',
        'people': 2,
        'duties': [[0, 'day']],
        'rules': [],
        'leave': [],
        'cover': {'day': [1, 1]},
        'placed': [],
    })
    # Split into two non-overlapping same-day sessions (08:00-12:00 and 13:00-17:00).
    morning = data['shifts'][0]
    morning['start'] = '2027-06-14T08:00:00+00:00'
    morning['end'] = '2027-06-14T12:00:00+00:00'
    afternoon = copy.deepcopy(morning)
    afternoon['id'] = uid('afternoon-shift')
    afternoon['start'] = '2027-06-14T13:00:00+00:00'
    afternoon['end'] = '2027-06-14T17:00:00+00:00'
    data['shifts'] = [morning, afternoon]
    data['focus_ids'] = [morning['id'], afternoon['id']]
    data['policies'] = [
        policy('ot', {'kind': 'allocation_overtime'}, severity='advisory'),
        alt,
    ]
    # Lock p0 on morning and give p1 a mild wish to work the day (must not split the day).
    morning['locked'] = True
    morning['participants'] = [participant(morning['id'], p0, morning['start'], morning['end'])]
    data['wishes'] = [
        {'id': uid('w-p1'), 'person_id': p1, 'kind': 'prefer_on', 'first_day': '2027-06-14', 'last_day': '2027-06-14', 'weight': 1},
    ]

    # Validator flags split day when p1 takes the afternoon session.
    split = copy.deepcopy(data)
    split['shifts'][1]['participants'] = [participant(afternoon['id'], p1, afternoon['start'], afternoon['end'])]
    assert 'DUTY_ALTERNATION_SPLIT' in _alternation_codes(validation.evaluate(split))

    # Both CP-SAT and greedy keep p0 on the afternoon session with zero alternation findings.
    for solver_name, result in (
        ('cp_sat', cp_sat.generate(data, 6, deterministic=True)),
        ('greedy', generation.generate(data)),
    ):
        assert result['status'] == 'candidate_feasible', (solver_name, result.get('message'))
        assert [row['participant']['person_id'] for row in result['additions']] == [p0], solver_name
        assert _alternation_codes(result['validation']) == [], solver_name
        assert _alternation_codes(validation.evaluate(_apply_additions(data, result))) == [], solver_name


@pytest.mark.parametrize(
    'assignment,expect_breach',
    [
        # Same person works both days regularly -> breach.
        ((('p0', 'regular'), ('p0', 'regular')), True),
        # Same person works day 0 regularly and day 1 overtime -> breach.
        ((('p0', 'regular'), ('p0', 'overtime')), True),
        # Same person works day 0 overtime and day 1 regularly -> breach.
        ((('p0', 'overtime'), ('p0', 'regular')), True),
        # Different people alternate (regular + regular, or regular + overtime) -> no breach.
        ((('p0', 'regular'), ('p1', 'regular')), False),
        ((('p0', 'regular'), ('p1', 'overtime')), False),
    ],
)
def test_add_patterns_combines_regular_and_overtime_and_records_score_program(assignment, expect_breach):
    """Direct CP-SAT pattern compilation combines regular + overtime forms and keeps finish_score_program valid."""
    p0, p1 = uid('p0'), uid('p1')
    people = {'p0': p0, 'p1': p1}
    alt = policy(
        'alt-direct',
        {
            'kind': 'duty_alternation',
            'alternation_unit': 'day',
            'sequence_starts_on': None,
            'tolerance_percent': 0,
            'tolerance_units': 0,
        },
        severity='advisory',
        strength='high',
    )
    data = _alternation_overtime_snapshot(duties=[[0, 'day'], [1, 'day']], extra_policies=[alt])
    shifts = sorted(data['shifts'], key=lambda s: s['start'])

    model = cp_model.CpModel()
    vars_by_form = {}
    by_person = {p0: [], p1: []}
    for day_idx, shift in enumerate(shifts):
        a, b = aware(shift['start']), aware(shift['end'])
        for label, pid in people.items():
            regular = model.new_bool_var(f'reg_{day_idx}_{label}')
            overtime = model.new_bool_var(f'ot_{day_idx}_{label}')
            model.add(regular + overtime <= 1)
            vars_by_form[day_idx, label, 'regular'] = regular
            vars_by_form[day_idx, label, 'overtime'] = overtime
            part = participant(shift['id'], pid, shift['start'], shift['end'])
            by_person[pid].append((shift, {**part, 'overtime': False}, a, b, regular))
            by_person[pid].append((shift, {**part, 'overtime': True}, a, b, overtime))

    begin_score_program(model)
    breaches, losses = {}, []
    add_patterns(
        model,
        {**data, 'policies': [alt], 'wishes': []},
        by_person,
        {'low': 1, 'medium': 3, 'high': 10, 'critical': 30},
        shape_breaches=breaches,
        alternation_losses=losses,
    )

    all_flags = [flag for flags in breaches.values() for flag in flags]
    assert all_flags, 'Expected compiled alternation breach flags'
    program = finish_score_program(model, {'preferences': (sum(all_flags), 1)}, 1)
    assert program is not None, 'Score program must record combined regular/overtime alternation variables'

    # Fix exact regular/overtime assignment for both days.
    for day_idx, (chosen_label, chosen_form) in enumerate(assignment):
        for label in ('p0', 'p1'):
            for form in ('regular', 'overtime'):
                model.add(vars_by_form[day_idx, label, form] == int(label == chosen_label and form == chosen_form))

    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    breach_total = sum(solver.value(flag) for flag in all_flags)
    loss_total = sum(solver.value(term) for term in losses)
    assert bool(breach_total) is expect_breach
    assert bool(loss_total) is expect_breach

    # Confirm validator agrees on the exact materialized schedule.
    materialized = copy.deepcopy(data)
    for day_idx, (chosen_label, chosen_form) in enumerate(assignment):
        shift = sorted(materialized['shifts'], key=lambda s: s['start'])[day_idx]
        part = participant(shift['id'], people[chosen_label], shift['start'], shift['end'])
        part['overtime'] = chosen_form == 'overtime'
        shift['participants'] = [part]
    assert bool(_alternation_codes(validation.evaluate(materialized))) is expect_breach


def test_priority_tier_does_not_falsely_flag_overtime_lower_tier_when_higher_tier_works_regular():
    """When higher-tier p0 works regular and lower-tier p1 works overtime on a 2-person shift, zero priority breach fires."""
    p0, p1 = uid('p0'), uid('p1')
    alt = policy(
        'alt-prio-2seat',
        {
            'kind': 'duty_alternation',
            'alternation_unit': 'day',
            'sequence_starts_on': '2027-06-14',
            'priority_groups': [
                {'conditions': [{'field': 'person_ids', 'values': [p0]}]},
                {'conditions': [{'field': 'person_ids', 'values': [p1]}]},
            ],
        },
        severity='advisory',
        strength='high',
    )
    data = _alternation_overtime_snapshot(duties=[[0, 'day']], cover={'day': [2, 2]}, extra_policies=[alt])
    shift = data['shifts'][0]
    a, b = aware(shift['start']), aware(shift['end'])

    model = cp_model.CpModel()
    vars_by_form = {}
    by_person = {}
    for label, pid in (('p0', p0), ('p1', p1)):
        reg = model.new_bool_var(f'reg_{label}')
        ot = model.new_bool_var(f'ot_{label}')
        model.add(reg + ot <= 1)
        vars_by_form[label, 'regular'] = reg
        vars_by_form[label, 'overtime'] = ot
        part = participant(shift['id'], pid, shift['start'], shift['end'])
        by_person[pid] = [
            (shift, {**part, 'overtime': False}, a, b, reg),
            (shift, {**part, 'overtime': True}, a, b, ot),
        ]

    breaches, losses = {}, []
    add_patterns(
        model,
        {**data, 'policies': [alt], 'wishes': []},
        by_person,
        {'low': 1, 'medium': 3, 'high': 10, 'critical': 30},
        shape_breaches=breaches,
        alternation_losses=losses,
    )
    # p0 works regular, p1 works overtime: higher tier IS assigned, so no priority breach!
    model.add(vars_by_form['p0', 'regular'] == 1)
    model.add(vars_by_form['p0', 'overtime'] == 0)
    model.add(vars_by_form['p1', 'regular'] == 0)
    model.add(vars_by_form['p1', 'overtime'] == 1)

    solver = cp_model.CpSolver()
    assert solver.solve(model) == cp_model.OPTIMAL
    assert sum(solver.value(f) for flags in breaches.values() for f in flags) == 0
    assert sum(solver.value(t) for t in losses) == 0

    materialized = copy.deepcopy(data)
    p0_part = participant(shift['id'], p0, shift['start'], shift['end'])
    p1_part = participant(shift['id'], p1, shift['start'], shift['end'])
    p1_part['overtime'] = True
    materialized['shifts'][0]['participants'] = [p0_part, p1_part]
    assert _alternation_codes(validation.evaluate(materialized)) == []


@pytest.mark.parametrize('metric', ['scheduled_hours', 'reserved_hours'])
@pytest.mark.parametrize('limit_hours,expected_added', [(40, 0), (48, 1), (56, 2)])
def test_fixed_non_editable_quota_hours_three_way_parity(metric, limit_hours, expected_added):
    """Fixed non-editable hours from published rotas are counted once (not doubled) across validator, CP-SAT, and greedy."""
    published_days = [-6, -5, -4, -3, 11]  # 5 x 8h = 40h already published in other rotas
    open_days = [0, 2, 4, 6, 8]
    days = sorted([*published_days, *open_days])
    data = snapshot({
        'zone': 'Etc/UTC',
        'first': '2027-06-14',
        'people': 1,
        'duties': [[day, 'day'] for day in days],
        'rules': [],
        'leave': [],
        'cover': {'day': [0, None]},
        'placed': [],
    })
    data['workspace']['ends_on'] = '2027-06-24'
    data['quota_context'] = {
        'complete': True,
        'start': '2027-06-01T00:00:00+00:00',
        'end': '2027-07-01T00:00:00+00:00',
        'publications': [],
    }
    data['policies'] = [
        policy(
            'hours',
            {
                'kind': 'block_quota',
                'starts_on': '2027-06-01',
                'ends_on': '2027-07-01',
                'metric': metric,
                'window_alignment': 'calendar_month',
                'comparison': 'maximum',
                'amount': limit_hours,
            },
        ),
    ]
    for day, shift in zip(days, data['shifts'], strict=True):
        shift['type_snapshot']['definition']['requirements'][0]['target'] = 1
        if day in published_days:
            data['focus_ids'].remove(shift['id'])
            shift['workspace_id'] = uid('other-rota')
            shift['participants'] = [participant(shift['id'], uid('p0'), shift['start'], shift['end'])]
    for kind in data['types'].values():
        kind['definition']['requirements'][0]['target'] = 1

    before = copy.deepcopy(data)
    for solver_name, result in (
        ('cp_sat', cp_sat.generate(data, 6, deterministic=True)),
        ('greedy', generation.generate(data)),
    ):
        assert result['status'] != 'translation_error', (solver_name, result.get('message'))
        assert len(result['additions']) == expected_added, solver_name
        assert not [f for f in result['validation']['findings'] if f['severity'] == 'error'], solver_name
        rechecked = validation.evaluate(_apply_additions(data, result))
        assert not [f for f in rechecked['findings'] if f['severity'] == 'error'], solver_name

    # Adding one more open duty beyond expected_added must trip QUOTA_ABOVE_MAXIMUM in validation.evaluate.
    over_limit = copy.deepcopy(data)
    open_shifts = [s for s in over_limit['shifts'] if s['id'] in over_limit['focus_ids']]
    for shift in open_shifts[: expected_added + 1]:
        shift['participants'] = [participant(shift['id'], uid('p0'), shift['start'], shift['end'])]
    assert any(f['code'] == 'QUOTA_ABOVE_MAXIMUM' for f in validation.evaluate(over_limit)['findings'])
    assert data == before

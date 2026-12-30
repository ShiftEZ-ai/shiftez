"""Five configurable rule primitives: conditional quota numbers, same-day pairs, weekday rotation, slot fairness and a
stepped supervision cadence. The check and the solver are compared on every possible roster of a small rota.

Synthetic data only."""
import copy
import itertools
from uuid import NAMESPACE_URL, uuid5

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from packages.contracts.rule_catalogue import V2_CATALOGUE_BY_ID
from packages.contracts.schemas import (BlockQuota, CatalogueRule, DayPairingLimit, PolicyDefinition, SlotFairness,
                                        StrengthMultipliers, SupervisionContinuity)
from packages.domain.conditions import counting_views
from packages.domain.cp_sat import generate
from packages.domain.cp_sat_patterns import add_patterns
from packages.domain.cp_sat_quotas import add_quotas
from packages.domain.cp_sat_score import SCORE_SCALE
from packages.domain.day_pairing import add_day_pairing_limits
from packages.domain.quotas import evaluate_quotas, quota_row_deficit
from packages.domain.score import schedule_score
from packages.domain.supervision_continuity import cadence_steps
from packages.domain.time import aware
from packages.domain.validation import ancestor_ids, evaluate, exception_for
from tests.scheduler_departments import apply
from tests.test_supervision_continuity import _continuity_data

AM, PM = ('08:00', '12:00'), ('13:00', '17:00')


def uid(*parts):
    return str(uuid5(NAMESPACE_URL, 'hf12b:' + ':'.join(map(str, parts))))


def types(*ids):
    return {'conditions': [{'field': 'assignment_type_ids', 'values': list(ids)}]}


@pytest.fixture
def board(h):
    """board(sessions, rule, ...) -> a snapshot with those sessions, empty, and one active rule."""
    first = h.seed['type']
    second = h.configure('assignment_types', {'name': 'Second duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    w = h.workspace(start='2026-10-05', end='2026-11-02')
    for kind in (first, second):
        w = h.shift(w, typ=kind, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    source = h.snapshot(w)
    templates = {s['assignment_type_id']: s for s in source['shifts']}

    def build(sessions, rule, *, severity='advisory', scope=None, people=1, history=0, strength='medium'):
        data = copy.deepcopy({k: v for k, v in source.items() if not k.startswith('_')})
        chosen = h.seed['people'][:people]
        data['people'] = {pid: data['people'][pid] for pid in chosen}
        for rows in ('memberships', 'eligibilities', 'grants'):
            data[rows] = [row for row in data[rows] if row['person_id'] in chosen]
        data['shifts'] = []
        for index, (day, (start, end), kind) in enumerate(sessions):
            offset = '+02:00' if day < '2026-10-25' else '+01:00'
            data['shifts'].append({**copy.deepcopy(templates[(first, second)[kind]]), 'id': uid('session', index),
                                   'start': f'{day}T{start}:00{offset}', 'end': f'{day}T{end}:00{offset}', 'participants': []})
        data['focus_ids'] = [s['id'] for s in data['shifts'][history:]]
        definition = PolicyDefinition.model_validate({'rule': rule, 'scope': scope or {}, 'severity': severity,
                                                      'strength': strength}).model_dump(mode='json')
        data['policies'] = [{'id': uid('rule'), 'name': 'Rule', 'revision': 1, 'status': 'active', 'active': True,
                             'department_id': data['workspace']['department_id'], 'starts_on': '2020-01-01', 'ends_on': None,
                             'definition': definition}]
        data['wishes'] = []
        data['quota_context'] = {'complete': True, 'start': '2026-09-01T00:00:00+03:00', 'end': '2026-12-01T00:00:00+02:00',
                                 'publications': []}
        return data
    build.first, build.second = first, second
    return build


def booked(data, chosen):
    """The rota with exactly the chosen (session index, person) bookings."""
    out = {**data, 'shifts': [{**s, 'participants': [
        {'id': uid('booking', s['id'], pid), 'person_id': pid, 'start': s['start'], 'end': s['end'],
         'participation': 'staff', 'overtime': False, 'fixed': False}
        for index, pid in sorted(chosen) if index == n]} for n, s in enumerate(data['shifts'])]}
    return out


def places(data):
    return [(n, pid) for n in range(len(data['shifts'])) for pid in sorted(data['people'])]


def rosters(data):
    seats = places(data)
    for bits in itertools.product((0, 1), repeat=len(seats)):
        yield {seat for seat, bit in zip(seats, bits, strict=True) if bit}


def entries(model, data, fixed=()):
    """by_person rows as the solver builds them, and the choice of each place."""
    full = booked(data, places(data))
    choices, by_person = {}, {}
    for n, pid in places(data):
        shift = full['shifts'][n]
        seat = next(p for p in shift['participants'] if p['person_id'] == pid)
        choices[n, pid] = model.new_constant(1) if (n, pid) in fixed else model.new_bool_var(f'{n}:{pid}')
        by_person.setdefault(pid, []).append((shift, seat, aware(seat['start']), aware(seat['end']), choices[n, pid]))
    return choices, by_person


def solve_each(model, choices, chosen, values=()):
    """Solve with every choice pinned: (feasible, the values asked for)."""
    pinned = model.clone()
    for seat, choice in choices.items():
        pinned.add(pinned.get_int_var_from_proto_index(choice.index) == int(seat in chosen))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    feasible = solver.solve(pinned) in (cp_model.OPTIMAL, cp_model.FEASIBLE)
    return feasible, [solver.value(v) for v in values] if feasible else None


def found(data, code_prefix=''):
    return [f for f in evaluate(data)['findings'] if f['rule_id'] == uid('rule') and f['code'].startswith(code_prefix)]


# ---- Contracts -----------------------------------------------------------------------------------------------------

QUOTA = {'kind': 'block_quota', 'starts_on': '2026-10-05', 'ends_on': '2026-11-02', 'metric': 'duties',
         'comparison': 'maximum', 'amount': 2, 'window_alignment': 'calendar_week'}
WHERE = types(uid('type'))


@pytest.mark.parametrize('changes', [
    {'adjust_mode': 'offset', 'adjust_when': WHERE},  # no amount
    {'adjust_mode': 'offset', 'adjust_by': 0, 'adjust_when': WHERE},
    {'adjust_mode': 'offset', 'adjust_by': -.5, 'adjust_when': WHERE},  # half a duty
    {'adjust_mode': 'skip', 'adjust_by': -1, 'adjust_when': WHERE},
    {'adjust_mode': 'skip'},  # no trigger
    {'adjust_by': -1}, {'adjust_when': WHERE},  # no effect named
    {'adjust_mode': 'skip', 'adjust_start_time': '08:00'},
    {'adjust_mode': 'skip', 'adjust_start_time': '12:00', 'adjust_end_time': '08:00'},
    {'adjust_mode': 'skip', 'adjust_when': {'conditions': [{'field': 'category_ids', 'values': [uid('rank')]}]}},
])
def test_half_a_quota_modifier_is_refused(changes):
    BlockQuota.model_validate(QUOTA)
    with pytest.raises(ValidationError):
        BlockQuota.model_validate({**QUOTA, **changes})


@pytest.mark.parametrize('model,rule', [
    (DayPairingLimit, {'kind': 'day_pairing_limit', 'first_where': WHERE}),
    (DayPairingLimit, {'kind': 'day_pairing_limit', 'first_where': WHERE, 'second_where': WHERE, 'window_weeks': 5}),
    (SlotFairness, {'kind': 'slot_fairness', 'tolerance_units': -1}),
    (SupervisionContinuity, {'kind': 'supervision_continuity', 'period_days': 7, 'fallback_period_days': 10}),
    (SupervisionContinuity, {'kind': 'supervision_continuity', 'period_days': 7, 'fallback_period_days': 7}),
    (SupervisionContinuity, {'kind': 'supervision_continuity', 'period_days': 7, 'primary_miss_percent': 40}),
    (SupervisionContinuity, {'kind': 'supervision_continuity', 'period_days': 7, 'fallback_period_days': 14,
                             'fallback_minimum_pairings': 3}),
])
def test_settings_that_cannot_be_met_or_read_are_refused(model, rule):
    with pytest.raises(ValidationError):
        model.model_validate(rule)


def test_older_rules_keep_their_stored_form():
    """Unused new settings leave no trace, so versions, fingerprints and exports of older rules stay the same."""
    assert not {k for k in BlockQuota.model_validate(QUOTA).model_dump(mode='json') if k.startswith('adjust')}
    stored = SupervisionContinuity(kind='supervision_continuity').model_dump(mode='json')
    assert set(stored) == {'kind', 'minimum_pairings', 'period_days', 'same_supervisor', 'chain_rotations',
                           'supervisor_conditions'}
    assert cadence_steps(stored) == [(28, 1, 100)]


@pytest.mark.parametrize('rule,severity,allowed', [
    ({'kind': 'weekday_rotation'}, 'mandatory', False), ({'kind': 'slot_fairness'}, 'mandatory', False),
    ({'kind': 'day_pairing_limit', 'first_where': WHERE, 'second_where': WHERE}, 'mandatory', True),
    ({'kind': 'day_pairing_limit', 'first_where': WHERE, 'second_where': WHERE}, 'advisory', True),
    ({'kind': 'supervision_continuity', 'period_days': 7, 'fallback_period_days': 14}, 'mandatory', False),
    ({'kind': 'supervision_continuity', 'period_days': 7}, 'mandatory', True),
])
def test_only_the_pairing_limit_can_be_mandatory(rule, severity, allowed):
    definition = {'rule': rule, 'scope': {}, 'severity': severity}
    if allowed:
        PolicyDefinition.model_validate(definition)
    else:
        with pytest.raises(ValidationError):
            PolicyDefinition.model_validate(definition)


@pytest.mark.parametrize('entry,number,settings', [
    ('weekday_rotation', {'apply': {'level': 'medium'}}, {}),
    ('slot_fairness', {'apply': {'level': 'high'}}, {'slot_fairness': {'tolerance_units': 2}}),
    ('day_pairing_limit', {'max': {'value': 1, 'level': 'mandatory'}},
     {'day_pairing_limit': {'first_start_time': '00:00', 'first_end_time': '12:00', 'second_where': WHERE}}),
    ('workload_limit', {'max': {'value': 2, 'level': 'mandatory'}},
     {'block_quota': {'window_alignment': 'calendar_week', 'metric': 'duties', 'adjust_mode': 'offset', 'adjust_by': -1,
                      'adjust_when': WHERE}}),
    ('supervision_continuity', {'min': {'value': 1, 'level': 'medium'}},
     {'supervision_continuity': {'period_days': 7, 'fallback_period_days': 14, 'primary_miss_percent': 25}}),
])
def test_every_primitive_is_a_line_of_the_catalogue(entry, number, settings):
    from packages.domain.conditions import active_rules
    line = {'id': uid('line'), 'numbers': number, 'settings': settings, 'starts_on': '2026-10-05', 'ends_on': '2026-11-02'}
    rule = CatalogueRule(kind='catalogue', id=entry, catalogue_version=2, on=True, lines=[line])
    assert V2_CATALOGUE_BY_ID[entry]['authorable']
    policy = {'id': uid('catalogue'), 'name': 'Catalogue', 'revision': 1, 'status': 'active', 'active': True,
              'department_id': uid('department'), 'starts_on': '2020-01-01', 'ends_on': None,
              'definition': {'rule': rule.model_dump(mode='json'), 'scope': {}, 'severity': 'mandatory'}}
    [copy_] = active_rules([policy])
    kind = next(iter(settings), entry)
    assert copy_['definition']['rule']['kind'] == kind
    for key, value in settings.get(kind, {}).items():
        if not isinstance(value, dict):
            assert copy_['definition']['rule'][key] == value


# ---- 1. A quota number other duties change -------------------------------------------------------------------------

WEEK = [('2026-10-05', AM, 0), ('2026-10-06', AM, 0), ('2026-10-07', AM, 0), ('2026-10-08', AM, 1), ('2026-10-13', AM, 0)]


def quota_rule(board, mode, by=None, comparison='maximum', amount=2, **more):
    return {**QUOTA, 'comparison': comparison, 'amount': amount, 'assignment_type_ids': [board.first],
            'adjust_mode': mode, 'adjust_when': types(board.second), **({'adjust_by': by} if by is not None else {}), **more}


def quota_rows(data):
    return evaluate_quotas(data, lambda *a, **k: None, ancestor_ids, exception_for)['rows']


@pytest.mark.parametrize('mode,by,expected', [('offset', -1, 1), ('offset', -5, 0), ('offset', 2, 4), ('zero', None, 0)])
def test_a_trigger_changes_only_its_own_week_and_person(board, mode, by, expected):
    data = board(WEEK, quota_rule(board, mode, by), severity='mandatory', people=2)
    one, two = sorted(data['people'])
    rota = booked(data, {(3, one), (0, two)})
    before = copy.deepcopy(rota)
    rows = {(r['person_id'], r['starts_on']): r for r in quota_rows(rota)}
    assert rows[one, '2026-10-05']['amount'] == expected
    assert rows[one, '2026-10-05']['adjustment'] == {'mode': mode, 'amount_before': 2}
    assert rows[one, '2026-10-11']['amount'] == rows[two, '2026-10-05']['amount'] == 2
    assert 'adjustment' not in rows[two, '2026-10-05']
    assert rota == before


def test_a_skipped_number_asks_for_nothing(board):
    data = board(WEEK, quota_rule(board, 'skip', comparison='minimum', amount=3), severity='mandatory')
    [pid] = data['people']
    week = lambda chosen: next(r for r in quota_rows(booked(data, chosen)) if r['starts_on'] == '2026-10-05')  # noqa: E731
    assert week({(0, pid)})['status'] == 'below_minimum'
    assert week({(0, pid), (3, pid)})['status'] == 'met'


def test_a_trigger_can_be_a_weekday_and_time(board):
    rule = {**quota_rule(board, 'zero'), 'adjust_weekdays': [3], 'adjust_start_time': '06:00', 'adjust_end_time': '08:00'}
    data = board(WEEK, rule, severity='mandatory')
    [pid] = data['people']
    amount = lambda rule: quota_rows(booked({**data, 'policies': [{**data['policies'][0], 'definition': {  # noqa: E731
        **data['policies'][0]['definition'], 'rule': rule}}]}, {(3, pid)}))[0]['amount']
    stored = data['policies'][0]['definition']['rule']
    assert amount(stored) == 2  # it starts at 08:00, when the window has ended
    assert amount({**stored, 'adjust_end_time': '08:01'}) == 0
    assert amount({**stored, 'adjust_end_time': '08:01', 'adjust_weekdays': [2]}) == 2


@pytest.mark.parametrize('comparison,severity', [('maximum', 'mandatory'), ('minimum', 'mandatory'), ('maximum', 'advisory'),
                                                 ('minimum', 'advisory'), ('target', 'advisory')])
@pytest.mark.parametrize('mode,by', [('offset', -1), ('offset', 1), ('zero', None), ('skip', None)])
def test_quota_solver_agrees_with_the_check_on_every_roster(board, comparison, severity, mode, by):
    data = board(WEEK, quota_rule(board, mode, by, comparison), severity=severity)
    data['_generation_editable'] = set(data['focus_ids'])
    model, items = cp_model.CpModel(), []
    choices, by_person = entries(model, data)
    data['_allocation_strengths'] = StrengthMultipliers().model_dump()
    assert add_quotas(model, data, by_person, lambda *a, **k: None, score_items=items) == []
    losses = [loss for _, loss, _ in items]
    for chosen in rosters(data):
        rows = quota_rows(booked(data, chosen))
        feasible, values = solve_each(model, choices, chosen, losses)
        if severity == 'mandatory':
            assert feasible == all(r['status'] == 'met' for r in rows), chosen
        else:
            assert feasible
            expected = sorted(int(SCORE_SCALE * min(1, quota_row_deficit(r) / max(1, r['amount']))) for r in rows)
            assert sorted(values) == pytest.approx(expected, abs=1), chosen


def least(model, choices, chosen, amounts):
    """The smallest sum of `amounts` with every choice pinned, or None when no solution exists."""
    pinned = model.clone()
    for seat, choice in choices.items():
        pinned.add(pinned.get_int_var_from_proto_index(choice.index) == int(seat in chosen))
    pinned.minimize(sum(amounts))
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    return round(solver.objective_value) if solver.solve(pinned) == cp_model.OPTIMAL else None


@pytest.mark.parametrize('comparison,severity', [('minimum', 'advisory'), ('target', 'advisory'), ('maximum', 'advisory'),
                                                 ('minimum', 'mandatory')])
@pytest.mark.parametrize('mode,by', [('offset', 5), ('offset', -1), ('zero', None), ('skip', None)])
def test_an_unscored_shortfall_can_be_as_large_as_the_changed_number(board, comparison, severity, mode, by):
    """Without score rows, and for the minima a diagnosis may miss, the measured miss is the check's on every roster."""
    data = board(WEEK, quota_rule(board, mode, by, comparison), severity=severity)
    data['_generation_editable'] = set(data['focus_ids'])
    model, missed = cp_model.CpModel(), []
    choices, by_person = entries(model, data)
    diagnosis = {'diagnostic_domains': {}, 'strict_minima': set()} if severity == 'mandatory' else {}
    assert add_quotas(model, data, by_person, lambda amount, *a, **k: missed.append(amount), **diagnosis) == []
    assert missed
    for chosen in rosters(data):
        expected = sum(quota_row_deficit(row) for row in quota_rows(booked(data, chosen)))
        assert least(model, choices, chosen, missed) == expected, chosen


def test_a_minimum_that_only_another_duty_brings_asks_for_staff(board):
    data = board(WEEK, quota_rule(board, 'offset', 1, 'minimum', amount=0), severity='mandatory')
    data['_generation_editable'] = set(data['focus_ids'])
    model, demand = cp_model.CpModel(), set()
    _, by_person = entries(model, data)
    assert add_quotas(model, data, by_person, None, staffing_demand=demand) == []
    assert demand == {data['shifts'][n]['id'] for n in range(3)}  # the week of the trigger, not the week after


@pytest.mark.parametrize('comparison', ['minimum', 'maximum', 'target'])
@pytest.mark.parametrize('end', ['08:20', '08:40'])  # a third of an hour rounds down, two thirds round up
def test_a_skipped_number_is_met_by_any_part_of_an_hour(board, comparison, end):
    sessions = [('2026-10-05', ('08:00', end), 0), ('2026-10-06', AM, 0), ('2026-10-08', AM, 1)]
    rule = quota_rule(board, 'skip', comparison=comparison, amount=1, metric='scheduled_hours')
    data = board(sessions, rule, severity='advisory' if comparison == 'target' else 'mandatory')
    data['_generation_editable'] = set(data['focus_ids'])
    [pid] = data['people']
    rota = booked(data, {(0, pid), (2, pid)})
    [row] = [r for r in quota_rows(rota) if r['starts_on'] == '2026-10-05']
    assert (row['status'], row['difference'], row['adjustment']['mode']) == ('met', 0, 'skip')
    assert row['amount'] == row['actual'] == round(int(end[-2:]) / 60, 4)
    assert [f for f in found(rota) if (f['start'] or '').startswith('2026-10-05')] == []  # the empty weeks are still short
    if comparison != 'target':
        model = cp_model.CpModel()
        choices, by_person = entries(model, data)
        assert add_quotas(model, data, by_person, None) == []
        for chosen in rosters(data):
            met = all(r['status'] == 'met' for r in quota_rows(booked(data, chosen)))
            assert solve_each(model, choices, chosen)[0] == met, chosen


def kept_quota(data, kept):
    """The solver with the first `kept` sessions booked and outside the run: (model, open choices, the person)."""
    [pid] = data['people']
    data['_generation_editable'] = {s['id'] for s in data['shifts'][kept:]}
    model, fixed = cp_model.CpModel(), {(n, pid) for n in range(kept)}
    choices, by_person = entries(model, data, fixed)
    assert add_quotas(model, data, by_person, None) == []
    return model, {k: v for k, v in choices.items() if k not in fixed}, pid


@pytest.mark.parametrize('by,more_than_kept', [(1, False), (2, False), (3, True)])
def test_a_raised_maximum_never_refuses_work_that_stays(board, by, more_than_kept):
    """Three kept duties are over a maximum of one. A duty that raises it is allowed, also where they stay over it."""
    data = board([WEEK[0], WEEK[1], WEEK[2], WEEK[3], ('2026-10-09', AM, 0)], quota_rule(board, 'offset', by, amount=1),
                 severity='mandatory')
    model, free, pid = kept_quota(data, 3)
    assert solve_each(model, free, set())[0]
    assert solve_each(model, free, {(3, pid)})[0]
    assert not solve_each(model, free, {(4, pid)})[0]
    assert solve_each(model, free, {(3, pid), (4, pid)})[0] == more_than_kept


def test_a_lowered_maximum_gives_kept_work_no_more_room(board):
    data = board(WEEK, quota_rule(board, 'offset', -1, amount=2), severity='mandatory')
    model, free, pid = kept_quota(data, 3)
    assert solve_each(model, free, set())[0]
    assert not solve_each(model, free, {(3, pid)})[0]


@pytest.mark.parametrize('by,allowed', [(1, False), (2, True)])
def test_a_second_duty_on_a_kept_weekend_needs_a_maximum_that_holds(board, by, allowed):
    kept = [(day, AM, 0) for day in ('2026-10-10', '2026-10-17', '2026-10-24')]
    rule = quota_rule(board, 'offset', by, amount=1, metric='weekends', window_alignment='rolling',
                      weekend_start=5, weekend_days=2)
    data = board([*kept, ('2026-10-08', AM, 1), ('2026-10-11', AM, 0)], rule, severity='mandatory')
    model, free, pid = kept_quota(data, 3)
    assert solve_each(model, free, {(3, pid)})[0]
    assert not solve_each(model, free, {(4, pid)})[0]
    assert solve_each(model, free, {(3, pid), (4, pid)})[0] == allowed


# ---- 2. Same-day pairs ---------------------------------------------------------------------------------------------

def pairing(board, **more):
    return {'kind': 'day_pairing_limit', 'maximum': 1, 'window_weeks': 2, 'first_where': types(board.first),
            'second_where': types(board.second), **more}


PAIRS = [(day, slot, kind) for day in ('2026-10-07', '2026-10-14', '2026-10-21') for slot, kind in ((AM, 0), (PM, 1))]


def test_pairs_are_counted_over_every_run_of_weeks(board):
    data = board(PAIRS, pairing(board), severity='mandatory')
    [pid] = data['people']
    def codes(*days):
        return [(f['code'], f['severity'], f['detail']['days']) for f in
                found(booked(data, {(2 * d + side, pid) for d in days for side in (0, 1)}))]
    assert codes(0) == codes(0, 2) == []  # weeks 1 and 3 are never in one run of two
    assert codes(0, 1) == [('DAY_PAIRING_LIMIT', 'error', ['2026-10-07', '2026-10-14'])]
    assert len(codes(0, 1, 2)) == 2
    # One half of a day is no pair, and neither are halves of different days.
    assert found(booked(data, {(0, pid), (3, pid), (4, pid)})) == []


def test_one_duty_is_never_a_pair_with_itself(board):
    both = {'conditions': [{'field': 'assignment_type_ids', 'values': [board.first, board.second]}]}
    data = board(PAIRS[:2], pairing(board, maximum=0, first_where=both, second_where=both), severity='mandatory')
    [pid] = data['people']
    assert found(booked(data, {(0, pid)})) == []
    assert len(found(booked(data, {(0, pid), (1, pid)}))) == 1


def test_a_pair_in_the_rota_before_counts(board):
    data = board(PAIRS[:4], pairing(board), severity='mandatory', history=2)
    [pid] = data['people']
    assert found(booked(data, {(0, pid), (1, pid)})) == []
    assert len(found(booked(data, {(0, pid), (1, pid), (2, pid), (3, pid)}))) == 1


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
@pytest.mark.parametrize('selectors', ['types', 'day parts', 'overlapping'])
def test_pairing_solver_agrees_with_the_check_on_every_roster(board, severity, selectors):
    both = {'conditions': [{'field': 'assignment_type_ids', 'values': [board.first, board.second]}]}
    change = {'types': {}, 'overlapping': {'first_where': both},
              'day parts': {'first_where': None, 'second_where': None, 'first_start_time': '00:00', 'first_end_time': '12:00',
                            'second_start_time': '12:00', 'second_end_time': '24:00'}}[selectors]
    rule = {k: v for k, v in pairing(board, **change).items() if v is not None}
    data = board(PAIRS, rule, severity=severity)
    model, flags = cp_model.CpModel(), []
    choices, by_person = entries(model, data)
    add_day_pairing_limits(model, data, by_person, lambda flag, policy: flags.append(flag))
    for chosen in rosters(data):
        broken = found(booked(data, chosen))
        feasible, values = solve_each(model, choices, chosen, flags)
        if severity == 'mandatory':
            assert feasible == (not broken), chosen
        else:
            assert feasible and any(values) == bool(broken), chosen
            assert all(f['severity'] == 'warning' for f in broken)


def test_pairs_of_fixed_work_never_stop_the_search_but_no_pair_joins_them(board):
    data = board(PAIRS, pairing(board), severity='mandatory')
    [pid] = data['people']
    model, fixed = cp_model.CpModel(), {(n, pid) for n in range(4)}
    choices, by_person = entries(model, data, fixed)
    add_day_pairing_limits(model, data, by_person, None)
    free = {k: v for k, v in choices.items() if k not in fixed}
    assert solve_each(model, free, {(4, pid)})[0]
    assert not solve_each(model, free, {(4, pid), (5, pid)})[0]


def agree_on_pairs(data, fixed=()):
    """The solver refuses (or marks) exactly the rosters the check reports, with `fixed` seats always booked."""
    mandatory = data['policies'][0]['definition']['severity'] == 'mandatory'
    model, flags = cp_model.CpModel(), []
    choices, by_person = entries(model, data, fixed)
    add_day_pairing_limits(model, data, by_person, lambda flag, policy: flags.append(flag))
    free, seen = {k: v for k, v in choices.items() if k not in fixed}, set()
    for chosen in rosters(data):
        if not chosen >= set(fixed):
            continue
        broken = bool(found(booked(data, chosen), 'DAY_PAIRING_LIMIT'))
        feasible, values = solve_each(model, free, chosen, flags if not mandatory else ())
        assert (not feasible if mandatory else any(values)) == broken, chosen
        seen.add(broken)
    assert seen == {False, True}


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
@pytest.mark.parametrize('maximum', [0, 1])
def test_no_duty_joins_the_pairs_an_earlier_rota_already_has_too_many_of(board, severity, maximum):
    """Pairs of fixed work are plain numbers for the solver. A third duty on such a day is a new finding of this rota."""
    sessions = [*PAIRS[:4], ('2026-10-14', ('18:00', '20:00'), 1), *PAIRS[4:]]
    data = board(sessions, pairing(board, maximum=maximum), severity=severity, history=4)
    [pid] = data['people']
    fixed = {(n, pid) for n in range(4)}
    assert found(booked(data, fixed)) == []
    assert found(booked(data, {*fixed, (4, pid)}))
    agree_on_pairs(data, fixed)


def test_no_duty_joins_a_breach_of_this_rota_that_stays(board):
    data = board([*PAIRS[:4], ('2026-10-14', ('18:00', '20:00'), 1)], pairing(board), severity='mandatory')
    [pid] = data['people']
    model, fixed = cp_model.CpModel(), {(n, pid) for n in range(4)}
    choices, by_person = entries(model, data, fixed)
    add_day_pairing_limits(model, data, by_person, None)
    free = {k: v for k, v in choices.items() if k not in fixed}
    assert solve_each(model, free, set())[0]
    assert not solve_each(model, free, {(4, pid)})[0]


CLOSE_PAIRS = [(day, slot, kind) for day in ('2026-10-06', '2026-10-07', '2026-10-14') for slot, kind in ((AM, 0), (PM, 1))]


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
def test_pairs_before_the_rule_starts_count_only_beside_a_duty_under_it(board, severity):
    data = board(CLOSE_PAIRS, pairing(board), severity=severity)
    data['policies'][0]['starts_on'] = '2026-10-12'
    agree_on_pairs(data)


@pytest.mark.parametrize('severity', ['mandatory', 'advisory'])
@pytest.mark.parametrize('dates', [[('2026-10-05', '2026-10-12')], [('2026-10-07', '2026-10-15')],
                                   [('2026-10-05', '2026-10-08'), ('2026-10-07', '2026-10-15')], [('2026-10-07', '2026-10-08')]])
def test_an_exception_covers_the_pairs_that_are_worked_not_the_days_that_could_be(board, severity, dates):
    data = board(CLOSE_PAIRS, pairing(board), severity=severity)
    [pid], [policy] = data['people'], data['policies']
    policy['definition']['exception_allowed'] = True
    data['exceptions'] = [{'id': uid('exception', *span), 'status': 'approved', 'policy_id': policy['id'], 'policy_revision': 1,
                           'person_id': pid, 'starts_on': span[0], 'ends_on': span[1]} for span in dates]
    agree_on_pairs(data)


# ---- 3 and 4. Weekday rotation and slot fairness -------------------------------------------------------------------

def shape_flags(data, model):
    choices, by_person = entries(model, data)
    broken = {}
    add_patterns(model, {**data, 'policies': counting_views(data, data['policies'])}, by_person,
                 StrengthMultipliers().model_dump(), shape_breaches=broken)
    return choices, [(pid, flag) for (_, pid), flags in broken.items() for flag in flags]


def agree_on_every_roster(data):
    model = cp_model.CpModel()
    choices, flags = shape_flags(data, model)
    seen = set()
    for chosen in rosters(data):
        broken = {f['person_id'] for f in found(booked(data, chosen))}
        feasible, values = solve_each(model, choices, chosen, [flag for _, flag in flags])
        assert feasible
        assert {pid for (pid, _), value in zip(flags, values, strict=True) if value} == broken, chosen
        seen.add(bool(broken))
    assert seen == {False, True}  # the comparison saw both answers


def test_weekday_rotation_reports_the_same_weekday_two_weeks_running(board):
    days = ['2026-10-07', '2026-10-13', '2026-10-14', '2026-10-28']
    data = board([(d, AM, 0) for d in days], {'kind': 'weekday_rotation'}, scope={'assignment_type_id': board.first})
    [pid] = data['people']
    before = copy.deepcopy(data)
    assert found(booked(data, {(0, pid), (1, pid), (3, pid)})) == []  # another weekday, or two weeks between
    [finding] = found(booked(data, {(0, pid), (2, pid)}))
    assert (finding['code'], finding['severity']) == ('WEEKDAY_REPEATED', 'warning')
    assert data == before


@pytest.mark.parametrize('history', [0, 2])
def test_weekday_rotation_solver_agrees_with_the_check(board, history):
    sessions = [('2026-10-07', AM, 0), ('2026-10-08', AM, 1), ('2026-10-14', AM, 0), ('2026-10-15', AM, 0), ('2026-10-21', PM, 0)]
    agree_on_every_roster(board(sessions, {'kind': 'weekday_rotation'}, scope={'assignment_type_id': board.first},
                                history=history))


SLOTS = [('2026-10-07', PM, 0), ('2026-10-14', PM, 0), ('2026-10-21', PM, 0), ('2026-10-28', PM, 0)]
SLOT_SCOPE = {'weekdays': [2], 'start_time': '12:00', 'end_time': '18:00'}


def test_a_slot_is_shared_in_turn_and_evenly(board):
    data = board([*SLOTS, ('2026-10-15', PM, 0)], {'kind': 'slot_fairness'}, scope=SLOT_SCOPE, people=2)
    one, two = sorted(data['people'])
    def codes(*turns):
        return sorted((f['person_id'] == one, f['code']) for f in found(booked(data, set(turns))))
    assert codes((0, one), (1, two), (2, one), (3, two)) == []
    assert codes((0, one), (4, one)) == []  # Thursday is not this slot
    assert codes((0, one), (1, one), (2, two)) == [(True, 'SLOT_REPEATED')]
    assert codes((0, one), (2, one)) == [(True, 'SLOT_UNEVEN')]  # two ahead of a person with none


@pytest.mark.parametrize('rule', [{}, {'avoid_consecutive_weeks': False}, {'tolerance_units': 0}])
@pytest.mark.parametrize('history', [0, 1])
def test_slot_fairness_solver_agrees_with_the_check(board, rule, history):
    agree_on_every_roster(board(SLOTS[:3], {'kind': 'slot_fairness', **rule}, scope=SLOT_SCOPE, people=2, history=history))


def test_turns_published_before_this_rota_count(board):
    from packages.domain.patterns import alternation_history_key, duty_alternation_policies
    data = board(SLOTS, {'kind': 'slot_fairness'}, scope=SLOT_SCOPE, people=2)
    one, two = sorted(data['people'])
    [policy] = duty_alternation_policies(data)
    data['fairness_history'] = {alternation_history_key(policy): {'until': '2026-10-05', 'people': {one: {'value': 2}}}}
    assert [f['code'] for f in found(booked(data, {(0, one)}))] == ['SLOT_UNEVEN']
    assert found(booked(data, {(0, two)})) == []


# ---- 5. Stepped supervision cadence --------------------------------------------------------------------------------

ROTATION = [{'rotation_type_id': uid('rotation'), 'starts_on': '2027-01-04', 'ends_on': '2027-02-01'}]
WEEKLY = ['2027-01-05', '2027-01-12', '2027-01-19', '2027-01-26']


def cadence(h, paired, *, days=WEEKLY, rotations=ROTATION, **more):
    from tests.test_supervision_continuity import _uid
    data, sup1, _, trainee, _ = _continuity_data(
        h, rotations=rotations, shift_days=days, severity='advisory', period_days=7, workspace_start='2027-01-04',
        workspace_end='2027-02-01', focus_from='2027-01-04', pre_pairs={day: _uid('sup', 1) for day in paired})
    rule = data['policies'][0]['definition']['rule']
    rule.update({'fallback_period_days': 14, **more})
    data['policies'][0]['definition'] = PolicyDefinition.model_validate(data['policies'][0]['definition']).model_dump(mode='json')
    return data


def continuity(data):
    return [f for f in evaluate(data)['findings'] if f['code'] == 'SUPERVISION_CONTINUITY']


def test_a_missed_usual_window_costs_less_than_a_missed_fallback(h):
    assert continuity(cadence(h, WEEKLY)) == []
    [usual] = continuity(cadence(h, [WEEKLY[0], WEEKLY[2]]))  # every second week: the fallback is met
    [fallback] = continuity(cadence(h, WEEKLY[:2]))
    assert (usual['detail']['penalty_percent'], usual['detail']['fallback_missed']) == (50, False)
    assert (fallback['detail']['penalty_percent'], fallback['detail']['fallback_missed']) == (100, True)
    [cheap] = continuity(cadence(h, [WEEKLY[0], WEEKLY[2]], primary_miss_percent=20))
    assert cheap['detail']['penalty_percent'] == 20
    assert {usual['severity'], fallback['severity']} == {'warning'}

    def rules(data):
        return schedule_score(data, evaluate(data), data['generation_options'])['components']['rules']['value']
    every, second, none = (rules(cadence(h, days)) for days in (WEEKLY, WEEKLY[::2], WEEKLY[:2]))
    assert every > second > none
    assert every - second == pytest.approx((every - none) / 2, abs=1e-3)


def test_without_a_fallback_the_finding_and_its_cost_are_as_before(h):
    data = cadence(h, WEEKLY[:2])
    for field in ('fallback_period_days',):
        data['policies'][0]['definition']['rule'].pop(field)
    [finding] = continuity(data)
    assert not {'penalty_percent', 'fallback_missed'} & finding['detail'].keys()
    assert finding['detail']['period_days'] == 7


@pytest.mark.parametrize('days,percent', [(WEEKLY, 0), (WEEKLY[::2], 50), (WEEKLY[:2], 100)])
def test_cadence_solver_scores_what_the_check_scores(h, days, percent):
    """With sessions only on some weeks the best cadence is known, and the solver's value is the check's."""
    data = cadence(h, [], days=days)
    result = generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    costs = [f['detail']['penalty_percent'] for f in check['findings'] if f['code'] == 'SUPERVISION_CONTINUITY']
    assert costs == ([percent] if percent else [])
    scored = schedule_score(draft, check, data['generation_options'])
    assert result['compiled_component_values']['rules'] == pytest.approx(scored['components']['rules']['value'], abs=1e-4)


def rotation(ends_on):
    return [{**ROTATION[0], 'ends_on': ends_on}]


@pytest.mark.parametrize('ends_on,days,paired,costs', [
    ('2027-01-11', WEEKLY[:1], WEEKLY[:1], []),  # one week, met: there is no second week to ask for the second pairing
    ('2027-01-17', WEEKLY[:1], WEEKLY[:1], []),  # 13 days, still one usual window
    ('2027-01-11', WEEKLY[:1], [], [(50, False)]),
    ('2027-01-18', WEEKLY[:2], WEEKLY[:2], []),  # a whole fallback window counts again
    ('2027-01-18', WEEKLY[:2], WEEKLY[:1], [(100, True)]),
])
def test_a_rotation_shorter_than_the_fallback_has_only_its_usual_windows(h, ends_on, days, paired, costs):
    data = cadence(h, paired, days=days, rotations=rotation(ends_on), fallback_minimum_pairings=2)
    assert [(f['detail']['penalty_percent'], f['detail']['fallback_missed']) for f in continuity(data)] == costs


@pytest.mark.parametrize('ends_on,days,percent', [('2027-01-11', WEEKLY[:1], 0), ('2027-01-17', WEEKLY[:1], 0),
                                                  ('2027-01-11', [], 50), ('2027-01-18', WEEKLY[:1], 100)])
def test_short_rotation_solver_scores_what_the_check_scores(h, ends_on, days, percent):
    # The last week lies after the rotation, so a rota without a usable session still has one to fill.
    data = cadence(h, [], days=[*days, WEEKLY[3]], rotations=rotation(ends_on), fallback_minimum_pairings=2)
    result = generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    draft = apply(data, result)
    check = evaluate(draft)
    assert [f['detail']['penalty_percent'] for f in check['findings'] if f['code'] == 'SUPERVISION_CONTINUITY'] == (
        [percent] if percent else [])
    scored = schedule_score(draft, check, data['generation_options'])
    assert result['compiled_component_values']['rules'] == pytest.approx(scored['components']['rules']['value'], abs=1e-4)


# ---- End to end ----------------------------------------------------------------------------------------------------

def test_saved_rules_guide_a_whole_run_and_its_check(h):
    """Through the API: a mandatory pairing limit and a quota that shrinks beside another duty, then a solver run."""
    second = h.configure('assignment_types', {'name': 'Afternoon duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    first = h.seed['type']
    h.policy({'kind': 'day_pairing_limit', 'maximum': 0, 'window_weeks': 1, 'first_where': types(first),
              'second_where': types(second)}, severity='mandatory')
    h.policy({**QUOTA, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'window_alignment': 'rolling', 'amount': 1,
              'assignment_type_ids': [first], 'adjust_mode': 'zero', 'adjust_when': types(second)}, severity='mandatory')
    w = h.workspace()
    for kind, (start, end) in ((first, AM), (second, PM)):
        w = h.shift(w, typ=kind, start=f'2026-10-05T{start}:00+02:00', end=f'2026-10-05T{end}:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    result = generate(data, 15, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    people = [a['participant']['person_id'] for a in result['additions']]
    assert len(people) == 2 and len(set(people)) == 2  # one person may not do both
    assert not [f for f in evaluate(apply(data, result))['findings'] if f['severity'] == 'error']


def test_a_rule_may_not_name_another_departments_records(h):
    body = {'name': 'Pairs', 'owner': 'Owner', 'source': 'Synthetic', 'starts_on': '2020-01-01', 'definition': {
        'scope': {}, 'severity': 'mandatory', 'rule': {'kind': 'day_pairing_limit', 'first_where': types(uid('unknown')),
                                                       'second_where': types(h.seed['type'])}}}
    assert h.command('coordinator', 'policy.create', body, status=404)


def test_the_fill_list_sees_a_duty_that_lowers_the_number(h):
    """A duty outside the quota can break it by lowering its number: the list may not skip that person's quota check."""
    from apps.api.services import staffing
    from packages.contracts import schemas as s
    from tests.test_staffing_speedup_equivalence import _actor, transaction
    second = h.configure('assignment_types', {'name': 'Trigger duty', 'starts_on': '2020-01-01', 'definition': {
        'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    policy = h.policy({**QUOTA, 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'window_alignment': 'rolling', 'amount': 5,
                       'assignment_type_ids': [h.seed['type']], 'adjust_mode': 'zero', 'adjust_when': types(second)},
                      severity='mandatory')
    busy, free = h.seed['people'][:2]
    w = h.shift(h.workspace(), people=[busy])['workspace']
    created = h.shift(w, typ=second, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])
    w = h.refresh_draft_baseline(created['workspace'])
    with transaction(h.app.state.engine) as db:
        rows = staffing.fill_options(db, _actor(h), s.FillOptionsInput(
            workspace_id=w['id'], expected_revision=w['revision'], shift_id=created['shifts'][0]['id']))['candidates']
    blocked = {row['person_id'] for row in rows for f in row['findings'] if f.get('rule_id') == policy['id']}
    assert busy in blocked and free not in blocked

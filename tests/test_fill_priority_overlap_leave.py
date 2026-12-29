"""Allocation-order round measurements exclude overlapping typed-reason leave bookings (#5280).

Matches validation.py's two-sided DoubleBooked exclusion from #5128: a person on approved leave
kept with a typed override_reason must not be counted on either overlapping booking when
fill_priority._order_rounds evaluates available cover, while non-overlapping, abutting,
cancelled-peer, and non-leave bookings continue to count as before.
"""
from copy import deepcopy
from datetime import timedelta

import pytest

from packages.domain import fill_priority, validation
from packages.domain.conditions import active_rules, counting_views
from packages.domain.participation import presence_intervals
from packages.domain.recurrence import inactive
from packages.domain.time import aware
from packages.domain.validation import evaluate, finding_observations, staffing_peers
from tests.overlap_rotas import REASON
from tests.rota_strategies import CLINIC, participant, policy, snapshot, uid
from tests.test_rule_catalogue_guard import catalogue

P0, P1, P2 = uid('p0'), uid('p1'), uid('p2')
D0, D1 = uid('d0'), uid('d1')
SAME_TIME, PARTLY, APART = ('day', 'day'), ('day', 'late'), ('day', 'night')


def _order_policy(dept, *, rank=10):
    pol = catalogue('allocation_order', {
        'id': uid(f'order-line-{rank}'),
        'who': {'all': True},
        'where': {'all': True},
        'when': {'all': True},
        'numbers': {'session_priority': {'value': rank, 'level': 'medium'}},
        'apply_max_deficit': 0,
    })
    pol['definition']['rule']['catalogue_version'] = 2
    pol['department_id'] = dept
    return pol


def _credit_condition_rota(kept, *, kinds=SAME_TIME, leave=True, aggregation='service_group', abutting=False):
    """P0 and P2 are independent; P1 is conditional (needs >=1 independent colleague for credit)."""
    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3,
        'duties': [[0, kind] for kind in kinds], 'rules': [],
        'leave': [[0, 0], [0, 1]] if leave else [],
        'cover': {kind: [0, 4] for kind in kinds}, 'placed': [],
    })
    dept = data['workspace']['department_id']
    cat_ind, cat_cnd = uid('cat-ind'), uid('cat-cnd')
    data['categories'][cat_ind] = {'id': cat_ind, 'name': 'Independent', 'active': True}
    data['categories'][cat_cnd] = {'id': cat_cnd, 'name': 'Conditional', 'active': True}
    data['memberships'] = [
        {'id': uid('m0'), 'person_id': P0, 'category_id': cat_ind, 'department_id': dept, 'active': True},
        {'id': uid('m1'), 'person_id': P1, 'category_id': cat_cnd, 'department_id': dept, 'active': True},
        {'id': uid('m2'), 'person_id': P2, 'category_id': cat_ind, 'department_id': dept, 'active': True},
    ]
    if abutting:
        day = aware('2027-06-14T00:00:00+00:00')
        spans = ((8, 12), (12, 16))
        for shift, (start_h, end_h) in zip(data['shifts'], spans):
            shift['start'] = (day + timedelta(hours=start_h)).isoformat()
            shift['end'] = (day + timedelta(hours=end_h)).isoformat()
    cov = policy('cond-cov', {
        'kind': 'minimum_cover',
        'minimum': 1,
        'aggregation': aggregation,
        'credit_conditions': {'conditions': [{'field': 'category_ids', 'values': [cat_cnd]}]},
        'credit_minimum_others': 1,
    }, {'service_ids': [CLINIC]})
    cov['department_id'] = dept
    data['policies'] = [_order_policy(dept), cov]
    for sid, pid, reason in kept:
        duty = next(r for r in data['shifts'] if r['id'] == sid)
        duty['participants'].append({
            **participant(sid, pid, duty['start'], duty['end']),
            'fixed': True,
            'override_reason': reason,
        })
    return data


def _companion_rota(kept, *, kinds=PARTLY, leave=True, abutting=False):
    """P0 is a qualified supervisor; P1 and P2 are eligible trainees."""
    data = snapshot({
        'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3,
        'duties': [[0, kind] for kind in kinds], 'rules': [],
        'leave': [[0, 0], [0, 1]] if leave else [],
        'cover': {kind: [0, 4] for kind in kinds}, 'placed': [],
    })
    dept = data['workspace']['department_id']
    cat_sup, cat_trn, cap_sup = uid('cat-sup'), uid('cat-trn'), uid('cap-sup')
    data['categories'][cat_sup] = {'id': cat_sup, 'name': 'Supervisor', 'active': True}
    data['categories'][cat_trn] = {'id': cat_trn, 'name': 'Trainee', 'active': True}
    data['capabilities'][cap_sup] = {'id': cap_sup, 'name': 'Supervise', 'active': True}
    data['memberships'] = [
        {'id': uid('m0'), 'person_id': P0, 'category_id': cat_sup, 'department_id': dept, 'active': True},
        {'id': uid('m1'), 'person_id': P1, 'category_id': cat_trn, 'department_id': dept, 'active': True},
        {'id': uid('m2'), 'person_id': P2, 'category_id': cat_trn, 'department_id': dept, 'active': True},
    ]
    data['grants'] = [{
        'id': uid('g0'), 'person_id': P0, 'capability_id': cap_sup,
        'department_id': dept, 'service_id': None, 'active': True,
    }]
    if abutting:
        day = aware('2027-06-14T00:00:00+00:00')
        for shift, (start_h, end_h) in zip(data['shifts'], ((8, 12), (12, 16))):
            shift['start'] = (day + timedelta(hours=start_h)).isoformat()
            shift['end'] = (day + timedelta(hours=end_h)).isoformat()
    for shift in data['shifts']:
        tdef = shift['type_snapshot']['definition']
        tdef['supervision'] = {
            'trainee_category_ids': [cat_trn],
            'capability_id': cap_sup,
            'trainees_per_supervisor': 2,
        }
        tdef['requirements'] = []
        data['types'][shift['assignment_type_id']]['definition'] = tdef
    comp = policy('comp', {
        'kind': 'minimum_cover',
        'minimum': 1,
        'companion_count': 'supervisor',
        'when_conditions': {'conditions': [{'field': 'category_ids', 'values': [cat_sup]}]},
    }, {'service_ids': [CLINIC]})
    comp['department_id'] = dept
    data['policies'] = [_order_policy(dept), comp]
    for sid, pid, reason, role in kept:
        duty = next(r for r in data['shifts'] if r['id'] == sid)
        duty['participants'].append({
            **participant(sid, pid, duty['start'], duty['end']),
            'fixed': True,
            'override_reason': reason,
            'participation': role,
        })
    return data


def _round_summary(result):
    return [(r['worst_deficit'], r['worst_row']['available'], r['worst_row']['filled'])
            for r in result.get('allocation_rounds', ())]


def _scoped_gaps(result):
    return [f for f in finding_observations(result)
            if f['code'] == 'SCOPED_COVERAGE_GAP' and f['severity'] == 'error']


def _direct_round_measurements(data):
    """Call allocation_round_measurements directly without prebuilt overlap_pairs."""
    policies = active_rules(data['policies'], context=data)
    expanded = {**data, 'policies': policies}
    active_shifts = [s for s in data['shifts'] if not inactive(s)]
    focus = set(data['focus_ids'])
    focused = {s['id']: s for s in active_shifts if s['id'] in focus}
    presence = {(s['id'], p['person_id']): presence_intervals(p)
                for s in active_shifts for p in s['participants']}
    coverage = [{'shift_id': s['id'], 'start': s['start'], 'end': s['end']} for s in focused.values()]
    staffing = counting_views(expanded, [p for p in policies
                                         if p['definition']['rule']['kind'] in validation.STAFFING_RULE_KINDS])

    def cover_peers(pol, a, b):
        return staffing_peers(expanded, pol, a, b, shifts=active_shifts)

    return fill_priority.allocation_round_measurements(
        expanded, focused, presence, coverage, staffing, cover_peers,
    )


@pytest.mark.parametrize('kinds', [SAME_TIME, PARTLY], ids=['same-time', 'partly'])
@pytest.mark.parametrize('conditional_duty', [D0, D1], ids=['anchor', 'non-anchor'])
def test_pooled_order_rounds_excludes_overlapping_reasoned_leave_on_both_bookings(kinds, conditional_duty):
    """Both anchor and non-anchor bookings lose their typed reason when overlapping."""
    data = _credit_condition_rota([(D0, P0, REASON), (D1, P0, REASON), (conditional_duty, P1, None)], kinds=kinds)
    before = deepcopy(data)
    result = evaluate(data)
    assert data == before
    gaps = _scoped_gaps(result)
    assert gaps and {g['detail']['available'] for g in gaps} == {0}
    expected_available = 1 if kinds == SAME_TIME else 2
    # Conditional colleague on either overlapping duty cannot get credit from double-booked P0.
    assert _round_summary(result) == [(expected_available, expected_available, 0)]


@pytest.mark.parametrize('focused_duty', [D0, D1], ids=['anchor-focus', 'non-anchor-focus'])
def test_assignment_order_rounds_excludes_overlapping_reasoned_leave_even_against_context_peer(focused_duty):
    """Single-duty minimum_cover excludes reasoned leave overlapping an active peer outside focus_ids."""
    other_duty = D1 if focused_duty == D0 else D0
    data = _credit_condition_rota(
        [(focused_duty, P0, REASON), (other_duty, P0, None), (focused_duty, P1, None)],
        kinds=SAME_TIME,
        aggregation='assignment',
    )
    data['focus_ids'] = [focused_duty]
    before = deepcopy(data)
    result = evaluate(data)
    assert data == before
    [gap] = _scoped_gaps(result)
    assert gap['shift_id'] == focused_duty and gap['detail']['available'] == 0
    assert _round_summary(result) == [(1, 1, 0)]

    direct = _direct_round_measurements(data)
    assert data == before
    assert [(r['worst_deficit'], r['worst_row']['available'], r['worst_row']['filled']) for r in direct] == [(1, 1, 0)]


@pytest.mark.parametrize('kept', [
    [(D0, P0, REASON, 'supervisor'), (D1, P0, REASON, 'supervisor')],
    [(D0, P0, REASON, 'supervisor'), (D1, P0, None, 'supervisor')],
    [(D0, P0, None, 'supervisor'), (D1, P0, REASON, 'supervisor')],
], ids=['both-reasoned', 'anchor-reasoned', 'non-anchor-reasoned'])
def test_companion_order_rounds_excludes_overlapping_reasoned_leave_supervisor(kept):
    """A partly overlapping supervisor on leave with a typed reason triggers no companion demand on either duty."""
    data = _companion_rota(kept, kinds=PARTLY)
    before = deepcopy(data)
    result = evaluate(data)
    assert data == before
    assert _scoped_gaps(result) == []
    assert _round_summary(result) == []


def test_healthy_control_non_overlapping_and_abutting_reasoned_leave_still_counts():
    """Single, apart, and abutting reasoned leave bookings still count in _order_rounds."""
    single = _credit_condition_rota([(D0, P0, REASON), (D0, P1, None)], kinds=('day',))
    res_single = evaluate(single)
    assert _scoped_gaps(res_single) == []
    assert _round_summary(res_single) == [(0, 1, 1)]

    apart = _credit_condition_rota([(D0, P0, REASON), (D1, P0, REASON), (D0, P1, None), (D1, P1, None)], kinds=APART)
    res_apart = evaluate(apart)
    assert _scoped_gaps(res_apart) == []
    assert _round_summary(res_apart) == [(0, 2, 2)]

    abut = _credit_condition_rota(
        [(D0, P0, REASON), (D1, P0, REASON), (D0, P1, None), (D1, P1, None)],
        kinds=SAME_TIME,
        abutting=True,
    )
    res_abut = evaluate(abut)
    assert _scoped_gaps(res_abut) == []
    assert _round_summary(res_abut) == [(0, 2, 2)]

    comp_abut = _companion_rota(
        [(D0, P0, REASON, 'supervisor'), (D1, P0, REASON, 'supervisor')],
        kinds=SAME_TIME,
        abutting=True,
    )
    res_comp_abut = evaluate(comp_abut)
    assert len(_scoped_gaps(res_comp_abut)) == 2
    assert _round_summary(res_comp_abut) == [(2, 2, 0)]


@pytest.mark.parametrize('kinds', [SAME_TIME, PARTLY], ids=['same-time', 'partly'])
@pytest.mark.parametrize('reason', [None, REASON], ids=['no-reason', 'reason'])
def test_healthy_control_overlapping_non_leave_bookings_match_main(kinds, reason):
    """Without leave, an overlapping person needs no typed reason and still counts as on main."""
    data = _credit_condition_rota(
        [(D0, P0, reason), (D1, P0, reason), (D0, P1, None), (D1, P1, None)],
        kinds=kinds,
        leave=False,
    )
    result = evaluate(data)
    assert _scoped_gaps(result) == []
    expected_available = 1 if kinds == SAME_TIME else 2
    assert _round_summary(result) == [(0, expected_available, expected_available)]


def test_healthy_control_cancelled_overlapping_shift_does_not_void_reasoned_leave():
    """An inactive/cancelled overlapping shift never voids a typed-reason leave booking."""
    data = _credit_condition_rota([(D0, P0, REASON), (D1, P0, REASON), (D0, P1, None)], kinds=SAME_TIME)
    data['shifts'][1]['cancelled'] = True
    result = evaluate(data)
    assert _scoped_gaps(result) == []
    assert _round_summary(result) == [(0, 1, 1)]

    direct = _direct_round_measurements(data)
    assert [(r['worst_deficit'], r['worst_row']['available'], r['worst_row']['filled']) for r in direct] == [(0, 1, 1)]


def test_double_booked_built_once_per_call_and_reused_from_evaluate(monkeypatch):
    """No N+1 DoubleBooked construction inside inner shift or interval loops."""
    calls = 0
    real_double_booked = validation.DoubleBooked

    def counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return real_double_booked(*args, **kwargs)

    monkeypatch.setattr(validation, 'DoubleBooked', counted)

    data = _credit_condition_rota([(D0, P0, REASON), (D1, P0, REASON), (D0, P1, None)], kinds=PARTLY)
    res = evaluate(data)
    assert _round_summary(res) == [(2, 2, 0)]
    # evaluate() builds DoubleBooked once and passes it into allocation_round_measurements.
    assert calls == 1

    calls = 0
    direct = _direct_round_measurements(data)
    assert [(r['worst_deficit'], r['worst_row']['available'], r['worst_row']['filled']) for r in direct] == [(2, 2, 0)]
    # Direct _order_rounds call builds DoubleBooked once across all shifts and intervals.
    assert calls == 1


def test_apply_round_source_builds_fresh_double_booked_for_saved_snapshot(monkeypatch):
    """When apply_round_source is set, saved measurement does not reuse data's DoubleBooked."""
    data = _credit_condition_rota([(D0, P0, REASON), (D1, P0, REASON), (D0, P1, None)], kinds=SAME_TIME)
    launch = _credit_condition_rota([(D0, P0, REASON), (D0, P1, None)], kinds=SAME_TIME)
    data['_round_launch'] = (launch, launch, ())

    real_measure = fill_priority.allocation_round_measurements
    seen_calls = []

    def spy_measure(snapshot_arg, *args, **kwargs):
        seen_calls.append((snapshot_arg, kwargs.get('original'), kwargs.get('overlap_pairs')))
        # Simulate saved having non-overlapping shifts (e.g. D1 removed) while data still overlaps.
        if kwargs.get('original') is None:
            saved_without_overlap = {
                **snapshot_arg,
                'shifts': [s if s['id'] != D1 else {**s, 'participants': []} for s in snapshot_arg['shifts']],
            }
            return real_measure(saved_without_overlap, *args, **kwargs)
        return real_measure(snapshot_arg, *args, **kwargs)

    monkeypatch.setattr(fill_priority, 'allocation_round_measurements', spy_measure)

    result = evaluate(data, apply_round_source=launch)
    assert len(seen_calls) == 2
    # First call measures apply_rounds on data using evaluate()'s double_booked.
    assert seen_calls[0][1] is launch and isinstance(seen_calls[0][2], validation.DoubleBooked)
    # Second call measures allocation_rounds on saved with overlap_pairs=None so it builds from saved['shifts'].
    assert seen_calls[1][1] is None and seen_calls[1][2] is None
    assert [(r['worst_deficit'], r['worst_row']['available'], r['worst_row']['filled'])
            for r in result['_apply_rounds']] == [(1, 1, 0)]
    assert _round_summary(result) == [(0, 1, 1)]


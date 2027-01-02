"""Fair-share expectations prorate across eligible sub-spans instead of forcing catch-up (FR-01, #4821)."""
from copy import deepcopy
from datetime import date
from uuid import UUID

import pytest
from sqlalchemy import delete, select

from apps.api import models as m
from apps.api.db import transaction
from apps.api.services import fairness as fairness_svc
from ortools.sat.python import cp_model
from packages.contracts.schemas import PolicyDefinition
from packages.domain import fairness as f
from packages.domain.cp_sat import generate as cp_generate
from packages.domain.cp_sat_goals import add_score_goals
from packages.domain.cp_sat_score import SCORE_SCALE
from packages.domain.generation import generate as greedy_generate
from tests.test_weighted_goals import STRENGTHS, assert_losses, report_losses


def _solver_losses_for_people(data):
    model, choices, participants, presence = cp_model.CpModel(), {}, {}, []
    for shift in data['shifts']:
        for pid in sorted(data['people']):
            participant = next((p for p in shift['participants'] if p['person_id'] == pid),
                               {'person_id': pid, 'start': shift['start'], 'end': shift['end']})
            key = shift['id'], pid
            choices[key] = model.new_constant(int(participant in shift['participants']))
            participants[key] = participant
    terms = add_score_goals(model, data, choices, participants, {}, {}, set(data['focus_ids']),
                            STRENGTHS, presence=presence)
    model.minimize(sum(loss for _, loss in terms))
    assert model.validate() == ''
    solver = cp_model.CpSolver()
    solver.parameters.num_workers = 1
    solver.parameters.max_time_in_seconds = 5
    assert solver.solve(model) == cp_model.OPTIMAL
    return [(weight, solver.value(loss) / SCORE_SCALE) for (weight, loss), present in zip(terms, presence, strict=True)
            if solver.value(present)]


def _uid(n):
    return str(UUID(int=9000 + n))


A, B, C, DEPT = _uid(1), _uid(2), _uid(3), _uid(4)
CAT_JR, CAT_SR = _uid(5), _uid(6)
SVC, SVC_OTHER = _uid(7), _uid(8)
LOC, LTYPE, TYPE = _uid(9), _uid(10), _uid(11)
CAP, PROG, POL, RESTR = _uid(12), _uid(13), _uid(14), _uid(15)


def _world(
    *,
    mode='clinic',
    b_start='2026-10-15',
    b_end=None,
    b_extra_spans=(),
    first='2026-10-01',
    last='2026-10-29',
    days=(2, 5, 9, 16, 19, 23),
    tz='UTC',
    rule_overrides=None,
    goal_scope=None,
    share_adjustment=None,
    leave_rows=(),
    b_inactive_from=None,
    include_c_full=False,
):
    """Build a synthetic department where A is eligible all period and B changes eligibility mid-period."""
    people_ids = [A, B, C] if include_c_full else [A, B]
    tdef = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    if mode == 'rank':
        tdef['allowed_category_ids'] = [CAT_SR]
    elif mode == 'skill':
        tdef['requirements'][0]['capabilities'] = [{'capability_id': CAP, 'minimum': 1}]
    elif mode == 'programme':
        tdef['programme_required'] = True
        tdef['required_programme_ids'] = [PROG]
    elif mode == 'lead':
        tdef['lead'] = {'minimum': 1, 'maximum': 1, 'category_ids': [CAT_SR], 'capability_ids': []}
        tdef['requirements'][0].update(minimum=1, target=1, maximum=2)
    elif mode == 'supervision':
        tdef['supervision'] = {
            'trainee_category_ids': [CAT_JR],
            'capability_id': CAP,
            'trainees_per_supervisor': 1,
            'require_pairing': True,
        }

    shifts = []
    for idx, day in enumerate(days, 1):
        day_str = day if isinstance(day, str) else f'{first[:8]}{day:02d}'
        s = f'{day_str}T08:00:00+00:00'
        e = f'{day_str}T12:00:00+00:00'
        shifts.append({
            'id': _uid(100 + idx), 'start': s, 'end': e, 'cancelled': False, 'closed': False, 'locked': False,
            'assignment_type_id': TYPE, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
            'series_id': None, 'attributes': {},
            'type_snapshot': {'name': 'Synthetic Duty', 'definition': deepcopy(tdef)},
            'participants': [],
        })

    def _spans(default_start='2020-01-01'):
        if b_extra_spans:
            return list(b_extra_spans)
        return [(b_start, b_end)]

    memberships = [
        {'id': _uid(201), 'person_id': A, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None},
    ]
    if include_c_full:
        memberships.append(
            {'id': _uid(299), 'person_id': C, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None},
        )
    if mode in ('rank', 'restriction', 'lead'):
        # B is a department member throughout the period, changing rank mid-period.
        if b_extra_spans:
            memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': '2020-01-01', 'ends_on': b_extra_spans[0][0]})
            for i, (lo, hi) in enumerate(b_extra_spans):
                memberships.append({'id': _uid(210 + i), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': lo, 'ends_on': hi})
                if hi is not None:
                    nxt = b_extra_spans[i + 1][0] if i + 1 < len(b_extra_spans) else None
                    memberships.append({'id': _uid(220 + i), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': hi, 'ends_on': nxt})
        else:
            if b_start and b_start > '2020-01-01':
                memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': '2020-01-01', 'ends_on': b_start})
            memberships.append({'id': _uid(203), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': b_start or '2020-01-01', 'ends_on': b_end})
            if b_end:
                memberships.append({'id': _uid(204), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_JR, 'starts_on': b_end, 'ends_on': None})
    else:
        memberships.append({'id': _uid(202), 'person_id': B, 'department_id': DEPT, 'category_id': CAT_SR, 'starts_on': '2020-01-01', 'ends_on': None})

    eligibilities = [
        {'id': _uid(301), 'person_id': A, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
    ]
    if include_c_full:
        eligibilities.append({'id': _uid(399), 'person_id': C, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
    if mode == 'clinic':
        for i, (lo, hi) in enumerate(_spans()):
            eligibilities.append({'id': _uid(310 + i), 'person_id': B, 'service_id': SVC, 'active': True, 'starts_on': lo, 'ends_on': hi})
    else:
        eligibilities.append({'id': _uid(302), 'person_id': B, 'service_id': SVC, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})

    grants = []
    if mode in ('skill', 'supervision'):
        grants.append({'id': _uid(401), 'person_id': A, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
        if include_c_full:
            grants.append({'id': _uid(499), 'person_id': C, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None})
        for i, (lo, hi) in enumerate(_spans()):
            grants.append({'id': _uid(410 + i), 'person_id': B, 'department_id': DEPT, 'capability_id': CAP, 'service_id': None, 'active': True, 'starts_on': lo, 'ends_on': hi})

    programme_memberships = []
    if mode == 'programme':
        programme_memberships.append({'id': _uid(501), 'person_id': A, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': '2020-01-01', 'ends_on': None})
        if include_c_full:
            programme_memberships.append({'id': _uid(599), 'person_id': C, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': '2020-01-01', 'ends_on': None})
        for i, (lo, hi) in enumerate(_spans()):
            programme_memberships.append({'id': _uid(510 + i), 'person_id': B, 'department_id': DEPT, 'programme_id': PROG, 'starts_on': lo, 'ends_on': hi})

    rule = {
        'kind': 'balance_goal', 'metric': 'duties', 'period': 'rota', 'aim': 'equal_share',
        'share_by': 'available_days', 'tolerance_percent': 0, 'tolerance_units': 0, 'optimize_greedy': True,
    }
    if rule_overrides:
        rule.update(rule_overrides)

    policies = []
    if share_adjustment is not None:
        # Catalogue fair_share with a per-person FTE adjustment on B.
        lines = [
            {'id': _uid(601), 'numbers': {'apply': {'value': None, 'level': 'high'}}, 'settings': {'balance_goal': {}}},
            {'id': _uid(602), 'who': {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [B]}]},
             'numbers': {'apply': {'value': None, 'level': 'high'}},
             'settings': {'balance_goal': {'share_adjustment': share_adjustment}}},
        ]
        settings = {k: v for k, v in rule.items() if k != 'kind'}
        policies.append({
            'id': POL, 'name': 'Fair share duties', 'kind': 'catalogue', 'department_id': DEPT,
            'status': 'active', 'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {'rule': {'kind': 'catalogue', 'id': 'fair_share', 'catalogue_version': 2,
                                    'settings': {'balance_goal': settings}, 'lines': lines}},
        })
    else:
        goal_def = PolicyDefinition.model_validate({
            'severity': 'advisory', 'strength': 'high', 'scope': goal_scope or {}, 'rule': rule,
        }, context={'historical': True}).model_dump(mode='json')
        policies.append({
            'id': POL, 'name': 'Fair share duties', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': goal_def,
        })

    if mode == 'restriction':
        restr_def = PolicyDefinition.model_validate({
            'severity': 'mandatory',
            'scope': {'category_ids': [CAT_JR]},
            'rule': {'kind': 'restriction'},
        }, context={'historical': True}).model_dump(mode='json')
        policies.append({
            'id': RESTR, 'name': 'No junior on senior duty', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': restr_def,
        })

    people = {
        pid: {
            'id': pid, 'display_name': f'Staff {idx}', 'active': not (pid == B and b_inactive_from),
            'inactive_from': b_inactive_from if pid == B else None, 'tags': [],
        }
        for idx, pid in enumerate(people_ids, 1)
    }

    return {
        'organisation': {'id': _uid(90), 'timezone': tz, 'week_start': 0},
        'department': {'id': DEPT, 'weekend_days': [5, 6]},
        'workspace': {'id': _uid(91), 'department_id': DEPT, 'starts_on': first, 'ends_on': last},
        'people': people,
        'memberships': memberships, 'eligibilities': eligibilities, 'grants': grants,
        'programme_memberships': programme_memberships, 'rotations': [],
        'availability': [{'id': _uid(700 + i), **row} if 'id' not in row else row for i, row in enumerate(leave_rows)],
        'closures': [], 'operating_calendars': {}, 'resources': {}, 'resource_types': {},
        'resource_bookings': [], 'resource_closures': [], 'wishes': [], 'mentorships': [],
        'categories': {
            CAT_JR: {'id': CAT_JR, 'name': 'Junior', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            CAT_SR: {'id': CAT_SR, 'name': 'Senior', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'services': {
            SVC: {'id': SVC, 'name': 'Clinic A', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
            SVC_OTHER: {'id': SVC_OTHER, 'name': 'Clinic B', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None},
        },
        'location_types': {LTYPE: {'id': LTYPE, 'name': 'Room', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'locations': {LOC: {'id': LOC, 'name': 'Room 1', 'department_id': DEPT, 'location_type_id': LTYPE, 'active': True, 'parent_id': None, 'capacity': 10, 'starts_on': '2020-01-01', 'ends_on': None}},
        'capabilities': {CAP: {'id': CAP, 'name': 'Skill X', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'programmes': {PROG: {'id': PROG, 'name': 'Prog Y', 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}},
        'types': {TYPE: {'id': TYPE, 'name': 'Synthetic Duty', 'department_id': DEPT, 'active': True, 'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': tdef}},
        'policies': policies, 'exceptions': [], 'lead_balance': 'off',
        'shifts': shifts, 'focus_ids': [s['id'] for s in shifts], 'fingerprint': 'fr01-repro',
        'generation_options': {'shortlist_width': 0},
    }


@pytest.mark.parametrize('mode', ['clinic', 'rank', 'skill', 'programme', 'restriction'])
def test_mid_period_eligibility_start_prorates_report_and_prevents_autoschedule_overload(mode):
    data = _world(mode=mode, b_start='2026-10-15')
    before = deepcopy(data)

    # Report prorates B to 14/42 = 2.0 and A to 28/42 = 4.0 (not 3.0 / 3.0 catch-up).
    report = f.goal_report(data, data['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: r for r in report['people']}
    assert (rows[A]['available_days'], rows[A]['expected']) == (28.0, 4.0)
    assert (rows[B]['available_days'], rows[B]['expected']) == (14.0, 2.0)
    assert report['score'] == 100.0

    # CP-SAT assigns A=4, B=2 (does NOT overload B with all 3 second-half duties).
    cp = cp_generate(data, 15, deterministic=True)
    assert cp['status'] == 'candidate_feasible'
    cp_counts = {p: sum(a['participant']['person_id'] == p for a in cp['additions']) for p in (A, B)}
    assert cp_counts == {A: 4, B: 2}
    cp_goal = next(g for g in cp['validation']['goals'] if g['policy_id'] == POL)
    assert cp_goal['score'] == 100.0

    # Bounded-greedy also assigns A=4, B=2.
    gr = greedy_generate(data)
    assert gr['status'] == 'candidate_feasible'
    gr_counts = {p: sum(a['participant']['person_id'] == p for a in gr['additions']) for p in (A, B)}
    assert gr_counts == {A: 4, B: 2}

    # Caller snapshot is never mutated.
    assert data == before


@pytest.mark.parametrize('mode', ['clinic', 'rank', 'skill', 'programme'])
def test_mid_period_eligibility_end_and_disjoint_subspans_prorate_accurately(mode):
    # Departing mid-period (eligible Oct 1..15 only): 14 days vs 28 days.
    departing = _world(mode=mode, b_start='2020-01-01', b_end='2026-10-15')
    report = f.goal_report(departing, departing['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: r for r in report['people']}
    assert (rows[A]['available_days'], rows[A]['expected']) == (28.0, 4.0)
    assert (rows[B]['available_days'], rows[B]['expected']) == (14.0, 2.0)

    # Disjoint eligible sub-spans (Oct 1..8 and Oct 22..29 = 14 days total).
    gapped = _world(mode=mode, b_extra_spans=[('2026-10-01', '2026-10-08'), ('2026-10-22', '2026-10-29')])
    report_gap = f.goal_report(gapped, gapped['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows_gap = {r['person_id']: r for r in report_gap['people']}
    assert (rows_gap[A]['available_days'], rows_gap[A]['expected']) == (28.0, 4.0)
    assert (rows_gap[B]['available_days'], rows_gap[B]['expected']) == (14.0, 2.0)


def test_mid_period_person_deactivation_prorates_from_inactive_from():
    data = _world(mode='clinic', b_start='2020-01-01', b_inactive_from='2026-10-15')
    report = f.goal_report(data, data['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: r for r in report['people']}
    assert (rows[A]['available_days'], rows[A]['expected']) == (28.0, 4.0)
    assert (rows[B]['available_days'], rows[B]['expected']) == (14.0, 2.0)


def test_full_period_eligible_colleagues_preserve_exact_parity():
    data = _world(
        mode='clinic', b_start='2020-01-01', include_c_full=True,
        leave_rows=[{'person_id': A, 'kind': 'approved_leave',
                     'start': '2026-10-05T00:00:00+00:00', 'end': '2026-10-09T00:00:00+00:00'}],
    )
    # available_days: A=24, B=28, C=28 (total 80); total duties=8 -> A=2.4, B=2.8, C=2.8.
    report = f.goal_report(data, data['policies'][0], planned_values=({A: 2, B: 3, C: 3}, {}))
    rows = {r['person_id']: (r['available_days'], r['expected']) for r in report['people']}
    assert rows == {A: (24.0, 2.4), B: (28.0, 2.8), C: (28.0, 2.8)}

    # share_by='equal': leave does not reduce full-period eligible A; all 3 expect 2.0 of 6.
    eq = _world(
        mode='clinic', b_start='2020-01-01', include_c_full=True,
        rule_overrides={'share_by': 'equal'},
        leave_rows=[{'person_id': A, 'kind': 'approved_leave',
                     'start': '2026-10-05T00:00:00+00:00', 'end': '2026-10-09T00:00:00+00:00'}],
    )
    eq_report = f.goal_report(eq, eq['policies'][0], planned_values=({A: 2, B: 2, C: 2}, {}))
    assert {r['person_id']: r['expected'] for r in eq_report['people']} == {A: 2.0, B: 2.0, C: 2.0}


def test_leave_and_fte_adjustment_compose_with_eligibility_proration():
    # B eligible Oct 15..29 (14d), leave Oct 3..8 (ineligible - ignored) + leave Oct 18..20 (2d -> 12 avail days).
    # A eligible Oct 1..29 (28d), leave Oct 2..6 (4d -> 24 avail days).
    # Ratio: A=24, B=12 -> 2/3 and 1/3 -> of 6 duties, A=4.0, B=2.0.
    leave_rows = [
        {'person_id': A, 'kind': 'approved_leave', 'start': '2026-10-02T00:00:00+00:00', 'end': '2026-10-06T00:00:00+00:00'},
        {'person_id': B, 'kind': 'approved_leave', 'start': '2026-10-03T00:00:00+00:00', 'end': '2026-10-08T00:00:00+00:00'},
        {'person_id': B, 'kind': 'approved_leave', 'start': '2026-10-18T00:00:00+00:00', 'end': '2026-10-20T00:00:00+00:00'},
    ]
    data = _world(mode='clinic', b_start='2026-10-15', leave_rows=leave_rows)
    report = f.goal_report(data, data['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: (r['available_days'], r['expected']) for r in report['people']}
    assert rows == {A: (24.0, 4.0), B: (12.0, 2.0)}

    # Part-time 0.5 FTE (share_adjustment=50%) on B eligible 14d vs full-time A eligible 28d -> 28 vs 7 (80% vs 20%).
    fte = _world(mode='clinic', b_start='2026-10-15', share_adjustment={'mode': 'percent', 'value': 50})
    [fte_report] = f.goal_reports(fte, planned_values=({A: 4, B: 1}, {}))
    fte_rows = {r['person_id']: (r['available_days'], r['expected']) for r in fte_report['people']}
    assert fte_rows == {A: (28.0, 4.0), B: (14.0, 1.0)}


@pytest.mark.parametrize('rule_overrides,expected_a,expected_b', [
    ({'share_by': 'equal'}, 4.0, 2.0),
    ({'aim': 'target', 'amount': 4}, 4.0, 2.0),
])
def test_equal_share_and_target_prorate_and_match_cp_sat_score_compiler(rule_overrides, expected_a, expected_b):
    # A has 4 days leave (ignored by equal & target); B becomes eligible Oct 15 (14 of 28 days).
    leave_rows = [{'person_id': A, 'kind': 'approved_leave',
                   'start': '2026-10-02T00:00:00+00:00', 'end': '2026-10-06T00:00:00+00:00'}]
    data = _world(mode='clinic', b_start='2026-10-15', rule_overrides=rule_overrides, leave_rows=leave_rows)
    # Exact hit (A=4, B=2): zero loss in both report and CP-SAT score compiler.
    for idx, shift in enumerate(data['shifts']):
        pid = A if idx < 4 else B
        shift['participants'] = [{'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                                  'participation': 'staff', 'overtime': False, 'team_lead': False}]
    [report] = f.goal_reports(data)
    rows = {r['person_id']: r['expected'] for r in report['people']}
    assert rows == {A: expected_a, B: expected_b}
    assert report['score'] == 100.0
    assert_losses(_solver_losses_for_people(data), report_losses(data))

    # Overloaded B (A=3, B=3): non-zero loss matches identically between report and CP-SAT score compiler.
    for idx, shift in enumerate(data['shifts']):
        pid = A if idx < 3 else B
        shift['participants'] = [{'person_id': pid, 'start': shift['start'], 'end': shift['end'],
                                  'participation': 'staff', 'overtime': False, 'team_lead': False}]
    overloaded_losses = report_losses(data)
    assert overloaded_losses[0][1] > 0
    assert_losses(_solver_losses_for_people(data), overloaded_losses)


def test_workload_spread_and_lead_and_supervision_prorate_from_eligibility_start():
    # Built-in workload_spread (share_by='equal'): B eligible 14d vs A 28d -> expected 4 vs 2 duties.
    wl = _world(mode='clinic', b_start='2026-10-15',
                rule_overrides={'metric': 'workload', 'aim': 'workload_spread', 'share_by': 'equal'})
    wl['generation_options'] = {'balance_measure': 'duties'}
    wl_report = f.goal_report(wl, wl['policies'][0])
    wl_rows = {r['person_id']: round(r['expected'], 2) for r in wl_report['people']}
    assert wl_rows == {A: 4.0, B: 2.0}

    # lead_turns: B promoted to Senior lead rank on Oct 15.
    lead = _world(mode='lead', b_start='2026-10-15', rule_overrides={'metric': 'lead_turns'})
    lead_report = f.goal_report(lead, lead['policies'][0], planned_values=({A: 4, B: 2}, {}))
    lead_rows = {r['person_id']: (r['available_days'], r['expected']) for r in lead_report['people']}
    assert lead_rows == {A: (28.0, 4.0), B: (14.0, 2.0)}

    # supervision (share_by='available_days'): B receives supervisor capability on Oct 15.
    sup = _world(mode='supervision', b_start='2026-10-15',
                 rule_overrides={'metric': 'supervision', 'share_by': 'available_days'})
    sup_report = f.goal_report(sup, sup['policies'][0], planned_values=({A: 4, B: 2}, {}))
    sup_rows = {r['person_id']: (r['available_days'], r['expected']) for r in sup_report['people']}
    assert sup_rows == {A: (28.0, 4.0), B: (14.0, 2.0)}


@pytest.mark.parametrize('first,last,b_start,days,expected_a_days,expected_b_days', [
    # Europe/London spring-forward on 2026-03-29 (23h day): 14d period, B starts on DST day (7d).
    ('2026-03-22', '2026-04-05', '2026-03-29',
     ('2026-03-23', '2026-03-25', '2026-03-27', '2026-03-30', '2026-04-01', '2026-04-03'), 14.0, 7.0),
    # Europe/London fall-back on 2026-10-25 (25h day): 14d period, B starts on DST day (7d).
    ('2026-10-18', '2026-11-01', '2026-10-25',
     ('2026-10-19', '2026-10-21', '2026-10-23', '2026-10-26', '2026-10-28', '2026-10-30'), 14.0, 7.0),
])
def test_dst_boundary_eligibility_start_keeps_exact_local_day_counts(
    first, last, b_start, days, expected_a_days, expected_b_days,
):
    data = _world(mode='clinic', b_start=b_start, first=first, last=last, days=days, tz='Europe/London')
    report = f.goal_report(data, data['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: (r['available_days'], r['expected']) for r in report['people']}
    assert rows == {A: (expected_a_days, 4.0), B: (expected_b_days, 2.0)}


def test_fairness_api_goals_and_distribution_match_domain_proration_across_rotas(h):
    """End-to-end multi-rota test: B becomes eligible for clinic S in Rota 2; both Goals & Distribution APIs prorate."""
    a, b, c = h.seed['people']
    svc = h.seed['services'][0]

    # Put c on leave all month so the audience is cleanly {a, b}, and start b's clinic S eligibility on Oct 15.
    h.command('coordinator', 'availability.record', {
        'person_id': c, 'kind': 'recorded_leave', 'private_reason': 'Away',
        'start': '2026-10-01T00:00:00+02:00', 'end': '2026-11-01T00:00:00+02:00',
    })
    with transaction(h.app.state.engine, write=True) as db:
        for row in db.scalars(select(m.Eligibility).where(m.Eligibility.person_id == b, m.Eligibility.service_id == svc)):
            row.starts_on = date(2026, 10, 15)
        db.get(m.Organisation, h.seed['organisation_id']).input_revision += 1

    saved = h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'period': 'month', 'service_ids': [svc],
        'aim': 'equal_share', 'share_by': 'available_days', 'tolerance_percent': 0, 'tolerance_units': 0,
    }, {}, severity='advisory')

    # Rota 1 (Oct 1..15): only a is eligible for svc; a works 3 duties.
    w1 = h.workspace('Rota 1', '2026-10-01', '2026-10-15')
    for day in (2, 5, 9):
        s, e = f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00'
        w1 = h.shift(w1, start=s, end=e, people=[a], service=0)['workspace']
    h.publish(w1)

    # Rota 2 (Oct 15..29): b is now eligible for svc; 3 open duties.
    w2 = h.workspace('Rota 2', '2026-10-15', '2026-10-29')
    for day in (16, 19, 23):
        s, e = f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00'
        w2 = h.shift(w2, start=s, end=e, people=[], service=0)['workspace']

    snap2 = h.snapshot(w2)
    hist_people = snap2['fairness_history'][saved['id']]['people']
    assert hist_people[a]['available'] == 14.0
    assert hist_people.get(b, {}).get('available', 0.0) == 0.0

    # Auto-schedule on Rota 2 assigns a=1 (total 4) and b=2 (total 2), NOT b=3 catch-up overload.
    snap2['generation_options'] = {'shortlist_width': 0}
    cp = cp_generate(snap2, 15, deterministic=True)
    assert cp['status'] == 'candidate_feasible'
    cp_counts = {p: sum(add['participant']['person_id'] == p for add in cp['additions']) for p in (a, b)}
    assert cp_counts == {a: 1, b: 2}

    # Apply those assignments to Rota 2 (a=1, b=2) and check Goals API + published Distribution API.
    w2_filled = h.workspace('Rota 2 filled', '2026-10-15', '2026-10-29')
    for day, pid in ((16, a), (19, b), (23, b)):
        s, e = f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00'
        w2_filled = h.shift(w2_filled, start=s, end=e, people=[pid], service=0)['workspace']

    goals_resp = h.get('coordinator', '/api/fairness/goals?workspace_id=' + w2_filled['id'])
    goal_card = next(g for g in goals_resp['goals'] if g['policy_id'] == saved['id'])
    goal_rows = {r['person_id']: r for r in goal_card['people']}
    assert (goal_rows[a]['available_days'], goal_rows[a]['expected']) == (28.0, 4.0)
    assert (goal_rows[b]['available_days'], goal_rows[b]['expected']) == (14.0, 2.0)
    assert goal_card['score'] == 100.0

    # Publish Rota 2 and verify Reference Distribution API agrees with domain proration.
    h.publish(w2_filled)
    dist_url = f'/api/fairness/distribution?metric=duties&service_ids={svc}&starts_on=2026-10-01&ends_on=2026-10-29'
    dist_resp = h.get('coordinator', dist_url)
    dist_rows = {r['person_id']: r for r in dist_resp['people']}
    assert (dist_rows[a]['available_days'], dist_rows[a]['expected']) == (28.0, 4.0)
    assert (dist_rows[b]['available_days'], dist_rows[b]['expected']) == (14.0, 2.0)

    # Clear process caches: second read hits DB `fairness_eligible` + `fairness_eligible_spans` via department_anchor.
    fairness_svc._eligibility_cache.clear()
    fairness_svc._eligibility_spans_cache.clear()
    fairness_svc._department_data_cache.clear()
    dist_resp_db_hit = h.get('coordinator', dist_url)
    dist_rows_db_hit = {r['person_id']: r for r in dist_resp_db_hit['people']}
    assert (dist_rows_db_hit[a]['available_days'], dist_rows_db_hit[a]['expected']) == (28.0, 4.0)
    assert (dist_rows_db_hit[b]['available_days'], dist_rows_db_hit[b]['expected']) == (14.0, 2.0)

    # Simulate DB miss on `fairness_eligible_spans` while `fairness_eligible` remains cached in DB:
    # must recompute spans from published snapshots and repopulate the projection.
    with transaction(h.app.state.engine, write=True) as db:
        db.execute(delete(m.WorkspaceReadProjection).where(m.WorkspaceReadProjection.kind == 'fairness_eligible_spans'))
    fairness_svc._eligibility_cache.clear()
    fairness_svc._eligibility_spans_cache.clear()
    fairness_svc._department_data_cache.clear()
    dist_resp_rebuilt = h.get('coordinator', dist_url)
    dist_rows_rebuilt = {r['person_id']: r for r in dist_resp_rebuilt['people']}
    assert (dist_rows_rebuilt[a]['available_days'], dist_rows_rebuilt[a]['expected']) == (28.0, 4.0)
    assert (dist_rows_rebuilt[b]['available_days'], dist_rows_rebuilt[b]['expected']) == (14.0, 2.0)
    with transaction(h.app.state.engine) as db:
        rebuilt_rows = db.scalars(select(m.WorkspaceReadProjection.kind).where(
            m.WorkspaceReadProjection.kind == 'fairness_eligible_spans')).all()
        assert len(rebuilt_rows) >= 1


def test_supervision_proration_ignores_nonsupervised_duties_in_mixed_rota_and_static_fallback():
    """Mixed rota (supervised + non-supervised duties) must require supervision authority on supervised profiles."""
    type_unsup = _uid(41)
    data = _world(mode='supervision', b_start='2026-10-15',
                  rule_overrides={'metric': 'supervision', 'share_by': 'available_days'})
    unsup_def = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    data['types'][type_unsup] = {
        'id': type_unsup, 'name': 'Unsupervised Duty', 'department_id': DEPT, 'active': True,
        'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': unsup_def,
    }
    unsup_shift = {
        'id': _uid(190), 'start': '2026-10-03T08:00:00+00:00', 'end': '2026-10-03T12:00:00+00:00',
        'cancelled': False, 'closed': False, 'locked': False,
        'assignment_type_id': type_unsup, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
        'series_id': None, 'attributes': {},
        'type_snapshot': {'name': 'Unsupervised Duty', 'definition': deepcopy(unsup_def)},
        'participants': [],
    }
    data['shifts'].append(unsup_shift)
    data['focus_ids'].append(unsup_shift['id'])

    report = f.goal_report(data, data['policies'][0], planned_values=({A: 4, B: 2}, {}))
    rows = {r['person_id']: (r['available_days'], r['expected']) for r in report['people']}
    assert rows == {A: (28.0, 4.0), B: (14.0, 2.0)}
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(date(2026, 10, 15), last)]

    # Static fallback (no matching shifts) with mixed static types + service-scoped supervisor grant on SVC.
    for g in data['grants']:
        g['service_id'] = SVC
    static_policy = deepcopy(data['policies'][0])
    static_policy['definition']['rule'].update(assignment_type_ids=[type_unsup, TYPE], service_ids=[SVC])
    assert f.eligibility_intervals(data, static_policy, A, date(2026, 10, 1), date(2026, 10, 29), shifts=()) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, static_policy, B, date(2026, 10, 1), date(2026, 10, 29), shifts=()) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_unbounded_maximum_capability_requirement_preserves_non_capability_parity():
    """When requirement maximum is None (unbounded), non-capability staff can legally fill extra seats."""
    data = _world(mode='skill', b_start='2026-10-15')
    # Remove B's capability grant completely and set requirement maximum=None (unbounded seats).
    data['grants'] = [g for g in data['grants'] if g['person_id'] != B]
    data['types'][TYPE]['definition']['requirements'][0]['maximum'] = None
    for s in data['shifts']:
        s['type_snapshot']['definition']['requirements'][0]['maximum'] = None

    pol = data['policies'][0]
    # Even unassigned, B is eligible for extra seats and gets full-period parity (28d vs 28d).
    assert f.eligible_people(data, pol, [A, B]) == [A, B]
    unassigned_report = f.goal_report(data, pol, planned_values=({A: 3, B: 3}, {}))
    unassigned_rows = {r['person_id']: (r['available_days'], r['expected']) for r in unassigned_report['people']}
    assert unassigned_rows == {A: (28.0, 3.0), B: (28.0, 3.0)}

    # With co-assigned non-capability B alongside A on shifts, exact parity holds too.
    for s in data['shifts'][:3]:
        s['participants'] = [
            {'person_id': A, 'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False, 'team_lead': False},
            {'person_id': B, 'start': s['start'], 'end': s['end'], 'participation': 'staff', 'overtime': False, 'team_lead': False},
        ]
    co_report = f.goal_report(data, pol)
    co_rows = {r['person_id']: (r['available_days'], r['expected'], r['actual']) for r in co_report['people']}
    assert co_rows == {A: (28.0, 3.0, 3.0), B: (28.0, 3.0, 3.0)}


def test_assigned_participant_on_focused_shift_is_never_dropped_from_goal_audience():
    """An already-assigned participant on a matching focused shift stays in eligible_people and goal_report."""
    data = _world(mode='skill', b_start='2026-10-15')
    # Bounded maximum=1 with required CAP, and B has no CAP grant, yet B is already assigned on a focused shift.
    assert data['types'][TYPE]['definition']['requirements'][0]['maximum'] == 1
    data['grants'] = [g for g in data['grants'] if g['person_id'] != B]
    s0 = data['shifts'][0]
    s0['participants'] = [
        {'person_id': B, 'start': s0['start'], 'end': s0['end'], 'participation': 'staff', 'overtime': False, 'team_lead': False},
    ]
    pol = data['policies'][0]
    assert f.eligible_people(data, pol, [A, B]) == [A, B]
    report = f.goal_report(data, pol)
    rows = {r['person_id']: r for r in report['people']}
    assert set(rows) == {A, B}
    assert rows[B]['actual'] == 1.0


def test_person_dates_cache_isolates_narrowed_focus_views():
    """Sharing `_person_dates_cache` across narrowed `focus_ids` views must never collide."""
    type_open = _uid(42)
    data = _world(mode='skill', b_start='2026-10-15')
    open_def = {
        'session_units': 1,
        'requirements': [{
            'from_minute': 0, 'to_minute': None, 'minimum': 1, 'target': 1, 'maximum': 1,
            'capabilities': [], 'distinct_capability_seats': False,
        }],
    }
    data['types'][type_open] = {
        'id': type_open, 'name': 'Open Duty', 'department_id': DEPT, 'active': True,
        'revision': 1, 'starts_on': '2020-01-01', 'ends_on': None, 'definition': open_def,
    }
    open_shift = {
        'id': _uid(191), 'start': '2026-10-03T08:00:00+00:00', 'end': '2026-10-03T12:00:00+00:00',
        'cancelled': False, 'closed': False, 'locked': False,
        'assignment_type_id': type_open, 'type_revision': 1, 'service_ids': [SVC], 'location_id': LOC,
        'series_id': None, 'attributes': {},
        'type_snapshot': {'name': 'Open Duty', 'definition': deepcopy(open_def)},
        'participants': [],
    }
    data['shifts'].append(open_shift)
    shared_cache = {}
    pol = data['policies'][0]
    open_view = {**data, 'focus_ids': [open_shift['id']], '_person_dates_cache': shared_cache}
    skill_view = {**data, 'focus_ids': [data['shifts'][0]['id']], '_person_dates_cache': shared_cache}

    assert f.eligibility_intervals(open_view, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(skill_view, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_weekday_and_leave_buffer_restrictions_do_not_collapse_standing_eligibility():
    """Single-weekday and leave-buffer restrictions preserve eligibility when other duty profiles remain open."""
    # Days: Oct 5 (Mon=0), Oct 7 (Wed=2), Oct 8 (Thu=3).
    data = _world(mode='clinic', b_start='2020-01-01', days=(5, 7, 8))
    data['policies'].extend([
        {
            'id': _uid(71), 'name': 'No Thursdays for B', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'severity': 'mandatory',
                'scope': {'person_id': B},
                'rule': {'kind': 'restriction', 'weekdays': [3], 'start_time': '00:00', 'end_time': '24:00'},
            }, context={'historical': True}).model_dump(mode='json'),
        },
        {
            'id': _uid(72), 'name': 'Leave buffer', 'department_id': DEPT, 'status': 'active',
            'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': PolicyDefinition.model_validate({
                'severity': 'mandatory',
                'scope': {},
                'rule': {'kind': 'restriction', 'weekdays': list(range(7)),
                         'start_time': '00:00', 'end_time': '24:00', 'leave_buffer_days': 1},
            }, context={'historical': True}).model_dump(mode='json'),
        },
    ])
    pol = data['policies'][0]
    assert f.eligibility_intervals(data, pol, A, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]


def test_lead_turns_eligibility_evaluates_intervals_outside_shift_timestamps():
    """Lead-turn eligibility spans evaluate cleanly before or after representative shift dates."""
    data = _world(mode='lead', b_start='2026-10-15', days=(2, 5, 9),
                  rule_overrides={'metric': 'lead_turns', 'period': 'rolling', 'period_days': 60})
    pol = data['policies'][0]
    # Prior gap before all shifts: A is eligible all September; B is not yet Senior.
    assert f.eligibility_intervals(data, pol, A, date(2026, 9, 1), date(2026, 10, 1)) == [
        (date(2026, 9, 1), date(2026, 10, 1))]
    assert f.eligibility_intervals(data, pol, B, date(2026, 9, 1), date(2026, 10, 1)) == []
    # Mid-period promotion after all shifts (shifts only on Oct 2, 5, 9): B is still eligible Oct 15..29.
    assert f.eligibility_intervals(data, pol, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]


def test_multiline_team_leads_policy_profiles_are_shift_order_invariant():
    """Multi-line `team_leads` catalogue policies sharing policy id/revision/dates must not collide across shift order."""
    # Days: Oct 5 (Mon=0), Oct 7 (Wed=2). A is Senior all period; B is Junior all period.
    data = _world(mode='clinic', b_start='2020-01-01', days=(5, 7),
                  rule_overrides={'metric': 'lead_turns'})
    data['memberships'][1]['category_id'] = CAT_JR
    team_leads = {
        'id': _uid(80), 'name': 'Multi-line team leads', 'kind': 'catalogue', 'department_id': DEPT,
        'status': 'active', 'revision': 1, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'severity': 'mandatory',
            'scope': {},
            'rule': {
                'kind': 'catalogue', 'id': 'team_leads', 'catalogue_version': 2,
                'lines': [
                    {
                        'id': _uid(81),
                        'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [CAT_SR]}]},
                        'weekdays': [0],
                        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                    },
                    {
                        'id': _uid(82),
                        'who': {'match': 'all', 'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [CAT_JR, CAT_SR]}]},
                        'weekdays': [2],
                        'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 1, 'level': 'mandatory'}},
                    },
                ],
            },
        }, context={'historical': True}).model_dump(mode='json'),
    }
    data['policies'].append(team_leads)
    reversed_data = deepcopy(data)
    reversed_data['shifts'] = list(reversed(reversed_data['shifts']))
    reversed_data['focus_ids'] = [s['id'] for s in reversed_data['shifts']]

    pol_fwd = data['policies'][0]
    pol_rev = reversed_data['policies'][0]
    expected_span = [(date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(data, pol_fwd, A, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(data, pol_fwd, B, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(reversed_data, pol_rev, A, date(2026, 10, 1), date(2026, 10, 29)) == expected_span
    assert f.eligibility_intervals(reversed_data, pol_rev, B, date(2026, 10, 1), date(2026, 10, 29)) == expected_span

    rep_fwd = {r['person_id']: (r['available_days'], r['expected'])
               for r in f.goal_report(data, pol_fwd, planned_values=({A: 1, B: 1}, {}))['people']}
    rep_rev = {r['person_id']: (r['available_days'], r['expected'])
               for r in f.goal_report(reversed_data, pol_rev, planned_values=({A: 1, B: 1}, {}))['people']}
    assert rep_fwd == rep_rev == {A: (28.0, 1.0), B: (28.0, 1.0)}


def test_staffing_check_people_target_balance_goal_matches_validation_evaluate():
    """Both incremental `aim == 'target'` paths in `staffing.check_people` match `validation.evaluate` 1-to-1."""
    from apps.api.services import staffing
    from packages.domain.validation import evaluate

    # Target = 4 duties over 28d; B is eligible only Oct 15..29 (14d) -> prorated target = 2.0 (band [2, 2]).
    # Give B 2 duties already on Oct 16 and Oct 19; checking B on Oct 23 (3rd duty) MUST flag BALANCE_GOAL above 2.
    data = _world(mode='clinic', b_start='2026-10-15',
                  rule_overrides={'aim': 'target', 'amount': 4, 'tolerance_percent': 0, 'tolerance_units': 0})
    for idx in (3, 4):
        sh = data['shifts'][idx]
        sh['participants'] = [{'id': _uid(800 + idx), 'person_id': B, 'start': sh['start'], 'end': sh['end'],
                               'participation': 'staff', 'overtime': False, 'team_lead': False}]
    target_shift = data['shifts'][5]

    # Reference via validation.evaluate adding B onto target_shift.
    base_eval = evaluate(data)
    trial_data = deepcopy(data)
    trial_data['shifts'][5]['participants'] = [{'id': _uid(805), 'person_id': B, 'start': target_shift['start'],
                                                'end': target_shift['end'], 'participation': 'staff',
                                                'overtime': False, 'team_lead': False}]
    trial_eval = evaluate(trial_data)
    base_b = [item for item in base_eval['findings'] if item['code'] == 'BALANCE_GOAL' and item['person_id'] == B]
    trial_b = [item for item in trial_eval['findings'] if item['code'] == 'BALANCE_GOAL' and item['person_id'] == B]
    assert base_b == []
    assert len(trial_b) == 1
    assert (trial_b[0]['detail']['expected'], trial_b[0]['detail']['actual'], trial_b[0]['detail']['status']) == (2.0, 3.0, 'above')

    def _balance_finding(rows):
        [row] = [r for r in rows if r['person_id'] == B]
        return [item for item in row['findings'] if item['code'] == 'BALANCE_GOAL' and item['person_id'] == B]

    # Path 1: uncached incremental balance-goal evaluator (`_prepare_incremental_balance_goals` -> `_base_goal_state`).
    direct_rows, _ = staffing.check_people(data, target_shift, None, [A, B])
    direct_b = _balance_finding(direct_rows)
    assert len(direct_b) == 1
    assert direct_b[0]['detail'] == trial_b[0]['detail']

    # Path 2: prewarmed immutable balance-goal baseline (`_prewarm_immutable_base_index` + `_checkout_staffing_index`).
    base_index = staffing.people_index(data)
    staffing._prewarm_immutable_base_index(base_index, [A, B])
    assert base_index.get('_immutable_balance_goals') not in (None, False)
    checked_out = staffing._checkout_staffing_index(base_index, target_shift=target_shift)
    prewarmed_rows, _ = staffing.check_people(data, target_shift, None, [A, B], index=checked_out)
    prewarmed_b = _balance_finding(prewarmed_rows)
    assert len(prewarmed_b) == 1
    assert prewarmed_b[0]['detail'] == trial_b[0]['detail']


def test_lead_turns_legacy_type_snapshot_without_definition_does_not_raise():
    """Legacy shifts whose `type_snapshot` lacks `'definition'` must not raise `KeyError: 'definition'` for `lead_turns`."""
    data = _world(mode='lead', b_start='2026-10-15', rule_overrides={'metric': 'lead_turns'})
    # Strip 'definition' from the first shift (legacy snapshot mixed with modern shifts).
    mixed = deepcopy(data)
    mixed['shifts'][0]['type_snapshot'] = {'name': 'Legacy Duty'}
    pol_mixed = mixed['policies'][0]
    assert f.eligibility_intervals(mixed, pol_mixed, A, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 1), date(2026, 10, 29))]
    assert f.eligibility_intervals(mixed, pol_mixed, B, date(2026, 10, 1), date(2026, 10, 29)) == [
        (date(2026, 10, 15), date(2026, 10, 29))]

    # Historical legacy shift without 'definition' alongside modern focused shifts in full goal_report().
    with_legacy_history = deepcopy(data)
    legacy_hist = deepcopy(with_legacy_history['shifts'][0])
    legacy_hist['id'] = _uid(195)
    legacy_hist['type_snapshot'] = {'name': 'Legacy Duty'}
    legacy_hist['participants'] = [{'id': _uid(895), 'person_id': A, 'start': legacy_hist['start'],
                                    'end': legacy_hist['end'], 'participation': 'staff',
                                    'overtime': False, 'team_lead': True}]
    with_legacy_history['_fair_share_history_shifts'] = [legacy_hist]
    pol_hist = with_legacy_history['policies'][0]
    hist_report = f.goal_report(with_legacy_history, pol_hist, planned_values=({A: 4, B: 2}, {}))
    assert {r['person_id']: (r['available_days'], r['expected']) for r in hist_report['people']} == {
        A: (28.0, 4.0), B: (14.0, 2.0),
    }

    # Also verify when EVERY matching shift has a legacy `type_snapshot` without `'definition'` (or None).
    all_legacy = deepcopy(data)
    for idx, shift in enumerate(all_legacy['shifts']):
        shift['type_snapshot'] = None if idx == 0 else {'name': 'Legacy Duty'}
    pol_legacy = all_legacy['policies'][0]
    assert f.eligibility_intervals(all_legacy, pol_legacy, A, date(2026, 10, 1), date(2026, 10, 29)) == []
    assert f.eligibility_intervals(all_legacy, pol_legacy, B, date(2026, 10, 1), date(2026, 10, 29)) == []


@pytest.mark.parametrize('mode', ['clinic', 'rank', 'skill', 'programme', 'restriction'])
def test_eligibility_intervals_preserve_gaps_and_clip_to_the_requested_window(mode):
    spans = [('2026-10-01', '2026-10-08'), ('2026-10-22', '2026-10-29')]
    data = _world(mode=mode, b_extra_spans=spans)
    before = deepcopy(data)
    policy = data['policies'][0]
    first, last = date(2026, 10, 3), date(2026, 10, 27)
    assert f.eligibility_intervals(data, policy, A, first, last) == [(first, last)]
    assert f.eligibility_intervals(data, policy, B, first, last) == [
        (first, date(2026, 10, 8)), (date(2026, 10, 22), last)]
    assert f.eligibility_intervals(data, policy, B, first, first) == []
    assert data == before


@pytest.mark.parametrize('first,transition,last', [
    ('2026-03-22', '2026-03-29', '2026-04-05'),
    ('2026-10-18', '2026-10-25', '2026-11-01'),
])
def test_eligibility_boundaries_use_local_dates_across_dst(first, transition, last):
    data = _world(first=first, last=last, b_start=transition, days=(transition,), tz='Europe/London')
    policy = data['policies'][0]
    start, cut, end = map(date.fromisoformat, (first, transition, last))
    assert f.eligibility_intervals(data, policy, A, start, end) == [(start, end)]
    assert f.eligibility_intervals(data, policy, B, start, end) == [(cut, end)]


def test_deactivation_cuts_off_eligibility_even_with_no_shift_on_the_boundary():
    data = _world(b_start='2026-10-03', b_inactive_from='2026-10-15')
    assert f.eligibility_intervals(data, data['policies'][0], B, *f.rota_dates(data)) == [
        (date(2026, 10, 3), date(2026, 10, 15))]


def test_reduced_snapshot_falls_back_to_scoped_membership():
    data = _world(mode='rank', goal_scope={'category_ids': [CAT_JR]})
    del data['people'][B]['active']
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(first, date(2026, 10, 15))]
    assert f.eligibility_intervals(data, data['policies'][0], A, first, last) == []


def test_combined_goal_joins_only_applicable_sources_and_merges_adjacent_intervals():
    data = _world(mode='restriction')
    data['policies'] = data['policies'][:1]
    policy = data['policies'][0]
    junior, senior = deepcopy(policy), deepcopy(policy)
    junior['definition']['scope'] = {'category_ids': [CAT_JR]}
    senior['definition']['scope'] = {'category_ids': [CAT_SR], 'person_id': B}
    first, last = f.rota_dates(data)
    combined = f.comparison_goal([junior, senior])
    assert f.eligibility_intervals(data, junior, B, first, last) == [(first, date(2026, 10, 15))]
    assert f.eligibility_intervals(data, senior, B, first, last) == [(date(2026, 10, 15), last)]
    assert f.eligibility_intervals(data, combined, B, first, last) == [(first, last)]
    assert f.eligibility_intervals(data, combined, A, first, last) == []


def test_regular_and_overtime_service_eligibility_are_distinct_profiles():
    data = _world(days=(5, 7))
    regular, overtime = data['shifts']
    overtime['overtime'] = True
    data['eligibilities'][1]['duty_mode'] = 'overtime'
    data['_person_dates_cache'] = {}
    first, last = f.rota_dates(data)
    policy = data['policies'][0]
    expected = [(date(2026, 10, 15), last)]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[regular]) == []
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[overtime]) == expected
    assert f.eligibility_intervals(data, policy, B, first, last) == expected
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=reversed(data['shifts'])) == expected


def test_only_capabilities_required_for_every_seat_limit_intervals():
    data = _world(mode='skill')
    first, last = f.rota_dates(data)
    policy = data['policies'][0]
    for shift in data['shifts']:
        requirement = shift['type_snapshot']['definition']['requirements'][0]
        requirement.update(maximum=2, minimum=2, target=2, distinct_capability_seats=True)
        requirement['capabilities'].append({'capability_id': _uid(55), 'minimum': 1})
    assert f.eligibility_intervals(data, policy, B, first, last) == [(date(2026, 10, 15), last)]
    for shift in data['shifts']:
        shift['type_snapshot']['definition']['requirements'][0]['maximum'] = None
    assert f.eligibility_intervals(data, policy, B, first, last) == [(first, last)]


def test_dated_restriction_splits_eligibility_at_its_own_boundaries():
    data = _world(mode='restriction', b_start='2026-11-01')
    data['policies'][1].update(starts_on='2026-10-05', ends_on='2026-10-16')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [
        (first, date(2026, 10, 5)), (date(2026, 10, 16), last)]


@pytest.mark.parametrize('scope_start,blocked', [('10:00', False), ('09:00', False), ('08:30', True)])
def test_restriction_needs_a_shared_clock_window_on_the_representative_weekday(scope_start, blocked):
    # Friday's duty is after B's promotion. Its clock applies even to a short earlier span without a Friday.
    data = _world(mode='restriction', days=(16,))
    restriction = data['policies'][1]['definition']
    restriction['scope'].update(weekdays=[4], start_time=scope_start, end_time='11:00')
    restriction['rule'].update(weekdays=[4], start_time='08:00', end_time='09:00')
    first, last = f.rota_dates(data)
    for start in (first, date(2026, 10, 13)):
        expected = [(date(2026, 10, 15) if blocked else start, last)]
        assert f.eligibility_intervals(data, data['policies'][0], B, start, last) == expected


@pytest.mark.parametrize('exception', ['fixed_snapshot', 'participant'])
def test_series_placement_exceptions_survive_profile_deduplication_in_either_order(exception):
    data = _world(days=(16, 19))
    first, last = f.rota_dates(data)
    fixed, allowed = data['shifts']
    for shift in data['shifts']:
        shift['series_id'] = _uid(87)
        shift['series_snapshot'] = {'definition': {'usual_assignees_fixed': True, 'default_person_ids': [A]}}
    if exception == 'fixed_snapshot':
        allowed['series_snapshot']['definition']['default_person_ids'] = [B]
    else:
        allowed['participants'] = [{'person_id': B, 'start': allowed['start'], 'end': allowed['end']}]
    policy = data['policies'][0]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=[fixed]) == []
    for pair in ([fixed, allowed], [allowed, fixed]):
        assert f.eligibility_intervals(data, policy, B, first, last, shifts=pair) == [(date(2026, 10, 15), last)]


@pytest.mark.parametrize('mode,metric', [('lead', 'lead_turns'), ('restriction', 'duties')])
def test_static_duty_respects_dated_lead_authority_and_standing_restrictions(mode, metric):
    data = _world(mode=mode, rule_overrides={'metric': metric, 'assignment_type_ids': [TYPE]})
    policy = data['policies'][0]
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, policy, A, first, last, shifts=()) == [(first, last)]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(date(2026, 10, 15), last)]


@pytest.mark.parametrize('clock_on', ['scope', 'rule'])
def test_static_duty_does_not_assume_a_clock_for_a_partial_restriction(clock_on):
    data = _world(mode='restriction', rule_overrides={'assignment_type_ids': [TYPE]})
    data['policies'][1]['definition'][clock_on].update(start_time='08:00', end_time='09:00')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last, shifts=()) == [(first, last)]


def test_static_service_scope_applies_only_its_own_standing_restrictions():
    data = _world(mode='restriction', rule_overrides={'service_ids': [SVC]})
    policy = data['policies'][0]
    first, last = f.rota_dates(data)
    scope = data['policies'][1]['definition']['scope']
    scope['service_ids'] = [SVC_OTHER]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(first, last)]
    scope['service_ids'] = [SVC]
    assert f.eligibility_intervals(data, policy, B, first, last, shifts=()) == [(date(2026, 10, 15), last)]


def test_static_lead_type_uses_standing_lead_policy_dates_when_no_type_lead_is_stored():
    data = _world(mode='restriction', rule_overrides={'metric': 'lead_turns', 'assignment_type_ids': [TYPE]})
    data['policies'][1].update(starts_on='2026-10-08', definition=PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'category_ids': [CAT_SR], 'assignment_type_id': TYPE},
        'rule': {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': 1},
    }, context={'historical': True}).model_dump(mode='json'))
    first, last = f.rota_dates(data)
    for person, day in ((A, 8), (B, 15)):
        assert f.eligibility_intervals(data, data['policies'][0], person, first, last, shifts=()) == [
            (date(2026, 10, day), last)]


def test_clock_intersection_uses_the_actual_spring_forward_duty():
    data = _world(mode='restriction', first='2026-03-01', last='2026-04-01', days=(29,), tz='Europe/London')
    data['shifts'][0].update(start='2026-03-29T00:30:00+00:00', end='2026-03-29T02:00:00+00:00')
    # The missing hour cannot restrict the duty, even if an ordinary Sunday also falls in this interval.
    restriction = data['policies'][1]['definition']
    restriction['rule'].update(weekdays=[6], start_time='00:30', end_time='02:30')
    restriction['scope'].update(weekdays=[6], start_time='01:00', end_time='02:00')
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == [(first, last)]
    restriction['scope']['end_time'] = '02:15'
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last) == []


@pytest.mark.parametrize('operational', [False, True])
def test_static_lead_qualification_needs_no_shift_times_for_segmented_staffing(operational):
    data = _world(mode='lead', rule_overrides={'metric': 'lead_turns', 'assignment_type_ids': [TYPE]})
    data['operational'] = operational
    data['workspace']['status'] = 'published' if operational else 'draft'
    rows = data['types'][TYPE]['definition']['requirements']
    rows[:] = [{**rows[0], 'to_minute': 60}, {**rows[0], 'from_minute': 60}]
    first, last = f.rota_dates(data)
    assert f.eligibility_intervals(data, data['policies'][0], B, first, last, shifts=()) == [
        (date(2026, 10, 15), last)]

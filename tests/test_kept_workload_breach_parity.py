"""Own kept places that already exceed a workload limit never force CP-SAT INFEASIBLE when nothing new worsens them (#5029).

Covers `max_consecutive_days` with `overtime_extension_days` (and `has_exceptions`),
`max_duties` with `group_by: 'supervisor'` (calendar and rolling), and sibling
`group_by: 'weekday'` / `max_consecutive_weekends` (`overtime_only`) branches,
with 3-way parity across `validation.evaluate`, `cp_sat.generate`, and `generation.generate`.
"""
import copy
from datetime import UTC, datetime, timedelta

import pytest

from packages.domain import cp_sat, generation
from packages.domain.validation import evaluate, finding_observations
from tests.rota_strategies import DEPARTMENT, participant, policy, snapshot, uid

P0, P1, SUP1, SUP2 = uid('p0'), uid('p1'), uid('sup1'), uid('sup2')
TRAINEE, SKILL = uid('trainee-rank'), uid('skill')
MONDAY = datetime(2027, 6, 14, tzinfo=UTC)

EXT_RULE = {'kind': 'max_consecutive_days', 'maximum': 2, 'overtime_extension_days': 1}
SUP_WEEK_RULE = {'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'supervisor'}
SUP_ROLLING_RULE = {'kind': 'max_duties', 'maximum': 1, 'window': 'rolling', 'window_days': 7, 'group_by': 'supervisor'}
WEEKDAY_RULE = {'kind': 'max_duties', 'maximum': 1, 'window': 'week', 'group_by': 'weekday'}
WEEKEND_OT_RULE = {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2, 'overtime_only': True}
WEEKEND_SUN_MON_RULE = {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 6, 'weekend_days': 2}


def _errors(validation):
    return sorted(f['code'] for f in finding_observations(validation) if f['severity'] == 'error')


def _apply_result(data, result):
    after = copy.deepcopy(data)
    removed = {(r['shift_id'], r['assignment_id']) for r in result['removals']}
    for shift in after['shifts']:
        shift['participants'] = [p for p in shift['participants'] if (shift['id'], p['id']) not in removed]
        shift['participants'].extend(a['participant'] for a in result['additions'] if a['shift_id'] == shift['id'])
    return after


def _single_person_rota(slots, rule, *, mode='fill_gaps', locked_kept=True, pin_kept=True, exceptions=()):
    """Each slot is (day_offset, hour, role, overtime, required) where role is 'kept', 'neighbour', or 'open'."""
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 2, 'duties': [[0, 'day'] for _ in slots],
                     'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
    data['workspace']['ends_on'] = '2027-07-14'
    data['quota_context'] = {'start': '2027-01-01T00:00:00+00:00', 'end': '2027-12-31T00:00:00+00:00',
                             'complete': True, 'publications': []}
    old_people = list(data['people'].values())
    data['people'] = {P0: {**old_people[0], 'id': P0, 'display_name': 'Synthetic Worker'}}
    data['memberships'] = [{**data['memberships'][0], 'person_id': P0}]
    data['eligibilities'] = [{**data['eligibilities'][0], 'person_id': P0}]
    pol = policy('limit', rule, {'person_id': P0}, exception_allowed=bool(exceptions))
    data['policies'] = [pol]
    data['exceptions'] = [
        {'id': uid(f'exc-{idx}'), 'status': 'approved', 'policy_id': pol['id'], 'policy_revision': pol['revision'],
         'person_id': P0, 'starts_on': start_on, 'ends_on': end_on}
        for idx, (start_on, end_on) in enumerate(exceptions)
    ]
    data['generation_options'] = {'mode': mode}
    open_ids = []
    for shift, (day, hour, role, overtime, required) in zip(data['shifts'], slots, strict=True):
        start = MONDAY + timedelta(days=day, hours=hour)
        shift.update(start=start.isoformat(), end=(start + timedelta(hours=3)).isoformat())
        shift['locked'] = role == 'kept' and locked_kept
        if role == 'neighbour':
            shift['workspace_id'] = 'published-neighbour'
            data['focus_ids'].remove(shift['id'])
            shift['participants'] = [{**participant(shift['id'], P0, shift['start'], shift['end']),
                                      'overtime': overtime, 'fixed': True}]
            req_min = 0
        elif role == 'kept':
            shift['participants'] = [{**participant(shift['id'], P0, shift['start'], shift['end']),
                                      'overtime': overtime, 'fixed': pin_kept}]
            req_min = 1
        else:
            open_ids.append(shift['id'])
            shift['participants'] = []
            req_min = 1 if required else 0
        shift['type_snapshot']['definition']['requirements'] = [{
            'minimum': req_min, 'target': 1, 'maximum': 1,
            'from_minute': 0, 'to_minute': None, 'capabilities': [], 'distinct_capability_seats': False,
        }]
    return data, open_ids


def _supervised_rota(slots, rule, *, mode='fill_gaps', locked_kept=True, pin_kept=True):
    """Each slot is (day_offset, hour, role, supervisors, required_trainee).

    `role` is 'kept', 'neighbour', or 'open'. `supervisors` is a supervisor id or tuple of ids fixed on the shift;
    the first id is the trainee's recorded supervisor when `role != 'open'`.
    """
    data = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 4, 'duties': [[0, 'day'] for _ in slots],
                     'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
    data['workspace']['ends_on'] = '2027-07-14'
    data['quota_context'] = {'start': '2027-01-01T00:00:00+00:00', 'end': '2027-12-31T00:00:00+00:00',
                             'complete': True, 'publications': []}
    people_ids = [P0, P1, SUP1, SUP2]
    old_people = list(data['people'].values())
    data['people'] = {pid: {**row, 'id': pid, 'display_name': pid[:8]} for pid, row in zip(people_ids, old_people, strict=True)}
    for row, pid in zip(data['memberships'], people_ids, strict=True):
        row['person_id'] = pid
    for row, pid in zip(data['eligibilities'], people_ids, strict=True):
        row['person_id'] = pid
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] in {P0, SUP1, SUP2}]
    data['policies'] = [policy('limit', rule, {'person_id': P0}, exception_allowed=False)]
    data['generation_options'] = {'mode': mode}
    since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['capabilities'][SKILL] = {'id': SKILL, 'name': 'Synthetic supervision skill', **since}
    data['categories'][TRAINEE] = {'id': TRAINEE, 'name': 'Synthetic trainee rank', **since}
    next(row for row in data['memberships'] if row['person_id'] == P0)['category_id'] = TRAINEE
    data['grants'] = [
        {'id': uid(f'grant-{sup}'), 'person_id': sup, 'department_id': DEPARTMENT, 'capability_id': SKILL,
         'service_id': None, 'starts_on': '2020-01-01', 'ends_on': None, 'revoked': False}
        for sup in (SUP1, SUP2)
    ]
    setup = {'trainee_category_ids': [TRAINEE], 'capability_id': SKILL, 'trainees_per_supervisor': 2, 'require_pairing': False}
    for definition in [*(row['definition'] for row in data['types'].values()),
                       *(row['type_snapshot']['definition'] for row in data['shifts'])]:
        definition['supervision'] = dict(setup)
    open_ids = []
    for shift, (day, hour, role, supervisors, required_trainee) in zip(data['shifts'], slots, strict=True):
        start = MONDAY + timedelta(days=day, hours=hour)
        shift.update(start=start.isoformat(), end=(start + timedelta(hours=3)).isoformat())
        shift['locked'] = role == 'kept' and locked_kept
        sups = list(supervisors) if isinstance(supervisors, (list, tuple)) else [supervisors]
        parts = [
            {**participant(shift['id'], sup, shift['start'], shift['end']), 'participation': 'supervisor', 'fixed': True}
            for sup in sups
        ]
        if role == 'neighbour':
            shift['workspace_id'] = 'published-neighbour'
            data['focus_ids'].remove(shift['id'])
            parts.append({**participant(shift['id'], P0, shift['start'], shift['end']),
                          'participation': 'trainee', 'supervisor_person_id': sups[0], 'fixed': True})
            req_min = len(sups)
        elif role == 'kept':
            parts.append({**participant(shift['id'], P0, shift['start'], shift['end']),
                          'participation': 'trainee', 'supervisor_person_id': sups[0], 'fixed': pin_kept})
            req_min = len(sups) + 1
        else:
            open_ids.append(shift['id'])
            req_min = len(sups) + (1 if required_trainee else 0)
        # Keep non-present supervisors on leave during this shift so only P0 can fill the trainee seat.
        for absent_sup in {SUP1, SUP2} - set(sups):
            data['availability'].append({'id': uid(f'leave-{day}-{hour}-{absent_sup}'), 'person_id': absent_sup,
                                         'kind': 'approved_leave', 'start': shift['start'], 'end': shift['end']})
        req_max = len(sups) + 1
        shift['type_snapshot']['definition']['requirements'] = [{
            'minimum': req_min, 'target': req_max, 'maximum': req_max,
            'from_minute': 0, 'to_minute': None, 'capabilities': [], 'distinct_capability_seats': False,
        }]
        shift['participants'] = parts
    return data, open_ids


def _assert_3way_non_worsening(data, expected_open_ids, *, check_feasibility=True):
    before_copy = copy.deepcopy(data)
    before_non_cov = [c for c in _errors(evaluate(data)) if c != 'COVERAGE_GAP']
    assert before_non_cov, 'Test expects a pre-existing kept breach'

    cp = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert data == before_copy, 'CP-SAT must not mutate caller snapshot'
    assert cp['status'] == 'candidate_with_gaps', cp
    assert cp['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, cp
    assert cp['removals'] == []
    assert [a['shift_id'] for a in cp['additions']] == expected_open_ids
    assert _errors(cp['validation']) == before_non_cov
    assert _errors(evaluate(_apply_result(data, cp))) == before_non_cov

    if check_feasibility:
        feas = cp_sat.generate(data, 5, workers=1, deterministic=True, feasibility_only=True)
        assert data == before_copy
        assert feas['status'] == 'candidate_feasible', feas
        assert feas['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, feas
        assert feas.get('fixed_breach_count', 0) >= 1

    greedy = generation.generate(data, 5, deterministic=True)
    assert data == before_copy
    assert greedy['status'] == 'candidate_with_gaps', greedy
    assert [a['shift_id'] for a in greedy['additions']] == expected_open_ids
    assert _errors(evaluate(_apply_result(data, greedy))) == before_non_cov
    return cp


# --- 1. max_consecutive_days with overtime_extension_days ---

@pytest.mark.parametrize('locked_kept, pin_kept, check_feasibility', [
    (True, True, True),
    (False, True, True),
    (False, False, False),
], ids=['locked', 'unlocked-pinned', 'unlocked-fill-gaps'])
@pytest.mark.parametrize('kept_slots', [
    [(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', False, True)],
    [(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', True, True), (3, 8, 'kept', True, True)],
], ids=['ordinary-over-limit', 'overtime-extension-over-limit'])
def test_overtime_extension_kept_breach_allows_existing_and_unrelated_open(locked_kept, pin_kept, check_feasibility, kept_slots):
    # No open duties: CP-SAT must not report false INFEASIBLE.
    data_only, _ = _single_person_rota(kept_slots, EXT_RULE, locked_kept=locked_kept, pin_kept=pin_kept)
    _assert_3way_non_worsening(data_only, [], check_feasibility=check_feasibility)

    # Unrelated open duty on day 6: must be assigned without worsening the kept breach.
    data_open, open_ids = _single_person_rota([*kept_slots, (6, 8, 'open', False, True)],
                                              EXT_RULE, locked_kept=locked_kept, pin_kept=pin_kept)
    _assert_3way_non_worsening(data_open, open_ids, check_feasibility=check_feasibility)


@pytest.mark.parametrize('kept_slots, worsening_slot', [
    # Day after already-breached ordinary run.
    ([(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', False, True)],
     (3, 8, 'open', False, True)),
    # Day before already-breached ordinary run (would shift run start earlier).
    ([(1, 8, 'kept', False, True), (2, 8, 'kept', False, True), (3, 8, 'kept', False, True)],
     (0, 8, 'open', False, True)),
    # Ordinary duty on an already-breached kept-overtime-only day (would raise ordinary_days in detail).
    ([(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', True, True), (3, 8, 'kept', True, True)],
     (3, 14, 'open', False, True)),
    # Day after already-breached overtime-extension run.
    ([(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', True, True), (3, 8, 'kept', True, True)],
     (4, 8, 'open', False, True)),
], ids=['day-after-ordinary', 'day-before-ordinary', 'ordinary-on-kept-ot-day', 'day-after-overtime-run'])
def test_overtime_extension_worsening_placement_remains_strictly_blocked(kept_slots, worsening_slot):
    # Required worsening placement -> strict requirements_conflict.
    req_data, _ = _single_person_rota([*kept_slots, worsening_slot], EXT_RULE, locked_kept=True)
    for feasibility_only in (False, True):
        res = cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['status'] == 'requirements_conflict', res
        assert res['solver_status'] == 'INFEASIBLE', res
    greedy_req = generation.generate(req_data, 5, deterministic=True)
    assert greedy_req['additions'] == []

    # Optional worsening placement -> valid plan leaving the worsening duty open.
    opt_slot = (*worsening_slot[:4], False)
    opt_data, _ = _single_person_rota([*kept_slots, opt_slot], EXT_RULE, locked_kept=True)
    _assert_3way_non_worsening(opt_data, [], check_feasibility=True)


def test_overtime_extension_neighbour_breach_not_excused_and_shared_breach_matches_4903():
    # Pure neighbouring breach (no focal kept work): optional open duty on day 2 stays open; required conflicts.
    neighbour = [(0, 8, 'neighbour', False, True), (1, 8, 'neighbour', False, True), (2, 8, 'neighbour', False, True)]
    opt_data, _ = _single_person_rota([*neighbour, (2, 14, 'open', False, False)], EXT_RULE)
    assert _errors(evaluate(opt_data)) == []
    for opts in ({}, {'feasibility_only': True}):
        res = cp_sat.generate(opt_data, 5, workers=1, deterministic=True, **opts)
        assert res['status'] in {'candidate_feasible', 'candidate'}, res
        assert res['additions'] == []
    req_data, _ = _single_person_rota([*neighbour, (2, 14, 'open', False, True)], EXT_RULE)
    assert cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'

    # Shared breach across neighbour + own kept: kept on day 0 already reports day 2 (joins); kept on day 3 does not (blocked).
    for kept_day, joins in ((0, True), (3, False)):
        shared = [(d, 8, 'kept' if d == kept_day else 'neighbour', False, True) for d in (0, 1, 2, 3)]
        data, open_ids = _single_person_rota([*shared, (2, 14, 'open', False, False)], EXT_RULE, locked_kept=True)
        _assert_3way_non_worsening(data, open_ids if joins else [], check_feasibility=True)


def test_consecutive_days_with_other_exception_allows_non_worsening_and_blocks_worsening():
    kept = [(0, 8, 'kept', False, True), (1, 8, 'kept', False, True), (2, 8, 'kept', False, True)]
    other_exc = [('2027-06-25', '2027-06-28')]
    for rule in ({'kind': 'max_consecutive_days', 'maximum': 2}, EXT_RULE):
        data_ok, open_ids = _single_person_rota([*kept, (6, 8, 'open', False, True)], rule, exceptions=other_exc)
        _assert_3way_non_worsening(data_ok, open_ids, check_feasibility=True)

        data_bad, _ = _single_person_rota([*kept, (3, 8, 'open', False, True)], rule, exceptions=other_exc)
        assert cp_sat.generate(data_bad, 5, workers=1, deterministic=True)['status'] == 'requirements_conflict'
        assert cp_sat.generate(data_bad, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'


# --- 2. max_duties with group_by: 'supervisor' ---

@pytest.mark.parametrize('rule', [SUP_WEEK_RULE, SUP_ROLLING_RULE], ids=['week', 'rolling'])
@pytest.mark.parametrize('locked_kept, pin_kept, check_feasibility', [
    (True, True, True),
    (False, True, True),
    (False, False, False),
], ids=['locked', 'unlocked-pinned', 'unlocked-fill-gaps'])
def test_supervisor_limit_kept_breach_allows_existing_and_non_worsening_open(rule, locked_kept, pin_kept, check_feasibility):
    kept = [(0, 8, 'kept', SUP1, True), (1, 8, 'kept', SUP1, True)]

    # Kept-only: must not report false INFEASIBLE.
    data_only, _ = _supervised_rota(kept, rule, locked_kept=locked_kept, pin_kept=pin_kept)
    _assert_3way_non_worsening(data_only, [], check_feasibility=check_feasibility)

    # Open duty in the NEXT window under the SAME supervisor (SUP1): allowed for both calendar and rolling windows.
    data_next_win, open_ids = _supervised_rota([*kept, (9, 8, 'open', SUP1, True)],
                                               rule, locked_kept=locked_kept, pin_kept=pin_kept)
    _assert_3way_non_worsening(data_next_win, open_ids, check_feasibility=check_feasibility)

    if rule['window'] == 'week':
        # Calendar week shares the same window boundary: open duty under a DIFFERENT supervisor (SUP2) is allowed.
        data_other_sup, open_ids = _supervised_rota([*kept, (2, 8, 'open', SUP2, True)],
                                                    rule, locked_kept=locked_kept, pin_kept=pin_kept)
        _assert_3way_non_worsening(data_other_sup, open_ids, check_feasibility=check_feasibility)

        # Open duty in the same calendar week offering both SUP1 and SUP2: must pair with SUP2, never SUP1.
        data_choice, open_ids = _supervised_rota([*kept, (2, 8, 'open', (SUP1, SUP2), True)],
                                                 rule, locked_kept=locked_kept, pin_kept=pin_kept)
        cp = _assert_3way_non_worsening(data_choice, open_ids, check_feasibility=check_feasibility)
        assert cp['additions'][0]['participant']['supervisor_person_id'] == SUP2
    else:
        # Rolling window: a new duty inside the 7-day rolling span opens a brand-new end-anchored window
        # containing the pre-existing SUP1 breach, so validation & both schedulers leave an optional one open.
        data_rolling_opt, _ = _supervised_rota([*kept, (2, 8, 'open', SUP2, False)],
                                               rule, locked_kept=locked_kept, pin_kept=pin_kept)
        _assert_3way_non_worsening(data_rolling_opt, [], check_feasibility=check_feasibility)


@pytest.mark.parametrize('rule', [SUP_WEEK_RULE, SUP_ROLLING_RULE], ids=['week', 'rolling'])
@pytest.mark.parametrize('locked_kept, pin_kept', [(True, True), (False, False)], ids=['locked', 'unlocked-fill-gaps'])
def test_supervisor_limit_worsening_placement_remains_strictly_blocked(rule, locked_kept, pin_kept):
    kept = [(0, 8, 'kept', SUP1, True), (1, 8, 'kept', SUP1, True)]

    # Required worsening placement with already-breached SUP1 -> requirements_conflict.
    req_data, _ = _supervised_rota([*kept, (2, 8, 'open', SUP1, True)], rule, locked_kept=locked_kept, pin_kept=pin_kept)
    res = cp_sat.generate(req_data, 5, workers=1, deterministic=True)
    assert res['status'] == 'requirements_conflict', res
    assert res['solver_status'] == 'INFEASIBLE', res
    assert cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'
    assert generation.generate(req_data, 5, deterministic=True)['additions'] == []

    # Optional worsening placement with already-breached SUP1 -> valid plan leaving it open.
    opt_data, _ = _supervised_rota([*kept, (2, 8, 'open', SUP1, False)], rule, locked_kept=locked_kept, pin_kept=pin_kept)
    _assert_3way_non_worsening(opt_data, [], check_feasibility=locked_kept)


def test_supervisor_limit_re_pairing_kept_duty_never_lets_new_duty_steal_breach_slot():
    """S0 (locked, SUP1) + S1 (unlocked fill_gaps, SUP1 with SUP2 also present) + S2 (open required, SUP1 only).

    Even if S1 re-pairs to SUP2, S2 would still push SUP1 to 2 > 1 and must remain blocked.
    """
    data, _ = _supervised_rota([
        (0, 8, 'kept', SUP1, True),
        (1, 8, 'kept', (SUP1, SUP2), True),
        (2, 8, 'open', SUP1, True),
    ], SUP_WEEK_RULE, locked_kept=False, pin_kept=False)
    data['shifts'][0]['locked'] = True
    res = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert res['status'] == 'requirements_conflict', res
    assert res['solver_status'] == 'INFEASIBLE', res


def test_supervisor_limit_neighbour_and_shared_breaches():
    # Pure neighbouring breach (no focal kept work): optional open duty with SUP1 left open; required conflicts.
    neighbour = [(0, 8, 'neighbour', SUP1, True), (1, 8, 'neighbour', SUP1, True)]
    opt_data, _ = _supervised_rota([*neighbour, (2, 8, 'open', SUP1, False)], SUP_WEEK_RULE)
    assert _errors(evaluate(opt_data)) == []
    for opts in ({}, {'feasibility_only': True}):
        res = cp_sat.generate(opt_data, 5, workers=1, deterministic=True, **opts)
        assert res['status'] in {'candidate_feasible', 'candidate'}, res
        assert res['additions'] == []
    req_data, _ = _supervised_rota([*neighbour, (2, 8, 'open', SUP1, True)], SUP_WEEK_RULE)
    assert cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'

    # Shared breach (1 neighbour + 1 own kept with SUP1): non-worsening SUP2 succeeds; worsening SUP1 conflicts.
    shared = [(0, 8, 'neighbour', SUP1, True), (1, 8, 'kept', SUP1, True)]
    ok_data, open_ids = _supervised_rota([*shared, (2, 8, 'open', SUP2, True)], SUP_WEEK_RULE, locked_kept=True)
    _assert_3way_non_worsening(ok_data, open_ids, check_feasibility=True)

    bad_data, _ = _supervised_rota([*shared, (2, 8, 'open', SUP1, True)], SUP_WEEK_RULE, locked_kept=True)
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True)['status'] == 'requirements_conflict'
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'


# --- 3. Sibling workload sweeps (weekday grouping and overtime-only consecutive weekends) ---

def test_weekday_limit_kept_breach_allows_other_weekday_and_blocks_same_weekday():
    # Two kept duties on Monday (same weekday, limit 1): open Tuesday succeeds, open Monday conflicts.
    kept = [(0, 8, 'kept', False, True), (0, 14, 'kept', False, True)]
    ok_data, open_ids = _single_person_rota([*kept, (1, 8, 'open', False, True)], WEEKDAY_RULE, locked_kept=False, pin_kept=True)
    _assert_3way_non_worsening(ok_data, open_ids, check_feasibility=True)

    bad_data, _ = _single_person_rota([*kept, (0, 20, 'open', False, True)], WEEKDAY_RULE, locked_kept=False, pin_kept=True)
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True)['status'] == 'requirements_conflict'
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'


def test_overtime_only_consecutive_weekends_kept_breach_allows_weekday_and_blocks_third_weekend():
    # Sat Jun 19 (day 5, ordinary) + Sat Jun 26 (day 12, overtime) already breach overtime_only max 1 weekend.
    kept = [(5, 8, 'kept', False, True), (12, 8, 'kept', True, True)]
    ok_data, open_ids = _single_person_rota([*kept, (15, 8, 'open', False, True)], WEEKEND_OT_RULE, locked_kept=False, pin_kept=True)
    _assert_3way_non_worsening(ok_data, open_ids, check_feasibility=True)

    # Adding Sat Jul 3 (day 19) worsens the consecutive-weekend breach -> blocked.
    bad_data, _ = _single_person_rota([*kept, (19, 8, 'open', False, True)], WEEKEND_OT_RULE, locked_kept=False, pin_kept=True)
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True)['status'] == 'requirements_conflict'
    assert cp_sat.generate(bad_data, 5, workers=1, deterministic=True, feasibility_only=True)['status'] == 'requirements_conflict'


def test_sun_mon_weekend_reasoned_monday_blocks_new_monday_work_without_translation_error():
    """Sun-Mon weekend (weekend_start=6, weekend_days=2): kept Sun Jun 20 (W-1), kept Sun Jun 27 (W),
    excused kept Mon Jun 28 (W+1, override_reason), plus an open Mon Jun 28 shift.

    Validation excuses the kept work as a warning; a new unexcused Mon Jun 28 shift ends that excuse
    and turns it into CONSECUTIVE_WEEKENDS error, so CP-SAT must leave optional open and conflict on required.
    """
    base_kept = [
        (6, 8, 'kept', False, True),   # Sun Jun 20 (ISO week Jun 14)
        (13, 8, 'kept', False, True),  # Sun Jun 27 (ISO week Jun 21)
        (14, 8, 'kept', False, True),  # Mon Jun 28 (ISO week Jun 28, reasoned)
    ]

    def _build(required):
        data, open_ids = _single_person_rota([*base_kept, (14, 14, 'open', False, required)], WEEKEND_SUN_MON_RULE)
        data['policies'][0]['definition']['exception_allowed'] = True
        data['shifts'][2]['participants'][0]['override_reason'] = 'Synthetic reviewed reason'
        return data, open_ids

    # Optional open Mon Jun 28 (minimum=0, target=1): kept work is excused; adding the open shift errors.
    opt_data, [open_id] = _build(required=False)
    assert _errors(evaluate(opt_data)) == []
    filled_opt = copy.deepcopy(opt_data)
    open_shift = next(s for s in filled_opt['shifts'] if s['id'] == open_id)
    open_shift['participants'].append(participant(open_shift['id'], P0, open_shift['start'], open_shift['end']))
    assert _errors(evaluate(filled_opt)) == ['CONSECUTIVE_WEEKENDS']

    for feasibility_only in (False, True):
        res = cp_sat.generate(opt_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['status'] == 'candidate_feasible', res
        assert res['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, res
        assert res['additions'] == []
        assert res['removals'] == []
        if not feasibility_only:
            assert _errors(res['validation']) == []
            assert _errors(evaluate(_apply_result(opt_data, res))) == []
    greedy_opt = generation.generate(opt_data, 5, deterministic=True)
    assert greedy_opt['status'] == 'candidate_feasible', greedy_opt
    assert greedy_opt['additions'] == []
    assert _errors(evaluate(_apply_result(opt_data, greedy_opt))) == []

    # Required open Mon Jun 28 (minimum=1, target=1): strict requirements_conflict in regular & feasibility_only.
    req_data, _ = _build(required=True)
    assert _errors(evaluate(req_data)) == ['COVERAGE_GAP']
    for feasibility_only in (False, True):
        res = cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['status'] == 'requirements_conflict', res
        assert res['solver_status'] == 'INFEASIBLE', res
    greedy_req = generation.generate(req_data, 5, deterministic=True)
    assert greedy_req['additions'] == []
    assert _errors(evaluate(_apply_result(req_data, greedy_req))) == ['COVERAGE_GAP']


@pytest.mark.parametrize('locked_kept, pin_kept', [
    (False, True),
    (True, True),
], ids=['pinned-unlocked', 'locked'])
def test_sun_mon_weekend_rebalance_unpinned_reasoned_monday_blocks_new_monday_work(locked_kept, pin_kept):
    """In Rebalance, two fixed Sun weekends excused by an unlocked unpinned reasoned Mon booking
    (`_stays_as_booked=True`) must keep the real limit so neither optional nor required Mon work
    (non-overlapping or overlapping) can introduce a new mandatory CONSECUTIVE_WEEKENDS error.
    """
    base_kept = [
        (6, 8, 'kept', False, True),   # Sun Jun 20 (ISO week Jun 14, fixed)
        (13, 8, 'kept', False, True),  # Sun Jun 27 (ISO week Jun 21, fixed)
        (14, 8, 'kept', False, True),  # Mon Jun 28 08:00 (ISO week Jun 28, unlocked unpinned reasoned)
    ]

    def _build(open_hour, required, *, reasoned_min=0):
        data, open_ids = _single_person_rota(
            [*base_kept, (14, open_hour, 'open', False, required)],
            WEEKEND_SUN_MON_RULE,
            mode='rebalance',
            locked_kept=locked_kept,
            pin_kept=pin_kept,
        )
        data['policies'][0]['definition']['exception_allowed'] = True
        mon_reasoned = data['shifts'][2]
        mon_reasoned['locked'] = False
        mon_reasoned['participants'][0]['fixed'] = False
        mon_reasoned['participants'][0]['override_reason'] = 'Synthetic reviewed reason'
        mon_reasoned['type_snapshot']['definition']['requirements'][0]['minimum'] = reasoned_min
        return data, open_ids

    # 1. Optional open Mon Jun 28 14:00 on a clean rota -> stays open, zero new CONSECUTIVE_WEEKENDS.
    opt_data, [open_id] = _build(open_hour=14, required=False, reasoned_min=1)
    assert _errors(evaluate(opt_data)) == []
    filled_opt = copy.deepcopy(opt_data)
    open_shift = next(s for s in filled_opt['shifts'] if s['id'] == open_id)
    open_shift['participants'].append(participant(open_shift['id'], P0, open_shift['start'], open_shift['end']))
    assert _errors(evaluate(filled_opt)) == ['CONSECUTIVE_WEEKENDS']

    for feasibility_only in (False, True):
        res = cp_sat.generate(opt_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['status'] == 'candidate_feasible', res
        assert res['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, res
        assert res['additions'] == []
        assert res['removals'] == []
        if not feasibility_only:
            assert _errors(res['validation']) == []
            assert _errors(evaluate(_apply_result(opt_data, res))) == []
    greedy_opt = generation.generate(opt_data, 5, deterministic=True)
    assert greedy_opt['status'] == 'candidate_feasible', greedy_opt
    assert greedy_opt['additions'] == []
    assert greedy_opt['removals'] == []
    assert _errors(evaluate(_apply_result(opt_data, greedy_opt))) == []

    # 2. Required open Mon Jun 28 (non-overlapping 14:00 and overlapping 09:00) -> strict INFEASIBLE.
    for open_hour, reasoned_min in ((14, 1), (9, 0)):
        req_data, _ = _build(open_hour=open_hour, required=True, reasoned_min=reasoned_min)
        assert _errors(evaluate(req_data)) == ['COVERAGE_GAP']
        for feasibility_only in (False, True):
            res = cp_sat.generate(req_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
            assert res['status'] == 'requirements_conflict', res
            assert res['solver_status'] == 'INFEASIBLE', res
        greedy_req = generation.generate(req_data, 5, deterministic=True)
        assert greedy_req['additions'] == []
        assert 'CONSECUTIVE_WEEKENDS' not in _errors(evaluate(_apply_result(req_data, greedy_req)))


def test_sun_mon_weekend_rebalance_unexcused_original_monday_preserves_kept_breach_bound():
    """When Mon Jun 28 already has an unexcused original booking in the saved draft alongside the
    unpinned reasoned booking, the draft already breaches CONSECUTIVE_WEEKENDS and Rebalance must
    preserve the non-worsening bound instead of falsely reporting INFEASIBLE.
    """
    slots = [
        (6, 8, 'kept', False, True),   # Sun Jun 20 (pinned unlocked)
        (13, 8, 'kept', False, True),  # Sun Jun 27 (pinned unlocked)
        (14, 8, 'kept', False, True),  # Mon Jun 28 08:00 (unpinned reasoned)
        (14, 14, 'kept', False, True), # Mon Jun 28 14:00 (unpinned unexcused, required)
    ]
    data, _ = _single_person_rota(slots, WEEKEND_SUN_MON_RULE, mode='rebalance', locked_kept=False, pin_kept=True)
    data['policies'][0]['definition']['exception_allowed'] = True
    mon_reasoned, mon_unexcused = data['shifts'][2], data['shifts'][3]
    mon_reasoned['participants'][0]['fixed'] = False
    mon_reasoned['participants'][0]['override_reason'] = 'Synthetic reviewed reason'
    mon_reasoned['type_snapshot']['definition']['requirements'][0]['minimum'] = 0
    mon_unexcused['participants'][0]['fixed'] = False

    assert _errors(evaluate(data)) == ['CONSECUTIVE_WEEKENDS']
    for feasibility_only in (False, True):
        res = cp_sat.generate(data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['solver_status'] in {'OPTIMAL', 'FEASIBLE'}, res
        assert res['status'] in {'candidate_with_gaps', 'candidate_feasible'}, res
        if not feasibility_only:
            assert _errors(evaluate(_apply_result(data, res))) == ['CONSECUTIVE_WEEKENDS']

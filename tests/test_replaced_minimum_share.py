"""A shared-out minimum's share covers the same days as the work counted against it (#5105).

When a replacing rule overrides a broader minimum for a dated person dimension (rank, programme,
skill, rotation type, cohort) AND only part of the work (such as one clinic, location, duty type,
or hours), work outside that part still counts against the broader minimum on those days, so the
broader minimum's prorated share must keep those days too.
"""
import copy

import pytest

from packages.contracts.schemas import DateSetInput, PolicyDefinition, QuotaProration
from packages.domain.cp_sat import generate as cp_sat_generate
from packages.domain.generation import generate as basic_generate
from packages.domain.validation import evaluate
from tests.rota_strategies import uid
from tests.test_blank_dated import CLINIC, DEPARTMENT, OTHER, RANK, world

pytestmark = pytest.mark.unit

ROTA_START = '2027-06-14'
ROTA_END = '2027-06-28'
CHANGE_DAY = '2027-06-21'
MONTH_START = '2027-06-01'
MONTH_END = '2027-07-01'
CLINIC_A = CLINIC
CLINIC_B = uid('clinic-b-5105')


def _policy(name, amount, scope, *, overrides=(), explicit=True, comparison='minimum', metric='scheduled_hours'):
    rule = {
        'kind': 'block_quota',
        'starts_on': MONTH_START,
        'ends_on': MONTH_END,
        'window_alignment': 'calendar_month',
        'metric': metric,
        'comparison': comparison,
        'amount': amount,
    }
    if explicit:
        rule.update(proration_bounds='minimum', rounding='up')
    definition = PolicyDefinition.model_validate({
        'scope': scope,
        'overrides': list(overrides),
        'severity': 'advisory' if comparison == 'target' else 'mandatory',
        'rule': rule,
    }).model_dump(mode='json')
    return {
        'id': uid('pol-5105-' + name),
        'name': name,
        'department_id': DEPARTMENT,
        'revision': 1,
        'status': 'active',
        'active': True,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'kind': 'block_quota',
        'definition': definition,
    }


def _june_rota(*, placed=True, clinic_a_days=None, clinic_b_days=(), target=0):
    """14–28 June 2027 (10 of June's 22 Mon–Fri working days), one person, two clinics A and B."""
    data = world([0])
    template = copy.deepcopy(data['shifts'][0])
    [pid] = data['people']
    data['department'] = {'id': DEPARTMENT, 'operating_calendar_id': None, 'weekend_days': [5, 6]}
    data['organisation']['timezone'] = 'UTC'
    data['organisation']['week_start'] = 0
    data['workspace'].update(starts_on=ROTA_START, ends_on=ROTA_END)
    data['quota_context'].update(start='2027-06-01T00:00:00+00:00', end='2027-07-01T00:00:00+00:00', complete=True)
    data['services'][CLINIC_A]['department_id'] = DEPARTMENT
    data['services'][CLINIC_B] = {**data['services'][CLINIC_A], 'id': CLINIC_B, 'name': 'Clinic B', 'department_id': DEPARTMENT}
    for loc in data['locations'].values():
        loc['department_id'] = DEPARTMENT
    data['eligibilities'].append({**data['eligibilities'][0], 'id': uid('elig-b'), 'service_id': CLINIC_B})
    for row in data['types'].values():
        row['definition']['requirements'][0]['target'] = target
    template['type_snapshot']['definition']['requirements'][0]['target'] = target
    data['categories'][OTHER] = {**data['categories'][RANK], 'id': OTHER, 'name': 'Other synthetic rank'}

    if clinic_a_days is None:
        clinic_a_days = ('2027-06-14', '2027-06-15', '2027-06-16', '2027-06-21', '2027-06-22', '2027-06-23')
    data['shifts'], data['focus_ids'] = [], []

    def add_shift(day, clinic, start='08:00', end='16:00', tag='a'):
        sid = uid(f's5105-{tag}-{day}-{start}')
        shift = {
            **copy.deepcopy(template),
            'id': sid,
            'service_ids': [clinic],
            'start': f'{day}T{start}:00+00:00',
            'end': f'{day}T{end}:00+00:00',
            'participants': [],
        }
        if placed:
            shift['participants'] = [{
                'id': uid('asgn-' + sid),
                'person_id': pid,
                'shift_id': sid,
                'start': shift['start'],
                'end': shift['end'],
                'participation': 'staff',
                'overtime': False,
                'team_lead': False,
            }]
        data['shifts'].append(shift)
        data['focus_ids'].append(sid)
        return shift

    for item in clinic_a_days:
        if isinstance(item, tuple):
            add_shift(item[0], CLINIC_A, start=item[1], end=item[2], tag='a')
        else:
            add_shift(item, CLINIC_A, tag='a')
    for item in clinic_b_days:
        if isinstance(item, tuple):
            add_shift(item[0], CLINIC_B, start=item[1], end=item[2], tag='b')
        else:
            add_shift(item, CLINIC_B, tag='b')
    return data, pid


def _set_dated_dimension(data, pid, dimension, mode):
    """Configure *dimension* on *pid* so it begins on 21 June, ends on 21 June, or holds all month.

    Returns the replacing rule's person-side scope dict.
    """
    starts, ends = {
        'begins': (CHANGE_DAY, None),
        'ends': ('2027-01-01', CHANGE_DAY),
        'all_month': ('2027-01-01', None),
    }[mode]
    base_member = data['memberships'][0]
    if dimension == 'rank':
        if mode == 'begins':
            data['memberships'] = [
                {**base_member, 'id': uid('m-pre'), 'category_id': OTHER, 'starts_on': '2027-01-01', 'ends_on': CHANGE_DAY},
                {**base_member, 'id': uid('m-post'), 'category_id': RANK, 'starts_on': CHANGE_DAY, 'ends_on': None},
            ]
        elif mode == 'ends':
            data['memberships'] = [
                {**base_member, 'id': uid('m-pre'), 'category_id': RANK, 'starts_on': '2027-01-01', 'ends_on': CHANGE_DAY},
                {**base_member, 'id': uid('m-post'), 'category_id': OTHER, 'starts_on': CHANGE_DAY, 'ends_on': None},
            ]
        else:
            data['memberships'] = [{**base_member, 'id': uid('m-all'), 'category_id': RANK, 'starts_on': '2027-01-01', 'ends_on': None}]
        return {'category_ids': [RANK]}

    if dimension == 'programme':
        prog_id = uid('prog-5105')
        data['programmes'][prog_id] = {'id': prog_id, 'name': 'Synthetic programme', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['programme_memberships'] = [{
            'id': uid('pm-5105'), 'person_id': pid, 'programme_id': prog_id,
            'starts_on': starts, 'ends_on': ends or '2027-12-31',
        }]
        return {'programme_id': prog_id}

    if dimension in {'skill_global', 'skill_clinic'}:
        skill_id = uid('skill-5105')
        data['capabilities'][skill_id] = {'id': skill_id, 'name': 'Synthetic skill', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['grants'] = [{
            'id': uid('grant-5105'), 'person_id': pid, 'department_id': DEPARTMENT,
            'capability_id': skill_id,
            'service_id': CLINIC_B if dimension == 'skill_clinic' else None,
            'starts_on': starts, 'ends_on': ends, 'revoked': False, 'active': True,
        }]
        return {'capability_ids': [skill_id]}

    if dimension in {'rotation_type', 'cohort'}:
        prog_id = uid('rot-prog-5105')
        cohort_id = uid('cohort-5105')
        rot_type_id = uid('rot-type-5105')
        data['programmes'][prog_id] = {'id': prog_id, 'name': 'Synthetic programme', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['cohorts'][cohort_id] = {'id': cohort_id, 'name': 'Synthetic cohort', 'programme_id': prog_id, 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['rotation_types'][rot_type_id] = {'id': rot_type_id, 'name': 'Synthetic rotation type', 'active': True, 'starts_on': '2020-01-01', 'ends_on': None}
        data['rotations'] = [{
            'id': uid('rot-5105'), 'person_id': pid, 'department_id': DEPARTMENT,
            'cohort_id': cohort_id, 'rotation_type_id': rot_type_id,
            'service_id': CLINIC_A, 'department_available': True,
            'starts_on': starts, 'ends_on': ends or '2027-12-31',
        }]
        if dimension == 'rotation_type':
            return {'rotation_type_id': rot_type_id}
        return {'conditions': {'match': 'all', 'conditions': [{'field': 'cohort_ids', 'op': 'any', 'values': [cohort_id]}]}}

    raise AssertionError(dimension)


def _row_by_name(report, name):
    matches = [row for row in report['rows'] if row['policy_name'] == name]
    assert len(matches) == 1, (name, report['rows'])
    return matches[0]


@pytest.mark.parametrize('mode', ['begins', 'ends', 'all_month'])
@pytest.mark.parametrize('explicit', [True, False], ids=['explicit', 'legacy'])
def test_replaced_minimum_keeps_full_share_when_rank_at_clinic_b_changes_mid_month(mode, explicit):
    """Exact #5105 scenario: 48 h worked at Clinic A vs 90.9 h (10/22 days) for Everyone, not 45.5 h (5/22)."""
    data, pid = _june_rota(placed=True)
    who = _set_dated_dimension(data, pid, 'rank', mode)
    everyone = _policy('Everyone', 200, {}, explicit=explicit)
    rank_b = _policy('RankAtB', 100, {**who, 'service_ids': [CLINIC_B]}, overrides=[everyone['id']], explicit=explicit)
    data['policies'] = [everyone, rank_b]
    frozen = copy.deepcopy(data)

    checked = evaluate(data)
    assert data == frozen
    assert checked['quota_report']['complete'], checked['findings']

    expected_everyone = 90.9091 if explicit else 91
    row_all = _row_by_name(checked['quota_report'], 'Everyone')
    assert (row_all['actual'], row_all['amount'], row_all['status']) == (48.0, expected_everyone, 'below_minimum')
    assert (row_all['proration']['working_days'], row_all['proration']['full_working_days']) == (10, 22)
    QuotaProration.model_validate(row_all['proration'])

    expected_rank_days = 10 if mode == 'all_month' else 5
    expected_rank_amount = (45.4545 if mode == 'all_month' else 22.7273) if explicit else (46 if mode == 'all_month' else 23)
    row_rank = _row_by_name(checked['quota_report'], 'RankAtB')
    assert (row_rank['actual'], row_rank['amount'], row_rank['status']) == (0, expected_rank_amount, 'below_minimum')
    assert (row_rank['proration']['working_days'], row_rank['proration']['full_working_days']) == (expected_rank_days, 22)

    shortfall_ids = {f['rule_id'] for f in checked['findings'] if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['severity'] == 'error'}
    assert shortfall_ids == {everyone['id'], rank_b['id']}


@pytest.mark.parametrize('dimension', ['rank', 'programme', 'skill_global', 'skill_clinic', 'rotation_type', 'cohort'])
@pytest.mark.parametrize('mode', ['begins', 'ends'])
def test_replaced_minimum_keeps_full_share_for_any_dated_person_dimension(dimension, mode):
    """Data-driven across every dated person dimension: rank, programme, skill (global/clinic), rotation type, cohort."""
    data, pid = _june_rota(placed=True)
    who = _set_dated_dimension(data, pid, dimension, mode)
    everyone = _policy('Everyone', 200, {}, explicit=True)
    if 'conditions' in who:
        scope_b = {'conditions': {'match': 'all', 'conditions': [
            who['conditions'], {'field': 'service_ids', 'op': 'any', 'values': [CLINIC_B]},
        ]}}
    else:
        scope_b = {**who, 'service_ids': [CLINIC_B]}
    replacing = _policy('ReplacingAtB', 100, scope_b, overrides=[everyone['id']], explicit=True)
    data['policies'] = [everyone, replacing]

    checked = evaluate(data)
    assert checked['quota_report']['complete'], checked['findings']
    row_all = _row_by_name(checked['quota_report'], 'Everyone')
    assert (row_all['actual'], row_all['amount'], row_all['status']) == (48.0, 90.9091, 'below_minimum')
    assert (row_all['proration']['working_days'], row_all['proration']['full_working_days']) == (10, 22)

    row_rep = _row_by_name(checked['quota_report'], 'ReplacingAtB')
    # Skills select counted work rather than departmental presence (conditions.quota_day_scope).
    expected_rep_days = 10 if dimension.startswith('skill_') else 5
    expected_rep_amount = 45.4545 if expected_rep_days == 10 else 22.7273
    assert (row_rep['actual'], row_rep['amount'], row_rep['status']) == (0, expected_rep_amount, 'below_minimum')
    assert row_rep['proration']['working_days'] == expected_rep_days


@pytest.mark.parametrize('work_filter', ['location', 'duty_type', 'night_hours', 'weekday', 'date', 'date_set'])
def test_replaced_minimum_aligns_share_with_counted_work_for_other_work_restrictions(work_filter):
    """Share matches counted days for location, duty type, night hours, weekday, date, and date-set replacements."""
    data, pid = _june_rota(placed=True)
    who = _set_dated_dimension(data, pid, 'rank', 'begins')
    everyone = _policy('Everyone', 200, {}, explicit=True)

    if work_filter == 'location':
        other_loc = uid('wing-b-5105')
        existing_loc = next(iter(data['locations'].values()))
        data['locations'][other_loc] = {**existing_loc, 'id': other_loc, 'name': 'Wing B', 'department_id': DEPARTMENT}
        extra, expected_days, expected_actual = {'location_id': other_loc}, 10, 48.0
    elif work_filter == 'duty_type':
        other_type = uid('type-b-5105')
        existing_type = next(iter(data['types'].values()))
        data['types'][other_type] = {**copy.deepcopy(existing_type), 'id': other_type, 'name': 'Type B', 'department_id': DEPARTMENT}
        extra, expected_days, expected_actual = {'assignment_type_id': other_type}, 10, 48.0
    elif work_filter == 'night_hours':
        extra, expected_days, expected_actual = {'start_time': '22:00', 'end_time': '06:00'}, 10, 48.0
    elif work_filter == 'weekday':
        # Replaces Mondays only: Mon 21 June (8 h) moves to the replacing rule; the other 9 working days (40 h) stay.
        extra, expected_days, expected_actual = {'weekdays': [0]}, 9, 40.0
    elif work_filter == 'date':
        extra = {'conditions': {'match': 'all', 'conditions': [{'field': 'date', 'op': 'is', 'value': CHANGE_DAY}]}}
        expected_days, expected_actual = 9, 40.0
    else:
        ds_id = uid('ds-5105')
        data['date_sets'][ds_id] = {
            'id': ds_id,
            **DateSetInput(name='Synthetic single day', entries=[
                {'id': uid('dse-5105'), 'name': 'Change day', 'first_day': CHANGE_DAY, 'last_day': CHANGE_DAY},
            ]).model_dump(mode='json'),
        }
        extra = {'conditions': {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'any', 'values': [ds_id]}]}}
        expected_days, expected_actual = 9, 40.0

    replacing = _policy('Replacing', 100, {**who, **extra}, overrides=[everyone['id']], explicit=True)
    data['policies'] = [everyone, replacing]

    checked = evaluate(data)
    assert checked['quota_report']['complete'], checked['findings']
    row_all = _row_by_name(checked['quota_report'], 'Everyone')
    expected_amount = round(200 * expected_days / 22, 4)
    assert (row_all['actual'], row_all['amount'], row_all['status']) == (expected_actual, expected_amount, 'below_minimum')
    assert (row_all['proration']['working_days'], row_all['proration']['full_working_days']) == (expected_days, 22)


def test_controls_people_only_full_work_same_clinic_and_no_override_unchanged():
    """Healthy controls: people-only, rank-for-all-work, same-clinic, all-clinics-covered, and unreplaced rules."""
    # 1. No replacing rule -> 48 of 90.9091 (10/22).
    d_plain, pid = _june_rota(placed=True)
    _set_dated_dimension(d_plain, pid, 'rank', 'begins')
    d_plain['policies'] = [_policy('Everyone', 200, {}, explicit=True)]
    row_plain = _row_by_name(evaluate(d_plain)['quota_report'], 'Everyone')
    assert (row_plain['actual'], row_plain['amount'], row_plain['proration']['working_days']) == (48.0, 90.9091, 10)

    # 2. Replacing rule names ONLY people (no clinic/work restriction) -> completely replaces Everyone for pid.
    d_person, pid = _june_rota(placed=True)
    _set_dated_dimension(d_person, pid, 'rank', 'begins')
    r1 = _policy('Everyone', 200, {}, explicit=True)
    r2 = _policy('PersonOnly', 100, {'person_id': pid}, overrides=[r1['id']], explicit=True)
    d_person['policies'] = [r1, r2]
    rows_person = evaluate(d_person)['quota_report']['rows']
    assert [r['policy_name'] for r in rows_person] == ['PersonOnly']
    assert (rows_person[0]['actual'], rows_person[0]['amount'], rows_person[0]['status']) == (48.0, 45.4545, 'met')

    # 3. Replacing rule names ONLY rank (all work, no clinic restriction) -> Everyone keeps 5 days (24h of 45.4545).
    d_rank_all, pid = _june_rota(placed=True)
    who = _set_dated_dimension(d_rank_all, pid, 'rank', 'begins')
    r1 = _policy('Everyone', 200, {}, explicit=True)
    r2 = _policy('RankAll', 100, who, overrides=[r1['id']], explicit=True)
    d_rank_all['policies'] = [r1, r2]
    rep_rank_all = evaluate(d_rank_all)['quota_report']
    row_e = _row_by_name(rep_rank_all, 'Everyone')
    row_r = _row_by_name(rep_rank_all, 'RankAll')
    assert (row_e['actual'], row_e['amount'], row_e['proration']['working_days']) == (24.0, 45.4545, 5)
    assert (row_r['actual'], row_r['amount'], row_r['proration']['working_days']) == (24.0, 22.7273, 5)

    # 4. Replaced rule and replacing rule cover the SAME clinic B -> EveryoneAtB keeps only 5 days (before rank begins).
    d_same, pid = _june_rota(placed=True)
    who = _set_dated_dimension(d_same, pid, 'rank', 'begins')
    r1 = _policy('EveryoneAtB', 200, {'service_ids': [CLINIC_B]}, explicit=True)
    r2 = _policy('RankAtB', 100, {**who, 'service_ids': [CLINIC_B]}, overrides=[r1['id']], explicit=True)
    d_same['policies'] = [r1, r2]
    rep_same = evaluate(d_same)['quota_report']
    assert _row_by_name(rep_same, 'EveryoneAtB')['proration']['working_days'] == 5
    assert _row_by_name(rep_same, 'RankAtB')['proration']['working_days'] == 5

    # 5. Two replacing rules together cover EVERY clinic in the department (A and B) -> Everyone keeps only 5 days.
    d_cover_all, pid = _june_rota(placed=True)
    who = _set_dated_dimension(d_cover_all, pid, 'rank', 'begins')
    r1 = _policy('Everyone', 200, {}, explicit=True)
    r2a = _policy('RankAtA', 100, {**who, 'service_ids': [CLINIC_A]}, overrides=[r1['id']], explicit=True)
    r2b = _policy('RankAtB', 100, {**who, 'service_ids': [CLINIC_B]}, overrides=[r1['id']], explicit=True)
    d_cover_all['policies'] = [r1, r2a, r2b]
    rep_cover_all = evaluate(d_cover_all)['quota_report']
    assert _row_by_name(rep_cover_all, 'Everyone')['proration']['working_days'] == 5
    assert _row_by_name(rep_cover_all, 'Everyone')['actual'] == 24.0


@pytest.mark.parametrize('mode', ['begins', 'ends'])
def test_validator_cp_sat_and_greedy_agree_on_infeasible_and_feasible_rotas(mode):
    """Validator, CP-SAT, and bounded-greedy all enforce the 10-day share (90.9 h) rather than 5 days (45.5 h)."""
    # Rank days where Clinic B shifts can satisfy RankAtB (24 h >= 22.7273 h):
    rank_b_days = ('2027-06-21', '2027-06-22', '2027-06-23') if mode == 'begins' else ('2027-06-14', '2027-06-15', '2027-06-16')

    # --- Case 1: INFEASIBLE (only 48 h available at Clinic A < 90.9091 h; Clinic B has 24 h >= 22.7273 h) ---
    # Use non-overlapping windows so all 48 h at A + 24 h at B can be assigned simultaneously.
    a_short = [
        ('2027-06-14', '07:00', '15:00'), ('2027-06-15', '07:00', '15:00'), ('2027-06-16', '07:00', '15:00'),
        ('2027-06-21', '07:00', '15:00'), ('2027-06-22', '07:00', '15:00'), ('2027-06-23', '07:00', '15:00'),
    ]
    b_shifts = [(day, '15:00', '23:00') for day in rank_b_days]
    infeasible, pid = _june_rota(placed=False, clinic_a_days=a_short, clinic_b_days=b_shifts, target=0)
    who = _set_dated_dimension(infeasible, pid, 'rank', mode)
    everyone = _policy('Everyone', 200, {}, explicit=True)
    rank_b = _policy('RankAtB', 100, {**who, 'service_ids': [CLINIC_B]}, overrides=[everyone['id']], explicit=True)
    infeasible['policies'] = [everyone, rank_b]

    cp_infeasible = cp_sat_generate(copy.deepcopy(infeasible), 5, deterministic=True)
    assert (cp_infeasible['status'], cp_infeasible['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), cp_infeasible

    greedy_infeasible = basic_generate(copy.deepcopy(infeasible), 5, deterministic=True)
    assert greedy_infeasible['status'] != 'candidate_feasible', greedy_infeasible
    greedy_shortfalls = [
        f for f in greedy_infeasible['validation']['findings']
        if f['code'] == 'QUOTA_BELOW_MINIMUM' and f['rule_id'] == everyone['id'] and f['severity'] == 'error'
    ]
    assert len(greedy_shortfalls) == 1 and greedy_shortfalls[0]['detail']['amount'] == 90.9091

    # --- Case 2: FEASIBLE (96 h available at Clinic A >= 90.9091 h, plus 24 h at Clinic B >= 22.7273 h) ---
    a_enough = [
        ('2027-06-14', '00:00', '07:00'), ('2027-06-14', '07:00', '15:00'),
        ('2027-06-15', '00:00', '07:00'), ('2027-06-15', '07:00', '15:00'),
        ('2027-06-16', '00:00', '07:00'), ('2027-06-16', '07:00', '15:00'),
        ('2027-06-21', '00:00', '07:00'), ('2027-06-21', '07:00', '15:00'),
        ('2027-06-22', '00:00', '07:00'), ('2027-06-22', '07:00', '15:00'),
        ('2027-06-23', '00:00', '07:00'), ('2027-06-23', '07:00', '15:00'),
        ('2027-06-17', '07:00', '15:00'),
    ]
    feasible, pid = _june_rota(placed=False, clinic_a_days=a_enough, clinic_b_days=b_shifts, target=0)
    who = _set_dated_dimension(feasible, pid, 'rank', mode)
    everyone_f = _policy('Everyone', 200, {}, explicit=True)
    rank_b_f = _policy('RankAtB', 100, {**who, 'service_ids': [CLINIC_B]}, overrides=[everyone_f['id']], explicit=True)
    feasible['policies'] = [everyone_f, rank_b_f]

    for engine in (cp_sat_generate, basic_generate):
        result = engine(copy.deepcopy(feasible), 5, deterministic=True)
        assert result['status'] == 'candidate_feasible', (engine.__module__, result)
        assert not any(f['code'].startswith('QUOTA_') for f in result['validation']['findings']), result['validation']['findings']
        row_e = _row_by_name(result['validation']['quota_report'], 'Everyone')
        row_r = _row_by_name(result['validation']['quota_report'], 'RankAtB')
        assert row_e['amount'] == 90.9091 and row_e['actual'] >= 90.9091 and row_e['status'] == 'met'
        assert row_r['amount'] == 22.7273 and row_r['actual'] == 24.0 and row_r['status'] == 'met'

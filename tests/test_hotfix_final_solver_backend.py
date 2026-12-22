"""Regression tests for workload-counted closures, staff rota-wide findings,
one-sided share caps, fixed-schedule quota opt-out, weekly supervision spread
tie-breaking, and canonical preflight/qualification finding fields.
"""
import pytest
from pydantic import ValidationError

from apps.api.services import staffing
from packages.contracts import schemas as s
from packages.domain import cp_sat
from packages.domain.fairness import goal_reports
from packages.domain.score import schedule_score
from packages.domain.solver_progress import precheck_issues
from packages.domain.validation import evaluate, finding_observations


def _restrict_people(data, pids):
    keep = set(pids)
    data = {**data, 'people': {pid: data['people'][pid] for pid in keep if pid in data['people']}}
    data.pop('_person_rows', None)
    for key in ('memberships', 'eligibilities', 'grants', 'availability', 'rotations'):
        if key in data:
            data[key] = [row for row in data[key] if row.get('person_id') in keep]
    return data


def _shift_series(shift, person_ids, *, fixed=True):
    shift['series_snapshot'] = {
        'name': 'Synthetic fixed clinic',
        'definition': {
            'usual_assignees_fixed': fixed,
            'default_person_ids': list(person_ids),
        },
    }


def test_cp_sat_honors_counts_in_workload_targets_for_closed_shifts(h):
    p0, p1 = h.seed['people'][:2]
    # Closure policy keeping closed duties counted toward workload targets & fairness.
    h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': False})
    # Mandatory max 1 duty for p0 over the week, and mandatory cover 1 on the active shift.
    max_quota = h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
    }, {'person_id': p0})
    h.policy({'kind': 'minimum_cover', 'minimum': 1})

    w = h.workspace()
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[p0])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = _restrict_people(h.snapshot(w), [p0, p1])
    # Mark shift 0 closed (cancelled) while still holding p0's booked participation.
    closed_shift = next(row for row in data['shifts'] if row['participants'])
    active_shift = next(row for row in data['shifts'] if not row['participants'])
    closed_shift['closed'] = True
    closed_shift['cancelled'] = True

    # With exclude_from_workload_targets=False, p0 already has 1 counted duty from the closed shift,
    # so CP-SAT must assign p1 to the active shift rather than exceeding p0's max=1 quota.
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert [row['shift_id'] for row in result['additions']] == [active_shift['id']]
    assert [row['participant']['person_id'] for row in result['additions']] == [p1]
    assert result['validation']['valid'], result['validation']['findings']
    [p0_row] = [r for r in result['validation']['quota_report']['rows']
                if r['policy_id'] == max_quota['id'] and r['person_id'] == p0]
    assert p0_row['actual'] == 1 and p0_row['status'] == 'met'

    # Flip to exclude_from_workload_targets=True: closed shift no longer counts, so p0 can take the active shift
    # when p1 is restricted off it.
    data_excl = {**data, 'policies': [
        {**p, 'definition': {**p['definition'], 'rule': {**p['definition']['rule'], 'exclude_from_workload_targets': True}}}
        if p['definition']['rule']['kind'] == 'absence_closure' else p
        for p in data['policies']
    ]}
    data_excl = _restrict_people(data_excl, [p0])
    res_excl = cp_sat.generate(data_excl, 5, workers=1, deterministic=True)
    assert res_excl['status'] == 'candidate_feasible', res_excl
    assert [row['participant']['person_id'] for row in res_excl['additions']] == [p0]
    [p0_excl] = [r for r in res_excl['validation']['quota_report']['rows']
                 if r['policy_id'] == max_quota['id'] and r['person_id'] == p0]
    assert p0_excl['actual'] == 1 and p0_excl['status'] == 'met'


def test_cp_sat_fairness_and_workload_score_count_closed_shifts_when_enabled(h):
    p0, p1 = h.seed['people'][:2]
    h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': False})
    h.policy({'kind': 'minimum_cover', 'minimum': 1})
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'aim': 'equal_share',
        'period': 'rota', 'share_by': 'equal', 'tolerance_percent': 0, 'tolerance_units': 0,
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0, p1]}]}},
        severity='advisory')

    w = h.workspace()
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[p0])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    data = _restrict_people(h.snapshot(w), [p0, p1])
    closed_shift = next(row for row in data['shifts'] if row['participants'])
    closed_shift['closed'] = True
    closed_shift['cancelled'] = True

    # p0 already has 1 counted duty from the closed shift, so to balance equal share CP-SAT assigns p1.
    result = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert result['status'] == 'candidate_feasible', result
    assert [row['participant']['person_id'] for row in result['additions']] == [p1]
    # Verify saved score and solver score agree cleanly.
    solved = {**data, 'shifts': [
        {**s, 'participants': [a['participant'] for a in result['additions'] if a['shift_id'] == s['id']]}
        if not s['participants'] else s
        for s in data['shifts']
    ]}
    scored = schedule_score(solved, evaluate(solved))
    assert scored['components']['fairness']['value'] == 1.0


def test_staff_schedule_sessions_includes_own_rota_wide_findings_and_hides_colleagues(h):
    p0, p1 = h.seed['people'][:2]
    # p0 is the linked staff user ('staff'). Create an advisory block_quota maximum=1 breached by both p0 and p1
    # across 2 shifts (producing shift_id=None rota-wide QUOTA_ABOVE_MAXIMUM findings for both p0 and p1).
    rule = h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
    }, severity='advisory')
    w = h.workspace()
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[p0, p1])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[p0, p1])['workspace']
    h.publish(w)

    staff_resp = h.get('staff', '/api/schedule/sessions?start=2026-10-04&end=2026-10-10')
    staff_findings = staff_resp['findings']
    own_rota_wide = [f for f in staff_findings if f['code'] == 'QUOTA_ABOVE_MAXIMUM' and f.get('rule_id') == rule['id']]
    assert own_rota_wide, staff_findings
    assert all(f['person_id'] == p0 for f in staff_findings)
    assert all(f['person_id'] != p1 for f in staff_findings)
    assert any(f.get('shift_id') is None for f in own_rota_wide)


def test_balance_goal_one_sided_share_bound_maximum_over_full_period(h):
    p0, p1 = h.seed['people'][:2]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Virtual Clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    in_person = h.seed['type']

    # Schema validation: non-share cannot set share_bound='maximum'; target share_bound cannot be mandatory.
    with pytest.raises(ValidationError):
        s.BalanceGoal.model_validate({'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'people',
                                      'share_bound': 'maximum'})
    with pytest.raises(ValidationError):
        s.PolicyDefinition.model_validate({
            'severity': 'mandatory', 'scope': {},
            'rule': {'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
                     'share_bound': 'target', 'target_share': 0.5,
                     'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]}},
        })

    # Mandatory one-sided 50% virtual cap over a 2-week period (NOT weekly).
    cap_policy = h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')
    h.policy({'kind': 'minimum_cover', 'minimum': 1})

    # 2-week workspace: week 1 has 2 virtual shifts for p0 (100% in week 1!), week 2 has 2 in-person shifts for p0.
    # Full-period share = 2/4 = 50% <= 50% -> valid with ZERO violations.
    w = h.workspace(start='2026-10-04', end='2026-10-18')
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-13T08:00:00+02:00', end='2026-10-13T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    checked = evaluate(h.snapshot(w))
    assert checked['valid'], checked['findings']
    assert not any(f.get('rule_id') == cap_policy['id'] for f in checked['findings'])

    # Below cap (1 virtual + 3 in-person = 25% <= 50%): zero penalty and zero finding!
    w_below = h.workspace(start='2026-10-04', end='2026-10-18')
    w_below = h.shift(w_below, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w_below = h.shift(w_below, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    w_below = h.shift(w_below, start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    w_below = h.shift(w_below, start='2026-10-13T08:00:00+02:00', end='2026-10-13T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    below_data = h.snapshot(w_below)
    below_eval = evaluate(below_data)
    assert below_eval['valid'], below_eval['findings']
    [goal] = [g for g in goal_reports(below_data) if g['policy_id'] == cap_policy['id']]
    assert goal['people'][0]['cost'] == 0.0 and goal['people'][0]['status'] == 'within'

    # CP-SAT hard enforcement: p0 has 1 fixed virtual + 1 fixed in-person (already at 50% cap),
    # plus 1 open virtual shift. CP-SAT MUST place p1 on the open virtual shift (cannot put p0 at 2/3 > 50%).
    w_solve = h.workspace(start='2026-10-04', end='2026-10-18')
    w_solve = h.shift(w_solve, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w_solve = h.shift(w_solve, start='2026-10-12T08:00:00+02:00', end='2026-10-12T12:00:00+02:00', typ=in_person, people=[p0])['workspace']
    w_solve = h.shift(w_solve, start='2026-10-14T08:00:00+02:00', end='2026-10-14T12:00:00+02:00', typ=virtual, people=[])['workspace']
    solve_data = _restrict_people(h.snapshot(w_solve), [p0, p1])
    for shift in solve_data['shifts']:
        if shift['participants']:
            shift['locked'] = True
    for feasibility_only in (True, False):
        res = cp_sat.generate(solve_data, 5, workers=1, deterministic=True, feasibility_only=feasibility_only)
        assert res['status'] == 'candidate_feasible', res
        assert [a['participant']['person_id'] for a in res['additions']] == [p1]
        assert res['validation']['valid'], res['validation']['findings']


def test_block_quota_exclude_fixed_schedule_opts_out_fixed_staff_only(h):
    p0, p1 = h.seed['people'][:2]
    # Generic department quota with exclude_fixed_schedule=True: min 2 duties.
    generic = h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 2,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'exclude_fixed_schedule': True,
    })
    # Fixed staff's own explicit quota (exclude_fixed_schedule=False): min 1 duty — still audited!
    explicit = h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
    }, {'person_id': p0})

    w = h.workspace()
    w = h.shift(w, start='2026-10-04T08:00:00+02:00', end='2026-10-04T12:00:00+02:00', people=[p0])['workspace']
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', people=[])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', people=[])['workspace']
    data = _restrict_people(h.snapshot(w), [p0, p1])
    # p0 is on a fixed recurring series; lock p0's single duty.
    fixed_shift = next(s for s in data['shifts'] if s['participants'])
    _shift_series(fixed_shift, [p0], fixed=True)
    fixed_shift['locked'] = True

    checked = evaluate(data)
    generic_people = {r['person_id'] for r in checked['quota_report']['rows'] if r['policy_id'] == generic['id']}
    explicit_people = {r['person_id'] for r in checked['quota_report']['rows'] if r['policy_id'] == explicit['id']}
    assert p0 not in generic_people and p1 in generic_people
    assert explicit_people == {p0}

    # CP-SAT satisfies p1's generic min=2 on the 2 open shifts while never requiring p0 to reach 2.
    res = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert res['status'] == 'candidate_feasible', res
    assert sorted(a['participant']['person_id'] for a in res['additions']) == [p1, p1]
    assert res['validation']['valid'], res['validation']['findings']


def test_cp_sat_weekly_supervision_spread_tiebreak_balances_trainees_across_week(h):
    # Create 2 supervisors and 2 trainees. Schedule 4 sessions in one week:
    # Mon & Tue have sup0 fixed; Wed & Thu have sup1 fixed.
    # Each trainee has mandatory min 1 duty (2 trainee placements total across 4 sessions).
    # Per-session spread is always 0 (1 supervisor per session), so weekly supervision spread
    # tie-break must balance 1 trainee under sup0 and 1 trainee under sup1 across the week.
    sup_cat = h.seed['category']
    trn_cat = h.seed['trainee_category']
    sup_cap = h.seed['supervisor_capability']
    svc = h.seed['services'][0]
    sups, trns = [], []
    for i in range(2):
        pid = h.configure('people', {'display_name': f'Synthetic Sup {i}', 'short_code': f'SS{i}'})['record']['id']
        h.command('admin', 'membership.create', {'person_id': pid, 'category_id': sup_cat, 'starts_on': '2020-01-01'})
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': svc, 'starts_on': '2020-01-01'})
        h.command('credentialer', 'grant.create', {
            'person_id': pid, 'capability_id': sup_cap, 'starts_on': '2020-01-01', 'evidence': 'Synthetic credential',
        })
        sups.append(pid)
    for i in range(2):
        pid = h.configure('people', {'display_name': f'Synthetic Trn {i}', 'short_code': f'ST{i}'})['record']['id']
        h.command('admin', 'membership.create', {'person_id': pid, 'category_id': trn_cat, 'starts_on': '2020-01-01'})
        h.command('credentialer', 'eligibility.create', {'person_id': pid, 'service_id': svc, 'starts_on': '2020-01-01'})
        trns.append(pid)

    typ = h.configure('assignment_types', {
        'name': 'Synthetic Supervised Clinic', 'starts_on': '2020-01-01',
        'definition': {
            'requirements': [{'minimum': 1, 'maximum': 3}],
            'supervision': {
                'trainee_category_ids': [trn_cat],
                'capability_id': sup_cap,
                'trainees_per_supervisor': 2,
                'require_pairing': True,
            },
        },
    })['record']['id']
    h.policy({'kind': 'supervision_limit', 'mode': 'allowed_ranks', 'trainee_category_ids': [trn_cat]})
    for tid in trns:
        h.policy({'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1,
                  'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}, {'person_id': tid})

    w = h.workspace()
    # Two sessions with sup0 fixed, two sessions with sup1 fixed.
    days = [('2026-10-05', sups[0]), ('2026-10-06', sups[0]), ('2026-10-07', sups[1]), ('2026-10-08', sups[1])]
    for day, sup in days:
        w = h.shift(w, start=f'{day}T08:00:00+02:00', end=f'{day}T12:00:00+02:00', typ=typ, people=[sup])['workspace']
    data = _restrict_people(h.snapshot(w), [*sups, *trns])
    for shift in data['shifts']:
        for p in shift['participants']:
            p['fixed'] = True
    data['generation_options'] = {'mode': 'fill_gaps', 'supervision_spread_tiebreak': True}

    res = cp_sat.generate(data, 15, workers=1, deterministic=True)
    assert res['status'] == 'candidate_feasible', res
    loads = {sup: 0 for sup in sups}
    for add in res['additions']:
        sup_id = add['participant'].get('supervisor_person_id')
        if sup_id in loads:
            loads[sup_id] += 1
    assert sum(loads.values()) == 2
    assert max(loads.values()) - min(loads.values()) == 0, loads


def test_preflight_issues_and_qualification_findings_carry_complete_canonical_fields(h):
    p0 = h.seed['people'][0]
    # 1. precheck_issues: severity, start, end, message validated against AutoscheduleProgress schema.
    sample_start, sample_end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    blocking = precheck_issues([{
        'code': 'RESTRICTION', 'shift_id': '00000000-0000-0000-0000-000000000001',
        'person_id': p0, 'rule_id': '00000000-0000-0000-0000-000000000002',
        'rule_version': 3, 'start': sample_start, 'end': sample_end, 'message': 'Restricted duty',
    }], 'blocking')
    assert blocking[0]['severity'] == 'error'
    assert blocking[0]['samples'] == [{
        'shift_id': '00000000-0000-0000-0000-000000000001',
        'person_id': p0,
        'rule_id': '00000000-0000-0000-0000-000000000002',
        'start': sample_start,
        'end': sample_end,
        'message': 'Restricted duty',
    }]
    validated = s.AutoscheduleProgress.model_validate({'stage': 'checking', 'precheck_issues': blocking})
    assert validated.precheck_issues[0].severity == 'error'
    assert validated.precheck_issues[0].samples[0].start == sample_start

    # 2. cp_sat.py::issue() carries severity='warning' on protected conflicts.
    h.policy({'kind': 'restriction', 'weekdays': [0, 1, 2, 3, 4, 5, 6]}, {'person_id': p0})
    w = h.shift(h.workspace(), people=[p0], seed_restricted=True)['workspace']
    snap = h.snapshot(w)
    snap['shifts'][0]['locked'] = True
    res = cp_sat.generate(snap, 5, workers=1, deterministic=True)
    assert res.get('issues') and all(item['severity'] == 'warning' for item in res['issues'])

    # 3. staffing.py qualification failures include shift start and end.
    unqualified = h.configure('people', {'display_name': 'Synthetic Unqualified Person', 'short_code': 'UQP'})['record']['id']
    w2 = h.shift(h.workspace(), people=[])['workspace']
    snap2 = h.snapshot(w2)
    shift = snap2['shifts'][0]
    checked, _ = staffing.check_people(snap2, shift, None, {unqualified})
    [row] = checked
    assert row['status'] == 'blocked' and row['findings']
    for finding in row['findings']:
        assert finding['start'] == shift['start']
        assert finding['end'] == shift['end']
        assert finding['remediation_type'] == 'data'

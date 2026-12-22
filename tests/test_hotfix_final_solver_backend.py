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
    # 1. precheck_issues: severity validated against AutoscheduleProgress schema while samples stay minimal reference IDs.
    sample_start, sample_end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    blocking = precheck_issues([{
        'code': 'RESTRICTION', 'severity': 'error', 'shift_id': '00000000-0000-0000-0000-000000000001',
        'person_id': p0, 'rule_id': '00000000-0000-0000-0000-000000000002',
        'rule_version': 3, 'start': sample_start, 'end': sample_end, 'message': 'Restricted duty',
    }], 'blocking')
    assert blocking[0]['severity'] == 'error'
    assert blocking[0]['samples'] == [{
        'shift_id': '00000000-0000-0000-0000-000000000001',
        'person_id': p0,
        'rule_id': '00000000-0000-0000-0000-000000000002',
    }]
    validated = s.AutoscheduleProgress.model_validate({'stage': 'checking', 'precheck_issues': blocking})
    assert validated.precheck_issues[0].severity == 'error'

    # 2. cp_sat.py::issue() preserves error severity on protected mandatory conflicts.
    h.policy({'kind': 'restriction', 'weekdays': [0, 1, 2, 3, 4, 5, 6]}, {'person_id': p0})
    w = h.shift(h.workspace(), people=[p0], seed_restricted=True)['workspace']
    snap = h.snapshot(w)
    snap['shifts'][0]['locked'] = True
    res = cp_sat.generate(snap, 5, workers=1, deterministic=True)
    assert res.get('issues') and all(item['severity'] == 'error' for item in res['issues'])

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


def test_mandatory_share_cap_blocks_submission_while_advisory_allows(h):
    p0 = h.seed['people'][0]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Virtual Share Type', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    mandatory_cap = h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')

    w = h.workspace('Synthetic Mandatory Share Cap Draft')
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])['workspace']

    fix = h.get('coordinator', f'/api/workspaces/{w["id"]}/fix-list')
    assert fix['summary']['must'] >= 1, fix['summary']
    assert fix['summary']['submit_blocked'] is True, fix['summary']
    assert fix['summary']['checks_could'] >= 0, fix['summary']
    must_causes = [c for c in fix['causes'] if c['level'] == 'must']
    assert any(
        ev['code'] == 'BALANCE_GOAL' and ev.get('rule_id') == mandatory_cap['id']
        for cause in must_causes for ev in cause['evidence']
    ), must_causes

    # Submission must be refused while the mandatory share cap is breached.
    refused = h.lifecycle(w, 'submit', status=422)
    assert refused.get('error', {}).get('code') == 'VALIDATION_FAILED', refused

    # Retiring the mandatory cap and adding an advisory share cap allows submission cleanly.
    h.command(
        'approver', 'policy.retire',
        {'reason': 'Retire mandatory share cap to check advisory behavior'},
        mandatory_cap['id'], mandatory_cap['revision'],
    )
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='advisory')

    w_adv = h.workspace('Synthetic Advisory Share Cap Draft')
    w_adv = h.shift(w_adv, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w_adv = h.shift(w_adv, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    fix_adv = h.get('coordinator', f'/api/workspaces/{w_adv["id"]}/fix-list')
    assert fix_adv['summary']['must'] == 0, fix_adv['summary']
    assert fix_adv['summary']['submit_blocked'] is False, fix_adv['summary']
    issued = h.publish(w_adv)
    assert issued['publication_id']


def test_staff_outputs_allowlist_period_findings_and_hide_balance_pair_and_unknown_codes(h):
    from types import SimpleNamespace
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.services.schedule_view import staff_safe_findings

    p0, p1 = h.seed['people'][:2]
    with transaction(h.app.state.engine) as db:
        p1_name = db.get(m.Person, p1).display_name

    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Staff Privacy Virtual Type', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2}]},
    })['record']['id']
    # 1. Allowlisted shift_id=None personal quota finding for p0.
    h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
    }, {'person_id': p0}, severity='advisory')
    # 2. Allowlisted shift_id=None personal BALANCE_GOAL finding for p0.
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='advisory')
    # 3. Colleague-naming shift_id=None BALANCE_PAIR finding for p0 referencing p1.
    h.policy({
        'kind': 'balance_goal', 'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 2,
        'period': 'rota', 'pairing': 'present',
        'partners': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p1]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='advisory')

    w = h.workspace('Synthetic Staff Findings Allowlist Rota')
    s1 = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])
    s2 = h.shift(s1['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])
    s3 = h.shift(s2['workspace'], start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', typ=virtual, people=[p1])
    issued = h.publish(s3['workspace'])
    pub_id = issued['publication_id']

    # Confirm the published validation itself contains BALANCE_PAIR naming p1.
    raw_findings = h.get('coordinator', f'/api/workspaces/{s3["workspace"]["id"]}')['workspace']['validation']['findings']
    pair_findings = [f for f in raw_findings if f['code'] == 'BALANCE_PAIR' and f.get('person_id') == p0]
    assert pair_findings and p1_name in pair_findings[0]['message'], raw_findings

    # 1. Schedule sessions endpoint: exposes allowlisted personal codes, hides BALANCE_PAIR and colleague name.
    sess_resp = h.client('staff').get('/api/schedule/sessions?start=2026-10-04&end=2026-10-11')
    assert sess_resp.status_code == 200 and sess_resp.headers.get('etag')
    sess_findings = sess_resp.json()['findings']
    sess_codes = {f['code'] for f in sess_findings}
    assert {'QUOTA_ABOVE_MAXIMUM', 'BALANCE_GOAL'} <= sess_codes, sess_findings
    assert 'BALANCE_PAIR' not in sess_codes, sess_findings
    assert all(p1_name not in (f.get('message') or '') for f in sess_findings), sess_findings

    # 2. Staff print endpoint: hides BALANCE_PAIR and colleague name.
    print_resp = h.client('staff').get(f'/api/reports/{pub_id}?format=print&layout=week&on=2026-10-04')
    assert print_resp.status_code == 200
    assert 'BALANCE_PAIR' not in print_resp.text
    assert p1_name not in print_resp.text
    assert 'QUOTA_ABOVE_MAXIMUM' in print_resp.text

    # 3. Staff export endpoint (CSV with findings): hides BALANCE_PAIR and colleague name.
    pub_meta = h.get('coordinator', f'/api/publications/{pub_id}')['publication']
    export_source = {
        'kind': 'published', 'id': pub_id, 'sequence': pub_meta['sequence'],
        'current': pub_meta['current'], 'in_force_until': pub_meta['effective_until'] or pub_meta['ends_on'],
    }
    export_resp = h.client('staff').post(s.SCHEDULE_EXPORT_PATH, json={
        'source': export_source, 'format': 'csv', 'grouping': 'day', 'include_findings': True,
    })
    assert export_resp.status_code == 200, export_resp.text
    assert 'BALANCE_PAIR' not in export_resp.text
    assert p1_name not in export_resp.text
    assert 'QUOTA_ABOVE_MAXIMUM' in export_resp.text

    # 4. Direct unit check: unknown/unlisted codes (both shift_id=None and shift-scoped) and BALANCE_PAIR
    #    are hidden by default both with own_shift_ids set and with own_shift_ids=None.
    synthetic_raw = [
        {'code': 'QUOTA_ABOVE_MAXIMUM', 'severity': 'warning', 'message': 'Own quota', 'shift_id': None, 'person_id': p0},
        {'code': 'BALANCE_GOAL', 'severity': 'warning', 'message': 'Own share cap', 'shift_id': None, 'person_id': p0},
        {'code': 'BALANCE_PAIR', 'severity': 'warning', 'message': f'Partner shortfall ({p1_name})', 'shift_id': None, 'person_id': p0},
        {'code': 'BALANCE_PAIR', 'severity': 'warning', 'message': f'Partner shortfall ({p1_name})', 'shift_id': s1['shift_id'], 'person_id': p0},
        {'code': 'SYNTHETIC_UNLISTED_CODE', 'severity': 'warning', 'message': 'Internal unscoped diagnostic', 'shift_id': None, 'person_id': p0},
        {'code': 'SYNTHETIC_UNLISTED_SHIFT_CODE', 'severity': 'warning', 'message': 'Internal shift diagnostic', 'shift_id': s1['shift_id'], 'person_id': p0},
    ]
    with transaction(h.app.state.engine) as db:
        staff_actor = SimpleNamespace(
            identity_id=h.seed['identities']['staff'],
            organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'],
            person_id=p0,
            roles=frozenset({'staff'}),
            permits=lambda *roles: 'staff' in roles,
        )
        for own_ids in ({s1['shift_id']}, None):
            projected = staff_safe_findings(db, staff_actor, synthetic_raw, own_shift_ids=own_ids)
            assert [f['code'] for f in projected] == ['QUOTA_ABOVE_MAXIMUM', 'BALANCE_GOAL'], projected


def test_cp_sat_locked_share_cap_breach_still_fills_open_shifts(h):
    p0, p1 = h.seed['people'][:2]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Locked Breach Virtual', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    in_person = h.seed['type']
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')
    h.policy({'kind': 'minimum_cover', 'minimum': 1})

    # p0 already holds 2 locked virtual duties (100% > 50% cap), plus 1 open virtual duty eligible for p0 and p1.
    w = h.workspace('Synthetic Locked Share Cap Breach')
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    open_virtual = h.shift(w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', typ=virtual, people=[])
    w = open_virtual['workspace']

    for mode in ('fill_gaps', 'rebalance'):
        data = _restrict_people(h.snapshot(w), [p0, p1])
        for shift in data['shifts']:
            if shift['participants']:
                shift['locked'] = True
        data['generation_options'] = {'mode': mode}
        res = cp_sat.generate(data, 5, workers=1, deterministic=True)
        assert res['status'] in {'candidate_feasible', 'candidate_with_gaps'}, (mode, res)
        assert [a['shift_id'] for a in res['additions']] == [open_virtual['shift_id']], (mode, res)
        assert [a['participant']['person_id'] for a in res['additions']] == [p1], (mode, res)
        assert any(issue['code'] == 'BALANCE_GOAL' and issue['person_id'] == p0 for issue in res.get('issues', ())), res

    # Adding an open in-person shift that p0 can take improves p0's share (2/2 -> 2/3, still > 50%)
    # and must not fail post-solve validation with translation_error.
    open_in_person = h.shift(w, start='2026-10-08T08:00:00+02:00', end='2026-10-08T12:00:00+02:00', typ=in_person, people=[])
    data2 = _restrict_people(h.snapshot(open_in_person['workspace']), [p0, p1])
    for shift in data2['shifts']:
        if shift['participants']:
            shift['locked'] = True
    # Restrict p1 off the in-person shift so p0 must take it (improving share from 2/2 to 2/3).
    p1_restrict = h.policy({'kind': 'restriction', 'weekdays': [3]}, {'person_id': p1})
    data2 = _restrict_people(h.snapshot(open_in_person['workspace']), [p0, p1])
    for shift in data2['shifts']:
        if shift['participants']:
            shift['locked'] = True
    res2 = cp_sat.generate(data2, 5, workers=1, deterministic=True)
    assert res2['status'] in {'candidate_feasible', 'candidate_with_gaps'}, res2
    assigned = {a['shift_id']: a['participant']['person_id'] for a in res2['additions']}
    assert assigned == {open_virtual['shift_id']: p1, open_in_person['shift_id']: p0}, assigned
    assert p1_restrict['id']


def test_pair_limit_solver_and_validator_parity_on_workload_counted_closed_shifts(h):
    from packages.domain.fairness_distribution import pair_opportunities

    p0, p1, p2 = h.seed['people'][:3]
    h.policy({'kind': 'absence_closure', 'exclude_from_workload_targets': False})
    typ = h.configure('assignment_types', {
        'name': 'Synthetic Pair Limit Clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 2, 'maximum': 2}]},
    })['record']['id']
    pair_policy = h.policy({
        'kind': 'balance_goal', 'metric': 'pair_exposure', 'distribution': 'pair_limit',
        'aim': 'target', 'amount': 1, 'period': 'rota', 'distribution_period': 'rota',
        'pairing': 'present',
        'partners': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p1]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0, p2]}]}},
        severity='advisory')

    w = h.workspace('Synthetic Pair Limit Closed Shift Parity')
    closed_row = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=typ, people=[p0, p1])
    open_row = h.shift(closed_row['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=typ, people=[p1])
    data = _restrict_people(h.snapshot(open_row['workspace']), [p0, p1, p2])
    closed_shift = next(row for row in data['shifts'] if row['id'] == closed_row['shift_id'])
    open_shift = next(row for row in data['shifts'] if row['id'] == open_row['shift_id'])
    closed_shift['closed'] = True
    closed_shift['cancelled'] = True
    for participant in open_shift['participants']:
        participant['fixed'] = True

    # Direct parity check: pair_opportunities includes the workload-counted closed shift.
    candidates = {(s['id'], p['person_id']) for s in data['shifts'] for p in s['participants']}
    participants = {(s['id'], p['person_id']): p for s in data['shifts'] for p in s['participants']}
    policy_obj = next(p for p in data['policies'] if p['id'] == pair_policy['id'])
    opps = list(pair_opportunities(data, policy_obj, candidates, participants, set(data['focus_ids'])))
    assert (closed_shift['id'], p0, p1) in opps, opps

    # Solver counts (p0, p1) on the closed shift (already at pair_limit=1), so it places p2 on the active shift.
    res = cp_sat.generate(data, 5, workers=1, deterministic=True)
    assert res['status'] == 'candidate_feasible', res
    assert [a['participant']['person_id'] for a in res['additions']] == [p2], res['additions']
    solved = {**data, 'shifts': [
        {**row, 'participants': row['participants'] + [a['participant'] for a in res['additions'] if a['shift_id'] == row['id']]}
        for row in data['shifts']
    ]}
    validator_score = schedule_score(solved, evaluate(solved))
    assert res['objective_components']['fairness']['value'] == validator_score['components']['fairness']['value'] == 1.0


def test_swap_eligibility_enforces_mandatory_share_cap(h):
    from apps.api.db import transaction
    from apps.api import models as m
    from apps.api.services import swaps

    p0, p1 = h.seed['people'][:2]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Swap Virtual Cap', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    in_person = h.seed['type']
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')

    w = h.workspace('Synthetic Swap Mandatory Share Cap')
    s_p0_virt = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])
    s_p0_phys = h.shift(s_p0_virt['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=in_person, people=[p0])
    s_p1_virt = h.shift(s_p0_phys['workspace'], start='2026-10-08T08:00:00+02:00', end='2026-10-08T12:00:00+02:00', typ=virtual, people=[p1])
    s_p1_phys = h.shift(s_p1_virt['workspace'], start='2026-10-09T08:00:00+02:00', end='2026-10-09T12:00:00+02:00', typ=in_person, people=[p1])
    issued = h.publish(s_p1_phys['workspace'])

    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, issued['publication_id'])
        elig = swaps.Eligibility(db, pub)
        a_p0_virt = next(aid for aid, (sh, p) in elig.assignments.items() if sh['id'] == s_p0_virt['shift_id'] and p['person_id'] == p0)
        a_p0_phys = next(aid for aid, (sh, p) in elig.assignments.items() if sh['id'] == s_p0_phys['shift_id'] and p['person_id'] == p0)
        a_p1_virt = next(aid for aid, (sh, p) in elig.assignments.items() if sh['id'] == s_p1_virt['shift_id'] and p['person_id'] == p1)

        # Trading p0's in-person shift for p1's virtual shift pushes p0 to 2/2 (100% > 50% cap) -> refused.
        breach = elig.pair(a_p0_phys, a_p1_virt)
        assert breach['eligible'] is False, breach
        assert any(f['code'] == 'BALANCE_GOAL' for f in breach['findings']), breach

        # Trading p0's virtual shift for p1's virtual shift keeps p0 at 1/2 (50% <= 50% cap) -> allowed.
        allowed = elig.pair(a_p0_virt, a_p1_virt)
        assert allowed['eligible'] is True, allowed


def test_swap_eligibility_preserves_exclude_fixed_schedule_across_full_rota(h):
    from apps.api.db import transaction
    from apps.api import models as m
    from apps.api.services import swaps

    p0, p1 = h.seed['people'][:2]
    # Generic mandatory maximum=1 quota with exclude_fixed_schedule=True.
    h.policy({
        'kind': 'block_quota', 'metric': 'duties', 'comparison': 'maximum', 'amount': 1,
        'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'exclude_fixed_schedule': True,
    })

    # Fixed recurring series on Monday with p0 as a fixed usual assignee.
    series = h.configure('recurring_series', {
        'name': 'Synthetic Fixed Monday Clinic',
        'starts_on': '2026-10-01',
        'ends_on': '2026-11-01',
        'assignment_type_id': h.seed['type'],
        'location_id': h.seed['locations'][0],
        'definition': {
            'timezone': 'Etc/GMT-2',
            'anchor': '2026-10-05',
            'days': [{'weekday': 0, 'start_time': '08:00', 'end_time': '12:00'}],
            'service_ids': [h.seed['services'][0]],
            'default_person_ids': [p0],
            'usual_assignees_fixed': True,
        },
    })['record']['id']

    w = h.workspace('Synthetic Swap Fixed Schedule Exemption')
    # Expand Monday's fixed session from the series, plus ordinary non-adjacent shifts on Wed (p0) and Fri (p1).
    res_gen = h.command('coordinator', 'series.expand', {
        'workspace_id': w['id'], 'series_id': series,
    }, revision=w['revision'])
    w = res_gen['workspace']
    s_wed = h.shift(w, start='2026-10-07T08:00:00+02:00', end='2026-10-07T12:00:00+02:00', people=[p0])
    s_fri = h.shift(s_wed['workspace'], start='2026-10-09T08:00:00+02:00', end='2026-10-09T12:00:00+02:00', people=[p1])
    issued = h.publish(s_fri['workspace'])

    with transaction(h.app.state.engine) as db:
        pub = db.get(m.Publication, issued['publication_id'])
        elig = swaps.Eligibility(db, pub)
        a_wed = next(aid for aid, (sh, p) in elig.assignments.items() if sh['id'] == s_wed['shift_id'] and p['person_id'] == p0)
        a_fri = next(aid for aid, (sh, p) in elig.assignments.items() if sh['id'] == s_fri['shift_id'] and p['person_id'] == p1)

        # Swapping Wed (p0) <-> Fri (p1) leaves p0 with 2 duties (Mon fixed + Fri);
        # because Mon is a fixed recurring session in the rota, p0 remains excluded from the generic max=1 quota.
        checked = elig.pair(a_wed, a_fri)
        assert checked['eligible'] is True, checked


def test_mandatory_share_cap_allows_draft_and_amendment_duty_edits_while_submission_still_blocks(h):
    p0, p1 = h.seed['people'][:2]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Draft Edit Virtual Cap', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    in_person = h.seed['type']
    h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')

    w = h.workspace('Synthetic Draft Removal Share Cap')
    s_virt = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])
    s_phys = h.shift(s_virt['workspace'], start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=in_person, people=[p0])
    w = s_phys['workspace']

    def _update_payload(wid, shift_row, people_ids):
        return {
            'workspace_id': wid,
            'shift_id': shift_row['id'],
            'assignment_type_id': shift_row['assignment_type_id'],
            'location_id': shift_row['location_id'],
            'service_ids': list(shift_row['service_ids']),
            'start': shift_row['start'],
            'end': shift_row['end'],
            'participants': [{'person_id': pid, 'start': shift_row['start'], 'end': shift_row['end']} for pid in people_ids],
            'attributes': shift_row.get('attributes') or {},
        }

    phys_row = next(row for row in h.detail(w)['shifts'] if row['id'] == s_phys['shift_id'])
    # Removing p0 from the in-person duty in a draft must save cleanly (not raise 422 EDIT_INVALID).
    removed = h.command('coordinator', 'shift.update', _update_payload(w['id'], phys_row, []),
                        s_phys['shift_id'], revision=w['revision'])
    assert removed['workspace']['revision'] > w['revision']
    # Submission still blocks while p0 exceeds the mandatory 50% virtual share cap.
    refused = h.lifecycle(removed['workspace'], 'submit', status=422)
    assert refused.get('error', {}).get('code') == 'VALIDATION_FAILED', refused

    # Restore p0 on the in-person duty, publish, open an amendment, and replace p0 with p1 (sick cover).
    restored = h.command('coordinator', 'shift.update', _update_payload(w['id'], phys_row, [p0]),
                         s_phys['shift_id'], revision=removed['workspace']['revision'])
    issued = h.publish(restored['workspace'])
    amend_w = h.workspace('Synthetic Amendment Share Cap', base=issued['publication_id'])
    amend_phys = next(row for row in h.detail(amend_w)['shifts'] if row['assignment_type_id'] == in_person)
    replaced = h.command('coordinator', 'shift.update', _update_payload(amend_w['id'], amend_phys, [p1]),
                         amend_phys['id'], revision=amend_w['revision'])
    assert replaced['workspace']['revision'] > amend_w['revision']


def test_stored_precheck_samples_strip_extra_keys_across_all_job_reads(h):
    from apps.api import models as m
    from apps.api.db import transaction
    from apps.api.serialization import job_progress_record, job_result_summary

    p0 = h.seed['people'][0]
    w = h.shift(h.workspace('Synthetic Stored Precheck Cleanup'), people=[p0])
    sid = w['shift_id']
    wid = w['workspace']['id']
    legacy_issue = {
        'classification': 'protected', 'severity': 'error', 'failure_class': 'configuration',
        'remediation_type': 'schedule', 'rule_version': 1, 'code': 'RESTRICTION', 'count': 1,
        'samples': [{
            'shift_id': sid, 'person_id': p0, 'rule_id': '00000000-0000-0000-0000-000000000009',
            'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
            'message': 'PRIVATE_STORED_SAMPLE_MESSAGE',
        }],
    }
    expected_sample = {'shift_id': sid, 'person_id': p0, 'rule_id': '00000000-0000-0000-0000-000000000009'}

    # Direct serializer checks: progress, result, and nested feasibility checks.
    prog = job_progress_record({'stage': 'checking', 'precheck_issues': [legacy_issue]}, include_events=True, focus_ids=[sid])
    assert prog['precheck_issues'][0]['samples'] == [expected_sample]
    summary = job_result_summary({
        'status': 'candidate_feasible',
        'precheck_issues': [legacy_issue],
        'checks': {'proposed': {'precheck_issues': [legacy_issue]}},
    })
    assert summary['precheck_issues'][0]['samples'] == [expected_sample]
    assert summary['checks']['proposed']['precheck_issues'][0]['samples'] == [expected_sample]

    # Stored DB job record read through /api/jobs/{id}, /api/jobs/{id}?full=true, and /status?events=true.
    created = h.command('coordinator', 'job.create', {'workspace_id': wid, 'kind': 'generation'},
                        revision=w['workspace']['revision'])['job']
    with transaction(h.app.state.engine, write=True) as db:
        row = db.get(m.Job, created['id'])
        row.status = 'running'
        row.input_snapshot = {**(row.input_snapshot or {}), 'focus_ids': [sid]}
        row.progress = {'stage': 'checking', 'precheck_issues': [legacy_issue]}
        row.result = {'status': 'candidate_feasible', 'precheck_issues': [legacy_issue], 'additions': [], 'removals': []}
        row.result_summary = {'status': 'candidate_feasible', 'precheck_issues': [legacy_issue]}
    for path, expect_progress, expect_result in (
        (f'/api/jobs/{created["id"]}', False, True),
        (f'/api/jobs/{created["id"]}?full=true', False, True),
        (f'/api/jobs/{created["id"]}/status?events=true', True, False),
    ):
        payload = h.get('coordinator', path)
        assert 'PRIVATE_STORED_SAMPLE_MESSAGE' not in str(payload), (path, payload)
        job_data = payload.get('job', payload)
        if expect_progress:
            assert isinstance(job_data.get('progress'), dict) and 'precheck_issues' in job_data['progress'], (path, payload)
            assert job_data['progress']['precheck_issues'][0]['samples'] == [expected_sample], path
        if expect_result:
            assert isinstance(job_data.get('result'), dict) and 'precheck_issues' in job_data['result'], (path, payload)
            assert job_data['result']['precheck_issues'][0]['samples'] == [expected_sample], path


def test_staff_safe_findings_redacts_lead_not_qualified_colleague_names(h):
    from types import SimpleNamespace
    from apps.api.db import transaction
    from apps.api.services.schedule_view import staff_safe_findings

    p0 = h.seed['people'][0]
    sid = '00000000-0000-0000-0000-000000000077'
    raw = [{
        'code': 'LEAD_NOT_QUALIFIED', 'severity': 'error', 'shift_id': sid, 'person_id': p0,
        'message': 'Outside the first eligible group (tier 1; higher-tier eligible: SECRET COLLEAGUE NAME; candidate is tier 2)',
    }]
    with transaction(h.app.state.engine) as db:
        staff_actor = SimpleNamespace(
            identity_id=h.seed['identities']['staff'],
            organisation_id=h.seed['organisation_id'],
            department_id=h.seed['department_id'],
            person_id=p0,
            roles=frozenset({'staff'}),
            permits=lambda *roles: 'staff' in roles,
        )
        projected = staff_safe_findings(db, staff_actor, raw, own_shift_ids={sid})
    assert len(projected) == 1
    assert 'SECRET COLLEAGUE NAME' not in projected[0]['message']
    assert projected[0]['message'] == 'Lead qualification requirement is not met for this duty'


def test_mandatory_share_cap_with_strength_off_still_enforced_and_blocks_submission(h):
    p0 = h.seed['people'][0]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Strength Off Mandatory Cap', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    proposed = h.command('coordinator', 'policy.create', {
        'name': 'Synthetic Strength Off Mandatory Cap Policy',
        'owner': 'Test policy owner',
        'source': 'Constructed fixture, not approved hospital policy',
        'starts_on': '2020-01-01',
        'definition': {
            'severity': 'mandatory',
            'strength': 'off',
            'exception_allowed': False,
            'scope': {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
            'rule': {
                'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
                'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
                'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
            },
        },
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Approve synthetic test policy'}, proposed['id'], proposed['revision'])

    w = h.workspace('Synthetic Strength Off Cap Draft')
    w = h.shift(w, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w = h.shift(w, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    refused = h.lifecycle(w, 'submit', status=422)
    assert refused.get('error', {}).get('code') == 'VALIDATION_FAILED', refused

    # GET /api/people/{id}/fairness must validate share_bound and severity cleanly (no 500) for coordinator on draft
    # and for staff on a published rota.
    coord_resp = h.get('coordinator', f'/api/people/{p0}/fairness?workspace_id={w["id"]}')
    matching = [g for g in coord_resp.get('goals', []) if g.get('policy_id') == proposed['id']]
    assert len(matching) == 1, coord_resp
    assert matching[0].get('share_bound') == 'maximum', matching[0]
    assert matching[0].get('severity') == 'mandatory', matching[0]

    w_pub = h.workspace('Synthetic Strength Off Cap Published')
    w_pub = h.shift(w_pub, start='2026-10-05T08:00:00+02:00', end='2026-10-05T12:00:00+02:00', typ=virtual, people=[p0])['workspace']
    w_pub = h.shift(w_pub, start='2026-10-06T08:00:00+02:00', end='2026-10-06T12:00:00+02:00', typ=h.seed['type'], people=[p0])['workspace']
    h.publish(w_pub)
    staff_resp = h.get('staff', f'/api/people/{p0}/fairness')
    staff_matching = [g for g in staff_resp.get('goals', []) if g.get('policy_id') == proposed['id']]
    assert len(staff_matching) == 1, staff_resp
    assert staff_matching[0].get('share_bound') == 'maximum', staff_matching[0]
    assert staff_matching[0].get('severity') == 'mandatory', staff_matching[0]


def test_rules_catalogue_read_succeeds_with_stored_mandatory_share_cap(h):
    from packages.domain.rule_catalogue_migration import lines_of
    from packages.domain.rule_lines import expand

    p0 = h.seed['people'][0]
    virtual = h.configure('assignment_types', {
        'name': 'Synthetic Catalogue Share Cap Type', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]},
    })['record']['id']
    stored = h.policy({
        'kind': 'balance_goal', 'metric': 'duties', 'distribution': 'share',
        'share_bound': 'maximum', 'target_share': 0.5, 'period': 'rota', 'aim': 'equal_share',
        'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [virtual]}]},
    }, {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [p0]}]}},
        severity='mandatory')

    # Enable the rules table (rule_catalogue=True) and verify both v1 and v2 reads succeed with HTTP 200.
    dept = h.get('admin', '/api/me')['department']
    h.command('admin', 'department.display', {'rule_catalogue': True, 'reason': 'Enable rules table for share cap test'},
              dept['id'], dept['revision'])
    for version in (1, 2):
        page = h.client('coordinator').get(f'/api/rules/catalogue?version={version}')
        assert page.status_code == 200, (version, page.text)

    entry_id, lines = lines_of(stored)
    assert entry_id == 'fair_share'
    [expanded] = expand({**stored, 'definition': {**stored['definition'], 'rule': {
        'kind': 'catalogue', 'id': entry_id, 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': lines}}})
    assert expanded['definition']['severity'] == 'mandatory'
    assert expanded['definition']['rule']['distribution'] == 'share'
    assert expanded['definition']['rule']['share_bound'] == 'maximum'

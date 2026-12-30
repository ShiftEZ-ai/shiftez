"""Acceptance tests for Area 1 (Prorated workload engine & Fellows) and Area 7 (Unit-conflict validation)."""
import copy
import csv
import io
import json
import subprocess
from datetime import date, timedelta

import pytest

from packages.contracts import schemas
from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2
from packages.domain.fairness import goal_people, goal_reports, workload_parameters
from packages.domain.quotas import quota_csv
from packages.domain.reports import METRIC_VERSION, report_csv, workload
from packages.domain.score_normalization import workload_normalization
from packages.domain.validation import evaluate, finding_observations
from .test_exact_workload_proration import by_comparison, duty, exact, quota, report
from .test_finding_causes import away, cause_data, cause_snapshot, type_definition, uid  # noqa: F401
from .test_quota_working_day_proration import working_data  # noqa: F401


BLOCK_28 = {'starts_on': '2026-09-27', 'ends_on': '2026-10-25', 'window_alignment': 'fixed', 'window_days': 28}
BLOCK_28_WORKING_DAYS = ('2026-09-27', '2026-09-28', '2026-09-29', '2026-09-30',
                         '2026-10-04', '2026-10-05', '2026-10-06', '2026-10-07',
                         '2026-10-11', '2026-10-12', '2026-10-13', '2026-10-14',
                         '2026-10-18', '2026-10-19', '2026-10-20', '2026-10-21')


def _block28_data(working_data):
    data, pid = working_data
    data['workspace'].update(starts_on='2026-09-27', ends_on='2026-10-25')
    data['quota_context'].update(start='2026-09-27T00:00:00+02:00', end='2026-10-25T00:00:00+02:00')
    data['shifts'], data['focus_ids'] = [], []
    return data, pid


def _shift(data, day, *, start='08:00', end='12:00', type_id=None, participants=(), series_def=None,
           closed=False, closure_reason=None):
    tid = type_id or next(iter(data['types']))
    typ = data['types'][tid]
    sid = uid(f'shift-{day}-{start}-{tid}')
    row = {
        'id': sid,
        'workspace_id': data['workspace']['id'],
        'assignment_type_id': tid,
        'type_revision': typ.get('revision', 1),
        'type_snapshot': {'id': tid, 'name': typ['name'], 'definition': copy.deepcopy(typ['definition'])},
        'location_id': next(iter(data['locations'])),
        'service_ids': [next(iter(data['services']))],
        'start': f'{day}T{start}:00+02:00',
        'end': f'{day}T{end}:00+02:00',
        'cancelled': False,
        'closed': closed,
        'closure_reason': closure_reason,
        'locked': False,
        'attributes': {},
        'participants': [
            {
                'id': uid(f'asg-{sid}-{p["person_id"]}'),
                'shift_id': sid,
                'start': f'{day}T{start}:00+02:00',
                'end': f'{day}T{end}:00+02:00',
                'participation': 'staff',
                'overtime': False,
                'team_lead': False,
                'revision': 1,
                **p,
            }
            for p in participants
        ],
    }
    if series_def is not None:
        row['series_snapshot'] = {'definition': series_def}
    data['shifts'].append(row)
    data['focus_ids'].append(sid)
    return row


def test_full_28_day_fellow_regular_and_virtual_cap_proration(working_data):
    """Full 28-day block retains 4 exact regular shifts and 4 virtual cap; leave-shortened block prorates both cleanly."""
    data, pid = _block28_data(working_data)
    base_tid = next(iter(data['types']))
    data['types'][base_tid]['definition']['session_units'] = 1
    virtual_tid = uid('virtual-type')
    data['types'][virtual_tid] = copy.deepcopy(data['types'][base_tid])
    data['types'][virtual_tid].update(id=virtual_tid, name='Synthetic Virtual Session')

    regular = quota(data, pid, name='fellow-regular', **BLOCK_28, metric='session_units',
                    **exact(4, rounding='nearest'))
    virtual_cap = quota(data, pid, name='fellow-virtual-cap', **BLOCK_28, metric='duties',
                        comparison='maximum', amount=4, assignment_type_ids=[virtual_tid],
                        overtime='exclude', proration_bounds='maximum', rounding='nearest')

    # Full 28-day period: 20 working days (Sun-Thu × 4 weeks) -> full amounts 4 and 4.
    for day in ('2026-09-27', '2026-10-04', '2026-10-11', '2026-10-18'):
        _shift(data, day, type_id=virtual_tid, participants=[{'person_id': pid}])
    # Voluntary overtime must never alter regular counts or caps.
    _shift(data, '2026-09-28', type_id=virtual_tid, participants=[{'person_id': pid, 'overtime': True}])

    _, rows = report(data)
    reg_rows = by_comparison(rows, regular)
    cap_row = by_comparison(rows, virtual_cap)['maximum']
    assert (reg_rows['minimum']['amount'], reg_rows['maximum']['amount'], reg_rows['minimum']['actual']) == (4, 4, 4)
    assert reg_rows['minimum']['status'] == reg_rows['maximum']['status'] == 'met'
    assert (cap_row['amount'], cap_row['actual'], cap_row['status']) == (4, 4, 'met')

    # Add 10 working days of approved leave (2 of 4 weeks): 10/20 = 1/2 -> both exact regular and virtual cap prorate to 2.
    data['availability'] = [{'id': uid('fellow-leave'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-11T00:00:00+02:00', 'end': '2026-10-25T00:00:00+02:00'}]
    checked, rows = report(data)
    reg_rows = by_comparison(rows, regular)
    cap_row = by_comparison(rows, virtual_cap)['maximum']
    assert reg_rows['minimum']['amount'] == reg_rows['maximum']['amount'] == 2
    assert cap_row['amount'] == 2 and cap_row['status'] == 'above_maximum'
    assert cap_row['proration']['numerator'] == 2 and cap_row['proration']['denominator'] == 1
    assert cap_row['proration']['working_days'] == 10 and cap_row['proration']['full_working_days'] == 20


def test_partial_rotation_proration_with_eligible_duty_days_and_fixed_schedule_denominator(working_data):
    """Explicit proration supports eligible_duty_days / countable_session_days and fixed-schedule leave closures."""
    data, pid = _block28_data(working_data)
    fixed_def = {'usual_assignees_fixed': True, 'default_person_ids': [pid]}
    # 4 fixed Mondays across the 28-day block; week 3 is closed due to approved leave, week 4 is rotation_away.
    mondays = ['2026-09-28', '2026-10-05', '2026-10-12', '2026-10-19']
    _shift(data, mondays[0], participants=[{'person_id': pid}], series_def=fixed_def)
    _shift(data, mondays[1], participants=[{'person_id': pid}], series_def=fixed_def)
    _shift(data, mondays[2], participants=[], series_def=fixed_def,
           closed=True, closure_reason='usual_assignees_unavailable')
    _shift(data, mondays[3], participants=[], series_def=fixed_def)
    data['availability'] = [{'id': uid('leave-mon3'), 'person_id': pid, 'kind': 'approved_leave',
                             'start': '2026-10-12T00:00:00+02:00', 'end': '2026-10-13T00:00:00+02:00'}]
    away(data, pid, '2026-10-18', '2026-10-25')

    policy = quota(data, pid, name='fixed-eligible', **BLOCK_28, proration_basis='eligible_duty_days',
                   **exact(4, rounding='nearest'))
    _, rows = report(data)
    pair = by_comparison(rows, policy)
    # 2 present eligible days out of 4 nominal fixed-schedule days (leave-closed day stays in denominator): 4 × 2/4 = 2.
    assert pair['minimum']['amount'] == pair['maximum']['amount'] == 2
    assert pair['minimum']['actual'] == 2 and pair['minimum']['status'] == pair['maximum']['status'] == 'met'
    pror = pair['minimum']['proration']
    assert (pror['basis'], pror['working_days'], pror['full_working_days']) == ('eligible_duty_days', 2, 4)
    assert pror['eligible_dates'] == ['2026-09-28', '2026-10-05']
    assert {e['date']: e['reason'] for e in pror['excluded_dates']} == {
        '2026-10-12': 'leave', '2026-10-19': 'rotation_away'}


def _eligible_block_quota_data(working_data, eligible_days, leave_days=()):
    data, pid = _block28_data(working_data)
    data['shifts'] = []
    data['focus_ids'] = []
    for day in BLOCK_28_WORKING_DAYS:
        _shift(data, day, participants=[{'person_id': pid}] if day in eligible_days else ())
    if eligible_days:
        cutoff = BLOCK_28_WORKING_DAYS[len(eligible_days)] if len(eligible_days) < len(BLOCK_28_WORKING_DAYS) else None
        if cutoff is not None:
            for row in data['eligibilities']:
                if row['person_id'] == pid:
                    row['ends_on'] = cutoff
    data['availability'] = [
        {'id': uid(f'eligible-block-leave-{day}'), 'person_id': pid, 'kind': 'approved_leave',
         'start': f'{day}T00:00:00+02:00',
         'end': f'{(date.fromisoformat(day) + timedelta(days=1)).isoformat()}T00:00:00+02:00'}
        for day in leave_days
    ]
    return data, pid


@pytest.mark.parametrize('eligible_count', [2, 12])
def test_eligible_duty_days_rotation_uses_full_reference_duty_denominator(working_data, eligible_count):
    eligible_days = BLOCK_28_WORKING_DAYS[:eligible_count]
    data, pid = _eligible_block_quota_data(working_data, eligible_days)
    policy = quota(data, pid, name=f'eligible-rotation-{eligible_count}', **BLOCK_28,
                   assignment_type_ids=[data['shifts'][0]['assignment_type_id']],
                   proration_basis='eligible_duty_days', **exact(16, rounding='nearest'))

    checked, rows = report(data)
    pair = by_comparison(rows, policy)
    pror = pair['minimum']['proration']
    assert (pror['working_days'], pror['full_working_days'], pair['minimum']['amount']) == (
        eligible_count, 16, eligible_count)
    assert len(pror['eligible_dates']) == eligible_count
    assert not any(f['code'] == 'PERSON_MINIMUM_SHORTFALL' for f in checked['findings'])


def test_eligible_duty_days_rotation_leave_counts_available_days_against_full_denominator(working_data):
    eligible_days = BLOCK_28_WORKING_DAYS[:12]
    leave_days = BLOCK_28_WORKING_DAYS[8:12]
    data, pid = _eligible_block_quota_data(working_data, eligible_days, leave_days)
    policy = quota(data, pid, name='eligible-rotation-leave', **BLOCK_28,
                   assignment_type_ids=[data['shifts'][0]['assignment_type_id']],
                   proration_basis='eligible_duty_days', **exact(16, rounding='nearest'))

    checked, rows = report(data)
    pair = by_comparison(rows, policy)
    pror = pair['minimum']['proration']
    assert (pror['working_days'], pror['full_working_days'], pair['minimum']['amount']) == (8, 16, 8)
    assert {item['date'] for item in pror['excluded_dates'] if item['reason'] == 'leave'} == set(leave_days)
    assert not any(f['code'] == 'PERSON_MINIMUM_SHORTFALL' for f in checked['findings'])


def test_eligible_duty_days_short_rotation_strict_probe_is_feasible(working_data):
    from packages.domain.cp_sat import generate

    eligible_days = BLOCK_28_WORKING_DAYS[:2]
    data, pid = _eligible_block_quota_data(working_data, eligible_days)
    policy = quota(data, pid, name='eligible-strict-probe', **BLOCK_28,
                   assignment_type_ids=[data['shifts'][0]['assignment_type_id']],
                   proration_basis='eligible_duty_days', **exact(16, rounding='nearest'))

    result = generate(data, time_budget_seconds=5, deterministic=True, feasibility_only=True)

    assert result['status'] == 'candidate_feasible', result
    assert result['solver_status'] in {'OPTIMAL', 'FEASIBLE'}
    assert not any(issue.get('code') == 'PERSON_MINIMUM_SHORTFALL' and issue.get('rule_id') == policy['id']
                   for issue in result.get('issues', []))


def test_fixed_schedule_opt_out_from_fair_share_keeps_validation_intact(working_data):
    """BalanceGoal.exclude_fixed_schedule excludes fixed-schedule staff from redistribution while keeping their quotas validated."""
    data, fixed_pid = _block28_data(working_data)
    flex_pid = uid('flex-person')
    data['people'][flex_pid] = {**copy.deepcopy(data['people'][fixed_pid]), 'id': flex_pid, 'display_name': 'Flexible Staff'}
    for table in ('memberships', 'eligibilities', 'grants'):
        for row in list(data.get(table, [])):
            if row['person_id'] == fixed_pid:
                data[table].append({**copy.deepcopy(row), 'id': uid(f'{table}-flex'), 'person_id': flex_pid})
    data.pop('_person_rows', None)

    fixed_def = {'usual_assignees_fixed': True, 'default_person_ids': [fixed_pid]}
    s_fixed = _shift(data, '2026-09-28', participants=[{'person_id': fixed_pid}], series_def=fixed_def)
    _shift(data, '2026-09-29', participants=[{'person_id': flex_pid}])
    _shift(data, '2026-09-30', participants=[])

    # Mandatory quota for fixed-schedule staff still validates even when opted out of fair_share.
    fixed_quota = quota(data, fixed_pid, name='fixed-exact', **BLOCK_28, **exact(2, proration_bounds='none'))

    def make_goal(exclude_fixed):
        rule = schemas.BalanceGoal.model_validate({
            'kind': 'balance_goal', 'metric': 'workload', 'aim': 'workload_spread', 'period': 'rota',
            'exclude_fixed_schedule': exclude_fixed,
        }).model_dump(mode='json')
        return {'id': uid(f'goal-{exclude_fixed}'), 'name': 'Workload spread', 'revision': 1,
                'department_id': data['workspace']['department_id'], 'status': 'active', 'active': True,
                'starts_on': '2020-01-01', 'ends_on': None, 'kind': 'balance_goal',
                'definition': {'rule': rule, 'scope': {}, 'severity': 'advisory', 'strength': 'medium'}}

    default_goal = make_goal(False)
    optout_goal = make_goal(True)
    assert 'exclude_fixed_schedule' not in default_goal['definition']['rule']
    assert optout_goal['definition']['rule']['exclude_fixed_schedule'] is True

    default_who = set(goal_people(data, default_goal)['who'])
    optout_who = set(goal_people(data, optout_goal)['who'])
    assert {fixed_pid, flex_pid} <= default_who
    assert fixed_pid not in optout_who and flex_pid in optout_who

    aud_default, demand_default = workload_normalization(data, 'duties', exclude_fixed_schedule=False)
    aud_optout, demand_optout = workload_normalization(data, 'duties', exclude_fixed_schedule=True)
    assert fixed_pid in aud_default and fixed_pid not in aud_optout and flex_pid in aud_optout
    assert demand_optout < demand_default

    params = workload_parameters(data, optout_goal)
    assert fixed_pid not in params['people'] and flex_pid in params['people']

    data['policies'].append(optout_goal)
    checked = evaluate(data)
    # Fixed-schedule employee is omitted from the fair_share report...
    spread = next(g for g in goal_reports(data) if g['policy_id'] == optout_goal['id'])
    spread_people = {row['person_id'] for row in spread['people']}
    assert fixed_pid not in spread_people and flex_pid in spread_people
    # ...yet still fully validated by their mandatory quota rule!
    breaches = [f for f in finding_observations(checked) if f.get('rule_id') == fixed_quota['id'] and f['person_id'] == fixed_pid]
    assert len(breaches) == 1 and breaches[0]['code'] == 'QUOTA_BELOW_MINIMUM'
    assert breaches[0]['shift_id'] == s_fixed['id']


def test_unit_conflict_findings_attribute_exact_shifts_and_assignments(working_data):
    """Unit-conflict findings pinpoint affected_shift_ids, contributing_assignments, and single shift_id."""
    data, pid = _block28_data(working_data)
    tid = next(iter(data['types']))
    data['types'][tid]['definition']['session_units'] = 1.5
    cap = quota(data, pid, name='unit-cap', **BLOCK_28, metric='session_units',
                comparison='maximum', amount=1.0, proration_bounds='none')
    s1 = _shift(data, '2026-09-28', participants=[{'person_id': pid}])
    a1 = s1['participants'][0]['id']

    checked = evaluate(data)
    [finding] = [f for f in finding_observations(checked) if f.get('rule_id') == cap['id']]
    assert finding['code'] == 'QUOTA_ABOVE_MAXIMUM'
    assert finding['shift_id'] == s1['id']
    assert finding['detail']['affected_shift_ids'] == [s1['id']]
    assert finding['detail']['contributing_assignments'] == [
        {'shift_id': s1['id'], 'assignment_id': a1, 'contribution': 1.5}]
    assert finding['detail']['actual'] == 1.5 and finding['detail']['amount'] == 1.0

    # Add a second contributing shift: shift_id becomes None while both shifts & assignments stay attributed in detail.
    s2 = _shift(data, '2026-09-29', participants=[{'person_id': pid}])
    a2 = s2['participants'][0]['id']
    checked2 = evaluate(data)
    [finding2] = [f for f in finding_observations(checked2) if f.get('rule_id') == cap['id']]
    assert finding2['shift_id'] is None
    assert finding2['detail']['affected_shift_ids'] == [s1['id'], s2['id']]
    assert finding2['detail']['contributing_assignments'] == [
        {'shift_id': s1['id'], 'assignment_id': a1, 'contribution': 1.5},
        {'shift_id': s2['id'], 'assignment_id': a2, 'contribution': 1.5},
    ]


def test_reports_workload_and_csv_include_session_units():
    """packages/domain/reports.py workload() and report_csv() include session_units for v2/v3 and keep v1 intact."""
    person = '00000000-0000-0000-0000-000000000001'
    base_snapshot = {
        'timezone': 'Etc/GMT-2',
        'workspace': {'starts_on': '2026-10-01', 'ends_on': '2026-10-08', 'status': 'published'},
        'input_revision': 1,
        'availability_revision': 1,
        'people': {person: {'display_name': 'Synthetic Clinician'}},
        'overtime_offered_intervals': {},
        'shifts': [
            {
                'id': 's-fixed',
                'cancelled': False,
                'start': '2026-10-02T08:00:00+02:00',
                'end': '2026-10-02T12:00:00+02:00',
                'type_snapshot': {'definition': {'session_units': 2.0, 'session_unit_basis': 'fixed'}},
                'participants': [{'person_id': person, 'start': '2026-10-02T08:00:00+02:00',
                                  'end': '2026-10-02T12:00:00+02:00'}],
            },
            {
                'id': 's-prop',
                'cancelled': False,
                'start': '2026-10-03T08:00:00+02:00',
                'end': '2026-10-03T16:00:00+02:00',
                'type_snapshot': {'definition': {'session_units': 2.0, 'session_unit_basis': 'proportional'}},
                'participants': [{'person_id': person, 'start': '2026-10-03T08:00:00+02:00',
                                  'end': '2026-10-03T12:00:00+02:00'}],
            },
        ],
    }
    report_v3 = workload({**base_snapshot, 'metric_version': METRIC_VERSION})
    assert report_v3['rows'][0]['session_units'] == 3.0
    csv_lines = list(csv.reader(io.StringIO(report_csv(report_v3, 'pub-1', 1).lstrip('\ufeff'))))
    header = csv_lines[1]
    assert 'session_units' in header
    assert csv_lines[2][header.index('session_units')] == '3.0'

    report_v1 = workload({**base_snapshot, 'metric_version': 'scheduled-v1'})
    assert 'session_units' not in report_v1['rows'][0]


def test_atomic_quota_report_in_edit_delta_and_draft_quota_csv_export(h, client_modules):
    """Draft edits return fresh scoped quota_report in edit_delta, applyEditDelta updates atomically, and draft CSV export matches."""
    who = h.seed['people'][0]
    cap = h.policy({
        'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
        'window_alignment': 'calendar_week', 'metric': 'session_units',
        'comparison': 'range', 'amount': 2, 'maximum_amount': 2,
        'workload_mode': 'exact', 'overtime': 'exclude', 'proration_bounds': 'both', 'rounding': 'nearest',
    }, {'person_id': who})

    w = h.workspace('Atomic Quota Draft', '2026-10-04', '2026-10-11')
    before_detail = h.detail(w)
    before_rows = [r for r in before_detail['workspace']['validation']['quota_report']['rows']
                   if r['policy_id'] == cap['id'] and r['person_id'] == who]
    assert {r['actual'] for r in before_rows} == {0}

    # Add a shift for `who`: reply delta must include fresh scoped quota_report with actual == 1.
    reply = h.shift(w, '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00', people=[who])
    delta = reply['delta']
    assert delta is not None and delta.get('quota_report') is not None
    schemas.DraftEditDelta.model_validate(delta)
    assert who in delta['quota_report']['person_ids']
    delta_rows = [r for r in delta['quota_report']['rows'] if r['policy_id'] == cap['id']]
    assert {(r['comparison'], r['actual'], r['amount']) for r in delta_rows} == {
        ('minimum', 1, 2), ('maximum', 1, 2)}

    # Verify compiled frontend applyEditDelta updates held.workspace.validation.quota_report atomically (never stale).
    script = (
        f"const ed=await import({json.dumps((client_modules / 'edit_delta.js').as_uri())});"
        "const {held,reply}=JSON.parse(process.argv[1]);"
        "const next=ed.applyEditDelta(held,reply);"
        "console.log(JSON.stringify({patched:!!next,current:next?.workspace?.validation_current,"
        "rows:(next?.workspace?.validation?.quota_report?.rows||[]).map(r=>[r.policy_id,r.person_id,r.comparison,r.actual,r.amount])}));"
    )
    out = subprocess.run(
        ['node', '--input-type=module', '-e', script, json.dumps({'held': before_detail, 'reply': reply})],
        capture_output=True, text=True, check=True, timeout=15,
    )
    applied = json.loads(out.stdout)
    assert applied['patched'] is True
    assert [row for row in applied['rows'] if row[0] == cap['id']] == [
        [cap['id'], who, 'maximum', 1, 2], [cap['id'], who, 'minimum', 1, 2]]

    # Draft quota CSV export matches canonical server evaluation and enforces permissions.
    csv_res = h.client('coordinator').get(f"/api/workspaces/{w['id']}/quotas?format=csv")
    assert csv_res.status_code == 200
    assert 'text/csv' in csv_res.headers['content-type']
    csv_rows = list(csv.DictReader(io.StringIO(csv_res.text.lstrip('\ufeff'))))
    mine = [r for r in csv_rows if r['policy_id'] == cap['id'] and r['person_id'] == who]
    assert {(r['comparison'], float(r['actual']), float(r['amount'])) for r in mine} == {
        ('minimum', 1.0, 2.0), ('maximum', 1.0, 2.0)}
    # Staff cannot export coordinator draft workspace quotas.
    assert h.client('staff').get(f"/api/workspaces/{w['id']}/quotas?format=csv").status_code == 403


def test_planner_totals_and_rule_chip_deduplication_in_client(client_modules):
    """Client planner_totals supports session_units (fixed + proportional + quotaMeasure) and planner_rules deduplicates exact/range chips."""
    script = (
        f"const t=await import({json.dumps((client_modules / 'planner_totals.js').as_uri())});"
        f"const g=await import({json.dumps((client_modules / 'generated.js').as_uri())});"
        "const duties=["
        "{shift:{id:'s1',start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z',assignment_type_id:'t1',cancelled:false,"
        "type_snapshot:{definition:{session_units:2,session_unit_basis:'fixed'}}},"
        "p:{start:'2026-10-05T08:00:00Z',end:'2026-10-05T12:00:00Z'}},"
        "{shift:{id:'s2',start:'2026-10-06T08:00:00Z',end:'2026-10-06T16:00:00Z',assignment_type_id:'t1',cancelled:false,"
        "type_snapshot:{definition:{session_units:2,session_unit_basis:'proportional'}}},"
        "p:{start:'2026-10-06T08:00:00Z',end:'2026-10-06T12:00:00Z'}},"
        "{shift:{id:'s3',start:'2026-10-07T08:00:00Z',end:'2026-10-07T12:00:00Z',assignment_type_id:'t1',cancelled:true,"
        "type_snapshot:{definition:{session_units:5}}},"
        "p:{start:'2026-10-07T08:00:00Z',end:'2026-10-07T12:00:00Z'}}];"
        "const q={person_id:'p1',metric:'session_units',comparison:'maximum',amount:4,actual:3,"
        "starts_on:'2026-10-05',ends_on:'2026-10-12',status:'met'};"
        "console.log(JSON.stringify({"
        "count:t.totalCount('session_units',duties,'UTC',g.TIMES_OF_DAY_DEFAULTS),"
        "measure:t.quotaMeasure(q),"
        "text:t.totalText('session_units',3,4)"
        "}));"
    )
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    got = json.loads(out.stdout)
    assert got == {'count': 3, 'measure': 'session_units', 'text': '3 / 4'}

    chip_script = (
        "globalThis.window={matchMedia:()=>({matches:false}),addEventListener(){},removeEventListener(){}};"
        "globalThis.matchMedia=window.matchMedia;"
        "globalThis.document={createElement:()=>({}),addEventListener(){},removeEventListener(){}};"
        "globalThis.location={hash:'',pathname:'/',search:''};globalThis.history={pushState(){},replaceState(){}};"
        f"const pr=await import({json.dumps((client_modules / 'planner_rules.js').as_uri())});"
        "const rows=["
        "{policy_id:'p-exact',policy_name:'Exact regular',starts_on:'2026-10-04',ends_on:'2026-11-01',metric:'duties',comparison:'minimum',amount:4,actual:3},"
        "{policy_id:'p-exact',policy_name:'Exact regular',starts_on:'2026-10-04',ends_on:'2026-11-01',metric:'duties',comparison:'maximum',amount:4,actual:3},"
        "{policy_id:'p-range',policy_name:'Range quota',starts_on:'2026-10-04',ends_on:'2026-11-01',metric:'duties',comparison:'minimum',amount:2,actual:3},"
        "{policy_id:'p-range',policy_name:'Range quota',starts_on:'2026-10-04',ends_on:'2026-11-01',metric:'duties',comparison:'maximum',amount:5,actual:3},"
        "{policy_id:'p-cap',policy_name:'Virtual cap',starts_on:'2026-10-04',ends_on:'2026-11-01',metric:'duties',comparison:'maximum',amount:4,actual:2}"
        "];"
        "console.log(JSON.stringify(pr.quotaFactChips(rows)));"
    )
    chip_out = subprocess.run(['node', '--input-type=module', '-e', chip_script], capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(chip_out.stdout) == [
        ['3/4', 'Exact regular'],
        ['3/2–5', 'Range quota'],
        ['2/4', 'Virtual cap'],
    ]


def test_catalogue_exposes_workload_proration_and_fixed_opt_out_settings():
    v2_workload = next(e for e in RULE_CATALOGUE_V2 if e['id'] == 'workload_limit')
    assert {'workload_mode', 'proration_bounds', 'rounding'} <= set(v2_workload['line_settings']['block_quota'])
    v2_fair = next(e for e in RULE_CATALOGUE_V2 if e['id'] == 'fair_share')
    assert 'exclude_fixed_schedule' in v2_fair['line_settings']['balance_goal']
    v1_quota = next(e for e in RULE_CATALOGUE if e['id'] == 'duties_per_period')
    assert {'workload_mode', 'proration_bounds', 'rounding'} <= set(v1_quota['line_settings']['block_quota'])

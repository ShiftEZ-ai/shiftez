"""Authoring, snapshot history and elapsed-time boundaries for mandatory duty runs."""
import random
from copy import deepcopy
from datetime import date, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.cp_sat import generate
from packages.domain.duty_runs import Duty, checks, evaluate_duty_run
from packages.domain.generation import generate as greedy_generate
from packages.domain.time import aware
from tests.test_conversion_safety_kinds import store_level
from tests.test_rule_catalogue_api import approve, line, propose

pytestmark = pytest.mark.invariant


@pytest.mark.parametrize('entry,kind,key,value,settings', [
    ('consecutive_duty_days', 'max_consecutive_duty_days', 'max', 2, {}),
    ('rest_after_duty_run', 'rest_after_duty_run', 'min', 12.5, {'run_days': 2}),
])
def test_catalogue_admits_only_mandatory_duty_runs(h, entry, kind, key, value, settings):
    settings = {kind: {'assignment_type_ids': [h.seed['type']], **settings}}
    mandatory = line(numbers={key: {'value': value, 'level': 'mandatory'}}, settings=settings)
    advisory = {**mandatory, 'numbers': {key: {'value': value, 'level': 'medium'}}}
    advisory_rule = {'kind': 'catalogue', 'catalogue_version': 2, 'id': entry, 'lines': [advisory]}
    with pytest.raises(ValidationError, match='Safety rules are always mandatory'):
        PolicyDefinition.model_validate({'rule': advisory_rule})
    missing = {**mandatory, 'settings': {kind: {}}}
    propose(h, entry, [missing], status=422, catalogue_version=2)
    foreign = {**mandatory, 'settings': {kind: {**settings[kind], 'assignment_type_ids': [str(uuid4())]}}}
    propose(h, entry, [foreign], status=404, catalogue_version=2)
    record = approve(h, propose(h, entry, [mandatory], catalogue_version=2)['record'])
    store_level(h, record, 0, key)
    data = h.snapshot(h.workspace())
    [effective] = [p['definition'] for p in active_rules(data) if p['id'] == record['id']]
    assert effective['severity'] == 'mandatory'
    assert effective['rule'] == {'kind': kind, **settings[kind], ('maximum' if key == 'max' else 'hours'): value}


def test_rest_rule_loads_published_context_beyond_the_default_snapshot_window(h):
    type_id = h.configure('assignment_types', {'name': 'Synthetic overnight duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']['id']
    h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [type_id], 'run_days': 31, 'hours': 168})
    prior = h.workspace(start='2026-10-04', end='2026-10-05')
    duty = h.shift(prior, typ=type_id)
    publication = h.publish(duty['workspace'])
    draft = h.workspace(start='2026-11-10', end='2026-11-11')
    data = h.snapshot(draft)
    assert any(row['workspace_id'] == publication['workspace']['id']
               and row['id'] not in data['focus_ids'] for row in data['shifts'])


def test_rest_uses_elapsed_time_across_dst_and_counts_external_work():
    person = 'person'
    a, b = aware('2027-03-13T20:00:00-05:00'), aware('2027-03-13T23:00:00-05:00')
    shift = {'id': 'night', 'assignment_type_id': 'night', 'service_ids': []}
    data = {'organisation': {'timezone': 'America/New_York', 'week_start': 0},
            'types': {'night': {'department_id': 'department'}},
            'availability': [{'person_id': person, 'kind': 'external_commitment',
                              'start': '2027-03-14T11:00:00-04:00', 'end': '2027-03-14T14:00:00-04:00'}]}
    policy = {'id': 'rest', 'status': 'active', 'name': 'Duty run rest', 'department_id': 'department',
              'definition': {'scope': {}, 'rule': {'kind': 'rest_after_duty_run', 'assignment_type_ids': ['night'],
                                                  'run_days': 1, 'hours': 12}}}
    findings = []

    def record(*row):
        findings.append(row)

    evaluate_duty_run(data, policy, person, [(shift, {}, a, b)], {'night'}, record)
    [violation] = findings
    assert violation[0] == 'REST_AFTER_DUTY_RUN' and violation[-1]['actual_hours'] == 11
    findings.clear()
    next_day = ({**shift, 'id': 'continuation'}, {},
                aware('2027-03-14T20:00:00-04:00'), aware('2027-03-15T08:00:00-04:00'))
    evaluate_duty_run(data, policy, person, [(shift, {}, a, b), next_day], {'night'}, record)
    assert not findings
    data['availability'][0]['start'] = '2027-03-14T12:00:00-04:00'
    evaluate_duty_run(data, policy, person, [(shift, {}, a, b)], {'night'}, record)
    assert not findings


def test_rest_continuation_on_a_staffed_open_duty_stays_feasible(h):
    from packages.domain.validation import evaluate
    from tests.scheduler_departments import apply

    first, second, _ = h.seed['people']
    night = h.configure('assignment_types', {'name': 'Synthetic open night duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1}]}})['record']['id']
    rest = h.policy({'kind': 'rest_after_duty_run', 'assignment_type_ids': [night], 'run_days': 1, 'hours': 12})
    one = ('2026-10-04T20:00:00+02:00', '2026-10-05T08:00:00+02:00')
    midday = ('2026-10-05T12:00:00+02:00', '2026-10-05T16:00:00+02:00')
    two = ('2026-10-05T20:00:00+02:00', '2026-10-06T08:00:00+02:00')

    def person(pid, times, fixed=True):
        return {'person_id': pid, 'start': times[0], 'end': times[1], 'fixed': fixed}

    w = h.shift(h.workspace(), *one, typ=night, people=[person(first, one)])['workspace']
    # The second night already has its one person; the first person's place there continues their run.
    w = h.shift(w, *two, typ=night, people=[person(second, two), person(first, two, fixed=False)])['workspace']
    w = h.shift(w, *midday, people=[person(first, midday)])['workspace']
    data = h.snapshot(w)
    data['policies'] = [p for p in data['policies'] if p['id'] == rest['id']]
    assert len(data['policies']) == 1
    assert evaluate(data)['valid'], evaluate(data)['findings']
    data['generation_options'] = {'mode': 'rebalance', 'shortlist_width': 0}

    # Mandatory rest needs the continuation, so the staffing limit must not remove it.
    result = generate(data, 5, deterministic=True)
    assert result['solver_status'] == 'OPTIMAL', result
    assert result['status'] == 'candidate_feasible', result
    staffed = {shift['start']: {p['person_id'] for p in shift['participants']} for shift in apply(data, result)['shifts']}
    assert first in next(people for start, people in staffed.items() if aware(start) == aware(two[0])), result


def _dated_run_lines(kind, typ, *, number, starts='2026-10-01', handover='2026-10-07', ends='2026-10-14', **settings):
    rule_kind = 'max_consecutive_duty_days' if kind == 'consecutive_duty_days' else kind
    body = {rule_kind: {'assignment_type_ids': [typ], **settings}}
    key = 'max' if kind == 'consecutive_duty_days' else 'min'
    first = line(numbers={key: {'value': number, 'level': 'mandatory'}}, settings=body,
                starts_on=starts, ends_on=handover)
    second = line(numbers={key: {'value': number, 'level': 'mandatory'}}, settings=body,
                  starts_on=handover, ends_on=ends)
    return [first, second]


def _handover_workspace(h, *, entry, lines, shifts):
    policy = approve(h, propose(h, entry, lines, catalogue_version=2)['record'])
    workspace = h.workspace('Dated duty-run handover')
    for start, end, people in shifts:
        workspace = h.shift(workspace, start=start, end=end, people=people)['workspace']
    data = h.snapshot(workspace)
    original = deepcopy(data)
    assert policy['id'] in {row['id'] for row in data['policies']}
    return workspace, data, original


def test_validator_counts_a_consecutive_run_across_dated_rule_lines(h):
    person = h.seed['people'][0]
    typ = h.seed['type']
    shifts = [(f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00',
               [{'person_id': person, 'start': f'2026-10-{day:02d}T08:00:00+02:00',
                 'end': f'2026-10-{day:02d}T12:00:00+02:00', 'fixed': True}]) for day in (5, 6, 7)]
    _, data, original = _handover_workspace(
        h, entry='consecutive_duty_days',
        lines=_dated_run_lines('consecutive_duty_days', typ, number=2), shifts=shifts)
    from packages.domain.validation import evaluate

    result = evaluate(data)
    findings = [f for f in result['findings'] if f['code'] == 'CONSECUTIVE_DUTY_DAYS']
    assert findings and findings[0]['severity'] == 'error'
    assert data == original


def test_cp_sat_rejects_a_three_day_run_split_at_a_dated_handover(h):
    person = h.seed['people'][0]
    typ = h.seed['type']
    shifts = [(f'2026-10-{day:02d}T08:00:00+02:00', f'2026-10-{day:02d}T12:00:00+02:00', [])
              for day in (5, 6, 7)]
    _, data, original = _handover_workspace(
        h, entry='consecutive_duty_days',
        lines=_dated_run_lines('consecutive_duty_days', typ, number=2), shifts=shifts)
    data['people'] = {person: data['people'][person]}
    result = generate(data, 5, feasibility_only=True, deterministic=True)
    assert (result['status'], result['solver_status']) == ('requirements_conflict', 'INFEASIBLE'), result
    assert data == original | {'people': {person: data['people'][person]}}


def test_bounded_greedy_keeps_a_rest_continuation_at_a_dated_handover(h):
    person = h.seed['people'][0]
    typ = h.seed['type']
    first = ('2026-10-06T20:00:00+02:00', '2026-10-07T08:00:00+02:00')
    second = ('2026-10-07T12:00:00+02:00', '2026-10-07T16:00:00+02:00')
    shifts = [(first[0], first[1], [{'person_id': person, 'start': first[0], 'end': first[1], 'fixed': True}]),
              (second[0], second[1], [{'person_id': person, 'start': second[0], 'end': second[1], 'fixed': True}])]
    _, data, original = _handover_workspace(
        h, entry='rest_after_duty_run',
        lines=_dated_run_lines('rest_after_duty_run', typ, number=12, run_days=1), shifts=shifts)
    result = greedy_generate(data, 5, deterministic=True)
    assert result['validation']['valid'], result
    assert not [f for f in result['validation']['findings'] if f['code'] == 'REST_AFTER_DUTY_RUN']
    assert data == original


def test_basic_and_cp_sat_report_the_same_final_handover_cap(h):
    person = h.seed['people'][0]
    typ = h.seed['type']
    shifts = []
    for day in range(5, 10):
        start = f'2026-10-{day:02d}T08:00:00+02:00'
        end = f'2026-10-{day:02d}T12:00:00+02:00'
        shifts.append((start, end, [{'person_id': person, 'start': start, 'end': end, 'fixed': True}]))
    _, data, original = _handover_workspace(
        h, entry='consecutive_duty_days',
        lines=[
            line(numbers={'max': {'value': 5, 'level': 'mandatory'}},
                 settings={'max_consecutive_duty_days': {'assignment_type_ids': [typ]}},
                 starts_on='2026-10-01', ends_on='2026-10-07'),
            line(numbers={'max': {'value': 4, 'level': 'mandatory'}},
                 settings={'max_consecutive_duty_days': {'assignment_type_ids': [typ]}},
                 starts_on='2026-10-07', ends_on='2026-10-14'),
        ],
        shifts=shifts)
    for engine in (greedy_generate, generate):
        result = engine(deepcopy(data), 5, deterministic=True)
        findings = [f for f in result['validation']['findings'] if f['code'] == 'CONSECUTIVE_DUTY_DAYS']
        assert len(findings) == 1, result
        assert findings[0]['detail']['maximum'] == 4
    assert data == original


@pytest.mark.parametrize('kind, settings, shifts, code', [
    ('max_consecutive_duty_days', {'maximum': 2},
     [('2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', 'type'),
      ('2026-10-07T08:00:00+02:00', '2026-10-07T12:00:00+02:00', 'type'),
      ('2026-10-08T08:00:00+02:00', '2026-10-08T12:00:00+02:00', 'type')],
     'CONSECUTIVE_DUTY_DAYS'),
    ('rest_after_duty_run', {'run_days': 1, 'hours': 12},
     [('2026-10-06T20:00:00+02:00', '2026-10-07T08:00:00+02:00', 'type'),
      ('2026-10-07T12:00:00+02:00', '2026-10-07T16:00:00+02:00', 'other')],
     'REST_AFTER_DUTY_RUN'),
])
def test_mandatory_duty_run_keeps_current_policy_across_next_day_split(kind, settings, shifts, code):
    person, department = 'person', 'department'
    rule = {'kind': kind, 'assignment_type_ids': ['type'], **settings}
    first = {'id': 'policy', 'name': 'Duty-run handover', '_catalogue_source_id': 'policy:1', 'status': 'active', 'active': True,
             'department_id': department, 'starts_on': '2026-10-01', 'ends_on': '2026-10-07',
             'template_line': {'id': 'line-1'}, 'definition': {'scope': {}, 'severity': 'mandatory', 'rule': rule}}
    second = {**first, 'starts_on': '2026-10-07', 'ends_on': '2026-10-14',
              'template_line': {'id': 'line-2'}}
    data = {'organisation': {'timezone': 'Europe/Athens'},
            'types': {'type': {'department_id': department}, 'other': {'department_id': department}},
            'policies': [first, second]}
    entries, focus = [], set()
    for index, (start, end, assignment_type_id) in enumerate(shifts):
        session_id = f'shift-{index}'
        shift = {'id': session_id, 'assignment_type_id': assignment_type_id}
        entries.append((shift, {}, aware(start), aware(end)))
        focus.add(session_id)
    findings = []
    current = second if kind == 'max_consecutive_duty_days' else first
    evaluate_duty_run(data, current, person, entries, focus, lambda *finding: findings.append(finding))
    assert [finding[0] for finding in findings] == [code]
    assert data == {'organisation': {'timezone': 'Europe/Athens'},
                    'types': {'type': {'department_id': department}, 'other': {'department_id': department}},
                    'policies': [first, second]}


def _direct_policy(*, starts_on, ends_on, maximum=None, hours=None, source='source', policy_id='policy', line_id=None,
                   kind='max_consecutive_duty_days'):
    rule = {'kind': kind, 'assignment_type_ids': ['type']}
    if maximum is not None:
        rule['maximum'] = maximum
    if hours is not None:
        rule.update(run_days=1, hours=hours)
    return {'id': policy_id, 'name': 'Synthetic dated duty-run rule', 'status': 'active', 'active': True,
            'department_id': 'department', 'starts_on': starts_on, 'ends_on': ends_on,
            **({'_catalogue_source_id': source} if source is not None else {}),
            'template_line': {'id': line_id or starts_on},
            'definition': {'scope': {}, 'severity': 'mandatory', 'rule': rule}}


def _direct_data(policies):
    return {'organisation': {'timezone': 'UTC'}, 'types': {'type': {'department_id': 'department'}},
            'policies': policies}


def _direct_duties(days, *, kind='type'):
    out = []
    for index, day in enumerate(days):
        start = f'{day.isoformat()}T08:00:00+00:00'
        end = f'{day.isoformat()}T12:00:00+00:00'
        out.append(Duty({'id': f'shift-{index}', 'assignment_type_id': kind}, aware(start), aware(end)))
    return out


def test_final_line_value_and_three_line_chain_are_used_once():
    policies = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-01-10', maximum=5, line_id='line-1'),
        _direct_policy(starts_on='2027-01-10', ends_on='2027-01-15', maximum=10, line_id='line-2'),
        _direct_policy(starts_on='2027-01-15', ends_on='2027-01-31', maximum=6, line_id='line-3'),
    ]
    data = _direct_data(policies)
    duties = _direct_duties([date(2027, 1, day) for day in range(9, 16)])
    assert list(checks(data, policies[0], 'person', duties)) == []
    assert list(checks(data, policies[1], 'person', duties)) == []
    breaches = list(checks(data, policies[2], 'person', duties))
    assert len(breaches) == 1
    assert len(breaches[0][0]) == 7


def test_five_to_four_crossing_boundary_reports_one_finding_with_four():
    policies = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-01-15', maximum=5, line_id='line-1'),
        _direct_policy(starts_on='2027-01-15', ends_on='2027-02-01', maximum=4, line_id='line-2'),
    ]
    data = _direct_data(policies)
    duties = _direct_duties([date(2027, 1, day) for day in range(13, 18)])
    findings = []
    for policy in policies:
        evaluate_duty_run(data, policy, 'person',
                          [(duty.shift, {}, duty.start, duty.end) for duty in duties],
                          {duty.session_id for duty in duties}, lambda *row: findings.append(row))
    assert len(findings) == 1
    assert findings[0][-1] == {'maximum': 4, 'actual_days': 5}


def test_five_to_six_six_days_in_february_and_five_in_january_are_allowed():
    february = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-02-01', maximum=5, line_id='line-1'),
        _direct_policy(starts_on='2027-02-01', ends_on='2027-03-01', maximum=6, line_id='line-2'),
    ]
    january = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-01-15', maximum=5, line_id='line-1'),
        _direct_policy(starts_on='2027-01-15', ends_on='2027-02-01', maximum=4, line_id='line-2'),
    ]
    feb_data, jan_data = _direct_data(february), _direct_data(january)
    feb_duties = _direct_duties([date(2027, 2, day) for day in range(1, 7)])
    jan_duties = _direct_duties([date(2027, 1, day) for day in range(5, 10)])
    assert not list(checks(feb_data, february[1], 'person', feb_duties))
    assert not list(checks(jan_data, january[0], 'person', jan_duties))


def test_rest_handover_uses_ten_hours_and_reports_once():
    policies = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-01-10', hours=12, kind='rest_after_duty_run', line_id='line-1'),
        _direct_policy(starts_on='2027-01-10', ends_on='2027-02-01', hours=10, kind='rest_after_duty_run', line_id='line-2'),
    ]
    data = _direct_data(policies)
    duty = Duty({'id': 'duty', 'assignment_type_id': 'type'}, aware('2027-01-10T20:00:00+00:00'),
                aware('2027-01-11T08:00:00+00:00'))
    work = Duty({'id': 'work', 'assignment_type_id': 'other'}, aware('2027-01-11T17:00:00+00:00'),
                aware('2027-01-11T18:00:00+00:00'))
    data['types']['other'] = {'department_id': 'department'}
    entries = [(row.shift, {}, row.start, row.end) for row in (duty, work)]
    findings = []
    for policy in policies:
        evaluate_duty_run(data, policy, 'person', entries, {'duty', 'work'}, lambda *row: findings.append(row))
    assert len(findings) == 1
    assert findings[0][-1] == {'run_days': 1, 'required_hours': 10, 'actual_hours': 9}


def test_missing_source_id_does_not_join_different_policy_ids():
    policies = [
        _direct_policy(starts_on='2027-01-01', ends_on='2027-01-05', maximum=5, source=None, policy_id='one'),
        _direct_policy(starts_on='2027-01-05', ends_on='2027-02-01', maximum=4, source=None, policy_id='two'),
    ]
    duties = _direct_duties([date(2027, 1, day) for day in range(3, 8)])
    assert not list(checks(_direct_data(policies), policies[1], 'person', duties))


def _oracle_cap_count(policies, duties):
    def source_matches(left, right):
        first, second = left.get('_catalogue_source_id'), right.get('_catalogue_source_id')
        return (first is not None and first == second) if first is not None or second is not None else left['id'] == right['id']

    def touching(left, right):
        return not ((left['ends_on'] and right['starts_on'] > left['ends_on'])
                    or (right['ends_on'] and left['starts_on'] > right['ends_on']))

    def applies(policy, day):
        return policy['status'] == 'active' and policy['starts_on'] <= day.isoformat() < policy['ends_on']

    total = 0
    for policy in policies:
        chain = [policy]
        while True:
            additions = [candidate for candidate in policies if candidate not in chain
                         and source_matches(policy, candidate)
                         and candidate['definition']['rule']['kind'] == policy['definition']['rule']['kind']
                         and candidate['definition']['rule']['assignment_type_ids'] == policy['definition']['rule']['assignment_type_ids']
                         and any(touching(candidate, current) for current in chain)]
            if not additions:
                break
            chain.extend(additions)
        selected = sorted({duty.start.date() for duty in duties
                           if any(applies(candidate, duty.start.date()) for candidate in chain)})
        width = policy['definition']['rule']['maximum'] + 1
        for end_index in range(width - 1, len(selected)):
            window = selected[end_index - width + 1:end_index + 1]
            if all(window[index] - window[index - 1] == timedelta(days=1) for index in range(1, len(window))) \
                    and any(applies(policy, duty.start.date()) for duty in duties if duty.start.date() == window[-1]):
                total += 1
    return total


def test_oracle_drawn_dated_lines_and_duties_have_350_cases_of_parity():
    rng = random.Random(5215)
    healthy = 0
    for case in range(350):
        policies = []
        cursor = date(2027, 1, 1)
        for line_index in range(rng.randint(1, 3)):
            start = cursor
            end = start + timedelta(days=rng.randint(2, 5))
            source = 'shared' if rng.random() < 0.8 else None
            policy_id = 'policy' if source is not None or rng.random() < 0.5 else f'policy-{line_index}'
            policies.append(_direct_policy(starts_on=start.isoformat(), ends_on=end.isoformat(),
                                           maximum=rng.randint(1, 6), source=source, policy_id=policy_id,
                                           line_id=f'line-{line_index}'))
            cursor = end + timedelta(days=rng.choice((0, 0, 1)))
        days = [date(2027, 1, 1) + timedelta(days=offset) for offset in range(14)
                if rng.random() < 0.72]
        duties = _direct_duties(days)
        expected = _oracle_cap_count(policies, duties)
        actual = sum(len(list(checks(_direct_data(policies), policy, 'person', duties))) for policy in policies)
        assert actual == expected, (case, expected, actual, [p['definition']['rule']['maximum'] for p in policies], days)
        if expected == 0:
            healthy += 1
    assert healthy >= 50

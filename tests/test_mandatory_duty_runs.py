"""Authoring, snapshot history and elapsed-time boundaries for mandatory duty runs."""
from uuid import uuid4

import pytest
from pydantic import ValidationError

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import active_rules
from packages.domain.duty_runs import evaluate_duty_run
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
    from packages.domain.cp_sat import generate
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


@pytest.mark.parametrize('starts_on,ends_on,expected_code', [
    pytest.param('2026-12-01', None, 'CONSECUTIVE_DUTY_DAYS', id='starts-mid-run'),
    pytest.param('2026-11-01', '2026-12-01', 'CONSECUTIVE_DUTY_DAYS', id='ends-mid-run'),
    pytest.param('2026-12-02', None, None, id='entirely-before-effective'),
    pytest.param('2026-11-01', '2026-11-29', None, id='entirely-after-effective'),
])
def test_consecutive_duty_days_preserves_qualifying_history_across_effective_dates(starts_on, ends_on, expected_code):
    person = 'person'
    data = {'organisation': {'timezone': 'UTC', 'week_start': 0},
            'types': {'night': {'department_id': 'department'}},
            'availability': []}
    policy = {'id': 'cap', 'status': 'active', 'name': 'Max nights', 'department_id': 'department',
              'starts_on': starts_on, 'ends_on': ends_on,
              'definition': {'scope': {}, 'rule': {'kind': 'max_consecutive_duty_days',
                                                   'assignment_type_ids': ['night'], 'maximum': 2}}}
    entries = [
        ({'id': f's{i}', 'assignment_type_id': 'night', 'service_ids': []}, {},
         aware(f'{day}T08:00:00+00:00'), aware(f'{day}T16:00:00+00:00'))
        for i, day in enumerate(('2026-11-29', '2026-11-30', '2026-12-01'))
    ]
    findings = []
    evaluate_duty_run(data, policy, person, entries, {'s0', 's1', 's2'}, lambda *row: findings.append(row))
    if expected_code is None:
        assert not findings
    else:
        [violation] = findings
        assert violation[0] == expected_code
        assert violation[-1] == {'maximum': 2, 'actual_days': 3}


@pytest.mark.parametrize('starts_on,ends_on,expected', [
    pytest.param('2026-12-01', None, True, id='starts-mid-run'),
    pytest.param('2026-12-02', None, True, id='starts-on-following-work'),
    pytest.param('2026-11-01', '2026-12-01', True, id='ends-before-last-run-day'),
    pytest.param('2026-12-03', None, False, id='entirely-before-effective'),
])
def test_rest_after_duty_run_preserves_qualifying_history_across_effective_dates(starts_on, ends_on, expected):
    person = 'person'
    data = {'organisation': {'timezone': 'UTC', 'week_start': 0},
            'types': {'night': {'department_id': 'department'}, 'day': {'department_id': 'department'}},
            'availability': []}
    policy = {'id': 'rest', 'status': 'active', 'name': 'Rest after run', 'department_id': 'department',
              'starts_on': starts_on, 'ends_on': ends_on,
              'definition': {'scope': {}, 'rule': {'kind': 'rest_after_duty_run',
                                                   'assignment_type_ids': ['night'], 'run_days': 2, 'hours': 24}}}
    entries = [
        ({'id': 'r1', 'assignment_type_id': 'night', 'service_ids': []}, {},
         aware('2026-11-30T08:00:00+00:00'), aware('2026-11-30T20:00:00+00:00')),
        ({'id': 'r2', 'assignment_type_id': 'night', 'service_ids': []}, {},
         aware('2026-12-01T08:00:00+00:00'), aware('2026-12-01T20:00:00+00:00')),
        ({'id': 'work', 'assignment_type_id': 'day', 'service_ids': []}, {},
         aware('2026-12-02T08:00:00+00:00'), aware('2026-12-02T12:00:00+00:00')),
    ]
    findings = []
    evaluate_duty_run(data, policy, person, entries, {'r2', 'work'}, lambda *row: findings.append(row))
    if not expected:
        assert not findings
    else:
        [violation] = findings
        assert violation[0] == 'REST_AFTER_DUTY_RUN'
        assert violation[-1] == {'run_days': 2, 'required_hours': 24, 'actual_hours': 12.0}


def test_cp_sat_enforces_duty_run_cap_when_effective_date_starts_mid_run():
    from packages.domain.cp_sat import generate
    from packages.domain.validation import evaluate
    from tests.rota_strategies import participant, policy as make_policy, snapshot, uid

    data = snapshot({'zone': 'Etc/UTC', 'first': '2026-12-01', 'people': 1, 'duties': [[0, 'day']],
                     'rules': [], 'leave': [], 'cover': {'day': [1, 1]}, 'placed': []})
    person = next(iter(data['people']))
    night_type = data['shifts'][0]['assignment_type_id']
    focal = data['shifts'][0]
    focal.update(start='2026-12-01T08:00:00+00:00', end='2026-12-01T16:00:00+00:00', participants=[])
    history = []
    for day in ('2026-11-29', '2026-11-30'):
        prior = {**focal, 'id': uid(f'prior-{day}'), 'workspace_id': uid('prior-ws'),
                 'start': f'{day}T08:00:00+00:00', 'end': f'{day}T16:00:00+00:00'}
        prior['participants'] = [participant(prior['id'], person, prior['start'], prior['end'])]
        history.append(prior)
    data['shifts'] = [*history, focal]
    data['focus_ids'] = [focal['id']]
    cap = make_policy('Max nights', {'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [night_type], 'maximum': 2})
    cap['starts_on'] = '2026-12-01'
    data['policies'] = [cap]
    data['generation_options'] = {'mode': 'rebalance', 'shortlist_width': 0}

    # Assigning the third consecutive day must fail both CP-SAT and validation.
    solved = generate(data, 5, workers=1, deterministic=True, feasibility_only=True)
    assert solved['solver_status'] == 'INFEASIBLE', solved
    focal['participants'] = [participant(focal['id'], person, focal['start'], focal['end'])]
    assert [f['code'] for f in evaluate(data)['findings'] if f['code'] == 'CONSECUTIVE_DUTY_DAYS'] == ['CONSECUTIVE_DUTY_DAYS']


def test_dated_duty_run_reuses_single_counted_policy_entry_across_people():
    cache = {}
    data = {'organisation': {'timezone': 'UTC', 'week_start': 0},
            'types': {'night': {'department_id': 'department'}},
            'availability': [],
            '_policy_applies_cache': cache}
    policy = {'id': 'cap', 'status': 'active', 'name': 'Max nights', 'department_id': 'department',
              'starts_on': '2026-12-01', 'ends_on': None,
              'definition': {'scope': {}, 'rule': {'kind': 'max_consecutive_duty_days',
                                                   'assignment_type_ids': ['night'], 'maximum': 2}}}
    entries = [
        ({'id': f's{i}', 'assignment_type_id': 'night', 'service_ids': []}, {},
         aware(f'{day}T08:00:00+00:00'), aware(f'{day}T16:00:00+00:00'))
        for i, day in enumerate(('2026-11-29', '2026-11-30', '2026-12-01'))
    ]
    for pid in ('p1', 'p2', 'p3', 'p4'):
        evaluate_duty_run(data, policy, pid, entries, {'s0', 's1', 's2'}, lambda *row: None)
    int_keys = [key for key in cache if isinstance(key, int)]
    # One identity entry for the original policy and one shared entry for its date-unbounded view.
    assert len(int_keys) == 2
    assert ('duty_run_counted', id(policy)) in cache

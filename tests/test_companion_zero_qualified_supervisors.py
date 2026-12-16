"""Per-supervisor Companion cover when none of the triggered people is a qualified supervisor (issue 2197).

These tests record today's behaviour against a qualified control and the missing supervision setup finding of PR 3089,
in the validator, both schedulers and the saved rule, with synthetic data only. They change no semantics.
"""
import copy
import uuid

import pytest

from packages.domain.cp_sat import generate as solve
from packages.domain.generation import _generate as basic_generate
from packages.domain.time import aware
from packages.domain.validation import evaluate, staffing_counts
from tests.scheduler_departments import apply

START, END = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
TRIGGER = {'conditions': [{'field': 'tags', 'values': ['paired-cover']}]}
RULE = {'kind': 'minimum_cover', 'minimum': 1, 'companion_count': 'supervisor', 'when_conditions': TRIGGER}


def companion_rota(h, *, supervision=True):
    """One fixed duty with a supervisor-participation person and a staff person; neither is tagged yet."""
    supervisor, other = h.seed['people'][:2]
    definition = {'supervision': {'trainee_category_ids': [h.seed['trainee_category']],
                                  'capability_id': h.seed['supervisor_capability'],
                                  'trainees_per_supervisor': 2, 'require_pairing': False}} if supervision else {}
    typ = h.configure('assignment_types', {'name': 'Companion duty ' + str(uuid.uuid4())[:8], 'starts_on': '2020-01-01',
                                           'definition': definition})['record']
    people = [{'person_id': supervisor, 'start': START, 'end': END, 'participation': 'supervisor', 'fixed': True},
              {'person_id': other, 'start': START, 'end': END, 'participation': 'staff', 'fixed': True}]
    rota = h.shift(h.workspace(), typ=typ['id'], people=people)['workspace']
    policy = h.policy(RULE)
    data = h.snapshot(rota)
    return data, policy['id'], supervisor, other


def tagged(data, *people):
    draft = copy.deepcopy(data)
    for pid in draft['people']:
        draft['people'][pid]['tags'] = ['paired-cover'] if pid in people else []
    return draft


def without_grant(data, pid, capability):
    draft = copy.deepcopy(data)
    draft['grants'] = [g for g in draft['grants'] if not (g['person_id'] == pid and g['capability_id'] == capability)]
    return draft


def gaps(data, rule_id):
    return [f for f in evaluate(data)['findings'] if f['code'] == 'SCOPED_COVERAGE_GAP' and f.get('rule_id') == rule_id]


def rule_findings(data, rule_id):
    return [f for f in evaluate(data)['findings'] if f.get('rule_id') == rule_id]


def counts(data, rule_id):
    [duty] = data['shifts']
    policy = next(p for p in data['policies'] if p['id'] == rule_id)
    return staffing_counts(data, policy, duty, aware(duty['start']), aware(duty['end']))


def test_qualified_triggered_supervisor_without_a_trainee_is_a_mandatory_gap(h):
    data, rid, supervisor, _ = companion_rota(h)
    control = tagged(data, supervisor)
    assert counts(control, rid) == [{'required': 1, 'available': 0, 'supervisor_shortfalls': {supervisor: 1}}]
    [gap] = gaps(control, rid)
    assert gap['severity'] == 'error' and 'Set up supervision' not in gap['message']
    assert not evaluate(control)['valid']
    # Untagged, the rule has no trigger on this duty and stays out of the way.
    assert counts(data, rid) == [] and not rule_findings(data, rid)


def test_staff_participation_with_the_capability_still_triggers_as_a_qualified_supervisor(h):
    # With supervision set up, qualification reads the grant, not how the person takes part.
    data, rid, _, other = companion_rota(h)
    staff = tagged(data, other)
    assert counts(staff, rid) == [{'required': 1, 'available': 0, 'supervisor_shortfalls': {other: 1}}]
    assert [g['severity'] for g in gaps(staff, rid)] == ['error']


def test_triggered_people_without_supervisor_qualification_make_the_rule_silent(h):
    data, rid, supervisor, other = companion_rota(h)
    capability = h.seed['supervisor_capability']
    no_grant = without_grant(tagged(data, supervisor), supervisor, capability)
    trainee_rank = tagged(data, supervisor)
    trainee_rank['memberships'].append({**next(r for r in trainee_rank['memberships'] if r['person_id'] == supervisor),
                                        'id': str(uuid.uuid4()), 'category_id': h.seed['trainee_category']})
    as_trainee = tagged(data, other)
    next(p for p in as_trainee['shifts'][0]['participants'] if p['person_id'] == other)['participation'] = 'trainee'
    both_unqualified = without_grant(without_grant(tagged(data, supervisor, other), supervisor, capability), other, capability)
    for name, draft in (('no_grant', no_grant), ('trainee_rank', trainee_rank), ('as_trainee', as_trainee),
                        ('both_unqualified', both_unqualified)):
        # The trigger matches someone on duty, but nobody it matches can supervise: no observation, finding or cause.
        assert counts(draft, rid) == [], name
        assert not rule_findings(draft, rid), name
        assert evaluate(draft)['valid'], (name, evaluate(draft)['findings'])


def test_missing_supervision_setup_is_reported_only_for_supervisor_participation(h):
    data, rid, supervisor, other = companion_rota(h, supervision=False)
    named = tagged(data, supervisor)
    [gap] = gaps(named, rid)
    assert gap['severity'] == 'error' and 'Set up supervision' in gap['message']
    assert gap['detail']['supervisor_shortfalls'] == {supervisor: 1}
    # PR 3089 covers a triggered supervisor-participation person; a triggered staff person on the same duty says nothing.
    staff = tagged(data, other)
    assert counts(staff, rid) == [] and not rule_findings(staff, rid)
    assert evaluate(staff)['valid'], evaluate(staff)['findings']


@pytest.mark.parametrize('case, expected', [
    ('qualified', 'requirements_conflict'),
    ('unqualified', 'candidate_feasible'),
    ('setup_supervisor', 'requirements_conflict'),
    ('setup_staff', 'candidate_feasible'),
])
def test_cp_sat_follows_the_validator(h, case, expected):
    data, rid, supervisor, other = companion_rota(h, supervision=not case.startswith('setup'))
    draft = {
        'qualified': lambda: tagged(data, supervisor),
        'unqualified': lambda: without_grant(tagged(data, supervisor), supervisor, h.seed['supervisor_capability']),
        'setup_supervisor': lambda: tagged(data, supervisor),
        'setup_staff': lambda: tagged(data, other),
    }[case]()
    result = solve(draft, 5, workers=1, feasibility_only=True)
    assert result['status'] == expected, (result['status'], result.get('solver_status'))
    if expected == 'candidate_feasible':
        assert evaluate(apply(draft, result))['valid']
        assert not rule_findings(apply(draft, result), rid)


@pytest.mark.parametrize('case, gap', [('qualified', True), ('unqualified', False)])
def test_basic_scheduler_follows_the_validator(h, case, gap):
    data, rid, supervisor, _ = companion_rota(h)
    draft = tagged(data, supervisor)
    if case == 'unqualified':
        draft = without_grant(draft, supervisor, h.seed['supervisor_capability'])
    result = basic_generate(draft, 5)
    assert bool(gaps(apply(draft, result), rid)) is gap, result['status']


def test_a_saved_rule_whose_trigger_matches_no_qualified_supervisor_is_accepted_without_a_warning(h):
    # Today nothing at authoring time looks at who the trigger reaches: the check and the proposal take it as given.
    trigger = {'conditions': [{'field': 'tags', 'values': ['nobody-has-this-tag']}]}
    body = {'settings':{'minimum_cover': {'companion_count': 'supervisor'}},
            'lines': [{'id': str(uuid.uuid4()), 'numbers': {'min': {'value': 1}},
                       'settings': {'minimum_cover': {'when_conditions': trigger}}}]}
    found = h.client('coordinator').post('/api/rules/catalogue/companion_cover/check', json=body).json()
    assert not found['issues'] and not found['warnings'], found
    record = h.command('coordinator', 'rule.propose', {'catalogue_id': 'companion_cover', 'expected_policy_id': None,
                                                       'expected_revision': None, 'acknowledged_overlaps': [],
                                                       'reason': 'Synthetic companion check', **body})['record']
    assert record['status'] == 'proposed'

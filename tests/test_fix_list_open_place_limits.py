"""Open places in the Fix list name mandatory limits when they stop every eligible person (#5276)."""
import copy
import json
import uuid
from unittest.mock import Mock

import pytest

from packages.contracts.schemas import FindingCause, PolicyDefinition, TypeDefinition
from packages.domain import candidate_evidence, finding_causes
from packages.domain.rota_summary import rota_summary, with_fix_list_context
from packages.domain.validation import evaluate, finding_observations


def _uid(name: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f'fix-list-open-place-limits:{name}'))


def _snapshot(people_names=('Clinician A',), *, shifts=(), policies=(), scheduling_facts=(),
              availability=(), extra_services=(), extra_departments=()):
    dept = _uid('dept-main')
    rank = _uid('rank-main')
    room_type = _uid('room-type-main')
    room = _uid('room-main')
    service = _uid('service-sat-clinic')
    duty_type = _uid('type-sat-clinic')
    workspace_id = _uid('workspace-main')

    people = {}
    memberships = []
    eligibilities = []
    for idx, name in enumerate(people_names):
        pid = _uid(f'person-{idx}')
        people[pid] = {'id': pid, 'display_name': name, 'active': True, 'tags': []}
        memberships.append({
            'id': _uid(f'membership-{idx}'), 'person_id': pid, 'department_id': dept,
            'category_id': rank, 'starts_on': '2020-01-01', 'ends_on': None,
        })
        eligibilities.append({
            'id': _uid(f'elig-{idx}-{service}'), 'person_id': pid, 'service_id': service,
            'starts_on': '2020-01-01', 'ends_on': None, 'active': True,
        })
        for extra_service_id, _ in extra_services:
            eligibilities.append({
                'id': _uid(f'elig-{idx}-{extra_service_id}'), 'person_id': pid, 'service_id': extra_service_id,
                'starts_on': '2020-01-01', 'ends_on': None, 'active': True,
            })

    definition = TypeDefinition(requirements=[{'minimum': 1, 'maximum': 3}]).model_dump(mode='json')
    type_row = {
        'id': duty_type, 'department_id': dept, 'name': 'Saturday clinic', 'active': True,
        'starts_on': '2020-01-01', 'revision': 1, 'definition': definition,
    }
    services = {
        service: {'id': service, 'name': 'Saturday clinic', 'active': True, 'mode': 'physical'},
        **{sid: {'id': sid, 'name': sname, 'active': True, 'mode': 'physical'} for sid, sname in extra_services},
    }
    types = {duty_type: type_row}
    for other_dept, other_type, other_service in extra_departments:
        services[other_service] = {'id': other_service, 'name': 'Other dept clinic', 'active': True, 'mode': 'physical'}
        types[other_type] = {
            'id': other_type, 'department_id': other_dept, 'name': 'Other dept duty', 'active': True,
            'starts_on': '2020-01-01', 'revision': 1,
            'definition': TypeDefinition(requirements=[{'minimum': 0, 'maximum': 3}]).model_dump(mode='json'),
        }

    built_shifts = []
    focus_ids = []
    for row in shifts:
        shift_type = types[row.get('assignment_type_id', duty_type)]
        sid = row['id']
        shift = {
            'id': sid,
            'workspace_id': row.get('workspace_id', workspace_id),
            'assignment_type_id': shift_type['id'],
            'type_revision': shift_type['revision'],
            'type_snapshot': copy.deepcopy(shift_type),
            'location_id': room,
            'service_ids': row.get('service_ids', [service]),
            'start': row['start'],
            'end': row['end'],
            'locked': row.get('locked', False),
            'cancelled': False,
            'attributes': {},
            'participants': [
                {
                    'id': _uid(f'assign-{sid}-{pid}'),
                    'shift_id': sid,
                    'person_id': pid,
                    'start': row['start'],
                    'end': row['end'],
                    'participation': 'staff',
                    'overtime': False,
                    'team_lead': False,
                }
                for pid in row.get('people', ())
            ],
        }
        built_shifts.append(shift)
        if row.get('in_focus', True):
            focus_ids.append(sid)

    return {
        'organisation': {'id': _uid('org'), 'timezone': 'Etc/GMT-2', 'week_start': 6},
        'department': {'id': dept, 'weekend_days': [5, 6]},
        'workspace': {
            'id': workspace_id, 'department_id': dept, 'status': 'draft',
            'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
            'content_revision': 1, 'rule_adjustments': [], 'target_overrides': [],
        },
        'people': people,
        'categories': {rank: {'id': rank, 'name': 'Consultant', 'active': True, 'starts_on': '2020-01-01'}},
        'services': services,
        'locations': {room: {'id': room, 'name': 'Main room', 'parent_id': None,
                             'location_type_id': room_type, 'capacity': 100}},
        'location_types': {room_type: {'id': room_type, 'name': 'Clinic room', 'active': True}},
        'closures': [],
        'types': types,
        'capabilities': {},
        'programmes': {},
        'rotation_types': {},
        'cohorts': {},
        'memberships': memberships,
        'eligibilities': eligibilities,
        'grants': [],
        'availability': list(availability),
        'rotations': [],
        'programme_memberships': [],
        'mentorships': [],
        'exceptions': [],
        'policies': list(policies),
        'scheduling_facts': list(scheduling_facts),
        'shifts': built_shifts,
        'focus_ids': focus_ids,
        'quota_context': {'complete': True, 'start': '2026-10-01T00:00:00+02:00',
                          'end': '2026-11-01T00:00:00+02:00', 'publications': []},
    }


def _policy(name, rule, *, scope=None, severity='mandatory', dept=None, policy_id=None):
    return {
        'id': policy_id or _uid(f'policy-{name}'),
        'name': name,
        'kind': rule['kind'],
        'department_id': dept or _uid('dept-main'),
        'status': 'active',
        'active': True,
        'revision': 1,
        'starts_on': '2020-01-01',
        'ends_on': None,
        'definition': PolicyDefinition.model_validate({
            'rule': rule, 'scope': scope or {}, 'severity': severity,
        }).model_dump(mode='json'),
    }


def _weekends_policy(name='Weekends', amount=1, *, scope=None):
    return _policy(
        name,
        {
            'kind': 'block_quota',
            'starts_on': '2026-10-01',
            'ends_on': '2026-11-01',
            'metric': 'weekends',
            'comparison': 'maximum',
            'amount': amount,
            'weekend_start': 5,
            'weekend_days': 2,
        },
        scope=scope,
    )


def _open_place_reason(data, open_shift_id):
    before = copy.deepcopy(data)
    check = with_fix_list_context(evaluate(data), data)
    assert data == before, 'evaluate/fix_list_context must not mutate caller snapshot'
    summary = rota_summary(check, data['shifts'])
    gap = next(f for f in finding_observations(check)
               if f['code'] == 'COVERAGE_GAP' and f['shift_id'] == open_shift_id)
    FindingCause.model_validate(gap['cause'])
    evidence = next(
        ev
        for cause in summary['fix_list']['causes']
        for ev in cause['evidence']
        if ev['code'] == 'COVERAGE_GAP' and ev['shift_id'] == open_shift_id
    )
    return check, gap, evidence['reason']


def test_smallest_case_one_eligible_stopped_by_weekends_limit():
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat3')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            # Two locked duties on two weekends already take p0 over "at most 1 weekend".
            {'id': _uid('shift-wk1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0], 'locked': True},
            # Third Saturday clinic is open.
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[_weekends_policy('Weekends', amount=1)],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Weekends', 'rule_id': _uid('policy-Weekends'), 'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Weekends". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_several_people_and_limits_grouped_in_deterministic_order():
    p0, p1, p2, p3 = (_uid(f'person-{i}') for i in range(4))
    open_sid = _uid('shift-open-sat3')
    data = _snapshot(
        ('Clinician A', 'Clinician B', 'Clinician C', 'Clinician D'),
        shifts=[
            # Three people already at "Weekends" (at most 1 weekend) via locked duties on weekends 1 & 2.
            {'id': _uid('shift-wk1-a'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0, p1, p2], 'locked': True},
            {'id': _uid('shift-wk2-a'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0, p1, p2], 'locked': True},
            # Fourth person worked Friday night ending 2h before Saturday clinic -> stopped by "Rest between duties".
            {'id': _uid('shift-fri-night'), 'start': '2026-10-16T22:00:00+02:00', 'end': '2026-10-17T06:00:00+02:00',
             'people': [p3], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _weekends_policy('Weekends', amount=1),
            _policy('Rest between duties', {'kind': 'min_rest', 'hours': 11}),
        ],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert reason == (
        '4 eligible, all at a limit: 3 at "Weekends", 1 at "Rest between duties". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_mixed_case_at_least_one_free_keeps_existing_sentence():
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat3')
    data = _snapshot(
        ('Clinician A', 'Clinician B'),
        shifts=[
            {'id': _uid('shift-wk1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[_weekends_policy('Weekends', amount=1)],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert 'limit_blocks' not in gap['cause']
    assert reason == '2 eligible: eligible people can cover Saturday clinic; plan their duties.'


def test_already_worked_weekend_stays_free_matching_person_list():
    """#5125 parity: a duty on an already-worked weekend does not increase the weekend count."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat2')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            # Locked duties on Sat Oct 3 (weekend 1) and Sun Oct 11 (weekend 2): 2 of 1 weekends.
            {'id': _uid('shift-wk1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2-sun'), 'start': '2026-10-11T08:00:00+02:00', 'end': '2026-10-11T12:00:00+02:00',
             'people': [p0], 'locked': True},
            # Open Saturday clinic is on Sat Oct 10 (SAME weekend 2 -> weekend count stays 2 of 1).
            {'id': open_sid, 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': []},
        ],
        policies=[_weekends_policy('Weekends', amount=1)],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert 'limit_blocks' not in gap['cause']
    assert reason == '1 eligible: eligible people can cover Saturday clinic; plan their duties.'


def test_personal_record_limit_counted_without_leaking_private_content():
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat3')
    secret_note = 'Confidential health adjustment: max 1 weekend for Dr Example'
    fact_id = _uid('personal-fact-weekends')
    personal_fact = {
        'id': fact_id,
        'revision': 1,
        'department_id': _uid('dept-main'),
        'kind': 'workload',
        'person_id': p0,
        'name': secret_note,
        'note': secret_note,
        'status': 'active',
        'on': True,
        'starts_on': '2026-10-01',
        'ends_on': '2026-11-01',
        'data': {
            'catalogue_id': 'workload_limit',
            'catalogue_version': 2,
            'line': {
                'id': _uid('personal-fact-line'),
                'measure': 'weekends',
                'period': {'kind': 'block'},
                'starts_on': '2026-10-01',
                'ends_on': '2026-11-01',
                'numbers': {'max': {'value': 1, 'level': 'mandatory'}},
                'settings': {'block_quota': {'metric': 'weekends', 'weekend_start': 5, 'weekend_days': 2,
                                             'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}},
            },
        },
    }
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-wk1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        scheduling_facts=[personal_fact],
    )
    check, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': None, 'rule_id': None, 'personal': True, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at a personal limit. '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )
    serialized_blocks = json.dumps(gap['cause']['limit_blocks'])
    assert secret_note not in serialized_blocks
    assert secret_note not in reason
    assert fact_id not in serialized_blocks
    assert p0 not in serialized_blocks


def test_cross_department_limit_does_not_leak_other_department_rule_name():
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat')
    other_dept = _uid('dept-other')
    other_type = _uid('type-other')
    other_service = _uid('service-other')
    secret_other_rule = 'Dept B Private ICU Rest Rule'
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-other-dept'), 'workspace_id': _uid('workspace-other'),
             'assignment_type_id': other_type, 'service_ids': [other_service],
             'start': '2026-10-16T22:00:00+02:00', 'end': '2026-10-17T06:00:00+02:00',
             'people': [p0], 'in_focus': False},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _policy(secret_other_rule, {'kind': 'min_rest', 'hours': 11}, dept=other_dept),
        ],
        extra_departments=[(other_dept, other_type, other_service)],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert secret_other_rule not in reason
    assert secret_other_rule not in json.dumps(gap['cause'])
    assert reason == (
        '1 eligible, all at a limit: 1 at "Rest rule of another department". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_full_rota_with_zero_open_places_runs_zero_candidate_limit_checks(monkeypatch):
    p0, p1 = _uid('person-0'), _uid('person-1')
    data = _snapshot(
        ('Clinician A', 'Clinician B'),
        shifts=[
            {'id': _uid('shift-1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0]},
            {'id': _uid('shift-2'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p1]},
        ],
        policies=[
            _weekends_policy('Weekends', amount=1),
            _policy('Rest between duties', {'kind': 'min_rest', 'hours': 11}),
        ],
    )
    coverage_calls = 0
    candidate_diff_calls = 0
    real_coverage = finding_causes.FindingCauses.coverage
    real_diff = candidate_evidence.new_candidate_findings

    def counted_coverage(*args, **kwargs):
        nonlocal coverage_calls
        coverage_calls += 1
        return real_coverage(*args, **kwargs)

    def counted_diff(*args, **kwargs):
        nonlocal candidate_diff_calls
        candidate_diff_calls += 1
        return real_diff(*args, **kwargs)

    monkeypatch.setattr(finding_causes.FindingCauses, 'coverage', counted_coverage)
    monkeypatch.setattr(candidate_evidence, 'new_candidate_findings', counted_diff)
    check = evaluate(data)
    assert check['valid']
    assert coverage_calls == 0
    assert candidate_diff_calls == 0


def test_open_place_short_circuits_on_first_free_eligible_person(monkeypatch):
    people = [_uid(f'person-{i}') for i in range(6)]
    busy = people[:5]
    open_sid = _uid('shift-open-sat3')
    # Add a complex blocking rule (run_length) so the trial path runs and we can count exact trials.
    data = _snapshot(
        tuple(f'Clinician {i}' for i in range(6)),
        shifts=[
            {'id': _uid('shift-wk1'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': busy[:3], 'locked': True},
            {'id': _uid('shift-wk2'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': busy[:3], 'locked': True},
            {'id': _uid('shift-wk1-b'), 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
             'people': busy[3:], 'locked': True},
            {'id': _uid('shift-wk2-b'), 'start': '2026-10-11T08:00:00+02:00', 'end': '2026-10-11T12:00:00+02:00',
             'people': busy[3:], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _weekends_policy('Weekends', amount=1),
            _policy('Duty run cap', {'kind': 'max_consecutive_duty_days', 'maximum': 10,
                                     'assignment_type_ids': [_uid('type-sat-clinic')]}),
        ],
    )
    trials = 0
    real_diff = candidate_evidence.new_candidate_findings

    def counted_diff(*args, **kwargs):
        nonlocal trials
        trials += 1
        return real_diff(*args, **kwargs)

    monkeypatch.setattr(candidate_evidence, 'new_candidate_findings', counted_diff)
    _, gap, reason = _open_place_reason(data, open_sid)
    assert 'limit_blocks' not in gap['cause']
    assert reason == '6 eligible: eligible people can cover Saturday clinic; plan their duties.'
    # Person 5 has 0 duties and is tried first, short-circuiting after 1 trial instead of testing all 6 people.
    assert trials == 1


def _alternating_open_places():
    people = [_uid('person-0'), _uid('person-1')]
    main, other = _uid('service-sat-clinic'), _uid('other')
    return _snapshot(
        ('A', 'B'), extra_services=[(other, 'Other')],
        shifts=[{'id': _uid(f's{i}'), 'start': f'2026-10-1{i}T08:00:00+02:00',
                 'end': f'2026-10-1{i}T12:00:00+02:00', 'service_ids': [service]}
                for i, service in enumerate((main, other, main))],
        policies=[
            _policy('Capacity', {'kind': 'maximum_participants', 'maximum': 0},
                    scope={'service_ids': [main], 'location_id': _uid('room-main'), 'person_ids': people}),
            _policy('Restriction', {'kind': 'restriction', 'weekdays': [0]},
                    scope={'service_ids': [other], 'person_ids': people[:1]}),
            _policy('Duty cap', {'kind': 'max_consecutive_duty_days', 'maximum': 10,
                                 'assignment_type_ids': [_uid('type-sat-clinic')]}),
        ],
    )


@pytest.mark.parametrize('orders', [False, True])
def test_open_place_trials_prepare_policies_once_without_reusing_results(monkeypatch, orders):
    from packages.contracts.schemas import RANKED_TURNS
    from packages.domain import ranked_turns, validation, weekly_rounds

    data = _alternating_open_places()
    if orders:
        weekly = PolicyDefinition.model_validate({'rule': {
            'kind': 'allocation_preference', 'priority': 1, 'session_priority': 1, 'strict_weekly_group': 1,
        }}, context={'resolved_catalogue_line': True})
        data['policies'].append(dict(data['policies'][0], id=_uid('weekly'), name='Weekly',
                                     kind=weekly.rule.kind, definition=weekly.model_dump(mode='json')))
        data['policies'].append(_policy('Ranked', {
            'kind': 'balance_goal', 'metric': 'duties', 'aim': RANKED_TURNS,
            'turn_period': 'rota', 'history_length': 0, 'service_ids': [_uid('service-sat-clinic')],
            'tiers': [{'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(data['people'])}]}],
        }))
    original = copy.deepcopy(data)
    setup = Mock(wraps=validation.SetupPolicies)
    weekly_rules = Mock(wraps=weekly_rounds.strict_rules)
    ranked = Mock(wraps=ranked_turns.asks_for_ranked_turns)
    trials = []

    def compare_trial(view, **kwargs):
        # A fresh trial selects every rule again and has no ranked shortcut.
        fresh = evaluate(view.view(_has_ranked_turns=None), **{**kwargs, 'trial_cache': {}, 'session_cache': {}})
        with monkeypatch.context() as m:
            m.setattr(validation, 'SetupPolicies', setup)
            m.setattr(weekly_rounds, 'strict_rules', weekly_rules)
            m.setattr(ranked_turns, 'asks_for_ranked_turns', ranked)
            actual = evaluate(view, **kwargs)
        assert actual == fresh
        assert actual.get('_rounds_pending', False) is orders
        assert actual.get('_ranked_pending', False) is orders
        trials.append([row['code'] for row in actual['findings']])
        return actual

    monkeypatch.setattr(validation, 'evaluate', compare_trial)
    result = evaluate(data, _skip_rounds=True)
    assert data == original
    blocked = ['SCOPED_PARTICIPANT_LIMIT']
    assert trials == [blocked, blocked, [], blocked, blocked]
    assert ['limit_blocks' in row['cause'] for row in result['findings']] == [True, False, True]
    assert (setup.call_count, weekly_rules.call_count, ranked.call_count) == (2, 1, 0)


def test_trial_policy_setup_does_not_follow_changed_facts_or_rule_views(monkeypatch):
    from packages.domain import validation
    from packages.domain.conditions import EvaluationSnapshot

    data = _alternating_open_places()
    room, parent = _uid('room-main'), _uid('parent')
    data['locations'][parent] = dict(data['locations'][room], id=parent)
    data['policies'][0]['definition']['scope']['location_id'] = parent
    shift = data['shifts'][0]
    shift['participants'] = [dict(person_id=_uid('person-0'), id=_uid('seat'), start=shift['start'], end=shift['end'],
                                  participation='staff', overtime=False, team_lead=False)]
    data.update(shifts=[shift], focus_ids=[shift['id']])
    outside = EvaluationSnapshot(validation.prepare_assignment_trials(data))
    locations = {**data['locations'], room: dict(data['locations'][room], parent_id=parent)}
    inside = EvaluationSnapshot({**outside, 'locations': locations})
    reduced = inside.view(_counted_policies=[])
    active = [_policy('Unavailable', {'kind': 'restriction'}, scope={'person_ids': [_uid('person-0')]})]
    changed = EvaluationSnapshot({**reduced, 'policies': active, '_active_policies': active})
    cache = {'policy_setup_token': inside.fact_token}
    setup = Mock(wraps=validation.SetupPolicies)
    blocked = ['SCOPED_PARTICIPANT_LIMIT']
    for view, codes in ((inside, blocked), (outside, []), (inside, blocked), (reduced, []),
                        (changed, ['RESTRICTION']), (inside, blocked)):
        expected = evaluate(view, trial_cache={}, explain_findings=False)
        with monkeypatch.context() as m:
            m.setattr(validation, 'SetupPolicies', setup)
            actual = evaluate(view, trial_cache=cache, explain_findings=False)
        assert actual == expected
        assert [row['code'] for row in actual['findings']] == codes
    # Only the return from the other location hierarchy can reuse the original indexes.
    assert setup.call_count == 10


def test_api_parity_between_fix_list_and_fill_options_and_personal_fact_privacy(h):
    """Fix list and fill-options agree before and after edits, and personal records never leak."""
    p0, p1 = h.seed['people'][:2]
    # Create a dedicated service only p0 and p1 are eligible for so eligible_people == 2.
    svc = h.configure('services', {'name': 'Saturday clinic', 'mode': 'physical', 'starts_on': '2020-01-01', 'active': True})['record']['id']
    for pid in (p0, p1):
        h.command('credentialer', 'eligibility.create', {
            'person_id': pid, 'service_id': svc, 'starts_on': '2020-01-01',
        })
    typ = h.configure('assignment_types', {
        'name': 'Saturday clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']

    # Mandatory "Weekends" rule: at most 1 weekend in October.
    proposal = h.command('coordinator', 'policy.create', {
        'name': 'Weekends',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {
                'kind': 'block_quota', 'starts_on': '2026-10-01', 'ends_on': '2026-11-01',
                'metric': 'weekends', 'comparison': 'maximum', 'amount': 1,
                'weekend_start': 5, 'weekend_days': 2,
            },
            'scope': {},
            'severity': 'mandatory',
            'exception_allowed': False,
        },
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Synthetic activation', 'acknowledge_unresolved': True},
              proposal['id'], proposal['revision'])

    w = h.workspace('October weekends', '2026-10-01', '2026-11-01')

    def create_shift(workspace, start, end, people):
        return h.command('coordinator', 'shift.create', {
            'workspace_id': workspace['id'],
            'assignment_type_id': typ,
            'location_id': h.seed['locations'][0],
            'service_ids': [svc],
            'start': start,
            'end': end,
            'participants': [{'person_id': pid, 'start': start, 'end': end} for pid in people],
            'attributes': {},
            'override_reason': 'Synthetic assignment for parity check',
        }, revision=workspace['revision'])

    # p0 has 2 weekend duties already (over "Weekends"); p1 is free.
    s_wk1 = create_shift(w, '2026-10-03T08:00:00+02:00', '2026-10-03T12:00:00+02:00', [p0])
    w = s_wk1['workspace']
    wk1_id = s_wk1['shifts'][0]['id']
    s_wk2 = create_shift(w, '2026-10-10T08:00:00+02:00', '2026-10-10T12:00:00+02:00', [p0])
    w = s_wk2['workspace']
    s_open_reply = create_shift(w, '2026-10-17T08:00:00+02:00', '2026-10-17T12:00:00+02:00', [])
    w = s_open_reply['workspace']
    open_shift_id = s_open_reply['shifts'][0]['id']

    def fix_reason():
        fl = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")
        return next(
            ev['reason']
            for cause in fl['causes']
            for ev in cause['evidence']
            if ev['code'] == 'COVERAGE_GAP' and ev['shift_id'] == open_shift_id
        )

    def fill_statuses():
        resp = h.client('coordinator').post('/api/planner/fill-options', json={
            'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_id': open_shift_id,
        })
        assert resp.status_code == 200, resp.text
        opts = resp.json()
        return {row['person_id']: row['status'] for row in opts['candidates'] if row['person_id'] in {p0, p1}}

    # 1) Mixed: p0 is blocked by Weekends, p1 is free -> Fix list keeps existing sentence.
    assert fill_statuses() == {p0: 'blocked', p1: 'ok'}
    assert fix_reason() == '2 eligible: eligible people can cover Saturday clinic; plan their duties.'

    # 2) Assign p1 to weekend 1 (valid: 1 of 1 weekends; incremental edit!) -> now weekend 3 hits "Weekends" for both!
    shifts_by_id = {row['id']: row for row in h.detail(w)['shifts']}
    row = shifts_by_id[wk1_id]
    payload = {key: row[key] for key in ('assignment_type_id', 'location_id', 'service_ids', 'start', 'end', 'attributes')}
    payload.update(
        workspace_id=w['id'], shift_id=wk1_id,
        participants=[{'person_id': pid, 'start': row['start'], 'end': row['end']} for pid in (p0, p1)],
    )
    w = h.command('coordinator', 'shift.update', payload, revision=w['revision'])['workspace']

    assert fill_statuses() == {p0: 'blocked', p1: 'blocked'}
    assert fix_reason() == (
        '2 eligible, all at a limit: 2 at "Weekends". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )

    # 3) Free up p1 from weekend 1 (incremental edit!) -> p1 is free again.
    payload.update(
        workspace_id=w['id'], shift_id=wk1_id,
        participants=[{'person_id': p0, 'start': row['start'], 'end': row['end']}],
    )
    w = h.command('coordinator', 'shift.update', payload, revision=w['revision'])['workspace']

    assert fill_statuses() == {p0: 'blocked', p1: 'ok'}
    assert fix_reason() == '2 eligible: eligible people can cover Saturday clinic; plan their duties.'

    # 4) Add an approved personal scheduling fact for p1 with private content capping p1 at 0 duties in Oct.
    # Now p0 is stopped by department "Weekends" and p1 is stopped by a personal limit (content hidden!).
    secret_reason = 'Confidential occupational health limit for Clinician 2'
    fact = h.command('coordinator', 'person.workload.propose', {
        'kind': 'workload',
        'person_id': p1,
        'catalogue_id': 'workload_limit',
        'line': {
            'id': str(uuid.uuid4()),
            'measure': 'duties',
            'period': {'kind': 'block'},
            'starts_on': '2026-10-01',
            'ends_on': '2026-11-01',
            'numbers': {'max': {'value': 0, 'level': 'mandatory'}},
        },
        'reason': secret_reason,
    })['fact']
    h.command('approver', 'person.workload.activate', {'reason': 'Synthetic approval'}, fact['id'], fact['revision'])

    w = h.refresh_draft_baseline(w)
    assert fill_statuses() == {p0: 'blocked', p1: 'blocked'}
    reason_after = fix_reason()
    assert reason_after == (
        '2 eligible, all at a limit: 1 at "Weekends", 1 at a personal limit. '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )
    assert secret_reason not in reason_after
    summary_text = json.dumps(h.get('coordinator', f"/api/workspaces/{w['id']}/summary"))
    assert secret_reason not in summary_text
    assert fact['id'] not in json.dumps(h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")['causes'])


def test_external_commitment_blocks_max_hours_even_with_zero_rota_duties():
    """Exact repro: 0 rota duties + 8h external_commitment + open 4h Saturday + mandatory max_hours 8/week."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat-ext-hours')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _policy('Weekly hours cap', {'kind': 'max_hours', 'hours': 8, 'window': 'week'}),
        ],
        availability=[
            {
                'id': _uid('ext-fri-8h'),
                'person_id': p0,
                'kind': 'external_commitment',
                'start': '2026-10-16T08:00:00+02:00',
                'end': '2026-10-16T16:00:00+02:00',
                'counts_as_unavailable': True,
                'retracted': False,
            },
        ],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Weekly hours cap', 'rule_id': _uid('policy-Weekly hours cap'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Weekly hours cap". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


@pytest.mark.parametrize(
    'policy_name, rule, ext_start, ext_end',
    [
        (
            'Weekly duty limit',
            {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
            '2026-10-16T08:00:00+02:00',
            '2026-10-16T12:00:00+02:00',
        ),
        (
            'Consecutive days limit',
            {'kind': 'max_consecutive_days', 'maximum': 1},
            '2026-10-16T08:00:00+02:00',
            '2026-10-16T16:00:00+02:00',
        ),
        (
            'Rest between duties',
            {'kind': 'min_rest', 'hours': 11},
            '2026-10-16T22:00:00+02:00',
            '2026-10-17T06:00:00+02:00',
        ),
        (
            'Consecutive weekends limit',
            {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 5, 'weekend_days': 2},
            '2026-10-10T08:00:00+02:00',
            '2026-10-10T12:00:00+02:00',
        ),
        (
            'Night then morning',
            {'kind': 'forbidden_transition', 'from_type_ids': [_uid('type-sat-clinic')],
             'to_type_ids': [_uid('type-sat-clinic')]},
            '2026-10-16T08:00:00+02:00',
            '2026-10-16T16:00:00+02:00',
        ),
    ],
    ids=['max_duties', 'max_consecutive_days', 'min_rest', 'max_consecutive_weekends', 'forbidden_transition'],
)
def test_external_commitment_blocks_sibling_workload_and_rest_rules(policy_name, rule, ext_start, ext_end):
    """Fail-closed fast-free pass never skips external_commitment for sibling workload/rest/transition rules."""
    p0 = _uid('person-0')
    open_sid = _uid(f'shift-open-sat-ext-{policy_name}')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[_policy(policy_name, rule)],
        availability=[
            {
                'id': _uid(f'ext-{policy_name}'),
                'person_id': p0,
                'kind': 'external_commitment',
                'start': ext_start,
                'end': ext_end,
                'counts_as_unavailable': True,
                'retracted': False,
            },
        ],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': policy_name, 'rule_id': _uid(f'policy-{policy_name}'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        f'1 eligible, all at a limit: 1 at "{policy_name}". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_cross_department_duty_blocks_max_hours_with_zero_own_rota_duties():
    """Cross-department published duty counts toward main-department max_hours even with 0 own-rota duties."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-sat-xdept-hours')
    other_dept = _uid('dept-other')
    other_type = _uid('type-other')
    other_service = _uid('service-other')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-other-dept-fri'), 'workspace_id': _uid('workspace-other'),
             'assignment_type_id': other_type, 'service_ids': [other_service],
             'start': '2026-10-16T08:00:00+02:00', 'end': '2026-10-16T16:00:00+02:00',
             'people': [p0], 'in_focus': False},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _policy('Weekly hours cap', {'kind': 'max_hours', 'hours': 8, 'window': 'week'}),
        ],
        extra_departments=[(other_dept, other_type, other_service)],
    )
    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Weekly hours cap', 'rule_id': _uid('policy-Weekly hours cap'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Weekly hours cap". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_api_parity_external_commitment_max_hours_matches_fill_options(h):
    """Exact API repro: 1 eligible, 0 rota duties, 8h external_commitment + 4h open Sat + max_hours 8/week."""
    p0 = h.seed['people'][0]
    svc = h.configure('services', {'name': 'Saturday clinic', 'mode': 'physical', 'starts_on': '2020-01-01',
                                   'active': True})['record']['id']
    h.command('credentialer', 'eligibility.create', {
        'person_id': p0, 'service_id': svc, 'starts_on': '2020-01-01',
    })
    typ = h.configure('assignment_types', {
        'name': 'Saturday clinic', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 3}]},
    })['record']['id']

    proposal = h.command('coordinator', 'policy.create', {
        'name': 'Weekly hours cap',
        'owner': 'Synthetic owner',
        'source': 'Synthetic fixture',
        'starts_on': '2020-01-01',
        'definition': {
            'rule': {'kind': 'max_hours', 'hours': 8, 'window': 'week'},
            'scope': {},
            'severity': 'mandatory',
            'exception_allowed': False,
        },
    })['record']
    h.command('approver', 'policy.activate', {'reason': 'Synthetic activation', 'acknowledge_unresolved': True},
              proposal['id'], proposal['revision'])

    h.command('coordinator', 'availability.record', {
        'person_id': p0,
        'kind': 'external_commitment',
        'start': '2026-10-16T08:00:00+02:00',
        'end': '2026-10-16T16:00:00+02:00',
        'private_reason': 'Synthetic external duty',
    })

    w = h.workspace('October hours', '2026-10-01', '2026-11-01')
    created = h.command('coordinator', 'shift.create', {
        'workspace_id': w['id'],
        'assignment_type_id': typ,
        'location_id': h.seed['locations'][0],
        'service_ids': [svc],
        'start': '2026-10-17T08:00:00+02:00',
        'end': '2026-10-17T12:00:00+02:00',
        'participants': [],
        'attributes': {},
    }, revision=w['revision'])
    w = created['workspace']
    open_shift_id = created['shifts'][0]['id']

    resp = h.client('coordinator').post('/api/planner/fill-options', json={
        'workspace_id': w['id'], 'expected_revision': w['revision'], 'shift_id': open_shift_id,
    })
    assert resp.status_code == 200, resp.text
    cand = next(row for row in resp.json()['candidates'] if row['person_id'] == p0)
    assert cand['status'] == 'blocked'
    max_hours_finding = next(f for f in cand['findings'] if f['code'] == 'MAX_HOURS')
    assert max_hours_finding['detail']['actual'] == 12
    assert max_hours_finding['detail']['maximum'] == 8

    fl = h.get('coordinator', f"/api/workspaces/{w['id']}/fix-list")
    reason = next(
        ev['reason']
        for cause in fl['causes']
        for ev in cause['evidence']
        if ev['code'] == 'COVERAGE_GAP' and ev['shift_id'] == open_shift_id
    )
    assert reason == (
        '1 eligible, all at a limit: 1 at "Weekly hours cap". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_weekly_duty_and_hour_limits_fast_free_when_prior_duties_are_in_other_weeks(monkeypatch):
    """Window-scoped fast-free skips canonical trials when a candidate's duties fall outside the target week."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-wk3')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-wk1-a'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk1-b'), 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2-a'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2-b'), 'start': '2026-10-11T08:00:00+02:00', 'end': '2026-10-11T12:00:00+02:00',
             'people': [p0], 'locked': True},
            # Target open shift is in week 3 (week_start=6 Sunday, Oct 18..24) where p0 has 0 duties and 0 hours.
            {'id': open_sid, 'start': '2026-10-18T08:00:00+02:00', 'end': '2026-10-18T12:00:00+02:00',
             'people': []},
        ],
        policies=[
            _policy('Weekly duty cap', {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}),
            _policy('Weekly hours cap', {'kind': 'max_hours', 'hours': 8, 'window': 'week'}),
        ],
    )
    trials = 0
    real_diff = candidate_evidence.new_candidate_findings

    def counted_diff(*args, **kwargs):
        nonlocal trials
        trials += 1
        return real_diff(*args, **kwargs)

    monkeypatch.setattr(candidate_evidence, 'new_candidate_findings', counted_diff)
    _, gap, reason = _open_place_reason(data, open_sid)
    assert 'limit_blocks' not in gap['cause']
    assert trials == 0
    assert reason == '1 eligible: eligible people can cover Saturday clinic; plan their duties.'


@pytest.mark.parametrize('bad_sources', [None, ['rule'], {'{}': {'name': 'X'}}, {'[["x"], null, null]': {'name': 'X'}}])
def test_fix_list_handles_malformed_fix_list_context_sources_safely(bad_sources):
    """Malformed stored fix_list_context.sources never crashes rota_summary.fix_list."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-malformed')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-wk1-m'), 'start': '2026-10-03T08:00:00+02:00', 'end': '2026-10-03T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': _uid('shift-wk2-m'), 'start': '2026-10-10T08:00:00+02:00', 'end': '2026-10-10T12:00:00+02:00',
             'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00', 'end': '2026-10-17T12:00:00+02:00',
             'people': []},
        ],
        policies=[_weekends_policy('Weekends', amount=1)],
    )
    check = with_fix_list_context(evaluate(data), data)
    check = {**check, 'fix_list_context': {**check['fix_list_context'], 'sources': bad_sources}}
    summary = rota_summary(check, data['shifts'])
    evidence = next(
        ev
        for cause in summary['fix_list']['causes']
        for ev in cause['evidence']
        if ev['code'] == 'COVERAGE_GAP' and ev['shift_id'] == open_sid
    )
    assert '1 eligible, all at a limit: 1 at "Weekends".' in evidence['reason']


def test_overnight_mid_shift_trainee_transition_blocks_with_supervision_gap():
    """Mid-shift trainee rank start on an overnight duty is not skipped as trainee-free."""
    p0 = _uid('person-0')
    dept = _uid('dept-main')
    trainee_cat = _uid('rank-trainee')
    sup_cap = _uid('cap-supervisor')
    duty_type = _uid('type-sat-clinic')
    open_sid = _uid('shift-open-overnight-trainee')

    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': open_sid, 'start': '2026-10-10T22:00:00+02:00', 'end': '2026-10-11T06:00:00+02:00',
             'people': []},
        ],
    )
    data['categories'][trainee_cat] = {
        'id': trainee_cat, 'name': 'Trainee', 'active': True, 'starts_on': '2020-01-01',
    }
    data['capabilities'][sup_cap] = {
        'id': sup_cap, 'name': 'Clinical supervisor', 'active': True, 'starts_on': '2020-01-01',
    }
    data['memberships'].append({
        'id': _uid('membership-p0-trainee-midshift'),
        'person_id': p0,
        'department_id': dept,
        'category_id': trainee_cat,
        'starts_on': '2026-10-11',
        'ends_on': None,
    })
    sup_def = TypeDefinition(
        requirements=[{'minimum': 1, 'maximum': 3}],
        supervision={
            'trainee_category_ids': [trainee_cat],
            'capability_id': sup_cap,
            'trainees_per_supervisor': 1,
            'require_pairing': False,
        },
    ).model_dump(mode='json')
    data['types'][duty_type]['definition'] = sup_def
    data['shifts'][0]['type_snapshot']['definition'] = copy.deepcopy(sup_def)

    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Supervision', 'rule_id': None, 'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Supervision". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_max_consecutive_days_across_london_dst_fallback():
    """Consecutive local days 48h 15m apart across a 25h DST fall-back day are caught."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-dst-days')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-dst-day1'), 'start': '2026-10-25T00:00:00+01:00',
             'end': '2026-10-25T00:15:00+01:00', 'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-10-26T23:30:00+00:00',
             'end': '2026-10-26T23:59:00+00:00', 'people': []},
        ],
        policies=[_policy('Consecutive days limit', {'kind': 'max_consecutive_days', 'maximum': 1})],
    )
    data['organisation']['timezone'] = 'Europe/London'
    data['quota_context'].update(start='2026-10-01T00:00:00+01:00', end='2026-11-01T00:00:00+00:00')

    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Consecutive days limit', 'rule_id': _uid('policy-Consecutive days limit'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Consecutive days limit". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_max_consecutive_weekends_across_london_dst_fallback():
    """Consecutive 3-day weekends >10 elapsed days apart across DST fall-back are caught."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-dst-weekends')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-dst-wk1'), 'start': '2026-10-23T00:00:00+01:00',
             'end': '2026-10-23T00:15:00+01:00', 'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-11-01T23:30:00+00:00',
             'end': '2026-11-01T23:59:00+00:00', 'people': []},
        ],
        policies=[_policy(
            'Consecutive weekends limit',
            {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 3},
        )],
    )
    data['organisation']['timezone'] = 'Europe/London'
    data['workspace']['ends_on'] = '2026-11-08'
    data['quota_context'].update(start='2026-10-01T00:00:00+01:00', end='2026-11-08T00:00:00+00:00')

    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Consecutive weekends limit', 'rule_id': _uid('policy-Consecutive weekends limit'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Consecutive weekends limit". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_single_multi_day_shift_spanning_two_consecutive_three_day_weekends():
    """A single 4d 2h shift touching Sun of weekend 1 and Fri of weekend 2 breaches max_consecutive_weekends=1."""
    open_sid = _uid('shift-open-4d2h-two-weekends')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': open_sid, 'start': '2026-10-11T23:00:00+02:00',
             'end': '2026-10-16T01:00:00+02:00', 'people': []},
        ],
        policies=[_policy(
            'Consecutive weekends limit',
            {'kind': 'max_consecutive_weekends', 'maximum': 1, 'weekend_start': 4, 'weekend_days': 3},
        )],
    )

    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Consecutive weekends limit', 'rule_id': _uid('policy-Consecutive weekends limit'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Consecutive weekends limit". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )


def test_minimal_snapshot_without_week_start_evaluates_open_place_limits():
    """Minimal snapshots omitting organisation.week_start do not raise KeyError in open-place limit checks."""
    p0 = _uid('person-0')
    open_sid = _uid('shift-open-no-week-start')
    data = _snapshot(
        ('Clinician A',),
        shifts=[
            {'id': _uid('shift-fri-night-no-ws'), 'start': '2026-10-16T22:00:00+02:00',
             'end': '2026-10-17T06:00:00+02:00', 'people': [p0], 'locked': True},
            {'id': open_sid, 'start': '2026-10-17T08:00:00+02:00',
             'end': '2026-10-17T12:00:00+02:00', 'people': []},
        ],
        policies=[_policy('Rest between duties', {'kind': 'min_rest', 'hours': 11})],
    )
    data['organisation'] = {'timezone': 'Etc/GMT-2'}

    _, gap, reason = _open_place_reason(data, open_sid)
    assert gap['cause']['code'] == 'unfilled'
    assert gap['cause']['limit_blocks'] == {
        'eligible_people': 1,
        'limits': [{'name': 'Rest between duties', 'rule_id': _uid('policy-Rest between duties'),
                    'personal': False, 'count': 1}],
    }
    assert reason == (
        '1 eligible, all at a limit: 1 at "Rest between duties". '
        'Free up one of their duties, make somebody else eligible, or change the limit.'
    )

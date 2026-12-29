"""The greedy run's partial re-check (generation.Recheck) decides exactly as a whole check would: every trial's
findings that can decide anything (errors, cover and quota shortfalls, overflow, team lead gaps) and quota rows are
compared with packages/domain/validation.evaluate on the same rota, on small random departments."""
import copy
import json
from random import Random

import pytest

from packages.contracts.schemas import TypeDefinition
from packages.domain import generation
from packages.domain.validation import evaluate, finding_observations
from tests.scheduler_departments import department

DECIDE = generation.COVERAGE_CODES | {'QUOTA_BELOW_MINIMUM', 'QUOTA_BELOW_TARGET', 'CAPACITY_OVERFLOW', 'LEAD_GAP'}


def decisions(result):
    findings = sorted(json.dumps([f['code'], f['severity'], f['shift_id'], f['person_id'], f['start'], f['end'], f['rule_id'],
                                  f['detail']], sort_keys=True, default=str)
                      for f in finding_observations(result) if f['severity'] == 'error' or f['code'] in DECIDE)
    rows = sorted(json.dumps(r, sort_keys=True, default=str) for r in (result.get('quota_report') or {}).get('rows', []))
    return findings, rows


def _recheck_fixture(policy='needs_approval'):
    return {'organisation': {'timezone': 'Etc/GMT-2'},
            'workspace': {'id': 'workspace', 'department_id': 'department',
                          'starts_on': '2026-10-01', 'ends_on': '2026-10-31'},
            'rotations': [{'id': 'rotation', 'person_id': 'person', 'rotation_type_id': 'type',
                           'starts_on': '2026-10-04', 'ends_on': '2026-10-05'}],
            'rotation_types': {'type': {'leave_policy': policy}},
            'availability': [{'id': 'away', 'person_id': 'person', 'kind': 'recorded_leave',
                              'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00'}],
            'shifts': [], 'focus_ids': [], 'people': {'person': {'id': 'person', 'active': True}},
            'policies': [], 'exceptions': [], 'services': [], 'locations': [], 'assignment_types': [],
            'memberships': [], 'programme_memberships': [], 'grants': [], 'eligibilities': [], 'mentorships': [],
            'fingerprint': 'f' * 64}


def _lead_count_conflict_data(*, selected_participant=False, disjoint=False):
    """Small real snapshot with a rota-wide lead-count conflict outside selection."""
    data = _recheck_fixture()
    data['department'] = {'id': 'department'}
    data['people']['person']['display_name'] = 'Synthetic person'
    data['people']['candidate'] = {'id': 'candidate', 'display_name': 'Synthetic candidate', 'active': True}
    data['categories'] = {'rank': {'id': 'rank', 'active': True, 'starts_on': '2020-01-01'}}
    data['memberships'] = [{'id': 'membership-candidate', 'person_id': 'candidate', 'department_id': 'department',
                            'category_id': 'rank', 'starts_on': '2020-01-01'}]
    data['services'] = {'service': {'id': 'service', 'name': 'Synthetic service', 'active': True, 'mode': 'physical'}}
    data['locations'] = {'location': {'id': 'location', 'name': 'Synthetic location', 'parent_id': None,
                                      'location_type_id': 'location-type', 'capacity': 10}}
    data['location_types'] = {'location-type': {'id': 'location-type', 'active': True}}
    data['closures'] = []
    data['capabilities'] = {}
    data['eligibilities'] = [{'id': 'eligibility-candidate', 'person_id': 'candidate', 'service_id': 'service',
                              'starts_on': '2020-01-01', 'active': True}]

    def definition(minimum, maximum):
        return TypeDefinition(requirements=[{'minimum': minimum, 'maximum': maximum}]).model_dump(mode='json')

    def assignment_type(type_id, minimum, maximum):
        return {'id': type_id, 'department_id': 'department', 'name': f'Synthetic {type_id}', 'active': True,
                'starts_on': '2020-01-01', 'revision': 1, 'definition': definition(minimum, maximum)}

    data['types'] = {'type-conflict': assignment_type('type-conflict', 0, 3),
                     'type-clean': assignment_type('type-clean', 1, 1)}
    candidate = {'id': 'assignment-candidate', 'person_id': 'candidate',
                 'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00',
                 'participation': 'staff', 'overtime': False}

    def shift(shift_id, type_id, start, end, participants=()):
        return {'id': shift_id, 'workspace_id': 'workspace', 'start': start, 'end': end,
                'cancelled': False, 'closed': False, 'locked': False, 'assignment_type_id': type_id,
                'type_revision': 1, 'attributes': {}, 'location_id': 'location', 'service_ids': ['service'],
                'type_snapshot': {'id': type_id, 'name': f'Synthetic {type_id}', 'revision': 1,
                                  'definition': data['types'][type_id]['definition']},
                'participants': list(participants)}

    selected_start, selected_end = '2026-10-04T08:00:00+02:00', '2026-10-04T12:00:00+02:00'
    outside_start, outside_end = ('2026-10-05T10:00:00+02:00', '2026-10-05T14:00:00+02:00')
    outside_1_start, outside_1_end = outside_start, outside_end
    if not disjoint:
        outside_1_start, outside_1_end = '2026-10-04T10:00:00+02:00', '2026-10-04T14:00:00+02:00'
    data['shifts'] = [shift('s_selected', 'type-clean', selected_start, selected_end,
                            [candidate] if selected_participant else []),
                      shift('s_outside_1', 'type-conflict', outside_1_start, outside_1_end),
                      shift('s_outside_2', 'type-conflict', outside_start, outside_end)]
    data['focus_ids'] = ['s_selected', 's_outside_1', 's_outside_2']
    data['generation_session_ids'] = ['s_selected']
    data['policies'] = [
        {'id': 'lead-count-rule', 'name': 'Synthetic lead count', 'kind': 'team_lead_requirement',
         'department_id': 'department', 'status': 'active', 'active': True, 'revision': 1,
         'starts_on': '2020-01-01', 'ends_on': None,
         'definition': {'severity': 'mandatory', 'scope': {'conditions': {'conditions': [
             {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type-conflict']}]}},
                        'rule': {'kind': 'team_lead_requirement', 'minimum': 2, 'maximum': None,
                                 'continuity': 'whole_duty'}}},
        {'id': 'lead-count-rule', 'name': 'Synthetic lead count', 'kind': 'team_lead_requirement',
         'department_id': 'department', 'status': 'active', 'active': True, 'revision': 1,
         'starts_on': '2020-01-01', 'ends_on': None,
         'definition': {'severity': 'mandatory', 'scope': {'conditions': {'conditions': [
             {'field': 'assignment_type_ids', 'op': 'any', 'values': ['type-conflict']}]}},
                        'rule': {'kind': 'team_lead_requirement', 'minimum': 0, 'maximum': 1,
                                 'continuity': 'whole_duty'}}},
    ]
    return data, candidate['person_id']


def test_recheck_preserves_unkeyed_session_findings():
    data = _recheck_fixture()
    recheck = generation.Recheck(data)
    findings = recheck.result()['findings']
    assert [(f['code'], f['shift_id']) for f in findings] == [('ROTATION_LEAVE_NEEDS_APPROVAL', None)]


def test_recheck_trial_and_accept_preserve_full_rota_unkeyed_findings():
    data = _recheck_fixture()
    recheck = generation.Recheck(data)
    whole = evaluate(data)
    trial = recheck.trial([], {'person'})
    assert decisions(trial) == decisions(whole)
    recheck.accept(trial)
    assert decisions(recheck.result()) == decisions(whole)


def test_recheck_trial_and_accept_preserve_unselected_lead_count_conflict():
    data, pid = _lead_count_conflict_data(selected_participant=True)
    recheck = generation.Recheck(data)
    whole = evaluate(data)
    codes = {finding['code'] for finding in recheck.result()['findings']}
    assert {'LEAD_COUNT_CONFLICT', 'ROTATION_LEAVE_NEEDS_APPROVAL'} <= codes

    selected = next(shift for shift in data['shifts'] if shift['id'] == 's_selected')
    trial = recheck.trial([selected], {pid})
    assert decisions(trial) == decisions(whole)
    recheck.accept(trial)
    assert decisions(recheck.result()) == decisions(whole)
    assert 'LEAD_COUNT_CONFLICT' in {finding['code'] for finding in recheck.result()['findings']}


def test_generate_overlapping_unselected_lead_count_conflict_matches_disjoint():
    for disjoint in (False, True):
        data, _ = _lead_count_conflict_data(disjoint=disjoint)
        result = generation.generate(data, deterministic=True, time_budget_seconds=1)
        assert len(result['additions']) == 1, result
        assert result['additions'][0]['shift_id'] == 's_selected'


def test_generate_completes_with_unkeyed_rotation_leave_finding():
    data = _recheck_fixture('not_allowed')
    result = generation.generate(data, time_budget_seconds=0.1)
    assert result['status']


@pytest.mark.parametrize('policy', ['needs_approval', 'not_allowed'])
def test_recheck_incremental_unkeyed_findings_match_full_check(policy):
    data = _recheck_fixture(policy)
    recheck = generation.Recheck(data)
    incremental = recheck.result(recheck._check(set(), {'person'}, set()))
    expected = generation.evaluate(recheck.prepared)
    assert sorted((f['code'], f['shift_id']) for f in incremental['findings']) == sorted(
        (f['code'], f['shift_id']) for f in expected['findings'])
    assert generation.generate(data, time_budget_seconds=0.1)['status']


def test_decision_comparison_ignores_explanations_but_keeps_every_constraint():
    finding = {'code': 'COVERAGE_GAP', 'severity': 'error', 'shift_id': 's', 'person_id': None,
               'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T12:00:00+02:00', 'rule_id': None,
               'detail': {'required': 2, 'available': 1, 'derived_findings': [
                   {'code': 'CAPABILITY_GAP', 'severity': 'error', 'detail': {'required': 1, 'available': 0}}]}}
    plain = {'findings': [finding], 'quota_report': {'rows': [{'person_id': 'p', 'actual': 1, 'amount': 2}]}}
    explained = copy.deepcopy(plain)
    for observation in [explained['findings'][0], *explained['findings'][0]['detail']['derived_findings']]:
        observation.update(cause={'code': 'unfilled'}, fix_hints=[{'action': 'run_auto_schedule'}], cause_groups=[])
    assert decisions(explained) == decisions(plain)
    for detail in [finding['detail'], finding['detail']['derived_findings'][0]['detail'],
                   plain['quota_report']['rows'][0]]:
        key = 'actual' if 'actual' in detail else 'available'
        detail[key] += 1
        assert decisions(explained) != decisions(plain)
        detail[key] -= 1


def test_pooled_cover_keeps_unchanged_primary_on_staggered_peer_recheck(h):
    h.policy({'kind': 'minimum_cover', 'minimum': 1, 'aggregation': 'service_group'},
             {'service_ids': h.seed['services'][:2]})
    w = h.workspace()
    for start, end, service in ((8, 10, 0), (9, 12, 1), (11, 13, 0)):
        w = h.shift(w, f'2026-10-04T{start:02}:00:00+02:00', f'2026-10-04T{end:02}:00:00+02:00',
                    people=[], service=service)['workspace']
    source = h.snapshot(w)
    shifts = sorted(source['shifts'], key=lambda shift: shift['start'])
    for shift, name in zip(shifts, ('C', 'B', 'A')):
        shift['id'] = name
    source['focus_ids'] = ['A', 'B', 'C']
    whole = evaluate(source)
    trial = generation.Recheck(source).trial([shifts[0]], set())
    assert decisions(trial) == decisions(whole)


@pytest.mark.parametrize('catalogue_v2', [False, True])
def test_own_duty_precheck_keeps_limits_without_department_reports(h, monkeypatch, catalogue_v2):
    from sqlalchemy import select
    from apps.api import models as m
    from apps.api.db import transaction
    from packages.domain import fairness, quotas
    from packages.domain.conditions import active_rules
    from packages.domain.rule_catalogue_migration import after_snapshot, plan_v2
    from scripts.system_command import MAINTENANCE_ISSUER, MAINTENANCE_SUBJECT

    pid = h.seed['people'][0]
    h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'person_id': pid})
    w = h.shift(h.workspace(), people=[pid])['workspace']
    w = h.shift(w, start='2026-10-04T13:00:00+02:00', end='2026-10-04T17:00:00+02:00', people=[])['workspace']
    data = h.snapshot(w)
    if catalogue_v2:
        with transaction(h.app.state.engine) as db:
            default_actor_id = db.scalar(select(m.Identity.id).where(m.Identity.issuer == MAINTENANCE_ISSUER,
                m.Identity.subject == MAINTENANCE_SUBJECT, m.Identity.disabled.is_(True)))
        assert default_actor_id
        plan = plan_v2(data['policies'], week_start=data['organisation']['week_start'], department_id=w['department_id'],
                       default_actor_id=default_actor_id)
        assert not plan['blocked']
        data = after_snapshot(data, plan)
    data['policies'] = active_rules(data['policies'], context=data)
    own, shift = sorted(data['shifts'], key=lambda s: s['start'])
    participant = {**copy.deepcopy(own['participants'][0]), 'id': 'trial', 'shift_id': shift['id'],
                   'start': shift['start'], 'end': shift['end']}

    def unrelated_report(*args, **kwargs):
        pytest.fail('An own-duty precheck must not calculate department quota or fairness reports')

    monkeypatch.setattr(quotas, 'evaluate_quotas', unrelated_report)
    monkeypatch.setattr(fairness, 'evaluate_goals', unrelated_report)
    assert not generation.own_duty_blocked(data, shift, participant, [], {})
    assert generation.own_duty_blocked(data, shift, participant, [own], {})
    assert shift['participants'] == []


def test_own_duty_precheck_and_recheck_use_their_own_allocation_order_context(h, monkeypatch):
    from uuid import uuid4
    from packages.domain import fill_priority
    from tests.golden_checks import place
    from tests.greedy_reference_trials import own_duty_blocked as reference_precheck
    from tests.test_rule_catalogue_api import propose

    duty = h.configure('assignment_types', {
        'name': 'Requested place', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 0, 'target': 1, 'maximum': 1}]},
    })['record']['id']
    workspace = h.workspace(start='2027-01-04', end='2027-01-08')
    first = h.shift(workspace, '2027-01-04T08:00:00+02:00', '2027-01-04T12:00:00+02:00',
                    people=[], typ=duty)
    later = h.shift(first['workspace'], '2027-01-05T08:00:00+02:00', '2027-01-05T12:00:00+02:00',
                    people=[], typ=duty)
    proposal = propose(h, 'allocation_order', [
        {'id': str(uuid4()), 'weekdays': [weekday], 'starts_on': '2027-01-01',
         'numbers': {'session_priority': {'value': rank, 'level': 'mandatory'}}}
        for weekday, rank in ((0, 20), (1, 10))
    ], catalogue_version=2)['record']
    h.command('approver', 'policy.activate', {'reason': 'Independent synthetic approval', 'acknowledge_unresolved': True},
              proposal['id'], proposal['revision'])
    data = h.snapshot(later['workspace'])
    early, late = sorted(data['shifts'], key=lambda shift: shift['start'])
    pid = h.seed['people'][0]
    place(data, late['id'], [pid])
    participant = late['participants'].pop()
    recheck = generation.Recheck(data)

    assert not reference_precheck(recheck.prepared, late, participant, [], {})
    assert not late['participants']

    def unexpected_order_groups(*args):
        pytest.fail('A person-only precheck has no allocation-order findings to compute')

    with monkeypatch.context() as patch:
        patch.setattr(fill_priority, 'mandatory_order_groups', unexpected_order_groups)
        assert not generation.own_duty_blocked(recheck.prepared, late, participant, [], {})
        assert not late['participants']

    late['participants'].append(participant)
    result = recheck.trial([late], [pid])
    assert [(f['code'], f['shift_id']) for f in finding_observations(result)
            if f['code'] == 'ALLOCATION_ORDER'] == [('ALLOCATION_ORDER', late['id'])]
    recheck.accept(result)
    place(data, early['id'], [pid])
    result = recheck.trial([early], [pid])
    assert not [f for f in finding_observations(result) if f['code'] == 'ALLOCATION_ORDER']


@pytest.mark.parametrize(('pools', 'capacity', 'required'), [
    ([('ab', 1), ('bc', 1)], 3, 1),
    ([('ab', 2), ('bc', 2)], 3, 3),
    ([('a', 1), ('bc', 1)], 3, 2),
    ([('a', 1), ('bc', 1)], 1, 1),
])
def test_order_cover_counts_shared_people_once(pools, capacity, required):
    from packages.domain.fill_priority import _joint_order_cover

    assert _joint_order_cover(tuple((frozenset(pool), size) for pool, size in pools),
                              capacity, lambda: None) == required


@pytest.mark.parametrize('seed', range(6))
def test_every_trial_decides_as_a_whole_check_would(h, monkeypatch, seed):
    rng = Random(seed)
    services = h.seed['services'][:2]
    if rng.random() < 0.6:  # cover pooled across clinics: a session's people count for the sessions beside it
        minimum = rng.choice((4, 5))
        if rng.choice((True, False)):
            h.policy({'kind': 'minimum_cover', 'minimum': minimum, 'aggregation': 'service_group'}, {'service_ids': services})
        else:
            h.cover_target(minimum, {'service_ids': services}, settings={'aggregation': 'service_group'})
    if rng.random() < 0.6:  # a clinic-wide limit counts people across its sessions at the same time
        h.policy({'kind': 'maximum_participants', 'maximum': rng.choice((2, 3)), 'aggregation': 'service'}, {'service_ids': services[:1]})
    if rng.random() < 0.5:
        h.policy({'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11', 'metric': 'duties',
                  'comparison': 'minimum', 'amount': 2}, {'person_id': h.seed['people'][rng.randrange(3)]})
    data, _ = department(h, 100 + seed, people=rng.randint(10, 18), days=rng.randint(4, 7), rules=rng.choice(('full', 'some')),
                         leave_rate=0.05, clinics=2)
    data['repair_conflicts'] = rng.random() < 0.3
    scope = {'conditions': {'conditions': [{'field': 'service_ids', 'op': 'any',
                                          'values': list(data['services'])[:2], 'count': 'each'}]}}
    data['policies'].append(h.policy({'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, scope))
    compared, original = [], generation.Recheck.trial

    def trial(self, changed, people):
        result = original(self, changed, people)
        whole = evaluate({k: v for k, v in self.data.items() if not k.startswith('_')})
        assert decisions(result) == decisions(whole)
        compared.append(1)
        return result
    monkeypatch.setattr(generation.Recheck, 'trial', trial)
    # This compares greedy checks; the composed required-cover repair has separate integration coverage.
    first = generation._generate_with_redistribution(data, 300)
    assert first['status'] in {'candidate_feasible', 'candidate_with_gaps'}, first['status']
    assert compared, 'no trial ran'
    # Same input, same proposal.
    monkeypatch.setattr(generation.Recheck, 'trial', original)
    again = generation._generate_with_redistribution(data, 300)
    assert [(a['shift_id'], a['participant']['person_id']) for a in again['additions']] == \
        [(a['shift_id'], a['participant']['person_id']) for a in first['additions']]

"""Above-base duties must be unavoidable in the same run and selection that Apply writes."""
from collections import Counter
from copy import deepcopy

import pytest
from ortools.sat.python import cp_model
from pydantic import ValidationError

from apps.api import models as m
from apps.api.db import transaction
from packages.contracts.schemas import BlockQuota, PolicyDefinition
from packages.domain import cp_sat, generation, shortage_only
from packages.domain.solver_control import SolverControl
from packages.domain.validation import evaluate
from tests.test_generation_population import apply, create, scope


def quota(**changes):
    return {'kind': 'block_quota', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11',
            'metric': 'duties', 'comparison': 'range', 'amount': 2, 'maximum_amount': 3, 'shortage_only': True,
            **changes}


@pytest.fixture(scope='module')
def staffing_case(scale_harness):
    h = scale_harness()
    first, second = h.seed['people'][:2]
    h.policy(quota(), {'person_id': first})
    h.policy(quota(shortage_only=False, maximum_amount=2), {'person_id': second})
    h.policy({'kind': 'allocation_preference', 'priority': 50}, {'person_id': first}, severity='advisory')
    typ = h.configure('assignment_types', {'name': 'Day duty', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 2, 'target': 2}]}})['record']['id']
    w = h.workspace()
    for day in range(4, 9):
        w = h.shift(w, start=f'2026-10-{day:02}T08:00:00+02:00', end=f'2026-10-{day:02}T12:00:00+02:00',
                    typ=typ, people=[])['workspace']
    people = first, second
    data = h.snapshot(w)
    data['generation_scope'] = scope('person_ids', *people)
    data['generation_engine'] = 'cp_sat'
    return h, w, people, data


def snapshot(case, count=5, *, desired=True, reserve=True):
    _, _, people, source = case
    data = deepcopy(source)
    data['shifts'] = data['shifts'][:count]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    if not desired:
        for shift in data['shifts']:
            shift['type_snapshot']['definition']['requirements'][0]['target'] = 1
            data['types'][shift['assignment_type_id']]['definition']['requirements'][0]['target'] = 1
    if not reserve:
        for policy in data['policies']:
            policy['definition']['rule'].pop('shortage_only', None)
    return data, people


@pytest.mark.parametrize('count,desired,reserve,expected', [
    (4, False, True, 2), (4, True, True, 2), (5, True, True, 3), (4, True, False, 3)])
def test_duties_above_base_only_when_required(staffing_case, count, desired, reserve, expected):
    data, people = snapshot(staffing_case, count, desired=desired, reserve=reserve)
    result = cp_sat.generate(data, 5)
    assert result['status'] == 'candidate_feasible', result.get('message', result.get('issues'))
    assert Counter(a['participant']['person_id'] for a in result['additions']) == {people[0]: expected, people[1]: 2}
    names = [r['name'] for r in result['objectives']]
    if reserve:
        assert names[:2] == ['coverage', 'shortage_only']
        assert result['shortage_proof']['minimum'] == expected - 2
        assert shortage_only.verified(data, result)
        if desired:
            assert names.index('desired_coverage') > 1
    else:
        assert 'shortage_only' not in names and 'shortage_proof' not in result


def test_expired_policy_stops_open_ended_shortage_windows(staffing_case):
    data, _ = snapshot(staffing_case)
    policy, = [p for p in data['policies'] if p['definition']['rule'].get('shortage_only')]
    data['policies'] = [policy]
    policy['definition']['rule'].update(starts_on='2026-09-27', ends_on=None, repeat=True,
                                        window_alignment='fixed', window_days=7)
    policy['ends_on'] = data['workspace']['starts_on']
    result = cp_sat.generate(data, 5)
    assert result['status'] == 'candidate_feasible', result.get('message')
    assert 'shortage_proof' not in result and 'shortage_only' not in [r['name'] for r in result['objectives']]
    assert generation.effective_engine(data, 'legacy') == 'legacy'
    assert not shortage_only.required(data)
    policy['ends_on'] = None
    assert generation.effective_engine(data, 'legacy') == 'cp_sat'
    assert shortage_only.required(data)


def test_worker_routes_legacy_to_proof_and_applies_whole_solution(staffing_case):
    h, w, people, _ = staffing_case
    job = create(h, w, scope('person_ids', *people))
    assert h.process_jobs(solver_workers=1)
    with transaction(h.app.state.engine) as db:
        saved = db.get(m.Job, job['id'])
        assert saved.status == 'succeeded', saved.error
        assert saved.input_snapshot['generation_engine'] == 'cp_sat'
        assert saved.result['shortage_proof']['minimum'] == 1
        assert shortage_only.verified(saved.input_snapshot, saved.result)
        original = deepcopy(saved.result)
        frozen = deepcopy(saved.input_snapshot)
    subset = h.command('coordinator', 'generation.apply', {'workspace_id': w['id'], 'job_id': job['id'],
        'addition_indexes': [0], 'reason': 'Apply a single duty'}, revision=w['revision'], status=409)
    assert subset['error']['code'] == 'STALE_INPUTS'
    with transaction(h.app.state.engine, write=True) as db:
        saved = db.get(m.Job, job['id'])
        saved.result = {key: value for key, value in original.items() if key != 'shortage_proof'}
    assert apply(h, w, job, status=409)['error']['code'] == 'NO_CANDIDATE'
    assert not any(shift['participants'] for shift in h.snapshot(w)['shifts'])
    with transaction(h.app.state.engine, write=True) as db:
        saved = db.get(m.Job, job['id'])
        saved.result = original
        saved.input_snapshot = {**frozen, 'generation_session_ids': frozen['focus_ids'][:-1]}
    assert apply(h, w, job, status=409)['error']['code'] == 'NO_CANDIDATE'
    assert not any(shift['participants'] for shift in h.snapshot(w)['shifts'])
    with transaction(h.app.state.engine, write=True) as db:
        db.get(m.Job, job['id']).input_snapshot = frozen
    applied = apply(h, w, job)['workspace']
    assert Counter(p['person_id'] for shift in h.snapshot(applied)['shifts']
                   for p in shift['participants']) == {people[0]: 3, people[1]: 2}


@pytest.mark.parametrize('changes', [
    {'severity': 'advisory'}, {'exception_allowed': True},
    {'rule': quota(metric='scheduled_hours')}, {'rule': quota(comparison='minimum', maximum_amount=None)},
    {'rule': quota(target_amount=3)}, {'rule': quota(shortage_only='true')},
    {'rule': quota(maximum_amount=2, paired_windows={
        'date_set_id': '00000000-0000-0000-0000-000000000001',
        'leave_type_id': '00000000-0000-0000-0000-000000000002'})}])
def test_opt_in_needs_mandatory_duty_bounds(changes):
    with pytest.raises(ValidationError):
        PolicyDefinition.model_validate({'rule': quota(), **changes})
    old = PolicyDefinition.model_validate({'rule': quota(shortage_only=False)}).model_dump(mode='json')
    assert 'shortage_only' not in old['rule']


def test_separate_occurrence_credits_cannot_hide_extra_duties():
    from tests.test_occurrence_quotas import PERIOD, RULE, policy, rota
    rule = {**RULE, 'amount': 1, 'shortage_only': True}
    data = rota([4, 5, 6])
    data['policies'] = [policy('Occurrence', rule)]
    assert shortage_only.counted_extras(evaluate(data)) == 2
    with pytest.raises(ValidationError, match='separate duties per occurrence'):
        BlockQuota.model_validate({**rule, 'independent_minimum': True})

    def definition(**period):
        return {'rule': {'kind': 'catalogue', 'catalogue_version': 2, 'id': 'workload_limit', 'on': True, 'lines': [{
            'id': data['policies'][0]['id'], 'measure': 'duties', 'period': {**PERIOD, 'repeat': True, 'starts_on': RULE['starts_on'], **period},
            'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 3, 'level': 'mandatory'}},
            'settings': {'block_quota': {'shortage_only': True}}}]}}
    PolicyDefinition.model_validate(definition())
    with pytest.raises(ValidationError, match='separate duties per occurrence'):
        PolicyDefinition.model_validate(definition(independent_minimum=True))


def test_shortage_cannot_override_leave_or_caps(staffing_case):
    data, (first, second) = snapshot(staffing_case)
    ordered = sorted(data['shifts'], key=lambda s: s['start'])
    data['availability'].append({'id': 'absence', 'person_id': first, 'kind': 'approved_leave',
                                 'start': ordered[0]['start'], 'end': ordered[1]['end']})
    result = generation.generate(data, 5)
    assert result['shortage_proof']['minimum'] == 1
    booked = {a['shift_id']: a['participant']['person_id'] for a in result['additions']}
    assert [booked[s['id']] for s in ordered] == [second, second, first, first, first]
    data['availability'][0]['end'] = ordered[2]['end']
    strict = cp_sat.generate(data, 5)
    assert strict['status'] == 'requirements_conflict'
    assert strict['solver_status'] == 'INFEASIBLE' and 'shortage_proof' not in strict
    diagnostic = cp_sat.generate(data, 5, diagnostic_proposal=True)
    assert diagnostic['status'] == 'candidate_with_gaps'
    assert Counter(a['participant']['person_id'] for a in diagnostic['additions']) == {first: 2, second: 2}
    assert [f['code'] for f in diagnostic['validation']['findings'] if f['severity'] == 'error'] == ['COVERAGE_GAP']
    assert not shortage_only.verified(data, diagnostic)


def test_feasible_without_optimality_cannot_certify_even_zero(staffing_case, monkeypatch):
    data, _ = snapshot(staffing_case, 4)
    original = SolverControl.solve
    stages = []

    def incomplete(self, solver, model, tier):
        status = original(self, solver, model, tier)
        if isinstance(tier, int):
            stages.append(self.context['objective_names'][tier])
            if stages[-1] == 'shortage_only':
                assert status == cp_model.OPTIMAL
                return cp_model.FEASIBLE
        return status

    monkeypatch.setattr(SolverControl, 'solve', incomplete)
    result = cp_sat.generate(data, 5)
    assert stages[-1] == 'shortage_only'
    assert result['status'] == 'needs_more_time' and result['additions'] == []
    assert not result['objectives'][1]['proven_optimal'] and result['objectives'][1]['search_status'] == 'FEASIBLE'
    assert 'shortage_proof' not in result


def test_proof_is_for_this_scope_and_these_edits_only(staffing_case):
    data, people = snapshot(staffing_case)
    result = cp_sat.generate(data, 5)
    assert shortage_only.verified(data, result)
    for changed in ({'fingerprint': 'new'}, {'generation_scope': scope('person_ids', people[0])},
                    {'generation_session_ids': data['focus_ids'][:-1]}, {'generation_engine': 'legacy'}):
        assert not shortage_only.verified({**data, **changed}, result)
    for change in ({'additions': result['additions'][1:]}, {'minimum_repair': {'added': 1}},
                   {'required_cover_repair': {'moved': 1}}, {'checkpointed': True}, {'shortage_proof': {}},
                   {'objectives': [result['objectives'][0], {**result['objectives'][1], 'search_status': 'FEASIBLE'}]}):
        assert not shortage_only.verified(data, {**result, **change})
    for flags in ({}, {'_greedy_required_cover': True, '_greedy_placements': set()}):
        probe = cp_sat.generate({**data, **flags}, 5, feasibility_only=True)
        assert probe['status'] == 'candidate_feasible' and not shortage_only.verified(data, probe)


def test_workload_catalogue_requires_both_mandatory_numbers(staffing_case):
    from tests.test_rule_lines import line, person, rule
    data, (first, second) = snapshot(staffing_case)
    block = {'metric': 'duties', 'starts_on': '2026-10-04', 'ends_on': '2026-10-11'}
    settings = {'block_quota': {**block, 'shortage_only': True}}
    first_line = line(who=person(first), numbers={'min': {'value': 2}, 'max': {'value': 3}}, settings=settings)
    second_line = line(who=person(second), numbers={'min': {'value': 2}, 'max': {'value': 2}},
                       settings={'block_quota': block})
    policy = rule('workload_limit', first_line, second_line, department_id=data['workspace']['department_id'])
    policy['definition']['rule']['catalogue_version'] = 2
    valid = PolicyDefinition.model_validate(policy['definition'])
    data['policies'] = [{**policy, 'definition': valid.model_dump(mode='json')}]
    result = cp_sat.generate(data, 5)
    assert result['status'] == 'candidate_feasible', result.get('issues', result.get('message'))
    assert result['shortage_proof']['minimum'] == 1
    assert shortage_only.verified(data, result)
    first_line['numbers']['max']['level'] = 'high'
    with pytest.raises(ValidationError, match='mandatory quota'):
        PolicyDefinition.model_validate(policy['definition'])


def test_rebalance_keeps_manual_and_locked_duties(staffing_case):
    from tests.test_finding_causes import uid
    data, (first, second) = snapshot(staffing_case, 4)
    data['generation_scope']['protection'] = 'rebalance_selected'
    data['generation_options'] = {'mode': 'rebalance'}
    for i, shift in enumerate(data['shifts'][:3]):
        shift['locked'] = i == 0
        shift['participants'] = [{'id': uid(shift['id']), 'person_id': first, 'shift_id': shift['id'],
            'start': shift['start'], 'end': shift['end'], 'fixed': False, 'revision': 1,
            'participation': 'staff', 'overtime': False, 'source': 'auto_schedule' if i == 0 else 'manual'}]
    result = cp_sat.generate(data, 5)
    assert result['status'] == 'candidate_feasible', result.get('message')
    assert result['removals'] == [] and result['shortage_proof']['minimum'] == 1
    assert [row['participant']['person_id'] for row in result['additions']] == [second, second]

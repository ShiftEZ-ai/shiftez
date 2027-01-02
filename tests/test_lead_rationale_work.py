"""One explanation reads today's facts and does not rescan every rule for each candidate."""
from copy import deepcopy

from packages.contracts.schemas import PolicyDefinition
from packages.domain import leadership
from packages.domain.candidate_evidence import candidate_evidence
from packages.domain.conditions import EvaluationSnapshot, resolved_rule_context
from packages.domain.solver_diagnostics import explain_seniority_and_rotation_decisions
from packages.domain.solver_summary import summarise
from tests.test_solver_rationale_truth import _id, _lead_world, _seat, _tiers


def _duties(people='abcd'):
    a, b, c = (_id(f'lead-{name}') for name in 'abc')
    data = _lead_world(
        people=people, second=True, selection_order=_tiers('Senior', 'Fellow'),
        categories={p: 'Fellow' if p in ('a', 'd') else 'Senior' for p in people},
        availability=[{'id': _id('away'), 'person_id': b, 'kind': 'approved_leave',
                       'start': '2027-01-04T00:00:00+00:00', 'end': '2027-01-05T00:00:00+00:00',
                       'reason': 'PRIVATE_REASON'}])
    data['rotations'] = [{'id': _id('rotation'), 'person_id': c, 'department_available': False,
                          'starts_on': '2027-01-05', 'ends_on': '2027-01-06'}]
    for shift in data['shifts']:
        shift['participants'] = [_seat(shift, a, team_lead=True)]
    data['policies'].append({
        'id': _id('limit'), 'name': 'Protected', 'department_id': _id('dept-1'),
        'revision': 1, 'status': 'active', 'active': True, 'kind': 'restriction', 'ends_on': '2027-01-05',
        'definition': PolicyDefinition.model_validate({
            'scope': {'person_id': b}, 'severity': 'mandatory', 'strength': 'medium',
            'rule': {'kind': 'restriction'}}).model_dump(mode='json')})
    return resolved_rule_context(data)


def test_full_policy_scans_do_not_grow_with_the_candidate_pool():
    class Policies(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    def scans(people):
        data = _duties(people)
        policies = data['policies'] = data['_active_policies'] = Policies(data['policies'])
        decisions = leadership.lead_decision_rationale(data)
        assert [len(row['skipped']) for row in decisions] == [len(people) - 1] * 2
        return policies.scans

    assert scans('abcdefghijkl') == scans('abc')


def test_lead_diagnostics_and_summary_keep_ordered_dated_reasons(monkeypatch):
    data = _duties()
    before = deepcopy(data)
    checks = []
    data['_check_budget'] = lambda: checks.append(True)
    decisions = leadership.lead_decision_rationale(data)
    assert len(checks) == len(data['shifts'])
    assert 'PRIVATE_REASON' not in str(decisions)
    first, second = decisions
    for row in decisions:
        assert row['selected'][0]['matched_tier_label'] == 'Fellow'
        assert {p['person_id']: p['matched_tier_label'] for p in row['skipped']} == {
            _id('lead-b'): 'Senior', _id('lead-c'): 'Senior', _id('lead-d'): 'Fellow'}

    def reasons(row, name):
        return next(p['reasons'] for p in row['skipped'] if p['person_id'] == _id(f'lead-{name}'))

    assert reasons(first, 'b') == [
        {'code': 'UNAVAILABLE', 'category': 'leave', 'message': 'unavailable (leave or absence)'},
        {'code': 'RESTRICTION', 'category': 'restriction', 'rule_id': _id('limit'), 'message': 'restricted by Protected'}]
    assert [r['code'] for r in reasons(second, 'b')] == ['NOT_ASSIGNED']
    assert [r['code'] for r in reasons(second, 'c')] == ['EXTERNAL_ROTATION']
    del data['_check_budget']
    assert data == before
    assert explain_seniority_and_rotation_decisions(data)['lead_decisions'] == decisions
    validation = {'valid': True, 'findings': [], 'coverage': [
        {'shift_id': s['id'], 'start': s['start'], 'end': s['end'], 'required': 1,
         'available_eligible': 1, 'status': 'covered'} for s in data['shifts']]}
    assert summarise(data, validation, [], set(data['focus_ids']))['lead_decisions'] == decisions

    # Compare the complete payload with the plain, unindexed evaluation.
    def uncached(facts):
        facts.pop('_restriction_index_cache', None)
        return facts

    monkeypatch.setattr(leadership, 'EvaluationSnapshot', uncached)
    assert leadership.lead_decision_rationale(data) == decisions


def test_changed_facts_with_the_same_ids_ignore_old_preparation_and_keep_it_intact():
    b, c = _id('lead-b'), _id('lead-c')
    data = EvaluationSnapshot(_duties())
    leadership.prepare(data)
    data.update(_restriction_index_cache={}, _candidate_absence_cache={}, _qualification_failures_cache={},
                _line_index_cache={}, _candidate_evidence_cache={}, _candidate_evidence_policy_source=data['policies'])
    for shift in data['shifts']:
        for pid in (b, c):
            candidate_evidence(data, pid, shift)
    before = deepcopy(data)
    original = leadership.lead_decision_rationale(data)
    assert data == before
    data['availability'] = [{**data['availability'][0], 'person_id': c}]
    data['eligibilities'] = [{**r, 'ends_on': '2027-01-05'} if r['person_id'] == b else r for r in data['eligibilities']]
    room, parent = _id('lead-loc'), _id('parent')
    live = {room: {**data['locations'][room], 'parent_id': parent}, parent: {'id': parent, 'parent_id': None}}
    data['_current_safety_scope_inputs'] = {'locations': live}
    data['policies'] = deepcopy(data['policies'])
    data['policies'][-1]['definition']['scope'].update(location_id=parent, _current_safety_scope=True, person_id=c)
    before = deepcopy(data)
    changed = leadership.lead_decision_rationale(data)
    assert data == before
    assert changed != original
    assert changed == leadership.lead_decision_rationale({
        k: v for k, v in data.items() if not k.startswith('_') or k == '_current_safety_scope_inputs'})
    assert [{p['person_id']: [r['code'] for r in p['reasons']] for p in row['skipped'] if p['person_id'] in (b, c)}
            for row in changed] == [{b: ['NOT_ASSIGNED'], c: ['UNAVAILABLE', 'RESTRICTION']},
                                    {b: ['ELIGIBILITY_MISSING'], c: ['EXTERNAL_ROTATION']}]
    data['_current_safety_scope_inputs'] = {'locations': data['locations']}
    assert 'RESTRICTION' not in str(leadership.lead_decision_rationale(data))

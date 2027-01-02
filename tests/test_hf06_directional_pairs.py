from datetime import UTC, datetime

import pytest

from packages.domain import validation
from packages.contracts.schemas import Conditions
from packages.domain.conditions import EvaluationSnapshot
from tests import rota_strategies as rota


def row(sid, service):
    shift = {'id': sid, 'assignment_type_id': 'type', 'service_ids': [service]}
    return shift, {'overtime': False}, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 16, tzinfo=UTC)


def policy(**rule):
    return {'status': 'active', 'department_id': 'dept', 'definition': {
        'scope': {'service_ids': ['service-a', 'service-b']},
        'rule': {'kind': 'min_rest', 'hours': 11, **rule},
    }}


def test_directional_match_defaults_to_any_target_and_is_not_reversed(monkeypatch):
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: (
        not scope or shift['service_ids'][0] in {c.values[0] for c in Conditions.model_validate(scope['conditions']).conditions}))
    data = {'organisation': {'timezone': 'UTC'}}
    previous, nxt = row('from', 'service-a'), row('to', 'service-c')
    assert validation.pair_matches(data, policy(from_where={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['service-a']}]}), 'person', previous, nxt)
    assert not validation.pair_matches(data, policy(from_where={'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['service-a']} ]}), 'person', nxt, previous)


def test_directional_match_can_narrow_target_scope(monkeypatch):
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: (
        shift['service_ids'][0] in {c.values[0] for c in Conditions.model_validate(scope['conditions']).conditions}))
    target = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['service-a']}]}
    data = {'organisation': {'timezone': 'UTC'}}
    previous, service_c = row('from', 'service-a'), row('to-c', 'service-c')
    service_a = row('to-a', 'service-a')
    assert not validation.pair_matches(data, policy(from_where=target, to_where=target), 'person', previous, service_c)
    assert validation.pair_matches(data, policy(from_where=target, to_where=target), 'person', previous, service_a)


def test_directional_match_keeps_external_and_next_day_target_unrestricted(monkeypatch):
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: True)
    data = {'organisation': {'timezone': 'UTC'}}
    source = row('source', 'service-a')
    external = ({'id': 'external:e1'}, {}, datetime(2026, 1, 2, 4, tzinfo=UTC), datetime(2026, 1, 2, 12, tzinfo=UTC))
    assert validation.pair_matches(data, policy(from_where={'match': 'all', 'conditions': []}), 'person', source, external)


def test_directional_schema_rejects_person_conditions():
    bad = {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': ['p1']}]}
    from packages.contracts.schemas import MinRest
    try:
        MinRest.model_validate({'kind': 'min_rest', 'hours': 11, 'from_where': bad})
    except ValueError:
        return
    raise AssertionError('person conditions must not be accepted in directional scopes')


def test_directional_rest_after_series_uses_four_tuple_pairs(monkeypatch):
    from datetime import date, timedelta
    from packages.domain.patterns import breaches
    monkeypatch.setattr(validation, 'pair_matches', lambda *args: True)
    def shift(sid, kind):
        return {'id': sid, 'assignment_type_id': kind, 'service_ids': ['service-a']}
    participant = {'overtime': False}
    rows = [(date(2026, 1, 1), shift('a', 'from'), participant, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, 8, tzinfo=UTC)),
            (date(2026, 1, 3), shift('b', 'to'), participant, datetime(2026, 1, 3, tzinfo=UTC), datetime(2026, 1, 3, 8, tzinfo=UTC))]
    rule = {'kind': 'shift_succession', 'mode': 'rest_after_series', 'from_type_ids': ['from'],
            'series_length': 1, 'rest_days': 2}
    assert breaches(rule, {date(2026, 1, 1): {'from'}, date(2026, 1, 3): {'to'}},
                    pair_rows=rows, data={'organisation': {'timezone': 'UTC'}},
                    policy={'definition': {'rule': rule}}, pid='p')


def test_directional_hidden_gap_does_not_let_intermediate_duty_hide_rest(monkeypatch):
    from packages.domain.validation import workload_gaps
    monkeypatch.setattr(validation, 'safety_scope_inputs', lambda data, rule: data)
    monkeypatch.setattr(validation, 'policy_applies', lambda data, pol, pid, shift, start, end: True)
    monkeypatch.setattr(validation, 'session_matches', lambda data, scope, shift: (
        shift.get('service_ids', [None])[0] == next(iter(scope['conditions']['conditions'][0]['values']))))
    def duty(sid, service, start, end):
        return ({'id': sid, 'assignment_type_id': sid, 'service_ids': [service], 'location_id': None},
                {'overtime': False}, start, end)
    a = duty('a', 'service-a', datetime(2026, 1, 1, 0, tzinfo=UTC), datetime(2026, 1, 1, 8, tzinfo=UTC))
    c = duty('c', 'service-c', datetime(2026, 1, 1, 8, 30, tzinfo=UTC), datetime(2026, 1, 1, 9, tzinfo=UTC))
    b = duty('b', 'service-b', datetime(2026, 1, 1, 10, tzinfo=UTC), datetime(2026, 1, 1, 18, tzinfo=UTC))
    rule = {'kind': 'min_rest', 'hours': 11, 'from_where': {'match': 'all', 'conditions': [
        {'field': 'service_ids', 'op': 'any', 'values': ['service-a']}]},
        'to_where': {'match': 'all', 'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': ['service-b']}]}}
    policy_data = {'organisation': {'timezone': 'UTC'}, 'policies': [], 'shifts': []}
    policy_data['policies'] = []
    policy_obj = {'definition': {'scope': {}, 'rule': rule}}
    gaps = list(workload_gaps(policy_data, rule, [a, c, b], {'a'}, lambda row: True,
                              policy=policy_obj, pid='p'))
    assert [(gap['previous']['id'], gap['current']['id']) for gap in gaps] == [('a', 'b')]


@pytest.mark.parametrize('scope,mismatch', [
    ({'service_ids': ['service-a']}, {'service_ids': ['service-c']}),
    ({'assignment_type_id': 'type'}, {'assignment_type_id': 'other'}),
])
def test_scoped_source_needs_a_typed_duty_in_the_rules_department(scope, mismatch):
    target = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': ['service-b']}]}
    scoped = policy(to_where=target)
    scoped['definition']['scope'] = scope
    source, dest = row('source', 'service-a'), row('target', 'service-b')
    other = ({**source[0], 'id': 'other', **mismatch}, *source[1:])
    facts = {'organisation': {'timezone': 'UTC'}, 'types': {'type': {'department_id': 'dept'}, 'other': {'department_id': 'dept'}}}
    for view in (dict, EvaluationSnapshot):
        data = view(facts)
        assert validation.pair_matches(data, scoped, 'person', source, dest)
        assert not validation.pair_matches(data, scoped, 'person', other, dest)
        for fields in ({}, {'service_ids': [], 'location_id': None}):
            external = ({'id': 'external:other', **fields}, {}, *source[2:])
            assert not validation.pair_matches(data, scoped, 'person', external, dest)
        missing = view({**facts, 'types': {'type': {}}})
        assert not validation.pair_matches(missing, scoped, 'person', source, dest)


@pytest.mark.parametrize('scope', [{'service_ids': [rota.CLINIC]}, {'assignment_type_id': rota.uid('day')}])
@pytest.mark.parametrize('rule', [
    {'kind': 'min_rest', 'hours': 17},
    {'kind': 'forbidden_transition', 'from_type_ids': [rota.uid('day')], 'to_type_ids': [rota.uid('day')]},
])
@pytest.mark.parametrize('other,side,rest_error,transition_error', [
    ('external before', 'to_where', None, None),
    ('external before', 'from_where', None, None),
    ('external after', 'to_where', None, None),
    ('external after', 'from_where', 'MIN_REST', 'EXTERNAL_CLASSIFICATION_UNKNOWN'),
    ('internal before', 'to_where', 'MIN_REST', 'FORBIDDEN_TRANSITION'),
])
def test_external_commitment_on_either_side_of_a_scoped_rule(scope, rule, other, side, rest_error, transition_error):
    """An external duty cannot match a scoped side, but it still counts as an unrestricted target."""
    from packages.domain import cp_sat, generation

    case = {'zone': 'Etc/UTC', 'first': '2027-06-15', 'people': 1, 'duties': [[0, 'day']],
            'cover': {'day': [1, 1]}, 'placed': [], 'rules': [], 'leave': []}
    data = rota.snapshot({**case, 'neighbours': [[-1, 'day', 0]] if other == 'internal before' else []})
    where = {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [rota.CLINIC]}]}
    data['policies'] = [rota.policy('Scoped pair', {**rule, side: where}, scope)]
    pid, sid = rota.uid('p0'), rota.uid('d0')
    if other != 'internal before':
        start, end = rota.duty_times(case, [-1 if other == 'external before' else 1, 'day'])
        data['availability'] = [{'id': rota.uid('elsewhere'), 'person_id': pid, 'kind': 'external_commitment',
                                 'start': start.isoformat(), 'end': end.isoformat()}]
    code = rest_error if rule['kind'] == 'min_rest' else transition_error
    blocked = code is not None
    exact = cp_sat.generate(data, 5, deterministic=True)
    greedy = generation.generate(data, 5, deterministic=True)
    assert exact['solver_status'] == ('INFEASIBLE' if blocked else 'OPTIMAL')
    assert greedy['status'] == ('candidate_with_gaps' if blocked else 'candidate_feasible')
    assert 'required_cover_repair' not in greedy
    for result in (exact, greedy):
        assert [(a['shift_id'], a['participant']['person_id']) for a in result['additions']] == ([] if blocked else [(sid, pid)])
    checked = validation.evaluate(rota.with_places(data, {(sid, pid)}))
    assert [(f['code'], f['severity']) for f in checked['findings']] == ([(code, 'error')] if blocked else [])


def test_activated_service_scope_allows_a_duty_after_unclassified_external_work(h):
    service, typ = h.seed['services'][0], h.seed['type']
    h.policy({'kind': 'forbidden_transition', 'from_type_ids': [typ], 'to_type_ids': [typ],
              'to_where': {'match': 'all', 'conditions': [{'field': 'service_ids', 'op': 'any', 'values': [service]}]}},
             {'service_ids': [service]})
    h.command('coordinator', 'availability.record', {
        'person_id': h.seed['people'][0], 'kind': 'external_commitment', 'private_reason': 'Synthetic duty',
        'start': '2026-10-04T08:00:00+02:00', 'end': '2026-10-04T16:00:00+02:00',
    })
    workspace = h.shift(h.workspace(), '2026-10-05T08:00:00+02:00', '2026-10-05T12:00:00+02:00')['workspace']
    data = h.snapshot(workspace)
    assert data['shifts'][0]['participants'][0]['person_id'] == h.seed['people'][0]
    assert not {f['code'] for f in validation.evaluate(data)['findings']} & {
        'FORBIDDEN_TRANSITION', 'EXTERNAL_CLASSIFICATION_UNKNOWN'}


def test_directional_external_commitment_cp_sat_matches_validator(h, monkeypatch):
    import copy

    from packages.domain.cp_sat import generate

    person = h.seed['people'][0]
    duty_type = h.configure('assignment_types', {'name': 'HF06 directional source', 'starts_on': '2020-01-01',
        'definition': {'requirements': [{'minimum': 1, 'maximum': 1}]}})['record']
    start, end = '2026-10-04T08:00:00+00:00', '2026-10-04T16:00:00+00:00'
    workspace = h.shift(h.workspace(), start=start, end=end, people=[person], typ=duty_type['id'])['workspace']
    h.command('coordinator', 'availability.record', {
        'person_id': person, 'kind': 'external_commitment',
        'start': '2026-10-05T08:00:00+00:00', 'end': '2026-10-05T16:00:00+00:00',
        'private_reason': 'Synthetic external duty',
    })
    h.policy({
        'kind': 'forbidden_transition', 'from_type_ids': [duty_type['id']], 'to_type_ids': [duty_type['id']],
        'from_where': {'match': 'all', 'conditions': [
            {'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]}]},
    })
    data = h.snapshot(workspace)
    witness = copy.deepcopy(data)
    shift = witness['shifts'][0]
    shift['participants'] = [{
        'id': 'synthetic-participation', 'person_id': person, 'shift_id': shift['id'],
        'start': shift['start'], 'end': shift['end'], 'participation': 'regular',
        'overtime': False, 'revision': 1,
    }]
    findings = {finding['code'] for finding in validation.evaluate(witness)['findings']}
    assert 'EXTERNAL_CLASSIFICATION_UNKNOWN' in findings

    import packages.domain.cp_sat as cp_sat
    external_pairs = []
    original_pair_matches = cp_sat.pair_matches

    def track_pair_matches(pair_data, pair_policy, pair_pid, previous, current):
        if previous[0].get('id', '').startswith('external:') or current[0].get('id', '').startswith('external:'):
            external_pairs.append((previous[0]['id'], current[0]['id']))
        return original_pair_matches(pair_data, pair_policy, pair_pid, previous, current)

    monkeypatch.setattr(cp_sat, 'pair_matches', track_pair_matches)
    generate(data, 5, feasibility_only=True)
    assert (shift['id'], 'external:' + next(row['id'] for row in data['availability'])) in external_pairs

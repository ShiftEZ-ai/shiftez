from datetime import UTC, datetime

from packages.domain import validation
from packages.contracts.schemas import Conditions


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

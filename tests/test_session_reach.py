"""The solver asks a rule about each person only where the duty itself can match; the model is unchanged."""
import gc
from collections import Counter
from copy import deepcopy

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat, cp_sat_workload
from packages.domain.conditions import COUNT_BUCKET, reads_count_buckets
from packages.domain.solver_control import SolverControl
from packages.domain.validation import policy_applies


def line(field, values, op='any'):
    return {'field': field, 'op': op, 'values': values}


def clinic_snapshot(h):
    """Two clinics over several days, with workload rules that look at people, clinics, places, days and hours."""
    first, second = h.seed['services'][:2]
    person, other = h.seed['people'][:2]
    workspace = h.workspace(start='2026-10-02', end='2026-10-12')
    for day in range(5, 8):
        for service in (0, 1):
            workspace = h.shift(workspace, start=f'2026-10-{day:02d}T08:00:00+02:00', people=[], service=service,
                                end=f'2026-10-{day:02d}T12:00:00+02:00')['workspace']
    category = h.snapshot(workspace)['memberships'][0]['category_id']
    duties, hours = {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}, {'kind': 'max_hours', 'hours': 9, 'window': 'week'}
    h.policy(duties, {'service_ids': [first]})
    h.policy(hours, {'category_ids': [category], 'service_ids': [second], 'weekdays': [0, 1, 2]})
    h.policy({**duties, 'maximum': 2}, {'conditions': {'match': 'any', 'conditions': [
        line('person_ids', [person]), line('service_ids', [second])]}})
    h.policy({**duties, 'maximum': 3}, {'conditions': {'match': 'all', 'conditions': [
        line('person_ids', [person], 'none'), line('service_ids', [first], 'none')]}})
    h.policy({**hours, 'hours': 20}, {'person_ids': [person, other], 'start_time': '09:00', 'end_time': '10:00'})
    return h.snapshot(workspace)


def prepare(data):
    options = GenerationOptions.model_validate(data.get('generation_options') or {})
    prepared = cp_sat._prepare(data, 30, 1, SolverControl(), options, False, False)
    assert 'model' in prepared, prepared.get('status')
    return prepared


def test_session_reach_skips_people_and_keeps_the_model_byte_for_byte(h, monkeypatch):
    data = clinic_snapshot(h)
    before = deepcopy(data)

    def run(reach=None):
        asked = Counter()

        def counted(snapshot, policy, pid, shift, a, b):
            asked[policy['id']] += 1
            return policy_applies(snapshot, policy, pid, shift, a, b)
        with monkeypatch.context() as patch:
            patch.setattr(cp_sat_workload, 'policy_applies', counted)
            if reach is not None:
                patch.setattr(cp_sat, 'session_reach', reach)
                patch.setattr(cp_sat_workload, 'session_reach', reach)
            return prepare(data), asked

    new, once = run()
    full, each = run(lambda _: lambda policy, shift, a, b: True)

    assert str(new['model'].proto) == str(full['model'].proto)
    assert new['evidence'] == full['evidence'] and new['result'] == full['result']
    assert new['data']['_solver_provenance'] == full['data']['_solver_provenance']
    # One clinic of two: half the duties are never asked about, for any person.
    first = next(p['id'] for p in data['policies'] if p['definition']['scope'].get('service_ids') == [h.seed['services'][0]])
    assert each[first] and once[first] * 2 == each[first]
    assert data == before


def test_session_reach_refuses_only_duties_nobody_matches(h):
    data = prepare(clinic_snapshot(h))['data']
    reaches, refused = cp_sat.session_reach(data), 0
    for policy in data['policies']:
        for shift in data['shifts']:
            a, b = cp_sat.aware(shift['start']), cp_sat.aware(shift['end'])
            matched = any(policy_applies(data, policy, pid, shift, a, b) for pid in data['people'])
            assert reaches(policy, shift, a, b) or not matched, policy['definition']['scope']
            refused += not reaches(policy, shift, a, b)
    assert refused
    # A count bucket is read even without a person, so it is never a reason to skip anybody.
    bucket = line(COUNT_BUCKET, ['anything'])
    for lines in ([bucket], [{'match': 'any', 'conditions': [bucket]}]):
        tree = {'match': 'all', 'conditions': lines}
        policy = {**data['policies'][0], 'definition': {**data['policies'][0]['definition'], 'scope': {'conditions': tree}}}
        assert reads_count_buckets(tree) and reaches(policy, shift, a, b)


def test_people_facts_are_identified_once_per_duty(h, monkeypatch):
    """Eligibility of every person reads the same facts: their identity is not worked out again for each one."""
    from packages.domain import conditions
    data, calls, stages = clinic_snapshot(h), Counter(), []
    original, evidence = conditions._fact_token, cp_sat.candidate_evidence

    def token(facts):
        calls['during' if stages else 'other'] += 1
        return original(facts)

    def counted(*args):
        calls['evidence'] += 1
        stages.append(1)
        try:
            return evidence(*args)
        finally:
            stages.pop()
    monkeypatch.setattr(conditions, '_fact_token', token)
    monkeypatch.setattr(cp_sat, 'candidate_evidence', counted)
    prepare(data)
    assert calls['evidence'] >= len(data['shifts']) * 2
    assert calls['during'] == 0


def test_model_build_pauses_cycle_collection_and_restores_it(h, monkeypatch):
    data, seen = clinic_snapshot(h), []
    original = cp_sat._prepare

    def watched(*args, **kwargs):
        seen.append(gc.isenabled())
        result = original(*args, **kwargs)
        seen.append(gc.isenabled())
        return result
    monkeypatch.setattr(cp_sat, '_prepare', watched)
    was = gc.isenabled()
    assert cp_sat.generate(data, 5, feasibility_only=True, _on_model=lambda model: None)['status'] == 'model_ready'
    assert seen == [False, False] and gc.isenabled() == was

    def broken(*args, **kwargs):
        raise RuntimeError('synthetic')
    monkeypatch.setattr(cp_sat, '_prepare', broken)
    try:
        cp_sat.generate(data, 5, feasibility_only=True)
    except RuntimeError:
        pass
    assert gc.isenabled() == was

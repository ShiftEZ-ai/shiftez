"""The prepared solver's compact names must cite the exact canonical occurrence."""
import hashlib
import json
from copy import deepcopy
from datetime import date

import pytest

from packages.contracts.schemas import GenerationOptions
from packages.domain import cp_sat
from packages.domain.solver_control import SolverControl
from packages.domain.solver_provenance import policy_name, requirement
from tests.rota_strategies import snapshot

pytestmark = pytest.mark.unit


def inherited_policy():
    return {
        'id': 'copy', '_source_policy_id': 'original', 'revision': 3, '_fact_source': True,
        'name': 'Clinician "A\\B" — Ümlaut\n🩺', 'starts_on': '2027-03-01', 'ends_on': '2027-04-01',
        'count_bucket': [['service', 'svc-1']],
        'template_line': {'id': 'line-1', 'line': 2, 'slot': 'maximum+target'},
        '_catalogue_sources': {
            'copy:line-1': {'inherit': {'maximum': {'sources': ['b', 'a']}, 'target': {'sources': ['a']}}},
            'a': {'policy_id': 'source-a', 'id': 'line-Δ', 'line': 4},
            'b': {'policy_id': 'source-b', 'id': 'line-2', 'line': 5},
        },
        'definition': {'severity': 'mandatory', 'scope': {'service_ids': ['svc-1']},
                       'rule': {'kind': 'max_duties', 'maximum': 5, 'window': 'week'}},
    }


def test_constraint_names_and_occurrences_match_canonical_json_byte_for_byte():
    policy = inherited_policy()
    data = {'_policy_name_static': {}}
    override = {'line_id': 'override', 'line': 7, 'amount': 7.0, 'slot': 'target',
                'starts_on': None, 'ends_on': '2027-03-12', 'comparison': 'minimum', 'metric': 'hours'}
    for people, sessions, start, end, row in [
        (['p-1', 'p-2'], ['s-1'], None, None, override),
        ([], [], None, None, None),
        (['p-ascii-1'], ['s-2', 's-1', 's-1'], None, None, None),
        (['p-"quote"\\slash'], ['s-\t\x00'], '2027-03-01T08:00:00+00:00', '2027-03-01T12:00:00+00:00', None),
        (['p-üñîçødé'], ['s-ü', 's-a'], None, None, None),
        (['p-2', 'p-1', 'p-2'], ['s-1'], None, None, {'line_id': 'override', 'amount': 7}),
        (['p-2', 'p-1', 'p-2'], ['s-1'], None, None, None),
        (['p-🩺'], ['s-1'], date(2027, 3, 1), 'end"\\\n', {}),
    ]:
        args = dict(person_ids=people, session_ids=sessions, start=start, end=end, row=row)
        raw = policy_name(policy, **args)
        reference = json.loads(raw.removeprefix('policy:'))
        canonical = json.dumps(reference, sort_keys=True, separators=(',', ':'))
        assert raw == 'policy:' + canonical
        token = hashlib.sha256(canonical.encode()).hexdigest()
        header = {key: reference[key] for key in ('revision', 'line_id', 'line', 'slot')}
        header.update(rule_id='copy', ref=token)
        expected = 'policy:' + json.dumps(header, sort_keys=True, separators=(',', ':'))
        assert policy_name(policy, data=data, **args) == expected
        assert policy_name(policy, data={}, **args) == expected
        assert data['_solver_provenance'][token] == reference
        assert reference['rule_id'] == 'original' and reference['source_kind'] == 'fact'
        assert [s['rule_id'] for s in reference['sources']] == (
            ['source-a'] if row is override else ['source-a', 'source-b'])


def test_mutating_one_occurrence_cannot_change_another_or_the_policy():
    data = {'_policy_name_static': {}}
    policy = inherited_policy()
    original = deepcopy(policy)

    def occurrence(pid):
        return requirement(policy_name(policy, data=data, person_ids=[pid]), data)

    occurrence('warmup')
    first, second = occurrence('p1'), occurrence('p2')
    expected = deepcopy(second)
    first['sources'][0]['line'] = 100
    first['sources'].clear()
    first['count_bucket'][0].append('other')
    first['person_ids'].clear()
    first['session_ids'].append('s')
    assert second == expected
    assert occurrence('p3') == {**expected, 'person_ids': ['p3']}
    assert policy == original


def test_repeated_occurrences_do_not_reserialize_the_whole_rule(monkeypatch):
    policy = inherited_policy()
    data = {'_policy_name_static': {}}
    policy_name(policy, data=data, person_ids=['first'])
    original = json.JSONEncoder.iterencode
    repeated = []

    def record(encoder, value, *args, **kwargs):
        if isinstance(value, dict) and ('definition_hash' in value or 'ref' in value):
            repeated.append(value)
        return original(encoder, value, *args, **kwargs)

    monkeypatch.setattr(json.JSONEncoder, 'iterencode', record)
    policy_name(policy, data=data, person_ids=['second'])
    policy_name(policy, data=data, person_ids=['third'])
    assert len(data['_solver_provenance']) == 3
    assert not repeated


def test_prepared_rest_constraints_match_full_json_encoding(monkeypatch):
    rota = snapshot({'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 4,
                     'duties': [[0, 'late'], [1, 'day'], [2, 'late'], [3, 'day']],
                     'rules': [({'kind': 'min_rest', 'hours': 12}, None)],
                     'leave': [], 'cover': {'late': [1, None], 'day': [1, None]}, 'placed': []})
    original = deepcopy(rota)

    def prepare():
        return cp_sat._prepare(rota, 30, 1, SolverControl(), GenerationOptions(), False, False)

    def full_json(policy, *, data, **kwargs):
        registry = data.setdefault('_solver_provenance', {})
        return policy_name(policy, data={'_solver_provenance': registry}, **kwargs)

    prepared = prepare()
    monkeypatch.setattr(cp_sat, 'policy_name', full_json)
    canonical = prepare()
    assert str(prepared['model'].proto) == str(canonical['model'].proto)
    registry = prepared['data']['_solver_provenance']
    assert len(registry) == 8 and all(ref['rule_kind'] == 'min_rest' and ref['safety'] for ref in registry.values())
    assert list(registry.items()) == list(canonical['data']['_solver_provenance'].items())
    assert prepared['evidence'] == canonical['evidence']
    assert prepared['score_program'] == canonical['score_program']
    assert rota == original

"""Manifest and catalogue reuse must read the same facts as independent, cold resolution."""
import hashlib
import json
from copy import deepcopy
from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

from packages.domain import input_manifest as manifest, rule_lines, validation
from packages.domain.serialization import json_default


def test_canonical_fingerprint_and_shared_skill_selectors():
    sample = {'b': [1, 2.5, True, None, 'café', date(2026, 10, 5)], 'a': {'z': 'x', 'm': {'k': []}}}
    expected = json.dumps(sample, sort_keys=True, separators=(',', ':'), default=json_default)
    assert manifest._canonical(sample) == expected
    assert manifest.digest(sample) == hashlib.sha256(expected.encode()).hexdigest()
    assert manifest.digest_rows(iter([sample, sample])) == manifest.digest([sample, sample])

    shared = {'field': 'capability_ids', 'op': 'any', 'values': ['one']}
    inputs = [{'a': shared, 'b': shared, 'c': {'capability_id': 'two'}}]
    granted = {'one', 'two', 'three'}
    with patch.object(manifest, 'absolute_values', wraps=manifest.absolute_values) as values:
        assert manifest.skill_dependencies(inputs, granted) == {'one', 'two'}
        assert values.call_count == 1
    bucket = {'field': manifest.COUNT_BUCKET, 'values': [json.dumps([shared, []])]}
    assert manifest.skill_dependencies([bucket], granted) == {'one'}
    relative = {'field': 'capability_ids', 'value': {'kind': 'relative'}}
    assert manifest.skill_dependencies([relative], granted) == granted
    for op in ('empty', 'not_empty'):
        assert manifest.skill_dependencies([{'conditions': [{'field': 'capability_ids', 'op': op}]}], granted) == granted


def _policy(person='00000000-0000-4000-8000-000000000001'):
    dates = {'starts_on': '2026-10-01', 'ends_on': '2026-11-01'}
    settings = {'block_quota': {'metric': 'duties'}}
    lines = [
        {'id': 'line-all', **dates, 'settings': settings,
         'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'max': {'value': 4, 'level': 'mandatory'}}},
        {'id': 'line-person', **dates, 'settings': settings,
         'who': {'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [person]}]},
         'numbers': {'min': {'value': 2, 'level': None}, 'max': {'value': 3, 'level': 'mandatory'}}},
    ]
    return {'id': 'pol-1', 'department_id': 'd', 'name': 'Workload', 'status': 'active', 'active': True,
            'revision': 1, **dates, 'definition': {'scope': {}, 'severity': 'mandatory', 'rule': {
                'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'lines': lines}}}


def test_catalogue_expansion_reuses_groups_and_isolates_people():
    policy = _policy()
    before = deepcopy(policy)
    rule_lines._expanded.cache_clear()
    with (patch.object(rule_lines, '_by_number', wraps=rule_lines._by_number) as groups,
          patch.object(rule_lines, '_source_lines', wraps=rule_lines._source_lines) as sources):
        cold = rule_lines.expand(policy)
        warm = rule_lines.expand(policy)
        assert rule_lines.source_lines(policy) == cold[0]['_catalogue_sources']
        assert groups.call_count == sources.call_count == 1
    assert policy == before
    assert cold == warm and len(cold) == 4
    assert [row['definition']['rule']['amount'] for row in cold] == [1, 2, 4, 3]
    expected = deepcopy(warm)
    cold[0]['definition']['rule']['amount'] = 999
    cold[0]['definition']['scope'].clear()
    cold[0]['template_line'].clear()
    other = _policy('00000000-0000-4000-8000-000000000002')
    for original, copies in ((other, rule_lines.expand(other)), (policy, rule_lines.expand(policy))):
        person = original['definition']['rule']['lines'][1]['who']['conditions'][0]['values']
        assert copies[1]['definition']['scope']['person_ids'] == person
        assert copies[0]['definition']['scope']['conditions']['conditions'] == [
            {'field': 'person_ids', 'op': 'none', 'values': person}]
    assert rule_lines.expand(policy) == warm == expected


def test_clipped_quota_still_validates_its_complete_rolling_window():
    policy = _policy()
    policy['definition']['rule']['lines'][0]['settings']['block_quota']['window_days'] = 7
    before = deepcopy(policy)
    with patch.object(rule_lines, '_valid', wraps=rule_lines._valid) as validate:
        rule_lines._expanded.cache_clear()
        copies = rule_lines.expand(policy)
        assert validate.call_count == len(copies) == 4
    clipped = {**policy, 'ends_on': '2026-10-15'}
    assert {copy['definition']['rule']['ends_on'] for copy in rule_lines.expand(clipped)} == {'2026-10-15'}
    with pytest.raises(ValueError, match='complete rolling window'):
        rule_lines.expand({**policy, 'ends_on': '2026-10-05'})
    assert policy == before


def _definition(key):
    return {'requirements': [{'minimum': 1, 'capabilities': [{'capability_id': key, 'minimum': 1}]}],
            'required_programme_ids': [key]}


def _shift(snapshot, **changes):
    return {'id': 'one', 'workspace_id': 'draft', 'assignment_type_id': 'type', 'type_revision': 1,
            'start': '2026-10-05T08:00:00+02:00', 'end': '2026-10-05T12:00:00+02:00',
            'type_snapshot': snapshot, 'location_id': 'room', 'participants': [], **changes}


def _data():
    return {'organisation': {'timezone': 'Europe/Berlin', 'id': 'org'}, 'department': {'id': 'd'},
            'workspace': {'id': 'draft', 'status': 'draft', 'department_id': 'd', 'content_revision': 1,
                          'starts_on': '2026-10-01', 'ends_on': '2026-11-01'},
            'types': {'type': {'id': 'type', 'department_id': 'd', 'definition': _definition('current')}},
            'programme_memberships': [{'id': key, 'person_id': person, 'programme_id': key}
                                      for key, person in [('issued', 'p1'), ('prepared', 'p2'), ('current', 'p2')]]}


@pytest.mark.parametrize('variant', ['prepared', 'revision', 'published'])
def test_shared_snapshot_preserves_each_effective_definition(variant):
    data = _data()
    first = _shift({'definition': _definition('issued')})
    second = {**first, 'id': 'two'}
    if variant == 'published':
        data['operational'] = True
        second['workspace_id'] = 'published'
        expected = {'issued', 'current'}
    else:
        if variant == 'revision':
            second.update(id=first['id'], type_revision=2)
        data['_draft_type_safety'] = {validation.draft_type_safety_key(second): (_definition('prepared'), None)}
        expected = {'issued', 'prepared'}
    shifts = [first, second]
    oracle = [validation._effective_type_definition_view(data, s) for s in shifts]
    data['_line_index_cache'] = {}
    before = deepcopy((data, shifts))
    for order in (shifts, shifts[::-1]):
        definitions = list(manifest.duty_definitions(data, order * 2))
        assert definitions == (oracle if order is shifts else oracle[::-1])
        assert manifest.skill_dependencies(definitions, expected | {'unused'}) == expected
        assert manifest.required_programmes(data, order) == expected
        assert manifest.required_programmes(data, order, {'p1'}) == {'issued'}
        assert manifest.required_programmes(data, order, {'p2'}) == expected - {'issued'}
    assert (data, shifts) == before


def test_dated_rows_use_both_instants_including_the_repeated_hour():
    data = _data()
    snapshot = {'definition': {'maximum_duration_minutes': 480, 'requirements': [{
        'minimum': 1, 'from_minute': 60, 'to_minute': 120,
        'capabilities': [{'capability_id': 'partial', 'minimum': 1}]}]}}
    # Spring's skipped row must not turn this into a whole-duty definition on ordinary days.
    spring = _shift(snapshot, start='2026-03-29T01:00:00+01:00', end='2026-03-29T05:00:00+02:00')
    normal = _shift(snapshot, start='2026-03-28T01:00:00+01:00', end='2026-03-28T05:00:00+01:00')
    local = ZoneInfo('Europe/Berlin')
    repeated = datetime(2026, 10, 25, 2, 0, tzinfo=local)
    autumn = _shift(snapshot, start=repeated, end=datetime(2026, 10, 25, 5, 0, tzinfo=local))
    ending = _shift(snapshot, start=datetime(2026, 10, 25, 0, 0, tzinfo=local), end=repeated)
    for shifts in ([spring, normal], [autumn, {**autumn, 'start': repeated.replace(fold=1)}],
                   [ending, {**ending, 'end': repeated.replace(fold=1)}]):
        oracle = [validation._effective_type_definition_view(data, s) for s in shifts]
        assert oracle[0] != oracle[1]
        assert list(manifest.duty_definitions(data, shifts * 2)) == oracle
        assert manifest.skill_dependencies(oracle, {'partial'}) == {'partial'}


def test_programmes_keep_each_shifts_own_requirements_and_each_snapshots_current_definition():
    first = _shift({'definition': _definition('issued')})
    second = {**first, 'id': 'two', 'required_programme_ids': ['prepared']}
    data = {**_data(), 'operational': True}
    updated = {**data, 'types': {'type': {'definition': _definition('issued')}}}
    for snapshot, expected in ((data, 'current'), (updated, 'issued'), (data, 'current')):
        assert manifest.required_programmes(snapshot, [first, second]) == {expected, 'prepared'}
        assert manifest.required_programmes(snapshot, [first, first]) == {expected}
        assert list(manifest.duty_definitions(snapshot, [first, second])) == [_definition(expected)]


def test_temporary_snapshots_do_not_alias_recycled_identities():
    def shifts():
        for i in range(20):
            yield _shift({'definition': _definition(str(i))}, id=str(i))

    assert list(manifest.duty_definitions(_data(), shifts())) == [_definition(str(i)) for i in range(20)]


def _snapshot():
    first = _shift({'definition': _definition('issued')})
    return {**_data(), 'shifts': [first, {**first, 'id': 'two', 'workspace_id': 'published'}],
            'focus_ids': ['one', 'two'], 'operational': True, 'locations': {}, 'policies': [_policy()],
            'memberships': [{'id': 'm', 'department_id': 'd', 'person_id': 'p1', 'category_id': 'c'}],
            'grants': [{'id': 'g', 'person_id': 'p1', 'department_id': 'd', 'capability_id': 'issued'}],
            'capabilities': {'issued': {'id': 'issued', 'active': True}},
            '_duty_programmes': {'issued': {'id': 'issued', 'active': True}}}


def test_shared_and_independently_decoded_snapshots_have_identical_fingerprints():
    data = _snapshot()
    data['shifts'].extend([{**shift, 'id': shift['id'] + '-again'} for shift in data['shifts']])
    before = deepcopy(data)
    separate = json.loads(json.dumps(data))
    expected = manifest.manifest(separate, include_review=True)
    with patch.object(validation, '_stored_type_definition_view', wraps=validation._stored_type_definition_view) as read:
        actual = manifest.manifest(data, include_review=True)
        assert read.call_count == 4  # draft and published, once each per skills and programmes scan
    assert actual == expected
    assert {'capabilities:issued', '_duty_programmes:issued'} <= actual['sources'].keys()
    changed = {**data, 'types': {'type': {**data['types']['type'], 'definition': _definition('other')}}}
    revised = manifest.manifest(changed, include_review=True)
    for key in ('token', 'review_token'):
        assert actual[key] != revised[key]
    assert manifest.manifest(data, include_review=True) == actual
    assert data == before

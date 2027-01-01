"""Dated catalogue lines in the rule map, including their displayed order and assignment reach."""
from collections import Counter
from copy import deepcopy
import json

import pytest

from packages.domain import rule_map as mapping
from packages.domain.conditions import INHERITED_LEVEL
from .test_rule_lines import line, person, rule
from .test_rule_lines_inherit import n
from .test_rule_map import U, rule as primitive
from .test_rule_map_repeating_quotas import PERSON, rota


def test_display_reuses_dated_reach_before_leave_filtering_in_safety_order(monkeypatch):
    rest = rule('rest_between_duties', line(numbers={'min': n(8)}),
                line(numbers={'min': n(12)}, starts_on='2026-10-06'))
    leave = rule('keep_off', line(numbers={'apply': {'level': 'mandatory'}}, starts_on='2026-10-05'),
                 settings={'restriction': {'leave_buffer_days': 1, 'weekdays': list(range(7)),
                                           'start_time': '00:00', 'end_time': '24:00'}})
    duties = rule('duties_per_week', line(numbers={'min': n(2), 'max': n(6)}))
    data = rota(rest, leave, duties)
    data['availability'] = [{'id': 'leave', 'person_id': PERSON, 'kind': 'approved_leave',
                             'start': '2026-10-06T00:00:00+02:00', 'end': '2026-10-07T00:00:00+02:00'}]
    pristine = deepcopy(data)
    calls = Counter()
    project = mapping.person_side_scope

    def counted(scope):
        calls['scopes'] += 1
        return project(scope)

    monkeypatch.setattr(mapping, 'person_side_scope', counted)
    strict, buffered, bounds = mapping.rule_map(data)['rules']
    assert strict['severity'] == 'mandatory'
    assert strict['line_people'] == {pid: [[2, 7, 1], [0, 7, 0]] for pid in (PERSON, 'q')}
    assert buffered['line_people'] == {pid: [[1, 7, 0]] for pid in (PERSON, 'q')}
    assert buffered['people'] == {PERSON: [[1, 4]]}
    assert bounds['line_people'] == {pid: [[0, 7, 0]] for pid in (PERSON, 'q')}
    assert data == pristine
    # Two rest limits, one restriction and both duty bounds. Only the first bound displays the line.
    assert calls['scopes'] == 5


def department():
    data = rota()
    low, high = U('junior'), U('senior')
    data['categories'] = {key: {'active': True} for key in [low, high]}
    data['memberships'] = [
        {'person_id': pid, 'department_id': 'd', 'category_id': rank, 'starts_on': start, 'ends_on': end}
        for pid in (PERSON, 'q')
        for rank, start, end in ((low, '2020-01-01', '2026-10-07'), (high, '2026-10-07', None))]
    lines = []
    for i, shift in enumerate(data['shifts']):
        shift['service_ids'] = [U(f'clinic{i}')]
        where = {'conditions': [{'field': 'service_ids', 'values': shift['service_ids']}]}
        for rank, level in ((low, 'low'), (high, 'mandatory')):
            who = {'conditions': [{'field': 'category_ids', 'values': [rank]}]}
            lines.append(line(who=who, where=where, numbers={'max': n(8, level)}))
        lines.append(line(who=person(PERSON), where=where, numbers={'max': n(3, None)},
                          starts_on='2026-10-06', ends_on='2026-10-09'))
    data['policies'] = [rule('duties_per_week', *lines)]
    return data


def test_map_reads_only_relevant_person_segments_and_expands_once(monkeypatch):
    data = department()
    pristine = deepcopy(data)
    calls = Counter()
    segments, expand = mapping.scope_segments, mapping.active_rules

    def counted(view, scope, pid, *args, **kwargs):
        fields = {row.get('field') for row in (scope.get('conditions') or {}).get('conditions', ())}
        for segment in segments(view, scope, pid, *args, **kwargs):
            if INHERITED_LEVEL in fields:
                calls['inherited'] += 1
            if pid == 'q':
                calls['other'] += 1
            yield segment

    def expanded(*args, **kwargs):
        calls['expansions'] += 1
        return expand(*args, **kwargs)

    monkeypatch.setattr(mapping, 'scope_segments', counted)
    monkeypatch.setattr(mapping, 'active_rules', expanded)
    result = mapping.rule_map(data)
    [row] = result['rules']
    assert row['line_people'] == {
        PERSON: [[0, 2, 0], [5, 7, 1], [2, 3, 2], [3, 5, 2], [0, 2, 3], [5, 7, 4], [2, 3, 5], [3, 5, 5]],
        'q': [[0, 3, 0], [3, 7, 1], [0, 3, 3], [3, 7, 4]]}
    assert row['sessions'] == [0, 1] and row['days'] == [0, 5] and row['severity'] == 'mandatory'
    assert [(m['kind'], m['people'], m['days']) for m in result['markers']] == [
        ('narrower_line', [PERSON], [2, 3, 4])] * 2
    assert data == pristine
    # Two clinics × two strengths × two sides of the promotion inside the personal line.
    # The other person shares both rank scopes across clinics, split only by the promotion.
    assert calls == {'inherited': 8, 'other': 4, 'expansions': 1}


def test_group_and_person_exclusions_clinic_skills_and_overrides_keep_their_own_reach(monkeypatch):
    data = department()
    skill = U('skill')
    data['capabilities'][skill] = {'active': True}
    data['grants'] = [{'person_id': PERSON, 'department_id': 'd', 'capability_id': skill,
                       'service_id': data['shifts'][0]['service_ids'][0], 'starts_on': '2026-10-07'},
                      {'person_id': 'q', 'department_id': 'd', 'capability_id': skill,
                       'service_id': None, 'starts_on': '2026-10-08'}]
    who = {'conditions': [{'field': 'capability_ids', 'values': [skill]}]}
    mixed = rule('hours_per_week', line(numbers={'max': n(48)}), line(who=who, numbers={'max': n(40)}),
                 line(who=person(PERSON), starts_on='2026-10-09', numbers={'max': n(32)}))
    general = primitive(data, 'general', {'kind': 'max_duties', 'maximum': 5})
    own = primitive(data, 'own', {'kind': 'max_duties', 'maximum': 3}, {'person_id': PERSON},
                    overrides=[general['id']])
    cover = primitive(data, 'cover', {'kind': 'minimum_cover', 'minimum': 1}, {'conditions': who})
    data['policies'].extend([mixed, general, own, cover, {**own, 'id': U('other'), 'department_id': 'elsewhere'}])
    pristine = deepcopy(data)

    # Use the full person scopes and the entire workspace as the reference, with no cross-call reuse.
    with monkeypatch.context() as reference:
        reference.setattr(mapping, '_mask_exclusion', lambda *_: (None, None))
        reference.setattr(mapping, 'dated_span', lambda _, start, end, zone: (start, end))
        expected = mapping.rule_map(data)
        reach = mapping.rule_map(data, reach_only=True)
    masks = {}

    def store(token):
        return masks.setdefault(token, {})

    assert mapping.rule_map(data, reach_only=True, masks=store) == reach
    result = mapping.rule_map(data, masks=store)
    assert json.dumps(result) == json.dumps(expected)
    _, grouped, broad, narrow, coverage = result['rules']
    assert grouped['line_people'][PERSON] == [[0, 3, 0], [3, 5, 1], [5, 7, 2]]
    assert grouped['line_people']['q'] == [[0, 4, 0], [4, 7, 1]]
    assert broad['replaced'] == {PERSON: [[0, 7]]} and broad['overridden_by'] == [narrow['id']]
    assert coverage['sessions'] == [0, 1] and coverage['not_here'] == {PERSON: [1]}
    assert data == pristine


def group_department():
    data = department()
    lines = []
    for shift in data['shifts']:
        where = {'conditions': [{'field': 'service_ids', 'values': shift['service_ids']}]}
        who = {'conditions': [{'field': 'category_ids', 'values': [U('junior')]}]}
        lines.extend([line(where=where, numbers={'max': n(8)}),
                      line(where=where, who=who, starts_on='2026-10-05', ends_on='2026-10-10',
                           numbers={'max': n(4)})])
    data['policies'] = [rule('duties_per_week', *lines)]
    return data


def count_masks(monkeypatch):
    calls = Counter()
    segments = mapping.scope_segments

    def counted(view, scope, pid, *args, **kwargs):
        calls['all'] += 1
        if next(mapping._lines(scope.get('conditions'), {mapping.OUTRANKED}), None):
            calls['precedence'] += 1
        return segments(view, scope, pid, *args, **kwargs)

    monkeypatch.setattr(mapping, 'scope_segments', counted)
    return calls


def test_identical_group_exclusions_read_each_person_once_across_clinics(monkeypatch):
    data = group_department()
    pristine = deepcopy(data)
    masks = {}

    def store(token):
        return masks.setdefault(token, {})

    calls = count_masks(monkeypatch)
    result = mapping.rule_map(data, masks=store)
    [row] = result['rules']
    assert row['line_people'] == {
        pid: [[0, 1, 0], [3, 7, 0], [1, 3, 1], [0, 1, 2], [3, 7, 2], [1, 3, 3]]
        for pid in (PERSON, 'q')}
    assert row['sessions'] == [0, 1] and row['days'] == [0, 5]
    assert calls['precedence'] == 2
    assert len(store(mapping.mask_token(data))) == calls['all']
    assert data == pristine
    calls.clear()
    edited = deepcopy(data)
    edited['shifts'][0]['participants'] = []
    [reach] = mapping.rule_map(edited, reach_only=True, masks=store)['rules']
    assert reach['people'] == {PERSON: 127, 'q': 127} and reach['sessions'] == {0, 1}
    assert json.dumps(mapping.rule_map(data, masks=store)) == json.dumps(result)
    assert not calls


@pytest.mark.parametrize(('change', 'evaluations'), [
    ('same', 2), ('rank', 4), ('start', 4), ('end', 4), ('clinic skill', 4), ('personal', 5)])
def test_group_masks_match_full_scopes_in_display_and_reach(monkeypatch, change, evaluations):
    data = group_department()
    lines = data['policies'][0]['definition']['rule']['lines']
    second = lines[-1]
    if change == 'rank':
        second['who']['conditions'][0]['values'] = [U('senior')]
    elif change == 'start':
        second['starts_on'] = '2026-10-06'
    elif change == 'end':
        second['ends_on'] = '2026-10-06'
    elif change == 'clinic skill':
        skill = U('skill')
        data['capabilities'][skill] = {'active': True}
        data['grants'] = [{'person_id': PERSON, 'department_id': 'd', 'capability_id': skill,
                           'service_id': data['shifts'][0]['service_ids'][0], 'starts_on': '2026-10-04'}]
        for row in (lines[1], second):
            row['who'] = {'conditions': [{'field': 'capability_ids', 'op': 'none', 'values': [skill]}]}
    elif change == 'personal':
        lines.append(line(where=second['where'], who=person(PERSON), numbers={'max': n(2)}))
    pristine = deepcopy(data)
    with monkeypatch.context() as reference:
        reference.setattr(mapping, '_mask_exclusion', lambda *_: (None, None))
        expected = mapping.rule_map(data)
        reach = mapping.rule_map(data, reach_only=True)
    calls = count_masks(monkeypatch)
    held = {}
    assert mapping.rule_map(data, masks=lambda _: held, reach_only=True) == reach
    assert calls['precedence'] == evaluations
    calls.clear()
    assert json.dumps(mapping.rule_map(data, masks=lambda _: held)) == json.dumps(expected)
    # The display builds additional marker masks, but every exclusion came from reach.
    assert not calls['precedence']
    calls.clear()
    assert mapping.rule_map(data, masks=lambda _: held, reach_only=True) == reach
    assert not calls
    assert data == pristine


def test_group_reuse_needs_every_unguarded_source_in_order():
    rank = {'category_ids': ['junior'], 'service_ids': ['first']}
    first = {'policy_id': 'policy', 'definition': {'scope': rank}}
    second = {'policy_id': 'policy', 'definition': {'scope': {'programme_id': 'training'}}}

    def key(source=first, values=('a', 'b'), **parent):
        view = {'policies': [{'id': 'policy', '_catalogue_sources': {'a': source, 'b': second}}]}
        exclusion = {'field': mapping.OUTRANKED, 'op': 'none', 'values': list(values)}
        who = {**parent, 'conditions': {'match': 'all', 'conditions': [exclusion]}}
        return mapping._mask_exclusion(view, who)[1]

    original = key()
    assert original is not None
    assert key({**first, 'definition': {'scope': {**rank, 'service_ids': ['other']}}}) == original
    assert key(values=('b', 'a')) != original
    assert key(category_ids=['senior']) != original
    assert key({**first, 'policy_id': 'another'}) != original
    assert key({**first, 'active': False}) != original
    assert key(values=('a', 'missing')) is None
    assert key(values=('a', 'b#max#mandatory')) is None
    assert key(_current_safety_scope=True) is None
    assert key({**first, 'exclude_fixed_schedule': True}) is None
    nested = {'conditions': [{'field': mapping.OUTRANKED, 'op': 'none', 'values': ['b']}]}
    for extra in ({'_current_safety_scope': True}, {'conditions': nested}, {'capability_ids': ['skill']}):
        assert key({**first, 'definition': {'scope': {**rank, **extra}}}) is None

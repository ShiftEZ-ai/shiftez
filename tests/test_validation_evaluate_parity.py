"""evaluate() keeps session answers for one call only: same results as asking every question again, nothing left over."""
import copy
from datetime import timedelta
import gc
import pickle

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain import conditions, finding_causes, validation
from packages.domain.conditions import EvaluationSnapshot, scope_matches_throughout
from packages.domain.time import aware
from packages.domain.validation_scope import bounded_assignment_scope
from tests.fact_guard import snapshots_released
from tests.golden_checks import place
from tests.synthetic_departments import seed_synthetic
from tests.test_validation_score_wave2_equivalence import _id, _rich_department


def without_answers(monkeypatch):
    """The reference: a plain working copy with no session answers and no kept person or scope facts."""
    monkeypatch.setattr(validation, 'EvaluationSnapshot', lambda facts: facts)
    for module in (conditions, validation):
        monkeypatch.setattr(module, 'bound_fact_cache', lambda cache, data: None)


def assert_same_as_reference(data, monkeypatch, **options):
    before = copy.deepcopy(data)
    checked = validation.evaluate(data, explain_findings=True, **options)
    assert data == before and list(data) == list(before)
    with monkeypatch.context() as patch:
        without_answers(patch)
        reference = validation.evaluate(data, explain_findings=True, **options)
    assert repr(checked) == repr(reference)  # Order of findings, evidence and coverage included.
    return checked


def fill(data, people):
    """A crowded rota that ignores the rules, so that many of them report something."""
    turn = 0
    for n, shift in enumerate(sorted(data['shifts'], key=lambda row: (row['start'], row['id']))):
        if n % 5 != 4:
            place(data, shift['id'], [people[(turn + k) % len(people)] for k in range(1 + n % 4)])
            turn += 1 + n % 4


def varied_department():
    """Clocks, dates, date sets, nested places, dated ranks and rotations, and safety rules in one small rota."""
    data = _rich_department(n_people=10, n_days=8, shifts_per_day=3)
    dept, people, services = data['workspace']['department_id'], sorted(data['people']), sorted(data['services'])
    room = data['shifts'][0]['location_id']
    wing, other = _id('parity:wing'), _id('parity:other')
    for place_id in (wing, other):
        data['locations'][place_id] = {**data['locations'][room], 'id': place_id, 'name': place_id, 'parent_id': None}
    data['locations'][room]['parent_id'] = wing
    senior, days = _id('parity:senior'), _id('parity:days')
    data['categories'][senior] = {'id': senior, 'active': True, 'starts_on': '2020-01-01', 'ends_on': '2026-10-06'}
    data['memberships'] += [{'id': _id(f'parity:{pid}'), 'person_id': pid, 'department_id': dept, 'category_id': senior,
                             'starts_on': '2026-10-03', 'ends_on': None} for pid in people[:4]]
    data['date_sets'] = {days: {'id': days, 'name': 'Teaching', 'entries': [
        {'id': _id('parity:rounds'), 'name': 'Rounds', 'repeat': 'once', 'first_day': '2026-10-03', 'last_day': '2026-10-05'}]}}
    for shift in data['shifts'][::3]:
        shift['usual_assignee_ids'] = people[:2]
    data['people'][people[0]]['tags'] = ['mentor']
    rotation, cohort = next(iter(data['rotation_types'])), _id('parity:cohort')
    data['cohorts'] = {cohort: {'id': cohort, 'name': 'Cohort', 'active': True}}
    for row in data['rotations']:
        row['cohort_id'] = cohort

    def line(field, values, **rest):
        return {'conditions': {'conditions': [{'field': field, 'op': 'any', 'values': values, **rest}]}}
    scopes = [
        {}, {'weekdays': [0, 1, 2]}, {'start_time': '10:00', 'end_time': '13:00'}, {'start_time': '20:00', 'end_time': '09:00'},
        {'service_ids': services[:1]}, {'service_ids': services[:2], 'start_time': '08:00', 'end_time': '12:00'},
        {'location_id': wing}, {'location_id': other}, line('location_ids', [wing]), line('location_ids', [other], op='none'),
        line('service_ids', services[:2], op='none'), line('date_set_ids', [days]), line('usual_assignee_ids', people[:1]),
        line('category_ids', [senior]), line('tags', ['mentor']), {'category_ids': [senior]},
        {'person_ids': people[:3], 'weekdays': [3, 4]}, line('rotation_type_ids', [rotation]), {'rotation_type_id': rotation},
        {'conditions': {'match': 'any', 'conditions': [
            {'field': 'category_ids', 'op': 'any', 'values': [senior]}, {'field': 'service_ids', 'op': 'any', 'values': services[:1]},
            {'match': 'all', 'conditions': [{'field': 'date_set_ids', 'op': 'none', 'values': [days]},
                                            {'field': 'location_ids', 'op': 'any', 'values': [wing]}]}]}},
        {'conditions': {'conditions': [{'field': 'date', 'op': 'on_or_after', 'value': '2026-10-04'}]}},
        {'conditions': {'conditions': [{'field': 'date', 'op': 'is', 'value': {'kind': 'relative', 'token': 'duty_week'}}]}},
    ]
    rules = [({'kind': 'minimum_cover', 'minimum': 3}, 'mandatory'),
             ({'kind': 'minimum_cover', 'minimum': 4, 'aggregation': 'service_group'}, 'mandatory'),
             ({'kind': 'maximum_participants', 'maximum': 1}, 'mandatory')]
    stored = []
    for n, scope in enumerate(scopes):
        rule, severity = rules[n % len(rules)]
        if rule.get('aggregation') and not scope.get('service_ids'):
            rule, severity = rules[0]
        definition = PolicyDefinition.model_validate({'rule': rule, 'scope': scope, 'severity': severity}).model_dump(mode='json')
        stored.append(definition['scope'])
        data['policies'].append({'id': _id(f'parity:rule-{n}'), 'name': f'Parity {n}', 'kind': rule['kind'], 'department_id': dept,
            'status': 'active', 'active': True, 'revision': 1, 'starts_on': '2020-01-01',
            'ends_on': '2026-10-06' if n % 4 == 1 else None, 'definition': definition})
    return data, stored


@pytest.mark.parametrize('size, shape, seed', [
    ('s', 'clinic', 0), ('s', 'rtl-clock-change', 7), ('s', 'trainee-heavy', 0),
    pytest.param('m', 'multi-site', 0, marks=pytest.mark.cpu_budget)])
def test_synthetic_departments_match_the_reference(h, size, shape, seed, monkeypatch):
    department = seed_synthetic(h, size, shape, seed)
    data = dict(department.snapshot())
    fill(data, sorted(department.ids[key] for key in department.spec['people']))
    checked = assert_same_as_reference(data, monkeypatch)
    assert checked['findings'] and checked['coverage']


def test_clocks_dates_places_and_safety_rules_match_the_reference(monkeypatch):
    data, _ = varied_department()
    checked = assert_same_as_reference(data, monkeypatch, session_parts=True)
    assert {'SCOPED_COVERAGE_GAP', 'SCOPED_PARTICIPANT_LIMIT', 'MAX_DUTIES'} <= {f['code'] for f in checked['findings']}
    fired = {policy['name'] for policy in data['policies'] if policy['id'] in {f['rule_id'] for f in checked['findings']}}
    assert {f'Parity {n}' for n in (0, 1, 2, 3, 6, 8, 11, 13, 19, 20, 21)} <= fired  # Clocks, places, dates, date sets, ranks.

    row = next(shift for shift in data['shifts'] if shift['participants'])
    before = copy.deepcopy(row)
    row['participants'] = row['participants'][1:]
    edit = bounded_assignment_scope(data, [before], [row])
    partial = assert_same_as_reference({**data, '_partial': {**edit, 'complete': True, 'previous': checked}}, monkeypatch,
                                       session_parts=True)
    whole = validation.evaluate(data, session_parts=True)
    assert {k: v for k, v in partial.items() if not k.startswith('_')} == {k: v for k, v in whole.items() if not k.startswith('_')}


def test_every_scope_answer_matches_the_full_check_on_every_part_of_a_session():
    data, scopes = varied_department()
    rank = next(iter(data['categories']))
    current = {'locations': {**data['locations'], data['shifts'][0]['location_id']: {'id': 'moved', 'parent_id': None}}}
    # Quota copies carry their count group as an internal line; safety copies read today's definitions.
    scopes += [{**scope, '_current_safety_scope': True} for scope in scopes]
    scopes += [{'programme_id': 'none'}, {'category_id': rank}]
    data['_current_safety_scope_inputs'] = current
    snapshot = EvaluationSnapshot({**data, '_line_index_cache': {}, '_scope_matches_cache': {}, '_date_set_cache': None})
    seen = set()
    for scope in [*scopes, *map(validation.session_scope, scopes)]:
        for shift in data['shifts']:
            start = aware(shift['start'])
            for lo, hi in ((0, 4), (0, 1), (1, 3), (3, 4), (2, 2)):
                a, b = start + timedelta(hours=lo), start + timedelta(hours=hi)
                for pid in (None, next(iter(data['people']))):
                    expected = scope_matches_throughout(data, scope, pid, shift, a, b)
                    assert scope_matches_throughout(snapshot, scope, pid, shift, a, b) is expected, (scope, lo, hi, pid)
                    seen.add(expected)
    assert seen == {True, False} and snapshot.scope_answers


def test_a_moved_session_never_reuses_the_answer_of_the_original():
    data, _ = varied_department()
    snapshot, shift = EvaluationSnapshot(data), data['shifts'][0]
    scope = {'conditions': {'conditions': [{'field': 'date', 'op': 'is', 'value': '2026-10-01'}]}}
    day = timedelta(days=1)
    a, b = aware(shift['start']), aware(shift['end'])
    moved = {**shift, 'start': (a + day).isoformat(), 'end': (b + day).isoformat()}
    assert scope_matches_throughout(snapshot, scope, None, shift, a, b) is True
    assert scope_matches_throughout(snapshot, scope, None, moved, a + day, b + day) is False


def edits(data):
    room, wing = data['shifts'][0]['location_id'], _id('parity:wing')
    first, last = min(data['services']), max(data['services'])
    clinic = last if data['shifts'][0]['service_ids'] == [first] else first
    yield 'place', lambda: data['locations'][room].update(parent_id=_id('parity:other'))
    yield 'place inside', lambda: data['locations'][wing].update(parent_id=_id('parity:other'))
    yield 'clinic', lambda: data['shifts'][0].update(service_ids=[clinic])
    yield 'rule scope', lambda: data['policies'][-1]['definition']['scope'].update(weekdays=[6])
    yield 'date set', lambda: data['date_sets'][_id('parity:days')]['entries'][0].update(last_day='2026-10-04')
    yield 'rank dates', lambda: data['categories'][_id('parity:senior')].update(ends_on='2026-10-04')
    yield 'rank rows', lambda: data['memberships'].clear()


def test_editing_the_caller_data_in_place_is_seen_by_the_next_check():
    data, _ = varied_department()
    previous = validation.evaluate(data)
    for name, edit in edits(data):
        edit()
        checked = validation.evaluate(data)
        assert checked == validation.evaluate(copy.deepcopy(data)), name
        if name in {'place', 'clinic', 'rank rows', 'date set'}:
            assert checked['findings'] != previous['findings'], name
        previous = checked


def test_plain_data_never_keeps_an_answer_between_direct_calls():
    data, _ = varied_department()
    data = {**data, '_scope_matches_cache': {}, '_line_index_cache': {}, '_categories_cache': {}}
    shift, pid = data['shifts'][0], sorted(data['people'])[0]
    a, b = aware(shift['start']), aware(shift['end'])
    room, wing = shift['location_id'], _id('parity:wing')
    policy = {'status': 'active', 'department_id': data['workspace']['department_id'],
              'definition': {'scope': {'location_id': wing}}}
    assert validation.staffing_applies(data, policy, shift, a, b)
    data['locations'][room]['parent_id'] = None
    assert not validation.staffing_applies(data, policy, shift, a, b)
    policy['definition']['scope']['location_id'] = room
    assert validation.staffing_applies(data, policy, shift, a, b)

    cache = data['_categories_cache']
    assert validation.categories_for(data, pid, a, b) and conditions.bound_fact_cache(cache, data) is cache
    data['memberships'].clear()
    assert conditions.bound_fact_cache(cache, data) is None and validation.categories_for(data, pid, a, b) == set()


def test_copies_of_the_working_copy_start_without_its_answers():
    data, _ = varied_department()
    snapshot = EvaluationSnapshot(data)
    for copied in ({**snapshot}, dict(snapshot), snapshot.copy(), copy.copy(snapshot), copy.deepcopy(snapshot),
                   pickle.loads(pickle.dumps(snapshot))):
        assert type(copied) is dict and copied == data
    view = snapshot.view(_coverage_availability_cache={})
    assert view.scope_answers is snapshot.scope_answers and view.fact_token == snapshot.fact_token
    with pytest.raises(ValueError):
        snapshot.view(locations={})


def test_snapshot_guard_distinguishes_caller_owned_and_leaked_working_copies():
    data, _ = varied_department()
    caller = EvaluationSnapshot(data)
    with snapshots_released():
        assert validation.evaluate(caller)['findings']
    with pytest.raises(AssertionError, match='1 new evaluation snapshot'), snapshots_released():
        retained = EvaluationSnapshot(caller)
    assert retained is not caller


def test_facts_stay_fixed_and_everything_is_freed_when_the_check_returns(monkeypatch):
    data, _ = varied_department()
    data['_current_safety_scope_inputs'] = {'locations': data['locations']}
    data['policies'][-1]['definition']['scope']['_current_safety_scope'] = True
    original, owned = conditions.bound_fact_cache, []

    def checked(cache, facts):
        if type(facts) is EvaluationSnapshot:
            owned.append(facts.fact_token == conditions._fact_token(facts))
        return original(cache, facts)

    def left_over():
        return [row for row in gc.get_objects()
                if type(row) is dict and '_supervision_commitments' in row and row.get('people') is data['people']]

    with snapshots_released():
        with monkeypatch.context() as patch:
            for module in (conditions, validation):
                patch.setattr(module, 'bound_fact_cache', checked)
            validation.evaluate(data)
        assert owned and all(owned)
        validation.evaluate(data)  # Imports and process-wide constants first.
        gc.collect()
        assert not left_over()
        result = validation.evaluate(data)
        assert result['findings'] and not left_over()


def test_cause_explanations_share_the_answers_only_of_their_own_check():
    data, _ = varied_department()
    snapshot = EvaluationSnapshot({**data, '_person_rows': validation.index_person_rows(data)})
    assert finding_causes.FindingCauses(snapshot).data.scope_answers is snapshot.scope_answers
    assert type(finding_causes.FindingCauses(dict(snapshot)).data) is dict

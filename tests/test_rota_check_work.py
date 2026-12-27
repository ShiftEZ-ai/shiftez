"""A rota check asks each rule only about the duties it can reach, and each cause once per kind of duty."""
import copy
from datetime import timedelta

import pytest

from packages.domain import fairness_distribution, finding_causes, validation
from packages.domain.conditions import EvaluationSnapshot, scope_matches_throughout, setup_excludes
from packages.domain.time import aware
from tests.test_validation_evaluate_parity import varied_department
from tests.test_validation_score_wave2_equivalence import _id


def parts(shift):
    start, end = aware(shift['start']), aware(shift['end'])
    middle = start + (end - start) / 2
    return (start, end), (start, middle), (middle, end)


def counted(monkeypatch, module, name):
    calls, original = [], getattr(module, name)
    monkeypatch.setattr(module, name, lambda *args, **kwargs: (calls.append(args), original(*args, **kwargs))[1])
    return calls


@pytest.mark.parametrize('safety', [False, True])
def test_a_rule_is_only_left_out_of_duties_it_can_never_apply_to(safety):
    data, scopes = varied_department()
    spare = _id('parity:spare-type')
    data['types'][spare] = {**next(iter(data['types'].values())), 'id': spare}
    data['shifts'].append({**data['shifts'][0], 'id': 'spare', 'assignment_type_id': spare})
    scopes = [*scopes, {'assignment_type_id': spare}, {'assignment_type_id': spare, 'person_ids': ['someone']}]
    if safety:
        # Today's places differ from the captured ones, so a safety copy must be judged on its own places.
        data['_current_safety_scope_inputs'] = {'locations': {
            key: {**row, 'parent_id': None} for key, row in data['locations'].items()}}
        scopes = [{**scope, '_current_safety_scope': True} for scope in scopes]
    snapshot, people = EvaluationSnapshot({**data, '_line_index_cache': {}}), sorted(data['people'])[:5]
    left_out = 0
    for scope in scopes:
        for shift in data['shifts']:
            policy = {'definition': {'scope': scope}}
            if setup_excludes(snapshot, policy, shift):
                left_out += 1
                assert not any(scope_matches_throughout(data, scope, pid, shift, a, b)
                               for pid in (None, *people) for a, b in parts(shift)), scope
            assert not setup_excludes(data, policy, shift)  # Plain data is always asked in full.
    assert left_out
    projected = {**data['shifts'][0], '_date_projection': True}
    assert not any(setup_excludes(snapshot, {'definition': {'scope': scope}}, projected) for scope in scopes)


def test_a_clock_that_misses_one_duty_leaves_the_rule_on_the_next():
    data, _ = varied_department()
    shift = data['shifts'][0]
    later = {**shift, 'id': 'later', **{key: (aware(shift[key]) + timedelta(hours=12)).isoformat() for key in ('start', 'end')}}
    clock = {'start_time': '00:00', 'end_time': '01:00', 'service_ids': shift['service_ids']}
    snapshot, policy = EvaluationSnapshot(data), {'definition': {'scope': clock}}
    where = validation.policy_session_scope(snapshot, policy)
    assert not scope_matches_throughout(snapshot, where, None, shift, aware(shift['start']), aware(shift['end']))
    assert not setup_excludes(snapshot, policy, shift) and not setup_excludes(snapshot, policy, later)


def test_rules_for_other_duties_add_no_questions_to_a_check(monkeypatch):
    data, _ = varied_department()
    other = _id('parity:other-type')
    data['types'][other] = {**next(iter(data['types'].values())), 'id': other, 'name': 'Other'}
    calls = counted(monkeypatch, validation, 'staffing_applies')
    before = validation.evaluate(copy.deepcopy(data))
    asked = len(calls)
    source = data['policies'][-1]
    for n in range(40):
        data['policies'].append({**source, 'id': _id(f'parity:elsewhere-{n}'), 'starts_on': '2020-01-01', 'ends_on': None,
            'definition': {**source['definition'], 'scope': {**source['definition']['scope'], 'conditions': None,
                                                             'assignment_type_id': other}}})
    calls.clear()
    after = validation.evaluate(data)
    assert asked and len(calls) == asked
    assert after['findings'] == before['findings'] and after['coverage'] == before['coverage']


def test_who_qualifies_matches_asking_each_person_and_is_asked_once_per_kind_of_duty(monkeypatch):
    data, _ = varied_department()
    people = sorted(data['people'])
    data['people'][people[0]] = {**data['people'][people[0]], 'active': False, 'inactive_from': '2026-10-04'}
    data['people'][people[1]] = {**data['people'][people[1]], 'active': False, 'inactive_from': None}
    data['memberships'] = [{**row, 'ends_on': '2026-10-05'} if row['person_id'] == people[2] else row
                           for row in data['memberships']]
    data['eligibilities'] = [row for row in data['eligibilities'] if row['person_id'] != people[3]
                             or row['service_id'] == min(data['services'])]
    rank = next(iter(data['categories']))
    data['_duty_categories'] = {**data['categories'], rank: {**data['categories'][rank], 'ends_on': '2026-10-07'}}
    for facts in (data, {key: value for key, value in data.items() if key != '_duty_categories'}):
        facts = {**facts, '_person_rows': validation.index_person_rows(facts), '_person_dates_cache': {},
                 '_qualification_cache': {}}
        able, seen = validation.QualifiedPeople(facts), set()
        windows = [(shift, a, b) for shift in data['shifts'] for a, b in (
            *parts(shift), (aware(shift['start']), aware(shift['end']) + timedelta(days=2)))]
        for shift, a, b in windows:
            definition = shift['type_snapshot']['definition']
            found = able(shift, definition, a, b)
            assert found == {pid for pid in people if not validation.qualification_failures(
                data if facts.get('_duty_categories') else facts, pid, shift, definition, a, b)}
            seen.add(frozenset(found))
        assert len(seen) > 2
        with monkeypatch.context() as patch:
            calls = counted(patch, validation, 'qualified')
            for shift in data['shifts']:
                able(shift, shift['type_snapshot']['definition'], aware(shift['start']), aware(shift['end']))
            assert len(calls) == len(able.inactive) * len(data['shifts'])


def test_a_mandatory_restriction_keeps_its_person_out_of_the_possible_cover():
    data, _ = varied_department()
    shift, people = data['shifts'][0], sorted(data['people'])
    a, b = aware(shift['start']), aware(shift['end'])
    template = data['policies'][-1]
    base = {**template, 'starts_on': '2020-01-01', 'ends_on': None}
    rule = {'kind': 'restriction', 'weekdays': list(range(7)), 'start_time': '00:00', 'end_time': '24:00'}

    def possible(scope, **definition):
        policy = {**base, 'id': _id('parity:restriction'), 'definition': {
            **template['definition'], 'rule': rule, 'severity': 'mandatory', 'scope': scope, **definition}}
        facts = {**data, 'policies': [policy], 'exceptions': []}
        facts['_person_rows'] = validation.index_person_rows(facts)
        causes = finding_causes.FindingCauses(EvaluationSnapshot(facts))
        found = causes.coverage('COVERAGE_GAP', shift['id'], a, b, {'required': 3, 'available': 0})
        expected = validation.rule_coverage_people(facts, {**shift, 'participants': [
            {'person_id': pid, 'start': shift['start'], 'end': shift['end']} for pid in people]}, a, b)
        assert found['cause']['eligible_people'] == len(expected)
        return {row['person_id'] for row in expected}
    everyone = possible({'person_ids': []}, severity='advisory')
    pid = min(everyone)
    assert possible({'person_ids': [pid]}) == everyone - {pid}
    assert possible({'person_ids': [pid], 'service_ids': ['elsewhere']}) == everyone
    assert possible({'service_ids': shift['service_ids']}) == set()


def test_only_a_limit_on_how_often_people_meet_reads_who_shares_a_session():
    class Counted(list):
        reads = 0

        def __iter__(self):
            Counted.reads += 1
            return super().__iter__()
    people = Counted([{'person_id': 'a'}, {'person_id': 'b'}, {'person_id': 'c'}])
    shift = {'participants': people}
    for rule in ({'distribution': 'share'}, {'distribution': 'period_spread'}, {'distribution': 'people'}, {},
                 {'distribution': 'pair_limit', 'pairing': 'supervised'}):
        assert fairness_distribution.present_partners(rule, shift, 'a') == {}
    assert not Counted.reads
    assert fairness_distribution.present_partners({'distribution': 'pair_limit'}, shift, 'a') == {'b': 1, 'c': 1}
    assert Counted.reads == 1


def test_a_single_answer_serves_everyone_when_the_scope_does_not_look_at_the_person(monkeypatch):
    data, scopes = varied_department()
    people, shift = sorted(data['people']), data['shifts'][0]
    a, b = aware(shift['start']), aware(shift['end'])
    for scope in scopes:
        expected = {pid for pid in people if scope_matches_throughout(data, scope, pid, shift, a, b)}
        with monkeypatch.context() as patch:
            calls = counted(patch, validation, 'scope_matches_throughout')
            assert validation.scope_people(data, scope, iter(people), shift, a, b) == expected
            assert len(calls) == (1 if validation.person_free(scope) else len(people))
    assert validation.scope_people(data, {}, (), shift, a, b) == set()

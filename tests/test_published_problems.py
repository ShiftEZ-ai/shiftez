"""What a change to a published rota causes or makes worse, and what the published rota had already (#4952)."""
import json
from collections import Counter
from copy import deepcopy
from datetime import timedelta
from unittest.mock import Mock

import pytest
from hypothesis import given
from hypothesis import strategies as st

from packages.contracts import schemas as s
from packages.domain import published_problems
from packages.domain.published_problems import compare_with_published, mark_already_published, stops_change, with_absences_alone
from packages.domain.rota_summary import rota_summary
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import cases, places_of, profile, snapshot, uid, with_places

DAY, LATE, NIGHT = 'day', 'late', 'night'
SINCE = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
WEEK = {'zone': 'Etc/UTC', 'first': '2027-06-14', 'people': 3, 'leave': [], 'rules': [], 'placed': []}  # from a Monday


def check(data, published, places, staged=(), times=None):
    data = {**data, 'workspace': {**data['workspace'], 'base_publication_id': uid('publication')}, 'person_rule_subjects': set(data['people'])}
    before, after = with_places(data, published), with_places(data, places)
    for shift in after['shifts']:
        for row in [shift, *shift['participants']] if shift['id'] in (times or {}) else ():
            row['start'], row['end'] = times[shift['id']]
    after.update(_published_sessions=before['shifts'], _published_session_checks=set(data['focus_ids']), _staged_absences=staged)
    return compare_with_published(after, evaluate(after, explain_findings=False, _skip_rounds=True))


def problems(*rota, **changes):
    """The mandatory problems of the rota with these places: {(code, person): was it there before the change}."""
    result = {}
    for found in check(*rota, **changes)['findings']:
        if found['severity'] == 'error':
            key = found['code'], found.get('person_id')
            result[key] = result.get(key, True) and bool(found.get('already_published'))
    return result


def at(*places):
    return {(uid(f'd{duty}'), uid(f'p{person}')) for duty, person in places}


FOUR_DAYS = [[0, DAY], [1, DAY], [2, DAY], [3, DAY]]
# kind of rule: the rule, the duties, the published places; then changes that pass beside it, and changes it stops.
ROWS = {
    'min_rest': ({'kind': 'min_rest', 'hours': 11}, [[0, LATE], [1, DAY], [1, LATE], [3, DAY]], [(0, 0), (1, 0)],
                 'MIN_REST', [[(0, 0), (1, 0), (3, 1)], [(0, 0), (1, 0), (3, 0)]], [[(0, 1), (1, 1)]]),
    'forbidden_transition': ({'kind': 'forbidden_transition', 'from_type_ids': [LATE], 'to_type_ids': [DAY]}, [[0, LATE], [1, DAY], [3, DAY]],
                             [(0, 0), (1, 0)], 'FORBIDDEN_TRANSITION', [[(0, 0), (1, 0), (2, 0)]], [[(0, 1), (1, 1)]]),
    'max_hours': ({'kind': 'max_hours', 'hours': 20, 'window': 'week'}, [*FOUR_DAYS, [3, NIGHT]], [(0, 0), (1, 0), (2, 0)],
                  'MAX_HOURS', [[(0, 0), (1, 0), (3, 0)], [(0, 0), (1, 0), (2, 0), (3, 1)]],
                  [[(0, 0), (1, 0), (2, 0), (3, 0)], [(0, 0), (1, 0), (4, 0)], [(0, 1), (1, 1), (2, 1)]]),
    'max_duties': ({'kind': 'max_duties', 'maximum': 2, 'window': 'week'}, FOUR_DAYS, [(0, 0), (1, 0), (2, 0)],
                   'MAX_DUTIES', [[(0, 0), (1, 0), (3, 0)], [(0, 0), (1, 0), (2, 0), (3, 1)]],
                   [[(0, 0), (1, 0), (2, 0), (3, 0)], [(0, 1), (1, 1), (2, 1)]]),
    'max_consecutive_days': ({'kind': 'max_consecutive_days', 'maximum': 1}, FOUR_DAYS, [(0, 0), (1, 0), (2, 0)],
                             'CONSECUTIVE_DAYS', [[(0, 0), (1, 0)], [(0, 0), (1, 0), (2, 0), (3, 1)]],
                             [[(1, 0), (2, 0), (3, 0)], [(0, 0), (1, 0), (2, 0), (3, 0)]]),
    'max_consecutive_duty_days': ({'kind': 'max_consecutive_duty_days', 'assignment_type_ids': [DAY], 'maximum': 1}, FOUR_DAYS, [(0, 0), (1, 0), (2, 0)],
                                  'CONSECUTIVE_DUTY_DAYS', [[(0, 0), (1, 0)], [(0, 0), (1, 0), (2, 0), (3, 1)]],
                                  [[(1, 0), (2, 0), (3, 0)], [(0, 0), (1, 0), (2, 0), (3, 0)]]),
    'max_consecutive_weekends': ({'kind': 'max_consecutive_weekends', 'maximum': 1}, [[5, DAY], [12, DAY], [19, DAY], [2, DAY]], [(1, 0), (2, 0)],
                                 'CONSECUTIVE_WEEKENDS', [[(1, 0), (2, 0), (3, 0)], [(1, 0), (2, 0), (0, 1)]],
                                 [[(1, 0), (2, 0), (0, 0)], [(1, 1), (2, 1)]]),
    'rest_after_duty_run': ({'kind': 'rest_after_duty_run', 'assignment_type_ids': [NIGHT], 'run_days': 1, 'hours': 24}, [[0, NIGHT], [1, LATE], [3, DAY]],
                            [(0, 0), (1, 0)], 'REST_AFTER_DUTY_RUN', [[(0, 0), (1, 0), (2, 1)]], [[(0, 1), (1, 1)]]),
    'restriction': ({'kind': 'restriction', 'weekdays': [0, 1]}, FOUR_DAYS, [(0, 0)],
                    'RESTRICTION', [[(0, 0), (2, 0)], [(0, 0), (2, 1)]], [[(0, 0), (1, 0)], [(0, 1)]]),
    'minimum_cover': ({'kind': 'minimum_cover', 'minimum': 2}, FOUR_DAYS[:1], [(0, 0)],
                      'SCOPED_COVERAGE_GAP', [[(0, 1)]], [[]]),
    'maximum_participants': ({'kind': 'maximum_participants', 'maximum': 1}, FOUR_DAYS[:1], [(0, 0), (0, 1)],
                             'SCOPED_PARTICIPANT_LIMIT', [[(0, 0), (0, 1), (1, 2)]], [[(0, 0), (0, 1), (0, 2)], [(0, 0), (0, 2)]]),
    'day_pairing_limit': ({'kind': 'day_pairing_limit', 'maximum': 0, 'window_weeks': 2,
                           'first_where': {'conditions': [{'field': 'assignment_type_ids', 'values': [uid(DAY)]}]},
                           'second_where': {'conditions': [{'field': 'assignment_type_ids', 'values': [uid(NIGHT)]}]}},
                           [[0, DAY], [0, NIGHT], [7, DAY], [7, NIGHT]], [(0, 0), (1, 0)],
                           'DAY_PAIRING_LIMIT', [[(0, 0), (1, 0), (2, 1)], [(0, 0), (1, 0), (3, 1)]],
                           [[(2, 0), (3, 0)], [(0, 1), (1, 1)]]),
}
# Problems that hang on a person or a session, without a rule somebody wrote.
FACTS = {
    'unavailable': ({'leave': [[0, 0]]}, FOUR_DAYS, [(0, 0)], 'UNAVAILABLE', [[(0, 0), (1, 0)]], [[(0, 0), (4, 0)]]),
    'overlap': ({}, [[0, DAY], [0, LATE], [2, DAY]], [(0, 0), (1, 0)], 'TIME_OVERLAP', [[(0, 0), (1, 0), (2, 0)]], [[(0, 1), (1, 1)]]),
    'not eligible': ({'eligible': [1]}, FOUR_DAYS, [(0, 0)], 'NOT_ELIGIBLE', [[(0, 0), (1, 1)]], [[(0, 0), (1, 0)], [(0, 2)]]),
    'no rank': ({'member': [1]}, FOUR_DAYS, [(0, 0)], 'NOT_ELIGIBLE', [[(0, 0), (1, 1)]], [[(0, 0), (1, 0)], [(0, 2)]]),
    'cover': ({'minimum': 2}, FOUR_DAYS[:1], [(0, 0)], 'COVERAGE_GAP', [[(0, 1)]], [[]]),
}


def rota(row, duties, rule=None):
    facts = {} if rule else row
    if 'leave' in facts:
        duties = [*duties, [0, LATE]]
    data = snapshot({**WEEK, 'duties': duties, 'leave': facts.get('leave', []), 'rules': [[rule, None]] if rule else [],
                     'cover': {kind: [facts.get('minimum', 0), None] for kind in (DAY, LATE, NIGHT)}})
    data['workspace']['ends_on'] = '2027-07-12'
    for table, key in (('eligibilities', 'eligible'), ('memberships', 'member')):
        if key in facts:
            data[table] = [r for r in data[table] if r['person_id'] in {uid(f'p{n}') for n in facts[key]}]
    return data


@pytest.mark.parametrize('kind', [*ROWS, *FACTS])
def test_only_what_the_change_causes_or_makes_worse_is_new(kind):
    rule, duties, published, code, passes, stops = ROWS.get(kind) or FACTS[kind]
    data = rota(rule, duties, rule if kind in ROWS else None)
    assert {key[0] for key in problems(data, at(*published), at(*published))} == {code}
    for places in passes:
        assert set(problems(data, at(*published), at(*places)).values()) <= {True}, places
    for places in stops:
        assert False in {there for (found, _), there in problems(data, at(*published), at(*places)).items() if found == code}, places


# These never make a mandatory finding of their own, or only with a definition the rows above cannot hold.
ELSEWHERE = {'balance_goal', 'block_quota', 'supervision_limit', 'team_lead_requirement', 'handover_overlap', 'travel_buffer'}
ADVISORY = {'spread_evenly', 'supervision_continuity', 'absence_closure', 'allocation_preference', 'allocation_overtime', 'run_length',
            'days_off_run', 'weekend_shape', 'shift_succession', 'together_apart', 'duty_alternation', 'staffing_combinations',
            'weekday_rotation', 'slot_fairness'}


def test_every_kind_of_rule_has_its_place_in_the_table():
    kinds = set(s.PrimitiveKind.__args__)
    assert kinds == set(ROWS) | ELSEWHERE | ADVISORY
    assert not s.ALWAYS_MANDATORY_KINDS & ADVISORY


@pytest.mark.parametrize('kind, code', [('max_consecutive_days', 'CONSECUTIVE_DAYS'), ('max_consecutive_duty_days', 'CONSECUTIVE_DUTY_DAYS')])
def test_a_run_never_moves_on_one_day_with_each_of_three_changes(kind, code):
    """Three days in a row where one is allowed. Each change gives up the first day and takes the next one after the last."""
    rule = ROWS[kind][0]
    data = rota(rule, [[day, DAY] for day in range(6)], rule)
    for first in range(3):
        before, after = ([(day, 0) for day in range(n, n + 3)] for n in (first, first + 1))
        assert problems(data, at(*before), at(*after)) == {(code, uid('p0')): False}, first


def test_a_problem_that_names_neither_a_session_nor_a_time_stops():
    """It cannot be placed, so nobody can say that it was there before."""
    nowhere = {'code': 'RESTRICTION', 'severity': 'error', 'message': 'Away', 'shift_id': None, 'person_id': uid('p0'), 'start': None, 'end': None,
               'rule_id': None, 'detail': None}
    rows = [nowhere, {**nowhere, 'shift_id': uid('d0')}, {**nowhere, 'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T16:00:00+00:00'}]
    assert [bool(row.get('already_published')) for row in mark_already_published(rows, {'findings': rows}, [], [])] == [False, True, True]
    of_a_rule = [{**nowhere, 'code': 'TARGET_OVERRIDE_STALE', 'rule_id': uid('rule')}]  # a target set for one person before the rule changed
    assert [row.get('already_published') for row in mark_already_published(of_a_rule, {'findings': of_a_rule}, [], [])] == [True]


def test_a_room_as_full_as_before_is_an_older_problem_however_much_of_it_was_read():
    """`published_sessions` counts those of its sessions that were not checked themselves: it differs from one check to the next."""
    def full(sessions, not_read, capacity=1):
        return [{'code': 'RESOURCE_CAPACITY', 'severity': 'error', 'message': 'Too full', 'shift_id': uid('d0'), 'person_id': None,
                 'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T12:00:00+00:00', 'rule_id': None, 'outside_rota': False,
                 'detail': {'scheduled_sessions': sessions, 'capacity': capacity, 'resource_id': uid('room'), 'published_sessions': not_read}}]
    def older(now, was):
        [row] = mark_already_published(now, {'findings': was}, [], [])
        assert row['detail'] == now[0]['detail']
        return bool(row.get('already_published'))
    assert older(full(2, 1), full(2, 0)) and older(full(2, 0), full(2, 1)) and older(full(2, 1), full(3, 0))
    assert not older(full(3, 0), full(2, 0)) and not older(full(3, 0), full(2, 1))


RUN_OF_TWO = {'kind': 'rest_after_duty_run', 'assignment_type_ids': [DAY], 'run_days': 2, 'hours': 48}


@pytest.mark.parametrize('beside', [None, {'kind': 'max_duties', 'maximum': 2, 'window': 'week'}])
def test_a_run_cut_short_lacks_rest_that_was_not_due_before(beside):
    """Five days in a row have their rest after the last one. Without the third, two days ask for it on the fourth; a problem
    beside it that was there before says nothing about that."""
    data = snapshot({**WEEK, 'duties': [[day, DAY] for day in range(5)], 'cover': {DAY: [0, None]},
                     'rules': [[rule, None] for rule in (RUN_OF_TWO, beside) if rule]})
    five = [(day, 0) for day in range(5)]
    older = {('MAX_DUTIES', uid('p0')): True} if beside else {}
    assert problems(data, at(*five), at(*five)) == older
    assert problems(data, at(*five), at(*(place for place in five if place != (2, 0)))) == {**older, ('REST_AFTER_DUTY_RUN', uid('p0')): False}


def test_what_an_absence_leaves_in_the_persons_other_duties_is_shown_and_never_stops_it():
    rows = [{'code': code, 'severity': 'error', 'person_id': uid(person), 'rule_id': uid('rule'), 'shift_id': uid('d0'), **more} for code, person, more in (
        ('REST_AFTER_DUTY_RUN', 'p0', {}), ('QUOTA_BELOW_MINIMUM', 'p0', {}), ('REST_AFTER_DUTY_RUN', 'p1', {}), ('SUPERVISION_PAIRING', 'p0', {}),
        ('REST_AFTER_DUTY_RUN', 'p0', {'already_published': True}), ('MIN_REST', 'p0', {}), ('TRAVEL_BUFFER', 'p0', {}), ('MIN_REST', 'p1', {}))] + [
        {'code': 'COVERAGE_GAP', 'severity': 'error', 'person_id': None, 'rule_id': None, 'shift_id': uid('d0')}]
    check = with_absences_alone({'findings': rows, 'change_findings': rows, 'older_problems_stop': False}, {uid('p0')})
    assert [bool(row.get('from_absence')) for row in check['change_findings']] == [
        True, True, False, False, False, True, True, False, False]
    assert [stops_change(check, row) for row in check['findings']] == [False, False, True, True, False, False, False, True, True]


def errors(data, published, places, issued=None, changed=None):
    """The mandatory problems after a change, each with whether it was there before. `issued` and `changed` edit the sessions."""
    data = {**data, 'workspace': {**data['workspace'], 'base_publication_id': uid('publication')}, 'person_rule_subjects': set(data['people'])}
    before, after = with_places(data, at(*published)), with_places(data, at(*places))
    for rows, edit in ((before['shifts'], issued), (after['shifts'], issued), (after['shifts'], changed)):
        if edit:
            edit({shift['id']: shift for shift in rows})
    after.update(_published_sessions=before['shifts'], _published_session_checks=set(data['focus_ids']), _staged_absences=())
    found = compare_with_published(after, evaluate(after, explain_findings=False, _skip_rounds=True))['findings']
    return sorted((f['code'], bool(f.get('already_published'))) for f in found if f['severity'] == 'error')


def places_in(sessions):
    return [row for shift in sessions.values() for row in shift['participants']]


@pytest.mark.parametrize('maximum,leads,cancelled,older', [
    (None, (), (0,), True), (None, (), (0, 1), True), (None, (), (), True),
    (None, ((0, 0),), (0,), False), (None, ((0, 0),), (1,), None),
    (1, ((0, 0), (1, 1), (2, 2)), (1,), True), (1, ((0, 0), (1, 1), (2, 2)), (1, 2), None)])
def test_sessions_that_share_a_team_lead_lack_no_more_once_one_is_cancelled(maximum, leads, cancelled, older):
    """Three sessions at one time. Whoever led them all leaves a gap that was not there; nobody before stays nobody."""
    data = rota(None, [[0, DAY]] * 3, {'kind': 'team_lead_requirement', 'minimum': 1, 'maximum': maximum, 'count_scope': 'concurrent_duties'})

    def lead(sessions):
        for sid, shift in sessions.items():
            for row in shift['participants']:
                row['team_lead'] = (sid, row['person_id']) in at(*leads)

    def cancel(sessions):
        for n in cancelled:
            sessions[uid(f'd{n}')]['cancelled'] = True
    places = (0, 0), (1, 1), (2, 2)
    assert errors(data, places, places, lead, cancel) == ([] if older is None else [('LEAD_GAP', older)])


@pytest.mark.parametrize('leads,then,older', [((), (), [True, True]), (((0, 0),), (), [False, True]), ((), ((0, 0),), [True])])
def test_a_session_without_a_team_lead_is_older_and_one_that_loses_its_lead_is_not(leads, then, older):
    data = rota(None, [[0, DAY], [2, DAY]], {'kind': 'team_lead_requirement', 'minimum': 1})

    def lead(chosen):
        def edit(sessions):
            for sid, shift in sessions.items():
                for row in shift['participants']:
                    row['team_lead'] = (sid, row['person_id']) in at(*chosen)
        return edit
    places = (0, 0), (1, 1)
    assert errors(data, places, places, lead(leads), lead(then)) == [('LEAD_GAP', there) for there in older]


def move(start, end, **fields):
    """The second duty at another time, or elsewhere."""
    def edit(sessions):
        shift = sessions[uid('d1')]
        shift.update(fields)
        for row in [shift, *shift['participants']]:
            row.update(start=f'2027-06-15T{start}:00+00:00', end=f'2027-06-15T{end}:00+00:00')
    return edit


def named(sessions):
    for row in places_in(sessions):
        row['team_lead'] = True


ELSEWHERE_ROOM = uid('another room')


def with_another_room(data):
    room = next(iter(data['locations'].values()))
    return {**data, 'locations': {**data['locations'], ELSEWHERE_ROOM: {**room, 'id': ELSEWHERE_ROOM, 'name': 'Another synthetic room'}}}


@pytest.mark.parametrize('changed,older', [
    (move('08:00', '16:00'), True), (move('08:30', '16:30'), True), (move('08:00', '17:00'), True), (named, True),
    (move('08:30', '16:30', location_id=ELSEWHERE_ROOM), False), (move('07:59', '16:00'), False)],
    ids=['unchanged', 'longer rest', 'only the end', 'a lead is named', 'another place, though longer', 'one minute shorter'])
def test_a_short_rest_between_the_same_two_duties_stays_older_while_only_their_time_changes_and_it_gets_no_shorter(changed, older):
    rule = {'kind': 'min_rest', 'hours': 12}
    data = with_another_room(rota(rule, [[0, LATE], [1, DAY]], rule))
    assert errors(data, [(0, 0), (1, 0)], [(0, 0), (1, 0)], changed=changed) == [('MIN_REST', older)]


def test_a_duty_that_becomes_one_the_rest_rule_counts_is_a_new_problem():
    """As long a rest between the same two duties, but no rule asked for more until the second one became a duty of this type."""
    data = rota(None, [[0, LATE], [1, DAY]], {'kind': 'min_rest', 'hours': 12})
    data['policies'][0]['definition']['scope']['assignment_type_id'] = uid(NIGHT)
    both = [(0, 0), (1, 0)]
    assert errors(data, both, both) == []
    assert errors(data, both, both, changed=move('08:00', '16:00', assignment_type_id=uid(NIGHT))) == [('MIN_REST', False)]


@pytest.mark.parametrize('changed,older', [
    (named, False), (move('08:30', '15:30'), True), (move('08:30', '16:30'), False), (move('08:00', '16:00', location_id=ELSEWHERE_ROOM), False)],
    ids=['they become the lead', 'cut shorter', 'another time', 'another place'])
@pytest.mark.parametrize('kind', ['restriction', 'unavailable', 'not eligible'])
def test_a_duty_a_person_may_not_work_is_new_once_its_time_or_place_or_their_role_changes(kind, changed, older):
    """These rules are about one duty. The one they had stays theirs; the one the change makes of it is its own problem."""
    rule = {'restriction': {'kind': 'restriction', 'weekdays': [1]}}.get(kind)
    data = with_another_room(rota({'unavailable': {'leave': [[0, 1]]}, 'not eligible': {'eligible': [1]}}.get(kind), FOUR_DAYS[:2], rule))
    code = {'restriction': 'RESTRICTION', 'unavailable': 'UNAVAILABLE', 'not eligible': 'NOT_ELIGIBLE'}[kind]
    found = errors(data, [(1, 0)], [(1, 0)], changed=changed)
    assert found == [(code, older)]


def supervised(maximum):
    """A session led by p0, who may supervise, with trainees named to them; the rule lets them have `maximum`."""
    skill, rank = uid('may supervise'), uid('trainee rank')
    data = snapshot({**WEEK, 'people': 5, 'duties': [[0, DAY], [2, DAY]], 'cover': {DAY: [0, None]},
                     'rules': [[{'kind': 'supervision_limit', 'mode': 'capacity', 'maximum': maximum}, None]]})
    data['capabilities'] = {skill: {'id': skill, 'name': 'Synthetic skill', **SINCE}}
    data['categories'] = {**data['categories'], rank: {**next(iter(data['categories'].values())), 'id': rank, 'name': 'Synthetic trainee'}}
    data['grants'] = [{'id': uid('grant'), 'person_id': uid('p0'), 'capability_id': skill, 'department_id': data['department']['id'],
                       'service_id': None, 'location_id': None, 'assignment_type_id': None, **SINCE}]
    for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
        row['definition']['supervision'] = {'trainee_category_ids': [rank], 'capability_id': skill, 'trainees_per_supervisor': None,
                                            'require_pairing': False}
    return data


def paired(sessions):
    for row in places_in(sessions):
        if row['person_id'] != uid('p0'):
            row.update(participation='trainee', supervisor_person_id=uid('p0'))


def test_repeated_swap_trials_resolve_the_role_again_for_the_same_duty():
    """Swaps share reads of older findings. A later trial may change who chose the role on the very same row."""
    data = with_places(supervised(1), at((0, 0)))
    issued = data['shifts'][0]
    issued['participants'][0]['participation'] = 'supervisor'
    trial = deepcopy(issued)
    place = trial['participants'][0]
    place.update(participation='trainee', source='swap')
    rows = [{'code': 'RESTRICTION', 'severity': 'error', 'message': 'Restricted', 'shift_id': issued['id'],
             'person_id': place['person_id'], 'start': place['start'], 'end': place['end'], 'rule_id': uid('rule'), 'detail': None}]
    read = published_problems.remembered(published_problems.mandatory)
    key = published_problems.remembered(published_problems.problem_key)

    def older():
        [found] = mark_already_published(rows, {'findings': rows}, [trial], [issued], data, read=read, key=key)
        return bool(found.get('already_published'))

    assert older()  # The rank and skill still make them a supervisor.
    place['source'] = 'manual'
    assert not older()
    place['source'] = 'swap'
    assert older()


@pytest.mark.parametrize('places,older', [
    ([(0, 0), (0, 1), (0, 2)], True), ([(0, 0), (0, 1), (0, 2), (1, 0)], True), ([(0, 0), (0, 1), (0, 3)], False),
    ([(0, 0), (0, 1), (0, 2), (0, 3)], False)], ids=['unchanged', 'another day', 'one trainee for another', 'one trainee more'])
def test_a_supervisor_over_their_limit_is_older_until_a_trainee_comes_new(places, older):
    assert errors(supervised(1), [(0, 0), (0, 1), (0, 2)], places, issued=paired) == [('SUPERVISOR_SCOPED_CAPACITY', older)]


def test_a_supervisor_whom_a_new_trainee_takes_over_their_limit_is_stopped():
    assert errors(supervised(1), [(0, 0), (0, 1)], [(0, 0), (0, 1), (0, 2)], issued=paired) == [('SUPERVISOR_SCOPED_CAPACITY', False)]


@pytest.mark.parametrize('published,places,older', [
    ([(0, 0)], [(0, 0)], True), ([(0, 0)], [(0, 0), (2, 2)], True), ([(0, 0), (1, 1)], [(0, 0)], False), ([(0, 0), (1, 1)], [(0, 0), (1, 1)], None)],
    ids=['unchanged', 'another day', 'the change ends the meeting', 'they meet'])
def test_a_handover_without_two_people_is_older_until_the_change_causes_it(published, places, older):
    data = snapshot({**WEEK, 'duties': [[0, DAY], [0, LATE], [2, DAY]], 'cover': {DAY: [0, None], LATE: [0, None]}, 'rules': []})
    clinic = next(iter(data['services']))
    rule = {'kind': 'handover_overlap', 'service_id': clinic, 'from_type_id': uid(DAY), 'from_start': '08:00', 'from_days_before': 0,
            'to_type_id': uid(LATE), 'to_start': '14:00', 'minutes': 30}
    data['policies'] = rota(None, [], ROWS['min_rest'][0])['policies']
    data['policies'][0]['definition']['rule'] = rule
    assert errors(data, published, places) == ([] if older is None else [('HANDOVER_OVERLAP', older)])


def test_a_place_an_absence_opens_is_new_once_the_change_takes_that_person_off():
    """Whether the absence arrives with the change or was recorded earlier: nobody was missing in the rota as it was planned."""
    data = rota({'minimum': 1}, FOUR_DAYS[:1])
    away = {**snapshot({**WEEK, 'duties': FOUR_DAYS[:1], 'cover': {DAY: [1, None]}, 'leave': [[0, 0]]})['availability'][0], 'id': uid('reported')}
    data['availability'] = [away]
    assert problems(data, at((0, 0)), at(), staged={away['id']}) == {('COVERAGE_GAP', None): False}
    assert problems(data, at((0, 0)), at()) == {('COVERAGE_GAP', None): False}
    assert problems(data, at((0, 0)), at((0, 0))) == {('UNAVAILABLE', uid('p0')): True}, 'they stay on it, and it is as it was'


def test_a_shared_duty_is_projected_once_and_its_unchanged_seat_never_decoded(monkeypatch):
    """Replacing an absent person compares the issued, as-planned and remaining duties."""
    data = snapshot({**WEEK, 'duties': FOUR_DAYS[:2], 'cover': {DAY: [2, None]}, 'leave': [(0, 0)], 'placed': [(0, 1), (1, 2)]})
    data['workspace']['base_publication_id'] = uid('publication')
    issued = with_places(data, at((0, 0)))['shifts'][0]
    changed, shared = data['shifts']
    data.update(_published_sessions=[issued, shared], _published_session_checks=set(data['focus_ids']),
                person_rule_subjects=set(data['people']))
    result = evaluate(data, explain_findings=False, _skip_rounds=True)
    original = deepcopy((data, result))
    [unchanged] = published_problems.seats([shared]).values()
    codec = Mock(wraps=json)
    monkeypatch.setattr(published_problems, 'json', codec)
    evaluate_again = Mock(wraps=evaluate)
    monkeypatch.setattr(published_problems, 'evaluate', evaluate_again)

    found = compare_with_published(data, result)['findings']
    assert [(f['shift_id'], f['code'], bool(f.get('already_published'))) for f in found] == [
        (changed['id'], 'COVERAGE_GAP', True), (shared['id'], 'COVERAGE_GAP', True)]
    checks = [call.args[0] for call in evaluate_again.call_args_list]
    assert [places_of(check) for check in checks] == [at((0, 0), (1, 2)), at((0, 0), (1, 2)), at((1, 2))]
    assert [len(check['availability']) for check in checks] == [1, 2, 1]  # Only the middle check cuts the duty out of leave.
    assert (data, result) == original
    encoded = [json.dumps(*call.args, **call.kwargs) for call in codec.dumps.call_args_list]
    decoded = [call.args[0] for call in codec.loads.call_args_list]
    assert (encoded.count(unchanged), decoded.count(unchanged)) == (1, 0)


def test_a_gap_the_change_opens_is_not_filed_under_an_older_absence():
    """Two people hold the session, one of them away. The change takes the other one off."""
    data = rota({'minimum': 1, 'leave': [[0, 0]]}, FOUR_DAYS[:1])
    checked = check(data, at((0, 0), (0, 1), (1, 2)), at((0, 0), (1, 2)))
    assert {f['code']: bool(f.get('already_published')) for f in checked['findings'] if f['severity'] == 'error'} == {
        'UNAVAILABLE': True, 'COVERAGE_GAP': False}
    summary = rota_summary({**checked, 'scope': 'published_changes', 'older_problems_stop': False})['fix_list']
    assert summary['summary']['submit_blocked'] and [c['level'] for c in summary['causes'] if 'COVERAGE_GAP' in str(c['evidence'])] == ['must']


def test_a_place_over_its_limit_stays_as_full_or_gets_fuller():
    """Day and late share an afternoon in a place for one session; the day two days later stands alone."""
    data, places = rota({}, [[0, DAY], [0, LATE], [2, DAY]]), at((0, 0), (1, 1), (2, 2))
    data['locations'] = {key: {**row, 'capacity': 1} for key, row in data['locations'].items()}
    full = ('RESOURCE_CAPACITY', None)
    assert problems(data, places, at((0, 1), (1, 0), (2, 2))) == {full: True}
    for number, *times in ((1, '2027-06-14T13:00:00+00:00', '2027-06-14T22:00:00+00:00'),  # an hour longer beside the other one
                           (2, '2027-06-14T14:00:00+00:00', '2027-06-14T22:00:00+00:00')):  # a third one at that time
        assert problems(data, places, places, times={uid(f'd{number}'): times}) == {full: False}, number


def test_an_improvement_for_one_person_hides_nothing_another_person_gets():
    rule, duties, published, *_ = ROWS['max_duties']
    data, before = rota(rule, duties, rule), [*published, (0, 1), (1, 1)]
    after = [(0, 0), (1, 0), (0, 1), (1, 1), (2, 1)]
    assert problems(data, at(*before), at(*after)) == {('MAX_DUTIES', uid('p1')): False}


def test_a_duty_of_the_same_length_at_another_time_is_checked_by_the_other_limits():
    data = snapshot({**WEEK, 'duties': [*FOUR_DAYS, [2, LATE]], 'cover': {DAY: [0, None], LATE: [0, None]},
                     'rules': [[{'kind': 'max_hours', 'hours': 20, 'window': 'week'}, None], [{'kind': 'min_rest', 'hours': 11}, None]]})
    assert problems(data, at((0, 0), (2, 0), (3, 0)), at((0, 0), (4, 0), (3, 0))) == {
        ('MAX_HOURS', uid('p0')): True, ('MIN_REST', uid('p0')): False}


PERSONAL = {'MAX_HOURS', 'MAX_DUTIES', 'CONSECUTIVE_DAYS', 'CONSECUTIVE_DUTY_DAYS', 'CONSECUTIVE_WEEKENDS',
            'RESTRICTION', 'UNAVAILABLE', 'TIME_OVERLAP'}  # not a rest: a run cut short can ask for it earlier, and two duties can become neighbours


def test_a_person_who_only_leaves_duties_gets_no_new_problem():
    seen = Counter()

    @profile(100)
    @given(cases(busy=True), st.data())
    def run(case, draw):
        data = snapshot(case)
        published = places_of(data)
        kept = {place for place in sorted(published) if draw.draw(st.booleans())}
        personal = {key: there for key, there in problems(data, published, kept).items() if key[0] in PERSONAL}
        seen['rotas'] += 1
        seen['somebody leaves and a problem stays'] += bool(personal) and kept != published
        assert all(personal.values()), personal

    run()
    print('ONLY LEAVES', dict(seen), flush=True)
    assert seen['rotas'] >= 60 and seen['somebody leaves and a problem stays']


def test_two_changes_reach_nothing_that_one_change_may_not():
    """Each change is compared with the last published rota, so what the first may not do, two may not do either."""
    seen = Counter()

    @profile(150)
    @given(cases(busy=True, max_people=2), st.data())
    def run(case, draw):
        data = snapshot(case)
        seats = sorted((shift['id'], uid(f'p{n}')) for shift in data['shifts'] for n in range(case['people']))
        states = [places_of(data)]
        for _ in range(2):
            moved = draw.draw(st.sets(st.sampled_from(seats), min_size=1, max_size=2))
            states.append(states[-1] ^ moved)
        first, second, both = (problems(data, *pair) for pair in ((states[0], states[1]), (states[1], states[2]), (states[0], states[2])))
        had = set(problems(data, states[0], states[0]))
        seen['rotas'] += 1
        # What a rule "this person had such a problem already" would let pass.
        seen['wrong by person and kind alone'] += any(not there and key in had for key, there in both.items())
        if all(first.values()) and all(second.values()):
            seen['both changes pass'] += states[0] != states[2]
            assert all(both.values()), Counter(key[0] for key, there in both.items() if not there)

    run()
    print('TWO CHANGES', dict(seen), flush=True)
    assert seen['rotas'] >= 100 and seen['both changes pass'] and seen['wrong by person and kind alone']


GAPS = {'COVERAGE_GAP', 'CAPABILITY_GAP'}
SKILL = uid('skill')


def open_places(data, places, skilled, taken=()):
    """{(session, hour, role): places open}, counted here from the people alone: who is placed and not away in that hour. Whoever
    of them is `taken` off a session counts there as planned."""
    away = [(row['person_id'], aware(row['start']), aware(row['end'])) for row in data['availability']]
    result = {}
    for shift in data['shifts']:
        asked = data['types'][shift['assignment_type_id']]['definition']['requirements'][0]
        hour, end = aware(shift['start']), aware(shift['end'])
        while hour < end:
            there = {pid for sid, pid in places if sid == shift['id'] and ((sid, pid) in taken or not any(p == pid and a <= hour < b for p, a, b in away))}
            result[shift['id'], hour, 'anybody'] = max(0, asked['minimum'] - len(there))
            result[shift['id'], hour, 'skilled'] = max(0, sum(c['minimum'] for c in asked['capabilities']) - len(there & skilled))
            hour += timedelta(hours=1)
    return result


def test_an_open_place_is_older_only_up_to_the_number_that_was_open_before():
    """Random rotas with people away and a role to fill. For each session, hour and role the change may open no further place."""
    seen = Counter()

    @profile(150)
    @given(cases(max_rules=1), st.data())
    def run(case, draw):
        data = snapshot({**case, 'rules': []})
        data['capabilities'] = {SKILL: {'id': SKILL, 'name': 'Synthetic skill', **SINCE}}
        skilled = {uid(f'p{n}') for n in range(case['people']) if draw.draw(st.booleans())}
        data['grants'] = [{'id': uid(f'grant-{pid}'), 'person_id': pid, 'capability_id': SKILL, 'department_id': data['department']['id'],
                           'service_id': None, 'location_id': None, 'assignment_type_id': None, **SINCE} for pid in sorted(skilled)]
        roles = [{'capability_id': SKILL, 'minimum': 1}] if draw.draw(st.booleans()) else []
        for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
            row['definition']['requirements'][0]['capabilities'] = roles
        seats = sorted((shift['id'], uid(f'p{n}')) for shift in data['shifts'] for n in range(case['people']))
        published = places_of(data)
        places = published ^ draw.draw(st.sets(st.sampled_from(seats), min_size=1, max_size=2))
        before, after = (open_places(data, rows, skilled) for rows in (published, places))
        planned = open_places(data, published, skilled, published - places)
        more = {key[0] for key, number in after.items() if number > min(before[key], planned[key])}
        seen['only as planned it was filled'] += bool(more) and all(number <= before[key] for key, number in after.items())
        checked = check(data, published, places)
        listed = rota_summary({**checked, 'scope': 'published_changes', 'older_problems_stop': False})['fix_list']['causes']
        stopped = {sid for cause in listed if cause['level'] == 'must' and GAPS & {row['code'] for row in cause['evidence']} for sid in cause['shift_ids']}
        seen['rotas'] += 1
        seen['a place opens'] += bool(more)
        # What a rule "this session had a problem already" would let pass.
        had = {key[0] for key, number in before.items() if number} | {f['shift_id'] for f in checked['findings'] if f['code'] == 'UNAVAILABLE'}
        seen['wrong by session alone'] += bool(more & had)
        assert stopped == more

    run()
    print('OPEN PLACES', dict(seen), flush=True)
    assert seen['rotas'] >= 100 and seen['a place opens'] and seen['wrong by session alone'] and seen['only as planned it was filled']


TOO_MANY = {'code': 'QUOTA_SCOPE_LIMIT', 'severity': 'error', 'message': 'This limit could not be checked', 'shift_id': None, 'person_id': None,
            'start': None, 'end': None, 'rule_id': uid('rule'), 'detail': None}


def marks(rows, before, places=((0, 0), (1, 1)), published=((0, 0), (1, 1))):
    data = rota({}, FOUR_DAYS)
    found = mark_already_published(rows, {'findings': before}, with_places(data, at(*places))['shifts'], with_places(data, at(*published))['shifts'])
    return [bool(row.get('already_published')) for row in found]


@pytest.mark.parametrize('unknown,own_duties_only', [
    ({}, False), ({'code': 'MAX_HOURS', 'proven': False}, False), ({'code': 'MAX_HOURS', 'implementation_error': True}, False),
    ({'code': 'QUOTA_CONTEXT_MISSING'}, False), ({'code': 'QUOTA_PRORATION_UNRESOLVED'}, True), ({'code': 'QUOTA_PRESENCE_INVALID'}, True)])
def test_a_limit_that_could_not_be_checked_is_older_only_for_a_person_the_change_leaves_alone(unknown, own_duties_only):
    """p0 gets another duty or loses theirs; p1 keeps theirs. Without a person nobody can say whom it is about. Only the kinds known to be
    about one person's own duties pass."""
    nobody, given, alone = ({**TOO_MANY, **unknown, 'person_id': person} for person in (None, uid('p0'), uid('p1')))
    for places in ([(0, 0), (2, 0), (1, 1)], [(1, 1)]):
        assert marks([nobody, given, alone], [nobody, given, alone], places) == [False, False, own_duties_only]
    assert marks([alone], [given], [(1, 1)]) == [False], 'it could be checked before'


@pytest.mark.parametrize('code,own_duties_only', [
    ('QUOTA_PRORATION_UNRESOLVED', True), ('QUOTA_PRESENCE_INVALID', True), ('SUPERVISOR_SCOPED_CAPACITY', False), ('SUPERVISOR_CAPACITY', False),
    ('SUPERVISION_PAIRING', False), ('SUPERVISION_GAP', False), ('LEAD_GAP', False), ('COVERAGE_GAP', False), ('SCOPED_COVERAGE_GAP', False),
    ('RESOURCE_CAPACITY', False), ('QUOTA_SCOPE_LIMIT', False), ('QUOTA_CONTEXT_MISSING', False)])
def test_an_unchecked_limit_that_others_decide_too_stops_when_one_of_them_changes(code, own_duties_only):
    """p1 stays where they are; the colleague beside them is replaced."""
    row = {**TOO_MANY, 'code': code, 'proven': False, 'person_id': uid('p1'), 'shift_id': uid('d0')}
    assert marks([row], [row], [(0, 2), (0, 1)], [(0, 0), (0, 1)]) == [own_duties_only]


def test_an_absence_alone_passes_beside_a_limit_that_could_not_be_checked():
    rows = [{**TOO_MANY, 'person_id': person} for person in (None, uid('p0'), uid('p1'))]
    check = with_absences_alone({'findings': rows, 'change_findings': rows, 'older_problems_stop': False}, {uid('p0')})
    assert [stops_change(check, row) for row in check['findings']] == [False, False, True]


@pytest.mark.parametrize('before,now,older', [(1, 1, [True]), (1, 2, [True, False]), (2, 2, [True, True]), (2, 1, [True])])
def test_of_two_equal_problems_where_there_was_one_the_second_is_new(before, now, older):
    gap = {**TOO_MANY, 'code': 'COVERAGE_GAP', 'shift_id': uid('d0'), 'rule_id': None, 'detail': {'required': 2, 'scheduled': 1}}
    assert marks([gap] * now, [gap] * before) == older
    group = {**gap, 'code': 'UNAVAILABLE', 'person_id': uid('p0'), 'detail': {'derived_findings': [gap] * now}}
    assert marks([group], [{**group, 'detail': {'derived_findings': [gap] * before}}]) == [now <= before]


@pytest.mark.parametrize('before,now,older', [(None, 9, False), (9, None, False), (None, None, True), (9, 9, True), (9, 8, False)])
def test_a_rest_that_had_no_measured_length_excuses_none_that_has(before, now, older):
    def rest(hours, **more):
        return {**TOO_MANY, 'code': 'MIN_REST', 'person_id': uid('p0'), 'shift_id': uid('d1'), **more, 'detail': {
            'previous_shift_id': uid('d0'), 'next_shift_id': uid('d1'), **({} if hours is None else {'actual_hours': hours})}}
    # Now at another time, so the finding is not simply the same one.
    assert marks([rest(now, start='2027-06-15T08:00:00+00:00')], [rest(before)], [(0, 0), (1, 0)], [(0, 0), (1, 0)]) == [older]
    assert marks([rest(now)], [rest(before)], [(0, 0), (1, 0)], [(0, 0)]) == [False], 'the second duty is new to them'


def test_another_short_rest_of_the_same_run_is_new():
    """The rest after the late duty on Friday is too short. A duty moved from Monday to Saturday closes it and leaves Sunday, the end of the
    longer run, with too little rest before Tuesday: that one was not there."""
    data = rota(None, [[4, LATE], [5, LATE], [6, DAY], [7, DAY], [8, LATE]], {'kind': 'rest_after_duty_run', 'assignment_type_ids': [DAY, LATE], 'run_days': 1, 'hours': 60})
    before, after = [(0, 0), (2, 0), (3, 0), (4, 0)], [(0, 0), (1, 0), (2, 0), (4, 0)]
    assert errors(data, before, before) == [('REST_AFTER_DUTY_RUN', True)]
    assert errors(data, before, after) == [('REST_AFTER_DUTY_RUN', False)]


def at_hours(number, start, end, day=18):
    """The session `number` on that day in June at these hours, before and after the change."""
    def edit(sessions):
        for row in [sessions[uid(f'd{number}')], *sessions[uid(f'd{number}')]['participants']]:
            row.update(start=f'2027-06-{day}T{start}:00+00:00', end=f'2027-06-{day}T{end}:00+00:00')
    return edit


@pytest.mark.parametrize('times,older', [(('09:00', '12:00'), True), (('10:00', '16:00'), False), (('14:00', '15:00', 19), False), (('08:00', '17:00'), False)],
                         ids=['inside the run', 'ends as the rest begins', 'begins as the rest ends', 'a longer run'])
def test_the_same_short_rest_stays_older_beside_another_duty_unless_that_one_is_at_its_side(times, older):
    """Friday 8 to 16, then Saturday 14 to 22: too little rest after the run. A second duty is given to the same person."""
    data = rota(None, [[4, DAY], [4, NIGHT if len(times) == 3 else DAY], [5, LATE]], {'kind': 'rest_after_duty_run', 'assignment_type_ids': [DAY], 'run_days': 1, 'hours': 60})
    found = errors(data, [(0, 0), (2, 0)], [(0, 0), (1, 0), (2, 0)], at_hours(1, *times))
    assert (('REST_AFTER_DUTY_RUN', older) in found) and (('REST_AFTER_DUTY_RUN', not older) not in found)


@pytest.mark.parametrize('hours,older', [(('08:00', '15:00'), True), (('07:00', '15:00'), False)], ids=['cut shorter', 'begins earlier'])
def test_an_open_place_stays_older_in_a_session_that_is_only_cut_shorter(hours, older):
    data = rota({}, FOUR_DAYS[:2], {'kind': 'minimum_cover', 'minimum': 2})
    found = errors(data, [(1, 0)], [(1, 0)], changed=move(*hours))
    assert [there for code, there in found if code.endswith('COVERAGE_GAP')] == sorted([True, older])


def test_two_duties_that_become_neighbours_are_a_new_problem():
    """Friday morning, Friday late, Saturday morning: 2 and 10 hours apart. Without the late one the other two are 16 hours apart, and 18 are asked."""
    data = rota(None, [[4, DAY], [4, LATE], [5, DAY]], {'kind': 'min_rest', 'hours': 18})
    three = [(0, 0), (1, 0), (2, 0)]
    before = errors(data, three, three)
    assert before and all(there for _, there in before)
    assert errors(data, three, [(0, 0), (2, 0)]) == [('MIN_REST', False)]


def test_an_open_place_that_falls_in_two_parts_is_as_old_in_both():
    """Somebody who is away for the first hours joins the session: the check reads the place in two parts, and it was open in both."""
    gap = {**TOO_MANY, 'code': 'CAPABILITY_GAP', 'shift_id': uid('d0'), 'detail': {'required': 1, 'available': 0}}
    whole, first, second = ({**gap, 'start': f'2027-06-14T{a}:00:00+00:00', 'end': f'2027-06-14T{b}:00:00+00:00'} for a, b in (('08', '16'), ('08', '10'), ('10', '16')))
    assert marks([first, second], [whole]) == [True, True]
    assert marks([whole], [first]) == [False]


def with_first_hour(data, **needs):
    """Each duty needs these in its first hour, counted from its start, and nothing more later."""
    for row in [*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])]:
        row['definition']['requirements'] = [{**row['definition']['requirements'][0], 'minimum': 0, 'capabilities': [], 'from_minute': 0, 'to_minute': 60, **needs}]
    data['capabilities'], data['grants'] = {SKILL: {'id': SKILL, 'name': 'Synthetic skill', **SINCE}}, []
    return data


@pytest.mark.parametrize('needs', [{'minimum': 2}, {'capabilities': [{'capability_id': SKILL, 'minimum': 1}]}], ids=['people', 'a skill'])
@pytest.mark.parametrize('hours,older', [(('08:00', '12:00'), True), (('09:00', '16:00'), False), (('08:30', '16:00'), False), (('08:00', '18:00'), False), (('07:00', '16:00'), False)],
                         ids=['ends earlier', 'begins an hour later', 'begins half an hour later', 'ends later', 'begins earlier'])
def test_what_a_part_of_a_duty_lacks_is_compared_by_the_clock(needs, hours, older):
    """The part begins with the duty: once the duty begins later, that part lacks somebody at a time when nobody was missing."""
    data = with_first_hour(rota({}, FOUR_DAYS[:2]), **needs)
    assert [there for _, there in errors(data, [(1, 0)], [(1, 0)], changed=move(*hours))] == sorted([True, older])


@pytest.mark.parametrize('comparison,hours,older', [('minimum', ('08:00', '15:00'), False), ('minimum', ('08:00', '16:00'), True), ('maximum', ('08:00', '15:00'), True)],
                         ids=['a minimum missed by more', 'unchanged', 'a maximum passed by less'])
def test_a_shorter_duty_is_worse_for_a_minimum_of_hours(comparison, hours, older):
    rule = {'kind': 'block_quota', 'starts_on': '2027-06-14', 'ends_on': '2027-06-21', 'metric': 'scheduled_hours', 'comparison': comparison,
            'amount': 20 if comparison == 'minimum' else 10}
    data = rota(None, FOUR_DAYS[:2], rule)
    data['policies'][0]['definition']['scope']['person_id'] = uid('p0')
    data['quota_context'] = {'start': '2027-05-01T00:00:00+00:00', 'end': '2027-10-01T00:00:00+00:00', 'complete': True, 'publications': []}
    assert errors(data, [(0, 0), (1, 0)], [(0, 0), (1, 0)], changed=move(*hours)) == [
        ('QUOTA_BELOW_MINIMUM' if comparison == 'minimum' else 'QUOTA_ABOVE_MAXIMUM', older)]


@pytest.mark.parametrize('hours,left', [(('08:00', '12:00'), True), (('08:00', '09:00'), True), (('10:00', '16:00'), False)],
                         ids=['the touched part stays', 'less of it stays', 'nothing of it stays'])
@pytest.mark.parametrize('code', ['UNAVAILABLE', 'TIME_OVERLAP'])
def test_a_leave_or_second_duty_that_touches_a_part_of_a_duty_stays_older_when_that_is_cut_shorter(code, hours, left):
    """Tuesday 8 to 16, with a leave or another duty from 7 to 10."""
    data = rota({'leave': [[0, 1]]} if code == 'UNAVAILABLE' else {}, [[0, DAY], [1, DAY], [1, DAY]])
    for row in data['availability']:
        row.update(start='2027-06-15T07:00:00+00:00', end='2027-06-15T10:00:00+00:00')
    places = [(1, 0)] if code == 'UNAVAILABLE' else [(1, 0), (2, 0)]
    found = errors(data, places, places, None if code == 'UNAVAILABLE' else at_hours(2, '07:00', '10:00', 15), move(*hours))
    assert found and {older for _, older in found} == {True} if left else not found


@pytest.mark.parametrize('number', [1, 2])
def test_two_duties_at_once_are_a_new_problem_once_either_of_them_is_elsewhere(number):
    data = with_another_room(rota({}, [[0, DAY], [1, DAY], [1, DAY]]))
    places = [(1, 0), (2, 0)]

    def moved(sessions):
        sessions[uid(f'd{number}')]['location_id'] = ELSEWHERE_ROOM
    assert errors(data, places, places) == [('TIME_OVERLAP', True)]
    assert errors(data, places, places, changed=moved) == [('TIME_OVERLAP', False)]


def test_a_longer_duty_lacks_more_people_and_a_longer_leave_or_second_duty_is_no_older_one():
    data = rota({}, FOUR_DAYS[:2], {'kind': 'minimum_cover', 'minimum': 2})
    assert [there for _, there in errors(data, [(1, 0)], [(1, 0)], changed=move('08:00', '18:00'))] == [False, True]
    data = rota({}, [[0, DAY], [1, DAY], [1, DAY]])
    both = [(1, 0), (2, 0)]
    assert errors(data, both, both, changed=move('08:00', '18:00')) == [('TIME_OVERLAP', False)]


def test_a_rule_that_takes_in_only_the_shorter_duty_is_a_new_problem():
    """No rule names a duty by its length today; whatever takes one in newly has a line that found nothing before."""
    gap = {**TOO_MANY, 'code': 'CAPABILITY_GAP', 'shift_id': uid('d0'), 'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T16:00:00+00:00',
           'rule_id': uid('a rule'), 'detail': {'required': 1, 'available': 0, 'line': 0}}
    shorter = {**gap, 'end': '2027-06-14T12:00:00+00:00'}
    assert marks([shorter], [gap]) == [True]
    assert marks([{**shorter, 'rule_id': uid('another rule')}], [gap]) == [False]
    assert marks([{**shorter, 'detail': {**gap['detail'], 'line': 1}}], [gap]) == [False]


@pytest.mark.parametrize('code,places,older', [
    ('CALENDAR_CLOSED', ((0, 0), (1, 1)), True), ('CALENDAR_CLOSED', ((1, 1),), True), ('CALENDAR_CLOSED', ((0, 1), (1, 1)), False),
    ('A_KIND_NOBODY_THOUGHT_OF', ((0, 1), (1, 1)), False), ('RESOURCE_CAPACITY', ((0, 1), (1, 1)), True)],
    ids=['same person', 'nobody any more', 'another person', 'unknown kind', 'rooms are counted'])
def test_somebody_who_newly_comes_to_a_closed_session_has_a_new_problem(code, places, older):
    closed = {**TOO_MANY, 'code': code, 'shift_id': uid('d0'), 'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T16:00:00+00:00'}
    assert marks([closed], [closed], places) == [older]


def test_a_rule_that_is_met_and_another_as_short_as_it_was_are_two_problems():
    """Two rules ask for as many people of one group each. The change fills the first and leaves the second as short as the first was."""
    gap = {**TOO_MANY, 'code': 'SCOPED_COVERAGE_GAP', 'shift_id': uid('d0'), 'start': '2027-06-14T08:00:00+00:00', 'end': '2027-06-14T16:00:00+00:00',
           'detail': {'required': 2, 'available': 1, 'line': 0}}
    for other in ({'rule_id': uid('another rule')}, {'detail': {**gap['detail'], 'line': 1}}):
        assert marks([{**gap, **other}], [gap]) == [False]
    assert marks([gap], [gap]) == [True]


@pytest.mark.parametrize('code', ['LEAD_NOT_QUALIFIED', 'SUPERVISION_RANK', 'PERSON_INACTIVE', 'A_KIND_NOBODY_THOUGHT_OF'])
@pytest.mark.parametrize('changed', [{'location_id': ELSEWHERE_ROOM}, {'service_ids': [uid('another clinic')]}, {'assignment_type_id': LATE},
                                     {'start': '2027-06-14T07:00:00+00:00'}], ids=['place', 'clinic', 'type', 'time'])
def test_a_duty_moved_to_another_place_clinic_type_or_time_carries_no_older_problem_along(code, changed):
    data = rota({}, FOUR_DAYS)
    row = {**TOO_MANY, 'code': code, 'person_id': uid('p0'), 'shift_id': uid('d0')}
    published = with_places(data, at((0, 0), (1, 1)))['shifts']
    shifts = [{**shift, **(changed if shift['id'] == uid('d0') else {})} for shift in published]

    def older(rows, now):
        return [bool(f.get('already_published')) for f in mark_already_published(rows, {'findings': rows}, now, published)]
    for finding in (row, {**row, 'person_id': None}):
        assert older([finding], published) == [True] and older([finding], shifts) == [False]
    beside = {**row, 'person_id': uid('p1'), 'shift_id': uid('d1')}
    assert older([beside], shifts) == [True], 'a problem of another duty stays what it was'

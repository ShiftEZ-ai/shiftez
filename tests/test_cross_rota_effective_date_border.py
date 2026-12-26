"""#4866: a travel limit holds for a pair when it names either duty, inside one rota and between two.

The evening of 14 Jun 2027 (a Monday) ends at 22:00 at FROM; the morning after begins at 08:00 at TO. The check, both
schedulers, the staffing suggestions and the rule's reach give one answer."""
import copy
from datetime import date, timedelta

import pytest

from apps.api.services import staffing
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as bounded_greedy
from packages.domain.rule_map import _reach_workload_observations
from packages.domain.time import aware
from packages.domain.validation import evaluate
from tests.rota_strategies import ROOM, ROTA, participant, snapshot, uid
from tests.test_cross_rota_scoped_rest_safety import border, proposed, with_control

pytestmark = pytest.mark.invariant(guards=(
    'tests/rota_strategies.py', 'tests/test_cross_rota_scoped_rest_safety.py', 'apps/api/services/staffing.py', 'packages/domain/'))

FROM, TO, AWAY = uid('travel-from'), uid('travel-to'), uid('travel-away')
OWN = ['this rota is the later one', 'this rota is the earlier one', 'one rota']


def travel(own='this rota is the later one', *, scope=None, minutes=601, zone='Etc/UTC', first='2027-06-15', **limit):
    """(case, data): p0 works the evening and the morning; `d0` is the duty the schedulers and suggestions try."""
    rule = {'kind': 'travel_buffer', 'minutes': minutes, 'from_location_id': FROM, 'to_location_id': TO}
    if own == 'this rota is the earlier one':  # The same evening and morning, on this rota's last day and the day after.
        first = (date.fromisoformat(first) - timedelta(days=5)).isoformat()
        limit = {key: value + 5 if key in {'from', 'until'} else value for key, value in limit.items()}
        case = border([5, 'day'], [4, 'late'], rule, zone=zone, first=first, **limit)
    else:
        case = border([-1, 'late'], [0, 'day'], rule, zone=zone, first=first, **limit)
    data = snapshot(case)
    data['locations'].update({place: {**data['locations'][ROOM], 'id': place} for place in (FROM, TO, AWAY)})
    for shift in data['shifts']:
        shift['location_id'] = FROM if shift['assignment_type_id'] == uid('late') else TO
    if own == 'one rota':
        other = next(shift for shift in data['shifts'] if shift['id'] == uid('n0'))
        other['workspace_id'] = ROTA
        other['participants'][0]['fixed'] = True
        data['focus_ids'].append(other['id'])
        data['workspace']['starts_on'] = (date.fromisoformat(first) - timedelta(days=1)).isoformat()
    data['policies'][0]['definition']['scope'].update(scope or {})
    return case, data


def add_duty(data, name, start, end, place):
    """One more duty of p0, of a type of its own, in the rota of the other duty."""
    row = copy.deepcopy(next(shift for shift in data['shifts'] if shift['id'] == uid('n0')))
    row.update(id=uid(name), start=start, end=end, assignment_type_id=uid('hour'), location_id=place,
               participants=[participant(uid(name), uid('p0'), start, end)])
    data['types'][uid('hour')] = {**next(iter(data['types'].values())), 'id': uid('hour'), 'name': 'hour'}
    data['shifts'].append(row)


def reached(data):
    """The pairs the rule's reach shows, over all the days of the case."""
    entries = sorted(((s, p, aware(p['start']), aware(p['end'])) for s in data['shifts'] for p in s['participants']
                      if p['person_id'] == uid('p0')), key=lambda row: row[2])
    rows = _reach_workload_observations(data, data['policies'][0], uid('p0'), entries,
                                        entries[0][2] - timedelta(days=1), entries[-1][3] + timedelta(days=1))
    return {(row['previous_shift_id'], row['next_shift_id']) for row in rows if row.get('previous_shift_id')
            and row['actual'] is not None and row['actual'] < row['limit']}


def emptied(data):
    data = copy.deepcopy(data)
    next(shift for shift in data['shifts'] if shift['id'] == uid('d0'))['participants'] = []
    return data


def suggestion(data):
    data = emptied(data)
    [row] = staffing.check_people(data, next(s for s in data['shifts'] if s['id'] == uid('d0')), None, [uid('p0')])[0]
    return row


def answers(case, data):
    """Whether p0 may hold `d0`: the check, CP-SAT, the basic scheduler, the suggestions and the reach."""
    before = copy.deepcopy(data)
    codes = {f['code'] for f in evaluate(data)['findings']} & {'TRAVEL_BUFFER', 'EXTERNAL_CLASSIFICATION_UNKNOWN'}
    assert data == before, 'evaluation must not change the snapshot'
    added = [proposed(run(with_control(emptied(data), case), 5, deterministic=True)) for run in (cp_sat, bounded_greedy)]
    assert all(uid('d1') in ids for ids in added), 'the control duty stays open only if the scheduler gives up'
    return [not codes, *(uid('d0') in ids for ids in added), suggestion(data)['status'] != 'blocked', not reached(data)]


@pytest.mark.parametrize('own', OWN)
@pytest.mark.parametrize('limit,allowed', [
    ({'type': 'late'}, False), ({'type': 'day'}, False), ({'type': 'night'}, True),
    ({'scope': {'location_id': FROM}}, False), ({'scope': {'location_id': TO}}, False), ({'scope': {'location_id': AWAY}}, True),
    ({'scope': {'weekdays': [0]}}, False), ({'scope': {'weekdays': [1]}}, False), ({'scope': {'weekdays': [3]}}, True),
    ({'scope': {'start_time': '18:00', 'end_time': '21:00'}}, False), ({'scope': {'start_time': '08:00', 'end_time': '10:00'}}, False),
    ({'scope': {'start_time': '04:00', 'end_time': '06:00'}}, True),
    ({'from': -1, 'until': 0}, False), ({'from': 0, 'until': 5}, False), ({'from': 1, 'until': 5}, True),
    ({'type': 'day', 'from': 0, 'until': 5}, False), ({'type': 'late', 'from': -1, 'until': 0}, False),
    ({'type': 'late', 'from': 0, 'until': 5}, True), ({'type': 'day', 'from': -1, 'until': 0}, True),
    ({'minutes': 600}, True),
], ids=str)
def test_a_travel_limit_that_names_either_duty_holds_for_the_pair(own, limit, allowed):
    assert answers(*travel(own, **limit)) == [allowed] * 5


@pytest.mark.parametrize('minutes,allowed', [(660, True), (661, False)])
def test_travel_time_over_a_clock_change_is_elapsed_time(minutes, allowed):
    assert answers(*travel(type='day', minutes=minutes, zone='Europe/London', first='2026-10-25')) == [allowed] * 5


@pytest.mark.parametrize('own', OWN)
@pytest.mark.parametrize('member', ['on the evening', 'on the morning', 'never'])
def test_a_programme_held_on_one_of_the_two_days_is_enough(own, member):
    case, data = travel(own)
    since = {'starts_on': '2020-01-01', 'ends_on': None, 'active': True}
    data['programmes'][uid('course')] = {'id': uid('course'), 'name': 'course', **since}
    dates = {'on the evening': {'ends_on': '2027-06-15'}, 'on the morning': {'starts_on': '2027-06-15'}, 'never': {'ends_on': '2021-01-01'}}
    data['programme_memberships'] = [{'id': uid('held'), 'person_id': uid('p0'), 'department_id': data['department']['id'],
                                      'programme_id': uid('course'), **since, **dates[member]}]
    data['policies'][0]['definition']['scope']['conditions'] = {'match': 'all', 'conditions': [
        {'field': 'programme_ids', 'op': 'any', 'values': [uid('course')]}]}
    assert answers(case, data) == [member == 'never'] * 5


def test_suggestions_refuse_the_person_when_only_the_neighbouring_duty_is_named():
    [found] = suggestion(travel(type='late')[1])['findings']
    assert (found['code'], found['detail']['previous_shift_id'], found['detail']['next_shift_id']) == ('TRAVEL_BUFFER', uid('n0'), uid('d0'))


def test_suggestions_leave_a_pair_with_an_approved_exception_to_the_full_check():
    """The exception covers the night between the two duties, and ends before the duty that is tried does."""
    _, data = travel(type='late')
    data['policies'][0]['definition']['exception_allowed'] = True
    assert suggestion(data)['status'] == 'blocked'
    data['exceptions'] = [{'id': uid('exception'), 'status': 'approved', 'policy_id': data['policies'][0]['id'], 'policy_revision': 1,
                           'person_id': uid('p0'), 'starts_on': '2027-06-14', 'ends_on': '2027-06-16'}]
    assert suggestion(data)['status'] != 'blocked'
    assert {f['code'] for f in evaluate(data)['findings']} == {'RULE_EXCEPTION'}


def test_reach_shows_the_named_pair_and_no_unrelated_one():
    """A second journey, days before the line starts, belongs to neither named duty."""
    _, data = travel('one rota', **{'from': 0, 'until': 5})
    add_duty(data, 'earlier-from', '2027-06-12T08:00:00+00:00', '2027-06-12T09:00:00+00:00', FROM)
    add_duty(data, 'earlier-to', '2027-06-12T10:00:00+00:00', '2027-06-12T11:00:00+00:00', TO)
    data['focus_ids'] += [uid('earlier-from'), uid('earlier-to')]
    assert reached(data) == {(uid('n0'), uid('d0'))}


@pytest.mark.parametrize('limit,named', [
    ({'type': 'day'}, True), ({'scope': {'location_id': TO}}, True), ({'scope': {'weekdays': [1]}}, True),
    # Only the neighbour's evening is named: its external work is that rota's question.
    ({'type': 'late'}, False), ({'scope': {'location_id': FROM}}, False),
], ids=str)
def test_external_work_beside_a_named_duty_is_unknown_to_every_engine(limit, named):
    case, data = travel(minutes=30, **limit)  # No journey is too short here.
    data['availability'].append({'id': uid('elsewhere'), 'person_id': uid('p0'), 'kind': 'external_commitment',
                                 'start': '2027-06-15T20:00:00+00:00', 'end': '2027-06-15T21:00:00+00:00'})
    found = [f for f in evaluate(data)['findings'] if f['code'] == 'EXTERNAL_CLASSIFICATION_UNKNOWN']
    assert [f['shift_id'] for f in found] == [uid('d0')] * named
    assert answers(case, data)[:4] == [not named] * 4


@pytest.mark.parametrize('own', OWN)
@pytest.mark.parametrize('name', ['late', 'day', None])
def test_travel_starts_from_the_short_duty_between_the_two_places(own, name):
    """A-C-B: after C the person sets out from C, so there is no journey from A to B, whatever the limit names."""
    case, data = travel(own, type=name)
    assert answers(case, data) == [False] * 5
    add_duty(data, 'between', '2027-06-15T00:00:00+00:00', '2027-06-15T01:00:00+00:00', AWAY)
    assert answers(case, data) == [True] * 5


@pytest.mark.parametrize('own', OWN)
def test_a_conflict_names_both_duties_when_this_rota_holds_none_the_limit_names(own):
    case, data = travel(own, type='day' if own == 'this rota is the earlier one' else 'late')
    result = cp_sat(emptied(data), 5, deterministic=True)
    assert result['status'] == 'requirements_conflict', result
    [cited] = [row for row in result['conflict']['requirements'] if row['kind'] == 'policy']
    assert cited['rule_id'] == data['policies'][0]['id'] and cited['person_ids'] == [uid('p0')]
    assert cited['session_ids'] == sorted([uid('n0'), uid('d0')])

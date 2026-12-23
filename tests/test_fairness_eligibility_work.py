"""The Fair share audience asks each question once, and answers exactly as asking it for every person and session does."""
from copy import deepcopy
from datetime import date, timedelta
from random import Random

import pytest

from packages.domain import conditions, fairness as f
from packages.domain.candidate_evidence import candidate_eligible, potential_candidate_people
from packages.domain.conditions import change_points, resolved_rule_context
from packages.domain.time import aware
from tests.test_engine_fairness_review import DEPT, policy, uid

RANKS, CLINICS, ROOMS, TYPES, SKILL = [uid(n) for n in (30, 31)], [uid(n) for n in (40, 41, 42)], [uid(n) for n in (50, 51)], [
    uid(n) for n in (60, 61)], uid(70)
PEOPLE = [uid(n) for n in range(1, 8)]


def plain_audience(data, goal, people):
    """The rule itself, with nothing shared or skipped: recorded people, then anyone who took part in or could work a
    session the goal counts."""
    data = resolved_rule_context(data)
    focus, historical = set(data['focus_ids']), data.get('_fair_share_history_shifts', [])
    sessions = [(shift, data, False) for shift in data['shifts'] if shift['id'] in focus] + [
        (shift, {**data, 'locations': shift.get('_fair_share_locations', data['locations'])}, True) for shift in historical]
    history = data['fairness_history'].get(f.goal_identity(goal), {})
    recorded = set(history.get('people', {}))
    potential = potential_candidate_people(data, (shift for shift, _, _ in sessions))

    def able(pid, shift, context, past):
        a, b = aware(shift['start']), aware(shift['end'])
        points = change_points(context, pid, a, b)
        if not (f.goal_applies(context, goal, pid, shift, a, b) or any(
                f.goal_applies(context, goal, pid, shift, lo, hi) for lo, hi in zip(points, points[1:] + [b]) if lo < hi)):
            return False
        return past and any(p['person_id'] == pid for p in shift['participants']) or candidate_eligible(context, pid, shift)

    return [pid for pid in people if pid in recorded or (potential is None or pid in potential) and any(
        able(pid, *session) for session in sessions)]


def session(rnd, number, day):
    night = rnd.random() < .3
    start = f'{day}T{"20" if night else "08"}:00:00+00:00'
    end = f'{day + timedelta(days=night)}T{"08" if night else "12"}:00:00+00:00'
    kind = rnd.choice(TYPES)
    return {'id': uid(100 + number), 'start': start, 'end': end, 'cancelled': False, 'locked': False, 'assignment_type_id': kind,
            'type_revision': 1, 'service_ids': rnd.sample(CLINICS, rnd.randint(0, 2)), 'location_id': rnd.choice(ROOMS),
            'series_id': None, 'attributes': {},
            'type_snapshot': {'name': 'Synthetic duty', 'definition': {'session_units': 1, 'requirements': [{'minimum': 1}],
                'allowed_category_ids': rnd.choice([[], [], [RANKS[0]]])}},
            'participants': [{'person_id': pid, 'start': start, 'end': end, 'participation': 'staff', 'overtime': False,
                              'team_lead': False} for pid in rnd.sample(PEOPLE, rnd.randint(0, 2))]}


def department(rnd, *, current=4, past=10, repeated=False):
    begins, ends = date(2026, 10, 1), date(2026, 11, 1)
    now = [session(rnd, n, begins + timedelta(days=rnd.randrange(30))) for n in range(current)]
    before = [session(rnd, 50 + (n // 2 if repeated else n), date(2026, 8, 1) + timedelta(days=rnd.randrange(60))) for n in range(past)]
    for shift in before[::3]:  # An older publication kept its own places.
        shift['_fair_share_locations'] = {ROOMS[0]: {'parent_id': None}, ROOMS[1]: {'parent_id': None}}
    dated = lambda: rnd.choice([('2020-01-01', None), ('2026-09-01', None), ('2020-01-01', '2026-09-15'), ('2026-10-10', None)])
    rows = lambda field, values, **more: [
        {'id': uid(1000 + rnd.randrange(10 ** 9)), 'person_id': pid, 'department_id': DEPT, field: value,
         'starts_on': span[0], 'ends_on': span[1], 'active': True, **more}
        for pid in PEOPLE for value in values if rnd.random() < .7 for span in [dated()]]
    catalogue = lambda ids: {i: {'id': i, 'name': i[-2:], 'department_id': DEPT, 'active': True, 'starts_on': '2020-01-01',
                                 'ends_on': None, 'parent_id': None} for i in ids}
    data = {'organisation': {'timezone': 'UTC', 'week_start': 0},
            'workspace': {'department_id': DEPT, 'starts_on': str(begins), 'ends_on': str(ends)},
            'people': {pid: {'id': pid, 'display_name': pid[-1], 'active': True, 'inactive_from': None,
                             'tags': rnd.sample(['one', 'two'], rnd.randint(0, 2))} for pid in PEOPLE},
            'memberships': rows('category_id', RANKS), 'eligibilities': rows('service_id', CLINICS),
            'grants': rows('capability_id', [SKILL], service_id=None), 'categories': catalogue(RANKS), 'services': catalogue(CLINICS),
            'locations': {**catalogue(ROOMS), ROOMS[1]: {**catalogue(ROOMS)[ROOMS[1]], 'parent_id': ROOMS[0]}},
            'capabilities': catalogue([SKILL]), 'types': {t: {**catalogue(TYPES)[t], 'revision': 1, 'definition': {
                'session_units': 1, 'requirements': [{'minimum': 1}]}} for t in TYPES},
            'rotations': [], 'programme_memberships': [], 'availability': [], 'policies': [], 'exceptions': [], 'lead_balance': 'off',
            'shifts': now, 'focus_ids': [shift['id'] for shift in now], '_fair_share_history_shifts': before,
            'fairness_history': {}}
    return data


def goal(rnd, number):
    who = rnd.choice([None, None, ('category_ids', 'any', [RANKS[0]]), ('category_ids', 'none', [RANKS[1]]), ('tags', 'any', ['one']),
                      ('person_ids', 'any', PEOPLE[:3]), ('capability_ids', 'any', [SKILL]), ('eligible_service_ids', 'any', CLINICS[:1])])
    where = rnd.choice([None, ('service_ids', 'any', CLINICS[:1]), ('service_ids', 'none', CLINICS[:1]), ('location_ids', 'any', ROOMS[:1]),
                        ('location_ids', 'any', ROOMS[1:]), ('assignment_type_ids', 'any', TYPES[:1])])
    lines = [{'field': field, 'op': op, 'values': values} for field, op, values in filter(None, (who, where))]
    scope = {'conditions': {'match': rnd.choice(['all', 'any']), 'conditions': lines}} if lines else {}
    if rnd.random() < .3:
        scope['weekdays'] = sorted(rnd.sample(range(7), 3))
    if rnd.random() < .2:
        scope.update(start_time='22:00', end_time='06:00')
    rule = {'metric': rnd.choice(['duties', 'hours', 'lead_turns']), 'period': 'rolling', 'period_days': 90}
    if rnd.random() < .3:
        rule['service_ids'] = CLINICS[:2]
    made = {**policy(rule), 'id': uid(500 + number)}
    made['definition']['scope'].update(scope)  # as a catalogue line expands, which may name sessions as well as people
    return made


CACHES = {'_policy_applies_cache': {}, '_scope_interval_cache': {}, '_line_index_cache': {}, '_person_dates_cache': {},
          '_fair_share_eligibility': {}, '_policy_applies_people': True}


@pytest.mark.parametrize('seed', range(40))
def test_the_audience_equals_asking_about_every_person_and_session(seed):
    rnd = Random(seed)
    data = department(rnd, repeated=seed % 4 == 0)
    goals = [goal(rnd, n) for n in range(5)]
    goals.append(f.comparison_goal(goals[:2]))
    data['fairness_history'] = {f.goal_identity(goals[2]): {'people': {PEOPLE[-1]: {'value': 1, 'available': 1}}}}
    untouched = deepcopy((data, goals))
    shared = {**data, **deepcopy(CACHES)}
    for each in goals:
        expected = plain_audience(data, each, PEOPLE)
        # Without caches, and with one set of caches kept across all goals of a read.
        assert f.eligible_people(data, each, PEOPLE) == expected
        assert f.eligible_people(shared, each, PEOPLE) == expected
    assert (data, goals) == untouched


def test_the_generated_departments_reach_both_answers():
    """The comparison above would prove little if everyone, or no one, were always in the audience."""
    sizes = {len(f.eligible_people(data, goal(rnd, 0), PEOPLE)) for seed in range(40)
             for rnd in [Random(seed)] for data in [department(rnd)]}
    assert 0 in sizes and len(sizes) > 4


def test_goals_of_one_read_share_one_rule_view_until_an_input_changes(monkeypatch):
    rnd = Random(3)
    data = {**department(rnd), **deepcopy(CACHES)}
    goals, resolved = [goal(rnd, n) for n in range(4)], []
    original = conditions.resolved_rule_context
    monkeypatch.setattr(conditions, 'resolved_rule_context', lambda value: resolved.append(1) or original(value))
    first = [f.eligible_people({**data}, each, PEOPLE) for each in goals]
    assert len(resolved) == 1
    # A changed input is a new view, never the kept one.
    changed = {**data, 'people': {pid: {**person, 'inactive_from': '2020-01-01'} for pid, person in data['people'].items()}}
    f.eligible_people(changed, goals[0], PEOPLE)
    assert len(resolved) == 2
    assert [f.eligible_people(data, each, PEOPLE) for each in goals] == first
    # The kept view does not hold its own cache, so a finished read is freed at once.
    cache = data['_fair_share_eligibility']
    _, sources, (view, _) = cache['resolved_context']
    assert not any(value is cache for value in [*sources, *view.values()])


def work(monkeypatch, unrelated):
    """How often the audience of ten goals reads the rules' measured view and tests a person against a session."""
    rnd = Random(7)
    data = department(rnd, current=2, past=0)
    for shift in data['shifts']:
        shift.update(service_ids=CLINICS[:1], participants=[])
    elsewhere = [session(rnd, 200 + n, date(2026, 8, 1) + timedelta(days=n % 60)) for n in range(unrelated)]
    for shift in elsewhere:
        shift.update(service_ids=CLINICS[1:2], participants=[])
    data.update(_fair_share_history_shifts=elsewhere, **deepcopy(CACHES))
    counted = {'views': 0, 'tests': 0}

    def count(name, original):
        def wrapped(*args, **kwargs):
            counted[name] += 1
            return original(*args, **kwargs)
        return wrapped

    monkeypatch.setattr(f, 'measurement_context', count('views', f.measurement_context))
    monkeypatch.setattr(f, '_goal_applies', count('tests', f._goal_applies))
    for number in range(10):
        f.eligible_people(data, {**policy({'metric': 'duties', 'service_ids': CLINICS[:1]}), 'id': uid(500 + number)}, PEOPLE)
    monkeypatch.undo()
    return counted


def test_sessions_a_goal_does_not_count_add_no_work_for_each_person(monkeypatch):
    few, many = work(monkeypatch, 5), work(monkeypatch, 200)
    assert few['tests'] == many['tests'] > 0
    assert many['views'] == few['views'] <= 2 * 10  # one view of the draft's rules and one of the past for each goal

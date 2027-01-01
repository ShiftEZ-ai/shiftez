"""Ranked fair turns in the scheduler, the checks and the Apply gate (issue 3851).

One fixed named supervisor; a pool of synthetic trainees in ordered tiers; one trainee
place on each of three duties. The rule is injected into the snapshot: writes stay off.
"""
from collections import Counter
from copy import deepcopy
from datetime import date, datetime, timedelta
import json
import re
from uuid import uuid4

import pytest
from ortools.sat.python import cp_model

from packages.contracts.schemas import RANKED_TURNS, PolicyDefinition
from packages.domain import fairness as f
from packages.domain.cp_sat import generate
from packages.domain.ranked_turns import ranked_goals
from packages.domain.validation import evaluate
from packages.domain.weekly_rounds import verified_rounds
from tests.golden_checks import feasible, place, retime, shift
from tests.scheduler_departments import apply


@pytest.fixture(scope='module')
def supervision(golden_case):
    return golden_case('A-SPREAD-01', lambda data, ids, spec: (data, ids))


def named(people):
    return {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': list(people)}]}


def ranked_rule(data, supervisor, tiers, **rule):
    definition = PolicyDefinition.model_validate({'severity': 'mandatory', 'rule': {
        'kind': 'balance_goal', 'metric': 'pair_exposure', 'pairing': 'supervised', 'partners': named([supervisor]),
        'aim': RANKED_TURNS, 'turn_period': 'rota', 'history_length': 0, 'tiers': [named(tier) for tier in tiers],
        **rule}}).model_dump(mode='json')
    return {'id': str(uuid4()), 'name': 'Synthetic ranked turns', 'department_id': data['workspace']['department_id'],
            'status': 'active', 'active': True, 'starts_on': None, 'ends_on': None, 'revision': 1,
            'definition': definition}


def three_duties(supervision, trainees=4):
    """Supervisor X fixed on three duties that each need exactly one trainee; trainees A, B, C, D."""
    data, ids = deepcopy(supervision)
    supervisor, original = ids['p0'], ids['p2']
    pool = [original]
    for _ in range(trainees - 1):
        pid = str(uuid4())
        pool.append(pid)
        data['people'][pid] = {**data['people'][original], 'id': pid}
        for table in ('memberships', 'eligibilities', 'grants'):
            data[table].extend([{**r, 'id': str(uuid4()), 'person_id': pid}
                                for r in data[table] if r['person_id'] == original])
    data['people'] = {pid: data['people'][pid] for pid in [supervisor, *pool]}
    first, second = shift(data, ids['one']), shift(data, ids['two'])
    third = {**deepcopy(second), 'id': str(uuid4())}
    data['shifts'] = [first, second, third]
    retime(data, third['id'], (datetime.fromisoformat(second['start']) + timedelta(days=2)).isoformat())
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    for definition in [data['types'][ids['duty_type']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=2, maximum=2)
        definition['supervision'].update(trainees_per_supervisor=1, require_pairing=True)
    for duty in data['shifts']:
        place(data, duty['id'], [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    return data, supervisor, pool


def links(draft, supervisor):
    return sorted(p['person_id'] for duty in draft['shifts'] for p in duty['participants']
                  if p.get('supervisor_person_id') == supervisor)


def test_three_places_split_two_and_one_in_the_first_tier_and_the_check_proves_it(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    original = deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == original
    draft = feasible(data, result)
    chosen = links(draft, supervisor)
    assert sorted(chosen.count(pid) for pid in (a, b)) == [1, 2] and c not in chosen and d not in chosen
    report = result['validation']['ranked_turns']
    assert (report['decision'], report['reason']) == ('proven', 'OPTIMAL')
    rows = {(row['person_id'], row['tier']): row for row in report['rows']}
    assert rows[c, 2]['turns'] == 0 and rows[d, 3]['turns'] == 0  # zero turns are listed
    assert verified_rounds(draft, evaluate(draft))


def six_duties(supervision, trainees):
    """Supervisor X fixed on six daily duties (Monday 4 to Saturday 9 January 2027), one trainee place each."""
    data, supervisor, pool = three_duties(supervision, trainees)
    first = data['shifts'][0]
    data['shifts'] = [first]
    for day in range(1, 6):
        duty = {**deepcopy(first), 'id': str(uuid4())}
        data['shifts'].append(duty)
        retime(data, duty['id'], (datetime.fromisoformat(first['start']) + timedelta(days=day)).isoformat())
        place(data, duty['id'], [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    return data, supervisor, pool


def saved_links(data, supervisor, people, fixed=()):
    """Saved links in day order: `people[i]` is X's trainee on duty i; duties in `fixed` are protected work."""
    for n, (duty, person) in enumerate(zip(data['shifts'], people)):
        place(data, duty['id'], [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True},
                                 {'person_id': person, 'supervisor_person_id': supervisor, 'fixed': n in fixed}])


def ranked_rows(report):
    return sorted(((row['person_id'], row['tier'], row['turns'], tuple(sorted(link['shift_id'] for link in row['links'])))
                   for row in report['rows']), key=repr)


def assert_apply_parity(result, draft):
    """The generation's whole-rota proof and the check of the independently applied draft agree exactly."""
    generated, check = result['validation']['ranked_turns'], evaluate(draft)
    applied = check['ranked_turns']
    assert (generated['decision'], generated['reason']) == (applied['decision'], applied['reason']) == ('proven', 'OPTIMAL')
    assert ranked_rows(generated) == ranked_rows(applied)
    assert verified_rounds(draft, check)


@pytest.mark.parametrize(('trainees', 'saved', 'fixed', 'balanced'), [
    (4, (0, 0, 0, 0, 1, 1), (), [1, 1, 2, 2]),
    (4, (0, 0, 0, 0, 1, 1), (0,), [1, 1, 2, 2]),
    (3, (0, 0, 0, 1, 1, 1), (), [2, 2, 2]),
], ids=['4-2-0-0-to-2-2-1-1', '4-2-0-0-keeps-a-protected-link', '3-3-0-to-2-2-2'])
def test_feasible_saved_links_rebalance_to_equal_turns_in_one_tier(supervision, trainees, saved, fixed, balanced):
    data, supervisor, pool = six_duties(supervision, trainees)
    data['policies'] = [ranked_rule(data, supervisor, [pool])]
    saved_links(data, supervisor, [pool[i] for i in saved], fixed)
    protected = {(s['id'], p['id'], p['person_id']) for s in data['shifts'] for p in s['participants']
                 if p.get('supervisor_person_id') and p['fixed']}
    # The saved rota meets every other mandatory rule; only the avoidable repeat blocks it.
    check = evaluate(data)
    assert check['ranked_turns']['decision'] == 'avoidable' and not verified_rounds(data, check)
    assert {f['code'] for f in check['findings'] if f['severity'] == 'error'} == {'RANKED_FAIR_TURNS'}
    assert sorted(links(data, supervisor).count(pid) for pid in pool) == sorted(
        [saved.count(i) for i in range(trainees)])
    data['generation_options'] = {'mode': 'rebalance'}
    original = deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == original
    report = result['validation']['ranked_turns']
    assert sorted(row['turns'] for row in report['rows']) == balanced  # one row per person in the single tier
    draft = feasible(data, result)
    assert sorted(links(draft, supervisor).count(pid) for pid in pool) == balanced
    assert protected <= {(s['id'], p['id'], p['person_id']) for s in draft['shifts'] for p in s['participants']
                         if p.get('supervisor_person_id') == supervisor}  # protected work is never moved
    assert_apply_parity(result, draft)


def test_two_places_give_two_people_one_turn_each_and_list_the_eligible_third_at_zero(supervision):
    data, supervisor, (a, b, c) = three_duties(supervision, trainees=3)
    data['shifts'] = data['shifts'][:2]
    data['focus_ids'] = [s['id'] for s in data['shifts']]
    data['policies'] = [ranked_rule(data, supervisor, [[a, b, c]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    assert sorted(links(draft, supervisor).count(pid) for pid in (a, b, c)) == [0, 1, 1]
    rows = {row['person_id']: row['turns'] for row in result['validation']['ranked_turns']['rows']}
    assert set(rows) == {a, b, c} and sorted(rows.values()) == [0, 1, 1]
    assert_apply_parity(result, draft)


def test_an_uncredentialed_third_is_left_out_and_three_places_split_two_and_one(supervision):
    data, supervisor, (a, b, c) = three_duties(supervision, trainees=3)
    data['eligibilities'] = [r for r in data['eligibilities'] if r['person_id'] != c]  # no clinic eligibility
    data['policies'] = [ranked_rule(data, supervisor, [[a, b, c]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    chosen = links(draft, supervisor)
    assert c not in chosen and sorted(chosen.count(pid) for pid in (a, b)) == [1, 2]
    rows = {row['person_id'] for row in result['validation']['ranked_turns']['rows']}
    assert rows == {a, b}  # someone who could not legally take a place is not compared or listed
    assert_apply_parity(result, draft)


def test_a_refreshed_approved_rule_replaces_its_retired_version(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    retired = ranked_rule(data, supervisor, [[c, d]])
    retired.update(status='retired', active=False)
    refreshed = {**ranked_rule(data, supervisor, [[a, b], [c]]), 'revision': 2}
    data['policies'] = [retired, refreshed]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    chosen = links(draft, supervisor)
    assert sorted(chosen.count(pid) for pid in (a, b)) == [1, 2] and not {c, d} & set(chosen)
    pools = result['validation']['ranked_turns']['pools']
    assert [(pool['rule_id'], pool['revision']) for pool in pools] == [(refreshed['id'], 2)]
    assert_apply_parity(result, draft)


def test_a_hand_edit_that_uses_a_lower_tier_is_avoidable_and_blocks_apply(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    draft = feasible(data, generate(data, 10, deterministic=True))
    duty = next(s for s in draft['shifts'] if any(p.get('supervisor_person_id') for p in s['participants']))
    trainee = next(p for p in duty['participants'] if p.get('supervisor_person_id'))
    trainee['person_id'] = c
    check = evaluate(draft)
    assert check['ranked_turns']['decision'] == 'avoidable'
    assert any(f['code'] == 'RANKED_FAIR_TURNS' and f['severity'] == 'error' for f in check['findings'])
    assert not verified_rounds(draft, check)


def test_no_eligible_first_tier_falls_back_through_the_next_tiers(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    absent = str(uuid4())
    data['policies'] = [ranked_rule(data, supervisor, [[absent], [c], [d]])]
    draft = feasible(data, generate(data, 10, deterministic=True))
    assert links(draft, supervisor) == [c, c, c]  # a forced repeat before the third tier
    report = evaluate(draft)['ranked_turns']
    assert report['decision'] == 'proven'
    assert {link['reason'] for row in report['rows'] for link in row['links']} == {'fallback'}


WEEK = {'turn_period': 'week', 'history_length': 28, 'history_unit': 'days'}


def published(data, counts=None, coverage='complete'):
    """The loader's published history for every ranked interval: complete and empty unless `counts` says otherwise."""
    from packages.domain.ranked_turns import history_probes
    data['fairness_history'] = {f.goal_identity(p): {'people': {}, 'pairs': counts or {}, 'coverage': coverage}
                                for p in history_probes(data, ranked_goals(data))}


def test_earlier_turns_in_the_history_decide_who_repeats(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['organisation']['week_start'] = 0
    data['policies'] = [ranked_rule(data, supervisor, [[a, b]], turn_period='rota', history_length=12,
                                    history_unit='weeks')]
    published(data, {a: {supervisor: 2.0}})
    draft = feasible(data, generate(data, 10, deterministic=True))
    assert links(draft, supervisor).count(a) <= 1
    assert evaluate(draft)['ranked_turns']['decision'] == 'proven'


DATE = re.compile(r'^\d{4}-\d{2}-\d{2}')


def moved(value, days):
    """Every ISO date and time in the synthetic case, moved by whole days (whole weeks keep weekdays)."""
    if isinstance(value, dict):
        return {moved(key, days): moved(item, days) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return type(value)(moved(item, days) for item in value)
    if isinstance(value, str) and DATE.match(value):
        try:
            if len(value) == 10:
                return (date.fromisoformat(value) + timedelta(days=days)).isoformat()
            return (datetime.fromisoformat(value) + timedelta(days=days)).isoformat()
        except ValueError:
            return value
    return value


def fortnight(supervision, second_supervisor=False):
    """Monday 12 October 2026 (week one) and Monday 19 October (week two): one trainee place each."""
    data, supervisor, pool = three_duties(supervision)
    data = moved(data, -84)  # the scenario's Monday 4 January 2027 becomes Monday 12 October 2026
    data['workspace'].update(starts_on='2026-10-12', ends_on='2026-10-26')
    data['organisation']['week_start'] = 0
    first, _, third = data['shifts']
    data['shifts'] = [first, third]
    data['focus_ids'] = [first['id'], third['id']]
    retime(data, third['id'], datetime.fromisoformat(first['start']).replace(day=19).isoformat())
    partners = [supervisor]
    if second_supervisor:
        other = supervision[1]['p1']
        data['people'][other] = moved(supervision[0]['people'][other], -84)
        partners.append(other)
        place(data, third['id'], [{'person_id': other, 'participation': 'supervisor', 'fixed': True}])
        # Y supervises week two only and X week one only, so each duty still needs a trainee.
        away(data, other, '2026-10-12', '2026-10-19')
        away(data, supervisor, '2026-10-19', '2026-10-26')
    return data, partners, pool


def away(data, person, first, end):
    """Approved leave [first, end): the person cannot take another duty's free place on those days."""
    data['availability'] = [*data.get('availability', []), {'id': str(uuid4()), 'person_id': person,
                            'kind': 'approved_leave', 'start': first + 'T00:00:00+00:00', 'end': end + 'T00:00:00+00:00'}]


def weekly(data, partners, tiers, **rule):
    policy = ranked_rule(data, partners[0], tiers, **{**WEEK, **rule})
    policy['definition']['rule']['partners'] = named(partners)
    return policy


def trainee(draft, day, sid=None):
    duty = next(s for s in draft['shifts'] if s['id'] == sid or sid is None and s['start'].startswith(day))
    return next(p for p in duty['participants'] if p.get('supervisor_person_id'))


def test_a_week_one_turn_counts_in_week_two_and_hand_edits_on_either_week_are_checked(supervision):
    data, partners, (a, b, c, d) = fortnight(supervision)
    data['policies'] = [weekly(data, partners, [[a, b]])]
    [week, following] = sorted(ranked_goals(data), key=lambda goal: goal['_period_override'])
    assert ranked_report_dates(data, week) == ('2026-10-12', '2026-10-18', '2026-09-14', '2026-10-11')
    published(data)
    draft = feasible(data, generate(data, 10, deterministic=True))
    one, two = trainee(draft, '2026-10-12')['person_id'], trainee(draft, '2026-10-19')['person_id']
    assert {one, two} == {a, b}  # week one's turn is week two's history
    assert evaluate(draft)['ranked_turns']['decision'] == 'proven'
    for day, person in (('2026-10-19', one), ('2026-10-12', two)):  # either week's edit repeats one person
        edited = deepcopy(draft)
        trainee(edited, day)['person_id'] = person
        check = evaluate(edited)
        assert check['ranked_turns']['decision'] == 'avoidable' and not verified_rounds(edited, check)


def ranked_report_dates(data, goal):
    from packages.domain.ranked_turns import resolved
    dates = resolved(data, goal)
    return dates['period']['starts_on'], dates['period']['ends_on'], dates['history']['starts_on'], dates['history']['ends_on']


def test_no_history_and_another_supervisor_keep_week_two_on_its_own(supervision):
    for second_supervisor, rule in ((False, {'history_length': 0, 'history_unit': None}), (True, {})):
        data, partners, (a, b, c, d) = fortnight(supervision, second_supervisor)
        data['policies'] = [weekly(data, partners, [[a, b]], **rule)]
        published(data)
        draft = feasible(data, generate(data, 10, deterministic=True))
        repeated = deepcopy(draft)
        trainee(repeated, '2026-10-19')['person_id'] = trainee(repeated, '2026-10-12')['person_id']
        assert evaluate(repeated)['ranked_turns']['decision'] == 'proven', second_supervisor


@pytest.mark.parametrize('coverage', [None, 'missing', 'ambiguous'])
def test_unknown_history_leaves_a_generated_order_unverified(supervision, coverage):
    data, partners, (a, b, c, d) = fortnight(supervision)
    data['policies'] = [weekly(data, partners, [[a, b]])]
    if coverage:
        published(data, coverage=coverage)
    result = generate(data, 10, deterministic=True)
    report = result['validation']['ranked_turns']
    assert (report['decision'], report['reason']) == ('unverified', 'unknown_history')
    draft = apply(data, result)
    check = evaluate(draft)
    assert check['ranked_turns']['reason'] == 'unknown_history' and not verified_rounds(draft, check)


def test_competing_fixed_work_takes_a_first_tier_person_without_a_lower_tier(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    first = data['shifts'][0]
    other = supervision[1]['p1']
    data['people'][other] = supervision[0]['people'][other]
    busy = {**deepcopy(first), 'id': str(uuid4())}
    data['shifts'].append(busy)
    data['focus_ids'].append(busy['id'])
    place(data, busy['id'], [{'person_id': other, 'participation': 'supervisor', 'fixed': True},
                             {'person_id': a, 'fixed': True, 'supervisor_person_id': other}])
    # Y is fixed on the competing duty and away on the other days, so every X duty still needs a trainee.
    day = datetime.fromisoformat(first['start']).date()
    away(data, other, (day + timedelta(days=1)).isoformat(), (day + timedelta(days=7)).isoformat())
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c]])]
    draft = feasible(data, generate(data, 10, deterministic=True))
    assert trainee(draft, None, first['id'])['person_id'] == b
    chosen = links(draft, supervisor)
    assert sorted(chosen.count(pid) for pid in (a, b)) == [1, 2] and c not in chosen
    assert evaluate(draft)['ranked_turns']['decision'] == 'proven'


def test_partial_apply_and_reload_keep_the_same_counts_and_links(supervision):
    data, partners, (a, b, c, d) = fortnight(supervision)
    data['policies'] = [weekly(data, partners, [[a, b]])]
    published(data)
    result = generate(data, 10, deterministic=True)
    week_one = next(s['id'] for s in data['shifts'] if s['start'].startswith('2026-10-12'))
    partial = apply(data, {**result, 'additions': [row for row in result['additions'] if row['shift_id'] == week_one],
                           'removals': []})
    check = evaluate(partial)
    reloaded = evaluate(json.loads(json.dumps(partial)))
    rows = lambda report: [(row['pool'], row['person_id'], row['tier'], row['prior'], row['earlier'], row['turns'],
                            row['links']) for row in report['rows']]
    assert rows(check['ranked_turns']) == rows(reloaded['ranked_turns'])
    assert check['ranked_turns']['decision'] == reloaded['ranked_turns']['decision']
    # Week one's applied turn is week two's prior count after the reload.
    one = trainee(partial, '2026-10-12')['person_id']
    week_two = [row for row in reloaded['ranked_turns']['rows'] if row['person_id'] == one
                and row['prior'] == 1 and row['turns'] == 0]
    assert week_two


def test_an_unproved_order_is_unverified_and_never_cleared(supervision, monkeypatch):
    from packages.domain.solver_control import SolverControl
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    data['policies'] = [ranked_rule(data, supervisor, [[a, b], [c], [d]])]
    draft = feasible(data, generate(data, 10, deterministic=True))
    for status in (cp_model.FEASIBLE, cp_model.UNKNOWN):
        monkeypatch.setattr(SolverControl, 'solve', lambda *_: status)
        check = evaluate(draft)
        assert check['ranked_turns']['decision'] == 'unverified' and not check['valid']
        assert not verified_rounds(draft, check)


def test_an_advisory_fair_share_control_keeps_its_weighted_path(supervision):
    data, supervisor, (a, b, c, d) = three_duties(supervision)
    advisory = ranked_rule(data, supervisor, [[a, b]])
    rule = advisory['definition']['rule']
    rule.update(aim='min_per_pair', amount=1)
    for key in ('tiers', 'turn_period', 'history_length', 'history_unit'):
        rule.pop(key, None)
    advisory['definition'] = PolicyDefinition.model_validate({**advisory['definition'], 'severity': 'advisory'}).model_dump(mode='json')
    data['policies'] = [advisory]
    result = generate(data, 10, deterministic=True)
    assert result['status'] == 'candidate_feasible'
    assert not any(row['name'].startswith('ranked_') for row in result['objectives'])
    assert 'ranked_turns' not in result['validation']


def clone_person(data, original, tables=('memberships', 'eligibilities', 'grants')):
    """Another synthetic person with `original`'s dated records from `tables` only."""
    pid = str(uuid4())
    data['people'][pid] = {**data['people'][original], 'id': pid}
    for table in tables:
        data[table].extend([{**r, 'id': str(uuid4()), 'person_id': pid}
                            for r in data[table] if r['person_id'] == original])
    return pid


def staffed_duty(data, ids, seated, places, cap):
    """Duty one alone: `seated` fixed people and `places` open places; a supervisor takes at most `cap` trainees."""
    duty = shift(data, ids['one'])
    data['shifts'], data['focus_ids'] = [duty], [duty['id']]
    for definition in (data['types'][ids['duty_type']]['definition'], duty['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=len(seated) + places, maximum=len(seated) + places)
        definition['supervision'].update(trainees_per_supervisor=cap, require_pairing=True)
    place(data, duty['id'], seated)
    return duty


def supervising(pid):
    return {'person_id': pid, 'participation': 'supervisor', 'fixed': True}


def every_partner(data, partners, tiers):
    policy = ranked_rule(data, partners[0], tiers)
    policy['definition']['rule']['partners'] = named(partners)
    return policy


def supervisor_links(draft, supervisors):
    counts = Counter(p.get('supervisor_person_id') for s in draft['shifts'] for p in s['participants'])
    return [counts[pid] for pid in supervisors]


def test_three_seated_supervisors_and_two_trainee_places_give_named_links_one_one_zero(supervision):
    data, ids = deepcopy(supervision)
    x, y, a, b, c = (ids[key] for key in ('p0', 'p1', 'p2', 'p3', 'p4'))
    w = clone_person(data, x)  # a third eligible, granted supervisor
    duty = staffed_duty(data, ids, [supervising(x), supervising(y), supervising(w)], places=2, cap=1)
    data['policies'] = [every_partner(data, [x, y, w], [[a, b], [c]])]
    original = deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == original
    draft = feasible(data, result)
    assert sorted(supervisor_links(draft, [x, y, w])) == [0, 1, 1]
    trainees = {p['person_id'] for p in shift(draft, duty['id'])['participants'] if p.get('supervisor_person_id')}
    assert trainees == {a, b}  # strict first places: the second tier is not used while the first can take them
    assert_apply_parity(result, draft)


def test_two_supervisors_take_three_trainees_two_and_one_and_an_ungranted_colleague_takes_none(supervision):
    data, ids = deepcopy(supervision)
    x, y, a, b, c = (ids[key] for key in ('p0', 'p1', 'p2', 'p3', 'p4'))
    z = clone_person(data, x, tables=('memberships', 'eligibilities'))  # clinic-eligible staff, no supervision grant
    protected = {'person_id': a, 'fixed': True, 'supervisor_person_id': y}
    duty = staffed_duty(data, ids, [supervising(x), supervising(y), {'person_id': z, 'fixed': True}, protected],
                        places=2, cap=2)
    kept = next(p['id'] for p in duty['participants'] if p['person_id'] == a)
    data['policies'] = [every_partner(data, [x, y, z], [[a, b, c]])]
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    links = supervisor_links(draft, [x, y, z])
    assert sorted(links[:2]) == [1, 2] and links[2] == 0
    seats = {p['id']: p for p in shift(draft, duty['id'])['participants']}
    assert (seats[kept]['person_id'], seats[kept]['supervisor_person_id']) == (a, y)  # protected link kept
    assert {p['person_id'] for p in seats.values() if p.get('supervisor_person_id')} == {a, b, c}
    pools = {row['pool']['supervisor_person_id'] for row in result['validation']['ranked_turns']['rows']}
    assert pools <= {x, y} and z not in pools  # no eligible row for the colleague without the grant
    assert_apply_parity(result, draft)


# Controls for the two cases above. Their 1/1/0 and 2/1 splits follow from caps 1 and 2 alone. With
# capacity for a pile, caps and the ranked line both accept 2/0/0 and 3/0: the line counts each named
# supervisor's links on their own and decides who takes a place, not which supervisor. The split comes
# from the scenario's own mandatory Spread evenly line (session, levelled), reused as stored.

def session_spread(supervision):
    data, ids = supervision
    line = next(p for p in data['policies'] if p['id'] == ids['spread'])
    assert line['definition']['rule'] == {**line['definition']['rule'], 'kind': 'spread_evenly', 'holder': 'supervisors',
                                          'within': 'session', 'mode': 'levelled', 'maximum_gap': 1}
    assert line['definition']['severity'] == 'mandatory'
    return deepcopy(line)


def piled(data, duty, seated, supervisor, trainees):
    """A hand-built draft: everyone in `seated` kept, every trainee linked to `supervisor`."""
    place(data, duty['id'], [*seated, *({'person_id': pid, 'supervisor_person_id': supervisor} for pid in trainees)])
    return data


def errors(check):
    return {f['code'] for f in check['findings'] if f['severity'] == 'error'}


def assert_piled_is_legal_without_spread_and_blocked_with_it(data, duty, seated, supervisor, trainees, spread, order):
    witness = piled(deepcopy(data), duty, seated, supervisor, trainees)
    check = evaluate(witness)
    assert check['valid'] and not errors(check), errors(check)
    assert (check['ranked_turns']['decision'], check['ranked_turns']['reason']) == ('proven', 'OPTIMAL')
    assert verified_rounds(witness, check)  # caps, eligibility and the ranked order all accept the pile
    pile = sum(1 for p in seated if p.get('supervisor_person_id') == supervisor) + len(trainees)
    assert supervisor_links(witness, order) == [pile if pid == supervisor else 0 for pid in order]
    witness['policies'].append(spread)
    check = evaluate(witness)
    # The pile now breaks a mandatory rule, so no ranked order can be proved for it: the proof's status is reported.
    assert errors(check) == {'SUPERVISION_LEVEL', 'RANKED_FAIR_TURNS'} and not verified_rounds(witness, check)
    assert (check['ranked_turns']['decision'], check['ranked_turns']['reason']) == ('unverified', 'INFEASIBLE')


def test_with_capacity_for_two_the_ranked_line_accepts_two_zero_zero_and_spread_evenly_gives_one_one_zero(supervision):
    data, ids = deepcopy(supervision)
    spread = session_spread(supervision)
    x, y, a, b, c = (ids[key] for key in ('p0', 'p1', 'p2', 'p3', 'p4'))
    w = clone_person(data, x)
    seated = [supervising(x), supervising(y), supervising(w)]
    duty = staffed_duty(data, ids, seated, places=2, cap=2)
    data['policies'] = [every_partner(data, [x, y, w], [[a, b], [c]])]
    assert_piled_is_legal_without_spread_and_blocked_with_it(data, duty, seated, x, [a, b], spread, [x, y, w])
    data['policies'].append(spread)
    original = deepcopy(data)
    result = generate(data, 10, deterministic=True)
    assert data == original
    draft = feasible(data, result)
    assert sorted(supervisor_links(draft, [x, y, w])) == [0, 1, 1]
    trainees = {p['person_id'] for p in shift(draft, duty['id'])['participants'] if p.get('supervisor_person_id')}
    assert trainees == {a, b}  # the ranked first places still decide who; the spread decides with whom
    assert_apply_parity(result, draft)


def test_with_capacity_for_three_the_ranked_line_accepts_three_zero_and_spread_evenly_gives_two_one(supervision):
    data, ids = deepcopy(supervision)
    spread = session_spread(supervision)
    x, y, a, b, c = (ids[key] for key in ('p0', 'p1', 'p2', 'p3', 'p4'))
    z = clone_person(data, x, tables=('memberships', 'eligibilities'))
    assert {r['service_id'] for r in data['eligibilities'] if r['person_id'] == z} == {
        r['service_id'] for r in data['eligibilities'] if r['person_id'] == x}
    assert not [r for r in data['grants'] if r['person_id'] == z]  # only the supervision grant is missing
    protected = {'person_id': a, 'fixed': True, 'supervisor_person_id': y}
    seated = [supervising(x), supervising(y), {'person_id': z, 'fixed': True}]
    duty = staffed_duty(data, ids, [*seated, protected], places=2, cap=3)
    data['policies'] = [every_partner(data, [x, y, z], [[a, b, c]])]
    assert_piled_is_legal_without_spread_and_blocked_with_it(
        data, duty, [*seated, protected], y, [b, c], spread, [x, y, z])
    ungranted = piled(deepcopy(data), duty, [*seated, protected], z, [b, c])
    assert not evaluate(ungranted)['valid']  # the colleague without the grant cannot hold the pile either
    data['policies'].append(spread)
    result = generate(data, 10, deterministic=True)
    draft = feasible(data, result)
    links = supervisor_links(draft, [x, y, z])
    assert sorted(links[:2]) == [1, 2] and links[2] == 0
    kept = next(p['id'] for p in duty['participants'] if p['person_id'] == a)
    seats = {p['id']: p for p in shift(draft, duty['id'])['participants']}
    assert (seats[kept]['person_id'], seats[kept]['supervisor_person_id']) == (a, y)  # protected link kept
    assert {p['person_id'] for p in seats.values() if p.get('supervisor_person_id')} == {a, b, c}
    assert_apply_parity(result, draft)


@pytest.mark.parametrize('first_tier', ['fixed', 'flexible'])
def test_a_ranked_stage_never_moves_a_shortfall_the_earlier_stages_left(supervision, monkeypatch, first_tier):
    """Issue 3851: with no weekly request stage, the first ranked stage holds every shortfall where the proven earlier
    priorities left it, as ranked_turns._prove does: a better order is never bought by moving a quota breach to
    someone else at an equal total. Either tier order, so the incumbent is the less preferred placement in one."""
    from packages.domain.solver_control import SolverControl
    from tests import test_weekly_rounds as rounds

    data, (first, second), (fixed, flexible) = rounds.weekly(supervision, 2, 2, days=2)
    data['policies'] = []
    a, b = data['shifts']
    for definition in [data['types'][a['assignment_type_id']]['definition'],
                       *(s['type_snapshot']['definition'] for s in data['shifts'])]:
        definition['requirements'][0].update(minimum=2, maximum=2)
        definition['supervision'].update(trainees_per_supervisor=1, require_pairing=True)
    senior = {'person_id': first, 'participation': 'supervisor', 'fixed': True}
    place(data, a['id'], [senior, {'person_id': fixed, 'participation': 'trainee', 'fixed': True,
                                  'supervisor_person_id': first}])
    a['locked'] = True
    place(data, b['id'], [{**senior, 'person_id': second}])
    rounds.mandatory(data, supervision, first, {'kind': 'max_duties', 'maximum': 1, 'window': 'week'})
    for pid in (fixed, flexible):
        # Two identical minimums compete for b's one trainee place: one of them stays short at the same total.
        rounds.mandatory(data, supervision, pid, {'kind': 'block_quota', 'starts_on': '2027-01-05',
                         'ends_on': '2027-01-06', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1})
    tiers = [[fixed], [flexible]] if first_tier == 'fixed' else [[flexible], [fixed]]
    data['policies'].append(ranked_rule(data, second, tiers))
    solve, before, moved = SolverControl.solve, {}, []

    def observe(control, solver, model, tier):
        name = control.context['objective_names'][tier] if isinstance(tier, int) else None
        if name and name.startswith('ranked_') and not moved:
            # The other trainee on b would move the breach; once the earlier stages are proven it is out of reach.
            index = {var.name: i for i, var in enumerate(model.proto.variables)}
            [other] = [pid for pid in (fixed, flexible) if not before[pid]]
            probe = model.clone()
            probe.add(probe.get_bool_var_from_proto_index(index[f"{b['id']}:{other}"]) == 1)
            checker = cp_model.CpSolver()
            checker.parameters.num_search_workers, checker.parameters.max_time_in_seconds = 1, 10
            moved.append(checker.status_name(checker.solve(probe)))
        status = solve(control, solver, model, tier)
        if status == cp_model.OPTIMAL and name in {'coverage', 'diagnostic_minima', 'diagnostic_minimum_depth'}:
            values = {var.name: value for var, value in zip(model.proto.variables, solver.response_proto.solution)}
            before.update({pid: values[f"{b['id']}:{pid}"] for pid in (fixed, flexible)})
        return status

    monkeypatch.setattr(SolverControl, 'solve', observe)
    result = generate(data, 5, diagnostic_proposal=True, deterministic=True)
    assert result['status'] == 'candidate_with_gaps'
    assert sum(before.values()) == 1 and moved == ['INFEASIBLE']
    [added] = result['additions']
    assert added['shift_id'] == b['id'] and before[added['participant']['person_id']]
    generated = result['validation']['ranked_turns']
    applied = evaluate(apply(data, result))['ranked_turns']
    assert (generated['decision'], generated['reason']) == (applied['decision'], applied['reason']) == ('proven', 'OPTIMAL')
    assert ranked_rows(generated) == ranked_rows(applied)


@pytest.mark.parametrize('ranked', [True, False])
def test_a_stopped_run_delivers_a_found_rota_but_never_an_unproven_order(supervision, ranked):
    """A schedule found before Stop always arrives, except where it would claim a strict order nobody proved."""
    data, supervisor, pool = three_duties(supervision)
    if ranked:
        data['policies'].append(ranked_rule(data, supervisor, [pool[:2], pool[2:]]))
    update = {}

    def progress(row):
        if row['stage'] == 'improving':
            update['stop'] = True

    result = generate(data, 20, deterministic=True, progress=progress, search_control=lambda: update)
    assert update and result['search_stop']['reason'] == 'operator_stop'
    if ranked:
        assert result['status'] == 'needs_more_time' and result['additions'] == result['removals'] == []
        assert not result['optimality_proven'] and 'validation' not in result
    else:
        assert result['status'] == 'candidate_feasible' and result['additions'] and result['validation']['valid']

"""Pair-exposure planned counts keep partner predicates out of the pair loop."""
from collections import defaultdict
from copy import deepcopy

import pytest

from packages.domain import fairness
from tests.test_engine_fairness_review import DEPT, duty, policy, uid, world


def _tree(*conditions, match='all'):
    return {'match': match, 'conditions': list(conditions)}


def _condition(field, values, op='any'):
    return {'field': field, 'op': op, 'values': list(values)}


def _pair_data():
    people = [uid(20 + number) for number in range(7)]
    who = people[:2]
    partners = people[2:]
    shifts = [
        duty(1, 5, [who[0], partners[0], partners[0], partners[1]]),
        duty(2, 6, [who[0], who[1], partners[2]]),
        duty(3, 7, [who[1]]),
        duty(4, 8, []),
    ]
    data = world(shifts)
    data['people'] = {pid: {'display_name': pid[-1], 'tags': []} for pid in people}
    data['memberships'] = [{'person_id': pid, 'department_id': DEPT, 'starts_on': '2020-01-01'} for pid in people]
    rank = uid(100)
    clinic = uid(101)
    capability = uid(102)
    for membership in data['memberships']:
        membership['category_id'] = None
    data['categories'] = {rank: {'id': rank, 'active': True, 'starts_on': '2020-01-01'}}
    for pid in (partners[0], partners[1]):
        next(row for row in data['memberships'] if row['person_id'] == pid)['category_id'] = rank
    data['generation_role_bindings'] = {
        partners[0]: [{'role': 'senior', 'starts_on': '2020-01-01', 'ends_on': None}],
        partners[1]: [{'role': 'junior', 'starts_on': '2020-01-01', 'ends_on': None}],
    }
    data['eligibilities'] = [{
        'person_id': partners[0], 'service_id': clinic, 'starts_on': '2020-01-01', 'ends_on': None,
    }]
    data['capabilities'] = {capability: {'id': capability, 'active': True, 'starts_on': '2020-01-01'}}
    data['grants'] = [{'person_id': partners[0], 'capability_id': capability, 'starts_on': '2020-01-01',
                      'ends_on': None, 'revoked': False}]
    return data, who, partners, rank, clinic, capability


def _reference_planned(data, policy, who, partners):
    """The pre-4842 pair loop, retained as a small deterministic parity oracle."""
    rule, zone = policy['definition']['rule'], data['organisation']['timezone']
    tz = fairness.zone_info(zone)
    who = set(who)
    first, last = fairness.rota_dates(data)
    periods = {pid: (max(first, start), min(last, end)) for pid in who
               for start, end in [fairness.goal_period(data, policy, pid)]}
    partner_tree = rule.get('partners')
    values, pairs, days = defaultdict(float), defaultdict(float), defaultdict(set)
    focus, partners = set(data['focus_ids']), set(partners)
    closure_policies = fairness.active_absence_closure_policies(data)
    metric = rule['metric']
    for shift in data['shifts']:
        if shift['id'] not in focus or not fairness.counts_in_workload_targets(data, shift, policies=closure_policies):
            continue
        for participant in fairness.metric_participants(metric, shift):
            pid = participant.get('person_id')
            if pid not in who:
                continue
            a, b = fairness.aware(participant['start']), fairness.aware(participant['end'])
            day = a.astimezone(tz).date()
            if not periods[pid][0] <= day < periods[pid][1]:
                continue
            if not fairness.goal_applies(data, policy, pid, shift, a, b):
                continue
            if metric == 'pair_exposure':
                others = ([q['person_id'] for q in shift['participants'] if q['person_id'] != pid]
                          if rule.get('pairing', 'present') == 'present'
                          else [participant['supervisor_person_id']] if participant.get('supervisor_person_id') else [])
                for q in others:
                    if q in partners and fairness.conditions_match(
                            data, partner_tree, q, None, fairness.aware(shift['start']), fairness.aware(shift['end'])):
                        pairs[pid, q] += 1
            elif metric == 'weekends':
                days[pid].update(fairness.participant_weekends(participant, zone, rule))
            else:
                values[pid] += fairness.contribution(metric, shift, participant)
    counted = fairness.open_weekends(data, policy)
    for pid, weekends in days.items():
        values[pid] = len(weekends - {counted.get(pid)})
    return values, pairs


@pytest.mark.parametrize('partner_tree_factory', [
    lambda rank, clinic: _tree(_condition('person_ids', [uid(22), uid(23), uid(24), uid(25)])),
    lambda rank, clinic: _tree(_condition('category_ids', [rank])),
    lambda rank, clinic: _tree(_condition('eligible_service_ids', [clinic])),
    lambda rank, clinic: _tree(_condition('capability_ids', [uid(102)])),
    lambda rank, clinic: _tree(_condition('tags', ['eligible'])),
])
def test_pair_exposure_planned_matches_reference_for_partner_predicates(partner_tree_factory):
    data, who, partners, rank, clinic, _ = _pair_data()
    data['people'][partners[0]]['tags'] = ['eligible']
    data['people'][partners[4]]['tags'] = ['other']
    tree = partner_tree_factory(rank, clinic)
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 2, 'partners': tree},
                  {'person_ids': who})
    original = deepcopy(data)
    expected = _reference_planned(data, goal, who, partners)
    actual = fairness.planned(data, goal, who, partners)
    assert actual == expected
    assert data == original


def test_pair_exposure_planned_checks_each_partner_once_per_duty(monkeypatch):
    data, who, partners, _, _, _ = _pair_data()
    # Make one duty dense enough that the old loop would evaluate k partners k times.
    data['shifts'][0]['participants'] = [
        *[{'person_id': pid, 'start': data['shifts'][0]['start'], 'end': data['shifts'][0]['end'],
           'participation': 'regular', 'overtime': False, 'team_lead': False} for pid in who],
        *[{'person_id': pid, 'start': data['shifts'][0]['start'], 'end': data['shifts'][0]['end'],
           'participation': 'regular', 'overtime': False, 'team_lead': False} for pid in partners],
    ]
    data['focus_ids'] = [data['shifts'][0]['id']]
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': _tree(_condition('person_ids', partners))}, {'person_ids': who})
    calls = []
    original = fairness.conditions_match

    def counted(*args, **kwargs):
        calls.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(fairness, 'conditions_match', counted)
    fairness.planned(data, goal, who, partners)
    assert sorted(calls) == sorted(partners)


@pytest.mark.parametrize('supervisor_in_shift', [False, True])
def test_supervised_pair_exposure_matches_reference_for_present_and_off_shift_supervisors(supervisor_in_shift):
    data, who, partners, _, _, _ = _pair_data()
    supervisor = partners[0]
    shift = data['shifts'][0]
    shift['participants'][0]['supervisor_person_id'] = supervisor
    if supervisor_in_shift:
        shift['participants'].append({
            'person_id': supervisor, 'start': shift['start'], 'end': shift['end'],
            'participation': 'regular', 'overtime': False, 'team_lead': False,
        })
    data['focus_ids'] = [shift['id']]
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'pairing': 'supervised',
                   'partners': _tree(_condition('person_ids', [supervisor]))}, {'person_ids': who})
    assert fairness.planned(data, goal, who, partners) == _reference_planned(data, goal, who, partners)


def test_present_pairing_excludes_self_with_overlapping_duplicate_participants():
    data, who, partners, _, _, _ = _pair_data()
    overlapping = who[0]
    shift = data['shifts'][0]
    shift['participants'] = [
        shift['participants'][0],
        {**shift['participants'][0]},
        {'person_id': partners[0], 'start': shift['start'], 'end': shift['end'],
         'participation': 'regular', 'overtime': False, 'team_lead': False},
    ]
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': _tree(_condition('person_ids', [overlapping, partners[0]]))},
                  {'person_ids': [overlapping]})
    values, pairs = fairness.planned(data, goal, [overlapping], [overlapping, partners[0]])
    assert values == {}
    assert pairs == {(overlapping, partners[0]): 2}
    assert (overlapping, overlapping) not in pairs


def test_present_pairing_ignores_participants_without_person_id():
    data, who, partners, _, _, _ = _pair_data()
    shift = data['shifts'][0]
    shift['participants'].append({'start': shift['start'], 'end': shift['end']})
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': _tree(_condition('person_ids', [partners[0]]))}, {'person_ids': who[:1]})
    values, pairs = fairness.planned(data, goal, who[:1], partners)
    assert values == {}
    assert pairs == {(who[0], partners[0]): 2}


def test_partner_predicate_is_not_called_for_shifts_without_qualifying_who(monkeypatch):
    data, who, partners, _, _, _ = _pair_data()
    shift = data['shifts'][0]
    shift['participants'] = [
        {'person_id': partners[0], 'start': shift['start'], 'end': shift['end'],
         'participation': 'regular', 'overtime': False, 'team_lead': False},
    ]
    data['focus_ids'] = [shift['id']]
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': _tree(_condition('person_ids', [partners[0]]))}, {'person_ids': who})
    calls = []
    original = fairness.conditions_match

    def counted(*args, **kwargs):
        calls.append(args[2])
        return original(*args, **kwargs)

    monkeypatch.setattr(fairness, 'conditions_match', counted)
    assert fairness.planned(data, goal, who, partners) == ({}, {})
    assert calls == []


@pytest.mark.parametrize('predicate', ['category_ids', 'capability_ids'])
def test_partner_rank_and_capability_dates_apply_per_duty(predicate):
    data, who, partners, rank, _, capability = _pair_data()
    data['shifts'] = [
        duty(10, 5, [who[0], partners[0]]),
        duty(11, 6, [who[0], partners[0]]),
    ]
    data['focus_ids'] = [shift['id'] for shift in data['shifts']]
    if predicate == 'category_ids':
        membership = next(row for row in data['memberships'] if row['person_id'] == partners[0])
        membership.update(starts_on='2026-10-06', ends_on='2026-10-07')
        tree = _tree(_condition(predicate, [rank]))
    else:
        grant = next(row for row in data['grants'] if row['person_id'] == partners[0])
        grant.update(starts_on='2026-10-06', ends_on='2026-10-07')
        tree = _tree(_condition(predicate, [capability]))
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': tree}, {'person_ids': who[:1]})
    assert fairness.planned(data, goal, who[:1], partners) == (
        {}, {(who[0], partners[0]): 1})


def test_overlapping_pair_exposure_goals_each_match_the_reference():
    data, who, partners, _, _, _ = _pair_data()
    data['people'][partners[0]]['tags'] = ['eligible']
    goals = [
        policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                'partners': _tree(_condition('person_ids', partners[:2]))}, {'person_ids': who}),
        policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                'partners': _tree(_condition('tags', ['eligible']))}, {'person_ids': who}),
    ]
    for goal in goals:
        assert fairness.planned(data, goal, who, partners) == _reference_planned(data, goal, who, partners)


def test_partner_role_predicate_keeps_reference_parity_for_legacy_snapshots():
    data, who, partners, _, _, _ = _pair_data()
    goal = policy({'metric': 'pair_exposure', 'aim': 'min_per_pair', 'amount': 1,
                   'partners': _tree(_condition('person_ids', partners))}, {'person_ids': who})
    # Current authoring rejects role filters for new partner goals, but issued snapshots may still contain one.
    goal['definition']['rule']['partners'] = _tree(_condition('roles', ['senior']))
    assert fairness.planned(data, goal, who, partners) == _reference_planned(data, goal, who, partners)


def test_non_pair_exposure_planned_output_stays_reference_identical():
    data, who, partners, _, _, _ = _pair_data()
    for metric in ('duties', 'hours'):
        goal = policy({'metric': metric, 'period': 'rota'}, {'person_ids': who})
        assert fairness.planned(data, goal, who, partners) == _reference_planned(data, goal, who, partners)

"""Independent witnesses for rolling Fair share and session-local supervision."""
from collections import Counter
from copy import deepcopy
from uuid import NAMESPACE_URL, uuid5

import pytest
from pydantic import ValidationError

from apps.api.services.planning import adjusted_rules, scoped_adjusted_rule
from packages.contracts.schemas import PolicyDefinition, SpreadEvenly
from packages.domain.feasibility import check
from packages.domain.quotas import quota_context_bounds
from packages.domain.rule_lines import weakens_safety_rules
from packages.domain.rule_map import weakens_safety
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import disabled, feasible, finding, place, register_check, retime, shift, solve
from tests.golden_safety import policy


def check_first_place_choices(data, ids, spec):
    from packages.domain.generation import generate as greedy

    original = disabled(disabled(disabled(data, ids['spread']), ids['weekly']), ids['prefer_second'])
    first, second = ids['one'], ids['two']
    supervisor, other = ids['p0'], ids['p1']
    incumbent, ranked, unranked = (ids[key] for key in ('p2', 'p3', 'p4'))
    seed = spec['expect']['seed_robustness']['seeds'][0]

    def capacity(snapshot, sid, minimum, maximum):
        duty = shift(snapshot, sid)
        for definition in (duty['type_snapshot']['definition'], snapshot['types'][duty['assignment_type_id']]['definition']):
            definition['requirements'][0].update(minimum=minimum, maximum=maximum)

    def order(snapshot, people, eligible_supervisor):
        line, = policy(snapshot, ids['order'])['definition']['rule']['lines']
        line['who'] = {'conditions': [{'field': 'person_ids', 'values': people}]}
        line['settings']['allocation_preference']['supervisor_ids'] = [eligible_supervisor]

    def candidates(snapshot, filled=((10, 1),), *, staffing_order=False):
        basic, solver = greedy(snapshot, 5, deterministic=True), solve(snapshot, seed)
        for result in (basic, solver):
            draft = feasible(snapshot, result)
            check = evaluate(draft)
            assert sorted((row['rank'], row['filled']) for row in check['trainee_places']) == list(filled)
            assert all(f['severity'] == 'warning' for f in check['findings'] if f['code'] == 'OPEN_TRAINEE_PLACE')
            yield draft
        if staffing_order:
            names = [row['name'] for row in solver['objectives']]
            assert names.index('fill:trainee_places:10') < names.index('staffing')

    def with_fair_share(snapshot):
        fair = deepcopy(policy(original, ids['prefer_first']))
        fair.update(id=str(uuid5(NAMESPACE_URL, fair['id'] + ':equal-share')), kind='balance_goal',
                    name='Fair share')
        fair['definition'] = PolicyDefinition.model_validate({
            'severity': 'advisory', 'scope': {},
            'rule': {'kind': 'balance_goal', 'aim': 'equal_share', 'metric': 'duties', 'period': 'rota'},
        }).model_dump(mode='json')
        snapshot['policies'].append(fair)
        snapshot['generation_options']['scoring']['weights']['fairness'] = 1

    base = deepcopy(original)
    base['focus_ids'] = [first]
    initial = [{'person_id': pid, 'participation': 'supervisor', 'fixed': True} for pid in (supervisor, other)] + [
        {'person_id': incumbent, 'participation': 'trainee', 'supervisor_person_id': supervisor, 'fixed': True}]
    place(base, first, initial)
    order(base, [incumbent, ranked], supervisor)
    prefer = policy(base, ids['prefer_first'])['definition']
    prefer['scope']['person_ids'] = [ranked]

    # A protected pair has one possible first place. A movable trainee has two.
    paired = disabled(base, ids['prefer_first'])
    capacity(paired, first, 3, 3)
    place(paired, first, [*initial[:2], {**initial[2], 'fixed': False}])
    line, = policy(paired, ids['order'])['definition']['rule']['lines']
    line['who']['conditions'][0]['values'] = [incumbent]
    line['settings']['allocation_preference'].pop('supervisor_ids')
    paired['generation_options'].update(mode='rebalance', allocation_order='weighted')
    for protection, value in spec['expect']['named_pair_score'].items():
        paired['generation_scope'] = {'protection': protection, 'conditions': {'match': 'all', 'conditions': [
            {'field': 'person_ids', 'op': 'any', 'values': [incumbent, supervisor, other]}]}}
        result = solve(paired, seed)
        draft = feasible(paired, result)
        [trainee] = [p for p in shift(draft, first)['participants'] if p['person_id'] == incumbent]
        if protection == 'keep_existing':
            assert trainee['supervisor_person_id'] == supervisor
        assert result['compiled_component_values']['preferences'] == pytest.approx(value, abs=0.0001)
        assert result['objective_components']['preferences']['value'] == pytest.approx(value, abs=0.0001)

    # A short movable trainee must cover the late interval. Only the full supervisor can pair.
    from datetime import timedelta
    from packages.domain.time import aware
    short = deepcopy(paired)
    capacity(short, first, 2, 3)
    short['generation_scope']['protection'] = 'rebalance_selected'
    duty = shift(short, first)
    middle = aware(duty['start']) + timedelta(hours=2)
    for p in duty['participants']:
        if p['person_id'] == incumbent:
            p['end'] = middle.isoformat()
        if p['person_id'] == other:
            p['segments'] = [{'start': duty['start'], 'end': middle.isoformat()},
                             {'start': (middle + timedelta(hours=1)).isoformat(), 'end': duty['end']}]
    result = solve(short, seed)
    draft = feasible(short, result)
    [trainee] = [p for p in shift(draft, first)['participants'] if p['person_id'] == incumbent]
    assert trainee['end'] == duty['end'] and trainee['supervisor_person_id'] == supervisor
    expected = spec['expect']['extended_trainee_score']
    assert result['compiled_component_values']['preferences'] == pytest.approx(expected, abs=0.0001)
    assert result['objective_components']['preferences']['value'] == pytest.approx(expected, abs=0.0001)

    # The two fixed supervisors fill the first duty. Once the movable booking
    # is gone, neither supervisor covers a new trainee through the break.
    from packages.domain.score import schedule_score
    removed = deepcopy(paired)
    removed['focus_ids'] = [first, second]
    removed['generation_scope']['protection'] = 'rebalance_selected'
    removed['generation_defaults'] = deepcopy(removed['generation_options'])
    for sid in removed['focus_ids']:
        capacity(removed, sid, 0, 2)
    place(removed, second, [initial[0], initial[2]])
    for p in shift(removed, first)['participants']:
        p['segments'] = [{'start': p['start'], 'end': middle.isoformat()},
                         {'start': (middle + timedelta(hours=1)).isoformat(), 'end': p['end']}]
    result = solve(removed, seed)
    draft = feasible(removed, result)
    assert [(r['shift_id'], r['person_id']) for r in result['removals']] == [(first, incumbent)]
    assert {p['person_id'] for p in shift(draft, first)['participants']} == {supervisor, other}
    expected = spec['expect']['removed_segmented_score']
    assert result['compiled_component_values']['preferences'] == pytest.approx(expected['launch'], abs=0.0001)
    assert result['objective_components']['preferences']['value'] == pytest.approx(expected['launch'], abs=0.0001)
    assert result['summary']['score_saved']['components']['preferences']['value'] == expected['saved']
    draft.pop('generation_scope', None)
    assert schedule_score(draft, evaluate(draft))['components']['preferences']['value'] == expected['saved']

    filtered = deepcopy(base)
    line, = policy(filtered, ids['order'])['definition']['rule']['lines']
    settings = line['settings']['allocation_preference']
    settings.pop('supervisor_ids')
    settings['supervisor_conditions'] = {
        'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': [other]}],
    }
    [place_report] = evaluate(filtered)['trainee_places']
    assert place_report['filled'] == 0
    repeat = deepcopy(base)
    capacity(repeat, first, 2, 3)
    place(repeat, first, [initial[0], initial[2]])
    quota = deepcopy(policy(repeat, ids['prefer_first']))
    quota.update(id=str(uuid5(NAMESPACE_URL, quota['id'] + ':target')), kind='block_quota')
    quota['definition'] = PolicyDefinition.model_validate({
        'severity': 'advisory', 'strength': 'high', 'scope': {'person_ids': [ranked]},
        'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'target', 'amount': 1,
                 'starts_on': repeat['workspace']['starts_on'], 'ends_on': repeat['workspace']['ends_on']}
    }).model_dump(mode='json')
    repeat['policies'].append(quota)
    # The snapshot already contains the full synthetic block, which has no publications.
    start, end = quota_context_bounds(quota, repeat['organisation']['timezone'])
    repeat['quota_context'] = {'start': start.isoformat(), 'end': end.isoformat(), 'complete': True, 'publications': []}
    repeat['generation_options']['scoring']['weights']['rules'] = 100
    for draft in candidates(repeat):
        [trainee] = [p for p in shift(draft, first)['participants'] if p['person_id'] == ranked]
        assert trainee['supervisor_person_id'] == supervisor
    tiered_repeat = deepcopy(repeat)
    with_fair_share(tiered_repeat)
    tiered_repeat['generation_options']['allocation_order'] = 'tiered'
    for first_round_share in (0, 0.5):
        tiered_repeat['generation_options']['first_round_fill_time_share'] = first_round_share
        for draft in candidates(tiered_repeat, staffing_order=True):
            [trainee] = [p for p in shift(draft, first)['participants'] if p['person_id'] == ranked]
            assert trainee['supervisor_person_id'] == supervisor

    for mixed in (True, False):
        load = deepcopy(repeat)
        load['generation_options']['allocation_order'] = 'tiered'
        order(load, [incumbent], supervisor)
        lines = policy(load, ids['order'])['definition']['rule']['lines']
        if mixed:
            line = deepcopy(lines[0])
            line['id'] = str(uuid5(NAMESPACE_URL, line['id'] + ':lower-rank'))
            line['who']['conditions'][0]['values'] = [ranked]
            line['numbers']['session_priority']['value'] = 5
            lines.append(line)
        expected = ((5, 1), (10, 1)) if mixed else ((10, 1),)
        for draft in candidates(load, expected):
            pairs = {p['person_id']: p.get('supervisor_person_id') for p in shift(draft, first)['participants']}
            assert {pid: pair for pid, pair in pairs.items() if pair} == {incumbent: supervisor, ranked: supervisor}
            assert not any(f['code'] == 'OPEN_TRAINEE_PLACE' for f in evaluate(draft)['findings'])

    competition = deepcopy(base)
    capacity(competition, first, 4, 4)
    policy(competition, ids['prefer_first'])['definition']['rule']['supervisor_ids'] = [other]
    for draft in candidates(competition):
        people = {p['person_id'] for p in shift(draft, first)['participants']}
        assert ranked in people and unranked not in people
    tiered_competition = deepcopy(competition)
    capacity(tiered_competition, first, 4, 5)
    with_fair_share(tiered_competition)
    tiered_competition['generation_options']['allocation_order'] = 'tiered'
    for draft in candidates(tiered_competition, staffing_order=True):
        people = {p['person_id'] for p in shift(draft, first)['participants']}
        assert people == {supervisor, other, incumbent, ranked}

    another_duty = disabled(deepcopy(original), ids['prefer_first'])
    capacity(another_duty, first, 3, 3)
    place(another_duty, first, initial)
    capacity(another_duty, second, 1, 2)
    place(another_duty, second, [{'person_id': other, 'participation': 'supervisor', 'fixed': True}])
    order(another_duty, [ranked], other)
    another_duty['generation_options']['allocation_order'] = 'tiered'
    for draft in candidates(another_duty):
        [trainee] = [p for p in shift(draft, second)['participants'] if p['person_id'] == ranked]
        assert trainee['supervisor_person_id'] == other
    with_fair_share(another_duty)
    for draft in candidates(another_duty, staffing_order=True):
        [trainee] = [p for p in shift(draft, second)['participants'] if p['person_id'] == ranked]
        assert trainee['supervisor_person_id'] == other

    chosen_supervisor = deepcopy(another_duty)
    place(chosen_supervisor, second, [])
    chosen_supervisor['planning_population'] = {
        **{duty['id']: list(chosen_supervisor['people']) for duty in chosen_supervisor['shifts']},
        **(chosen_supervisor.get('planning_population') or {}), second: [other, ranked],
    }
    for draft in candidates(chosen_supervisor, staffing_order=True):
        roster = {p['person_id']: p for p in shift(draft, second)['participants']}
        assert set(roster) == {other, ranked}
        assert roster[ranked]['supervisor_person_id'] == other

    another_duty['generation_options']['allocation_order'] = 'weighted'
    for draft in candidates(another_duty, ((10, 0),)):
        assert {p['person_id'] for p in shift(draft, second)['participants']} == {other}
    chosen_supervisor['generation_options']['allocation_order'] = 'weighted'
    for draft in candidates(chosen_supervisor, ((10, 0),)):
        assert {p['person_id'] for p in shift(draft, second)['participants']} == {other}


def check_distinct_trainee_reach(data, ids, spec):
    from packages.domain.generation import generate as greedy

    trial = disabled(disabled(disabled(data, ids['spread']), ids['weekly']), ids['prefer_second'])
    first, second, supervisor = (ids[key] for key in ('one', 'two', 'p0'))
    trainees = [ids['p2'], ids['p3']]
    trial['organisation']['week_start'] = 0
    trial['generation_options']['allocation_order'] = 'tiered'
    trial['types'][ids['duty_type']]['definition']['requirements'][0].update(minimum=2, maximum=2)
    for sid in (first, second):
        shift(trial, sid)['type_snapshot']['definition']['requirements'][0].update(minimum=2, maximum=2)
        place(trial, sid, [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    line, = policy(trial, ids['order'])['definition']['rule']['lines']
    line['who'] = {'conditions': [{'field': 'person_ids', 'values': trainees}]}
    line['settings']['allocation_preference'].update(supervisor_ids=[supervisor], count='distinct_trainees')
    favorite = policy(trial, ids['prefer_first'])['definition']['scope']
    favorite.update(weekdays=list(range(7)), person_ids=trainees[:1])
    seed = spec['expect']['seed_robustness']['seeds'][0]
    reach = spec['expect']['distinct_trainee_reach']
    for result in (greedy(trial, 5, deterministic=True), solve(trial, seed)):
        candidate = feasible(trial, result)
        seen = set()
        for sid in (first, second):
            [trainee] = [p for p in shift(candidate, sid)['participants'] if p['participation'] == 'trainee']
            assert trainee['supervisor_person_id'] == supervisor
            seen.add(trainee['person_id'])
        assert seen == set(trainees)
        assert evaluate(candidate)['trainee_places'][0]['filled'] == reach['filled']

    broad = deepcopy(trial)
    non_trainee = ids['p1']
    place(broad, first, [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True},
                         {'person_id': trainees[0], 'participation': 'trainee',
                          'supervisor_person_id': supervisor, 'fixed': True}])
    broad_line, = policy(broad, ids['order'])['definition']['rule']['lines']
    broad_line['who'] = None
    prefer_non_trainee = policy(broad, ids['prefer_first'])['definition']
    prefer_non_trainee['scope'].update(weekdays=list(range(7)), person_ids=[non_trainee])
    prefer_non_trainee['rule'].pop('supervisor_ids', None)
    for result in (greedy(broad, 5, deterministic=True), solve(broad, seed)):
        candidate = feasible(broad, result)
        [assigned] = [p for p in shift(candidate, second)['participants'] if p['person_id'] != supervisor]
        assert assigned['person_id'] in {ids['p3'], ids['p4']}
        assert assigned['person_id'] != non_trainee
        assert assigned['participation'] == 'trainee'
        assert evaluate(candidate)['trainee_places'][0]['filled'] == reach['filled']

    named = {'participation': 'trainee', 'supervisor_person_id': supervisor}
    trial['types'][ids['duty_type']]['definition']['requirements'][0]['maximum'] = 3
    shift(trial, first)['type_snapshot']['definition']['requirements'][0]['maximum'] = 3
    place(trial, first, [{'person_id': supervisor, 'participation': 'supervisor'},
                        *[{'person_id': pid, **named} for pid in trainees]])
    place(trial, second, [{'person_id': supervisor, 'participation': 'supervisor'},
                         {'person_id': trainees[0], **named}])
    # Either trainee can represent the first duty, but only one can use its credit.
    observed = evaluate(trial)
    assert observed['valid'] and observed['trainee_places'][0]['filled'] == reach['filled']
    trial['focus_ids'] = [first]
    assert evaluate(trial)['trainee_places'][0]['filled'] == reach['repeated']
    trial['focus_ids'] = [first, second]
    place(trial, first, [{'person_id': supervisor, 'participation': 'supervisor'},
                        {'person_id': trainees[0], **named}])
    assert evaluate(trial)['trainee_places'][0]['filled'] == reach['repeated']
    trial['organisation']['week_start'] = 1
    assert evaluate(trial)['trainee_places'][0]['filled'] == reach['new_week']


def check_trainee_round_order(data, ids, spec):
    from packages.domain.generation import generate as greedy
    from packages.domain.rule_lines import expand

    trial = disabled(disabled(disabled(data, ids['spread']), ids['weekly']), ids['prefer_second'])
    first, second, supervisor, other = (ids[key] for key in ('one', 'two', 'p0', 'p1'))
    trainees = [ids[key] for key in ('p2', 'p3', 'p4')]
    third = str(uuid5(NAMESPACE_URL, second + ':third'))
    trial['shifts'].append({**deepcopy(shift(trial, second)), 'id': third})
    trial['focus_ids'] = [first, second, third]
    retime(trial, third, '2027-01-06T08:00:00+03:00')
    trial['generation_options']['allocation_order'] = 'tiered'
    original_service = ids['service']
    services = [original_service]
    for index, sid in enumerate((second, third), 2):
        service = str(uuid5(NAMESPACE_URL, sid + ':service'))
        location = str(uuid5(NAMESPACE_URL, sid + ':location'))
        trial['services'][service] = {**trial['services'][original_service], 'id': service, 'name': f'Clinic {index}'}
        trial['locations'][location] = {**trial['locations'][ids['room']], 'id': location, 'name': f'Room {index}'}
        shift(trial, sid).update(service_ids=[service], location_id=location)
        trial['eligibilities'].extend({**item, 'id': str(uuid5(NAMESPACE_URL, item['id'] + service)), 'service_id': service}
            for item in list(trial['eligibilities']) if item['service_id'] == original_service
            and (sid != third or item['person_id'] != trainees[0]))
        services.append(service)
    for sid, supervisors in ((first, [supervisor, other]), (second, [other]), (third, [supervisor])):
        shift(trial, sid)['type_snapshot']['definition']['requirements'][0].update(
            minimum=len(supervisors), maximum=2 if sid == second else 4)
        place(trial, sid, [{'person_id': person, 'participation': 'supervisor', 'fixed': True} for person in supervisors])
    trial['types'][ids['duty_type']]['definition']['requirements'][0].update(minimum=1, maximum=4)

    ranked = policy(trial, ids['order'])
    legacy, = ranked['definition']['rule']['lines']
    assert expand(ranked)[0]['definition']['rule']['trainee_place'] == 1

    def round_line(rank, ordinal, index, named, person=None):
        row = {**deepcopy(legacy), 'id': str(uuid5(NAMESPACE_URL, f"{legacy['id']}:{rank}")),
               'where': {'conditions': [{'field': 'service_ids', 'values': [services[index]]}]},
               'numbers': {'session_priority': {'value': rank, 'level': 'medium'}},
               'settings': {'allocation_preference': {'trainee_place': ordinal, 'supervisor_ids': [named]}}}
        if person is not None:
            row['who'] = {'conditions': [{'field': 'person_ids', 'values': [person]}]}
        return row

    ranks = [round_line(40, 1, 0, supervisor), round_line(30, 1, 1, other),
             round_line(20, 1, 2, supervisor), round_line(10, 2, 0, supervisor),
             round_line(31, 1, 1, other, trainees[1])]
    ranked['definition']['rule']['lines'] = ranks
    invalid = deepcopy(ranked)
    form = invalid['definition']['rule']['lines'][3]
    form['settings']['allocation_preference'].pop('supervisor_ids')
    form['numbers']['session_priority']['level'] = 'mandatory'
    with pytest.raises(ValueError, match='Ranked trainee rounds are scored in order'):
        expand(invalid, stored_goal=False)

    prefer = policy(trial, ids['prefer_first'])
    prefer['definition']['scope']['person_ids'] = trainees[:1]
    cap = {**deepcopy(prefer), 'id': str(uuid5(NAMESPACE_URL, prefer['id'] + ':cap')), 'kind': 'max_duties'}
    cap['definition'] = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'person_ids': trainees},
        'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'},
    }).model_dump(mode='json')
    trial['policies'].append(cap)
    trial['organisation']['week_start'] = 0
    seed = spec['expect']['seed_robustness']['seeds'][0]
    for result in (greedy(trial, 5, deterministic=True), solve(trial, seed)):
        candidate = feasible(trial, result)
        counts = {row['rank']: row['filled'] for row in evaluate(candidate)['trainee_places']}
        assert counts[40] == counts[20] == 1
        assert counts[30] + counts[31] == 1
        assert counts[10] == 0
        assert trainees[0] not in {p['person_id'] for p in shift(candidate, third)['participants']}

    place(trial, second, [{'person_id': other, 'participation': 'supervisor'},
        {'person_id': trainees[1], 'participation': 'trainee', 'supervisor_person_id': other}])
    counts = {row['rank']: row['filled'] for row in evaluate(trial)['trainee_places']}
    assert counts[31] == 1 and counts[30] == 0
    place(trial, first, [{'person_id': pid, 'participation': 'supervisor'} for pid in (supervisor, other)] + [
        {'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor}
        for pid in (trainees[0], trainees[2])])
    observed = evaluate(trial)
    counts = {row['rank']: row['filled'] for row in observed['trainee_places']}
    assert observed['valid'] and counts[40] == counts[10] == 1
    assert counts[20] == 0
    assert any(f['code'] == 'OPEN_TRAINEE_PLACE' and f['shift_id'] == third and f['severity'] == 'warning'
               for f in observed['findings'])


def trainee_place_repair_trial(data, ids):
    """The repair case of `check_trainee_place_repair`: its snapshot and a name for each session and person."""
    from packages.domain.rule_lines import expand

    trial = data
    for key in ('spread', 'weekly', 'prefer_first', 'prefer_second'):
        trial = disabled(trial, ids[key])
    one, two, a, b = (ids[key] for key in ('one', 'two', 'p0', 'p1'))
    t2, t3, t4 = (ids[key] for key in ('p2', 'p3', 'p4'))
    trial['generation_options']['allocation_order'] = 'tiered'
    trial['organisation']['week_start'] = 0
    clinic_one = ids['service']
    clinic_two = str(uuid5(NAMESPACE_URL, two + ':repair-clinic'))
    trial['services'][clinic_two] = {**trial['services'][clinic_one], 'id': clinic_two, 'name': 'Clinic 2'}
    shift(trial, two)['service_ids'] = [clinic_two]
    trial['eligibilities'].extend(
        {**row, 'id': str(uuid5(NAMESPACE_URL, row['id'] + clinic_two)), 'service_id': clinic_two}
        for row in list(trial['eligibilities']) if row['service_id'] == clinic_one and row['person_id'] in (b, t3, t4))
    # Every place is required: session one takes A, B, T4 and one more trainee; session two takes B and a trainee.
    trial['types'][ids['duty_type']]['definition']['requirements'][0].update(minimum=2, maximum=4)
    for sid, size in ((one, 4), (two, 2)):
        shift(trial, sid)['type_snapshot']['definition']['requirements'][0].update(minimum=size, maximum=size)
    place(trial, one, [{'person_id': a, 'participation': 'supervisor', 'fixed': True},
                       {'person_id': b, 'participation': 'supervisor', 'fixed': True},
                       {'person_id': t4, 'participation': 'trainee', 'supervisor_person_id': b, 'fixed': True}])
    place(trial, two, [{'person_id': b, 'participation': 'supervisor', 'fixed': True}])

    ranked = policy(trial, ids['order'])
    legacy, = ranked['definition']['rule']['lines']

    def ranked_line(rank, ordinal, clinic, supervisor, people):
        return {**deepcopy(legacy), 'id': str(uuid5(NAMESPACE_URL, f"{legacy['id']}:repair:{rank}:{ordinal}")),
                'who': {'conditions': [{'field': 'person_ids', 'values': people}]},
                'where': {'conditions': [{'field': 'service_ids', 'values': [clinic]}]},
                'numbers': {'session_priority': {'value': rank, 'level': 'medium'}},
                'settings': {'allocation_preference': {'trainee_place': ordinal, 'supervisor_ids': [supervisor]}}}

    ranked['definition']['rule']['lines'] = [
        ranked_line(40, 1, clinic_one, a, [t3]), ranked_line(30, 1, clinic_one, a, [t2]),
        ranked_line(20, 1, clinic_two, b, [t3]), ranked_line(10, 1, clinic_one, b, [t2]),
        ranked_line(5, 2, clinic_one, b, [t4, t2])]
    # Authored lines: every ranked place is advisory.
    assert {row['definition']['severity'] for row in expand(ranked)} == {'advisory'}
    cap = {**deepcopy(policy(trial, ids['spread'])), 'id': str(uuid5(NAMESPACE_URL, ids['spread'] + ':repair-cap')),
           'kind': 'max_duties', 'active': True}
    cap['definition'] = PolicyDefinition.model_validate({
        'severity': 'mandatory', 'scope': {'person_ids': [t2, t3, t4]},
        'rule': {'kind': 'max_duties', 'maximum': 1, 'window': 'week'}}).model_dump(mode='json')
    trial['policies'].append(cap)
    trial['focus_ids'] = [one, two]
    return trial, {one: 'one', two: 'two', a: 'p0', b: 'p1', t2: 'p2', t3: 'p3', t4: 'p4'}


def check_trainee_place_repair(data, ids, spec):
    """Issue 3665: an open first trainee place decides between equal staffing combinations, and the basic scheduler's
    required-cover repair fills authored advisory ranked places in rank order, not by their count.

    Repair: session one has supervisors A and B with trainee T4 fixed beside B; session two, in another clinic, has
    B. Each trainee works at most once a week, and only B, T3 and T4 may work in clinic two. A basic-scheduler proposal
    that fills T3's rank-40 place in session one first strands session two, so the CP-SAT repair moves T3 and adds T2
    to session one. T2 with A fills a rank-30 first place; with B, a rank-10 first place and B's rank-5 second place.
    A count of filled places prefers B; rank order prefers A.
    """
    import time

    from packages.domain import cp_sat, generation
    from tests.test_staffing_combinations import outcome, place_contest, trainee_places

    expected = spec['expect']['trainee_place_repair']
    seed = spec['expect']['seed_robustness']['seeds'][0]
    equal = expected['equal_combination']
    contest, keys, _ = place_contest((data, ids, seed), ordered='X', group='XY')
    assert trainee_places(contest, keys, seed) == outcome(
        [(session, equal['trainee'], 'S') for session in ('one', 'two')], equal['first_places'])

    repair = expected['repair']
    trial, names = trainee_place_repair_trial(data, ids)
    one, two, a, b = (ids[key] for key in ('one', 'two', 'p0', 'p1'))
    t2, t3, t4 = (ids[key] for key in ('p2', 'p3', 'p4'))

    def counts(draft):
        return {str(row['rank']): row['filled'] for row in evaluate(draft)['trainee_places']}

    # The conflict is real: both hand-built rotas are valid, and B fills more places but lower ranks.
    witnesses = {}
    for supervisor in (a, b):
        draft = deepcopy(trial)
        place(draft, one, [{'person_id': person, 'participation': 'supervisor', 'fixed': True} for person in (a, b)]
              + [{'person_id': t4, 'participation': 'trainee', 'supervisor_person_id': b, 'fixed': True},
                 {'person_id': t2, 'participation': 'trainee', 'supervisor_person_id': supervisor}])
        place(draft, two, [{'person_id': b, 'participation': 'supervisor', 'fixed': True},
                           {'person_id': t3, 'participation': 'trainee', 'supervisor_person_id': b}])
        assert evaluate(draft)['valid'], names[supervisor]
        witnesses[names[supervisor]] = counts(draft)
    assert {key: sum(rows.values()) for key, rows in witnesses.items()} == repair['places_filled']
    assert witnesses['p0'] == repair['ranked_places']

    # The stranded proposal: everyone already in session one, with T3 added there; session two has only B.
    placements = {(one, a), (one, b), (one, t4), (one, t3), (two, b)}
    original = deepcopy(trial)
    first = cp_sat.generate({**trial, '_greedy_required_cover': True, '_greedy_placements': placements}, 30,
                            workers=1, feasibility_only=True, deterministic=True)
    assert first['status'] == 'candidate_feasible' and first['validation']['valid'], first
    repaired, places = generation._repair_trainee_places(trial, placements, first, time.monotonic() + 30, None, True)
    assert trial == original
    assert places['applied'] or places['reason'] == 'not_improved', places
    # Each place stage is proven: by a solve, or at its bound without one.
    assert all(row['proven_optimal'] and row.get('search_status', 'OPTIMAL') == 'OPTIMAL'
               for row in places['stages']), places
    for result in (repaired, solve(trial, seed)):
        draft = feasible(trial, result)
        linked = sorted((names[s['id']], names[p['person_id']], names[p['supervisor_person_id']])
                        for s in draft['shifts'] for p in s['participants']
                        if p['participation'] == 'trainee' and not p.get('fixed'))
        assert linked == [tuple(row) for row in repair['links']], linked
        assert counts(draft) == repair['ranked_places']


@register_check
def check_fair_share(data, ids, spec):
    expected = spec['expect']
    rule_id = ids['share']
    people = {ids[name]: name for name in expected['people']}

    def assert_comparison(snapshot, key):
        goals = [row for row in evaluate(snapshot).get('goals', [])
                 if row['policy_id'] == rule_id and row['metric'] == 'duties']
        separate_groups = key in ('within_group', 'within_group_day_window')
        actual = sorted((row['line_id'] if separate_groups else None,
                         row['period_start'], row['period_end'],
                         sorted((people[p['person_id']], p['planned'], p['expected']) for p in row['people']))
                        for row in goals)
        assert actual == sorted((row.get('line_id'), row['start'], row['end'],
                                 [tuple(person) for person in row['rows']]) for row in expected[key])

    def variant(**updates):
        result = deepcopy(data)
        for line in policy(result, rule_id)['definition']['rule']['lines']:
            goal = line['settings']['balance_goal']
            if goal['metric'] == 'duties':
                goal.update(updates)
        return result

    assert_comparison(data, 'pooled')
    separate = variant(comparison='within_group')
    assert_comparison(separate, 'within_group')
    day_window = {'period_months': None, 'period_days': 32}
    assert_comparison(variant(**day_window), 'day_window')
    assert_comparison(variant(comparison='within_group', **day_window), 'within_group_day_window')
    fixed_variant = variant(exclude_fixed_schedule=True)
    shift(fixed_variant, ids['boundary'])['series_snapshot'] = {
        'definition': {'usual_assignees_fixed': True, 'default_person_ids': [ids['p0']]}
    }
    assert_comparison(fixed_variant, 'exclude_fixed_schedule')

    # One-sided maximum share cap: zero penalty below cap, blocking error above cap when mandatory.
    share_cap = deepcopy(data)
    cap_policy = policy(share_cap, rule_id)
    cap_policy['definition'] = {
        'severity': 'mandatory',
        'strength': 'medium',
        'exception_allowed': False,
        'scope': {'conditions': {'match': 'all', 'conditions': [{'field': 'person_ids', 'values': [ids['p0']]}]}},
        'rule': {
            'kind': 'balance_goal',
            'distribution': 'share',
            'share_bound': 'maximum',
            'target_share': 0.5,
            'within': {'match': 'all', 'conditions': [{'field': 'assignment_type_ids', 'op': 'any', 'values': [ids['second_type']]}]},
            'metric': 'duties',
            'period': 'rota',
            'aim': 'equal_share',
        },
    }
    cap_within = evaluate(share_cap)
    [cap_goal] = [g for g in cap_within.get('goals', []) if g['policy_id'] == rule_id]
    assert cap_goal['people'][0]['status'] == expected['share_bound']['below_status']
    assert not any(f.get('rule_id') == rule_id for f in cap_within['findings'])
    # Exceed the 50% cap (1/2 -> 1/1 on second_type by removing p0's first_type duty).
    cap_exceeded = deepcopy(share_cap)
    shift(cap_exceeded, ids['boundary'])['participants'] = []
    cap_over = evaluate(cap_exceeded)
    [over_finding] = [f for f in cap_over['findings'] if f.get('rule_id') == rule_id]
    assert over_finding['severity'] == expected['share_bound']['above_severity']

    changed_choices = 0
    for seed in expected['seed_robustness']['seeds']:
        assigned = []
        for snapshot, key in ((data, 'pooled'), (separate, 'within_group')):
            candidate = feasible(snapshot, solve(snapshot, seed))
            [assignment] = shift(candidate, ids['choice'])['participants']
            person = people[assignment['person_id']]
            assert person == expected['solver_choice'][key]
            assigned.append(person)
        changed_choices += assigned[0] != assigned[1]
    return {'assertions': {'pooled', 'within_group', 'day_window', 'within_group_day_window',
                           'exclude_fixed_schedule', 'share_bound', 'solver_choice', 'seed_robustness'},
            'bindings': {'share': changed_choices}}


def check_strict_rounds(data, ids, expected, duties, supervisors, trainees):
    from packages.domain.rule_lines import expand

    trial = deepcopy(data)
    order = policy(trial, ids['order'])
    [line] = order['definition']['rule']['lines']
    line['numbers']['session_priority']['level'] = 'mandatory'
    line['settings'] = {'allocation_preference': {'strict_weekly_group': 1}}
    [resolved] = expand(order, stored_goal=False)
    assert resolved['definition']['rule']['strict_weekly_group'] == 1
    for sid in duties:
        place(trial, sid, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                           for pid in supervisors])
    result = solve(trial, expected['seed_robustness']['seeds'][0])
    draft = feasible(trial, result)
    report = evaluate(draft)['weekly_rounds']
    strict = expected['strict_weekly_rounds']
    assert report['decision'] == strict['decision']
    assert sorted(len(cell['links']) for cell in report['supervisors']) == strict['loads']
    for sid in duties:
        for member in shift(draft, sid)['participants']:
            if member['person_id'] in trainees:
                member.update(fixed=False, supervisor_person_id=supervisors[0])
    check = evaluate(draft)
    assert not check['valid'] and check['weekly_rounds']['decision'] == strict['skewed']
    assert any(f['code'] == 'WEEKLY_TRAINEE_ROUNDS' for f in finding_observations(check))
    check_weekly_cover(trial, ids, expected, duties, supervisors, trainees)


def check_ranked_turns(data, ids, expected):
    """Ranked fair turns (issue 3851): one named supervisor, one trainee place per duty, tiers in order.

    The rule is injected into the snapshot, as the weekly round setting is: this version cannot save it.
    """
    from packages.contracts.schemas import RANKED_TURNS
    ranked = expected['ranked_fair_turns']
    supervisor, duties = ids[ranked['supervisor']], [ids[key] for key in ranked['duties']]
    tiers = [[ids[key] for key in tier] for tier in ranked['tiers']]
    trial = deepcopy(data)
    named = lambda people: {'match': 'all', 'conditions': [{'field': 'person_ids', 'op': 'any', 'values': people}]}
    definition = PolicyDefinition.model_validate({'severity': 'mandatory', 'rule': {
        'kind': 'balance_goal', 'metric': 'pair_exposure', 'pairing': 'supervised', 'partners': named([supervisor]),
        'aim': RANKED_TURNS, 'turn_period': 'week', 'history_length': 28, 'history_unit': 'days',
        'tiers': [named(tier) for tier in tiers]}}).model_dump(mode='json')
    trial['policies'] = [{'id': str(uuid5(NAMESPACE_URL, 'golden:ranked-fair-turns')), 'name': 'A-SPREAD-01 ranked turns',
                          'department_id': trial['workspace']['department_id'], 'status': 'active', 'active': True,
                          'starts_on': None, 'ends_on': None, 'revision': 1, 'definition': definition}]
    trial['organisation']['week_start'] = 0
    # The published record before the rota is complete and holds no earlier turns.
    from packages.domain.fairness import goal_identity
    from packages.domain.ranked_turns import history_probes, ranked_goals
    trial['fairness_history'] = {goal_identity(p): {'people': {}, 'pairs': {}, 'coverage': 'complete'}
                                 for p in history_probes(trial, ranked_goals(trial))}
    trial['shifts'] = [shift(trial, sid) for sid in duties]
    trial['focus_ids'] = list(duties)
    # Only the named supervisor and the tiered trainees: another supervisor could fill the second place instead.
    trial['people'] = {pid: trial['people'][pid] for pid in [supervisor, *(pid for tier in tiers for pid in tier)]}
    for definition in [trial['types'][ids['duty_type']]['definition'], *(s['type_snapshot']['definition'] for s in trial['shifts'])]:
        definition['requirements'][0].update(minimum=2, maximum=2)
        definition['supervision'].update(trainees_per_supervisor=1, require_pairing=True)
    for sid in duties:
        place(trial, sid, [{'person_id': supervisor, 'participation': 'supervisor', 'fixed': True}])
    draft = feasible(trial, solve(trial, expected['seed_robustness']['seeds'][0]))
    linked = [p['person_id'] for s in draft['shifts'] for p in s['participants'] if p.get('supervisor_person_id') == supervisor]
    assert sorted(linked.count(pid) for pid in tiers[0]) == ranked['first_tier_turns']
    assert not set(linked) - set(tiers[0])
    assert evaluate(draft)['ranked_turns']['decision'] == ranked['decision']
    member = next(p for p in draft['shifts'][0]['participants'] if p.get('supervisor_person_id') == supervisor)
    member['person_id'] = tiers[1][0]
    check = evaluate(draft)
    assert not check['valid'] and check['ranked_turns']['decision'] == ranked['lower_tier']


def check_weekly_cover(trial, ids, expected, duties, supervisors, trainees):
    from packages.domain.cp_sat import generate
    from packages.domain.proposal_reconciliation import reconcile

    # Start from the same approved rule and eligible population as the spread
    # witness. An unavoidable cover gap is independent of the named allocation.
    trial = deepcopy(trial)
    trial['policies'] = [policy(trial, ids['order'])]
    trial['people'] = {pid: trial['people'][pid] for pid in [*supervisors, *trainees[:2]]}
    a, b = [shift(trial, sid) for sid in duties]
    gap = expected['strict_cover_gap']
    assert a['type_snapshot']['definition']['requirements'][0]['minimum'] == gap['required']
    limited = {**trial, 'shifts': [a], 'focus_ids': [a['id']]}
    result = generate(limited, 5, diagnostic_proposal=True, deterministic=True)
    assert result['status'] == 'candidate_with_gaps'
    assert len(result['additions']) + len(a['participants']) == gap['present']
    plan = reconcile(limited, limited, result, list(range(len(result['additions']))), [], subset_search_percent=20)
    assert plan['status'] == 'ready'
    assert plan['validation']['weekly_rounds']['decision'] == 'proven'
    assert {f['code'] for f in plan['validation']['findings'] if f['severity'] == 'error'} == {gap['code']}

    # A target requests one extra trainee. Its destination is advisory.
    target = expected['strict_target']
    room = str(uuid5(NAMESPACE_URL, 'concurrent-room'))
    trial['locations'][room] = {**trial['locations'][a['location_id']], 'id': room}
    b.update(start=a['start'], end=a['end'], location_id=room)
    for definition in (trial['types'][ids['duty_type']]['definition'], a['type_snapshot']['definition']):
        definition['requirements'][0].update(minimum=1, maximum=3)
    b['type_snapshot']['definition']['requirements'][0].update(
        minimum=target['repeat_minimum'], target=target['repeat_target'], maximum=3)
    place(trial, a['id'], [{'person_id': supervisors[0], 'participation': 'supervisor', 'fixed': True}])
    place(trial, b['id'], [{'person_id': supervisors[1], 'participation': 'supervisor', 'fixed': True},
                           {'person_id': trainees[0], 'participation': 'trainee', 'fixed': True,
                            'supervisor_person_id': supervisors[1]}])
    result = generate(trial, 5, deterministic=True)
    [addition] = result['additions']
    assert addition['shift_id'] == ids[target['first_turn']]
    assert addition['participant']['supervisor_person_id'] == supervisors[0]
    assert evaluate(feasible(trial, result))['weekly_rounds']['decision'] == 'proven'


@register_check
def check_spread(data, ids, spec):
    expected = spec['expect']
    reach_data = data
    weekly_data = disabled(data, ids['order'])
    data = disabled(data, ids['weekly'])
    observed = expected['session_loads']
    supervisors = [ids[name] for name in observed['supervisors']]
    trainees = [ids[name] for name in observed['trainees']]
    duties = [ids[name] for name in observed['duties']]
    rule_id = ids['spread']
    first_places = disabled(data, rule_id)
    data = disabled(data, ids['order'])
    rule = policy(data, rule_id)['definition']['rule']
    assert (rule['holder'], rule['within'], rule['mode'], rule['maximum_gap']) == (
        observed['holder'], observed['within'], observed['mode'], observed['maximum_gap'])

    def loads(snapshot, duty_id):
        participants = shift(snapshot, duty_id)['participants']
        assert {p['person_id'] for p in participants if p['participation'] == 'supervisor'} == set(supervisors)
        members = [p for p in participants if p['participation'] == 'trainee']
        assert {p['person_id'] for p in members} == set(trainees)
        assigned = Counter(p['supervisor_person_id'] for p in members)
        assert assigned.keys() <= set(supervisors)
        return sorted(assigned[pid] for pid in supervisors)

    broken = deepcopy(data)
    for duty_id, supervisor in zip(duties, supervisors, strict=True):
        place(broken, duty_id, [{'person_id': pid, 'participation': 'supervisor'} for pid in supervisors] +
              [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor} for pid in trainees])
        assert loads(broken, duty_id) == observed['skewed']
    def imbalances(snapshot):
        return {(f['shift_id'], f['code'], f['detail']['reason'])
                for f in finding_observations(evaluate(snapshot))
                if f.get('rule_id') == rule_id and f['severity'] == 'error'}

    findings = imbalances(broken)
    assert findings == {(duty_id, observed['code'], 'imbalance') for duty_id in duties}
    rule_off = disabled(broken, rule_id)
    assert evaluate(rule_off)['valid']

    allowed_gap = expected['permitted_gap']
    with pytest.raises(ValidationError, match='Levelled spread uses a maximum gap'):
        SpreadEvenly.model_validate({**rule, 'maximum_gap': allowed_gap})
    maximum_gap = deepcopy(broken)
    settings = policy(maximum_gap, rule_id)['definition']
    settings['rule'] = SpreadEvenly.model_validate({
        **rule, 'mode': 'maximum_gap', 'maximum_gap': allowed_gap}).model_dump(mode='json')
    assert evaluate(maximum_gap)['valid']
    settings['rule']['maximum_gap'] = allowed_gap - 1
    assert imbalances(maximum_gap) == findings

    for seed in expected['seed_robustness']['seeds']:
        draft = feasible(data, solve(data, seed))
        assert all(loads(draft, duty_id) == observed['levelled'] for duty_id in duties)
        on = feasible(broken, solve(broken, seed))
        off = feasible(rule_off, solve(rule_off, seed))
        for duty_id, supervisor in zip(duties, supervisors, strict=True):
            assert loads(on, duty_id) == observed['levelled']
            assert loads(off, duty_id) == observed['skewed']
            assert {p['supervisor_person_id'] for p in shift(off, duty_id)['participants']
                    if p['participation'] == 'trainee'} == {supervisor}
    from packages.domain.generation import generate as greedy
    for duty_id in duties:
        place(first_places, duty_id, [{'person_id': pid, 'participation': 'supervisor', 'fixed': True}
                                      for pid in supervisors])
    without_order = disabled(first_places, ids['order'])
    order = expected['first_trainee_places']
    bound = set()
    for mode in ('weighted', 'tiered'):
        for variant, original in (('with_order', first_places), ('without_order', without_order)):
            trial = {**original, 'generation_options': {**original['generation_options'], 'allocation_order': mode}}
            results = [greedy(trial, 5, deterministic=True),
                       *(solve(trial, seed) for seed in expected['seed_robustness']['seeds'])]
            for result in results:
                candidate = feasible(trial, result)
                for duty_id in duties:
                    assert loads(candidate, duty_id) == order[variant], (mode, variant, result)
                    if variant == 'with_order':
                        bound.add(duty_id)
    week_findings = check_weekly_spread(weekly_data, ids, expected, duties, supervisors, trainees, loads)
    check_distinct_trainee_reach(reach_data, ids, spec)
    check_trainee_round_order(reach_data, ids, spec)
    check_strict_rounds(first_places, ids, expected, duties, supervisors, trainees)
    check_trainee_place_repair(reach_data, ids, spec)
    check_ranked_turns(data, ids, expected)
    return {'assertions': {'session_loads', 'permitted_gap', 'seed_robustness', 'trainee_place_repair', 'ranked_fair_turns',
                           'first_trainee_places', 'distinct_trainee_reach', 'trainee_round_order', 'strict_weekly_rounds',
                           'strict_cover_gap', 'strict_target', 'weekly_loads',
                           'stored_person_adjustment', 'feasibility_findings'},
            'bindings': {'spread': len({duty_id for duty_id, _, _ in findings}),
                         'order': len(bound), 'weekly': week_findings}}


def check_weekly_spread(data, ids, expected, duties, supervisors, trainees, loads):
    week = expected['weekly_loads']
    weekly_id = ids['weekly']
    code = expected['session_loads']['code']
    assert policy(data, weekly_id)['definition']['rule']['within'] == 'calendar_week'
    session_rule, weekly_rule = policy(data, ids['spread']), policy(data, weekly_id)
    assert not weakens_safety_rules([session_rule], [weekly_rule])
    assert weakens_safety_rules([weekly_rule], [session_rule])
    skewed = deepcopy(data)
    for sid in duties:
        pairings = zip(trainees, (supervisors[0], supervisors[0], supervisors[1]), strict=True)
        place(skewed, sid, [{'person_id': pid, 'participation': 'supervisor'} for pid in supervisors] +
              [{'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisor}
               for pid, supervisor in pairings])
        assert loads(skewed, sid) == expected['session_loads']['levelled']

    def breaches(snapshot):
        return [f for f in finding_observations(evaluate(snapshot))
                if f['code'] == code and f['rule_id'] == weekly_id and f['severity'] == 'error']

    [finding] = breaches(skewed)
    detail = finding['detail']
    assert detail['within'] == 'calendar_week' and detail['reason'] == 'imbalance'
    assert set(detail['affected_shift_ids']) == set(duties)
    assert sorted(detail['actual'].values()) == week['skewed']
    assert evaluate(disabled(skewed, weekly_id))['valid']

    # Replay an adjustment saved when the same weekly rule was represented by a catalogue line.
    historical = expected['stored_person_adjustment']
    line_id = str(uuid5(NAMESPACE_URL, f'{weekly_id}:line'))
    settings = {key: weekly_rule['definition']['rule'][key] for key in ('holder', 'within', 'mode')}
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'id': 'spread_evenly', 'catalogue_version': 2, 'lines': [{
            'id': line_id, 'numbers': {'max': {'value': detail['maximum_gap'], 'level': 'mandatory'}},
            'where': {'conditions': [{'field': 'assignment_type_ids', 'values': [ids['duty_type']]}]},
            'settings': {'spread_evenly': settings},
        }],
    }}).model_dump(mode='json')
    catalogue = {**weekly_rule, 'kind': 'catalogue', 'definition': definition}
    workspace = skewed['workspace']
    adjustment = {'id': str(uuid5(NAMESPACE_URL, f'{line_id}:adjustment')), 'policy_id': weekly_id, 'line_id': line_id,
                  'number': 'max', 'mode': 'set', 'amount': historical['gap'], 'person_id': ids[historical['person']],
                  'starts_on': workspace['starts_on'], 'ends_on': workspace['ends_on']}
    projected = adjusted_rules(catalogue, [adjustment])
    assert projected == catalogue
    replayed = {**skewed, 'policies': [projected if p['id'] == weekly_id else p for p in skewed['policies']]}
    [replayed_finding] = breaches(replayed)
    assert replayed_finding['detail']['actual'] == detail['actual']
    assert replayed_finding['detail']['maximum_gap'] == detail['maximum_gap']

    comparison = check({'baseline': disabled(replayed, weekly_id), 'proposed': replayed,
                        'bindings': [{'policy_id': weekly_id}], 'fingerprint': 'synthetic-spread-check',
                        'check_seconds': 5})
    assert comparison['status'] == expected['feasibility_findings']['status'], {
        phase: (result['status'], result.get('issues', [])) for phase, result in comparison['checks'].items()}
    assert comparison['comparison_complete'] and not comparison['no_new_problems']
    [added] = comparison['new_or_worse_findings']
    assert (added['code'], added['severity'], added['rule_id'], added['change']) == (code, 'error', weekly_id, 'new')
    assert added['detail']['actual'] == detail['actual']
    assert comparison['effect']['mandatory'] == {'adds': 1, 'clears': 0}

    partial = evaluate({**skewed, '_partial': {'shifts': {duties[1]}, 'people': set()}})
    assert any(f['rule_id'] == weekly_id and f['detail'].get('within') == 'calendar_week'
               for f in partial['person_findings'])
    # Tuesday as the first weekday separates this Monday and Tuesday.
    separate = deepcopy(skewed)
    separate['organisation']['week_start'] = 1
    assert evaluate(separate)['valid']
    restricted = deepcopy(skewed)
    # Change the first duty's supervisor opportunities while keeping every trainee paired.
    place(restricted, duties[0], [
        {'person_id': supervisors[0], 'participation': 'supervisor'},
        *({'person_id': pid, 'participation': 'trainee', 'supervisor_person_id': supervisors[0]} for pid in trainees),
    ])
    assert not breaches(restricted)

    # Keep the first duty. Put the scorer under pressure to make the same placement on the second.
    skewed['generation_session_ids'] = [duties[1]]
    policy(skewed, ids['prefer_second'])['definition']['rule']['supervisor_ids'] = [supervisors[0]]
    counterfactual = disabled(skewed, weekly_id)

    def weekly_totals(snapshot):
        assigned = Counter(p['supervisor_person_id'] for sid in duties for p in shift(snapshot, sid)['participants']
                           if p['participation'] == 'trainee')
        return sorted(assigned[pid] for pid in supervisors)

    for seed in expected['seed_robustness']['seeds']:
        assert weekly_totals(feasible(skewed, solve(skewed, seed))) == week['levelled']
    seed = expected['seed_robustness']['seeds'][0]
    assert weekly_totals(feasible(counterfactual, solve(counterfactual, seed))) == week['skewed']
    return 1


@register_check
def check_rota_adjustment(data, ids, spec):
    expected = spec['expect']
    rule_id, duty, outside = ids['cover'], ids['duty'], ids['outside']
    tightened, cap = expected['tightened'], expected['person_cap']
    line_id = next(row for row in spec['commands'] if row['key'] == 'cover')['payload']['lines'][0]['id']

    def gaps(snapshot, sid):
        return finding(snapshot, tightened['code'], sid, None, rule_id)

    # The snapshot already carries the rota's stricter minimum on its dates only.
    rule = policy(data, rule_id)
    assert rule['rota_adjusted']
    raised = [line for line in rule['definition']['rule']['lines']
              if line['numbers'].get('min', {}).get('value') == tightened['required']]
    assert [(line['starts_on'], line['ends_on']) for line in raised] == [(tightened['starts_on'], tightened['ends_on'])]
    [gap] = gaps(data, duty)
    assert (gap['detail']['required'], gap['detail']['available']) == (tightened['required'], tightened['available'])
    assert not gaps(data, outside)
    original = deepcopy(data)
    for line in policy(original, rule_id)['definition']['rule']['lines']:
        if line['numbers'].get('min', {}).get('value') == tightened['required']:
            line['numbers']['min']['value'] = tightened['original']
    assert not gaps(original, duty) and evaluate(original)['valid'], evaluate(original)

    at = deepcopy(data)
    place(at, duty, [ids[key] for key in expected['boundary']['at_people']])
    assert not gaps(at, duty) and evaluate(at)['valid'], evaluate(at)

    # A person cap on a count safety rule is refused, and a stored one never applies.
    entry = {'id': str(uuid5(NAMESPACE_URL, spec['id'] + ':person-cap')), 'policy_id': rule_id, 'line_id': line_id,
             'number': cap['number'], 'person_id': ids[cap['person']], 'mode': 'set', 'amount': cap['amount'],
             'starts_on': cap['starts_on'], 'ends_on': cap['ends_on'], 'reason': 'Synthetic person cap'}
    assert weakens_safety(rule, entry)
    assert adjusted_rules(rule, [entry]) == rule
    crowded = deepcopy(data)
    place(crowded, outside, [ids[key] for key in cap['people']])
    over = finding(crowded, cap['code'], outside, None, rule_id)
    assert over
    # Without the refusal, the split stops counting that person, so the same crowd passes the session maximum.
    split = deepcopy(crowded)
    split['policies'] = [scoped_adjusted_rule(row, entry) if row['id'] == rule_id else row for row in split['policies']]
    assert not finding(split, cap['code'], outside, None, rule_id)

    uncapped = deepcopy(crowded)
    uncapped_rule = policy(uncapped, rule_id)
    for line in uncapped_rule['definition']['rule']['lines']:
        if 'max' in line['numbers']:
            line['numbers']['max']['value'] = None
    assert not finding(uncapped, cap['code'], outside, None, rule_id)
    new_cap = {**entry, 'person_id': None}
    uncapped['policies'] = [adjusted_rules(row, [new_cap]) if row['id'] == rule_id else row for row in uncapped['policies']]
    [new_limit] = finding(uncapped, cap['code'], outside, None, rule_id)
    assert new_limit['severity'] == 'error' and new_limit['detail']['maximum'] == expected['new_cap']['maximum']
    assert not finding(uncapped, cap['code'], duty, None, rule_id)

    filled = set()
    for seed in expected['seed_robustness']['seeds']:
        candidate = feasible(data, solve(data, seed))
        people = {p['person_id'] for p in shift(candidate, duty)['participants']}
        assert len(people) == tightened['required'] and {ids['p0'], ids['p1']} <= people, people
        filled.add(duty)
    return {'assertions': {'tightened', 'boundary', 'person_cap', 'new_cap', 'seed_robustness'},
            'bindings': {'cover': len(filled) + len(over)}}

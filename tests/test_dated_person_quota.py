"""A person's own line replaces a broader minimum, maximum or target on its own days only, as a rank's line does.

One line for everyone and one narrower line, both counted as quotas (a maximum beside a minimum or a target is one). The
rota holds four weeks from a Monday; a person works eight hours a day in one of them."""
from datetime import date, timedelta
from itertools import pairwise

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.conditions import OUTRANKED, active_rules, selector_scopes
from packages.domain.cp_sat import generate as cp_sat
from packages.domain.generation import generate as basic
from packages.domain.rule_map import adjusted_rules
from packages.domain.validation import evaluate, finding_observations
from .rota_strategies import DEPARTMENT, RANK, snapshot, uid

FIRST = date(2027, 6, 14)
P, Q = uid('p0'), uid('p1')
SIDE = {'min': 'minimum', 'max': 'maximum', 'target': 'target'}
MAX_BESIDE_MINIMUM = {'max': 40, 'min': 0}


def on(day):
    return None if day is None else str(FIRST + timedelta(days=day))


def named(*people, op='any'):
    return {'conditions': [{'field': 'person_ids', 'op': op, 'values': list(people)}]}


def tagged(who):
    """The same people, also asked for a tag they hold: always read on the line's own days."""
    return {'match': 'all', 'conditions': [*who['conditions'], {'field': 'tags', 'op': 'any', 'values': ['cohort']}]}


def line(name, numbers, days=(None, None), who=None, **more):
    level = {'min': 'mandatory', 'max': 'mandatory', 'target': 'low'}
    return {'id': uid(name), 'starts_on': on(days[0]), 'ends_on': on(days[1]), **({'who': who} if who else {}),
            'numbers': {k: v if isinstance(v, dict) else {'value': v, 'level': level[k]} for k, v in numbers.items()}, **more}


def rule(*lines, window='calendar_week', days=(None, None)):
    counted = {'metric': 'scheduled_hours', 'starts_on': on(-35), 'ends_on': on(63)}
    counted.update({'window_alignment': 'rolling', 'window_days': 7} if window == 'rolling' else {'window_alignment': window})
    definition = PolicyDefinition.model_validate({'rule': {
        'kind': 'catalogue', 'id': 'workload_limit', 'catalogue_version': 2, 'on': True, 'settings': {},
        'lines': [{'settings': {'block_quota': counted}, **row} for row in lines]}}, context={'historical': True}).model_dump(mode='json')
    return {'id': uid('rule'), 'name': 'Synthetic hours', 'kind': 'catalogue', 'department_id': DEPARTMENT, 'status': 'active',
            'active': True, 'revision': 1, 'starts_on': on(days[0]) or '2020-01-01', 'ends_on': on(days[1]), 'definition': definition}


def rota(policy, worked=(), people=1, placed=True):
    """`worked`: the days with one eight-hour duty, all of the first person."""
    worked = list(worked)
    data = snapshot({'zone': 'Etc/UTC', 'first': str(FIRST), 'people': people, 'duties': [[day, 'day'] for day in worked], 'rules': [],
                     'leave': [], 'cover': {'day': [0, 1]}, 'placed': [[n, 0] for n in range(len(worked))] if placed else []})
    for person in data['people'].values():
        person['tags'] = ['cohort']
    for kind in (*data['types'].values(), *(shift['type_snapshot'] for shift in data['shifts'])):
        kind['definition']['requirements'][0]['target'] = 1  # an open duty wants somebody
    data['workspace']['ends_on'] = on(28)
    data['quota_context'] = {'start': on(-90) + 'T00:00:00+00:00', 'end': on(120) + 'T00:00:00+00:00', 'complete': True}
    return {**data, 'policies': [policy]}


def told(data, side='max', person=P):
    """Every broken number of that side: (first day, number it is held to)."""
    result = evaluate(data)
    assert result['quota_report']['complete'], result['quota_report']
    out = set()
    for finding in finding_observations(result):
        detail = finding['detail'] or {}
        if finding['code'].startswith('QUOTA_') and finding['person_id'] == person and detail.get('comparison') == SIDE[side]:
            out.add(((date.fromisoformat(finding['start'][:10]) - FIRST).days, detail['amount']))
    return sorted(out)


BEFORE, INSIDE, AFTER = range(0, 7), range(7, 14), range(14, 21)


@pytest.mark.parametrize('days', [(-30, -1), (None, 7), (7, 14), (21, None), (28, None)],
                         ids=['ended before the rota', 'ended', 'one week', 'begins later', 'begins after the rota'])
@pytest.mark.parametrize('beside', ['min', 'target'])
def test_the_maximum_of_everyone_holds_outside_the_days_of_an_own_line(days, beside):
    policy = rule(line('all', {'max': 40, beside: 0}), line('own', {'max': 60, beside: 0}, days, named(P)))
    assert told(rota(policy, AFTER)) == [(14, 40)]


@pytest.mark.parametrize('side,broad,own,count', [('max', 40, 60, 7), ('min', 40, 8, 3), ('target', 40, 24, 3)])
def test_every_side_holds_before_and_after_and_gives_way_inside(side, broad, own, count):
    policy = rule(line('all', {side: broad}), line('own', {side: own}, (7, 14), named(P)))
    weeks = [[start for start, amount in told(rota(policy, [week + n for n in range(count)]), side) if start == week and amount == broad]
             for week in (0, 7, 14)]
    assert weeks == [[0], [], [14]]


@pytest.mark.parametrize('window', ['calendar_week', 'rolling', 'calendar_month'])
def test_an_own_line_reads_as_the_same_person_in_a_condition(window):
    """What a rank, a skill or a tag always got: the narrower line on its days, the broader line on the others."""
    for days in ((None, 10), (10, None), (9, 17), (-30, -1), (28, None)):
        plain, dated = (rule(line('all', {'max': 30, 'min': 20}), line('own', {'max': 48, 'min': 8}, days, who), window=window)
                        for who in (named(P), tagged(named(P))))
        for worked in (BEFORE, INSIDE, AFTER, range(0, 28, 3)):
            for side in ('max', 'min'):
                assert told(rota(plain, worked), side) == told(rota(dated, worked), side), (days, worked, side)


@pytest.mark.parametrize('who', [
    {'conditions': [{'field': 'category_ids', 'op': 'any', 'values': [RANK]}]},
    {'conditions': [{'field': 'cohort_ids', 'op': 'any', 'values': [uid('cohort')]}]},
    {'conditions': [{'field': 'tags', 'op': 'any', 'values': ['cohort']}]},
    {'match': 'any', 'conditions': [*named(P)['conditions'], {'field': 'category_ids', 'op': 'any', 'values': [RANK]}]},
    named(Q, op='none'), tagged(named(P)),
], ids=['rank', 'cohort', 'tag', 'person or rank', 'not another person', 'person and tag'])
def test_every_other_narrower_line_with_dates_stays_as_it_was(who):
    policy = rule(line('all', MAX_BESIDE_MINIMUM), line('own', {'max': 60, 'min': 0}, (7, 14), who))
    got = []
    for worked in (BEFORE, INSIDE, AFTER):
        data = rota(policy, worked)
        data['cohorts'] = {uid('cohort'): {'id': uid('cohort'), 'name': 'Synthetic cohort', 'starts_on': '2020-01-01', 'ends_on': None, 'active': True}}
        data['rotations'] = [{'id': uid('rotation'), 'person_id': P, 'department_id': DEPARTMENT, 'cohort_id': uid('cohort'), 'programme_id': None,
                              'rotation_type_id': None, 'location_id': None, 'service_id': None, 'starts_on': '2020-01-01', 'ends_on': '2029-01-01'}]
        got.append(told(data))
    assert got == [[(0, 40)], [], [(14, 40)]]


def test_an_own_line_on_some_weekdays_never_takes_the_whole_line():
    policy = rule(line('all', MAX_BESIDE_MINIMUM), line('own', {'max': 60, 'min': 0}, (7, 14), named(P), weekdays=[0, 1]))
    assert [told(rota(policy, week)) for week in (BEFORE, INSIDE, AFTER)] == [[(0, 40)], [(7, 40)], [(14, 40)]]


def broad_scope(*own, days=(None, None), broad=(None, None)):
    """Who the line for everyone leaves out: (people without dates, lines read on their own days)."""
    policy = rule(line('all', MAX_BESIDE_MINIMUM, broad), *own, days=days)
    copy = next(c for c in active_rules([policy]) if c['template_line']['id'] == uid('all') and c['definition']['rule']['comparison'] == 'maximum')
    conditions = (copy['definition']['scope'].get('conditions') or {}).get('conditions') or []
    return ([v for c in conditions if c['field'] == 'person_ids' for v in c['values']],
            [v.rsplit(':', 1)[-1] for c in conditions if c['field'] == OUTRANKED for v in c['values']])


def own(name, days, person=P):
    return line(name, {'max': 60, 'min': 0}, days, named(person))


@pytest.mark.parametrize('days,broad,policy,throughout', [
    ((None, None), (None, None), (None, None), True),
    ((None, 21), (None, 21), (None, None), True),
    ((None, 20), (None, 21), (None, None), False),
    ((None, 22), (None, 21), (None, None), True),
    ((1, None), (0, None), (None, None), False),
    ((0, None), (0, None), (None, None), True),
    ((0, 28), (None, None), (0, 28), True),
    ((0, 28), (None, None), (0, 29), False),
    ((5, None), (None, None), (5, None), True),
    ((6, None), (None, None), (5, None), False),
], ids=['no dates', 'same last day', 'a day shorter', 'longer', 'a day later', 'same first day', 'the dates of the rule',
        'a rule a day longer', 'a rule that begins later', 'a day after the rule'])
def test_only_a_line_that_holds_on_every_day_replaces_the_broader_one_for_good(days, broad, policy, throughout):
    assert broad_scope(own('own', days), days=policy, broad=broad) == (([P], []) if throughout else ([], [uid('own')]))


def test_own_lines_one_after_the_other_leave_no_day_to_the_broader_line():
    names = ['a', 'b', 'c']
    together = [own(name, span) for name, span in zip(names, pairwise((None, 7, 14, None)))]
    assert broad_scope(*together) == ([P], [])
    policy = rule(line('all', MAX_BESIDE_MINIMUM), *together)
    assert [told(rota(policy, week)) for week in (BEFORE, INSIDE, AFTER)] == [[], [], []]


def test_one_day_between_two_own_lines_belongs_to_the_broader_line():
    policy = rule(line('all', {'max': 4, 'min': 0}), own('a', (None, 9)), own('b', (10, None)))
    assert broad_scope(own('a', (None, 9)), own('b', (10, None)))[0] == []
    assert told(rota(policy, INSIDE)) == [(7, 4)]
    [row] = [r for r in evaluate(rota(policy, INSIDE))['quota_report']['rows']
             if r['comparison'] == 'maximum' and r['line_id'] == uid('all') and r['starts_on'] == on(7)]
    assert row['actual'] == 56  # the duty of that one day makes the number hold; it counts the whole week, seven duties of eight hours


def test_each_person_of_one_list_is_read_for_themselves():
    """One line ends for both; only the second person's next line follows without a gap."""
    both = line('both', {'max': 60, 'min': 0}, (None, 7), named(P, Q))
    assert broad_scope(both, own('next', (7, None), Q)) == ([Q], [uid('both')])


def test_a_gap_after_a_shared_line_belongs_to_the_person_who_has_it():
    """One line for two people ends on day 9. The first has a day without an own line after it, the second does not."""
    both = line('both', {'max': 60, 'min': 0}, (None, 9), named(P, Q))
    policy = rule(line('all', {'max': 4, 'min': 0}), both, own('late', (10, None), P), own('next', (9, None), Q))
    copy = next(c for c in active_rules([policy]) if c['template_line']['id'] == uid('all') and c['definition']['rule']['comparison'] == 'maximum')
    left_out = {c['field']: c['values'] for c in copy['definition']['scope']['conditions']['conditions']}
    assert left_out['person_ids'] == [Q] and len(left_out[OUTRANKED]) == 2  # the shared line and the first person's next one
    data = rota(policy, INSIDE, people=2)
    first = evaluate(data)['quota_report']['rows']
    assert told(data) == [(7, 4)]
    assert [r['actual'] for r in first if r['line_id'] == uid('all') and r['starts_on'] == on(7) and r['comparison'] == 'maximum'
            and r['person_id'] == P] == [56]  # seven duties of eight hours
    for shift in data['shifts']:  # the same duties, all of the second person
        shift['participants'] = [{**place, 'person_id': Q} for place in shift['participants']]
    assert told(data, person=Q) == []
    assert not [r for r in evaluate(data)['quota_report']['rows'] if r['person_id'] == Q and r['line_id'] == uid('all')]


def test_nobody_else_gets_another_answer():
    everyone, theirs = line('all', {'max': 40, 'min': 20}), line('own', {'max': 60, 'min': 0}, (7, 14), named(P))

    def rows(policy):
        said = ('line_id', 'starts_on', 'ends_on', 'comparison', 'amount', 'actual', 'status', 'severity', 'strength', 'proration')
        report = evaluate(rota(policy, INSIDE, people=2))['quota_report']
        return [{key: row.get(key) for key in said} for row in report['rows'] if row['person_id'] == Q]
    assert rows(rule(everyone, theirs)) == rows(rule(everyone)) != []


def test_an_own_advice_never_takes_a_must_away():
    advice = {'max': {'value': 60, 'level': 'high'}, 'min': 0}
    policy = rule(line('all', MAX_BESIDE_MINIMUM), line('own', advice, (7, 14), named(P)))
    assert [told(rota(policy, week)) for week in (BEFORE, INSIDE, AFTER)] == [[(0, 40)], [(7, 40)], [(14, 40)]]


def test_an_own_line_switched_off_for_some_days_leaves_them_to_everyone():
    policy = rule(line('all', MAX_BESIDE_MINIMUM), line('own', {'max': 48, 'min': 0}, who=named(P)))
    off = {'id': uid('off'), 'policy_id': policy['id'], 'line_id': uid('own'), 'number': 'max', 'person_id': P, 'starts_on': on(7),
           'ends_on': on(14), 'mode': 'off', 'amount': None, 'reason': 'Synthetic'}
    adjusted = adjusted_rules(policy, [off])
    assert [told(rota(adjusted, week)) for week in (BEFORE, INSIDE, AFTER)] == [[(0, 48)], [(7, 40)], [(14, 48)]]


def test_allowing_more_for_one_person_in_one_rota_holds_on_those_days_only():
    policy = rule(line('all', MAX_BESIDE_MINIMUM))
    more = {'id': uid('more'), 'policy_id': policy['id'], 'line_id': uid('all'), 'number': 'max', 'person_id': P, 'starts_on': on(7),
            'ends_on': on(14), 'mode': 'set', 'amount': 60, 'reason': 'Synthetic'}
    adjusted = adjusted_rules(policy, [more])
    assert [told(rota(adjusted, week)) for week in (BEFORE, INSIDE, AFTER)] == [[(0, 40)], [], [(14, 40)]]


@pytest.mark.parametrize('schedule', [cp_sat, basic], ids=['cp_sat', 'basic'])
def test_the_schedulers_keep_to_the_maximum_of_everyone_after_an_own_line(schedule):
    policy = rule(line('all', MAX_BESIDE_MINIMUM), own('own', (None, 7)))
    result = schedule(rota(policy, AFTER, placed=False), 10, deterministic=True)
    assert len(result['additions']) == 5  # 40 of the 56 open hours
    assert result['validation']['valid']


def test_a_person_is_read_against_their_own_line_among_many():
    """Three hundred own lines stand behind the line for everyone; each person's check reads theirs, not all of them."""
    names = [f'own-{n}' for n in range(300)]
    people = [uid(f'p{n}') for n in range(300)]
    copies = active_rules([rule(line('all', MAX_BESIDE_MINIMUM), *(own(name, (None, 7), person) for name, person in zip(names, people)))])
    broad = next(c['definition']['scope'] for c in copies if c['template_line']['id'] == uid('all'))
    cache = {}
    assert len(selector_scopes(copies, [broad], cache)) == 301
    for person in (people[0], people[150], people[299]):
        first, theirs = selector_scopes(copies, [broad], cache, person_id=person)
        assert first is broad and theirs in selector_scopes(copies, [broad], cache)
        assert (theirs.get('person_id') or theirs['person_ids'][0]) == person
    assert selector_scopes(copies, [broad], cache, person_id=uid('nobody')) == [broad]

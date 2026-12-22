"""Staffing lines no session can meet together, and lines no session can match: said only when it is proven, and never
more than a warning."""
from copy import deepcopy
from datetime import date
from random import Random
from uuid import NAMESPACE_URL, uuid5

import pytest

from packages.contracts.schemas import PolicyDefinition
from packages.domain.rule_conflicts import impossible_lines
from packages.domain.rule_lines import ATTENTION
from packages.domain.validation import evaluate, finding_observations
from tests.golden_checks import place
from tests.test_rule_catalogue_api import approve, propose

TODAY = date(2026, 10, 1)
uid = lambda name: str(uuid5(NAMESPACE_URL, 'rule-conflict:' + name))
SITE, ROOM, ANNEX = uid('site'), uid('room'), uid('annex')
DATA = {'organisation': {'timezone': 'UTC', 'week_start': 0},
        'locations': {SITE: {'parent_id': None}, ROOM: {'parent_id': SITE}, ANNEX: {'parent_id': None}}}


def is_(field, *names, op='any', **more):
    return {'field': field, 'op': op, 'values': [name if '-' in name else uid(name) for name in names], **more}


def on(op, value):
    return {'field': 'date', 'op': op, 'value': value}


def tree(*lines, match='all'):
    return {'match': match, 'conditions': list(lines)}


def line(name, least=None, most=None, *, settings=None, **scope):
    numbers = {key: {'value': value, 'level': 'mandatory'} for key, value in (('min', least), ('max', most)) if value is not None}
    return {'id': uid(name), 'numbers': numbers, **({'settings': settings} if settings else {}), **scope}


def rule(*lines, entry='people_per_session', **more):
    definition = PolicyDefinition.model_validate({'rule': {'kind': 'catalogue', 'id': entry, 'catalogue_version': 2,
                                                          'lines': list(lines), **more}}).model_dump(mode='json')
    return {'id': uid('rule'), 'name': 'Staffing', 'kind': 'catalogue', 'status': 'active', 'active': True,
            'starts_on': '2020-01-01', 'ends_on': None, 'definition': definition}


def found(*lines, data=DATA, **more):
    policy, before = rule(*lines, **more), None
    before = deepcopy((policy, data))
    result = impossible_lines(policy, data, TODAY)
    assert (policy, data) == before  # a reader never changes what it is given
    return [(x['kind'], x['lines']) for x in result]


BOTH = [('cannot_be_met', [0, 1])]
WARD, CLINIC, SENIOR, JUNIOR = is_('assignment_type_ids', 'ward'), is_('service_ids', 'clinic'), is_('category_ids', 'senior'), is_(
    'category_ids', 'junior')

PROVEN = {
    'the same duty type': ({'where': tree(WARD)}, {'where': tree(WARD)}),
    'everywhere against one duty type': ({}, {'where': tree(WARD)}),
    'one duty type against everywhere': ({'where': tree(WARD)}, {}),
    'a room against the site around it': ({'where': tree(is_('location_ids', ROOM))}, {'where': tree(is_('location_ids', SITE))}),
    'one rank against everyone': ({'who': tree(SENIOR)}, {}),
    'one rank against two ranks': ({'who': tree(SENIOR)}, {'who': tree(is_('category_ids', 'senior', 'junior'))}),
    'a rank with a tag against the rank': ({'who': tree(SENIOR, {'field': 'tags', 'op': 'any', 'values': ['part-time']})}, {'who': tree(SENIOR)}),
    'either rank against both listed': ({'who': tree(SENIOR, JUNIOR, match='any')}, {'who': tree(is_('category_ids', 'senior', 'junior'))}),
    'everyone but two ranks against everyone but one': ({'who': tree(is_('category_ids', 'senior', 'junior', op='none'))},
                                                       {'who': tree(is_('category_ids', 'senior', op='none'))}),
    'days that meet on Monday': ({'weekdays': [0, 1]}, {'weekdays': [0, 6]}),
    'hours that meet for an hour': ({'start_time': '08:00', 'end_time': '12:00'}, {'start_time': '11:00', 'end_time': '18:00'}),
    'a night against the early morning after it': ({'weekdays': [4], 'start_time': '22:00', 'end_time': '06:00'},
                                                   {'weekdays': [5], 'start_time': '05:00', 'end_time': '09:00'}),
    'dates that share one day': ({'ends_on': '2026-11-11'}, {'starts_on': '2026-11-10'}),
    'date conditions that share a day': ({'where': tree(on('between', ['2026-12-01', '2026-12-10']))},
                                         {'where': tree(on('on_or_after', '2026-12-10'))}),
}
NOT_PROVEN = {
    'two duty types': ({'where': tree(WARD)}, {'where': tree(is_('assignment_type_ids', 'theatre'))}),
    'two ranks': ({'who': tree(SENIOR)}, {'who': tree(JUNIOR)}),
    'everyone against one rank': ({}, {'who': tree(SENIOR)}),
    'two ranks against one of them': ({'who': tree(is_('category_ids', 'senior', 'junior'))}, {'who': tree(SENIOR)}),
    'a clinic against a duty type, which may never meet': ({'where': tree(CLINIC)}, {'where': tree(WARD)}),
    'the site against a room in it, for a room elsewhere': ({'where': tree(is_('location_ids', ROOM))}, {'where': tree(is_('location_ids', ANNEX))}),
    'different days': ({'weekdays': [0]}, {'weekdays': [1]}),
    'a night against the next evening': ({'weekdays': [4], 'start_time': '22:00', 'end_time': '06:00'},
                                         {'weekdays': [5], 'start_time': '06:00', 'end_time': '22:00'}),
    'hours that only touch': ({'start_time': '08:00', 'end_time': '12:00'}, {'start_time': '12:00', 'end_time': '18:00'}),
    'dates that only touch': ({'ends_on': '2026-11-10'}, {'starts_on': '2026-11-10'}),
    'an ended line': ({'ends_on': '2026-10-01'}, {}),
    'dates that meet on no Monday': ({'weekdays': [0], 'where': tree(on('between', ['2026-12-01', '2026-12-04']))}, {}),
    'date conditions apart': ({'where': tree(on('is', '2026-12-01'))}, {'where': tree(on('is', '2026-12-02'))}),
    'a date inside a group': ({'where': tree(tree(on('is', '2026-12-01'), WARD, match='any'))}, {}),
    'a count for each rank': ({'who': tree(is_('category_ids', 'senior', 'junior', count='each'))}, {}),
    'a pooled minimum': ({'where': tree(CLINIC), 'settings': {'minimum_cover': {'aggregation': 'service_group'}}}, {'where': tree(CLINIC)}),
}


@pytest.mark.parametrize('name', PROVEN)
def test_a_minimum_above_a_maximum_on_the_same_sessions_is_named(name):
    first, second = PROVEN[name]
    assert found(line('least', least=3, **first), line('most', most=2, **second)) == BOTH
    assert found(line('least', least=2, **first), line('most', most=2, **second)) == []  # equal numbers can be met


@pytest.mark.parametrize('name', NOT_PROVEN)
def test_nothing_is_said_when_both_can_be_met_or_it_is_not_proven(name):
    first, second = NOT_PROVEN[name]
    assert found(line('least', least=3, **first), line('most', most=2, **second)) == []


def test_the_sentence_names_both_lines_and_the_first_day():
    [one] = impossible_lines(rule(line('least', least=3, starts_on='2027-01-01'), line('most', most=1)), DATA, TODAY)
    assert one['message'] == ('Lines 1 and 2 cannot both be met: line 1 needs at least 3 people, and line 2 allows at most 1 person '
                              'in the same session. Change one of them.')
    assert (one['need'], one['limit'], one['first_day']) == (3, 1, '2027-01-01')


def test_only_the_strictest_maximum_is_named_and_extra_places_count():
    least = line('least', least=3)
    assert found(least, line('two', most=2), line('one', most=1), line('five', most=5)) == [('cannot_be_met', [0, 2])]
    extra = {'maximum_participants': {'overflow_maximum': 1, 'overflow_category_ids': [uid('junior')]}}
    assert found(least, line('two', most=2, settings=extra)) == []
    assert found(least, line('one', most=1, settings=extra)) == BOTH


def test_a_target_a_switched_off_rule_and_team_leads():
    target = {'id': uid('target'), 'numbers': {'target': {'value': 5, 'level': 'high'}}}
    assert found(target, line('most', most=2)) == []  # a preference may stay unmet
    assert found(line('least', least=3), line('most', most=2), on=False) == []
    assert found(line('least', least=2), line('most', most=1), entry='team_leads') == BOTH
    shared = {'team_lead_requirement': {'count_scope': 'concurrent_duties'}}
    assert found(line('least', least=2, settings=shared), line('most', most=1), entry='team_leads') == []


NEVER = {
    'two duty types at once': {'where': tree(WARD, is_('assignment_type_ids', 'theatre'))},
    'a duty type it also leaves out': {'where': tree(WARD, is_('assignment_type_ids', 'ward', op='none'))},
    'two places apart': {'where': tree(is_('location_ids', ROOM), is_('location_ids', ANNEX))},
    'a room in a site it leaves out': {'where': tree(is_('location_ids', ROOM), is_('location_ids', SITE, op='none'))},
    'a clinic it also leaves out': {'where': tree(CLINIC, is_('service_ids', 'clinic', op='none'))},
    'two dates': {'where': tree(on('is', '2026-12-01'), on('is', '2026-12-02'))},
    'a date after the line ends': {'where': tree(on('is', '2026-12-01')), 'ends_on': '2026-12-01'},
    'a date long before the line starts': {'where': tree(on('is', '2026-12-01')), 'starts_on': '2026-12-10'},
    'a Tuesday on Saturdays only': {'where': tree(on('is', '2026-12-01')), 'weekdays': [5]},
}
MAYBE = {
    'two clinics, which one session may share': {'where': tree(CLINIC, is_('service_ids', 'other'))},
    'a room and the site around it': {'where': tree(is_('location_ids', ROOM), is_('location_ids', SITE))},
    'either of two duty types': {'where': tree(WARD, is_('assignment_type_ids', 'theatre'), match='any')},
    'a place this read does not know': {'where': tree(is_('location_ids', 'unknown'), is_('location_ids', ROOM))},
    'a duty type on days it has no sessions yet': {'where': tree(WARD), 'weekdays': [1]},
    'a Tuesday night running into Wednesday': {'where': tree(on('is', '2026-12-01')), 'weekdays': [2]},
    'days outside a set this read does not know': {'where': tree(is_('date_set_ids', 'holidays', op='none'), on('is', '2026-12-01'))},
    'dates given the later one first': {'where': tree(on('between', ['2026-12-31', '2026-12-01']))},
    'the last day there is': {'where': tree(on('is', '9999-12-31'))},
    'after the last day but one': {'where': tree(on('after', '9999-12-30'), on('on_or_before', '9999-12-31'))},
    'the first day there is': {'where': tree(on('on_or_after', '0001-01-01'), on('before', '9999-12-31'))},
    'the night before the line starts': {'where': tree(on('is', '2026-12-01')), 'starts_on': '2026-12-02'},
}


@pytest.mark.parametrize('name', NEVER)
def test_a_line_no_session_can_match_is_named(name):
    [one] = impossible_lines(rule(line('one', least=2, **NEVER[name])), DATA, TODAY)
    assert one['kind'] == 'never_matches' and one['message'].startswith('Line 1 can never apply: ')


@pytest.mark.parametrize('name', MAYBE)
def test_a_line_some_session_could_match_is_left_alone(name):
    assert found(line('one', least=2, **MAYBE[name])) == []


def test_a_date_set_proves_a_conflict_only_where_its_days_are_known():
    """The days outside a set: every day when nobody loaded the set, so nothing is said without it."""
    outside = {'where': tree(is_('date_set_ids', 'holidays', op='none'), on('is', '2026-12-25'))}
    pair = line('least', least=3, **outside), line('most', most=2)
    on_the_day = lambda *days: {**DATA, 'date_sets': {uid('holidays'): {'id': uid('holidays'), 'name': 'Synthetic holidays', 'entries': [
        {'id': uid(day), 'name': day, 'first_day': day, 'last_day': day, 'recurrence': 'none', 'overrides': []} for day in days]}}}
    assert found(*pair) == [] and found(*pair, data={**DATA, 'date_sets': {}}) == []
    assert found(*pair, data=on_the_day('2026-12-25')) == []
    assert found(*pair, data=on_the_day('2026-12-26')) == BOTH


ROLLING = {'measure': 'duties', 'period': {'kind': 'rolling', 'days': 28}}


def test_a_count_that_looks_back_past_its_first_day_is_left_alone():
    """The duties of 1 December still count on a line that starts on the 10th."""
    before = {'where': tree(on('is', '2026-12-01')), 'starts_on': '2026-12-10'}
    assert found(line('one', most=2, **before, **ROLLING), entry='workload_limit') == []
    assert found(line('one', most=2, **before)) == [('never_matches', [0])]


def test_a_line_said_to_match_no_session_changes_no_rota_check(h):
    """Generated lines of a head count, a weekly and a rolling limit, each allowing nobody: one said to match nothing must
    fail nobody in the real check, whatever its dates, weekdays, date sets, duty types and places."""
    draft, zone = h.workspace(start='2026-10-04', end='2026-10-18'), '+02:00'
    nobody = {'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}}
    kinds = [h.configure('assignment_types', {'name': f'Synthetic {n}', **nobody})['record']['id'] for n in ('one', 'two')]
    days = h.configure('date_sets', {'name': 'Synthetic days', 'entries': [
        {'name': 'Synthetic day', 'first_day': '2026-10-06', 'last_day': '2026-10-08'}]})['record']['id']
    for n, (day, start, until, end) in enumerate((('05', '08', '05', '12'), ('07', '20', '08', '06'), ('09', '09', '09', '13'), ('13', '14', '13', '20'))):
        draft = h.shift(draft, f'2026-10-{day}T{start}:00:00{zone}', f'2026-10-{until}T{end}:00:00{zone}', people=h.seed['people'][:1],
                        typ=kinds[n % 2], location=n % 2, service=n % 2)['workspace']
    base, named, spoke = h.snapshot(draft), 0, 0
    date_of = lambda rnd: f'2026-10-{rnd.randint(3, 16):02}'
    for seed in range(240):
        rnd, where = Random(seed), []
        for _ in range(rnd.choice([1, 1, 2])):
            op = rnd.choice(['is', 'before', 'after', 'on_or_before', 'on_or_after', 'between', 'between'])
            where.append(on(op, [date_of(rnd), date_of(rnd)] if op == 'between' else date_of(rnd)))
        for field, values in (('date_set_ids', [days]), ('assignment_type_ids', kinds), ('location_ids', h.seed['locations'])):
            if rnd.random() < .3:
                where.append({'field': field, 'op': rnd.choice(['any', 'none']), 'values': [rnd.choice(values)]})
        entry, more = rnd.choice([('people_per_session', {}), ('workload_limit', {'measure': 'duties', 'period': {'kind': 'calendar_week'}}),
                                  ('workload_limit', ROLLING)])
        dates = {name: date_of(rnd) for name in ('starts_on', 'ends_on') if rnd.random() < .35}
        if len(dates) == 2 and dates['ends_on'] <= dates['starts_on']:
            del dates['ends_on']
        one = line('one', most=0, where=tree(*where), weekdays=sorted(rnd.sample(range(7), rnd.choice([2, 4, 7]))), **dates, **more)
        policy = {**rule(one, entry=entry), 'department_id': h.seed['department_id'], 'revision': 1}
        said = bool(impossible_lines(policy, base, date(2026, 10, 4)))
        broken = [f for f in finding_observations(evaluate({**deepcopy(base), 'policies': [policy]})) if f.get('rule_id') == policy['id']]
        assert not (said and broken), (seed, one)
        named, spoke = named + said, spoke + bool(broken)
    assert named > 20 and spoke > 20


def test_what_is_said_agrees_with_the_rota_check(h):
    """Every head count from nobody to everyone: a pair named here fails them all in a session both lines cover, and
    a session some head count satisfies is under no named pair."""
    draft, zone = h.workspace(start='2026-10-04', end='2026-10-11'), '+02:00'
    nobody = {'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}}
    kinds = [h.configure('assignment_types', {'name': f'Synthetic {n}', **nobody})['record']['id'] for n in ('one', 'two')]
    for n, (day, start, end) in enumerate((('05', '08', '12'), ('06', '10', '18'), ('09', '09', '13'), ('10', '14', '20'))):
        for m, kind in enumerate(kinds):
            draft = h.shift(draft, f'2026-10-{day}T{start}:00:00{zone}', f'2026-10-{day}T{end}:00:00{zone}', people=[], typ=kind,
                            location=(n + m) % 2, service=n % 2)['workspace']
    base, people = h.snapshot(draft), h.seed['people']
    pick = lambda rnd, field, values: rnd.choice([None, None, *({'field': field, 'op': op, 'values': [value]}
                                                                for value in values for op in ('any', 'none'))])
    named = met = 0
    for seed in range(60):
        rnd, lines = Random(seed), []
        for name in ('least', 'most'):
            where = [x for x in (pick(rnd, 'assignment_type_ids', kinds), pick(rnd, 'location_ids', h.seed['locations']),
                                 pick(rnd, 'service_ids', h.seed['services'])) if x]
            who = pick(rnd, 'person_ids', people) if rnd.random() < .5 else None
            start, end = rnd.choice([('00:00', '24:00'), ('00:00', '24:00'), ('08:00', '11:00'), ('11:00', '15:00'), ('20:00', '09:30')])
            lines.append(line(name, **{name: rnd.randint(2, 3) if name == 'least' else rnd.randint(0, 2)}, start_time=start, end_time=end,
                              weekdays=sorted(rnd.sample(range(7), rnd.choice([4, 7, 7]))),
                              **({'where': tree(*where)} if where else {}), **({'who': tree(who)} if who else {})))
        if seed % 2:  # the same sessions and people, on days and hours of their own
            lines[1].update({key: lines[0][key] for key in ('where', 'who') if key in lines[0]})
        policy = {**rule(*lines), 'department_id': h.seed['department_id'], 'revision': 1}
        said = any(x['kind'] == 'cannot_be_met' for x in impossible_lines(policy, base, date(2026, 10, 4)))
        named += said
        broken = {}
        for count in range(len(people) + 1):
            data = {**deepcopy(base), 'policies': [policy]}
            for shift in data['shifts']:
                place(data, shift['id'], people[:count])
            for finding in finding_observations(evaluate(data)):
                if finding.get('rule_id') == policy['id']:
                    broken.setdefault((finding['shift_id'], finding['start']), {}).setdefault(count, set()).add(finding['detail']['line'])
        # At one moment of one session, both lines fail someone and no head count satisfies them.
        stuck = [at for at, counts in broken.items() if len(counts) == len(people) + 1 and set().union(*counts.values()) == {0, 1}]
        met += not stuck
        if stuck and lines[0].get('who') == lines[1].get('who') and lines[0].get('where') == lines[1].get('where'):
            assert said, (seed, lines)
        if said and any({0, 1} <= set().union(*counts.values()) for counts in broken.values()):
            assert stuck, (seed, lines)
    assert named > 10 and met > 10


def test_the_warning_reaches_the_check_the_page_and_the_explained_view_and_blocks_nothing(h):
    here = tree({'field': 'assignment_type_ids', 'op': 'any', 'values': [h.seed['type']]})
    lost = tree(*here['conditions'], {'field': 'assignment_type_ids', 'op': 'none', 'values': [h.seed['type']]})
    draft = h.shift(h.workspace())['workspace']
    lines = [line('least', least=3, where=here), line('most', most=2, where=here), line('lost', least=2, where=lost)]
    checked = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert [(x['kind'], x['line_ids']) for x in checked['impossible']] == [
        ('cannot_be_met', [lines[0]['id'], lines[1]['id']]), ('never_matches', [lines[2]['id']])]
    assert not checked['issues'] and not checked['duplicates']
    waiting = propose(h, 'people_per_session', lines, catalogue_version=2)['record']
    asked = next(e for e in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'people_per_session')['proposed']
    assert asked['impossible'] == checked['impossible'] and 'impossible' not in asked['check']
    record = approve(h, waiting)
    stored = record['definition']['rule']['lines']
    assert record['status'] == 'active' and [x['id'] for x in stored] == [x['id'] for x in lines]
    assert [x['numbers'][k]['value'] for x, k in zip(stored, ('min', 'max', 'min'))] == [3, 2, 2]

    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    said = [x for x in page['impossible'] if x['rule_id'] == record['id']]
    assert [(x['kind'], x['line_ids'], x['catalogue_id']) for x in said] == [
        ('cannot_be_met', [lines[0]['id'], lines[1]['id']], 'people_per_session'), ('never_matches', [lines[2]['id']], 'people_per_session')]
    assert [x['message'] for x in said] == [x['message'] for x in checked['impossible']]
    # Needs attention names only kinds the interface has words for.
    assert {x['kind'] for x in page['attention']} <= set(ATTENTION)

    for url in (f"/api/rules-explained?at={page['day']}", f"/api/workspaces/{draft['id']}/rules-explained"):
        view = h.get('coordinator', url)
        [conflict] = [x for x in view['conflicts'] if 'cannot both be met' in x['sentence']]
        assert conflict['line_refs'] == [1, 2] and conflict['rule_ids'] == [record['id']] * 2
        assert [(x['line_ref'], x['line_id']) for x in view['never_matches']] == [(3, lines[2]['id'])]
        if draft['id'] in url:
            assert conflict['reach']['sessions_count'] == 1

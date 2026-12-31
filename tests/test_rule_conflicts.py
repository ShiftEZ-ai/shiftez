"""Staffing lines no session can meet together: said only when it is proven, with the two numbers that settle it, and never
more than a warning."""
from copy import deepcopy
from datetime import date, timedelta
from itertools import product
from random import Random
from uuid import NAMESPACE_URL, uuid5

import pytest

from apps.api.services.rule_catalogue import _line_overlaps, _line_replaces
from packages.contracts.rule_catalogue import RULE_CATALOGUE, RULE_CATALOGUE_V2
from packages.contracts.schemas import NEVER_OVERRIDDEN, PolicyDefinition
from packages.domain.rule_conflicts import cannot_be_met
from packages.domain.rule_lines import attention, outranking_by_number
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
    policy = rule(*lines, **more)
    before = deepcopy((policy, data))
    result = cannot_be_met(policy, data, TODAY)
    assert (policy, data) == before  # a reader never changes what it is given
    return [(x['line'], other['line']) for x in result for other in x['others']]


BOTH = [(0, 1)]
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
    'two duty types at once': ({'where': tree(WARD, is_('assignment_type_ids', 'theatre'))}, {}),
    'two places at once': ({'where': tree(is_('location_ids', ROOM), is_('location_ids', ANNEX))}, {}),
    'days outside a set this read does not know': ({'where': tree(is_('date_set_ids', 'holidays', op='none'))}, {}),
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


def test_the_sentence_names_both_lines_and_their_numbers():
    [one] = cannot_be_met(rule(line('least', least=3, starts_on='2027-01-01'), line('most', most=1)), DATA, TODAY)
    assert one['message'] == 'Cannot be met from 1 Jan 2027: line 1 at least 3; line 2 at most 1'  # line 1 has yet to begin
    assert (one['need'], one['others'], one['first_day'], one['later']) == (3, [{'line': 1, 'limit': 1}], '2027-01-01', True)


def test_a_day_is_named_only_while_a_line_has_yet_to_begin():
    pair = line('least', least=3, starts_on='2027-01-01'), line('most', most=1)
    assert cannot_be_met(rule(*pair), DATA, date(2027, 1, 1))[0]['message'] == 'Cannot be met: line 1 at least 3; line 2 at most 1'
    [both] = cannot_be_met(rule(line('least', least=3), line('most', most=1, starts_on='2027-01-01'), line('now', most=2)), DATA, TODAY)
    assert both['message'] == 'Cannot be met: line 1 at least 3; line 2 at most 1, line 3 at most 2' and not both['later']  # line 3 holds today
    [issue] = attention([rule(*pair)], {uid('least'): {'a'}, uid('most'): {'a'}}, TODAY, data=DATA)
    assert issue['facts'] == {'number': 'min', 'need': 3, 'limits': [1], 'from': '2027-01-01'}


def test_the_sentence_numbers_the_lines_as_they_were_sent():
    """A rule read without a copy of its second line: what is said still counts the lines a person sees."""
    pair = rule(line('least', least=3), line('most', most=1))
    [one] = cannot_be_met(pair, DATA, TODAY, numbers=[1, 3])
    assert one['message'] == 'Cannot be met: line 1 at least 3; line 3 at most 1' and one['others'] == [{'line': 1, 'limit': 1}]
    assert cannot_be_met(pair, DATA, TODAY)[0]['message'].endswith('line 2 at most 1')  # one answer is never given for the other


def changes(choice):
    return choice['kind'], [(x['line'], x['number'], x['from'], x['to']) for x in choice['lines']]


def test_a_line_that_needs_people_is_said_once_and_a_choice_changes_every_line_it_must():
    """Clinic 3 allows 2 at any time, and Monday, Wednesday and Friday each say so again: raising one line changes nothing."""
    early = {'where': tree(CLINIC, is_('assignment_type_ids', 'early'))}
    days = [line(f'day {day}', most=2, where=tree(CLINIC), weekdays=[day]) for day in (0, 2, 4)]
    policy = rule(line('any time', most=2, where=tree(CLINIC)), line('enough', most=4), *days, line('early', least=3, **early),
                  line('elsewhere', most=1, where=tree(is_('service_ids', 'another clinic'))))
    [one] = cannot_be_met(policy, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 6 at least 3; lines 1, 3, 4, 5 at most 2'
    assert [changes(c) for c in one['choices']] == [
        ('raise', [(n, 'max', 2, 3) for n in (0, 2, 3, 4)]), ('lower', [(5, 'min', 3, 2)])]
    [issue] = attention([policy], {x['id']: {'a'} for x in policy['definition']['rule']['lines']}, TODAY, data=DATA)
    assert issue['lines'] == [5, 0, 2, 3, 4] and issue['facts'] == {'number': 'min', 'need': 3, 'limits': [2, 2, 2, 2]}
    assert [len(f['ops']) for f in issue['fixes']] == [4, 1]


def test_different_maximums_and_extra_places():
    least = line('least', least=3)
    [one] = cannot_be_met(rule(least, line('two', most=2), line('one', most=1), line('five', most=5)), DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 3; line 3 at most 1, line 2 at most 2'
    assert [changes(c) for c in one['choices']] == [('raise', [(1, 'max', 2, 3), (2, 'max', 1, 3)]), ('lower', [(0, 'min', 3, 1)])]
    extra = {'maximum_participants': {'overflow_maximum': 1, 'overflow_category_ids': [uid('junior')]}}
    assert found(least, line('two', most=2, settings=extra)) == []
    [one] = cannot_be_met(rule(least, line('one', most=1, settings=extra)), DATA, TODAY)
    assert [changes(c) for c in one['choices']] == [('raise', [(1, 'max', 1, 2)]), ('lower', [(0, 'min', 3, 2)])]  # 2 and 1 extra
    many = cannot_be_met(rule(least, *(line(f'most {n}', most=2) for n in range(9))), DATA, TODAY)
    assert many[0]['message'] == 'Cannot be met: line 1 at least 3; lines 2, 3, 4, 5, 6, 7 and 3 more at most 2' and len(many[0]['others']) == 9


def test_a_choice_is_not_offered_while_another_line_may_still_stand_in_its_way():
    """At most 1 for a duty type: a session of that type at the clinic is possible, so 3 there may still not be allowed."""
    least, two = line('least', least=3, where=tree(CLINIC)), line('two', most=2, where=tree(CLINIC))
    kinds = lambda one: [c['kind'] for c in one['choices']]
    [one] = cannot_be_met(rule(least, two, line('ward', most=1, where=tree(WARD))), DATA, TODAY)
    assert [x['line'] for x in one['others']] == [1] and kinds(one) == []
    [one] = cannot_be_met(rule(least, two, line('ward', most=2, where=tree(WARD))), DATA, TODAY)
    assert kinds(one) == ['lower']
    for apart in ({'where': tree(WARD), 'who': tree(SENIOR)}, {'where': tree(WARD), 'ends_on': '2026-10-01'},
                  {'where': tree(is_('service_ids', 'another clinic'), WARD)}):
        [one] = cannot_be_met(rule(least, two, line('ward', most=1, **apart)), DATA, TODAY)
        assert kinds(one) == ['raise', 'lower'], apart
    policy = rule(least, two, line('ward', most=1, where=tree(WARD)))
    [issue] = attention([policy], {x['id']: {'a'} for x in policy['definition']['rule']['lines']}, TODAY, data=DATA)
    assert [(f['kind'], f['line_id'], f['ops']) for f in issue['fixes']] == [('change', uid('least'), [])]  # opens the line


def test_a_preferred_number_a_switched_off_rule_and_team_leads():
    target = {'id': uid('target'), 'numbers': {'target': {'value': 5, 'level': 'high'}}}
    [one] = cannot_be_met(rule(target, line('most', most=2)), DATA, TODAY)
    assert (one['number'], one['message']) == ('target', 'Cannot be met: line 1 prefers 5; line 2 at most 2')
    assert found(line('least', least=3), line('most', most=2), on=False) == []
    assert found(line('least', least=2), line('most', most=1), entry='team_leads') == BOTH
    shared = {'team_lead_requirement': {'count_scope': 'concurrent_duties'}}
    assert found(line('least', least=2, settings=shared), line('most', most=1), entry='team_leads') == []


def test_a_date_set_proves_a_conflict_only_where_its_days_are_known():
    """The days outside a set: every day when nobody loaded the set, so nothing is said without it."""
    outside = {'where': tree(is_('date_set_ids', 'holidays', op='none'), on('is', '2026-12-25'))}
    pair = line('least', least=3, **outside), line('most', most=2)
    on_the_day = lambda *days: {**DATA, 'date_sets': {uid('holidays'): {'id': uid('holidays'), 'name': 'Synthetic holidays', 'entries': [
        {'id': uid(day), 'name': day, 'first_day': day, 'last_day': day, 'recurrence': 'none', 'overrides': []} for day in days]}}}
    assert found(*pair) == [] and found(*pair, data={**DATA, 'date_sets': {}}) == []
    assert found(*pair, data=on_the_day('2026-12-25')) == []
    assert found(*pair, data=on_the_day('2026-12-26')) == BOTH


def fixed(policy, fix):
    """The rule with one offered fix, as the proposal would store it."""
    changed = deepcopy(policy)
    lines = changed['definition']['rule']['lines']
    for op in fix['ops']:
        next(x for x in lines if x['id'] == op['line_id'])['numbers'] = op['numbers']
    changed['definition'] = PolicyDefinition.model_validate(changed['definition']).model_dump(mode='json')
    return changed


def test_needs_attention_offers_the_two_numbers_and_no_way_to_hide_the_pair():
    """The seniors' line leaves its maximum blank. "No maximum" there silenced the warning, and every head count still failed."""
    policy = rule(line('least', least=3, who=tree(SENIOR)), line('most', most=2))
    everyone = {uid('least'): {'a'}, uid('most'): {'a', 'b'}}
    [issue] = attention([policy], everyone, TODAY, data=DATA)
    assert (issue['kind'], issue['lines'], issue['facts']) == ('impossible', [0, 1], {'number': 'min', 'need': 3, 'limits': [2]})
    assert [(f['kind'], f['lines'], f['recommended']) for f in issue['fixes']] == [
        ('raise', [{'line_id': uid('most'), 'number': 'max', 'from': 2, 'to': 3}], False),
        ('lower', [{'line_id': uid('least'), 'number': 'min', 'from': 3, 'to': 2}], False)]
    for fix in issue['fixes']:
        assert attention([fixed(policy, fix)], everyone, TODAY, data=DATA) == []
    # A line cannot ask for nobody: beside "at most 0" only the maximum can move.
    [issue] = attention([rule(line('least', least=1), line('most', most=0))], everyone, TODAY, data=DATA)
    assert [(f['kind'], f['lines'][0]['to']) for f in issue['fixes']] == [('raise', 1)]


def test_everyone_at_least_three_beside_seniors_at_most_two_is_no_conflict():
    """Others can fill the third place, so neither line takes the other's number."""
    policy = rule(line('least', least=3), line('most', most=2, who=tree(SENIOR)))
    assert attention([policy], {uid('least'): {'a', 'b'}, uid('most'): {'a'}}, TODAY, data=DATA) == []


def test_every_fix_offered_for_an_inherited_number_replaces_it():
    """In every rule with a minimum, target or maximum: "no maximum" and the like are offered only where the line's own
    number really replaces the broader one, never for numbers that all apply."""
    offered = set()
    for version, catalogue in ((1, RULE_CATALOGUE), (2, RULE_CATALOGUE_V2)):
        for entry in catalogue:
            keys = [k for k in ('min', 'target', 'max') if k in entry['numbers']]
            for (low, high), broad_low, level in product([(a, b) for n, a in enumerate(keys) for b in keys[n + 1:]], (True, False),
                                                         ('mandatory', 'medium')):
                numbers = {low: {'value': 4}, high: {'value': 2}}
                for key, number in numbers.items():
                    advisory = all(slot['advisory'] for slot in entry['numbers'][key])
                    number['level'] = 'medium' if advisory else level if level in entry['levels'] else 'mandatory'
                broad, own = (low, high) if broad_low else (high, low)
                dates = {'starts_on': '2026-09-01', 'ends_on': '2027-01-01'}
                made = [{'id': uid('broad'), 'numbers': {broad: numbers[broad]}, 'settings': {}, **dates},
                        {'id': uid('own'), 'numbers': {own: numbers[own]}, 'who': tree(SENIOR), 'settings': {}, **dates}]
                policy = {'id': uid('rule'), 'name': entry['name'], 'kind': 'catalogue', 'status': 'active', 'active': True, 'starts_on': '2020-01-01',
                          'ends_on': None, 'definition': {'rule': {'kind': 'catalogue', 'id': entry['id'], 'catalogue_version': version,
                                                                  'settings': {}, 'lines': made}}}
                for issue in attention([policy], {uid('broad'): {'a', 'b'}, uid('own'): {'a'}}, TODAY, data=DATA):
                    for fix in issue['fixes']:
                        if fix['kind'] != 'none':
                            continue
                        changed = deepcopy(policy)
                        changed['definition']['rule']['lines'][1]['numbers'] = fix['ops'][0]['numbers']
                        assert outranking_by_number(changed).get((0, broad)) == [1], (entry['id'], version, broad, level)
                        assert not any(slot['kind'] in NEVER_OVERRIDDEN for slot in entry['numbers'][broad]), entry['id']
                        offered.add((version, entry['id']))
    assert len(offered) > 5


def rota(h):
    """A week with sessions of two duty types, at two places and two clinics, at several hours, and nobody at work."""
    draft, zone = h.workspace(start='2026-10-04', end='2026-10-11'), '+02:00'
    nobody = {'starts_on': '2020-01-01', 'definition': {'requirements': [{'minimum': 0}], 'maximum_duration_minutes': 960}}
    kinds = [h.configure('assignment_types', {'name': f'Synthetic {n}', **nobody})['record']['id'] for n in ('one', 'two')]
    for n, (day, start, end) in enumerate((('05', '08', '12'), ('06', '10', '18'), ('09', '09', '13'), ('10', '14', '20'))):
        for m, kind in enumerate(kinds):
            draft = h.shift(draft, f'2026-10-{day}T{start}:00:00{zone}', f'2026-10-{day}T{end}:00:00{zone}', people=[], typ=kind,
                            location=(n + m) % 2, service=n % 2)['workspace']
    return h.snapshot(draft), h.seed['people'], kinds


def broken_lines(base, policy, people):
    """{(session, moment): {head count: the lines that fail}} of the real rota check, with 0, 1, 2 … of `people` at work."""
    broken = {}
    for count in range(len(people) + 1):
        data = {**deepcopy(base), 'policies': [policy]}
        for shift in data['shifts']:
            place(data, shift['id'], people[:count])
        for finding in finding_observations(evaluate(data)):
            if finding.get('rule_id') == policy['id']:
                broken.setdefault((finding['shift_id'], finding['start']), {}).setdefault(count, set()).add(finding['detail']['line'])
    return broken


def never_met(broken, people):
    """The moments of a session that no head count satisfies: too few for the first line, too many for another."""
    return [at for at, counts in broken.items() if len(counts) == len(people) + 1 and {0} < set().union(*counts.values())]


def after(policy, choice):
    changed = deepcopy(policy)
    for x in choice['lines']:
        changed['definition']['rule']['lines'][x['line']]['numbers'] = x['numbers']
    return changed


def can_be_met(base, policy, people):
    """Whether the first line's number is reached at every moment it holds, beside every other line. None: too few people count."""
    least = policy['definition']['rule']['lines'][0]
    [chosen] = (least.get('who') or {}).get('conditions') or [{'op': 'none', 'values': []}]
    counted = [p for p in people if (p in chosen['values']) == (chosen['op'] == 'any')]
    if len(counted) < least['numbers']['min']['value']:
        return None
    first = [*counted, *(p for p in people if p not in counted)]
    return not never_met(broken_lines(base, policy, first), first)


def test_what_is_said_agrees_with_the_rota_check(h):
    """Every head count from nobody to everyone: a pair named here fails them all in a session both lines cover, and
    a session some head count satisfies is under no named pair."""
    base, people, kinds = rota(h)
    pick = lambda rnd, field, values: rnd.choice([None, None, *({'field': field, 'op': op, 'values': [value]}
                                                                for value in values for op in ('any', 'none'))])
    named = met = settled = 0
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
        pair = cannot_be_met(policy, base, date(2026, 10, 4))
        said = bool(pair)
        named += said
        broken = broken_lines(base, policy, people)
        stuck = never_met(broken, people)
        met += not stuck
        if stuck and lines[0].get('who') == lines[1].get('who') and lines[0].get('where') == lines[1].get('where'):
            assert said, (seed, lines)
        if said and any({0, 1} <= set().union(*counts.values()) for counts in broken.values()):
            assert stuck, (seed, lines)
        for choice in pair[0]['choices'] if said else ():
            changed = after(policy, choice)
            assert cannot_be_met(changed, base, date(2026, 10, 4)) == [], (seed, choice)
            outcome = can_be_met(base, changed, people)
            assert outcome is not False, (seed, choice)
            settled += outcome is True
    assert named > 10 and met > 10 and settled > 10


def test_after_any_offered_choice_the_number_can_be_met_everywhere_it_holds(h):
    """One line that needs people beside two to four that allow fewer, against the real rota check: a choice that leaves one
    session where the need cannot be met is never offered."""
    base, people, kinds = rota(h)
    several = kept = settled = 0
    for seed in range(60):
        rnd = Random(seed)
        lines = [line('least', least=rnd.randint(2, 3), where=tree({'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]}))]
        for n in range(rnd.randint(2, 4)):
            where = [{'field': field, 'op': 'any', 'values': [rnd.choice(values)]} for field, values, share in (
                ('service_ids', h.seed['services'], .7), ('assignment_type_ids', kinds, .3), ('location_ids', h.seed['locations'], .15)) if rnd.random() < share]
            lines.append(line(f'most {n}', most=rnd.randint(1, 2), weekdays=sorted(rnd.sample(range(7), rnd.choice([1, 3, 7]))),
                              **({'where': tree(*where)} if where else {})))
        policy = {**rule(*lines), 'department_id': h.seed['department_id'], 'revision': 1}
        for one in cannot_be_met(policy, base, date(2026, 10, 4)):
            several += len(one['others']) > 1
            kept += len(one['choices']) < 2
            for choice in one['choices']:
                outcome = can_be_met(base, after(policy, choice), people)
                assert outcome is not False, (seed, choice, lines)
                settled += outcome is True
    assert several > 10 and kept > 3 and settled > 20


def test_the_pair_is_said_in_the_check_to_the_approver_in_needs_attention_and_in_the_explained_view_and_blocks_nothing(h):
    here = tree({'field': 'assignment_type_ids', 'op': 'any', 'values': [h.seed['type']]})
    draft = h.shift(h.workspace())['workspace']
    lines = [line('least', least=3, where=here), line('most', most=2, where=here)]
    ids = [x['id'] for x in lines]
    checked = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check', json={'catalogue_version': 2, 'lines': lines}).json()
    [said] = [x for x in checked['warnings'] if x['kind'] == 'impossible']
    assert [said['line_id'], said['other_id'], said['message']] == [*ids, 'Cannot be met: line 1 at least 3; line 2 at most 2']
    assert said['others'] == [{'line_id': ids[1], 'limit': 2}]
    assert said['choices'] == [{'kind': 'raise', 'lines': [{'line_id': ids[1], 'number': 'max', 'from': 2, 'to': 3}]},
                               {'kind': 'lower', 'lines': [{'line_id': ids[0], 'number': 'min', 'from': 3, 'to': 2}]}]
    assert not checked['issues'] and not checked['duplicates']
    waiting = propose(h, 'people_per_session', lines, catalogue_version=2)['record']
    asked = next(e for e in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'people_per_session')['proposed']
    assert [x['message'] for x in asked['check']['warnings'] if x['kind'] == 'impossible'] == [said['message']]
    record = approve(h, waiting)
    assert record['status'] == 'active' and [x['id'] for x in record['definition']['rule']['lines']] == ids

    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    [issue] = [x for x in page['attention'] if x['kind'] == 'impossible']
    assert (issue['rule_id'], issue['line_ids'], [f['kind'] for f in issue['fixes']]) == (record['id'], ids, ['raise', 'lower'])

    for url in (f"/api/rules-explained?at={page['day']}", f"/api/workspaces/{draft['id']}/rules-explained"):
        view = h.get('coordinator', url)
        [conflict] = [x for x in view['conflicts'] if x['kind'] == 'cannot_be_met']
        assert conflict['sentence'].endswith(': cannot be met: line 1 at least 3; line 2 at most 2.')
        assert conflict['line_refs'] == [1, 2] and conflict['rule_ids'] == [record['id']] * 2
        if draft['id'] in url:
            assert conflict['reach']['sessions_count'] == 1


@pytest.mark.parametrize('order,sentence', [
    (('most', 'copy', 'least'), 'Cannot be met: line 3 at least 3; line 1 at most 2'),
    (('least', 'copy', 'most'), 'Cannot be met: line 1 at least 3; line 2 at most 2')], ids=['the copy before it', 'the copy first of the two'])
def test_a_copied_line_is_not_counted_and_the_others_keep_their_numbers(h, order, sentence):
    """The same line twice is one limit. What is said numbers the lines as the person sees them, the copy among them, and a choice
    changes the line itself."""
    here = tree({'field': 'assignment_type_ids', 'op': 'any', 'values': [h.seed['type']]})
    by = {'least': line('least', least=3, where=here), 'most': line('most', most=2, where=here), 'copy': line('copy', most=2, where=here)}
    lines = [by[name] for name in order]
    checked = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert len(checked['duplicates']) == 1
    [said] = [x for x in checked['warnings'] if x['kind'] == 'impossible']
    limit = lines[min(order.index('most'), order.index('copy'))]['id']  # of two alike and both new, the later one is the copy
    assert (said['message'], said['line'], said['line_id']) == (sentence, order.index('least'), by['least']['id'])
    assert (said['other_id'], said['others']) == (limit, [{'line_id': limit, 'limit': 2}])
    assert [[x['line_id'] for x in choice['lines']] for choice in said['choices']] == [[limit], [by['least']['id']]]


def test_a_rule_of_many_lines_compares_each_two_conditions_once(monkeypatch):
    """100 lines that need people beside 100 that allow fewer, over 5 duty types: 25 answers, not one for each two lines."""
    from packages.domain.rule_conflicts import _Rule, _answer
    _answer.cache_clear()
    asked = {name: [] for name in ('_implies', 'meet', 'day_together')}
    for name, seen in asked.items():
        real = getattr(_Rule, name)

        def counted(self, a, b, *more, real=real, seen=seen, **kept):
            seen.append((id(a), id(b)))
            return real(self, a, b, *more, **kept)
        counted.__name__ = name
        monkeypatch.setattr(_Rule, name, counted)
    kinds = [is_('assignment_type_ids', f'kind {n}') for n in range(5)]
    lines = [line(f'{name} {n}', **{name: 3 if name == 'least' else 2}, where=tree(kinds[n % 5]), who=tree(SENIOR))
             for n in range(100) for name in ('least', 'most')]
    said = cannot_be_met(rule(*lines), DATA, TODAY)
    assert len(said) == 100 and all(len(x['others']) == 20 for x in said)
    assert len(asked['_implies']) == len(set(asked['_implies'])) <= 100
    assert len(asked['meet']) == 25 and len(asked['day_together']) == 5
    # The check, Needs attention and the explained view read one rule: asked again, nothing is compared again.
    before = {name: len(seen) for name, seen in asked.items()}
    assert cannot_be_met({**rule(*lines), 'starts_on': str(TODAY)}, deepcopy(DATA), TODAY) == said  # as the check of a proposal reads it
    said[0]['choices'].clear()  # one reader's copy is its own
    assert cannot_be_met(rule(*lines), DATA, TODAY)[0]['choices'] and {name: len(seen) for name, seen in asked.items()} == before


def test_the_shared_answer_follows_everything_it_depends_on():
    from packages.domain.rule_conflicts import _answer
    _answer.cache_clear()
    room, site = {'where': tree(is_('location_ids', ROOM))}, {'where': tree(is_('location_ids', SITE))}
    pair = line('least', least=3, **room), line('most', most=2, **site)
    apart = {**DATA, 'locations': {**DATA['locations'], ROOM: {'parent_id': ANNEX}}}
    assert found(*pair) == BOTH and found(*pair, data=apart) == [] and found(*pair) == BOTH
    ended = rule(line('least', least=3), line('most', most=2, ends_on='2026-10-02'))
    assert cannot_be_met(ended, DATA, TODAY) and not cannot_be_met(ended, DATA, date(2026, 10, 2))
    assert not cannot_be_met({**ended, 'ends_on': '2026-10-01'}, DATA, TODAY)
    answers = _answer.cache_info().currsize
    assert cannot_be_met({**ended, 'department_id': 'another'}, DATA, TODAY) == cannot_be_met(ended, DATA, TODAY)
    assert _answer.cache_info().currsize == answers + 1  # each department keeps its own
    [later] = cannot_be_met({**rule(line('least', least=3), line('most', most=2)), 'starts_on': '2026-11-01'}, DATA, TODAY)
    assert later['first_day'] == '2026-11-01'


@pytest.mark.parametrize('level', [None, 'high', 'no such strength'])
def test_a_staffing_number_counts_whatever_strength_is_stored(level):
    """Blank, advisory or unknown: a staffing minimum and maximum always hold, so the pair is named all the same."""
    policy = rule(line('least', least=3), line('most', most=2))
    for x in policy['definition']['rule']['lines']:
        for number in x['numbers'].values():
            number['level'] = level
    assert [(x['line'], x['others'][0]['line']) for x in cannot_be_met(policy, DATA, TODAY)] == BOTH


@pytest.mark.parametrize('middle,since,replaced', [('high', None, False), ('mandatory', None, True), ('high', -1, False), ('high', 30, True)])
def test_a_blank_strength_that_is_advice_is_never_told_as_the_line_that_wins(h, middle, since, replaced):
    """Everyone at most 4 (must), a rank at most 5, one person at most 6 with a blank strength: it takes the rank's strength.
    While that is advice the must stays, so no page may say that the must gives way to it (issue 4577). `since`: the rank's
    line begins so many days from today; until it does, the person's line takes the must of everyone and does replace it."""
    today = date.fromisoformat(h.get('coordinator', '/api/rules/catalogue?version=2')['day'])
    week = {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
    who = lambda field, value: {'who': tree({'field': field, 'op': 'any', 'values': [value]})}
    dates = {'starts_on': str(today + timedelta(days=since))} if since is not None else {}
    lines = [{'id': uid(name), 'numbers': {'max': {'value': value, 'level': level}}, **week, **scope} for name, value, level, scope in (
        ('everyone', 4, 'mandatory', {}), ('rank', 5, middle, {**who('category_ids', h.seed['category']), **dates}),
        ('person', 6, None, who('person_ids', h.seed['people'][0])))]
    found = h.client('coordinator').post('/api/rules/catalogue/workload_limit/check', json={'catalogue_version': 2, 'lines': lines}).json()
    assert found['issues'] == [] and found['duplicates'] == []
    # When the rank line is already active, a new blank strength fills in as that constant level; when the rank line
    # begins later with a different strength, the blank strength stays None so it follows everyone until then (#4644).
    expected_level = None if since is not None and since > 0 and middle != 'mandatory' else middle
    assert found['lines'][2]['numbers']['max']['level'] == expected_level
    assert (2 in {w for x in found['overlaps'] if x['line'] == 0 for w in x['winners']}) is (middle == 'mandatory')
    assert (lines[0]['id'] in str(found['line_replaces'].get(lines[2]['id']))) is (middle == 'mandatory')
    policy = {**rule(*lines, entry='workload_limit'), 'department_id': h.seed['department_id']}
    everyone = {x['id']: set() if (x.get('starts_on') or '') > str(today) else {'a'} for x in lines}  # one that begins later reaches nobody yet
    # A stored line keeps its blank strength (the check above fills in that of a new one): what its page says of it.
    told = _line_replaces(policy, everyone).get(lines[2]['id'], [])
    assert (lines[0]['id'] in {x['replaced_line_id'] for x in told}) is replaced
    given_way = _line_overlaps(policy, everyone).get(lines[0]['id'], [])
    assert (lines[2]['id'] in {x['winner'] for x in given_way}) is replaced
    assert replaced or not [x for x in attention([policy], everyone, today, data=DATA) if x['kind'] in ('shadowed', 'inherits') and 0 in x['lines']]


@pytest.mark.parametrize('middle,cleared', [(None, True), ('mandatory', True), ('high', False)])
def test_a_blank_no_limit_clears_a_must_only_with_no_advice_between_them(h, middle, cleared):
    """Everyone at most 1 a week (must), one person "no maximum" with a blank strength. Directly under the must it takes that
    strength and clears it; with a rank's advice between them it is advice and does not. The rota check and the page agree."""
    base, people, _ = rota(h)
    person, week = people[0], {'measure': 'duties', 'period': {'kind': 'calendar_week'}}
    who = lambda field, value: {'who': tree({'field': field, 'op': 'any', 'values': [value]})}
    ranks = {x['category_id'] for x in base['memberships'] if x['person_id'] == person}
    lines = [{'id': uid('everyone'), 'numbers': {'max': {'value': 1, 'level': 'mandatory'}}, **week},
             *([{'id': uid('rank'), 'numbers': {'max': {'value': 3, 'level': middle}}, **week, **who('category_ids', min(ranks))}] if middle else []),
             {'id': uid('person'), 'numbers': {'max': {'value': None, 'level': None}}, **week, **who('person_ids', person)}]
    policy = {**rule(*lines, entry='workload_limit'), 'department_id': h.seed['department_id'], 'revision': 1}

    def broken(rule_in_force):
        data = {**deepcopy(base), 'policies': [rule_in_force]}
        for shift in data['shifts'][::2]:
            place(data, shift['id'], [person])
        return any(x.get('rule_id') == policy['id'] and x['severity'] == 'error' for x in evaluate(data)['findings'])
    alone = deepcopy(policy)
    alone['definition']['rule']['lines'] = alone['definition']['rule']['lines'][:1]
    assert broken(alone)  # the must by itself refuses these duties
    assert broken(policy) is not cleared
    told = _line_replaces(policy, {x['id']: {'a'} for x in lines}).get(lines[-1]['id'], [])
    assert (lines[0]['id'] in {x['replaced_line_id'] for x in told}) is cleared


# ---- Disjoint minimums that only together exceed a maximum (#4555) ---------------------------------------------------

RANK_A, RANK_B, RANK_C, RANK_D = (is_('category_ids', f'rank{k}') for k in ('a', 'b', 'c', 'd'))


def test_disjoint_minimums_that_only_together_exceed_a_maximum_are_named():
    # Smallest case from #4555: rank A >= 2, rank B >= 2, everyone <= 3 at one clinic.
    here = {'where': tree(CLINIC)}
    policy = rule(
        line('rank a', least=2, who=tree(RANK_A), **here),
        line('rank b', least=2, who=tree(RANK_B), **here),
        line('max 3', most=3, **here),
    )
    [one] = cannot_be_met(policy, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3'
    assert one['need'] == 4 and one['others'] == [{'line': 2, 'limit': 3}]
    assert one['needs'] == [{'line': 0, 'number': 'min', 'need': 2}, {'line': 1, 'number': 'min', 'need': 2}]
    assert not one['later']
    assert [changes(c) for c in one['choices']] == [
        ('raise', [(2, 'max', 3, 4)]),
        ('lower', [(0, 'min', 2, 1)]),
        ('lower', [(1, 'min', 2, 1)]),
    ]
    for choice in one['choices']:
        assert cannot_be_met(after(policy, choice), DATA, TODAY) == []

    # Equal sum (2 + 2 <= 4) can be met: nothing is said.
    assert cannot_be_met(rule(
        line('rank a', least=2, who=tree(RANK_A), **here),
        line('rank b', least=2, who=tree(RANK_B), **here),
        line('max 4', most=4, **here),
    ), DATA, TODAY) == []

    # Smaller still: at least 1, at least 1, at most 1 -> cannot lower either to 0, so only raise is offered.
    smaller = rule(
        line('rank a', least=1, who=tree(RANK_A), **here),
        line('rank b', least=1, who=tree(RANK_B), **here),
        line('max 1', most=1, **here),
    )
    [one] = cannot_be_met(smaller, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 1 and line 2 at least 1 need 2; line 3 at most 1'
    assert [changes(c) for c in one['choices']] == [('raise', [(2, 'max', 1, 2)])]
    assert cannot_be_met(after(smaller, one['choices'][0]), DATA, TODAY) == []


def test_three_or_more_disjoint_minimums_and_more_than_six_lines():
    # Three disjoint ranks: one warning naming all three, never three separate pairs.
    three = rule(
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('c', least=2, who=tree(RANK_C)),
        line('max 5', most=5),
    )
    [one] = cannot_be_met(three, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 2, line 2 at least 2 and line 3 at least 2 need 6; line 4 at most 5'
    assert [changes(c) for c in one['choices']] == [
        ('raise', [(3, 'max', 5, 6)]),
        ('lower', [(0, 'min', 2, 1)]),
        ('lower', [(1, 'min', 2, 1)]),
        ('lower', [(2, 'min', 2, 1)]),
    ]
    # Gap of 2 (6 vs 4): lowering any single line to 0 is disallowed, so only raising to 6 is offered.
    gap2 = rule(
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('c', least=2, who=tree(RANK_C)),
        line('max 4', most=4),
    )
    [one] = cannot_be_met(gap2, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 2, line 2 at least 2 and line 3 at least 2 need 6; line 4 at most 4'
    assert [changes(c) for c in one['choices']] == [('raise', [(3, 'max', 4, 6)])]

    # More than six disjoint ranks cap at six in the sentence, while data names them all.
    many = rule(*(line(f'r{i}', least=1, who=tree(is_('category_ids', f'r-{i}'))) for i in range(8)), line('max 5', most=5))
    [one] = cannot_be_met(many, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 1, line 2 at least 1, line 3 at least 1, line 4 at least 1, line 5 at least 1, line 6 at least 1 and 2 more need 8; line 9 at most 5'
    assert len(one['needs']) == 8


@pytest.mark.parametrize('name,lines', [
    ('disjoint multi-rank sets under union max', [
        line('ab', least=2, who=tree(is_('category_ids', 'ranka', 'rankb'))),
        line('cd', least=2, who=tree(is_('category_ids', 'rankc', 'rankd'))),
        line('abcd', most=3, who=tree(is_('category_ids', 'ranka', 'rankb', 'rankc', 'rankd'))),
    ]),
    ('disjoint named people without tags', [
        line('p12', least=2, who=tree(is_('person_ids', 'p1', 'p2'))),
        line('p34', least=2, who=tree(is_('person_ids', 'p3', 'p4'))),
        line('max 3', most=3),
    ]),
    ('logical complement on tag', [
        line('with', least=2, who=tree({'field': 'tags', 'op': 'any', 'values': ['part-time']})),
        line('without', least=2, who=tree({'field': 'tags', 'op': 'none', 'values': ['part-time']})),
        line('max 3', most=3),
    ]),
    ('rank with tag beside another rank', [
        line('a-tag', least=2, who=tree(RANK_A, {'field': 'tags', 'op': 'any', 'values': ['part-time']})),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
    ]),
    ('nested room and site under everywhere', [
        line('room', least=2, who=tree(RANK_A), where=tree(is_('location_ids', ROOM))),
        line('site', least=2, who=tree(RANK_B), where=tree(is_('location_ids', SITE))),
        line('max 3', most=3),
    ]),
    ('clinic and everywhere under clinic', [
        line('a', least=2, who=tree(RANK_A), where=tree(CLINIC)),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3, where=tree(CLINIC)),
    ]),
])
def test_other_proven_disjoint_multi_minimum_cases_are_named(name, lines):
    [one] = cannot_be_met(rule(*lines), DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3', name


@pytest.mark.parametrize('name,lines,extra_data', [
    ('rank beside programme', [
        line('a', least=2, who=tree(RANK_A)),
        line('p', least=2, who=tree(is_('programme_ids', 'prog-1'))),
        line('max 3', most=3),
    ], None),
    ('rank beside skill', [
        line('a', least=2, who=tree(RANK_A)),
        line('s', least=2, who=tree(is_('capability_ids', 'skill-1'))),
        line('max 3', most=3),
    ], None),
    ('rank beside tag', [
        line('a', least=2, who=tree(RANK_A)),
        line('t', least=2, who=tree({'field': 'tags', 'op': 'any', 'values': ['part-time']})),
        line('max 3', most=3),
    ], None),
    ('rank beside named people', [
        line('a', least=2, who=tree(RANK_A)),
        line('p', least=2, who=tree(is_('person_ids', 'p1', 'p2'))),
        line('max 3', most=3),
    ], None),
    ('two programmes', [
        line('p1', least=2, who=tree(is_('programme_ids', 'prog-1'))),
        line('p2', least=2, who=tree(is_('programme_ids', 'prog-2'))),
        line('max 3', most=3),
    ], None),
    ('two skills', [
        line('s1', least=2, who=tree(is_('capability_ids', 'skill-1'))),
        line('s2', least=2, who=tree(is_('capability_ids', 'skill-2'))),
        line('max 3', most=3),
    ], None),
    ('two tags', [
        line('t1', least=2, who=tree({'field': 'tags', 'op': 'any', 'values': ['night']})),
        line('t2', least=2, who=tree({'field': 'tags', 'op': 'any', 'values': ['part-time']})),
        line('max 3', most=3),
    ], None),
    ('two rotation types', [
        line('r1', least=2, who=tree(is_('rotation_type_ids', 'rot-1'))),
        line('r2', least=2, who=tree(is_('rotation_type_ids', 'rot-2'))),
        line('max 3', most=3),
    ], None),
    ('two cohorts', [
        line('c1', least=2, who=tree(is_('cohort_ids', 'coh-1'))),
        line('c2', least=2, who=tree(is_('cohort_ids', 'coh-2'))),
        line('max 3', most=3),
    ], None),
    ('overlapping multi-rank sets {A,B} and {B,C}', [
        line('ab', least=2, who=tree(is_('category_ids', 'ranka', 'rankb'))),
        line('bc', least=2, who=tree(is_('category_ids', 'rankb', 'rankc'))),
        line('max 3', most=3),
    ], None),
    ('overlapping named people {p1,p2} and {p2,p3}', [
        line('p12', least=2, who=tree(is_('person_ids', 'p1', 'p2'))),
        line('p23', least=2, who=tree(is_('person_ids', 'p2', 'p3'))),
        line('max 3', most=3),
    ], None),
    ('two tags expanded in person_ids', [
        line('tag1', least=2, who=tree(is_('person_ids', 'tag1', 'p1'))),
        line('tag2', least=2, who=tree(is_('person_ids', 'tag2', 'p2'))),
        line('max 3', most=3),
    ], {**DATA, 'tags': {uid('tag1'): {'name': 'T1', 'members': {'people': [uid('p1')]}},
                         uid('tag2'): {'name': 'T2', 'members': {'people': [uid('p2')]}}}}),
    ('OR branch with tag beside rank', [
        line('a-or-tag', least=2, who=tree(RANK_A, {'field': 'tags', 'op': 'any', 'values': ['night']}, match='any')),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
    ], None),
    ('disjoint clinics under universal max', [
        line('a', least=2, who=tree(RANK_A), where=tree(CLINIC)),
        line('b', least=2, who=tree(RANK_B), where=tree(is_('service_ids', 'clinic-2'))),
        line('max 3', most=3),
    ], None),
    ('clinic and duty type under universal max (may never meet)', [
        line('a', least=2, who=tree(RANK_A), where=tree(CLINIC)),
        line('b', least=2, who=tree(RANK_B), where=tree(WARD)),
        line('max 3', most=3),
    ], None),
    ('disjoint weekdays', [
        line('a', least=2, who=tree(RANK_A), weekdays=[0]),
        line('b', least=2, who=tree(RANK_B), weekdays=[1]),
        line('max 3', most=3),
    ], None),
    ('pairwise overlapping weekdays with no common day', [
        line('a', least=2, who=tree(RANK_A), weekdays=[0, 1]),
        line('b', least=2, who=tree(RANK_B), weekdays=[1, 2]),
        line('c', least=2, who=tree(RANK_C), weekdays=[0, 2]),
        line('max 5', most=5),
    ], None),
    ('disjoint hours', [
        line('a', least=2, who=tree(RANK_A), start_time='08:00', end_time='12:00'),
        line('b', least=2, who=tree(RANK_B), start_time='12:00', end_time='18:00'),
        line('max 3', most=3),
    ], None),
    ('disjoint dates', [
        line('a', least=2, who=tree(RANK_A), ends_on='2026-11-10'),
        line('b', least=2, who=tree(RANK_B), starts_on='2026-11-10'),
        line('max 3', most=3),
    ], None),
    ('maximum does not count one of the ranks', [
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('max a', most=3, who=tree(RANK_A)),
    ], None),
    ('pooled minimum excluded', [
        line('a', least=2, who=tree(RANK_A), where=tree(CLINIC), settings={'minimum_cover': {'aggregation': 'service_group'}}),
        line('b', least=2, who=tree(RANK_B), where=tree(CLINIC)),
        line('max 3', most=3, where=tree(CLINIC)),
    ], None),
    ('count each excluded', [
        line('a', least=2, who=tree(is_('category_ids', 'ranka', 'rankc', count='each'))),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
    ], None),
])
def test_non_disjoint_or_non_coinciding_minimums_claim_nothing(name, lines, extra_data):
    assert cannot_be_met(rule(*lines), extra_data or DATA, TODAY) == [], name


def test_multi_minimum_dates_targets_multiple_maximums_and_choice_guards():
    # Future start date prefix on one minimum line.
    dated = rule(
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B), starts_on='2027-01-01'),
        line('max 3', most=3),
    )
    [one] = cannot_be_met(dated, DATA, TODAY)
    assert one['message'] == 'Cannot be met from 1 Jan 2027: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3'
    assert one['later'] and one['first_day'] == '2027-01-01'
    [on_day] = cannot_be_met(dated, DATA, date(2027, 1, 1))
    assert on_day['message'] == 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3' and not on_day['later']

    # Target (prefers) + mandatory min; target is never lowered below its own line's min.
    with_target = rule(
        line('a', least=2, who=tree(RANK_A)),
        {'id': uid('b-target'), 'who': tree(RANK_B), 'numbers': {'min': {'value': 1, 'level': 'mandatory'}, 'target': {'value': 2, 'level': 'high'}}},
        line('max 3', most=3),
    )
    [one] = cannot_be_met(with_target, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 2 and line 2 prefers 2 need 4; line 3 at most 3'
    assert [changes(c) for c in one['choices']] == [
        ('raise', [(2, 'max', 3, 4)]),
        ('lower', [(0, 'min', 2, 1)]),
        ('lower', [(1, 'target', 2, 1)]),
    ]
    # Target with excess pushing below its own min is not offered as a lower choice.
    tight_target = rule(
        line('a', least=3, who=tree(RANK_A)),
        {'id': uid('b-tight'), 'who': tree(RANK_B), 'numbers': {'min': {'value': 2, 'level': 'mandatory'}, 'target': {'value': 3, 'level': 'high'}}},
        line('max 4', most=4),
    )
    # Mandatory mins alone already need 3 + 2 = 5 > 4, so the mandatory conflict is reported (not target).
    # Neither raising to 5 nor lowering a min settles line 2's target of 3 (3 + 3 = 6 > 5, 2 + 3 = 5 > 4), so no fix is offered.
    [one] = cannot_be_met(tight_target, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 3 and line 2 at least 2 need 5; line 3 at most 4'
    assert one['choices'] == []

    # Multiple maximums in the way: raise changes all of them.
    multi_max = rule(
        line('a', least=3, who=tree(RANK_A), where=tree(CLINIC)),
        line('b', least=2, who=tree(RANK_B), where=tree(CLINIC)),
        line('max 4', most=4, where=tree(CLINIC)),
        line('max 3 mon', most=3, where=tree(CLINIC), weekdays=[0]),
    )
    [one] = cannot_be_met(multi_max, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 3 and line 2 at least 2 need 5; line 4 at most 3, line 3 at most 4'
    assert [changes(c) for c in one['choices']] == [
        ('raise', [(2, 'max', 4, 5), (3, 'max', 3, 5)]),
        ('lower', [(0, 'min', 3, 1)]),
    ]
    for choice in one['choices']:
        assert cannot_be_met(after(multi_max, choice), DATA, TODAY) == []

    # Branch-and-bound finds {A} + {B} = 4 > 3 even when {A,B} = 3 has the highest single need.
    overlap_beats_greedy = rule(
        line('ab', least=3, who=tree(is_('category_ids', 'ranka', 'rankb'))),
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
    )
    [one] = cannot_be_met(overlap_beats_greedy, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 2 at least 2 and line 3 at least 2 need 4; line 4 at most 3'

    # One line alone exceeding max beside a disjoint minimum: ONE warning with sum 6, never an invalid raise-to-4 fix.
    one_over = rule(
        line('a', least=4, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
    )
    [one] = cannot_be_met(one_over, DATA, TODAY)
    assert one['message'] == 'Cannot be met: line 1 at least 4 and line 2 at least 2 need 6; line 3 at most 3'
    assert [changes(c) for c in one['choices']] == [('raise', [(2, 'max', 3, 6)]), ('lower', [(0, 'min', 4, 1)])]
    for choice in one['choices']:
        assert cannot_be_met(after(one_over, choice), DATA, TODAY) == []

    # Choice guard: another may-meet maximum (Ward max 2) withholds both raise and lower; Ward max 3 allows lower only.
    base = [
        line('a', least=2, who=tree(RANK_A), where=tree(CLINIC)),
        line('b', least=2, who=tree(RANK_B), where=tree(CLINIC)),
        line('max 3', most=3, where=tree(CLINIC)),
    ]
    [blocked] = cannot_be_met(rule(*base, line('ward max 2', most=2, where=tree(WARD))), DATA, TODAY)
    assert blocked['choices'] == []
    [lower_only] = cannot_be_met(rule(*base, line('ward max 3', most=3, where=tree(WARD))), DATA, TODAY)
    assert [c['kind'] for c in lower_only['choices']] == ['lower', 'lower']

    # Choice guard: another may-meet disjoint minimum (rank C at Ward) withholds both raise-to-4 and lower-to-1.
    [blocked_min] = cannot_be_met(rule(*base, line('c ward', least=2, who=tree(RANK_C), where=tree(WARD))), DATA, TODAY)
    assert blocked_min['choices'] == []
    # A disjoint minimum at a different clinic does NOT block choices at this clinic.
    [clear_min] = cannot_be_met(rule(*base, line('c other', least=2, who=tree(RANK_C), where=tree(is_('service_ids', 'other-clinic')))), DATA, TODAY)
    assert [c['kind'] for c in clear_min['choices']] == ['raise', 'lower', 'lower']

    # Team leads support disjoint minimums too.
    [leads] = cannot_be_met(rule(
        line('a', least=2, who=tree(RANK_A)),
        line('b', least=2, who=tree(RANK_B)),
        line('max 3', most=3),
        entry='team_leads',
    ), DATA, TODAY)
    assert leads['message'] == 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3'


def test_choices_are_withheld_when_a_fix_still_leaves_another_multi_minimum_conflict():
    # Exact 4-line repro: raising line 4 from 1 to 3 still leaves line 1 (3) + line 2 (3) = 6 > line 3 (5).
    # Lowering line 1 from 3 to 1 settles both findings (1 <= 1 and 1 + 3 = 4 <= 5), so only lower is offered.
    raise_blocked = rule(
        line('rank a tue', least=3, who=tree(RANK_A), weekdays=[1]),
        line('rank b pm', least=3, who=tree(RANK_B), start_time='12:00', end_time='18:00'),
        line('max 5', most=5),
        line('max 1 am', most=1, start_time='08:00', end_time='12:00'),
    )
    pair, multi = cannot_be_met(raise_blocked, DATA, TODAY)
    assert pair['message'] == 'Cannot be met: line 1 at least 3; line 4 at most 1'
    assert multi['message'] == 'Cannot be met: line 1 at least 3 and line 2 at least 3 need 6; line 3 at most 5'
    assert [changes(c) for c in pair['choices']] == [('lower', [(0, 'min', 3, 1)])]
    assert cannot_be_met(after(raise_blocked, pair['choices'][0]), DATA, TODAY) == []
    assert multi['choices'] == []

    # Sibling lower-candidate case (pairwise): lowering line 1 to 1 still leaves line 1 (1) + line 2 (5) = 6 > line 3 (5).
    lower_blocked_pair = rule(
        line('rank a tue', least=3, who=tree(RANK_A), weekdays=[1]),
        line('rank b pm', least=5, who=tree(RANK_B), start_time='12:00', end_time='18:00'),
        line('max 5', most=5),
        line('max 1 am', most=1, start_time='08:00', end_time='12:00'),
    )
    pair2, multi2 = cannot_be_met(lower_blocked_pair, DATA, TODAY)
    assert pair2['message'] == 'Cannot be met: line 1 at least 3; line 4 at most 1'
    assert multi2['message'] == 'Cannot be met: line 1 at least 3 and line 2 at least 5 need 8; line 3 at most 5'
    assert pair2['choices'] == [] and multi2['choices'] == []

    # Sibling lower-candidate case (multi-minimum): on finding 1 (line 1 + line 2 > line 4), lowering line 1 to 2 or
    # lowering line 2 to 1 or raising line 4 to 5 all still leave line 1 + line 3 > line 5 unresolved.
    # On finding 2 (line 1 + line 3 > line 5), only lowering line 1 from 3 to 1 settles both findings.
    lower_blocked_multi = rule(
        line('rank a tue', least=3, who=tree(RANK_A), weekdays=[1]),
        line('rank b am', least=2, who=tree(RANK_B), start_time='08:00', end_time='12:00'),
        line('rank c pm', least=4, who=tree(RANK_C), start_time='12:00', end_time='18:00'),
        line('max 4 am', most=4, start_time='08:00', end_time='12:00'),
        line('max 5 pm', most=5, start_time='12:00', end_time='18:00'),
    )
    am_conflict, pm_conflict = cannot_be_met(lower_blocked_multi, DATA, TODAY)
    assert am_conflict['message'] == 'Cannot be met: line 1 at least 3 and line 2 at least 2 need 5; line 4 at most 4'
    assert pm_conflict['message'] == 'Cannot be met: line 1 at least 3 and line 3 at least 4 need 7; line 5 at most 5'
    assert am_conflict['choices'] == []
    assert [changes(c) for c in pm_conflict['choices']] == [('lower', [(0, 'min', 3, 1)])]
    assert cannot_be_met(after(lower_blocked_multi, pm_conflict['choices'][0]), DATA, TODAY) == []

    # Sibling may-meet case: Ward max 5 may meet Clinic lines 1 and 2, so raising Clinic max 1 to 3 is withheld.
    may_meet_blocked = rule(
        line('rank a tue', least=3, who=tree(RANK_A), where=tree(CLINIC), weekdays=[1]),
        line('rank b pm', least=3, who=tree(RANK_B), where=tree(CLINIC), start_time='12:00', end_time='18:00'),
        line('ward max 5', most=5, where=tree(WARD)),
        line('max 1 am', most=1, where=tree(CLINIC), start_time='08:00', end_time='12:00'),
    )
    [pair_mm] = cannot_be_met(may_meet_blocked, DATA, TODAY)
    assert [changes(c) for c in pair_mm['choices']] == [('lower', [(0, 'min', 3, 1)])]

    # Sibling 3-way extra disjoint case: lowering line 2 ({B,C,D}) from 3 to 2 still leaves A (2) + C (2) + D (2) = 6 > 4.
    three_way = rule(
        line('a', least=2, who=tree(RANK_A)),
        line('bcd', least=3, who=tree(is_('category_ids', 'rankb', 'rankc', 'rankd'))),
        line('c', least=2, who=tree(RANK_C)),
        line('d', least=2, who=tree(RANK_D)),
        line('max 4', most=4),
    )
    f_pair, f_triple = cannot_be_met(three_way, DATA, TODAY)
    assert f_pair['choices'] == []
    assert [changes(c) for c in f_triple['choices']] == [('raise', [(4, 'max', 4, 6)])]
    assert cannot_be_met(after(three_way, f_triple['choices'][0]), DATA, TODAY) == []

    # Healthy independent conflicts in separate clinics still offer their own fixes cleanly.
    other_clinic = is_('service_ids', 'other-clinic')
    independent = rule(
        line('c1 a', least=2, who=tree(RANK_A), where=tree(CLINIC)),
        line('c1 b', least=2, who=tree(RANK_B), where=tree(CLINIC)),
        line('c1 max', most=3, where=tree(CLINIC)),
        line('c2 a', least=2, who=tree(RANK_A), where=tree(other_clinic)),
        line('c2 b', least=2, who=tree(RANK_B), where=tree(other_clinic)),
        line('c2 max', most=3, where=tree(other_clinic)),
    )
    c1, c2 = cannot_be_met(independent, DATA, TODAY)
    assert [c['kind'] for c in c1['choices']] == ['raise', 'lower', 'lower']
    assert [c['kind'] for c in c2['choices']] == ['raise', 'lower', 'lower']


def test_disjoint_minimums_surface_in_check_proposal_approver_attention_and_explained_view(h):
    rank_a = h.seed['category']
    rank_b = h.configure('categories', {'name': 'Synthetic Rank B', 'starts_on': '2020-01-01'})['record']['id']
    here = tree({'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]})
    draft = h.shift(h.workspace())['workspace']
    lines = [
        line('rank-a', least=2, who=tree({'field': 'category_ids', 'op': 'any', 'values': [rank_a]}), where=here),
        line('rank-b', least=2, who=tree({'field': 'category_ids', 'op': 'any', 'values': [rank_b]}), where=here),
        line('max-3', most=3, where=here),
    ]
    ids = [x['id'] for x in lines]
    expected_msg = 'Cannot be met: line 1 at least 2 and line 2 at least 2 need 4; line 3 at most 3'

    checked = h.client('coordinator').post('/api/rules/catalogue/people_per_session/check', json={'catalogue_version': 2, 'lines': lines}).json()
    [said] = [x for x in checked['warnings'] if x['kind'] == 'impossible']
    assert said['message'] == expected_msg
    assert said['needs'] == [{'line': 0, 'line_id': ids[0], 'number': 'min', 'need': 2},
                             {'line': 1, 'line_id': ids[1], 'number': 'min', 'need': 2}]
    assert said['others'] == [{'line_id': ids[2], 'limit': 3}]
    assert [c['kind'] for c in said['choices']] == ['raise', 'lower', 'lower']
    # Strictly a warning, never a refusal.
    assert not checked['issues'] and not checked['duplicates']

    # Proposing succeeds and the approver sees the exact warning.
    waiting = propose(h, 'people_per_session', lines, catalogue_version=2)['record']
    asked = next(e for e in h.get('approver', '/api/rules/catalogue?version=2')['entries'] if e['id'] == 'people_per_session')['proposed']
    assert [x['message'] for x in asked['check']['warnings'] if x['kind'] == 'impossible'] == [expected_msg]
    record = approve(h, waiting)
    assert record['status'] == 'active' and [x['id'] for x in record['definition']['rule']['lines']] == ids

    # Needs attention shows one impossible issue naming all three lines, with three valid fixes.
    page = h.get('coordinator', '/api/rules/catalogue?version=2')
    [issue] = [x for x in page['attention'] if x['kind'] == 'impossible']
    assert issue['rule_id'] == record['id'] and issue['line_ids'] == ids and issue['lines'] == [0, 1, 2]
    assert issue['facts'] == {'number': 'min', 'need': 4, 'needs': [{'number': 'min', 'need': 2}, {'number': 'min', 'need': 2}], 'limits': [3]}
    assert [f['kind'] for f in issue['fixes']] == ['raise', 'lower', 'lower']
    for fix in issue['fixes']:
        assert attention([fixed(record, fix)], {ids[0]: {'a'}, ids[1]: {'b'}, ids[2]: {'a', 'b'}}, date.fromisoformat(page['day']), data=DATA) == []

    # Rules explained (standalone and workspace) names all three lines and counts the matching shift.
    for url in (f"/api/rules-explained?at={page['day']}", f"/api/workspaces/{draft['id']}/rules-explained"):
        view = h.get('coordinator', url)
        [conflict] = [x for x in view['conflicts'] if x['kind'] == 'cannot_be_met']
        assert conflict['sentence'].endswith(f': {expected_msg[0].lower()}{expected_msg[1:]}.')
        assert conflict['line_ids'] == ids and conflict['line_refs'] == [1, 2, 3]
        if draft['id'] in url:
            assert conflict['reach']['sessions_count'] == 1


def test_disjoint_minimums_scale_stays_fast_on_many_ranks_and_overlapping_sets(monkeypatch):
    import packages.domain.rule_conflicts as rc
    from packages.domain.rule_conflicts import _Rule, _answer

    calls = {'best_clique': 0, 'exceeds_cap': 0, 'prove_disjoint': 0, 'day_together': 0}
    for target, attr, key in (
        (rc, '_best_clique', 'best_clique'),
        (rc, '_exceeds_cap', 'exceeds_cap'),
        (_Rule, '_prove_disjoint', 'prove_disjoint'),
        (_Rule, 'day_together', 'day_together'),
    ):
        real = getattr(target, attr)

        def counted(*args, _real=real, _key=key, **kwargs):
            calls[_key] += 1
            return _real(*args, **kwargs)
        counted.__name__ = attr
        monkeypatch.setattr(target, attr, counted)

    # 50 disjoint ranks across 5 clinics (255 lines): singleton peeling solves each clinic in one clique pass
    # and caches disjointness proofs across clinics (50 * 49 / 2 unique pairs, not 5x).
    _answer.cache_clear()
    clinics = [is_('service_ids', f'c-{c}') for c in range(5)]
    lines = [line(f'r-{c}-{r}', least=1, who=tree(is_('category_ids', f'rank-{r}')), where=tree(clinics[c]))
             for c in range(5) for r in range(50)]
    lines += [line(f'max-{c}', most=10, where=tree(clinics[c])) for c in range(5)]
    said = cannot_be_met(rule(*lines), DATA, TODAY)
    assert len(said) == 5 and all(len(x['needs']) == 50 and x['need'] == 50 for x in said)
    assert calls['best_clique'] == 5 and calls['exceeds_cap'] == 5
    assert calls['prove_disjoint'] <= 3 * (50 * 49 // 2)
    assert calls['day_together'] <= 255

    # Adversarial overlapping rank pairs {r_i, r_j}: deduplication and bounded search keep work small.
    _answer.cache_clear()
    for key in calls:
        calls[key] = 0
    adv_lines = [line(f'p-{i}', least=2, who=tree(is_('category_ids', f'r-{i % 12}', f'r-{(i + 1) % 12}'))) for i in range(40)]
    adv_lines.append(line('max-3', most=3))
    adv = cannot_be_met(rule(*adv_lines), DATA, TODAY)
    assert len(adv) == 2 and all(x['need'] == 12 for x in adv)
    assert calls['best_clique'] <= 12 and calls['exceeds_cap'] <= 12
    assert calls['prove_disjoint'] <= 3 * (12 * 11 // 2)
    assert calls['day_together'] <= 20


def test_disjoint_minimums_and_offered_choices_agree_with_the_real_rota_check(h):
    """Across combinations of two distinct ranks (nobody holds both), every named multi-minimum conflict fails for all
    head-count mixes on a matching session, and every offered choice leaves a valid mix for every session."""
    rank_a = h.seed['category']
    rank_b = h.configure('categories', {'name': 'Synthetic Rank B Rota', 'starts_on': '2020-01-01'})['record']['id']
    base, people, kinds = rota(h)
    # Build four eligible people in `base` (2 in rank_a, 2 in rank_b; nobody holds both ranks).
    template = people[0]
    elig_rows = [r for r in base['eligibilities'] if r['person_id'] == template]
    mem_rows = [r for r in base['memberships'] if r['person_id'] == template]
    group_a, group_b = [], []
    for label, rank_id, dest in (('a1', rank_a, group_a), ('a2', rank_a, group_a), ('b1', rank_b, group_b), ('b2', rank_b, group_b)):
        pid = uid('rota-' + label)
        base['people'][pid] = {**base['people'][template], 'id': pid, 'display_name': f'Synthetic {label}'}
        base['eligibilities'].extend({**r, 'id': uid(f'elig-{label}-{i}'), 'person_id': pid} for i, r in enumerate(elig_rows))
        base['memberships'].extend({**r, 'id': uid(f'mem-{label}-{i}'), 'person_id': pid, 'category_id': rank_id} for i, r in enumerate(mem_rows))
        dest.append(pid)
    mixes = [group_a[:a] + group_b[:b] for a in range(len(group_a) + 1) for b in range(len(group_b) + 1)]

    def any_valid_mix(policy):
        """Per shift, whether at least one (rank_a, rank_b) mix satisfies every line of `policy`."""
        ok_by_shift = {s['id']: False for s in base['shifts']}
        for staff in mixes:
            data = {**deepcopy(base), 'policies': [policy]}
            for s in data['shifts']:
                place(data, s['id'], staff)
            failed = {f['shift_id'] for f in finding_observations(evaluate(data)) if f.get('rule_id') == policy['id']}
            for sid in ok_by_shift:
                if sid not in failed:
                    ok_by_shift[sid] = True
        return ok_by_shift

    clinic0 = {'field': 'service_ids', 'op': 'any', 'values': [h.seed['services'][0]]}
    named = settled = 0
    for seed in range(12):
        rnd = Random(100 + seed)
        lines = [
            line('a', least=rnd.randint(1, 2), who=tree({'field': 'category_ids', 'op': 'any', 'values': [rank_a]}),
                 where=tree(clinic0), weekdays=sorted(rnd.sample(range(7), rnd.choice([5, 7])))),
            line('b', least=rnd.randint(1, 2), who=tree({'field': 'category_ids', 'op': 'any', 'values': [rank_b]}),
                 where=tree(clinic0), weekdays=sorted(rnd.sample(range(7), rnd.choice([5, 7])))),
            line('max', most=rnd.randint(1, 3), where=tree(clinic0)),
        ]
        if rnd.random() < 0.5:
            lines.append(line('extra', most=rnd.randint(1, 3), where=tree({'field': 'assignment_type_ids', 'op': 'any', 'values': [kinds[0]]})))
        policy = {**rule(*lines), 'department_id': h.seed['department_id'], 'revision': 1}
        found_list = cannot_be_met(policy, base, date(2026, 10, 4))
        ok = any_valid_mix(policy)
        multi = [x for x in found_list if 'needs' in x]
        if multi:
            from packages.domain.rule_conflicts import session_meets
            named += 1
            mins = [m['line'] for m in multi[0]['needs']]
            maxs = [o['line'] for o in multi[0]['others']]
            for s in base['shifts']:
                if any(session_meets(policy, (*mins, n), base, s) for n in maxs):
                    assert not ok[s['id']], (seed, s['id'], multi, ok)
            for choice in multi[0]['choices']:
                changed = after(policy, choice)
                assert cannot_be_met(changed, base, date(2026, 10, 4)) == [], (seed, choice)
                assert all(any_valid_mix(changed).values()), (seed, choice, lines)
                settled += 1
    assert named >= 4 and settled >= 4

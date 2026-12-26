"""A safety line that allows more than a broader line of the same rule changes nothing: all safety lines apply. Needs attention
says so with the line that covers it and its number, exactly where the check of the opened rule does."""
import json
import subprocess
from datetime import date

import pytest

from packages.domain.rule_lines import attention, fingerprint
from .test_rule_catalogue_api import approve, line, person, propose


def issues(h, kind='weaker'):
    return [x for x in h.get('coordinator', '/api/rules/catalogue?version=2')['attention'] if x['kind'] == kind]


def in_a_row(h):
    """A limit of duty days in a row names the duties it counts."""
    return {'max_consecutive_duty_days': {'assignment_type_ids': [h.seed['type']]}}


def number(key, value):
    return {key: {'value': value, 'level': 'mandatory'}}


# Whether a run of duty days is without effect is not something the judge can prove (rule_no_effect.py), so that line is only named.
@pytest.mark.parametrize('rule,key,broad,weak,strict,fixes', [
    ('consecutive_duty_days', 'max', 4, 6, 3, [('acknowledge', True)]),
    ('duty_spacing', 'min', 11, 8, 14, [('acknowledge', True), ('remove', False)])])
def test_needs_attention_names_the_line_that_covers_a_weaker_one(h, rule, key, broad, weak, strict, fixes):
    me, other = h.seed['people'][:2]
    counted = in_a_row(h) if rule == 'consecutive_duty_days' else {}
    rows = [line(numbers=number(key, broad), settings=counted), line(who=person(me), numbers=number(key, weak), settings=counted),
            line(who=person(other), numbers=number(key, strict), settings=counted)]
    record = approve(h, propose(h, rule, rows, catalogue_version=2)['record'])
    [issue] = issues(h)
    assert (issue['rule_id'], issue['line_ids'], issue['people']) == (record['id'], [rows[1]['id'], rows[0]['id']], 1)
    assert issue['facts'] == {'covers': [{'number': key, 'value': broad, 'line_id': rows[0]['id']}], 'always': True, 'today': {'reach': [1], 'of': 1}}
    assert [(x['kind'], x['recommended']) for x in issue['fixes']] == fixes
    checked = h.client('coordinator').post(f'/api/rules/catalogue/{rule}/check', json={'catalogue_version': 2, 'lines': rows}).json()
    assert [(w['line_id'], w['other_id']) for w in checked['warnings'] if w['kind'] == 'weaker'] == [(rows[1]['id'], rows[0]['id'])]


def test_the_strictest_line_that_covers_it_is_named(h):
    """Two broader lines hold for the person: 5 for everyone and 4 for the rank."""
    from sqlalchemy import select

    from apps.api import models as m
    from apps.api.db import transaction
    with transaction(h.app.state.engine) as db:
        rank = db.scalars(select(m.Membership.category_id).where(m.Membership.person_id == h.seed['people'][0])).first()
    rows = [line(numbers=number('max', 5), settings=in_a_row(h)),
            line(who={'conditions': [{'field': 'category_ids', 'values': [rank]}]}, numbers=number('max', 4), settings=in_a_row(h)),
            line(who=person(h.seed['people'][0]), numbers=number('max', 6), settings=in_a_row(h))]
    approve(h, propose(h, 'consecutive_duty_days', rows, catalogue_version=2)['record'])
    [issue] = issues(h)
    assert issue['line_ids'] == [rows[2]['id'], rows[1]['id']] and issue['facts']['covers'][0]['value'] == 4


def rest(*rows):
    """A rule on rest between duties: (hours, who, dates)."""
    lines = [{'id': f'line-{n}', 'numbers': {'min': {'value': hours, 'level': 'mandatory'}}, **({'who': {'conditions': who}} if who else {}), **dates}
             for n, (hours, who, dates) in enumerate(rows)]
    return {'id': 'rule', 'name': 'Rest', 'kind': 'catalogue', 'status': 'active', 'starts_on': '2020-01-01', 'ends_on': None, 'department_id': 'd', 'revision': 1,
            'definition': {'severity': 'mandatory', 'rule': {'kind': 'catalogue', 'id': 'duty_spacing', 'catalogue_version': 2, 'on': True, 'settings': {}, 'lines': lines}}}


def weaker(rows, would, day='2027-03-10'):
    [issue] = [x for x in attention([rest(*rows)], would, date.fromisoformat(day)) if x['kind'] == 'weaker']
    return issue


ONE, TWO = ([{'field': 'person_ids', 'op': 'any', 'values': ids}] for ids in (['p1'], ['p1', 'p2']))
RANK = [{'field': 'category_ids', 'op': 'any', 'values': ['rank']}]
MARCH = {'starts_on': '2027-03-01', 'ends_on': '2027-04-01'}
EVERYONE = {'p1', 'p2', 'p3'}


@pytest.mark.parametrize('rows,would,dates,reach', [
    ([(11, None, MARCH), (8, ONE, {})], [EVERYONE, {'p1'}], MARCH, [1, 1]),
    ([(11, RANK, {}), (8, TWO, {})], [{'p1'}, {'p1', 'p2'}], {}, [1, 2]),
    ([(11, RANK, {}), (8, TWO, {})], [{'p1', 'p2'}, {'p1', 'p2'}], {}, [2, 2]),
], ids=['only in March', 'only some of its people', 'all of its people, today'])
def test_a_line_covered_in_part_is_never_offered_for_removal(rows, would, dates, reach):
    """Without it the rest it asks for would be gone in the other months, for the others, or once somebody leaves the rank."""
    issue = weaker(rows, {f'line-{n}': people for n, people in enumerate(would)})
    assert issue['facts'] == {'covers': [{'number': 'min', 'value': 11, 'line_id': 'line-0', **dates}], 'always': False,
                              'today': {'reach': reach[:1], 'of': reach[1]}}
    assert [x['kind'] for x in issue['fixes']] == ['acknowledge']


def test_a_line_that_changes_nothing_is_offered_for_removal_beside_the_line_that_proves_it():
    """The rank's 12 is stricter today, but only everyone's 11 holds for the person whatever happens."""
    issue = weaker([(11, None, {}), (12, RANK, {}), (8, ONE, {})], {'line-0': EVERYONE, 'line-1': {'p1'}, 'line-2': {'p1'}})
    assert issue['facts']['covers'] == [{'number': 'min', 'value': 11, 'line_id': 'line-0'}] and issue['facts']['always']
    assert [x['kind'] for x in issue['fixes']] == ['acknowledge', 'remove']


def test_an_acknowledgement_outlives_a_person_who_joins():
    rows, seen = [(11, RANK, {}), (8, TWO, {})], []
    for rank in ({'p1'}, {'p1', 'p2'}):
        issue = weaker(rows, {'line-0': rank, 'line-1': {'p1', 'p2'}})
        seen.append(fingerprint(issue, {line['id']: line for line in rest(*rows)['definition']['rule']['lines']}))
    assert seen[0] == seen[1]


def test_many_own_lines_are_not_compared_with_each_other(monkeypatch):
    """120 people with a line of their own beside the one for everyone, two of them weaker: only those two are judged, and the
    judge says of them what it says when all are asked."""
    from packages.domain import rule_no_effect
    people = [f'p{n}' for n in range(120)]
    rows = [(11, None, {}), *((8 if n in (3, 70) else 14, [{'field': 'person_ids', 'op': 'any', 'values': [p]}], {}) for n, p in enumerate(people))]
    policy, would = rest(*rows), {'line-0': set(people), **{f'line-{n + 1}': {p} for n, p in enumerate(people)}}
    every = rule_no_effect.without_effect(policy, would, same_groups=frozenset())
    assert set(every) == {4, 71} and rule_no_effect.without_effect(policy, would, same_groups=frozenset(), only={4}) == {4: every[4]}
    compared, provable = [], rule_no_effect._provable
    monkeypatch.setattr(rule_no_effect, '_provable', lambda *args: compared.append(1) or provable(*args))
    found = [x for x in attention([policy], would, date(2027, 3, 10)) if x['kind'] == 'weaker']
    assert [x['line_ids'] for x in found] == [['line-4', 'line-0'], ['line-71', 'line-0']]
    assert all(('remove', False) in [(fix['kind'], fix['recommended']) for fix in x['fixes']] for x in found)
    assert len(compared) < 2 * len(rows)  # not one comparison for each pair of people


def test_lines_that_never_meet_or_never_compete_are_not_named(h):
    """Other dates, no limit at all, and an ordinary limit, which a more specific line does replace."""
    me = person(h.seed['people'][0])
    apart = [line(numbers=number('max', 4), settings=in_a_row(h), ends_on='2026-06-01'),
             line(who=me, numbers=number('max', 6), settings=in_a_row(h), starts_on='2026-06-01')]
    approve(h, propose(h, 'consecutive_duty_days', apart, catalogue_version=2)['record'])
    week = {'max_duties': {'window': 'week'}}
    approve(h, propose(h, 'workload_limit', [line(numbers=number('max', 4), settings=week), line(who=me, numbers=number('max', 6), settings=week)],
                       catalogue_version=2)['record'])
    assert issues(h) == []


def test_the_page_says_which_line_covers_it(client_modules):
    script = r"""
        import {readFileSync} from 'node:fs';
        const file = new URL(process.argv[1]), text = readFileSync(file, 'utf8');
        const {KINDS} = await import(file.href), {plural, formatDate} = await import(new URL('dom.js', file).href),
            {lastIncludedDate} = await import(new URL('date_picker.js', file).href);
        const part = pattern => text.match(pattern)[0];
        const what = new Function('formatDate', 'lastIncludedDate', 'KINDS', 'plural', 'byId', 'linesOf', 'numberText', [part(/^const kindOf = .*;$/m), part(/^const cap = .*;$/m),
            part(/^    function what\(x\) \{[\s\S]*?^    \}/m), 'return what;'].join('\n'))(formatDate, lastIncludedDate, KINDS, plural, new Map([['r', {lines: [{id: 'a'}, {id: 'b'}]}]]), e => e.lines, n => String(n.value));
        const what_ = (covers, facts) => what({kind: 'weaker', catalogue_id: 'r', line_ids: ['b', 'a'], people: 3, facts: {covers: covers.map(c => ({line_id: 'a', ...c})), ...facts}});
        const today = {reach: [3], of: 40}, march = {starts_on: '2027-03-01', ends_on: '2027-04-01'};
        console.log(JSON.stringify([what_([{number: 'max', value: 4}], {always: true}), what_([{number: 'min', value: 11}], {always: true}),
            what_([{number: 'max', value: 4}], {always: false, today}), what_([{number: 'max', value: 4, ...march}], {always: false, today}), KINDS.weaker.level]));
    """
    result = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'rules_tree.js').as_uri()],
                            capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(result.stdout) == [
        'Line 2 is covered by at most 4 in line 1 for 3 people', 'Line 2 is covered by at least 11 in line 1 for 3 people',
        'Line 2 is covered in part: at most 4 in line 1, today for 3 of 40 people',
        'Line 2 is covered in part: at most 4 in line 1 from 1 Mar 2027 to 31 Mar 2027, today for 3 of 40 people', 'could']

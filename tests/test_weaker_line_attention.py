"""A safety line that allows more than a broader line of the same rule changes nothing: all safety lines apply. Needs attention
says so with the line that covers it and its number, exactly where the check of the opened rule does."""
import json
import subprocess

import pytest

from .test_rule_catalogue_api import approve, line, person, propose


def issues(h, kind='weaker'):
    return [x for x in h.get('coordinator', '/api/rules/catalogue?version=2')['attention'] if x['kind'] == kind]


def in_a_row(h):
    """A limit of duty days in a row names the duties it counts."""
    return {'max_consecutive_duty_days': {'assignment_type_ids': [h.seed['type']]}}


def number(key, value):
    return {key: {'value': value, 'level': 'mandatory'}}


@pytest.mark.parametrize('rule,key,broad,weak,strict', [('consecutive_duty_days', 'max', 4, 6, 3), ('duty_spacing', 'min', 11, 8, 14)])
def test_needs_attention_names_the_line_that_covers_a_weaker_one(h, rule, key, broad, weak, strict):
    me, other = h.seed['people'][:2]
    counted = in_a_row(h) if rule == 'consecutive_duty_days' else {}
    rows = [line(numbers=number(key, broad), settings=counted), line(who=person(me), numbers=number(key, weak), settings=counted),
            line(who=person(other), numbers=number(key, strict), settings=counted)]
    record = approve(h, propose(h, rule, rows, catalogue_version=2)['record'])
    [issue] = issues(h)
    assert (issue['rule_id'], issue['line_ids'], issue['people']) == (record['id'], [rows[1]['id'], rows[0]['id']], 1)
    assert issue['facts'] == {'covers': [{'number': key, 'value': broad, 'line_id': rows[0]['id']}]}
    assert [(x['kind'], x['recommended']) for x in issue['fixes']] == [('acknowledge', True), ('remove', False)]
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
        const {KINDS} = await import(file.href), {plural} = await import(new URL('dom.js', file).href);
        const part = pattern => text.match(pattern)[0];
        const what = new Function('KINDS', 'plural', 'byId', 'linesOf', 'numberText', [part(/^const kindOf = .*;$/m), part(/^const cap = .*;$/m),
            part(/^    function what\(x\) \{[\s\S]*?^    \}/m), 'return what;'].join('\n'))(KINDS, plural, new Map([['r', {lines: [{id: 'a'}, {id: 'b'}]}]]), e => e.lines, n => String(n.value));
        const said = (number, value) => what({kind: 'weaker', catalogue_id: 'r', line_ids: ['b', 'a'], people: 3, facts: {covers: [{number, value, line_id: 'a'}]}});
        console.log(JSON.stringify([said('max', 4), said('min', 11), KINDS.weaker.level]));
    """
    result = subprocess.run(['node', '--input-type=module', '-e', script, (client_modules / 'rules_tree.js').as_uri()],
                            capture_output=True, text=True, check=True, timeout=15)
    assert json.loads(result.stdout) == ['Line 2 is covered by at most 4 in line 1 for 3 people', 'Line 2 is covered by at least 11 in line 1 for 3 people', 'could']

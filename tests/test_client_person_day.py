"""How the client groups the server's answer for one person and one day (person_day.ts), from the real compiled client in Node."""
import json
import subprocess

import pytest

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS

NAMES = {'me': 'Synthetic Person', 'rank': 'Resident', 'other': 'Consultant', 'early': 'Early', 'late': 'Late', 'night': 'Night', 'site': 'Main site', 'tag': '#Outreach', 'holidays': 'Holidays',
         **{f'c{n}': f'Clinic {n}' for n in range(1, 11)}}


def run(client_modules, expr, data):
    # rule_catalogue first, as the app loads them: these modules import one another.
    script = (f"await import({json.dumps((client_modules/'rule_catalogue.js').as_uri())});const m=await import({json.dumps((client_modules/'person_day.js').as_uri())});const [i,names]=JSON.parse(process.argv[1]);const name=(k,id)=>names[id]||id;"
              f"console.log(JSON.stringify({expr}));")
    out = subprocess.run(['node', '--input-type=module', '-e', script, json.dumps([data, NAMES])], capture_output=True, text=True, check=True, timeout=30)
    return json.loads(out.stdout)


def row(number, state='holds', kind='max_duties', line=0, until=None, severity='mandatory', **scope):
    rule = {'max_duties': {'maximum': number, 'window': 'week'}, 'min_rest': {'hours': number}, 'max_consecutive_days': {'maximum': number}}[kind]
    return {'policy_id': kind, 'name': 'Workload limit', 'line_id': f'{kind}-{line}', 'line': line, 'rule': {'kind': kind, **rule}, 'scope': scope,
            'severity': severity, 'strength': 'medium', 'state': state, 'behind': [], 'group': kind, **({'until': until} if until else {})}


def topics(client_modules, rows):
    short = "s=>[s.text,s.where,s.who]"
    return run(client_modules, f"m.dayTopics(i,'me',name).map(t=>({{title:t.title,unit:t.unit,mandatory:t.mandatory,holds:t.holds.map({short}),replaced:t.replaced.map({short}),idle:t.idle.map(s=>[...({short})(s),s.by])}}))", rows)


def test_one_row_for_each_limit_with_the_strictest_first(client_modules):
    rows = [row(4, line=n, category_ids=['rank'], service_ids=[f'c{n}']) for n in (10, 2, 3)] + [
        row(5, person_ids=['me'], line=11), row(3, category_ids=['rank'], weekdays=[0, 1, 2, 3, 4], line=12), row(6, 'replaced', line=13),
        *(row(6, 'replaced', line=14 + n, service_ids=[f'c{n}']) for n in (1, 2)), {**row(5, 'no_effect', person_ids=['me'], service_ids=['c1'], line=17), 'behind': ['max_duties-11']},
        row(20, kind='min_rest', category_ids=['rank']), row(4, kind='max_consecutive_days', severity='advisory')]
    week, rest, days = topics(client_modules, rows)
    assert week == {'title': 'This week', 'unit': 'duties', 'mandatory': True,
                    'holds': [['≤ 3', 'Mon–Fri', 'Resident'], ['≤ 4', 'each of 3 clinics', 'Resident'], ['≤ 5', 'In all', 'Own line']],
                    'replaced': [['≤ 6', '', 'Everyone']], 'idle': [['≤ 5', 'Clinic 1', 'Own line', 'at most 5']]}
    assert (rest['title'] + rest['unit'], rest['holds']) == ('Rest', [['≥ 20 h', '', 'Resident']])
    assert (days['title'], days['mandatory'], days['holds']) == ('Days in a row', False, [['≤ 4', '', 'Everyone']])


def test_a_line_that_a_night_duty_brings_in_says_until_when(client_modules):
    [week] = topics(client_modules, [row(6), row(3, weekdays=[0, 1, 2, 3, 4], line=1, until='2027-03-15T06:00:00+00:00')])
    assert week['holds'][0] == ['≤ 3', 'Mon–Fri · until Mon 06:00', 'Everyone']


def test_covered_numbers_say_by_what_and_split_when_it_differs(client_modules):
    rows = [row(2, line=0), row(20, kind='min_rest'), {**row(4, 'no_effect', line=1, service_ids=['c1']), 'behind': ['max_duties-0']},
            {**row(4, 'no_effect', line=2, service_ids=['c2']), 'behind': ['max_duties-0', 'max_duties-3']}, row(3, line=3, weekdays=[0]),
            {**row(8, 'no_effect', 'min_rest', line=1, person_ids=['me']), 'behind': ['min_rest-0']}]
    week, rest = topics(client_modules, rows)
    assert week['idle'] == [['≤ 4', 'Clinic 1', 'Everyone', 'at most 2'], ['≤ 4', 'Clinic 2', 'Everyone', 'at most 2 and at most 3']]
    assert rest['idle'] == [['≥ 8 h', '', 'Own line', 'at least 20 h']]


def test_the_clinics_and_the_duty_types_that_a_number_counts_are_named(client_modules):
    nights = {**row(2), 'group': 'nights'}
    nights['rule']['assignment_type_ids'] = ['night']
    rows = [row(4, line=n, service_ids=[f'c{n}']) for n in (10, 2)] + [nights]
    assert run(client_modules, "m.dayTopics(i,'me',name).map(t=>t.holds.map(s=>[s.where,s.names||null]))", rows) == [
        [['each of 2 clinics', ['Clinic 2', 'Clinic 10']]], [['Night', None]]]


def test_a_minimum_beside_a_maximum_needs_no_words_for_everywhere(client_modules):
    least = {**row(1, line=1), 'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1, 'window_alignment': 'calendar_week'}}
    [week] = topics(client_modules, [least, row(10, person_ids=['me'])])
    assert week['holds'] == [['≥ 1', '', 'Everyone'], ['≤ 10', '', 'Own line']]


def place(field, *values, op='any', **more):
    return {'field': field, 'op': op, 'values': list(values), **more}


def both(*conditions, match='all'):
    return {'match': match, 'conditions': list(conditions)}


CLINICS, RANK = place('service_ids', 'c1', 'c2'), place('category_ids', 'rank')
PLACES = {  # the scope of a line: where it is said to hold, and for whom
    'one clinic': (dict(service_ids=['c1']), 'Clinic 1', 'Everyone'),
    'clinics together': (dict(conditions=both(CLINICS)), 'Clinic 1, Clinic 2', 'Everyone'),
    'each clinic': (dict(conditions=both({**CLINICS, 'count': 'each'})), 'each of 2 clinics', 'Everyone'),
    'all clinics but one': (dict(conditions=both(place('service_ids', 'c1', op='none'))), 'not Clinic 1', 'Everyone'),
    'a group inside': (dict(conditions=both(RANK, both(CLINICS))), 'Clinic 1, Clinic 2', 'Resident'),
    'one place or another': (dict(conditions=both(place('service_ids', 'c1'), place('location_ids', 'site'), match='any')), 'in part', 'Everyone'),
    'an "or" inside': (dict(conditions=both(RANK, both(place('service_ids', 'c1'), place('location_ids', 'site'), match='any'))), 'in part', 'Resident'),
    'the same field twice': (dict(conditions=both(CLINICS, place('service_ids', 'c2', 'c3'))), 'in part · Clinic 1, Clinic 2', 'Everyone'),
    'each of two sites': (dict(conditions=both(place('location_ids', 'site', 'other', count='each'))), 'in part', 'Everyone'),
    'a tag': (dict(conditions=both(place('service_ids', 'tag'))), '#Outreach', 'Everyone'),
    'each clinic of a tag': (dict(conditions=both(place('service_ids', 'tag', 'c1', count='each'))), 'in part', 'Everyone'),
    'not a tag': (dict(conditions=both(place('service_ids', 'tag', op='none'))), 'not #Outreach', 'Everyone'),
    'one date': (dict(conditions=both({'field': 'date', 'op': 'is', 'value': '2027-03-08'})), 'on set dates', 'Everyone'),
    'a date set': (dict(conditions=both(place('date_set_ids', 'holidays'))), 'on set dates', 'Everyone'),
    'not a date set': (dict(conditions=both(place('date_set_ids', 'holidays', op='none'))), 'in part', 'Everyone'),
    'their usual sessions': (dict(conditions=both(place('usual_assignee_ids', 'me'))), 'in part', 'Everyone'),
}


@pytest.mark.parametrize('shape', PLACES)
def test_a_line_that_counts_only_some_duties_never_reads_as_all_of_them(client_modules, shape):
    scope, where, who = PLACES[shape]
    [alone] = topics(client_modules, [row(4, **scope)])
    assert alone['holds'] == [['≤ 4', where, who]]
    [beside] = topics(client_modules, [row(4, **scope), row(5, line=1, person_ids=['me'])])
    assert beside['holds'] == [['≤ 4', where, who], ['≤ 5', 'In all', 'Own line']]


def test_a_person_or_a_place_is_in_part_and_its_whole_is_told(client_modules):
    mixed = row(4, conditions=both(RANK, place('service_ids', 'c1'), match='any'))
    [[text, where, whole]] = run(client_modules, "m.dayTopics(i,'me',name)[0].holds.map(s=>[s.text,s.where,s.whole])", [mixed])
    assert (text, where) == ('≤ 4', 'in part') and 'Resident' in whole and 'Clinic 1' in whole and ' or ' in whole


def test_two_lines_that_are_in_part_for_different_reasons_stay_two(client_modules):
    lines = [row(4, line=n, conditions=both(place('service_ids', clinic), place('location_ids', 'site'), match='any')) for n, clinic in enumerate(('c1', 'c2'))]
    [week] = topics(client_modules, lines)
    assert week['holds'] == [['≤ 4', 'in part', 'Everyone']] * 2


def test_no_rule_draws_nothing(client_modules):
    assert topics(client_modules, []) == []


def test_a_finding_marks_its_line_or_what_it_can_be_about(client_modules):
    rows = [row(4, category_ids=['rank']), row(5, 'replaced', line=1), row(3, line=2, weekdays=[0]), row(20, kind='min_rest')]
    marks = run(client_modules, "[{ruleId:'max_duties',lineId:'max_duties-1'},{ruleId:'max_duties',line:1,side:'max'},{ruleId:'max_duties',side:'max'},{ruleId:'max_duties',side:'min'},{ruleId:'min_rest',side:'min'},undefined]"
                                ".map(x=>m.markedLines(i,x).map(l=>l.line_id))", rows)
    # A named line is marked although another, stricter one holds.
    assert marks == [['max_duties-1'], ['max_duties-1'], ['max_duties-0', 'max_duties-2'], [], ['min_rest-0'], []]


def need(kind, clinic, least=None, most=None, groups=(), impossible=False):
    return {'assignment_type_id': kind, 'service_ids': [clinic], 'location_id': 'site', 'min': least, 'max': most, 'impossible': impossible, 'lines': [],
            'groups': [{'who': [{'field': 'category_ids', 'op': 'any', 'values': [rank]}], 'min': amount, 'max': None} for rank, amount in groups]}


def test_clinics_that_need_the_same_share_a_row_and_a_rank_stands_in_its_cell(client_modules):
    both = [('rank', 2), ('other', 2)]
    rows = [*(need('early', f'c{n}', 1, 2) for n in (1, 2, 10)), *(need('late', f'c{n}', 1, 1) for n in (1, 2, 10)), need('early', 'c3', 3, 2, impossible=True),
            need('late', 'c3', 1, 1), need('early', 'c4', 2, 3, both), need('late', 'c4', 1, 4, [('rank', 1)]), need('night', 'c5', 1)]
    table = run(client_modules, '(t=>({types:t.types,rows:t.rows.map(r=>[r.clinics,r.cells.map(c=>c&&m.needText(c,name))]),others:t.others.map(c=>m.needText(c,name))}))(m.dayNeeds(i,name))', rows)
    assert table == {'types': ['early', 'late'], 'others': ['≥ 1'], 'rows': [
        [['Clinic 1', 'Clinic 2', 'Clinic 10'], ['1–2', '1']], [['Clinic 3'], ['3, at most 2', '1']],
        [['Clinic 4'], ['2 Resident + 2 Consultant, at most 3', '1–4 · 1 Resident']]]}


def test_ranks_that_together_need_more_than_the_session_holds_say_when_it_can_be_met(client_modules):
    two = [('rank', 2), ('other', 2)]
    cells = [need('early', 'c1', 2, 2, two), need('early', 'c1', 2, 3, two), need('early', 'c1', 2, 4, two), need('early', 'c1', 1, None, two),
             need('early', 'c1', 2, 1, two, impossible=True), need('early', 'c1', 1, 2, [('rank', 1), ('other', 1), ('me', 1)])]
    assert run(client_modules, 'i.map(m.needBoth)', cells) == [
        'only if 2 count for both', 'only if 1 counts for both', '', '', '', 'only if some count for several']


def test_the_strictest_number_stands_large_and_no_other_is_lost(client_modules):
    """What limits most, each side of it, and what counts everything; a number of another place holds too and is not called covered."""
    least = {**row(1, line=8), 'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': 1, 'window_alignment': 'calendar_week'}}
    rows = [row(3, weekdays=[0, 1, 2, 3, 4], line=1), *(row(4, line=n, service_ids=[f'c{n}']) for n in (2, 3)), row(5, person_ids=['me'], line=4), row(6, category_ids=['rank'], line=5), least,
            row(20, kind='min_rest'), row(11, kind='min_rest', category_ids=['rank'], line=1), row(4, kind='max_consecutive_days')]
    got = run(client_modules, "m.dayTopics(i,'me',name).map(t=>[t.most.map(s=>s.text),t.holds.length,t.idle.length])", rows)
    assert got == [[['≥ 1', '≤ 3', '≤ 5'], 5, 0], [['≥ 20 h'], 2, 0], [['≤ 4'], 1, 0]]


def drawn(client_modules, rows, marked='undefined'):
    """The first row as it is drawn: what is seen at rest, each press with its state, and what is seen after pressing it."""
    return node(DOM_GLOBALS + f"""
N.prototype.addEventListener=function(type,act){{((this.on??={{}})[type]??=[]).push(act);}};N.prototype.click=function(){{for(const act of this.on?.click||[])act();}};
await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});const m=await import({json.dumps((client_modules / 'person_day.js').as_uri())});
const names={json.dumps(NAMES)},view=m.personDayView({{lines:{json.dumps(rows)},sessions:[]}},{{person:'me',name:(k,id)=>names[id]||id,open:()=>{{}},marked:{marked}}});
const all=n=>[n,...[...(n.childNodes||[])].flatMap(all)],has=(n,c)=>String(n.className||n.getAttribute?.('class')||'').split(' ').includes(c),topic=all(view).find(n=>has(n,'pd-topic'));
const presses=all(topic).filter(n=>has(n,'pd-opens')),number=n=>all(n).find(x=>['B','S'].includes(String(x.tagName).toUpperCase())).textContent;
const seen=()=>[all(topic).filter(n=>has(n,'pd-num')&&!n.hidden).map(number),all(topic).filter(n=>has(n,'pd-small')&&!n.hidden).flatMap(n=>all(n).filter(x=>has(x,'pd-old')).map(number)),presses.map(b=>b.getAttribute('aria-expanded'))];
const out={{presses:presses.map(b=>b.textContent.trim()),rest:seen()}};
presses.forEach((b,i)=>{{b.click();out['press'+i]=seen();b.click();}});out.again=seen();console.log(JSON.stringify(out));process.exit(0);
""")


def test_what_holds_beside_the_large_numbers_and_what_is_not_used_each_open_with_a_press(client_modules):
    rows = [row(3, weekdays=[0, 1, 2, 3, 4], line=1), row(4, location_id='site', line=2), row(5, person_ids=['me'], line=3),
            row(6, 'replaced', line=4), {**row(5, 'no_effect', service_ids=['c1'], line=5), 'behind': ['max_duties-2']}]
    large, every, unused = ['≤ 3', '≤ 5'], ['≤ 3', '≤ 4', '≤ 5'], ['≤ 6', '≤ 5']
    # Somebody who only works at the site may do 4, not 5: the press says so.
    assert drawn(client_modules, rows) == {'presses': ['+1 also hold, from ≤ 4', '2 not used'], 'rest': [large, [], ['false', 'false']],
                                           'press0': [every, [], ['true', 'false']], 'press1': [large, unused, ['false', 'true']], 'again': [large, [], ['false', 'false']]}


def test_what_a_finding_is_about_is_never_behind_a_press(client_modules):
    rows = [row(3, weekdays=[0], line=1), row(4, location_id='site', line=2), row(5, line=3), row(6, 'replaced', line=4)]
    held = drawn(client_modules, rows, "{ruleId:'max_duties',lineId:'max_duties-2'}")
    assert (held['presses'], held['rest']) == (['1 not used'], [['≤ 3', '≤ 4', '≤ 5'], [], ['false']])
    old = drawn(client_modules, rows, "{ruleId:'max_duties',lineId:'max_duties-4'}")
    assert (old['presses'], old['rest']) == (['+1 also hold, from ≤ 4', '1 not used'], [['≤ 3', '≤ 5'], ['≤ 6'], ['false', 'true']])


def test_the_press_says_only_what_is_stricter_than_a_large_number(client_modules):
    least = [{**row(0, line=n, **scope), 'rule': {'kind': 'block_quota', 'metric': 'duties', 'comparison': 'minimum', 'amount': amount, 'window_alignment': 'calendar_week'}}
             for n, amount, scope in ((1, 3, {'weekdays': [0]}), (2, 2, {'service_ids': ['c1']}), (3, 1, {}))]
    assert drawn(client_modules, least)['presses'] == ['+1 also hold, up to ≥ 2']
    assert drawn(client_modules, [row(4), row(6, service_ids=['c1'], line=1)])['presses'] == ['+1 also hold']


def test_what_the_open_rule_limits_comes_first_and_the_sessions_can_be_left_out(client_modules):
    rows = [row(3), row(20, kind='min_rest'), row(6, kind='max_consecutive_days')]
    sessions = [{'assignment_type_id': 'late', 'service_ids': ['c1'], 'location_id': 'site', 'min': 1, 'max': 2, 'groups': [], 'impossible': False,
                 'lines': [{'policy_id': 'p', 'line_id': 'l', 'side': 'min', 'value': 1, 'who': []}]}]
    assert node(DOM_GLOBALS + f"""
await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});const m=await import({json.dumps((client_modules / 'person_day.js').as_uri())});
const names={json.dumps(NAMES)},all=n=>[n,...[...(n.childNodes||[])].flatMap(all)],has=(n,c)=>String(n.className||n.getAttribute?.('class')||'').split(' ').includes(c);
const seen=more=>{{const view=m.personDayView({{lines:{json.dumps(rows)},sessions:{json.dumps(sessions)}}},{{person:'me',name:(k,id)=>names[id]||id,open:()=>{{}},...more}});
  return [all(view).filter(n=>has(n,'pd-topic')).map(t=>all(t).find(n=>String(n.tagName).toUpperCase()==='H3').textContent),all(view).some(n=>has(n,'pd-sessions'))];}};
console.log(JSON.stringify([seen({{}}),seen({{first:'min_rest',noSessions:true}})]));process.exit(0);
""") == [[['This week · duties', 'Rest', 'Days in a row'], True], [['Rest', 'This week · duties', 'Days in a row'], False]]


def test_a_line_that_holds_with_any_of_its_numbers_holds_for_the_marks_of_the_open_rule(client_modules):
    assert node(DOM_GLOBALS + f"""
await import({json.dumps((client_modules / 'rule_catalogue.js').as_uri())});const {{faresOf}}=await import({json.dumps((client_modules / 'wb_rules_check.js').as_uri())});
const lines=[['a','replaced'],['a','holds'],['b','no_effect'],['b','replaced'],['c','replaced'],[null,'holds']].map(([line_id,state])=>({{line_id,state}}));
console.log(JSON.stringify([...faresOf(lines)]));process.exit(0);
""") == [['a', 'wins'], ['b', 'covered'], ['c', 'replaced']]

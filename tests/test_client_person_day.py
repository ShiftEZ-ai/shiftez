"""How the client groups the server's answer for one person and one day (person_day.ts), from the real compiled client in Node."""
import json
import subprocess

from .test_client_app_fragments import node
from .test_client_bidi import DOM_GLOBALS

NAMES = {'me': 'Synthetic Person', 'rank': 'Resident', 'other': 'Consultant', 'early': 'Early', 'late': 'Late', 'night': 'Night', 'site': 'Main site',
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

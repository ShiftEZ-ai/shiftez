"""Issue 4639: the table under a rota check (check_issues.ts) reaches every issue, must fix first, in one order however
the check lists them, and its file holds each one once. Real compiled client modules in Node with a small fake DOM."""
import csv
import io
import json
import subprocess

import pytest

from tests.test_client_form_answers import FORM_DOM

SETUP = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const m=await import(MODULE);
const h={person:id=>'Person '+id,rule:id=>({rest:'Rest between duties',hours:'Weekly hours'})[id],code:f=>'Kind '+f.code,zone:()=>'UTC'};
const day=n=>new Date(Date.UTC(2026,9,1+n%28,8)).toISOString();
// `n` advisory issues, then one must fix: the last row the server lists.
const check=(n,strength)=>[...Array.from({length:n},(_,i)=>({code:'WEEKLY_HOURS',severity:'warning',message:'Advice '+i,rule_id:'hours',
  person_id:'p'+i%50,start:day(i),end:day(i),detail:strength?{rule_strength:strength(i)}:{}})),
  {code:'REST',severity:'error',message:'The must fix',rule_id:'rest',person_id:'p1',start:day(27),end:day(27),detail:{}}];
const rows=root=>root.querySelectorAll('tr').slice(1).map(r=>r.querySelectorAll('td').map(c=>c.textContent));
const press=(root,name)=>root.querySelectorAll('button').find(b=>b.getAttribute('aria-label')===name||b.textContent===name);
const status=root=>root.querySelector('.dt-pager')?.querySelector('.muted')?.textContent||'';
const walk=root=>{const pages=[];for(;;){pages.push({rows:rows(root),status:status(root)});const next=press(root,'Next page');if(!next||next.disabled)return pages;next.click();}};
const out={};
"""


def run(client_modules, body):
    script = SETUP.replace('MODULE', json.dumps((client_modules / 'check_issues.js').as_uri())) + body \
        + "\nprocess.stdout.write(JSON.stringify({...out,failures}),()=>process.exit(0));"
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    result = json.loads(done.stdout.strip().splitlines()[-1])
    assert result.pop('failures') == []
    return result


def read(text):
    assert text.startswith('\ufeff')
    lines = list(csv.reader(io.StringIO(text[1:])))
    blank = lines.index([])
    return dict(lines[:blank]), [dict(zip(lines[blank + 1], line, strict=True)) for line in lines[blank + 2:]]


@pytest.mark.parametrize('total', [199, 200, 201, 912])
def test_every_issue_is_reached_once_and_exported_once_with_the_must_fix_first(client_modules, total):
    out = run(client_modules, f"""
const v=m.checkIssues(check({total - 1}),h);out.pages=walk(v.root);
out.csv=m.checkCsv(m.orderedFindings(check({total - 1})),h,{{rota:'Synthetic rota',revision:12,fingerprint:'abc',checkedAt:'2026-10-01T09:30:00Z'}},null);""")
    pages = out['pages']
    assert [len(p['rows']) for p in pages[:-1]] == [40] * (len(pages) - 1)  # only one page is ever drawn
    assert pages[0]['status'] == f'1–40 of {total}' and pages[-1]['status'].endswith(f'–{total} of {total}')
    seen = [row[1] for p in pages for row in p['rows']]
    assert seen[0].startswith('The must fix') and pages[0]['rows'][0][0] == 'Must fix'
    assert len(seen) == len(set(seen)) == total
    if total == 912:
        assert pages[5]['status'] == '201–240 of 912'
    head, rows = read(out['csv'])
    assert head == {'Rota': 'Synthetic rota', 'Rota revision': '12', 'Checked': '1 Oct 2026 09:30', 'Check': 'abc',
                    'Issues': str(total), 'Must fix': '1', 'Could improve': str(total - 1), 'Filter on screen': 'None'}
    # The file has the order of the pages, each issue once.
    assert [r['Issue'] for r in rows] == seen and [r['No.'] for r in rows] == [str(i + 1) for i in range(total)]


def test_the_order_is_strength_then_day_and_never_the_order_the_server_happened_to_send(client_modules):
    out = run(client_modules, """
const xs=check(60,i=>['low','medium','high','critical'][i%4]);
const words=list=>m.orderedFindings(list).map(f=>f.message);
out.same=JSON.stringify(words(xs))===JSON.stringify(words([...xs].reverse()));
const given=xs.map(f=>f.message);words(xs);out.kept=JSON.stringify(given)===JSON.stringify(xs.map(f=>f.message));
out.strengths=m.orderedFindings(xs).map(f=>f.severity==='error'?'must':f.detail.rule_strength);
out.days=m.orderedFindings(xs).filter(f=>f.detail.rule_strength==='high').map(f=>f.start);
// Two issues alike but for their numbers still have one order.
const twin=n=>({code:'A',severity:'warning',message:'Same',start:day(1),detail:{actual:n}});
out.twins=[[twin(1),twin(2)],[twin(2),twin(1)]].map(l=>m.orderedFindings(l).map(f=>f.detail.actual));""")
    assert out['same'] is True and out['kept'] is True  # and the check itself is left as it was
    assert out['strengths'] == ['must'] + ['critical'] * 15 + ['high'] * 15 + ['medium'] * 15 + ['low'] * 15
    assert out['days'] == sorted(out['days'])
    assert out['twins'][0] == out['twins'][1]


def test_filters_narrow_the_pages_but_never_the_totals_or_the_file(client_modules):
    out = run(client_modules, """
const files=[];globalThis.URL.createObjectURL=b=>{files.push(b);return 'blob:x';};globalThis.URL.revokeObjectURL=()=>{};
const v=m.checkIssues(check(200),h,{rota:'Synthetic rota',revision:3});document.body.append(v.root,v.exportButton);
out.levels=v.root.querySelectorAll('button').filter(b=>b.getAttribute('role')==='radio').map(b=>b.textContent);
out.kinds=v.root.querySelector('select').querySelectorAll('option').map(o=>o.textContent);
press(v.root,'Next page').click();press(v.root,'Must fix 1').click();
out.must=rows(v.root).map(r=>r[1]);out.pager=status(v.root);
out.after=v.root.querySelectorAll('button').filter(b=>b.getAttribute('role')==='radio').map(b=>b.textContent);
v.exportButton.click();await settle();out.csv='\\uFEFF'+await files[0].text();""")
    assert out['levels'] == out['after'] == ['All 201', 'Must fix 1', 'Could improve 200']
    assert out['kinds'] == ['All kinds · 2', 'Rest between duties · 1', 'Weekly hours · 200']
    assert out['must'] == ['The must fix'] and out['pager'] == ''
    head, rows = read(out['csv'])
    assert head['Issues'] == '201' and head['Rota revision'] == '3' and head['Filter on screen'] == 'Must fix · 1 of 201'
    assert len(rows) == len({r['Issue'] for r in rows}) == 201
    assert [r['Issue'] for r in rows if r['On screen'] == 'Yes'] == ['The must fix']


def test_two_thousand_issues_draw_one_page_and_paging_keeps_the_keyboard_on_its_button(client_modules):
    out = run(client_modules, """
const v=m.checkIssues(check(1999),h);document.body.append(v.root);
out.drawn=rows(v.root).length;const next=press(v.root,'Next page');next.focus();next.click();
const at=()=>document.activeElement.getAttribute('aria-label');
out.next=at();out.status=status(v.root);press(v.root,'Previous page').click();out.first=at();
const few=m.checkIssues(check(5),h).root;
// Issues that name no rule are of their code's kind, however many messages there are.
const bare=m.checkIssues(check(300).map(f=>({...f,rule_id:undefined})),h).root;
out.bare=bare.querySelector('select').querySelectorAll('option').map(o=>o.textContent);
out.few={rows:rows(few).length,filters:few.querySelectorAll('select').length,pager:status(few)};""")
    assert out['drawn'] == 40 and out['status'] == '41–80 of 2000'
    assert out['next'] == 'Next page'
    assert out['first'] == 'Next page'  # Previous is off on the first page, so the keyboard goes to the other one
    assert out['bare'] == ['All kinds · 2', 'Kind REST · 1', 'Kind WEEKLY_HOURS · 300']
    assert out['few'] == {'rows': 6, 'filters': 0, 'pager': ''}  # a short check is only its table


def test_a_long_issue_list_opens_the_rest_in_place_when_nothing_else_holds_it(client_modules):
    script = SETUP.replace('MODULE', json.dumps((client_modules / 'check_issues.js').as_uri())) + (
        f"const im=await import({json.dumps((client_modules / 'issue_marker.js').as_uri())});" + """
const xs=Array.from({length:70},(_,i)=>({severity:'error',words:'Issue '+i}));
const n=im.issueList(xs,{limit:60});document.body.append(n);out.before=n.querySelectorAll('li').length;
press(n,'Show all 70').click();out.after=n.querySelectorAll('li').length;
const l=im.allRows(xs.map(x=>()=>{const li=document.createElement('li');li.textContent=x.words;return li;}),20,'x');document.body.append(l);
out.first=l.querySelectorAll('li').length;press(l,'Show all 70').click();out.all=l.querySelectorAll('li').map(x=>x.textContent);
console.log(JSON.stringify(out));process.exit(0);""")
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out['before'] == 60 and out['after'] == 70
    assert out['first'] == 21 and out['all'] == [f'Issue {i}' for i in range(70)]


def test_everyone_who_cannot_work_a_session_can_be_shown(client_modules):
    """The list opens on 60 with their reasons; Show all adds the rest in place and puts the keyboard on a person."""
    out = run(client_modules, f"const w=await import({json.dumps((client_modules / 'planner_week.js').as_uri())});" + """
const list=document.createElement('div'),search=document.createElement('input');document.body.append(search,list);
const candidates=Array.from({length:75},(_,i)=>({person_id:'p'+i,display_name:'Person '+i,status:'blocked',override_allowed:false,
  findings:[{kind:'NOT ELIGIBLE',code:'NOT_ELIGIBLE',message:'Not eligible for this clinic'}]}));
w.candidateList({result:{candidates},list,search,code:id=>id,replace:false,assign(){}});
const names=()=>list.querySelectorAll('li').map(li=>li.querySelector('strong').textContent);
out.first=names().length;press(list,'Show all 75').click();out.all=names();out.more=!!press(list,'Show all 75');
out.focus=document.activeElement.querySelector('strong')?.textContent;""")
    assert out['first'] == 60 and out['all'] == [f'Person {i}' for i in range(75)]
    assert out['more'] is False and out['focus'] == 'Person 60'

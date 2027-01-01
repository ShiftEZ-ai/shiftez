"""Issue 4639: the table under a rota check (check_issues.ts) reaches every issue, must fix first, in one order however
the check lists them, and its file holds each one once. Real compiled client modules in Node with a small fake DOM."""
import csv
import io
import json
import subprocess
from pathlib import Path

import pytest

from tests.test_client_form_answers import FORM_DOM

SETUP = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
globalThis.Element??=N;const m=await import(MODULE);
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
    api = json.dumps((client_modules / 'api.js').as_uri())
    out = run(client_modules, f"const api=await import({api});" + """
document.cookie='rota_csrf=original';
globalThis.fetch=async()=>new Response('{}',{headers:{'X-Session-Id':'bound'}});
await api.request('/api/me');
const files=[];globalThis.URL.createObjectURL=b=>{files.push(b);return 'blob:x';};globalThis.URL.revokeObjectURL=()=>{};
const actions=[];
globalThis.fetch=async(path,options)=>{
  actions.push({path,key:options.headers.get('X-Export-Idempotency-Key'),body:JSON.parse(options.body),files:files.length});
  if(actions.length===4)return new Response('<html>Sign in</html>',{headers:{'Content-Type':'text/html'}});
  return new Response(null,{status:actions.length===3?429:204});};
const v=m.checkIssues(check(200),h,{workspaceId:'ws',rota:'Synthetic rota',revision:3});document.body.append(v.root,v.exportButton);
out.levels=v.root.querySelectorAll('button').filter(b=>b.getAttribute('role')==='radio').map(b=>b.textContent);
out.kinds=v.root.querySelector('select').querySelectorAll('option').map(o=>o.textContent);
press(v.root,'Next page').click();press(v.root,'Must fix 1').click();
out.must=rows(v.root).map(r=>r[1]);out.pager=status(v.root);
out.after=v.root.querySelectorAll('button').filter(b=>b.getAttribute('role')==='radio').map(b=>b.textContent);
for(let i=0;i<4;i++){
  v.exportButton.click();
  while(v.exportButton.disabled)await new Promise(r=>setImmediate(r));
}
out.actions=actions;out.files=files.length;
out.csv='\\uFEFF'+await files[0].text();""")
    first, second, refused, login = out['actions']
    assert [step['files'] for step in out['actions']] == [0, 1, 2, 2] and out['files'] == 2
    assert first['key'] and len({step['key'] for step in out['actions']}) == 4
    assert first['path'] == '/api/exports/record'
    assert first['body'] == second['body'] == refused['body'] == login['body']
    assert len(first['body']['view_hash']) == 64
    assert first['body'] == {'collection': 'rota_check', 'workspace_id': 'ws', 'format': 'csv', 'row_count': 201,
                             'truncated': False, 'view_hash': first['body']['view_hash']}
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
im.setIssueNav({go(){},fixList(){},canFix:()=>false});
const xs=Array.from({length:70},(_,i)=>({severity:'error',words:'Issue '+i}));
const n=im.issueList(xs,{limit:60});document.body.append(n);out.before=n.querySelectorAll('li').length;
press(n,'Show all 70').click();out.after=n.querySelectorAll('li').length;
out.at=document.activeElement.textContent;
const links=im.issueList(xs.map((x,i)=>({...x,where:'Day '+i,shift:'s'+i})),{limit:60});document.body.append(links);press(links,'Show all 70').click();out.control=[document.activeElement.tagName,document.activeElement.textContent];
const l=im.allRows(xs.map(x=>()=>{const li=document.createElement('li');li.textContent=x.words;return li;}),20,'x');document.body.append(l);
out.first=l.querySelectorAll('li').length;press(l,'Show all 70').click();out.all=l.querySelectorAll('li').map(x=>x.textContent);
console.log(JSON.stringify(out));process.exit(0);""")
    done = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out['before'] == 60 and out['after'] == 70
    assert out['at'] == 'Issue 60'  # the keyboard is on the first row that was not there, or on its button
    assert out['control'][0] == 'BUTTON' and out['control'][1].startswith('Issue 60')
    assert out['first'] == 21 and out['all'] == [f'Issue {i}' for i in range(70)]


def test_issue_hover_card_offers_in_place_expansion():
    text = (Path(__file__).resolve().parents[1] / 'apps/web/src/issue_marker.ts').read_text(encoding='utf-8')
    assert 'issueList(xs,{limit:ISSUE_LIST_LIMIT,interactive:false,expand:true})' in text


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


@pytest.mark.parametrize('total', [0, 1, 39, 40, 41])
def test_a_short_check_has_pages_and_filters_only_when_it_needs_them(client_modules, total):
    out = run(client_modules, f"""
const xs={total}?check({total}-1):[],v=m.checkIssues(xs,h),s=m.checkSection({{error_count:{min(total, 1)},warning_count:{max(total - 1, 0)},findings:xs}},h);
out.filters=v.root.querySelectorAll('select').length;out.pages=walk(v.root);
out.csv=m.checkCsv(m.orderedFindings(xs),h,{{}},null);
out.said=s.textContent;out.export=!!press(s,'Export');""")
    seen = [row[1] for p in out['pages'] for row in p['rows'] if len(row) == 4]
    assert len(seen) == len(set(seen)) == total and (not total or seen[0] == 'The must fix')
    assert [p['status'] for p in out['pages']] == (['1–40 of 41', '41–41 of 41'] if total == 41 else [''])
    assert out['filters'] == (1 if total == 41 else 0)
    head, rows = read(out['csv'])
    assert head['Issues'] == str(total) and [r['Issue'] for r in rows] == seen
    assert ('No scheduling issues found.' in out['said']) is (total == 0) and out['export'] is (total > 0)


def test_a_check_older_than_the_rota_says_so_and_offers_a_new_one(client_modules, h):
    """The server's own fingerprints: a finished check is current until the rota changes, then it says so."""
    w = h.shift(h.workspace('Synthetic checked rota'), people=[])['workspace']
    job = h.command('coordinator', 'job.create', {'workspace_id': w['id'], 'kind': 'validation'}, revision=w['revision'])['job']
    h.process_jobs()
    read_job = lambda: h.get('coordinator', '/api/jobs/' + job['id'])['job']  # noqa: E731
    fingerprint = lambda: h.get('coordinator', '/api/workspaces/' + w['id'])['current_fingerprint']  # noqa: E731
    current = (read_job(), fingerprint())
    assert current[0]['status'] == 'succeeded' and current[0]['result']['findings']
    h.shift(h.detail(w)['workspace'], '2026-10-06T08:00:00+02:00', '2026-10-06T12:00:00+02:00', people=[])
    changed = (read_job(), fingerprint())
    given = [{'job': {k: j.get(k) for k in ('kind', 'status', 'input_fingerprint', 'currency')}, 'now': f} for j, f in (current, changed, (current[0], None))]
    out = run(client_modules, f"const given={json.dumps(given)},result={json.dumps(current[0]['result'])};let asked=0;" + """
out.ages=given.map(g=>m.checkAge(g.job,g.now));
const at=(age,again)=>{const n=m.checkSection(result,h,{rota:'Synthetic rota',age},again);return {text:n.textContent,button:press(n,'Check again')};};
const old=at(out.ages[1],()=>{asked++;}),now=at(out.ages[0],()=>{asked++;}),reader=at(out.ages[1]);
old.button.click();out.asked=asked;out.now=[now.text.includes('Changed since'),!!now.button];out.old=old.text.includes('Changed since this check.');
out.reader=[reader.text.includes('Changed since this check.'),!!reader.button];
out.csv=m.checkCsv(m.orderedFindings(result.findings),h,{rota:'Synthetic rota',age:out.ages[1]},null);""")
    assert out['ages'] == ['', 'Changed since this check.', 'This check could not be compared with the rota as it is now.']
    assert out['now'] == [False, False] and out['old'] is True and out['asked'] == 1
    assert out['reader'] == [True, False]  # someone who may not check is told, without a button that would refuse
    assert read(out['csv'])[0]['Note'] == 'Changed since this check.'

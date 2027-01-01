"""Fix list focus on the compiled Schedule, including repeated cells and work per redraw."""
import json

from .test_client_app_fragments import cut, node
from .test_print_paper_layout_defects import PRINT_DOM


def test_cause_sessions_in_the_visible_week(client_modules):
    app = (client_modules / 'app.js').read_text(encoding='utf-8')
    panel = cut(app, r'\n(const sessionsOf = .*?\nfunction ringCause\(.*?\n\})\n')
    bar = cut(app, r'\n(let causeFocus = .*?\nfunction drawCauseFocus\(.*?\n\})\n')
    keys = cut(app, r"\n(document\.addEventListener\('keydown', e => \{\n.{0,220}?\n    if \(causeFocus.*?\n\}\);)\n")
    dom = json.dumps((client_modules / 'dom.js').as_uri())
    assert node(PRINT_DOM + f"const {{el,icon,iconButton,button,sessionToken,sessionTokens}}=await import({dom});" + r"""
import assert from 'node:assert/strict';
const main=el('main',{id:'main'}),planner=el('section',{class:'planner-main'}),outside=el('div',{'data-session':'s84'});
document.body.append(main,outside);main.append(planner);
document.getElementById=id=>id==='main'?main:null;
const queries=[],all=main.querySelectorAll.bind(main);
main.querySelectorAll=q=>{if(q.includes('data-session'))queries.push(q);return all(q);};
for(const method of ['querySelector','querySelectorAll']){
  const original=document[method];
  document[method]=q=>q.startsWith('#main ')?main[method](q.slice(6)):original(q);
}
const scans=(...expected)=>assert.deepEqual(queries.splice(0),expected);
const bulk='[data-session]',single=id=>'[data-session~="'+id+'"]',scrolls=[];
const scrollPlannerTo=(n,how)=>{if(n)scrolls.push([n.id,how]);};
const cell=(id,ids)=>{const n=el('div',{'data-session':ids});n.id=id;planner.append(n);return n;};
function rings(solid,near=[]){
  const marked=cls=>document.body.querySelectorAll('.'+cls).map(n=>n.id);
  assert.deepEqual(marked('cause-ring'),solid);assert.deepEqual(marked('cause-near'),near);
}
const ids=Array.from({length:112},(_,i)=>'s'+i),week=ids.slice(84).reverse();
const cause={id:'c',level:'must',sentence:'Gaps',shift_ids:ids.slice(0,85),action:{scope:{shift_ids:ids.slice(84)}}};
const list={causes:[cause]},fixFocus={rota:'w',cause:'c'},hasCheck=()=>true,outOfDate=()=>waiting;
const data={workspace:{id:'w',validation:{scope:'command_changes'}},
  shifts:ids.map((id,i)=>({id,start:String(i).padStart(3,'0')})).reverse()};
const scheduleCache={drafts:new Map([['w',data]])},schedSubPage=()=>false,view='schedule',schedView='week';
let workspaceId='w',draftNone=false,planDay,waiting=new Set(),key,allowed=false;
const permits=()=>allowed,CAPABILITY={COORDINATOR:'coordinator'},actionLabel=()=>'Assign',toCalendar=s=>{planDay=s.start;};
const navigate=()=>{},closeDialogs=()=>{},routeHash=()=>'#schedule';
document.addEventListener=(name,fn)=>{if(name==='keydown')key=k=>fn({key:k,preventDefault(){}});};
""" + panel + bar + keys + r"""
for(const id of week)cell(id,id);
for(let i=0;i<84;i++)cell('other'+i,'other'+i);
function focus(id,...expected){
  const at=focusedCause(list,data);assert.equal(at.cause,cause);assert.equal(at.shift?.id,id);scans(...expected);return at;
}
const at=focus('s84',single('s0'),bulk);
ringCause(at,true);rings(['s84'],week.slice(0,-1));scans(bulk);
waiting=new Set(['s84']);focus('s85',single('s0'),bulk);
waiting=new Set(week);focus('s0',single('s0'),bulk);
waiting=new Set(ids.slice(1));focus('s0',single('s0'));
waiting=new Set(ids);focus('s84',single('s0'),bulk);
fixFocus.shift='s111';focus('s111');delete fixFocus.shift;
assert.equal(focusedCause(list,{...data,shifts:[]}).shift,null);scans();
cell('first','s0');focus('s0',single('s0'));
planner.replaceChildren();
cell('shared','s85\ts84 s84');cell('copy','s84');cell('other','s840');cell('space','s85\u00a0s86');
ringCause(at,true);rings(['shared','copy'],['shared']);scans(bulk);
assert.deepEqual(scrolls,['s84','shared'].map(id=>[id,{block:'nearest',inline:'nearest'}]));
ringCause(null);rings([]);scans();
const odd={shift_ids:['x\0y','x\ufffdy','a b','','9:"\\]']};
cell('replacement','x\ufffdy');cell('raw','x\0y');cell('empty','');cell('escaped','off\f9:"\\]');cell('two','a b');
ringCause({cause:odd,shift:{id:'x\0y'}});rings(['replacement'],['replacement','escaped']);scans(bulk);
ringCause({cause:{shift_ids:[]},shift:null});rings([]);scans();
const one={...cause,id:'one',shift_ids:['s84'],action:null};
ringCause({cause:one,shift:at.shift});rings(['shared','copy']);scans(single('s84'));
ringCause(null);rings([]);scans();
let reads=0;
const counted={...cause,get shift_ids(){reads++;return cause.shift_ids;}};
focusCause('w',[counted,{shift_ids:[]},one],0);
assert.equal(planDay,'000');assert.equal(reads,2);
drawCauseFocus(main);scans(bulk);rings(['shared','copy']);
const title=()=>planner.firstChild;
assert.equal(title().getAttribute('role'),'region');assert.equal(title().getAttribute('aria-label'),'Cause in focus');
assert.equal(title().querySelector('.pos').textContent,'1 of 2');assert.equal(title().querySelectorAll('button').length,3);
ringCause(null);rings(['shared','copy']);
allowed=true;drawCauseFocus(main);scans(bulk);assert.equal(title().querySelectorAll('button').length,4);
assert.equal(main.querySelectorAll('.cause-bar').length,1);
key('j');assert.equal(planDay,'084');drawCauseFocus(main);scans(single('s84'));rings(['shared','copy']);
key('k');assert.equal(planDay,'000');key('Escape');rings([]);scans();
assert.equal(main.querySelector('.cause-bar'),null);assert.equal(main.classList.contains('cause-focus'),false);
console.log(true);
""") is True

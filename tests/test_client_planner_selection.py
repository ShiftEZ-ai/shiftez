"""Planner selection rings on the compiled client, with deterministic DOM traversal counts."""

import json

from .test_client_app_fragments import cut, node
from .test_print_paper_layout_defects import PRINT_DOM


def test_selection_marks_all_visible_sessions_in_one_pass(client_modules):
    rules = (client_modules / 'planner_rules.js').read_text(encoding='utf-8')
    selection = cut(rules, r'\n(const keyOfTarget = .*?\nfunction markSelection\(\) \{.*?\n\})\n')
    target = cut(rules, r'\n(const targetOf = .*?return t; \};)\n')
    helpers = f"const {{sessionToken,sessionTokens}}=await import({json.dumps((client_modules / 'dom.js').as_uri())});"
    assert node(PRINT_DOM + helpers + selection + target + r"""
import assert from 'node:assert/strict';
const main=new N('main'),parsed=new WeakMap(),dataNow={workspace:{id:'w'}};
const session=shift=>({kind:'session',shift}),person={kind:'person',person:'p'},day={kind:'day',day:'d'};
let pinned,queries=[];
const find=main.querySelectorAll.bind(main);
main.querySelectorAll=q=>{queries.push(q);return find(q);};
function add(id,role,ids,pin){
  const n=new N(role?'div':'button');n.id=id;main.append(n);
  if(role)n.setAttribute('role',role);
  if(ids!==null)n.dataset.session=ids;
  if(pin){n.dataset.rkPin='1';n.dataset.rk=JSON.stringify(pin);}
  return n;
}
function check(sel,rings,aria,sessionQuery,workspace='w'){
  pinned=sel&&{target:sel[0]||{kind:'rota'},sel:sel.length===1?undefined:sel,workspace};
  queries=[];markSelection();
  assert.deepEqual(main.all().filter(n=>n.classList.contains('rk-selected')).map(n=>n.id),rings);
  assert.deepEqual(main.all().filter(n=>n.hasAttribute('aria-selected')).map(n=>[n.id,n.getAttribute('aria-selected')]),
    [...aria.map(id=>[id,'true']),['button','false']]);
  const expected=['.rk-selected'];
  if(sel?.length&&workspace==='w'&&sel[0].kind!=='rota')expected.push('[data-rk-pin]');
  if(sessionQuery)expected.push(sessionQuery);
  assert.equal(queries.length,expected.length);
  assert.deepEqual(queries,expected);
}
const many=Array.from({length:168},(_,i)=>session('s'+i));
add('week','gridcell','s0 s1');
add('person','rowheader',null,person);
add('day','columnheader',null,day);
add('row','row','s167');
add('chip',null,'s1');
add('duplicate',null,'s1').disabled=true;
add('button',null,'s3 s167').setAttribute('aria-selected','false');
add('prefix',null,'s1670');
add('other','gridcell','off',{...person,day:'d'});
check(many,['week','row','chip','duplicate','button'],['week','row'],'[data-session]');
check([session('s0'),session('s1')],['week','chip','duplicate'],['week'],'[data-session]');
check([session('s1')],['week','chip','duplicate'],['week'],'[data-session~="s1"]');
check([session('s1'),session('s1')],['week','chip','duplicate'],['week'],'[data-session~="s1"]');
check(null,[],[]);
check([person,day],['person','day'],['person','day']);
check([],[],[]);
main.replaceChildren();
add('both','gridcell','off s1 s1',day);
add('person','rowheader',null,person);
add('day','columnheader',null,day);
add('row','row','x\ufffdy');
add('button',null,'s1').setAttribute('aria-selected','false');
for(const sep of [' ','\t','\n','\r','\f'])add('sep'+sep,null,'off'+sep+'s1'+sep+'off');
add('escaped',null,'9:"\\]');
add('nbsp',null,'s1\u00a0off');
add('vertical',null,'off\vs1');
add('nul',null,'x\0y');
add('space',null,'a b');
add('assignment',null,'s2');
add('empty',null,'');
add('drop',null,null).dataset.dropSessions='s1';
const mixed=[person,day,{kind:'assignment',shift:'s2'},...['s1','s1','9:"\\]','x\0y','a b',''].map(session)];
check(mixed,['both','person','day','row','button','sep ','sep\t','sep\n','sep\r','sep\f','escaped'],
  ['both','person','day','row'],'[data-session]');
check(mixed,[],[],null,'other');
console.log(true);
""") is True

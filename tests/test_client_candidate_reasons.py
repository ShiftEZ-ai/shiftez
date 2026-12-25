"""#4645: whoever may break a rule reads every reason first, and no warning is dropped without a word."""
from tests.test_client_read_recovery import run as run_dom

SETUP = r"""
const pw=await mod('planner_week.js'),findings=await mod('findings.js');
const rule=(code,message,severity='error',rule_id=code)=>({kind:'RULE',code,message,severity,rule_id});
const leave={kind:'UNAVAILABLE',code:'UNAVAILABLE',message:'On leave',severity:'error'};
const person=(id,status,list,extra={})=>({person_id:id,display_name:'Person '+id,status,findings:list,week_hours:8,rota_hours:8,...extra});
const show=(candidates,more={})=>{
  const list=document.createElement('div'),search=document.createElement('input');main.append(list);
  pw.candidateList({result:{candidates},list,search,code:id=>id,replace:false,assign:()=>{},...more});
  return {list,search};
};
const buttons=(root,name)=>root.querySelectorAll('button').filter(b=>(b.getAttribute('aria-label')||b.textContent).startsWith(name));
"""


def test_every_reason_is_in_words_before_break_rule_and_assign(client_modules):
    run_dom(client_modules, SETUP + r"""
const {list}=show([person('A','blocked',[leave,rule('X_ONE','First limit'),rule('X_TWO','Second limit'),rule('X_ADVICE','Some advice','warning')],{override_allowed:true})]);
const row=list.querySelector('.wk-blocked').querySelectorAll('li')[0];
// Said once, by the group's heading.
assert.equal(row.querySelector('.wk-blocked-cause'),null);
assert.equal(list.querySelector('.wk-blocked-cause').textContent,'Recorded leave or unavailability at this time.');
const also=row.querySelector('.wk-blocked-also');
assert.deepEqual(also.querySelectorAll('small').map(n=>n.textContent),['Also: First limit','Also: Second limit','Warning: Some advice']);
assert.equal(row.querySelector('[data-tip]'),null);
// The button is described by the first reason (the group's heading) and by all the others.
const go=buttons(row,'Break rule and assign')[0],ids=go.getAttribute('aria-describedby').split(' ');
assert.deepEqual(ids,[list.querySelector('.wk-blocked-why').getAttribute('id'),also.getAttribute('id')]);
go.click();
assert.equal(row.querySelector('form').querySelector('input').getAttribute('aria-describedby'),ids.join(' '));
""")


def test_who_may_break_rules_reads_all_that_block_and_opens_the_other_advice(client_modules):
    run_dom(client_modules, SETUP + r"""
const block=Array.from({length:20},(_,i)=>rule('B_'+i,'Limit '+i)),advice=Array.from({length:20},(_,i)=>rule('A_'+i,'Advice '+i,'warning'));
const {list}=show([person('A','blocked',[...block,...advice],{override_allowed:true})]),row=list.querySelector('.wk-blocked').querySelectorAll('li')[0];
const words=row.querySelector('.wk-blocked-also').querySelectorAll('small').map(n=>n.textContent);
assert.deepEqual(words,[...block.slice(1).map(b=>'Also: '+b.message),'Warning: Advice 0','Warning: Advice 1']);
assert.equal(row.querySelector('.pill-more').getAttribute('aria-label'),'18 more reasons for Person A: show all 40');
""")


def test_the_same_words_of_several_rules_are_said_once_with_how_often(client_modules):
    run_dom(client_modules, SETUP + r"""
const twice=[rule('X_ONE','Too many hours.','error','r1'),rule('X_ONE','Too many hours.','error','r2')];
const {list}=show([person('A','blocked',twice,{override_allowed:true})]);
assert.deepEqual(list.querySelector('.wk-blocked-also').querySelectorAll('small').map(n=>n.textContent),['Too many hours · 2 times']);
""")


def test_where_no_rule_can_be_broken_the_other_reasons_open_from_a_button(client_modules):
    run_dom(client_modules, SETUP + r"""
const {list}=show([person('A','blocked',[rule('X_ONE','First limit'),rule('X_TWO','Second limit')],{override_allowed:false})]);
const row=list.querySelector('.wk-blocked').querySelectorAll('li')[0];
assert.equal(buttons(row,'Break rule and assign').length,0);
assert.equal(row.querySelector('.wk-blocked-also'),null);
assert.equal(row.querySelector('.pill-more').getAttribute('aria-label'),'1 more reason for Person A: show all 2');
""")


def test_one_reason_given_by_several_rules_is_said_and_never_plus_none(client_modules):
    run_dom(client_modules, SETUP + r"""
const twice=[rule('X_ONE','Too many hours.','error','r1'),rule('X_ONE','Too many hours.','error','r2')];
const drawn=(findings,more={})=>show([person('A','blocked',findings,{override_allowed:false,...more})]).list.querySelector('.wk-blocked').querySelectorAll('li')[0];
const one=drawn(twice);
assert.equal(one.querySelector('.pill-more'),null);
assert.deepEqual(one.querySelector('.wk-blocked-also').querySelectorAll('small').map(n=>n.textContent),['Too many hours · 2 times']);
assert.equal(buttons(one,'Break rule and assign').length,0);
// Another reason, sent or only counted, is still counted.
assert.equal(drawn([...twice,rule('X_TWO','Second limit')]).querySelector('.pill-more').textContent,'+1 more');
assert.equal(drawn(twice,{findings_total:3}).querySelector('.pill-more').textContent,'+1 more');
""")


def test_no_warning_is_dropped(client_modules):
    run_dom(client_modules, SETUP + r"""
const advice=n=>Array.from({length:n},(_,i)=>rule('X_'+i,'Advice '+i,'warning'));
const three=show([person('A','warn',advice(3))]).list.querySelector('.wk-why');
for(const i of [0,1,2])assert.ok(three.textContent.includes('Advice '+i),three.textContent);
assert.equal(three.querySelector('.pill-more'),null);
const five=show([person('B','warn',advice(5))]).list.querySelector('.wk-why');
assert.equal(five.querySelector('.pill-more').getAttribute('aria-label'),'3 more warnings for Person B: show all 5');
assert.equal(five.querySelector('.pill-more').textContent,'+3 more');
// The Fix list says one short reason, and that there are more.
const brief=show([person('C','warn',advice(2),{reason_short:'Short words'})],{brief:true}).list;
assert.equal(brief.querySelector('.wk-reason').textContent,'Short words');
assert.equal(brief.querySelector('.pill-more').getAttribute('aria-label'),'1 more warning for Person C: show all 2');
""")


def test_only_the_count_is_said_and_after_a_pause(client_modules):
    run_dom(client_modules, SETUP + r"""
const said=()=>document.querySelector('#sr-live-polite')?.textContent||'';
const {list,search}=show([person('A','ok',[]),person('B','warn',[rule('X','Advice','warning')]),person('C','blocked',[leave])]);
assert.equal(list.getAttribute('aria-live'),null);
assert.equal(said(),'');
await tick(400);await tick(30);
assert.equal(said(),'1 can work this session, 1 with a warning, 1 not available');
for(const q of ['Person','Person A']){search.value=q;search.dispatchEvent(new Event('input',{bubbles:true}));}
assert.equal([...timers.values()].filter(t=>t.ms===400).length,1);
await tick(400);await tick(30);
assert.equal(said(),'1 can work this session');
""")


def test_the_number_of_warnings_left_out_is_the_true_one(client_modules):
    run_dom(client_modules, SETUP + r"""
const advice=n=>Array.from({length:n},(_,i)=>rule('X_'+i,'Advice '+i,'warning'));
const name=c=>show([c]).list.querySelector('.pill-more').getAttribute('aria-label');
assert.equal(name(person('A','warn',advice(40))),'38 more warnings for Person A: show all 40');
// More than the server sends: the true number, how many can be read here, and where the others are.
const cut=person('B','warn',advice(100),{findings_total:140});
assert.equal(name(cut),'138 more warnings for Person B: show 100 of 140');
assert.equal(findings.cutWords(findings.reasonsCut(cut)),'40 more, not listed here. The rota’s check lists them once this is saved.');
// The same for who may break a rule: what blocks in words, then how much advice is not listed.
const {list}=show([person('C','blocked',[rule('X_ONE','First limit'),...advice(1)],{override_allowed:true,findings_total:42})]);
assert.deepEqual(list.querySelector('.wk-blocked-also').querySelectorAll('small').map(n=>n.textContent),['Warning: Advice 0']);
assert.equal(list.querySelector('.wk-blocked').querySelector('.pill-more').getAttribute('aria-label'),'40 more reasons for Person C: show 2 of 42');
""")


WHY = SETUP + r"""
const why=await mod('planner_why.js');let rows=[];const asked=[],opened=[];
globalThis.fetch=async()=>json({source_fingerprint:'f',sessions:[{shift_id:'s1',rows,score_status:'complete',runner_up:null}]});
ctx.catalogues.people=[];globalThis.requestAnimationFrame=run=>{run();return 1;};
const names={r1:'Weekly nights',r2:'Duties per week',r3:'Rest between duties'};
const shift={id:'s1',start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z',type_snapshot:{name:'Clinic'},participants:[]};let turn=0;
const open=async(list,{editable=true,allowed=['r1','r2','r3']}={})=>{rows=list;const w={id:'w1',revision:++turn};
  const tab=why.whyTab(ctx,{workspace:w,shifts:[shift]},shift,[shift],{},{editable:()=>editable,code:()=>'',assign:async()=>{},remove:async()=>{},redraw(){},open(){},
    rules:{policy:id=>names[id]&&{id,name:names[id]},open:id=>opened.push(id),allowOnce:(rule,who)=>{if(!allowed.includes(rule))return null;
      const b=document.createElement('button');b.textContent='Allow once…';b.addEventListener('click',()=>asked.push([rule,who]));return b;}}});
  main.replaceChildren(tab);await until(()=>tab.querySelector('.why-row'));return tab.querySelector('.why-row');};
const three=[rule('X_ONE','Above the maximum nights','error','r1'),rule('X_TWO','Above the maximum duties','error','r2'),rule('X_THREE','Too little rest','error','r3')];
const before=(row,a,b)=>{const all=row.querySelectorAll('*');return all.indexOf(a)<all.indexOf(b);};
"""


def test_why_says_every_reason_before_an_exception_and_what_each_admits(client_modules):
    run_dom(client_modules, WHY + r"""
const row=await open([person('A','blocked',three,{group:'rule'})]);
const lines=row.querySelector('.why-stops').childNodes;
assert.deepEqual(lines.map(n=>n.querySelector('.why-text').textContent),['Above the maximum nights · Weekly nights','Above the maximum duties · Duties per week','Too little rest · Rest between duties']);
assert.match(row.textContent,/3 rules stop them\. Each exception admits one of them\./);
const acts=buttons(row,'Allow once');
assert.deepEqual(acts.map(b=>b.getAttribute('aria-label')),['Weekly nights','Duties per week','Rest between duties'].map(n=>`Allow once… ${n}: Person A`));
const said=row.querySelectorAll('.why-text')[0];for(const a of acts)assert.ok(before(row,said,a));
lines.forEach((line,i)=>assert.ok(before(row,line.querySelector('.why-text'),acts[i])));
acts[1].click();assert.deepEqual(asked,[['r2','A']]);
""")


def test_why_says_when_an_exception_is_not_enough(client_modules):
    run_dom(client_modules, WHY + r"""
let row=await open([person('A','blocked',three,{group:'rule'})],{allowed:['r1']});
assert.match(row.textContent,/3 reasons stop them, and 2 take no exception: an exception for the others is not enough\./);
assert.equal(buttons(row,'Allow once').length,1);assert.equal(row.querySelectorAll('.why-none').length,2);
row=await open([person('A','blocked',three,{group:'rule'})],{allowed:[]});
assert.match(row.textContent,/3 reasons stop them\. No exception allowed\./);assert.equal(buttons(row,'Allow once').length,0);
// Who only reads gets every reason too, and no action.
row=await open([person('A','blocked',[leave,three[0]],{group:'unavailable'})],{editable:false});
assert.match(row.textContent,/2 reasons stop them\./);assert.match(row.textContent,/Above the maximum nights/);
// Several lines of one rule are one line here: one exception admits that rule.
row=await open([person('A','blocked',[three[0],{...three[0],message:'Above the nights in a row'}],{group:'rule'})]);
assert.equal(row.querySelector('.why-stops'),null);assert.match(row.textContent,/Above the maximum nights · Above the nights in a row · Weekly nights/);
""")


def test_why_says_a_single_reason_before_its_action_and_every_warning(client_modules):
    run_dom(client_modules, WHY + r"""
let row=await open([person('A','blocked',[three[0]],{group:'rule'})]);
assert.ok(before(row,row.querySelector('.why-text'),buttons(row,'Allow once')[0]));
assert.equal(buttons(row,'Allow once')[0].getAttribute('aria-label'),'Allow once… Person A');
row=await open([person('B','warn',['One','Two','Three','Four'].map((m,i)=>rule('W'+i,m,'warning')),{group:'free'})]);
assert.match(row.textContent,/! One! Two\+2 more/);assert.ok(before(row,row.querySelector('.why-warns'),buttons(row,'Assign')[0]));
""")

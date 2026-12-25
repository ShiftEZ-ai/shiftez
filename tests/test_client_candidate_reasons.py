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


def test_the_same_words_of_several_rules_are_said_once_with_how_often(client_modules):
    run_dom(client_modules, SETUP + r"""
const twice=[rule('X_ONE','Too many hours.','error','r1'),rule('X_ONE','Too many hours.','error','r2')];
const {list}=show([person('A','blocked',twice,{override_allowed:true})]);
assert.deepEqual(list.querySelector('.wk-blocked-also').querySelectorAll('small').map(n=>n.textContent),['Too many hours · 2 times']);
// Advice past the server's limit is counted, never dropped without a word.
assert.deepEqual(findings.reasonLines(person('B','warn',[rule('X_ONE','One','warning')],{findings_total:4})).map(r=>r.text),['One','3 more not listed']);
""")


def test_where_no_rule_can_be_broken_the_other_reasons_open_from_a_button(client_modules):
    run_dom(client_modules, SETUP + r"""
const {list}=show([person('A','blocked',[rule('X_ONE','First limit'),rule('X_TWO','Second limit')],{override_allowed:false})]);
const row=list.querySelector('.wk-blocked').querySelectorAll('li')[0];
assert.equal(buttons(row,'Break rule and assign').length,0);
assert.equal(row.querySelector('.wk-blocked-also'),null);
assert.equal(row.querySelector('.pill-more').getAttribute('aria-label'),'1 more reason for Person A: show all 2');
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

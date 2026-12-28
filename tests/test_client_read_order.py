"""Which of the planner's reads goes first while a session editor is open (compiled client in Node, controlled replies):
the supervisor check does not wait for the people list, and the rule reads wait for that check, never for longer."""
import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, SUPERVISION

EDITOR = SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js'),{closeDock}=await mod('side_panel.js'),order=await mod('planner_read_order.js');
const serve=globalThis.fetch,listing=hold(),checks=[];
let listed=false;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&!listed){await listing.promise;listed=true;}
  if(path.endsWith('supervisor-options')){
    const q=JSON.parse(opts.body),reply=hold();options.push(q);checks.push({q,reply});return reply.promise;}
  return serve(path,opts);
};
const allowed=()=>order.plannerRulesAllowed('w1');
const open=async(...participants)=>{const shift=session('duty',participants);
  shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();return document.querySelectorAll('form').at(-1);};
const pair=()=>[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2'),seat('s3')];
"""

# The planner's rule reads as mountRules asks for them: a rule to highlight needs the map at once. Answers never come:
# only the request counts here.
RULES = r"""
globalThis.MutationObserver=class{observe(){}disconnect(){}};globalThis.requestAnimationFrame=()=>0;
const order=await mod('planner_read_order.js'),rules=await mod('planner_rules.js'),asked=[];
globalThis.fetch=path=>{asked.push(path);return new Promise(()=>{});};
const maps=()=>asked.filter(p=>p.endsWith('/rule-map')).length;
const rota=revision=>({workspace:{id:'w1',revision,status:'draft'},shifts:[],current_fingerprint:'f'+revision});
let currentCol;
const mount=async data=>{const host=document.createElement('div');currentCol=document.createElement('div');main.append(host,currentCol);
  rules.mountRules(ctx,data,host,currentCol,{refresh:async()=>{}});await settle();};
const form=document.createElement('form');main.append(form);
const close=order.beginPlannerSessionEditor(form,'w1'),check={};
"""


def test_the_newest_check_of_an_editor_holds_the_rules_until_it_ends(client_modules):
    run(client_modules, r"""
const m=await mod('planner_read_order.js'),told=[];m.onPlannerReadOrderChange(id=>told.push(id));
const form={isConnected:true},first={},second={},allowed=()=>m.plannerRulesAllowed('w1');
// A form nobody named as an editor (Move) holds nothing.
m.holdPlannerRules(form,first);assert.ok(allowed());
let close=m.beginPlannerSessionEditor(form,'w1');assert.ok(allowed(),'an open editor that checks nobody');
m.holdPlannerRules(form,first);assert.equal(allowed(),false);assert.ok(m.plannerRulesAllowed('w2'));
// An edit starts a new check: the stopped one ends late and lets nothing go.
m.holdPlannerRules(form,second);m.settlePlannerRules(form,first);assert.equal(allowed(),false);assert.deepEqual(told,[]);
m.settlePlannerRules(form,second);assert.ok(allowed());assert.deepEqual(told,['w1']);
m.holdPlannerRules(form,first);close();assert.ok(allowed());assert.deepEqual(told,['w1','w1']);
m.settlePlannerRules(form,first);close();assert.deepEqual(told,['w1','w1']);
// A form that went without closing.
close=m.beginPlannerSessionEditor(form,'w1');m.holdPlannerRules(form,first);form.isConnected=false;assert.ok(allowed());
""")


def test_the_supervisor_check_starts_before_the_people_list_and_is_asked_once(client_modules):
    run(client_modules, EDITOR + r"""
const form=await open(...pair());
assert.match(form.textContent,/Loading people/);
assert.deepEqual(options.map(q=>q.trainee_person_id),['p1']);assert.equal(allowed(),false);
checks[0].reply.send(json(answer(checks[0].q)));await settle();
assert.match(form.textContent,/Loading people/);assert.ok(allowed());
listing.send();await settle();
assert.doesNotMatch(form.textContent,/Loading people/);
assert.equal(options.length,1,'the list changed nothing that was asked');
assert.equal(named(form,'Named supervisor').value,'s1');assert.ok(allowed());
""")


def test_editing_a_managed_session_replaces_its_rule_hold_atomically(client_modules):
    run(client_modules, EDITOR + r"""
const order2=await mod('planner_read_order.js'),rules=await mod('planner_rules.js');
const changes=[];order2.onPlannerReadOrderChange(id=>changes.push(order2.plannerRulesAllowed(id)));
const form=await open(...pair());assert.equal(allowed(),false);
const asked=[];const previousFetch=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{if(path.endsWith('/rule-map')){asked.push(path);return new Promise(()=>{});}return previousFetch(path,opts);};
globalThis.MutationObserver=class{observe(){}disconnect(){}};globalThis.requestAnimationFrame=()=>0;
const host=document.createElement('div'),mainCol=document.createElement('div');main.append(host,mainCol);
const rota=({workspace:{id:'w1',revision:4,status:'draft'},shifts:[],current_fingerprint:'f4'});
rules.highlightRule('r1');rules.mountRules(ctx,rota,host,mainCol,{refresh:async()=>{}});await settle();
assert.equal(asked.length,0,'the current check keeps the rule map held');
const end=named(form,'Session end');end.value='2026-10-04T13:00';end.dispatchEvent(new Event('input',{bubbles:true}));end.dispatchEvent(new Event('change',{bubbles:true}));form.dispatchEvent(new Event('credentials-changed'));await settle();
assert.equal(options.length,2,'the edited session starts a replacement supervisor check');
assert.deepEqual(changes,[],'replacing the check never releases the rules transiently');
assert.equal(asked.length,0,'the replacement check keeps the rule map held');
""")


@pytest.mark.parametrize('end', ['fails', 'closed'])
def test_a_check_that_brings_no_answer_lets_the_rules_go(client_modules, end):
    run(client_modules, EDITOR + f"const end={end!r};" + r"""
const form=await open(...pair());assert.equal(allowed(),false);
if(end==='fails')checks[0].reply.send(fail());else closeDock();
await settle();assert.ok(allowed());assert.equal(form.isConnected,end==='fails');
""")


@pytest.mark.parametrize('who', ['staff', 'nobody', 'no rules'])
def test_an_editor_that_checks_nobody_never_holds_the_rules(client_modules, who):
    run(client_modules, EDITOR + f"const who={who!r};" + r"""
if(who==='no rules')ctx.catalogues.assignment_types[0].definition={};
await open(...(who==='nobody'?[]:who==='staff'?[seat('s1'),seat('s2')]:pair()));
assert.deepEqual(options,[]);assert.ok(allowed());
""")


@pytest.mark.parametrize('end', ['settled', 'closed'])
def test_the_rule_map_is_asked_once_after_the_check_and_for_the_rota_shown_then(client_modules, end):
    run(client_modules, RULES + f"const end={end!r};" + r"""
order.holdPlannerRules(form,check);
rules.highlightRule('r1');await mount(rota(4));await mount(rota(5));assert.equal(maps(),0);
if(end==='settled')order.settlePlannerRules(form,check);else close();
await settle();assert.equal(maps(),1);
""")


def test_explicit_rules_focus_bypasses_the_editor_hold(client_modules):
    run(client_modules, RULES + r"""
order.holdPlannerRules(form,check);await mount(rota(4));assert.equal(maps(),0);
rules.openRotaRules('rules');await settle();
assert.equal(maps(),1);assert.equal(asked.filter(p=>p.includes('/rules-explained')).length,0);
""")

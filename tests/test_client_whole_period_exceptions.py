"""Resolve issues asks for an exception, or a relaxed limit, for all the days a finding is about: its week, month or run,
never its first day alone, which would change nothing (#5401). Real compiled client modules in Node."""
import json

import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE

RULES = r"""
const buttonText=(node,label)=>node.querySelectorAll('button').find(b=>b.textContent.trim()===label);
const cap=(id,definition)=>({id,name:'Synthetic '+id,status:'active',kind:'catalogue',starts_on:'2020-01-01',definition:{exception_allowed:true,severity:'mandatory',...definition}});
const lined=(...numbers)=>({rule:{kind:'catalogue',id:'workload_limit',catalogue_version:2,on:true,settings:{},lines:numbers.map((n,i)=>({id:'line-'+i,numbers:n,settings:{max_duties:{window:'week'}}}))}});
const policies=[cap('lines',lined({max:{value:2,level:'mandatory'}})),cap('quota',{rule:{kind:'block_quota',metric:'duties',comparison:'maximum',amount:2,starts_on:'2026-09-01',ends_on:'2026-12-01'}}),
  cap('barred',lined({max:{value:2,level:'mandatory'}},{apply:{value:1,level:'mandatory'}}))];
ctx.catalogues.policies=policies;
"""


def test_the_days_of_a_finding(client_modules):
    """The rota's own days: a week ends at a midnight, which begins the first day after it."""
    run(client_modules, r"""
const {findingDays}=await mod('findings.js'),zone='Africa/Johannesburg',days=(f,s)=>Object.values(findingDays(f,zone,s)||{});
const week={start:'2026-10-03T22:00:00Z',end:'2026-10-10T22:00:00Z'},night={start:'2026-10-05T18:00:00Z',end:'2026-10-06T06:00:00Z'};
assert.deepEqual(days(week),['2026-10-04','2026-10-11']);
assert.deepEqual(days(week,night),['2026-10-04','2026-10-11']);
assert.deepEqual(days({...night,window:{start:'2026-10-01T10:00:00Z',end:'2026-10-08T10:00:00Z'}}),['2026-10-01','2026-10-09']);
assert.deepEqual(days({},night),['2026-10-05','2026-10-07']);
assert.deepEqual(days({start:'2026-10-05T18:00:00Z'},night),['2026-10-05','2026-10-06']);
assert.deepEqual(days({},{...night,end:'2026-10-05T22:00:00Z'}),['2026-10-05','2026-10-06']);
assert.deepEqual(days({}),[]);
""")


@pytest.mark.parametrize('dated', [True, False], ids=['on a session', 'without a session'])
def test_resolve_issues_asks_for_the_whole_week(client_modules, dated):
    run(client_modules, f"const dated={json.dumps(dated)};" + MOVE + ACCOUNT + RULES + r"""
const {issuesPage}=await mod('issues.js');
const week={start:'2026-10-04T00:00:00Z',end:'2026-10-11T00:00:00Z'};
workspace.validation={fingerprint:'current',findings:[{severity:'error',code:'MAX_DUTIES',message:'Synthetic limit',person_id:'p1',rule_id:'lines',
  ...(dated?{shift_id:'from'}:{}),...week,detail:{actual:4,maximum:2,line:0,slot:'max'}}]};
const asked=[],relaxed=[],serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('/relax')){relaxed.push([path,JSON.parse(opts.body)]);return fail(409);}
  return path.startsWith('/api/workspaces/w1')?json({workspace,shifts,current_fingerprint:'current'}):serve(path,opts);};
await issuesPage(main,'w1',{zone:()=>'UTC',editable:()=>true,rows:k=>k==='policies'?policies:[],find:(k,id)=>k==='policies'?policies.find(p=>p.id===id):undefined,
  source:id=>policies.find(p=>p.id===id),name:()=>'Synthetic staff',openRule:()=>undefined,context:()=>ctx,exceptions:items=>asked.push(...items)});
await settle();
buttonText(main,'Exception…').click();await settle();
assert.deepEqual(asked,[{policy_id:'lines',person_id:'p1',day:'2026-10-04',until:'2026-10-11'}]);
const dots=main.querySelectorAll('button').find(b=>b.getAttribute('aria-label')?.startsWith('Actions for'));
if(!dated){
  dots.click();await settle();
  body.querySelectorAll('button').find(b=>b.textContent.includes('Relax for')).click();await settle();
  assert.deepEqual(relaxed.map(([path,q])=>[path,q.starts_on,q.ends_on,q.person_id,q.binding_line_id]),
    [['/api/policies/lines/relax','2026-10-04','2026-10-11','p1','line-0']]);
}
""")


def test_the_request_names_those_days_and_leaves_out_only_what_the_server_refuses(client_modules):
    """A limit with lines can have an exception unless one of its lines is a safety limit, as the server judges it."""
    run(client_modules, MOVE + ACCOUNT + RULES + r"""
const {exceptionForm}=await mod('forms.js');
const item=(policy_id,more={})=>({policy_id,person_id:'p1',day:'2026-10-04',until:'2026-10-11',...more});
exceptionForm(ctx,{items:[item('lines'),item('quota'),item('barred')]});await settle();
let form=document.querySelector('dialog').querySelector('form');
assert.match(form.textContent,/1 left out/);
form.querySelector('textarea').value='Synthetic reason';form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
await issued.promise;await settle();
assert.deepEqual(writes[0].payload.items,[
  {policy_id:'lines',person_id:'p1',starts_on:'2026-10-04',ends_on:'2026-10-11'},
  {policy_id:'quota',person_id:'p1',starts_on:'2026-09-01',ends_on:'2026-12-01'}]);
""")


def test_the_single_request_starts_with_the_same_days(client_modules):
    run(client_modules, MOVE + ACCOUNT + RULES + r"""
const {exceptionForm}=await mod('forms.js');
const shown=async prefill=>{exceptionForm(ctx,{policy_id:'lines',person_id:'p1',...prefill});await settle();
  const all=document.querySelectorAll('dialog'),form=all[all.length-1].querySelector('form');
  const at=name=>picker.dateValue(form.querySelectorAll('input').find(n=>n.getAttribute('name')===name));
  return [at('Exception starts'),at('Exception ends (included)')];};
assert.deepEqual(await shown({day:'2026-10-04',until:'2026-10-11'}),['2026-10-04','2026-10-11']);
assert.deepEqual(await shown({day:'2026-10-04'}),['2026-10-04','2026-10-05']);
assert.deepEqual(await shown({policy_id:'quota',day:'2026-10-04',until:'2026-10-11'}),['2026-09-01','2026-12-01']);
""")

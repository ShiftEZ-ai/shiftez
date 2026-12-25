"""Replacing a person of a draft session in the page: what the list says before a press, and the one command it sends.

The real planner_week module on the fake DOM. The server's half is in tests/test_replace_person_admission.py."""
import pytest

from tests.test_client_read_recovery import run

ROTA = r"""
const p=await mod('planner_week.js');
const at={start:'2026-10-05T06:00:00Z',end:'2026-10-05T10:00:00Z'};
const parts=[{start:at.start,end:'2026-10-05T07:30:00Z'},{start:'2026-10-05T08:30:00Z',end:at.end}];
const seat=(id,person_id,more={})=>({id,person_id,participation:'staff',supervisor_person_id:null,fixed:false,overtime:false,
  team_lead:false,segments:[],...at,...more});
const shift={id:'s1',assignment_type_id:'ty1',location_id:'loc1',service_ids:['sv1'],...at,attributes:{},cancelled:false,
  closed:false,locked:false,participants:[seat('a1','old',{overtime:true,segments:parts}),seat('a2','stays',{fixed:true,segments:parts})]};
const w={id:'w1',revision:4,status:'draft',validation:{findings:[]}};
const slot={...at,participation:'staff',overtime:true,segments:parts};
"""


def test_the_list_says_what_each_person_needs_before_anything_is_pressed(client_modules):
    run(client_modules, ROTA + r"""
const finding=(code,severity,message)=>({kind:'RULE',code,severity,message});
const list=document.createElement('div'),search=document.createElement('input'),asked=[];
main.append(list);
const people=[
  {person_id:'warned',display_name:'Dr Warned',status:'warn',override_allowed:true,findings:[finding('MAX_DUTIES','warning','A second duty this week.')]},
  {person_id:'leave',display_name:'Dr Leave',status:'blocked',override_allowed:true,findings:[finding('MAX_DUTIES','error','Over the weekly limit.')]},
  {person_id:'rest',display_name:'Dr Rest',status:'blocked',override_allowed:false,findings:[finding('MIN_REST','error','Less than the minimum rest.')]},
  {person_id:'silent',display_name:'Dr Silent',status:'blocked',findings:[finding('MIN_REST','error','Less than the minimum rest.')]},
  {person_id:'rank',display_name:'Dr Rank',status:'blocked',override_allowed:true,findings:[{...finding('RANK_NOT_ALLOWED','error','Rank not allowed.'),kind:'NOT ELIGIBLE'}]},
];
const draw=more=>p.candidateList({result:{replace_assignment_id:'a1',slot,candidates:people},list,search,code:id=>id,replace:true,
  assign:(c,reason)=>asked.push([c.person_id,reason]),...more});
draw();
const labels=()=>list.querySelectorAll('button').map(b=>b.getAttribute('aria-label')||b.textContent);
const press=label=>{const b=list.querySelectorAll('button').find(x=>x.getAttribute('aria-label')===label);assert.ok(b,label+' in '+labels());b.click();return b;};

// A warning is written beside the name, on a button that says so; the press saves at once, without a reason.
const card=list.querySelector('.wk-cand');
assert.match(card.textContent,/Dr Warned.*A second duty this week\./s);
press('Assign Dr Warned with a warning');
assert.deepEqual(asked,[['warned',undefined]]);
assert.equal(list.querySelector('form'),null);

// One person can be put in with a reason. Nobody else is offered it: a safety rule, no answer from the server, no rank.
assert.deepEqual(labels().filter(l=>/Break rule/.test(l)),['Break rule and assign Dr Leave']);
const row=name=>list.querySelectorAll('li').find(li=>li.textContent.includes(name));
for(const name of ['Dr Rest','Dr Silent','Dr Rank'])assert.equal(row(name).querySelectorAll('button').length,0,name);
assert.match(list.textContent,/Over the weekly limit\./);assert.match(list.textContent,/Less than the minimum rest\./);

// Its first press only asks for the reason; nothing is saved until there is one.
press('Break rule and assign Dr Leave');
const form=row('Dr Leave').querySelector('form'),reason=form.querySelector('input');
assert.ok(reason.required);assert.equal(reason.getAttribute('placeholder'),'Reason (required)');
assert.equal(asked.length,1);
form.reportValidity=()=>reason.value.trim().length>=3;
form.dispatchEvent(new Event('submit'));
assert.equal(asked.length,1,'no reason, no save');
reason.value='  Nobody else is free ';
form.dispatchEvent(new Event('submit'));
assert.deepEqual(asked.at(-1),['leave','Nobody else is free']);

// A published rota's change list takes no reason: the same people, and no such button at all.
draw({breakable:()=>false});
assert.deepEqual(labels().filter(l=>/Break rule/.test(l)),[]);
""")


def test_a_replacement_is_one_command_bound_to_the_list_it_was_chosen_from(client_modules):
    run(client_modules, ROTA + r"""
const sent=[];
globalThis.fetch=async(path,opts={})=>{
  if(String(path)!=='/api/commands')throw new Error('Unexpected fetch: '+path);
  sent.push(JSON.parse(opts.body));
  return json({workspace:{...w,revision:5},validation:{error_count:0,findings:[]},shifts:[],removed_shift_ids:[]});
};
const result={workspace_revision:4,shift_id:'s1',replace_assignment_id:'a1',assignment_stamp:'assign:list',source_fingerprint:'fp',slot};
const warned={person_id:'new',display_name:'Dr New',status:'warn',findings:[{kind:'RULE',code:'MAX_DUTIES',severity:'warning',message:'x'}]};
await p.assignCandidate(w,shift,warned,result);
await p.assignCandidate(w,shift,{...warned,status:'blocked',override_allowed:true},result,'Nobody else is free');
assert.equal(sent.length,2);
for(const command of sent){
  // Off and on together, bound to the revision and the check the list was drawn from.
  assert.deepEqual([command.kind,command.expected_revision,command.expected_fingerprint],['shift.update',4,'assign:list']);
  const people=command.payload.participants;
  assert.deepEqual(people.map(x=>x.person_id),['new','stays']);
  // The place keeps its hours, and whoever stays is sent back as they were.
  assert.deepEqual([people[0].segments,people[0].overtime,people[0].fixed],[parts,true,false]);
  assert.deepEqual([people[1].segments,people[1].fixed],[parts,true]);
}
assert.ok(!('override_reason' in sent[0].payload),'a warning sends no reason');
assert.equal(sent[1].payload.override_reason,'Nobody else is free');
""")


@pytest.mark.xfail(strict=True, reason='Only the first two warnings are written on the card (#4560)')
def test_every_warning_a_person_would_add_is_said_before_the_press(client_modules):
    """Written out or counted, as the people a rule keeps out have it ("2 more reasons"): never left out in silence."""
    run(client_modules, ROTA + r"""
const list=document.createElement('div'),search=document.createElement('input');main.append(list);
const words=['A second duty this week.','A third weekend in a row.','Fewer night duties than planned.','Above the usual hours.'];
const person=n=>({person_id:'p'+n,display_name:'Dr '+n,status:'warn',override_allowed:true,
  findings:words.slice(0,n).map((message,i)=>({kind:'RULE',code:'W'+i,severity:'warning',message}))});
for(const n of [1,2,3,4]){
  p.candidateList({result:{replace_assignment_id:'a1',slot,candidates:[person(n)]},list,search,code:id=>id,replace:true,assign:()=>{}});
  const said=list.querySelector('.wk-cand').textContent,left=words.slice(0,n).filter(x=>!said.includes(x)).length;
  assert.ok(!left||new RegExp(`\\b${left} more`).test(said),`${left} of ${n} warnings left out: ${said}`);
}
""")

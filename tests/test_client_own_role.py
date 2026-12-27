"""Another person on a session of a draft, in the page: the role is theirs by rank and skills, decided when it is saved, and
nothing of the person before is sent for them. A planner may choose otherwise. The server's half is in
tests/test_own_role_in_drafts.py. The real modules on the fake DOM."""
from tests.test_client_read_recovery import run
from tests.test_client_replace_person import ROTA
from tests.test_client_supervisor_options import SUPERVISION

FORM = SUPERVISION + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={extra_cover:EXTRA};
const shift=session('duty',[{...seat('p1','trainee'),overtime:true,fixed:true},seat('s1')]);
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(path.startsWith('/api/people-picker?'))return json({
    people:people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(path==='/api/planner/preview')return json(preview);
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));return json({workspace:{...workspace,revision:5},shifts:[],validation:{error_count:0}});}
  return json({});
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
const box=words=>form.querySelectorAll('input').find(i=>(i.getAttribute('aria-label')||'').startsWith(words)||i.parentElement?.textContent===words);
const person=named(form,'Participant'),role=named(form,'Participation role'),overtime=box('Overtime'),kept=box('Keep assigned');
const shown=()=>[role.value,overtime.checked,kept.checked];
const saved=async()=>{submit(form);await until(()=>writes.length);
  return writes[0].payload.participants.map(p=>[p.person_id,'participation' in p?p.participation:'by rank',p.overtime,p.fixed]);};
assert.deepEqual(shown(),['trainee',true,true]);
"""


def form(extra_cover, steps):
    return FORM.replace('EXTRA', 'true' if extra_cover else 'false') + steps


def test_another_person_in_the_form_starts_without_what_was_decided_for_the_one_before(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();
assert.deepEqual(shown(),['',false,false]);
assert.equal(role.selectedOptions[0].textContent,'By their rank and skills');
assert.deepEqual(await saved(),[['s2','by rank',false,false],['s1','staff',false,false]]);
"""))


def test_what_is_chosen_for_the_new_person_is_sent(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();
change(role,'staff');overtime.checked=true;overtime.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.deepEqual((await saved())[0],['s2','staff',true,false]);
"""))


def test_the_first_person_chosen_again_has_theirs_back(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();change(person,'p1');await settle();
assert.deepEqual(shown(),['trainee',true,true]);
assert.deepEqual((await saved())[0],['p1','trainee',true,true]);
"""))


def test_on_extra_cover_the_overtime_stays_with_the_place(client_modules):
    run(client_modules, form(True, r"""
change(person,'s2');await settle();
assert.deepEqual(shown(),['',true,false]);
assert.deepEqual((await saved())[0],['s2','by rank',true,false]);
"""))


def test_a_person_put_in_from_the_list_is_sent_without_a_role(client_modules):
    run(client_modules, ROTA + r"""
const sent=[];
globalThis.fetch=async(path,opts={})=>{
  if(String(path)!=='/api/commands')throw new Error('Unexpected fetch: '+path);
  sent.push(JSON.parse(opts.body).payload.participants);
  return json({workspace:{...w,revision:5},validation:{error_count:0,findings:[]},shifts:[],removed_shift_ids:[]});
};
const free={person_id:'new',display_name:'Dr New',status:'free',findings:[]};
const result={workspace_revision:4,shift_id:'s1',replace_assignment_id:'a1',assignment_stamp:'assign:list',source_fingerprint:'fp',slot:{...slot,overtime:false}};
await p.assignCandidate(w,shift,free,result);
// A trainee comes with the supervisor the list named, so their role is known and said.
const proposal={...at,person_id:'new',participation:'trainee',overtime:false,segments:[],fixed:false,team_lead:false,supervisor_person_id:'stays'};
await p.assignCandidate(w,shift,{...free,supervision:{choices:[],proposal}},result);
assert.deepEqual(sent.map(people=>['participation' in people[0],people[0].participation,people[0].overtime]),[[false,undefined,false],[true,'trainee',false]]);
assert.ok(sent.every(people=>people[1].participation==='staff'),'whoever stays is sent back as they were');
""")

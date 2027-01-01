"""Another person on a session of a draft, in the page: nothing that was decided for the person before is sent for them, unless
the planner chooses it. "Staff member" chooses no role: rank and skills say it. The server's half is in
tests/test_own_role_in_drafts.py. The real modules on the fake DOM."""
from tests.test_client_read_recovery import run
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
  return writes[0].payload.participants.map(p=>[p.person_id,p.participation,p.overtime,p.fixed]);};
assert.deepEqual(shown(),['trainee',true,true]);
"""


def form(extra_cover, steps):
    return FORM.replace('EXTRA', 'true' if extra_cover else 'false') + steps


def test_another_person_in_the_form_starts_without_what_was_decided_for_the_one_before(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();
assert.deepEqual(shown(),['staff',false,false]);
assert.deepEqual(await saved(),[['s2','staff',false,false],['s1','staff',false,false]]);
"""))


def test_what_is_chosen_for_the_new_person_is_sent(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();
change(role,'trainee');overtime.checked=true;overtime.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.deepEqual((await saved())[0],['s2','trainee',true,false]);
"""))


def test_the_first_person_chosen_again_has_theirs_back(client_modules):
    run(client_modules, form(False, r"""
change(person,'s2');await settle();change(person,'p1');await settle();
assert.deepEqual(shown(),['trainee',true,true]);
assert.deepEqual((await saved())[0],['p1','trainee',true,true]);
"""))


def test_what_is_chosen_before_the_person_is_for_whoever_comes(client_modules):
    run(client_modules, form(False, r"""
change(person,'');await settle();
assert.deepEqual(shown(),['staff',false,false]);
change(role,'trainee');overtime.checked=true;overtime.dispatchEvent(new Event('change',{bubbles:true}));
change(person,'s2');await settle();
assert.deepEqual(shown(),['trainee',true,false]);
change(person,'p1');await settle();
assert.deepEqual(shown(),['trainee',true,true]);
"""))


def test_on_extra_cover_the_overtime_stays_with_the_place(client_modules):
    run(client_modules, form(True, r"""
change(person,'s2');await settle();
assert.deepEqual(shown(),['staff',true,false]);
assert.deepEqual((await saved())[0],['s2','staff',true,false]);
"""))


FIND_STAFF = SUPERVISION + r"""
document.getElementById||=()=>null;  // what announce() asks the page for
const {staffingDialog}=await mod('staffing.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[{...seat('p1','trainee'),overtime:true},seat('s1')]),asked=[];
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(path.startsWith('/api/people-picker?'))return json({
    people:people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(path==='/api/planner/staffing-suggestions'){const q=JSON.parse(opts.body);asked.push(q);
    // As the server answers: the place as it was asked for, and whom the check named as supervisor.
    return json({slot:{...at,participation:'staff',overtime:false,segments:[],fixed:false,team_lead:false,supervisor_person_id:null,...q.slot},
      replace_assignment_id:q.replace_assignment_id||null,total:1,has_more:false,baseline_mandatory_findings:0,basis:'Synthetic.',
      candidates:[{person_id:'s2',display_name:'Synthetic s2',person_blockers:0,mandatory_findings_remaining:0,findings:[],findings_total:0,
        supervision:{choices:[],choice_required:false,proposal:{...at,person_id:'s2',supervisor_person_id:'s1'}}}]});}
  if(path==='/api/planner/preview')return json(preview);
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));return json({workspace:{...workspace,revision:5},shifts:[],validation:{error_count:0}});}
  return json({});
};
staffingDialog(ctx,{workspace,shifts:[shift]},shift);await settle();
const dialog=document.querySelectorAll('.dock-panel').at(-1),press=words=>document.body.querySelectorAll('button').find(b=>b.textContent.trim()===words).click();
if(REPLACE)change(named(dialog,'Staffing action'),'seat-p1');else change(named(dialog,'Proposed participation role'),'trainee');
await settle();press('Calculate staffing options');await until(()=>asked.length);await settle();
press('Review Synthetic s2 in draft');
await until(()=>document.querySelectorAll('form').length);await settle();
submit(document.querySelectorAll('form').at(-1));await until(()=>writes.length);
const sent=writes[0].payload.participants.find(p=>p.person_id==='s2');
assert.deepEqual([sent.participation,sent.overtime,sent.supervisor_person_id],[REPLACE?'staff':'trainee',false,'s1']);
"""


def test_a_role_chosen_in_find_staff_and_the_checked_supervisor_arrive_in_the_save(client_modules):
    run(client_modules, FIND_STAFF.replace('REPLACE', 'false'))


def test_find_staff_replaces_somebody_by_a_person_without_a_chosen_role(client_modules):
    run(client_modules, FIND_STAFF.replace('REPLACE', 'true'))

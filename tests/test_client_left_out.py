"""#4622: recurring sessions that can't be added are named with the reason and a way to repair them. Real compiled client in Node."""
from tests.test_client_read_recovery import run

ROWS = r"""
const left=[{series_id:'r2',name:'Evening clinic',code:'SERVICE_REQUIRED',message:'Choose a clinic for this staffed duty'}];
const went=[];ctx.navigate=to=>went.push(to);
const as=can=>({...ctx,setup:{can:kind=>can&&kind==='recurring_series',catalogue(){},page(){}}});
const WHO='An admin can correct this in Configuration › Recurring sessions.';
"""


def test_the_preview_and_the_refusal_name_what_is_left_out(client_modules):
    run(client_modules, ROWS + r"""
const {draftImpact}=await mod('draft_impact.js');
const refusal=()=>new Response(JSON.stringify({error:{code:'SERVICE_REQUIRED',details:{left_out:left},
  message:'No sessions were added. Evening clinic: Choose a clinic for this staffed duty'}}),{status:422,headers:{'content-type':'application/json'}});
let reply=()=>json({source_fingerprint:'f1',left_out:left,impact:{counts:{added:2,removed:0,changed:0},changes:[]},
  validation:{valid:true,error_count:0,findings:[]}});
globalThis.fetch=async()=>reply();
for(const can of [false,true]){
  const form=document.createElement('form');main.append(form);form.checkValidity=form.reportValidity=()=>true;
  const save=draftImpact(form,as(can),()=>({kind:'series.expand',expected_revision:4,payload:{workspace_id:'w1',series_ids:['r1','r2']}}));
  const said=()=>form.querySelector('.left-out')?.textContent||'';
  form.querySelector('button').click();await until(said);
  assert.match(said(),/1 recurring session can’t be added/);assert.match(said(),/Evening clinic · Choose a clinic for this staffed duty/);
  assert.equal(said().includes(WHO),!can);
  const open=()=>form.querySelector('.left-out').querySelector('button');
  assert.equal(!!open(),can);
  const shown=reply;reply=refusal;
  await assert.rejects(save(),error=>error.message==='');
  assert.match(form.querySelector('[role=alert]').textContent,/^No sessions can be added\.$/);
  assert.equal(form.querySelectorAll('.left-out').length,1);assert.match(said(),/Evening clinic/);
  if(can){open().click();assert.deepEqual(went,['configuration/recurring_series?open=r2']);}
  reply=shown;form.remove();
}
""")


def test_the_message_after_a_save_names_them_and_stays(client_modules):
    run(client_modules, ROWS + r"""
const {notifyAdded}=await mod('setup_guide.js');
const toasts=()=>document.querySelectorAll('.toast');
notifyAdded(as(false),'2 sessions added to the draft.',[]);
assert.match(toasts()[0].className,/success/);assert.doesNotMatch(toasts()[0].textContent,/Not added/);
toasts()[0].remove();timers.clear();
notifyAdded(as(false),'2 sessions added to the draft.',left);
const [toast]=toasts();
assert.match(toast.className,/warning/);assert.match(toast.textContent,/2 sessions added to the draft\. Not added: Evening clinic\./);
assert.ok(![...timers.values()].some(t=>t.ms>=7000),'it waits for the person');
toast.querySelectorAll('button').find(b=>b.textContent==='See why').click();await settle();
const panel=document.querySelector('.dock-panel');
assert.match(panel.textContent,/Evening clinic · Choose a clinic for this staffed duty/);assert.ok(panel.textContent.includes(WHO));
""")


def test_the_recurring_session_form_asks_for_a_clinic_where_the_duty_type_needs_one(client_modules):
    run(client_modules, r"""
const {catalogueForm}=await mod('forms.js');
N.prototype.setCustomValidity=function(text){this.said=text;};
const type=(id,purpose)=>({id,name:id,active:true,revision:1,definition:{purpose}});
globalThis.fetch=async()=>json({conflicts:[]});
catalogueForm({...ctx,catalogues:{...ctx.catalogues,assignment_types:[type('Clinic duty','staffed'),type('Teaching','group')],
  locations:[{id:'l1',name:'Room 1',active:true}],services:[{id:'c1',name:'Day clinic',active:true},{id:'c2',name:'Eye clinic',active:true}]}},'recurring_series');
const dialog=document.querySelector('dialog'),field=dialog.querySelectorAll('fieldset').find(f=>f.getAttribute('name')==='Clinics and services');
const box=field.querySelector('input'),duty=dialog.querySelectorAll('select').find(s=>s.getAttribute('name')==='Duty type');
const problem=()=>box.said||'';
change(duty,'Clinic duty');assert.equal(problem(),'Choose at least one clinic');
change(duty,'Teaching');assert.equal(problem(),'');
change(duty,'Clinic duty');box.checked=true;box.dispatchEvent(new Event('change',{bubbles:true}));assert.equal(problem(),'');
""")


def test_sessions_that_cannot_be_copied_are_named_without_a_recurring_session_to_repair(client_modules):
    run(client_modules, ROWS + r"""
const {draftImpact}=await mod('draft_impact.js'),{notifyAdded}=await mod('setup_guide.js');
const rows=[{shift_id:'s1',name:'Night, Sun 7 Mar 02:15',code:'LOCAL_TIME_INVALID',message:'Its times do not fit the new day, because the clocks change'}];
globalThis.fetch=async()=>new Response(JSON.stringify({error:{code:'LOCAL_TIME_INVALID',details:{left_out:rows},message:'No sessions were added.'}}),
  {status:422,headers:{'content-type':'application/json'}});
const form=document.createElement('form');main.append(form);form.checkValidity=form.reportValidity=()=>true;
draftImpact(form,as(true),()=>({kind:'shift.copy',expected_revision:4,payload:{workspace_id:'w1',shift_ids:['s1'],offset_days:7}}));
form.querySelector('button').click();await until(()=>form.querySelector('.left-out'));
assert.equal(form.querySelector('[role=alert]').textContent,'No sessions can be copied.');
const said=form.querySelector('.left-out');
assert.match(said.textContent,/^1 session can’t be copied/);assert.match(said.textContent,/Night, Sun 7 Mar 02:15 · Its times do not fit/);
assert.equal(said.querySelector('button'),null);
notifyAdded(as(false),'2 sessions copied.',rows);
const toast=document.querySelector('.toast');
assert.match(toast.textContent,/2 sessions copied\. Not copied: Night, Sun 7 Mar 02:15\./);
toast.querySelectorAll('button').find(b=>b.textContent==='See why').click();await settle();
const panel=document.querySelector('.dock-panel').textContent;
assert.match(panel,/1 session can’t be copied/);assert.ok(!panel.includes(WHO));
""")


TWICE = r"""
const at={workspace_id:'w1',starts_on:'2027-11-06',date:'2027-11-07',time:'01:30'};
const twice=[{...at,shift_id:'s1',name:'Night'},{...at,shift_id:'s2',name:'Late'}];
const SAID='01:30 comes twice on Sun 7 Nov. The first is used for 2 sessions';
"""


def test_a_time_that_comes_twice_is_said_with_its_count_and_leads_to_the_session(client_modules):
    run(client_modules, ROWS + TWICE + r"""
const {notifyAdded}=await mod('setup_guide.js'),{draftImpact}=await mod('draft_impact.js'),{repeatedWords,repeatedNote}=await mod('repeated_times.js');
notifyAdded(as(false),'3 sessions copied.',[],twice);
const toast=document.querySelector('.toast');
assert.ok(toast.textContent.includes('3 sessions copied. '+SAID+'; open one to choose the second.'),toast.textContent);
toast.querySelectorAll('button').find(b=>b.textContent==='Show').click();await settle();
assert.deepEqual(document.querySelector('.dock-panel').querySelector('.left-out').querySelectorAll('a').map(a=>[a.textContent,a.getAttribute('href')]),[
  ['Night · Sun 7 Nov 01:30','#schedule/week/2027-11-06?edit=w1&shift=s1&panel=session'],
  ['Late · Sun 7 Nov 01:30','#schedule/week/2027-11-06?edit=w1&shift=s2&panel=session']]);
// One sentence for each time; a leave record's form has no second to choose.
assert.equal(repeatedWords([twice[0],{...twice[1],time:'01:45'}]),
  '01:30 comes twice on Sun 7 Nov. The first is used for 1 session; open it to choose the second. 01:45 comes twice on Sun 7 Nov. The first is used for 1 session; open it to choose the second.');
assert.equal(repeatedWords([{availability_id:'a1',name:'Person One',date:at.date,time:at.time}]),'01:30 comes twice on Sun 7 Nov. The first is used for 1 leave record.');
assert.equal(repeatedWords([...twice,{...twice[0],part:'break'}]),SAID+'; open one to choose the second. 01:30 comes twice on Sun 7 Nov. The first is used for a break in 1 session.');
assert.deepEqual(repeatedNote([]),[]);
// Before the save there is nothing to open yet; without such a time nothing is said.
for(const rows of [twice,undefined]){
  globalThis.fetch=async()=>json({source_fingerprint:'f1',left_out:[],repeated_times:rows,impact:{counts:{added:2,removed:0,changed:0},changes:[]},
    validation:{valid:true,error_count:0,findings:[]}});
  const form=document.createElement('form');main.append(form);form.checkValidity=form.reportValidity=()=>true;let done=false;
  form.addEventListener('impact-calculated',()=>{done=true;});
  draftImpact(form,as(true),()=>({kind:'shift.copy',expected_revision:4,payload:{workspace_id:'w1',shift_ids:['s1','s2'],offset_days:7}}));
  form.querySelector('button').click();await until(()=>done);await settle();
  assert.equal(form.textContent.includes(SAID+'.'),!!rows);assert.equal(form.textContent.includes('comes twice'),!!rows);
  form.remove();
}
""")


def test_service_choices_and_validation_follow_the_current_organisation(client_modules):
    run(client_modules, r"""
const {catalogueForm}=await mod('forms.js');
const {NEUTRAL_TERMINOLOGY}=await mod('generated.js');
const {LONG_LIST}=await mod('picker.js');
const {missingSetup}=await mod('setup_guide.js');
N.prototype.setCustomValidity=function(text){this.said=text;};
globalThis.fetch=async()=>json({conflicts:[]});
const services=Array.from({length:LONG_LIST+1},(_,i)=>({id:'s'+i,name:'Site '+i,active:true}));
const assignment_types=[{id:'day',name:'Day',active:true,revision:1,definition:{purpose:'staffed'}}];
const team={...NEUTRAL_TERMINOLOGY,term_service:'Work area',term_services:'Work areas'};
for(const [terminology,heading,all,required,empty] of [
  [team,'Work areas','All work areas','Choose at least one work area','No work areas yet.'],
  [NEUTRAL_TERMINOLOGY,'Services','All services','Choose at least one service','No services yet.'],
  [undefined,'Clinics and services','All clinics','Choose at least one clinic','No services yet.'],
]){
  const local={...ctx,me:{...ctx.me,terminology},catalogues:{...ctx.catalogues,assignment_types,services,
    locations:[{id:'l1',name:'Room 1',active:true}]}};
  catalogueForm(local,'mentorships');
  const mentor=document.querySelector('dialog');
  assert.ok(mentor.querySelectorAll('button').some(b=>b.getAttribute('aria-label')===(terminology?.term_services??'Clinics')+': '+all));
  mentor.remove();
  catalogueForm({...local,catalogues:{...local.catalogues,services:services.slice(0,2)}},'recurring_series');
  const series=document.querySelector('dialog');
  const field=series.querySelectorAll('fieldset').find(f=>f.getAttribute('name')===heading);
  change(named(series,'Duty type'),'day');
  const box=field.querySelector('input');
  assert.equal(box.said,required);
  assert.equal(box.value,'s0');
  series.remove();
  const blank={...local,catalogues:{...local.catalogues,services:[]},setup:{can:()=>true,catalogue(){},page(){}}};
  assert.ok(missingSetup(blank,'services').textContent.startsWith(empty));
}
""")


def test_membership_action_field_and_receipt_use_the_current_organisation_label(client_modules):
    run(client_modules, r"""
const {relationshipForm}=await mod('forms.js');
const {NEUTRAL_TERMINOLOGY}=await mod('generated.js');
N.prototype.checkValidity=N.prototype.reportValidity=()=>true;
globalThis.fetch=async()=>json({record:{id:'m1',revision:1}});
const person={id:'p1',display_name:'Synthetic person'};
ctx.me.roles=['admin'];ctx.refresh=async()=>{};
ctx.catalogues={people:[person],categories:[{id:'r1',name:'Senior',active:true}],memberships:[],services:[]};
for(const [terminology,label] of [[NEUTRAL_TERMINOLOGY,'Level'],[{term_rank:'Grade'},'Grade'],[undefined,'Rank']]){
  ctx.me.terminology=terminology;
  relationshipForm(ctx,'membership',person);
  const dialog=document.querySelector('dialog');
  assert.ok(dialog.querySelectorAll('button').some(b=>b.textContent==='Add '+label.toLowerCase()),dialog.textContent);
  named(dialog,label).value='r1';
  dialog.querySelector('form').dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
  await until(()=>!dialog.isConnected);
  assert.ok(body.textContent.includes(label+' added.'),body.textContent);
}
""")

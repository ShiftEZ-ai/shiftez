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

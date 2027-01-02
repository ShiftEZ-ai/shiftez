"""Issue 733: a save sends an untouched participant's stored supervisor back unchanged, never an empty value. The server
reads an explicit empty supervisor as a deliberate clear (planning.py), so a client that dropped it would remove a
supervision pairing nobody touched. Real compiled forms.ts (the session editor) and planner_week.ts (the planner's
assign) in Node with the fake DOM of test_client_form_answers.py; a select holds only a value one of its options has,
as in a browser, so a stored supervisor missing from the editor's choices would show up as a clear."""
import json
import subprocess

import pytest

from tests.test_client_form_answers import FORM_DOM
from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE, ROTA_READING, SUPERVISION

SCRIPT = FORM_DOM + r"""
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout,innerHeight:900,innerWidth:1440,scrollY:0});
const base=N.prototype.matches;
N.prototype.matches=function(s){return s.split(',').some(p=>{p=p.trim();
  if(/^h[1-6]$/.test(p))return this.tagName===p.toUpperCase();  // the base parser reads a tag as letters only
  return base.call(this,p);});};
const text=Object.getOwnPropertyDescriptor(N.prototype,'value');
Object.defineProperty(N.prototype,'value',{configurable:true,
  get(){if(this.tagName!=='SELECT')return text.get.call(this);
    const o=this.querySelectorAll('option');return this._v!==undefined?this._v:(o.find(x=>x.selected)||o[0])?.value??'';},
  set(v){if(this.tagName!=='SELECT')return text.set.call(this,v);
    this._v=this.querySelectorAll('option').some(x=>x.value===String(v))?String(v):'';}});
Object.defineProperty(N.prototype,'selectedOptions',{get(){return this.querySelectorAll('option').filter(x=>x.value===this.value).slice(0,1);}});
const saves=[];
globalThis.fetch=async(path,o)=>{const b=o?.body?JSON.parse(o.body):null;
  if(String(path).startsWith('/api/time/resolve?'))
    return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(String(path).startsWith('/api/people-picker?'))return json({
    people:ctx.catalogues.people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),
    sharing:false,has_more:false});
  // The lead check describes the open revision. Only a save returns a newer workspace.
  if(String(path).endsWith('/lead-context'))
    return json({workspace_revision:w.revision,input_revision:1,context_hash:'current',segments:[],people:[]});
  if(b?.kind==='shift.update')saves.push(b.payload.participants);
  return json(String(path).includes('/api/planner/preview')
    ?{source_fingerprint:'f',impact:{counts:{added:0,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}}
    :{workspace:{id:'w1',revision:5},shifts:[],validation:{error_count:0}});};
const at={start:'2026-10-04T06:00:00Z',end:'2026-10-04T10:00:00Z'};
const row=(id,person_id,participation,supervisor_person_id)=>({id,revision:1,person_id,participation,supervisor_person_id,
  fixed:false,overtime:false,team_lead:false,segments:[],...at});
const shift={id:'s1',assignment_type_id:'ty',location_id:'lo',service_ids:['sv'],attributes:{},...at,
  participants:[row('a1','trainee','trainee','attached'),row('a2','attached','supervisor',null),row('a3','other','staff',null)]};
const w={id:'w1',revision:4,starts_on:'2026-10-01',ends_on:'2026-11-01'};
ctx.catalogues={people:['trainee','attached','other','added'].map(id=>({id,display_name:'Synthetic '+id})),
  assignment_types:[{id:'ty',name:'Synthetic clinic',definition:{}}],locations:[{id:'lo',name:'Room'}],services:[{id:'sv',name:'Clinic A'}]};
const forms=await import(FORMS),planner=await import(PLANNER);
// The session editor, opened and saved with no change.
forms.shiftForm(ctx,{workspace:w,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
const saved=new Promise(resolve=>form.addEventListener('rota-form-saved',resolve,{once:true}));
form.dispatchEvent(new Event('submit'));await saved;
// The planner adds someone, then replaces someone else; the trainee is untouched both times.
const result={slot:at,source_fingerprint:'f'};
await planner.assignCandidate(w,shift,{person_id:'added'},result);
await planner.assignCandidate(w,shift,{person_id:'added'},{...result,replace_assignment_id:'a3'});
console.log(JSON.stringify({saves,failures}));process.exit(0);"""


def saved_supervisors(client_modules):
    script = SCRIPT.replace('FORMS', json.dumps((client_modules / 'forms.js').as_uri())).replace(
        'PLANNER', json.dumps((client_modules / 'planner_week.js').as_uri()))
    out = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    assert got['failures'] == [], got
    assert len(got['saves']) == 3, got
    return [{p['person_id']: p.get('supervisor_person_id', 'omitted') for p in save} for save in got['saves']]


def test_session_editor_and_planner_saves_send_an_untouched_supervisor_back(client_modules):
    editor, added, replaced = saved_supervisors(client_modules)
    assert editor == {'trainee': 'attached', 'attached': None, 'other': None}
    assert added == {'trainee': 'attached', 'attached': None, 'other': None, 'added': None}
    assert replaced == {'trainee': 'attached', 'attached': None, 'added': None}


RESTORED = SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js'),{compareSessions}=await mod('duty_choice.js');
ctx.catalogues.assignment_types[0].definition={};
ctx.catalogues.assignment_types.push({id:'managed',name:'Managed',definition:{supervision:{require_pairing:true}}});
const was=session('duty',[seat('s1'),seat('s3')]),now={...was,revision:2,participants:[seat('s1'),{...seat('s3'),fixed:true}]};
const mine=session('duty',[...was.participants,{...seat('p1','trainee'),supervisor_person_id:'s3'}]);
const typed=compareSessions(ctx,was,mine,now).merged(new Map());
assert.equal(typed.participants.at(-1).id,'');
const serve=globalThis.fetch,listing=hold();
let attempts=0;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&++attempts===1){
    const outcome=await listing.promise;
    if(outcome==='drop')throw new TypeError('offline');
    if(outcome==='missing')return json({sharing:true,has_more:false,saved_people:{s3:'Synthetic s3'},
      people:people.filter(p=>p.id!=='s3').map(({id,display_name:name})=>({id,name}))});
  }
  return serve(path,opts);
};
shiftForm(ctx,{workspace,shifts:[now]},now,undefined,typed);await settle();
const form=document.querySelector('form'),type=named(form,'Duty type');
const row=form.querySelectorAll('.nested-card').at(-1),link=named(row,'Named supervisor');
const masked=()=>{
  assert.ok(link.disabled);
  assert.doesNotMatch(link.parentElement.textContent,/Synthetic|Grant skill/);
  assert.deepEqual(writes,[]);
};
masked();
"""


@pytest.mark.parametrize('during', ['ordinary', 'resume', 'switch', 'retry'])
def test_restored_new_participant_keeps_typed_supervisor_until_the_people_list_arrives(client_modules, during):
    run(client_modules, f"const during='{during}';" + RESTORED + r"""
if(during==='resume'){
  window.dispatchEvent(new Event('session-expired'));await settle();masked();
  await adopt();
}else if(during==='switch'){
  change(type,'managed');await settle();masked();
  change(type,'type');await settle();
}
masked();
// Adopting the same account invalidates the old request. Neither a stale reply nor a failed read can supply choices.
listing.send(during==='retry'?'drop':'ok');await settle();
if(during==='retry'||during==='resume'){
  masked();
  await retry(form,'the people list');
}
assert.equal(named(row,'Participant').value,'p1');
submit(form);await issued.promise;
assert.deepEqual(writes[0].payload.participants.map(p=>[p.person_id,p.supervisor_person_id]),
  [['s1',null],['s3',null],['p1','s3']]);
assert.equal(link.value,'s3');
""")


def test_restored_new_participant_needs_a_current_managed_decision_and_can_clear(client_modules):
    run(client_modules, RESTORED + r"""
change(type,'managed');await settle();masked();
listing.send();await settle();
assert.equal(options.at(-1).trainee_person_id,'p1');
assert.equal(link.value,'s3');assert.ok(link.selectedOptions[0].disabled);
submit(form);await settle();assert.deepEqual(writes,[]);
change(link,'');await settle();
change(type,'type');await settle();
submit(form);await issued.promise;
assert.equal(writes[0].payload.participants.at(-1).supervisor_person_id,null);
""")


def test_restored_new_participant_cannot_resume_under_another_account(client_modules):
    run(client_modules, RESTORED + r"""
window.dispatchEvent(new Event('session-expired'));await settle();
account={...ctx.me,identity_id:'other'};await adopt();
listing.send();await settle();
submit(form);await settle();masked();
assert.deepEqual(options,[]);assert.deepEqual(previews,[]);
""")


def test_restored_new_link_cannot_use_another_seats_saved_nonmember(client_modules):
    run(client_modules, RESTORED + r"""
Object.defineProperty(N.prototype,'label',{get(){return this.textContent;}});
globalThis.Option=function(label,value){return dom.el('option',{value},label);};
N.prototype.add=function(o){this.append(o);};
change(type,'managed');await settle();
change(type,'type');await settle();
listing.send('missing');await settle();
assert.equal(attempts,1,'the masked placeholder is not a name to search for');
assert.equal(link.value,'');assert.ok(!link.disabled);
assert.ok(!link.options.some(o=>o.value==='s3'));
assert.match(link.parentElement.textContent,/selection was cleared/);
""")


@pytest.mark.parametrize('when', ['pending', 'dropped', 'cleared', 'replaced', 'account'])
def test_second_session_conflict_carries_the_current_draft_into_a_fresh_check(client_modules, when):
    run(client_modules, f"const phase='{when}';" + RESTORED + ROTA_READING + r"""
if(phase==='dropped'){listing.send('drop');await settle();masked();}
if(phase==='cleared'||phase==='replaced'){
  listing.send();await settle();
  assert.equal(link.value,'s3');
  if(phase==='cleared')change(link,'');
  else change(named(row,'Participant'),'s2');
  await settle();
}
ctx.catalogues.locations.push({id:'other',name:'Other room'});
const current={...now,revision:3,location_id:'other'},priorFetch=globalThis.fetch;
globalThis.fetch=(path,opts)=>reading(path)?rotaAs(path,{revision:5,shifts:[current]}):priorFetch(path,opts);
await api.request('/api/workspaces/w1?view=compact');await settle();
const box=form.querySelector('.duty-choice'),who=phase==='replaced'?'s2':'p1';
assert.ok(box,'a second change must not silently reopen without the new participant');
assert.ok(box.textContent.includes('Synthetic '+who));
const go=box.querySelectorAll('button').find(b=>b.textContent==='Continue and check');
assert.deepEqual(writes,[]);
if(phase==='account'){
  window.dispatchEvent(new Event('session-expired'));account={...ctx.me,identity_id:'other'};await adopt();
  go.click();await settle();masked();
  assert.equal(attempts,1);assert.ok(form.isConnected);
}else{
  go.click();await settle();
  assert.ok(!form.isConnected);assert.deepEqual(writes,[]);
  listing.send();await settle();
  const next=document.querySelectorAll('form').at(-1);
  assert.equal(attempts,2);
  submit(next);await issued.promise;
  assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,5);
  assert.equal(writes[0].payload.location_id,'other');
  assert.deepEqual(writes[0].payload.participants.map(p=>[p.person_id,p.supervisor_person_id]),
    [['s1',null],['s3',null],[who,phase==='cleared'||phase==='replaced'?null:'s3']]);
}
""")


@pytest.mark.parametrize('kind', ['shift.create', 'shift.update', 'draft.move'])
@pytest.mark.parametrize('code,changed', [('ordinary', False), ('STAFFING_SCOPE_LIMIT', False), ('GROUP_EDIT_AUTHORITY', False),
                                          ('STALE_INPUTS', False), ('STALE_INPUTS', True)])
def test_large_draft_needs_a_current_ordinary_answer(client_modules, kind, code, changed):
    run(client_modules, f"const kind='{kind}',code='{code}',changed={json.dumps(changed)};" + MOVE + ACCOUNT + ROTA_READING + r"""
const {shiftForm}=await mod('forms.js'),serve=globalThis.fetch,later=hold();
const moving=kind==='draft.move',adding=kind==='shift.create',shift=shifts[0];
if(!moving)shift.participants=[seat('p1','trainee'),seat('s1')];
shifts.push(...Array.from({length:1001},(_,i)=>({...shifts[1],id:'other'+i,locked:true})));
let recheck=false,turned=false;
globalThis.fetch=async(path,opts)=>{
  // Rules or people changed, not the rota: its version is the same. A new session rests on none, so there the rota was submitted.
  if(reading(path))return rotaAs(path,{revision:4,status:changed&&adding?'submitted':'draft',
    shifts:changed&&!adding?[{...shift,location_id:'elsewhere'},...shifts.slice(1)]:shifts});
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  // Refused once for inputs that had just changed; the next question is answered with them.
  if(!recheck||turned)return json(ordinaryAnswer(q));
  turned=code==='STALE_INPUTS';
  // The edit could be authorised at preparation, then refused at evaluation.
  await later.promise;
  return new Response(JSON.stringify({error:{code,message:'Check the session.',details:{recoverable:code==='STALE_INPUTS'}}}),
    {status:code==='GROUP_EDIT_AUTHORITY'?403:409,headers:{'content-type':'application/json'}});
};
if(moving)moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');
else shiftForm(ctx,{workspace,shifts},adding?undefined:shift,{shift});
await settle();
const form=document.querySelector('form');
if(adding){
  form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
  change(named(form,'Participant'),'p1');change(named(form,'Participation role'),'trainee');await settle();
}
const link=named(form,'Named supervisor'),reason=form.querySelector('textarea');
if(moving){assert.ok(link.parentElement.hidden);change(reason,'Keep this note');}
else{
  assert.ok(!link.disabled&&link.options.some(o=>o.value==='s2'));
  change(link,'s2');await settle();assert.equal(link.value,'s2');
}
calculate(form);await settle();assert.match(form.textContent,/Not saved yet/);
assert.equal(previews.length,1);assert.equal(options.length,1,'the choice of a link never changes the answer');
if(code==='ordinary'){
  submit(form);await issued.promise;
  assert.deepEqual(writes,[{...previews[0],expected_fingerprint:'seen'}]);
  assert.equal(writes[0].kind,kind);
  assert.equal(options.length,1);
}else{
recheck=true;api.forgetReads(new Set(['catalogue']));await settle();
assert.equal(options.length,2);
// The recheck is the same proposal, field for field; only the trainee's own link carries the choice made since.
const [first,again]=options.slice(-2);
if(!moving){
  assert.equal(first.shift.participants[0].person_id,'p1');
  assert.deepEqual([first,again].map(q=>q.shift.participants[0].supervisor_person_id),[null,'s2']);
  first.shift.participants[0].supervisor_person_id='s2';
}
assert.deepEqual(again,first);
const issued0=()=>until(()=>options.length>=3);
const blocked=()=>{
  assert.ok(form.isConnected&&link.disabled);
  assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[123]|Grant skill/);
  assert.doesNotMatch(form.textContent,/Not saved yet/);
  if(moving)assert.equal(reason.value,'Keep this note');else assert.equal(link.value,'s2');
};
blocked();submit(form);await settle();assert.deepEqual(writes,[]);
if(code==='STALE_INPUTS'&&!changed){
  // The session is as it was: the same question again, and the values go on once that is answered and checked.
  later.send();await issued0();
  assert.deepEqual(options.at(-1),again);assert.equal(options.length,3);assert.doesNotMatch(form.textContent,/reopen|Retry/i);
  if(moving)assert.equal(reason.value,'Keep this note');else assert.equal(link.value,'s2');
  submit(form);await issued.promise;
  assert.equal(writes.length,1);assert.deepEqual(writes[0],{...previews.at(-1),expected_fingerprint:'seen'});assert.equal(previews.length,2);
  process.exit(0);
}
later.send();await settle();blocked();
assert.ok(form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit').disabled);
if(code==='STALE_INPUTS'){
  assert.match(form.textContent,adding?/no longer a draft/:moving?/A session of this move changed: the location\..*Reopen Move/:/This session changed\..*Location/);
  assert.doesNotMatch(form.textContent,/Retry/);
}
submit(form);calculate(form);await tick(900);await settle();
blocked();assert.deepEqual(writes,[]);assert.equal(previews.length,1);assert.equal(options.length,2);
}
""")


def test_authoritative_recheck_preserves_a_shared_pick_without_an_extra_edit(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
Object.defineProperty(N.prototype,'label',{get(){return this.textContent;},set(v){this.textContent=v;}});
N.prototype.add=function(o){this.append(o);};
globalThis.Option=function(label,value){const o=document.createElement('option');o.value=value;o.label=label;return o;};
const {shiftForm}=await mod('forms.js'),serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?'))return json({sharing:true,has_more:false,
    people:people.map(({id,display_name:name})=>({id,name,ambiguous:false}))});
  return serve(path,opts);
};
optionsAnswer=ordinaryAnswer;
const shift=shifts[0];shift.participants=[seat('p1','trainee')];
shiftForm(ctx,{workspace,shifts},shift);await settle();
const form=document.querySelector('form'),link=named(form,'Named supervisor');
let changes=0;form.addEventListener('change',()=>changes++);
const shared=new Option('Synthetic shared','shared');shared.dataset.searchOnly='';link.add(shared);
link.value='shared';link.dispatchEvent(new Event('input',{bubbles:true}));
link.dispatchEvent(new Event('change',{bubbles:true}));await settle();await tick(300);
assert.equal(link.value,'shared');assert.equal(link.selectedOptions[0].label,'Synthetic shared');
assert.equal(changes,1);assert.equal(options.length,1);
submit(form);await issued.promise;
assert.equal(writes[0].payload.participants[0].supervisor_person_id,'shared');
""")


def test_removing_last_participant_after_a_failed_read_allows_an_empty_session(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js'),serve=globalThis.fetch;
globalThis.fetch=(path,opts)=>path.endsWith('supervisor-options')?fail(403):serve(path,opts);
const shift=shifts[0];shift.participants=[seat('p1','trainee')];
shiftForm(ctx,{workspace,shifts},shift);await settle();
const form=document.querySelector('form'),save=form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit');
assert.ok(save.disabled);form.querySelectorAll('button').find(b=>b.textContent==='Remove participant').click();
await settle();assert.ok(!save.disabled);submit(form);await issued.promise;
assert.deepEqual(writes[0].payload.participants,[]);
""")

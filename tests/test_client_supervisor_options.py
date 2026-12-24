"""Synthetic supervisor decisions for the real Move dialog and session editor."""
import json

import pytest

from tests.test_client_read_recovery import run


SUPERVISION = r"""
const textVal=Object.getOwnPropertyDescriptor(N.prototype,'value');
Object.defineProperty(N.prototype,'value',{configurable:true,
  get(){if(this.tagName!=='SELECT')return textVal.get.call(this);
    const o=this.querySelectorAll('option');return this._v!==undefined?this._v:(o.find(x=>x.selected)||o[0])?.value??'';},
  set(v){if(this.tagName!=='SELECT')return textVal.set.call(this,v);
    this._v=this.querySelectorAll('option').some(x=>x.value===String(v))?String(v):'';}});
Object.defineProperty(N.prototype,'selectedOptions',{configurable:true,get(){return this.querySelectorAll('option').filter(x=>x.value===this.value).slice(0,1);}});
const at={start:'2026-10-04T08:00:00Z',end:'2026-10-04T12:00:00Z'};
const decision=(id,eligible,repair=false)=>({supervisor_person_id:id,eligible,intervals:[
  {...at,eligible,reasons:eligible?[]:[{message:repair?'Skill ends early':'Unavailable for part of this duty',
    code:'SUPERVISOR_UNAVAILABLE',credential_remediable:repair}]}
]});
const answer=(q,changes={})=>({workspace_id:q.workspace_id,expected_revision:q.expected_revision,
  trainee_person_id:q.trainee_person_id,supervision_configured:true,is_trainee:true,eligible_ids:['s1'],can_manage_credentials:true,
  decisions:[decision('s1',true),decision('s2',false,true),decision('s3',false)],...changes});
const ordinaryAnswer=q=>answer(q,{supervision_configured:false,is_trainee:false,eligible_ids:[],decisions:[]});
const people=['p1','s1','s2','s3'].map(id=>({id,display_name:'Synthetic '+id}));
ctx.catalogues={people,locations:[{id:'lo',name:'Room'}],services:[{id:'sv',name:'Clinic'}],
  assignment_types:[{id:'type',name:'Duty',definition:{supervision:{require_pairing:true}}}]};
const session=(id,participants)=>({...at,id,revision:1,assignment_type_id:'type',location_id:'lo',
  type_snapshot:ctx.catalogues.assignment_types[0],service_ids:['sv'],attributes:{},participants});
const seat=(person_id,participation='staff')=>({id:'seat-'+person_id,person_id,participation,...at,
  segments:[],team_lead:false,fixed:false,overtime:false,supervisor_person_id:null});
const workspace={id:'w1',revision:4,status:'draft',starts_on:'2026-10-01',ends_on:'2026-11-01'};
const counts={added:0,removed:0,changed:1};
const preview={source_fingerprint:'seen',impact:{counts,changes:[]},validation:{valid:true,error_count:0,findings:[]}};
const submit=form=>form.dispatchEvent(new Event('submit',{bubbles:true,cancelable:true}));
const calculate=form=>form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact').click();
const chooseAgain=link=>link.parentElement.querySelectorAll('button').find(b=>b.textContent==='Choose Synthetic s1 again');
const options=[],previews=[],writes=[];
"""


MOVE = SUPERVISION + r"""
const {moveAssignmentDialog}=await mod('planner_tools.js');
const shifts=[session('from',[{...seat('p1'),supervisor_person_id:'s2'},seat('s2')]),...['old','new'].map(id=>session(id,[seat('s1'),seat('s2'),seat('s3')]))];
workspace.validation={findings:[],coverage:shifts.map(s=>({shift_id:s.id,places_open:s.id==='from'?0:1,
  required:4,scheduled:3,places_needed:4,places_filled:3,status:'gap'}))};
"""


def test_move_uses_dated_classification_discards_late_replies_and_commits_one_exact_choice(client_modules):
    run(client_modules, MOVE + r"""
const old=hold(),save=hold(),issued=hold();
let mode='restricted';
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);
  if(path==='/api/planner/supervisor-options'){
    options.push(q);
    if(q.shift_id==='old')return old.promise;
    if(mode==='unknown')return json(answer(q,{is_trainee:undefined}));
    if(mode==='fail')return fail();
    if(mode==='stale')return json(answer(q,{expected_revision:3}));
    if(mode==='empty')return json(answer(q,{eligible_ids:[],decisions:[]}));
    return json(answer(q,{can_manage_credentials:mode!=='restricted'}));
  }
  if(path==='/api/planner/preview'){previews.push(q);return json(preview);}
  if(path==='/api/commands'){writes.push(q);issued.send();return save.promise;}
  throw new Error('Unexpected read '+path);
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','old');await settle();
const form=document.querySelector('dialog').querySelector('form');
const target=named(form,'Move to session'),choice=named(form,'Named supervisor');
assert.deepEqual(options[0],{workspace_id:'w1',expected_revision:4,trainee_person_id:'p1',shift_id:'old',move_assignment_id:'seat-p1'});
change(target,'new');await settle();
assert.equal(options.at(-1).shift_id,'new');
assert.equal(choice.value,'','even one eligible choice needs an explicit pick');
assert.match(form.textContent,/Skill ends early/);
assert.match(form.textContent,/Unavailable for part/);
assert.doesNotMatch(form.textContent,/Grant skill/);
old.send(json(answer(options[0],{eligible_ids:['s2'],decisions:[decision('s2',true)]})));await settle();
assert.deepEqual(choice.options.map(o=>o.value),['','s1']);
submit(form);await settle();assert.equal(writes.length,0);
ctx.me.roles=['credentialer'];
for(mode of ['unknown','stale','empty','fail']){
  form.dispatchEvent(new Event('credentials-changed'));await settle();
  submit(form);await settle();
  assert.equal(writes.length,0);
  assert.equal(previews.length,0);
  assert.doesNotMatch(form.textContent,/Grant skill/);
  if(mode==='empty')assert.match(form.textContent,/No eligible supervisor/);
  else assert.equal(choice.disabled,true);
}
mode='ready';
await retry(form,'supervisor options');
assert.equal(form.querySelectorAll('button').filter(b=>b.textContent.startsWith('Grant skill')).length,1);
assert.match(form.textContent,/Grant skill to Synthetic s2/);
const afterRetry=options.length;
change(choice,'s1');await settle();calculate(form);await settle();
assert.equal(options.length,afterRetry,'choosing a returned ID does not rebuild the target');
assert.equal(previews.length,1);
assert.deepEqual(previews[0],{kind:'draft.move',expected_revision:4,payload:{
  workspace_id:'w1',assignment_id:'seat-p1',target_shift_id:'new',reason:'Routine update',supervisor_person_id:'s1'}});
submit(form);submit(form);await issued.promise;await settle();
assert.deepEqual(writes,[{...previews[0],expected_fingerprint:'seen'}]);
assert.ok(form.isConnected);
save.send(json({workspace:{...workspace,revision:5,validation_current:false,undo_change_id:'m1'},shifts:[]}));
await settle();assert.equal(form.isConnected,false);assert.match(body.textContent,/Undo/);
""")


def test_editor_supersedes_role_and_link_preview_and_uses_whole_proposed_shift(client_modules):
    run(client_modules, SUPERVISION + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1',overtime:true},
  seat('s1','supervisor'),seat('s2','supervisor'),seat('s3','supervisor')]);
const stalled=hold(),receipt=hold(),after=hold(),issued=hold();
let refreshes=0;
ctx.refresh=async()=>{refreshes++;await after.promise;};
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(path.startsWith('/api/people-picker?'))return json({
    people:people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(path==='/api/planner/supervisor-options'){
    const q=JSON.parse(opts.body);options.push(q);
    const trainee=q.trainee_person_id==='p1';
    return json(answer(q,{is_trainee:trainee,eligible_ids:trainee?['s1','s2']:[],
      decisions:trainee?[decision('s1',true),decision('s2',true),decision('s3',false,true)]:[]}));
  }
  if(path==='/api/planner/preview'){
    const q=JSON.parse(opts.body);previews.push(q);
    if(previews.length===1)return stalled.promise;
    return json({...preview,impact:{counts,changes:[{kind:'changed',fields:['participants'],before:shift,after:q.payload}]}});
  }
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));issued.send();return receipt.promise;}
  return json({});
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
const role=named(form,'Participation role'),link=named(form,'Named supervisor');
assert.equal(link.value,'s1');
assert.doesNotMatch(form.textContent,/Grant skill/,'a server flag alone never grants local permission');
calculate(form);await settle();
assert.equal(previews.length,1);
assert.equal(options.length,1,'opening four rows makes one options request');
for(let i=0;i<10;i++){
  form.dispatchEvent(new Event('input'));await settle();
}
assert.equal(options.length,1,'superseded typing sends nothing');
change(role,'staff');await settle();
assert.equal(options.length,2,'one read for the proposed roster');
assert.equal(link.disabled,false,'dated trainee even with a Staff role');
change(link,'s2');await settle();
assert.equal(options.length,2,'a choice among the people just judged asks nothing new');
stalled.send(json({...preview,source_fingerprint:'obsolete'}));await settle();
assert.doesNotMatch(form.textContent,/Not saved yet/);
calculate(form);await settle();
assert.equal(previews.length,2);
assert.match(form.textContent,/supervised by Synthetic s2/);
const latest=options.filter(q=>q.trainee_person_id==='p1').at(-1);
assert.equal(latest.shift_id,'duty');assert.equal(latest.expected_revision,4);
assert.equal(latest.move_assignment_id,undefined);
const {workspace_id,shift_id,...duty}=previews[1].payload;
assert.equal(workspace_id,'w1');assert.equal(shift_id,'duty');
// The answer never depends on the trainee's own link (supervisor_choices clears it); everything else is as saved.
assert.deepEqual(latest.shift,{...duty,participants:duty.participants.map((p,i)=>i?p:{...p,supervisor_person_id:'s1'})});
assert.equal(duty.participants.length,4);
assert.equal(duty.participants[0].participation,'staff');
assert.equal(duty.participants[0].supervisor_person_id,'s2');
assert.equal(duty.participants[0].overtime,true);
submit(form);submit(form);await issued.promise;await settle();
assert.deepEqual(writes,[{...previews[1],expected_fingerprint:'seen'}]);
assert.equal(refreshes,0);
receipt.send(json({workspace:{...workspace,revision:5,validation_current:false,validation:{checking:true}},
  shifts:[{...shift,...duty}],removed_shift_ids:[],shift_id:'duty'}));
await settle();
assert.equal(form.isConnected,false);assert.equal(refreshes,1);
after.send();await settle();assert.equal(writes.length,1);
""")


def test_an_explicit_move_never_rebases_its_supervisor_choice_over_an_own_write(client_modules):
    run(client_modules, SUPERVISION + r"""
const previous=hold(),issued=hold();
globalThis.fetch=async(path,opts)=>{
  writes.push(JSON.parse(opts.body));
  if(writes.length===1){issued.send();return previous.promise;}
  return new Response(JSON.stringify({error:{code:'STALE_REVISION',message:'The rota changed.'}}),
    {status:409,headers:{'content-type':'application/json'}});
};
const first=api.command('shift.update',{workspace_id:'w1',shift_id:'other'},undefined,4);
const payload={workspace_id:'w1',assignment_id:'seat-p1',target_shift_id:'new',supervisor_person_id:'s1',reason:'Routine update'};
const second=api.command('draft.move',payload,undefined,4,'seen');
await issued.promise;assert.equal(writes.length,1);
previous.send(json({workspace:{...workspace,revision:5},shifts:[{id:'other'}],removed_shift_ids:[]}));
await first;
await assert.rejects(second,e=>e.code==='STALE_REVISION');
assert.deepEqual(writes[1],{kind:'draft.move',payload,expected_revision:4,expected_fingerprint:'seen'});
assert.equal(writes.length,2);
""")


def test_move_hides_stale_names_and_repair_actions_on_lost_access_or_revision(client_modules):
    run(client_modules, MOVE + r"""
ctx.me.roles=['credentialer'];
let mode='allowed';
globalThis.fetch=async(path,opts)=>{
  if(path==='/api/current')return json({workspace:{...workspace,revision:5}});
  const q=JSON.parse(opts.body);
  if(path==='/api/planner/supervisor-options'){
    options.push(q);
    if(mode==='denied')return fail(403);
    if(mode==='inconsistent')return json(answer(q,{eligible_ids:['s2','s3']}));
    return json(answer(q));
  }
  if(path==='/api/planner/preview'){previews.push(q);return fail(404);}
  writes.push(q);return fail(403);
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),choice=named(form,'Named supervisor');
const grant=()=>form.querySelectorAll('button').find(b=>b.textContent.startsWith('Grant skill'));
assert.ok(grant());
const oldGrant=grant();
ctx.catalogues.people=people.filter(p=>p.id!=='s2');
oldGrant.click();await settle();
assert.equal(body.querySelectorAll('dialog').length,1);
assert.doesNotMatch(form.textContent,/Synthetic s2|Grant skill|Skill ends early/);
change(choice,'s1');
calculate(form);await settle();
assert.equal(previews.length,1);
assert.doesNotMatch(form.textContent,/Synthetic s1|Synthetic s2|Grant skill/);
assert.doesNotMatch(form.textContent,/Repair the saved supervisor link|source session|destination session|both sessions/);
assert.equal(choice.disabled,true);
mode='inconsistent';
form.dispatchEvent(new Event('credentials-changed'));await settle();
assert.doesNotMatch(form.textContent,/Synthetic s1|Synthetic s2|Grant skill/);
assert.ok(choice.disabled);assert.equal(choice.value,'s1');
assert.ok(form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit').disabled);
submit(form);await settle();assert.equal(writes.length,0);
mode='denied';
form.dispatchEvent(new Event('credentials-changed'));await settle();
assert.doesNotMatch(form.textContent,/Synthetic s1|Synthetic s2|Grant skill/);
assert.equal(choice.disabled,true);
mode='allowed';
form.dispatchEvent(new Event('credentials-changed'));await settle();
assert.match(form.textContent,/Synthetic s1/);
await api.request('/api/current');
assert.doesNotMatch(form.textContent,/Synthetic s1|Grant skill/);
submit(form);await settle();assert.equal(writes.length,0);
""")


def test_move_coalesces_pending_answers_and_cancels_before_submit_on_session_change_or_close(client_modules):
    run(client_modules, MOVE + r"""
const held=[hold(),hold()],signals=[];
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('/supervisor-options')){writes.push(path);return fail();}
  options.push(JSON.parse(opts.body));signals.push(opts.signal);return held[options.length-1].promise;
};
for(const [index,action] of ['close','reset'].entries()){
  moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
  const form=document.querySelector('dialog').querySelector('form');
  form.dispatchEvent(new Event('input'));form.dispatchEvent(new Event('change'));await settle();
  assert.equal(options.length,index+1);
  submit(form);await settle();
  if(action==='close')form.closest('dialog').remove();
  else {api.clearSessionState();assert.ok(signals[index].aborted);}
  held[index].send(json(answer(options[index],{is_trainee:false,eligible_ids:[],decisions:[]})));
  await settle();
  assert.deepEqual(writes,[]);
  assert.doesNotMatch(form.textContent,/Synthetic s1|Grant skill/);
}
""")


def test_grant_receipt_rechecks_only_the_open_destination_without_waiting_for_refresh(client_modules):
    run(client_modules, MOVE + r"""
ctx.me.roles=['credentialer'];
ctx.catalogues.capabilities=[{id:'skill',name:'Synthetic skill'}];
const first=hold(),second=hold(),refresh=hold(),sent=[hold(),hold()];
let refreshed=0;
ctx.refresh=async()=>{refreshed++;api.forgetReads(null);await refresh.promise;};
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);
  if(path.endsWith('supervisor-options')){
    options.push(q);
    return json(answer(q,options.length===1?{}:{eligible_ids:['s2'],decisions:[decision('s2',true)]}));
  }
  writes.push(q);sent[writes.length-1].send();return writes.length===1?first.promise:second.promise;
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form');
form.querySelectorAll('button').find(b=>b.textContent==='Grant skill to Synthetic s2').click();
const grant=body.querySelectorAll('dialog').at(-1).querySelector('form');
named(grant,'Skill').value='skill';grant.querySelector('textarea').value='Checked record';
submit(grant);await sent[0].promise;
first.send(fail(422));await settle();
assert.ok(grant.isConnected);assert.equal(options.length,1);assert.equal(refreshed,0);
submit(grant);submit(grant);await sent[1].promise;
assert.equal(options.length,1);
second.send(json({record:{id:'g1',revision:1}}));await settle();
assert.equal(writes.length,2);assert.ok(writes.every(q=>q.kind==='grant.create'&&q.payload.person_id==='s2'));
assert.equal(grant.isConnected,false);assert.ok(form.isConnected);
assert.equal(refreshed,1);assert.equal(options.length,2);assert.deepEqual(options[1],options[0]);
assert.deepEqual(named(form,'Named supervisor').options.map(o=>o.value),['','s2']);
assert.equal(body.querySelectorAll('.toast-action').filter(b=>b.textContent==='Undo').length,1);
refresh.send();await settle();
""")


def test_late_role_refusal_cannot_undo_clear_or_reveal_a_removed_participant(client_modules):
    run(client_modules, SUPERVISION + r"""
const {shiftForm}=await mod('forms.js');
ctx.me.roles=['credentialer'];
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1',overtime:true},
  {...seat('s1','supervisor'),team_lead:true},seat('s2','supervisor'),{...seat('s3'),fixed:true}]);
const old=hold(),issued=hold();
let mode='initial';
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(path.startsWith('/api/people-picker?'))return json({
    people:people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(path.endsWith('/supervisor-options')){
    const q=JSON.parse(opts.body);options.push(q);
    if(mode==='slow')return old.promise;
    return json(answer(q,mode==='no-link'?{is_trainee:false,decisions:[],eligible_ids:[]}:{}));
  }
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));issued.send();return fail(422);}
  return json({});
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),role=named(form,'Participation role'),link=named(form,'Named supervisor');
const wrap=link.parentElement;
assert.match(wrap.textContent,/Grant skill to Synthetic s2/);
mode='slow';change(role,'staff');await settle();
assert.doesNotMatch(wrap.textContent,/Synthetic s1|Grant skill/);
mode='no-link';change(role,'supervisor');await settle();
assert.equal(link.value,'s1','no silent removal');
wrap.querySelectorAll('button').find(b=>b.textContent==='Clear supervisor link').click();await settle();
assert.equal(link.value,'');
old.send(fail(403));await settle();
assert.doesNotMatch(wrap.textContent,/Grant skill|Retry|Synthetic s1/);
mode='initial';
form.querySelectorAll('button').filter(b=>b.textContent==='Remove participant')[2].click();await settle();
assert.doesNotMatch(wrap.textContent,/Synthetic s2|Grant skill/);
assert.deepEqual(options.at(-1).shift.participants.map(p=>p.person_id),['p1','s1','s3']);
submit(form);await issued.promise;await settle();
assert.equal(writes.length,1);
const [changed,lead,fixed]=writes[0].payload.participants;
assert.equal(changed.participation,'supervisor');assert.equal(changed.supervisor_person_id,null);
assert.equal(changed.overtime,true);assert.equal(lead.team_lead,true);assert.equal(fixed.fixed,true);
assert.ok(form.isConnected);
""")


def test_named_move_unknown_outcome_confirms_the_same_write_and_never_substitutes(client_modules):
    run(client_modules, MOVE + r"""
const checking=hold(),sent=hold(),receipt=hold();
window.addEventListener('rota-save-checking',()=>checking.send(),{once:true});
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);
  if(path.endsWith('supervisor-options')){options.push(q);return json(answer(q));}
  if(path.endsWith('preview')){previews.push(q);return json(preview);}
  writes.push({key:opts.headers.get('Idempotency-Key'),body:q});
  if(writes.length===1)return fail(502);
  sent.send();return receipt.promise;
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form');
change(named(form,'Named supervisor'),'s1');
calculate(form);await settle();
submit(form);submit(form);await checking.promise;
assert.equal(writes.length,1);assert.ok(form.isConnected);
assert.doesNotMatch(body.textContent,/moved to the selected session/);
window.dispatchEvent(new Event('online'));await sent.promise;
assert.ok(writes[0].key);assert.deepEqual(writes[1],writes[0]);
assert.deepEqual(writes[0].body,{...previews[0],expected_fingerprint:'seen'});
assert.equal(writes[0].body.payload.supervisor_person_id,'s1');
receipt.send(json({workspace:{...workspace,revision:5,undo_change_id:'m1'},shifts:[]}));
await settle();assert.equal(form.isConnected,false);
assert.equal(body.querySelectorAll('.toast-action').filter(b=>b.textContent==='Undo').length,1);
assert.equal(options.length,1);assert.equal(writes.length,2);
""")


def test_move_keeps_open_reasons_across_time_and_unrelated_changes_and_refreshes_once(client_modules):
    run(client_modules, MOVE + r"""
let clock=Date.now();
Date.now=()=>clock;
const next=hold();
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);
  if(path.endsWith('supervisor-options')){
    options.push(q);return options.length===1?json(answer(q)):next.promise;
  }
  if(path.endsWith('preview')){previews.push(q);return json(preview);}
  writes.push(q);return fail(422);
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),choice=named(form,'Named supervisor');
const reason=form.querySelector('textarea'),detail=choice.parentElement.querySelector('details');
detail.open=true;
clock+=60000;
change(choice,'s1');change(reason,'Keep this reason');await settle();
calculate(form);await settle();
api.forgetReads(new Set());api.forgetReads(new Set(['inbox']));
api.forgetReads(new Set(['workspace']),[{scope:'workspace',id:'another'}]);await settle();
assert.equal(options.length,1);assert.equal(detail.isConnected,true);assert.equal(detail.open,true);
assert.match(form.textContent,/Not saved yet/);
assert.equal(choice.value,'s1');
assert.equal(detail.closest('[aria-live]'),null);
assert.ok(!choice.parentElement.querySelector('[aria-live]').textContent.includes('Synthetic'));
api.forgetReads(new Set(['people']));api.forgetReads(new Set(['availability']));
assert.doesNotMatch(form.textContent,/Synthetic s1|Not saved yet/);
await settle();assert.equal(options.length,2);assert.equal(choice.value,'s1');
next.send(json(answer(options[1])));await settle();
assert.equal(choice.value,'s1');assert.equal(reason.value,'Keep this reason');
calculate(form);await settle();
assert.equal(previews.length,2);assert.deepEqual(writes,[]);
""")


# What the server answers when a form reads its sessions as they are now (duty_now.ts readDuties): the rota's version and
# stage, and the sessions of those days.
ROTA_READING = r"""
const reading=path=>String(path).startsWith('/api/workspaces/w1')&&!String(path).endsWith('/lead-context');
const rotaAs=(path,{revision,shifts:now,status='draft'})=>{
  const head={...workspace,revision,status};
  return json(String(path).includes('/parts?')?{workspace_id:'w1',revision,part:'shifts',items:now,total:now.length,offset:0,limit:100,has_more:false}
    :String(path).includes('view=compact')?{workspace:head}:{workspace:head,shifts:now});
};
"""


ACCOUNT = r"""
Object.assign(ctx.me,{identity_id:'actor',department:{id:'department'},roles:['coordinator']});
let account=ctx.me,optionsAnswer=answer;
const issued=hold();
globalThis.fetch=async(path,opts={})=>{
  if(path==='/api/me')return json(account);
  if(path.startsWith('/api/time/resolve?'))return json({instant:new URLSearchParams(path.split('?')[1]).get('local')+':00Z'});
  if(path.startsWith('/api/people-picker?'))return json({
    people:people.map(({id,display_name})=>({id,name:display_name,ambiguous:false})),sharing:false,has_more:false});
  if(path.endsWith('supervisor-options')){const q=JSON.parse(opts.body);options.push(q);return json(optionsAnswer(q));}
  if(path.endsWith('preview')){previews.push(JSON.parse(opts.body));return json(preview);}
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));issued.send();return fail(422);}
  return json({});
};
const adopt=async()=>{const probe=await api.probeSession();probe.adopt();await settle();};
"""


SAVED_LINK = SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.me.roles.push('credentialer');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2')]);
const serve=globalThis.fetch,refusal=hold(),sent=hold();
const conflict=(code='SUPERVISOR_UNAVAILABLE')=>new Response(JSON.stringify({error:{code,
  message:code==='SUPERVISOR_UNAVAILABLE'?'A named supervisor cannot be kept on this session’s day. Choose another supervisor for these seats.':'Other conflict.',
  details:{seats:[{assignment_id:'seat-p1',person_id:'p1'}]}}}),{status:409,headers:{'content-type':'application/json'}});
let hidden=false;
globalThis.fetch=async(path,opts)=>{
  if(hidden&&path.endsWith('supervisor-options')){
    const q=JSON.parse(opts.body);options.push(q);
    return json(answer(q,{eligible_ids:[],decisions:[]}));
  }
  if(path.endsWith('preview')){
    previews.push(JSON.parse(opts.body));
    if(phase==='preview'){sent.send();return refusal.promise;}
    return json({...preview,impact:{counts,changes:[{kind:'changed',fields:['participants'],after:shift,
      before:{...shift,participants:shift.participants.map(p=>({...p,supervisor_person_id:null}))}}]}});
  }
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));sent.send();return refusal.promise;}
  return serve(path,opts);
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),role=named(form,'Participation role'),link=named(form,'Named supervisor');
const wrap=link.parentElement;
change(role,'staff');await settle();
assert.match(wrap.textContent,/Grant skill to Synthetic s2/);
const reads=options.length;
calculate(form);await settle();
if(phase==='command'){
  assert.match(form.textContent,/supervised by Synthetic s1/);
  submit(form);
}
await sent.promise;
const attempts=phase==='command'?1:0;
if(attempts)assert.deepEqual(writes,[{...previews[0],expected_fingerprint:'seen'}]);
"""


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_editor_masks_unavailable_saved_supervisor_until_explicit_recheck(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
hidden=true;
refusal.send(conflict());await settle();await tick(50);await tick(900);
assert.doesNotMatch(wrap.textContent,/Synthetic|Skill ends early|Grant skill/);
assert.doesNotMatch(form.textContent,/supervised by|Not saved yet|seat-p1/);
assert.match(form.textContent,/named supervisor cannot be kept.*Check supervisors again.*clear the link/i);
assert.equal(link.value,'s1');assert.equal(role.value,'staff');assert.ok(link.disabled);
assert.equal(options.length,reads);assert.equal(previews.length,1);assert.equal(writes.length,attempts);
const check=wrap.querySelectorAll('button').find(b=>b.textContent==='Check again');
assert.ok(check&&!check.closest('[hidden]'));
check.click();await settle();await tick(900);
assert.equal(options.length,reads+1);
assert.equal(previews.length,1,'checking the options does not retry the refused edit');
assert.equal(link.value,'s1');assert.equal(link.disabled,false);
assert.match(wrap.textContent,/Unavailable supervisor/);
assert.doesNotMatch(wrap.textContent,/Synthetic|Grant skill|seat-p1/);
submit(form);await settle();submit(form);await settle();
form.dispatchEvent(new Event('participants-changed'));await settle();
assert.equal(options.length,reads+1,'an unchanged roster keeps the recheck');
api.forgetReads(new Set(['people']));await settle();await tick(900);
calculate(form);await settle();submit(form);await settle();
assert.equal(previews.length,1);assert.equal(writes.length,attempts);
const rechecked=options.length;
change(link,'');await settle();
assert.equal(link.value,'');assert.equal(options.length,rechecked,'clearing the link asks nothing');
assert.equal(role.value,'staff');assert.equal(writes.length,attempts);
globalThis.fetch=serve;submit(form);await issued.promise;
assert.equal(writes.length,attempts+1);
assert.equal(writes.at(-1).payload.participants[0].supervisor_person_id,null);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_current_eligible_answer_allows_a_deliberate_retry_of_the_refused_link(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
refusal.send(conflict());await settle();
globalThis.fetch=serve;
wrap.querySelectorAll('button').find(b=>b.textContent==='Check again').click();
await settle();await tick(50);await tick(900);
assert.equal(options.length,reads+1);assert.equal(previews.length,1);assert.equal(writes.length,attempts);
assert.equal(link.value,'s1');assert.equal(link.disabled,false);
submit(form);await settle();calculate(form);await settle();await tick(900);
assert.equal(writes.length,attempts);assert.equal(previews.length,1);
const choose=chooseAgain(link);
assert.ok(choose&&!choose.closest('[hidden]'));
assert.equal(choose.getAttribute('type'),'button');
choose.focus();choose.click();await settle();await tick(900);
assert.equal(document.activeElement,link);
assert.equal(choose.isConnected,false);assert.equal(role.value,'staff');
assert.doesNotMatch(form.textContent,/Cannot keep this supervisor/);
assert.equal(previews.length,1);assert.equal(writes.length,attempts);
submit(form);await issued.promise;
assert.equal(writes.length,attempts+1);
assert.deepEqual(writes.at(-1).payload,previews[0].payload);
assert.equal(writes.at(-1).expected_fingerprint,undefined);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_refused_parked_link_blocks_only_the_matching_seat_until_revalidated(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',['p1','s3'].map(id=>({...seat(id,'trainee'),supervisor_person_id:'s1'})).concat(seat('s1')));
const serve=globalThis.fetch,refused=hold();
let restored=false;
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('supervisor-options')&&!restored){
    const q=JSON.parse(opts.body);options.push(q);
    return json(answer(q,{eligible_ids:[],decisions:[]}));
  }
  if(!restored&&path===(phase==='preview'?'/api/planner/preview':'/api/commands')){
    (phase==='preview'?previews:writes).push(JSON.parse(opts.body));refused.send();
    return new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Private detail',
      details:{seats:[{assignment_id:'seat-s3',person_id:'s3'},{assignment_id:'wrong-seat',person_id:'p1'},
        {assignment_id:'seat-p1',person_id:'hidden-person'}]}}}),{status:409,headers:{'content-type':'application/json'}});
  }
  return serve(path,opts);
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
const inspect=form.querySelectorAll('button').filter(b=>b.textContent==='Check supervisors');
const [first,second]=form.querySelectorAll('select').filter(n=>n.getAttribute('name')==='Named supervisor');
calculate(form);await settle();
if(phase==='command')submit(form);
await refused.promise;await settle();
const attempts=phase==='command'?1:0;
assert.doesNotMatch(form.textContent,/seat-s3|wrong-seat|hidden-person|Private detail/);
assert.match(second.parentElement.textContent,/Cannot keep this supervisor/);
assert.doesNotMatch(first.parentElement.textContent,/Cannot keep this supervisor/);
inspect[0].click();await settle();
submit(form);await settle();submit(form);await settle();
form.dispatchEvent(new Event('participants-changed'));await settle();
api.forgetReads(new Set(['rules']));await settle();
change(named(form,'Participation role'),'staff');await settle();await tick(50);await tick(900);
assert.match(second.parentElement.textContent,/Cannot keep this supervisor/);
inspect[1].click();await settle();await tick(900);
calculate(form);await settle();submit(form);await settle();
assert.equal(previews.length,1);assert.equal(writes.length,attempts);
restored=true;inspect[1].click();await settle();await tick(900);
submit(form);await settle();calculate(form);await settle();
assert.equal(writes.length,attempts);assert.equal(previews.length,1);
const stale=chooseAgain(second);
assert.ok(stale);assert.equal(chooseAgain(first),undefined);
inspect[0].click();await settle();stale.click();await settle();
submit(form);await settle();assert.equal(writes.length,attempts);
inspect[1].click();await settle();
chooseAgain(second).click();await settle();await tick(900);
assert.doesNotMatch(second.parentElement.textContent,/Cannot keep this supervisor/);
assert.equal(previews.length,1);
submit(form);await issued.promise;
assert.equal(writes.length,attempts+1);
assert.deepEqual(writes.at(-1).payload.participants.map(p=>p.supervisor_person_id),['s1','s1',null]);
assert.equal(writes.at(-1).expected_fingerprint,undefined);
assert.equal(writes.at(-1).payload.participants[0].participation,'staff');
""")


def test_refused_choice_cannot_be_confirmed_from_an_expired_answer(client_modules):
    run(client_modules, "const phase='command';" + SAVED_LINK + r"""
refusal.send(conflict());await settle();
wrap.querySelectorAll('button').find(b=>b.textContent==='Check again').click();await settle();
const old=chooseAgain(link);assert.ok(old);
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  return json(answer(q,{eligible_ids:['s2'],decisions:[decision('s2',true)]}));
};
api.forgetReads(new Set(['people']));await settle();
assert.equal(old.isConnected,false);assert.equal(chooseAgain(link),undefined);
assert.doesNotMatch(wrap.textContent,/Synthetic s1/);
old.click();await settle();await tick(900);
assert.equal(link.value,'s1');assert.ok(link.selectedOptions[0].disabled);
submit(form);await settle();calculate(form);await settle();
assert.equal(writes.length,attempts);assert.equal(previews.length,1);
link.value='s2';link.dispatchEvent(new Event('input',{bubbles:true}));change(link,'s2');
await settle();await tick(300);await settle();
assert.equal(link.value,'s2');
submit(form);await issued.promise;
assert.equal(writes.length,attempts+1);assert.equal(writes.at(-1).expected_fingerprint,undefined);
assert.deepEqual(writes.at(-1).payload.participants.map(p=>p.supervisor_person_id),['s2',null,null]);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_inspecting_another_row_does_not_drop_a_current_refusal(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
const other=hold(),asked=hold();
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);asked.send();return other.promise;
};
const inspect=form.querySelectorAll('button').filter(b=>b.textContent==='Check supervisors');
inspect[1].click();await asked.promise;
assert.equal(options.length,reads+1);assert.equal(options.at(-1).trainee_person_id,'s1');
refusal.send(conflict());await settle();
other.send(json(answer(options.at(-1))));await settle();
assert.match(wrap.textContent,/Cannot keep this supervisor/);
globalThis.fetch=serve;
inspect[0].click();await settle();
calculate(form);await settle();submit(form);await settle();await tick(900);
assert.deepEqual([previews.length,writes.length],[1,attempts]);
assert.ok(chooseAgain(link));
if(attempts)change(link,'');else chooseAgain(link).click();
await settle();submit(form);await issued.promise;
assert.equal(writes.length,attempts+1);
assert.equal(writes.at(-1).payload.participants[0].supervisor_person_id,attempts?null:'s1');
assert.equal(writes.at(-1).expected_fingerprint,undefined);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_unmatched_editor_refusal_explains_how_to_reload_without_identifying_a_row(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
refusal.send(new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Private name',
  details:{seats:[{assignment_id:'unknown-seat',person_id:'hidden-person'}]}}}),{status:409,headers:{'content-type':'application/json'}}));
await settle();globalThis.fetch=serve;
assert.match(form.textContent,/reopen.*session/i);
assert.doesNotMatch(form.textContent,/Check supervisors again|Private name|unknown-seat|hidden-person/);
calculate(form);await settle();submit(form);await settle();
assert.match(form.textContent,/reopen.*session/i);
assert.deepEqual([previews.length,writes.length],[1,attempts]);
""")


def test_refresh_keeps_only_an_explicit_choice_for_the_same_eligible_proposal(client_modules):
    run(client_modules, "const phase='preview';" + SAVED_LINK + r"""
refusal.send(conflict());await settle();globalThis.fetch=serve;
wrap.querySelectorAll('button').find(b=>b.textContent==='Check again').click();await settle();
chooseAgain(link).click();await settle();calculate(form);await settle();
assert.deepEqual(previews[1],previews[0]);
api.forgetReads(new Set(['rules']));await settle();
assert.equal(options.length,reads+2);
assert.equal(!!chooseAgain(link),false);
submit(form);await issued.promise;
assert.deepEqual(writes[0].payload,previews[0].payload);
assert.equal(writes[0].expected_fingerprint,undefined);
""")


def test_live_preview_reads_once_before_dispatch_and_again_after_the_reply(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');body.append(form);
const details=document.createElement('div');details.className='supervisor-options';form.append(details);
const participants=Array.from({length:150},(_,i)=>seat('staff-'+i));
let reads=0,reason='first';
const read=()=>{reads++;return {kind:'shift.update',expected_revision:4,payload:{workspace_id:'w1',participants,reason}};};
draftImpact(form,ctx,read,true);
const second=hold(),sent=hold();
globalThis.fetch=async(path,opts)=>{
  previews.push(JSON.parse(opts.body));
  if(previews.length===1)return new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Refused'}}),
    {status:409,headers:{'content-type':'application/json'}});
  sent.send();return second.promise;
};
calculate(form);await settle();
assert.match(form.textContent,/named supervisor cannot be kept/i);
await tick(50);await tick(900);
assert.equal(previews.length,1);
reads=0;reason='new';form.dispatchEvent(new Event('input'));await tick(900);await sent.promise;
assert.equal(reads,1,'preflight proposal reads for 150 participants');
reason='changed in flight';second.send(json(preview));await settle();
assert.equal(reads,2);assert.equal(previews.length,2);
assert.doesNotMatch(form.textContent,/Not saved yet/);
assert.match(form.textContent,/Values changed/);
""")


MOVE_REFUSAL = MOVE + ACCOUNT + r"""
const serve=globalThis.fetch,refused=hold();
const other={...seat('other','trainee'),supervisor_person_id:'private'};
if(where!=='unlisted')people.push({id:'other',display_name:'Other trainee'});
people.push({id:'private',display_name:'Private name'});
shifts[where==='source'?0:2].participants.push(other);
globalThis.fetch=async(path,opts)=>{
  if(path!==(phase==='preview'?'/api/planner/preview':'/api/commands'))return serve(path,opts);
  (phase==='preview'?previews:writes).push(JSON.parse(opts.body));refused.send();
  const seats=where==='mismatch'?[null,{assignment_id:'wrong',person_id:'other'},
    {assignment_id:other.id,person_id:'hidden'}]:[{assignment_id:other.id,person_id:'other'}];
  return new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Private name',
    details:{seats}}}),{status:409,headers:{'content-type':'application/json'}});
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),target=named(form,'Move to session');
const link=named(form,'Named supervisor'),reason=form.querySelector('textarea');
change(link,'s1');change(reason,'Keep this reason');
calculate(form);await settle();
if(phase==='command'){assert.match(form.textContent,/Not saved yet/);submit(form);}
await refused.promise;await settle();
const attempts=phase==='command'?1:0;
"""


@pytest.mark.parametrize('scope', ['access', 'people', 'catalogue'])
def test_blocked_move_forgets_repair_names_even_if_the_old_catalogue_remains(client_modules, scope):
    run(client_modules, f"const phase='command',where='destination',scope='{scope}';" + MOVE_REFUSAL + r"""
assert.match(form.textContent,/Other trainee/);
change(reason,'Edited reason');await settle();
api.forgetReads(new Set([scope]));
const masked=()=>{
  assert.doesNotMatch(form.textContent,/Other trainee|Private name|seat-other|Synthetic s1/);
  assert.match(form.textContent,/saved supervisor link/i);
  assert.equal(reason.value,'Edited reason');
};
masked();await settle();masked();
assert.equal(link.value,'s1');assert.equal(target.value,'new');
change(target,'old');await settle();change(target,'new');await settle();
masked();calculate(form);await settle();submit(form);await settle();masked();
assert.deepEqual([previews.length,writes.length],[1,1]);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
@pytest.mark.parametrize('where', ['source', 'destination', 'mismatch', 'unlisted'])
def test_move_refuses_a_retained_link_without_blame_or_replay(client_modules, phase, where):
    run(client_modules, f"const phase='{phase}',where='{where}';" + MOVE_REFUSAL + r"""
const check=()=>{
  assert.doesNotMatch(form.textContent,/Private name|seat-other|hidden|wrong|Choose another supervisor|Check again|Not saved yet|supervised by/i);
  if(where==='mismatch'||where==='unlisted'){
    assert.doesNotMatch(form.textContent,/Other trainee/);
    assert.match(form.textContent,/both sessions/i);
  }else{
    assert.match(form.textContent,new RegExp(where+' session','i'));
    assert.match(form.textContent,/Other trainee/);
    assert.match(form.textContent,/repair.*supervisor link/i);
  }
};
check();
assert.equal(link.value,'s1');assert.equal(reason.value,'Keep this reason');assert.equal(target.value,'new');
change(reason,'Revised reason');await tick(50);await tick(900);
check();
calculate(form);await settle();submit(form);await settle();check();
assert.equal(reason.value,'Revised reason');assert.equal(link.value,'s1');
assert.deepEqual([options.length,previews.length,writes.length],[1,1,attempts]);
globalThis.fetch=serve;
change(target,'old');await settle();
const canSwitch=where==='destination'||where==='unlisted';
if(canSwitch)change(link,'s1');
await tick(900);await settle();
assert.equal(previews.length,canSwitch?2:1);assert.equal(writes.length,attempts);
if(canSwitch)assert.equal(previews[1].payload.reason,'Revised reason');
else {check();assert.match(form.textContent,/reopen Move/i);}
if(where==='destination'){
  change(target,'new');await settle();check();
  ctx.catalogues.people=people.filter(p=>p.id!=='other');
  window.dispatchEvent(new CustomEvent('session-expired'));await settle();
  assert.doesNotMatch(form.textContent,/Other trainee|Private name/);
}
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_legacy_refusal_clear_restores_the_ordinary_picker(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2')]);
const serve=globalThis.fetch,refused=hold();
globalThis.fetch=async(path,opts)=>{
  if(path!==(phase==='preview'?'/api/planner/preview':'/api/commands'))return serve(path,opts);
  (phase==='preview'?previews:writes).push(JSON.parse(opts.body));refused.send();
  return new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Private detail',
    details:{seats:[{assignment_id:'seat-p1',person_id:'p1'}]}}}),{status:409,headers:{'content-type':'application/json'}});
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start'),link=named(form,'Named supervisor');
picker.setDateValue(start,'2026-10-06T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
calculate(form);await settle();if(phase==='command')submit(form);
await refused.promise;await settle();globalThis.fetch=serve;
assert.equal(link.value,'s1');assert.ok(link.disabled);
const warning=form.textContent;
const clearLink=link.parentElement.querySelectorAll('button').find(b=>b.textContent==='Clear supervisor link');
assert.ok(clearLink&&!clearLink.closest('[hidden]'));clearLink.focus();clearLink.click();await settle();
assert.ok(document.activeElement===link);
assert.equal(link.value,'');assert.equal(link.disabled,false);
assert.doesNotMatch(warning,/Check supervisors again|Check again|Private detail/);
assert.ok(link.options.some(o=>o.value==='s2'&&!o.disabled));assert.deepEqual(options,[]);
change(link,'s2');await settle();clearLink.click();await settle();
assert.equal(link.value,'s2');
submit(form);await issued.promise;
assert.equal(writes.at(-1).payload.participants[0].supervisor_person_id,'s2');
assert.equal(writes.at(-1).expected_fingerprint,undefined);
""")


def test_new_proposal_resumes_live_preview_after_explicit_reselection(client_modules):
    run(client_modules, "const phase='preview';" + SAVED_LINK + r"""
refusal.send(conflict());await settle();globalThis.fetch=serve;
wrap.querySelectorAll('button').find(b=>b.textContent==='Check again').click();await settle();
chooseAgain(link).click();await tick(50);await tick(900);
assert.equal(previews.length,1);
change(role,'trainee');await settle();await tick(900);
assert.equal(previews.length,2);assert.equal(previews[1].payload.participants[0].participation,'trainee');
change(role,'staff');await settle();await tick(900);
assert.equal(previews.length,2,'returning to the refused proposal still needs a manual preview');
calculate(form);await settle();
assert.deepEqual(previews[2],previews[0]);
assert.deepEqual(writes,[]);
""")


def test_move_refusal_does_not_suggest_clearing_a_required_choice(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('preview'))return serve(path,opts);
  previews.push(JSON.parse(opts.body));
  return new Response(JSON.stringify({error:{code:'SUPERVISOR_UNAVAILABLE',message:'Private detail'}}),
    {status:409,headers:{'content-type':'application/json'}});
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form');
change(named(form,'Named supervisor'),'s1');calculate(form);await settle();
assert.match(form.textContent,/named supervisor cannot be kept/i);
assert.doesNotMatch(form.textContent,/clear the link|Private detail/i);
const link=named(form,'Named supervisor');
assert.doesNotMatch(form.textContent,/choose another supervisor|choose an eligible|Choose Synthetic|repair.*Synthetic/i);
assert.equal(link.value,'s1');
change(form.querySelector('textarea'),'Keep this reason');
await tick(900);submit(form);await settle();calculate(form);await settle();
assert.equal(previews.length,1);assert.equal(writes.length,0);
assert.doesNotMatch(form.textContent,/clear the link|Private detail/i);
assert.equal(form.querySelector('textarea').value,'Keep this reason');
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_editor_keeps_a_newer_supervisor_answer_after_a_late_refusal(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
change(role,'trainee');await settle();
assert.equal(options.length,reads+1);
const fresh=wrap.querySelector('details');
assert.ok(fresh);
refusal.send(conflict());await settle();
assert.ok(fresh.isConnected);assert.equal(link.disabled,false);
assert.equal(options.length,reads+1);assert.equal(writes.length,attempts);
""")


@pytest.mark.parametrize('phase', ['preview', 'command'])
def test_editor_keeps_supervisor_options_on_an_unrelated_conflict(client_modules, phase):
    run(client_modules, f"const phase='{phase}';" + SAVED_LINK + r"""
refusal.send(conflict('OTHER_CONFLICT'));await settle();
assert.match(form.textContent,/Other conflict/);
assert.match(wrap.textContent,/Grant skill to Synthetic s2/);
assert.equal(link.disabled,false);
if(attempts)assert.match(form.textContent,/supervised by Synthetic s1/);
assert.equal(options.length,reads);assert.equal(writes.length,attempts);
""")


def test_move_only_resumes_after_verified_same_account_and_preserves_typed_values(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),choice=named(form,'Named supervisor');
assert.equal(choice.options[0].textContent,'Choose…');
change(choice,'s1');change(form.querySelector('textarea'),'Typed change');
window.dispatchEvent(new CustomEvent('session-expired'));
assert.doesNotMatch(form.textContent,/Synthetic s1/);
submit(form);await settle();assert.deepEqual(writes,[]);
await adopt();assert.equal(options.length,2);
assert.equal(choice.value,'s1');submit(form);await issued.promise;await settle();
assert.equal(writes[0].payload.reason,'Typed change');assert.equal(writes[0].payload.supervisor_person_id,'s1');
account={...account,identity_id:'different'};await adopt();
assert.doesNotMatch(form.textContent,/Synthetic s1/);
submit(form);await settle();assert.equal(writes.length,1);
""")


def test_ordinary_editor_resumes_but_never_after_account_reset_or_lost_authority(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[seat('p1')]);
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
change(named(form,'Participation role'),'trainee');
await adopt();submit(form);await issued.promise;await settle();
assert.equal(writes.length,1);assert.equal(writes[0].payload.participants[0].participation,'trainee');
account={...ctx.me,roles:['staff']};await adopt();submit(form);await settle();
assert.equal(writes.length,1);
api.clearSessionState();account=ctx.me;await adopt();submit(form);await settle();
assert.equal(writes.length,1);assert.deepEqual(options,[]);
""")


@pytest.mark.parametrize('trigger', ['people-and-rules', 'grant-undo'])
def test_move_rechecks_a_hidden_negative_decision_before_preview_or_save(client_modules, trigger):
    run(client_modules, f"const trigger='{trigger}';" + MOVE + ACCOUNT + r"""
const ordinary={id:'ordinary',name:'Other duty',definition:{}};
ctx.catalogues.assignment_types.push(ordinary);
Object.assign(shifts[1],{assignment_type_id:ordinary.id,type_snapshot:ordinary});
const serve=globalThis.fetch,next=hold();
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options')||options.length>=2)return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  return options.length===1?json(answer(q,{is_trainee:false,eligible_ids:[],decisions:[]})):next.promise;
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),target=named(form,'Move to session');
const choice=named(form,'Named supervisor'),reason=form.querySelector('textarea');
assert.ok(choice.parentElement.hidden);
change(reason,'Keep this reason');calculate(form);await settle();
api.forgetReads(new Set(['inbox']));
api.forgetReads(new Set(['workspace']),[{scope:'workspace',id:'another'}]);await settle();
assert.match(form.textContent,/Not saved yet/);
assert.equal(options.length,1);assert.equal(previews.length,1);
const invalidate=()=>{
  if(trigger==='grant-undo')window.dispatchEvent(new CustomEvent('rota-saved',{detail:{kind:'grant.undo_create'}}));
  else{api.forgetReads(new Set(['people']));api.forgetReads(new Set(['rules']));}
};
invalidate();
assert.ok(choice.parentElement.hidden);
const stalePreview=form.textContent.includes('Not saved yet');
calculate(form);await settle();submit(form);await settle();
assert.ok(choice.parentElement.hidden);
assert.deepEqual({stalePreview,reads:options.length,previews:previews.length,writes:writes.length},
  {stalePreview:false,reads:2,previews:1,writes:0});
assert.deepEqual(options[1],options[0]);
next.send(json(answer(options[1])));await settle();
assert.ok(!choice.parentElement.hidden&&choice.required&&!choice.disabled);
assert.equal(choice.value,'');assert.equal(reason.value,'Keep this reason');
calculate(form);await settle();submit(form);await settle();
assert.equal(options.length,2);assert.equal(previews.length,1);assert.deepEqual(writes,[]);
change(choice,'s1');calculate(form);await settle();
assert.equal(previews[1].payload.supervisor_person_id,'s1');
change(target,'old');await settle();calculate(form);await settle();
invalidate();await settle();
assert.match(form.textContent,/Not saved yet/);
assert.equal(options.length,2);assert.equal(previews.length,3);
assert.equal(previews[2].payload.supervisor_person_id,undefined);
change(target,'new');await settle();
assert.deepEqual(options.map(q=>q.shift_id),['new','new','new']);
assert.equal(choice.value,'');assert.equal(reason.value,'Keep this reason');
""")


def test_ordinary_large_move_skips_options_but_unknown_or_saved_supervision_requires_them(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
const [source,ordinary,configured]=shifts;
ordinary.type_snapshot={definition:{}};
ctx.catalogues.assignment_types=[{id:'type',definition:{}}];
shifts.push(...Array.from({length:1001},(_,i)=>({...ordinary,id:'large'+i,locked:true})));
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','old');await settle();
const form=document.querySelector('dialog').querySelector('form'),target=named(form,'Move to session');
assert.deepEqual(options,[]);
await adopt();calculate(form);await settle();assert.equal(previews.length,1);
assert.equal(previews[0].payload.supervisor_person_id,undefined);
api.forgetReads(new Set(['people']));api.forgetReads(null);await settle();
assert.match(form.textContent,/Not saved yet/);assert.equal(previews.length,1);assert.deepEqual(options,[]);
change(target,'new');await settle();assert.equal(options.length,1);
ctx.catalogues.assignment_types=[];change(target,'old');await settle();assert.equal(options.length,2);
account={...account,department:{id:'elsewhere'}};await adopt();change(target,'new');await settle();
submit(form);await settle();assert.equal(options.length,2);assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('live', [0, 1], ids=['initial-list', 'availability-change'])
def test_ordinary_editor_live_changes_leave_a_pending_save_alone(client_modules, live):
    run(client_modules, f'const live={live};' + SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[seat('p1')]),serve=globalThis.fetch,clock=hold();
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/time/resolve?'))await clock.promise;
  return serve(path,opts);
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
submit(form);await settle();assert.deepEqual(writes,[]);
if(live)api.forgetReads(new Set(['availability']));await settle();
clock.send();await issued.promise;await settle();
assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,4);assert.deepEqual(options,[]);
""")


def test_editor_rechecks_each_retimed_link_once_and_keeps_the_others_checked(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',['p1','s3'].map(id=>({...seat(id,'trainee'),supervisor_person_id:'s1'})).concat(seat('s1')));
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start');
const inspect=form.querySelectorAll('button').filter(b=>b.textContent==='Check supervisors');
assert.equal(options.length,1);
const retime=async day=>{
  picker.setDateValue(start,day+'T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
};
await retime('2026-10-06');
assert.match(form.textContent,/Check this link before saving/);
submit(form);await settle();assert.deepEqual(writes,[]);
assert.deepEqual(options.map(q=>q.trainee_person_id),['p1','p1']);
inspect[1].click();await settle();
assert.doesNotMatch(form.textContent,/Check this link before saving/);
const serve=globalThis.fetch,impact=hold(),asked=hold();
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('preview'))return serve(path,opts);
  previews.push(JSON.parse(opts.body));asked.send();return impact.promise;
};
calculate(form);await asked.promise;
inspect[1].click();await settle();
assert.equal(options.length,3);assert.doesNotMatch(form.textContent,/Check this link/);
impact.send(json(preview));await settle();
assert.match(form.textContent,/Not saved yet/);
inspect[1].click();inspect[1].click();await settle();
assert.match(form.textContent,/Not saved yet/);
assert.equal(options.length,3);assert.equal(previews.length,1);
globalThis.fetch=serve;
await retime('2026-10-07');
assert.match(form.textContent,/Check this link before saving/);
inspect[0].click();await settle();
assert.deepEqual(options.map(q=>q.trainee_person_id),['p1','p1','s3','s3','p1']);
// A roster edit invalidates both earlier checks, including the parked row.
change(named(form,'Participation role'),'staff');await settle();
assert.match(form.textContent,/Check this link before saving/);
submit(form);await settle();assert.deepEqual(writes,[]);
inspect[1].click();await settle();
assert.deepEqual(options.slice(5).map(q=>q.trainee_person_id),['p1','s3']);
for(const [index,label] of ['Overtime','Keep assigned'].entries()){
  const field=named(form,label),before=options.length;
  field.checked=true;field.dispatchEvent(new Event('change',{bubbles:true}));await settle();
  assert.equal(options.length,before+1);
  assert.match(form.textContent,/Check this link before saving/);
  field.dispatchEvent(new Event('change',{bubbles:true}));
  form.dispatchEvent(new Event('participants-changed'));await settle();
  assert.equal(options.length,before+1);
  inspect[index].click();await settle();inspect[index].click();await settle();
  assert.equal(options.length,before+2);
  assert.doesNotMatch(form.textContent,/Check this link before saving/);
}
assert.deepEqual(options.slice(7).map(q=>q.trainee_person_id),['s3','p1','p1','s3']);
submit(form);await issued.promise;await settle();
assert.equal(writes.length,1);
assert.ok(writes[0].payload.participants[0].overtime&&writes[0].payload.participants[0].fixed);
assert.deepEqual(writes[0].payload.participants.map(p=>p.supervisor_person_id),['s1','s1',null]);
""")


@pytest.mark.parametrize('selection', ['', 's2', 's1'], ids=['clear', 'choose-another', 'reselect-after-clear'])
def test_editor_never_transfers_a_replaced_participants_eligible_link(client_modules, selection):
    run(client_modules, f"const selection='{selection}';" + SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2')]);
const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  return json(answer(q,{eligible_ids:['s1','s2'],decisions:[decision('s1',true),decision('s2',true)]}));
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),link=named(form,'Named supervisor');
change(named(form,'Participant'),'s3');await settle();
assert.equal(options.at(-1).trainee_person_id,'s3');
assert.equal(options.at(-1).shift.participants[0].supervisor_person_id,null);
assert.equal(link.value,'s1');assert.equal(link.selectedOptions[0].textContent,'Previous supervisor');
assert.ok(link.selectedOptions[0].disabled);
calculate(form);submit(form);await settle();
assert.deepEqual(previews,[]);assert.deepEqual(writes,[]);
if(selection==='s1'){
  link.parentElement.querySelectorAll('button').find(b=>b.textContent==='Clear supervisor link').click();await settle();
  assert.equal(link.value,'');assert.equal(options.at(-1).shift.participants[0].supervisor_person_id,null);
  assert.ok(link.options.some(o=>o.value==='s1'&&!o.disabled));
}
change(link,selection);await settle();submit(form);await issued.promise;await settle();
assert.equal(writes.length,1);assert.equal(writes[0].payload.participants[0].person_id,'s3');
assert.equal(writes[0].payload.participants[0].supervisor_person_id,selection||null);
""")


def test_legacy_link_on_a_replaced_trainee_waits_for_an_explicit_clear(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1')]);
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),link=named(form,'Named supervisor');
change(named(form,'Participant'),'s3');await settle();
assert.equal(link.value,'s1');assert.equal(link.selectedOptions[0].textContent,'Previous supervisor');
submit(form);await settle();assert.deepEqual(writes,[]);
link.parentElement.querySelectorAll('button').find(b=>b.textContent==='Clear supervisor link').click();
await settle();submit(form);await issued.promise;await settle();
assert.equal(writes[0].payload.participants[0].supervisor_person_id,null);assert.deepEqual(options,[]);
""")


def test_editor_preserves_unchanged_reason_but_masks_on_real_input(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1'),seat('s2')]);
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),link=named(form,'Named supervisor');
const reason=link.parentElement.querySelector('details'),status=document.getElementById(link.id+'-status');
reason.open=true;
const announcement=status.firstChild;assert.ok(announcement&&status.textContent);
form.dispatchEvent(new Event('input'));
assert.ok(reason.isConnected&&reason.open);assert.equal(status.firstChild,announcement);
await tick(300);assert.equal(options.length,1);assert.ok(reason.isConnected&&reason.open);
const role=named(form,'Participation role');
role.value='staff';role.dispatchEvent(new Event('input',{bubbles:true}));
assert.ok(!reason.isConnected);assert.equal(status.textContent,'');
await settle();await tick(300);assert.equal(options.length,2);
""")


def test_move_pauses_focus_safely_without_stealing_it_from_sign_in(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),choice=named(form,'Named supervisor');
choice.focus();window.dispatchEvent(new Event('session-expired'));
assert.ok(choice.disabled);
assert.ok(form.contains(document.activeElement)&&!document.activeElement.disabled);
await adopt();assert.ok(form.contains(document.activeElement)&&!document.activeElement.disabled);
const signin=document.createElement('input');body.append(signin);signin.focus();
window.dispatchEvent(new Event('session-expired'));await adopt();
assert.equal(document.activeElement,signin);
""")


def test_one_failed_session_listener_cannot_prevent_adoption_or_sign_out(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
let reset=false,events=[],signouts=0;
api.onSessionChange(()=>{throw new Error('Detached form');});
api.onSessionChange(me=>events.push(me?.identity_id??null));
api.onSessionReset(()=>{throw new Error('Detached panel');});
api.onSessionReset(()=>{reset=true;});
await adopt();assert.deepEqual(events,[null,'actor']);
globalThis.fetch=async path=>{assert.equal(path,'/auth/logout');signouts++;return json({});};
assert.ok((await api.logout()).ended);
assert.ok(reset);assert.deepEqual(events,[null,'actor',null]);assert.equal(signouts,1);
""")


def test_editor_checks_staff_on_request_and_blocks_an_ineligible_retimed_link(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[seat('s1'),seat('p1')]);
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
assert.equal(options.length,0);
const buttons=form.querySelectorAll('button').filter(b=>b.textContent==='Check supervisors');
assert.equal(buttons.length,2);assert.ok(buttons.every(b=>!b.hidden));
buttons[1].click();await settle();assert.equal(options.length,1);
assert.equal(options[0].trainee_person_id,'p1');
""")
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1')]);
const serve=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);return json(answer(q,{eligible_ids:[],decisions:[]}));
};
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start');
calculate(form);await settle();
assert.equal(previews.length,1,'the server checks a retained link on an otherwise unchanged session');
picker.setDateValue(start,'2026-10-06T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
const q=options.at(-1);
const moved={start:'2026-10-06T08:00:00Z',end:'2026-10-06T12:00:00Z'};
assert.deepEqual(q,{workspace_id:'w1',expected_revision:4,shift_id:'duty',trainee_person_id:'p1',shift:{
  ...moved,assignment_type_id:'type',location_id:'lo',service_ids:['sv'],attributes:{},
  participants:shift.participants.map(({id,...p})=>({...p,...moved}))
}});
assert.deepEqual(previews.map(p=>p.payload.start),[at.start]);
submit(form);await settle();assert.deepEqual(writes,[]);
""")


def test_queued_negative_move_and_previewed_edits_do_not_rebase(client_modules):
    run(client_modules, SUPERVISION + r"""
const pending=hold(),sent=hold();
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);writes.push(q);
  if(writes.length===1){sent.send();return pending.promise;}
  return fail(409);
};
const first=api.command('shift.update',{workspace_id:'w1',shift_id:'source',participants:[seat('p1','trainee')]},undefined,4);
const edits=['draft.move','shift.create','shift.update'].map(kind=>api.command(kind,{workspace_id:'w1'},undefined,4,
  kind==='draft.move'?undefined:'seen').catch(e=>e.status));
await sent.promise;
pending.send(json({workspace:{...workspace,revision:5},shifts:[{id:'source'}],removed_shift_ids:[]}));
await first;assert.deepEqual(await Promise.all(edits),[409,409,409]);
assert.deepEqual(writes.map(w=>w.expected_revision),[4,4,4,4]);
// The same editor guard pins an ordinary unpreviewed write to its opening revision.
await assert.rejects(api.command('shift.update',{workspace_id:'w1',shift_id:'other'},undefined,4,undefined,()=>true),e=>e.status===409);
assert.equal(writes.at(-1).expected_revision,4);
""")


def test_role_edit_during_a_pending_save_guard_cancels_the_old_request(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},seat('s1')]);
const guard=hold(),entered=hold();
api.guardDraftEdits(async()=>{entered.send();return guard.promise;});
shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
const form=document.querySelectorAll('form').at(-1);
const reported=hold();
N.prototype.scrollIntoView=function(){if(form.contains(this)&&this.textContent.includes('draft changed'))reported.send();};
submit(form);await entered.promise;
change(named(form,'Participation role'),'staff');await settle();
guard.send(true);await Promise.race([reported.promise,issued.promise]);
assert.equal(options.at(-1).shift.participants[0].participation,'staff');
assert.deepEqual(writes,[]);
assert.match(form.textContent,/draft changed/);
""")


def test_move_failed_refresh_preserves_focus_and_masks_missing_people(client_modules):
    run(client_modules, MOVE + ACCOUNT + r"""
const serve=globalThis.fetch;
let denied=false;
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('supervisor-options')&&denied)return fail();
  return serve(path,opts);
};
moveAssignmentDialog(ctx,{workspace,shifts},'seat-p1','new');await settle();
const form=document.querySelector('dialog').querySelector('form'),choice=named(form,'Named supervisor');
change(choice,'s1');choice.focus();denied=true;
api.forgetReads(new Set(['workspace']),[{scope:'workspace',id:'w1'}]);await settle();
assert.equal(document.activeElement.getAttribute('aria-label'),'Retry loading supervisor options');
assert.doesNotMatch(form.textContent,/Synthetic s1|Skill ends early/);
denied=false;ctx.catalogues.people=people.filter(p=>p.id==='p1');
await retry(form,'supervisor options');
assert.equal(document.activeElement,choice);
assert.equal(choice.value,'s1');assert.equal(choice.selectedOptions[0].disabled,true);
assert.equal(choice.selectedOptions[0].textContent,'Unavailable supervisor');
assert.doesNotMatch(form.textContent,/Synthetic s1|Skill ends early/);
submit(form);await settle();assert.deepEqual(writes,[]);
""")


CHANGE_LINK = SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js');
optionsAnswer=q=>answer(q,{eligible_ids:['s1','s2'],decisions:[decision('s1',true),decision('s2',true),decision('s3',false)]});
const shift=session('duty',[{...seat('p1','trainee'),supervisor_person_id:'s1'},...['s1','s2','s3'].map(id=>seat(id))]);
const open=async()=>{shiftForm(ctx,{workspace,shifts:[shift]},shift);await settle();
  const form=document.querySelectorAll('form').at(-1);return {form,link:named(form,'Named supervisor')};};
// The shared picker sends input, then change.
const pick=(field,value)=>{field.value=value;for(const type of ['input','change'])field.dispatchEvent(new Event(type,{bubbles:true}));};
"""


def test_saving_a_supervisor_from_the_current_answer_asks_nothing_and_sends_at_once(client_modules):
    """#3816: the save waited 1.9 s for a second check of the values the list on screen already answered."""
    run(client_modules, CHANGE_LINK + r"""
const {form,link}=await open();
assert.equal(options.length,1);
pick(link,'s2');submit(form);await issued.promise;
assert.equal(options.length,1,'the answer on screen is current for these values and this revision');
assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,4);
assert.deepEqual(writes[0].payload.participants.map(p=>p.supervisor_person_id),['s2',null,null,null]);
""")


def test_an_edit_that_can_change_the_answer_asks_once_and_the_save_waits_for_it(client_modules):
    run(client_modules, CHANGE_LINK + r"""
const {form,link}=await open(),serve=globalThis.fetch,late=hold();
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);await late.promise;return json(optionsAnswer(q));
};
const role=named(form,'Participation role');
// A complete choice from a list is checked at once: no wait for typing to end (300 ms).
pick(role,'staff');await settle();
assert.equal(options.length,2);assert.equal(options[1].shift.participants[0].participation,'staff');
assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[123]/);
submit(form);await settle();assert.deepEqual(writes,[],'the save waits for the answer to the new values');
late.send();await issued.promise;
assert.equal(options.length,2,'the save shares the request on its way');
assert.equal(writes[0].payload.participants[0].participation,'staff');
""")


def test_an_edit_put_back_while_its_check_is_on_its_way_shares_that_request(client_modules):
    run(client_modules, CHANGE_LINK + r"""
const serve=globalThis.fetch,late=hold();
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);await late.promise;return json(optionsAnswer(q));
};
const {form,link}=await open(),role=named(form,'Participation role');
assert.equal(options.length,1);
change(role,'staff');change(role,'trainee');await settle();
assert.equal(options.length,1);
late.send();await settle();
assert.equal(link.value,'s1');assert.ok(!link.disabled);
""")


@pytest.mark.parametrize('case,changed', [*((case, changed) for case in ('steady', 'answered') for changed in (False, True)),
                                          ('unproven', False), ('another-rota', False), ('named', False)])
def test_an_unnamed_live_change_repeats_the_opening_check_only_when_its_inputs_may_have_moved(client_modules, case, changed):
    """#3816: the pulse of the save just made named nothing and restarted the next session's check."""
    run(client_modules, f"const phase='{case}',changed={json.dumps(changed)};" + CHANGE_LINK + ROTA_READING + r"""
const serve=globalThis.fetch,late=hold();
globalThis.fetch=async(path,opts)=>{
  if(reading(path))return rotaAs(path,{revision:5,shifts:[changed?{...shift,locked:true}:shift]});
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);if(phase!=='answered')await late.promise;return json(optionsAnswer(q));
};
const {form,link}=await open();
assert.equal(options.length,1);
const steady={steady:'w1',answered:'w1',unproven:'','another-rota':'w2',named:'w1'}[phase];
api.forgetReads(phase==='named'?new Set(['people']):null,null,false,phase==='named'?'':steady);await settle();
const kept=steady==='w1'&&phase!=='named';
assert.equal(options.length,kept?1:2);
late.send();await settle();assert.ok(!link.disabled);assert.equal(options.length,kept?1:2);
if(!kept)process.exit(0);
// The rota read behind that pulse says it moved: the kept answer ends at once, before anything else is known.
await api.request('/api/workspaces/w1?view=compact');
assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[123]/);assert.ok(link.disabled);
if(changed){
  await until(()=>/Nothing of yours is saved yet/.test(form.textContent));
  submit(form);await settle();
  assert.deepEqual(writes,[]);assert.match(form.textContent,/This session changed: its lock\. Nothing of yours is saved yet/);
  assert.doesNotMatch(link.parentElement.textContent,/Synthetic s[123]/);
}else{
  // Its own session is as it was: asked once more, at the new version, and saved there.
  await until(()=>!link.disabled);
  assert.deepEqual(options.map(q=>q.expected_revision),[4,5]);assert.equal(link.value,'s1');
  submit(form);await issued.promise;assert.deepEqual(writes.map(q=>q.expected_revision),[5]);assert.equal(options.length,2);
}
""")


@pytest.mark.parametrize('case', ['refused', 'moved', 'mismatched', 'failed', 'ineligible'])
def test_no_save_is_sent_on_a_refused_stale_or_mismatched_answer(client_modules, case):
    """The answer is reused only while it is current: any later doubt asks again, and nothing is saved meanwhile."""
    run(client_modules, f"const phase='{case}';" + CHANGE_LINK + r"""
const {form,link}=await open(),serve=globalThis.fetch;
const chosen=phase==='ineligible'?'s3':'s2';
if(phase==='ineligible'){const forced=document.createElement('option');forced.value='s3';link.append(forced);pick(link,'s3');}
else{
  pick(link,'s2');
  globalThis.fetch=async(path,opts)=>{
    if(!path.endsWith('supervisor-options'))return serve(path,opts);
    const q=JSON.parse(opts.body);options.push(q);
    if(phase==='failed')return fail();
    return json(answer(q,phase==='moved'?{expected_revision:3}:phase==='mismatched'?{trainee_person_id:'s3'}
      :{eligible_ids:['s1'],decisions:[decision('s1',true),decision('s2',false)]}));
  };
  api.forgetReads(new Set(['people']));
}
submit(form);await settle();submit(form);await settle();await tick(300);await settle();
assert.deepEqual(writes,[]);assert.equal(link.value,chosen,'the choice is kept for the person to change');
assert.equal(options.length,phase==='ineligible'?1:2);
assert.ok(form.isConnected);
""")

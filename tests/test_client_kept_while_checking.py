"""What a form shows stays while a background read it does not depend on finishes (compiled client in Node, controlled
replies and timers): a people list that loads without changing the session keeps the draft impact on screen or on its
way, while a change or a retried list checks it again; a rota's takeover choice stays editable while the overlap check
for new dates runs, then is redrawn from what it holds."""
import json

import pytest

from tests.test_client_draft_move import OPEN_REVISION, REVISION_SETUP
from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, MOVE, ROTA_READING


@pytest.mark.parametrize(('kind', 'mode'), [
    ('shift.create', 'unchanged'), ('shift.update', 'unchanged'),
    ('shift.create', 'input'), ('shift.update', 'participant'),
    ('shift.create', 'revoked'), ('shift.update', 'reset'),
])
def test_empty_save_queued_behind_refused_undo_when_people_load(client_modules, kind, mode):
    run(client_modules, f"const kind='{kind}',mode='{mode}';" + REVISION_SETUP + r"""
shifts[0].participants=[];
const respond=globalThis.fetch,listing=hold(),reported=hold();
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&path.includes('day=2026-10-06'))await listing.promise;
  return respond(path,opts);
};
""" + OPEN_REVISION + r"""
const prior=api.undoLatestDraft(workspace.id,{id:'previous',revision:4,own:true});
assert.equal((await undoSent.promise).expected_revision,4);
const proposals=[];
api.guardDraftEdits(async(k,p)=>{proposals.push([k,p]);return true;});
N.prototype.scrollIntoView=function(){if(form.contains(this)&&this.textContent)reported.send(this.textContent);};
assert.match(form.textContent,/Loading people/);
submit(form);await settle();
assert.deepEqual([previews,writes],[[],[]]);
listing.send();await settle();
assert.doesNotMatch(form.textContent,/Loading people|Retry loading the people list/);
if(mode==='input'){picker.setDateValue(field,'2026-10-06T09:00');field.dispatchEvent(new Event('input',{bubbles:true}));}
if(mode==='participant'){
  // A new row has a required, initially empty select. Model its native form validity.
  form.checkValidity=()=>!!named(form,'Participant')?.value;
  form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
  assert.equal(named(form,'Participant').value,'');
}
if(mode==='revoked')ctx.me.roles=['staff'];
if(mode==='reset')api.clearSessionState();
assert.deepEqual([proposals,writes],[[],[]]);
undoReply.send(fail(422));
await assert.rejects(prior,{code:mode==='reset'?'SESSION_CHANGED':'READ_ERROR'});
await Promise.race([reported.promise,issued.promise]);await settle();
assert.deepEqual(previews,[]);
if(mode==='unchanged'){
  assert.deepEqual(proposals.map(([k])=>k),[kind]);
  const p=proposals[0][1];
  assert.deepEqual([p.workspace_id,p.assignment_type_id,p.location_id,p.service_ids,p.participants],['w1','type','lo',['sv'],[]]);
  assert.deepEqual([p.start,p.end],['2026-10-06T08:00:00Z','2026-10-06T12:00:00Z']);
  assert.deepEqual(writes,[{kind,payload:p,expected_revision:4}],form.textContent);
  assert.equal(form.isConnected,false);
}else{
  assert.deepEqual(writes,[]);assert.ok(form.isConnected);
  assert.match(form.textContent,mode==='reset'?/signed-in account changed/i:/draft changed/i);
}
""")


@pytest.mark.parametrize('mode', ['cleared', 'renamed'])
def test_selected_row_waits_for_people_and_redraw_bubbles_change_before_settling(client_modules, mode):
    run(client_modules, f"const kind='shift.create',mode='{mode}';" + REVISION_SETUP + r"""
// The picker compares HTMLOptionElement.label, which defaults to the option text.
Object.defineProperty(N.prototype,'label',{get(){return this.getAttribute('label')||this.textContent;}});
const respond=globalThis.fetch,listing=hold();
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&path.includes('day=2026-10-06'))return listing.promise;
  return respond(path,opts);
};
shiftForm(ctx,{workspace,shifts},undefined,{shift:shifts[0]});await settle();
const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start');
form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
const person=named(form,'Participant');
change(person,'p1');await settle();assert.equal(person.selectedOptions[0].label,'Synthetic p1');
picker.setDateValue(start,'2026-10-06T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.ok(person.disabled);assert.equal(person.value,'p1');
// Save counts although the list is on its way (#4510): it waits, and is sent once the list is there and changed nothing chosen.
submit(form);await settle();
assert.doesNotMatch(form.textContent,/before saving/);assert.deepEqual(writes,[]);
const events=[];
form.addEventListener('change',()=>events.push([person.value,person.selectedOptions[0]?.label]));
form.addEventListener('participants-changed',e=>events.push(e.detail.listSettled));
listing.send(json({people:mode==='cleared'?[]:[{id:'p1',name:'Renamed participant',ambiguous:false}],sharing:false,has_more:false}));
await settle();assert.equal(person.disabled,false);
assert.deepEqual(events,[mode==='cleared'?['','Choose…']:['p1','Renamed participant'],true]);
await until(()=>writes.length||/Nothing was saved/.test(form.textContent));
if(mode==='cleared'){assert.match(form.textContent,/selection was cleared.*This changed while the people list loaded\. Nothing was saved/);assert.deepEqual(writes,[]);}
else assert.deepEqual(writes.map(w=>w.payload.participants.map(p=>p.person_id)),[['p1']]);
assert.deepEqual(previews,[]);
""")


def test_a_people_list_that_changes_nothing_keeps_the_draft_impact_and_a_retry_checks_again(client_modules):
    run(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);
form.checkValidity=form.reportValidity=()=>true;
let people=['p1'],ready=true,loaded=true;
const read=()=>{if(!loaded)throw new Error('The people list is loading.');return {kind:'shift.create',payload:{people}};};
const asks=[];
const preview=()=>({source_fingerprint:'f',impact:{counts:{added:1,removed:0,changed:0},changes:[]},
  validation:{valid:true,error_count:0,findings:[]}});
globalThis.fetch=async path=>{if(!path.includes('/api/planner/preview'))throw new Error(path);const h=hold();asks.push(h);return h.promise;};
draftImpact(form,ctx,read,true,undefined,undefined,()=>ready);
const listed=async()=>{form.dispatchEvent(new Event('participants-changed'));await settle();};
const said=()=>form.textContent;
await tick(50);await tick(900);assert.equal(asks.length,1);
// The people list finishes loading while the preview is on its way, and the session is unchanged: the preview stays.
await listed();asks[0].send(json(preview()));await settle();
assert.match(said(),/Not saved yet/);assert.doesNotMatch(said(),/Values changed/);
// Loaded again (another day's list) with the same people: the preview on screen stays, nothing is asked again.
await listed();await tick(900);
assert.equal(asks.length,1);assert.match(said(),/Not saved yet/);assert.doesNotMatch(said(),/Values changed/);
// A participant changed: the preview no longer applies and live mode calculates again.
people=['p1','p2'];await listed();assert.match(said(),/Values changed/);
await tick(900);assert.equal(asks.length,2);asks[1].send(json(preview()));await settle();assert.match(said(),/Not saved yet/);
// The list fails (the form cannot be read, not ready): the preview goes and nothing is calculated.
loaded=false;ready=false;await listed();assert.match(said(),/Values changed/);await tick(900);assert.equal(asks.length,2);
// Its retry loads the same people: nothing valid is on screen, so live mode calculates again.
loaded=true;ready=true;await listed();await tick(900);assert.equal(asks.length,3);
asks[2].send(json(preview()));await settle();assert.match(said(),/Not saved yet/);
// A change while a run is on its way is still caught by that run, then calculated again.
people=['p2'];await listed();await tick(900);assert.equal(asks.length,4);
people=['p3'];await listed();asks[3].send(json(preview()));await settle();
assert.match(said(),/Values changed during calculation/);
await tick(900);assert.equal(asks.length,5);asks[4].send(json(preview()));await settle();assert.match(said(),/Not saved yet/);
""")


CHECKED_LATER = r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);form.checkValidity=form.reportValidity=()=>true;
// Reading the form waits for the server when it looks up a clock time (`slow`).
let people=['p1'],slow=null;
const sent=[],answers=[];
const read=async()=>{const value={kind:'shift.create',payload:{people}},wait=slow;if(wait)await wait.promise;return value;};
globalThis.fetch=async(path,opts)=>{assert.ok(path.includes('/api/planner/preview'),path);sent.push(JSON.parse(opts.body).payload.people);
  const h=hold();answers.push(h);return h.promise;};
const seen={source_fingerprint:'f',impact:{counts:{added:1,removed:0,changed:0},changes:[]},validation:{valid:true,error_count:0,findings:[]}};
const edit=(...ids)=>{people=ids;form.dispatchEvent(new Event('change'));};
"""


def test_values_changed_during_a_slow_lookup_are_checked_once_it_ends(client_modules):
    run(client_modules, CHECKED_LATER + r"""
draftImpact(form,ctx,read,true);
const calcBtn=form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact');
slow=hold();const lookup=slow;
edit('p1');await tick(900);assert.ok(calcBtn.disabled);assert.deepEqual(sent,[]);
// Changed twice while the lookup waits: each pause ends at a busy button.
slow=null;edit('p2');await tick(900);edit('p3');await tick(900);assert.deepEqual(sent,[]);
lookup.send();await settle();
assert.deepEqual(sent,[['p3']],'one check, of the values now in the form');
answers[0].send(json(seen));await settle();
assert.match(form.textContent,/Not saved yet/);assert.ok(!calcBtn.disabled);
await tick(900);assert.equal(sent.length,1);
""")


def test_a_field_emptied_during_a_slow_lookup_is_not_pointed_out_by_the_check(client_modules):
    """Nobody asked for that check: it waits until the form can be sent again, and never moves the focus to the field."""
    run(client_modules, CHECKED_LATER + r"""
let whole=true,pointed=0;form.checkValidity=()=>whole;form.reportValidity=()=>{if(!whole)pointed++;return whole;};
draftImpact(form,ctx,read,true);
slow=hold();const lookup=slow;
edit('p1');await tick(900);slow=null;edit('p2');await tick(900);
whole=false;edit();lookup.send();await settle();await tick(900);
assert.equal(pointed,0);assert.deepEqual(sent,[]);
whole=true;edit('p3');await tick(900);await settle();assert.deepEqual(sent,[['p3']]);
""")


def test_a_pause_that_ends_during_the_check_of_the_same_values_asks_nothing_more(client_modules):
    run(client_modules, CHECKED_LATER + r"""
draftImpact(form,ctx,read,true);
edit('p2');form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact').click();await settle();
assert.deepEqual(sent,[['p2']]);
await tick(900);answers[0].send(json(seen));await settle();
assert.equal(sent.length,1);assert.match(form.textContent,/Not saved yet/);
""")


def test_a_form_that_must_be_reopened_during_a_slow_lookup_is_not_checked_again(client_modules):
    run(client_modules, CHECKED_LATER + r"""
let problem='';
const session={mode:'edit',sessionTarget:'the session',valid:()=>!problem,problem:()=>problem,pin:()=>{},conflict:()=>undefined,
  canCheckReceipt:()=>false,
  hold:()=>{},asked:()=>{},moved:()=>{},behind:()=>false,twin:()=>'',waiting:()=>'',asking:()=>false,sessions:()=>[]};
draftImpact(form,ctx,read,true,undefined,undefined,undefined,session);
slow=hold();const lookup=slow;
edit('p1');await tick(900);slow=null;edit('p2');await tick(900);
problem='The rota changed. Reopen the session.';form.dispatchEvent(new Event('supervisors-stale'));
lookup.send();await settle();await tick(900);
assert.deepEqual(sent,[]);assert.match(form.textContent,/Reopen the session/);
""")


def test_a_background_people_list_load_keeps_validation_and_refusal_alerts_visible(client_modules):
    run(client_modules, r"""
const {draftImpact}=await mod('draft_impact.js');
const form=document.createElement('form');main.append(form);
const sel=document.createElement('select');
sel.setAttribute('aria-label','Duty type');
form.append(sel);
let valid=false,loaded=true,people=['p1'];
Object.defineProperty(sel,'validity',{get:()=>({valid,valueMissing:false,customError:!valid}),configurable:true});
sel.validationMessage='Choose a duty type';
form.checkValidity=()=>valid;
form.reportValidity=()=>{
  if(valid){sel.removeAttribute('aria-invalid');return true;}
  sel.setAttribute('aria-invalid','true');
  return false;
};
const read=()=>{if(!loaded)throw new Error('The people list is loading.');return {kind:'shift.create',payload:{people}};};
let asks=0;
globalThis.fetch=async()=>{asks++;return new Response(JSON.stringify({error:{code:'DOUBLE_BOOKED',message:'Already on another duty',details:{findings:[]}}}),
  {status:409,headers:{'content-type':'application/json'}});};
draftImpact(form,ctx,read,true);
const listed=async()=>{form.dispatchEvent(new Event('participants-changed'));await settle();};
const calcBtn=form.querySelectorAll('button').find(b=>b.textContent==='Calculate draft impact');
const alertEl=()=>form.querySelector('.notice.error');
// Missing required field shows validation alert; background people-list load must not wipe it.
calcBtn.click();await settle();
assert.equal(alertEl()?.getAttribute('role'),'alert');
assert.match(alertEl()?.textContent||'',/Choose a duty type/);
await listed();await tick(900);
assert.equal(asks,0);
assert.match(alertEl()?.textContent||'',/Choose a duty type/);
// Also kept when read() fails while invalid.
loaded=false;await listed();await tick(900);
assert.equal(asks,0);
assert.match(alertEl()?.textContent||'',/Choose a duty type/);
// Once valid, a server refusal stays across an unchanged people-list load, and clears when participants change.
loaded=true;valid=true;calcBtn.click();await settle();
assert.equal(asks,1);
assert.equal(alertEl()?.getAttribute('role'),'alert');
assert.match(alertEl()?.textContent||'',/Already on another duty/);
await listed();await tick(900);
assert.equal(asks,1);
assert.match(alertEl()?.textContent||'',/Already on another duty/);
people=['p1','p2'];await listed();
assert.equal(alertEl(),null);
""")


def test_the_takeover_choice_stays_editable_while_new_dates_are_checked(client_modules):
    run(client_modules, r"""
const {workspaceForm}=await mod('forms.js');
const pub={id:'pub1',name:'October rota',relation:'conflict',starts_on:'2026-10-01',ends_on:'2026-11-20',
  overlap:{starts_on:'2026-11-01',ends_on:'2026-11-20'}};
const overlaps=(ends_on,latest)=>({starts_on:'2026-11-01',ends_on,publications:[pub],drafts:[],conflict:true,options:[
  {choice:'replace_from',available:true,default:true,publication_id:'pub1',starts_on:'2026-11-01',ends_on,earliest:'2026-11-01',latest}]});
let next=()=>json(overlaps('2026-12-01','2026-11-20'));
globalThis.fetch=async path=>{
  if(path.includes('copy_starts_on'))return json({previous_workspace_id:null});
  if(path.includes('/overlaps'))return next();
  return json({workspaces:[],coverage_gaps:[],has_more:false});
};
await workspaceForm(ctx,undefined,{starts_on:'2026-11-01',ends_on:'2026-12-01'});await settle();
const dialog=document.querySelector('dialog'),last=named(dialog,'Last day');
const takeover=()=>dialog.querySelectorAll('input').find(n=>n.getAttribute('aria-label')==='Takes over from');
const choose=(input,day)=>{picker.setDateValue(input,day);input.dispatchEvent(new Event('input',{bubbles:true}));};
const first=takeover();assert.ok(first,dialog.textContent);choose(first,'2026-11-10');
// The check for the new last day is on its way: the choice stays on screen and can still be changed.
const held=hold();next=()=>held.promise;change(last,'2026-11-28');await settle();
assert.ok(takeover()===first,'The takeover choice left while its dates were checked.');choose(first,'2026-11-12');
// Its answer redraws the choice with the date chosen meanwhile, which the new bounds still allow.
held.send(json(overlaps('2026-11-29','2026-11-20')));await settle();
const second=takeover();assert.ok(second&&second!==first,'The choice was not redrawn for the new dates.');assert.equal(picker.dateValue(second),'2026-11-12');
// Bounds that no longer allow it: the server's suggestion instead.
next=()=>json(overlaps('2026-11-28','2026-11-05'));change(last,'2026-11-27');await settle();
assert.equal(picker.dateValue(takeover()),'2026-11-01');choose(takeover(),'2026-11-04');
// The check is unavailable: the choice made is kept for its retry.
next=()=>fail();change(last,'2026-11-26');await settle();
assert.equal(takeover(),undefined);assert.match(dialog.textContent,/rota overlap check/);
next=()=>json(overlaps('2026-11-27','2026-11-05'));await retry(dialog,'the rota overlap check');clear(dialog);
assert.equal(picker.dateValue(takeover()),'2026-11-04');
""")


@pytest.mark.parametrize('action', ['lead', 'remove', 'create'])
@pytest.mark.parametrize('before', ['reread'])
def test_planner_actions_keep_the_revision_at_dispatch(client_modules, action, before):
    run(client_modules, f"const kind='shift.update',mode='{before}',action='{action}';" + REVISION_SETUP + r"""
const footer=[];window.addEventListener('rota-save-failed',e=>footer.push(e.detail.message));
const pw=await mod('planner_week.js'),shift=shifts[0],prior=hold(),started=hold(),received=hold();
shift.participants=[seat('p1'),seat('s2')];
workspace.validation={findings:[{shift_id:shift.id,code:'LEAD_GAP',severity:'error'}],
  coverage:[{shift_id:shift.id,required:2,scheduled:2,places_needed:2,places_filled:2,places_open:0,status:'gap'}]};
const data={workspace,shifts:[shift],wishes:[]};
const result=revision=>json({workspace:{...workspace,revision},shifts:[{id:'other'}],removed_shift_ids:[]});
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('/lead-context'))return json({workspace_revision:4,
    segments:[{enabled:true,minimum:1,maximum:1,sources:[]}],people:[{person_id:'p1',can_lead:true}]});
  if(path!=='/api/commands')return serve(path,opts);
  const q=JSON.parse(opts.body);
  if(q.kind==='workspace.undo'||q.payload.shift_id==='other'){started.send(q);return prior.promise;}
  writes.push(q);received.send();
  if(mode==='reread')return json({workspace:{id:'w1',revision:5,undo_change_id:'committed'},
    workspace_reread_required:true,delta:null,shifts:[],removed_shift_ids:[],validation:{valid:true,error_count:0}});
  return mode!=='unchanged'&&q.expected_revision===4?stale():result(q.expected_revision+1);
};
let refreshed=0;
const period={days:['2026-10-04'],page:0,unit:'week'},hooks={
  name:p=>p?.display_name||'',code:()=>'PA',details:()=>{},dnd:n=>n,editable:true,fresh:true,selected:new Set(),
  onSelect:()=>{},refresh:async()=>{refreshed++;},live:()=>data,exchange:()=>{},move:()=>{}};
if(action==='lead')pw.queueFill(workspace.id,shift.id);
main.append(pw.weekGrid(ctx,data,data.shifts,period,()=>{},hooks));await settle();
if(action==='remove'){
  // The grid delegates to the original chip target as the click bubbles.
  const more=main.querySelector('.pchip-more'),event=new Event('click',{bubbles:true});
  Object.defineProperty(event,'target',{value:more});more.dispatchEvent(event);
}
const first=mode==='other'?api.command('shift.update',{workspace_id:workspace.id,shift_id:'other'},undefined,4)
  :mode==='undo'?api.undoLatestDraft(workspace.id,{id:'previous',revision:4,own:true}):null;
if(first)assert.equal((await started.promise).expected_revision,4);
let create;
if(action==='create')create=api.command('shift.create',{workspace_id:workspace.id,...at,assignment_type_id:'type',
  location_id:'lo',service_ids:['sv'],participants:[]},undefined,4).catch(e=>e.code);
else{
  const label=action==='lead'?'Make team lead':'Remove from this session';
  const button=body.querySelectorAll('button').find(b=>b.textContent.trim()===label);
  assert.ok(button,body.textContent);button.click();
}
if(first){
  await settle();assert.deepEqual(writes,[]);
  prior.send(result(5));await first;
}
await received.promise;await settle();
assert.deepEqual(writes.map(q=>[q.kind,q.expected_revision]),[[action==='create'?'shift.create':'shift.update',4]]);
assert.equal(api.knownRevision(workspace.id),5);
if(mode==='reread'){
  assert.equal(api.savingNow(),false);assert.deepEqual(footer,[]);
  assert.doesNotMatch(body.textContent,/Saving|Rota check passed|Couldn't save|Retry/);
  assert.equal(main.querySelectorAll('.is-saving').length,0);
  if(action!=='create')assert.equal(refreshed,1);
  assert.ok(api.takeUndo());
}
if(action==='create'){if(first)assert.equal(await create,'STALE_REVISION');else assert.equal((await create).workspace.revision,5);}
else{
  if(first){
    assert.match(footer[0],/rota changed.*not saved.*latest rota.*Schedule/i);
    assert.ok(body.textContent.includes(footer[0]),body.textContent);
    assert.doesNotMatch(body.textContent,/another session changed|Retry|Reopen/i);
  }
  const p=writes[0].payload;assert.equal(p.shift_id,shift.id);
  assert.deepEqual(p.participants.map(x=>[x.person_id,x.team_lead]),action==='lead'?[['p1',true],['s2',false]]:[['s2',false]]);
}
""")


@pytest.mark.parametrize('changed', [False, True])
def test_removal_alone_guards_close_and_navigation_after_refusal(client_modules, changed):
    run(client_modules, f"const kind='shift.update',mode='stale',changed={json.dumps(changed)};" + REVISION_SETUP + r"""
const {dockLeave,dockDirty}=await mod('side_panel.js'),listing=hold(),respond=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?'))await listing.promise;
  return respond(path,opts);
};
shifts[0].participants=[seat('p1'),seat('s2')];
shiftForm(ctx,{workspace,shifts},shifts[0]);await settle();
const form=document.querySelector('form');
assert.match(form.textContent,/Loading people/);assert.equal(dockDirty(),false);
listing.send();await settle();assert.doesNotMatch(form.textContent,/Loading people/);assert.equal(dockDirty(),false);
const click=label=>{
  const b=body.querySelectorAll('button').find(b=>b.textContent.trim()===label);
  // Keep the original path even when the control removes its row in its own listener.
  const path=[];for(let n=b;n;n=n.parentElement)path.push(n);
  const event=new Event('click',{bubbles:true});Object.defineProperty(event,'target',{value:b});
  event.composedPath=()=>path;
  for(const node of path)EventTarget.prototype.dispatchEvent.call(node,event);
};
click('Remove participant');await settle();submit(form);await issued.promise;
if(!changed){
  await until(()=>!form.isConnected);
  assert.deepEqual(writes.map(w=>[w.expected_revision,w.payload.participants.map(p=>p.person_id)]),[[4,['s2']],[5,['s2']]]);
  process.exit(0);
}
await until(()=>changedWords.test(form.textContent));
assert.match(form.textContent,changedWords);
assert.deepEqual(writes[0].payload.participants.map(p=>p.person_id),['s2']);
assert.equal(dockDirty(),true);click('Cancel');assert.ok(form.isConnected);
click('Keep editing');assert.equal(dockDirty(),true);
let left=false;assert.equal(dockLeave(()=>{left=true;}),false);assert.ok(form.isConnected);assert.equal(left,false);
click('Discard changes');assert.equal(left,true);assert.ok(!form.isConnected);
""")


@pytest.mark.parametrize('mode', ['allowed', 'denied', 'chosen', 'late'])
@pytest.mark.parametrize('changed', [False, True])
def test_add_does_not_reuse_team_lead_eligibility_or_selection_after_undo(client_modules, mode, changed):
    run(client_modules, f"const kind='shift.create',mode='{mode}',changed={json.dumps(changed)};" + REVISION_SETUP + r"""
const respond=globalThis.fetch,pending=hold(),asked=hold(),leads=[];
ctx.catalogues.assignment_types[0].definition.lead={maximum:1};
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('/lead-context'))return respond(path,opts);
  const {person_ids}=JSON.parse(opts.body);
  const revision=api.knownRevision('w1')||4,after=revision>4;
  if(person_ids.length){leads.push(revision);asked.send();if(mode==='late'&&!after)await pending.promise;}
  // After Undo the answer is the opposite one.
  return json({workspace_revision:revision,segments:[{enabled:true,minimum:1,maximum:1}],
    people:person_ids.map(person_id=>({person_id,can_lead:(mode!=='denied')!==after,failures:[{message:'Not eligible '+(after?'after':'before')+' Undo'}]}))});
};
""" + OPEN_REVISION + r"""
form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
change(named(form,'Participant'),'p1');await asked.promise;await settle();
const lead=form.querySelectorAll('input').find(i=>i.closest('label')?.textContent.startsWith('Team lead'));
assert.ok(lead&&!lead.closest('label').hidden);
assert.equal(lead.disabled,mode==='denied');
if(mode==='denied')assert.match(form.textContent,/Not eligible before Undo/);
if(mode==='chosen'){lead.checked=true;lead.dispatchEvent(new Event('change',{bubbles:true}));await settle();}
await (await undo()).finish();pending.send();await settle();
if(!changed){
  // Nothing said before Undo is left; the new answer comes with the check of the new version.
  assert.doesNotMatch(form.textContent,/before Undo/);calculate(form);await settle();
  await until(()=>leads.includes(5)&&!/Checking who may lead/.test(form.textContent));
  assert.doesNotMatch(form.textContent,/before Undo|reopen/i);
  // The new answer counts. A choice made before is kept and can be taken back, never passed on as checked: the server decides.
  if(mode==='denied')assert.ok(!lead.disabled);else assert.match(form.textContent,/Not eligible after Undo/);
  assert.equal(Boolean(lead.checked),mode==='chosen');assert.equal(lead.disabled,mode!=='denied'&&mode!=='chosen');
  assert.equal(typed(),before);assert.equal(named(form,'Participant').value,'p1');assert.deepEqual(writes,[]);
  submit(form);await issued.promise;
  assert.equal(previews.at(-1).expected_revision,5,'checked before it is saved');assert.deepEqual(writes.map(w=>w.expected_revision),[5]);
  assert.equal(writes[0].payload.participants[0].team_lead,mode==='chosen');
  process.exit(0);
}
await until(()=>changedWords.test(form.textContent));
assert.match(form.textContent,changedWords);
assert.doesNotMatch(form.textContent,/Not eligible before Undo|Checking who may lead/);
assert.ok(lead.disabled);assert.equal(Boolean(lead.checked),mode==='chosen');
submit(form);await settle();calculate(form);await settle();await tick(900);
assert.equal(typed(),before);assert.equal(named(form,'Participant').value,'p1');
assert.deepEqual([writes,previews],[[],[]]);
""")


@pytest.mark.parametrize('kind', ['shift.update', 'shift.create', 'draft.move'])
@pytest.mark.parametrize('mode,changed', [('stale-inputs', False), ('stale-inputs', True), ('busy', False)])
def test_session_only_offers_retry_for_transient_refusal(client_modules, kind, mode, changed):
    run(client_modules, f"const kind='{kind}',mode='{mode}',changed={json.dumps(changed)};" + REVISION_SETUP + r"""
const respond=globalThis.fetch,resent=hold();
globalThis.fetch=async(path,opts)=>{
  if(path!=='/api/commands')return respond(path,opts);
  if(writes.length){resent.send();return respond(path,opts);}
  writes.push(JSON.parse(opts.body));issued.send();
  const code=mode==='busy'?'RULES_UPDATING':'STALE_INPUTS';
  return new Response(JSON.stringify({error:{code,message:'Check again.',details:{recoverable:true}}}),
    {status:409,headers:{'content-type':'application/json'}});
};
""" + OPEN_REVISION + r"""
form.requestSubmit=()=>submit(form);
submit(form);await issued.promise;
if(mode==='stale-inputs'&&!changed){
  await until(()=>!form.isConnected);
  assert.deepEqual(writes.map(w=>[w.expected_revision,w.expected_fingerprint]),[[4,undefined],[5,'seen']]);
  assert.deepEqual(writes[1].payload,writes[0].payload);assert.deepEqual(previews.map(q=>q.expected_revision),[5]);
  process.exit(0);
}
if(changed)await until(()=>changedWords.test(form.textContent));
await settle();
const retryButton=form.querySelectorAll('button').find(b=>b.textContent==='Retry');
assert.equal(typed(),before);assert.equal(writes.length,1);assert.equal(writes[0].expected_fingerprint,undefined);
if(mode==='busy'){
  assert.ok(retryButton);retryButton.click();await resent.promise;await settle();
  assert.deepEqual(writes,[writes[0],writes[0]]);assert.ok(!form.isConnected);
}else{
  assert.ok(!retryButton,form.textContent);
  assert.match(form.textContent,changedWords);
  submit(form);await settle();calculate(form);await settle();
  assert.equal(writes.length,1);assert.deepEqual(previews,[]);assert.ok(form.isConnected);
}
""")


def test_queued_locks_and_toolbar_undo_still_follow_own_writes(client_modules):
    run(client_modules, "const kind='shift.update',mode='unchanged';" + REVISION_SETUP + r"""
globalThis.fetch=async(path,opts)=>{
  const q=JSON.parse(opts.body);writes.push(q);
  const revision=q.expected_revision+1;
  return json({workspace:{...workspace,revision,undo_edit:{own:true,id:'change-'+revision,revision}}});
};
const lock=id=>api.command('shift.action',{action:'lock',workspace_id:workspace.id,shift_ids:[id]},undefined,4);
await Promise.all([lock('from'),lock('other'),api.undoLatestDraft(workspace.id,{id:'previous',revision:4,own:true})]);
assert.deepEqual(writes.map(q=>[q.kind,q.expected_revision]),[['shift.action',4],['shift.action',5],['workspace.undo',6]]);
assert.equal(writes[2].payload.undo_of,'change-6');
""")


@pytest.mark.parametrize('mode,changed', [*((mode, False) for mode in ('missing', 'string', 'inconsistent', 'wrong-person', 'wrong-workspace',
                                                                       'wrong-revision', 'denied', 'conflict', 'stale-inputs')),
                                          ('stale-inputs', True)])
def test_session_requires_a_matching_explicit_supervision_answer(client_modules, mode, changed):
    run(client_modules, f"const mode='{mode}',changed={json.dumps(changed)};" + MOVE + ACCOUNT + ROTA_READING + r"""
const {shiftForm}=await mod('forms.js'),serve=globalThis.fetch;
const shift=shifts[0];shift.participants=[seat('p1','trainee'),seat('s1')];
globalThis.fetch=async(path,opts)=>{
  if(reading(path))return rotaAs(path,{revision:4,shifts:[changed?{...shift,locked:true}:shift]});
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  if(mode==='denied')return fail(403);
  if(mode==='conflict'||mode==='stale-inputs')return new Response(JSON.stringify({error:{
    code:mode==='conflict'?'PLANNER_CONTEXT_CHANGED':'STALE_INPUTS',message:'Check again.',details:{recoverable:true}}}),
    {status:409,headers:{'content-type':'application/json'}});
  const invalid={missing:{supervision_configured:undefined},string:{supervision_configured:'false'},
    inconsistent:{is_trainee:true},'wrong-person':{trainee_person_id:'s1'},'wrong-workspace':{workspace_id:'other'},
    'wrong-revision':{expected_revision:3}};
  return json({...ordinaryAnswer(q),...invalid[mode]});
};
shiftForm(ctx,{workspace,shifts},shift);await settle();
const form=document.querySelector('form'),link=named(form,'Named supervisor');
// Refused every time for changed inputs, with the session as it was: asked again three times at most, then the person decides.
const followed=mode==='stale-inputs'&&!changed;
if(followed)for(let i=0;i<400&&!/keeps changing/.test(form.textContent);i++)await settle();
if(changed)for(let i=0;i<400&&!/changed: its lock/.test(form.textContent);i++)await settle();
const asked=options.length;assert.equal(asked,followed?4:1);assert.ok(link.disabled);assert.equal(link.value,'');
assert.ok(!link.options.some(o=>o.value==='s1'));
// Where the form waits for the person, Save is one way to ask again. It sends nothing before the answer is there (below).
assert.equal(form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit').disabled,!followed);
if(changed){assert.match(form.textContent,/This session changed: its lock/);assert.doesNotMatch(form.textContent,/Retry/);}
if(followed){assert.match(form.textContent,/keeps changing.*Check again/);await tick(900);await settle();assert.equal(options.length,asked,'nothing more by itself');}
calculate(form);submit(form);await settle();await tick(900);if(!followed)assert.equal(options.length,1);
assert.deepEqual([writes,previews],[[],[]]);
""")


@pytest.mark.parametrize('adding', [False, True])
def test_only_current_server_configuration_can_restore_the_dated_picker(client_modules, adding):
    run(client_modules, f"const adding={str(adding).lower()};" + MOVE + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js'),serve=globalThis.fetch,slow=hold();
const shift=shifts[0];shift.participants=[seat('p1','trainee'),seat('s1')];
ctx.catalogues.assignment_types.push({id:'other',name:'Other',definition:{supervision:{require_pairing:true}}});
ctx.catalogues.locations.push({id:'other',name:'Annex'});
ctx.catalogues.services.push({id:'sv2',name:'Extra'});
let mode='ordinary',signal;
globalThis.fetch=async(path,opts)=>{
  if(!path.endsWith('supervisor-options'))return serve(path,opts);
  const q=JSON.parse(opts.body);options.push(q);
  if(mode==='slow'){signal=opts.signal;await slow.promise;return json(ordinaryAnswer(q));}
  return json(mode==='ordinary'?ordinaryAnswer(q):mode==='staff'?answer(q,{is_trainee:false,decisions:[],eligible_ids:[]}):answer(q));
};
shiftForm(ctx,{workspace,shifts},adding?undefined:shift,{shift});await settle();
const form=document.querySelector('form');
if(adding){
  assert.deepEqual(options,[]);
  const add=()=>form.querySelectorAll('button').find(b=>b.textContent==='Add participant').click();
  add();change(named(form,'Participant'),'p1');
  add();change(form.querySelectorAll('select').filter(i=>i.getAttribute('name')==='Participant')[1],'s1');
  change(named(form,'Participation role'),'trainee');await settle();
}
const link=named(form,'Named supervisor'),ids=()=>link.options.map(o=>o.value);
assert.equal(options.length,1);assert.equal(options[0].shift_id,adding?undefined:'from');
assert.equal(options[0].shift.participants.length,2);
assert.ok(!link.disabled&&ids().includes('s3'),'explicit false overrides a configured catalogue');
mode='slow';api.forgetReads(new Set(['catalogue']));
assert.ok(link.disabled&&!ids().includes('s3'));await settle();assert.equal(options.length,2);
mode='configured';change(named(form,'Duty type'),'other');await settle();
assert.equal(options.at(-1).shift.assignment_type_id,'other');assert.ok(signal.aborted);
slow.send();await settle();assert.equal(options.length,3);
assert.equal(options.at(-1).trainee_person_id,'p1');assert.deepEqual(ids(),['','s1']);assert.equal(link.value,'');
mode='staff';change(named(form,'Location'),'other');await settle();
assert.equal(options.length,4);assert.equal(options.at(-1).shift.location_id,'other');
assert.ok(link.parentElement.hidden&&link.disabled);
mode='ordinary';api.forgetReads(new Set(['catalogue']));await settle();
assert.equal(options.length,5);assert.ok(!link.disabled&&ids().includes('s3'));
const extra=form.querySelectorAll('input').find(i=>i.value==='sv2');
extra.checked=true;extra.dispatchEvent(new Event('change',{bubbles:true}));await settle();
assert.equal(options.length,6);assert.deepEqual(options.at(-1).shift.service_ids.sort(),['sv','sv2']);
change(link,'s2');await settle();
assert.equal(options.length,6,'the answer never depends on the link chosen: no new question');
assert.ok(!link.disabled&&ids().includes('s3')&&link.value==='s2','the same current answer restores the dated picker');
const current=options.at(-1);assert.equal(current.shift.participants[0].supervisor_person_id,null);
submit(form);await issued.promise;
const {workspace_id,shift_id,...saved}=writes[0].payload;
assert.equal(saved.participants[0].supervisor_person_id,'s2');
// Everything else is the proposal the server answered, field for field.
assert.deepEqual({...saved,participants:saved.participants.map((p,i)=>i?p:{...p,supervisor_person_id:null})},current.shift);assert.equal(shift_id,current.shift_id);
""")


def test_blank_add_row_keeps_no_answers_and_can_follow_undo(client_modules):
    run(client_modules, "const kind='shift.create',mode='blank',changed=false;" + REVISION_SETUP + r"""
const respond=globalThis.fetch,leads=[];
ctx.catalogues.assignment_types[0].definition.lead={maximum:1};
globalThis.fetch=async(path,opts)=>{
  if(path.endsWith('/lead-context'))leads.push(JSON.parse(opts.body));
  return respond(path,opts);
};
""" + OPEN_REVISION + r"""
const click=label=>form.querySelectorAll('button').find(b=>b.textContent===label).click();
click('Add participant');await settle();await tick(900);
const lead=form.querySelectorAll('input').find(i=>i.closest('label')?.textContent.startsWith('Team lead'));
assert.ok(lead&&!lead.closest('label').hidden&&lead.disabled&&!lead.checked);
assert.match(lead.closest('label').textContent,/Choose a participant first/);
assert.deepEqual([leads,options,previews,writes],[[],[],[],[]]);
await (await undo()).finish();assert.doesNotMatch(form.textContent,/Reopen Add session/i);
click('Remove participant');await settle();submit(form);await issued.promise;await settle();
assert.equal(writes.length,1);assert.equal(writes[0].expected_revision,5);
assert.deepEqual(writes[0].payload.participants,[]);assert.equal(typed(),before);
""")

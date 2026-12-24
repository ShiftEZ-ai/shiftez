"""A press on Save counts although a list the form needs is still on its way (#4510): it waits for that list and then saves
once, through the same check as always, or it says beside Save why nothing was saved (compiled client in Node, controlled
replies). The one shared wait is needed_read.ts; the session form, the earlier draft and a new rota use it."""
import pytest

from tests.test_client_draft_move import REVISION_SETUP
from tests.test_client_read_recovery import run

# The session form, moved to a day whose people list has not come yet.
WAITING = "const kind='shift.update',mode='',changed=false;" + REVISION_SETUP + r"""
Object.defineProperty(N.prototype,'label',{get(){return this.getAttribute('label')||this.textContent;}});
globalThis.Option=class{constructor(label,value){const o=document.createElement('option');o.textContent=label;o.value=value;return o;}};
N.prototype.add=function(option){this.append(option);};
const respond=globalThis.fetch,lists=[hold()];
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/people-picker?')&&path.includes('day=2026-10-06')){
    const mine=lists.at(-1);if(mine.asked)lists.push(hold());
    lists.at(-1).asked=true;return lists.at(-1).promise;}
  return respond(path,opts);
};
const listed=(...ids)=>json({people:people.filter(p=>ids.includes(p.id)).map(p=>({id:p.id,name:p.display_name,ambiguous:false})),sharing:false,has_more:false});
const everyone=()=>listed(...people.map(p=>p.id));
const open=async(first=()=>{})=>{
  shiftForm(ctx,{workspace,shifts},shifts[0]);await settle();
  const form=document.querySelectorAll('form').at(-1),start=named(form,'Session start');
  await first(form);await settle();
  picker.setDateValue(start,'2026-10-06T08:00');start.dispatchEvent(new Event('change',{bubbles:true}));await settle();
  assert.ok(named(form,'Participant').disabled,'the people list is on its way');
  return form;
};
// `run` leaves out the busy button's words (loading.ts SHOW_AFTER); here they are the point.
if(!('firstChild' in N.prototype))Object.defineProperty(N.prototype,'firstChild',{get(){return this.kids[0]||null;},configurable:true});
const quiet=globalThis.setTimeout;globalThis.setTimeout=(fn,ms,...rest)=>ms===300?quiet(fn,1,...rest):quiet(fn,ms,...rest);
const save=form=>form.querySelectorAll('button').find(b=>b.getAttribute('type')==='submit');
const press=(form,name)=>{const b=form.querySelectorAll('button').find(b=>b.textContent===name);assert.ok(b,`no ${name}: `+form.textContent);b.click();};
const waits=async form=>{submit(form);await settle();assert.deepEqual(writes,[]);
  assert.ok(save(form).disabled);await until(()=>/Waiting for/.test(save(form).textContent));
  assert.match(save(form).textContent,/Waiting for the people list…/);assert.doesNotMatch(form.textContent,/before saving/);};
const nothing=async(form,words,again=true)=>{await until(()=>save(form).disabled!==again&&words.test(form.textContent));await settle();await settle();
  assert.deepEqual(writes,[]);assert.match(form.textContent,words);};
"""


@pytest.mark.parametrize('presses', [1, 2])
def test_one_press_saves_once_when_the_people_list_is_there(client_modules, presses):
    run(client_modules, WAITING + f"const presses={presses};" + r"""
const form=await open();await waits(form);
if(presses===2){submit(form);save(form).click();await settle();}
lists.at(-1).send(everyone());
await until(()=>writes.length);await until(()=>!form.isConnected);await tick(900);
assert.deepEqual(writes.map(w=>[w.kind,w.payload.start,w.payload.participants.map(p=>p.person_id)]),
  [['shift.update','2026-10-06T08:00:00Z',shifts[0].participants.map(p=>p.person_id)]]);
""")


@pytest.mark.parametrize('way', ['beside Save', 'at the list'])
def test_a_list_that_does_not_load_is_said_beside_save_and_never_saves_by_itself(client_modules, way):
    run(client_modules, WAITING + f"const way={way!r};" + r"""
const form=await open();await waits(form);
const seen=[];N.prototype.scrollIntoView=function(){seen.push(this.textContent);};
lists.at(-1).send(fail());
await nothing(form,/Couldn’t load the people list\. Nothing was saved\..*Try again/);
assert.ok(seen.some(t=>/Couldn’t load the people list\. Nothing was saved/.test(t)),'brought into view');
// Pressed again without the list: the same words at once.
submit(form);await nothing(form,/Couldn’t load the people list\. Nothing was saved/);
if(way==='beside Save')press(form,'Try again');
else{
  // The list's own box steps back while Save says it (seen in test_browser_save_waits.py); a change brings it back.
  form.dispatchEvent(new Event('input',{bubbles:true}));assert.doesNotMatch(form.textContent,/Nothing was saved/);
  await retry(form,'the people list');
}
await settle();assert.equal(lists.length,2);
lists.at(-1).send(everyone());
await nothing(form,way==='beside Save'?/Loaded\. Press “Save draft session” to save\./:/^(?!.*Loaded\. Press)/s);
assert.doesNotMatch(form.textContent,/Couldn’t load the people list/);
submit(form);await until(()=>writes.length);assert.equal(writes.length,1);
""")


def test_the_wait_has_a_limit(client_modules):
    run(client_modules, WAITING + r"""
const form=await open();await waits(form);
await tick(60_000);await nothing(form,/Couldn’t load the people list\. Nothing was saved\..*Try again/);
lists.at(-1).send(everyone());await nothing(form,/Loaded\. Press “Save draft session” to save\./);
""")


@pytest.mark.parametrize('what', ['edited', 'closed', 'right', 'account', 'own session'])
def test_the_wait_ends_without_a_save(client_modules, what):
    changed = WAITING.replace('changed=false', f"changed={'true' if what == 'own session' else 'false'}", 1)
    run(client_modules, changed + f"const what={what!r};" + r"""
const form=await open();await waits(form);
const said={edited:/This changed while the people list loaded\. Nothing was saved\. Check it, then save again/,right:/Reopen .* to continue/,
  account:/signed-in account changed/,'own session':/This session changed\. Nothing of yours is saved yet/}[what];
if(what==='edited'){const place=named(form,'Location');place.append(new Option('Other place','lo2'));change(place,'lo2');}
if(what==='closed')form.remove();
if(what==='right')ctx.me.roles=['staff'];
if(what==='account')api.clearSessionState();
if(what==='own session')window.dispatchEvent(new CustomEvent('live-changes',{detail:[{scope:'workspace',id:'w1'}]}));
// Seen at once, before the list is there; a right that went is seen with it.
// After an edit Save is there again. Another account, or this session changed by somebody else, keeps it shut.
if(what==='edited'||what==='account'||what==='own session')await nothing(form,said,what==='edited');
lists.at(-1).send(everyone());
for(let i=0;i<20;i++)await settle();
assert.deepEqual(writes,[]);if(said)assert.match(form.textContent,said);
await tick(900);for(let i=0;i<20;i++)await settle();assert.deepEqual(writes,[]);
""")


@pytest.mark.parametrize('who', ['participant', 'supervisor'])
def test_somebody_who_is_not_in_the_list_any_more_is_never_dropped_unseen(client_modules, who):
    """The list takes them out and says so at the field. A supervisor may be left empty, so nothing else would stop that save.
    (Somebody saved on this session already stays, marked, and the server decides about them as always.)"""
    run(client_modules, WAITING + f"const who={who!r};" + r"""
shifts[0].participants=[{...seat('p1'),supervisor_person_id:'s2'}];
const form=await open(form=>change(named(form,who==='participant'?'Participant':'Named supervisor'),'s3'));await waits(form);
lists.at(-1).send(listed('p1','s2'));
await nothing(form,/This changed while the people list loaded\. Nothing was saved\. Check it, then save again/);
assert.match(form.textContent,/is unavailable on .* The selection was cleared/);
""")


def test_another_session_saved_meanwhile_goes_into_the_same_save(client_modules):
    """#4470 goes on during the wait: the save carries the version its own check was made at."""
    run(client_modules, WAITING + r"""
const form=await open();await waits(form);
window.dispatchEvent(new CustomEvent('live-changes',{detail:[{scope:'workspace',id:'w1'}]}));for(let i=0;i<20;i++)await settle();
assert.deepEqual(writes,[]);assert.ok(save(form).disabled,'still waiting');
lists.at(-1).send(everyone());
await until(()=>writes.length);await settle();
assert.deepEqual(writes.map(w=>w.expected_revision),[5]);
""")


def test_a_save_with_the_list_there_waits_for_nothing(client_modules):
    run(client_modules, WAITING + r"""
const form=await open();lists.at(-1).send(everyone());await until(()=>!named(form,'Participant').disabled);
submit(form);await until(()=>writes.length);
assert.equal(writes.length,1);assert.doesNotMatch(save(form)?.textContent||'',/Waiting/);
""")


@pytest.mark.parametrize('answer', ['kept', 'fails'])
def test_the_earlier_draft_waits_the_same_way(client_modules, answer):
    run(client_modules, WAITING + f"const said={answer!r};" + r"""
const {draftContextForm}=await mod('forms.js');
const drafts=[],serving=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{if(!path.startsWith('/api/workspaces?context_before='))return serving(path,opts);const h=hold();drafts.push(h);return h.promise;};
const earlier=()=>json({workspaces:[{id:'w0',name:'Synthetic earlier',starts_on:'2026-09-01',ends_on:'2026-10-01'}],has_more:false});
let done=0;draftContextForm({...workspace,starts_on:'2026-10-01',context_draft_id:'w0'},()=>{done++;});await settle();
const form=document.querySelectorAll('form').at(-1);
submit(form);await settle();assert.deepEqual(writes,[]);
await until(()=>/Waiting for/.test(save(form).textContent));assert.match(save(form).textContent,/Waiting for earlier drafts…/);
if(said==='fails'){
  drafts[0].send(fail());await nothing(form,/Couldn’t load earlier drafts\. Nothing was saved\..*Try again/);
  press(form,'Try again');await settle();drafts[1].send(earlier());
  await nothing(form,/Loaded\. Press “Save” to save\./);submit(form);
}else drafts[0].send(earlier());
await until(()=>done);
assert.deepEqual(writes.map(w=>[w.kind,w.payload.context_draft_id]),[['workspace.context','w0']]);
""")


def test_a_new_rota_waits_for_the_drafts_of_its_new_dates(client_modules):
    run(client_modules, WAITING + r"""
const {workspaceForm}=await mod('forms.js');
const drafts=[],serving=globalThis.fetch;
globalThis.fetch=async(path,opts)=>{
  if(path.startsWith('/api/workspaces?context_before=')){const h=hold();drafts.push(h);return h.promise;}
  if(path==='/api/commands'){writes.push(JSON.parse(opts.body));return fail(422);}
  if(path.includes('/overlaps'))return json({publications:[],drafts:[]});
  if(path.includes('copy_starts_on'))return json({previous_workspace_id:null});
  if(path.startsWith('/api/workspaces'))return json({workspaces:[],coverage_gaps:[],has_more:false});
  return serving(path,opts);
};
const earlier=()=>json({workspaces:[{id:'w0',name:'Synthetic earlier',starts_on:'2026-09-01',ends_on:'2026-10-01'}],has_more:false});
await workspaceForm(ctx,undefined,{starts_on:'2026-11-01',ends_on:'2026-12-01'});await until(()=>drafts.length);
const form=document.querySelectorAll('form').at(-1),draft=named(form,'Earlier draft for checks');
drafts[0].send(earlier());await until(()=>!draft.disabled);change(named(form,'Rota name'),'Synthetic new');change(draft,'w0');
change(named(form,'First day'),'2026-11-02');await until(()=>drafts.length===2);assert.ok(draft.disabled);
submit(form);await settle();assert.deepEqual(writes,[]);
await until(()=>/Waiting for/.test(save(form).textContent));assert.match(save(form).textContent,/Waiting for earlier drafts…/);
drafts[1].send(earlier());await until(()=>writes.length);
assert.deepEqual(writes.map(w=>[w.kind,w.payload.starts_on,w.payload.context_draft_id]),[['workspace.create','2026-11-02','w0']]);
""")

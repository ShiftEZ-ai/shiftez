"""A form whose save ended without an answer: the next press asks for the receipt of exactly that save before it sends
another command (dom.ts formInto, bulk_change.ts), from the real compiled client in Node."""
import json

import pytest

from tests.test_client_read_recovery import run
from tests.test_client_session_refusals import REFUSE

# In a block of its own beside the shared harness. One form with one field. `sent` are the commands with their keys, `asked` the receipts read, `previews` the dry runs of
# a bulk form, whose fingerprint is another one each time, as after a save that changed what it is based on.
FORM = r"""
const sent=[],asked=[],shown=[];let dryRuns=0,said=[];
const failed=(status,code)=>new Response(JSON.stringify({error:{code,message:'Said by the server'}}),{status,headers:{'content-type':'application/json'}});
const saved=()=>json({record:{id:'r'+sent.length,revision:1},items:[],counts:{},count:0,staged_count:0});
let answer=saved,receipt=()=>failed(404,'RECEIPT_NOT_FOUND');
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/commands/')){asked.push(decodeURIComponent(path.slice(14)));return receipt();}
  if(path==='/api/commands'){sent.push({key:new Headers(opts.headers).get('Idempotency-Key'),...JSON.parse(opts.body)});return answer();}
  shown.push(path);return json({});
};
window.addEventListener('rota-saved',e=>said.push([e.detail.kind,e.detail.key]));
let closed=false;const bulk=kind==='bulk.apply';
dom.formInto(main,()=>{closed=true;form.remove();},()=>{},f=>{
  const note=document.createElement('textarea');f.append(note);
  return async()=>{
    if(bulk)dryRuns++;
    await api.command(kind,{person_id:'p1',private_reason:note.value},undefined,undefined,bulk?'fp-'+dryRuns:undefined);
    if(kind==='two saves')await api.command(kind,{person_id:'p2',private_reason:note.value});
  };
});
const form=main.querySelector('form'),reason=form.querySelector('textarea'),saveButton=buttonText(form,'Save');
const press=async()=>{submit(form);await until(()=>closed||!saveButton.hasAttribute('aria-busy'));};
const found=()=>json({status:'committed',result:{record:{id:'r1',revision:1},items:[],counts:{},count:0,staged_count:0}});
const unknown=()=>failed(500,'INTERNAL_ERROR');
const STORED=/^Your earlier save went through after all, so nothing was saved again\./,CHANGED=/What you changed since is not in it/;
const UNSURE=/Couldn’t confirm whether your earlier save went through: it may be saved already\. Nothing was sent now/;
const words=()=>form.querySelectorAll('.notice').map(n=>n.textContent).join(' ');
"""
KINDS = pytest.mark.parametrize('kind', ['availability.record', 'bulk.apply'])


def form(client_modules, kind, body):
    run(client_modules, f'const kind={json.dumps(kind)};' + REFUSE + '{' + FORM + body + '}')


@KINDS
def test_a_changed_press_after_a_save_that_went_through_sends_nothing(client_modules, kind):
    form(client_modules, kind, r"""
answer=unknown;change(reason,'First');await press();assert.equal(sent.length,1);assert.ok(!closed);
answer=saved;receipt=found;change(reason,'Second');await press();
assert.equal(sent.length,1);assert.deepEqual(asked,[sent[0].key],'the receipt of exactly the first press');
assert.equal(dryRuns,bulk?1:0,'no new preview either');
assert.match(words(),STORED);assert.match(words(),CHANGED);assert.ok(!closed);assert.equal(reason.value,'Second');
assert.ok(saveButton.disabled||saveButton.getAttribute('aria-disabled')==='true');
assert.deepEqual(said,[[kind,sent[0].key]],'the page learns of it as of any save');
await press();assert.equal(sent.length,1);
""")


def test_the_same_values_of_one_record_are_the_same_command_as_before(client_modules):
    form(client_modules, 'availability.record', r"""
answer=unknown;change(reason,'First');await press();
answer=saved;receipt=found;await press();
assert.ok(closed);assert.deepEqual(asked,[]);assert.equal(sent.length,2);assert.equal(sent[0].key,sent[1].key);
""")


def test_the_same_values_of_a_bulk_change_are_asked_about_before_a_new_preview(client_modules):
    form(client_modules, 'bulk.apply', r"""
answer=unknown;change(reason,'First');await press();
answer=saved;receipt=found;await press();
assert.equal(dryRuns,1);assert.equal(sent.length,1);assert.deepEqual(asked,[sent[0].key]);
assert.match(words(),STORED);assert.doesNotMatch(words(),CHANGED);
""")


@KINDS
@pytest.mark.parametrize('how', ['none', 'fails', 'refused', 'slow'])
def test_without_a_receipt_only_another_press_sends(client_modules, kind, how):
    form(client_modules, kind, f'const how={json.dumps(how)};' + r"""
answer=unknown;change(reason,'First');await press();const runs=dryRuns;
const held=hold(),later=globalThis.setTimeout,wait=window.setTimeout;
if(how==='fails')receipt=()=>{throw new TypeError('no answer');};
if(how==='refused')receipt=()=>failed(403,'FORBIDDEN');
if(how==='slow'){receipt=async()=>{await held.promise;return found();};
  window.setTimeout=(fn,ms,...rest)=>ms===api.RECEIPT_WAIT_MS?later(fn,5,...rest):wait(fn,ms,...rest);}
answer=saved;change(reason,'Second');await press();
assert.equal(asked.length,1);assert.equal(sent.length,1);assert.equal(dryRuns,runs);assert.match(words(),UNSURE);assert.ok(!closed);
if(how==='slow'){held.send();await settle();assert.deepEqual(said,[],'a receipt that comes too late changes nothing');assert.equal(sent.length,1);}
await tick(900);await settle();assert.equal(sent.length,1,'nothing is sent by itself');
await press();assert.ok(closed);assert.equal(asked.length,1);
assert.deepEqual(sent.map(q=>q.payload.private_reason),['First','Second']);assert.notEqual(sent[0].key,sent[1].key);
""")


@KINDS
def test_a_form_without_an_unconfirmed_save_asks_nothing(client_modules, kind):
    form(client_modules, kind, r"""
answer=()=>failed(422,'EDIT_INVALID');change(reason,'First');await press();change(reason,'Second');await press();
answer=()=>failed(503,'DATABASE_READ_TIMEOUT');change(reason,'Third');await press();
answer=saved;change(reason,'Fourth');await press();
assert.ok(closed);assert.deepEqual(asked,[]);assert.deepEqual(shown,[]);
assert.deepEqual(sent.map(q=>q.payload.private_reason),['First','Second','Third','Fourth'],'one request per press, nothing beside it');
""")


def test_a_receipt_never_speaks_for_a_press_that_sent_several_saves(client_modules):
    form(client_modules, 'two saves', r"""
answer=()=>sent.length===2?unknown():saved();change(reason,'First');await press();assert.equal(sent.length,2);
answer=saved;receipt=found;change(reason,'Second');await press();
assert.deepEqual(asked,[]);assert.ok(closed);assert.equal(sent.length,4);
""")


@pytest.mark.parametrize('status,code', [(401, 'SESSION_EXPIRED'), (403, 'CSRF_FAILED'), (422, 'EDIT_INVALID')])
def test_signed_in_again_the_form_says_how_to_go_on(client_modules, status, code):
    """Only a refusal for the sign-in is answered by it. It says that nothing was stored, so no receipt is asked for."""
    form(client_modules, 'availability.record', f'const status={status};let answered=()=>failed({status},{json.dumps(code)});' + r"""
answer=()=>answered();change(reason,'First');await press();const refusal=words();
dom.sessionBack();
if(status===422)assert.equal(words(),refusal);
else assert.match(words(),/^You are signed in again, and what you entered is still here\. Press “.+” to save it\.$/);
answered=saved;change(reason,'Second');await press();
assert.ok(closed);assert.deepEqual(asked,[]);assert.equal(sent.length,2);
""")


@pytest.mark.parametrize('status,code', [(403, 'CSRF_FAILED'), (409, 'STALE_REVISION'), (422, 'EDIT_INVALID')])
def test_a_refused_repeat_without_a_receipt_settles_the_first_save(client_modules, status, code):
    """The refusal of the same values asks for the receipt itself (api.ts) and says that nothing was stored. The next press
    neither asks again nor calls that same save unconfirmed."""
    form(client_modules, 'availability.record', f'const status={status},code={json.dumps(code)};' + r"""
answer=unknown;change(reason,'First');await press();
answer=()=>failed(status,code);await press();assert.equal(sent.length,2);assert.equal(sent[1].key,sent[0].key);
assert.deepEqual(asked,[sent[0].key]);assert.doesNotMatch(words(),/confirm/);
answer=saved;change(reason,'Second');await press();
assert.ok(closed);assert.equal(sent.length,3);assert.notEqual(sent[2].key,sent[0].key);assert.equal(asked.length,1);
""")


@KINDS
def test_a_save_refused_for_certain_leaves_no_question(client_modules, kind):
    """Busy, said twice: nothing was saved either time, so neither press asks for a receipt, nor does one with other values."""
    form(client_modules, kind, r"""
answer=()=>failed(503,'CATALOGUE_BUSY');change(reason,'First');await press();const busy=words();await press();
assert.ok(busy);assert.equal(words(),busy);assert.equal(sent.length,2);assert.deepEqual(asked,[]);
answer=saved;change(reason,'Second');await press();assert.ok(closed);assert.equal(sent.length,3);assert.deepEqual(asked,[]);
""")


def test_a_repeat_refused_for_the_sign_in_leaves_the_first_save_open(client_modules):
    """Signed out, the receipt cannot be read either: that settles nothing, so it is asked for once the person is back."""
    form(client_modules, 'availability.record', r"""
answer=unknown;change(reason,'First');await press();
answer=receipt=()=>failed(401,'SESSION_EXPIRED');await press();assert.equal(sent.length,2);assert.match(words(),/^Couldn’t confirm/);
answer=saved;receipt=found;change(reason,'Second');await press();
assert.ok(!closed);assert.equal(sent.length,2);assert.match(words(),STORED);assert.match(words(),CHANGED);
""")


def test_an_edit_made_while_the_save_was_under_way_counts_as_one(client_modules):
    form(client_modules, 'availability.record', r"""
const held=hold(),reached=hold();
answer=async()=>{reached.send();await held.promise;return unknown();};
change(reason,'First');submit(form);await reached.promise;change(reason,'Second');held.send();
await until(()=>!saveButton.hasAttribute('aria-busy'));
answer=saved;receipt=found;await press();
assert.equal(sent.length,1);assert.equal(asked.length,1);assert.match(words(),CHANGED);
""")


# The bulk change panel, opened on a body to review: its preview, then Apply.
PANEL = r"""
const sent=[],asked=[];let dryRuns=0,said=0;
const failed=(status,code)=>new Response(JSON.stringify({error:{code,message:'Said by the server'}}),{status,headers:{'content-type':'application/json'}});
const rows=result=>[{index:0,target_id:null,item_kind:'availability.record',result,before:{},after:{},issues:[]}];
const skippable={index:1,target_id:null,item_kind:'availability.record',result:'problem',before:{},after:{},
  issues:[{code:'CLASH',message:'Clashes',group_key:'clash',fixable_here:true,resolutions:[{id:'skip',label:'Skip'}]}]};
const done=()=>({batch_id:'b1',count:1,items:rows('changed'),counts:{changed:1},staged:null,staged_count:0,message:'Saved'});
let reply=()=>json(done()),receipt=()=>failed(404,'RECEIPT_NOT_FOUND');
globalThis.fetch=async(path,opts={})=>{
  if(path.startsWith('/api/commands/preview')){dryRuns++;return json({source_fingerprint:'fp-'+dryRuns,counts:{ready:1},items:[...rows('ready'),...(problem?[skippable]:[])],undoable:true});}
  if(path.startsWith('/api/commands/')){asked.push(decodeURIComponent(path.slice(14)));return receipt();}
  if(path==='/api/commands'){sent.push({key:new Headers(opts.headers).get('Idempotency-Key'),...JSON.parse(opts.body)});return reply();}
  return json({settings:{bulk_direct_max:0},items:[]});
};
window.addEventListener('rota-saved',()=>said++);
const {setBulkContext}=await mod('bulk.js'),{runBulk}=await mod('bulk_change.js');
setBulkContext({conditionFields:()=>[],choices:()=>undefined,permits:()=>true,labelOf:(_,id)=>id});
await runBulk({collection:'availability',noun:['leave record','leave records'],review:true,
  body:{item_kind:'availability.record',items:[{payload:{person_id:'p1'}}],reason:'Several people'}});
const panel=()=>document.querySelector('.dock-panel'),labelled=text=>panel().querySelectorAll('button').find(b=>b.textContent.trim().startsWith(text));
const press=async text=>{await until(()=>labelled(text)&&!labelled(text).disabled);labelled(text).click();await settle();await until(()=>!panel()?.textContent.includes('Applying…'));};
const unknown=()=>failed(500,'INTERNAL_ERROR'),found=()=>json({status:'committed',result:done()});
"""


@pytest.mark.parametrize('stored', [True, False])
def test_the_bulk_panel_settles_an_unconfirmed_apply_before_it_applies_other_rows(client_modules, stored):
    run(client_modules, f'const stored={json.dumps(stored)};' + REFUSE + '{const problem=true;' + PANEL + r"""
reply=unknown;await press('Apply ready rows');assert.equal(sent.length,1);
await press('Skip all');await until(()=>dryRuns===2);  // another preview: from now on it is another command
reply=()=>json(done());if(stored)receipt=found;await press('Apply ready rows');
assert.equal(sent.length,1);assert.deepEqual(asked,[sent[0].key]);
if(stored){
  assert.match(panel().textContent,/Your earlier save went through after all, so nothing was saved again\./);
  assert.ok(!labelled('Apply ready rows'));assert.equal(said,1);
}else{
  assert.match(panel().textContent,/Couldn’t confirm whether your earlier save went through/);
  await press('Apply ready rows');assert.equal(sent.length,2);assert.equal(asked.length,1);assert.notEqual(sent[1].key,sent[0].key);
}
""" + '}')


def test_the_bulk_panel_asks_no_more_once_a_refused_repeat_has_settled_it(client_modules):
    run(client_modules, REFUSE + '{const problem=false;' + PANEL + r"""
reply=unknown;await press('Apply ready rows');
reply=()=>failed(409,'STALE_PREVIEW');await press('Apply ready rows');
assert.equal(sent.length,2);assert.equal(sent[1].key,sent[0].key,'the same preview is the same command');assert.deepEqual(asked,[sent[0].key]);
await press('Preview again');assert.equal(dryRuns,2);assert.doesNotMatch(panel().textContent,/confirm/);
reply=()=>json(done());await press('Apply ready rows');
assert.equal(sent.length,3);assert.equal(asked.length,1);assert.equal(said,1);
""" + '}')


def test_the_bulk_panel_asks_nothing_without_an_unconfirmed_apply(client_modules):
    run(client_modules, REFUSE + '{const problem=false;' + PANEL + r"""
await press('Apply ready rows');assert.equal(dryRuns,1);assert.equal(sent.length,1);assert.deepEqual(asked,[]);
""" + '}')


@KINDS
@pytest.mark.parametrize('how', ['found', 'none', 'fails', 'slow'])
def test_the_question_for_the_receipt_is_one_open_save_and_never_a_failed_one(client_modules, kind, how):
    """A reload waits for its answer, and no longer than that. The question itself never counts as failed or as unsent, and
    a save its receipt confirms no longer counts as failed."""
    form(client_modules, kind, f'const how={json.dumps(how)};' + r"""
const stale=await mod('stale_bundle.js'),told=[],held=hold(),later=globalThis.setTimeout,wait=window.setTimeout;
answer=unknown;change(reason,'First');await press();
assert.ok(!api.openSaveNow());assert.equal(api.failedSaves(),1);assert.ok(api.failureStands(0));
for(const type of ['rota-save-failed','rota-save-unsent','rota-save-outlived','rota-save-settled'])window.addEventListener(type,()=>told.push(type));
receipt=async()=>{await held.promise;return how==='found'?found():how==='none'?failed(404,'RECEIPT_NOT_FOUND'):failed(503,'DATABASE_READ_TIMEOUT');};
if(how==='slow')window.setTimeout=(fn,ms,...rest)=>ms===api.RECEIPT_WAIT_MS?later(fn,400,...rest):wait(fn,ms,...rest);
answer=saved;change(reason,'Second');submit(form);await until(()=>asked.length);
assert.ok(api.openSaveNow(),'open while it is asked');assert.equal(api.unsentSaves(),0);
let gone=false,well;const reload=stale.afterSaves().then(end=>{gone=true;well=end;});
await settle();assert.ok(!gone,'the reload waits for the answer');
if(how!=='slow')held.send();
await reload;assert.ok(well,'nothing new failed meanwhile');assert.ok(!api.openSaveNow());
await until(()=>!saveButton.hasAttribute('aria-busy'));
assert.deepEqual(told,[]);assert.equal(api.failedSaves(),1);assert.equal(sent.length,1);
assert.equal(api.failureStands(0),how!=='found');
held.send();await settle();assert.ok(!api.openSaveNow());assert.equal(api.failureStands(0),how!=='found');
""")


def test_a_receipt_clears_only_the_save_it_is_for(client_modules):
    form(client_modules, 'availability.record', r"""
answer=()=>failed(422,'EDIT_INVALID');await assert.rejects(api.command('availability.record',{person_id:'p9'}));
answer=unknown;change(reason,'First');await press();assert.equal(api.failedSaves(),2);
answer=saved;receipt=found;change(reason,'Second');await press();
assert.ok(api.failureStands(0),'the refused one still stands');assert.ok(!api.failureStands(1),'the confirmed one does not');
""")


def test_the_same_command_saved_on_the_next_press_no_longer_counts_as_failed(client_modules):
    form(client_modules, 'availability.record', r"""
answer=unknown;change(reason,'First');await press();assert.ok(api.failureStands(0));
answer=saved;await press();assert.ok(closed);assert.ok(!api.failureStands(0));
""")

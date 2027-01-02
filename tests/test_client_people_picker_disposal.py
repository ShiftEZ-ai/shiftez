"""Closing a session or invitation ends its people list and searches."""
import pytest

from tests.test_client_read_recovery import run
from tests.test_client_supervisor_options import ACCOUNT, SUPERVISION


@pytest.mark.parametrize('editor', ['shift', 'invite'])
def test_only_closing_stops_a_paged_list_and_its_searches(client_modules, editor):
    setup = SUPERVISION + ACCOUNT + f"const invite={editor!r}==='invite';"
    run(client_modules, setup + r"""
const {shiftForm}=await mod('forms.js'),{inviteDialog}=await mod('accounts.js');
const {lookupFor}=await mod('picker.js');
ctx.catalogues.assignment_types[0].definition={};
const shift=session('test',[seat('p1'),seat('s1')]),serve=globalThis.fetch,reads=[];
globalThis.fetch=async(path,opts)=>{
  if(!path.startsWith('/api/people-picker?'))return serve(path,opts);
  const params=new URLSearchParams(path.split('?')[1]),answer=hold();
  reads.push({...answer,signal:opts.signal,offset:Number(params.get('offset')),query:params.get('q')});
  return answer.promise;
};
const page=(ids,has_more=false)=>json({
  people:ids.map(id=>({id,name:'Synthetic '+id})),sharing:true,has_more
});
const open=async()=>{
  if(invite)inviteDialog([],async()=>{},[]);
  else shiftForm(ctx,{workspace,shifts:[shift]},shift);
  await settle();
  const form=document.querySelectorAll('form').at(-1);
  return {form,root:form.closest(invite?'dialog':'.dock-inner'),
    field:named(form,invite?'Their staff profile':'Participant')};
};
const press=(root,text)=>root.querySelectorAll('button')
  .find(b=>b.textContent===text).click();
const old=await open();
reads[0].send(page(['p1'],true));await settle();
assert.equal(reads[1].offset,1);
old.root.dispatchEvent(new Event('input'));
press(old.form,'Cancel');press(old.root,'Keep editing');
let refused=false;
if(!invite){
  press(old.form,'Remove participant');
  const {keepDock}=await mod('side_panel.js'),shell=dom.el('div',{class:'shell'});
  const restore=keepDock(shell);document.body.append(shell);restore();
  old.form.addEventListener('rota-form-refused',()=>{refused=true;});
  submit(old.form);await settle();
  const save=old.form.querySelectorAll('button')
    .find(b=>b.getAttribute('type')==='submit');
  assert.ok(save.disabled&&!refused);
}
old.form.hidden=true;await settle();old.form.hidden=false;
assert.ok(old.form.isConnected&&!reads[1].signal.aborted);
press(old.form,'Cancel');press(old.root,'Discard changes');
assert.ok(!old.form.isConnected);
assert.ok(reads[1].signal.aborted);
const fresh=await open();
assert.equal(reads[2].offset,0);
reads[1].send(page(['late'],true));await settle();
if(!invite)assert.ok(refused,'the waiting save ended without a write');
assert.equal(reads.length,3);assert.ok(!reads[2].signal.aborted);
reads[2].send(page(['p1','s1','new']));await settle();
assert.ok(!fresh.field.disabled&&fresh.field.options.some(o=>o.value==='new'));
const lookup=lookupFor(fresh.field),search=lookup('Synthetic');
assert.equal(reads[3].query,'Synthetic');
press(fresh.form,'Cancel');
assert.ok(!fresh.form.isConnected&&reads[3].signal.aborted);
reads[3].send(fail());await assert.rejects(search,{code:'PAGE_LEFT'});
// A lookup already scheduled by the picker's debounce cannot start another read.
await lookup('Later');assert.equal(reads.length,4);
assert.deepEqual(writes,[]);
""")


def test_session_reset_stops_a_dropped_read_and_prevents_retry(client_modules):
    run(client_modules, r"""
const {peoplePickerScope}=await mod('people_picker.js'),reply=hold(),signals=[];
let finished=0;
globalThis.fetch=async(path,{signal})=>{signals.push(signal);return reply.promise;};
const scope=peoplePickerScope('workspace',undefined,undefined,()=>finished++);
const loading=scope.load('2026-10-04');
api.clearSessionState();
assert.ok(signals[0].aborted);
reply.send(Promise.reject(new TypeError('offline')));await loading;
assert.equal(scope.failed(),undefined);
assert.equal(scope.pending(),undefined);
await scope.again();await scope.load('2026-10-05');
assert.equal(signals.length,1);assert.equal(finished,0);
assert.throws(()=>scope.requireReady('2026-10-04'),/before saving/);
""")


def test_closing_after_session_fields_throw_releases_the_form(client_modules):
    run(client_modules, SUPERVISION + ACCOUNT + r"""
const {shiftForm}=await mod('forms.js'),{closeDock}=await mod('side_panel.js');
const shift=session('test',[seat('p1')]),create=document.createElement;
let form;
document.createElement=tag=>{
  const node=create(tag);
  if(tag==='form')form=new WeakRef(node);
  return node;
};
ctx.catalogues.assignment_types[0].definition={
  get fields(){throw new Error('Synthetic field error');}
};
assert.throws(()=>shiftForm(ctx,{workspace,shifts:[shift]},shift),
  /Synthetic field error/);
assert.ok(form.deref());
closeDock();flushFrames();
for(let i=0;i<5&&form.deref();i++){await new Promise(setImmediate);gc();}
assert.ok(!form.deref(),'a failed editor must be collectible before sign-out');
""")

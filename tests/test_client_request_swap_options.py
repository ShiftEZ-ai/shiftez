"""New request in the compiled client, with independent gates for form code and HTTP replies."""

import pytest

from tests.test_client_app_fragments import cut
from tests.test_client_read_recovery import run


def swap_sheet(client_modules, case):
    source = (client_modules / 'requests.js').read_text(encoding='utf-8')
    sheet = cut(source, r'\n(function newRequest\(.*?\n\})\n')
    run(client_modules, sheet + r"""
const {sessionKey,pageReadSignal,sessionChanged}=api;
const {alive,button,CAPABILITY,departmentToday,disabledWhy,el,formDialog,icon,markFields,readFailed,reportError}=dom;
const {TERMS}=await mod('terms.js'),{skeleton}=await mod('loading.js');
const {swapOptions}=await mod('swap_actions.js'),{requestSubmitLabel}=await mod('requests.js');
const reads=[],built=[];
globalThis.fetch=async path=>{
  if(path==='/api/me')return json({identity_id:'another'});
  assert.equal(path,'/api/swaps/options');
  const read=hold();reads.push(read);return read.promise;
};
const reply=async(index,id)=>{reads[index].send(json({assignments:[{assignment_id:id}]}));await settle();};
let code=hold();
const {lazy}=await mod('lazy.js'),governanceCode=lazy(()=>code.promise);
const load=async()=>{
  code.send({offerFields(_ctx,box,options,duty){
    const id=options.assignments[0].assignment_id;
    built.push([id,duty]);box.append(el('select',{name:id}));return async()=>{};
  }});
  await settle();
};
const weeklyFields=(_ctx,box)=>{box.append('Weekly fields');return async()=>{};};
const open=(mode='preset')=>{
  const kinds=[['swap','Swap a duty','swap']];
  if(mode!=='only')kinds.push(['weekly','Weekly','clock']);
  newRequest(ctx,kinds,mode==='preset'?'swap':undefined,'duty',()=>null,{});
  return document.querySelectorAll('dialog').at(-1);
};
const choose=(dialog,kind)=>{
  const input=dialog.querySelector('input[value="'+kind+'"]');input.checked=true;
  // Keep the original radio as the event bubbles through the test DOM.
  const event=new Event('change',{bubbles:true});
  Object.defineProperty(event,'target',{value:input});input.dispatchEvent(event);
};
""" + case)


@pytest.mark.parametrize('mode', ['preset', 'only'])
@pytest.mark.parametrize('first', ['options', 'code'])
def test_swap_joins_the_opening_read_in_either_order(client_modules, mode, first):
    swap_sheet(client_modules, f"const mode='{mode}',first='{first}';" + r"""
const dialog=open(mode);
await settle();assert.equal(reads.length,1);
if(first==='options')await reply(0,'initial');else await load();
assert.deepEqual(built,[]);
if(first==='options')await load();else await reply(0,'initial');
assert.equal(reads.length,1,mode+' '+first);
assert.deepEqual(built,[['initial','duty']]);
assert.ok(named(dialog,'initial'));
""")


def test_manual_swap_after_prefetch_or_refresh_and_retry_read_fresh_options(client_modules):
    swap_sheet(client_modules, r"""
const dialog=open('manual');
await settle();await reply(0,'previous');
choose(dialog,'swap');await settle();
assert.equal(reads.length,2);
reads[1].send(fail());await settle();
assert.match(dialog.textContent,/Couldn’t load the swap options/);
dialog.querySelector('.read-failed').querySelector('button').click();await settle();
assert.equal(reads.length,3);
await load();await reply(2,'retried');
assert.deepEqual(built,[['retried','duty']]);
assert.ok(named(dialog,'retried'));
dom.closeDialog(dialog);
const next=open('manual');await settle();
api.readAfresh();choose(next,'swap');await settle();
assert.equal(reads.length,5);
await reply(4,'fresh');await reply(3,'previous');
assert.deepEqual(built,[['retried','duty'],['fresh','duty']]);
assert.ok(named(next,'fresh'));
""")


@pytest.mark.parametrize('action', ['change', 'close', 'leave', 'switch'])
def test_stale_swap_does_not_start_fields(client_modules, action):
    swap_sheet(client_modules, f"const action='{action}';" + r"""
const dialog=open();await settle();await reply(0,'stale');
if(action==='change')choose(dialog,'weekly');
if(action==='close')dom.closeDialog(dialog);
if(action==='leave')api.leavePage();
if(action==='switch')(await api.probeSession()).adopt();
await load();
assert.deepEqual(built,[]);
assert.equal(reads.length,1);
if(action==='change')assert.match(dialog.textContent,/Weekly fields/);
""")


def test_late_options_error_does_not_replace_another_kind(client_modules):
    swap_sheet(client_modules, r"""
const dialog=open();await load();choose(dialog,'weekly');
reads[0].send(fail());await settle();
assert.match(dialog.textContent,/Weekly fields/);
assert.equal(dialog.querySelector('.read-failed'),null);
""")


def test_form_code_failure_handles_late_options_rejection_and_retries(client_modules):
    swap_sheet(client_modules, r"""
const dialog=open();await settle();
code.send(Promise.reject(new Error('Form unavailable')));await settle();
const error=dialog.querySelector('.read-failed');assert.ok(error);
reads[0].send(fail());await settle();
assert.equal(dialog.querySelector('.read-failed'),error);
code=hold();error.querySelector('button').click();await settle();
assert.equal(reads.length,2);
await reply(1,'recovered');await load();
assert.deepEqual(built,[['recovered','duty']]);
assert.ok(named(dialog,'recovered'));
""")

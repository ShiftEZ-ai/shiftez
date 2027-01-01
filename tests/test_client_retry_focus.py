"""Exercise the shared read-failure buttons in the compiled client with controlled reads and DOM changes."""
from tests.test_client_read_recovery import run


def test_obsolete_retry_buttons_leave_the_live_read_alone(client_modules):
    run(client_modules, r"""
const pending=hold(),path='/api/people',error=new Error('Offline');
let reads=0,calls=0,recovery;
globalThis.fetch=()=>++reads===1?pending.promise:Promise.resolve(json({fresh:true}));
const live=api.background(path),again=()=>{calls++;recovery=api.get(path);};
const results=[];
for(const make of [
  ()=>dom.failedNote('Check failed.',error,again),
  ()=>dom.unavailableNote('people',error,{retry:again}),
  ()=>dom.unavailableNote('people',error,{retry:again,stale:true}),
]){
  const host=dom.el('div'),note=make(),button=note.querySelector('button');
  host.append(note);main.replaceChildren(host);
  for(const node of [host,note,button]){
    const parent=node.parentElement;
    node.replaceWith('New content');button.click();
    results.push([calls,api.get(path)===live]);
    parent.replaceChildren(node);
  }
}
assert.deepEqual(results,Array(9).fill([0,true]));
assert.equal(reads,1);
// The mounted Retry still starts afresh before invoking its callback.
main.querySelector('button').click();
assert.equal(calls,1);assert.equal(reads,2);
assert.deepEqual(await recovery,{fresh:true});
pending.send(json({people:[]}));assert.deepEqual(await live,{people:[]});
api.leavePage();
""")


def test_retry_focus_follows_only_the_current_load(client_modules):
    run(client_modules, r"""
const {getEventListeners}=await import('node:events'),{READ_TIMEOUT}=await mod('loading.js');
globalThis.setTimeout=window.setTimeout;globalThis.clearTimeout=window.clearTimeout;
const watches=new Set();
globalThis.MutationObserver=class{
  constructor(run){this.run=run;this.targets=new Set();}
  observe(node){this.targets.add(node);watches.add(this);}
  disconnect(){watches.delete(this);}
};
const changed=node=>{for(const w of [...watches])if(w.targets.has(node))w.run();};
const waiting=(n,page=api.pageReadSignal())=>assert.deepEqual([
  watches.size,[...timers.values()].filter(t=>t.ms===2*READ_TIMEOUT).length,getEventListeners(page,'abort').length
],[n,n,n]);
const failed=run=>dom.readFailed('people',new Error('Offline'),run,'people');
const press=host=>{const b=host.querySelector('button');b.focus();b.click();};
const host=dom.el('div'),loaded=()=>host.replaceChildren('Ready');
host.append(failed(()=>host.replaceChildren(failed(loaded))));
main.append(host);press(host);
assert.ok(document.activeElement===host.querySelector('button'));waiting(0);
press(host);assert.ok(document.activeElement===host);waiting(0);
host.replaceChildren(failed(()=>host.replaceWith('Replaced')));press(host);waiting(0);
main.append(host);host.replaceChildren(failed(()=>api.leavePage()));press(host);waiting(0);
host.replaceChildren(failed(()=>{}));press(host);waiting(1);
host.replaceChildren(failed(loaded));changed(host);waiting(0);
assert.ok(document.activeElement===host.querySelector('button'));
press(host);assert.ok(document.activeElement===host);waiting(0);
for(const end of ['loaded','moved','replaced','left','expired']){
  const page=api.pageReadSignal(),busy=dom.el('div',{class:'loading','aria-busy':'true'});
  host.replaceChildren(failed(()=>host.replaceChildren(busy)));main.replaceChildren(host);
  press(host);changed(host);waiting(1);
  if(end==='moved')main.focus();
  if(end==='replaced'){host.replaceWith('New content');changed(main);}
  if(end==='left')api.leavePage();
  if(end==='expired')await tick(2*READ_TIMEOUT);
  if(!['loaded','moved'].includes(end))waiting(0,page);
  loaded();changed(host);waiting(0,page);
  assert.equal(document.activeElement===host,end==='loaded');
  if(end==='moved')assert.ok(document.activeElement===main);
}
""")

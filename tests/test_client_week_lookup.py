"""Late answers to the Rules week map, using real page reads and a virtual clock."""
import pytest

from .client_clock import CLOCK
from .test_client_which_rule import FIRST, PAGE, drawn

LOOKUP = PAGE + CLOCK + r"""
import assert from 'node:assert/strict';
ctx.catalogues.services=[{id:'c',name:'Clinic One'}];
list.groups=rows=>rows.length?[{name:'',rows}]:[];
const requests=[];
globalThis.fetch=(path,{signal})=>new Promise((resolve,reject)=>{
  requests.push({path,signal,resolve,reject});
  signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
});
const turn=()=>new Promise(resolve=>setImmediate(resolve));
async function timeout(request){
  virtualClock=true;setTimeout(()=>{},0);
  await until('read timeout',()=>request.signal.aborted);virtualClock=false;await turn();
}
async function answer(request,id){
  request.resolve(Response.json({days:[{day:entries.day,lines:[{line_id:id,state:'active'}],incomplete:[]}]}));
  await turn();
}
async function partial(request){
  let stream;
  const response=new Response(new ReadableStream({start(controller){stream=controller;}}));
  request.signal.addEventListener('abort',()=>stream.error(request.signal.reason),{once:true});
  request.resolve(response);await turn();assert.ok(response.bodyUsed);
  stream.enqueue(new TextEncoder().encode('{"days":['));
  return stream;
}
function redraw(){body.replaceChildren(week.weekMap(ctx,desk,shown));}
function buildPage(){
  const page=document.createElement('div');dom.buildingPage(page);
  page.append(week.weekMap(ctx,desk,shown));return page;
}
function mount(page){body.replaceChildren(page);dom.buildingPage(null);}
const side=()=>body.querySelector('.wr-week-side'),button=text=>body.querySelectorAll('button').find(b=>b.textContent===text);
const person=()=>button('A person').click(),clinic=()=>button('A clinic').click();
function choose(value){const s=body.querySelector('select');s.value=value;s.dispatchEvent(new Event('change'));}
const rules=()=>side().querySelectorAll('.wr-item-name').map(n=>n.querySelector('bdi').textContent);
redraw();
assert.deepEqual(rules(),['First rule','Second rule']);
person();
assert.equal(requests[0].path,asks('a',entries.day,'days=7'));
"""

CASES = {
    'kept-before-mount': r"""
await answer(requests[0],'first');
const page=await api.keptReads(async()=>buildPage(),()=>{});
assert.equal(requests.length,1);
mount(page);
assert.deepEqual(rules(),['First rule']);
""",
    'failure-before-mount': r"""
await answer(requests[0],'first');
const page=buildPage();
const stream=await partial(requests[1]);stream.error(new TypeError('offline'));await turn();
mount(page);assert.ok(button('Retry'));
button('Retry').click();await answer(requests[2],'second');
assert.deepEqual(rules(),['Second rule']);
""",
    'retry-focus': r"""
// Deliver the sidebar mutation to the same observer that the Retry control installed.
let watch;
globalThis.MutationObserver=class{
  constructor(run){this.run=run;}
  observe(host){this.host=host;watch=this;}
  disconnect(){watch=null;}
};
requests[0].reject(new TypeError('offline'));await turn();
const retry=button('Retry');retry.focus();retry.click();
requests[1].reject(new TypeError('offline'));await turn();
assert.ok(watch.host===side());watch.run();
assert.ok(document.activeElement===button('Retry')&&document.activeElement!==retry);
button('Retry').click();await answer(requests[2],'no-match');
assert.ok(watch.host===side());watch.run();
assert.ok(document.activeElement===side());
assert.equal(timers.size,0);
""",
    'leave-during-body': r"""
const {getEventListeners}=await import('node:events');
for(const leave of [api.leavePage,api.clearSessionState]){
  const request=requests.at(-1),signal=api.pageReadSignal(),old=side(),before=old.textContent;
  await partial(request);body.replaceChildren();leave();await turn();
  assert.equal(request.signal.aborted,true);
  assert.equal(getEventListeners(signal,'abort').length,0);
  assert.equal(timers.size,0);
  assert.equal(old.textContent,before);
  if(leave===api.leavePage)redraw();
}
""",
    'abandoned-before-mount': r"""
await answer(requests[0],'first');
const abandoned=buildPage();api.readAfresh();
const page=buildPage();
await answer(requests[1],'first');
assert.match(abandoned.textContent,/Finding the rules/);
await answer(requests[2],'second');
mount(page);assert.deepEqual(rules(),['Second rule']);
""",
    'ordinary': r"""
await answer(requests[0],'first');
assert.deepEqual(rules(),['First rule']);
choose('b');await answer(requests[1],'second');
assert.deepEqual(rules(),['Second rule']);
clinic();assert.deepEqual(rules(),['First rule','Second rule']);
person();assert.equal(requests.length,2);
assert.deepEqual(rules(),['Second rule']);
""",
    'timeout-in-clinic': r"""
clinic();const before=side().textContent;
await timeout(requests[0]);
const after=side().textContent;
person();assert.deepEqual([after,requests.length],[before,2]);
await answer(requests[1],'first');
assert.deepEqual(rules(),['First rule']);
""",
    'return-while-pending': r"""
clinic();person();assert.equal(requests.length,1);
await answer(requests[0],'second');
assert.deepEqual(rules(),['Second rule']);
""",
    'late-success': r"""
clinic();const before=side();
await answer(requests[0],'second');
assert.ok(side()===before);
person();assert.equal(requests.length,2);
await answer(requests[1],'first');
assert.deepEqual(rules(),['First rule']);
""",
    'retry': r"""
await timeout(requests[0]);
assert.ok(side().textContent.includes((await load('loading')).timedOutWords()));
const retry=button('Retry');retry.click();
assert.equal(requests.length,2);
assert.match(side().textContent,/Finding the rules/);
await answer(requests[1],'second');
assert.deepEqual(rules(),['Second rule']);
clinic();retry.click();assert.equal(requests.length,2);
assert.deepEqual(rules(),['First rule','Second rule']);
""",
    'leave-after-failure': r"""
requests[0].reject(new TypeError('offline'));await turn();
assert.ok(button('Retry'));
clinic();person();assert.equal(requests.length,2);
await answer(requests[1],'first');
assert.deepEqual(rules(),['First rule']);
""",
    'same-person-again': r"""
choose('b');api.readAfresh();choose('a');
assert.deepEqual(requests.map(r=>r.path),['a','b','a'].map(p=>asks(p,entries.day,'days=7')));
await answer(requests[2],'first');
await answer(requests[0],'second');
requests[1].reject(new TypeError('offline'));await turn();
assert.deepEqual(rules(),['First rule']);
""",
    'late-failure': r"""
choose('b');api.readAfresh();choose('a');
requests[0].reject(new TypeError('offline'));await turn();
assert.match(side().textContent,/Finding the rules/);
await answer(requests[1],'first');
await answer(requests[2],'second');
assert.deepEqual(rules(),['Second rule']);
""",
    'redraw-and-sign-out': r"""
const previous=body.querySelector('.wr-week');redraw();assert.equal(requests.length,1);
await answer(requests[0],'first');
assert.deepEqual(rules(),['First rule']);
assert.match(previous.textContent,/Finding the rules/);
choose('b');api.clearSessionState();redraw();
await turn();assert.deepEqual(rules(),['First rule','Second rule']);
person();assert.equal(requests.length,3);
await answer(requests[2],'second');
assert.deepEqual(rules(),['Second rule']);
""",
}


@pytest.mark.parametrize('script', CASES.values(), ids=CASES.keys())
def test_week_lookup(client_modules, tmp_path, script):
    entries = [{'id': key, 'name': f'{key.title()} rule', 'rule': {'definition': {'rule': {'lines': [{'id': key}]}}}}
               for key in ('first', 'second')]
    people = [{'id': key, 'display_name': f'Person {key}', 'active': True} for key in ('a', 'b')]
    drawn(client_modules, LOOKUP + script + 'console.log("true");process.exit(0);', tmp_path,
          entries={'entries': entries, 'day': FIRST}, people=people)

"""Operator plan disclosure against the real client request and display helpers."""
import json
import subprocess

from tests.test_client_agent_access import AGENT_DOM


def test_operator_plan_snapshot(client_modules):
    module = json.dumps((client_modules / "platform_entitlements.js").as_uri())
    script = AGENT_DOM + f"const {{planUsage}} = await import({module});" + r"""
import assert from 'node:assert/strict';
const path = '/api/platform/organisations/selected/entitlements';
const reads = [];
globalThis.fetch = (url, options) => new Promise(resolve => {
  reads.push({url, method:options.method, answer:(body,status=200) => resolve(Response.json(body,{status}))});
});
const view = planUsage('selected', path);
document.body.append(view);
const toggle = open => { view.open = open; view.dispatchEvent(new Event('toggle')); };
const quota = (used,limit,remaining) => ({used,limit,remaining});
const sample = {
  organisation_id:'selected',paused:true,today:'2026-10-30',status:'trial_ended',
  job_period_starts_on:'2026-09-30',job_period_ends_on:'2026-10-31',
  subscription:{id:'hidden',plan_id:'opaque-key',revision:7,interval:'month',
    started_on:'2026-08-31',trial_ends_on:'2026-10-01',activated_on:null,ends_on:null,name:'hidden'},
  usage:{people:quota(3,null,0),departments:quota(2,10,0),solver_jobs:quota(6,5,0),
    ai_jobs:quota(2,2,0),api_jobs:quota(1,4,3)},
};
assert.equal(reads.length,0);
toggle(true);
await until('first disclosure',()=>reads.length===1);
assert.equal(reads[0].url,path);
assert.equal(reads[0].method,'GET');
assert.match(view.textContent,/Loading plan and usage/);
toggle(false);
assert.equal(view.textContent,'Plan and usage');
toggle(true);
await until('reopen',()=>reads.length===2);
reads[1].answer(sample);
await until('snapshot',()=>!view.querySelector('.loading'));
const words = node => node.textContent;
assert.deepEqual(view.querySelectorAll('.badge').map(words),
  ['Trial ended','Organisation paused','No additions','Over limit','At limit']);
assert.deepEqual(view.querySelectorAll('.request-facts').map(list=>list.querySelectorAll('dd').map(words)),[
  ['3 used No set limit 0 left','2 of 10 0 left'],
  ['6 of 5 0 left Over limit','2 of 2 0 left At limit','1 of 4 3 left'],
]);
assert.match(view.textContent,/Local date 30 Oct 2026/);
assert.match(view.textContent,/Local start30 Sep 2026Local end \(exclusive\)31 Oct 2026/);
assert.match(view.querySelector('details').textContent,/Plan IDopaque-keySubscription revision7/);
assert.doesNotMatch(view.textContent,/hidden/);
const before = view.textContent;
reads[0].answer({...sample,status:'active',paused:false});
await new Promise(resolve=>setImmediate(resolve));
assert.equal(view.textContent,before);

toggle(false);
toggle(true);
await until('wrong target',()=>reads.length===3);
reads[2].answer({...sample,organisation_id:'other'});
await until('wrong target refused',()=>!view.querySelector('.loading'));
assert.match(view.textContent,/Couldn’t load plan and usage/);
assert.doesNotMatch(view.textContent,/opaque-key|Trial ended|Over limit/);
toggle(false);
toggle(true);
await until('no subscription',()=>reads.length===4);
reads[3].answer({...sample,status:'none',subscription:null,paused:false,
  usage:Object.fromEntries(Object.keys(sample.usage).map(key=>[key,quota(0,null,null)]))});
await until('no limits',()=>!view.querySelector('.loading'));
assert.deepEqual(view.querySelectorAll('.badge').map(words),['No subscription']);
assert.deepEqual(view.querySelectorAll('dd').filter(d=>words(d).includes('used')).map(words),
  Array(5).fill('0 used No limit'));
assert.doesNotMatch(view.textContent,/Subscription details|left/);

toggle(false);
toggle(true);
await until('expired plan',()=>reads.length===5);
reads[4].answer({...sample,status:'ended',paused:false,
  subscription:{...sample.subscription,interval:'year',activated_on:'2026-09-01',ends_on:'2026-10-30'}});
await until('ended subscription',()=>!view.querySelector('.loading'));
assert.match(view.textContent,/Subscription Ended/);
assert.match(view.textContent,/Billing intervalYearly/);
assert.match(view.textContent,/Activated1 Sep 2026Plan end30 Oct 2026/);
assert.match(view.textContent,/No additions/);
assert.doesNotMatch(view.textContent,/Organisation paused/);

toggle(false);
toggle(true);
await until('role change',()=>reads.length===6);
reads[5].answer({error:{code:'FORBIDDEN',message:'Private refusal detail.'}},403);
await until('denied',()=>!view.querySelector('.loading'));
assert.match(view.textContent,/Not available for your role/);
assert.doesNotMatch(view.textContent,/Retry|Private refusal detail|opaque-key/);

toggle(false);
toggle(true);
await until('new panel',()=>reads.length===7);
view.remove();
reads[6].answer(sample);
await new Promise(resolve=>setImmediate(resolve));
assert.doesNotMatch(view.textContent,/opaque-key|Trial ended/);
assert.deepEqual(failures,[]);
process.exit(0); // The loading skeleton's slow-read timers outlive the detached panel.
"""
    result = subprocess.run(["node", "--input-type=module", "-e", script], text=True,
                            capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr

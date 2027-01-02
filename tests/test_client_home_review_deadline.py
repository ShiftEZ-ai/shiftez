"""Review state belongs to the interval the server checked, including time spent in transit and before mount."""
import json
import subprocess

import pytest

from .test_client_home_rota_strip import HOME_DOM


def run_home(client_modules, scenario):
    script = HOME_DOM + f"const modules = {json.dumps(client_modules.as_uri() + '/')};" + r"""
import assert from 'node:assert/strict';
import {mock} from 'node:test';
globalThis.MutationObserver = class { observe(){} disconnect(){} };
const start = Date.parse('2026-10-15T09:00:00Z');
mock.timers.enable({apis:['Date','setTimeout','setInterval'], now:start});
const now = () => Date.now() - start;
performance.now = now;
const flush = () => new Promise(done => setImmediate(done));
const tick = async ms => { mock.timers.tick(ms); await flush(); };
const visibility = new EventTarget();
document.addEventListener = visibility.addEventListener.bind(visibility);
document.removeEventListener = visibility.removeEventListener.bind(visibility);
N.prototype.contains = function(child) { return this === child || this.all().includes(child); };
N.prototype.replaceChildren = function(...nodes) { for (const child of [...this.kids]) child.remove(); this.append(...nodes); };
const dom = await import(modules+'dom.js'), home = await import(modules+'home.js'), api = await import(modules+'api.js');
dom.setWeekStart(0, 'UTC');
const roles = ['approver'], ctx = {
  me:{identity_id:'one',person_id:null,display_name:'Synthetic',roles,organisation:{timezone:'UTC',week_start:0},department:{name:'Test'}},
  permits:(...keys) => keys.some(key => dom.hasAccess(roles,key)), catalogues:{people:[],services:[],locations:[]},
  navigate(){}, setWorkspace(){}
};
const empty = {attention:[],rotas:1,my_requests:[],recent_changes:[]};
const rota = {id:'r',name:'Synthetic',status:'submitted',starts_on:'2027-06-01',ends_on:'2027-07-01'};
const review = {...empty,attention:[{key:'reviews',count:1,rota_id:rota.id,rota_ids:[rota.id],rota_name:rota.name}],review_rotas:[rota]};
const timed = data => ({...data,review_refresh_in_ms:2000});
const json = (data,status=200) => Response.json(data,{status});
const path = '/api/home', requests = [], counts = [];
let notices;
globalThis.fetch = async (url,{signal}) => {
  if (url === path) return new Promise((resolve,reject) => {
    requests.push({at:now(),answer:(...args)=>resolve(json(...args))});
    signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
  });
  if (url.startsWith('/api/content')) return new Promise(done=>{notices=items=>done(json({items}));});
  return json({workspaces:[],shifts:[],events:[],occurrences:[],items:[],people:[],locations:[],services:[],coverage:[],findings:[]});
};
const main = document.createElement('main');
const open = async (mounted=true) => {
  main.replaceChildren();
  if (mounted) document.body.append(main); else { main.remove(); dom.buildingPage(main); }
  await home.homePage(ctx,main,{allowed:()=>false,phone:false,reviewCount:n=>counts.push(n)});
  await flush();
};
const mount = () => { document.body.append(main); dom.buildingPage(null); };
const wake = () => {
  document.hidden = false;
  visibility.dispatchEvent(new Event('visibilitychange'));
  window.dispatchEvent(new Event('pageshow'));
  window.dispatchEvent(new Event('focus'));
};
const needs = () => main.querySelector('.home-needs');
const shown = () => [!!needs().querySelector('[data-need="reviews"]'),!!needs().querySelector('.home-clear'),
                     counts.at(-1),!!main.querySelector('.home-review-months')];
const waiting = [false,false,0,false], active = [true,false,1,true], clear = [false,true,0,false];
const answer = async (...args) => { requests.at(-1).answer(...args); await flush(); };
""" + scenario
    run = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stdout + run.stderr


def test_home_review_deadline(client_modules):
    run_home(client_modules, r"""
await open();
notices([]);
await tick(800);
await answer(timed(review));
await tick(1199);
assert.deepEqual(shown(),active);
assert.equal(requests.length,1);
await tick(1);
assert.deepEqual([now(),shown(),requests.map(r=>r.at)],[2000,waiting,[0,2000]]);
await tick(800);
await answer(timed(empty));
assert.deepEqual(shown(),clear);
await tick(1200);
assert.deepEqual([now(),shown(),requests.map(r=>r.at)],[4000,waiting,[0,2000,4000]]);
await tick(60000);
await tick(0);  // settle the loading indicator after the timeout
assert.deepEqual(shown(),waiting);
assert.match(needs().textContent,/Retry/);
assert.match(main.textContent,/What needs you is unavailable/);
assert.equal(requests.length,3);
needs().querySelector('button').click();
await flush();
await answer(review);
assert.deepEqual(shown(),active);
assert.doesNotMatch(main.textContent,/What needs you is unavailable/);
await tick(60000);
assert.equal(requests.length,4);
""")


@pytest.mark.parametrize('source', ['startup', 'ahead', 'inflight', 'mount'])
def test_expired_opening_reply_is_never_published(client_modules, source):
    run_home(client_modules, f"const source = {json.dumps(source)};" + r"""
if (source === 'startup') {
  globalThis.rotaEarly = {cookies:'',taken:false,replies:new Map([[path,
    {reply:Promise.resolve(json(timed(review))),at:start,answered:start+800,stop:new AbortController()}]])};
} else if (source === 'mount') {
  await open(false);
} else if (source === 'ahead') {
  api.readPageAhead([path]);
} else {
  void api.background(path);
}
await tick(800);
if (source === 'mount' || source === 'ahead') await answer(timed(review));
await tick(1400);
if (source === 'mount') {
  assert.deepEqual(counts,[]);
  mount();
} else {
  await open();
  if (source === 'inflight') await answer(timed(review));
}
const expected = source === 'startup' ? [2200] : [0,2200];
assert.deepEqual(requests.map(r=>r.at),expected);
assert.deepEqual(shown(),waiting);
assert.ok(!counts.includes(1));
// A replacement can itself be late. Never spin on successive expired replies.
await tick(2000);
await answer(timed(review));
await tick(60000);
wake();
assert.deepEqual(shown(),waiting);
assert.match(needs().textContent,/Retry/);
assert.deepEqual(requests.map(r=>r.at),expected);
""")


def test_waking_home_drops_expired_actions_and_keeps_independent_work(client_modules):
    run_home(client_modules, r"""
await open();
await answer(timed({...review,attention:[...review.attention,{key:'requests',count:1}]}));
assert.deepEqual(shown(),active);
document.hidden = true;
await tick(2000);
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,1);
wake();
assert.equal(requests.length,2);
notices([{id:'a',name:'Pending',acknowledgement_required:true}]);
await flush();
assert.deepEqual(needs().querySelectorAll('[data-need]').map(n=>n.dataset.need),['acknowledge','requests']);
await answer(empty);
assert.deepEqual(needs().querySelectorAll('[data-need]').map(n=>n.dataset.need),['acknowledge']);
assert.deepEqual(shown(),waiting);
await tick(60000);
assert.equal(requests.length,2);
""")


def test_reviewer_return_asks_again_and_honours_refusal(client_modules):
    run_home(client_modules, r"""
await open();
await answer(timed(review));
assert.deepEqual(shown(),active);
api.leavePage();
await api.keptReads(()=>open(),()=>{});
assert.equal(requests.length,2);
assert.deepEqual(shown(),waiting);
await answer({error:{code:'FORBIDDEN',message:'Forbidden'}},403);
notices([{id:'a',name:'Pending',acknowledgement_required:true}]);
await tick(3000);
wake();
assert.deepEqual(shown(),waiting);
assert.match(needs().textContent,/Not available for your role/);
assert.doesNotMatch(needs().textContent,/Retry|Pending/);
assert.equal(requests.length,2);
""")


@pytest.mark.parametrize('leave', ['reset', 'leave', 'abandon'])
def test_review_clock_leaves_with_its_page(client_modules, leave):
    run_home(client_modules, f"const leave = {json.dumps(leave)};" + r"""
await open(leave !== 'abandon');
await answer(timed(review));
if (leave === 'abandon') dom.buildingPage(null);
else if (leave === 'reset') api.clearSessionState();
else api.leavePage();
const before = [...counts];
await tick(5000);
wake();
assert.deepEqual(counts,before);
assert.equal(requests.length,1);
""")


def test_identical_answers_have_independent_deadlines_even_when_timers_slept(client_modules):
    run_home(client_modules, r"""
const ahead = api.background(path);
await answer(timed(review));
const first = await ahead;
await tick(800);
await open();
await answer(timed(review));
assert.deepEqual(shown(),active);
mock.timers.setTime(start+2000);
wake();
assert.equal(home.reviewAttention(first),undefined);
assert.deepEqual(shown(),active);
assert.equal(requests.length,2);
mock.timers.setTime(start+2800);
wake();
assert.deepEqual(shown(),waiting);
assert.deepEqual(requests.map(r=>r.at),[0,800,2800]);
api.leavePage();
await answer(review);
await tick(2000);
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,3);
""")


def test_slow_background_patch_cannot_inherit_a_review_without_its_timer(client_modules):
    run_home(client_modules, r"""
const classes = Object.getOwnPropertyDescriptor(N.prototype,'classList').get;
Object.defineProperty(N.prototype,'classList',{get(){
  const list = classes.call(this);
  list[Symbol.iterator] = () => this.className.split(' ')[Symbol.iterator]();
  return list;
}});
Object.defineProperty(N.prototype,'childNodes',{get(){return this.kids;}});
Object.defineProperty(N.prototype,'outerHTML',{get(){return this.className+' '+this.textContent;}});
await open();
notices([]);
await answer({...review,review_refresh_in_ms:10000});
assert.deepEqual(shown(),active);
const fetchNow = globalThis.fetch;
globalThis.fetch = (url,opts) => url.startsWith('/api/home/rotas?') ? new Promise(()=>{}) : fetchNow(url,opts);
const fresh = document.createElement('main');
dom.buildingPage(fresh);
const drawing = home.homePage(ctx,fresh,{shown:main,allowed:()=>false,phone:false,reviewCount:n=>counts.push(n)});
await flush();
await tick(3000);
await drawing;
home.patchHome(main,fresh);
dom.buildingPage(null,main);
await tick(7000);
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,2);
await answer(empty);
assert.deepEqual(shown(),clear);
""")

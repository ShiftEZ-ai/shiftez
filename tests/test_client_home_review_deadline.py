"""Review state belongs to the interval the server checked, including time spent in transit and before mount."""
import json
import subprocess

import pytest

from .test_client_home_rota_strip import HOME_DOM


def run_home(client_modules, scenario):
    script = HOME_DOM + f"const modules = {json.dumps(client_modules.as_uri() + '/')};" + r"""
import assert from 'node:assert/strict';
import {getEventListeners} from 'node:events';
import {mock} from 'node:test';
globalThis.MutationObserver = class { observe(){} disconnect(){} };
const start = Date.parse('2026-10-15T09:00:00Z');
mock.timers.enable({apis:['Date','setTimeout','setInterval'], now:start});
const wall = Date.now;
let adjustment = 0, elapsed = 0;
Date.now = () => wall() + adjustment;
performance.now = () => elapsed;
const now = () => Date.now() - start;
const flush = () => new Promise(done => setImmediate(done));
const tick = async ms => { elapsed += ms; mock.timers.tick(ms); await flush(); };
const visibility = new EventTarget();
document.addEventListener = visibility.addEventListener.bind(visibility);
document.removeEventListener = visibility.removeEventListener.bind(visibility);
N.prototype.contains = function(child) { return this === child || this.all().includes(child); };
N.prototype.replaceChildren = function(...nodes) { for (const child of [...this.kids]) child.remove(); this.append(...nodes); };
const dom = await import(modules+'dom.js'), home = await import(modules+'home.js'), api = await import(modules+'api.js');
const watchers = () => [getEventListeners(visibility,'visibilitychange').length,
  ...['reads-forgotten','focus','pageshow'].map(name=>getEventListeners(t,name).length),
  getEventListeners(api.pageReadSignal(),'abort').length];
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
    {reply:Promise.resolve(json(timed(review))),at:start,monotonic:0,answered:start+800,stop:new AbortController()}]])};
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


@pytest.mark.parametrize('change', ['deadline', 'revocation', 'revocation-after-patch'])
def test_slow_background_patch_cannot_inherit_an_older_review(client_modules, change):
    run_home(client_modules, f"const change = {json.dumps(change)};" + r"""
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
await answer(change === 'deadline' ? {...review,review_refresh_in_ms:10000} : review);
assert.deepEqual(shown(),active);
if (change === 'revocation') api.forgetReads(new Set(['workspace']));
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
if (change === 'revocation-after-patch') api.forgetReads(new Set(['access']));
await tick(7000);
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,2);
if (change === 'revocation-after-patch') {
  await answer(review);
  await tick(0);  // settle the loading indicator after the stale answer was refused
  assert.deepEqual(shown(),waiting);
  assert.match(needs().textContent,/Retry/);
  needs().querySelector('button').click();
  await flush();
  assert.equal(requests.length,3);
}
await answer(empty);
assert.deepEqual(shown(),clear);
""")


@pytest.mark.parametrize('source', ['badge', 'ahead', 'refresh', 'mount'])
def test_delegation_change_does_not_share_an_older_home_read(client_modules, source):
    run_home(client_modules, f"const source = {json.dumps(source)};" + r"""
if (source === 'ahead') api.readPageAhead([path]);
if (source === 'mount') await open(false);
const badge = api.background(path).then(r=>home.reviewAttention(r)?.count,()=>undefined);
assert.equal(requests.length,1);
if (source === 'mount') await answer(review);
await tick(100);
// A foreign delegation pulse off Home forgets reads even if no current page needs a redraw.
// A full refresh additionally clears in-flight reads. Both must retire the older badge answer.
api.forgetReads(new Set(['access','workspace']));
if (source === 'refresh') api.readAfresh();
if (source === 'mount') mount();
else {
  api.leavePage();
  await api.keptReads(()=>open(),()=>{});
}
assert.deepEqual(requests.map(r=>r.at),[0,100]);
assert.deepEqual(shown(),waiting);
if (source === 'ahead') {
  requests[0].answer(review);
  await flush();
  assert.deepEqual(shown(),waiting);
  // Completing the first request cannot remove the pending replacement.
  void api.background(path).catch(()=>{});
}
await answer({error:{code:'FORBIDDEN',message:'Forbidden'}},403);
if (source !== 'mount') {
  requests[0].answer(review);
  assert.equal(await badge,undefined);
}
await tick(60000);
wake();
assert.deepEqual(shown(),waiting);
assert.ok(!counts.includes(1));
assert.match(needs().textContent,/Not available for your role/);
assert.equal(requests.length,2);
""")


def test_home_read_sharing_survives_unrelated_changes(client_modules):
    run_home(client_modules, r"""
const badge = api.background(path);
api.forgetReads(new Set(['inbox']));
api.readPageAhead([path]);
await open();
const next = api.get(path,{fresh:true});
await answer(review);
assert.equal(home.reviewAttention(await badge).count,1);
assert.equal(await badge,await next);
assert.deepEqual(shown(),active);
assert.equal(requests.length,1);
""")


@pytest.mark.parametrize('source', ['transit', 'startup', 'callback', 'hidden'])
def test_clock_rollback_cannot_extend_a_review(client_modules, source):
    run_home(client_modules, f"const source = {json.dumps(source)};" + r"""
let badge;
if (source === 'startup') {
  globalThis.rotaEarly = {cookies:'',taken:false,replies:new Map([[path,
    {reply:Promise.resolve(json(timed(review))),at:start,monotonic:0,answered:start+800,stop:new AbortController()}]])};
} else {
  badge = api.background(path);
  await open();
}
await tick(800);
if (source === 'transit' || source === 'startup') adjustment -= 60000;
if (source === 'startup') await open();
else await answer(timed(review));
assert.deepEqual(shown(),active);
if (source === 'callback' || source === 'hidden') adjustment -= 60000;
if (source === 'hidden') document.hidden = true;
await tick(1199);
assert.deepEqual(shown(),active);
await tick(1);
assert.deepEqual(shown(),waiting);
if (badge) assert.equal(home.reviewAttention(await badge),undefined);
if (source === 'hidden') assert.equal(requests.length,1);
wake();
assert.deepEqual(requests.map(r=>r.at),source === 'startup' ? [-58000] : [0,-58000]);
await answer(empty);
await tick(60000);
assert.deepEqual(shown(),clear);
assert.equal(requests.length,source === 'startup' ? 1 : 2);
""")


@pytest.mark.parametrize('interval', ['long', 'untimed'])
def test_mounted_review_withdraws_before_the_background_redraw(client_modules, interval):
    run_home(client_modules, f"const interval = {json.dumps(interval)};" + r"""
await open();
notices([{id:'a',name:'Pending',acknowledgement_required:true}]);
await flush();
const data = {...review,attention:[...review.attention,{key:'requests',count:1}]};
await answer(interval === 'long' ? {...data,review_refresh_in_ms:600000} : data);
assert.deepEqual(shown(),active);
const before = watchers();
api.forgetReads(new Set(['inbox']));
api.forgetReads(new Set(['workspace']),null,true);
assert.deepEqual(shown(),active);
api.forgetReads(new Set(['access','workspace']));
assert.deepEqual(shown(),waiting);
assert.deepEqual(needs().querySelectorAll('[data-need]').map(n=>n.dataset.need),['acknowledge','requests']);
const after = watchers(), clock = interval === 'long' ? 1 : 0;
assert.deepEqual(before.map((n,i)=>n-after[i]),[clock,1,clock,clock,1]);
await tick(600000);
wake();
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,1);
""")


def test_invalidated_review_never_says_all_clear_or_refreshes_again_on_wake(client_modules):
    run_home(client_modules, r"""
await open();
await answer(empty);
assert.deepEqual(shown(),clear);
api.forgetReads(new Set(['access']));
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,1);
api.leavePage();
await open();
await answer(timed(review));
assert.deepEqual(shown(),active);
document.hidden = true;
await tick(2000);
assert.deepEqual(shown(),waiting);
api.forgetReads(new Set(['workspace']));
wake();
assert.deepEqual(shown(),waiting);
assert.equal(requests.length,2);
""")


def run_badges(client_modules, scenario):
    from .test_client_app_fragments import cut

    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    setter = cut(source, r'\n((?:let stopReviewBadge[^\n]*\n)?const setScheduleReviews = .*?;)\nlet badgesOwed')
    sources = cut(source, r'\n(const ROTA_KINDS = .*?;\s*const BADGE_SOURCES = \{.*?\};)\n')
    load = cut(source, r'\n(async function loadNavBadges\(force.*?\n\})\n')
    run_home(client_modules, r"""
const {watchReview,reviewAttention} = home, {REVIEW_SCOPES,background,notReadable} = api;
const {CAPABILITY} = dom, {me,permits} = ctx, allowed = ()=>false;
let scheduleReviews = 0, view = 'home', navBadges = {}, badgesLoading = false, badgesOwed = null;
let badgesLoaded = 0, badgesRun = 0, unreadShown = 0;
const applyNavBadges = () => {if(counts.at(-1)!==scheduleReviews)counts.push(scheduleReviews);};
""" + sources + setter + load + r"""
const badges = () => loadNavBadges(true,[],new Set(['access']));
""" + scenario)


def test_schedule_badge_expires_after_leaving_home_without_a_background_poll(client_modules):
    run_badges(client_modules, r"""
document.body.append(main);
await home.homePage(ctx,main,{allowed:()=>false,phone:false,reviewCount:setScheduleReviews});
await flush();
await tick(800);
await answer(timed(review));
assert.deepEqual(shown(),active);
api.leavePage();
main.remove();
adjustment -= 60000;
await tick(1199);
assert.deepEqual(counts,[1]);
await tick(1);
assert.deepEqual(counts,[1,0]);
assert.equal(requests.length,1);
// Another badge read with the same count owns its own deadline, including a device sleep.
view = 'people';
for (let i=0;i<2;i++) {
  const read = badges();
  await answer(timed(review));
  await read;
  await tick(1000);
}
assert.deepEqual(counts,[1,0,1]);
adjustment += 1000;
wake();
assert.deepEqual(counts,[1,0,1,0]);
assert.equal(requests.length,3);
const earlier = badges();
api.forgetReads(new Set(['access']));
await answer(review);
await earlier;
assert.deepEqual(counts,[1,0,1,0]);
const current = badges();
await answer(review);
await current;
assert.equal(scheduleReviews,1);
const revoked = badges();
await answer({error:{code:'FORBIDDEN',message:'Forbidden'}},403);
await revoked;
assert.deepEqual(counts,[1,0,1,0,1,0]);
assert.equal(requests.length,6);
""")


@pytest.mark.parametrize('interval', ['long', 'untimed'])
def test_published_badge_withdraws_even_when_replacement_times_out(client_modules, interval):
    run_badges(client_modules, f"const interval = {json.dumps(interval)};" + r"""
view = 'people';
const before = watchers();
const data = interval === 'long' ? {...review,review_refresh_in_ms:600000} : review;
const read = badges();
api.forgetReads(new Set(['inbox']));
const shared = api.background(path);
await answer(data);
await read;
assert.equal(home.reviewAttention(await shared).count,1);
api.forgetReads(new Set(['inbox']));
assert.deepEqual([scheduleReviews,requests.length],[1,1]);
api.forgetReads(new Set(['access','workspace']));
assert.deepEqual([scheduleReviews,requests.length],[0,1]);
const replacement = badges();
assert.deepEqual([scheduleReviews,requests.length],[0,2]);
await tick(60000);
await replacement;
assert.deepEqual(counts,[1,0]);
assert.deepEqual(watchers(),before);
const recovered = badges();
await answer(data);
await recovered;
assert.deepEqual(counts,[1,0,1]);
const stale = badges();
api.forgetReads(null);
await answer(data);
await stale;
assert.deepEqual(counts,[1,0,1,0]);
assert.equal(requests.length,4);
assert.deepEqual(watchers(),before);
""")

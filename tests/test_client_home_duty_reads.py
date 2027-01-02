"""Phone Home can render a full first window while its other calendar reads still control saving."""

import subprocess

from .test_client_home_rota_strip import HOME_DOM


def run_home(client_modules, scenario):
    script = HOME_DOM + r"""
import assert from 'node:assert/strict';
import {setImmediate as flush} from 'node:timers/promises';
const RealDate = Date, now = Date.parse('2026-10-01T09:00:00Z');
globalThis.Date = class extends RealDate {
  constructor(...args) { super(...(args.length ? args : [now])); }
  static now() { return now; }
};
performance.now = () => 1;
globalThis.MutationObserver = class { observe() {} disconnect() {} };
document.cookie = 'rota_csrf=test';
const {homePage, homeStays, patchHome} = await import('./home.js');
const {ApiError, leavePage} = await import('./api.js');
const {clearOfflineDuties, readOfflineDuties, OFFLINE_DUTIES_KEY: key} = await import('./offline_duties.js');
const {setWeekStart, buildingPage} = await import('./dom.js');
setWeekStart(0, 'UTC');
const ctx = {
  me: {identity_id:'staff', person_id:'person', display_name:'Staff', roles:['staff'],
       organisation:{id:'org', timezone:'UTC', week_start:0},
       department:{id:'dept', name:'Department', offline_duties_ttl_hours:12}},
  permits:() => false, catalogues:{people:[]},
};
localStorage.setItem('rota.account', JSON.stringify({identity:'staff', name:'Staff'}));
const writes = [], put = localStorage.setItem;
localStorage.setItem = (k, v) => {
  if (k === key) writes.push(JSON.parse(v).duties.map(d => d.id));
  put(k, v);
};
globalThis.fetch = async () => Response.json({attention:[], my_requests:[], recent_changes:[], rotas:0,
                                              shifts:[], items:[], occurrences:[]});
const duty = day => ({
  id:'d'+day, shift_id:'s'+day, source_id:'pub', kind:'duty', person_id:'person', state:'published', label:'Duty '+day,
  start:new Date(now + day*86400000).toISOString(), end:new Date(now + day*86400000 + 3600000).toISOString(),
});
const dense = [1,2,3,4,5,6,7,8,9], ids = days => days.map(d => duty(d).id);
const draw = async shown => {
  const page = document.createElement('main'), reads = [];
  if (shown) buildingPage(page);
  else document.body.append(page);
  const readDutyCalendar = path => {
    const request = Promise.withResolvers();
    reads.push({path, ...request});
    return request.promise;
  };
  const done = homePage(ctx, page, {phone:true, shown, allowed:p => p === 'schedule', readDutyCalendar, reviewCount() {},
                                    subscription:{current:() => true, open() {}}});
  if (!shown) await done;
  assert.equal(reads.length, 4);
  assert.equal(new Set(reads.map(r => r.path)).size, 4);
  return {
    page, done, reads,
    reply:(i, days = []) => reads[i].resolve({events:days.map(duty)}),
    fail:(i, status, code = 'REFUSED') => reads[i].reject(new ApiError(code, code, status)),
    hero:() => page.querySelector('.home-hero-where')?.textContent,
    list:() => page.querySelectorAll('.home-duty-list .home-clinic').map(n => n.textContent),
  };
};
const timedOut = async () => {
  const shown = await draw();
  shown.fail(0, 0, 'READ_TIMEOUT'); shown.reply(1); shown.reply(2); shown.reply(3);
  await flush();
  const retry = shown.page.querySelector('.home-duties .read-failed button');
  assert.equal(retry?.textContent, 'Retry');
  return {...shown, retry};
};
const failRedraw = async page => {
  const failed = await draw(page);
  failed.fail(0, 503, 'UNAVAILABLE'); failed.reply(1); failed.reply(2); failed.reply(3);
  await assert.rejects(failed.done, {status:503});
  homeStays(page);
  buildingPage(null);
};
""" + scenario + "\nprocess.exit(0);"
    result = subprocess.run(['node', '--input-type=module', '-e', script], cwd=client_modules,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


def test_phone_home_saves_only_after_its_last_calendar_read(client_modules):
    run_home(client_modules, r"""
const fast = await draw();
fast.reply(0, dense);
await flush();
assert.equal(fast.hero(), 'Duty 1');
assert.deepEqual(fast.list(), dense.slice(1).map(d => 'Duty '+d));
assert.deepEqual(writes, []);
fast.reply(3); fast.reply(1);
await flush();
assert.deepEqual(writes, []);
fast.reply(2);
await flush();
assert.deepEqual(writes.splice(0), [ids(dense)]);

const lateDrop = await draw();
lateDrop.reply(0, dense); lateDrop.reply(2); lateDrop.reply(3);
await flush();
assert.deepEqual(writes, []);
lateDrop.fail(1, 0, 'READ_UNAVAILABLE');
await flush();
assert.deepEqual(writes.splice(0), [ids(dense)]);
""")


def test_phone_home_never_saves_a_refused_or_interrupted_read(client_modules):
    run_home(client_modules, r"""
for (const status of [403, 401]) {
  const previous = await draw();
  previous.reply(0, [1]); previous.reply(1); previous.reply(2); previous.reply(3);
  await flush();
  assert.deepEqual(writes.splice(0), [ids([1])]);
  const denied = await draw();
  denied.reply(0, dense); denied.fail(1, 0, 'READ_TIMEOUT');
  await flush();
  denied.fail(3, status);
  await flush();
  assert.equal(localStorage.getItem(key), null);
  assert.equal(denied.hero(), undefined);
  denied.reply(2);
  await flush();
  assert.deepEqual(writes, []);
}

const interrupted = await draw();
interrupted.reply(0, dense); interrupted.reply(1); interrupted.reply(2);
await flush();
interrupted.fail(3, 0, 'SESSION_CHANGED');
await flush();
assert.deepEqual(writes, []);
""")


def test_phone_home_keeps_order_and_stops_at_the_first_dropped_window(client_modules):
    run_home(client_modules, r"""
const full = await draw();
full.reply(3); full.reply(1); full.reply(2); full.reply(0, dense);
await flush();
assert.equal(full.hero(), 'Duty 1');
assert.deepEqual(writes.splice(0), [ids(dense)]);

const sparse = await draw();
sparse.reply(3, [90]); sparse.reply(0, [2]); sparse.reply(2, [60]);
await flush();
assert.deepEqual(writes, []);
sparse.reply(1, [30, 20]);
await flush();
assert.equal(sparse.hero(), 'Duty 2');
assert.deepEqual(sparse.list(), ['Duty 20','Duty 30','Duty 60','Duty 90']);
assert.deepEqual(writes.splice(0), [ids([2,20,30,60,90])]);

const dropped = await draw();
dropped.reply(0, [3]); dropped.fail(1, 0, 'READ_UNAVAILABLE'); dropped.reply(2, [55]);
await flush();
assert.deepEqual(writes, []);
dropped.reply(3, [83]);
await flush();
assert.equal(dropped.hero(), 'Duty 3');
assert.deepEqual(writes.splice(0), [ids([3])]);
""")


def test_phone_home_discards_invalidated_and_superseded_reads(client_modules):
    run_home(client_modules, r"""
for (const invalidate of [clearOfflineDuties, () => { ctx.me = {...ctx.me}; }, leavePage]) {
  const stale = await draw();
  stale.reply(0, dense); stale.reply(1); stale.reply(2);
  await flush();
  invalidate();
  stale.reply(3);
  await flush();
  assert.deepEqual(writes, []);
}

const old = await draw();
old.reply(0, dense); old.reply(2); old.reply(3);
await flush();
const fresh = await draw();
fresh.reply(0, [10]); fresh.reply(1); fresh.reply(2); fresh.reply(3);
await flush();
old.reply(1);
await flush();
assert.deepEqual(writes, [ids([10])]);
assert.equal(JSON.parse(localStorage.getItem(key)).duties[0].id, 'd10');
""")


def test_phone_home_retry_after_failed_redraw_saves_fresh_duties(client_modules):
    run_home(client_modules, r"""
const shown = await timedOut();
await failRedraw(shown.page);
assert.ok(shown.retry.isConnected);
shown.retry.click();
assert.equal(shown.reads.length, 8);
shown.reply(4, dense); shown.reply(5); shown.reply(7);
await flush();
assert.equal(shown.hero(), 'Duty 1');
assert.deepEqual(writes, []);
shown.reply(6);
await flush();
assert.deepEqual(writes, [ids(dense)]);
assert.deepEqual(readOfflineDuties()?.duties.map(d => d.id), ids(dense));
""")


def test_phone_home_superseded_read_stays_invalid_when_old_page_returns(client_modules):
    run_home(client_modules, r"""
const shown = await draw();
shown.reply(0, dense); shown.reply(1); shown.reply(2);
await flush();
await failRedraw(shown.page);
shown.reply(3);
await flush();
assert.deepEqual(writes, []);
""")


def test_phone_home_patched_card_saves_after_last_window(client_modules):
    run_home(client_modules, r"""
const classList = Object.getOwnPropertyDescriptor(N.prototype, 'classList').get;
Object.defineProperty(N.prototype, 'classList', {get() {
  return {...classList.call(this), [Symbol.iterator]:() => this.className.split(/\s+/).values()};
}});
Object.defineProperty(N.prototype, 'outerHTML', {get() { return this.tag + this.className + this.textContent; }});
const shown = await timedOut();
const fresh = await draw(shown.page);
// The previous card is still connected during the background read, but cannot save over it.
shown.retry.click();
shown.reply(4, dense); shown.reply(5); shown.reply(6); shown.reply(7);
await flush();
assert.deepEqual(writes, []);
const days = dense.map(d => d+1);
fresh.reply(0, days); fresh.reply(2); fresh.reply(3);
await fresh.done;
patchHome(shown.page, fresh.page);
buildingPage(null, shown.page);
assert.equal(shown.hero(), 'Duty 2');
assert.deepEqual(writes, []);
fresh.reply(1);
await flush();
assert.deepEqual(writes, [ids(days)]);
assert.deepEqual(readOfflineDuties()?.duties.map(d => d.id), ids(days));
""")

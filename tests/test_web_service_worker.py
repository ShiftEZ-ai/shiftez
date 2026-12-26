"""Execute the shipped worker's install/activate/fetch lifecycle without storing any account data."""
import json
from pathlib import Path
import subprocess

from packages.web_assets import bundle_directory
from scripts.preload_web import module_names

ROOT = Path(__file__).resolve().parents[1]


def test_shipped_worker_caches_the_complete_bundle_and_keeps_data_on_the_network():
    web = ROOT / 'apps/web/dist'
    bundle = bundle_directory(web)
    # Every file but the compressed copies, the licence texts and those only tests import modules by (scripts/bundle_web.mjs).
    code = {'start.js', 'startup.js', *module_names(web, later=True)}
    expected = ['/'] + sorted('/' + p.relative_to(web).as_posix() for p in bundle.rglob('*')
                             if p.is_file() and p.suffix not in ('.gz', '.br', '.txt') and (p.suffix != '.js' or p.name in code))
    assert not any(path.endswith(('/dom.js', '/all-modules.js')) for path in expected)
    script = r'''
import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const origin='https://rota.test', handlers={},stores=new Map(),network=[];
const key=r=>new URL(typeof r==='string'?r:r.url,origin).href;
const added=[],failing=new Set();
// addAll as the spec has it (one batch: a non-ok response stores nothing), so only the files kept one by one survive.
const cache=()=>({entries:new Map(),async addAll(files){for(const f of files){added.push(f);if(failing.has(f))throw new TypeError('not ok');}
    for(const f of files)this.entries.set(key(f),new Response(f));},
  async add(f){added.push(f);if(failing.has(f))throw new TypeError('not ok');await new Promise(ok=>setTimeout(ok));this.entries.set(key(f),new Response(f));},
  async keys(){return [...this.entries.keys()].map(url=>({url}));},
  async match(r){return this.entries.get(key(r))?.clone();},async put(r,v){this.entries.set(key(r),v);}});
stores.set('rota-shell-v1',cache());stores.set('rota-shell-old',cache());stores.set('another-app',cache());
const caches={async open(n){if(!stores.has(n))stores.set(n,cache());return stores.get(n);},
  async keys(){return [...stores.keys()];},async delete(n){return stores.delete(n);}};
let offline=false,skipped=false,claimed=false;
// The worker's one wait, ended by hand; `slow`: the network answers only when told to.
const told=[],waits=[],late=()=>waits.splice(0).forEach(w=>w.run());let slow=null,page=`network /assets/${process.argv[3]}/`;
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{URL,Response,caches,location:{origin},setTimeout:(run,ms)=>{waits.push({run,ms});},
  self:{addEventListener:(n,f)=>handlers[n]=f,skipWaiting:async()=>{skipped=true;},clients:{claim:async()=>{claimed=true;},matchAll:async()=>[{postMessage:m=>told.push({...m})}]}},
  fetch:async r=>{network.push(key(r));if(slow)await slow.promise;if(offline)throw new Error('offline');return new Response(page);}});
async function lifecycle(name){let done;handlers[name]({waitUntil:p=>done=p});await done;}
// One file fails: the install fails but keeps the rest, so the retry (the next page load) fetches only that file.
const all=JSON.parse(process.argv[2]);failing.add(all[5]);
await assert.rejects(lifecycle('install'),/not ok/);assert(!skipped);assert.equal(added.length,all.length);
added.length=0;failing.clear();
await lifecycle('install');assert(skipped);assert.deepEqual(added,[all[5]]);
await lifecycle('activate');assert(claimed);
const names=await caches.keys(),shell=names.find(n=>n.startsWith('rota-shell-'));
assert.deepEqual(names.sort(),['another-app',shell].sort());
const kept=await caches.open(shell),files=[...kept.entries.keys()].map(u=>new URL(u).pathname).sort();
assert.deepEqual(files,JSON.parse(process.argv[2]).sort());
const pending=[],cachedPage=()=>kept.match({url:origin+'/'});
function request(path,method='GET',cache='default'){let answer;handlers.fetch({request:{url:origin+path,method,cache},respondWith:p=>answer=p,waitUntil:p=>pending.push(p)});return answer;}
for(const p of ['/api/me','/api/branding','/auth/login','/calendar/private.ics','/assets/app.js','/assets/not-this-version/missing.js','/?state=private'])
  assert.equal(request(p),undefined,p);
assert.equal(request('/', 'POST'),undefined);
const module=files.find(p=>p.endsWith('/start.js'));offline=true;
assert.equal(await (await request(module)).text(),module);assert.equal(network.length,0);
assert.equal(await (await request('/')).text(),'/');
offline=false;assert.equal(await (await request('/')).text(),page);await Promise.all(pending);
offline=true;assert.equal(await (await request('/')).text(),page);
// A newer version's start page is shown, never kept: the files it names are not kept here.
// The open pages are told which one it is (a kept page that fails against the newer server reloads onto it).
const own=page,newer='b'.repeat(64);offline=false;page=`<script src="/assets/${newer}/app.js">`;assert.equal(await (await request('/')).text(),page);await Promise.all(pending);
offline=true;assert.equal(await (await request('/')).text(),own);page=own;assert.deepEqual(told,[{type:'rota-newer',build:newer}]);offline=false;
// A slow network (#4699): after the wait the kept page opens, and the answer that comes later is kept for the next time.
const hold=()=>{let go;const promise=new Promise(done=>go=done);return {promise,go};};
// Work the worker adds while it works (keeping an answer that came late) counts too.
const settled=async()=>{for(let n=-1;n<pending.length;){n=pending.length;await Promise.all(pending);}};
const state=p=>Promise.race([p.then(()=>'answered'),new Promise(done=>setTimeout(()=>done('waiting'),20))]);
slow=hold();waits.length=0;const kept1=await (await cachedPage()).text();let start=request('/');
assert.equal(await state(start),'waiting');assert.deepEqual(waits.map(w=>w.ms),[4000]);late();assert.equal(await (await start).text(),kept1);
page=own+' and newer';slow.go();slow=null;await settled();assert.equal(await (await cachedPage()).text(),page);
// Reload asks for the newest page: it waits for the network, however slow.
for(const cache of ['no-cache','reload']){slow=hold();start=request('/','GET',cache);late();assert.equal(await state(start),'waiting');slow.go();slow=null;assert.equal(await (await start).text(),page);}
// Nothing kept yet, or a cache that cannot be read: the network's answer, as long as it takes.
const match=kept.match;kept.match=async()=>undefined;slow=hold();start=request('/');late();assert.equal(await state(start),'waiting');slow.go();slow=null;assert.equal(await (await start).text(),page);
kept.match=async()=>{throw new Error('cache');};slow=hold();start=request('/');late();assert.equal(await state(start),'waiting');slow.go();slow=null;assert.equal(await (await start).text(),page);kept.match=match;
// An answer in time is used, and the kept page is not.
page=own+' in time';assert.equal(await (await request('/')).text(),page);await Promise.all(pending);offline=true;
kept.entries.delete(key(module));await assert.rejects(request(module),/offline/);
offline=false;assert.equal(await (await request(module)).text(),page);await Promise.all(pending);
offline=true;assert.equal(await (await request(module)).text(),page);
const put=kept.put;kept.put=async()=>{throw new Error('quota');};kept.entries.delete(key(module));
offline=false;assert.equal(await (await request(module)).text(),page);await Promise.all(pending);kept.put=put;
// A cache write that never finishes holds neither the page nor the next navigation: both answer from the network.
// Each start page adds two pieces of work: its own answer, however late, and keeping it.
const waiting=pending.length;kept.put=()=>new Promise(()=>{});kept.entries.delete(key(module));
assert.equal(await (await request('/')).text(),page);assert.equal(await (await request(module)).text(),page);
assert.equal(await (await request('/')).text(),page);assert.equal(pending.length,waiting+5);kept.put=put;
assert([...kept.entries.keys()].every(k=>!new URL(k).pathname.startsWith('/api')));
console.log(JSON.stringify({shell,files:files.length}));
'''
    out = subprocess.run(['node', '--input-type=module', '-e', script, str(web / 'sw.js'), json.dumps(expected), bundle.name],
                         capture_output=True, text=True, check=True)
    assert json.loads(out.stdout)['shell'] == 'rota-shell-' + bundle.name


def test_shipped_worker_shows_every_push_and_opens_only_this_apps_pages():
    """Push: a visible alert for every message (iOS revokes permission after silent pushes), readable or not, and the
    icon number from its unread count. A tap hands an open window the address (its own unsaved-changes guard decides)
    or opens one; an address from elsewhere opens the inbox instead."""
    web = ROOT / 'apps/web/dist'
    script = r'''
import fs from 'node:fs';import vm from 'node:vm';import assert from 'node:assert/strict';
const origin='https://rota.test',handlers={},shown=[],badges=[],posted=[],opened=[];let tabs=[];
const caches={open:async()=>({}),keys:async()=>[]},fetch=async u=>{assert.equal(u,'/api/pwa/manifest.webmanifest');return new Response(JSON.stringify({short_name:'Rota'}));};
vm.runInNewContext(fs.readFileSync(process.argv[1],'utf8'),{URL,Response,caches,fetch,location:{origin},
  self:{addEventListener:(n,f)=>handlers[n]=f,navigator:{setAppBadge:async n=>badges.push(n),clearAppBadge:async()=>badges.push(0)},
    registration:{showNotification:async(title,o)=>shown.push({title,...o})},
    clients:{matchAll:async()=>tabs,openWindow:async u=>opened.push(u)}}});
async function fire(name,event){let done;handlers[name]({...event,waitUntil:p=>done=p});await done;}
const push=data=>fire('push',{data:data===undefined?null:{json:()=>JSON.parse(data)}});
await push(JSON.stringify({v:1,notification_id:'n1',delivery_id:'d1',title:'Duty changed',body:'Open Rota to see it',url:'/n/n1',tag:'duty-n1',unread:{count:3,revision:4,scope:'department',department_id:'d'}}));
await push('not json');await push(undefined);
await push(JSON.stringify({web_push:8030,notification:{title:'Rota published',body:'December',navigate:'/#schedule',app_badge:0}}));
await push(JSON.stringify({title:'Elsewhere',url:'https://evil.example/phish'}));
assert.deepEqual(shown.map(n=>[n.title,n.body,n.data.url]),[['Duty changed','Open Rota to see it',origin+'/n/n1'],
  ['Rota','You have a rota update',origin+'/#inbox'],['Rota','You have a rota update',origin+'/#inbox'],
  ['Rota published','December',origin+'/#schedule'],['Elsewhere','You have a rota update',origin+'/#inbox']]);
assert.equal(shown[0].tag,'duty-n1');assert.equal(shown[1].tag,undefined);assert.equal(shown[0].icon,'/api/pwa/apple-touch-icon.png');
assert.deepEqual(badges,[3,0]);
// A current worker badges the count a current tab shows; `unread` stays the predecessor tab's count.
await push(JSON.stringify({v:1,notification_id:'n2',title:'Duty reminder',body:'Open Rota',url:'/n/n2',
  unread:{count:2,revision:1,scope:'department',department_id:'d'},unread_current:3}));
assert.deepEqual(badges,[3,0,3]);
const click=(data,action='')=>fire('notificationclick',{action,notification:{data,close(){}}});
await click({url:origin+'/#requests'});assert.deepEqual(opened,[origin+'/#requests']);
tabs=[{url:origin+'/#home',postMessage:m=>posted.push(m),focus:async()=>'focused'},{url:'https://other.test/',postMessage:()=>assert.fail('foreign tab')}];
await click({url:origin+'/#schedule',actions:{review:origin+'/#requests'}},'review');
assert.deepEqual(JSON.parse(JSON.stringify(posted)),[{type:'fmuc-open',url:origin+'/#requests'}]);assert.equal(opened.length,1);
console.log('ok');
'''
    out = subprocess.run(['node', '--input-type=module', '-e', script, str(web / 'sw.js')], capture_output=True, text=True)
    assert out.returncode == 0 and out.stdout.strip() == 'ok', out.stderr

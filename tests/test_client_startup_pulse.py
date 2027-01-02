"""Focused client coverage for startup reads and account access transitions."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from packages.contracts.schemas import PERMISSIONS

from .test_client_app_fragments import cut, live_state, node
from .test_client_rota_visit import access_rule, node as run_modules
from .test_web_loading import startup_script


def startup_run(client_modules, *, roles, stored=None, case="/", after=None):
    permissions = [name for name, allowed in PERMISSIONS.items() if set(roles).intersection(allowed)]
    script = f"""
const {{runInNewContext}} = await import('node:vm');
const source = {json.dumps(startup_script(client_modules))};
const roles = {json.dumps(roles)}, permissions = {json.dumps(permissions)}, scenario = {json.dumps(case)};
const store = new Map({json.dumps(list((stored or {}).items()))});
""" + r"""
const calls = [], held = Promise.withResolvers(), settle = () => new Promise(resolve=>setImmediate(resolve));
const me = {identity_id:'id', department:{id:'dept'}, roles, permissions, support:null};
const live = {activity:1, roles, department_id:'dept'};
if(scenario==='support')me.support={expires_at:'later'};
if(scenario==='restricted')me.permissions=['membership.create'];
if(scenario==='malformed')me.permissions=permissions.join(',');
if(scenario==='lost')live.roles=['staff'];
if(scenario==='moved')live.department_id='other';
const fetch = async (path,options) => {
  calls.push({path,options});
  if(path===(scenario==='pulse first'?'/api/me':'/api/pulse'))await held.promise;
  if(scenario==='network'&&path==='/api/pulse')throw new TypeError('offline');
  if(path.startsWith('/api/catalogues')){
    if(scenario==='offline')throw new TypeError('offline');
    if(scenario==='denied')return Response.json({error:{code:'FORBIDDEN',message:'Denied'}},{status:403});
  }
  const headers=path==='/api/me'&&scenario!=='unbound'?{'X-Session-Id':'original'}:{};
  const status=scenario===path?403:200;
  return Response.json(path==='/api/me'?me:path==='/api/pulse'?live:{people:[{id:'early'}]}, {headers,status});
};
const document = {
  cookie: scenario==='signed out'?'':'rota_csrf=synthetic', readyState: 'complete', currentScript: {src:'https://rota.test/assets/v/startup.js'},
  documentElement: {classList: {add(){}, remove(){}}},
  head: {append(){}},
  querySelector(selector) {
    if (selector === 'meta[name=rota-app]') return {content:'app.js'};
    if (selector === 'link[rel=icon]') return {href:'/bundled.png'};
    return null;
  }, querySelectorAll() {return []; }, addEventListener() {}, createElement() {
    return {setAttribute(){}, addEventListener(){}, classList:{add(){},remove(){}}, append(){}};
  }
};
const origin='https://rota.test';
const address=scenario.startsWith('/')&&!scenario.startsWith('/api/')?scenario:scenario==='arrived'?'/#inbox':'/#home';
const world = {document, location:new URL(address,origin), localStorage:{
  getItem:key=>store.get(key) ?? null, setItem:(key,value)=>store.set(key,String(value)), removeItem:key=>store.delete(key)
}, fetch,
  Image:class { constructor(){this.src='';} decode(){return Promise.resolve();} },
  AbortController, setTimeout:()=>0, clearTimeout(){}, setInterval:()=>0, clearInterval(){},
  console, URL, URLSearchParams, Promise, Date, performance:{now:()=>0}
};
runInNewContext(source, world);
await settle();
const paths=()=>calls.map(c=>c.path).filter(p=>p!=='/api/branding');
const before=paths();
if(scenario==='taken')world.rotaEarly.taken=true;
if(scenario==='changed')document.cookie='rota_csrf=changed';
if(scenario==='left')world.location.hash='#inbox';
if(scenario==='arrived')world.location.hash='#home';
held.resolve();
await settle();
""" + (after or "console.log(JSON.stringify(paths()));")
    return node(script)


DEPARTMENT = '/api/catalogues?boot=true&people_scope=department'


@pytest.mark.parametrize('case,role', [('normal', 'coordinator'), ('pulse first', 'admin')])
def test_fresh_home_waits_for_both_replies_and_asks_for_one_bound_catalogue(client_modules, case, role):
    got = startup_run(client_modules, roles=[role], case=case, after=r"""
const {headers,cache,credentials,signal}=calls.at(-1).options;
console.log(JSON.stringify({before,after:paths(),headers,cache,credentials,aborted:signal.aborted,stored:store.size}));
""")
    assert got == {'before': ['/api/me', '/api/pulse'], 'after': ['/api/me', '/api/pulse', DEPARTMENT],
                   'headers': {'Accept': 'application/json', 'X-Rota-Client': 'v', 'X-Rota-Notice-Kinds': 'duty_reminder',
                               'X-Session-Id': 'original'},
                   'cache': 'no-store', 'credentials': 'same-origin', 'aborted': False, 'stored': 0}


@pytest.mark.parametrize('case', [
    'staff', 'billing', 'approver', 'support', 'restricted', 'malformed', 'signed out', 'unbound',
    '/api/me', '/api/pulse', 'network', 'taken', 'changed', 'lost', 'moved', 'left', 'arrived',
    '/', '/#inbox', '/#home/related', '/?q=test#home', '/signup#home',
])
def test_no_speculative_catalogue_for_other_starts(client_modules, case):
    role = case if case in ('staff', 'billing', 'approver') else 'coordinator'
    paths = startup_run(client_modules, roles=[role], case=case)
    assert not any(path.startswith('/api/catalogues') for path in paths)


def test_remembered_home_keeps_its_own_first_reads(client_modules):
    known = {'account': json.dumps(['id', 'dept', ['coordinator']], separators=(',', ':')),
             'reads': {'#home': ['/api/home']}}
    assert startup_run(client_modules, roles=['coordinator'], case='normal', stored={'rota.first-reads': json.dumps(known)}) == [
        '/api/me', '/api/pulse', '/api/home']


@pytest.mark.parametrize('case,result', [
    ('normal', 'early'), ('offline', 'READ_UNAVAILABLE'), ('denied', 'FORBIDDEN'),
    ('expired', 'fresh'), ('invalidated', 'fresh'), ('new cookie', 'fresh'), ('new session', 'fresh'),
])
def test_home_catalogue_has_the_ordinary_early_reply_lifetime(client_modules, case, result):
    got = startup_run(client_modules, roles=['coordinator'], case=case, after=f"""
const api=await import({json.dumps((client_modules / 'api.js').as_uri())});
const path={json.dumps(DEPARTMENT)};
""" + r"""
const sent=[], early=world.rotaEarly.replies.get(path);
globalThis.rotaEarly=world.rotaEarly;globalThis.document=document;
globalThis.window=Object.assign(new EventTarget(),{clearTimeout});
globalThis.fetch=async url=>{sent.push(url);return Response.json({people:[{id:'fresh'}]});};
await api.request('/api/me');
await api.background('/api/pulse');
if(scenario==='expired')early.at-=60000;
if(scenario==='invalidated')api.forgetReads(new Set(['catalogue']));
if(scenario==='new cookie')document.cookie='rota_csrf=changed';
if(scenario==='new session')api.clearSessionState();
const value=await api.background(path).then(data=>data.people[0].id,e=>e.code);
console.log(JSON.stringify([value,sent,early.stop.signal.aborted,world.rotaEarly.replies.size]));
""")
    assert got == [result, [DEPARTMENT] if result == 'fresh' else [], result == 'fresh', 0]


def test_startup_reads_account_and_pulse_side_by_side_for_a_normal_account(client_modules):
    assert startup_run(client_modules, roles=["coordinator", "staff"]) == ["/api/me", "/api/pulse"]


def test_startup_skips_pulse_for_a_known_billing_only_browser(client_modules):
    stored = {"rota.first-reads": json.dumps({"account": json.dumps(["id", "dept", ["billing"]]), "day": "today", "reads": {}})}
    assert startup_run(client_modules, roles=["billing"], stored=stored) == ["/api/me"]


def test_new_billing_only_startup_has_one_pulse_and_uses_plan_page(client_modules):
    assert startup_run(client_modules, roles=["billing"]).count("/api/pulse") <= 1
    source = (Path(__file__).resolve().parents[1] / "apps/web/src/app.ts").read_text(encoding="utf-8")
    assert "const homeTarget=(account=me)=>billingAccount(account)?'configuration/billing':'home';" in source
    assert "readRoute(homeTarget())" in source


def pulse_harness(client_modules):
    source = (client_modules / "app.js").read_text(encoding="utf-8")
    on_pulse = cut(source, r"\n(async function onPulse\(given\) \{.*?\n\})\n")
    return live_state(source) + on_pulse


def test_refused_pulse_rechecks_me_and_unchanged_roles_do_not_loop(client_modules):
    got = node(pulse_harness(client_modules) + r"""
    let me={roles:['staff'],organisation:{input_revision:1,availability_revision:1}},seenActivity=null,polling=false,drops=0,reconnectQueued=false,
  connectionInterrupted=false,pulseOwed=false,burst=null,burstTimer=0,deferredPulse=null,connected=true;
let calls=0,release;const background=async()=>{calls++;return new Promise(done=>{release=()=>done({__account_refresh:{roles:['staff'],organisation:me.organisation}});});};
const freshBackground=background,sessionKey=()=>1,sessionChanged=()=>false,followAccess=()=>false,showConnection=()=>{},flushPulse=()=>{};
const first=onPulse();await new Promise(done=>setImmediate(done));const queued=onPulse();await new Promise(done=>setImmediate(done));release();await first;await queued;await new Promise(done=>setImmediate(done));
console.log(JSON.stringify({calls,pulseOwed,burst,reconnectQueued}));process.exit(0);
""")
    assert got == {"calls": 1, "pulseOwed": False, "burst": None, "reconnectQueued": False}


@pytest.mark.parametrize(
    ("status", "code", "expected", "expired"),
    [(200, None, "refresh", []), (403, "FORBIDDEN", "FORBIDDEN", ["FORBIDDEN"]),
     (401, "SESSION_EXPIRED", "SESSION_EXPIRED", ["SESSION_EXPIRED"]),
     (500, "SERVER_ERROR", "SERVER_ERROR", []), (0, "NETWORK", "READ_UNAVAILABLE", [])],
)
def test_pulse_refusal_revalidation_preserves_or_ends_the_session_as_me_says(
    client_modules, status, code, expected, expired
):
    response = json.dumps({"error": {"code": code, "message": "Synthetic"}}) if status else "network"
    account = {"identity_id": "id", "department": {"id": "dept"}, "roles": ["staff", "billing"]}
    me_response = json.dumps(account) if status == 200 else response
    script = f"""
const api=await import({json.dumps((client_modules/'api.js').as_uri())});
globalThis.document={{cookie:''}};globalThis.window=new EventTarget();const expired=[];
window.addEventListener('session-expired',e=>expired.push(e.detail.code));
const account={json.dumps(account)},sent=[];
globalThis.fetch=async path=>{{sent.push(path);if(path==='/api/pulse')return new Response(JSON.stringify({{"error":{{code:'FORBIDDEN',message:'No pulse'}}}}),{{status:403}});
  {('throw new TypeError(\'offline\');' if status == 0 else f'return new Response({json.dumps(me_response)},{{status:{status}}});')}
}};
const result=await api.request('/api/pulse').then(value=>({{kind:'ok',roles:value.__account_refresh?.roles||null}}),e=>({{kind:'error',code:e.code,status:e.status}}));
console.log(JSON.stringify({{result,expired,sent}}));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    got = json.loads(out.stdout)
    if expected == "refresh":
        assert got["result"] == {"kind": "ok", "roles": ["staff", "billing"]}
    else:
        assert got["result"]["code"] == expected
    assert got["expired"] == expired
    assert got["sent"] == ["/api/pulse", "/api/me"]


def test_role_loss_clears_offline_state_and_closes_a_lost_page_window(client_modules):
    source = (client_modules / "app.js").read_text(encoding="utf-8")
    follow = cut(source, r"\n(function followAccess\(now\) \{.*?\n\})\n")
    draw = cut(source, r"\n(function drawForRoles\(roles, keeps\) \{.*?\n\})\n")
    assert "drawForRoles(has" in follow
    assert "closeDialog(d)" in draw and "closeDock()" in draw and "clearOfflineDuties()" in draw


@pytest.mark.parametrize(("address", "said"), [("home", "starts again"), ("schedule/week", "starts again"), ("configuration/billing", "drawn")])
def test_fewer_roles_leave_plan_and_billing_with_nothing_of_the_page_before(client_modules, address, said):
    """The compiled access rule with the compiled restart and redraw: windows, panels and remembered reads go first."""
    source = (client_modules / "app.js").read_text(encoding="utf-8")
    parts = "\n".join(cut(source, pattern) for pattern in (
        r"\n(function drawForRoles\(roles, keeps\) \{.*?\n\})\n", r"\n(function startAgain\(said\) \{.*?\n\})\n"))
    got = run_modules(client_modules, access_rule(client_modules) + parts + f"\nlet [view,...routeParts]={json.dumps(address)}.split('/');" + r"""
const none=()=>{},no=()=>false,list=()=>[],log=[],kept=new Set(['rota.first-reads','rota.prefs']);
globalThis.localStorage={removeItem:key=>kept.delete(key)};
let me={identity_id:'one',roles:['billing','staff'],department:{id:'a'}},shown='#'+[view,...routeParts].join('/'),dock='notifications',open=[{querySelector:()=>null}];
let renderSerial=0,drops=0,stream=null,streamJobs=new Set(),outlived=null;
const routeQuery=new URLSearchParams(),sourcePublication='',showsDraft=false,workspaceId='',exportServerState={},answers=[],FROM_BEST=[],SAVE_OUTCOME={};
const document={querySelector:()=>null,querySelectorAll:q=>q.startsWith('dialog[open]')?[...open]:[]},root={replaceChildren:none};
const schedSubPage=()=>'',writeAddress=to=>{shown=to;},startAsAnother=none,recoveryAccountKey=who=>who.identity_id;
const closeDialog=d=>{open=open.filter(x=>x!==d);},closeDialogs=()=>{open=[];},dockKey=()=>dock,closeDock=()=>{dock='';};
const dockDirty=no,ownSavingNow=no,stillSaid=no,allowed=no,typedWords=list,toastsNow=list,unsentSaves=()=>0,totalOf=()=>0,stepSaveBlock=()=>null;
const dropSteps=none,dropHoverCard=none,closePopover=none,wordsOnly=none,tellSaves=none,clearOfflineDuties=none,applyDriftInputs=none,forgetReads=none,forgetSchedule=none;
const forgetDraftFixes=none,setEarlier=none,clearSessionState=none,manualAccessRead=none,el=none,note=none,notify=none,showTyped=none,sayEnded=none;
const forgetSession=()=>{me=null;},now=how=>log.push([how,shown,open.length,dock,[...kept]]);
const boot=async()=>{now('starts again');me={identity_id:'one',roles:['billing']};},startForRoles=async()=>now('drawn');
followAccess({roles:['billing'],department_id:'a'});await new Promise(done=>setImmediate(done));console.log(JSON.stringify(log));process.exit(0);""")
    assert got == [[said, "#configuration/billing", 0, "", ["rota.prefs"]]]


def test_preserve_stored_billing_role_choice_remains_visible_and_round_trips(client_modules):
    source = (Path(__file__).resolve().parents[1] / "apps/web/src/forms.ts").read_text(encoding="utf-8")
    preserved = re.search(r"const preserveStoredRoleChoices=.*?\n\};", source, re.S).group(0)
    preserved = preserved.replace("(choices:Choice[],values:unknown):Choice[]", "(choices,values)")
    got = node("const roleLabel=r=>r==='billing'?'Billing':r;" + preserved + r"""
const choices=preserveStoredRoleChoices([{value:'staff',label:'Staff'}],['billing']);
const selected=['billing'];console.log(JSON.stringify({values:choices.map(c=>c.value),saved:selected}));process.exit(0);
""")
    assert got == {"values": ["staff", "billing"], "saved": ["billing"]}

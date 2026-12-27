"""Focused client coverage for startup reads and account access transitions."""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from .test_client_app_fragments import cut, live_state, node


def startup_run(client_modules, *, roles, stored=None):
    startup = (client_modules / "startup.js").read_text(encoding="utf-8")
    startup = re.sub(r"import \{\s*loadingClock\s*\} from './loading_clock\.js';", "", startup)
    script = f"""
const {{runInNewContext}} = await import('node:vm');
const source = {json.dumps(startup)};
const roles = {json.dumps(roles)};
const calls = [];
const store = new Map({json.dumps(list((stored or {}).items()))});
const response = (path) => {{
  const body = path === '/api/me'
    ? {{identity_id:'id', department:{{id:'dept'}}, roles}}
    : path === '/api/pulse' ? {{activity:1, roles}} : {{}};
  return {{ok:true, status:200, clone(){{return this;}}, json:async()=>body, text:async()=>JSON.stringify(body)}};
}};
const document = {{
  cookie: 'rota_csrf=synthetic', readyState: 'complete', currentScript: {{src:'https://rota.test/assets/v/startup.js'}},
  documentElement: {{classList: {{add(){{}}, remove(){{}}}}}},
  head: {{append(){{}}}},
  querySelector(selector) {{
    if (selector === 'meta[name=rota-app]') return {{content:'app.js'}};
    if (selector === 'link[rel=icon]') return {{href:'/bundled.png'}};
    return null;
  }}, querySelectorAll() {{return []; }}, addEventListener() {{}}, createElement() {{
    return {{setAttribute(){{}}, addEventListener(){{}}, classList:{{add(){{}},remove(){{}}}}, append(){{}}}};
  }}
}};
const world = {{document, location:{{pathname:'/',hash:''}}, localStorage:{{
  getItem:key=>store.get(key) ?? null, setItem:(key,value)=>store.set(key,String(value)), removeItem:key=>store.delete(key)
}}, fetch:async path=>{{calls.push(String(path)); return path === '/api/branding' ? response(path) : response(path);}},
  Image:class {{ constructor(){{this.src='';}} decode(){{return Promise.resolve();}} }},
  AbortController, setTimeout:()=>0, clearTimeout(){{}}, setInterval:()=>0, clearInterval(){{}},
  console, URL, URLSearchParams, Promise, Date, performance:{{now:()=>0}}
}};
runInNewContext(source, world);
await new Promise(resolve=>setImmediate(resolve));
await new Promise(resolve=>setImmediate(resolve));
console.log(JSON.stringify(calls.filter(path=>path==='/api/me'||path==='/api/pulse')));
"""
    out = subprocess.run(["node", "--input-type=module", "-e", script], capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout)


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


def test_preserve_stored_billing_role_choice_remains_visible_and_round_trips(client_modules):
    source = (Path(__file__).resolve().parents[1] / "apps/web/src/forms.ts").read_text(encoding="utf-8")
    preserved = re.search(r"const preserveStoredRoleChoices=.*?\n\};", source, re.S).group(0)
    preserved = preserved.replace("(choices:Choice[],values:unknown):Choice[]", "(choices,values)")
    got = node("const roleLabel=r=>r==='billing'?'Billing':r;" + preserved + r"""
const choices=preserveStoredRoleChoices([{value:'staff',label:'Staff'}],['billing']);
const selected=['billing'];console.log(JSON.stringify({values:choices.map(c=>c.value),saved:selected}));process.exit(0);
""")
    assert got == {"values": ["staff", "billing"], "saved": ["billing"]}


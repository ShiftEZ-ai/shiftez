"""maintenance: in a tab still running an older bundle than the server's, a page that fails to draw, an error message, an
error notice or an uncaught error reloads once onto the new bundle. With something unsaved it offers "Reload to update"
instead. The loop guard (sessionStorage, keyed by the target bundle) stops a second reload for the same bundle.
stale_bundle.ts runs here in Node from the compiled client."""
import itertools
import json
import shutil
import subprocess
from pathlib import Path

import pytest

# A synthetic previous storage prefix, as a deployment in the prefix transition serves it (storage_names.ts).
PRIOR = 'prior_app'

SRC = Path(__file__).resolve().parents[1] / 'apps/web/src'
STORE = ("const store=new Map(),reloads=[];globalThis.sessionStorage={getItem:k=>store.has(k)?store.get(k):null,"
         "setItem:(k,v)=>store.set(k,String(v)),removeItem:k=>store.delete(k)};globalThis.location={reload:()=>reloads.push(1)};")


@pytest.fixture(scope='module')
def run(client_modules):
    module = (client_modules / 'stale_bundle.js').as_uri()
    api = (client_modules / 'api.js').as_uri()

    def go(body, payload=None, prefix=PRIOR):
        page = (f"const prefix={json.dumps(prefix)};globalThis.document={{querySelector:q=>"
                "q==='meta[name=\"rota-legacy-client-prefix\"]'&&prefix?{content:prefix}:null};")
        script = (f"{STORE}{page}const m=await import({json.dumps(module)}),a=await import({json.dumps(api)});"
                  "const input=JSON.parse(process.argv[1]),legacy=prefix&&prefix+'.stale-reload',"
                  f"neutral='rota.stale-reload';console.log(JSON.stringify((()=>{{{body}}})()));")
        out = subprocess.run([shutil.which('node'), '--input-type=module', '-e', script, json.dumps(payload)],
                             capture_output=True, text=True, check=True, timeout=30)
        return json.loads(out.stdout)
    return go


def expected(newer, failed, dirty, flagged):
    if not (newer and failed) or flagged:
        return 'none'
    return 'ask' if dirty else 'reload'


def test_the_decision_for_every_case(run):
    cases = list(itertools.product([True, False], repeat=4))
    got = run("return input.map(([newer,failed,dirty,flagged])=>m.staleChoice({own:'old',seen:newer?'new':'old',failed,dirty,"
              "reloadedFor:flagged?'new':''}));", cases)
    assert got == [expected(*c) for c in cases]


def test_unknown_builds_never_reload(run):
    # An API-only server sends no build; a bundle served without its directory has no identity of its own.
    assert run("return [m.staleChoice({own:'old',seen:'',failed:true,dirty:false,reloadedFor:''}),"
               "m.staleChoice({own:'',seen:'new',failed:true,dirty:false,reloadedFor:''})];") == ['none', 'none']


def test_the_guard_is_keyed_by_the_target_bundle(run):
    got = run("const before=m.reloadedFor();const did=m.reloadFor('new');"
              "return [before,did,reloads.length,m.reloadedFor(),"
              "m.staleChoice({own:'old',seen:'new',failed:true,dirty:false,reloadedFor:m.reloadedFor()}),"
              "m.staleChoice({own:'old',seen:'newer',failed:true,dirty:false,reloadedFor:m.reloadedFor()})];")
    assert got == ['', True, 1, 'new', 'none', 'reload']  # once for 'new'; a later bundle may reload again


def test_without_storage_it_never_reloads(run):
    assert run("globalThis.sessionStorage={getItem(){throw 1},setItem(){throw 1}};return [m.reloadFor('new'),reloads.length];") == [False, 0]


def test_updated_is_said_once_after_landing_on_the_bundle(run):
    assert run("sessionStorage.setItem(legacy,m.OWN_BUILD);return [m.justUpdated(),m.justUpdated(),m.reloadedFor()===m.OWN_BUILD];") == [True, False, True]
    assert run("sessionStorage.setItem(legacy,'another');return m.justUpdated();") is False


def test_the_guard_holds_under_either_storage_name(run):
    # As this bundle writes it: under both names (the neutral copy records the previous-name value), and read back.
    assert run("m.reloadFor('next');const copy=JSON.parse(store.get(neutral));"
               "return [store.get(legacy),copy.value,copy.legacy,m.reloadedFor()];") == ['next'] * 4
    # The previous bundle's guard, read after the deploy.
    assert run("store.set(legacy,'old said');return m.reloadedFor();") == 'old'
    # A tab reloaded onto the previous bundle wrote since: the stale neutral copy is never read.
    assert run("m.reloadFor('first');store.set(legacy,'second');return m.reloadedFor();") == 'second'
    # A later bundle that stops writing the previous name records it unchanged: a rollback still reads its value.
    assert run("store.set(legacy,'old');store.set(neutral,JSON.stringify({value:'later',legacy:'old'}));"
               "return m.reloadedFor();") == 'later'
    # "Updated" is said once, and marked under both names.
    assert run("m.reloadFor(m.OWN_BUILD);return [m.justUpdated(),m.justUpdated(),store.get(legacy),"
               "JSON.parse(store.get(neutral)).value].map(v=>v===m.OWN_BUILD+' said'||v);") == [True, False, True, True]


# A storage that refuses writes of one name (a full quota): the guard must still reload exactly once, or never.
REFUSE = ("const refused=new Set(),put=sessionStorage.setItem;"
          "sessionStorage.setItem=(k,v)=>{if(refused.has(k))throw new Error('quota');put(k,v);};"
          "const fail={failed:true,dirty:false,own:'old',seen:'next'};"
          "const again=()=>m.staleChoice({...fail,reloadedFor:m.reloadedFor()});")


def test_with_no_previous_prefix_the_guard_is_kept_under_the_neutral_name_only(run):
    assert run("const did=m.reloadFor('next');return [did,reloads.length,[...store.keys()],m.reloadedFor(),m.justUpdated()];",
               prefix=None) == [True, 1, ['rota.stale-reload'], 'next', False]
    assert run("m.reloadFor(m.OWN_BUILD);return [m.justUpdated(),m.justUpdated(),[...store.keys()]];",
               prefix=None) == [True, False, ['rota.stale-reload']]


def test_a_partly_written_guard_reloads_exactly_once(run):
    # Only the previous name took the guard: it reads back as recorded, so this reload is the one and only.
    assert run(REFUSE + "refused.add(neutral);const did=m.reloadFor('next');"
               "return [did,reloads.length,m.reloadedFor(),again()];") == [True, 1, 'next', 'none']


def test_an_unrecorded_guard_never_reloads_until_storage_takes_it(run):
    # Refused before anything was written: no guard, so no reload; once storage takes it, exactly one reload.
    assert run(REFUSE + "refused.add(legacy);const first=[m.reloadFor('next'),reloads.length,m.reloadedFor()];"
               "refused.clear();const second=[m.reloadFor('next'),reloads.length,again()];return [first,second];") \
        == [[False, 0, ''], [True, 1, 'none']]


def test_updated_is_said_once_when_only_one_name_takes_it(run):
    assert run(REFUSE + "store.set(legacy,m.OWN_BUILD);refused.add(neutral);"
               "return [m.justUpdated(),m.justUpdated(),store.get(legacy)===m.OWN_BUILD+' said'];") == [True, False, True]


def test_the_guard_after_a_partial_write_holds_for_the_previous_bundle_too(run):
    # The previous bundle reads only the previous name: it holds the guard, so that bundle does not reload again either.
    assert run(REFUSE + "refused.add(neutral);m.reloadFor('next');return store.get(legacy);") == 'next'


# maintenance follow-up: an error message, an error notice or an uncaught error in an outdated tab takes the same step.
FAULT = ("const asked=[];let dirty=false;m.staleHooks({unsaved:()=>dirty,ask:()=>asked.push(1)});"
         "m.noticeServerBuild('newer-'+m.OWN_BUILD);")


def test_a_bug_or_server_fault_reloads_once(run):
    got = run(FAULT + "return [m.staleFault(new TypeError('x is undefined')),reloads.length,m.reloadedFor()===m.serverBuild,"
              "m.staleFault(new a.ApiError('BOOM','Server error',500)),reloads.length,asked.length];")
    assert got == ['reload', 1, True, 'none', 1, 0]  # the guard: once per bundle, whatever fails next


def test_with_something_unsaved_it_shows_the_update_bar_instead(run):
    assert run(FAULT + "dirty=true;return [m.staleFault(new TypeError('x')),reloads.length,asked.length];") == ['ask', 0, 1]


def test_refusals_and_lost_connections_are_not_the_bundles(run):
    got = run(FAULT + "return [m.staleFault(new a.ApiError('NETWORK_ERROR','Lost',0)),m.staleFault(new a.ApiError('INVALID','Name is required',422)),"
              "m.staleFault(new Error('declined')),m.staleFault(undefined),reloads.length,asked.length];")
    assert got == ['none', 'none', 'none', 'none', 0, 0]


def test_no_newer_build_known_never_reloads(run):
    assert run("return [m.staleFault(new TypeError('x')),reloads.length];") == ['none', 0]
    assert run("m.noticeServerBuild(m.OWN_BUILD);return [m.staleFault(new TypeError('x')),reloads.length];") == ['none', 0]


def test_every_error_path_reaches_the_one_step():
    stale = (SRC / 'stale_bundle.ts').read_text(encoding='utf-8')
    assert "window.addEventListener('error',e=>void staleFault(e.error));" in stale
    assert "window.addEventListener('unhandledrejection',e=>void staleFault(e.reason));" in stale
    dom = (SRC / 'dom.ts').read_text(encoding='utf-8')
    # notify (every error message: reportError, a button's failed action) and note (a section's error panel).
    assert "{recordError(message,'message shown');staleFault(error);" in dom
    assert "{recordError(message,'notice');staleFault(error);" in dom
    # One reload engine: only stale_bundle.ts decides or reloads.
    for path in SRC.glob('*.ts'):
        if path.name != 'stale_bundle.ts':
            text = path.read_text(encoding='utf-8')
            assert 'staleChoice(' not in text and 'stale-reload' not in text, path.name


def test_the_failed_page_is_where_the_rule_runs():
    app = (SRC / 'app.ts').read_text(encoding='utf-8')
    assert "const update=updateAfter(!(e instanceof ApiError&&e.status===0));" in app
    assert "if(update==='reload')return;" in app
    assert "button('Reload to update'" in app
    # The dirty-close rule and the update bar are app.ts's, given to the one step.
    assert "staleHooks({unsaved:()=>reloadLoses()||ownUnconfirmedNow()||!!document.querySelector('dialog[open]'),ask:()=>newVersion()," in app
    assert "const reloadLoses=()=>unsavedNow()||guardedDirty()||" in app
    # No new polling: the server's build comes from the pulse the app already reads.
    assert "if(!build)return;noticeServerBuild(build);" in app
    # The start-up pulse is one of them: whatever else it does, it takes the counter and hears the build.
    starts = app.split("background<Row>('/api/pulse').then(p=>{")[1:]
    assert len(starts) == 1
    start = starts[0].split('},()=>{})')[0]
    assert '\n' not in start  # the end was found: the step is one line
    assert 'seenActivity=p.activity;' in start and 'noticeNewVersion(p.build);' in start

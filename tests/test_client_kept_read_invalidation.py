"""Regression coverage for stale in-flight kept reads and startup replies."""
import json
import subprocess

from .test_client_autoschedule_live import GLOBALS


def run(script):
    result = subprocess.run(['node', '--input-type=module', '-e', script], capture_output=True, text=True, check=True, timeout=15)
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_invalidated_fairness_read_reloads_once_and_reuses_fresh_answer(client_modules):
    fair = (client_modules / 'fairness.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.fetch=async path=>{sent.push(path);if(sent.length===1){await held;return new Response(JSON.stringify({version:'old'}));}"
        "return new Response(JSON.stringify({version:'new'}));};"
        f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())}),fair=await import({json.dumps(fair)});"
        "const pending=fair.fairnessRead('/api/fairness/goals');api.forgetReads(new Set(['publication']));release();"
        "const got=await pending,fresh=await fair.fairnessRead('/api/fairness/goals');"
        "console.log(JSON.stringify({got,fresh,sent:sent.length}));"
    )
    got = run(script)
    assert got == {'got': {'version': 'new'}, 'fresh': {'version': 'new'}, 'sent': 2}


def test_invalidated_read_on_every_attempt_returns_the_third_newest_answer(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let releases=[],sent=[];globalThis.fetch=path=>{sent.push(path);return new Promise(resolve=>"
        "releases.push(()=>resolve(new Response(JSON.stringify({version:sent.length})))));};"
        f"const api=await import({json.dumps(api)}),o={{scopes:['publication'],cap:4}};"
        "const pending=api.keptRead('/fresh',s=>api.request('/fresh',{signal:s}),o);"
        "const waitFor=async n=>{while(releases.length<n)await Promise.resolve();};"
        "api.forgetReads(new Set(['publication']));releases[0]();await waitFor(2);"
        "api.forgetReads(new Set(['publication']));releases[1]();await waitFor(3);"
        "api.forgetReads(new Set(['publication']));releases[2]();"
        "let got,error=null;try{got=await pending.p;}catch(e){error=e.code||String(e);};"
        "console.log(JSON.stringify({got,error,sent:sent.length}));"
    )
    got = run(script)
    assert got == {'got': {'version': 3}, 'error': None, 'sent': 3}


def test_stale_replacement_keeps_entry_pending_until_fresh_data_lands(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let releases=[],sent=[];globalThis.fetch=path=>{sent.push(path);return new Promise(resolve=>"
        "releases.push(()=>resolve(new Response(JSON.stringify({version:sent.length})))));};"
        f"const api=await import({json.dumps(api)}),o={{scopes:['publication'],cap:4}};"
        "const entry=api.keptRead('/fresh',s=>api.request('/fresh',{signal:s}),o);"
        "const waitFor=async n=>{while(releases.length<n)await Promise.resolve();};"
        "api.forgetReads(new Set(['publication']));releases[0]();await waitFor(2);"
        "const whileFresh={done:entry.done,data:entry.data};releases[1]();const value=await entry.p;"
        "console.log(JSON.stringify({whileFresh,after:{done:entry.done,data:entry.data},value,sent:sent.length}));"
    )
    got = run(script)
    assert got == {
        'whileFresh': {'done': False},
        'after': {'done': True, 'data': {'version': 2}},
        'value': {'version': 2},
        'sent': 2,
    }


def test_held_read_and_refresh_do_not_deadlock_or_issue_third_request(client_modules):
    fair = (client_modules / 'fairness.js').as_uri()
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.fetch=async path=>{sent.push(path);if(sent.length===1){await held;return new Response(JSON.stringify({version:'old'}));}"
        "return new Response(JSON.stringify({version:'new'}));};"
        f"const api=await import({json.dumps(api)}),fair=await import({json.dumps(fair)});"
        "const first=fair.fairnessRead('/api/fairness/goals');api.forgetReads(new Set(['publication']));"
        "const second=await fair.fairnessRead('/api/fairness/goals');release();const firstValue=await first;"
        "console.log(JSON.stringify({second,firstValue,sent:sent.length}));"
    )
    got = run(script)
    assert got == {'second': {'version': 'new'}, 'firstValue': {'version': 'new'}, 'sent': 2}


def test_taken_early_reply_is_discarded_after_forget_and_abort_guards_do_not_retry(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.rotaEarly={cookies:'',taken:false,replies:new Map([['/api/fairness/goals',"
        "{reply:held,at:Date.now(),answered:0,stop:new AbortController()}]])};"
        "globalThis.fetch=async path=>{sent.push(path);return new Response(JSON.stringify({version:'new'}));};"
        f"const api=await import({json.dumps(api)});const early=api.request('/api/fairness/goals');"
        "api.forgetReads(new Set(['publication']));release(new Response(JSON.stringify({version:'old'})));"
        "const earlyGot=await early;const o={scopes:['rules'],cap:4};let answer;"
        "const slow=new Promise(r=>answer=r);globalThis.fetch=async path=>{sent.push(path);await slow;return new Response('{}');};"
        "const dropped=api.keptRead('/drop',s=>api.request('/drop',{signal:s}),o);api.forgetRead('/drop',o);answer();"
        "let droppedCode;try{await dropped.p;}catch(e){droppedCode=e.code;}"
        "const changed=api.keptRead('/session',s=>api.request('/session',{signal:s}),o);api.clearSessionState();"
        "let changedCode;try{await changed.p;}catch(e){changedCode=e.code;}"
        "const left=api.keptRead('/left',s=>api.request('/left',{signal:s}),o);api.leavePage();await left.p;"
        "console.log(JSON.stringify({earlyGot,droppedCode,changedCode,sent}));"
    )
    got = run(script)
    assert got == {
        'earlyGot': {'version': 'new'},
        'droppedCode': 'PAGE_LEFT',
        'changedCode': 'SESSION_CHANGED',
        'sent': ['/api/fairness/goals', '/drop', '/session', '/left'],
    }


def test_projection_invalidation_keeps_in_flight_kept_read_shared(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.fetch=async path=>{sent.push(path);await held;return new Response(JSON.stringify({version:'same'}));};"
        f"const api=await import({json.dumps(api)}),o={{scopes:['catalogue'],cap:2}};"
        "const first=api.keptRead('/catalogue',s=>api.request('/catalogue',{signal:s}),o);"
        "api.forgetReads(new Set(['catalogue']),null,true);const second=api.keptRead('/catalogue',s=>api.request('/catalogue',{signal:s}),o);"
        "release();console.log(JSON.stringify({same:first===second,first:await first.p,second:await second.p,sent:sent.length}));"
    )
    got = run(script)
    assert got == {'same': True, 'first': {'version': 'same'}, 'second': {'version': 'same'}, 'sent': 1}


def test_lru_eviction_does_not_retry_an_in_flight_kept_read(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.fetch=async path=>{sent.push(path);await held;return new Response(JSON.stringify({version:'original'}));};"
        f"const api=await import({json.dumps(api)}),o={{scopes:['catalogue'],cap:1}};"
        "const first=api.keptRead('/first',s=>api.request('/first',{signal:s}),o);"
        "api.keptRead('/second',s=>api.request('/second',{signal:s}),o);release();"
        "console.log(JSON.stringify({data:await first.p,sent}));"
    )
    got = run(script)
    assert got == {'data': {'version': 'original'}, 'sent': ['/first', '/second']}


def test_stale_early_reply_after_page_left_throws_without_replacement_fetch(client_modules):
    api = (client_modules / 'api.js').as_uri()
    script = (
        GLOBALS + "globalThis.localStorage={getItem:()=>null,setItem(){},removeItem(){}};"
        "let release;const held=new Promise(r=>release=r),sent=[];"
        "globalThis.rotaEarly={cookies:'',taken:false,replies:new Map([['/api/early',"
        "{reply:held,at:Date.now(),answered:0,stop:new AbortController()}]])};"
        "globalThis.fetch=async path=>{sent.push(path);return new Response(JSON.stringify({version:'replacement'}));};"
        f"const api=await import({json.dumps(api)});const pending=api.get('/api/early');"
        "api.leavePage();api.forgetReads(new Set(['catalogue']));"
        "release(new Response(JSON.stringify({version:'old'})));let code;"
        "try{await pending;}catch(e){code=e.code;}"
        "console.log(JSON.stringify({code,sent}));"
    )
    got = run(script)
    assert got == {'code': 'PAGE_LEFT', 'sent': []}

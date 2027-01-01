"""Session boundaries for workspace discovery, one-shot switching and late answers."""
import json

import pytest

from .test_client_app_fragments import node

SETUP = r"""
import assert from 'node:assert/strict';
globalThis.document={cookie:'rota_csrf=before'};
globalThis.window=Object.assign(new EventTarget(),{setTimeout,clearTimeout});
let locked=false,locks=0;
Object.defineProperty(globalThis,'navigator',{value:{locks:{request:async(name,options,run)=>{
  assert.equal(name,'rota.session-renewal');assert.equal(locked,false);
  locked=true;locks++;
  try{return await run();}finally{locked=false;}
}}}});
const source={identity_id:'one',organisation:{id:'a'},department:{id:'here'}};
const target={organisation_id:'b',department_id:'there'};
const choices={current:{organisation_id:'a',department_id:'here'},organisations:[
  {id:'a',name:'First',departments:[{id:'here',name:'Current'}]},
  {id:'b',name:'Second',departments:[{id:'there',name:'Other'}]},
]};
const json=(value,id='old',status=200)=>new Response(JSON.stringify(value),{
  status,headers:id?{'X-Session-Id':id}:{}});
const controller=new AbortController(),calls=[];
let get=()=>json(choices),post,proof;
globalThis.fetch=async(path,o)=>{
  if(path==='/api/me')return json(source);
  calls.push([path,o.method||'GET',o.headers.get('X-Session-Id'),o.headers.get('X-CSRF-Token'),locked]);
  if(path==='/auth/session')return proof();
  if(path!=='/api/me/context')throw Error('Unexpected request');
  if(!o.method)return get();
  assert.deepEqual(JSON.parse(o.body),target);
  return post();
};
const me=await api.request('/api/me');
const open=()=>api.workspaceChoices(me,controller.signal);
const leave=()=>{api.retireWorkspace();api.clearSessionState();};
"""


def run(client_modules, script):
    prefix = f"const api=await import({json.dumps((client_modules / 'api.js').as_uri())});"
    return node(prefix + SETUP + script + "\nconsole.log(JSON.stringify(calls));")


def test_workspace_choices_only_while_bound_to_this_account_and_dialog(client_modules):
    assert run(client_modules, """
      await assert.rejects(api.workspaceChoices({...me,support:{}},controller.signal));
      await assert.rejects(api.workspaceChoices({...me,identity_id:'another'},controller.signal));
      assert.equal(calls.length,0);
      get=()=>json(choices,'different');await assert.rejects(open());
      get=()=>json({...choices,current:target});await assert.rejects(open());
      get=()=>json({...choices,organisations:choices.organisations.slice(1)});await assert.rejects(open());
      get=()=>json(choices);const {choose}=await open();
      await assert.rejects(choose(choices.current,leave));
      await assert.rejects(choose({...target,organisation_id:'a'},leave));
      document.cookie='rota_csrf=other';
      await assert.rejects(choose(target,leave));
      proof=()=>new Response(null,{status:401});
      await assert.rejects(api.request('/api/write',{method:'POST'}));
    """) == [["/api/me/context", "GET", "old", None, False]] * 4 + [
        ["/auth/session", "HEAD", "old", "other", True]]


@pytest.mark.parametrize("drop", ["controller.abort()", "api.clearSessionState()", "document.cookie='rota_csrf=new'"])
def test_ignore_a_late_list_of_departments(client_modules, drop):
    assert run(client_modules, """
      let resolve;get=()=>new Promise(done=>{resolve=done;});
      const waiting=open();
    """ + drop + """
      ;resolve(json(choices));await assert.rejects(waiting);
    """) == [["/api/me/context", "GET", "old", None, False]]


@pytest.mark.parametrize(("answer", "result", "verified"), [
    ("ok", "switched", "new"), ("lost", "unknown", None), ("unchanged", "unknown", None),
    ("missing", "unknown", None), ("old", "unknown", None), ("ambiguous", "unknown", None),
    ("wrong", "unknown", "new"), ("offline", "unknown", "new"), ("late", "superseded", "new"),
    ("post-late", "superseded", None), ("again", "sign-in", "old"), ("removed", "denied", "old"),
])
def test_only_a_proven_rotation_leaves_the_old_document(client_modules, answer, result, verified):
    calls = run(client_modules, f"const answer={json.dumps(answer)},expected={json.dumps(result)};" + """
      const {choose}=await open(),signal=api.pageReadSignal();
      let finish;
      post=()=>new Promise(done=>{finish=()=>{
        if(answer==='lost')return done(Promise.reject(Error('offline')));
        if(answer==='again')return done(json({error:{code:'SIGN_IN_AGAIN'}},null,409));
        if(answer==='removed')return done(json({error:{code:'NOT_FOUND'}},null,404));
        if(answer!=='unchanged')document.cookie='rota_csrf=after';
        if(answer==='post-late')api.clearSessionState();
        const id=answer==='missing'?null:answer==='ambiguous'?'new, other':answer==='old'?'old':'new';
        done(json({...target,session_id:'never-trust-json'},id));
      }});
      proof=()=>{
        if(answer==='offline')throw Error('lost');
        if(answer==='late')api.clearSessionState();
        const id=answer==='wrong'?'other':['again','removed'].includes(answer)?'old':'new';
        return new Response(null,{status:204,headers:{'X-Session-Id':id}});
      };
      const pending=choose(target,leave);
      assert.equal(signal.aborted,true);
      await assert.rejects(choose(target,leave));
      await assert.rejects(api.request('/api/write',{method:'POST'}));
      finish();assert.equal(await pending,expected);
      assert.equal(api.boundSessionId(),undefined);
      assert.equal(locks,calls.length-1);
    """)
    expected = [["/api/me/context", "GET", "old", None, False],
                ["/api/me/context", "POST", "old", "before", True]]
    if verified:
        expected.append(["/auth/session", "HEAD", verified, "before" if verified == "old" else "after", True])
    assert calls == expected


def test_queued_logout_keeps_the_original_id_and_never_uses_an_unbound_logout(client_modules):
    assert run(client_modules, """
      const logout=api.prepareLogout();
      api.clearSessionState();
      document.cookie='rota_csrf=later';
      const fetch=globalThis.fetch;
      globalThis.fetch=(path,o)=>{
        if(path!=='/auth/logout')return fetch(path,o);
        calls.push([path,o.headers.get('X-Session-Id'),locked]);
        return Promise.resolve(json({error:{code:'SESSION_EXPIRED'}},null,401));
      };
      assert.deepEqual(await logout(),{ended:true});
    """) == [["/auth/logout", "old", True]]


def test_recheck_the_account_after_waiting_for_a_renewal_lock(client_modules):
    assert run(client_modules, """
      const {choose}=await open();
      let release;
      navigator.locks.request=(name,options,run)=>new Promise(resolve=>{release=()=>resolve(run());});
      const waiting=choose(target,leave);
      await assert.rejects(choose(target,leave));
      await assert.rejects(api.request('/api/write',{method:'POST'}));
      document.cookie='rota_csrf=other';
      release();await assert.rejects(waiting);
      assert.equal(api.boundSessionId(),'old');
    """) == [["/api/me/context", "GET", "old", None, False]]

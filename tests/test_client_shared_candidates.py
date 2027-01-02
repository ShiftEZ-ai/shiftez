"""Real client modules: same-key Fix list and panel consumers own one wait together."""
import json
import subprocess

import pytest


COMMON = """
import assert from 'node:assert/strict';
const api=await import(API_URL),candidates=await import(CANDIDATES_URL);
const key='workspace:7:session::finding',body=f=>({workspace_id:'workspace',shift_id:'session',finding_key:f});
const calls=[];
const deferred=()=>{let resolve,reject;const p=new Promise((yes,no)=>{resolve=yes;reject=no;});return {p,resolve,reject};};
const read=(body,o)=>{const d=deferred();calls.push({body,o,...d});return d.p;};
const asks=candidates.askRegistry(read);api.onSessionReset(()=>asks.reset());
const hold=(surface,k=key,finding='')=>asks.held(surface,k,body,finding);
const stop=surface=>asks.stop(surface);
const stopped=(n=0)=>calls[n].o.stopped();
const result={candidates:[{person_id:'p1',status:'ok'}],source_fingerprint:'fp'};
globalThis.window={clearTimeout};
"""


def check(client_modules, script):
    imports = {'API_URL': 'api.js', 'CANDIDATES_URL': 'candidates.js'}
    source = COMMON
    for marker, filename in imports.items():
        source = source.replace(marker, json.dumps((client_modules / filename).as_uri()))
    run = subprocess.run(['node', '--input-type=module', '-e', source + script],
                         capture_output=True, text=True, timeout=15)
    assert run.returncode == 0, run.stderr


@pytest.mark.parametrize('creator', ['fix', 'panel'])
@pytest.mark.parametrize('leaving_creator', [False, True])
@pytest.mark.parametrize('switch', [False, True])
def test_same_key_wait_survives_either_surface_leaving(client_modules, creator, leaving_creator, switch):
    other = 'panel' if creator == 'fix' else 'fix'
    leaving, remaining = (creator, other) if leaving_creator else (other, creator)
    left_result = 'first' if leaving == creator else 'second'
    kept_result = 'second' if left_result == 'first' else 'first'
    action = f"const next=hold({json.dumps(leaving)},'different-session');" if switch else f"stop({json.dumps(leaving)});"
    check(client_modules, f"""
const first=hold({json.dumps(creator)}),second=hold({json.dumps(other)});
const firstResult=first.final.catch(e=>e.code),secondResult=second.final.catch(e=>e.code);
assert.equal(calls.length,2,'each same-key consumer owns one server token');
assert.notEqual(first.final,second.final);
assert.equal(hold({json.dumps(creator)}),first,'the same surface joins its existing same-key consumer');
assert.equal(calls.length,2);
let pages=0;second.on.add(()=>pages++);
{action}
const leftIndex={0 if left_result == 'first' else 1},keptIndex={1 if left_result == 'first' else 0};
assert.equal(stopped(leftIndex),true,'the leaving consumer is stopped');
assert.equal(stopped(keptIndex),false,'the other surface still needs its own request');
calls[leftIndex].o.onPage(result);assert.equal(pages,0,'a stopped consumer cannot publish a late page');
calls[keptIndex].o.onPage(result);assert.equal(pages,1);
calls[leftIndex].resolve(result);calls[keptIndex].resolve(result);
assert.equal(await {left_result}Result,'STOPPED');
assert.deepEqual(await {kept_result}Result,result);
stop({json.dumps(remaining)});
assert.equal(stopped(keptIndex),true,'the last consumer stops its wait');
if({json.dumps(switch)}){{calls[2].resolve(result);await next.final;}}
""")


@pytest.mark.parametrize('reset', [False, True])
def test_last_close_or_signout_stops_old_wait_without_evicting_reopened_same_key(client_modules, reset):
    action = 'api.clearSessionState();' if reset else "stop('fix');stop('panel');"
    check(client_modules, f"""
const first=hold('fix'),second=hold('panel');const oldFailure=first.final.catch(e=>e.code);
const otherFailure=second.final.catch(e=>e.code);
let pages=0;first.on.add(()=>pages++);
{action}
assert.equal(stopped(0),true);assert.equal(stopped(1),true);
const reopened=hold('panel');assert.equal(calls.length,3);assert.equal(stopped(2),false);
assert.equal(stopped(0),true,'reopening must not revive the old wait');
calls[0].o.onPage(result);assert.equal(pages,0,'late old pages cannot update consumers');
calls[0].reject(Object.assign(new Error('stopped'),{{code:'STOPPED'}}));assert.equal(await oldFailure,'STOPPED');
calls[1].reject(Object.assign(new Error('stopped'),{{code:'STOPPED'}}));assert.equal(await otherFailure,'STOPPED');
const joined=hold('fix');assert.equal(calls.length,4,'old cleanup must preserve the replacement');
assert.notEqual(joined.final,reopened.final);calls[2].resolve(result);calls[3].resolve(result);
assert.deepEqual(await reopened.final,result);assert.deepEqual(await joined.final,result);
""")


def test_late_post_cancels_only_the_abandoned_job_and_preserves_reopened_request(client_modules):
    check(client_modules, """
const posts=[],released=[];
const jobRead=(body,o)=>candidates.askCandidates(body,{
  post:()=>{const d=deferred();posts.push(d);return d.p;},
  wait:async(job,x)=>x.stop()?null:{status:'succeeded',result},
  release:(job,token)=>released.push([job.id,token])
},o);
const local=candidates.askRegistry((b,o)=>jobRead(b,o));
const first=local.held('fix',key,body,'');const failure=first.final.catch(e=>e.code);
local.stop('fix');
const reopened=local.held('panel',key,body,'');
posts[0].resolve({job:{id:'abandoned'},consumer_token:'abandoned-token'});assert.equal(await failure,'STOPPED');
assert.deepEqual(released,[['abandoned','abandoned-token']]);
const joined=local.held('fix',key,body,'');assert.equal(posts.length,3);
assert.notEqual(joined.final,reopened.final);
posts[1].resolve({job:{id:'current'},consumer_token:'current-token'});
posts[2].resolve({job:{id:'current-2'},consumer_token:'current-token-2'});
assert.deepEqual(await reopened.final,{...result,provisional_page:false});
assert.deepEqual(await joined.final,{...result,provisional_page:false});
assert.deepEqual(released,[['abandoned','abandoned-token']]);
""")


def test_issue_gone_fallback_runs_only_for_an_active_wait(client_modules):
    check(client_modules, """
const old=hold('fix',key,'finding');const failure=old.final.catch(e=>e.code);
stop('fix');
calls[0].reject(Object.assign(new Error('gone'),{code:'ISSUE_GONE'}));await failure;
assert.equal(calls.length,1,'an abandoned ask cannot start a fallback job');
const active=hold('panel',key,'finding');
calls[1].o.onPage(result);
calls[1].reject(Object.assign(new Error('gone'),{code:'ISSUE_GONE'}));
await Promise.resolve();assert.equal(calls.length,3);assert.equal(calls[2].body.finding_key,'');
calls[1].o.onPage(result);assert.equal(active.page,null,'the old finding cannot seed the fallback');
calls[2].o.onPage(result);assert.deepEqual(active.page,result);
calls[2].resolve(result);assert.equal((await active.final).issue_gone,true);
""")


def test_bench_replay_joins_one_private_check_with_its_early_pages(client_modules):
    check(client_modules, """
const prepared=asks.prepare('bench',key,body,'inputs',r=>r.source_fingerprint==='fp');
assert.equal(asks.has(key),false,'not available to a panel before replay');
calls[0].o.onPage({...result,provisional_page:true});
let bench;
prepared.replay(()=>{bench=asks.held('bench',key,body,'','inputs');});
prepared.release();
assert.equal(calls.length,1);
assert.equal(stopped(),false);
assert.equal(bench.page.provisional_page,true);
assert.deepEqual(bench.page.candidates,result.candidates);
let people=[];
bench.on.add(page=>people.push(...page.candidates.map(c=>c.person_id)));
calls[0].o.onPage(candidates.mergePage(result,{candidates:[{person_id:'p2'}]}));
assert.deepEqual(people,['p1','p2']);
assert.equal(asks.held('bench',key,body,'','inputs'),bench);
calls[0].resolve(result);
assert.deepEqual(await bench.final,result);
assert.equal(bench.page,null,'a settled check no longer offers its provisional order');
""")


def test_abandoned_prestart_releases_only_its_own_token_even_after_a_late_post(client_modules):
    check(client_modules, """
const posts=[],released=[],waits=[];
const local=candidates.askRegistry((b,o)=>candidates.askCandidates(b,{
  post:()=>{const d=deferred();posts.push(d);return d.p;},
  wait:(job,x)=>{const d=deferred();waits.push({...d,x});return d.p;},
  release:(job,token)=>released.push(token)
},o));
const queued=consumer_token=>({job:{id:'shared'},consumer_token});
const late=local.prepare('bench',key,body,'old',()=>true);
const next=local.prepare('bench',key,body,'now',()=>true);
late.release();
const panel=local.held('panel',key,body);
posts[0].resolve(queued('late'));
posts[1].resolve(queued('current'));
posts[2].resolve(queued('panel'));
await Promise.resolve();
assert.deepEqual(released,['late']);
assert.equal(waits.length,2);
next.release();next.release();
assert.deepEqual(released,['late','current']);
assert.equal(waits[0].x.stop(),true);
assert.equal(waits[1].x.stop(),false);
waits[0].resolve(null);
waits[1].resolve({status:'succeeded',result});
assert.deepEqual(await panel.final,{...result,provisional_page:false});
assert.deepEqual(released,['late','current']);
""")


def test_bench_requires_current_inputs_and_rejects_stale_answers(client_modules):
    check(client_modules, """
const early=asks.prepare('bench',key,body,'before',()=>true);
let bench;
early.replay(()=>{bench=asks.held('bench',key,body,'','after');});
early.release();
assert.equal(calls.length,2);
assert.equal(stopped(0),true);
calls[0].reject(new Error('displaced'));
calls[1].resolve(result);assert.deepEqual(await bench.final,result);
stop('bench');
const wrong=asks.prepare('bench',key,body,'after',r=>r.source_fingerprint==='after');
calls[2].o.onPage(result);
wrong.replay(()=>{bench=asks.held('bench',key,body,'','after');});
assert.equal(bench.page,null);
calls[2].resolve(result);
await assert.rejects(bench.final,{code:'STALE_INPUTS'});
assert.equal(calls.length,3);
""")


def test_session_reset_and_failed_wait_release_a_prestart(client_modules):
    check(client_modules, """
const released=[];
asks.prepare('bench',key,body,'inputs',()=>true);
calls[0].o.held(()=>released.push('old'));
api.clearSessionState();
assert.equal(stopped(0),true);
calls[0].reject(new Error('left'));
const local=candidates.askRegistry((b,o)=>candidates.askCandidates(b,{
  post:async()=>({job:{id:'job'},consumer_token:'failed'}),
  wait:async()=>{throw new Error('unavailable');},
  release:(job,token)=>released.push(token)
},o));
const prepared=local.prepare('bench',key,body,'inputs',()=>true);
let bench;
prepared.replay(()=>{bench=local.held('bench',key,body,'','inputs');});
await assert.rejects(bench.final,/unavailable/);
local.stop('bench');
assert.deepEqual(released,['old','failed']);
""")


def test_bench_replay_does_not_take_a_panel_token_or_mix_its_pages(client_modules):
    check(client_modules, """
const panel=hold('panel');
const early=asks.prepare('bench',key,body,'current',()=>true);
const released=[];
calls[0].o.held(()=>released.push('panel'));
calls[1].o.held(()=>released.push('bench'));
calls[1].o.onPage(result);
assert.equal(panel.page,null);
let bench;
early.replay(()=>{bench=asks.held('bench',key,body,'','current');});
early.release();
assert.equal(calls.length,2);
assert.deepEqual(bench.page.candidates,result.candidates);
assert.deepEqual(released,[]);
api.leavePage();
assert.equal(stopped(1),true);
assert.equal(stopped(0),false);
assert.deepEqual(released,['bench']);
calls[1].resolve(result);
await assert.rejects(bench.final,{code:'STOPPED'});
calls[0].resolve(result);
assert.deepEqual(await panel.final,result);
""")


def test_terminal_job_cannot_republish_progress_from_before_its_failure(client_modules):
    check(client_modules, """
const pages=[],failed={id:'job',status:'failed',error_code:'STALE_INPUTS',
  progress:{result:{...result,provisional_page:true}}};
const answer=candidates.askCandidates(body(''),{
  post:async()=>({job:{id:'job',status:'queued'}}),
  wait:async(job,o)=>{o.seen(failed);return failed;}
},{stopped:()=>false,onPage:page=>pages.push(page)});
assert.equal(await answer.catch(e=>e.code),'STALE_INPUTS');assert.deepEqual(pages,[]);
""")


def test_job_rejection_retires_shared_pages_but_not_an_independent_wait(client_modules):
    check(client_modules, """
const released=[],pages=[],stale=Object.assign(new Error('stale'),{code:'STALE_INPUTS'});
const panel=hold('panel'),failed=panel.final.catch(e=>e.code);
calls[0].o.held(()=>released.push('panel'),'old');
calls[0].o.onPage(result);
const bench=hold('bench');assert.deepEqual(bench.page,result);
calls[1].o.held(()=>released.push('bench'),'old');
calls[1].o.onPage(result);
const fix=hold('fix');calls[2].o.held(()=>released.push('fix'),'new');
fix.on.add(page=>pages.push(page));
calls[0].reject(stale);assert.equal(await failed,'STALE_INPUTS');
assert.deepEqual(pages,[null]);assert.equal(hold('bench').page,null);
assert.equal(hold('fix').page,null);assert.equal(stopped(1),false);assert.equal(stopped(2),false);
calls[1].o.onPage(result);calls[0].o.onPage(result);
assert.deepEqual(pages,[null],'delayed progress from the rejected job stays retired');
const fresh={...result,candidates:[{person_id:'p2',status:'ok'}]};
calls[2].o.onPage(fresh);assert.deepEqual(fix.page,fresh);
calls[1].reject(stale);assert.equal(await bench.final.catch(e=>e.code),'STALE_INPUTS');
assert.deepEqual(pages,[null,fresh]);assert.deepEqual(hold('fix').page,fresh);
assert.equal(hold('bench').page,null);assert.equal(calls.length,3);assert.deepEqual(released,[]);
calls[2].resolve(fresh);assert.deepEqual(await fix.final,fresh);
assert.equal(fix.page,null);assert.deepEqual(released,[]);
""")


@pytest.mark.parametrize('first', ['panel', 'bench'])
@pytest.mark.parametrize('late_token', [False, True])
def test_stale_job_spans_finding_fallback_and_ordinary_keys(client_modules, first, late_token):
    check(client_modules, f"const first='{first}',lateToken={json.dumps(late_token)};" + """
const ordinary='workspace:7:session::',events=[],released=[];
const panel=hold('panel',key,'finding');
calls[0].o.held(()=>{},'issue');
calls[0].reject(Object.assign(new Error('gone'),{code:'ISSUE_GONE'}));
await Promise.resolve();
const bench=hold('bench',ordinary);
assert.deepEqual(calls[1].body,calls[2].body);
const views={panel,bench},requests={panel:calls[1],bench:calls[2]};
const peer=first==='panel'?'bench':'panel',other=views[peer];
const redraw=()=>peer==='bench'?hold('bench',ordinary):hold('panel',key,'finding');
const attach=surface=>requests[surface].o.held(()=>released.push(surface),'shared');
const stale=Object.assign(new Error('stale'),{code:'STALE_INPUTS'});
attach(first);
other.on.add(page=>events.push(page));
const page={...result,provisional_page:true};
if(!lateToken){
  attach(peer);requests[peer].o.onPage(page);
  assert.deepEqual(redraw().page,page);
}
const independent=hold('fix','another-session');
calls[3].o.held(()=>released.push('fix'),'healthy');
calls[3].o.onPage(page);
requests[first].reject(stale);
assert.equal(await views[first].final.catch(e=>e.code),'STALE_INPUTS');
assert.equal(redraw().page,null);
assert.deepEqual(events,lateToken?[]:[page,null]);
assert.deepEqual(released,[]);
stop(first);
if(lateToken)attach(peer);
requests[peer].o.onPage(page);
assert.equal(redraw().page,null);
assert.deepEqual(events,lateToken?[]:[page,null]);
assert.equal(requests[peer].o.stopped(),false);
assert.deepEqual(independent.page,page);
assert.deepEqual(released,[first]);
requests[peer].reject(stale);
assert.equal(await other.final.catch(e=>e.code),'STALE_INPUTS');
calls[3].resolve(result);assert.deepEqual(await independent.final,result);
assert.equal(calls.length,4);
""")


@pytest.mark.parametrize('reset', [False, True])
def test_stale_job_survives_source_close_but_not_session_reset(client_modules, reset):
    check(client_modules, f"const reset={json.dumps(reset)};" + """
const panel=hold('panel'),failed=panel.final.catch(e=>e.code);
calls[0].o.held(()=>{},'shared');
if(reset)api.clearSessionState();
const bench=hold('bench');
calls[1].o.held(()=>{},'shared');
calls[1].o.onPage(result);
assert.deepEqual(bench.page,result);
calls[0].reject(Object.assign(new Error('stale'),{code:'STALE_INPUTS'}));
stop('panel');
assert.equal(await failed,'STALE_INPUTS');
assert.deepEqual(bench.page,reset?result:null);
calls[1].o.onPage(result);
assert.deepEqual(bench.page,reset?result:null);
""")


def test_late_failure_cannot_erase_new_progress_or_restore_a_refused_page(client_modules):
    check(client_modules, """
const panel=hold('panel'),bench=hold('bench'),failed=panel.final.catch(e=>e.code);
calls[0].o.onPage(result);
const fresh={...result,candidates:[{person_id:'p2',status:'ok'}]};
calls[1].o.onPage(fresh);
calls[0].reject(Object.assign(new Error('stale'),{code:'STALE_INPUTS'}));
assert.equal(await failed,'STALE_INPUTS');assert.deepEqual(hold('bench').page,fresh);
const refusal={replace_refusal:'Fixed assignment'};
calls[1].resolve(refusal);assert.deepEqual(await bench.final,refusal);
const fix=hold('fix');assert.equal(fix.page,null);
calls[2].resolve(result);assert.deepEqual(await fix.final,result);
""")


def test_a_job_another_surface_saw_rejected_shows_no_early_page_on_replay(client_modules):
    check(client_modules, """
const panel=hold('panel'),failed=panel.final.catch(e=>e.code),pages=[];
calls[0].o.held(()=>{},'shared');
const early=asks.prepare('bench',key,body,'inputs',()=>true);
calls[1].o.held(()=>{},'shared');
calls[1].o.onPage(result);
calls[0].reject(Object.assign(new Error('stale'),{code:'STALE_INPUTS'}));
assert.equal(await failed,'STALE_INPUTS');
let bench;
early.replay(()=>{bench=asks.held('bench',key,body,'','inputs');});
assert.equal(calls.length,2);assert.equal(bench.page,null);
bench.on.add(page=>pages.push(page));
calls[1].o.onPage(result);assert.deepEqual(pages,[]);
calls[1].resolve(result);assert.deepEqual(await bench.final,result);
""")


def test_a_mismatched_early_answer_leaves_the_same_job_to_other_surfaces(client_modules):
    check(client_modules, """
const panel=hold('panel');
calls[0].o.held(()=>{},'shared');calls[0].o.onPage(result);
const early=asks.prepare('bench',key,body,'inputs',()=>false);
calls[1].o.held(()=>{},'shared');
let bench;
early.replay(()=>{bench=asks.held('bench',key,body,'','inputs');});
calls[1].resolve(result);
assert.equal(await bench.final.catch(e=>e.code),'STALE_INPUTS');
assert.deepEqual(panel.page,result);
calls[0].resolve(result);assert.deepEqual(await panel.final,result);
""")

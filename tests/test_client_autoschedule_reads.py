"""Exercise the panel's actual read chain and the live model, with fetch and painting under test control."""
import json

from .test_client_app_fragments import cut, node
from .test_client_autoschedule_live import GLOBALS


def client(modules):
    return GLOBALS + f"""
import assert from 'node:assert/strict';
const {{get, sessionKey, leavePage, clearSessionState}} = await import({json.dumps((modules/'api.js').as_uri())});
const {{liveFinisher, whileFresh, liveSolution, liveProgress}} = await import({json.dumps((modules/'generation_options.js').as_uri())});
const {{liveModel}} = await import({json.dumps((modules/'autoschedule_motion.js').as_uri())});
const settle = () => new Promise(resolve => setImmediate(resolve));
const path = '/api/jobs/run', statusPath = path + '/status?events=true';
const job = {{id:'run', workspace_id:'rota', kind:'generation', revision:5, attempts:1}};
"""


def panel(modules):
    # Stop at the paint boundary. Keep the real load guards, selection, finish and API in-flight sharing.
    app = (modules / 'app.js').read_text(encoding='utf-8')
    finish = cut(app, r'\n +(const gone = \(\) => [^\n]*serial !== renderSerial && !panel.isConnected;.*?\n +const liveRead = .*?)\n +const fillRest = ')
    load = cut(app, r'\n +(const load = async \(firstRead, since = panelWakes\) => .*?)\n +const had = feedback\.')
    return client(modules) + cut(app, r'\n(const DONE_JOB = .*?;)\n') + r"""
const noop=()=>{}, jobsOf=x=>x.jobs, withEnded=x=>x, alive=p=>p.isConnected, pressing=()=>false;
const liveHooks=noop, panelPulse=noop, noteRunAnswer=noop, markProposal=noop, watchPanelJob=noop, syncRun=noop,
      syncValidate=noop, checkingDraft=noop, pollGenerationWorker=noop, runSilent=noop, runWaits=noop, scoreDelta=noop;
const panelFor=(hidden=false,ready=null)=>{
  const w={id:'rota'}, data={workspace:w}, workspaceId=w.id, state={live:'run',step:3}, st=()=>state;
  const target={hidden,closest:()=>null}, panel={isConnected:true}, serial=0, session=sessionKey(), seenActivity=1, editable=false,
        reused=null, proposal=null, closePanel=null, jobWorkers=new Map(), streamSeen=0, dismissedJobs=new Set();
  let renderSerial=0, loads=0, panelWakes=0, generationApplyEpoch=0, openLoads=0, timer, known=true, queuedPolls=0,
      polling=false, active=false, rearmPoll, jobsKey='', wasRunning={...job,status:'running'};
  let lastJobs={id:w.id,activity:1,outcome:{status:'loaded',data:{jobs:[wasRunning]}}};
  const finished=[], updates=[], liveCode={load:async()=>{await ready;return {liveRun:()=>({
    finish:(row,card)=>finished.push([row,!!card]), update:(row,worker,fresh)=>updates.push([row,!!fresh])})};}};
""" + finish + load + r"""
    return latestRead;
  } finally { clearTimeout(timer); if(forOpen)openLoads--; }
};
return {load, finished, updates, state, held:()=>lastJobs.outcome.data.jobs[0],
  leave:()=>{renderSerial++;panel.isConnected=false;}, apply:()=>generationApplyEpoch++, wake:()=>panelWakes++};
};
const reads=[], history={...job,status:'succeeded',result:{change_count:2}};
const detail={...history,result:{additions:[{shift_id:'b',participant:{person_id:'p'}},{shift_id:'a'}],removals:[]}};
const reply=job=>Response.json({job});
"""


def test_terminal_detail_is_private_to_one_panel_load_and_each_consumer(client_modules):
    result = node(panel(client_modules) + r"""
const counts=[];
for(const status of ['succeeded','failed','cancelled','applied','discarded','queued','running']){
  const row={...detail,status}, running=['queued','running'].includes(status);
  for(const hidden of [false,true]){
    reads.length=0;
    globalThis.fetch=async url=>{reads.push(url);return reply(url===statusPath?{...history,status}:row);};
    const p=panelFor(hidden), shown=await p.load();await settle();
    counts.push(reads.length);
    assert.deepEqual(reads,running?[statusPath]:[statusPath,path]);
    if(running){
      assert.deepEqual(p.updates,[[{...history,status},true]]);
      assert.deepEqual(p.finished,[]);
    }else{
      assert.deepEqual(p.finished,[[row,hidden&&status==='succeeded']]);
      assert.equal(p.state.live,'');
      if(!hidden){
        assert.deepEqual(shown,row);
        shown.result.additions[0].participant.person_id='changed';
        assert.deepEqual(p.finished[0][0],row);
      }
      p.finished[0][0].result.additions.reverse();
      assert.deepEqual(p.held(),row);
    }
  }
}
console.log(JSON.stringify(counts));
""")
    assert result == [2] * 10 + [1] * 4


def test_held_detail_supersession_navigation_and_reload(client_modules):
    result = node(panel(client_modules) + r"""
for(const action of ['apply','leave','wake','overlap','abort','session']){
  const p=panelFor(), held=Promise.withResolvers(), started=Promise.withResolvers();
  reads.length=0;
  globalThis.fetch=async url=>{
    reads.push(url);
    if(url===statusPath)return reply(history);
    if(reads.length===2){started.resolve();await held.promise;}
    return reply(detail);
  };
  const first=p.load();await started.promise;
  assert.deepEqual(p.finished,[]);
  if(action==='abort')leavePage();
  else if(action==='session')clearSessionState();
  else if(action!=='overlap')p[action]();
  const second=action==='overlap'?p.load():null;
  await settle();held.resolve();
  if(action==='session')await assert.rejects(first,{code:'SESSION_CHANGED'});
  else if(action==='abort')await assert.rejects(first,{code:'PAGE_LEFT'});
  else await first;
  await second;await settle();
  const renewed=action==='overlap'||action==='wake';
  assert.deepEqual(p.finished,renewed?[[detail,false]]:[]);
  assert.equal(p.state.live,renewed?'':'run');
  assert.deepEqual(reads,[statusPath,path,...(renewed?[statusPath]:[]),...(action==='wake'?[path]:[])]);
}
for(const changed of [{attempts:2},{revision:6},{workspace_id:'elsewhere'}]){
  const p=panelFor();reads.length=0;
  globalThis.fetch=async url=>{reads.push(url);return reply(url===statusPath?history:reads.length===2?{...detail,...changed}:detail);};
  assert.deepEqual(await p.load(),detail);await settle();
  assert.deepEqual(p.finished,[[detail,false]]);
  assert.deepEqual(reads,[statusPath,path,path]);
}
// The module can still be in flight after the panel accepted the detail.
for(const action of ['leave','apply','session','replace','repeat']){
  const ready=Promise.withResolvers(), p=panelFor(true,ready.promise);reads.length=0;
  globalThis.fetch=async url=>{reads.push(url);return reply(url===statusPath?history:detail);};
  await p.load();
  if(action==='session')clearSessionState();
  else if(action==='replace')p.state.live='new';
  else if(action==='repeat')await p.load({jobs:[history]});
  else p[action]();
  ready.resolve();await settle();
  assert.deepEqual(p.finished,action==='repeat'?[[detail,true]]:[]);
  assert.equal(p.state.live,action==='repeat'?'':action==='replace'?'new':'run');
  assert.deepEqual(reads,[statusPath,path]);
}
const p=panelFor();reads.length=0;
globalThis.fetch=async url=>{reads.push(url);return reply(url===statusPath?history:detail);};
await p.load();await settle();
assert.deepEqual(await p.load({jobs:[history]}),detail);
assert.deepEqual(p.finished,[[detail,false]]);
console.log(JSON.stringify(reads));
""")
    assert result == ['/api/jobs/run/status?events=true', '/api/jobs/run', '/api/jobs/run']


def test_gap_uses_only_this_status_answers_exact_complete_solution(client_modules):
    live = (client_modules / 'autoschedule_live.js').read_text(encoding='utf-8')
    update = cut(live, r'\n    (function update\(job, .*?)\n    function finish\(')
    result = node(client(client_modules) + r"""
const event=(seq,truncated=false)=>({seq,truncated,adds:[],removes:[]});
const pairs=[{shift_id:'b',person_id:'p'},{shift_id:'a',person_id:'q'}], snapshot={seq:3,pairs};
async function play(events,solution,overrides={},fresh=true){
  const model=liveModel(['closed|c','a|old'],s=>s!=='closed'), id=job.id, tick=()=>{}, reads=[];
  const first={data:{workspace:{id:'rota'}}}, run={hooks:{...first,read:async()=> (await get(statusPath)).job}}, current=run;
  let lastUpdate,lastJob=job,lastWorker,livenessCheckedAt,progress,readAt,catching=false,done=false;
  globalThis.fetch=async url=>{reads.push(url);return Response.json({job:{...job,status:'running',
    progress:{events,solution:reads.length===1?solution:snapshot},...overrides}});};
""" + update + r"""
  const row=(await get(statusPath)).job;
  update(row,null,fresh);await settle();
  const queued=structuredClone(model.queue);model.take();
  return {reads,queued,target:[...model.target],lost:model.lost,seen:model.seen};
}
const gap=[event(1),event(3)], truncated=[event(1),event(2),event(3,true)];
const recovered={reads:[statusPath,statusPath],queued:[{adds:[],removes:[]}],target:['closed|c','b|p','a|q'],lost:false,seen:3};
for(const sol of [null,{...snapshot,seq:2},{...snapshot,seq:4},{seq:3},{...snapshot,truncated:true},{seq:3,pairs:{}},{seq:3,pairs:[null]},
    {seq:3,pairs:[{shift_id:'b'}]},{seq:3,pairs:[{shift_id:'',person_id:'p'}]}]){
  assert.deepEqual(await play(gap,sol),recovered);
}
for(const changed of [{id:'other'},{attempts:2},{revision:4},{workspace_id:'other'}])assert.deepEqual(await play(gap,snapshot,changed),recovered);
assert.deepEqual(await play(gap,snapshot,{},false),recovered);
for(const events of [gap,truncated])assert.deepEqual(await play(events,snapshot),{...recovered,reads:[statusPath]});
assert.deepEqual(await play(gap,{seq:3,pairs:[]}),{...recovered,reads:[statusPath],target:['closed|c']});
console.log(JSON.stringify(await play([event(1)],snapshot)));
""")
    assert result == {'reads': ['/api/jobs/run/status?events=true'], 'queued': [{'adds': [], 'removes': []}],
                      'target': ['closed|c', 'a|old'], 'lost': False, 'seen': 1}

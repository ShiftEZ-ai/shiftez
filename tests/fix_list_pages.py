"""An open page's Fix list beside a reload's: the compiled client runs on each saved edit's real reply (issue 4305)."""
import json
import os
import subprocess

from tests.test_client_app_fragments import cut
from tests.test_client_draft_edit_lifecycle import app_fn

PAGE = r"""
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {isDeepStrictEqual} from 'node:util';
globalThis.window=globalThis;globalThis.document={documentElement:{dataset:{}},cookie:'',addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[]};
globalThis.addEventListener??=()=>{};globalThis.dispatchEvent??=()=>true;globalThis.location={href:'http://page/',origin:'http://page',hash:'',pathname:'/',search:''};
globalThis.matchMedia=()=>({matches:false,addEventListener(){}});
const {states,edits}=JSON.parse(readFileSync(process.env.PAGE_STEPS,'utf8'));
const {readFixList,forgetFixList,lastFixList,applyFixDelta,fixDeltaOf,loadDetail,agrees}=await import(base+'fix_list.js');
const {compareCheckedAt}=await import(base+'edit_delta.js'),{get}=await import(base+'api.js');
const id=states[0].lean.workspace_id,causeShifts=c=>[...new Set([...(c.shift_ids||[]),...(c.action?.scope?.shift_ids||[])])];
const fixKey=(revision,v)=>JSON.stringify([revision,v?.evaluated_at??null,v?.scope??null]);
const fixCache=new Map(),fixReading=new Map(),fixInputs=new WeakMap(),scheduleCache={drafts:new Map()};
let fixFocus=null,fixPanelRota='',fixDraws=0,at=states[0],reads={lean:0,detail:0,refused:0};
const answer=(value,status=200)=>new Response(JSON.stringify(value),{status,headers:{'content-type':'application/json'}});
globalThis.fetch=async path=>{
  const q=new URL(path,'http://page').searchParams;
  if(q.get('view')==='lean'){if(!q.get('group_version_id'))reads.lean++;return answer(at.lean);}
  if(q.get('view')==='full')return answer(at.full);
  reads.detail++;
  const stale=q.get('revision')!==null&&Number(q.get('revision'))!==at.full.revision?'STALE_REVISION'
    :q.get('fingerprint')!==null&&q.get('fingerprint')!==at.full.fingerprint?'STALE_INPUTS':'';
  if(stale){reads.refused++;return answer({error:{code:stale,message:'The Fix list changed'}},409);}
  return answer({workspace_id:id,revision:at.full.revision,fingerprint:at.full.fingerprint,cause:at.full.causes.find(c=>c.id===q.get('cause_id'))});
};
const added=s=>{const g=null;PILL;return added;};
const plain=v=>JSON.parse(JSON.stringify(v)),same=(a,b)=>isDeepStrictEqual(a===undefined?a:plain(a),b===undefined?b:plain(b));
// The check's own job (queued, running, ended) is the page's to follow; until it ends the page keeps the last score, marked
// as being checked, where a reload has none.
const JOB=['checking','stale','check_status','check_queued_at','check_started_at','check_completed_at','could_score_gain'];
const counts=s=>Object.fromEntries(Object.entries(plain(s)).filter(([k])=>!JOB.includes(k)&&!(s.checking&&['score','uncapped_score'].includes(k))).map(([k,v])=>[k,k==='checked_at'&&v?Date.parse(v):v]));
const PROBLEMS=[],page=[];
async function visit(load){
  at=states[0];fixCache.clear();forgetFixList(id,Infinity);
  let list=await readFixList(id);fixCache.set(id,{key:'',list});
  if(load)await Promise.all(list.causes.map(c=>loadDetail(c)));
  for(const [n,edit] of edits.entries()){
    at=states[n+1];fixFocus={rota:id,done:new Map()};reads={lean:0,detail:0,refused:0};
    const diffs=[],was=fixCache.get(id).list,before=plain(was);
    if(edit.reply)applyFixReply(plain(edit.reply));
    assert.ok(same(was,before),'the list held before is never changed in place');
    // Until the page has read the list again, its footer says New only for the check its counts are of.
    const early=added(at.lean.summary),truth=at.lean.causes.filter(c=>c.level==='must'&&c.new).length;
    let kept=!!edit.reply&&fixCache.has(id);
    if(!kept)fixCache.set(id,{key:'',list:await readFixList(id)});
    list=fixCache.get(id).list;
    const fresh=await readFixList(id,'a-reload');
    if(kept&&early!==truth||early>truth)diffs.push(`footer said ${early} new, a reload ${truth}`);
    if(list.causes.map(c=>c.id).join()!==fresh.causes.map(c=>c.id).join())diffs.push('order');
    for(const c of fresh.causes){const mine=list.causes.find(x=>x.id===c.id);
      if(!mine)diffs.push('missing cause');else if(mine.new!==c.new)diffs.push('New mark');
      else if(!load)for(const k of new Set([...Object.keys(mine),...Object.keys(c)]))if(!same(mine[k],c[k]))diffs.push(`${k} of ${c.id}`);}
    if(!load&&!same(counts(list.summary),counts(fresh.summary)))diffs.push(`summary ${JSON.stringify([list.summary,fresh.summary])}`);
    if(list.revision!==fresh.revision)diffs.push('revision');
    if(!same(list.review_items,fresh.review_items))diffs.push('review items');
    if(load){
      const truth=(await get(`/api/workspaces/${id}/fix-list?view=full`)).causes;
      for(const c of list.causes){const full=truth.find(x=>x.id===c.id),read=loadDetail(c);
        if(read)await read;
        for(const k of ['evidence','evidence_hash','checks','rule_lines','finding_keys'])if(!full||!same(c[k],full[k])){diffs.push(`evidence of ${c.id}`);break;}}
      if(reads.refused)diffs.push(`${reads.refused} refused detail reads`);
    }
    page.push({edit:edit.name,load,kept,diffs,reads:{...reads},causes:list.causes.length,new:list.causes.filter(c=>c.new).length});
  }
}
await visit(false);await visit(true);
console.log(JSON.stringify(page));process.exit(0);
"""


def visit(client_modules, tmp_path, states, edits):
    """Two visits through the same edits: one never opens evidence, the other has every cause's evidence open.

    `states`: the lean and full reads before the edits and after each one. `edits`: {name, reply}; without a reply a
    check finished in the background, which the page reads. Returns what each visit saw at each edit."""
    source = (client_modules / 'app.js').read_text(encoding='utf-8')
    pill = cut(source, r'\n {4}(const held = fixCache\.get\(id\)\?\.list, current = [^\n]*;\n {4}const added = [^\n]*;)\n')
    steps = tmp_path / 'steps.json'
    steps.write_text(json.dumps({'states': states, 'edits': edits}), encoding='utf-8')
    script = (f"const base={json.dumps(client_modules.as_uri() + '/')};"
              + PAGE.replace('PILL;', pill)
              + ''.join(app_fn(source, name) for name in ('forgetDraftFixes', 'applyFixReply', 'settleDone')))
    program = tmp_path / 'page.mjs'
    program.write_text(script, encoding='utf-8')
    done = subprocess.run(['node', str(program)], capture_output=True, text=True, timeout=120,
                          env={**os.environ, 'PAGE_STEPS': str(steps)})
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def assert_every_edit_is_a_reload(seen, *, kept=True):
    """No difference after any edit; `kept`: the page applied each reply's patch instead of reading the list."""
    assert [(row['edit'], row['load'], row['diffs']) for row in seen if row['diffs']] == []
    if kept:
        assert [row['edit'] for row in seen if not row['kept']] == []
        assert not any(row['reads']['lean'] for row in seen)

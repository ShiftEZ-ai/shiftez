import {abortSlot,awaitJob,command,latestSignal,pageReadSignal,probeWorkers,request} from './api.js';
import type {Row as Reply} from './types.js';

type Row=Record<string,any>;

/** One candidate check owns one server consumer token. A shared job is never cancelled globally. */
export type AskDeps={post:(body:Row)=>Promise<Row>;wait:(job:Row,o:{seen:(job:Row)=>void;stop:()=>boolean})=>Promise<Row|null>;
  release:(job:Row,token:string)=>unknown};

/** Merge provisional pages by person while retaining the newest facts for each person. */
export function mergePage(held:Row|null,page:Row):Row{
  const by=new Map<string,Row>((held?.candidates||[]).map((c:Row)=>[String(c.person_id),c]));
  for(const c of page.candidates||[])by.set(String(c.person_id),c);
  return {...held,...page,candidates:[...by.values()]};
}

const STALE_WORDS='The rota changed while who can work it was being checked. Nothing was assigned.';

/** Queue or await one consumer. Late answers are ignored after the consumer is inactive. */
export async function askCandidates(body:Row,deps:AskDeps,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;
  held?:(release:()=>void)=>void}):Promise<Row>{
  let queued:Row;
  try{queued=await deps.post(body);}
  catch(error){if(o.stopped())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});throw error;}
  if(o.stopped()){
    const job=queued.job as Row|undefined,token=String(queued.consumer_token||'');
    if(job&&token)void deps.release(job,token);
    throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
  }
  if(Array.isArray(queued.candidates))return {...queued,provisional_page:false};
  const job=queued.job as Row,token=String(queued.consumer_token||'');
  let held:Row|null=null,seen:unknown=null,done=!token;
  const release=()=>{if(done)return;done=true;void deps.release(job,token);};
  o.held?.(release);
  const last=await deps.wait(job,{stop:o.stopped,seen:j=>{
    if(o.stopped())return;
    const page=j.progress?.result;
    if(page&&page!==seen&&page.provisional_page){seen=page;held=mergePage(held,page);if(!o.stopped())o.onPage(held);}
  }}).catch(error=>{release();throw error;});
  if(!last||o.stopped()){release();throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});}
  done=true;
  if(last.status!=='succeeded'||!last.result)throw Object.assign(new Error(last.error_code==='STALE_INPUTS'
    ?STALE_WORDS
    :'Who can work it could not be checked.'),{code:String(last.error_code||'FILL_OPTIONS_FAILED')});
  return {...last.result,provisional_page:false};
}

export const assignFingerprint=(candidate:Row,result:Row)=>String(candidate.assignment_stamp||candidate.source_fingerprint||
  result.assignment_stamp||result.source_fingerprint||'');

export function fillOptions(body:Row,o:{onPage?:(rows:Row)=>void;stopped?:()=>boolean;held?:(release:()=>void)=>void;slot?:string;waitSignal?:AbortSignal}={}):Promise<Reply>{
  const signal=o.slot?latestSignal(o.slot):undefined;
  return <Promise<Reply>>askCandidates(body,{post:b=>probeWorkers().then(up=>{
      if(signal?.aborted||o.stopped?.())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      return request<Row>('/api/planner/fill-options'+(up?'?async_options=true':''),{method:'POST',body:JSON.stringify(b),...(signal?{signal}:{})});
    }),
    wait:(job,x)=>awaitJob(job as {id:string},{...x,signal:signal||o.waitSignal}) as Promise<Row|null>,
    release:(job,token)=>command('job.release',{token},String(job.id)).catch(()=>undefined)},
    {onPage:o.onPage||(()=>{}),stopped:o.stopped||(()=>false),held:o.held});
}

export type HeldAsk={started:number;readonly page:Reply|null;on:Set<(rows:Reply)=>void>;final:Promise<Reply>;release?:()=>void};
type Consumer={active:boolean;wait?:AbortController;done:boolean;entry:Entry;view:HeldAsk;releaseFromServer?:()=>void;surface:string};
type Entry={key:string;stamp:string;started:number;page:Reply|null;on:Set<(rows:Reply)=>void>};

/**
 * Keep one logical key shared between surfaces while each surface owns a separate server consumer token.
 * Replacements get a new entry, so old POSTs, pages and ISSUE_GONE fallbacks cannot revive them.
 */
export function askRegistry(ask:(body:Row,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;held:(release:()=>void)=>void;slot?:string;waitSignal?:AbortSignal})=>Promise<Reply>){
  // Only three surfaces (bench, panel and Fix list). Share pages only for the same input stamp.
  const surfaces=new Map<string,Consumer>();
  const matching=(c:Consumer|undefined,key:string,stamp:string)=>c?.entry.key===key&&c.entry.stamp===stamp;
  const fresh=(key:string,stamp:string):Entry=>({key,stamp,started:Date.now(),page:null,on:new Set()});
  // A window click has no visible consumer until its exact replay. Keep its pages private even from same-key panels.
  let pending:Consumer|undefined,replaying:Consumer|undefined;
  const stopConsumer=(consumer:Consumer)=>{
    if(!consumer.active)return;
    consumer.active=false;
    if(pending===consumer)pending=undefined;
    consumer.wait?.abort();
    if(surfaces.get(consumer.surface)===consumer){
      surfaces.delete(consumer.surface);
      if(!consumer.wait)abortSlot(`fill-options:${consumer.surface}`);
    }
    consumer.releaseFromServer?.();
  };
  const make=(entry:Entry,surface:string,body:(finding:string)=>Row,finding:string,accept?:(rows:Row)=>boolean):Consumer=>{
    const consumer={active:true,done:false,entry,surface} as Consumer;
    if(accept)consumer.wait=new AbortController();
    consumer.view={started:entry.started,get page(){return consumer.active&&!consumer.done?entry.page:null;},on:entry.on,final:Promise.resolve(null as unknown as Reply)};
    const run=(nextFinding:string):Promise<Reply>=>ask(body(nextFinding),{
      // Let a displaced prestart receive its POST reply so askCandidates can release the returned token.
      ...(consumer.wait?{waitSignal:consumer.wait.signal}:{slot:`fill-options:${surface}`}),
      stopped:()=>!consumer.active,
      onPage:rows=>{if(!consumer.active||accept&&!accept(rows))return;entry.page=mergePage(entry.page,rows) as Reply;entry.on.forEach(fn=>fn(entry.page!));},
      held:release=>{consumer.releaseFromServer=release;if(!consumer.active)release();},
    }).catch(error=>{
      if(consumer.active&&nextFinding&&(error as {code?:string}).code==='ISSUE_GONE')
        return run('').then(result=>({...result,issue_gone:true}));
      throw error;
    });
    consumer.view.final=run(finding).then(result=>{
      if(!consumer.active)throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      if(accept&&!accept(result))throw Object.assign(new Error(STALE_WORDS),{code:'STALE_INPUTS'});
      consumer.done=true;return result;
    }).catch(error=>{consumer.done=true;throw error;});
    return consumer;
  };
  const prepare=(surface:string,key:string,body:()=>Row,stamp:string,accept:(rows:Row)=>boolean)=>{
    if(pending)stopConsumer(pending);
    if(matching(surfaces.get(surface),key,stamp))return;
    const own=pending=make(fresh(key,stamp),surface,body,'',accept);
    // The visible consumer handles failure on replay. Abandonment has no UI.
    const signal=pageReadSignal(),leave=()=>stopConsumer(own);
    signal.addEventListener('abort',leave,{once:true,signal:own.wait!.signal});
    const off=()=>signal.removeEventListener('abort',leave);
    own.view.final.then(off,off);
    return {release:()=>{if(pending===own)stopConsumer(own);},
      replay:(send:()=>void)=>{if(signal.aborted)return send();replaying=own;try{send();}finally{replaying=undefined;}}};
  };
  const held=(surface:string,key:string,body:(finding:string)=>Row,finding='',stamp=''):HeldAsk=>{
    const prior=surfaces.get(surface);
    if(prior&&matching(prior,key,stamp))return prior.view;
    if(prior)stopConsumer(prior);
    if(pending&&pending===replaying&&pending.surface===surface&&matching(pending,key,stamp)&&!finding){
      const own=pending;pending=undefined;
      surfaces.set(surface,own);
      return own.view;
    }
    const shared=[...surfaces.values()].find(c=>matching(c,key,stamp));
    const consumer=make(shared?.entry||fresh(key,stamp),surface,body,finding);
    surfaces.set(surface,consumer);
    return consumer.view;
  };
  return {
    held,prepare,
    has:(key:string)=>[...surfaces.values()].some(c=>c.entry.key===key),
    forget:(key:string)=>{if(pending?.entry.key===key)stopConsumer(pending);
      for(const c of surfaces.values())if(c.entry.key===key)stopConsumer(c);},
    stop:(surface:string)=>{const consumer=surfaces.get(surface);if(consumer)stopConsumer(consumer);},
    reset:()=>{if(pending)stopConsumer(pending);for(const c of surfaces.values())stopConsumer(c);},
  };
}

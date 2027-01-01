import {abortSlot,awaitJob,command,latestSignal,probeWorkers,request} from './api.js';
import type {Row as Reply} from './types.js';

type Row=Record<string,any>;
type HoldJob=(release:()=>void,jobId:string)=>void;

/** One candidate check owns one server consumer token. A shared job is never cancelled globally. */
export type AskDeps={post:(body:Row)=>Promise<Row>;wait:(job:Row,o:{seen:(job:Row)=>void;stop:()=>boolean})=>Promise<Row|null>;
  release:(job:Row,token:string)=>unknown};

/** Merge provisional pages by person while retaining the newest facts for each person. */
export function mergePage(held:Row|null,page:Row):Row{
  const by=new Map<string,Row>((held?.candidates||[]).map((c:Row)=>[String(c.person_id),c]));
  for(const c of page.candidates||[])by.set(String(c.person_id),c);
  return {...held,...page,candidates:[...by.values()]};
}

/** Queue or await one consumer. Late answers are ignored after the consumer is inactive. */
export async function askCandidates(body:Row,deps:AskDeps,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;
  held?:HoldJob}):Promise<Row>{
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
  o.held?.(release,job.id);
  const last=await deps.wait(job,{stop:o.stopped,seen:j=>{
    if(o.stopped()||j.status!=='running')return;
    const page=j.progress?.result;
    if(page&&page!==seen&&page.provisional_page){seen=page;held=mergePage(held,page);if(!o.stopped())o.onPage(held);}
  }});
  if(!last||o.stopped()){release();throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});}
  done=true;
  if(last.status!=='succeeded'||!last.result)throw Object.assign(new Error(last.error_code==='STALE_INPUTS'
    ?'The rota changed while who can work it was being checked. Nothing was assigned.'
    :'Who can work it could not be checked.'),{code:String(last.error_code||'FILL_OPTIONS_FAILED')});
  return {...last.result,provisional_page:false};
}

export const assignFingerprint=(candidate:Row,result:Row)=>String(candidate.assignment_stamp||candidate.source_fingerprint||
  result.assignment_stamp||result.source_fingerprint||'');

export function fillOptions(body:Row,o:{onPage?:(rows:Row)=>void;stopped?:()=>boolean;held?:HoldJob;slot?:string}={}):Promise<Reply>{
  const signal=o.slot?latestSignal(o.slot):undefined;
  return <Promise<Reply>>askCandidates(body,{post:b=>probeWorkers().then(up=>{
      if(signal?.aborted||o.stopped?.())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      return request<Row>('/api/planner/fill-options'+(up?'?async_options=true':''),{method:'POST',body:JSON.stringify(b),...(signal?{signal}:{})});
    }),
    wait:(job,x)=>awaitJob(job as {id:string},{...x,...(signal?{signal}:{})}) as Promise<Row|null>,
    release:(job,token)=>command('job.release',{token},String(job.id)).catch(()=>undefined)},
    {onPage:o.onPage||(()=>{}),stopped:o.stopped||(()=>false),held:o.held});
}

export type HeldAsk={started:number;readonly page:Reply|null;on:Set<(rows:Reply|null)=>void>;final:Promise<Reply>;release?:()=>void};
type Consumer={active:boolean;done:boolean;jobId?:string;entry:Entry;view:HeldAsk;releaseFromServer?:()=>void;surface:string};
type Entry={key:string;active:boolean;started:number;on:HeldAsk['on'];consumers:Set<Consumer>;
  pages:Map<Consumer,Reply>;staleJobs:Set<string>};

/**
 * Keep one logical key shared between surfaces while each surface owns a separate server consumer token.
 * Replacements get a new entry, so old POSTs, pages and ISSUE_GONE fallbacks cannot revive them.
 */
export function askRegistry(ask:(body:Row,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;held:HoldJob;slot?:string})=>Promise<Reply>){
  const surfaces=new Map<string,Consumer>(),entries=new Map<string,Entry>();
  const current=(entry:Entry)=>entry.active&&entries.get(entry.key)===entry;
  // askCandidates merges progress within each job. Keep each publisher's complete page in arrival order.
  const latest=(entry:Entry)=>[...entry.pages.values()].at(-1)??null;
  const withdraw=(consumer:Consumer,stale=false)=>{
    const {entry,jobId}=consumer,previous=latest(entry);
    entry.pages.delete(consumer);
    // Several tokens can poll the same job. A delayed poll must not republish its rejected rows.
    if(stale&&jobId){
      entry.staleJobs.add(jobId);
      for(const other of entry.pages.keys())if(other.jobId===jobId)entry.pages.delete(other);
    }
    const next=latest(entry);
    if(next!==previous&&[...entry.consumers].some(c=>!c.done))entry.on.forEach(fn=>fn(next));
  };
  const stopConsumer=(consumer:Consumer)=>{
    if(!consumer.active)return;
    consumer.active=false;
    consumer.entry.consumers.delete(consumer);
    withdraw(consumer);
    if(surfaces.get(consumer.surface)===consumer){
      surfaces.delete(consumer.surface);
      abortSlot(`fill-options:${consumer.surface}`);
    }
    consumer.releaseFromServer?.();
    if(!consumer.entry.consumers.size){
      consumer.entry.active=false;
      if(entries.get(consumer.entry.key)===consumer.entry)entries.delete(consumer.entry.key);
    }
  };
  const make=(entry:Entry,surface:string,body:(finding:string)=>Row,finding:string):Consumer=>{
    const consumer={active:true,done:false,entry,surface} as Consumer;
    const pending=()=>consumer.active&&!consumer.done&&current(entry);
    consumer.view={started:entry.started,get page(){return pending()?latest(entry):null;},on:entry.on,final:run(finding)};
    async function run(nextFinding:string):Promise<Reply>{
      let listening=true;
      try{
        const result=await ask(body(nextFinding),{
          slot:`fill-options:${surface}`,
          stopped:()=>!pending(),
          onPage:rows=>{
            if(!listening||!pending()||(consumer.jobId&&entry.staleJobs.has(consumer.jobId)))return;
            const page=rows as Reply;
            entry.pages.delete(consumer);
            entry.pages.set(consumer,page);
            entry.on.forEach(fn=>fn(page));
          },
          held:(release,jobId)=>{consumer.jobId=jobId;consumer.releaseFromServer=release;if(!consumer.active)release();},
        });
        if(!pending())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
        consumer.done=true;
        withdraw(consumer);
        return result;
      }catch(error){
        listening=false;
        const code=(error as {code?:string}).code;
        if(pending()&&nextFinding&&code==='ISSUE_GONE'){
          withdraw(consumer);
          consumer.jobId=undefined;
          return run('').then(result=>({...result,issue_gone:true}));
        }
        consumer.done=true;
        if(consumer.active&&current(entry))withdraw(consumer,code==='STALE_INPUTS');
        throw error;
      }
    }
    return consumer;
  };
  const held=(surface:string,key:string,body:(finding:string)=>Row,finding=''):HeldAsk=>{
    const prior=surfaces.get(surface);
    if(prior&&prior.entry.key===key&&prior.active)return prior.view;
    if(prior)stopConsumer(prior);
    let entry=entries.get(key);
    if(!entry||!entry.active){entry={key,active:true,started:Date.now(),on:new Set(),consumers:new Set(),pages:new Map(),staleJobs:new Set()};entries.set(key,entry);}
    const consumer=make(entry,surface,body,finding);
    entry.consumers.add(consumer);surfaces.set(surface,consumer);
    return consumer.view;
  };
  return {
    held,
    has:(key:string)=>{const entry=entries.get(key);return !!entry&&entry.active&&entry.consumers.size>0;},
    forget:(key:string)=>{const entry=entries.get(key);if(!entry)return;for(const consumer of [...entry.consumers])stopConsumer(consumer);},
    stop:(surface:string)=>{const consumer=surfaces.get(surface);if(consumer)stopConsumer(consumer);},
    reset:()=>{for(const consumer of [...surfaces.values()])stopConsumer(consumer);entries.clear();surfaces.clear();},
  };
}

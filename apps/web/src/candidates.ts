import {abortSlot,awaitJob,command,jobSubmission,latestSignal,pageReadSignal,probeWorkers,request} from './api.js';
import type {Row as Reply} from './types.js';

type Row=Record<string,any>;
type HoldJob=(release:()=>void,jobId:string)=>void;

/** One candidate check owns one server consumer token. A shared job is never cancelled globally. */
export type AskDeps={post:(body:Row)=>Promise<Row>;wait:(job:Row,o:{woken?:boolean;seen:(job:Row)=>void;stop:()=>boolean})=>Promise<Row|null>;
  submission?:ReturnType<typeof jobSubmission>;release:(job:Row,token:string)=>unknown};

/** Merge provisional pages by person while retaining the newest facts for each person. */
export function mergePage(held:Row|null,page:Row):Row{
  const by=new Map<string,Row>((held?.candidates||[]).map((c:Row)=>[String(c.person_id),c]));
  for(const c of page.candidates||[])by.set(String(c.person_id),c);
  return {...held,...page,candidates:[...by.values()]};
}

const STALE_WORDS='The rota changed while who can work it was being checked. Nothing was assigned.';

/** Queue or await one consumer. Late answers are ignored after the consumer is inactive. */
export async function askCandidates(body:Row,deps:AskDeps,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;
  held?:HoldJob}):Promise<Row>{
  let queued:Row;
  try{queued=await deps.post(body);}
  catch(error){if(o.stopped())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});throw error;}
  const job=queued.job as Row,token=String(queued.consumer_token||'');
  let held:Row|null=null,seen:unknown=null,done=!token;
  const release=()=>{
    if(done||!job)return;
    done=true;
    if(deps.submission?.current()!==false)void deps.release(job,token);
  };
  if(o.stopped()){
    release();
    throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
  }
  if(Array.isArray(queued.candidates))return {...queued,provisional_page:false};
  o.held?.(release,job.id);
  const last=await deps.wait(job,{stop:o.stopped,woken:deps.submission?.woken,seen:j=>{
    if(o.stopped()||j.status!=='running')return;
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

export function fillOptions(body:Row,o:{onPage?:(rows:Row)=>void;stopped?:()=>boolean;held?:HoldJob;slot?:string;waitSignal?:AbortSignal}={}):Promise<Reply>{
  const signal=o.slot?latestSignal(o.slot):undefined;
  const submission=jobSubmission();
  return <Promise<Reply>>askCandidates(body,{submission,post:b=>probeWorkers().then(up=>{
      if(!submission.current()||signal?.aborted||o.stopped?.())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      const send=up?submission.post:request;
      return send<Row>('/api/planner/fill-options'+(up?'?async_options=true':''),{method:'POST',body:JSON.stringify(b),...(signal?{signal}:{})});
    }),
    wait:(job,x)=>awaitJob(job as {id:string},{...x,signal:signal||o.waitSignal}) as Promise<Row|null>,
    release:(job,token)=>command('job.release',{token},String(job.id)).catch(()=>undefined)},
    {onPage:o.onPage||(()=>{}),stopped:()=>!submission.current()||!!o.stopped?.(),held:o.held});
}

export type HeldAsk={started:number;readonly page:Reply|null;on:Set<(rows:Reply|null)=>void>;final:Promise<Reply>;release?:()=>void};
type Consumer={active:boolean;wait?:AbortController;done:boolean;jobId?:string;staleJobs:Set<string>;entry:Entry;view:HeldAsk;
  releaseFromServer?:()=>void;surface:string};
type Entry={key:string;active:boolean;started:number;on:HeldAsk['on'];consumers:Set<Consumer>;
  pages:Map<Consumer,Reply>};

/**
 * Keep one logical key shared between surfaces while each surface owns a separate server consumer token.
 * Replacements get a new entry, so old POSTs, pages and ISSUE_GONE fallbacks cannot revive them.
 */
export function askRegistry(ask:(body:Row,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;held:HoldJob;slot?:string;waitSignal?:AbortSignal})=>Promise<Reply>){
  const surfaces=new Map<string,Consumer>(),entries=new Map<string,Entry>();
  let session=0;
  // A window click has no visible consumer until its exact replay. Its entry stays out of `entries`, so its pages are
  // private even from same-key panels.
  let ahead:{consumer:Consumer;stamp:string}|undefined,replaying:Consumer|undefined;
  const fresh=(key:string):Entry=>({key,active:true,started:Date.now(),on:new Set(),consumers:new Set(),pages:new Map()});
  const current=(consumer:Consumer)=>consumer===ahead?.consumer
    ||consumer.entry.active&&entries.get(consumer.entry.key)===consumer.entry;
  // askCandidates merges progress within each job. Keep each publisher's complete page in arrival order.
  const latest=(entry:Entry)=>[...entry.pages.values()].at(-1)??null;
  const withdraw=(consumer:Consumer,staleJob?:string)=>{
    // ISSUE_GONE can join an ordinary job under a different key. Remember the rejection only
    // for live consumers of that job and pending POSTs that could already have joined it.
    for(const entry of staleJob?[...entries.values(),...(ahead?[ahead.consumer.entry]:[])]:[consumer.entry]){
      const previous=latest(entry);
      if(staleJob){
        for(const other of entry.consumers){
          if(other.jobId===staleJob)entry.pages.delete(other);
          if(!other.done&&(!other.jobId||other.jobId===staleJob))other.staleJobs.add(staleJob);
        }
      }else entry.pages.delete(consumer);
      const next=latest(entry);
      if(next!==previous&&[...entry.consumers].some(c=>!c.done))entry.on.forEach(fn=>fn(next));
    }
  };
  const stopConsumer=(consumer:Consumer)=>{
    if(!consumer.active)return;
    consumer.active=false;
    consumer.entry.consumers.delete(consumer);
    withdraw(consumer);
    if(ahead?.consumer===consumer)ahead=undefined;
    consumer.wait?.abort();
    if(surfaces.get(consumer.surface)===consumer){
      surfaces.delete(consumer.surface);
      if(!consumer.wait)abortSlot(`fill-options:${consumer.surface}`);
    }
    consumer.releaseFromServer?.();
    if(!consumer.entry.consumers.size){
      consumer.entry.active=false;
      if(entries.get(consumer.entry.key)===consumer.entry)entries.delete(consumer.entry.key);
    }
  };
  const make=(entry:Entry,surface:string,body:(finding:string)=>Row,finding:string,accept?:(rows:Row)=>boolean):Consumer=>{
    const startedIn=session;
    const consumer={active:true,done:false,entry,surface,staleJobs:new Set<string>()} as Consumer;
    if(accept)consumer.wait=new AbortController();
    const pending=()=>consumer.active&&!consumer.done&&current(consumer);
    // A replay moves the consumer into the shared entry (held): read the entry each time, never the one it began with.
    consumer.view={get started(){return consumer.entry.started;},get page(){return pending()?latest(consumer.entry):null;},
      get on(){return consumer.entry.on;},final:run(finding)};
    async function run(nextFinding:string):Promise<Reply>{
      let listening=true,mismatch=false;
      try{
        const result=await ask(body(nextFinding),{
          // Let a displaced prestart receive its POST reply so askCandidates can release the returned token.
          ...(consumer.wait?{waitSignal:consumer.wait.signal}:{slot:`fill-options:${surface}`}),
          stopped:()=>!pending(),
          onPage:rows=>{
            if(!listening||!pending()||(consumer.jobId&&consumer.staleJobs.has(consumer.jobId))||accept&&!accept(rows))return;
            const page=rows as Reply,entry=consumer.entry;
            entry.pages.delete(consumer);
            entry.pages.set(consumer,page);
            entry.on.forEach(fn=>fn(page));
          },
          held:(release,jobId)=>{
            if(!consumer.staleJobs.has(jobId))consumer.staleJobs.clear();
            consumer.jobId=jobId;consumer.releaseFromServer=release;if(!consumer.active)release();
          },
        });
        if(!pending())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
        if(accept&&!accept(result)){mismatch=true;throw Object.assign(new Error(STALE_WORDS),{code:'STALE_INPUTS'});}
        consumer.done=true;
        withdraw(consumer);
        return result;
      }catch(error){
        listening=false;
        const code=(error as {code?:string}).code;
        if(pending()&&nextFinding&&code==='ISSUE_GONE'){
          withdraw(consumer);
          consumer.jobId=undefined;
          consumer.staleJobs.clear();
          return run('').then(result=>({...result,issue_gone:true}));
        }
        consumer.done=true;
        // Closing this view can race the error handler. The job still failed for its other consumers.
        // An answer that only differs from this press's inputs says nothing against the job itself.
        if(startedIn===session)withdraw(consumer,code==='STALE_INPUTS'&&!mismatch?consumer.jobId:undefined);
        throw error;
      }
    }
    return consumer;
  };
  /** Starts one surface's check before it can be shown. Only `replay` with the same key and inputs (`stamp`) may take it. */
  const prepare=(surface:string,key:string,body:()=>Row,stamp:string,accept:(rows:Row)=>boolean)=>{
    if(ahead)stopConsumer(ahead.consumer);
    if(surfaces.get(surface)?.entry.key===key)return;
    const entry=fresh(key),own=make(entry,surface,body,'',accept);
    entry.consumers.add(own);ahead={consumer:own,stamp};
    // The visible consumer handles failure on replay. Abandonment has no UI.
    const signal=pageReadSignal(),leave=()=>stopConsumer(own);
    signal.addEventListener('abort',leave,{once:true,signal:own.wait!.signal});
    const off=()=>signal.removeEventListener('abort',leave);
    own.view.final.then(off,off);
    return {release:()=>{if(ahead?.consumer===own)stopConsumer(own);},
      replay:(send:()=>void)=>{if(signal.aborted)return send();replaying=own;try{send();}finally{replaying=undefined;}}};
  };
  const held=(surface:string,key:string,body:(finding:string)=>Row,finding='',stamp=''):HeldAsk=>{
    const prior=surfaces.get(surface);
    if(prior&&prior.entry.key===key&&prior.active)return prior.view;
    if(prior)stopConsumer(prior);
    let entry=entries.get(key);
    if(!entry||!entry.active){entry=fresh(key);entries.set(key,entry);}
    if(ahead&&ahead.consumer===replaying&&ahead.stamp===stamp&&replaying.surface===surface&&replaying.entry.key===key&&!finding){
      const own=replaying,page=latest(own.entry);
      ahead=undefined;own.entry=entry;
      entry.consumers.add(own);surfaces.set(surface,own);
      if(page){entry.pages.set(own,page);entry.on.forEach(fn=>fn(page));}
      return own.view;
    }
    const consumer=make(entry,surface,body,finding);
    entry.consumers.add(consumer);surfaces.set(surface,consumer);
    return consumer.view;
  };
  return {
    held,
    has:(key:string)=>{const entry=entries.get(key);return !!entry&&entry.active&&entry.consumers.size>0;},
    prepare,
    forget:(key:string)=>{if(ahead?.consumer.entry.key===key)stopConsumer(ahead.consumer);
      const entry=entries.get(key);if(!entry)return;for(const consumer of [...entry.consumers])stopConsumer(consumer);},
    stop:(surface:string)=>{const consumer=surfaces.get(surface);if(consumer)stopConsumer(consumer);},
    reset:()=>{session++;if(ahead)stopConsumer(ahead.consumer);for(const consumer of [...surfaces.values()])stopConsumer(consumer);entries.clear();surfaces.clear();},
  };
}

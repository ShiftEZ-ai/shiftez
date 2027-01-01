import {abortSlot,awaitJob,command,latestSignal,probeWorkers,request} from './api.js';
import type {Row as Reply} from './types.js';
import {jobSubmission} from './api.js';

type Row=Record<string,any>;

/** One candidate check owns one server consumer token. A shared job is never cancelled globally. */
export type AskDeps={post:(body:Row)=>Promise<Row>;wait:(job:Row,o:{woken?:boolean;seen:(job:Row)=>void;stop:()=>boolean})=>Promise<Row|null>;
  submission?:ReturnType<typeof jobSubmission>;release:(job:Row,token:string)=>unknown};

/** Merge provisional pages by person while retaining the newest facts for each person. */
export function mergePage(held:Row|null,page:Row):Row{
  const by=new Map<string,Row>((held?.candidates||[]).map((c:Row)=>[String(c.person_id),c]));
  for(const c of page.candidates||[])by.set(String(c.person_id),c);
  return {...held,...page,candidates:[...by.values()]};
}

/** Queue or await one consumer. Late answers are ignored after the consumer is inactive. */
export async function askCandidates(body:Row,deps:AskDeps,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;
  held?:(release:()=>void)=>void}):Promise<Row>{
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
  o.held?.(release);
  const last=await deps.wait(job,{stop:o.stopped,woken:deps.submission?.woken,seen:j=>{
    if(o.stopped())return;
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

export function fillOptions(body:Row,o:{onPage?:(rows:Row)=>void;stopped?:()=>boolean;held?:(release:()=>void)=>void;slot?:string}={}):Promise<Reply>{
  const signal=o.slot?latestSignal(o.slot):undefined;
  const submission=jobSubmission();
  return <Promise<Reply>>askCandidates(body,{submission,post:b=>probeWorkers().then(up=>{
      if(!submission.current()||signal?.aborted||o.stopped?.())throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      const send=up?submission.post:request;
      return send<Row>('/api/planner/fill-options'+(up?'?async_options=true':''),{method:'POST',body:JSON.stringify(b),...(signal?{signal}:{})});
    }),
    wait:(job,x)=>awaitJob(job as {id:string},{...x,...(signal?{signal}:{})}) as Promise<Row|null>,
    release:(job,token)=>command('job.release',{token},String(job.id)).catch(()=>undefined)},
    {onPage:o.onPage||(()=>{}),stopped:()=>!submission.current()||!!o.stopped?.(),held:o.held});
}

export type HeldAsk={started:number;page:Reply|null;on:Set<(rows:Reply)=>void>;final:Promise<Reply>;release?:()=>void};
type Consumer={active:boolean;done:boolean;entry:Entry;view:HeldAsk;releaseFromServer?:()=>void;surface:string};
type Entry={key:string;active:boolean;started:number;page:Reply|null;on:Set<(rows:Reply)=>void>;consumers:Set<Consumer>};

/**
 * Keep one logical key shared between surfaces while each surface owns a separate server consumer token.
 * Replacements get a new entry, so old POSTs, pages and ISSUE_GONE fallbacks cannot revive them.
 */
export function askRegistry(ask:(body:Row,o:{onPage:(rows:Row)=>void;stopped:()=>boolean;held:(release:()=>void)=>void;slot?:string})=>Promise<Reply>){
  const surfaces=new Map<string,Consumer>(),entries=new Map<string,Entry>();
  const current=(entry:Entry)=>entry.active&&entries.get(entry.key)===entry;
  const stopConsumer=(consumer:Consumer)=>{
    if(!consumer.active)return;
    consumer.active=false;
    consumer.entry.consumers.delete(consumer);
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
    consumer.view={started:entry.started,page:entry.page,on:entry.on,final:Promise.resolve(null as unknown as Reply)};
    const run=(nextFinding:string):Promise<Reply>=>ask(body(nextFinding),{
      slot:`fill-options:${surface}`,
      stopped:()=>!consumer.active||!current(entry),
      onPage:rows=>{if(!consumer.active||!current(entry))return;entry.page=mergePage(entry.page,rows) as Reply;entry.on.forEach(fn=>fn(entry.page!));},
      held:release=>{consumer.releaseFromServer=release;if(!consumer.active)release();},
    }).catch(error=>{
      if(consumer.active&&current(entry)&&nextFinding&&(error as {code?:string}).code==='ISSUE_GONE')
        return run('').then(result=>({...result,issue_gone:true}));
      throw error;
    });
    consumer.view.final=run(finding).then(result=>{
      if(!consumer.active||!current(entry))throw Object.assign(new Error('Another session was chosen.'),{code:'STOPPED'});
      consumer.done=true;return result;
    }).catch(error=>{consumer.done=true;throw error;});
    return consumer;
  };
  const held=(surface:string,key:string,body:(finding:string)=>Row,finding=''):HeldAsk=>{
    const prior=surfaces.get(surface);
    if(prior&&prior.entry.key===key&&prior.active)return prior.view;
    if(prior)stopConsumer(prior);
    let entry=entries.get(key);
    if(!entry||!entry.active){entry={key,active:true,started:Date.now(),page:null,on:new Set(),consumers:new Set()};entries.set(key,entry);}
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
